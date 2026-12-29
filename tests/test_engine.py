import base64
import io
import json
import os
import runpy
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, ConnectionClosedError, ParamValidationError
from botocore.stub import ANY
from conftest import (
    ACCOUNT,
    ARN,
    BODY,
    CHANGE,
    DATA,
    NAME,
    REGION,
    describe,
    execute,
    missing,
    preview,
    review,
)

from openci_cf import cloudformation as cf
from openci_cf import engine, publisher


def env(method="create"):
    return {
        "EXECUTION_ID": "order",
        "METHOD": method,
        "TARGET_AWS_ACCOUNT": ACCOUNT,
        "CFN_REGION": REGION,
        "CFN_STACK_NAME": NAME,
        "CFN_DEADLINE": str(time.time() + 100),
        "CFN_OUTPUT_KEYS": '["URL"]',
        "CFN_PARAMETERS": '{"Message":"private"}',
        "CFN_CAPABILITIES": '["CAPABILITY_IAM"]',
        "CFN_TEMPLATE_BODY": BODY,
    }


def envelope(output, success=True, trigger="order"):
    status = "succeeded" if success else "failed"
    return {
        "status": success,
        "execution_result": {
            "trigger_id": trigger,
            "status": status,
            "steps": [
                {
                    "step_name": "step-0",
                    "status": status,
                    "exit_code": 0 if success else 1,
                    "duration_seconds": 0.2,
                    "output": output,
                }
            ],
        },
    }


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
        aws.cf.add_response("delete_stack", {}, {"StackName": ARN, "ClientRequestToken": ANY})
        describe(aws, "DELETE_FAILED")
    if case == "access":
        aws.caller()
        aws.cf.add_client_error(
            "describe_stacks", "AccessDenied", "private", expected_params={"StackName": NAME}
        )
    assert cf.worker(values) == 1
    output = capsys.readouterr().out
    assert "private" not in output
    assert cf.RESULT in output
    if case == "failure":
        assert read(envelope(output, False)) == {"stack_id": ARN, "success": False}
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
    for k, v in {
        "CONFIG0_TARGET_AWS_ACCESS_KEY_ID": "fake",
        "CONFIG0_TARGET_AWS_SECRET_ACCESS_KEY": "private",
        "CONFIG0_TARGET_AWS_SESSION_TOKEN": "SESSION",
        "OPENCI_CF_KMS_KEY": "key",
        "CONFIG0_ENGINE_INTERNAL_BUCKET": "internal",
        "CONFIG0_ENGINE_DONE_BUCKET": "done",
        "CONFIG0_ENGINE_INIT_LAMBDA": "init-job",
    }.items():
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
        {
            "Bucket": "internal",
            "Key": f"executions/{run_id}/source.zip",
            "Body": ANY,
            "IfNoneMatch": "*",
        },
    )
    reply = json.dumps({"status": "ok", "trigger_id": "other" if ack == "wrong" else run_id}).encode()
    aws.fn.add_response(
        "invoke",
        {"StatusCode": 200, "Payload": io.BytesIO(reply)},
        {"FunctionName": "init-job", "InvocationType": "RequestResponse", "Payload": ANY},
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
        aws.s3.add_response("get_object", {"Body": io.BytesIO(body)}, {"Bucket": "done", "Key": done})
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


def staged_delete(aws, monkeypatch, ack, timeout=1650, *, existing=False):
    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN, timeout=timeout)))
    aws.caller()
    if existing:
        describe(aws)
        aws.cf.add_response("list_stack_resources", {"StackResourceSummaries": []})
    else:
        missing(aws, ARN)
    plan = aws.run("plan", "--destroy", aws.config)
    run_id = plan["run_id"]
    token = aws.run("destroy", run_id)["confirm"]
    monkeypatch.setenv("CONFIG0_ENGINE_INTERNAL_BUCKET", "internal")
    monkeypatch.setenv("CONFIG0_ENGINE_DONE_BUCKET", "done")
    monkeypatch.setattr(engine, "package", lambda run: b"sealed")
    aws.s3.add_response(
        "put_object",
        {},
        {
            "Bucket": "internal",
            "Key": f"executions/{run_id}/source.zip",
            "Body": b"sealed",
            "IfNoneMatch": "*",
        },
    )
    if ack is None:
        ack = {"status": "ok", "trigger_id": run_id}
    aws.fn.add_response("invoke", {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(ack).encode())})
    aws.run("destroy", "confirm", token, "--engine", ok=ack["status"] == "ok")
    return aws.run("show", run_id)


