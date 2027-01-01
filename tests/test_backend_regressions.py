"""Automatic previews, lock races and result delivery, from the signed event to the registry."""

import base64
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from conftest import ACCOUNT, ARN, REGION
from test_hosted import ANCESTOR, FOLDER, SHA

from openci_cf.cloudformation import Failure
from openci_cf.hosted import github, ingress, review, workflow
from openci_cf.hosted.registry import Registry, folder_key

pytest_plugins = ["test_hosted"]
NEXT = "b" * 40
FIRST = "c" * 40


@pytest.fixture
def auto(host):
    host.settings["auto_preview"] = True
    host.files = [{"filename": FOLDER + "/.openci_cf/template.yaml", "status": "modified"}]
    host.updated = host.updated.replace(microsecond=0)
    return host


def pushed(h, before, after=None):
    """Sign the transition like GitHub, with times in whole seconds."""
    event = json.loads(base64.b64decode(h.push()["body"]))
    event.update(before=before, after=after or event["pull_request"]["head"]["sha"])
    return h.signed(json.dumps(event).encode(), "pull_request")


def reply(event):
    response = ingress.handler(event, None)
    return response["statusCode"], json.loads(response["body"])


def existing(h, *stacks):
    for stack in stacks or [h.stack]:
        stack.status = "CREATE_COMPLETE"
    h.target["stack_id"] = ARN


