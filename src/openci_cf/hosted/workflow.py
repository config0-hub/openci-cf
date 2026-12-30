"""Step Functions tasks. Only run IDs, folder names and wait times enter workflow history."""

import json
import logging
import os
import re
import time
import uuid
from http.client import HTTPException
from subprocess import SubprocessError

import yaml
from botocore.exceptions import BotoCoreError, ClientError

from ..cloudformation import WORKER_ERRORS, Failure, require, validate_identity
from ..engine import ResourceRefused
from . import gates, transport
from .github import COMMENT_LIMIT, GitHub
from .registry import Conflict, Registry, folder_key, registration

logger = logging.getLogger(__name__)
TERMINAL = ("succeeded", "failed", "infrastructure_error")
COMMENT_ERRORS = (Failure, HTTPException, OSError, ValueError, RuntimeError, BotoCoreError, ClientError)
RECONCILE = " Have an operator check the original run, engine, stack and lock owner. Do not resubmit."
INTERRUPTED_EARLY = "Workflow interrupted before dispatch"


def verify(git, run):
    require(
        git.repo == run["repo_name"] and git.settings["trigger_id"] == run["trigger_id"],
        "Registration changed",
    )
    if run["ingress_source"] == "github":
        sha = git.head(
            run["notification_target"]["pr_number"], run["actor"], approval=run["action"] in gates.GRACE
        )
        require(sha == run["commit_hash"], "Head moved")
    else:
        require(run["action"] in ("plan", "drift", "report"), "Unauthorized action")


def resolve(git, run, name):
    cfg = git.config(run["commit_hash"], name, run["action"] in ("plan", "apply"))
    require(cfg["identity"] == run["identities"][name], "Target changed")
    return cfg


def check_mutation(db, git, run, intent, consume):
    configs = {name: resolve(git, run, name) for name in run["selection"]}
    targets = {name: db.owned(run, cfg["identity"]) for name, cfg in configs.items()}
    checked, source = gates.checked_plan(db, git, run, configs, targets)
    folder = checked["folders"][0]
    verify(git, run)
    if intent:
        gates.authorize(db, run, intent, checked, targets[folder], consume)
    else:
        gates.issue(db, git, run, checked, targets[folder], source)
    return folder, configs[folder], targets[folder], source


def prepare(db, git, run):
    if run["status"] == "running" and "jobs" in run:
        return prepared(run)
    require(run["status"] == "accepted", "Already started")
    verify(git, run)
    intent = gates.token_record(db, run) if "confirm" in run else None
    # A previous dispatch may already have consumed the plan. Only a bound token
    # can identify its consumer, and Submit still rechecks that consumer after grace.
    if intent and intent.get("used") is True:
        consumer = intent.get("consumer")
        reference = (
            f" `{consumer}`"
            if isinstance(consumer, str) and re.fullmatch("[a-f0-9]{64}", consumer)
            else ""
        )
        raise Failure(
            f"Token already used. Check the original run{reference} with an operator. "
            "Do not resubmit this token"
        )
    names, checkpoint = gates.selection(git, run, intent)
    require(all(name in git.settings["targets"] for name in names), "Unregistered folder")
    identities = {name: git.settings["targets"][name]["identity"] for name in names}
    require(len(set(identities.values())) == len(names), "Repeated target")
    run.update(status="running", selection=names, checkpoint=checkpoint, identities=identities)
    db.put(run)
    for identity in sorted(identities.values()):
        db.lock(run, identity)
    if run["action"] in gates.GRACE:
        folder, _, _, _ = check_mutation(db, git, run, intent, True)
        names = [folder] if intent else []
        if intent:
            run.update(source_run_id=intent["source_run_id"])
    run.update(jobs=names)
    db.put(run)
    # Only the invocation that saved the prepared jobs can acknowledge them.
    if names and run["ingress_source"] == "github":
        action = run["action"]
        text = f"openci-cf {action} accepted · run `{run['run_id']}`"
        if intent:
            text += (
                f" · `{folder}`. Confirmation consumed. At least {gates.GRACE[action]} seconds "
                "before dispatch. Close the PR during grace to block dispatch at recheck."
            )
        try:
            git.comment(run["notification_target"]["pr_number"], text)
        except COMMENT_ERRORS:
            logger.warning("Could not acknowledge run %s", run["run_id"])
    return prepared(run)


