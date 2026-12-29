"""Offline reads from the actual hosted registry and CLI journal."""

import json
import sqlite3
from unittest.mock import patch

import pytest
from conftest import ACCOUNT, CHANGE, REGION, preview
from test_hosted import FOLDER

from openci_cf.console import snapshot
from openci_cf.hosted.registry import folder_key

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


def test_rejected_dispatch_is_not_unresolved(host):
    host.ack = {"status": "error", "errors": ["private"]}
    host.run("cf plan " + FOLDER, "infrastructure_error")
    (row,) = snapshot("runs", "demo", None)[1]["runs"]
    assert host.row["dispatch_possible"] is False
    assert "reconciliation" not in row


def test_local_console(aws):
    assert snapshot(None, None, aws.db)[0] == 503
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
