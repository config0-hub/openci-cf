"""Where results appear on the pull request: one comment per change, folder checks and old notices."""

import json
import re
from http.client import IncompleteRead

import pytest
from conftest import ACCOUNT, DATA, REGION
from test_hosted import FOLDER, SHA
from test_results import CHANGES, CONFIG, existing, other, previewed, pull, refuse, respond

from openci_cf.console import snapshot
from openci_cf.hosted import gates, github
from openci_cf.hosted.github import COMMENT_LIMIT
from openci_cf.hosted.ingress import usage
from openci_cf.hosted.registry import folder_key
from openci_cf.hosted.report import checks, context, summary

pytest_plugins = ["test_hosted", "test_results"]
NEXT = "b" * 40
PLAN = f"openci-cf/plan/{FOLDER}"


def fence(text, kind="json"):
    return re.findall(rf"```{kind}\n(.*?)\n```", text, re.DOTALL)


def prompted(h, action="apply"):
    """Leave one open confirmation prompt and return its comment ID and token."""
    h.run(("cf plan " if action == "apply" else "cf plan --destroy ") + FOLDER)
    h.run(f"cf {action} {FOLDER}")
    return h.comments.ids[-1], h.token()


def confirmed(h, token, action="apply"):
    h.run_id = h.accept(h.hook(f"cf {action} confirm {token}"))["run_id"]
    prepared = h.step("prepare")
    h.now += prepared["wait"]
    return prepared


def shown(h, number):
    return h.comments[h.comments.ids.index(number)]


def reject(monkeypatch, h, prefix, method, error=None):
    """Refuse some GitHub writes. Nothing is published."""
    call = h.github

    def refused(path, body=None, *verb):
        if path.startswith(prefix) and method in verb:
            raise error or OSError("private")
        return call(path, body, *verb)

    monkeypatch.setattr(h, "github", refused)


def saved(action, *rows, status="succeeded", **extra):
    """A run as the registry holds it when its result is written."""
    names = [row["folder"] for row in rows]
    return {
        "action": action,
        "status": status,
        "run_id": "f" * 64,
        "commit_hash": SHA,
        "actor": "ci-service",
        "repo_name": "org/repo",
        "notification_target": {"type": "github_pr", "pr_number": 7},
        "folders": names,
        "selection": names,
        **extra,
    }


# The confirmation prompt


def test_prompt_says_what_where_and_how_before_anything_else(host, monkeypatch):
    h = host
    existing(h)
    respond(monkeypatch, h.stack, CHANGES)
    h.pulls["pulls/5"] = pull()
    _, token = prompted(h)
    visible, hidden = h.comments[-1].split("<details>")
    first = visible.splitlines()[0]
    assert first == (
        f"### ⚠️ Confirm apply of `{FOLDER}`: 1 removal, 1 replacement, 1 conditional replacement, "
        "1 update, 1 addition"
    )
    for words in (f"Account `{ACCOUNT}`", f"Region `{REGION}`", "- Remove Gone", "- Modify Swap"):
        assert words in visible
    # Changes that destroy nothing stay in the linked preview.
    assert "Same" not in visible and "New" not in visible
    assert fence(visible, "text") == [f"cf apply confirm {token}"]
    intent = h.db.get("intent#" + token)
    assert gates.moment(intent["expires_at"]) in visible
    assert f"Requested by `ci-service` · Commit `{SHA[:7]}`" in visible and SHA not in visible
    assert f"/pull/7#issuecomment-{h.comments.ids[-2]})" in visible
    assert SHA in hidden and h.run_id in hidden
    assert json.loads(fence(hidden)[0]) == {
        "intent_id": intent["intent_id"],
        "confirm_token": token,
        "expires_at": intent["expires_at"],
        "pipeline": None,
        "step": None,
    }


def test_destroy_prompt_names_the_stack_and_what_it_holds(host):
    h = host
    existing(h)
    _, token = prompted(h, "destroy")
    visible = h.comments[-1].split("<details>")[0]
    assert visible.startswith(f"### ⚠️ Confirm destroy of `{FOLDER}`: 1 resource listed")
    assert "**DESTROY this stack.**" in visible and "Demo · AWS::S3::Bucket" in visible
    assert f"cf destroy confirm {token}" in visible


def test_prompt_warns_about_an_unmerged_pull_request(host):
    h = host
    h.pulls["pulls/5"] = pull()
    h.run("cf plan " + FOLDER)
    key = "stack#" + h.target["identity"]
    earlier = {"repo_name": h.settings["repo"], "pr_number": 5, "applied_at": 1}
    h.db.put(dict(h.db.get(key), last_apply=earlier))
    h.run("cf apply " + FOLDER)
    visible = h.comments[-1].split("<details>")[0]
    assert "PR #5" in visible and "open, not merged" in visible
    assert visible.index("PR #5") < visible.index("cf apply confirm")