@pytest.mark.parametrize(
    "ack, refused",
    [
        ({"status": "error", "errors": ["private S3 403"]}, True),
        ({"status": "error", "error": "private dispatch failure"}, False),
        ({"status": "error", "errors": []}, False),
        ({"status": "error", "errors": [None]}, False),
        ({"status": "error", "errors": ["private"], "trigger_id": "wrong"}, False),
    ],
)
def test_only_explicit_pre_dispatch_refusal_releases_target(aws, monkeypatch, ack, refused):
    run = staged_delete(aws, monkeypatch, ack)
    if refused:
        assert run["state"] == "failed"
        aws.caller()
        missing(aws, ARN)
        assert aws.run("plan", "--destroy", aws.config)["state"] == "ready"
    else:
        assert run["state"] == "submitting"
        assert "Target busy" in aws.run("plan", "--destroy", aws.config, ok=False)["error"]


@pytest.mark.parametrize("timeout", [60, 129421])
def test_invalid_codebuild_budget_preserves_confirmation_for_local_use(aws, timeout):
    from conftest import DATA

    aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN, timeout=timeout)))
    aws.caller()
    missing(aws, ARN)
    plan = aws.run("plan", "--destroy", aws.config)
    token = aws.run("destroy", plan["run_id"])["confirm"]
    error = aws.run("destroy", "confirm", token, "--engine", ok=False)["error"]
    assert "CodeBuild" in error and not aws.delays
    aws.caller()
    missing(aws, ARN)
    assert aws.run("destroy", "confirm", token)["state"] == "succeeded"


@pytest.mark.parametrize("timeout", [61, 129420])
def test_codebuild_timeout_endpoints(aws, monkeypatch, timeout):
    assert staged_delete(aws, monkeypatch, None, timeout)["state"] == "submitted"


def test_collect_requires_one_complete_step_and_consistent_result(aws, monkeypatch):
    run = staged_delete(aws, monkeypatch, None)
    trigger = run["run_id"]
    output = cf.RESULT + json.dumps(
        {
            "operation": "DELETE",
            "trigger_id": trigger,
            "stack_id": ARN,
            "status": "DELETE_COMPLETE",
            "success": True,
        }
    )
    step = {
        "step_name": "step-0",
        "status": "succeeded",
        "exit_code": 0,
        "duration_seconds": 1.2,
        "output": output,
    }
    valid = {"trigger_id": trigger, "status": "succeeded", "steps": [step]}

    def collect(raw, ok=False):
        aws.s3.add_response(
            "get_object",
            {"Body": io.BytesIO(json.dumps(raw).encode())},
            {"Bucket": "done", "Key": run["done_key"]},
        )
        aws.run("collect", trigger, ok=ok)
        return aws.run("show", trigger)["state"]

    for raw in [
        dict(valid, error="private", steps=[{"output": output}]),
        dict(valid, error=None),
        dict(valid, extra=True),
        dict(valid, steps=[]),
        dict(valid, steps=[step, step]),
        dict(valid, steps=[{"output": output}]),
        dict(valid, status="failed"),
        dict(valid, status="failed", steps=[]),
        dict(valid, status="failed", steps=[], error="x" * 2001),
    ]:
        assert collect(raw) == "submitted"
    for override in [
        {"step_name": "step-1"},
        {"exit_code": False},
        {"exit_code": 1},
        {"extra": True},
        {"status": "failed"},
        {"duration_seconds": True},
        {"duration_seconds": -1},
        {"duration_seconds": float("nan")},
        {"duration_seconds": float("inf")},
        {"output": None},
    ]:
        assert collect(dict(valid, steps=[step | override])) == "submitted"
    assert collect(valid, ok=True) == "succeeded"


