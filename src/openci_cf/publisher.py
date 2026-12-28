"""Optional Config0 action and evidence reader. No publisher imports on the target."""

import json
import os
import time

from . import cloudformation as cf


def run_cloudformation():
    from config0_publisher.cloud.aws.codebuild_srcfile_helper import CodebuildSrcFileHelper
    from config0_publisher.serialization import b64_encode

    env = os.environ
    env["APP_NAME"] = env["APP_DIR"] = "cloudformation"
    settings = {k: env[k] for k in ("METHOD", "STATEFUL_ID", "TMP_BUCKET", "LOG_BUCKET")}
    settings.update(UPLOAD_BUCKET=env["REMOTE_STATEFUL_BUCKET"], BUILD_TIMEOUT=int(env["BUILD_TIMEOUT"]))
    build = {k: env[k] for k in ("METHOD", "TARGET_AWS_ACCOUNT", "CFN_REGION", "CFN_STACK_NAME")}
    build.update(
        SCRIPT_NAME="cloudformation.py", CFN_DEADLINE=str(time.time() + settings["BUILD_TIMEOUT"])
    )
    if env.get("CFN_STACK_ID"):
        build["CFN_STACK_ID"] = env["CFN_STACK_ID"]
    if env["METHOD"] == "create":
        for key in ("CFN_TEMPLATE_BODY", "CFN_PARAMETERS", "CFN_CAPABILITIES", "CFN_OUTPUT_KEYS"):
            build[key] = env[key]
    env["CODEBUILD_PARAMS_HASH"] = b64_encode({"env_vars": settings, "build_env_vars": build})
    CodebuildSrcFileHelper(program=cf.__file__).run()


def read_cloudformation_result(
    values,
    *,
    trigger_id,
    operation,
    account,
    region,
    name,
    stack_id=None,
    change_set_id=None,
    output_keys=None,
):
    """Return only correlated terminal evidence or the identity of a failed create."""
    try:
        raw = values["execution_result"]
        if (
            not trigger_id
            or raw["trigger_id"] != trigger_id
            or raw["status"] not in ("succeeded", "failed")
        ):
            raise ValueError("Invalid engine trigger or status")
        success = raw["status"] == "succeeded"
        if (
            values["status"] is not success
            or not isinstance(raw["steps"], list)
            or (success and "error" in raw)
        ):
            raise ValueError("Inconsistent engine result")
        markers = []
        for step in raw["steps"]:
            if success and (
                step.get("status", "succeeded") != "succeeded" or step.get("exit_code", 0) != 0
            ):
                raise ValueError("Contradictory engine step")
            for line in step["output"].splitlines():
                for prefix in (cf.PREVIEW, cf.RESULT):
                    if line.startswith(prefix):
                        markers.append((prefix, json.loads(line[len(prefix) :])))
        expected = [cf.RESULT] if operation == "DELETE" else [cf.PREVIEW, cf.RESULT]
        if not success and operation == "CREATE" and len(markers) == 1:
            expected = [cf.PREVIEW]
        if [key for key, _ in markers] != expected:
            raise ValueError("Missing or ambiguous CloudFormation evidence")
        result = markers[-1][1]
        arn = result["stack_id"]
        if not arn:
            raise ValueError("Missing CloudFormation stack ARN")
        cf.validate_identity(account, region, name, arn)
        if (operation != "CREATE" or stack_id is not None) and stack_id != arn:
            raise ValueError("Wrong recorded ARN")
        for _, marker in markers:
            if (marker["trigger_id"], marker["operation"], marker["stack_id"]) != (
                trigger_id,
                operation,
                arn,
            ):
                raise ValueError("CloudFormation evidence mismatch")
            if operation != "DELETE":
                change = marker["change_set_id"]
                cf.change_identity(change, region, account)
                if change != result["change_set_id"] or (
                    change_set_id is not None and change != change_set_id
                ):
                    raise ValueError("Wrong change set")
        if not success:
            if operation == "CREATE":
                return {"stack_id": arn, "success": False}
            raise ValueError("CloudFormation execution failed")
        allowed = {
            "CREATE": {"CREATE_COMPLETE"},
            "UPDATE": {"UPDATE_COMPLETE"},
            "DELETE": {"DELETE_COMPLETE", "NOT_FOUND"},
        }[operation]
        if operation == "UPDATE" and result.get("no_change") is True:
            allowed = cf.STABLE
        if result["success"] is not True or result["status"] not in allowed:
            raise ValueError("Unproven terminal status")
        if operation != "DELETE":
            outputs = result["outputs"]
            if not isinstance(outputs, dict) or not all(isinstance(v, str) for v in outputs.values()):
                raise ValueError("Invalid outputs")
            if output_keys is not None and set(outputs) != set(output_keys):
                raise ValueError("Wrong outputs")
        return result
    except (KeyError, TypeError, AttributeError, cf.Failure, json.JSONDecodeError) as exc:
        raise ValueError("Malformed CloudFormation evidence") from exc
