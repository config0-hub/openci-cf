"""HTTP API v2 proxy for AWS_IAM POST /runs and signed issue comments."""

import base64
import hmac
import json
import os
import re
import time
from datetime import datetime
from http.client import HTTPException

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from ..cloudformation import Failure, require
from .github import ClosedPullRequest, GitHub, command, digest, folders
from .registry import Conflict, Registry, registration, run_id_for


def api(event, settings, raw):
    iam = event["requestContext"].get("authorizer", {}).get("iam", {})
    arn = iam.get("userArn", "")
    role = re.fullmatch(r"arn:aws:sts::([0-9]{12}):assumed-role/([^/]+)/[^/]+", arn)
    if role:
        arn = f"arn:aws:iam::{role[1]}:role/{role[2]}"
    actions = settings["callers"].get(arn)
    if not arn or not actions:
        raise PermissionError
    body = json.loads(raw)
    require(
        set(body) == {"trigger_id", "commit_hash", "action", "idempotency_key", "folder_mode", "folders"}
        and body["folder_mode"] == "explicit"
        and body["action"] in ("plan", "report", "drift")
        and re.fullmatch("[0-9a-fA-F]{40}", body["commit_hash"])
        and re.fullmatch("[A-Za-z0-9._=-]{8,128}", body["idempotency_key"]),
        "Invalid request",
    )
    names = folders(body["folders"])
    if (
        body["trigger_id"] != settings["trigger_id"]
        or body["action"] not in actions
        or any(name not in settings["targets"] for name in names)
    ):
        raise PermissionError
    return body["idempotency_key"], {
        "action": body["action"],
        "commit_hash": body["commit_hash"].lower(),
        "folders": names,
        "notification_target": {"type": "registry"},
    }


class Ignored(Exception):
    """A valid delivery that starts nothing. GitHub receives the reason, the PR gets no comment."""


def automatic(data, settings):
    """Accept an opened or pushed PR. Prepare resolves its folders and repeats every check."""
    if data["action"] not in ("opened", "synchronize"):
        raise Ignored("pull_request_action")
    if settings.get("auto_preview") is not True:
        raise Ignored("auto_preview_disabled")
    pull, actor = data["pull_request"], data["sender"]["login"]
    pr, sha = pull["number"], pull["head"]["sha"]
    if (
        data["repository"]["full_name"] != settings["repo"]
        or pull["head"]["repo"]["full_name"] != settings["repo"]
        or actor not in settings["operators"]
    ):
        raise PermissionError
    require(type(pr) is int and pr > 0 and re.fullmatch("[0-9a-f]{40}", sha), "Invalid pull request")
    if pull["base"]["ref"] != settings["base"]:
        raise Ignored("other_base_branch")
    moment = timestamp(pull["updated_at"])
    # GitHub signs the transition as well. A later push can already show in the pull request.
    before, after = data.get("before"), data.get("after", sha)
    if after != sha:
        raise Ignored("pull_request_head_changed")
    try:
        live = GitHub(settings).pull(pr, actor)
    except ClosedPullRequest:
        raise Ignored("pull_request_not_open") from None
    # An older live record is a delayed read, which Prepare checks again. At the same second the
    # live head wins. Nothing is saved, so a redelivery can still start the run.
    if live["head"]["sha"] != sha and timestamp(live["updated_at"], fresh=False) >= moment:
        raise Ignored("pull_request_head_changed")
    # The delivery header is unsigned. Signed fields give a redelivery the same run, and the
    # previous head separates two pushes of one commit within a second.
    key = "pr-" + digest([pr, data["action"], before, sha, pull["updated_at"]])
    return key, {
        "action": "plan",
        "folders": [],
        "trigger_event": data["action"],
        "commit_hash": sha,
        "actor": actor,
        "notification_target": {"type": "github_pr", "pr_number": pr},
    }


def timestamp(value, fresh=True):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(
        moment.tzinfo and (not fresh or -60 <= time.time() - moment.timestamp() <= 600),
        "Stale delivery",
    )
    return moment


