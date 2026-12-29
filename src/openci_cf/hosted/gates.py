"""Resolve one checkpoint against a complete, fresh PR plan generation."""

import json
import secrets
import time

from ..cloudformation import require
from .github import digest
from .registry import folder_key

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


def predecessors(db, run, source, configs, targets, index):
    """Rebuild credit from each target's latest mutation and its terminal confirmation."""
    prefix = []
    for position, name in enumerate(run["selection"][:index], 1):
        target = targets[name]
        previous_id = target.get("mutation_run_id")
        previous = db.get("run#" + previous_id) if previous_id else None
        expected = {**run["checkpoint"], "step_index": position}
        missing = (
            f"No current checkpoint for `{name}`. Check prior results, then review and complete "
            f"`cf {run['action']} pipeline {expected['pipeline']} step {position}` first"
        )
        require(
            retained(previous)
            and previous["status"] == "succeeded"
            and "confirm" in previous
            and previous["run_id"] == previous_id
            and binding(previous) == binding(run)
            and previous["checkpoint"] == expected
            and previous["jobs"] == [name]
            and previous["predecessors"] == prefix,
            missing,
        )
        require(previous["updated_at"] < source["created_at"], "Replan after current checkpoints")
        row = db.get(previous["pk"], folder_key(name))
        require(
            retained(row)
            and row["status"] == "succeeded"
            and row["pin"] == configs[name]["pin"]
            and row["stack_id"] == target["arn"]
            and row["identity"] == configs[name]["identity"]
            and target.get("deleted") is (run["action"] == "destroy")
            and not target.get("install_unconfirmed")
            and "pending" not in target,
            missing,
        )
        prefix.append(previous_id)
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
        run["predecessors"] = predecessors(db, run, source, configs, targets, index)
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
        pins[name] = digest([row["pin"], row["operation"], row["plan"]])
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


def impact(plan):
    def count(number, noun):
        return f"{number} {noun}" + ("" if number == 1 else "s")

    if "resources" in plan:
        return (
            f"**DESTROY this stack.** The inventory lists {count(len(plan['resources']), 'resource')}. "
            "Deletion can cause permanent data loss. Check each resource's deletion policy."
        )
    changes = plan["changes"]
    removals = sum(item["Action"] == "Remove" for item in changes)
    replacements = sum(
        item.get("Replacement") == "True"
        or ("Replacement" not in item and item.get("PolicyAction", "").startswith("ReplaceAnd"))
        for item in changes
    )
    conditional = sum(item.get("Replacement") == "Conditional" for item in changes)
    return (
        f"**This change set lists {count(removals, 'removal')}, {count(replacements, 'replacement')} "
        f"and {count(conditional, 'conditional replacement')}.**"
    )


def issue(db, git, run, checked, target, source):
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
    db.put(run)
    block = {
        "intent_id": intent["intent_id"],
        "confirm_token": token,
        "expires_at": intent["expires_at"],
        "pipeline": intent.get("pipeline"),
        "step": intent.get("step_index"),
    }
    git.comment(
        intent["pr_number"],
        f"openci-cf {intent['action']} `{checked['folders'][0]}` from plan `{checked['source_run_id']}`"
        f" at `{intent['commit_hash']}`.\n\n"
        f"Account `{source['account']}` · Region `{source['region']}` · Stack `{source['stack_id']}`\n\n"
        f"{impact(source['plan'])}\n\nConfirm within ten minutes with "
        f"`cf {intent['action']} confirm {token}`\n\n```json\n{json.dumps(block)}\n```",
    )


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
