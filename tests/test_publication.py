"""Where results appear on the pull request: one comment per change, folder checks and old notices."""

import json
import re
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import ACCOUNT, DATA, REGION
from test_hosted import FOLDER, SHA
from test_results import CHANGES, CONFIG, existing, other, previewed, pull, refuse, respond

from openci_cf.console import snapshot
from openci_cf.hosted import gates, github, registry, workflow
from openci_cf.hosted.github import COMMENT_LIMIT
from openci_cf.hosted.ingress import usage
from openci_cf.hosted.registry import Conflict, folder_key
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


def lose_edits(monkeypatch, h, times, *, saved=False, number=None, error=None):
    """Lose the answers to the next edits. GitHub kept the text only if saved."""
    call, left = h.github, [times]

    def lossy(path, body=None, *verb):
        if "PATCH" in verb and left[0] and path.endswith(f"/{number or path.split('/')[-1]}"):
            left[0] -= 1
            if saved:
                call(path, body, *verb)
            raise error or OSError("private")
        return call(path, body, *verb)

    monkeypatch.setattr(h, "github", lossy)
    return left


def through(h, token, lose, when):
    """Confirm an apply and lose edits at one of its three stages. Return the run and its job count."""
    if when == "confirm":
        lose()
    confirmed(h, token)
    if when == "submit":
        lose()
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    if when == "finish":
        lose()
    for _ in range(2):
        h.step("finish")
    return h.db.get("run#" + h.run_id)


STAGES = ["confirm", "submit", "finish"]


@pytest.mark.parametrize("saved_text", [True, False])
@pytest.mark.parametrize("when", STAGES)
def test_one_lost_edit_keeps_the_change_in_one_comment(host, monkeypatch, when, saved_text):
    h = host
    existing(h)
    number, token = prompted(h)
    count, sent = len(h.comments), len(h.requests)
    run = through(h, token, lambda: lose_edits(monkeypatch, h, 1, saved=saved_text), when)
    assert run["status"] == "succeeded" and len(h.requests) == sent + 1
    assert len(h.comments) == count and "replaced_comment_id" not in run
    assert shown(h, number).startswith("### ✅ Apply complete") and len(fence(shown(h, number))) == 1


@pytest.mark.parametrize("saved_text", [True, False])
@pytest.mark.parametrize("when", ["confirm", "finish"])
def test_recovered_comment_points_to_the_result(host, monkeypatch, when, saved_text):
    h = host
    existing(h)
    number, token = prompted(h)
    block, count, sent = fence(shown(h, number)), len(h.comments), len(h.requests)
    run = through(h, token, lambda: lose_edits(monkeypatch, h, 2, saved=saved_text), when)
    assert run["status"] == "succeeded" and len(h.requests) == sent + 1
    assert len(h.comments) == count + 1
    old, result = shown(h, number), h.comments[-1]
    assert old.startswith(
        f"Apply ended · run `{h.run_id}`, status `succeeded`. See the [result comment]("
    )
    assert f"/pull/7#issuecomment-{h.comments.ids[-1]})" in old
    assert "⏳" not in old and "apply confirm" not in old and "changes when" not in old
    # The JSON stays where it was, so a reader never finds it twice.
    assert fence(old) == block and not fence(result)
    assert result.startswith("### ✅ Apply complete") and f"#issuecomment-{number})" in result
    assert sum("### ✅ Apply complete" in text for text in h.comments) == 1


def test_lost_submit_edit_is_followed_by_the_result(host, monkeypatch):
    h = host
    existing(h)
    number, token = prompted(h)
    count = len(h.comments)
    through(h, token, lambda: lose_edits(monkeypatch, h, 2), "submit")
    assert len(h.comments) == count and "Apply complete" in shown(h, number)


@pytest.mark.parametrize("when", ["confirm", "finish"])
def test_deleted_prompt_is_not_asked_for_twice(host, monkeypatch, when):
    h = host
    existing(h)
    number, token = prompted(h)
    gone = github.Refused("GitHub request failed")
    left = []
    run = through(
        h,
        token,
        lambda: left.append(lose_edits(monkeypatch, h, 9, number=number, error=gone)),
        when,
    )
    # One for the update that failed and one for the pointer.
    assert left[0] == [7] and run["status"] == "succeeded"
    assert h.comments[-1].startswith("### ✅ Apply complete")


@pytest.mark.parametrize("when", ["confirm", "finish"])
def test_failed_recovery_is_bounded_and_the_result_says_which_comment_is_old(host, monkeypatch, when):
    h = host
    existing(h)
    number, token = prompted(h)
    sent, left = len(h.requests), []
    run = through(h, token, lambda: left.append(lose_edits(monkeypatch, h, 99, number=number)), when)
    assert run["status"] == "succeeded" and len(h.requests) == sent + 1
    assert left[0] == [95]  # Two tries for the update, two for the pointer, none on a repeated finish.
    assert (
        f"replaces [an earlier one](https://github.com/{h.settings['repo']}/pull/7#issuecomment-{number})"
        in (h.comments[-1])
    )
    assert "it is out of date" in h.comments[-1]


def test_every_replaced_comment_of_a_change_is_corrected(host, monkeypatch):
    h = host
    existing(h)
    number, token = prompted(h)
    left = lose_edits(monkeypatch, h, 2)
    confirmed(h, token)
    progress = h.comments.ids[-1]
    assert progress != number and "Apply confirmed" in h.comments[-1]
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    left[0] = 2
    h.step("finish")
    for old in (number, progress):
        assert shown(h, old).startswith(
            "Apply ended"
        ) and f"#issuecomment-{h.comments.ids[-1]})" in shown(h, old)
    assert [len(fence(shown(h, n))) for n in (number, progress, h.comments.ids[-1])] == [1, 0, 0]


def test_lost_replacement_leaves_the_result_to_the_prompt(host, monkeypatch):
    h = host
    existing(h)
    number, token = prompted(h)
    call = h.github

    def lost(path, body=None, *verb):
        answer = call(path, body, *verb)
        if path == "issues/7/comments" and "Apply confirmed" in body["body"]:
            raise OSError("private")
        return answer

    monkeypatch.setattr(h, "github", lost)
    run = through(h, token, lambda: lose_edits(monkeypatch, h, 2), "confirm")
    assert run["change_comment_id"] == number and "Apply complete" in shown(h, number)


@pytest.mark.parametrize("sent", [True, False])
def test_interrupted_change_corrects_the_prompt_it_could_not_edit(host, monkeypatch, sent):
    h = host
    existing(h)
    number, token = prompted(h)
    lose_edits(monkeypatch, h, 2)
    confirmed(h, token)
    if sent:
        h.step("submit", folder=FOLDER)
    for _ in range(2):
        h.step("abort")
    result, old = h.comments[-1], shown(h, number)
    assert old.startswith("Apply ended") and "status `infrastructure_error`" in old
    assert f"#issuecomment-{h.comments.ids[-1]})" in old and len(fence(old)) == 1
    assert ("Do not resubmit" in result) == sent and "⏳" not in result


@pytest.mark.parametrize("setting", ["repo", "trigger_id"])
def test_changed_registration_corrects_no_replaced_comment(host, monkeypatch, setting):
    h = host
    existing(h)
    number, token = prompted(h)
    lose_edits(monkeypatch, h, 2)
    confirmed(h, token)
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    before = list(h.comments)
    h.settings[setting] = "different/repo" if setting == "repo" else "different"
    h.step("finish")
    assert list(h.comments) == before and "Confirm apply" in shown(h, number)


