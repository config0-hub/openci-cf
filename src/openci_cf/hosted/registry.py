"""Config0's registry keys and conditional updates for durable ownership."""

import hashlib
import json
import os
import re
import time

import boto3
from botocore.exceptions import ClientError

from ..cloudformation import Failure, require
from .github import digest

STATUS_RANK = {
    "accepted": 0,
    "preparing": 1,
    "submitting": 1,
    "running": 1,
    "succeeded": 2,
    "failed": 3,
    "infrastructure_error": 3,
}


class Conflict(Exception):
    pass


class TargetBusy(Failure):
    def __init__(self, target):
        super().__init__("Target busy")
        self.owner, self.revision = target["owner"], target["revision"]


def target_taken(exc):
    """Only the target's own condition failed. A closed run or another error is not a busy target."""
    reasons = [item.get("Code") for item in exc.response.get("CancellationReasons", [])]
    return (
        exc.response["Error"]["Code"] == "TransactionCanceledException"
        and len(reasons) == 2
        and reasons[0] == "None"
        and reasons[1] in ("ConditionalCheckFailed", "TransactionConflict")
    )


def folder_key(name):
    return "folder#" + hashlib.sha256(name.encode()).hexdigest()


def run_id_for(settings, source, key):
    return digest([settings["trigger_id"], settings["repo"], source, key])


def _registry_integer(number):
    # Do not turn a fractional DynamoDB deadline into a valid integer TTL.
    value = int(number)
    require(value == number, "Non-integral registry number")
    return value


class Registry:
    def __init__(self):
        self.table = boto3.resource("dynamodb").Table(os.environ["REGISTRY"])

    def get(self, pk, sk="meta"):
        item = self.table.get_item(Key={"pk": pk, "sk": sk}, ConsistentRead=True).get("Item")
        return json.loads(json.dumps(item, default=_registry_integer))

    def put(self, row, *, consume=False, lock_run=None):
        revision = row.get("revision", 0)
        condition = {"ConditionExpression": "attribute_not_exists(pk)"}
        if revision:
            condition = {
                "ConditionExpression": "revision = :expected",
                "ExpressionAttributeValues": {":expected": revision},
            }
        now = int(time.time())
        if consume:
            condition["ConditionExpression"] += " AND #used = :unused AND expires_at > :now"
            condition["ExpressionAttributeNames"] = {"#used": "used"}
            condition["ExpressionAttributeValues"].update({":unused": False, ":now": now})
        if "status" in row:
            row["status_rank"] = STATUS_RANK[row["status"]]
        if row["pk"].startswith(("run#", "intent#", "notice#")):
            row.setdefault("created_at", now)
            row.setdefault("expire_ttl", row["created_at"] + 90 * 86400)
        update = dict(row, revision=revision + 1, updated_at=now)
        try:
            if lock_run:
                # A stopped Prepare invocation may keep running after EventBridge
                # closes the run. Fence every new lock against that terminal write.
                self.table.meta.client.transact_write_items(
                    TransactItems=[
                        {
                            "ConditionCheck": {
                                "TableName": self.table.name,
                                "Key": {"pk": lock_run["pk"], "sk": "meta"},
                                "ConditionExpression": "revision = :revision AND #status = :running",
                                "ExpressionAttributeNames": {"#status": "status"},
                                "ExpressionAttributeValues": {
                                    ":revision": lock_run["revision"],
                                    ":running": "running",
                                },
                            }
                        },
                        {"Put": {"TableName": self.table.name, "Item": update, **condition}},
                    ]
                )
            else:
                self.table.put_item(Item=update, **condition)
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                raise Conflict from None
            raise
        row.update(update)

    def claim_reply(self, pk, sk):
        """Reserve one POST even if GitHub receives it but the response is lost."""
        try:
            self.put({"pk": pk, "sk": sk, "reply_claimed": True})
            return True
        except Conflict:
            return False

    def accept(self, settings, source, key, request):
        trigger = settings["trigger_id"]
        repo = settings["repo"]
        run_id = run_id_for(settings, source, key)
        now = int(time.time())
        row = dict(
            request,
            pk="run#" + run_id,
            sk="meta",
            run_id=run_id,
            created_at=now,
            trigger_id=trigger,
            repo_name=repo,
            ingress_source=source,
            fingerprint=digest(request),
            status="accepted",
            gsi1pk="repo#" + trigger,
            gsi1sk=f"{now:020d}#{run_id}",
        )
        try:
            self.put(row)
            return row, True
        except Conflict:
            existing = self.get(row["pk"])
            if existing.get("fingerprint") != row["fingerprint"]:
                raise Conflict from None
            return existing, False

    def lock(self, run, identity):
        pk = "stack#" + identity
        target = self.get(pk) or {"pk": pk, "sk": "meta"}
        if "owner" in target:
            raise TargetBusy(target)
        target.update(owner=run["run_id"])
        try:
            self.put(target, lock_run=run)
        except ClientError as exc:
            if not target_taken(exc):
                raise
            # Another run changed the target after the read. Report its holder, never retry.
            current = self.get(pk) or {}
            if current.get("owner", run["run_id"]) == run["run_id"]:
                raise
            raise TargetBusy(current) from None
        return target

    def owned(self, run, identity):
        target = self.get("stack#" + identity)
        require(target["owner"] == run["run_id"], "Lock lost")
        return target


def registration():
    arn = os.environ["REGISTRATION"]
    settings = json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"])
    require(
        re.fullmatch("[A-Za-z0-9._=-]{1,128}", settings["trigger_id"])
        and isinstance(settings["callers"], dict)
        and all(
            isinstance(actions, list) and set(actions) <= {"plan", "drift", "report"}
            for actions in settings["callers"].values()
        )
        and isinstance(settings.get("reviewers", []), list)
        and settings["github_token"]
        and len(settings["webhook_secret"]) >= 32
        and isinstance(settings["operators"], list),
        "Invalid registration",
    )
    return settings
