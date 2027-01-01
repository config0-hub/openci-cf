"""Turn one finished run into a PR comment. Only verified evidence and fixed reasons appear."""

from .gates import GRACE, PREVIEW, read_command
from .github import COMMENT_LIMIT
from .review import (
    ABSENT,
    OPEN_LINES,
    code,
    count,
    destructive,
    entries,
    fence,
    folded,
    nested,
    outline,
    phrase,
    tally,
    unmerged,
    unread,
)

RECONCILE = " Have an operator check the original run, engine, stack and lock owner. Do not resubmit."
INTERRUPTED_EARLY = "Workflow interrupted before dispatch"
NAMES = {
    "plan": "Preview",
    "plan_destroy": "Destroy preview",
    "drift": "Drift check",
    "report": "Stack report",
    "apply": "Apply",
    "destroy": "Destroy",
}
HEALTHY = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "IMPORT_COMPLETE")
KNOWN_ACTIONS = ("Add", "Modify", "Remove", "Import")
NAMES_SHOWN = 20
COMPACT_MARGIN = 500  # The notice about omitted entries and the separators around it
SEPARATOR = "\n\n"


def dispatch_possible(row):
    # Older jobs have only an execution ID. Resolution can fail before either field exists.
    return row.get("dispatch_possible", bool(row.get("execution_id")))


def uncertain(row):
    return row["status"] == "infrastructure_error" and dispatch_possible(row)


def unclear(plans):
    """Count changes whose action CloudFormation leaves open, such as Dynamic."""
    return sum(c["Action"] not in KNOWN_ACTIONS for plan in plans for c in plan.get("changes", []))


def caution(plan):
    """Tell whether a review needs more than a green mark."""
    return destructive(plan) or unclear([plan]) or not (plan["changes"] or plan.get("no_change") is True)


def listed(plans):
    """Describe change sets together. Only an explicit answer from AWS means no changes."""
    totals = tally(plans)
    if not any(totals.values()):
        unchanged = all(plan.get("no_change") is True for plan in plans)
        return "no changes" if unchanged else "no resource changes listed"
    vague = unclear(plans)
    return phrase(totals) + (f" (effect unknown for {vague})" if vague else "")


def describe(plan):
    """Describe one folder's review without turning missing evidence into zero."""
    if "resources" in plan:
        return outline(plan)
    return listed([plan]) + (". Changes inside nested stacks are not shown" if nested(plan) else "")


def totals_for(rows):
    """Total the verified reviews and say how many folders they cover."""
    plans = [row["plan"] for row in rows if row["status"] == "succeeded" and "plan" in row]
    parts = []
    read = [plan for plan in plans if not unread(plan)]
    if len(rows) == 1 and plans:
        return listed(plans) if "changes" in plans[0] else describe(plans[0])
    if read:
        if "resources" in read[0]:
            text = count(sum(len(plan["resources"]) for plan in read), "resource") + " listed"
        else:
            text = listed(read)
        parts.append(text + (f" in {len(read)} of {len(rows)} folders" if len(read) < len(rows) else ""))
    if len(plans) > len(read):
        parts.append(f"inventory not read for {len(plans) - len(read)}")
    unknown = sum(map(uncertain, rows))
    failed = sum(row["status"] != "succeeded" for row in rows) - unknown
    parts.extend(f"{n} {word}" for n, word in ((unknown, "unknown"), (failed, "failed")) if n)
    return ", ".join(parts)


def recovery(run, row):
    reason = row.get("reason", "")
    folder = row["folder"]
    if row["status"] == "infrastructure_error" and not dispatch_possible(row):
        return " Job not dispatched."
    if reason == "Pending CREATE inputs changed":
        return (
            " The stack is in REVIEW_IN_PROGRESS. Restore the original template, parameters and "
            f"capabilities and run `{read_command(run)}` only to reopen that review. Applying would "
            f"deploy the original inputs. To keep the edit, ask an operator to check `cf report {folder}`, "
            "the ARN and change set before separately approved cleanup (docs/HOSTED.md)."
        )
    if run["action"] == "plan" and (
        reason.startswith("REVIEW_IN_PROGRESS")
        or (row.get("install_unconfirmed") and not row.get("approved"))
    ):
        return (
            f" A failed CREATE with no saved review cannot be reopened. Check `cf report {folder}` "
            "for REVIEW_IN_PROGRESS. Ask an operator to reconcile the ARN and change set before "
            "separately approved cleanup (docs/HOSTED.md)."
        )
    if row["status"] == "failed" and row.get("execution_id"):
        return " Check the engine result and stack before proceeding."
    return ""