@pytest.mark.parametrize("status", ["failed", "stopped", "timed_out"])
@pytest.mark.parametrize(
    "suffix",
    [
        "",
        ": details omitted",
        ': terminal_context={"Cause":"private"}',
        ": terminal_context=" + json.dumps({"Cause": "private" * 400}),
    ],
    ids=["bare", "bounded", "short", "legacy"],
)
def test_remote_fallback_after_delete_keeps_target_busy(aws, monkeypatch, status, suffix):
    run = staged_delete(aws, monkeypatch, None, existing=True)
    trigger = run["run_id"]
    monkeypatch.chdir(aws.db.parent)
    Path("approved.json").write_text(json.dumps(run["plan"]))
    aws.caller()
    describe(aws)
    aws.cf.add_response("list_stack_resources", {"StackResourceSummaries": []})
    aws.cf.add_response("delete_stack", {}, {"StackName": ARN, "ClientRequestToken": ANY})

    def stop(stack):
        raise KeyboardInterrupt

    monkeypatch.setattr(cf.Stack, "wait", stop)
    with pytest.raises(KeyboardInterrupt):
        cf.worker(dict(env("destroy"), CFN_STACK_ID=ARN, EXECUTION_ID=trigger), approved=True)
    label = f"codebuild_{status}_without_result"
    raw = {
        "trigger_id": trigger,
        "status": "failed",
        "error": label + suffix,
        "steps": [],
    }
    for _ in range(2):
        aws.s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(raw).encode())})
        error = aws.run("collect", trigger, ok=False)["error"]
        assert all(
            part in error for part in (label, "Do not resubmit", ARN, f"openci-cf abandon {trigger}")
        )
        assert aws.run("show", trigger)["state"] == "submitted"
    assert "Target busy" in aws.run("plan", "--destroy", aws.config, ok=False)["error"]
    # After operator reconciliation the existing local recovery command releases the target.
    assert aws.run("abandon", trigger)["state"] == "abandoned"
    aws.caller()
    missing(aws, ARN)
    assert aws.run("plan", "--destroy", aws.config)["state"] == "ready"


def test_remote_precommand_failure_releases_target(aws, monkeypatch):
    run = staged_delete(aws, monkeypatch, None)
    raw = {
        "trigger_id": run["run_id"],
        "status": "failed",
        "error": "sops_key_expired: private",
        "steps": [],
    }
    aws.s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(raw).encode())})
    aws.run("collect", run["run_id"], ok=False)
    assert aws.run("show", run["run_id"])["state"] == "failed"


@pytest.mark.parametrize(
    "diagnostic, expected",
    [
        ("DescribeStacks: AccessDenied", "submitted"),
        ("ReadTimeoutError", "submitted"),
        ("CloudFormation check failed", "submitted"),
        ("DELETE_FAILED", "failed"),
        ("Destroy inventory changed", "failed"),
    ],
)
def test_legacy_worker_failure_evidence(aws, monkeypatch, diagnostic, expected):
    run = staged_delete(aws, monkeypatch, None, existing=True)
    trigger = run["run_id"]
    output = cf.RESULT + json.dumps(
        {
            "trigger_id": trigger,
            "operation": "DELETE",
            "stack_id": ARN,
            "success": False,
            "error": diagnostic,
        }
    )
    raw = envelope(output, False, trigger)["execution_result"]
    aws.s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(raw).encode())})
    aws.run("collect", trigger, ok=False)
    assert aws.run("show", trigger)["state"] == expected


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("operation", ["CREATE", "UPDATE", "DELETE"])
@pytest.mark.parametrize("failure", ["lost_reply", "observation", "refused", "retry_refused"])
def test_mutation_journal_ownership(aws, monkeypatch, capsys, operation, remote, failure):
    if operation != "CREATE":
        aws.config.write_text(json.dumps(dict(DATA, cloudformation_stack_id=ARN)))
    applying = operation != "DELETE"
    verb = "apply" if applying else "destroy"
    if applying:
        preview(aws, operation)
        plan = aws.run("plan", aws.config)
    else:
        aws.caller()
        describe(aws)
        aws.cf.add_response("list_stack_resources", {"StackResourceSummaries": []})
        plan = aws.run("plan", "--destroy", aws.config)
    trigger = plan["run_id"]
    token = aws.run(verb, trigger)["confirm"]
    if remote:
        monkeypatch.setenv("CONFIG0_ENGINE_INTERNAL_BUCKET", "internal")
        monkeypatch.setenv("CONFIG0_ENGINE_DONE_BUCKET", "done")
        monkeypatch.setattr(engine, "package", lambda run: b"sealed")
        aws.s3.add_response("put_object", {})
        ack = json.dumps({"status": "ok", "trigger_id": trigger}).encode()
        aws.fn.add_response("invoke", {"StatusCode": 200, "Payload": io.BytesIO(ack)})
        aws.run(verb, "confirm", token, "--engine")
    aws.caller()
    describe(aws, "REVIEW_IN_PROGRESS" if operation == "CREATE" else "UPDATE_COMPLETE")
    if applying:
        review(aws)
        request = "execute_change_set"
        observe = "describe_stack_events"
    else:
        aws.cf.add_response("list_stack_resources", {"StackResourceSummaries": []})
        request = "delete_stack"
        observe = "describe_stacks"
    if failure in ("refused", "retry_refused"):
        aws.cf.add_client_error(
            request,
            "ValidationError",
            "private",
            response_meta={"RetryAttempts": int(failure == "retry_refused")},
        )
    else:
        aws.cf.add_response(request, {})
        if failure == "lost_reply":
            client = aws.clients["cloudformation"]
            submit = getattr(client, request)

            def drop(**kwargs):
                submit(**kwargs)
                raise ConnectionClosedError(endpoint_url="https://private.invalid")

            monkeypatch.setattr(client, request, drop)
        else:
            aws.cf.add_client_error(
                observe, "AccessDenied", "private", expected_params={"StackName": ARN}
            )
    if remote:
        monkeypatch.chdir(aws.db.parent)
        Path("approved.json").write_text(json.dumps(plan["plan"]))
        values = dict(env("create" if applying else "destroy"), EXECUTION_ID=trigger)
        if operation != "CREATE":
            values["CFN_STACK_ID"] = ARN
        assert cf.worker(values, approved=True) == 1
        raw = envelope(capsys.readouterr().out, False, trigger)["execution_result"]
        aws.s3.add_response("get_object", {"Body": io.BytesIO(json.dumps(raw).encode())})
        error = aws.run("collect", trigger, ok=False)["error"]
    else:
        error = aws.run(verb, "confirm", token, ok=False)["error"]
    recorded = aws.run("show", trigger)
    assert recorded["stack_id"] == ARN
    if failure == "refused":
        assert recorded["state"] == "failed" and "Do not resubmit" not in error
        return
    assert recorded["state"] == ("submitted" if remote else "executing")
    assert "Do not resubmit" in error and "operator" in error
    assert "Target busy" in aws.run("plan", "--destroy", aws.config, ok=False)["error"]