def prepared(run):
    wait = gates.GRACE[run["action"]] + 1 if "confirm" in run else 0
    return {"run_id": run["run_id"], "folders": run["jobs"], "wait": wait}


def identity(git, folder, cfg, target, action):
    # An initial ARN is trusted operator state. The PR may only echo it.
    if "arn" not in target:
        target["arn"] = git.settings["targets"][folder].get("stack_id")
    arn = target["arn"]
    validate_identity(cfg["account"], cfg["region"], cfg["name"], arn)
    require(not cfg["arn"] or cfg["arn"] == arn, "Unregistered ARN")
    if action == "plan" and (not arn or target.get("deleted")):
        require(not cfg["arn"], "Stale ARN")
        return "CREATE", None, None
    require(arn, "No stack recorded")
    if action == "plan" and "pending" in target:
        return "CREATE", arn, target["pending"]
    operation = {"plan": "UPDATE", "plan_destroy": "DELETE", "report": "REPORT", "drift": "DRIFT"}[
        action
    ]
    return operation, arn, None


def submit(db, git, run, folder):
    existing = db.get(run["pk"], folder_key(folder))
    if existing:
        return {"pending": existing["status"] not in TERMINAL}
    action = run["action"]
    if action in gates.GRACE:
        intent = gates.token_record(db, run)
        expected, cfg, target, source = check_mutation(db, git, run, intent, False)
        require(expected == folder, "Wrong checkpoint")
        operation, arn, approved = source["operation"], source["stack_id"], source["plan"]
        target.pop("intent_id")
        target.pop("last_plan")
        target.pop("mutation_run_id", None)
    else:
        verify(git, run)
        cfg = resolve(git, run, folder)
        target = db.owned(run, cfg["identity"])
        if action in ("plan", "plan_destroy"):
            target.update(last_plan=run["run_id"])
        operation, arn, approved = identity(git, folder, cfg, target, action)
    db.put(target)
    now = int(time.time())
    job = dict(
        action=action,
        operation=operation,
        arn=arn,
        execution_id="cf-" + uuid.uuid4().hex,
        deadline=now + cfg["timeout"] + 180,
        **{k: cfg[k] for k in ("account", "region", "name", "pin", "keys")},
    )
    row = dict(
        job,
        pk=run["pk"],
        sk=folder_key(folder),
        folder=folder,
        identity=cfg["identity"],
        status="preparing",
        dispatch_possible=False,
        submitted_at=now,
        artifact_pin=cfg["artifact_pin"],
    )
    if approved:
        job["plan"] = row["approved"] = approved
    if action == "plan":
        if approved:
            row["reuse_allowed"] = job["reuse_allowed"] = target["artifact_pin"] == cfg["artifact_pin"]
        job["inputs"] = cfg["inputs"]
    db.put(row)

    def before_send():
        row.update(status="submitting", dispatch_possible=True)
        db.put(row)

    ack = transport.dispatch(git.settings, job, cfg["timeout"], before_send)
    row.update(status="running", **ack)
    db.put(row)
    return {"pending": True}


def poll(db, run, folder):
    row = db.get(run["pk"], folder_key(folder))
    if row["status"] in TERMINAL:
        return {"pending": False}
    require(row["status"] == "running", "Unacknowledged job")
    target = db.owned(run, row["identity"])
    evidence = transport.collect(row)
    if evidence is None:
        return {"pending": True}
    action = row["action"]
    if evidence.get("status") in ("failed", "infrastructure_error"):
        if evidence.get("install_unconfirmed"):
            target.update(arn=evidence["stack_id"], deleted=False, install_unconfirmed=True)
            db.put(target)
        row.update(evidence)
        db.put(row)
        return {"pending": False}
    if evidence.get("operation") == "UPDATE":
        row.pop("approved", None)
        target.pop("pending", None)
        target.pop("artifact_pin", None)
    elif action == "plan" and row["operation"] == "CREATE":
        target.update(
            arn=evidence["stack_id"],
            pending=evidence["plan"],
            artifact_pin=row["artifact_pin"],
            deleted=False,
        )
    if action in gates.GRACE:
        target.pop("pending", None)
        target.pop("install_unconfirmed", None)
        target.update(deleted=action == "destroy", mutation_run_id=run["run_id"])
    db.put(target)
    row.update(status="succeeded", **evidence)
    db.put(row)
    return {"pending": False}


