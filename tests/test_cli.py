import json
import sqlite3

import pytest
from botocore.stub import ANY
from conftest import ACCOUNT, ARN, DATA, NAME, NOW, describe, execute, missing, preview, review


def test_full_lifecycle(aws):
    run = aws.run
    preview(aws)
    planned = run("plan", aws.config)
    assert planned["plan"]["changes"][1]["Replacement"] == "True"
    assert b"private" not in aws.db.read_bytes()
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    review(aws)
    refreshed = run("plan", aws.config)
    assert refreshed["change_set_id"] == planned["change_set_id"]
    run("apply", planned["run_id"], ok=False)
    token = run("apply", refreshed["run_id"])["confirm"]
    assert token.encode() not in aws.db.read_bytes()
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    review(aws)
    execute(aws)
    result = run("apply", "confirm", token)
    assert result["result"]["outputs"] == {"URL": "public"}
    assert 15 in aws.delays
    run("apply", "confirm", token, ok=False)
    assert run("show", refreshed["run_id"])["state"] == "succeeded"
    for mode in ["ok", "empty"]:
        preview(aws, "UPDATE", mode)
        plan = run("plan", aws.config)
        assert plan["operation"] == "UPDATE"
        token = run("apply", plan["run_id"])["confirm"]
        aws.caller()
        describe(aws)
        review(aws, mode)
        if mode == "ok":
            execute(aws, "UPDATE_COMPLETE")
        else:
            describe(aws)
        result = run("apply", "confirm", token)["result"]
        assert bool(result.get("no_change")) == (mode == "empty")
    aws.caller()
    describe(aws)
    assert run("report", aws.config)["outputs"] == {"URL": "public"}
    aws.caller()
    aws.cf.add_response("detect_stack_drift", {"StackDriftDetectionId": "d"}, {"StackName": ARN})
    for state in ("DETECTION_IN_PROGRESS", "DETECTION_COMPLETE"):
        aws.cf.add_response(
            "describe_stack_drift_detection_status",
            {
                "StackId": ARN,
                "StackDriftDetectionId": "d",
                "DetectionStatus": state,
                "StackDriftStatus": "DRIFTED",
                "Timestamp": NOW,
            },
            {"StackDriftDetectionId": "d"},
        )
    assert run("drift", aws.config)["status"] == "DRIFTED"
    inventory(aws)
    plan = run("plan", "--destroy", aws.config)
    assert len(plan["plan"]["resources"]) == 1
    run("apply", plan["run_id"], ok=False)
    token = run("destroy", plan["run_id"])["confirm"]
    inventory(aws)
    aws.cf.add_response("delete_stack", {}, {"StackName": ARN, "ClientRequestToken": ANY})
    describe(aws, "DELETE_IN_PROGRESS")
    missing(aws, ARN)
    assert run("destroy", "confirm", token)["result"]["status"] == "NOT_FOUND"
    assert 60 in aws.delays
    assert run("history")[0]["state"] == "succeeded"
    aws.run("plan", "--destroy", aws.config, ok=False)


def inventory(aws, name="Thing"):
    aws.caller()
    describe(aws)
    resource = {
        "LogicalResourceId": name,
        "ResourceType": "AWS::S3::Bucket",
        "ResourceStatus": "CREATE_COMPLETE",
        "LastUpdatedTimestamp": NOW,
    }
    aws.cf.add_response(
        "list_stack_resources", {"StackResourceSummaries": [resource]}, {"StackName": ARN}
    )


@pytest.mark.parametrize("mode", ["wrong", "bad", "stale"])
def test_failed_create_keeps_identity_for_destroy(aws, mode):
    preview(aws, mode=mode)
    aws.run("plan", aws.config, ok=False)
    failed = aws.run("history")[0]
    assert aws.run("show", failed["run_id"])["stack_id"] == ARN
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    assert aws.run("plan", aws.config, "--destroy")["stack_id"] == ARN


def test_changed_inventory(aws):
    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN)))
    inventory(aws)
    plan = aws.run("plan", aws.config, "--destroy")
    token = aws.run("destroy", plan["run_id"])["confirm"]
    inventory(aws, "Other")
    assert "inventory" in aws.run("destroy", "confirm", token, ok=False)["error"]


def test_no_adoption(aws):
    aws.caller()
    aws.cf.add_response(
        "describe_stacks",
        {
            "Stacks": [
                {
                    "StackName": NAME,
                    "StackId": ARN,
                    "CreationTime": NOW,
                    "StackStatus": "CREATE_COMPLETE",
                }
            ]
        },
        {"StackName": NAME},
    )
    assert "adoption" in aws.run("plan", aws.config, ok=False)["error"]