@pytest.mark.parametrize(
    "code, status, retries, uncertain",
    [
        ("AccessDenied", 403, None, True),
        ("AccessDenied", 503, 0, True),
        ("TokenAlreadyExistsException", 400, 0, True),
        ("RequestTimeout", 400, 0, True),
        ("Throttling", 400, 0, False),
    ],
)
def test_mutation_requires_definite_refusal(code, status, retries, uncertain):
    stack = cf.Stack(ACCOUNT, REGION, NAME, ARN, time.time() + 60, "test", "DELETE")
    stack.client = Mock()
    metadata = {"HTTPStatusCode": status}
    if retries is not None:
        metadata["RetryAttempts"] = retries
    stack.client.delete_stack.side_effect = ClientError(
        {"Error": {"Code": code}, "ResponseMetadata": metadata}, "DeleteStack"
    )
    with pytest.raises(ClientError):
        stack.delete("CREATE_COMPLETE")
    assert stack.mutation_pending is uncertain


def test_mutation_local_checks_do_not_lock():
    stack = cf.Stack(ACCOUNT, REGION, NAME, ARN, 0, "test", "DELETE")
    stack.client = Mock()
    with pytest.raises(cf.Failure, match="deadline"):
        stack.delete("CREATE_COMPLETE")
    stack.client.delete_stack.assert_not_called()
    assert not stack.mutation_pending
    stack.deadline = time.time() + 60
    stack.client.delete_stack.side_effect = ParamValidationError(report="invalid argument")
    with pytest.raises(ParamValidationError):
        stack.delete("CREATE_COMPLETE")
    assert not stack.mutation_pending


def test_config0_three_steps_require_real_create_arn():
    result = {
        "trigger_id": "order",
        "operation": "CREATE",
        "change_set_id": CHANGE,
        "success": True,
        "status": "CREATE_COMPLETE",
        "outputs": {},
    }

    def wrapped(arn):
        marker = json.dumps(dict(result, stack_id=arn))
        values = envelope(cf.PREVIEW + marker + "\n" + cf.RESULT + marker)
        steps = values["execution_result"]["steps"]
        steps[:0] = [{"output": ""}, {"output": ""}]
        for i, step in enumerate(steps):
            step.update(step_name=f"step-{i}", status="succeeded", exit_code=0, duration_seconds=0.1)
        return values

    assert read(wrapped(ARN))["success"]
    with pytest.raises(ValueError):
        read(wrapped(None))
    preview_only = cf.PREVIEW + json.dumps(dict(result, success=False, stack_id=None))
    with pytest.raises(ValueError):
        read(envelope(preview_only, False))