def outcome(run, row):
    """Return the display rank, a symbol and what this folder proved."""
    if uncertain(row):
        return 0, "❔", f"result unknown. {row.get('reason', 'No verified result')}."
    if row["status"] != "succeeded":
        return 0, "❌", f"{row.get('reason', 'failed')}."
    plan = row.get("plan")
    status = row.get("stack_status")
    if plan:
        if caution(plan):
            return 1, "⚠️", describe(plan)
        return 2 if plan["changes"] else 3, "✅", describe(plan)
    if run["action"] == "drift":
        if row.get("drift_detected"):
            return 1, "⚠️", f"drift found ({code(status)})"
        if row.get("drift_detected") is False:
            return 3, "✅", f"no drift ({code(status)})"
        return 0, "❔", f"drift unknown ({code(status)})"
    healthy = status in HEALTHY
    return 2 if healthy else 1, "✅" if healthy else "⚠️", f"stack status {code(status)}"


def scope(run):
    """Name the folder, pipeline step or number of folders, as far as the run resolved it."""
    checkpoint = run.get("checkpoint", {})
    pipeline = checkpoint.get("pipeline") or run.get("pipeline")
    names = run.get("selection") or run.get("folders") or []
    if run["action"] in GRACE:
        step = checkpoint.get("step_index", run.get("pipeline_step"))
        folder = names[checkpoint["step_index"] - 1 if checkpoint else 0] if names else ""
        place = f"pipeline {code(pipeline)} step {step}" if pipeline else ""
        return ", ".join(part for part in (folder and code(folder), place) if part)
    if pipeline:
        return f"pipeline {code(pipeline)}"
    return code(names[0]) if len(names) == 1 else count(len(names), "folder") if names else ""


def headline(run, rows, compact):
    action, where = run["action"], scope(run)
    target = f" for {where}" if where else ""
    within = f" in {where}" if run.get("pipeline") else ""
    plans = [row["plan"] for row in rows if "plan" in row]
    if compact:
        result = totals_for(rows) if action in PREVIEW.values() else ""
        what = "Review" if action in PREVIEW.values() else f"{NAMES[action]} result"
        symbol = "❔" if any(map(uncertain, rows)) else "❌"
        return f"{symbol} {what} too large{target}" + (f": {result}" if result else "")
    if run.get("busy"):
        ending = "skipped" if action not in GRACE else "not started"
        return f"⏸️ {NAMES[action]} {ending}{target}. Target busy"
    if run["status"] != "succeeded":
        unknown = sum(map(uncertain, rows))
        if unknown and unknown < len(rows):
            return f"❔ {NAMES[action]} result unknown for {unknown} of {len(rows)} folders{within}"
        if unknown:
            return f"❔ {NAMES[action]} result unknown{target}"
        if action in GRACE:
            if rows and rows[0]["status"] == "succeeded":
                return f"⚠️ {NAMES[action]} run failed after the stack change{target}"
            started = any(dispatch_possible(row) for row in rows)
            return f"❌ {NAMES[action]} {'failed' if started else 'not started'}{target}"
        failed = sum(row["status"] != "succeeded" for row in rows)
        if rows and not failed:
            return f"❌ {NAMES[action]} did not finish{target}"
        if failed < len(rows):
            return f"❌ {NAMES[action]} failed for {failed} of {count(len(rows), 'folder')}{within}"
        return f"❌ {NAMES[action]} failed{target}"
    if run.get("skipped"):
        return "Preview skipped: no registered folder to preview"
    if action in PREVIEW.values():
        symbol = "⚠️" if any(map(caution, plans)) else "✅"
        return f"{symbol} {NAMES[action]}{target}: {totals_for(rows)}"
    if action == "drift":
        drifted = sum(bool(row.get("drift_detected")) for row in rows)
        if not drifted:
            if any(row.get("drift_detected") is not False for row in rows):
                return f"❔ Drift unknown{target}"
            return f"✅ No drift{target}"
        if len(rows) > 1:
            return f"⚠️ Drift found in {drifted} of {len(rows)} folders{within}"
        return f"⚠️ Drift found{target}"
    if action == "report":
        poor = [row["stack_status"] for row in rows if row["stack_status"] not in HEALTHY]
        if not poor:
            return f"✅ Stack report{target}"
        state = f"stack status {code(poor[0])}"
        if len(rows) > 1:
            state = f"{len(poor)} of {len(rows)} not in a completed create, update or import state"
        return f"⚠️ Stack report{target}: {state}"
    return f"✅ {NAMES[action]} complete{target}"