def test_recovery_never_touches_the_next_prompt(host, monkeypatch):
    h = host
    existing(h)
    _, token = prompted(h)
    through(h, token, lambda: lose_edits(monkeypatch, h, 2), "confirm")
    second, token = prompted(h)
    before = shown(h, second)
    h.step("finish")
    assert shown(h, second) == before and f"cf apply confirm {token}" in before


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
    assert "Confirmation posted by `ci-service`, not accepted" in h.comments[-1]
    assert "Confirmed by" not in h.comments[-1]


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
    assert "No change was made. Your confirmation was not used. It expires at" in text
    assert "Nothing was queued." in text
    assert owner in text and "config" not in text.split("<details>")[0]
    assert ("Do not resubmit" in text) != active
    expires = gates.moment(h.db.get("intent#" + token)["expires_at"])
    assert f"It expires at {expires}, and a newer request or preview can replace it" in text
    if active:
        assert "(preview from [PR #7]" in text and f"`cf apply {FOLDER}`" in text
    assert shown(h, number) == before and len(h.requests) == sent
    assert "consumer" not in h.db.get("intent#" + token)
    if active:
        row = snapshot("runs", "demo", None)[1]["runs"][0]
        assert (row["busy_action"], row["busy_pr_number"]) == ("plan", 7)


def occupy(h, command="cf drift " + FOLDER):
    """Let another run hold the folder."""
    h.run_id = h.accept(h.hook(command))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    return h.run_id


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("gate", ["service", "registration", "config"])
@pytest.mark.parametrize("command", ["apply", "destroy", "confirm"])
def test_busy_change_behind_a_closed_gate_is_review_only(host, command, gate, active):
    h = host
    existing(h)
    action, token = command, None
    if command == "confirm":
        action, token = "apply", prompted(h)[1]
    if gate == "service":
        h.settings["enable_apply"] = False
    elif gate == "registration":
        h.target[action] = False
    else:
        h.data = dict(h.data, **{action: {"allow": False}})
    occupy(h)
    if not active:
        h.step("abort")
    sent = len(h.requests)
    h.run(f"cf apply confirm {token}" if token else f"cf {action} {FOLDER}", "failed")
    text = h.comments[-1]
    reason = {
        "service": "`enable_apply`",
        "registration": f"registration does not allow {action}",
        "config": f"(`{action}.allow`)",
    }[gate]
    assert f"**For review only.** {action.capitalize()} is blocked." in text and reason in text
    assert f"`cf {action} " not in text
    assert len(h.requests) == sent and "Target busy" in text
    assert ("Do not resubmit" in text) != active
    if token:
        assert h.db.get("intent#" + token)["used"] is False


def test_busy_change_with_only_the_other_gate_closed_is_still_offered(host):
    h = host
    existing(h)
    h.target["destroy"] = False
    occupy(h)
    h.run("cf apply " + FOLDER, "failed")
    assert f"`cf apply {FOLDER}`" in h.comments[-1] and "review only" not in h.comments[-1]


def test_busy_pipeline_step_names_a_closed_later_step(host):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    h.pipeline = {"steps": [{"folder": FOLDER}, {"folder": "other"}]}
    h.settings["targets"]["other"]["apply"] = False
    occupy(h)
    h.run("cf apply pipeline demo step 1", "failed")
    assert "does not allow apply for `other`" in h.comments[-1]
    assert "cf apply pipeline" not in h.comments[-1]


@pytest.fixture
def stepped(host):
    """A pipeline of two folders. Return a function that gives the folder of a step."""
    other(host)
    existing(host, host.stack, host.second)
    host.pipeline = {"steps": [{"folder": FOLDER}, {"folder": "other"}]}
    return lambda action, step: [FOLDER, "other"][step - 1 if action == "apply" else 2 - step]


def pipeline_commands(action):
    preview = f"cf plan {'--destroy ' if action == 'destroy' else ''}pipeline demo"
    return preview, f"cf {action} pipeline demo step "


@pytest.mark.parametrize("closed", [True, False])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_busy_step_never_skips_a_missing_earlier_step(host, stepped, action, closed):
    h, first = host, stepped(action, 1)
    preview, change = pipeline_commands(action)
    if closed:
        h.settings["targets"][first][action] = False
    owner = occupy(h)
    h.run(change + "2", "failed")
    text = h.comments[-1]
    assert "Target busy" in text and change not in text and f"`{preview}`" in text
    blocked = f"does not allow {action} for `{first}`"
    assert (blocked in text) == closed
    assert ("says whether the change can be requested" in text) != closed
    # The advice works. The preview names the steps that are open.
    complete(h, owner)
    h.run(preview)
    guide = h.comments[-1]
    if closed:
        assert "Steps 1 to 1 are for review only." in guide and f"{change}1`" not in guide
    else:
        assert f"Start with `{change}1`" in guide
        h.run(change + "1")
        assert h.token()


@pytest.mark.parametrize("state", ["complete", "changed", "last gate closed", "another change"])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_busy_step_is_offered_only_after_proven_steps(host, stepped, action, state):
    h, last = host, stepped(action, 2)
    preview, change = pipeline_commands(action)
    h.run(preview)
    h.run(change + "1")
    h.run(f"cf {action} confirm {h.token()}")
    h.now += 2
    if state == "changed":
        h.data = dict(h.data, outputs=[])
    if state == "last gate closed":
        h.settings["targets"][last][action] = False
    if state == "another change":
        h.run(preview)
        h.run(change + "2")
        h.run_id = h.accept(h.hook(f"cf {action} confirm {h.token()}"))["run_id"]
        h.step("prepare")
        owner = h.run_id
    else:
        h.run_id = owner = h.accept(h.hook("cf drift " + last))["run_id"]
        h.step("prepare")
    h.run(change + "2", "failed")
    text = h.comments[-1]
    assert f"was in use by run `{owner}`" in text and f"`{preview}`" in text
    assert (f"request the change with `{change}2`" in text) == (state == "complete")
    assert ("For review only" in text) == (state == "last gate closed")
    if state != "complete":
        assert change not in text


def test_busy_destroy_step_waits_for_a_preview_that_recreates_the_stack(host, stepped):
    """A preview of a deleted stack starts a new one, so the completed step no longer counts."""
    h, first = host, stepped("destroy", 1)
    h.target.pop("stack_id")
    h.settings["targets"]["other"].pop("stack_id")
    h.stack.status = h.second.status = None
    h.run("cf plan pipeline demo")
    for step in (1, 2):
        h.run(f"cf apply pipeline demo step {step}")
        h.run(f"cf apply confirm {h.token()}")
        h.now += 2
        h.run("cf plan pipeline demo")
    preview, change = pipeline_commands("destroy")
    h.run(preview)
    h.run(change + "1")
    h.run(f"cf destroy confirm {h.token()}")
    h.now += 2
    h.second.status = None
    h.run_id = owner = h.accept(h.hook("cf plan " + first))["run_id"]
    h.step("prepare")
    h.step("submit", folder=first)
    h.run(change + "2", "failed")
    text = h.comments[-1]
    assert f"was in use by run `{owner}`" in text and f"`{preview}`" in text and change not in text
    h.run_id = owner
    h.engine(h.requests[-1])
    h.step("poll", folder=first)
    h.step("finish")
    h.run(preview)
    h.run(change + "2", "failed")
    assert f"No current checkpoint for `{first}`" in h.comments[-1]


