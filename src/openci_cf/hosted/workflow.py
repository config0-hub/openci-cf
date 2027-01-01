"""Step Functions tasks. Only run IDs, folder names and wait times enter workflow history."""

import logging
import os
import re
import time
import uuid
from functools import cache
from http.client import HTTPException
from subprocess import SubprocessError

import yaml
from botocore.exceptions import BotoCoreError, ClientError

from ..cloudformation import WORKER_ERRORS, Failure, require, validate_identity
from ..engine import ResourceRefused
from . import gates, transport
from .github import COMMENT_LIMIT, CONTROLLER_SECONDS, READ_ERRORS, GitHub, Unreadable, digest
from .registry import Conflict, Registry, TargetBusy, folder_key, registration
from .report import (
    INTERRUPTED_EARLY,
    NAMES,
    RECONCILE,
    accepted,
    checks,
    current,
    dispatch_possible,
    kept,
    outdated,
    summary,
    uncertain,
    underway,
)
from .review import link

logger = logging.getLogger(__name__)
TERMINAL = ("succeeded", "failed", "infrastructure_error")
COMMENT_ERRORS = (Failure, HTTPException, OSError, ValueError, RuntimeError, BotoCoreError, ClientError)
REGISTRY_ERRORS = (Conflict, BotoCoreError, ClientError)
# A comment or status is never worth a run. This also covers answers of an unexpected shape.
NOTICE_ERRORS = (*COMMENT_ERRORS, *REGISTRY_ERRORS, LookupError, TypeError, AttributeError)
NOTICES_KEPT = 100


def registered(git, run):
    """A comment ID belongs to the run's own repository. Another registration must not use it."""
    return git.repo == run["repo_name"] and git.settings["trigger_id"] == run["trigger_id"]


def verify(git, run):
    require(registered(git, run), "Registration changed")
    if run.get("trigger_event"):
        require(git.settings.get("auto_preview") is True, "Automatic previews disabled")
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
    if run.get("trigger_event"):
        select_changed(git, run)
    if run.get("skipped"):
        names, checkpoint = [], {}
    else:
        names, checkpoint = gates.selection(git, run, intent)
    require(all(name in git.settings["targets"] for name in names), "Unregistered folder")
    identities = {name: git.settings["targets"][name]["identity"] for name in names}
    require(len(set(identities.values())) == len(names), "Repeated target")
    run.update(status="running", selection=names, checkpoint=checkpoint, identities=identities)
    db.put(run)
    revisions = run["target_revisions"] = {}
    for name in sorted(names, key=identities.get):
        try:
            revisions[name] = db.lock(run, identities[name])["revision"]
        except TargetBusy as exc:
            revisions[name] = exc.revision
            holders = run["target_holders"] = {name: exc.owner}
            for other in names:
                if other not in revisions:
                    target = db.get("stack#" + identities[other]) or {}
                    revisions[other] = target.get("revision", 0)
                    if "owner" in target:
                        holders[other] = target["owner"]
            note_owner(db, run, name, exc.owner)
            if intent:
                run["busy"].update(token_state(db, intent))
            if run["action"] in gates.GRACE:
                run["busy"].update(change_gate(db, git, run))
            raise
    if run["action"] in gates.GRACE:
        folder, _, _, source = check_mutation(db, git, run, intent, True)
        names = [folder] if intent else []
        if intent:
            issuer = db.get("run#" + intent["intent_run_id"])
            run.update(source_run_id=intent["source_run_id"], requester=issuer["actor"])
            # Only the run that used the token takes over its prompt.
            if type(issuer.get("change_comment_id")) is int:
                fields = ("intent_id", "token", "expires_at", "pipeline", "step_index")
                run.update(
                    change_comment_id=issuer["change_comment_id"],
                    prompt={key: intent[key] for key in fields if key in intent},
                )
    run.update(jobs=names)
    db.put(run)
    # Only the invocation that saved the prepared jobs can acknowledge them.
    if names and run["ingress_source"] == "github":
        try:
            if intent:
                show(db, git, run, source)
            else:
                posted = git.comment(run["notification_target"]["pr_number"], accepted(run))
                if gates.posted_id(posted):
                    db.put(dict(run, progress_comment_id=posted["id"]))
        except NOTICE_ERRORS:
            logger.warning("Could not acknowledge run %s", run["run_id"])
    return prepared(run)


