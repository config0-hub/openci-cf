import base64
import io
import json
import os
from pathlib import Path
import runpy
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

from botocore.stub import ANY
import pytest

from openci_cf import cloudformation as cf, engine, publisher
from conftest import (
    ACCOUNT,
    ARN,
    BODY,
    CHANGE,
    NAME,
    REGION,
    describe,
    execute,
    missing,
    preview,
    review,
)


def env(method="create"):
    return dict(
        EXECUTION_ID="order",
        METHOD=method,
        TARGET_AWS_ACCOUNT=ACCOUNT,
        CFN_REGION=REGION,
        CFN_STACK_NAME=NAME,
        CFN_DEADLINE=str(time.time() + 100),
        CFN_OUTPUT_KEYS='["URL"]',
        CFN_PARAMETERS='{"Message":"private"}',
        CFN_CAPABILITIES='["CAPABILITY_IAM"]',
        CFN_TEMPLATE_BODY=BODY,
    )


def envelope(output, success=True, trigger="order"):
    return dict(
        status=success,
        execution_result=dict(
            trigger_id=trigger, status="succeeded" if success else "failed", steps=[{"output": output}]
        ),
    )


def read(values, op="CREATE"):
    return publisher.read_cloudformation_result(
        values,
        trigger_id="order",
        operation=op,
        account=ACCOUNT,
        name=NAME,
        region=REGION,
        stack_id=None if op == "CREATE" else ARN,
    )


@pytest.mark.parametrize("operation", ["CREATE", "UPDATE", "DELETE"])
def test_publisher_worker(aws, capsys, operation):
    values = env("destroy" if operation == "DELETE" else "create")
    if operation != "CREATE":
        values["CFN_STACK_ID"] = ARN
    if operation == "DELETE":
        aws.caller()
        describe(aws, "DELETE_IN_PROGRESS")
        missing(aws, ARN)
    else:
        preview(aws, operation)
        execute(aws, operation + "_COMPLETE")
    assert cf.worker(values) == 0
    output = capsys.readouterr().out
    assert "private" not in output
    result = read(envelope(output), operation)
    assert result["success"] and result["stack_id"] == ARN
    with pytest.raises(ValueError):
        read(envelope(output + output), operation)
    with pytest.raises(ValueError):
        read(envelope(output, trigger="other"), operation)
    with pytest.raises(ValueError):
        read(envelope(output.replace(ARN, ARN + "x", 1)), operation)
    if operation == "CREATE":
        partial = output.splitlines()[0]
        assert read(envelope(partial, False)) == {"stack_id": ARN, "success": False}
        with pytest.raises(ValueError):
            read(envelope(partial))
        with pytest.raises(ValueError):
            read(envelope(output.replace(CHANGE, CHANGE + "x", 1)))
        with pytest.raises(ValueError):
            read(envelope(output.replace("CREATE_COMPLETE", "ROLLBACK_COMPLETE")))


@pytest.mark.parametrize(
    "case", ["timeout", "malformed", "missing_arn", "failure", "delete_failed", "access"]
)
def test_worker_failure(aws, capsys, case):
    values = env()
    if case == "timeout":
        values["CFN_DEADLINE"] = "0"
    if case == "malformed":
        values["CFN_PARAMETERS"] = "private"
    if case == "missing_arn":
        values["METHOD"] = "destroy"
    if case == "failure":
        preview(aws)
        execute(aws, "ROLLBACK_COMPLETE")
    if case == "delete_failed":
        values.update(METHOD="destroy", CFN_STACK_ID=ARN)
        aws.caller()
        describe(aws)
        aws.cf.add_response("delete_stack", {}, dict(StackName=ARN, ClientRequestToken=ANY))
        describe(aws, "DELETE_FAILED")
    if case == "access":
        aws.caller()
        aws.cf.add_client_error(
            "describe_stacks", "AccessDenied", "private", expected_params=dict(StackName=NAME)
        )
    assert cf.worker(values) == 1
    output = capsys.readouterr().out
    assert "private" not in output
    assert cf.RESULT in output
    if case == "failure":
        assert read(envelope(output, False)) == dict(stack_id=ARN, success=False)
    else:
        with pytest.raises(ValueError):
            read(envelope(output, False), "DELETE" if values["METHOD"] == "destroy" else "CREATE")


@pytest.mark.parametrize("method", ["create", "destroy"])
def test_publisher_stages_only_worker(monkeypatch, method):
    helper = Mock()
    monkeypatch.setitem(
        sys.modules,
        "config0_publisher.cloud.aws.codebuild_srcfile_helper",
        SimpleNamespace(CodebuildSrcFileHelper=helper),
    )
    monkeypatch.setitem(
        sys.modules, "config0_publisher.serialization", SimpleNamespace(b64_encode=json.dumps)
    )
    for k, v in dict(
        env(method),
        STATEFUL_ID="id",
        TMP_BUCKET="tmp",
        LOG_BUCKET="log",
        REMOTE_STATEFUL_BUCKET="state",
        BUILD_TIMEOUT="1650",
        CFN_STACK_ID=ARN,
    ).items():
        monkeypatch.setenv(k, v)
    publisher.run_cloudformation()
    helper.assert_called_once_with(program=cf.__file__)
    helper.return_value.run.assert_called_once_with()
    data = json.loads(os.environ["CODEBUILD_PARAMS_HASH"])
    assert data["env_vars"]["UPLOAD_BUCKET"] == "state"
    assert data["build_env_vars"]["SCRIPT_NAME"] == "cloudformation.py"
    assert ("CFN_TEMPLATE_BODY" in data["build_env_vars"]) == (method == "create")