def test_largest_prompt_keeps_the_warnings_and_the_command(host, monkeypatch):
    h = host
    existing(h)
    gone = [
        {"Action": "Remove", "LogicalResourceId": f"{n:03}" + "G" * 250, "ResourceType": "T" * 200}
        for n in range(200)
    ]
    plan = previewed(FOLDER, gone)["plan"]
    h.run("cf plan " + FOLDER)
    source = h.db.get(h.row["pk"], h.row["sk"])
    advisory = {"pr_number": 5, "applied_at": 1, "state": "open", "checked_at": 1}
    run = saved("apply", actor="ann", folders=[FOLDER])
    intent = {
        "intent_id": "intent-1",
        "token": "abcd1234",
        "expires_at": 1,
        "action": "apply",
        "pr_number": 7,
        "pipeline": None,
        "folders": [FOLDER],
        "commit_hash": SHA,
        "source_run_id": "e" * 64,
    }
    text = gates.prompt(run, intent, plan, source, advisory, {})
    assert len(text) < COMMENT_LIMIT
    assert "200 removals" in text.splitlines()[0] and "PR #5" in text
    assert fence(text, "text") == ["cf apply confirm abcd1234"] and len(fence(text)) == 1
    left = re.search(r"(\d+) of 200 entries are not shown here", text)
    assert int(left[1]) + len(re.findall(r"^- Remove \d{3}G{250}", text, re.MULTILINE)) == 200


# One comment per change


@pytest.mark.parametrize("action,doing", [("apply", "Applying"), ("destroy", "Destroying")])
def test_one_comment_follows_a_change_to_its_result(host, action, doing):
    h = host
    existing(h)
    number, token = prompted(h, action)
    before = h.comments.last
    confirmed(h, token, action)
    text = shown(h, number)
    assert text.startswith(f"### ⏳ {action.capitalize()} confirmed for `{FOLDER}`")
    assert f"cf {action} confirm" not in text and "Requested by" in text and "Confirmed by" in text
    h.step("submit", folder=FOLDER)
    text = shown(h, number)
    assert text.startswith(f"### ⏳ {doing} `{FOLDER}`") and "Nothing is proven yet" in text
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    for _ in range(2):
        h.step("finish")
    text = shown(h, number)
    assert text.startswith(f"### ✅ {action.capitalize()} complete for `{FOLDER}`")
    assert h.comments.last == before
    (block,) = fence(text)
    assert set(json.loads(block)) == {"intent_id", "confirm_token", "expires_at", "pipeline", "step"}


def test_each_change_keeps_its_own_comment(host):
    h = host
    existing(h)
    first, token = prompted(h)
    h.run("cf apply confirm " + token)
    done = shown(h, first)
    second, token = prompted(h)
    h.run("cf apply confirm " + token)
    assert second != first and shown(h, first) == done and "complete" in shown(h, second)


def test_failed_change_replaces_the_progress_with_the_failure(host, monkeypatch):
    h = host
    existing(h)
    number, token = prompted(h)
    execute = h.stack.execute_change_set

    def roll_back(**kwargs):
        execute(**kwargs)
        h.stack.status, h.runner_exit = "UPDATE_ROLLBACK_COMPLETE", 1

    monkeypatch.setattr(h.stack, "execute_change_set", roll_back)
    before = h.comments.last
    run = h.run("cf apply confirm " + token, "failed")
    text = shown(h, number)
    assert h.comments.last == before and run["result_comment_id"] == number
    assert text.startswith(f"### ❌ Apply failed for `{FOLDER}`") and "private" not in text


@pytest.mark.parametrize("phase", ["grace", "running"])
def test_interrupted_change_never_looks_finished(host, phase):
    h = host
    existing(h)
    number, token = prompted(h)
    confirmed(h, token)
    if phase == "running":
        h.step("submit", folder=FOLDER)
    before = h.comments.last
    for _ in range(2):
        h.step("abort")
    text = shown(h, number)
    assert h.comments.last == before and "✅" not in text and "⏳" not in text
    assert ("Do not resubmit" in text) == (phase == "running")


