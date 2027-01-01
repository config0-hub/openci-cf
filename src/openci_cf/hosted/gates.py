"""Resolve one checkpoint against a complete, fresh PR plan generation."""

import json
import secrets
import time

from ..cloudformation import Failure, require
from .github import COMMENT_LIMIT, digest
from .registry import folder_key
from .review import code, destructive, folded, impact, link, moment, named, outline, plain, unmerged

PREVIEW = {"apply": "plan", "destroy": "plan_destroy"}
GRACE = {"apply": 15, "destroy": 60}


def binding(run):
    return {
        "trigger_id": run["trigger_id"],
        "repo_name": run["repo_name"],
        "pr_number": run["notification_target"]["pr_number"],
        "commit_hash": run["commit_hash"],
        "action": run["action"],
    }


def read_command(run, intent=None):
    source = intent or run
    pipeline = source.get("checkpoint", {}).get("pipeline") or source.get("pipeline")
    folders = source.get("folders") or source.get("selection") or ["FOLDER"]
    scope = f"pipeline {pipeline}" if pipeline else ",".join(folders)
    verb = PREVIEW.get(run["action"], run["action"])
    if verb == "plan_destroy":
        verb = "plan --destroy"
    return f"cf {verb} {scope}"


def token_record(db, run):
    intent = db.get("intent#" + run["confirm"])
    expected = binding(run)
    head = expected.pop("commit_hash")
    require(
        intent and all(intent[k] == v for k, v in expected.items()),
        "Wrong token",
    )
    require(
        intent["commit_hash"] == head,
        "Token already used"
        if intent.get("used") is True
        else f"Head moved. Replan with `{read_command(run, intent)}`",
    )
    issuer = db.get("run#" + intent["intent_run_id"])
    require(
        issuer["status"] == "succeeded" and issuer["intent_id"] == intent["intent_id"],
        "Unpublished intent",
    )
    return intent


def selection(git, run, intent=None):
    command = intent or run
    pipeline = command.get("pipeline")
    if pipeline:
        names, generation = git.pipeline(run["commit_hash"], pipeline)
        step = command.get("step_index", command.get("pipeline_step", 1))
        require(1 <= step <= len(names), "Invalid checkpoint")
        checkpoint = {
            "pipeline": pipeline,
            "pipeline_sha256": generation,
            "step_index": step,
            "step_count": len(names),
        }
    else:
        names = command["folders"]
        checkpoint = {}
    if run["action"] in ("destroy", "plan_destroy"):
        names = names[::-1]
    if intent:
        require(all(intent[k] == v for k, v in checkpoint.items()), "Changed pipeline")
    return names, checkpoint


def retained(item):
    """DynamoDB can still return evidence past its retention deadline."""
    ttl = item.get("expire_ttl") if item else None
    return type(ttl) is int and ttl > time.time()


def missing_step(db, settings, run, source, configs, targets, position):
    """Say which step has to come first. Suggest its command only if the gates below would take it."""
    names, pipeline = run["selection"], run["checkpoint"]["pipeline"]
    text = f"No current checkpoint for `{names[position - 1]}`. Check prior results"
    # That step needs its own gate and the gate of every later step.
    for name in names[position - 1 :]:
        request = {"action": PREVIEW[run["action"]], "folder": name}
        closed = closed_gate(settings, request, configs[name])
        if closed:
            return f"{text}. Step {position} is blocked. {plain(closed)}"
    step = f"complete `cf {run['action']} pipeline {pipeline} step {position}` first"
    for name in names:
        row = db.get(source["pk"], folder_key(name))
        if targets[name].get("last_plan") != source["run_id"] or row["pin"] != configs[name]["pin"]:
            # An attempt uses up the preview, and a newer one or a changed setting replaces it.
            return f"{text}, then preview again with `{read_command(run)}`, review it and {step}"
    return f"{text}, then review and {step}"


def confirmed(db, run, name, target, prefix):
    """Return the run that last changed this step's stack if it was confirmed after the same steps."""
    previous_id = target.get("mutation_run_id")
    previous = db.get("run#" + previous_id) if previous_id else None
    credited = (
        retained(previous)
        and previous["status"] == "succeeded"
        and "confirm" in previous
        and previous["run_id"] == previous_id
        and binding(previous) == binding(run)
        and previous["checkpoint"] == {**run["checkpoint"], "step_index": len(prefix) + 1}
        and previous["jobs"] == [name]
        and previous["predecessors"] == prefix
    )
    return previous if credited else None