@pytest.mark.parametrize("ack", ["ok", "wrong", "failed"])
def test_engine_roundtrip(aws, monkeypatch, tmp_path, capsys, ack):
    preview(aws)
    run_id = aws.run("plan", aws.config)["run_id"]
    token = aws.run("apply", run_id)["confirm"]
    captured = {}
    for k, v in dict(
        CONFIG0_TARGET_AWS_ACCESS_KEY_ID="fake",
        CONFIG0_TARGET_AWS_SECRET_ACCESS_KEY="private",
        CONFIG0_TARGET_AWS_SESSION_TOKEN="SESSION",
        OPENCI_CF_KMS_KEY="key",
        CONFIG0_ENGINE_INTERNAL_BUCKET="internal",
        CONFIG0_ENGINE_DONE_BUCKET="done",
        CONFIG0_ENGINE_INIT_LAMBDA="init-job",
    ).items():
        monkeypatch.setenv(k, v)

    def seal(command, **kwargs):
        assert "--kms" in command and "CONFIG0_TARGET_AWS_SECRET_ACCESS_KEY" not in kwargs["env"]
        captured.update(json.loads(kwargs["input"]))
        sealed = {key: "ENC[simulated]" for key in captured}
        sealed["sops"] = {"kms": [{"arn": "key"}]}
        return SimpleNamespace(returncode=0, stdout=json.dumps(sealed).encode())

    monkeypatch.setattr(engine.subprocess, "run", seal)
    sent = {}

    def upload(params, **kwargs):
        sent["zip"] = params["Body"]

    def invoke(params, **kwargs):
        sent["payload"] = json.loads(params["Payload"])

    aws.clients["s3"].meta.events.register("before-parameter-build.s3.PutObject", upload)
    aws.clients["lambda"].meta.events.register("before-parameter-build.lambda.Invoke", invoke)
    aws.s3.add_response(
        "put_object",
        {},
        dict(Bucket="internal", Key=f"executions/{run_id}/source.zip", Body=ANY, IfNoneMatch="*"),
    )
    reply = json.dumps(dict(status="ok", trigger_id="other" if ack == "wrong" else run_id)).encode()
    aws.fn.add_response(
        "invoke",
        dict(StatusCode=200, Payload=io.BytesIO(reply)),
        dict(FunctionName="init-job", InvocationType="RequestResponse", Payload=ANY),
    )
    aws.run("apply", "confirm", token, "--engine", ok=ack != "wrong")
    assert aws.run("show", run_id)["state"] == ("submitting" if ack == "wrong" else "submitted")
    aws.run("apply", "confirm", token, "--engine", ok=False)
    payload = sent["payload"]
    assert payload["trigger_id"] == run_id and payload["execution_target"] == "codebuild"
    assert json.loads(base64.b64decode(payload["commands_b64"])) == [
        "python3 cloudformation.py --approved"
    ]
    done = f"executions/{run_id}/xe_result.json"
    assert payload["done_endpoint"] == "s3://done/" + done
    with zipfile.ZipFile(io.BytesIO(sent["zip"])) as z:
        assert sorted(z.namelist()) == ["approved.json", "cloudformation.py", "secrets.enc.json"]
        assert b"private" not in z.read("secrets.enc.json") + z.read("approved.json")
        z.extractall(tmp_path)
    monkeypatch.chdir(tmp_path)
    for k, v in captured.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "argv", ["cloudformation.py", "--approved"])
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS")
    review(aws)
    execute(aws, "ROLLBACK_COMPLETE" if ack == "failed" else "CREATE_COMPLETE")
    with pytest.raises(SystemExit) as code:
        runpy.run_path(str(Path.cwd() / "cloudformation.py"), run_name="__main__")
    assert code.value.code == int(ack == "failed")
    output = capsys.readouterr().out
    for trigger in ["wrong", run_id]:
        body = json.dumps(envelope(output, ack != "failed", trigger)["execution_result"]).encode()
        aws.s3.add_response("get_object", {"Body": io.BytesIO(body)}, dict(Bucket="done", Key=done))
        aws.run("collect", run_id, ok=trigger == run_id and ack != "failed")
    assert aws.run("show", run_id)["state"] == ("failed" if ack == "failed" else "succeeded")


def test_seal_refuses_plaintext(monkeypatch):
    def sops(*args, **kwargs):
        return SimpleNamespace(
            returncode=0, stdout=b'{"AWS_SESSION_TOKEN":"plain","sops":{"kms":[{"arn":"key"}]}}'
        )

    monkeypatch.setattr(engine.subprocess, "run", sops)
    with pytest.raises(cf.Failure):
        engine.seal({"AWS_SESSION_TOKEN": "plain"}, "key")