def dispatch_possible(row):
    # Older jobs have only an execution ID. Resolution can fail before either field exists.
    return row.get("dispatch_possible", bool(row.get("execution_id")))


def recovery(run, row):
    reason = row.get("reason", "")
    folder = row["folder"]
    if row["status"] == "infrastructure_error" and not dispatch_possible(row):
        return " · Job not dispatched."
    if reason == "Pending CREATE inputs changed":
        return (
            " · REVIEW_IN_PROGRESS. Restore the original template, parameters and capabilities "
            f"and run `{gates.read_command(run)}` only to reopen that review. Applying would deploy "
            f"the original inputs. To keep the edit, ask an operator to check `cf report {folder}`, "
            "the ARN and change set before separately approved cleanup (docs/HOSTED.md)."
        )
    if run["action"] == "plan" and (
        reason.startswith("REVIEW_IN_PROGRESS")
        or (row.get("install_unconfirmed") and not row.get("approved"))
    ):
        return (
            f". A failed CREATE with no saved review cannot be reopened. Check `cf report {folder}` "
            "for REVIEW_IN_PROGRESS. Ask an operator to reconcile the ARN and change set before "
            "separately approved cleanup (docs/HOSTED.md)."
        )
    if row["status"] == "failed" and row.get("execution_id"):
        return ". Check the engine result and stack before proceeding."
    return ""


def summary(run, rows, *, compact=False):
    action = run["action"]
    pipeline = run.get("pipeline")
    preview = action in gates.PREVIEW.values()
    verb = "apply" if action == "plan" else "destroy"
    text = f"openci-cf {action} {run['status']} · `{run['run_id']}` at `{run['commit_hash']}`"
    errors = [row for row in rows if row["status"] == "infrastructure_error"]
    if compact:
        text += ". Review too large."
        if not errors:
            return text + " Split the request."
    for position, row in enumerate(rows, 1):
        if compact and row["status"] != "infrastructure_error":
            continue
        prefix = f"Step {position} · " if pipeline and preview else ""
        label = row.get("reason", row.get("stack_status", row["status"]))
        text += f"\n\n{prefix}**`{row['folder']}`** {label}" + recovery(run, row)
        if prefix and run["status"] == "succeeded":
            text += f" · `cf {verb} pipeline {pipeline} step {position}`"
        if "stack_id" in row:
            text += f"\n\n`{row['stack_id']}`"
        elif action in gates.GRACE and row.get("arn"):
            text += f"\n\nRecorded stack `{row['arn']}`"
        if "plan" in row and not compact:
            review = json.dumps(row["plan"], indent=2).replace("`", "\\u0060")
            text += f"\n\n```json\n{review}\n```"
    if action == "drift" and (run.get("drift_detected") or run["status"] != "succeeded"):
        text += "\n\nInvestigate drift or incomplete checks. Review a fresh preview before any change."
    if run["status"] != "succeeded":
        if run.get("reason"):
            text += "\n\n" + run["reason"] + "."
        reasons = {item.get("reason") for item in [run, *rows]}
        if errors:
            if any(dispatch_possible(row) for row in errors):
                return text + "\n\nDispatch may be unresolved." + RECONCILE
            return text + "\n\nCorrect the cause before a new request."
        if run["status"] == "infrastructure_error" and (
            run.get("failure_stage") == "prepare" or INTERRUPTED_EARLY in reasons
        ):
            return text + "\n\nJob not dispatched. Correct the cause before a new request."
        if run["status"] == "infrastructure_error" or reasons & {"Target busy", "Token already used"}:
            return text + RECONCILE
        if "Head moved" in reasons and "confirm" in run and not run.get("selection"):
            # Verification failed before token lookup. Do not infer a target or prior outcome.
            return text + " Check the original run. Do not resubmit while its outcome is uncertain."
        if "Head moved" in reasons and action not in gates.GRACE:
            return text + f" Retry on the current head with `{gates.read_command(run)}`."
        if action in gates.GRACE and reasons & {
            "Head moved",
            "Missing plan",
            "No current PR plan",
            "Partial plan",
            "Plan expired",
            "Plan superseded",
            "Replan after current checkpoints",
        }:
            return text + f" Create a fresh PR plan with `{gates.read_command(run)}`."
        if reasons & {"Token expired", "Wrong token", "Intent superseded"}:
            return text + " Check the current PR plan and request a new confirmation."
        return text
    if preview:
        if pipeline:
            text += (
                "\n\nAfter review, request only the next step. Replan the full pipeline between steps."
            )
        else:
            text += "\n\nAfter review and approval, request one folder with " + " or ".join(
                f"`cf {verb} {row['folder']}`" for row in rows
            )
    elif pipeline and action in gates.GRACE:
        step = run["step_index"]
        text += f"\n\nCheckpoint {step}/{run['step_count']} complete."
        if step < run["step_count"]:
            text += (
                f" Replan with `{gates.read_command(run)}`, then review before "
                f"`cf {action} pipeline {pipeline} step {step + 1}`."
            )
    return text


