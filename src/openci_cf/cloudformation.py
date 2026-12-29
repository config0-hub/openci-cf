#!/usr/bin/env python3
"""Self-contained target program. The publisher stages only this file with boto3."""

import json
import math
import os
import re
import sys
import time
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError, ParamValidationError

PREVIEW = "CONFIG0_CLOUDFORMATION_PREVIEW="
RESULT = "CONFIG0_CLOUDFORMATION_RESULT="
STABLE = {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"}
DELETED = {"DELETE_COMPLETE", "NOT_FOUND"}
# Older workers also emitted "CloudFormation check failed" on lost replies.
SETTLED_CHECK = "CloudFormation check failed with no pending mutation"
SETTLED_ERRORS = {
    SETTLED_CHECK,
    "Destroy inventory changed",
    "Create no longer pending review",
    "Stack changed",
    "Change set review changed",
    "Change set not executable",
    "Requested stack output missing",
    "DELETE_FAILED",
    "Stack execution ended in ROLLBACK_COMPLETE",
    "Stack execution ended in UPDATE_ROLLBACK_COMPLETE",
}
CAPABILITIES = ("CAPABILITY_IAM", "CAPABILITY_NAMED_IAM", "CAPABILITY_AUTO_EXPAND")


class Failure(Exception):
    """A diagnostic safe for an execution log."""


# AWS transport, malformed responses, configuration and stack validation.
WORKER_ERRORS = (
    Failure,
    ClientError,
    BotoCoreError,
    OSError,
    LookupError,
    ValueError,
    TypeError,
    AttributeError,
    ArithmeticError,
    RuntimeError,
)


def require(condition, message):
    if not condition:
        raise Failure(message)


def diagnostic(exc):
    if isinstance(exc, Failure):
        return str(exc)
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        if re.fullmatch(r"[a-zA-Z0-9.]+", code):
            return f"{exc.operation_name}: {code}"
    # Input parsers, botocore and AWS status reasons may echo secrets.
    return type(exc).__name__


def mutation_error(stack, exc):
    reason = diagnostic(exc)
    if stack and stack.mutation_pending:
        if reason == "CloudFormation deadline reached":
            return reason
        return "CloudFormation operation failed"
    return reason if reason in SETTLED_ERRORS else SETTLED_CHECK


def definite_refusal(exc):
    # A later refusal says nothing about the first attempt. Duplicate tokens,
    # timeouts and unknown errors cannot establish rejection even on a 4xx.
    metadata = exc.response.get("ResponseMetadata", {})
    return (
        exc.operation_name in ("ExecuteChangeSet", "DeleteStack")
        and metadata.get("RetryAttempts") == 0
        and 400 <= metadata.get("HTTPStatusCode", 0) < 500
        and exc.response.get("Error", {}).get("Code")
        in {
            "AccessDenied",
            "AccessDeniedException",
            "UnauthorizedOperation",
            "InvalidClientTokenId",
            "ExpiredToken",
            "ExpiredTokenException",
            "SignatureDoesNotMatch",
            "Throttling",
            "ThrottlingException",
            "RequestLimitExceeded",
            "TooManyRequestsException",
            "ValidationError",
            "ValidationException",
            "ChangeSetNotFound",
            "InvalidChangeSetStatus",
            "InsufficientCapabilitiesException",
        }
    )


def validate_identity(account, region, name, arn=None):
    require(isinstance(account, str) and re.fullmatch("[0-9]{12}", account), "Invalid AWS account")
    require(
        isinstance(region, str) and re.fullmatch("[a-z]+-[a-z0-9-]+-[0-9]+", region), "Invalid region"
    )
    require(
        isinstance(name, str) and re.fullmatch("[A-Za-z][A-Za-z0-9-]{0,127}", name), "Invalid stack name"
    )
    if arn is not None:
        prefix = f"arn:aws:cloudformation:{region}:{account}:stack/{name}/"
        require(
            isinstance(arn, str) and re.fullmatch(prefix + "[A-Za-z0-9-]+", arn), "Stack ARN mismatch"
        )


def validate_inputs(body, params, caps, keys):
    require(
        isinstance(body, str) and body.strip() and len(body.encode()) <= 51200, "Invalid inline template"
    )
    require(
        isinstance(params, dict)
        and all(isinstance(k, str) and k and isinstance(v, str) for k, v in params.items()),
        "Parameters must map names to strings",
    )
    require(isinstance(caps, list) and all(c in CAPABILITIES for c in caps), "Invalid capabilities")
    validate_keys(keys)


def validate_keys(keys):
    require(
        isinstance(keys, list)
        and all(isinstance(k, str) and re.fullmatch("[A-Za-z0-9]+", k) for k in keys),
        "Invalid output keys",
    )
    fields = [
        re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", k)).lower()
        for k in keys
    ]
    require(len(fields) == len(set(fields)), "Output fields collide")


def change_identity(change, region, account):
    prefix = f"arn:aws:cloudformation:{region}:{account}:changeSet/"
    require(
        isinstance(change, str) and re.fullmatch(prefix + "[A-Za-z0-9-]+/[a-zA-Z0-9-]+", change),
        "Change set ARN mismatch",
    )


def snapshot(stack):
    return {
        k: str(stack[k])
        for k in (
            "StackStatus",
            "CreationTime",
            "LastUpdatedTime",
            "EnableTerminationProtection",
            "RoleARN",
        )
        if k in stack
    }


class Stack:
    def __init__(self, account, region, name, arn, deadline, trigger, operation):
        self.account, self.region, self.name, self.arn = account, region, name, arn
        self.deadline = deadline
        self.token = "openci-" + str(uuid.uuid4())
        self.operation = operation
        # Observation can fail after AWS accepted a request. A failed worker
        # alone is then insufficient to release the target.
        self.mutation_pending = False
        self.result = {"operation": operation, "trigger_id": trigger, "success": False}

    def check(self):
        require(
            math.isfinite(self.deadline) and time.time() < self.deadline,
            "CloudFormation deadline reached",
        )

    def wait(self):
        self.check()
        time.sleep(max(0, min(5, self.deadline - time.time())))
        self.check()

    def connect(self):
        self.check()
        validate_identity(self.account, self.region, self.name, self.arn)
        require(self.operation == "CREATE" or self.arn, "Recorded stack ARN required")
        sts = boto3.client("sts", region_name=self.region)
        require(sts.get_caller_identity()["Account"] == self.account, "Target account mismatch")
        self.client = boto3.client("cloudformation", region_name=self.region)
        if self.arn:
            self.result["stack_id"] = self.arn

    def call(self, method, **kwargs):
        self.check()
        return getattr(self.client, method)(**kwargs)

    def _submit_mutation(self, request, **kwargs):
        self.check()
        # The SDK can lose a response after CloudFormation accepts the call.
        self.mutation_pending = True
        try:
            request(StackName=self.arn, ClientRequestToken=self.token, **kwargs)
        except ParamValidationError:
            self.mutation_pending = False
            raise
        except ClientError as exc:
            if definite_refusal(exc):
                self.mutation_pending = False
            raise

    def pages(self, method, key, **args):
        seen = set()
        while True:
            page = self.call(method, **args)
            yield from page[key]
            token = page.get("NextToken")
            if not token:
                return
            require(token not in seen, "Repeated pagination token")
            seen.add(token)
            args["NextToken"] = token

    def describe(self):
        identity = self.arn or self.name
        try:
            (stack,) = self.call("describe_stacks", StackName=identity)["Stacks"]
        except ClientError as exc:
            error = exc.response["Error"]
            if (
                error["Code"] == "ValidationError"
                and error["Message"] == f"Stack with id {identity} does not exist"
            ):
                return {"StackStatus": "NOT_FOUND"}
            raise
        require(
            stack["StackName"] == self.name and (not self.arn or stack["StackId"] == self.arn),
            "DescribeStacks identity mismatch",
        )
        return stack

    def preview(self, body, params, caps, notify, before=None):
        before = before or self.describe()
        if self.operation == "CREATE":
            require(
                not self.arn and before["StackStatus"] == "NOT_FOUND", "Stack exists, refusing adoption"
            )
        else:
            require(before["StackStatus"] in STABLE, "Stack not ready for update")
        self.call("validate_template", TemplateBody=body)
        created = self.call(
            "create_change_set",
            StackName=self.arn or self.name,
            ChangeSetType=self.operation,
            ChangeSetName=self.token,
            ClientToken=self.token,
            TemplateBody=body,
            Parameters=[{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()],
            **({"Capabilities": caps} if caps else {}),
        )
        arn, change = created["StackId"], created["Id"]
        validate_identity(self.account, self.region, self.name, arn)
        require(not self.arn or self.arn == arn, "Changed stack ARN")
        change_identity(change, self.region, self.account)
        self.arn = arn
        self.result.update(stack_id=arn, change_set_id=change)
        notify(self.result.copy())
        return dict(self.review(change), stack_id=arn, change_set_id=change, before=snapshot(before))

    def review(self, change):
        change_identity(change, self.region, self.account)
        args = {"StackName": self.arn, "ChangeSetName": change}
        changes, seen = [], set()
        while True:
            page = self.call("describe_change_set", **args)
            require(page["StackId"] == self.arn and page["ChangeSetId"] == change, "Change set mismatch")
            status = page["Status"]
            if not seen and status in ("CREATE_PENDING", "CREATE_IN_PROGRESS"):
                self.wait()
                continue
            if (
                not seen
                and self.operation == "UPDATE"
                and status == "FAILED"
                and page.get("StatusReason", "").startswith(
                    (
                        "The submitted information didn't contain changes.",
                        "No updates are to be performed.",
                    )
                )
            ):
                return {"no_change": True, "changes": []}
            require(
                status == "CREATE_COMPLETE" and page["ExecutionStatus"] == "AVAILABLE",
                "Change set not executable",
            )
            for item in page["Changes"]:
                resource = item["ResourceChange"]
                changes.append(
                    {
                        key: resource[key]
                        for key in (
                            "Action",
                            "LogicalResourceId",
                            "ResourceType",
                            "Replacement",
                            "Scope",
                            "PolicyAction",
                        )
                        if key in resource
                    }
                )
            token = page.get("NextToken")
            if not token:
                return {"no_change": False, "changes": changes}
            require(token not in seen, "Repeated change set page")
            seen.add(token)
            args["NextToken"] = token

    def inventory(self, stack):
        resources = []
        if stack["StackStatus"] not in (
            "NOT_FOUND",
            "DELETE_COMPLETE",
            "DELETE_IN_PROGRESS",
            "REVIEW_IN_PROGRESS",
        ):
            for item in self.pages("list_stack_resources", "StackResourceSummaries", StackName=self.arn):
                resources.append(
                    {k: item[k] for k in ("LogicalResourceId", "ResourceType", "ResourceStatus")}
                )
        return {
            "stack_id": self.arn,
            "before": snapshot(stack),
            "resources": sorted(resources, key=lambda item: item["LogicalResourceId"]),
        }

    def recheck(self, plan):
        require(plan["stack_id"] == self.arn, "Plan ARN mismatch")
        stack = self.describe()
        if self.operation == "DELETE":
            # An exact-ARN deletion can finish during the approval pause.
            if stack["StackStatus"] not in DELETED:
                require(plan == self.inventory(stack), "Destroy inventory changed")
            return stack["StackStatus"]
        if self.operation == "CREATE":
            require(stack["StackStatus"] == "REVIEW_IN_PROGRESS", "Create no longer pending review")
        else:
            require(
                stack["StackStatus"] in STABLE and snapshot(stack) == plan["before"], "Stack changed"
            )
        fresh = self.review(plan["change_set_id"])
        require(all(plan[k] == v for k, v in fresh.items()), "Change set review changed")

    def execute(self, plan, keys):
        self.result.update(change_set_id=plan["change_set_id"])
        expected = self.operation + "_COMPLETE"
        if plan["no_change"]:
            self.result["no_change"] = True
        else:
            self._submit_mutation(self.client.execute_change_set, ChangeSetName=plan["change_set_id"])
            while True:
                self.wait()
                events = self.pages("describe_stack_events", "StackEvents", StackName=self.arn)
                status = next(
                    (
                        e["ResourceStatus"]
                        for e in events
                        if e.get("ClientRequestToken") == self.token
                        and e["StackId"] == self.arn
                        and e.get("PhysicalResourceId") == self.arn
                        and e.get("ResourceType") == "AWS::CloudFormation::Stack"
                    ),
                    None,
                )
                if status and not status.endswith("_IN_PROGRESS"):
                    if status != expected:
                        self.mutation_pending = False
                        raise Failure(f"Stack execution ended in {status}")
                    break
        stack = self.describe()
        self.mutation_pending = stack["StackStatus"].endswith("_IN_PROGRESS") and not plan["no_change"]
        self.outputs(stack, keys, STABLE if plan["no_change"] else {expected})

    def outputs(self, stack, keys, allowed):
        require(stack["StackStatus"] in allowed, "Unexpected final stack status")
        outputs = {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}
        require(all(k in outputs for k in keys), "Requested stack output missing")
        self.result.update(
            outputs={k: outputs[k] for k in keys}, status=stack["StackStatus"], success=True
        )

    def delete(self, status):
        if status == "DELETE_IN_PROGRESS":
            self.mutation_pending = True
        elif status not in DELETED:
            self._submit_mutation(self.client.delete_stack)
        while self.mutation_pending:
            self.wait()
            status = self.describe()["StackStatus"]
            self.mutation_pending = status not in DELETED and status != "DELETE_FAILED"
            require(status != "DELETE_FAILED", "DELETE_FAILED")
        self.result.update(status=status, success=True)

    def drift(self):
        detection = self.call("detect_stack_drift", StackName=self.arn)["StackDriftDetectionId"]
        while True:
            page = self.call("describe_stack_drift_detection_status", StackDriftDetectionId=detection)
            require(
                page["StackId"] == self.arn and page["StackDriftDetectionId"] == detection,
                "Drift detection mismatch",
            )
            if page["DetectionStatus"] == "DETECTION_IN_PROGRESS":
                self.wait()
                continue
            require(
                page["DetectionStatus"] == "DETECTION_COMPLETE"
                and page["StackDriftStatus"] in ("DRIFTED", "IN_SYNC"),
                "Drift detection incomplete",
            )
            self.result.update(status=page["StackDriftStatus"], detection_id=detection, success=True)
            return


def emit(prefix, result):
    print(prefix + json.dumps(result), flush=True)


def worker(env, approved=False):
    """Run an authorized publisher order or a previously confirmed openci-cf plan."""
    result = {"trigger_id": env.get("EXECUTION_ID"), "success": False}
    stack = None
    try:
        arn = env.get("CFN_STACK_ID") or None
        op = {"create": "UPDATE" if arn else "CREATE", "destroy": "DELETE"}[env["METHOD"]]
        result["operation"] = op
        require(result["trigger_id"], "Missing execution ID")
        plan = None
        if approved:
            with open("approved.json") as source:
                plan = json.load(source)
            require((op == "CREATE" or arn == plan["stack_id"]), "Approved ARN mismatch")
            arn = plan["stack_id"]
        stack = Stack(
            env["TARGET_AWS_ACCOUNT"],
            env["CFN_REGION"],
            env["CFN_STACK_NAME"],
            arn,
            float(env["CFN_DEADLINE"]),
            result["trigger_id"],
            op,
        )
        result = stack.result
        if op != "DELETE":
            keys = json.loads(env["CFN_OUTPUT_KEYS"])
            validate_keys(keys)
            if plan is None:
                inputs = (
                    env["CFN_TEMPLATE_BODY"],
                    json.loads(env["CFN_PARAMETERS"]),
                    json.loads(env["CFN_CAPABILITIES"]),
                )
                validate_inputs(*inputs, keys)
        stack.connect()
        if plan is not None:
            status = stack.recheck(plan)
            if op != "DELETE":
                result["change_set_id"] = plan["change_set_id"]
                emit(PREVIEW, result)
        elif op == "DELETE":
            status = stack.describe()["StackStatus"]
        else:
            plan = stack.preview(*inputs, lambda data: emit(PREVIEW, data))
        if op == "DELETE":
            stack.delete(status)
        else:
            stack.execute(plan, keys)
    except WORKER_ERRORS as exc:
        result["error"] = mutation_error(stack, exc) if approved else diagnostic(exc)
    emit(RESULT, result)
    return 0 if result["success"] else 1


def main():
    if sys.argv[1:] not in ([], ["--approved"]):
        print("usage: openci-cf-worker [--approved]", file=sys.stderr)
        return 2
    return worker(os.environ, sys.argv[1:] == ["--approved"])


if __name__ == "__main__":
    raise SystemExit(main())
