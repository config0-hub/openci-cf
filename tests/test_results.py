"""PR results, the unmerged apply advice and automatic previews, from the signed event to the comment."""

import json
import re
from datetime import timedelta

import pytest
from conftest import ACCOUNT, ARN, CHANGE, DATA, REGION
from test_hosted import FOLDER, SHA, FakeStack

from openci_cf.console import snapshot
from openci_cf.hosted import github, ingress, review
from openci_cf.hosted.registry import folder_key
from openci_cf.hosted.report import after_failure, summary

pytest_plugins = ["test_hosted"]
NEXT = "b" * 40
CONFIG = "/.openci_cf/config.yaml"
CHANGES = [
    {"Action": "Add", "LogicalResourceId": "New", "ResourceType": "AWS::SQS::Queue"},
    {
        "Action": "Modify",
        "LogicalResourceId": "Same",
        "ResourceType": "AWS::SNS::Topic",
        "Replacement": "False",
        "Scope": ["Tags"],
    },
    {
        "Action": "Modify",
        "LogicalResourceId": "Maybe",
        "ResourceType": "AWS::RDS::DBInstance",
        "Replacement": "Conditional",
    },
    {
        "Action": "Modify",
        "LogicalResourceId": "Swap",
        "ResourceType": "AWS::EC2::Instance",
        "Replacement": "True",
        "PolicyAction": "ReplaceAndDelete",
        "Scope": ["Properties"],
    },
    {
        "Action": "Remove",
        "LogicalResourceId": "Gone",
        "ResourceType": "AWS::S3::Bucket",
        "PolicyAction": "Retain",
    },
]


def respond(monkeypatch, stack, changes):
    describe = stack.describe_change_set
    page = [{"ResourceChange": change} for change in changes]
    monkeypatch.setattr(stack, "describe_change_set", lambda **kw: dict(describe(**kw), Changes=page))


def existing(h, *stacks):
    for stack in stacks or [h.stack]:
        stack.status = "CREATE_COMPLETE"
    h.target["stack_id"] = ARN
    if "other" in h.settings["targets"]:
        h.settings["targets"]["other"]["stack_id"] = h.second.arn


