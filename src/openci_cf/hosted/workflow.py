"""Step Functions tasks. Only run IDs, folder names and wait times enter workflow history."""

import json
import os
import re
import time
import uuid
from http.client import HTTPException
from subprocess import SubprocessError

import yaml

from ..cloudformation import WORKER_ERRORS, Failure, require, validate_identity
from ..engine import ResourceRefused
from . import gates, transport
from .github import GitHub
from .registry import Conflict, Registry, folder_key, registration

TERMINAL = ("succeeded", "failed", "infrastructure_error")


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
    checked = gates.checked_plan(db, git, run, configs, targets)
    folder = checked["folders"][0]
    verify(git, run)
    if intent:
        gates.authorize(db, run, intent, checked, targets[folder], consume)
    else:
        gates.issue(db, git, run, checked, targets[folder])
    return folder, configs[folder], targets[folder]


def prepare(db, git, run):
    require(run["status"] == "accepted", "Already started")
    verify(git, run)
    intent = gates.token_record(db, run) if "confirm" in run else None
    names, checkpoint = gates.selection(git, run, intent)
    identities = {name: git.settings["targets"][name]["identity"] for name in names}
    require(len(set(identities.values())) == len(names), "Repeated target")
    run.update(status="running", selection=names, checkpoint=checkpoint, identities=identities)
    db.put(run)
    for identity in sorted(identities.values()):
        db.lock(run, identity)
    wait = 0
    if run["action"] in gates.GRACE:
        folder, _, _ = check_mutation(db, git, run, intent, True)
        names = [folder] if intent else []
        if intent:
            wait = gates.GRACE[run["action"]] + 1
            run.update(source_run_id=intent["source_run_id"])
    run.update(jobs=names)
    db.put(run)
    return {"run_id": run["run_id"], "folders": names, "wait": wait}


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
    action = run["action"]
    if action in gates.GRACE:
        intent = gates.token_record(db, run)
        expected, cfg, target = check_mutation(db, git, run, intent, False)
        require(expected == folder, "Wrong checkpoint")
        source = db.get("run#" + intent["source_run_id"], folder_key(folder))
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
    require(row["status"] == "running", "Unacknowledged job")
    target = db.owned(run, row["identity"])
    evidence = transport.collect(row)
    if evidence is None:
        return {"pending": True}
    action = row["action"]
    if evidence.get("status") == "failed":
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


def summary(run, rows):
    text = f"openci-cf {run['action']} {run['status']} · `{run['run_id']}` at `{run['commit_hash']}`"
    for row in rows:
        text += f"\n\n**`{row['folder']}`** {row.get('stack_status', row['status'])}"
        if "stack_id" in row:
            text += f"\n\n`{row['stack_id']}`"
        if "plan" in row:
            review = json.dumps(row["plan"], indent=2).replace("`", "\\u0060")
            text += f"\n\n```json\n{review}\n```"
    return text


def finish(db, git, run, failure=None):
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
    statuses = {r["status"] for r in rows}
    run["status"] = failure or next(
        (s for s in ("infrastructure_error", "failed") if s in statuses), "succeeded"
    )
    if run["action"] == "drift":
        if any(r.get("drift_detected") is True for r in rows):
            run["drift_detected"] = True
        elif rows and all(r.get("drift_detected") is False for r in rows):
            run["drift_detected"] = False
    if "confirm" in run and run["status"] == "succeeded" and run["checkpoint"]:
        run.update(run["checkpoint"])
    if (
        git
        and git.repo == run["repo_name"]
        and run["ingress_source"] == "github"
        and not run.get("intent_id")
    ):
        try:
            git.comment(run["notification_target"]["pr_number"], summary(run, rows))
        except (Failure, HTTPException, OSError, ValueError, RuntimeError):
            run["notification_failed"] = True
            if run["action"] in ("plan", "plan_destroy"):
                run["status"] = "failed"
    db.put(run)
    return release(db, run)


def release(db, run):
    # Hold an ambiguous submission until operator reconciliation. Never unlock a different owner.
    for name, identity_value in run.get("identities", {}).items():
        target = db.get("stack#" + identity_value)
        if not target or target.get("owner") != run["run_id"]:
            continue
        row = db.get(run["pk"], folder_key(name))
        if (
            row
            and row.get("dispatch_possible", bool(row.get("execution_id")))
            and row["status"] not in ("succeeded", "failed")
        ):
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
        if phase == "abort":
            return finish(db, None, run, "infrastructure_error")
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
        if phase in ("abort", "finish"):
            raise
        if phase == "prepare":
            run["failure_stage"] = "prepare"
            finish(db, git, run, "failed" if isinstance(exc, Failure) else "infrastructure_error")
            return {"run_id": run["run_id"], "folders": [], "wait": 0}
        row = db.get(run["pk"], folder_key(event["folder"])) or {
            "pk": run["pk"],
            "sk": folder_key(event["folder"]),
            "folder": event["folder"],
        }
        if isinstance(exc, ResourceRefused):
            row["dispatch_possible"] = False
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
    return handler({"phase": "abort", "run_id": name}, context)


def handler(event, context):
    try:
        return task(event)
    except WORKER_ERRORS + (Conflict, HTTPException, SubprocessError, yaml.YAMLError):
        # Avoid Lambda exception rendering of untrusted inputs and AWS messages.
        raise RuntimeError("openci-cf workflow task failed") from None