def origin(run):
    """Name who acted without a mention. None of them has to be the PR author."""
    commit = f"Commit `{run['commit_hash'][:7]}`"
    actor = run.get("actor")
    if run.get("trigger_event"):
        event = {"opened": "opening this pull request", "synchronize": "a push"}[run["trigger_event"]]
        return f"Automatic preview of changed folders · {commit} · started by {event} from {code(actor)}"
    if "confirm" in run:
        people = f"Confirmed by {code(actor)}"
        if run.get("requester"):
            people = f"Requested by {code(run['requester'])} · " + people
    else:
        people = f"Requested by {code(actor)}"
    return f"{commit} · {people}"


def verified(run, row):
    """State what a confirmed change proved, and what CloudFormation did not report."""
    text = f"CloudFormation reported {code(row['stack_status'])} for {code(row['folder'])}."
    plan = row.get("approved") or {}
    if run["action"] == "destroy":
        if row["stack_status"] == "NOT_FOUND":
            text += " The stack was already absent."
        if unread(plan):
            return text + f" The approved preview did not read an inventory at {code(unread(plan))}."
        return text + (
            f" The approved inventory listed {count(len(plan.get('resources', [])), 'resource')}. "
            "The result does not list resources that AWS retained."
        )
    if plan.get("no_change") is True:
        return text + " The approved change set had no changes."
    if plan and not plan["changes"]:
        return text + " The approved change set listed no resource changes."
    if plan:
        text += f" The approved change set listed {describe(plan)}."
        if tally([plan])["conditional replacement"]:
            text += " The result does not say which conditional replacements happened."
    return text


def identifiers(run, row):
    folder = code(row["folder"])
    if "stack_id" in row:
        yield f"- {folder} stack {code(row['stack_id'])}"
    elif run["action"] in GRACE and row.get("arn"):
        yield f"- {folder} recorded stack {code(row['arn'])}"
    if "change_set_id" in row:
        yield f"- {folder} change set {code(row['change_set_id'])}"
    before = row.get("plan", {}).get("before", {})
    if before:
        protected = before.get("EnableTerminationProtection")
        yield (
            f"- {folder} status before the preview {code(before['StackStatus'])}"
            + (f", termination protection {code(protected)}" if protected else "")
        )


def details(run, rows, room=None):
    """Identify the run and its stacks. With a limit, leave out whole folders and say so."""
    lines = [f"- Run `{run['run_id']}`, status `{run['status']}`", f"- Commit `{run['commit_hash']}`"]
    if run["action"] in GRACE and run.get("source_run_id"):
        lines.append(f"- Approved preview run `{run['source_run_id']}`")
    omitted = 0
    for row in rows:
        block = "\n".join(identifiers(run, row))
        if room is not None and len(block) >= room:
            omitted += 1
        elif block:
            lines.append(block)
            if room is not None:
                room -= len(block) + 1
    if omitted:
        lines.append(f"- Stack identifiers of {count(omitted, 'folder')} not shown")
    return folded("Run details", "\n".join(lines))


def evidence(rows):
    """Show every previewed change. Long lists stay one click away."""
    reviews = [
        (row, entries(row["plan"]))
        for row in rows
        if row["status"] == "succeeded" and row.get("plan") and entries(row["plan"])
    ]
    expanded = sum(len(lines) for _, lines in reviews) <= OPEN_LINES
    for row, lines in reviews:
        title = "Inventory" if "resources" in row["plan"] else "Changes"
        block = fence(row["plan"], lines)
        if expanded:
            yield block if len(rows) == 1 else f"{title} in {code(row['folder'])}\n\n{block}"
        else:
            yield folded(f"{title} in <code>{row['folder']}</code> ({len(lines)})", block)