def other(h):
    h.settings["targets"]["other"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/other")


def unchanged(monkeypatch, stack):
    describe = stack.describe_change_set
    monkeypatch.setattr(
        stack,
        "describe_change_set",
        lambda **kw: dict(
            describe(**kw),
            Status="FAILED",
            StatusReason="The submitted information didn't contain changes.",
        ),
    )


def refuse(monkeypatch, h, stack):
    """Fail one folder in the engine. Its sibling keeps running."""
    validate = stack.validate_template

    def fail(**kwargs):
        h.runner_exit = 1
        validate(**kwargs)
        raise OSError("private")

    monkeypatch.setattr(stack, "validate_template", fail)


def status(event):
    result = ingress.handler(event, None)
    return result["statusCode"], json.loads(result["body"]).get("reason")


# Result comments


def test_preview_leads_with_risk_and_lists_every_change(host, monkeypatch):
    existing(host)
    respond(monkeypatch, host.stack, CHANGES)
    host.run("cf plan " + FOLDER)
    text = host.comments[-1]
    assert text.splitlines()[0] == (
        f"### ⚠️ Preview for `{FOLDER}`: 1 removal, 1 replacement, 1 conditional replacement, "
        "1 update, 1 addition"
    )
    block = text.split("```diff\n")[1].split("\n```")[0].splitlines()
    assert block == [
        "- Remove Gone · AWS::S3::Bucket · policy Retain · AWS keeps the old resource",
        "- Modify Swap · AWS::EC2::Instance · replaced · policy ReplaceAndDelete · scope Properties",
        "! Modify Maybe · AWS::RDS::DBInstance · may be replaced",
        "! Modify Same · AWS::SNS::Topic · not replaced · scope Tags",
        "+ Add New · AWS::SQS::Queue",
    ]
    visible, hidden = text.split("<details>")
    assert "Requested by `ci-service`" in visible and "@" not in text
    assert f"`cf apply {FOLDER}`" in visible and "**Next:**" in visible
    assert all(value in hidden and value not in visible for value in (ARN, CHANGE, SHA, host.run_id))


def test_progress_comment_points_to_the_result(host):
    run = host.run("cf plan " + FOLDER)
    assert host.edits == {
        1: f"Preview ended · run `{run['run_id']}`. See the result comment for this run."
    }
    assert run["status"] == "succeeded" and run["progress_comment_id"] == 1


def test_lost_progress_edit_keeps_the_result(host, monkeypatch):
    def offline(*args):
        raise OSError("private")

    monkeypatch.setattr(github.GitHub, "edit", offline)
    assert host.run("cf plan " + FOLDER)["status"] == "succeeded"
    assert "private" not in str(host.comments) and not host.edits


def test_unchanged_preview_is_brief(host, monkeypatch):
    existing(host)
    unchanged(monkeypatch, host.stack)
    host.run("cf plan " + FOLDER)
    visible = host.comments[-1].split("<details>")[0]
    assert visible.startswith(f"### ✅ Preview for `{FOLDER}`: no changes\n")
    assert "cf apply" not in visible and len(visible.strip().splitlines()) == 3


def test_unknown_and_nested_changes_are_not_called_safe(host, monkeypatch):
    existing(host)
    respond(
        monkeypatch,
        host.stack,
        [
            {"Action": "Dynamic", "LogicalResourceId": "Later"},
            {
                "Action": "Modify",
                "LogicalResourceId": "Child",
                "ResourceType": "AWS::CloudFormation::Stack",
            },
        ],
    )
    host.run("cf plan " + FOLDER)
    text = host.comments[-1]
    assert "1 update, 1 other change" in text and "  Dynamic Later" in text
    assert "replacement not reported" in text
    assert "nested stacks are not shown or counted" in text
    host.run("cf apply " + FOLDER)
    assert "did not classify the effect of 1 change" in host.comments[-1]
    assert "nested stacks are not counted" in host.comments[-1]


def test_multiple_folders_put_failures_first_and_keep_steps(host, monkeypatch):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    h.pipeline = {"steps": [{"folder": FOLDER}, {"folder": "other"}]}
    respond(monkeypatch, h.stack, CHANGES)
    refuse(monkeypatch, h, h.second)
    run = h.run("cf plan pipeline demo", "failed")
    text = h.comments[-1]
    assert text.startswith("### ❌ Preview failed for 1 of 2 folders in pipeline `demo`")
    lines = [line for line in text.splitlines() if "Step " in line]
    assert lines[0].startswith("- ❌ Step 2 · **`other`** CloudFormation operation failed.")
    assert lines[1].startswith(f"- ⚠️ Step 1 · **`{FOLDER}`** 1 removal")
    assert "- Remove Gone" in text and "Every folder must succeed" in text
    assert "cf apply" not in text and "private" not in text
    assert h.db.get(run["pk"], folder_key(FOLDER))["status"] == "succeeded"
    h.runner_exit = 0
    h.run("cf apply pipeline demo", "failed")


def test_folder_list_orders_risk_before_unchanged(host, monkeypatch):
    other(host)
    existing(host, host.stack, host.second)
    unchanged(monkeypatch, host.stack)
    respond(monkeypatch, host.second, CHANGES)
    host.run(f"cf plan {FOLDER},other")
    text = host.comments[-1]
    assert text.index("**`other`** 1 removal") < text.index(f"**`{FOLDER}`** no changes")
    assert "`cf apply other`" in text and f"`cf apply {FOLDER}`" not in text


def test_long_reviews_fold_but_keep_every_entry(host, monkeypatch):
    existing(host)
    names = [f"Res{n}" for n in range(60)]
    respond(monkeypatch, host.stack, [{"Action": "Add", "LogicalResourceId": name} for name in names])
    run = host.run("cf plan " + FOLDER)
    text = host.comments[-1]
    assert f"<summary>Changes in <code>{FOLDER}</code> (60)</summary>" in text
    assert re.findall(r"Add (Res\d+)", text) == names and run["review_published"]


def test_oversized_review_keeps_totals_and_whole_destructive_entries(host, monkeypatch):
    existing(host)
    removed = [
        {"Action": "Remove", "LogicalResourceId": "R" * 230 + str(n), "ResourceType": "AWS::S3::Bucket"}
        for n in range(260)
    ]
    respond(monkeypatch, host.stack, removed)
    run = host.run("cf plan " + FOLDER, "failed")
    text = host.comments[-1]
    assert text.startswith(f"### ❌ Review too large for `{FOLDER}`: 260 removals")
    shown = text.split("```diff\n")[1].split("\n```")[0].splitlines()
    assert f"{len(shown)} of 260 removals and replacements shown" in text
    assert 0 < len(shown) < 260 and len(text) < github.COMMENT_LIMIT
    assert all(re.fullmatch(r"- Remove R{230}\d+ · AWS::S3::Bucket", line) for line in shown)
    assert "cannot authorize" in text and "review_published" not in run
    host.run("cf apply " + FOLDER, "failed")


def removals(number):
    return [
        {"Action": "Remove", "LogicalResourceId": f"Gone{n}", "ResourceType": "AWS::S3::Bucket"}
        for n in range(number)
    ]


def finished(action, *rows, status="succeeded", **extra):
    """Format saved rows the way the last task does."""
    names = [row["folder"] for row in rows]
    run = {
        "action": action,
        "status": status,
        "run_id": "f" * 64,
        "commit_hash": SHA,
        "actor": "ci-service",
        "repo_name": "org/repo",
        "folders": names,
        "selection": names,
    }
    return lambda **options: summary(dict(run, **extra), list(rows), **options)


def previewed(folder, changes, **plan):
    plan = {"changes": changes, "no_change": False, "before": {"StackStatus": "UPDATE_COMPLETE"}, **plan}
    return {"folder": folder, "status": "succeeded", "stack_status": "AVAILABLE", "plan": plan}


@pytest.fixture
def crowd(host):
    """Prepare the largest request and save verified rows for it."""
    h = host
    names = [f"{n:02d}" + "f" * 190 for n in range(20)]
    stacks = {name: f"s{n:02d}" + "s" * 125 for n, name in enumerate(names)}
    h.settings["targets"] = {
        name: dict(h.target, identity=f"{ACCOUNT}/{REGION}/{stack}") for name, stack in stacks.items()
    }
    h.settings["auto_preview"] = True
    h.files = [{"filename": name + CONFIG, "status": "modified"} for name in names]
    h.pulls["pulls/5"] = {"state": "open", "merged": False}
    h.run_id = h.accept(h.push())["run_id"]
    assert len(h.step("prepare")["folders"]) == 20

    def save(name, **values):
        pk = "run#" + h.run_id
        identity = f"{ACCOUNT}/{REGION}/{stacks[name]}"
        row = dict(pk=pk, sk=folder_key(name), folder=name, action="plan", identity=identity, **values)
        h.db.put(row)

    def verified(name):
        arn = ARN.replace("/example/", f"/{stacks[name]}/")
        target = h.db.get(f"stack#{ACCOUNT}/{REGION}/{stacks[name]}")
        apply = {"pr_number": 5, "repo_name": h.settings["repo"], "run_id": "e" * 64, "applied_at": 1}
        h.db.put(dict(target, last_apply=apply))
        row = previewed(name, removals(260))
        del row["folder"]
        save(name, stack_id=arn, change_set_id=CHANGE, **row)

    h.names, h.save, h.verified = names, save, verified
    return h


def test_largest_review_fits_with_every_folder_and_recovery(crowd):
    h = crowd
    for name in h.names[:-1]:
        h.verified(name)
    h.save(
        h.names[-1],
        status="infrastructure_error",
        dispatch_possible=True,
        reason="Submission unconfirmed",
    )
    h.step("finish")
    run, text = h.db.get("run#" + h.run_id), h.comments[-1]
    assert len(h.comments) == 2 and len(text) < github.COMMENT_LIMIT
    title = text.splitlines()[0]
    assert title == (
        "### ❔ Review too large for 20 folders: 4940 removals in 19 of 20 folders, 1 unknown"
    )
    assert text.count("** 260 removals") == 19 and "Submission unconfirmed" in text
    assert text.count("/pull/5)") == 19
    assert "Do not resubmit" in text and "cannot authorize a change" in text
    assert text.count("```") % 2 == 0 and text.endswith("</details>")
    shown = len(re.findall(r"^- Remove Gone\d+ · AWS::S3::Bucket$", text, re.MULTILINE))
    assert shown == text.count("- Remove") and 0 < shown < 4940
    assert f"**Not shown here:** {4940 - shown} removals and replacements." in text
    assert re.search(r"Stack identifiers of \d+ folders not shown", text)
    assert "review_published" not in run and "cf apply" not in text


def test_repeated_recovery_advice_fits_and_appears_once(crowd):
    h = crowd
    for name in h.names:
        h.save(name, status="failed", reason="Pending CREATE inputs changed", execution_id="cf-1")
    h.step("finish")
    text = h.comments[-1]
    assert len(text) < github.COMMENT_LIMIT and text.count("Restore the original template") == 1
    assert text.count("❌ **") == 20 and "20 failed" in text.splitlines()[0]
    assert "cf report FOLDER" in text and "cannot authorize a change" in text


@pytest.mark.parametrize("interrupt", [False, True])
def test_partial_oversized_review_is_scoped_and_never_zero(host, monkeypatch, interrupt):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    changes = [dict(c, LogicalResourceId="R" * 230 + str(n)) for n, c in enumerate(removals(260))]
    respond(monkeypatch, h.stack, changes)
    h.run_id = h.accept(h.hook(f"cf plan {FOLDER},other"))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    h.step("submit", folder="other")
    row = h.db.get("run#" + h.run_id, folder_key("other"))
    if not interrupt:
        h.db.put(dict(row, status="infrastructure_error", reason="Unverified engine evidence"))
    h.step("abort" if interrupt else "finish")
    text = h.comments[-1]
    assert text.startswith(
        "### ❔ Review too large for 2 folders: 260 removals in 1 of 2 folders, 1 unknown"
    )
    assert "**`other`** result unknown" in text and "Do not resubmit" in text
    assert len(text) < github.COMMENT_LIMIT and "cf apply" not in text
    h.run("cf apply " + FOLDER, "failed")


def test_interrupted_oversized_review_keeps_the_recovery():
    text = finished(
        "plan",
        previewed("a", removals(260)),
        status="infrastructure_error",
        reason="Workflow interrupted. An engine job may still be running",
    )(compact=True)
    assert "Do not resubmit" in text and "Split the request" not in text


def test_shared_recovery_names_every_reason():
    rows = [
        {"folder": name, "status": "failed", "reason": reason, "execution_id": "cf-1"}
        for name, reason in (("a", "First cause"), ("b", "Second cause"), ("c", "First cause"))
    ]
    text = finished("plan", *rows, status="failed")(compact=True)
    assert "First cause, Second cause: Check the engine result" in text
    assert text.count("Check the engine result") == 1


def test_shortened_review_shares_space_and_counts_what_is_missing():
    rows = [previewed(name, removals(2000) + CHANGES[:1]) for name in ("a", "b")]
    text = finished("plan", *rows, status="failed")(compact=True)
    shown = [int(n) for n in re.findall(r"`[ab]`: (\d+) of 2000 removals", text)]
    assert len(shown) == 2 and abs(shown[0] - shown[1]) < 5
    assert f"{4000 - sum(shown)} removals and replacements, 2 other changes." in text
    assert 55000 < len(text) < github.COMMENT_LIMIT


# Unknown is not zero


def test_available_change_set_without_entries_is_not_unchanged(host, monkeypatch):
    existing(host)
    respond(monkeypatch, host.stack, [])
    host.run("cf plan " + FOLDER)
    assert host.row["stack_status"] == "AVAILABLE" and host.row["plan"]["no_change"] is False
    text = host.comments[-1]
    assert text.startswith(f"### ⚠️ Preview for `{FOLDER}`: no resource changes listed\n")
    assert "can still be executed" in text and "no changes" not in text
    assert f"`cf apply {FOLDER}`" in text


def test_only_an_explicit_answer_counts_as_no_changes():
    unchanged, empty = previewed("a", [], no_change=True), previewed("b", [])
    assert "2 folders: no changes\n" in finished("plan", unchanged, dict(unchanged, folder="b"))()
    text = finished("plan", unchanged, empty)()
    assert text.startswith("### ⚠️ Preview for 2 folders: no resource changes listed\n")
    assert "✅ **`a`** no changes" in text and "⚠️ **`b`** no resource changes listed" in text
    del empty["plan"]["no_change"]
    assert "**`b`** no resource changes listed" in finished("plan", unchanged, empty)()


def test_dynamic_change_has_an_unknown_effect_and_import_does_not():
    change = {"LogicalResourceId": "Later", "ResourceType": "AWS::S3::Bucket"}
    text = finished("plan", previewed("a", [dict(change, Action="Dynamic")]))()
    assert text.startswith("### ⚠️ Preview for `a`: 1 other change (effect unknown for 1)\n")
    text = finished("plan", previewed("a", [dict(change, Action="Import")]))()
    assert text.startswith("### ✅ Preview for `a`: 1 other change\n")


@pytest.mark.parametrize("state", ["REVIEW_IN_PROGRESS", "DELETE_IN_PROGRESS", "NOT_FOUND"])
def test_destroy_preview_says_when_no_inventory_was_read(state):
    def row(folder, state, *resources):
        plan = {"before": {"StackStatus": state}, "resources": list(resources)}
        return {"folder": folder, "status": "succeeded", "stack_status": state, "plan": plan}

    text = finished("plan_destroy", row("a", state))()
    title = text.splitlines()[0]
    assert f"`{state}`" in title and "inventory not read" in title
    assert "0 resources" not in text and "cannot predict" not in text
    assert ("can still have resources" in text) is (state != "NOT_FOUND")
    demo = {
        "LogicalResourceId": "Demo",
        "ResourceType": "AWS::S3::Bucket",
        "ResourceStatus": "CREATE_COMPLETE",
    }
    text = finished("plan_destroy", row("a", state), row("b", "CREATE_COMPLETE", demo))()
    assert "1 resource listed in 1 of 2 folders, inventory not read for 1" in text.splitlines()[0]
    done = dict(row("a", state), stack_status="DELETE_COMPLETE")
    done["approved"] = done.pop("plan")
    text = finished("destroy", done, confirm="token")()
    assert f"did not read an inventory at `{state}`" in text and "0 resources" not in text


@pytest.mark.parametrize("state", ["ROLLBACK_FAILED", "UPDATE_ROLLBACK_COMPLETE", "DELETE_IN_PROGRESS"])
def test_report_of_a_troubled_stack_is_not_green(host, state):
    existing(host)
    host.stack.status = state
    host.run("cf report " + FOLDER)
    text = host.comments[-1]
    assert text.startswith(f"### ⚠️ Stack report for `{FOLDER}`: stack status `{state}`")
    assert "✅" not in text


def test_report_counts_troubled_stacks():
    rows = [
        {"folder": name, "status": "succeeded", "stack_status": state}
        for name, state in (("a", "CREATE_COMPLETE"), ("b", "ROLLBACK_FAILED"))
    ]
    text = finished("report", *rows)()
    assert text.startswith("### ⚠️ Stack report for 2 folders: 1 of 2 ")
    assert text.index("⚠️ **`b`**") < text.index("✅ **`a`**")


def test_unknown_drift_is_not_clean():
    row = {"folder": "a", "status": "succeeded", "stack_status": "UNKNOWN"}
    assert finished("drift", row)().startswith("### ❔ Drift unknown for `a`")


def test_partial_result_counts_only_the_unknown_folder():
    lost = {"folder": "b", "status": "infrastructure_error", "dispatch_possible": True}
    text = finished("plan", previewed("a", removals(1)), lost, status="infrastructure_error")()
    assert text.startswith("### ❔ Preview result unknown for 1 of 2 folders\n")


# Closed change gates


def test_blocked_apply_is_not_suggested(host):
    host.settings["enable_apply"] = False
    host.run("cf plan " + FOLDER)
    text = host.comments[-1]
    assert "for review only" in text and "`cf apply" not in text and "**Next:**" not in text
    # The reason comes before the changes, so nobody reviews them expecting to apply.
    assert text.index("Applies and destroys are turned off") < text.index("```diff")


def test_blocked_folder_leaves_the_other_suggestion():
    blocked = dict(previewed("a", removals(1)), change_blocked="Target blocks apply for `a`")
    text = finished("plan", blocked, previewed("b", removals(1)))()
    assert "`cf apply b`" in text and "`cf apply a`" not in text
    assert "**For review only: `a`.** Apply is blocked." in text
    assert "registration does not allow apply for `a`." in text
    unchanged = dict(previewed("a", [], no_change=True), change_blocked="Mutations disabled")
    assert "**Next:**" not in finished("plan", unchanged)()


def test_pipeline_step_needs_every_later_gate():
    reason = "Target blocks apply for `x`"
    good = previewed("a", removals(1))
    bad = dict(previewed("x", removals(1)), change_blocked=reason)
    text = finished("plan", good, bad, pipeline="demo")()
    assert "`cf apply" not in text and "for review only" in text and "`x`." in text
    text = finished("plan", bad, good, pipeline="demo")()
    assert "**Steps 1 to 1 are for review only.**" in text and "Step 2 can only continue" in text
    assert "step 1`" in finished("plan", good, good, pipeline="demo")()


def test_long_lists_of_names_are_capped_with_a_notice():
    names = [f"pipe{n}" for n in range(30)]
    text = finished("plan", skipped="no_match", pipelines=names, unpreviewed=names)()
    assert "10 more pipelines not shown" in text and "and 10 more not shown" in text


def test_hostile_text_stays_inside_its_block():
    change = {"Action": "Add", "LogicalResourceId": "x\n```\n# Title <!-- -->`cf apply`"}
    (line,) = review.entries({"changes": [change]})
    assert "\n" not in line and "`" not in line
    assert review.code("a`b\u202ec\n") == "`a'b c `"


@pytest.mark.parametrize("action,word", [("apply", "CREATE_COMPLETE"), ("destroy", "DELETE_COMPLETE")])
def test_change_result_names_people_and_recorded_status(host, action, word):
    h = host
    if action == "destroy":
        existing(h)
    h.run(("cf plan " if action == "apply" else "cf plan --destroy ") + FOLDER)
    h.run(f"cf {action} {FOLDER}")
    intent = h.comments[-1]
    assert intent.startswith("### ") and f"Confirm {action} of `{FOLDER}`" in intent.splitlines()[0]
    h.settings["operators"] = ["ci-service", "second"]
    event = h.hook(f"cf {action} confirm " + h.token())
    run = h.run(event)
    text = h.comments[-1]
    assert text.startswith(f"### ✅ {action.capitalize()} complete for `{FOLDER}`")
    assert f"CloudFormation reported `{word}`" in text
    assert "Requested by `ci-service` · Confirmed by `ci-service`" in text
    assert run["requester"] == "ci-service"
    if action == "destroy":
        assert "does not list resources that AWS retained" in text
    else:
        assert "approved change set listed 1 addition" in text


def test_drift_finding_is_separate_from_a_failed_check(host, monkeypatch):
    h = host
    other(h)
    existing(h, h.stack, h.second)
    detect = h.second.describe_stack_drift_detection_status

    def incomplete(**kwargs):
        h.runner_exit = 1
        return dict(detect(**kwargs), DetectionStatus="DETECTION_FAILED")

    monkeypatch.setattr(h.second, "describe_stack_drift_detection_status", incomplete)
    run = h.run(f"cf drift {FOLDER},other", "failed")
    text = h.comments[-1]
    assert run["drift_detected"] is True
    assert text.startswith("### ❌ Drift check failed for 1 of 2 folders")
    assert "**`other`** Drift detection incomplete" in text
    assert f"**`{FOLDER}`** drift found (`DRIFTED`)" in text
    assert "cf apply" not in text


def test_clean_drift_is_brief(host, monkeypatch):
    existing(host)
    detect = host.stack.describe_stack_drift_detection_status
    monkeypatch.setattr(
        host.stack,
        "describe_stack_drift_detection_status",
        lambda **kw: dict(detect(**kw), StackDriftStatus="IN_SYNC"),
    )
    host.run("cf drift " + FOLDER)
    visible = host.comments[-1].split("<details>")[0]
    assert visible.startswith("### ✅ No drift") and "Next" not in visible


def test_busy_target_says_wait_then_recover(host):
    h = host
    owner = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.run_id = owner
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.run("cf plan " + FOLDER, "failed")
    text = h.comments[-1]
    assert text.startswith(f"### ⏸️ Preview skipped for `{FOLDER}`. Target busy")
    assert "Nothing was queued" in text and owner in text and "Wait for that run" in text
    assert "Do not resubmit" not in text
    h.run_id = owner
    h.step("abort")
    h.run("cf plan " + FOLDER, "failed")
    for text in (h.comments[-1], after_failure(h.db.get("run#" + h.run_id), [], True)):
        assert f"still locked by run `{owner}`" in text and "Do not resubmit" in text
        assert "Split the request" not in text


def test_result_for_an_older_commit_offers_no_apply(host, monkeypatch):
    h = host
    h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    h.head = NEXT
    h.step("finish")
    assert "has a newer commit" in h.comments[-1] and "cf apply" not in h.comments[-1]


# Unmerged apply advice


def applied(h, number=7):
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run("cf apply confirm " + h.token())
    target = h.db.get("stack#" + h.target["identity"])
    assert target["last_apply"]["pr_number"] == 7
    target["last_apply"]["pr_number"] = number
    h.db.put(target)


def pull(state="open", merged=False):
    return {"state": state, "merged": merged, "title": "token=private", "user": {"login": "x"}}


@pytest.mark.parametrize(
    "earlier,words",
    [
        (pull(), "open, not merged"),
        (pull("closed"), "closed without merging"),
        ({}, "could not be checked"),
    ],
)
def test_unmerged_apply_is_advice_only(host, monkeypatch, earlier, words):
    h = host
    applied(h, 5)
    h.pulls["pulls/5"] = earlier
    respond(monkeypatch, h.stack, CHANGES)
    h.run("cf plan " + FOLDER)
    text = h.comments[-1]
    assert "> [!WARNING]" in text and words in text
    assert f"https://github.com/{h.settings['repo']}/pull/5" in text
    assert "This folder:" not in text
    assert "private" not in text
    h.run("cf apply " + FOLDER)
    assert words in h.comments[-1]
    rows = snapshot("runs", "demo", None)[1]["runs"]
    advised = [row for row in rows if "unmerged" in row]
    assert sorted(row["action"] for row in advised) == ["apply", "plan"]
    for row in advised:
        assert set(row["unmerged"]) == {"pr_number", "applied_at", "state", "checked_at"}
        assert row["unmerged"]["state"] == (earlier.get("state") or "unknown")
    h.run("cf apply confirm " + h.token())
    assert h.stack.called == "UPDATE"
    h.run("cf plan " + FOLDER)
    assert "[!WARNING]" not in h.comments[-1]


def test_advice_counts_only_the_affected_folder(host, monkeypatch):
    h = host
    applied(h, 5)
    other(h)
    existing(h, h.stack, h.second)
    h.pulls["pulls/5"] = pull()
    respond(monkeypatch, h.second, CHANGES)
    h.run(f"cf plan {FOLDER},other")
    (line,) = [line for line in h.comments[-1].splitlines() if "/pull/5" in line]
    assert f"`{FOLDER}`" in line and line.endswith("This folder: 1 addition.")
    assert "1 removal" in h.comments[-1].splitlines()[0]


def test_merged_or_own_apply_has_no_advice(host):
    applied(host, 5)
    host.pulls["pulls/5"] = pull("closed", True)
    host.run("cf plan " + FOLDER)
    assert "[!WARNING]" not in host.comments[-1]


def test_advice_is_checked_again_at_the_prompt(host):
    applied(host, 5)
    host.pulls["pulls/5"] = pull("closed", True)
    host.run("cf plan " + FOLDER)
    host.pulls["pulls/5"] = pull()
    host.run("cf apply " + FOLDER)
    assert "is not merged" in host.comments[-1]


def test_failed_change_keeps_the_last_proven_apply(host):
    h = host
    applied(h, 5)
    h.pulls["pulls/5"] = pull()
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.data["output_keys"] = ["Missing"]
    h.run("cf apply confirm " + h.token(), "failed")
    assert h.db.get("stack#" + h.target["identity"])["last_apply"]["pr_number"] == 5


def test_destroy_advice_does_not_promise_safety_from_merging(host):
    h = host
    applied(h, 5)
    h.pulls["pulls/5"] = pull()
    h.run("cf plan --destroy " + FOLDER)
    text = h.comments[-1]
    assert "even after it is merged" in text and "update this branch" not in text
    h.run("cf destroy " + FOLDER)
    assert "even after it is merged" in h.comments[-1]
    h.run("cf destroy confirm " + h.token())
    assert "last_apply" not in h.db.get("stack#" + h.target["identity"])


# Automatic previews


@pytest.fixture
def auto(host):
    host.settings["auto_preview"] = True
    host.files = [{"filename": FOLDER + "/.openci_cf/template.yaml", "status": "modified"}]
    return host


@pytest.mark.parametrize("action,cause", [("opened", "opening this pull"), ("synchronize", "a push")])
def test_signed_event_previews_changed_folder(auto, action, cause):
    h = auto
    other(h)
    h.files.append({"filename": "README.md", "status": "modified"})
    event = h.push(action)
    run = h.run(event)
    assert run["jobs"] == [FOLDER] and run["trigger_event"] == action
    assert h.row["plan"]["change_set_id"] == CHANGE
    text = h.comments[-1]
    assert f"Automatic preview of changed folders · Commit `{SHA[:7]}`" in text
    assert f"started by {cause}" in text and f"`cf apply {FOLDER}`" in text
    assert h.accept(event) == {"created": False, "run_id": run["run_id"]}
    for phase in ("prepare", "finish"):
        h.step(phase)
    assert len(h.comments) == 2 and len(h.requests) == 1
    (row,) = snapshot("runs", "demo", None)[1]["runs"]
    assert row["trigger_event"] == action and row["pr_number"] == 7


def test_event_never_changes_a_stack(auto, monkeypatch):
    h = auto
    for method in ("execute_change_set", "delete_stack"):
        monkeypatch.setattr(FakeStack, method, lambda *a, **k: pytest.fail("mutation"))
    run = h.run(h.push("opened"))
    assert h.assumes == [h.settings["roles"]["preview"]]
    assert run["action"] == "plan" and "intent_id" not in run
    assert not any("confirm" in row["pk"] for row in h.db.table.scan()["Items"])
    assert not [r for r in h.db.table.scan()["Items"] if r["pk"].startswith("intent#")]


def test_automatic_preview_still_needs_every_gate(auto):
    h = auto
    h.run(h.push("opened"))
    h.approved = False
    h.run("cf apply " + FOLDER, "failed")
    assert "Current approval required" in h.comments[-1] and h.stack.called is None
    h.approved = True
    h.run("cf apply pipeline demo", "failed")
    assert "No current PR plan" in h.comments[-1]
    h.run("cf apply " + FOLDER)
    assert h.stack.called is None
    h.run("cf apply confirm " + h.token())
    assert h.stack.called == "CREATE"


@pytest.mark.parametrize("setting", [None, False, "true", 1])
def test_automatic_previews_are_opt_in(auto, monkeypatch, setting):
    h = auto
    h.settings["auto_preview"] = setting
    if setting is None:
        del h.settings["auto_preview"]
    with monkeypatch.context() as patch:
        patch.setattr(h, "github", lambda *a: pytest.fail("GitHub call"))
        assert status(h.push()) == (200, "auto_preview_disabled")
    assert not h.outer and not h.comments
    h.run("cf plan " + FOLDER)


def test_event_trust_and_stale_deliveries(auto):
    h = auto
    fork = {"sha": SHA, "repo": {"full_name": "fork/infra"}}
    assert status(h.push(head=fork))[0] == 403
    assert status(h.push(sender="stranger"))[0] == 403
    assert status(dict(h.push(), body=h.push("opened")["body"]))[0] == 403
    for action in ("reopened", "ready_for_review", "closed", "edited"):
        assert status(h.push(action)) == (200, "pull_request_action")
    base = {"ref": "release", "repo": {"full_name": h.settings["repo"]}}
    assert status(h.push(base=base)) == (200, "other_base_branch")
    old = (h.updated - timedelta(hours=1)).isoformat()
    assert status(h.push(updated_at=old))[0] == 400
    h.state = "closed"
    assert status(h.push()) == (200, "pull_request_not_open")
    h.state = "open"
    event = h.push()
    h.head, h.updated = NEXT, h.updated + timedelta(seconds=5)
    assert status(event) == (200, "pull_request_head_changed")
    assert not h.outer and not h.comments


def test_sender_without_write_access_starts_nothing(auto, monkeypatch):
    github_call = auto.github
    monkeypatch.setattr(
        auto,
        "github",
        lambda path, *a: (
            {"permission": "read"} if path.startswith("collaborators/") else github_call(path, *a)
        ),
    )
    assert status(auto.push())[0] == 400 and not auto.outer


def test_new_head_gets_its_own_preview_and_same_commit_can_return(auto):
    h = auto
    first = h.run(h.push("opened"))
    h.head, h.updated = NEXT, h.updated + timedelta(seconds=5)
    second = h.run(h.push())
    assert NEXT[:7] in h.comments[-1] and SHA not in h.comments[-1]
    h.head, h.updated = SHA, h.updated + timedelta(seconds=5)
    third = h.run(h.push())
    assert len({run["run_id"] for run in (first, second, third)}) == 3


def test_head_moved_before_prepare_offers_the_newer_preview(auto):
    h = auto
    h.run_id = h.accept(h.push())["run_id"]
    h.head = NEXT
    assert not h.step("prepare")["folders"]
    text = h.comments[-1]
    assert "Head moved" in text and "starts its own preview" in text and not h.requests


@pytest.mark.parametrize(
    "files,words",
    [
        ([], "`cf plan FOLDER`"),
        ([{"filename": FOLDER + "/app.py", "status": "modified"}], "`cf plan FOLDER`"),
        ([{"filename": FOLDER + "-old" + CONFIG, "status": "added"}], "`cf plan FOLDER`"),
        (
            [{"filename": ".openci_cf/pipelines/demo.yaml", "status": "modified"}],
            "`cf plan pipeline demo`",
        ),
        ([{"filename": FOLDER + CONFIG, "status": "removed"}], "The stacks stay as they are"),
        (
            [{"filename": "new/x.yaml", "previous_filename": FOLDER + CONFIG, "status": "renamed"}],
            "never deletes a stack",
        ),
    ],
)
def test_nothing_to_preview_is_one_clear_skip(auto, files, words):
    h = auto
    h.files = files
    run = h.run(h.push())
    (text,) = h.comments
    assert text.startswith("### Preview skipped: no registered folder to preview")
    assert words in text and "Nothing ran" in text
    assert run["skipped"] == "no_match" and not h.requests
    (row,) = snapshot("runs", "demo", None)[1]["runs"]
    assert row["skipped"] == "no_match"
    h.run("cf apply " + FOLDER, "failed")


def test_last_of_many_files_counts(auto):
    h = auto
    other(h)
    h.files = [{"filename": f"docs/{n}", "status": "added"} for n in range(100)]
    h.files += [
        {"filename": "other" + CONFIG, "status": "modified"},
        {"filename": "moved.yaml", "previous_filename": FOLDER + CONFIG, "status": "renamed"},
    ]
    run = h.run(h.push())
    assert run["jobs"] == ["other"] and run["unpreviewed"] == [FOLDER]
    assert "removes the config" in h.comments[-1]


def test_incomplete_or_excessive_file_lists_fail_visibly(auto, monkeypatch):
    h = auto
    github_call = h.github
    with monkeypatch.context() as patch:
        patch.setattr(
            h,
            "github",
            lambda path, *a: (
                dict(github_call(path, *a), changed_files=3001)
                if path == "pulls/7"
                else github_call(path, *a)
            ),
        )
        h.run(h.push(), "failed")
    assert "Incomplete list of changed files" in h.comments[-1]
    names = [f"stack{n}" for n in range(21)]
    for name in names:
        h.settings["targets"][name] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/{name}")
    h.files = [{"filename": name + CONFIG, "status": "added"} for name in names]
    h.run(h.push("opened"), "failed")
    assert "Too many changed folders" in h.comments[-1] and "up to 20" in h.comments[-1]
    assert not h.requests


def test_turning_previews_off_stops_an_accepted_event(auto):
    h = auto
    h.run_id = h.accept(h.push())["run_id"]
    h.settings["auto_preview"] = False
    assert not h.step("prepare")["folders"] and not h.requests
    assert "Automatic previews disabled" in h.comments[-1]


def test_concurrent_push_is_skipped_and_not_queued(auto):
    h = auto
    first = h.accept(h.push("opened"))["run_id"]
    h.run_id = first
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.head, h.updated = NEXT, h.updated + timedelta(seconds=5)
    h.run(h.push(), "failed")
    text = h.comments[-1]
    assert f"Preview skipped for `{FOLDER}`. Target busy" in text
    assert "Nothing was queued" in text and f"`cf plan {FOLDER}`" in text and first in text
    h.run_id = first
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    h.step("finish")
    assert "has a newer commit" in h.comments[-1]
    assert all("ended" in text for text in h.edits.values())


def test_push_with_new_inputs_for_a_pending_create_explains_recovery(auto):
    h = auto
    h.run(h.push("opened"))
    h.data = dict(DATA, template_body=DATA["template_body"] + "\n# edit")
    h.head, h.updated = NEXT, h.updated + timedelta(seconds=5)
    h.runner_exit = 1
    h.run(h.push(), "failed")
    text = h.comments[-1]
    assert "Pending CREATE inputs changed" in text and "ask an operator" in text
    assert h.stack.called is None and h.stack.status == "REVIEW_IN_PROGRESS"


def test_config_error_in_one_changed_folder_keeps_the_other_result(auto, monkeypatch):
    h = auto
    other(h)
    h.files.append({"filename": "other" + CONFIG, "status": "modified"})
    read = github.GitHub.file
    monkeypatch.setattr(
        github.GitHub,
        "file",
        lambda git, sha, name: "bad: [private" if name.startswith("other/") else read(git, sha, name),
    )
    h.run(h.push(), "infrastructure_error")
    text = h.comments[-1]
    assert (
        "**`other`** `other/.openci_cf/config.yaml` is not valid YAML at line 1. Job not dispatched."
        in text
    )
    assert f"**`{FOLDER}`** 1 addition" in text and "private" not in text


def test_folder_named_like_a_command_word_is_not_offered_directly():
    from openci_cf.hosted.report import request

    assert request("apply", "pipeline") == "a pipeline that lists only `pipeline`"
    assert github.command(request("apply", FOLDER).strip("`"))["folders"] == [FOLDER]


def test_abort_keeps_proven_folders_in_the_reply(host):
    h = host
    other(h)
    h.run_id = h.accept(h.hook(f"cf plan {FOLDER},other"))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    h.step("submit", folder="other")
    h.step("abort")
    text = h.comments[-1]
    assert "**`other`** result unknown" in text and f"**`{FOLDER}`** 1 addition" in text
    assert "Do not resubmit" in text