@pytest.mark.parametrize(
    "failure", ["account", "gate", "pin", "expired", "obsolete", "rollback", "version"]
)
def test_mutation_failure(aws, monkeypatch, failure):
    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN)))
    preview(aws, "UPDATE")
    run_id = aws.run("plan", aws.config)["run_id"]
    token = aws.run("apply", run_id)["confirm"]
    if failure == "account":
        aws.caller("999999999999")
    if failure == "gate":
        monkeypatch.delenv("OPENCI_CF_ENABLE_APPLY")
    if failure == "pin":
        aws.config.write_text(aws.config.read_text().replace("private", "different"))
    if failure == "expired":
        with sqlite3.connect(aws.db) as db:
            db.execute("UPDATE runs SET expires=1")
    if failure == "version":
        aws.caller()
        describe(aws, LastUpdatedTime=NOW)
    if failure in ("obsolete", "rollback"):
        aws.caller()
        describe(aws)
        review(aws, "stale" if failure == "obsolete" else "ok")
        if failure == "rollback":
            execute(aws, "UPDATE_ROLLBACK_COMPLETE")
    aws.run("apply", "confirm", token, ok=False)
    assert aws.run("show", run_id)["state"] != "succeeded"


@pytest.mark.parametrize(
    "bad",
    [
        {"capabilities": ["unknown"]},
        {"output_keys": ["ABC", "Abc"]},
        {"parameters": {"Bad": 42}},
        {"apply": True},
        {"cloudformation_stack_id": ARN + "?"},
        {"cloudformation_stack_id": ARN.replace(ACCOUNT, "000000000000")},
        {"template": "../file"},
    ],
)
def test_invalid_before_aws(aws, bad):
    aws.config.write_text(json.dumps(DATA | bad))
    aws.run("plan", aws.config, ok=False)
    assert aws.run("history") == []


def test_reverse_pipeline_checkpoint(aws, tmp_path):
    pipeline = tmp_path / "flow.yaml"
    pipeline.write_text("steps:\n  - folder: one\n  - parallel:\n    - folder: two\n")
    for name in ["one", "two"]:
        (tmp_path / name).write_text(
            json.dumps(dict(DATA, stack_name=name, cloudformation_stack_id=ARN.replace(NAME, name)))
        )
    for name in ["two", "one"]:
        aws.caller()
        missing(aws, ARN.replace(NAME, name))
    first, second = aws.run("plan", "--destroy", "--pipeline", pipeline)
    assert [first["name"], second["name"]] == ["two", "one"]
    assert "checkpoint" in aws.run("destroy", second["run_id"], ok=False)["error"]
    token = aws.run("destroy", first["run_id"])["confirm"]
    aws.caller()
    missing(aws, first["stack_id"])
    aws.run("destroy", "confirm", token)
    pipeline.write_text("steps: []")
    assert "Pipeline changed" in aws.run("destroy", second["run_id"], ok=False)["error"]


def test_abandon_only_closes_local_run(aws):
    preview(aws)
    run_id = aws.run("plan", aws.config)["run_id"]
    token = aws.run("apply", run_id)["confirm"]
    assert aws.run("abandon", run_id)["state"] == "abandoned"
    aws.run("apply", "confirm", token, ok=False)
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    result = aws.run("report", aws.config)
    assert result["stack_id"] == ARN and result["status"] == "REVIEW_IN_PROGRESS"


def test_pipeline_failure_cannot_approve_partial_preview(aws, tmp_path):
    p = tmp_path / "pipeline"
    p.write_text("steps:\n  - folder: config.json\n  - folder: other\n")
    (tmp_path / "other").write_text(json.dumps(dict(DATA, stack_name="other")))
    preview(aws)
    aws.caller("999999999999")
    aws.run("plan", "--pipeline", p, ok=False)
    failed, partial = aws.run("history")
    assert failed["state"] == "failed" and partial["state"] == "planned"
    aws.run("apply", partial["run_id"], ok=False)


def test_account_and_folder_both_required(aws):
    data = DATA.copy()
    del data["apply"]
    aws.config.write_text(json.dumps(data))
    preview(aws)
    run_id = aws.run("plan", aws.config)["run_id"]
    assert "gate" in aws.run("apply", run_id, ok=False)["error"]