def unaltered(db, run, name, target, cfg, previous):
    """Tell whether the stack and its config are still what that confirmed run left."""
    row = db.get(previous["pk"], folder_key(name))
    return (
        retained(row)
        and row["status"] == "succeeded"
        and row["pin"] == cfg["pin"]
        and row["stack_id"] == target["arn"]
        and row["identity"] == cfg["identity"]
        and target.get("deleted") is (run["action"] == "destroy")
        and not target.get("install_unconfirmed")
        and "pending" not in target
    )


def predecessors(db, settings, run, source, configs, targets, index):
    """Rebuild credit from each target's latest mutation and its terminal confirmation."""
    prefix = []
    for position, name in enumerate(run["selection"][:index], 1):
        target = targets[name]
        previous = confirmed(db, run, name, target, prefix)
        if not previous:
            raise Failure(missing_step(db, settings, run, source, configs, targets, position))
        require(previous["updated_at"] < source["created_at"], "Replan after current checkpoints")
        if not unaltered(db, run, name, target, configs[name], previous):
            raise Failure(missing_step(db, settings, run, source, configs, targets, position))
        prefix.append(previous["run_id"])
    return prefix


def checked_plan(db, git, run, configs, targets):
    action = run["action"]
    settings = git.settings
    require(settings.get("enable_apply") is True, "Mutations disabled")
    names = run["selection"]
    checkpoint = run["checkpoint"]
    index = checkpoint.get("step_index", 1) - 1
    folder = names[index]
    source_id = targets[folder].get("last_plan")
    require(source_id, "Missing plan")
    source = db.get("run#" + source_id)
    require(
        source
        and source["action"] == PREVIEW[action]
        and source["status"] == "succeeded"
        and source.get("review_published") is True
        and source["notification_target"] == run["notification_target"]
        and source["trigger_id"] == run["trigger_id"]
        and source["repo_name"] == run["repo_name"]
        and source["ingress_source"] == "github"
        and source.get("pipeline") == checkpoint.get("pipeline"),
        "No current PR plan",
    )
    require(source["commit_hash"] == run["commit_hash"], "Head moved")
    require(source["created_at"] + 3600 > time.time(), "Plan expired")
    if checkpoint:
        require(
            source["selection"] == names
            and source["checkpoint"]["pipeline_sha256"] == checkpoint["pipeline_sha256"],
            "Partial plan",
        )
        run["predecessors"] = predecessors(db, settings, run, source, configs, targets, index)
    pins = {}
    for name in names:
        target = targets[name]
        cfg = configs[name]
        row = db.get(source["pk"], folder_key(name))
        require(
            target.get("last_plan") == source_id
            and row["status"] == "succeeded"
            and row["pin"] == cfg["pin"]
            and row["stack_id"] == target["arn"]
            and row["identity"] == cfg["identity"],
            "Plan superseded",
        )
        if name in names[index:]:
            require(cfg[action] is True, f"Folder `{name}` blocks `{action}.allow`")
            require(
                settings["targets"][name].get(action) is True, f"Target blocks {action} for `{name}`"
            )
        pins[name] = evidence_digest(row)
        if name == folder:
            selected = row
    checked = dict(
        source_run_id=source_id,
        folders=[folder],
        pins=pins,
        predecessors=run.get("predecessors", []),
        **checkpoint,
    )
    return checked, selected


def evidence_digest(row):
    return digest([row["pin"], row["operation"], row["plan"]])


def approved_source(db, run, folder):
    """Return the preview row that this run's used confirmation approved, or None if it does not match."""
    source_id = run.get("source_run_id")
    intent = db.get("intent#" + run["confirm"]) if source_id and "confirm" in run else None
    if not intent or intent.get("consumer") != run["run_id"] or intent["source_run_id"] != source_id:
        return None
    row = db.get("run#" + source_id, folder_key(folder))
    exact = row and "plan" in row and evidence_digest(row) == intent["pins"].get(folder)
    return row if exact else None


def closed_gate(settings, row, cfg=None):
    """Name a gate that would refuse this preview's change. Display only, checked_plan decides."""
    action = "destroy" if row["action"] == "plan_destroy" else "apply"
    folder = row["folder"]
    if settings.get("enable_apply") is not True:
        return "Mutations disabled"
    if (cfg[action] if cfg else row.get("change_allowed")) is False:
        return f"Folder `{folder}` blocks `{action}.allow`"
    if settings["targets"].get(folder, {}).get(action) is not True:
        return f"Target blocks {action} for `{folder}`"
    return None