def partial(rows, room):
    """Keep whole destructive entries that fit, shared between folders, and count the rest."""
    plans = [
        (row["folder"], row["plan"]) for row in rows if row["status"] == "succeeded" and "plan" in row
    ]
    risky = []
    left_out = {"removals and replacements": 0, "inventory entries": 0, "other changes": 0}
    for folder, plan in plans:
        inventory = "resources" in plan
        # Entries are sorted, so the destructive ones are at the front of a change set.
        size = len(plan["resources"]) if inventory else sum(list(tally([plan]).values())[:3])
        if not inventory:
            left_out["other changes"] += len(plan["changes"]) - size
        if size:
            risky.append(
                (folder, plan, size, "inventory entries" if inventory else "removals and replacements")
            )
    blocks = []
    for position, (folder, plan, size, label) in enumerate(risky):
        share = room // (len(risky) - position)
        title = f"{code(folder)}: {size} of {size} {label} shown"
        used = len(SEPARATOR * 2 + title + fence(plan, []))
        shown = []
        for line in entries(plan)[:size]:
            if used + len(line) + 1 > share:
                break
            used += len(line) + 1
            shown.append(line)
        left_out[label] += size - len(shown)
        if shown:
            blocks.append(
                f"{code(folder)}: {len(shown)} of {size} {label} shown{SEPARATOR}{fence(plan, shown)}"
            )
            room -= used
    missing = ", ".join(f"{number} {label}" for label, number in left_out.items() if number)
    if missing:
        blocks.append(f"**Not shown here:** {missing}.")
    return blocks


def capped(names):
    """Name a bounded number of items from a pull request."""
    more = len(names) - NAMES_SHOWN
    return ", ".join(map(code, names[:NAMES_SHOWN])) + (
        f" and {more} more not shown" if more > 0 else ""
    )


def request(verb, folder):
    """Offer only a command that the webhook reads as this folder."""
    if folder in ("pipeline", "confirm"):
        return f"a pipeline that lists only {code(folder)}"
    return f"`cf {verb} {folder}`"


def after_failure(run, rows, compact):
    action = run["action"]
    errors = [row for row in rows if row["status"] == "infrastructure_error"]
    reasons = {item.get("reason") for item in [run, *rows]}
    busy = run.get("busy")
    if busy and busy["active"]:
        retry = "post a fresh confirmation" if "confirm" in run else f"comment `{read_command(run)}`"
        return (
            f"{code(busy['folder'])} is in use by run `{busy['run_id']}`, which holds its lock. Nothing "
            f"was queued. Wait for that run's result, then {retry}."
        )
    if busy:
        return (
            f"Nothing was queued. {code(busy['folder'])} is still locked by run `{busy['run_id']}`."
            + RECONCILE
        )
    if compact:
        note = "This result cannot authorize a change. The operator console keeps the recorded evidence."
        if any(map(uncertain, rows)):
            return "Dispatch may be unresolved." + RECONCILE + " " + note
        interrupted = run["status"] == "infrastructure_error" and INTERRUPTED_EARLY not in reasons
        if interrupted and (run.get("reason") or not errors):
            return RECONCILE.strip() + " " + note
        cause = "Correct the cause of each failed folder. " if errors else ""
        return note + f" {cause}Split the request into fewer folders or split the stack."
    if errors:
        if any(dispatch_possible(row) for row in errors):
            return "Dispatch may be unresolved." + RECONCILE
        return "Correct the cause before a new request."
    if (
        run.get("trigger_event")
        and run.get("failure_stage") == "prepare"
        and "selection" not in run
        and (run["status"] == "infrastructure_error" or "GitHub request failed" in reasons)
    ):
        return (
            "OpenCI could not verify the changed files on GitHub. Nothing was previewed. "
            "Comment `cf plan FOLDER,FOLDER` with up to 20 folders at a time."
        )
    if run["status"] == "infrastructure_error" and (
        run.get("failure_stage") == "prepare" or INTERRUPTED_EARLY in reasons
    ):
        return "Job not dispatched. Correct the cause before a new request."
    if run["status"] == "infrastructure_error" or reasons & {"Target busy", "Token already used"}:
        return RECONCILE.strip()
    if "Head moved" in reasons and "confirm" in run and not run.get("selection"):
        # Verification failed before token lookup. Do not infer a target or prior outcome.
        return "Check the original run. Do not resubmit while its outcome is uncertain."
    if "Head moved" in reasons and action not in GRACE:
        if run.get("trigger_event"):
            return (
                "This result does not cover the newer commit. Its push starts its own preview. "
                f"If none appears, comment `{read_command(run)}`."
            )
        return f"Retry on the current head with `{read_command(run)}`."
    if reasons & {
        "Too many changed folders",
        "Incomplete list of changed files",
        "Pull request changed while its files were read",
        "Changed files took too long to read",
    }:
        return "Nothing was previewed. Comment `cf plan FOLDER,FOLDER` with up to 20 folders at a time."
    if action in GRACE and reasons & {
        "Head moved",
        "Missing plan",
        "No current PR plan",
        "Partial plan",
        "Plan expired",
        "Plan superseded",
        "Replan after current checkpoints",
    }:
        return f"Create a fresh PR plan with `{read_command(run)}`."
    if reasons & {"Token expired", "Wrong token", "Intent superseded"}:
        return "Check the current PR plan and request a new confirmation."
    if action in PREVIEW.values() and len(rows) > 1:
        return (
            "No folder of this preview can be changed yet. After the cause is corrected, comment "
            f"`{read_command(run)}`. Every folder must succeed."
        )
    return ""