def other(h):
    h.settings["targets"]["other"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/other")


def long_review(monkeypatch, stack, number=260):
    describe = stack.describe_change_set
    page = [
        {
            "ResourceChange": {
                "Action": "Remove",
                "LogicalResourceId": "R" * 230 + str(n),
                "ResourceType": "AWS::S3::Bucket",
            }
        }
        for n in range(number)
    ]
    monkeypatch.setattr(stack, "describe_change_set", lambda **kw: dict(describe(**kw), Changes=page))


def previewed(h, command="cf plan " + FOLDER):
    """Stop right before Finish, with one proven folder."""
    h.run_id = h.accept(h.hook(command))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    return "run#" + h.run_id


def lose_reply(monkeypatch, h, words, edits=False):
    """GitHub publishes the comment, but its response never arrives."""
    call = h.github

    def lost(path, body=None, *method):
        result = call(path, body, *method)
        known = path == "issues/7/comments" or (edits and path.startswith("issues/comments/"))
        if known and words in body["body"]:
            raise OSError("private")
        return result

    monkeypatch.setattr(h, "github", lost)


# Automatic events


def test_stale_event_in_the_same_second_starts_nothing(auto):
    h = auto
    stale = pushed(h, FIRST)
    h.head = NEXT
    assert reply(stale) == (200, {"ignored": True, "reason": "pull_request_head_changed"})
    assert not h.outer and not h.comments and not h.db.table.scan()["Items"]
    # The refusal saved no key, so the same delivery works once the head matches.
    h.head = SHA
    assert h.accept(stale)["created"]


def test_event_rendered_after_a_later_push_is_ignored(auto):
    assert reply(pushed(auto, FIRST, after=NEXT))[1]["reason"] == "pull_request_head_changed"
    assert not auto.outer


def test_delayed_live_read_is_left_to_prepare(auto):
    h = auto
    event = pushed(h, FIRST)
    h.head, h.updated = FIRST, h.updated - timedelta(seconds=5)
    h.run_id = h.accept(event)["run_id"]
    assert not h.step("prepare")["folders"] and not h.requests


def test_head_can_return_within_one_second(auto):
    h = auto
    events = []
    for before, head in ((FIRST, SHA), (SHA, NEXT), (NEXT, SHA)):
        h.head = head
        events.append(pushed(h, before))
        h.run(events[-1])
    assert len(h.outer) == len(h.requests) == 3
    assert h.accept(events[0])["created"] is False and h.accept(events[2])["created"] is False
    assert reply(events[1])[1]["ignored"] and len(h.outer) == 3


# Changed files


def file(name, status="modified", **extra):
    return {"filename": name, "status": status, **extra}


def changes(h, number):
    """Change a number of files. The second registered folder comes last."""
    other(h)
    h.files += [file(f"lib/{n:04d}") for n in range(number - 2)]
    h.files.append(file("other/.openci_cf/template.yaml"))


def on_read(h, monkeypatch, react):
    """Call react with each path read from GitHub and its answer."""
    call, reads = h.github, []

    def watched(path, body=None, *method):
        result = call(path, body, *method)
        if body is None:
            reads.append(path)
            result = react(path, result)
        return result

    monkeypatch.setattr(h, "github", watched)
    return reads


def pinned(reads):
    """Name the reads of changed files. Every one must address a full commit SHA."""
    assert not any("/files" in path for path in reads)
    return [path.split("/")[0] for path in reads if path.startswith(("compare/", "git/"))]


def assert_no_preview(h, run):
    """Nothing ran or stayed locked, and nothing can be applied."""
    assert "jobs" not in run and not h.requests and "review_published" not in run
    for target in h.settings["targets"].values():
        assert "owner" not in (h.db.get("stack#" + target["identity"]) or {})
    h.run("cf apply " + FOLDER, "failed")
    assert "Missing plan" in h.comments[-1] and h.stack.called is None


def assert_confirmable(h, run):
    assert run["review_published"] is True
    for folder in run["jobs"]:
        h.run("cf apply " + folder)
        assert h.token()


@pytest.mark.parametrize("number", [2, 101, 299, 300, 301, 3000])
def test_all_changed_folders_reach_the_confirmation_prompt(auto, monkeypatch, number):
    h = auto
    changes(h, number)
    reads = on_read(h, monkeypatch, lambda path, result: result)
    run = h.run(pushed(h, FIRST))
    assert run["jobs"] == [FOLDER, "other"]
    assert pinned(reads) == ["compare"] + ["git"] * (2 if number >= 300 else 0)
    assert_confirmable(h, run)


@pytest.mark.parametrize("number", [2, 101, 301])
def test_push_undone_between_checks_cannot_hide_a_folder(auto, monkeypatch, number):
    """Whenever the pull request lists its files, it shows another commit with as many files."""
    h = auto
    changes(h, number)
    call = h.github

    def moving(path, *args):
        if path.startswith("pulls/7/files"):
            page = int(path.split("&page=")[1])
            return [*h.files[:-1], file("zz/readme")][(page - 1) * 100 : page * 100]
        return call(path, *args)

    monkeypatch.setattr(h, "github", moving)
    run = h.run(pushed(h, FIRST))
    assert run["jobs"] == [FOLDER, "other"]
    assert_confirmable(h, run)


@pytest.mark.parametrize("files", [lambda f: f[:-1], lambda f: [*f[:-1], f[0]]])
def test_repeated_or_missing_file_starts_nothing(auto, monkeypatch, files):
    h = auto
    changes(h, 101)
    with monkeypatch.context() as patch:
        on_read(
            h,
            patch,
            lambda path, result: (
                dict(result, files=files(result["files"])) if path.startswith("compare/") else result
            ),
        )
        run = h.run(pushed(h, FIRST), "failed")
        assert run["reason"] == "Incomplete list of changed files"
        assert "Comment `cf plan FOLDER,FOLDER`" in h.comments[-1]
        assert_no_preview(h, run)
    assert_confirmable(h, h.run(pushed(h, NEXT)))


@pytest.mark.parametrize("commit", [ANCESTOR, SHA])
@pytest.mark.parametrize("fault", ["truncated", "unavailable", "timeout", "missing_flag"])
def test_unreadable_tree_starts_nothing(auto, monkeypatch, commit, fault):
    h = auto
    changes(h, 301)

    def broken(path, result):
        if not path.startswith("git/trees/" + commit):
            return result
        if fault == "unavailable":
            raise Failure("GitHub request failed")
        if fault == "timeout":
            raise TimeoutError("private")
        if fault == "missing_flag":
            return {"tree": result["tree"]}
        # The last folder is missing, and GitHub says so.
        return {"truncated": True, "tree": result["tree"][:-1]}

    with monkeypatch.context() as patch:
        on_read(h, patch, broken)
        unreadable = fault in ("timeout", "missing_flag")
        run = h.run(pushed(h, FIRST), "infrastructure_error" if unreadable else "failed")
        if unreadable:
            assert "could not verify the changed files" in h.comments[-1]
            assert "private" not in h.comments[-1]
        else:
            assert run["reason"] == (
                "Incomplete list of changed files" if fault == "truncated" else "GitHub request failed"
            )
        assert "Comment `cf plan FOLDER,FOLDER`" in h.comments[-1]
        assert_no_preview(h, run)
    assert_confirmable(h, h.run(pushed(h, NEXT)))


@pytest.mark.parametrize("number", [3, 400])
@pytest.mark.parametrize(
    "change,previewed,unpreviewed",
    [
        (file("other/.openci_cf/template.yaml", "added"), ["other"], []),
        (file("other/.openci_cf/template.yaml", "removed"), ["other"], []),
        (file("other/.openci_cf/config.yaml", "removed"), [], ["other"]),
        (
            file("x.yaml", "renamed", previous_filename="other/.openci_cf/template.yaml"),
            ["other"],
            [],
        ),
        (
            file("x.yaml", "renamed", previous_filename="other/.openci_cf/config.yaml"),
            [],
            ["other"],
        ),
        (file("other/app.py"), [], []),
        (file("another/.openci_cf/template.yaml"), [], []),
    ],
)
def test_small_and_large_changes_select_the_same_folders(auto, number, change, previewed, unpreviewed):
    h = auto
    changes(h, number)
    h.settings["targets"]["unchanged"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/unchanged")
    h.files[-1] = change
    run = h.run(pushed(h, FIRST))
    assert run["jobs"] == [FOLDER, *previewed] and run["unpreviewed"] == unpreviewed


def test_large_change_counts_a_changed_file_mode(auto, monkeypatch):
    h = auto
    changes(h, 301)
    name = h.files.pop()["filename"]
    h.files.append(file("lib/last"))

    def mode(path, result):
        if path.startswith("git/"):
            bits = "100755" if SHA in path else "100644"
            entry = {"path": name, "type": "blob", "mode": bits, "sha": "5" * 40}
            result["tree"].append(entry)
        return result

    on_read(h, monkeypatch, mode)
    assert h.run(pushed(h, FIRST))["jobs"] == [FOLDER, "other"]


@pytest.mark.parametrize("number", [2, 301])
@pytest.mark.parametrize(
    "change,reason",
    [
        ("base", "Pull request changed while its files were read"),
        ("count", "Pull request changed while its files were read"),
        ("head", "Head moved"),
        ("branch", "Untrusted PR"),
    ],
)
def test_pull_request_moving_during_the_reads_starts_nothing(auto, monkeypatch, change, reason, number):
    h = auto
    changes(h, number)
    pull = h.github("pulls/7")
    later = {
        "base": {"base": dict(pull["base"], sha="e" * 40)},
        "count": {"changed_files": number + 1},
        "head": {"head": dict(pull["head"], sha=NEXT)},
        "branch": {"base": dict(pull["base"], ref="release")},
    }[change]

    def move(path, result):
        if path.startswith("compare/"):
            h.pulls["pulls/7"] = {**pull, **later}
        return result

    on_read(h, monkeypatch, move)
    run = h.run(pushed(h, FIRST), "failed")
    assert run["reason"] == reason
    h.pulls.clear()
    assert_no_preview(h, run)


@pytest.mark.parametrize("number,slow", [(101, "compare/"), (301, "git/trees/" + SHA), (101, "pulls/7")])
@pytest.mark.parametrize("seconds", [239, 240, 240.6])
def test_four_minutes_include_the_last_answer(auto, monkeypatch, number, slow, seconds):
    h = auto
    changes(h, number)
    now, started = [0], []

    def wait(path, result):
        if path.startswith("compare/"):
            started.append(path)
        if started and path.startswith(slow) and not now[0]:
            now[0] = seconds
        return result

    monkeypatch.setattr(github, "time", SimpleNamespace(monotonic=lambda: now[0]))
    on_read(h, monkeypatch, wait)
    run = h.run(pushed(h, FIRST), "succeeded" if seconds < 240 else "failed")
    assert now == [seconds]
    if seconds < 240:
        assert run["jobs"] == [FOLDER, "other"]
    else:
        assert run["reason"] == "Changed files took too long to read"
        assert "Comment `cf plan FOLDER,FOLDER`" in h.comments[-1]
        assert_no_preview(h, run)


def test_more_than_3000_files_are_refused_unread(auto, monkeypatch):
    h = auto
    changes(h, 3001)
    reads = on_read(h, monkeypatch, lambda path, result: result)
    run = h.run(pushed(h, FIRST), "failed")
    assert run["reason"] == "Incomplete list of changed files" and not pinned(reads)
    assert_no_preview(h, run)


def test_renamed_config_that_is_added_again_is_previewed(auto):
    h = auto
    config = FOLDER + "/.openci_cf/config.yaml"
    h.files = [file("moved.yaml", "renamed", previous_filename=config), file(config, "added")]
    run = h.run(pushed(h, FIRST))
    assert run["jobs"] == [FOLDER] and run["unpreviewed"] == []


# Lost lock


def race(monkeypatch, action):
    """Run something between the target read and the conditional write."""
    put, done = Registry.put, []

    def racing(self, row, **kwargs):
        if kwargs.get("lock_run") and not done:
            done.append(True)
            action()
        return put(self, row, **kwargs)

    monkeypatch.setattr(Registry, "put", racing)


@pytest.mark.parametrize("holder_ended", [False, True])
def test_lost_lock_names_the_holder(auto, monkeypatch, holder_ended):
    h = auto
    holder = h.accept(h.hook("cf plan " + FOLDER))["run_id"]

    def win():
        mine, h.run_id = h.run_id, holder
        h.step("prepare")
        if holder_ended:
            h.invalid_ack = True
            h.step("submit", folder=FOLDER)
            h.step("finish")
        h.run_id = mine

    race(monkeypatch, win)
    h.run_id = h.accept(pushed(h, FIRST))["run_id"]
    assert h.step("prepare")["folders"] == []
    run = h.db.get("run#" + h.run_id)
    assert run["status"] == "failed" and run["reason"] == "Target busy"
    assert run["busy"] == {
        "folder": FOLDER,
        "run_id": holder,
        "active": not holder_ended,
        "action": "plan",
        "pr_number": 7,
    }
    text = h.comments[-1]
    assert f"Preview skipped for `{FOLDER}`. Target busy" in text and "Nothing was queued" in text
    assert ("Do not resubmit" in text) is holder_ended
    assert h.db.get("stack#" + h.target["identity"])["owner"] == holder
    assert len(h.requests) == int(holder_ended)


def test_changed_target_without_a_holder_is_not_called_busy(auto, monkeypatch):
    h = auto
    row = {"pk": "stack#" + h.target["identity"], "sk": "meta"}
    race(monkeypatch, lambda: h.db.put(row))
    h.run_id = h.accept(pushed(h, FIRST))["run_id"]
    h.step("prepare")
    run = h.db.get("run#" + h.run_id)
    assert run["status"] == "infrastructure_error" and "busy" not in run
    assert "Target busy" not in h.comments[-1] and not h.requests


@pytest.mark.parametrize(
    "code,reasons",
    [
        ("ThrottlingException", []),
        ("TransactionCanceledException", ["ConditionalCheckFailed", "ConditionalCheckFailed"]),
        ("TransactionCanceledException", ["None", "ValidationError"]),
        ("TransactionCanceledException", []),
    ],
)
def test_unrelated_lock_errors_stay_errors(host, monkeypatch, code, reasons):
    h = host
    h.db.put({"pk": "stack#" + h.target["identity"], "sk": "meta"})
    error = ClientError(
        {"Error": {"Code": code}, "CancellationReasons": [{"Code": r} for r in reasons]},
        "TransactWriteItems",
    )

    def fail(self, row, **kwargs):
        raise error

    get = Registry.get
    reads = []

    def read(self, *args):
        reads.append(args)
        return get(self, *args)

    monkeypatch.setattr(Registry, "put", fail)
    monkeypatch.setattr(Registry, "get", read)
    with pytest.raises(ClientError) as raised:
        h.db.lock({"run_id": "a" * 64}, h.target["identity"])
    assert raised.value is error and len(reads) == 1


# Last apply


def test_unchanged_apply_keeps_the_earlier_pull_request(host, monkeypatch):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run("cf apply confirm " + h.token())
    key = "stack#" + h.target["identity"]
    target = h.db.get(key)
    target["last_apply"]["pr_number"] = 5
    h.db.put(target)
    h.pulls["pulls/5"] = {"state": "open", "merged": False}
    describe = h.stack.describe_change_set
    empty = {
        "Changes": [],
        "Status": "FAILED",
        "StatusReason": "The submitted information didn't contain changes.",
    }
    with monkeypatch.context() as patch:
        patch.setattr(h.stack, "describe_change_set", lambda **kw: dict(describe(**kw), **empty))
        h.stack.called = None
        h.run("cf plan pipeline demo")
        h.run("cf apply pipeline demo step 1")
        run = h.run("cf apply confirm " + h.token())
    assert h.stack.called is None
    assert run["step_index"] == 1 and "Checkpoint 1/1 complete" in h.comments[-1]
    after = h.db.get(key)
    assert after["mutation_run_id"] == run["run_id"] and after["deleted"] is False
    assert after["last_apply"] == target["last_apply"]
    h.run("cf plan " + FOLDER)
    assert "/pull/5" in h.comments[-1]
    h.run("cf apply " + FOLDER)
    h.run("cf apply confirm " + h.token())
    assert h.db.get(key)["last_apply"]["pr_number"] == 7


# Result delivery


def test_lost_review_response_is_corrected_in_the_progress_comment(auto, monkeypatch):
    h = auto
    lose_reply(monkeypatch, h, "### ✅ Preview for")
    event = pushed(h, FIRST)
    run = h.run(event, "failed")
    assert run["notification_failed"] and "review_published" not in run
    assert "cf apply" in h.comments[-1] and len(h.comments) == 2
    assert "cannot authorize a change" in h.edits[1] and f"`cf plan {FOLDER}`" in h.edits[1]
    assert h.accept(event)["created"] is False
    h.step("finish")
    h.step("abort")
    assert len(h.comments) == 2
    h.run("cf apply " + FOLDER, "failed")
    assert "No current PR plan" in h.comments[-1] and h.stack.called is None


def test_review_posted_before_a_crash_is_corrected(host, monkeypatch):
    h = host
    pk = previewed(h)
    put = Registry.put

    def crash(self, row, **kwargs):
        if row.get("review_published"):
            raise OSError("private")
        return put(self, row, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Registry, "put", crash)
        with pytest.raises(RuntimeError):
            h.step("finish")
    assert "cf apply" in h.comments[-1]
    h.step("abort")
    run = h.db.get(pk)
    assert run["status"] == "infrastructure_error" and "review_published" not in run
    assert len(h.comments) == 2
    assert "cannot authorize a change" in h.edits[1] and "Do not resubmit" in h.edits[1]
    h.run("cf apply " + FOLDER, "failed")


def test_lost_interruption_response_is_not_called_posted(host, monkeypatch):
    h = host
    previewed(h)
    lose_reply(monkeypatch, h, "Workflow interrupted")
    h.step("abort")
    assert len(h.comments) == 2
    assert "could not be confirmed" in h.edits[1] and "Do not resubmit" in h.edits[1]


@pytest.mark.parametrize("phase", ["finish", "abort"])
@pytest.mark.parametrize("setting", ["repo", "trigger_id"])
def test_changed_registration_edits_no_comment(host, phase, setting):
    h = host
    pk = previewed(h)
    original = h.settings[setting]
    h.settings[setting] = "different/repo" if setting == "repo" else "different"
    h.step(phase)
    assert h.edits == {} and len(h.comments) == 1
    run = h.db.get(pk)
    assert run["status"] != "succeeded" and "review_published" not in run
    h.settings[setting] = original
    h.step("finish")
    assert h.edits == {} and len(h.comments) == 1


def test_correction_of_a_lost_result_stays_in_its_repository(host, monkeypatch):
    h = host
    previewed(h)
    put = Registry.put

    def crash(self, row, **kwargs):
        if row.get("review_published"):
            raise OSError("private")
        return put(self, row, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Registry, "put", crash)
        with pytest.raises(RuntimeError):
            h.step("finish")
    h.settings["repo"] = "different/repo"
    h.step("abort")
    assert h.edits == {} and len(h.comments) == 2


def test_lost_apply_response_does_not_question_the_change(host, monkeypatch):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    lose_reply(monkeypatch, h, "Apply complete", edits=True)
    run = h.run("cf apply confirm " + h.token())
    assert run["notification_failed"] and h.stack.called == "CREATE"
    text = h.edits[run["change_comment_id"]]
    assert "could not be confirmed. Check the run registry." in text
    assert "cannot authorize" not in text and "cf plan" not in text


def test_oversized_review_is_known_to_be_posted(host, monkeypatch):
    h = host
    existing(h)
    long_review(monkeypatch, h.stack)
    run = h.run("cf plan " + FOLDER, "failed")
    assert run["notification_failed"] and "Review too large" in h.comments[-1]
    assert "The result was posted" in h.edits[1] and "could not be confirmed" not in h.edits[1]


@pytest.mark.parametrize("uncertain", [False, True])
@pytest.mark.parametrize("still_too_large", [False, True])
def test_interrupted_oversized_review_is_posted_once(host, monkeypatch, uncertain, still_too_large):
    h = host
    other(h)
    existing(h)
    long_review(monkeypatch, h.stack)
    pk = previewed(h, "cf plan " + FOLDER + (",other" if uncertain else ""))
    if uncertain:
        h.step("submit", folder="other")
    if still_too_large:
        full = workflow.summary
        monkeypatch.setattr(
            workflow, "summary", lambda *a, **k: full(*a, **k) + "x" * github.COMMENT_LIMIT
        )
    h.step("abort")
    h.step("abort")
    assert len(h.comments) == 2
    text = h.comments[-1]
    assert len(text) < github.COMMENT_LIMIT and "too large" in text
    assert "cannot authorize a change" in text or uncertain
    assert "cf apply" not in text
    assert "Do not resubmit" in text
    assert h.edits[1].endswith("See the result comment for this run.")
    run = h.db.get(pk)
    assert run["status"] == "infrastructure_error" and "review_published" not in run
    if uncertain:
        assert h.db.get("stack#" + h.settings["targets"]["other"]["identity"])["owner"] == h.run_id
    h.run("cf apply " + FOLDER, "failed")
    assert h.stack.called is None


# Guidance inputs


@pytest.mark.parametrize("verb", ["apply", "destroy"])
@pytest.mark.parametrize(
    "gate,reason",
    [
        ("service", "Mutations disabled"),
        ("folder", "Folder `{f}` blocks `{v}.allow`"),
        ("target", "Target blocks {v} for `{f}`"),
        (None, None),
    ],
)
def test_result_receives_a_closed_change_gate(host, monkeypatch, verb, gate, reason):
    h = host
    existing(h)
    if gate == "service":
        h.settings["enable_apply"] = False
    elif gate == "folder":
        h.data[verb] = {"allow": False}
    elif gate == "target":
        h.target[verb] = False
    seen = []
    full = workflow.summary

    def record(run, rows, **kwargs):
        seen.extend(row.get("change_blocked") for row in rows)
        return full(run, rows, **kwargs)

    monkeypatch.setattr(workflow, "summary", record)
    run = h.run(("cf plan " if verb == "apply" else "cf plan --destroy ") + FOLDER)
    assert seen == [reason and reason.format(f=FOLDER, v=verb)]
    assert "change_blocked" not in h.db.get(run["pk"], folder_key(FOLDER))
    if gate:
        h.run(f"cf {verb} {FOLDER}", "failed")
        assert review.plain(seen[0]) in h.comments[-1] and seen[0] not in h.comments[-1]
        assert h.db.get("run#" + h.run_id)["reason"] == seen[0]


@pytest.mark.parametrize("status", ["REVIEW_IN_PROGRESS", "DELETE_IN_PROGRESS", "DELETE_COMPLETE"])
def test_destroy_prompt_does_not_count_an_unread_inventory(host, status):
    h = host
    existing(h)
    h.stack.status = status
    h.run("cf plan --destroy " + FOLDER)
    h.run("cf destroy " + FOLDER)
    text = h.comments[-1]
    assert f"(`{status}`), inventory not read" in text.splitlines()[0]
    assert "did not read an inventory" in text and "0 resources" not in text
    assert ("already absent" in text) is (status == "DELETE_COMPLETE")
    assert ("can still have resources" in text) is (status != "DELETE_COMPLETE")


def test_destroy_prompt_counts_an_empty_inventory_that_was_read(host, monkeypatch):
    h = host
    existing(h)
    monkeypatch.setattr(
        h.stack, "list_stack_resources", lambda StackName: {"StackResourceSummaries": []}
    )
    h.run("cf plan --destroy " + FOLDER)
    h.run("cf destroy " + FOLDER)
    assert "0 resources listed" in h.comments[-1] and "not read" not in h.comments[-1]


@pytest.mark.parametrize(
    "changes,title,effect",
    [
        ([], "no resource changes listed", "such as outputs"),
        (
            [{"Action": "Dynamic", "LogicalResourceId": "Later"}],
            "1 other change (effect unknown for 1)",
            "did not classify the effect of 1 change",
        ),
        ([{"Action": "Import", "LogicalResourceId": "Known"}], "1 other change", "lists 0 removals"),
    ],
)
def test_prompt_and_advice_do_not_understate_an_executable_change_set(
    host, monkeypatch, changes, title, effect
):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    h.settings["targets"]["other"]["stack_id"] = h.second.arn
    h.db.put(
        {
            "pk": "stack#" + h.target["identity"],
            "sk": "meta",
            "arn": ARN,
            "last_apply": {
                "pr_number": 5,
                "repo_name": h.settings["repo"],
                "run_id": "a" * 64,
                "applied_at": 1700000000,
            },
        }
    )
    h.pulls["pulls/5"] = {"state": "open", "merged": False}
    describe = h.stack.describe_change_set
    page = [{"ResourceChange": change} for change in changes]
    monkeypatch.setattr(h.stack, "describe_change_set", lambda **kw: dict(describe(**kw), Changes=page))
    h.run(f"cf plan {FOLDER},other")
    (advice,) = [line for line in h.comments[-1].splitlines() if "/pull/5" in line]
    assert advice.endswith(f"This folder: {title}.")
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    prompt = h.comments[-1]
    assert prompt.splitlines()[0].endswith(f": {title}") and effect in prompt
    assert "no changes" not in prompt


def test_only_an_explicit_answer_means_no_changes():
    plan = {"changes": [], "no_change": True}
    assert review.outline(plan) == "no changes" and "has no changes" in review.impact(plan)
    for unproven in ({"changes": []}, {"changes": [], "no_change": False}):
        assert "no changes" not in review.outline(unproven) + review.impact(unproven)
