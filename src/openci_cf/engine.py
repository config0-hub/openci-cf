"""Submit one already confirmed checkpoint through aws-execution-engine."""

import base64
import io
import json
import math
import os
import subprocess
import time
import zipfile

import boto3
from botocore.config import Config

from . import cloudformation as cf
from .publisher import read_cloudformation_result

MAX_RESULT_BYTES = 1_000_000


class ResourceRefused(cf.Failure):
    """The init job rejected package resources before dispatch."""


def validate_timeout(seconds):
    # XE dispatcher rounds up and adds three minutes to StartBuild's override.
    minutes = (seconds + 59) // 60 + 3
    cf.require(5 <= minutes <= 2160, "CodeBuild timeout override must be 5 to 2160 minutes")


def seal(env, key):
    # Explicit key, no repository .sops.yaml, no plaintext temporary files.
    process = subprocess.run(
        [
            os.path.join(os.environ["LAMBDA_TASK_ROOT"], "sops")
            if "LAMBDA_TASK_ROOT" in os.environ
            else "sops",
            "--encrypt",
            "--kms",
            key,
            "--input-type",
            "json",
            "--output-type",
            "json",
            "/dev/stdin",
        ],
        input=json.dumps(env).encode(),
        capture_output=True,
        check=False,
        cwd="/",
        timeout=60,
        env={k: v for k, v in os.environ.items() if not k.startswith(("CONFIG0_TARGET_", "SOPS_"))},
    )
    cf.require(process.returncode == 0, "SOPS encryption failed")
    encrypted = json.loads(process.stdout)
    cf.require(
        encrypted["sops"]["kms"][0]["arn"] == key and all(encrypted[k].startswith("ENC[") for k in env),
        "Unexpected SOPS output",
    )
    return process.stdout


def package(run):
    env = {
        key: os.environ["CONFIG0_TARGET_" + key]
        for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
    }
    cf.require(all(env.values()), "Missing target session")
    env.update(
        EXECUTION_ID=run["run_id"],
        TARGET_AWS_ACCOUNT=run["account"],
        CFN_REGION=run["region"],
        CFN_STACK_NAME=run["name"],
        CFN_OUTPUT_KEYS=json.dumps(run["keys"]),
        METHOD="destroy" if run["operation"] == "DELETE" else "create",
        CFN_DEADLINE=str(time.time() + run["timeout"]),
    )
    if run["operation"] != "CREATE":
        env["CFN_STACK_ID"] = run["stack_id"]
    encrypted = seal(env, os.environ["OPENCI_CF_KMS_KEY"])
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(cf.__file__, "cloudformation.py")
        archive.writestr("approved.json", json.dumps(run["plan"]))
        archive.writestr("secrets.enc.json", encrypted)
    return buffer.getvalue()


def submit(store, run):
    validate_timeout(run["timeout"])
    trigger = run["run_id"]
    bucket = os.environ["CONFIG0_ENGINE_INTERNAL_BUCKET"]
    key = f"executions/{trigger}/source.zip"
    run.update(
        done_bucket=os.environ["CONFIG0_ENGINE_DONE_BUCKET"],
        done_key=f"executions/{trigger}/xe_result.json",
    )
    payload = {
        "trigger_id": trigger,
        "s3_package_uri": f"s3://{bucket}/{key}",
        "sops_type": "kms",
        "sops_path": "",
        "execution_target": "codebuild",
        "commands_b64": base64.b64encode(b'["python3 cloudformation.py --approved"]').decode(),
        "done_endpoint": f"s3://{run['done_bucket']}/{run['done_key']}",
        "timeout_seconds": run["timeout"],
    }
    function = os.environ.get("CONFIG0_ENGINE_INIT_LAMBDA", "config0-xe-init-job")
    boto3.client("s3").put_object(Bucket=bucket, Key=key, Body=package(run), IfNoneMatch="*")
    client = boto3.client("lambda", config=Config(retries={"total_max_attempts": 1}))
    store.save(run, "submitting")
    response = client.invoke(
        FunctionName=function, InvocationType="RequestResponse", Payload=json.dumps(payload).encode()
    )
    validate_ack(response, trigger)
    store.save(run, "submitted")
    return run


def validate_ack(response, trigger):
    cf.require(
        response["StatusCode"] == 200 and not response.get("FunctionError"), "Engine invocation failed"
    )
    ack = json.loads(response["Payload"].read())
    # Only this exact plural-errors response precedes dispatch. A singular
    # error can also result from losing the response after dispatch.
    if (
        isinstance(ack, dict)
        and set(ack) == {"status", "errors"}
        and ack["status"] == "error"
        and isinstance(ack["errors"], list)
        and ack["errors"]
        and all(isinstance(item, str) and item.strip() for item in ack["errors"])
    ):
        raise ResourceRefused("Engine refused package resources before dispatch")
    cf.require(ack["status"] == "ok" and ack["trigger_id"] == trigger, "Invalid engine acknowledgement")