def finish(db, git, run, failure=None, *, interrupted=False):
    if run["status"] in TERMINAL:
        return release(db, run)
    rows = []
    for folder in run.get("jobs", []):
        row = db.get(run["pk"], folder_key(folder))
        if not row or row["status"] not in TERMINAL:
            row = row or {"pk": run["pk"], "sk": folder_key(folder), "folder": folder}
            row.update(status="infrastructure_error")
            db.put(row)
        rows.append(row)
    if interrupted:
        failure = "infrastructure_error"
        if "confirm" in run and rows and rows[0]["status"] == "succeeded":
            row = rows[0]
            run["reason"] = (
                f"Workflow interrupted after verifying `{row['folder']}` "
                f"{row['stack_status']} (`{row['stack_id']}`)"
            )
            if run["checkpoint"]:
                run["reason"] += ". No checkpoint credit"
        elif any(dispatch_possible(row) for row in rows):
            run["reason"] = "Workflow interrupted. An engine job may still be running"
        else:
            run["reason"] = INTERRUPTED_EARLY
    statuses = {r["status"] for r in rows}
    run["status"] = failure or next(
        (s for s in ("infrastructure_error", "failed") if s in statuses), "succeeded"
    )
    if run["action"] == "drift":
        if any(r.get("drift_detected") is True for r in rows):
            run["drift_detected"] = True
        elif rows and all(r.get("drift_detected") is False for r in rows):
            run["drift_detected"] = False
    confirmed = "confirm" in run and run["status"] == "succeeded"
    if confirmed:
        # The gate requires a saved confirmation. Leave the reply for Abort if this write fails.
        run.update(run["checkpoint"])
        db.put(run)
    review = run["ingress_source"] == "github" and run["action"] in gates.PREVIEW.values()
    if (
        git
        and git.repo == run["repo_name"]
        and git.settings["trigger_id"] == run["trigger_id"]
        and run["ingress_source"] == "github"
        and (not run.get("intent_id") or run["status"] != "succeeded")
    ):
        try:
            require(db.claim_reply(run["pk"], "summary"), "Summary already claimed")
            text = summary(run, rows)
            if len(text) >= COMMENT_LIMIT and run["action"] in gates.PREVIEW.values():
                run.update(status="failed", notification_failed=True)
                text = summary(run, rows, compact=True)
            git.comment(run["notification_target"]["pr_number"], text)
            if review and run["status"] == "succeeded":
                run["review_published"] = True
        except COMMENT_ERRORS:
            run["notification_failed"] = True
            if review:
                run["status"] = "failed"
    elif review and run["status"] == "succeeded":
        run.update(status="failed", notification_failed=True)
    if not confirmed or run.get("notification_failed"):
        db.put(run)
    return release(db, run)