def webhook(event, settings, raw):
    headers = {k.lower(): v for k, v in event["headers"].items()}
    expected = "sha256=" + hmac.digest(settings["webhook_secret"].encode(), raw, "sha256").hex()
    if not hmac.compare_digest(expected, headers.get("x-hub-signature-256", "")):
        raise PermissionError
    if headers.get("x-github-event") == "pull_request":
        return automatic(json.loads(raw), settings)
    if headers.get("x-github-event") != "issue_comment":
        return None
    data = json.loads(raw)
    if (
        data["action"] != "created"
        or "pull_request" not in data["issue"]
        or not re.match(r"cf(?: |$)", data["comment"]["body"].strip())
    ):
        return None
    pr, comment = data["issue"]["number"], data["comment"]
    actor = comment["user"]["login"]
    if (
        data["repository"]["full_name"] != settings["repo"]
        or actor != data["sender"]["login"]
        or actor not in settings["operators"]
    ):
        raise PermissionError
    require(
        type(pr) is int and pr > 0 and type(comment["id"]) is int and comment["id"] > 0, "Invalid IDs"
    )
    timestamp(comment["created_at"])
    git = GitHub(settings)
    try:
        sha = git.head(pr, actor)
        if data["issue"].get("state") == "closed":
            raise ClosedPullRequest("Pull request closed or merged")
    except ClosedPullRequest:
        reject(git, pr, comment["id"], "Ignored because the pull request was closed or merged.")
        raise
    if comment["body"].strip() == "cf":
        reject(git, pr, comment["id"], "Expected a command. " + usage(settings))
        return None
    try:
        parsed = command(comment["body"])
    except Failure as exc:
        reject(git, pr, comment["id"], f"{exc}. {usage(settings)}")
        raise
    return comment["id"], dict(
        parsed,
        commit_hash=sha,
        command_comment_id=comment["id"],
        actor=actor,
        notification_target={"type": "github_pr", "pr_number": pr},
    )


def usage(settings):
    """Name only the commands this service can accept. The gates still decide each request."""
    allowed = [
        action
        for action in ("apply", "destroy")
        if settings.get("enable_apply") is True
        and any(target.get(action) is True for target in settings["targets"].values())
    ]
    text = (
        "Post one command per comment. Try `cf plan FOLDER`, `cf report FOLDER` or `cf drift FOLDER`. "
        "For pipelines use `cf plan pipeline NAME`. "
    )
    if "apply" in allowed:
        text += "After review use `cf apply FOLDER`, then `cf apply confirm TOKEN`. "
    if "destroy" in allowed:
        text += (
            "For deletion start with `cf plan --destroy FOLDER`. "
            "After review use `cf destroy FOLDER`, then `cf destroy confirm TOKEN`. "
        )
    if not allowed:
        text += "This service is for review only. Applies and destroys are turned off."
    return text.strip()


def reject(git, pr, comment_id, message):
    # Share the acceptance key so a replay after reopening cannot start a run.
    pk = "run#" + run_id_for(git.settings, "github", comment_id)
    if Registry().claim_reply(pk, "meta"):
        git.comment(pr, "openci-cf · " + message)


def response(code, **body):
    return {
        "statusCode": code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body),
    }


def handler(event, context):
    try:
        settings = registration()
        raw = (
            base64.b64decode(event["body"], validate=True)
            if event.get("isBase64Encoded")
            else event["body"].encode()
        )
        require(len(raw) <= 262144, "Payload too large")
        if event["routeKey"] == "POST /runs":
            source = "api"
            key, request = api(event, settings, raw)
        elif event["routeKey"] == "POST /webhook":
            source = "github"
            parsed = webhook(event, settings, raw)
            if not parsed:
                return response(200, ignored=True)
            key, request = parsed
        else:
            return response(404)
    except Ignored as exc:
        return response(200, ignored=True, reason=str(exc))
    except PermissionError:
        return response(403)
    except (Failure, ValueError, TypeError, AttributeError, KeyError):
        return response(400)
    except (BotoCoreError, ClientError, HTTPException, OSError, RuntimeError):
        return response(503)
    try:
        run, created = Registry().accept(settings, source, key, request)
        if run["status"] == "accepted":
            client = boto3.client("stepfunctions")
            try:
                client.start_execution(
                    stateMachineArn=os.environ["WORKFLOW"],
                    name=run["run_id"],
                    input=json.dumps({"run_id": run["run_id"]}),
                )
            except client.exceptions.ExecutionAlreadyExists:
                pass
        return response(202, run_id=run["run_id"], created=created)
    except Conflict:
        return response(409)
    except (BotoCoreError, ClientError, OSError, RuntimeError, KeyError, TypeError, ValueError):
        return response(503)