def test_busy_change_with_an_unreadable_config_offers_only_a_preview(host, monkeypatch):
    h = host
    existing(h)
    occupy(h)
    h.data = dict(h.data, aws_account_id="12")
    h.run("cf apply " + FOLDER, "failed")
    assert (
        "`cf apply" not in h.comments[-1]
        and "says whether the change can be requested" in h.comments[-1]
    )


def test_busy_expired_confirmation_promises_nothing(host):
    h = host
    existing(h)
    _, token = prompted(h)
    expires = h.db.get("intent#" + token)["expires_at"]
    h.now += 900
    occupy(h)
    h.run("cf apply confirm " + token, "failed")
    text = h.comments[-1]
    assert f"It expired at {gates.moment(expires)}." in text and "It expires at" not in text
    assert f"`cf apply {FOLDER}`" in text and not h.db.get("intent#" + token)["used"]


def test_confirmation_used_between_two_reads_is_called_used(host, monkeypatch):
    h = host
    existing(h)
    _, token = prompted(h)
    second = h.accept(h.hook("cf apply confirm " + token))["run_id"]
    select, owners = gates.selection, []

    def overtaken(git, run, intent=None):
        if run["run_id"] == second and not owners:
            owners.append(None)
            confirmed(h, token)
            owners[0] = h.run_id
        return select(git, run, intent)

    monkeypatch.setattr(gates, "selection", overtaken)
    workflow.handler({"run_id": second, "phase": "prepare"}, None)
    text = h.comments[-1]
    assert f"already used by run `{owners[0]}`" in text and "was not used" not in text
    assert "expires at" not in text and "`cf apply" not in text and "No change was made" not in text


@pytest.mark.parametrize("command", ["cf apply ", "cf plan "])
def test_busy_reply_never_vouches_for_a_replaced_confirmation(host, command):
    h = host
    existing(h)
    _, token = prompted(h)
    h.run(command + FOLDER)
    owner = occupy(h)
    h.run("cf apply confirm " + token, "failed")
    text = h.comments[-1]
    assert "Your confirmation was not used. It expires at" in text
    assert "a newer request or preview can replace it" in text
    assert "works" not in text and "if that run leaves" not in text
    complete(h, owner)
    sent = len(h.requests)
    h.run("cf apply confirm " + token, "failed")
    assert "superseded" in h.comments[-1] and len(h.requests) == sent
    assert h.db.get("intent#" + token)["used"] is False


# What a change that never started keeps


@pytest.mark.parametrize("stop", ["submit", "abort", "finalize"])
@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_change_stopped_in_grace_keeps_what_was_approved(host, monkeypatch, action, stop):
    h = host
    existing(h)
    respond(monkeypatch, h.stack, CHANGES)
    number, token = prompted(h, action)
    block, before = fence(shown(h, number)), snapshot("runs", "demo", None)[1]["runs"]
    confirmed(h, token, action)
    sent = len(h.requests)
    if stop == "submit":
        h.approved = False
        assert h.step("submit", folder=FOLDER) == {"pending": False}
        h.step("finish")
    else:
        h.step(stop)
    text, rows = shown(h, number), snapshot("runs", "demo", None)[1]["runs"]
    row = next(r for r in rows if r["run_id"] == h.run_id)
    source = next(r for r in before if r["run_id"] == row["source_run_id"])
    listed = "changes" if action == "apply" else "resources"
    assert row[listed] == source[listed] and row["not_started"] is True
    for key in ("account", "region", "name", "operation"):
        assert row[key] == source[key]
    assert row["arn"] == source["stack_id"] and "stack_status" not in row and "execution_id" not in row
    assert (row["requester"], row["actor"]) == ("ci-service", "ci-service")
    assert len(h.requests) == sent and "owner" not in h.db.get("stack#" + h.target["identity"])
    for hidden in (token, "private", "intent_id", "artifact_pin"):
        assert hidden not in str(row)
    if stop == "finalize":  # It has no GitHub access.
        return
    assert text.startswith(f"### ❌ {action.capitalize()} not started for `{FOLDER}`")
    assert f"Account `{ACCOUNT}` · Region `{REGION}` · Stack `example`" in text
    assert "No engine job started, so this run changed nothing. The approved" in text
    assert "CloudFormation reported" not in text and fence(text) == block
    assert f"recorded stack `{source['stack_id']}`" in text and source["run_id"] in text
    if action == "apply":
        assert (
            "listed 1 removal, 1 replacement, 1 conditional replacement, 1 update, 1 addition." in text
        )
        assert "Approved removals and replacements" in text and "- Remove Gone" in text
    else:
        assert "inventory listed 1 resource." in text and "Inventory at approval" in text


@pytest.mark.parametrize("fault", ["changed", "missing", "consumer"])
def test_only_the_exact_approved_preview_is_kept(host, monkeypatch, fault):
    h = host
    existing(h)
    number, token = prompted(h)
    confirmed(h, token)
    source = h.db.get("run#" + h.db.get("run#" + h.run_id)["source_run_id"], folder_key(FOLDER))
    intent = h.db.get("intent#" + token)
    if fault == "changed":
        source["plan"]["changes"][0]["LogicalResourceId"] = "Different"
        h.db.put(source)
    elif fault == "missing":
        h.db.table.delete_item(Key={"pk": source["pk"], "sk": source["sk"]})
    else:
        h.db.put(dict(intent, consumer="0" * 64))
    h.step("abort")
    row = h.db.get("run#" + h.run_id, folder_key(FOLDER))
    assert "approved" not in row and row["status"] == "infrastructure_error"
    assert "Apply not started" in shown(h, number) and "The approved" not in shown(h, number)
    assert "owner" not in h.db.get("stack#" + h.target["identity"])


def test_replacement_comment_promises_no_later_edit(host, monkeypatch):
    """GitHub can save the new comment and lose the answer. Nothing can edit it then."""
    h = host
    existing(h)
    number, token = prompted(h)
    call = h.github

    def lost(path, body=None, *verb):
        answer = call(path, body, *verb)
        if path == "issues/7/comments" and "Apply confirmed" in body["body"]:
            raise OSError("private")
        return answer

    monkeypatch.setattr(h, "github", lost)
    run = through(h, token, lambda: lose_edits(monkeypatch, h, 2), "confirm")
    copy = h.comments[-1]
    assert "Apply confirmed" in copy and "This comment changes" not in copy
    assert "The result appears here or in another comment for the same run." in copy
    assert run["run_id"] in copy and run["run_id"] in shown(h, number)


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_missing_step_is_not_suggested_when_a_later_step_blocks_it(host, action):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    h.pipeline = {"steps": [{"folder": FOLDER}, {"folder": "other"}]}
    first, last = (FOLDER, "other") if action == "apply" else ("other", FOLDER)
    h.settings["targets"][last][action] = False
    h.run(f"cf plan {'--destroy ' if action == 'destroy' else ''}pipeline demo")
    command, sent = f"cf {action} pipeline demo step ", len(h.requests)
    h.run(command + "2", "failed")
    text = h.comments[-1]
    assert f"Step 1 is blocked. The service's registration does not allow {action} for `{last}`" in text
    assert command not in text and f"No current checkpoint for `{first}`" in text
    h.run(command + "1", "failed")
    assert f"does not allow {action} for `{last}`" in h.comments[-1] and len(h.requests) == sent


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_missing_step_is_suggested_in_an_order_that_works(host, action):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    h.pipeline = {"steps": [{"folder": FOLDER}, {"folder": "other"}]}
    preview = f"cf plan {'--destroy ' if action == 'destroy' else ''}"
    command = f"cf {action} pipeline demo step "
    h.run(preview + "pipeline demo")
    h.run(command + "2", "failed")
    assert f"then review and complete `{command}1` first" in h.comments[-1]
    # Previewing the first step alone replaces the pipeline's preview of it.
    h.run(preview + (FOLDER if action == "apply" else "other"))
    h.run(command + "2", "failed")
    text = h.comments[-1]
    assert f"preview again with `{preview}pipeline demo`, review it and complete `{command}1`" in text
    h.run(preview + "pipeline demo")
    h.run(command + "1")
    assert h.token()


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


