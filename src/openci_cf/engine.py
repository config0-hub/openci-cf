"""Submit one already confirmed checkpoint through aws-execution-engine."""

import base64
import io
import json
import os
import subprocess
import time
import zipfile

import boto3
from botocore.config import Config

from . import cloudformation as cf
from .publisher import read_cloudformation_result


def seal(env, key):
    # Explicit key, no repository .sops.yaml, no plaintext temporary files.
    process = subprocess.run(
        [
            "sops",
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
    trigger = run["run_id"]
    bucket = os.environ["CONFIG0_ENGINE_INTERNAL_BUCKET"]
    key = f"executions/{trigger}/source.zip"
    run.update(
        done_bucket=os.environ["CONFIG0_ENGINE_DONE_BUCKET"],
        done_key=f"executions/{trigger}/xe_result.json",
    )
    payload = dict(
        trigger_id=trigger,
        s3_package_uri=f"s3://{bucket}/{key}",
        sops_type="kms",
        sops_path="",
        execution_target="codebuild",
        commands_b64=base64.b64encode(b'["python3 cloudformation.py --approved"]').decode(),
        done_endpoint=f"s3://{run['done_bucket']}/{run['done_key']}",
        timeout_seconds=run["timeout"],
    )
    function = os.environ.get("CONFIG0_ENGINE_INIT_LAMBDA", "config0-xe-init-job")
    boto3.client("s3").put_object(Bucket=bucket, Key=key, Body=package(run), IfNoneMatch="*")
    client = boto3.client("lambda", config=Config(retries={"total_max_attempts": 1}))
    store.save(run, "submitting")
    response = client.invoke(
        FunctionName=function, InvocationType="RequestResponse", Payload=json.dumps(payload).encode()
    )
    cf.require(
        response["StatusCode"] == 200 and not response.get("FunctionError"), "Engine invocation failed"
    )
    ack = json.loads(response["Payload"].read())
    cf.require(ack["status"] == "ok" and ack["trigger_id"] == trigger, "Invalid engine acknowledgement")
    store.save(run, "submitted")
    return run


def collect(store, run):
    cf.require(
        run["state"] in ("submitting", "submitted") and "done_key" in run, "No pending submission"
    )
    response = boto3.client("s3").get_object(Bucket=run["done_bucket"], Key=run["done_key"])
    raw = json.loads(response["Body"].read())
    cf.require(raw["trigger_id"] == run["run_id"], "Engine result trigger mismatch")
    if raw["status"] == "failed":
        store.save(run, "failed")
        raise cf.Failure("Engine reported failure. Inspect the recorded stack and engine execution.")
    try:
        result = read_cloudformation_result(
            dict(status=True, execution_result=raw),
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