def unmerged_apply(git, run, target):
    """Find the unmerged PR that last applied this stack. Advice only, so a failed read is unknown."""
    last = target.get("last_apply")
    if (
        not last
        or last["repo_name"] != run["repo_name"]
        or last["pr_number"] == run["notification_target"]["pr_number"]
    ):
        return None
    state = git.pull_state(last["pr_number"])
    if state == "merged":
        return None
    return {
        "pr_number": last["pr_number"],
        "applied_at": last["applied_at"],
        "state": state,
        "checked_at": int(time.time()),
    }


def issue(db, git, run, checked, target, source):
    plan = source["plan"]
    # Another PR can apply between the preview and this prompt. Look again before the token's clock starts.
    advisory = unmerged_apply(git, run, target)
    token = secrets.token_hex(4)
    intent = dict(
        pk="intent#" + token,
        sk="meta",
        token=token,
        intent_run_id=run["run_id"],
        intent_id="intent-" + secrets.token_hex(8),
        expires_at=int(time.time()) + 600,
        used=False,
        **binding(run),
        **checked,
    )
    db.put(intent)
    target.update(intent_id=intent["intent_id"])
    db.put(target)
    run.update(intent_id=intent["intent_id"], source_run_id=checked["source_run_id"])
    if advisory:
        run.update(unmerged=advisory)
    db.put(run)
    preview = db.get("run#" + checked["source_run_id"])
    run["change_comment_id"] = posted_id(
        git.comment(intent["pr_number"], prompt(run, intent, plan, source, advisory, preview))
    )


def posted_id(posted):
    """Return the comment ID from GitHub's answer, or None if the answer does not hold one."""
    number = posted.get("id") if isinstance(posted, dict) else None
    return number if type(number) is int else None


def record(intent):
    """The machine-readable confirmation. Its fields are a contract, see docs/HOSTED.md."""
    block = {
        "intent_id": intent["intent_id"],
        "confirm_token": intent["token"],
        "expires_at": intent["expires_at"],
        "pipeline": intent.get("pipeline"),
        "step": intent.get("step_index"),
    }
    return f"```json\n{json.dumps(block)}\n```"


def prompt(run, intent, plan, source, advisory, preview):
    """Ask for one confirmation. Everything but the list of names is always shown."""
    action, folder = intent["action"], intent["folders"][0]
    place = (
        f" · Pipeline {code(intent['pipeline'])} step {intent['step_index']} of {intent['step_count']}"
        if intent.get("pipeline")
        else ""
    )
    opening = [
        f"### {'⚠️ ' if destructive(plan) else ''}Confirm {action} of `{folder}`: {outline(plan)}",
        f"Account `{source['account']}` · Region `{source['region']}` · Stack {code(source['name'])}{place}",
        impact(plan),
    ]
    shown = preview.get("result_comment_id")
    facts = [
        f"- Full commit `{intent['commit_hash']}`",
        f"- Stack {code(source['stack_id'])}",
        f"- Change set {code(source['change_set_id'])}" if "change_set_id" in source else "",
        f"- Preview run `{intent['source_run_id']}`",
        f"- Request run `{run['run_id']}`",
    ]
    closing = [
        unmerged(run["repo_name"], [(folder, plan, advisory)] if advisory else [], action),
        (
            f"**To {action}, post this comment** before {moment(intent['expires_at'])}. "
            f"The change starts at least {GRACE[action]} seconds later."
        ),
        f"```text\ncf {action} confirm {intent['token']}\n```",
        f"Requested by {code(run['actor'])} · Commit `{intent['commit_hash'][:7]}`"
        + (
            f" · [Full preview]({link(run['repo_name'], intent['pr_number'], shown)})"
            if type(shown) is int
            else ""
        ),
        folded("Confirmation details", "\n".join(filter(None, facts)) + "\n\n" + record(intent)),
    ]
    required = sum(len(part) + 2 for part in [*opening, *closing])
    parts = [*opening, named(plan, COMMENT_LIMIT - required - 100), *closing]
    return "\n\n".join(part for part in parts if part)


def authorize(db, run, intent, checked, target, consume):
    require(
        all(intent[k] == v for k, v in checked.items())
        and target.get("intent_id") == intent["intent_id"],
        "Intent superseded",
    )
    if consume:
        require(intent["used"] is False, "Token already used")
        require(intent["expires_at"] > time.time(), "Token expired")
        intent.update(
            used=True, consumer=run["run_id"], ready_at=int(time.time()) + GRACE[run["action"]] + 1
        )
        db.put(intent, consume=True)
    else:
        require(
            intent["used"] is True
            and intent["consumer"] == run["run_id"]
            and time.time() >= intent["ready_at"],
            "Confirmation not ready",
        )