def after_success(run, rows, stale):
    action, pipeline = run["action"], run.get("pipeline")
    if run.get("skipped"):
        names = run.get("pipelines", [])
        hint = (
            " or ".join(f"`cf plan pipeline {name}`" for name in names[:NAMES_SHOWN])
            or "`cf plan FOLDER`"
        )
        more = len(names) - NAMES_SHOWN
        rest = f" {count(more, 'more pipeline')} not shown." if more > 0 else ""
        return f"Nothing ran. To preview a registered target anyway, comment {hint}.{rest}"
    if action == "drift":
        if run.get("drift_detected"):
            return (
                "Investigate the drift in CloudFormation. Then update the template or review a "
                "fresh preview before any change. This check changed nothing."
            )
        return ""
    if stale:
        return (
            "The pull request has a newer commit. This result does not cover it. Comment "
            f"`{read_command(run)}` if no newer preview appears."
        )
    verb = "apply" if action == "plan" else "destroy"
    if action in PREVIEW.values():
        blocked = [n for n, row in enumerate(rows, 1) if row.get("change_blocked")]
        reasons = "; ".join(dict.fromkeys(rows[n - 1]["change_blocked"] for n in blocked))
        refusal = (
            f"This preview is for review only. {verb.capitalize()} is blocked. {reasons}. An operator "
            "or a config change has to allow it. Then preview again."
        )
        if pipeline:
            # A step needs its own gate and the gate of every later step.
            first = blocked[-1] + 1 if blocked else 1
            if first > len(rows):
                return refusal
            start = f"Start with `cf {verb} pipeline {pipeline} step 1`, or continue"
            if blocked:
                start = (
                    f"Every step up to {first - 1} is blocked. {reasons}. Step {first} can only continue"
                )
            return (
                f"After review and approval, request only the next step. {start} after the last "
                "completed checkpoint. Replan the full pipeline between steps."
            )
        changed = [row for row in rows if row["plan"].get("no_change") is not True]
        ready = [row["folder"] for row in changed if not row.get("change_blocked")]
        if not ready:
            return refusal if changed else ""
        return (
            "After review and approval, request one folder with "
            + " or ".join(request(verb, name) for name in ready)
            + ". A separate confirmation follows."
            + (
                f" {verb.capitalize()} is blocked for the other folders. {reasons}."
                if len(ready) < len(changed)
                else ""
            )
        )
    if pipeline and action in GRACE:
        step = run["step_index"]
        text = f"Checkpoint {step}/{run['step_count']} complete."
        if step < run["step_count"]:
            text += (
                f" Replan with `{read_command(run)}`, then review before "
                f"`cf {action} pipeline {pipeline} step {step + 1}`."
            )
        return text
    return ""


