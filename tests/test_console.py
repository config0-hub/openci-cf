"""Offline reads from the actual hosted registry and CLI journal."""

import io
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from conftest import ACCOUNT, ARN, CHANGE, REGION, describe, preview, review
from test_engine import staged_delete
from test_hosted import FOLDER

from openci_cf.cloudformation import SETTLED_ERRORS
from openci_cf.console import snapshot
from openci_cf.hosted.registry import folder_key
from openci_cf.hosted.report import ENDED
from openci_cf.hosted.review import outline

pytest_plugins = ["test_hosted"]


def test_hosted_review(host):
    assert snapshot("runs", "demo", None)[1]["runs"] == []
    assert snapshot("missing", "demo", None)[0] == 503
    plan = host.run("cf plan " + FOLDER)
    host.run("cf apply " + FOLDER)
    token = host.token()
    host.run("cf apply confirm " + token)
    host.run("cf drift " + FOLDER)
    host.run("cf plan --destroy " + FOLDER)
    status, body = snapshot("runs", "demo", None)
    assert status == 200
    rows = body["runs"]
    assert len(rows) == 5
    review = next(r for r in rows if r["run_id"] == plan["run_id"])
    assert review["change_set_id"] == CHANGE
    assert review["pr_number"] == 7 and review["repo_name"] == host.settings["repo"]
    assert review["changes"][0]["LogicalResourceId"] == "Demo"
    assert next(r for r in rows if r["action"] == "drift")["drift_detected"] is True
    assert next(r for r in rows if r["action"] == "plan_destroy")["resources"]
    assert sum(bool(r.get("request_only")) for r in rows) == 1
    for hidden in (token, "private", "intent_id", "sensitive-output", "artifact_pin", "fingerprint"):
        assert hidden not in str(body)


def test_paginated_scoped_history(host):
    db = host.db
    request = {"action": "drift", "folders": [FOLDER], "padding": "x" * 300000}
    db.accept(dict(host.settings, trigger_id="other"), "api", "excluded", request)
    ids = []
    for n in range(5):
        host.now += 1
        run, _ = db.accept(host.settings, "api", str(n), request)
        ids.append(run["run_id"])
    # The underlying index response is bigger than one DynamoDB page.
    page = db.table.query(
        IndexName="repo_created",
        KeyConditionExpression="gsi1pk = :scope",
        ExpressionAttributeValues={":scope": "repo#demo"},
    )
    assert page["LastEvaluatedKey"]
    code, data = snapshot("runs", "demo", None)
    assert code == 200
    assert [r["run_id"] for r in data["runs"]] == ids[::-1]
    assert "padding" not in str(data)


def test_incomplete_and_failed_drift(host):
    db = host.db
    names = ["missing", "failed", "incomplete", "clean", "drifted", "mismatch"]
    run, _ = db.accept(host.settings, "api", "multi", {"action": "drift", "folders": names})
    run["status"] = "succeeded"
    db.put(run)
    for name in names[1:]:
        row = {
            "pk": run["pk"],
            "sk": folder_key(name),
            "folder": name,
            "status": "failed" if name == "failed" else "succeeded",
        }
        if name != "incomplete":
            row["drift_detected"] = name == "drifted"
        if name == "mismatch":
            row["stack_status"] = "DRIFTED"
        db.put(row)
    rows = snapshot("runs", "demo", None)[1]["runs"]
    assert [r.get("drift_detected") for r in rows] == [None, None, None, False, True, None]
    assert len({r["folder_key"] for r in rows}) == len(names)
    run["status"] = "infrastructure_error"
    db.put(run)
    mixed = snapshot("runs", "demo", None)[1]["runs"]
    assert [r.get("drift_detected") for r in mixed] == [None, None, None, False, True, None]
    assert mixed[3]["folder_status"] == "succeeded" and mixed[3]["status"] == "infrastructure_error"


@pytest.mark.parametrize(
    "action,first,second", [("apply", FOLDER, "other"), ("destroy", "other", FOLDER)]
)
def test_pipeline_request_uses_prepared_checkpoint(host, action, first, second):
    host.settings["targets"]["other"] = dict(host.target, identity=f"{ACCOUNT}/{REGION}/other")
    host.pipeline = {"steps": [{"parallel": [{"folder": FOLDER}, {"folder": "other"}]}]}
    if action == "destroy":
        for name, stack in [(FOLDER, host.stack), ("other", host.second)]:
            host.settings["targets"][name]["stack_id"] = stack.arn
            stack.status = "CREATE_COMPLETE"
    host.run("cf plan " + ("--destroy " if action == "destroy" else "") + "pipeline demo")
    failed = host.run(f"cf {action} pipeline demo step 2", "failed")
    issued = host.run(f"cf {action} pipeline demo")
    confirmed = host.run(f"cf {action} confirm " + host.token())
    rows = snapshot("runs", "demo", None)[1]["runs"]
    for run, folder in [(issued, first), (failed, second), (confirmed, first)]:
        (row,) = [r for r in rows if r["run_id"] == run["run_id"]]
        assert row["folder"] == folder and row["request_only"] == (run is not confirmed)