@pytest.mark.parametrize("phase", ["finalize", "abort"])
def test_stopped_holder_leaves_no_green_check(host, phase):
    h = host
    existing(h)
    h.run("cf plan " + FOLDER)
    assert h.statuses[-1][2] == "success"
    occupy(h, "cf plan " + FOLDER)
    h.step(phase)
    h.run("cf plan " + FOLDER, "failed")
    assert h.statuses[-1][:3] == (SHA, PLAN, "error")
    assert "Do not resubmit" in h.statuses[-1][3] and "unresolved" in h.statuses[-1][3]


def test_holder_that_finishes_first_keeps_its_green_check(host, monkeypatch):
    h = host
    existing(h)
    owner = occupy(h, "cf plan " + FOLDER)
    second = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    publish, overtaken = workflow.publish_checks, []

    def late(db, git, run, rows):
        if run["run_id"] == second and not overtaken:
            overtaken.append(True)
            complete(h, owner)
        publish(db, git, run, rows)

    monkeypatch.setattr(workflow, "publish_checks", late)
    workflow.handler({"run_id": second, "phase": "prepare"}, None)
    assert overtaken and [item[2] for item in h.statuses] == ["success"]


def two_holders(h, *commands):
    """Let a run of its own hold each of two folders. Return the folders in lock order and the runs."""
    other(h)
    existing(h, h.stack, h.second)
    names = sorted([FOLDER, "other"], key=lambda name: h.settings["targets"][name]["identity"])
    return names, [polled(h, name, command) for name, command in zip(names, commands, strict=True)]


def last_checks(h, sha=SHA):
    """Return the state that GitHub shows at the end for each check of a commit."""
    return {name.removeprefix("openci-cf/"): state for at, name, state, _ in h.statuses if at == sha}


def while_skipping(h, monkeypatch, command, moment, act):
    """Skip a preview. Act before its checks, while GitHub receives the first one, or after it ended."""
    h.run_id = pending = h.accept(h.hook(command))["run_id"]
    publish, done = workflow.publish_checks, []

    def once():
        if not done:
            done.append(True)
            act()
            h.run_id = pending

    def late(db, git, run, rows):
        if moment == "before" and run["run_id"] == pending:
            once()
        publish(db, git, run, rows)

    monkeypatch.setattr(workflow, "publish_checks", late)
    if moment == "during":
        call = h.github

        def interrupted(path, body=None, *verb):
            if path.startswith("statuses/") and h.run_id == pending:
                once()
            return call(path, body, *verb)

        monkeypatch.setattr(h, "github", interrupted)
    h.step("prepare")
    if moment == "after":
        once()
    assert done
    return h.db.get("run#" + pending)


def end(h, run_id, phase="finish"):
    h.run_id = run_id
    h.step(phase)


@pytest.mark.parametrize("early", [0, 1, 2])
@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
def test_each_holder_keeps_its_own_check(host, monkeypatch, order, early):
    """The skipped preview names one busy folder. The holder of the other one reports as well."""
    h = host
    names, runs = two_holders(h, "cf plan ", "cf plan ")
    ordered = [runs[n] for n in order]

    def act():
        for run_id in ordered[:early]:
            end(h, run_id)

    run = while_skipping(h, monkeypatch, "cf plan " + ",".join(names), "before", act)
    for run_id in ordered[early:]:
        end(h, run_id)
    assert run["target_holders"] == dict(zip(names, runs, strict=True))
    assert [item[2] for item in h.statuses] == ["success"] * 2
    text = shown(h, run["result_comment_id"])
    assert "ran later" in text and "checks_missing" not in run


@pytest.mark.parametrize("moment", ["before", "during", "after"])
@pytest.mark.parametrize("first", ["cf drift ", "cf plan --destroy "])
def test_folder_without_a_matching_holder_stays_red(host, monkeypatch, moment, first):
    h = host
    names, runs = two_holders(h, first, "cf plan ")
    h.statuses.append((SHA, "openci-cf/plan/" + names[0], "success", "an older preview"))
    command = "cf plan " + ",".join(names)
    while_skipping(h, monkeypatch, command, moment, lambda: end(h, runs[1]))
    found = last_checks(h)
    assert found["plan/" + names[0]] == "error" and found["plan/" + names[1]] == "success"
    sent = [item[2] for item in h.statuses if item[1] == "openci-cf/plan/" + names[1]]
    assert sent == ["success"]


@pytest.mark.parametrize("second", ["drift", "destroy preview", "other commit", "other pull request"])
def test_second_holder_that_reports_something_else_is_not_trusted(host, monkeypatch, second):
    h = host
    command = {"drift": "cf drift ", "destroy preview": "cf plan --destroy "}.get(second, "cf plan ")
    names, runs = two_holders(h, "cf plan ", command)
    row = h.db.get("run#" + runs[1])
    if second == "other commit":
        h.db.put(dict(row, commit_hash=NEXT))
    if second == "other pull request":
        h.db.put(dict(row, notification_target=dict(row["notification_target"], pr_number=8)))
    h.statuses.append((SHA, "openci-cf/plan/" + names[1], "success", "an older preview"))
    h.run("cf plan " + ",".join(names), "failed")
    assert last_checks(h) == {"plan/" + names[1]: "error"}


@pytest.mark.parametrize("when", ["before the skip", "during the skip"])
@pytest.mark.parametrize("held", [0, 1])
def test_stopped_holder_of_one_folder_leaves_no_green_check(host, monkeypatch, when, held):
    """Its job may still run. The other holder's folder is not affected."""
    h = host
    names, _ = two_holders(h, "cf plan ", "cf plan ")
    for name in names:
        h.run_id = h.db.get("stack#" + h.settings["targets"][name]["identity"])["owner"]
        h.step("finish")
    runs = []
    for name in names:
        h.run_id = h.accept(h.hook("cf plan " + name))["run_id"]
        h.step("prepare")
        h.step("submit", folder=name)
        runs.append(h.run_id)
    assert set(last_checks(h).values()) == {"success"}
    h.statuses.clear()
    command = "cf plan " + ",".join(names)
    if when == "before the skip":
        end(h, runs[held], "finalize")
        h.run(command, "failed")
    else:
        while_skipping(h, monkeypatch, command, "before", lambda: end(h, runs[held], "finalize"))
    assert last_checks(h) == {"plan/" + names[held]: "error"}