def token_state(db, intent):
    """Describe a confirmation that found its folder busy. Another run can have used it since."""
    latest = db.get(intent["pk"])
    if latest["used"]:
        return {"confirm_state": "used", "confirm_consumer": latest["consumer"]}
    state = "open" if latest["expires_at"] > time.time() else "expired"
    return {"confirm_state": state, "confirm_until": latest["expires_at"]}


def completed(db, git, run, steps):
    """Count the leading steps that are complete, or return None if that cannot be told now.

    Display only, predecessors decides.
    """
    holder = run["busy"].get("action")
    # A running change can complete an earlier step or undo one. A preview of a deleted stack starts a
    # new one, which undoes its destroy step.
    if holder in gates.GRACE or (run["action"] == "destroy" and holder == "plan"):
        return None
    prefix = []
    for name in run["selection"][:steps]:
        target = db.get("stack#" + run["identities"][name]) or {}
        previous = gates.confirmed(db, run, name, target, prefix)
        if not previous:
            break
        try:
            cfg = resolve(git, run, name)
        except (*READ_ERRORS, yaml.YAMLError):
            return None
        if not gates.unaltered(db, run, name, target, cfg, previous):
            break
        prefix.append(previous["run_id"])
    return len(prefix)


def change_gate(db, git, run):
    """Name a gate that would refuse this change if it were asked for again. Display only."""
    first, found = run["checkpoint"].get("step_index", 1) - 1, {}
    ready = completed(db, git, run, first) if first else first
    if ready != first:
        # An earlier step comes first. Only a new preview can tell which one.
        found = {"change_unchecked": True}
        first = first if ready is None else ready
    # A pipeline step needs its own gate and the gate of every later step.
    for name in run["selection"][first:]:
        request = {"action": gates.PREVIEW[run["action"]], "folder": name}
        closed = gates.closed_gate(git.settings, request)
        if not closed:
            try:
                cfg = git.config(run["commit_hash"], name, False)
            except (*READ_ERRORS, yaml.YAMLError):
                found = {"change_unchecked": True}
                continue
            closed = gates.closed_gate(git.settings, request, cfg)
        if closed:
            return {"change_blocked": closed}
    return found


def show(db, git, run, source):
    """Update the one comment of a confirmed change. Start a new one if it cannot be edited."""
    own = run.get("change_comment_id")
    if own:
        try:
            return git.edit(own, current(run, underway(run, source, source["plan"]), own))
        except COMMENT_ERRORS:
            logger.warning("Could not update the prompt for run %s", run["run_id"])
    # GitHub can save a new comment and lose the answer. Without its ID nothing can edit it later.
    text = underway(run, source, source["plan"], followed=False)
    posted = gates.posted_id(git.comment(run["notification_target"]["pr_number"], current(run, text)))
    if posted:
        # The prompt still asks for a confirmation that was used. Finish corrects it.
        run.update(change_comment_id=posted, **({"replaced_comment_id": own} if own else {}))
        db.put(run)


def select_changed(git, run):
    pr = run["notification_target"]["pr_number"]
    names, gone, pipelines = git.changed_folders(pr, run["actor"], run["commit_hash"])
    require(len(names) <= 20, "Too many changed folders")
    run.update(folders=names, unpreviewed=gone)
    if not names:
        run.update(skipped="no_match", pipelines=pipelines)