def abort(db, run, notify):
    # Fence late submissions before any external call. EventBridge has registry access only.
    result = finish(db, None, run, interrupted=True)
    if notify and run["ingress_source"] == "github":
        try:
            git = GitHub(registration())
            if (
                git.repo == run["repo_name"]
                and git.settings["trigger_id"] == run["trigger_id"]
                and db.claim_reply(run["pk"], "summary")
            ):
                git.comment(run["notification_target"]["pr_number"], summary(run, []))
        except COMMENT_ERRORS + (KeyError, TypeError, AttributeError):
            logger.warning("Could not publish interruption for run %s", run["run_id"])
    return result


def release(db, run):
    # Hold an ambiguous submission until operator reconciliation. Never unlock a different owner.
    for name, identity_value in run.get("identities", {}).items():
        target = db.get("stack#" + identity_value)
        if not target or target.get("owner") != run["run_id"]:
            continue
        row = db.get(run["pk"], folder_key(name))
        if row and dispatch_possible(row) and row["status"] not in ("succeeded", "failed"):
            continue
        del target["owner"]
        db.put(target)
    return {}


def task(event):
    db = Registry()
    run = db.get("run#" + event["run_id"])
    phase = event["phase"]
    if run["status"] in TERMINAL:
        return release(db, run)
    git = None
    try:
        if phase in ("abort", "finalize"):
            return abort(db, run, phase == "abort")
        if phase in ("poll", "submit"):
            require(run["status"] == "running" and event["folder"] in run["jobs"], "Invalid task")
        if phase == "poll":
            return poll(db, run, event["folder"])
        git = GitHub(registration())
        if phase == "prepare":
            return prepare(db, git, run)
        if phase == "submit":
            return submit(db, git, run, event["folder"])
        if phase == "finish":
            return finish(db, git, run)
        raise ValueError
    except Exception as exc:
        if phase in ("abort", "finalize", "finish"):
            raise
        if phase == "prepare":
            run["failure_stage"] = "prepare"
            if isinstance(exc, Failure):
                run["reason"] = str(exc)
            finish(db, git, run, "failed" if isinstance(exc, Failure) else "infrastructure_error")
            return {"run_id": run["run_id"], "folders": [], "wait": 0}
        row = db.get(run["pk"], folder_key(event["folder"])) or {
            "pk": run["pk"],
            "sk": folder_key(event["folder"]),
            "folder": event["folder"],
        }
        if row.get("status") in TERMINAL:
            return {"pending": False}
        if phase == "poll":
            row["reason"] = "Unverified engine evidence"
        elif isinstance(exc, ResourceRefused):
            row["reason"] = "Submission rejected"
            row["dispatch_possible"] = False
        elif row.get("dispatch_possible"):
            row["reason"] = "Submission unconfirmed"
        elif isinstance(exc, Failure):
            row["reason"] = str(exc)
        row["failure_stage"] = phase
        row["status"] = (
            "failed"
            if isinstance(exc, Failure) and "execution_id" not in row
            else "infrastructure_error"
        )
        db.put(row)
        return {"pending": False}


def finalize_event(event, context):
    """Handle terminal Standard workflow events even when no Task is active."""
    detail = event["detail"]
    machine = os.environ["WORKFLOW"]
    name = detail["name"]
    expected = machine.replace(":stateMachine:", ":execution:") + ":" + name
    require(
        event["source"] == "aws.states"
        and event["detail-type"] == "Step Functions Execution Status Change"
        and detail["status"] in ("FAILED", "TIMED_OUT", "ABORTED")
        and detail["stateMachineArn"] == machine
        and detail["executionArn"] == expected
        and re.fullmatch("[a-f0-9]{64}", name),
        "Unexpected workflow event",
    )
    return handler({"phase": "finalize", "run_id": name}, context)


def handler(event, context):
    try:
        return task(event)
    except WORKER_ERRORS + (Conflict, HTTPException, SubprocessError, yaml.YAMLError):
        # Avoid Lambda exception rendering of untrusted inputs and AWS messages.
        raise RuntimeError("openci-cf workflow task failed") from None