def test_later_unresolved_preview_ends_the_trust_in_the_holder(host, monkeypatch):
    """The holder's check is green, but a later preview of the folder was stopped and reported nothing."""
    h = host
    names, runs = two_holders(h, "cf drift ", "cf plan ")

    def act():
        end(h, runs[1])
        h.run_id = h.accept(h.hook("cf plan " + names[1]))["run_id"]
        h.step("prepare")
        h.step("submit", folder=names[1])
        h.step("finalize")

    while_skipping(h, monkeypatch, "cf plan " + ",".join(names), "before", act)
    assert set(last_checks(h).values()) == {"error"}


def test_folder_that_the_holder_already_freed_keeps_its_green_check(host, monkeypatch):
    """The holder lets go of its folders one by one, so a new request can take the first of them."""
    h = host
    other(h)
    existing(h, h.stack, h.second)
    names = sorted([FOLDER, "other"], key=lambda name: h.settings["targets"][name]["identity"])
    put, skips = registry.Registry.put, []

    def freeing(db, row, **kwargs):
        put(db, row, **kwargs)
        if row["pk"].startswith("stack#") and "owner" not in row and not skips:
            owner = h.run_id
            skips.append(None)
            skips[0] = h.run("cf plan " + ",".join(names), "failed")
            h.run_id = owner

    command = "cf plan " + ",".join(names)
    h.run_id = h.accept(h.hook(command))["run_id"]
    for folder in h.step("prepare")["folders"]:
        h.step("submit", folder=folder)
        h.engine(h.requests[-1])
        h.step("poll", folder=folder)
    monkeypatch.setattr(registry.Registry, "put", freeing)
    h.step("finish")
    assert len(skips[0]["target_holders"]) == 1
    assert [item[2] for item in h.statuses] == ["success"] * 2


def during(h, monkeypatch, state, act):
    """Act once while GitHub receives the first check of this state from the current run."""
    call, done = h.github, []

    def interrupted(path, body=None, *method):
        if path.startswith("statuses/") and body["state"] == state and not done:
            done.append(h.run_id)
            act()
            h.run_id = done[0]
        return call(path, body, *method)

    monkeypatch.setattr(h, "github", interrupted)
    return done


@pytest.mark.parametrize("folders", [[FOLDER], [FOLDER, "other"]])
def test_newer_preview_waits_until_the_checks_are_sent(host, monkeypatch, folders):
    """Without the lock, an older success could arrive after a newer unresolved result."""
    h = host
    other(h)
    existing(h, h.stack, h.second)
    last, replies = folders[-1], []

    def newer():
        h.run("cf plan " + last, "failed")
        replies.append(h.comments[-1])

    during(h, monkeypatch, "success", newer)
    first = h.run("cf plan " + ",".join(folders))
    assert [item[2] for item in h.statuses] == ["success"] * len(folders)
    # The holder is about to finish. Its reply must not ask for a recovery.
    assert "was in use by" in replies[0] and "Do not resubmit" not in replies[0]
    assert all("Target busy" not in text for text in h.comments)
    assert "owner" not in h.db.get("stack#" + h.settings["targets"][last]["identity"])
    assert h.db.get("run#" + first["run_id"])["status"] == "succeeded"
    h.invalid_ack = True
    h.run("cf plan " + last, "infrastructure_error")
    assert h.statuses[-1][1:3] == ("openci-cf/plan/" + last, "error")


@pytest.mark.parametrize("phase", ["finalize", "abort"])
def test_stopped_preview_sends_no_late_success(host, monkeypatch, phase):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    h.run_id = h.accept(h.hook(f"cf plan {FOLDER},other"))["run_id"]
    for folder in h.step("prepare")["folders"]:
        h.step("submit", folder=folder)
        h.engine(h.requests[-1])
        h.step("poll", folder=folder)

    def stopped():
        h.step(phase)
        h.invalid_ack = True
        h.run("cf plan other", "infrastructure_error")

    during(h, monkeypatch, "success", stopped)
    with pytest.raises(RuntimeError):
        h.step("finish")
    assert h.statuses[-2][1:3] == ("openci-cf/plan/other", "error")
    assert h.statuses[-1][1:3] == (PLAN, "success")  # Already on its way when the run was stopped.


@pytest.mark.parametrize("error", [OSError("private"), github.Refused("no")])
def test_failed_checks_still_free_the_folders(host, monkeypatch, error):
    h = host
    other(h)
    call = h.github

    def refused(path, body=None, *method):
        if path.startswith("statuses/"):
            raise error
        return call(path, body, *method)

    monkeypatch.setattr(h, "github", refused)
    run = h.run(f"cf plan {FOLDER},other")
    assert sorted(run["checks_missing"]) == sorted([FOLDER, "other"])
    for name in (FOLDER, "other"):
        assert "owner" not in h.db.get("stack#" + h.settings["targets"][name]["identity"])


class Countdown:
    """The part of the Lambda context that the controller reads."""

    def __init__(self, seconds):
        self.seconds = seconds

    def get_remaining_time_in_millis(self):
        return self.seconds * 1000


def twenty(h, monkeypatch, scenario):
    """Publish a green check, then prepare a request for 20 folders with the green one last."""
    existing(h)
    names = [f"f{n}" for n in range(19)]
    for name in names:
        identity = f"{ACCOUNT}/{REGION}/{name}"
        h.settings["targets"][name] = {"apply": False, "destroy": False, "identity": identity}
    read = github.GitHub.file

    def config(git, sha, path):
        name = path.split("/")[0]
        if name in names:
            return json.dumps(dict(h.data, stack_name=name, timeout=900 if scenario == "busy" else 5))
        return read(git, sha, path)

    monkeypatch.setattr(github.GitHub, "file", config)
    h.run("cf plan " + FOLDER)
    assert h.statuses.pop()[1:3] == (PLAN, "success")
    owner = occupy(h) if scenario == "busy" else None
    h.invalid_ack = scenario == "unresolved"
    return owner, "cf plan " + ",".join([*names, FOLDER])


@pytest.mark.parametrize("scenario", ["busy", "mixed", "unresolved"])
def test_slow_answers_do_not_cut_off_the_last_checks(host, monkeypatch, scenario):
    h = host
    owner, command = twenty(h, monkeypatch, scenario)
    now, call = ticking(monkeypatch), h.github

    def slow(path, body=None, *verb):
        now[0] += 4 if path.startswith("statuses/") else 0
        return call(path, body, *verb)

    monkeypatch.setattr(h, "github", slow)
    run = h.run(command, "infrastructure_error" if scenario == "unresolved" else "failed")
    assert now == [80] and len(h.statuses) == 20 and "checks_missing" not in run
    last = [state for _, name, state, _ in h.statuses if name == PLAN]
    assert last == ["failure" if scenario == "mixed" else "error"]
    kept = {"busy": owner, "mixed": None, "unresolved": run["run_id"]}[scenario]
    assert h.db.get("stack#" + h.target["identity"]).get("owner") == kept


def test_checks_stop_in_time_to_end_the_run(host, monkeypatch):
    """The time that Lambda gives counts. The reply does not blame the token."""
    h = host
    other(h)
    left, call = Countdown(300), h.github

    def slow(path, body=None, *verb):
        if path.startswith("statuses/"):
            left.seconds -= 250
        return call(path, body, *verb)

    monkeypatch.setattr(h, "github", slow)
    monkeypatch.setattr(
        h,
        "step",
        lambda name, **extra: workflow.handler(dict(run_id=h.run_id, phase=name, **extra), left),
    )
    run = h.run(f"cf plan {FOLDER},other")
    assert run["checks_missing"] == ["other"] and run["checks_causes"] == ["no_time"]
    assert len(h.statuses) == 1 and run["review_published"] is True
    reply = h.comments[-2]
    assert "ran out of time" in reply and "an earlier one can still show" in reply
    assert "token" not in reply and "did not confirm" not in reply
    for name in (FOLDER, "other"):
        assert "owner" not in h.db.get("stack#" + h.settings["targets"][name]["identity"])