def note_owner(db, run, name, owner):
    """Tell the operator whether the target is in use or needs recovery."""
    holder = db.get("run#" + owner)
    active = bool(holder) and holder["status"] not in TERMINAL
    busy = {"folder": name, "run_id": owner, "active": active}
    if holder:
        busy.update(action=holder["action"])
        number = holder.get("notification_target", {}).get("pr_number")
        if number:
            busy.update(pr_number=number)
    run.update(busy=busy)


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
        run["head_checked"] = True  # Not saved here. A rejected folder takes it over.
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
    if action in gates.PREVIEW.values():
        row["change_allowed"] = cfg["destroy" if action == "plan_destroy" else "apply"]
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
    if action in gates.GRACE and run.get("change_comment_id"):
        # The job is already running. A lost update cannot change that, so it is not repeated here.
        try:
            text = underway(run, row, approved, started=now)
            own = run["change_comment_id"]
            git.edit(own, current(run, text, own))
        except NOTICE_ERRORS:
            logger.warning("Could not update progress for run %s", run["run_id"])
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
        # Checkpoint credit is cleared on each attempt. Keep the last proven apply apart from it.
        if action == "destroy":
            target.pop("last_apply", None)
        elif not row["approved"]["no_change"]:
            target.update(
                last_apply={
                    "pr_number": run["notification_target"]["pr_number"],
                    "repo_name": run["repo_name"],
                    "run_id": run["run_id"],
                    "applied_at": int(time.time()),
                }
            )
    db.put(target)
    row.update(status="succeeded", **evidence)
    db.put(row)
    return {"pending": False}


def advise(db, git, run, rows):
    """Save the unmerged apply advice before the run is terminal. It never fails a preview."""
    for row in rows:
        if row["status"] != "succeeded" or "plan" not in row:
            continue
        try:
            target = db.get("stack#" + row["identity"])
            advisory = target and gates.unmerged_apply(git, run, target)
            if advisory:
                db.put(dict(row, unmerged=advisory))
                row.update(unmerged=advisory)
        except REGISTRY_ERRORS:
            logger.warning("Could not check the last apply for run %s", run["run_id"])


def superseded(git, run):
    try:
        pull = git.request(f"pulls/{run['notification_target']['pr_number']}")
        return pull["head"]["sha"] != run["commit_hash"]
    except READ_ERRORS:
        return False  # Apply checks the head again. Only the advice is missing.


def unresolved(run, rows):
    return any(r["status"] == "infrastructure_error" and dispatch_possible(r) for r in rows) or (
        run["status"] == "infrastructure_error" and run.get("reason") not in (None, INTERRUPTED_EARLY)
    )


def render(git, run, rows, stale=False):
    """Describe the result with the change gates as they are now."""
    for row in rows:
        reason = gates.closed_gate(git.settings, row) if "plan" in row else None
        if reason:
            row["change_blocked"] = reason
    return summary(run, rows, stale=stale)


def shorten(run, rows):
    """Replace a result that is too large for one comment. It never authorizes a change."""
    preview = run["action"] in gates.PREVIEW.values()
    if preview:
        text = summary(run, rows, compact=True)
        if len(text) < COMMENT_LIMIT:
            return text
    parts = [
        "### Result too large for one comment",
        f"{NAMES[run['action']]} · run `{run['run_id']}`, status `{run['status']}`",
        "The run registry keeps the recorded result of each folder."
        + (" This preview cannot authorize a change." if preview else ""),
        "**Next:** "
        + (RECONCILE.strip() if unresolved(run, rows) else "Split the request into fewer folders."),
    ]
    return "\n\n".join(parts)


def unconfirmed(run, rows):
    """GitHub may show a result whose response was lost. Say what it is worth."""
    text = "The result comment could not be confirmed. Check the run registry."
    preview = run["action"] in gates.PREVIEW.values()
    if preview:
        text += " If one is visible, it cannot authorize a change, even if it suggests one."
    if unresolved(run, rows):
        text += RECONCILE
    elif preview and rows and all(row["status"] == "succeeded" for row in rows):
        text += f" For a new preview, comment `{gates.read_command(run)}`."
    return text


def deliver(git, run, text):
    """Put a change's result where it was confirmed, anything else in a new comment. Return its ID."""
    own = run.get("change_comment_id")
    if own:
        try:
            git.edit(own, current(run, text, own))
            return own
        except COMMENT_ERRORS:
            logger.warning("Could not update the change comment for run %s", run["run_id"])
    return gates.posted_id(git.comment(run["notification_target"]["pr_number"], current(run, text)))