def results(run, rows, compact):
    """List each folder's result, most urgent first."""
    preview = run["action"] in PREVIEW.values()
    lines, shared = [], {}
    for position, row in enumerate(rows, 1):
        rank, symbol, text = outcome(run, row)
        if row["status"] != "succeeded":
            if compact:
                # The same recovery can name every folder. Print it once for all of them.
                advice = recovery(run, dict(row, folder="FOLDER"))
                shared.setdefault(advice, {})[row.get("reason", "Other failures")] = None
            else:
                text += recovery(run, row)
        # The list is sorted by urgency. The step number keeps the execution order.
        step = f"Step {position} · " if run.get("pipeline") and preview else ""
        lines.append((rank, f"- {symbol} {step}**{code(row['folder'])}** {text}"))
    yield "\n".join(text for _, text in sorted(lines, key=lambda item: item[0]))
    for advice, reasons in shared.items():
        if advice:
            yield f"{', '.join(reasons)}:{advice}"


def summary(run, rows, *, compact=False, stale=False):
    """Format a result. Compact output always fits one comment and never offers a change.

    A row's change_blocked names the gate that would refuse its apply or destroy.
    """
    action, pipeline = run["action"], run.get("pipeline")
    # A heading alone describes the only folder of a clean request.
    listed_all = bool(len(rows) > 1 or pipeline or run["status"] != "succeeded" or compact)
    parts = [f"### {headline(run, rows, compact)}", origin(run)]
    if run["status"] != "succeeded" and run.get("reason") and not run.get("busy"):
        parts.append(run["reason"] + ".")
    if action in GRACE and rows and rows[0]["status"] == "succeeded":
        parts.append(verified(run, rows[0]))
    elif listed_all:
        parts.extend(results(run, rows, compact))
    elif action in ("drift", "report"):
        parts.append(f"CloudFormation reported {code(rows[0]['stack_status'])}.")
    if run.get("unpreviewed"):
        parts.append(
            "Not previewed because this pull request removes the config: "
            + capped(run["unpreviewed"])
            + ". The stacks stay as they are. Removing a config never deletes a stack."
        )
    advised = [
        (row["folder"], row["plan"], row["unmerged"])
        for row in rows
        if "plan" in row and row.get("unmerged")
    ]
    parts.append(unmerged(run["repo_name"], advised, action, several=len(rows) > 1))
    review = len(parts)
    plans = [row["plan"] for row in rows if "plan" in row]
    if action == "plan" and not listed_all and any(map(nested, plans)):
        parts.append("Changes inside nested stacks are not shown or counted.")
    if action == "plan" and any(
        not plan["changes"] and plan.get("no_change") is not True for plan in plans
    ):
        parts.append(
            "A change set that lists no resource changes can still be executed. It can change other "
            "parts of the stack, such as outputs."
        )
    if action == "plan_destroy" and any(unread(plan) and unread(plan) not in ABSENT for plan in plans):
        parts.append(
            "Without an inventory, the stack can still have resources. Check it in CloudFormation before "
            "requesting a destroy."
        )
    if action == "plan_destroy" and not all(map(unread, plans)):
        parts.append(
            "The inventory cannot predict which resources AWS deletes or retains. Check each "
            "deletion policy."
        )
    step = (
        after_success(run, rows, stale)
        if run["status"] == "succeeded" and not compact
        else after_failure(run, rows, compact)
    )
    if step:
        parts.append("**Next:** " + step)
    if action == "drift" and run["status"] != "succeeded":
        parts.append("Investigate drift or incomplete checks. Review a fresh preview before any change.")
    if compact:
        # Everything above is required. Identifiers and entries share what is left.
        required = SEPARATOR.join(part for part in [*parts, details(run, rows, 0)] if part)
        room = COMMENT_LIMIT - COMPACT_MARGIN - len(required)
        ending = details(run, rows, room // 3)
        room -= len(ending) - len(details(run, rows, 0))
        parts[review:review] = partial(rows, room)
    else:
        ending = details(run, rows)
        parts[review:review] = evidence(rows)
    parts.append(ending)
    return SEPARATOR.join(part for part in parts if part)