def test_time_limit_matches_the_deployed_controller():
    template = Path("infra/hosted.yaml").read_text()
    controller = template.split("  Controller:\n")[1].split("  WorkflowRole:\n")[0]
    assert f"Timeout: {github.CONTROLLER_SECONDS}\n" in controller


def test_lost_final_write_replaces_the_success_it_had_sent(host, monkeypatch):
    h = host
    existing(h)
    put, lost = h.db.__class__.put, []

    def broken(db, row, **kwargs):
        if row.get("review_published") and row["status"] == "succeeded" and not lost:
            lost.append(True)
            raise Conflict
        return put(db, row, **kwargs)

    monkeypatch.setattr(h.db.__class__, "put", broken)
    with pytest.raises(RuntimeError):
        h.run("cf plan " + FOLDER)
    assert h.statuses[-1][2] == "success"
    h.step("abort")
    assert h.statuses[-1][:3] == (SHA, PLAN, "error")
    assert "owner" not in h.db.get("stack#" + h.target["identity"])
    h.run("cf apply " + FOLDER, "failed")
    assert "No current PR plan" in h.comments[-1]


@pytest.mark.parametrize("cause", ["busy", "interrupted"])
def test_late_error_leaves_a_newer_success_alone(host, monkeypatch, cause):
    """A run without the lock can only report a failure, and only if no later run took the folder."""
    h = host
    existing(h)
    if cause == "busy":
        owner = occupy(h)
        h.run_id = older = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    else:
        older = occupy(h, "cf plan " + FOLDER)
        h.engine(h.requests[-1])
        h.step("poll", folder=FOLDER)
    publish, newer = workflow.publish_checks, []

    def late(db, git, run, rows):
        if run["run_id"] == older and not newer:
            newer.append(True)
            if cause == "busy":
                complete(h, owner)
            h.run("cf plan " + FOLDER)
            h.run_id = older
        publish(db, git, run, rows)

    monkeypatch.setattr(workflow, "publish_checks", late)
    h.step("prepare" if cause == "busy" else "abort")
    assert newer and [item[2] for item in h.statuses] == ["success"]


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
    assert ("token" in h.comments[-2]) == isinstance(error, github.Refused)
    assert "ran out of time" not in h.comments[-2]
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


def test_every_skipped_notice_gets_the_result(host):
    h = host
    existing(h)
    owner, notices = occupy(h, "cf plan " + FOLDER), []
    for _ in range(25):
        h.run("cf plan " + FOLDER, "failed")
        notices.append(h.comments.ids[-1])
    complete(h, owner)
    result = f"#issuecomment-{h.comments.ids[-1]})"
    assert all("ran later" in shown(h, n) and result in shown(h, n) for n in notices)
    row = h.db.get(workflow.notice_key(h.db.get("run#" + owner)))
    assert row["skipped"] == []


def test_full_notice_record_closes_the_oldest_one(host, monkeypatch):
    monkeypatch.setattr(workflow, "NOTICES_KEPT", 3)
    h = host
    existing(h)
    owner, notices = occupy(h, "cf plan " + FOLDER), []
    for _ in range(5):
        h.run("cf plan " + FOLDER, "failed")
        notices.append(h.comments.ids[-1])
    row = h.db.get(workflow.notice_key(h.db.get("run#" + owner)))
    assert len(row["skipped"]) == 3
    for number in notices[:2]:
        assert "no longer updated" in shown(h, number) and "Target busy" not in shown(h, number)
    complete(h, owner)
    assert all("ran later" in shown(h, number) for number in notices[2:])