def left_open(db, holder, folder):
    """Tell whether a holder can leave an older check in place. Otherwise it sends its own before it ends."""
    if not holder or holder["status"] == "infrastructure_error":
        return True
    row = db.get(holder["pk"], folder_key(folder)) if holder["status"] in TERMINAL else None
    return bool(row) and uncertain(row)


def reported_by_holder(db, run, name):
    """Tell whether a run that this skipped preview found in its way reports the folder itself.

    Every folder can have its own holder, and that one is asked first. Another one counts as well if it
    previews the folder, because it may not have reached it yet or may have let go of it already.
    """
    holders = run.get("target_holders", {})
    same = ("action", "commit_hash", "ingress_source", "notification_target")
    for folder in sorted(holders, key=lambda folder: folder != name):
        holder = db.get("run#" + holders[folder])
        if left_open(db, holder, folder):
            if folder == name:
                return False
        elif all(holder.get(key) == run[key] for key in same) and name in holder.get("selection", []):
            return True
    return False


def reached_after(run, earlier, name):
    """Tell whether this run took a folder after an earlier run took it or found it busy.

    The target's revision grows with every write, so it orders runs of the same second.
    """
    taken, seen = (item.get("target_revisions", {}).get(name) for item in (run, earlier))
    return taken is not None and seen is not None and taken > seen


def reported_elsewhere(db, run, name, target):
    """Tell whether another run of the same preview reports this folder. Its check stays."""
    later = []
    for run_id in {target.get("owner"), target.get("last_plan")} - {None, run["run_id"]}:
        other = db.get("run#" + run_id)
        if (
            other
            and all(other.get(key) == run[key] for key in ("action", "commit_hash", "ingress_source"))
            and reached_after(other, run, name)
        ):
            later.append(other)
    if later:
        # The newest check counts. A stopped run may report nothing.
        return any(other["status"] != "infrastructure_error" for other in later)
    return reported_by_holder(db, run, name)


def sendable(db, run, items):
    """Look at the folder's lock just before each check is sent.

    Only the run that holds a folder can report success. It lets go after its checks, so an older
    success never follows a newer result.
    """
    for name, status in items:
        identity_value = run.get("identities", {}).get(name)
        target = (db.get("stack#" + identity_value) if identity_value else None) or {}
        if status["state"] == "success":
            send = target.get("owner") == run["run_id"]
        else:
            send = not reported_elsewhere(db, run, name, target)
        if send:
            yield name, status
        else:
            logger.warning("Left out a commit status for run %s", run["run_id"])


def publish_checks(db, git, run, rows):
    """Report each previewed folder next to the merge button. It never changes the run's result."""
    if run["action"] not in gates.PREVIEW.values() or not registered(git, run):
        return
    try:
        names = run.get("jobs") or run.get("selection") or run.get("folders") or []
        targets = git.settings["targets"]
        names = [name for name in names if name in targets]
        items = checks(run, rows, names, targets, run.get("result_comment_id"))
        missing = git.statuses(run["commit_hash"], sendable(db, run, items))
        if missing:
            logger.warning("Could not post every commit status for run %s", run["run_id"])
            run.update(checks_missing=list(missing), checks_causes=sorted(set(missing.values())))
    except NOTICE_ERRORS:
        logger.warning("Could not report commit statuses for run %s", run["run_id"])


def notice_key(run):
    target = [
        run["trigger_id"],
        run["repo_name"],
        run["notification_target"]["pr_number"],
        run["action"],
    ]
    return "notice#" + digest(target)


def amend_notices(db, git, run, change):
    """Change the saved notices. A conflict means that another run wrote them first, so look again."""
    key = notice_key(run)
    while True:
        row = db.get(key) or {"pk": key, "sk": "meta"}
        changed = change(row)
        if changed == row:
            return
        try:
            return db.put(changed)
        except Conflict:
            if not git.spare():
                raise