def failure_class(raw):
    """Return only stable engine labels. The finalizer context can contain secrets."""
    error = raw.get("error", "")
    label = error.partition(":")[0]
    if label in {
        "codebuild_timed_out_without_result",
        "codebuild_stopped_without_result",
        "codebuild_failed_without_result",
        "codebuild_succeeded_without_result",
        "codebuild_terminal_result_missing",
        "sops_key_expired",
    }:
        return label
    if error.startswith("execution timed out at "):
        return "Engine execution timed out"
    return None


def validate_result(raw, trigger):
    """Validate the single-command XE contract before closing a standalone run."""
    invalid = "Malformed engine result"
    cf.require(isinstance(raw, dict) and set(raw) <= {"trigger_id", "status", "steps", "error"}, invalid)
    cf.require(raw.get("trigger_id") == trigger, "Engine result trigger mismatch")
    status, steps = raw.get("status"), raw.get("steps")
    cf.require(status in ("succeeded", "failed") and isinstance(steps, list), invalid)
    if "error" in raw:
        error = raw["error"]
        cf.require(
            status == "failed" and isinstance(error, str) and 0 < len(error) <= MAX_RESULT_BYTES, invalid
        )
        if not steps:
            return  # CodeBuild finalizer or failure before the first command.
    cf.require(len(steps) == 1, invalid)
    step = steps[0]
    cf.require(
        isinstance(step, dict)
        and set(step) == {"step_name", "status", "exit_code", "duration_seconds", "output"},
        invalid,
    )
    code, duration = step["exit_code"], step["duration_seconds"]
    cf.require(
        step["step_name"] == "step-0"
        and step["status"] == status
        and type(code) is int
        and -128 <= code <= 255
        and (code == 0) == (status == "succeeded")
        and type(duration) in (int, float)
        and duration >= 0
        and math.isfinite(duration)
        and isinstance(step["output"], str),
        invalid,
    )


def reconcile(run):
    return (
        f"Run {run['run_id']} has an uncertain outcome for {run['stack_id']}. Do not resubmit. "
        "Have an operator verify execution has stopped and reconcile stack events and status "
        f"before using openci-cf abandon {run['run_id']}."
    )


def uncertain_failure(run, raw, reason):
    # A CodeBuild finalizer has no worker evidence. Only a known pre-command
    # failure can settle an empty result without observing CloudFormation.
    if not raw["steps"]:
        return reason != "sops_key_expired"
    if reason:
        return True
    lines = raw["steps"][0]["output"].strip().splitlines()
    if not lines or not lines[-1].startswith(cf.RESULT):
        return True
    try:
        terminal = json.loads(lines[-1][len(cf.RESULT) :])
    except ValueError:
        return True
    return (
        not isinstance(terminal, dict)
        or terminal.get("trigger_id") != run["run_id"]
        or terminal.get("operation") != run["operation"]
        or terminal.get("stack_id", run["stack_id"]) != run["stack_id"]
        or terminal.get("success") is not False
        or not isinstance(terminal.get("error"), str)
        or terminal.get("error") not in cf.SETTLED_ERRORS
    )


def collect(store, run):
    cf.require(
        run["state"] in ("submitting", "submitted") and "done_key" in run, "No pending submission"
    )
    response = boto3.client("s3").get_object(Bucket=run["done_bucket"], Key=run["done_key"])
    raw = json.loads(response["Body"].read())
    validate_result(raw, run["run_id"])
    if raw["status"] == "failed":
        reason = failure_class(raw)
        if uncertain_failure(run, raw, reason):
            raise cf.Failure(f"{reason or 'Unverified engine failure'}. {reconcile(run)}")
        store.save(run, "failed")
        raise cf.Failure(
            f"{reason or 'Engine reported failure'}. Inspect the recorded stack and engine execution."
        )
    try:
        result = read_cloudformation_result(
            {"status": True, "execution_result": raw},
            trigger_id=run["run_id"],
            operation=run["operation"],
            account=run["account"],
            region=run["region"],
            name=run["name"],
            stack_id=run["stack_id"],
            change_set_id=run["plan"].get("change_set_id"),
            output_keys=run["keys"],
        )
    except ValueError as exc:
        raise cf.Failure("Unverified engine evidence") from exc
    cf.require(
        result.get("no_change", False) is run["plan"].get("no_change", False), "No-change mismatch"
    )
    run["result"] = result
    store.save(run, "succeeded")
    return run
