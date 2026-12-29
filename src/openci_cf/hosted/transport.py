"""Eight-field engine request. Acknowledgement and evidence are separate boundaries."""

import base64
import io
import json
import math
import os
import re
import time
import zipfile

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.session import get_session

from .. import cloudformation as cf
from ..engine import (
    MAX_RESULT_BYTES,
    ResourceRefused,
    failure_class,
    seal,
    validate_ack,
    validate_result,
    validate_timeout,
)
from . import runner

MUTATIONS = ("apply", "destroy")


def preview_session(job):
    # STS intersects the role with the union of the session policies. Planning
    # and drift can require reads of the underlying resources across services.
    action = job["action"]
    limits = {}
    if action in ("plan", "drift"):
        limits["PolicyArns"] = [{"arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}]
    if action == "drift":
        # Allow the secret read handler through CloudFormation, never a direct runner read.
        statements = [
            {
                "Effect": "Allow",
                "Action": "secretsmanager:GetSecretValue",
                "Resource": f"arn:aws:secretsmanager:{job['region']}:{job['account']}:secret:*",
                "Condition": {"StringEquals": {"aws:CalledViaLast": "cloudformation.amazonaws.com"}},
            }
        ]
    else:
        actions = {
            "plan": ["cloudformation:CreateChangeSet"],
            "report": ["cloudformation:DescribeStacks"],
            "plan_destroy": ["cloudformation:DescribeStacks", "cloudformation:ListStackResources"],
        }[action]
        regional = f"arn:aws:cloudformation:{job['region']}"
        resources = [f"{regional}:{job['account']}:stack/{job['name']}/*"]
        if action == "plan":
            # CreateChangeSet also checks each AWS-managed transform used by the template.
            resources.append(f"{regional}:aws:transform/*")
        statements = [
            {"Effect": "Allow", "Action": actions, "Resource": resource} for resource in resources
        ]
    limits["Policy"] = json.dumps({"Version": "2012-10-17", "Statement": statements})
    return limits


def credentials(settings, job, timeout):
    account = job["account"]
    read, write = (settings["roles"][lane] for lane in ("preview", "execute"))
    cf.require(
        (read, write) == (os.environ["PREVIEW_ROLE_ARN"], os.environ["EXECUTE_ROLE_ARN"]),
        "Deployment role mismatch",
    )
    for arn in (read, write):
        cf.require(
            re.fullmatch(f"arn:aws:iam::{account}:role/[A-Za-z0-9+=,.@_/-]+", arn), "Role mismatch"
        )
    external = settings["external_id"]
    cf.require(
        read != write
        and re.fullmatch("[A-Za-z0-9_+=,.@:/-]{2,1224}", external)
        and 61 <= timeout <= 3300,
        "Invalid session",
    )
    role = write if job["action"] in MUTATIONS else read
    session = boto3.client("sts").assume_role(
        RoleArn=role,
        RoleSessionName=job["execution_id"],
        ExternalId=external,
        DurationSeconds=max(900, timeout + 300),
        **(preview_session(job) if role == read else {}),
    )["Credentials"]
    target = {
        "aws_access_key_id": session["AccessKeyId"],
        "aws_secret_access_key": session["SecretAccessKey"],
        "aws_session_token": session["SessionToken"],
    }
    caller = boto3.client("sts", **target).get_caller_identity()
    expected = f"arn:aws:sts::{account}:assumed-role/{role.split('/')[-1]}/{job['execution_id']}"
    cf.require(
        caller["Account"] == account and caller["Arn"] == expected, "Wrong target account or session"
    )
    job["session_arn"] = expected
    return {key.upper(): value for key, value in target.items()}


def package(job, env):
    data = json.dumps(job, separators=(",", ":"))
    cf.require(len(data) < 120000, "Job too large")
    encrypted = seal(dict(env, OPENCI_CF_JOB=data), os.environ["OPENCI_CF_KMS_KEY"])
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(cf.__file__, "cloudformation.py")
        archive.write(runner.__file__, "runner.py")
        archive.writestr("secrets.enc.json", encrypted)
    return buf.getvalue()


def send(before_send, call, **kwargs):
    # Only explicit, first-attempt service refusals prove no invocation.
    before_send()
    try:
        return call(**kwargs)
    except ClientError as exc:
        metadata = exc.response.get("ResponseMetadata", {})
        code = exc.response["Error"]["Code"]
        if (
            metadata.get("RetryAttempts") == 0
            and 400 <= metadata.get("HTTPStatusCode", 0) < 500
            and code
            in {
                "AccessDenied",
                "AccessDeniedException",
                "ResourceNotFoundException",
                "TooManyRequestsException",
                "InvalidArn",
                "InvalidExecutionInput",
                "StateMachineDoesNotExist",
                "ExecutionLimitExceeded",
            }
        ):
            raise ResourceRefused("Submission rejected") from None
        raise


def dispatch(settings, job, timeout, before_send):
    trigger = job["execution_id"]
    bucket = os.environ["PACKAGE_BUCKET"]
    key = f"{trigger}.zip"
    if job["action"] in MUTATIONS:
        validate_timeout(timeout)
    env = credentials(settings, job, timeout)
    encrypted = package(job, env)
    boto3.client("s3").put_object(Bucket=bucket, Key=key, Body=encrypted, IfNoneMatch="*")
    mutation = job["action"] in MUTATIONS
    payload = {
        "trigger_id": trigger,
        "s3_package_uri": f"s3://{bucket}/{key}",
        "sops_type": "kms",
        "sops_path": "",
        "commands_b64": base64.b64encode(b'["python3 -s runner.py"]').decode(),
        "done_endpoint": f"s3://{os.environ['DONE_BUCKET']}/{trigger}/done",
        "execution_target": "codebuild" if mutation or timeout > 800 else "lambda",
        "timeout_seconds": timeout,
    }
    if mutation:
        fields = dict(
            payload,
            timeout_seconds=str(timeout),
            callback_url="",
            callback_token="",
            execution_mode="",
            build_timeout_minutes=math.ceil(timeout / 60) + 3,
            sfn_timeout_seconds=timeout + 600,
        )
        client = boto3.client("stepfunctions", config=Config(retries={"total_max_attempts": 1}))
        response = send(
            before_send,
            client.start_execution,
            stateMachineArn=os.environ["ENGINE_CODEBUILD_STATE_MACHINE_ARN"],
            name=trigger,
            input=json.dumps(fields),
        )
        cf.require(response.get("executionArn"), "Missing acknowledgement")
        return {"engine_execution_arn": response["executionArn"]}
    client = boto3.client("lambda", config=Config(retries={"total_max_attempts": 1}))
    response = send(
        before_send,
        client.invoke,
        FunctionName=os.environ["ENGINE_INIT"],
        InvocationType="RequestResponse",
        Payload=json.dumps(payload).encode(),
    )
    validate_ack(response, trigger)
    return {}


def collect(row):
    try:
        response = boto3.client("s3").get_object(
            Bucket=os.environ["DONE_BUCKET"], Key=f"{row['execution_id']}/done"
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("NoSuchKey", "404") and time.time() < row["deadline"] + 600:
            return None
        raise
    cf.require(
        response["LastModified"].timestamp() >= row["submitted_at"]
        and response["ContentLength"] <= MAX_RESULT_BYTES,
        "Stale or oversized marker",
    )
    return proof(row, json.loads(response["Body"].read()))


def failure_reason(row, lines):
    if not lines or not lines[-1].startswith(cf.RESULT):
        return None
    try:
        terminal = json.loads(lines[-1][len(cf.RESULT) :])
    except ValueError:
        return None
    if (
        isinstance(terminal, dict)
        and terminal.get("success") is False
        and terminal.get("trigger_id") == row["execution_id"]
        and all(terminal.get(k) == row[k] for k in ("action", "operation", "pin"))
        and isinstance(terminal.get("error"), str)
        and terminal["error"] in runner.PUBLIC_ERRORS
    ):
        return terminal["error"]
    return None


def proof(row, raw):
    validate_result(raw, row["execution_id"])
    if raw["status"] == "failed":
        evidence = {"status": "failed"}
        reason = failure_class(raw)
        if reason:
            evidence["reason"] = reason
        # A finalizer fallback or killed worker cannot show that an accepted
        # CloudFormation operation stopped. Still recover a verified CREATE ARN.
        if row["action"] in MUTATIONS and reason != "sops_key_expired" and (reason or not raw["steps"]):
            evidence["status"] = "infrastructure_error"
        if raw["steps"]:
            lines = raw["steps"][0]["output"].strip().splitlines()
            terminal_error = failure_reason(row, lines)
            if terminal_error:
                evidence["reason"] = terminal_error
            if row["action"] in MUTATIONS and terminal_error not in cf.SETTLED_ERRORS:
                evidence["status"] = "infrastructure_error"
            if row["operation"] != "CREATE":
                return evidence
            if lines and lines[0].startswith(cf.PREVIEW):
                marker = json.loads(lines[0][len(cf.PREVIEW) :])
                arn = marker["stack_id"]
                cf.validate_identity(row["account"], row["region"], row["name"], arn)
                cf.change_identity(marker["change_set_id"], row["region"], row["account"])
                # A consumed pending CREATE can yield a failed UPDATE preview.
                # Its already-recorded stack requires no new identity evidence.
                if row["action"] == "plan" and row.get("approved") and marker["operation"] == "UPDATE":
                    return evidence
                cf.require(
                    arn
                    and marker["success"] is False
                    and marker["operation"] == "CREATE"
                    and marker["trigger_id"] == row["execution_id"]
                    and marker["action"] == row["action"]
                    and marker["pin"] == row["pin"]
                    and (not row["arn"] or row["arn"] == arn)
                    and (
                        not row.get("approved")
                        or marker["change_set_id"] == row["approved"]["change_set_id"]
                    )
                    and sum(line.startswith(cf.PREVIEW) for line in lines) == 1,
                    "Invalid failed CREATE",
                )
                if len(lines) > 1:
                    cf.require(len(lines) == 2 and lines[1].startswith(cf.RESULT), "Ambiguous failure")
                    terminal = json.loads(lines[1][len(cf.RESULT) :])
                    cf.require(
                        all(terminal.get(k) == v for k, v in marker.items())
                        and terminal["success"] is False,
                        "Contradictory failed CREATE",
                    )
                evidence.update(stack_id=arn, install_unconfirmed=True)
        return evidence
    step = raw["steps"][0]
    action, op = row["action"], row["operation"]
    change = action in ("plan", "apply")
    prefixes = [cf.PREVIEW, cf.RESULT] if change else [cf.RESULT]
    lines = step["output"].strip().splitlines()
    cf.require(len(lines) == len(prefixes), "Ambiguous marker")
    markers = []
    for prefix, line in zip(prefixes, lines):
        cf.require(line.startswith(prefix), "Missing marker")
        marker = json.loads(line[len(prefix) :])
        if (
            prefix == cf.PREVIEW
            and action == "plan"
            and op == "CREATE"
            and row.get("approved")
            and row["arn"] == row["approved"]["stack_id"]
            and marker["operation"] == "UPDATE"
        ):
            op = "UPDATE"
        cf.require(
            marker["success"] is (prefix == cf.RESULT)
            and "error" not in marker
            and all(
                marker[k] == v
                for k, v in {
                    "trigger_id": row["execution_id"],
                    "operation": op,
                    "pin": row["pin"],
                    "action": action,
                }.items()
            ),
            "Mismatched result",
        )
        markers.append(marker)
    result = markers[-1]
    arn, status = result["stack_id"], result["status"]
    cf.require(
        arn
        and all(m["stack_id"] == arn for m in markers)
        and (row["arn"] == arn or (action == "plan" and op == "CREATE" and row["arn"] is None)),
        "Wrong stack",
    )
    cf.validate_identity(row["account"], row["region"], row["name"], arn)
    cf.require(re.fullmatch("[A-Z_]{1,80}", status), "Invalid status")
    if action in ("report", "plan_destroy"):
        states = get_session().get_service_model("cloudformation").shape_for("StackStatus").enum
        cf.require(status == "NOT_FOUND" or status in states, "Unknown stack status")
    evidence = {"stack_id": arn, "stack_status": status}
    if change:
        change_id = result["change_set_id"]
        cf.change_identity(change_id, row["region"], row["account"])
        cf.require(markers[0]["change_set_id"] == change_id, "Wrong change set")
        evidence.update(change_set_id=change_id)
    if action in ("plan", "plan_destroy"):
        plan = result["plan"]
        cf.require(
            plan["stack_id"] == arn
            and len(json.dumps(plan)) < 90000
            and isinstance(plan["before"], dict),
            "Invalid review",
        )
        cf.require(
            set(plan["before"])
            <= {
                "StackStatus",
                "CreationTime",
                "LastUpdatedTime",
                "EnableTerminationProtection",
                "RoleARN",
            }
            and all(isinstance(v, str) for v in plan["before"].values()),
            "Invalid snapshot",
        )
        if change:
            cf.require(
                plan["before"]["StackStatus"] in ({"NOT_FOUND"} if op == "CREATE" else cf.STABLE)
                and all(
                    isinstance(item, dict)
                    and {"LogicalResourceId", "Action"} <= set(item)
                    and all(
                        isinstance(value, str)
                        or (
                            key == "Scope"
                            and isinstance(value, list)
                            and all(isinstance(v, str) for v in value)
                        )
                        for key, value in item.items()
                    )
                    and set(item)
                    <= {
                        "Action",
                        "LogicalResourceId",
                        "ResourceType",
                        "Replacement",
                        "Scope",
                        "PolicyAction",
                    }
                    for item in plan["changes"]
                ),
                "Invalid changes",
            )
            cf.require(
                set(plan) == {"stack_id", "change_set_id", "before", "changes", "no_change"}
                and plan["change_set_id"] == change_id
                and isinstance(plan["changes"], list)
                and (
                    (plan["no_change"] is False and status == "AVAILABLE")
                    or (
                        plan["no_change"] is True
                        and status == "UNCHANGED"
                        and op == "UPDATE"
                        and not plan["changes"]
                    )
                ),
                "Invalid preview",
            )
        else:
            cf.require(
                set(plan) == {"stack_id", "before", "resources"}
                and isinstance(plan["resources"], list)
                and plan["before"]["StackStatus"] == status
                and all(
                    set(item) == {"ResourceType", "ResourceStatus", "LogicalResourceId"}
                    and all(isinstance(v, str) for v in item.values())
                    for item in plan["resources"]
                ),
                "Invalid inventory",
            )
        if row.get("approved"):
            if op == "UPDATE":
                cf.require(change_id != row["approved"]["change_set_id"], "Consumed change set")
                evidence["operation"] = "UPDATE"
            else:
                cf.require(row["reuse_allowed"] and row["approved"] == plan, "Changed preview")
        evidence.update(plan=plan)
    elif action == "apply":
        approved = row["approved"]
        cf.require(
            approved["change_set_id"] == change_id
            and result.get("no_change", False) is approved["no_change"]
            and (
                status in cf.STABLE
                if approved["no_change"] and op == "UPDATE"
                else status == op + "_COMPLETE"
            ),
            "Unproven apply",
        )
    elif action == "destroy":
        cf.require(status in ("DELETE_COMPLETE", "NOT_FOUND"), "Unproven delete")
    elif action == "drift":
        cf.require(
            status in ("DRIFTED", "IN_SYNC") and re.fullmatch("[A-Za-z0-9-]+", result["detection_id"]),
            "Unproven drift",
        )
        evidence.update(drift_detected=status == "DRIFTED", detection_id=result["detection_id"])
    else:
        cf.require(action == "report", "Unknown action")
    if action in ("apply", "report") and status in cf.STABLE:
        cf.require(result["output_keys"] == sorted(row["keys"]), "Unverified outputs")
        evidence.update(output_keys=result["output_keys"])
    return evidence