def replaces(run, freed, skipped, name, row):
    """Tell whether this run's result for one folder stands in for a skipped preview of it."""
    seen = skipped.get("target_revisions", {}).get(name)
    # The folder has to become free after the skipped run looked. An earlier result answers nothing.
    if freed is None or seen is None or freed <= seen:
        return False
    # An unknown result keeps the lock, and the notice says how to recover it.
    if not row or uncertain(row):
        return False
    if run["commit_hash"] == skipped["commit_hash"] or run["created_at"] > skipped["created_at"]:
        return True
    # An older commit's late result says nothing about a newer commit that was skipped. Within one second
    # the order of the locks decides. Only a folder that passed the head check after its lock counts.
    return (
        run["created_at"] == skipped["created_at"]
        and ("execution_id" in row or row.get("head_checked") is True)
        and reached_after(run, skipped, name)
    )


def answered(run, rows, freed, skipped, known):
    """Put this run's comment ID next to each folder of a skipped preview that it has a result for."""
    free = dict(zip(run["jobs"], freed, strict=True))
    return [
        run["result_comment_id"] if replaces(run, free.get(name), skipped, name, rows.get(name)) else old
        for name, old in zip(skipped["selection"], known, strict=True)
    ]


def noticed(db, run_id):
    """Return a skipped run until its own retention ends. After that its notice is left alone."""
    run = db.get("run#" + run_id)
    return run if gates.retained(run) else None


def extended(row, run):
    """Keep the shared row at least as long as this run. Older notices still end with their own run."""
    return dict(row, expire_ttl=max(row.get("expire_ttl", 0), run["expire_ttl"]))


def retire(db, git, run, freed):
    """Save this result for the skipped notices it answers, and for one that is not saved yet.

    Every change starts from the latest saved row. So of two results, the later one sees both.
    """
    rows = {name: db.get(run["pk"], folder_key(name)) for name in run["jobs"]}
    freed = [freed.get(name) for name in run["jobs"]]
    earlier = cache(lambda run_id: noticed(db, run_id))

    def record(row):
        now = int(time.time())
        skipped = [
            dict(item, results=answered(run, rows, freed, earlier(item["run_id"]), item["results"]))
            for item in row.get("skipped", [])
            if earlier(item["run_id"])
        ]
        # A skipped preview saves its notice in the same invocation that found the folder busy.
        recent = [
            item
            for item in row.get("recent", [])
            if item["at"] >= now - CONTROLLER_SECONDS and item["run_id"] != run["run_id"]
        ]
        recent.append({"run_id": run["run_id"], "at": now, "freed": freed})
        return dict(extended(row, run), skipped=skipped, recent=recent[-NOTICES_KEPT:])

    amend_notices(db, git, run, record)


def remember(db, git, run):
    """Save a skipped notice until every folder has a result. Some can have arrived in the meantime."""
    dropped = []
    earlier = cache(lambda *key: db.get(*key))
    retained = cache(lambda run_id: noticed(db, run_id))

    def add(row):
        results = [None] * len(run["selection"])
        for item in row.get("recent", []):
            other = earlier("run#" + item["run_id"])
            if other:
                rows = {
                    name: earlier(other["pk"], folder_key(name))
                    for name in other["jobs"]
                    if name in run["selection"]
                }
                results = answered(other, rows, item["freed"], run, results)
        saved = [
            item
            for item in row.get("skipped", [])
            if item["run_id"] != run["run_id"] and retained(item["run_id"])
        ]
        dropped[:] = saved[: -NOTICES_KEPT + 1]
        notice = {"run_id": run["run_id"], "results": results}
        return dict(extended(row, run), skipped=[*saved[-NOTICES_KEPT + 1 :], notice])

    amend_notices(db, git, run, add)
    for item in dropped:
        # The record is full. Close the oldest notice instead of leaving it as if it were current.
        if git.spare():
            correct(db, git, run, item)


def correct(db, git, run, item):
    """Edit one skipped notice. Return whether nothing is left to do for it."""
    skipped = noticed(db, item["run_id"])
    if not skipped:
        return True
    try:
        git.edit(skipped["result_comment_id"], outdated(skipped, item["results"]))
        return True
    except COMMENT_ERRORS:
        logger.warning("Could not update a skipped notice for run %s", run["run_id"])
        return False


