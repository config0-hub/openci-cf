"""Staged alongside cloudformation.py. No repository files or package dependencies."""

import json
import os

import boto3

if __package__:
    from .. import cloudformation as cf
else:
    import cloudformation as cf


# Only fixed diagnostics cross the engine boundary, even for failed jobs.
PUBLIC_ERRORS = {
    "Pending CREATE inputs changed",
    "Pending stack not stable",
    "REVIEW_IN_PROGRESS without a saved CREATE review",
    "ROLLBACK_COMPLETE",
    "Stack not ready for update",
    "Stack exists, refusing adoption",
    "Change set not executable",
    "Create no longer pending review",
    "Stack changed",
    "Change set review changed",
    "Requested stack output missing",
    "Destroy inventory changed",
    "DELETE_FAILED",
    "Drift detection incomplete",
    "CloudFormation deadline reached",
    "CloudFormation operation failed",
}


def run(job):
    action = job["action"]
    operation = job["operation"]
    stack = cf.Stack(
        job["account"],
        job["region"],
        job["name"],
        job["arn"],
        job["deadline"],
        job["execution_id"],
        operation,
    )
    result = stack.result
    result.update(action=action, pin=job["pin"])
    try:
        cf.require(
            all(
                os.environ.get(k)
                for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
            ),
            "Missing target credentials",
        )
        caller = boto3.client("sts", region_name=job["region"]).get_caller_identity()
        cf.require(caller["Arn"] == job["session_arn"], "Session mismatch")
        stack.connect()
        keys = job["keys"]
        cf.validate_keys(keys)
        if action == "plan":
            cf.require(operation in ("CREATE", "UPDATE"), "Wrong plan")
            before = stack.describe() if job.get("plan") or operation == "UPDATE" else None
            if before and before["StackStatus"] == "REVIEW_IN_PROGRESS":
                cf.require(job.get("plan"), "REVIEW_IN_PROGRESS without a saved CREATE review")
                cf.require(job["reuse_allowed"], "Pending CREATE inputs changed")
                plan = job["plan"]
                result.update(change_set_id=plan["change_set_id"])
                cf.emit(cf.PREVIEW, result)
                stack.recheck(plan)
            else:
                if before:
                    cf.require(before["StackStatus"] != "ROLLBACK_COMPLETE", "ROLLBACK_COMPLETE")
                if job.get("plan"):
                    cf.require(before["StackStatus"] in cf.STABLE, "Pending stack not stable")
                    stack.operation = result["operation"] = "UPDATE"
                cf.validate_inputs(*job["inputs"], keys)
                plan = stack.preview(*job["inputs"], lambda row: cf.emit(cf.PREVIEW, row), before=before)
            result.update(
                success=True, plan=plan, status="UNCHANGED" if plan["no_change"] else "AVAILABLE"
            )
        elif action == "plan_destroy":
            plan = stack.inventory(stack.describe())
            result.update(success=True, plan=plan, status=plan["before"]["StackStatus"])
        elif action == "report":
            stack_info = stack.describe()
            state = stack_info["StackStatus"]
            if state in cf.STABLE:
                stack.outputs(stack_info, keys, cf.STABLE)
            result.update(success=True, status=state)
        elif action == "drift":
            stack.drift()
        elif action == "destroy" and operation == "DELETE":
            stack.delete(stack.recheck(job["plan"]))
        elif action == "apply" and operation in ("CREATE", "UPDATE"):
            plan = job["plan"]
            stack.recheck(plan)
            result.update(change_set_id=plan["change_set_id"])
            cf.emit(cf.PREVIEW, result)
            stack.execute(plan, keys)
        else:
            raise ValueError
        # Even selected output values stay off engine stdout and PRs.
        if "outputs" in result:
            result["output_keys"] = sorted(result.pop("outputs"))
    except cf.WORKER_ERRORS as exc:
        result.pop("outputs", None)
        reason = str(exc) if isinstance(exc, cf.Failure) else ""
        result.update(
            success=False, error=reason if reason in PUBLIC_ERRORS else "CloudFormation operation failed"
        )
    cf.emit(cf.RESULT, result)
    return 0 if result["success"] else 1


if __name__ == "__main__":
    raise SystemExit(run(json.loads(os.environ["OPENCI_CF_JOB"])))