def test_example_loads(aws):
    from pathlib import Path

    from openci_cf import config

    path = Path(__file__).resolve().parents[1] / "examples/pipeline.yaml"
    (folder,) = config.folders([], path, False)
    cfg = config.load(folder)
    assert "!Ref Message" in cfg["inputs"][0]
    assert cfg["keys"] == ["ParameterName"]


def test_pending_create_replan_binds_aws_inputs(aws):
    aws.config.write_text(json.dumps(dict(DATA, apply={"allow": False})))
    preview(aws)
    first = aws.run("plan", aws.config)
    aws.config.write_text(json.dumps(DATA))
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    review(aws)
    second = aws.run("plan", aws.config)
    assert first["change_set_id"] == second["change_set_id"]
    token = aws.run("apply", second["run_id"])["confirm"]
    aws.config.write_text(json.dumps(dict(DATA, parameters={"Message": "changed"})))
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    assert "no matching" in aws.run("plan", aws.config, ok=False)["error"]
    aws.run("apply", "confirm", token, ok=False)


def test_invalid_outputs_cannot_prove_apply(aws):
    preview(aws, "CREATE")
    run_id = aws.run("plan", aws.config)["run_id"]
    token = aws.run("apply", run_id)["confirm"]
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    review(aws)
    execute(aws)

    def strip_outputs(parsed, **kwargs):
        if parsed.get("Stacks"):
            parsed["Stacks"][0].pop("Outputs", None)

    aws.clients["cloudformation"].meta.events.register(
        "after-call.cloudformation.DescribeStacks", strip_outputs
    )
    assert "output missing" in aws.run("apply", "confirm", token, ok=False)["error"]
    assert aws.run("show", run_id)["state"] == "failed"


@pytest.mark.parametrize("remote", [False, True])
def test_later_checkpoint_superseded_during_grace(aws, tmp_path, monkeypatch, remote):
    pipeline = tmp_path / "flow.yaml"
    pipeline.write_text("steps:\n  - folder: later\n  - folder: config.json\n")
    later = tmp_path / "later"
    other = ARN.replace(NAME, "other")
    later.write_text(json.dumps(dict(DATA, stack_name="other", cloudformation_stack_id=other)))
    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN)))
    inventory(aws)
    aws.caller()
    missing(aws, other)
    first, second = aws.run("plan", "--destroy", "--pipeline", pipeline)
    token = aws.run("destroy", first["run_id"])["confirm"]

    def supersede(seconds):
        assert seconds == 60
        aws.caller()
        missing(aws, other)
        aws.run("plan", "--destroy", later)

    monkeypatch.setattr("time.sleep", supersede)
    args = ["--engine"] if remote else []
    error = aws.run("destroy", "confirm", token, *args, ok=False)["error"]
    assert "Later checkpoint superseded" in error
    assert aws.run("show", second["run_id"])["state"] == "superseded"
    assert aws.run("show", first["run_id"])["state"] == "failed"


def seed_update(aws):
    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN)))
    preview(aws, "UPDATE", "empty")
    plan = aws.run("plan", aws.config)
    token = aws.run("apply", plan["run_id"])["confirm"]
    aws.caller()
    describe(aws)
    review(aws, "empty")
    describe(aws)
    assert aws.run("apply", "confirm", token)["result"]["no_change"]


def test_seeded_update_persists_verified_arn_and_refuses_replacement(aws):
    seed_update(aws)
    aws.config.write_text(json.dumps(DATA))
    aws.caller()
    describe(aws)
    assert aws.run("report", aws.config)["stack_id"] == ARN
    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN + "b")))
    assert "conflict" in aws.run("report", aws.config, ok=False)["error"]


@pytest.mark.parametrize("terminal", ["DELETE_COMPLETE", "NOT_FOUND"])
def test_delete_finished_during_grace_releases_recorded_arn(aws, terminal):
    seed_update(aws)
    aws.caller()
    describe(aws, "DELETE_IN_PROGRESS")
    plan = aws.run("plan", "--destroy", aws.config)
    token = aws.run("destroy", plan["run_id"])["confirm"]
    aws.caller()
    if terminal == "DELETE_COMPLETE":
        describe(aws, terminal)
    else:
        missing(aws, ARN)
    assert aws.run("destroy", "confirm", token)["result"]["status"] == terminal
    with sqlite3.connect(aws.db) as db:
        assert not db.execute("SELECT * FROM stacks").fetchall()