def close_notices(db, git, run):
    """Edit the notices that have a result for every folder, also those an earlier run left behind."""
    saved = db.get(notice_key(run)) or {}
    closed, failed = set(), set()
    for item in saved.get("skipped", []):
        if None in item["results"]:
            continue
        if not git.spare():
            break  # They stay saved with their results. The next preview continues.
        (closed if correct(db, git, run, item) else failed).add(item["run_id"])

    def drop(row):
        rest = [item for item in row.get("skipped", []) if item["run_id"] not in closed]
        # Comments that refuse an edit go last, so they cannot use up the time of the others.
        return dict(row, skipped=sorted(rest, key=lambda item: item["run_id"] in failed))

    if closed or failed:
        amend_notices(db, git, run, drop)


def notices(db, git, run, freed):
    """Remember a skipped notice, or save a result for the notices it replaces. Then edit those."""
    if run["action"] in gates.GRACE or not run.get("result_comment_id") or not registered(git, run):
        return
    try:
        if run.get("busy"):
            remember(db, git, run)
        elif run.get("jobs"):
            retire(db, git, run, freed)
        else:
            return
        close_notices(db, git, run)
    except NOTICE_ERRORS:
        logger.warning("Could not update skipped notices for run %s", run["run_id"])


def settle(git, run, rows, posted):
    """Turn this run's earlier comments into pointers. The run record stays the authority."""
    shown = run.get("result_comment_id")
    keys = ("progress_comment_id", "replaced_comment_id", "change_comment_id")
    # A change shows its result in its own comment, and an open prompt is a result of its own.
    earlier = [run[key] for key in keys if run.get(key) and run[key] != shown]
    prompted = run.get("intent_id") and run["status"] == "succeeded"
    if not earlier or not registered(git, run) or prompted:
        return
    change = run["action"] in gates.GRACE
    if not posted:
        result = unconfirmed(run, rows)
    elif run.get("notification_failed"):
        result = "The result was posted, but it is not a complete review and cannot authorize a change."
    elif change and shown:
        url = link(run["repo_name"], run["notification_target"]["pr_number"], shown)
        result = f"See the [result comment]({url}) for this run."
    else:
        result = "See the result comment for this run."
    if run.get("checks_missing"):
        causes = run.get("checks_causes", [])
        if "refused" in causes:
            result += (
                " GitHub did not confirm every commit status. It refused the service's token, which may "
                "lack write access to commit statuses."
            )
        elif "unconfirmed" in causes:
            result += " GitHub did not confirm every commit status. Preview again to send them again."
        if "no_time" in causes:
            result += (
                " The service ran out of time before it sent every commit status, so an earlier one can "
                "still show. Preview again. With several folders, use fewer at a time."
            )
    ending = f", status `{run['status']}`" if change else ""
    text = f"{NAMES[run['action']]} ended · run `{run['run_id']}`{ending}. {result}"
    for comment_id in earlier:
        try:
            git.edit(comment_id, kept(run, text, comment_id))
        except COMMENT_ERRORS:
            logger.warning("Could not update progress for run %s", run["run_id"])