def test_unresolved_dispatch_warning(host, monkeypatch):
    host.run("cf plan " + FOLDER)
    host.run("cf apply " + FOLDER)
    execute = host.engine

    def timeout(payload):
        execute(payload)
        trigger = payload["trigger_id"]
        result = {
            "trigger_id": trigger,
            "status": "failed",
            "steps": [],
            "error": "codebuild_timed_out_without_result",
        }
        host.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(result).encode())

    monkeypatch.setattr(host, "engine", timeout)
    run = host.run("cf apply confirm " + host.token(), "infrastructure_error")
    assert host.stack.called == "CREATE"
    assert host.db.get("stack#" + host.target["identity"])["owner"] == run["run_id"]
    rows = snapshot("runs", "demo", None)[1]["runs"]
    (row,) = [r for r in rows if r["run_id"] == run["run_id"]]
    assert "Do not resubmit" in row["reconciliation"]
    assert row["reconciliation"] in host.comments[-1]
    assert "reason" not in row


def change_row():
    """Return the newest confirmation attempt as the browser receives it."""
    rows = snapshot("runs", "demo", None)[1]["runs"]
    return next(r for r in rows if r.get("request_only") is False)


@pytest.mark.parametrize(
    "operation,status", [("UPDATE", "UPDATE_ROLLBACK_COMPLETE"), ("CREATE", "ROLLBACK_COMPLETE")]
)
def test_failed_change_reports_its_verified_stack_status(host, monkeypatch, operation, status):
    h = host
    if operation == "UPDATE":
        h.target["stack_id"], h.stack.status = ARN, "CREATE_COMPLETE"
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    execute = h.stack.execute_change_set

    def roll_back(**kwargs):
        execute(**kwargs)
        h.stack.status, h.runner_exit = status, 1

    monkeypatch.setattr(h.stack, "execute_change_set", roll_back)
    h.run("cf apply confirm " + h.token(), "failed")
    row = change_row()
    assert row["ended_status"] == status and "not_started" not in row and "confirmation" not in row
    assert "stack_status" not in row and "reason" not in row
    assert f"Stack execution ended in {status}" in h.comments[-1] and "Apply failed" in h.comments[-1]


def test_change_refused_during_grace_never_started(host):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run_id = h.accept(h.hook("cf apply confirm " + h.token()))["run_id"]
    h.now += h.step("prepare")["wait"]
    h.approved = False
    h.step("submit", folder=FOLDER)
    h.step("finish")
    row = change_row()
    assert row["not_started"] is True and "ended_status" not in row and "confirmation" not in row
    assert "Apply not started" in h.comments[-1] and "Confirmed by" in h.comments[-1]


@pytest.mark.parametrize("reason", ["Stack changed", "Requested stack output missing"])
def test_settled_failure_without_a_status_claims_neither(host, reason):
    """A missing output can follow a completed change, so the job's failure alone proves no status."""
    run, _ = host.db.accept(
        host.settings, "github", "1", {"action": "apply", "confirm": "a", "folders": [FOLDER]}
    )
    run.update(status="failed", jobs=[FOLDER])
    host.db.put(run)
    row = {"pk": run["pk"], "sk": folder_key(FOLDER), "folder": FOLDER, "status": "failed"}
    host.db.put(dict(row, dispatch_possible=True, reason=reason))
    assert not {"ended_status", "not_started", "reconciliation"} & set(change_row())
    assert reason not in str(change_row())


@pytest.mark.parametrize("cause", ["wrong", "expired", "unapproved", "unread", "waiting"])
def test_refused_confirmation_is_not_a_confirmed_change(host, monkeypatch, cause):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    token = "00000000" if cause == "wrong" else h.token()
    h.now += 900 if cause == "expired" else 0
    h.approved = cause != "unapproved"
    if cause == "waiting":
        h.accept(h.hook("cf apply confirm " + token))
    else:
        if cause == "unread":
            call = h.github

            def lost(path, *args):
                if path.startswith("pulls/7/reviews"):
                    raise OSError("private")
                return call(path, *args)

            monkeypatch.setattr(h, "github", lost)
        h.run("cf apply confirm " + token, "infrastructure_error" if cause == "unread" else "failed")
    row = change_row()
    assert row["confirmation"] == {"unread": "unverified", "waiting": "pending"}.get(cause, "refused")
    assert "ended_status" not in row and "not_started" not in row and "private" not in str(row)


def test_every_reported_end_is_a_settled_error():
    assert set(ENDED) < SETTLED_ERRORS


def test_rejected_dispatch_is_not_unresolved(host):
    host.ack = {"status": "error", "errors": ["private"]}
    host.run("cf plan " + FOLDER, "infrastructure_error")
    (row,) = snapshot("runs", "demo", None)[1]["runs"]
    assert host.row["dispatch_possible"] is False
    assert "reconciliation" not in row