def test_result_moves_to_a_new_comment_if_the_first_was_deleted(host, monkeypatch):
    h = host
    existing(h)
    number, token = prompted(h)
    reject(monkeypatch, h, "issues/comments/", "PATCH")
    h.run("cf apply confirm " + token)
    assert "Confirm apply" in shown(h, number)
    acknowledged, result = h.comments[-2:]
    assert "Apply confirmed for" in acknowledged and "Apply complete for" in result
    # The machine block belongs to the comment that carried the prompt.
    assert not fence(acknowledged) and not fence(result)


@pytest.mark.parametrize(
    "error", [OSError("lost"), IncompleteRead(b""), ValueError("not JSON"), github.Failure("502")]
)
def test_lost_progress_edit_does_not_send_the_job_twice(host, monkeypatch, error):
    h = host
    existing(h)
    _, token = prompted(h)
    confirmed(h, token)
    reject(monkeypatch, h, "issues/comments/", "PATCH", error)
    for _ in range(2):
        assert h.step("submit", folder=FOLDER) == {"pending": True}
    row = h.db.get("run#" + h.run_id, folder_key(FOLDER))
    assert len(h.requests) == 2 and row["status"] == "running"
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    h.step("finish")
    assert h.db.get("run#" + h.run_id)["status"] == "succeeded"


def test_prompt_from_an_earlier_release_still_works(host):
    h = host
    existing(h)
    number, token = prompted(h)
    issuer = h.db.get("run#" + h.run_id)
    del issuer["change_comment_id"]
    h.db.put(issuer)
    text = shown(h, number)
    h.run("cf apply confirm " + token)
    assert shown(h, number) == text and "Apply complete" in h.comments[-1]


@pytest.mark.parametrize("cause", ["used", "expired", "unapproved", "wrong"])
def test_refused_confirmation_leaves_the_prompt_alone(host, cause):
    h = host
    existing(h)
    number, token = prompted(h)
    if cause == "used":
        h.run("cf apply confirm " + token)
    if cause == "expired":
        h.now += 24 * 3600
    h.approved = cause != "unapproved"
    before, sent = shown(h, number), len(h.requests)
    h.run("cf apply confirm " + ("00000000" if cause == "wrong" else token), "failed")
    assert shown(h, number) == before and len(h.requests) == sent
    assert h.comments.ids[-1] != number and "not started" in "".join(h.comments[-2:])


@pytest.mark.parametrize("active", [True, False])
def test_busy_confirmation_says_nothing_started_and_who_holds_the_folder(host, active):
    h = host
    existing(h)
    number, token = prompted(h)
    before = shown(h, number)
    owner = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.run_id = owner
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    if not active:
        h.step("abort")
    sent = len(h.requests)
    h.run("cf apply confirm " + token, "failed")
    text = h.comments[-1]
    assert text.startswith(f"### ⏸️ Apply not started for `{FOLDER}`. Target busy")
    assert "No change was made. Your confirmation was not used. Nothing was queued." in text
    assert owner in text and "config" not in text.split("<details>")[0]
    assert ("Do not resubmit" in text) != active
    if active:
        assert "(preview from [PR #7]" in text and f"`cf apply {FOLDER}`" in text
    assert shown(h, number) == before and len(h.requests) == sent
    assert "consumer" not in h.db.get("intent#" + token)
    if active:
        row = snapshot("runs", "demo", None)[1]["runs"][0]
        assert (row["busy_action"], row["busy_pr_number"]) == ("plan", 7)


# Folder checks


def test_preview_posts_one_finished_check_for_the_reviewed_commit(host, monkeypatch):
    h = host
    existing(h)
    respond(monkeypatch, h.stack, CHANGES)
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run("cf report " + FOLDER)
    h.run("cf plan --destroy " + FOLDER)
    assert h.statuses == [
        (
            SHA,
            PLAN,
            "success",
            "1 removal, 1 replacement, 1 conditional replacement, 1 update, 1 addition",
        ),
        (SHA, f"openci-cf/destroy-plan/{FOLDER}", "success", "1 resource listed"),
    ]


def test_mixed_preview_has_no_green_check(host, monkeypatch):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    refuse(monkeypatch, h, h.second)
    h.run(f"cf plan {FOLDER},other", "failed")
    states = {name: (state, text) for _, name, state, text in h.statuses}
    assert {state for state, _ in states.values()} == {"failure"} and len(states) == 2
    assert "Another folder did not succeed" in states[PLAN][1]
    assert "private" not in str(states)


def test_oversized_review_is_not_green(host, monkeypatch):
    h = host
    existing(h)
    respond(
        monkeypatch,
        h.stack,
        [
            {
                "Action": "Remove",
                "LogicalResourceId": "R" * 230 + str(n),
                "ResourceType": "AWS::S3::Bucket",
            }
            for n in range(260)
        ],
    )
    h.run("cf plan " + FOLDER, "failed")
    ((_, name, state, _),) = h.statuses
    assert (name, state) == (PLAN, "error")