def keep_approval(db, run, row):
    """Keep what the used confirmation approved with a change that was never sent. No job fields."""
    if run["action"] not in gates.GRACE or "approved" in row or dispatch_possible(row):
        return
    try:
        source = gates.approved_source(db, run, row["folder"])
        if source:
            fields = ("operation", "account", "region", "name")
            kept_row = dict(
                row,
                action=run["action"],
                arn=source["stack_id"],
                approved=source["plan"],
                **{key: source[key] for key in fields},
            )
            db.put(kept_row)
            row.update(kept_row)
    except NOTICE_ERRORS:  # The run still has to end and release its lock.
        logger.warning("Could not keep the approved list for run %s", run["run_id"])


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
        keep_approval(db, run, row)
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
    posted = False
    if (
        git
        and registered(git, run)
        and run["ingress_source"] == "github"
        and (not run.get("intent_id") or run["status"] != "succeeded")
    ):
        try:
            require(db.claim_reply(run["pk"], "summary"), "Summary already claimed")
            if review:
                advise(db, git, run, rows)
            text = render(git, run, rows, stale=review and bool(rows) and superseded(git, run))
            if len(text) >= COMMENT_LIMIT:
                if review:
                    run.update(status="failed", notification_failed=True)
                text = shorten(run, rows)
            placed = deliver(git, run, text)
            posted = True
            if placed:
                run["result_comment_id"] = placed
            if review and run["status"] == "succeeded":
                run["review_published"] = True
        except COMMENT_ERRORS:
            run["notification_failed"] = True
            if review:
                run["status"] = "failed"
    elif review and run["status"] == "succeeded":
        run.update(status="failed", notification_failed=True)
    if git and run["ingress_source"] == "github":
        # Until the run ends, its locks keep a newer preview from reporting first. If this stops, Abort
        # replaces the checks that were sent.
        publish_checks(db, git, run, rows)
    if not confirmed or run.get("notification_failed"):
        db.put(run)
    freed = unlock(db, run)
    if git and run["ingress_source"] == "github":
        settle(git, run, rows, posted)
        notices(db, git, run, freed)
    return {}


def interruption(db, git, run, rows):
    """Post the interrupted result once. Return whether GitHub confirmed it."""
    try:
        claimed = db.claim_reply(run["pk"], "summary")
        own = run.get("change_comment_id")
        if not claimed and not own:
            return False
        text = render(git, run, rows)
        if len(text) >= COMMENT_LIMIT:
            text = shorten(run, rows)
        if claimed:
            run["result_comment_id"] = deliver(git, run, text)
        else:
            # Repeating an edit cannot publish a second result.
            git.edit(own, current(run, text, own))
            run["result_comment_id"] = own
        return True
    except COMMENT_ERRORS:
        logger.warning("Could not publish interruption for run %s", run["run_id"])
        return False


def abort(db, run, notify, context):
    # Fence late submissions before any external call. EventBridge has registry access only.
    result = finish(db, None, run, interrupted=True)
    if notify and run["ingress_source"] == "github":
        try:
            git = GitHub(registration(), context)
            if registered(git, run):
                rows = [db.get(run["pk"], folder_key(name)) for name in run.get("jobs", [])]
                # Finish may have posted before it stopped. Correct that result, never post another.
                posted = interruption(db, git, run, rows)
                # The locks are free by now. A newer run's check is left alone.
                publish_checks(db, git, run, rows)
                settle(git, run, rows, posted)
                if run.get("checks_missing"):
                    db.put(run)
        except NOTICE_ERRORS:
            logger.warning("Could not publish interruption for run %s", run["run_id"])
    return result


def unlock(db, run):
    """Let go of this run's folders. Return the revision at which each one became free."""
    freed = {}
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
        freed[name] = target["revision"]
    return freed


def release(db, run):
    unlock(db, run)
    return {}


def task(event, context):
    db = Registry()
    run = db.get("run#" + event["run_id"])
    phase = event["phase"]
    if run["status"] in TERMINAL:
        return release(db, run)
    git = None
    try:
        if phase in ("abort", "finalize"):
            return abort(db, run, phase == "abort", context)
        if phase in ("poll", "submit"):
            require(run["status"] == "running" and event["folder"] in run["jobs"], "Invalid task")
        if phase == "poll":
            return poll(db, run, event["folder"])
        git = GitHub(registration(), context)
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
            if isinstance(exc, (Failure, Unreadable)):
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
        elif isinstance(exc, (Failure, Unreadable)):
            row["reason"] = str(exc)
        if run.get("head_checked"):
            row["head_checked"] = True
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
        return task(event, context)
    except WORKER_ERRORS + (Conflict, HTTPException, SubprocessError, yaml.YAMLError):
        # Avoid Lambda exception rendering of untrusted inputs and AWS messages.
        raise RuntimeError("openci-cf workflow task failed") from None