def test_local_console(aws):
    code, body = snapshot(None, None, aws.db)
    assert code == 503
    assert "Retry checks the same path" in body["error"]
    assert "restart" in body["error"].lower() and "--db PATH" in body["error"]
    assert "OPENCI_CF_DB" in body["error"] and str(aws.db) not in body["error"]
    assert not aws.db.exists()
    aws.run("history")
    assert snapshot(None, None, aws.db)[1]["runs"] == []
    preview(aws)
    plan = aws.run("plan", aws.config)
    approval = aws.run("apply", plan["run_id"])
    before = aws.db.read_bytes(), aws.db.stat().st_mtime_ns
    with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
        code, data = snapshot(None, None, aws.db)
    connect.assert_called_once_with(aws.db.as_uri() + "?mode=ro", uri=True)
    assert code == 200
    (row,) = data["runs"]
    assert row["status"] == "ready" and row["changes"][1]["Replacement"] == "True"
    assert approval["confirm"] not in json.dumps(data)
    assert (aws.db.read_bytes(), aws.db.stat().st_mtime_ns) == before


def test_local_observation_failure(aws, monkeypatch):
    preview(aws)
    plan = aws.run("plan", aws.config)
    token = aws.run("apply", plan["run_id"])["confirm"]
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    review(aws)
    aws.cf.add_response("execute_change_set", {})
    aws.cf.add_client_error("describe_stack_events", "AccessDenied", expected_params={"StackName": ARN})
    active = []
    monkeypatch.setattr("time.sleep", lambda _: active.extend(snapshot(None, None, aws.db)[1]["runs"]))
    error = aws.run("apply", "confirm", token, ok=False)["error"]
    assert active[0]["status"] == "executing" and "reconciliation" not in active[0]
    assert "Do not resubmit" in error
    assert "AccessDenied" in aws.run("show", plan["run_id"])["error"]
    (row,) = snapshot(None, None, aws.db)[1]["runs"]
    assert row["status"] == "executing" and row["reconciliation"] == error
    assert "AccessDenied" not in str(row) and "error" not in row
    aws.run("abandon", plan["run_id"])
    (closed,) = snapshot(None, None, aws.db)[1]["runs"]
    assert closed["status"] == "abandoned" and "reconciliation" not in closed


@pytest.mark.parametrize(
    "ack, status",
    [
        (None, "submitted"),
        ({"status": "error", "error": "lost"}, "submitting"),
        ({"status": "error", "errors": ["refused"]}, "failed"),
    ],
)
def test_local_engine_submission(aws, monkeypatch, ack, status):
    staged_delete(aws, monkeypatch, ack)
    (row,) = snapshot(None, None, aws.db)[1]["runs"]
    assert row["status"] == status
    assert ("Do not resubmit" in row.get("reconciliation", "")) == (status == "submitting")


@pytest.mark.parametrize("timeout", [False, True], ids=["pending", "timeout"])
def test_local_engine_collection_without_verified_result(aws, monkeypatch, timeout):
    run_id = staged_delete(aws, monkeypatch, None, existing=True)["run_id"]
    before = snapshot(None, None, aws.db)[1]["runs"]
    if timeout:
        raw = {
            "trigger_id": run_id,
            "status": "failed",
            "error": "codebuild_timed_out_without_result",
            "steps": [],
        }
        aws.s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(raw).encode())})
    else:
        aws.s3.add_client_error("get_object", "NoSuchKey")
    error = aws.run("collect", run_id, ok=False)["error"]
    assert ("Do not resubmit" in error) == timeout
    (row,) = snapshot(None, None, aws.db)[1]["runs"]
    assert [row] == before and row["status"] == "submitted"
    assert "reconciliation" not in row and "error" not in row


def test_partial_report(host, monkeypatch):
    host.settings["targets"]["other"] = dict(
        host.target, identity=f"{ACCOUNT}/{REGION}/other", stack_id=host.second.arn
    )
    host.target["stack_id"] = host.stack.arn
    host.stack.status = host.second.status = "CREATE_COMPLETE"

    def denied(**kwargs):
        host.runner_exit = 1
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "private"}}, "DescribeStacks")

    monkeypatch.setattr(host.second, "describe_stacks", denied)
    run = host.run(f"cf report {FOLDER},other", "failed")
    assert host.db.get(run["pk"], folder_key(FOLDER))["output_keys"] == ["URL"]
    good, failed = snapshot("runs", "demo", None)[1]["runs"]
    assert good["status"] == failed["status"] == "failed"
    assert good["folder_status"] == "succeeded" and good["stack_status"] == "CREATE_COMPLETE"
    assert failed["folder_status"] == "failed"
    assert "sensitive-output" not in str(good) and "private" not in str(failed)


def test_console_and_comments_share_one_wording():
    """console.test.cjs checks the same file against the browser code."""
    for case in json.loads(Path(__file__).with_name("plan_outlines.json").read_text()):
        assert outline(case["plan"]).replace("`", "") == case["outline"]