def test_notice_saved_at_the_same_time_as_another_is_kept(host, monkeypatch):
    h = host
    existing(h)
    owner = occupy(h, "cf plan " + FOLDER)
    put, conflicts = h.db.__class__.put, [2]

    def contested(db, row, **kwargs):
        if row["pk"].startswith("notice#") and conflicts[0]:
            conflicts[0] -= 1
            raise Conflict
        return put(db, row, **kwargs)

    monkeypatch.setattr(h.db.__class__, "put", contested)
    h.run("cf plan " + FOLDER, "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    assert conflicts == [0] and "ran later" in shown(h, notice)


def test_slow_notices_are_left_for_the_next_result(host, monkeypatch):
    h = host
    existing(h)
    owner, notices = occupy(h, "cf plan " + FOLDER), []
    for _ in range(3):
        h.run("cf plan " + FOLDER, "failed")
        notices.append(h.comments.ids[-1])
    edit = github.GitHub.edit

    now = ticking(monkeypatch)

    def slow(git, number, text):
        now[0] += 400 if number in notices else 0
        if number == notices[0] and h.run_id == owner:
            raise OSError("private")
        return edit(git, number, text)

    monkeypatch.setattr(github.GitHub, "edit", slow)
    complete(h, owner)
    assert ["ran later" in shown(h, n) for n in notices] == [False] * 3
    for done in ([False, True, False], [False, True, True], [True] * 3):
        # A comment that refused an edit cannot keep the others waiting.
        h.run("cf plan " + FOLDER)
        assert ["ran later" in shown(h, n) for n in notices] == done


@pytest.mark.parametrize("folders", [[FOLDER], [FOLDER, "other"]])
def test_results_that_end_together_retire_the_notice(host, monkeypatch, folders):
    """Each result saves its part. The later write sees both and edits the notice."""
    h = host
    other(h)
    existing(h, h.stack, h.second)
    owner = occupy(h)
    h.run("cf plan " + ",".join(folders), "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    runs = [polled(h, name) for name in folders]
    if len(runs) > 1:

        def second():
            h.run_id = runs[1]
            h.step("finish")

        before_notice_write(h, monkeypatch, runs[0], second)
    h.run_id = runs[0]
    h.step("finish")
    text = shown(h, notice)
    assert "ran later" in text and "Target busy" not in text
    found = [h.db.get("run#" + run)["result_comment_id"] for run in runs]
    assert all(f"#issuecomment-{number})" in text for number in found) and len(set(found)) == len(runs)
    row = h.db.get(workflow.notice_key(h.db.get("run#" + runs[0])))
    assert row["skipped"] == []


@pytest.mark.parametrize("moment", ["before the reply", "before the save"])
def test_result_that_overtakes_the_notice_still_retires_it(host, monkeypatch, moment):
    """The result comes from another run than the one that held the folder, and never reached AWS."""
    h = host
    existing(h)
    owner = occupy(h)
    pending = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    valid, done = h.data, []

    def overtake():
        complete(h, owner)
        h.data = dict(valid, timeout=5)
        done.append(h.run("cf plan " + FOLDER, "failed")["result_comment_id"])

    if moment == "before the save":
        before_notice_write(h, monkeypatch, pending, overtake)
    else:
        call = h.github

        def reply(path, body=None, *verb):
            if path == "issues/7/comments" and "Target busy" in body["body"] and not done:
                overtake()
                h.run_id = pending
            return call(path, body, *verb)

        monkeypatch.setattr(h, "github", reply)
    h.run_id = pending
    h.step("prepare")
    notice = h.db.get("run#" + pending)["result_comment_id"]
    assert done and f"#issuecomment-{done[0]})" in shown(h, notice)
    assert "Target busy" not in shown(h, notice)


def test_result_from_before_the_skip_does_not_retire_a_notice(host):
    h = host
    existing(h)
    h.run("cf plan " + FOLDER)
    owner = occupy(h)
    h.run("cf plan " + FOLDER, "failed")
    notice = h.comments.ids[-1]
    assert "Target busy" in shown(h, notice)
    complete(h, owner)
    assert "Target busy" in shown(h, notice)
    h.run("cf plan " + FOLDER)
    assert "ran later" in shown(h, notice)


def test_notice_survives_many_other_writers(host, monkeypatch):
    h = host
    existing(h)
    command = "cf plan " + FOLDER
    owner = occupy(h, command)
    first, put, others = h.accept(h.hook(command))["run_id"], registry.Registry.put, []

    def contested(db, row, **kwargs):
        if h.run_id == first and row["pk"].startswith("notice#") and len(others) < 12:
            others.append(h.run(command, "failed")["run_id"])
            h.run_id = first
        return put(db, row, **kwargs)

    monkeypatch.setattr(registry.Registry, "put", contested)
    h.run_id = first
    h.step("prepare")
    complete(h, owner)
    assert len(others) == 12
    row = h.db.get(workflow.notice_key(h.db.get("run#" + first)))
    assert row["skipped"] == []
    for run in (first, *others):
        assert "ran later" in shown(h, h.db.get("run#" + run)["result_comment_id"])


def test_notice_that_was_never_saved_stays_true(host, monkeypatch):
    """Without a saved notice nothing edits the comment again, so it must not ask for a wait as if it
    were still needed."""
    h = host
    existing(h)
    owner = occupy(h, "cf plan " + FOLDER)
    now, put = ticking(monkeypatch), registry.Registry.put

    def lost(db, row, **kwargs):
        if row["pk"].startswith("notice#") and h.run_id != owner:
            now[0] += 100
            raise Conflict
        return put(db, row, **kwargs)

    monkeypatch.setattr(registry.Registry, "put", lost)
    run = h.run("cf plan " + FOLDER, "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    text = shown(h, notice)
    asked = f"this request from {gates.moment(run['created_at'])} for commit `{SHA[:7]}` did not run"
    assert f"was in use by run `{owner}`" in text and asked in text and "is in use" not in text
    assert f"If there is none for `{FOLDER}`, wait for that run's result, then comment" in text
    assert "owner" not in h.db.get("stack#" + h.target["identity"])


def test_slow_edits_of_many_notices_fit_one_result(host, monkeypatch):
    h = host
    existing(h)
    owner, notices = occupy(h, "cf plan " + FOLDER), []
    for _ in range(10):
        notices.append(h.run("cf plan " + FOLDER, "failed")["result_comment_id"])
    now, edit = ticking(monkeypatch), github.GitHub.edit

    def slow(git, number, text):
        assert number not in notices or "owner" not in h.db.get("stack#" + h.target["identity"])
        now[0] += 7
        return edit(git, number, text)

    monkeypatch.setattr(github.GitHub, "edit", slow)
    complete(h, owner)
    assert now[0] > 70 and all("ran later" in shown(h, number) for number in notices)


def test_late_result_of_an_older_commit_does_not_answer_for_a_newer_one(host, monkeypatch):
    """The older run ends while the notice is on its way."""
    h = host
    existing(h)
    owner = occupy(h, "cf plan " + FOLDER)
    h.head = NEXT
    pending = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    before_notice_write(h, monkeypatch, pending, lambda: complete(h, owner))
    h.run_id = pending
    h.step("prepare")
    assert "Target busy" in shown(h, h.db.get("run#" + pending)["result_comment_id"])


DAY = 86400


def collected(h, key):
    """Delete a row the way DynamoDB does, which is at any time after its deadline."""
    row = h.db.get(key)
    if row and row["expire_ttl"] <= registry.time.time():
        h.db.table.delete_item(Key={"pk": key, "sk": "meta"})
        return True
    return False


@pytest.mark.parametrize("wait", [3, 89])
@pytest.mark.parametrize("age", [0, 1, 89, 92])
def test_notice_lasts_as_long_as_its_own_run(host, age, wait):
    """Earlier previews created the shared row. Their age says nothing about a new notice."""
    h = host
    existing(h)
    first = h.run("cf plan " + FOLDER)
    key = workflow.notice_key(first)
    h.now += age * DAY
    owner = occupy(h)
    run = h.run("cf plan " + FOLDER, "failed")
    assert run["expire_ttl"] - run["created_at"] == 90 * DAY
    assert h.db.get(key)["expire_ttl"] >= run["expire_ttl"]
    assert h.db.get("run#" + first["run_id"])["expire_ttl"] == first["expire_ttl"]
    complete(h, owner)
    h.now += wait * DAY
    assert not collected(h, key)
    h.run("cf plan " + FOLDER)
    assert "ran later" in shown(h, run["result_comment_id"])
    assert h.db.get("run#" + run["run_id"])["expire_ttl"] == run["expire_ttl"]


def test_old_notice_ends_while_a_newer_one_is_followed(host, monkeypatch):
    """Newer runs keep the shared row, and DynamoDB can still return a run past its deadline."""
    h = host
    existing(h)
    owner, notices = occupy(h), []
    for days in (60, 40):
        notices.append(h.run("cf plan " + FOLDER, "failed"))
        h.now += days * DAY
    key, edits = workflow.notice_key(notices[0]), len(h.edits)
    assert len(h.db.get(key)["skipped"]) == 2 and h.db.get("run#" + notices[0]["run_id"])
    monkeypatch.setattr(workflow, "NOTICES_KEPT", 2)
    notices.append(h.run("cf plan " + FOLDER, "failed"))
    assert [item["run_id"] for item in h.db.get(key)["skipped"]] == [
        run["run_id"] for run in notices[1:]
    ]
    complete(h, owner)
    h.run("cf plan " + FOLDER)
    texts = [shown(h, run["result_comment_id"]) for run in notices]
    assert ["ran later" in text for text in texts] == [False, True, True]
    assert "Target busy" in texts[0] and edits == 0
    assert h.db.get(key)["skipped"] == []


def test_expired_notice_gets_no_edit_from_a_result(host):
    h = host
    existing(h)
    owner = occupy(h)
    old = h.run("cf plan " + FOLDER, "failed")
    complete(h, owner)
    h.now += 90 * DAY + 60
    h.run("cf plan " + FOLDER)
    assert "Target busy" in shown(h, old["result_comment_id"])
    assert h.db.get(workflow.notice_key(old))["skipped"] == []


def test_notice_survives_the_collection_of_the_old_row(host, monkeypatch):
    """DynamoDB deletes the expired row between this run's read and its write."""
    h = host
    existing(h)
    key = workflow.notice_key(h.run("cf plan " + FOLDER))
    h.now += 92 * DAY
    owner = occupy(h)
    pending, gone = h.accept(h.hook("cf plan " + FOLDER))["run_id"], []
    before_notice_write(h, monkeypatch, pending, lambda: gone.append(collected(h, key)))
    h.run_id = pending
    h.step("prepare")
    run = h.db.get("run#" + pending)
    assert gone == [True] and h.db.get(key)["expire_ttl"] >= run["expire_ttl"]
    complete(h, owner)
    h.run("cf plan " + FOLDER)
    assert "ran later" in shown(h, run["result_comment_id"])


def test_result_that_overtakes_a_notice_is_kept_when_the_old_row_expires(host, monkeypatch):
    """The result is saved in a row at its deadline. The notice still has to find it there."""
    h = host
    existing(h)
    key = workflow.notice_key(h.run("cf plan " + FOLDER))
    h.now += 90 * DAY - 30
    owner = occupy(h)
    pending = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    call, done = h.github, []

    def reply(path, body=None, *verb):
        if path == "issues/7/comments" and "Target busy" in body["body"] and not done:
            done.append(True)
            complete(h, owner)
            h.run("cf plan " + FOLDER)
            h.now += 60
            assert not collected(h, key)
            h.run_id = pending
        return call(path, body, *verb)

    monkeypatch.setattr(h, "github", reply)
    h.run_id = pending
    h.step("prepare")
    assert done and "ran later" in shown(h, h.db.get("run#" + pending)["result_comment_id"])


def ticking(monkeypatch):
    """Replace the controller's clock. Return its seconds in a list that a test can move."""
    now = [0]
    monkeypatch.setattr(github, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return now


def polled(h, folder, command="cf plan "):
    """Bring a run to the point where only Finish is missing."""
    h.run_id = h.accept(h.hook(command + folder))["run_id"]
    h.step("prepare")
    h.step("submit", folder=folder)
    h.engine(h.requests[-1])
    h.step("poll", folder=folder)
    return h.run_id


def before_notice_write(h, monkeypatch, run_id, act):
    """Act once between this run's read of the saved notices and its write."""
    put, done = registry.Registry.put, []

    def raced(db, row, **kwargs):
        if h.run_id == run_id and row["pk"].startswith("notice#") and not done:
            done.append(True)
            act()
            h.run_id = run_id
        return put(db, row, **kwargs)

    monkeypatch.setattr(registry.Registry, "put", raced)


@pytest.fixture
def still(host, monkeypatch):
    """Every run of this test is created within the same second."""
    now = int(registry.time.time())
    monkeypatch.setattr(registry.time, "time", lambda: now)
    return host


@pytest.mark.parametrize("outcome", ["succeeded", "rejected", "moved", "unresolved"])
def test_newer_commit_of_the_same_second_retires_a_notice(still, outcome):
    h = still
    existing(h)
    owner = occupy(h)
    h.run("cf plan " + FOLDER, "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    h.head = NEXT
    h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    if outcome == "moved":
        h.head = "c" * 40
    if outcome == "rejected":  # Its config is refused after the head was checked. No job is sent.
        h.data = dict(h.data, timeout=5)
    h.invalid_ack = outcome == "unresolved"
    if h.step("submit", folder=FOLDER)["pending"]:
        h.engine(h.requests[-1])
        h.step("poll", folder=FOLDER)
    h.step("finish")
    assert ("ran later" in shown(h, notice)) == (outcome in ("succeeded", "rejected"))
    assert ("Target busy" in shown(h, notice)) == (outcome in ("moved", "unresolved"))


def test_older_commit_of_the_same_second_retires_no_newer_notice(still):
    h = still
    existing(h)
    owner = occupy(h, "cf plan " + FOLDER)
    h.head = NEXT
    h.run("cf plan " + FOLDER, "failed")
    notice = h.comments.ids[-1]
    complete(h, owner)
    assert "Target busy" in shown(h, notice)


def test_same_second_notice_waits_for_each_folder(still):
    h = still
    other(h)
    existing(h, h.stack, h.second)
    # This older run holds the second folder and ends after the notice.
    older = h.accept(h.hook("cf plan other"))["run_id"]
    h.run_id = older
    h.step("prepare")
    h.step("submit", folder="other")
    h.engine(h.requests[-1])
    holder = occupy(h)
    h.head = NEXT
    h.run(f"cf plan {FOLDER},other", "failed")
    notice = h.comments.ids[-1]
    complete(h, holder)
    h.run_id = older
    h.step("poll", folder="other")
    h.step("finish")
    h.run("cf plan " + FOLDER)
    assert "Target busy" in shown(h, notice)
    h.run("cf plan other")
    assert "ran later" in shown(h, notice)


# Errors and blocked changes


@pytest.mark.parametrize(
    "value",
    [
        "../secret",
        "/secret",
        "a/../../secret",
        "a b/secret",
        "",
        "x/.git/secret",
        "secret" * 33,
        5,
        ["secret"],
    ],
)
@pytest.mark.parametrize("alone", [True, False])
def test_template_path_outside_the_folder_names_its_line_and_no_value(host, monkeypatch, value, alone):
    h = host
    existing(h)
    lines = [
        f"aws_account_id: '{ACCOUNT}'",
        f"aws_default_region: {REGION}",
        "stack_name: example",
        f"template: {json.dumps(value)}",
        *([] if alone else ["timeout: 5"]),
    ]
    asked = []

    def read(git, sha, name):
        asked.append(name)
        return "\n".join(lines)

    monkeypatch.setattr(github.GitHub, "file", read)
    h.run("cf plan " + FOLDER, "failed")
    posted = h.comments[-1]
    found = "1 problem" if alone else "2 problems"
    assert f"{found} in `{FOLDER}{CONFIG}`. line 4: `template` must be a relative path" in posted
    assert ("line 5: `timeout`" in posted) != alone
    assert "secret" not in posted + str(h.statuses) and set(asked) == {FOLDER + CONFIG}
    assert "template must be" in h.statuses[-1][3] and h.statuses[-1][2] == "failure"


def test_unread_template_file_keeps_its_own_message(host, monkeypatch):
    h = host
    existing(h)
    h.data = {k: v for k, v in h.data.items() if k != "template_body"} | {"template": "stack.yaml"}
    call = h.github

    def missing(path, *args):
        if "stack.yaml" in path:
            raise github.Refused("GitHub request failed")
        return call(path, *args)

    monkeypatch.setattr(h, "github", missing)
    h.run("cf plan " + FOLDER, "failed")
    assert "GitHub request failed." in h.comments[-1] and "relative path" not in h.comments[-1]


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


@pytest.mark.parametrize("value", ["30", "60", "3301", "0", "-5", "true", "'private-4'", "90.5"])
def test_timeout_outside_the_limits_names_the_place_and_the_limits(host, monkeypatch, value):
    h = host
    text = (
        f"aws_account_id: '{ACCOUNT}'\naws_default_region: {REGION}\nstack_name: example\n"
        f"template_body: '{{}}'\ntimeout: {value}\n"
    )
    monkeypatch.setattr(github.GitHub, "file", lambda *args: text)
    h.run("cf plan " + FOLDER, "failed")
    posted = h.comments[-1]
    assert (
        f"1 problem in `{FOLDER}{CONFIG}`. line 5: `timeout` must be a whole number of seconds "
        "from 61 to 3300" in posted
    )
    assert "Target mismatch" not in posted and "private" not in posted and not h.requests
    assert "timeout" in h.statuses[-1][3]


@pytest.mark.parametrize("value", [61, 3300])
def test_timeout_limits_are_included(host, value):
    h = host
    git = github.GitHub(h.settings)
    h.data = dict(h.data, timeout=value)
    assert git.config(SHA, FOLDER, True)["timeout"] == value
    h.data = dict(h.data, stack_name="different")
    with pytest.raises(github.Failure, match="^Target mismatch$"):
        git.config(SHA, FOLDER, True)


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