def test_review_that_github_did_not_confirm_is_not_green(host, monkeypatch):
    h = host
    call = h.github

    def lost(path, body=None, *method):
        if path == "issues/7/comments" and "### " in body["body"]:
            raise OSError("private")
        return call(path, body, *method)

    monkeypatch.setattr(h, "github", lost)
    h.run("cf plan " + FOLDER, "failed")
    assert [item[2] for item in h.statuses] == ["error"]


@pytest.mark.parametrize("sent", [True, False])
def test_interrupted_preview_is_not_green(host, sent):
    h = host
    h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    if sent:
        h.step("submit", folder=FOLDER)
    h.step("abort")
    ((_, name, state, text),) = h.statuses
    assert (name, state) == (PLAN, "error") and ("Do not resubmit" in text) == sent


def test_stale_and_refused_previews_are_red_on_their_own_commit(host):
    h = host
    h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.head = NEXT
    h.step("prepare")
    assert h.statuses[-1][:3] == (SHA, PLAN, "error") and "Head moved" in h.statuses[-1][3]
    h.data = dict(DATA, aws_account_id="12")
    h.run("cf plan " + FOLDER, "failed")
    assert h.statuses[-1][:3] == (NEXT, PLAN, "failure") and "line 1" in h.statuses[-1][3]


def test_busy_preview_does_not_overwrite_the_active_one(host):
    h = host
    first = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.run_id = first
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.run("cf plan " + FOLDER, "failed")
    assert not h.statuses
    h.head = NEXT
    h.run("cf plan " + FOLDER, "failed")
    assert [item[:3] for item in h.statuses] == [(NEXT, PLAN, "error")]


@pytest.mark.parametrize(
    "error,asked", [(github.Refused("no"), 1), (github.Failure("502"), 2), (OSError("private"), 2)]
)
def test_token_without_status_permission_changes_nothing_else(host, monkeypatch, error, asked):
    h = host
    other(h)
    calls = []
    call = h.github

    def refused(path, body=None, *method):
        if path.startswith("statuses/"):
            calls.append(path)
            raise error
        return call(path, body, *method)

    monkeypatch.setattr(h, "github", refused)
    run = h.run(f"cf plan {FOLDER},other")
    assert len(calls) == asked and sorted(run["checks_missing"]) == sorted([FOLDER, "other"])
    assert "did not confirm every commit status" in h.comments[-2]
    assert "### ✅ Preview for 2 folders" in h.comments[-1] and run["review_published"] is True
    h.run("cf apply " + FOLDER)
    assert h.token()


@pytest.mark.parametrize(
    "code,refused", [(401, True), (403, True), (404, True), (422, False), (502, False)]
)
def test_only_a_refusal_speaks_for_the_token(monkeypatch, code, refused):
    class Connection:
        def __init__(self, *args, **kwargs):
            self.status = code

        def request(self, *args):
            pass

        def getresponse(self):
            return self

        def close(self):
            pass

    monkeypatch.setattr(github, "HTTPSConnection", Connection)
    git = github.GitHub({"repo": "org/repo", "github_token": "t"})
    with pytest.raises(github.Failure, match="GitHub request failed") as caught:
        git.request("statuses/" + SHA, {})
    assert isinstance(caught.value, github.Refused) == refused


def test_check_names_are_stable_short_and_distinct():
    assert context("plan", "a/b", ["a/b", "c"]) == "openci-cf/plan/a/b"
    names = {context("plan", name, ["App", "app"]) for name in ("App", "app")}
    assert len({name.casefold() for name in names}) == 2
    longest = "D" * 192
    assert len(context("plan_destroy", longest, [longest, longest.lower()])) <= 255
    row = dict(previewed("a", []), status="failed", reason="R" * 500)
    run = saved("plan", row, status="failed")
    ((_, status),) = checks(run, [row], ["a"], ["a"], 9)
    assert len(status["description"]) == 140 and status["description"].endswith("…")
    assert status["state"] == "failure" and status["target_url"].endswith("#issuecomment-9")


# Skipped notices


def skipped(h, command):
    """Skip a preview while another run holds the folder. Return the holder and the notice."""
    owner = h.accept(h.hook(command))["run_id"]
    h.run_id = owner
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.run(command, "failed")
    assert "Preview skipped" in h.comments[-1]
    return owner, h.comments.ids[-1]


def complete(h, run_id):
    h.run_id = run_id
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    h.step("finish")


def test_result_for_the_same_commit_retires_the_skipped_notice(host):
    h = host
    owner, notice = skipped(h, "cf plan " + FOLDER)
    complete(h, owner)
    text, result = shown(h, notice), h.comments.ids[-1]
    assert "was skipped here, and ran later" in text and f"#issuecomment-{result})" in text
    assert "Target busy" not in text and "Preview for" in h.comments[-1]


def test_only_a_later_result_retires_a_notice_for_a_newer_commit(host):
    h = host
    owner = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.run_id = owner
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.head, h.now = NEXT, 5
    h.run("cf plan " + FOLDER, "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    assert "Preview skipped" in shown(h, notice)
    h.now = 10
    h.run("cf report " + FOLDER)
    assert "Preview skipped" in shown(h, notice)
    h.run("cf plan " + FOLDER)
    assert "ran later" in shown(h, notice)


def test_notice_for_several_folders_waits_for_all_of_them(host):
    h = host
    other(h)
    owner = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.run_id = owner
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.run(f"cf plan {FOLDER},other", "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    assert "Preview skipped" in shown(h, notice)
    h.run("cf plan other")
    assert "ran later" in shown(h, notice)


def test_retired_notice_keeps_the_removed_config_warning(auto):
    h = auto
    h.files.append({"filename": "gone" + CONFIG, "status": "removed"})
    h.settings["targets"]["gone"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/gone")
    owner = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.run_id = owner
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.run(h.push(), "failed")
    notice = h.comments.ids[-1]
    assert "Removing a config never deletes a stack" in shown(h, notice)
    complete(h, owner)
    text = shown(h, notice)
    assert "ran later" in text and "`gone`" in text and "never deletes a stack" in text


def test_notice_edit_that_fails_is_tried_again_by_the_next_result(host, monkeypatch):
    h = host
    owner, notice = skipped(h, "cf plan " + FOLDER)
    with monkeypatch.context() as patch:
        reject(patch, h, f"issues/comments/{notice}", "PATCH")
        complete(h, owner)
    assert h.db.get("run#" + owner)["status"] == "succeeded"
    assert "Preview skipped" in shown(h, notice)
    h.run("cf plan " + FOLDER)
    assert "ran later" in shown(h, notice)


# Errors and blocked changes


def test_every_config_problem_has_a_file_line_and_no_value(host, monkeypatch):
    h = host
    text = (
        "aws_account_id: 'private-1'\naws_default_region: us-east-1\nstack_name: demo\n"
        "capabilities: [private-2]\ntemplate_body: '{}'\nsurprise: private-3\n"
    )
    read = github.GitHub.file
    monkeypatch.setattr(
        github.GitHub,
        "file",
        lambda git, sha, name: text if name.endswith(CONFIG) else read(git, sha, name),
    )
    h.run("cf plan " + FOLDER, "failed")
    posted = h.comments[-1]
    assert f"problems in `{FOLDER}{CONFIG}`" in posted
    for line in ("line 1: Invalid AWS account", "line 4: ", "line 6: "):
        assert line in posted
    assert "private" not in posted and "private" not in str(h.statuses)
    assert (
        f"**Next:** Correct the cause. If it is in this pull request, push the fix. Then comment `cf plan {FOLDER}`."
        in posted
    )


def test_long_config_errors_from_every_folder_fit_one_comment():
    reason = "12 problems in `f/.openci_cf/config.yaml`. " + "; ".join(
        f"line {n}: Invalid parameter name or value" for n in range(10)
    )
    rows = [
        dict(previewed(f"folder-{n:02}/" + "d" * 200, []), status="failed", reason=reason)
        for n in range(20)
    ]
    run = saved("plan", *rows, status="failed")
    assert len(summary(run, rows)) < COMMENT_LIMIT
    assert len(summary(run, rows, compact=True)) < COMMENT_LIMIT


def test_review_only_preview_says_so_first_and_offers_no_command(host):
    h = host
    h.settings["enable_apply"] = False
    h.run("cf plan " + FOLDER)
    text = h.comments[-1]
    assert "**This preview is for review only.**" in text and "`enable_apply`" in text
    assert text.index("review only") < text.index("```diff") and f"cf apply {FOLDER}" not in text
    assert "review only" in usage(h.settings) and "confirm" not in usage(h.settings)
    h.settings["enable_apply"] = True
    assert "cf apply confirm TOKEN" in usage(h.settings)
    h.target["destroy"] = False
    assert "destroy" not in usage(h.settings)
