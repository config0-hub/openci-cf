"""Turn one finished run into a PR comment. Only verified evidence and fixed reasons appear."""

from .gates import GRACE, PREVIEW, read_command, record
from .github import COMMENT_LIMIT, digest
from .review import (
    ABSENT,
    OPEN_LINES,
    code,
    count,
    destructive,
    entries,
    fence,
    folded,
    link,
    moment,
    named,
    nested,
    outline,
    phrase,
    plain,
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
# What a run is doing until its result arrives
DOING = {
    "plan": "Previewing",
    "plan_destroy": "Planning a destroy of",
    "drift": "Checking drift of",
    "report": "Reading the stack of",
    "apply": "Applying",
    "destroy": "Destroying",
}
HEALTHY = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "IMPORT_COMPLETE")
KNOWN_ACTIONS = ("Add", "Modify", "Remove", "Import")
NAMES_SHOWN = 20
STATUS_LIMIT = 140  # GitHub's limit for a commit status description
COMPACT_MARGIN = 500  # The notice about omitted entries and the separators around it
SEPARATOR = "\n\n"


def dispatch_possible(row):
    # Older jobs have only an execution ID. Resolution can fail before either field exists.
    return row.get("dispatch_possible", bool(row.get("execution_id")))


# A failed change whose final stack status the worker read. The reasons are in SETTLED_ERRORS.
ENDED = {
    "DELETE_FAILED": "DELETE_FAILED",
    "Stack execution ended in ROLLBACK_COMPLETE": "ROLLBACK_COMPLETE",
    "Stack execution ended in UPDATE_ROLLBACK_COMPLETE": "UPDATE_ROLLBACK_COMPLETE",
}


def ended(row):
    """Return the verified stack status after a failed change, or None if none was recorded."""
    failed = row["status"] == "failed" and dispatch_possible(row)
    return ENDED.get(row.get("reason")) if failed else None


def confirmation(run):
    """Tell an accepted confirmation from a refused one. Prepare saves jobs only after using the token."""
    if "confirm" not in run:
        return None
    if run.get("jobs"):
        return "accepted"
    return {"failed": "refused", "infrastructure_error": "unverified"}.get(run["status"], "pending")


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
        return 0, "❌", f"{plain(row.get('reason', 'failed'))}."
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
        state = confirmation(run)
        people = f"{'Confirmed' if state == 'accepted' else 'Confirmation posted'} by {code(actor)}"
        if state == "refused":
            people += ", not accepted"
        if run.get("requester"):
            people = f"Requested by {code(run['requester'])} · " + people
    else:
        people = f"Requested by {code(actor)}"
    return f"{commit} · {people}"


def placement(row):
    """Name the account and stack a change is for. Older rows can lack them."""
    if not all(row.get(key) for key in ("account", "region", "name")):
        return ""
    return f"Account `{row['account']}` · Region `{row['region']}` · Stack {code(row['name'])}"


def approved(plan):
    """Keep what was confirmed next to its result."""
    names = named(plan, COMMENT_LIMIT // 4) if plan else ""
    if not names:
        return ""
    title = "Inventory at approval" if "resources" in plan else "Approved removals and replacements"
    return folded(title, names)


def accepted(run):
    """Acknowledge a request before its result. The registry can be read with the run ID."""
    text = f"⏳ {DOING[run['action']]} {scope(run)}. Request accepted · run `{run['run_id']}`"
    if run.get("trigger_event"):
        text += f" · automatic preview of `{run['commit_hash'][:7]}`"
    return text


def underway(run, row, plan, started=None, *, followed=True):
    """Describe a confirmed change between its confirmation and its verified result.

    Only a comment whose ID is known can be followed up with an edit.
    """
    action = run["action"]
    if started is None:
        title = f"{NAMES[action]} confirmed for"
        text = (
            f"Confirmation accepted. The change starts at least {GRACE[action]} seconds later. To stop "
            "it, close the pull request before then."
        )
    else:
        title = DOING[action]
        text = (
            f"The job was sent to the engine at {moment(started)}. CloudFormation can still be working. "
            "Nothing is proven yet."
        )
    parts = [
        f"### ⏳ {title} {scope(run)}: {outline(plan)}",
        placement(row),
        origin(run),
        text
        + (
            " This comment changes when there is a result."
            if followed
            else " The result appears here or in another comment for the same run."
        ),
        approved(plan),
        details(run, []),
    ]
    return SEPARATOR.join(part for part in parts if part)


def kept(run, text, comment_id):
    """Leave the confirmation's machine-readable block in the comment that carried the prompt."""
    carried = run.get("replaced_comment_id") or run.get("change_comment_id")
    if not run.get("prompt") or comment_id != carried:
        return text
    return text + SEPARATOR + folded("Used confirmation", record(run["prompt"]))


def current(run, text, comment_id=None):
    """Finish the text of the comment that now follows a change. No ID means a new comment."""
    earlier = [run.get("replaced_comment_id"), run.get("change_comment_id")]
    pr = run["notification_target"]["pr_number"]
    links = [
        f"[an earlier one]({link(run['repo_name'], pr, number)})"
        for number in earlier
        if number and number != comment_id
    ]
    if links:
        text += (
            f"{SEPARATOR}This comment replaces {' and '.join(links)} for the same change. If that one still "
            "asks for a confirmation or shows progress, it is out of date."
        )
    return kept(run, text, comment_id)


def removed(names):
    """Say that a removed config is not a request to delete its stack."""
    return (
        "Not previewed because this pull request removes the config: "
        + capped(names)
        + ". The stacks stay as they are. Removing a config never deletes a stack."
    )


def outdated(run, results):
    """Replace a skipped run's notice once later results cover its folders, or close it without them.

    The results are comment IDs in the order of the run's folders. None means that there is none yet.
    """
    name, folders = NAMES[run["action"]], capped(run["selection"])
    if None not in results:
        pr = run["notification_target"]["pr_number"]
        urls = [link(run["repo_name"], pr, comment_id) for comment_id in results]
        if len(set(urls)) == 1:
            text = f"{name} was skipped here, and ran later for {folders}. [See the result]({urls[0]})."
        else:
            listed_results = ", ".join(
                f"{code(folder)} ([result]({url}))"
                for folder, url in zip(run["selection"], urls, strict=True)
            )
            text = f"{name} was skipped here, and ran later for {listed_results}."
    else:
        text = (
            f"{name} was skipped here for {folders}. Nothing was queued, and this notice is no longer "
            "updated. Look for a later result on this pull request."
        )
    gone = removed(run["unpreviewed"]) if run.get("unpreviewed") else ""
    return SEPARATOR.join(
        part for part in (text, gone, folded("Run details", f"- Skipped run `{run['run_id']}`")) if part
    )


def context(action, folder, targets):
    """Name one folder's check. GitHub ignores the case of this name, so similar folders get a suffix."""
    same = [name for name in targets if name.casefold() == folder.casefold()]
    suffix = f" ({digest(folder)[:8]})" if len(same) > 1 else ""
    return f"openci-cf/{'destroy-plan' if action == 'plan_destroy' else 'plan'}/{folder}{suffix}"


def checks(run, rows, names, targets, comment_id):
    """Build a finished commit status for each folder, failures first. Only a usable review is green."""
    results = {row["folder"]: row for row in rows}
    mixed = any(row["status"] != "succeeded" for row in rows)
    items = []
    for folder in names:
        row = results.get(folder)
        state, text = verdict(run, row, mixed)
        text = text.replace("`", "")
        if len(text) > STATUS_LIMIT:
            text = text[: STATUS_LIMIT - 1] + "…"
        status = {
            "state": state,
            "context": context(run["action"], folder, targets),
            "description": text,
        }
        if comment_id:
            pr = run["notification_target"]["pr_number"]
            status["target_url"] = link(run["repo_name"], pr, comment_id)
        items.append((folder, status))
    return sorted(items, key=lambda item: item[1]["state"] == "success")


def verdict(run, row, mixed):
    """Return a commit status state and a public reason. A result that proves nothing is an error."""
    name = NAMES[run["action"]]
    if row and uncertain(row):
        return "error", f"{name} result unknown. Do not resubmit. See the pull request comment"
    if run.get("busy"):
        folder = run["busy"]["folder"]
        if run["busy"]["active"]:
            return "error", f"{name} skipped. {folder} was in use by another run"
        return "error", f"{name} skipped. Do not resubmit. An unresolved run still locks {folder}"
    if row and row["status"] != "succeeded":
        state = "failure" if row["status"] == "failed" else "error"
        return state, f"{name} failed. {plain(row.get('reason', 'No verified result'))}"
    if run["status"] == "succeeded" and run.get("review_published") is True and row:
        return "success", describe(row["plan"])
    if not row:
        return "error", f"{name} did not run. {plain(run.get('reason', 'No verified result'))}"
    if mixed:
        return "failure", f"{name} incomplete. Another folder did not succeed. Every folder must succeed"
    if run["status"] == "infrastructure_error":
        return "error", f"{name} was interrupted. Preview again"
    return "error", f"{name} has no complete review comment. Preview again"


def consented(action, plan):
    """Count what was approved. It says nothing about what happened."""
    if action == "destroy":
        if unread(plan):
            return f"The approved preview did not read an inventory at {code(unread(plan))}."
        return f"The approved inventory listed {count(len(plan.get('resources', [])), 'resource')}."
    if plan.get("no_change") is True:
        return "The approved change set had no changes."
    if plan and not plan["changes"]:
        return "The approved change set listed no resource changes."
    return f"The approved change set listed {describe(plan)}." if plan else ""


def verified(run, row):
    """State what a confirmed change proved, and what CloudFormation did not report."""
    text = f"CloudFormation reported {code(row['stack_status'])} for {code(row['folder'])}."
    plan = row.get("approved") or {}
    if run["action"] == "destroy":
        if row["stack_status"] == "NOT_FOUND":
            text += " The stack was already absent."
        if not unread(plan):
            unlisted = " The result does not list resources that AWS retained."
            return f"{text} {consented(run['action'], plan)}{unlisted}"
    elif plan and tally([plan])["conditional replacement"]:
        unlisted = " The result does not say which conditional replacements happened."
        return f"{text} {consented(run['action'], plan)}{unlisted}"
    return f"{text} {consented(run['action'], plan)}".strip()


def identifiers(run, row):
    folder = code(row["folder"])
    if "stack_id" in row:
        yield f"- {folder} stack {code(row['stack_id'])}"
    elif run["action"] in GRACE and row.get("arn"):
        yield f"- {folder} recorded stack {code(row['arn'])}"
    if "change_set_id" in row:
        yield f"- {folder} change set {code(row['change_set_id'])}"
    before = row.get("plan", {}).get("before", {})
    if before.get("StackStatus") == "NOT_FOUND":
        yield f"- {folder} had no stack before the preview"
    elif before:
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


def token_note(busy):
    """Say what happened to a confirmation that found its folder busy."""
    state = busy.get("confirm_state")
    if state == "used":
        return f"That confirmation was already used by run `{busy['confirm_consumer']}`. "
    if state == "expired":
        return f"Your confirmation was not used. It expired at {moment(busy['confirm_until'])}. "
    if state == "open":
        return (
            f"Your confirmation was not used. It expires at {moment(busy['confirm_until'])}, and a newer "
            "request or preview can replace it before then. "
        )
    return "Your confirmation was not used. "


def after_busy(run, busy):
    """Say that nothing started, who holds the folder and how to ask again."""
    place = code(busy["folder"])
    change = run["action"] in GRACE
    unused = "No change was made. " if change else ""
    # Nothing may ever edit this comment again. So it describes one moment and stays true.
    asked = f"this request from {moment(run['created_at'])} for commit `{run['commit_hash'][:7]}`"
    halted = f"so {asked} did not {'start' if change else 'run'}."
    if "confirm" in run:
        unused = token_note(busy)
        if busy.get("confirm_state") != "used":
            unused = "No change was made. " + unused
    blocked = ""
    if busy.get("change_blocked"):
        blocked = (
            f" **For review only.** {run['action'].capitalize()} is blocked. "
            f"{plain(busy['change_blocked'])}. An operator or a config change has to allow it."
        )
    if not busy["active"]:
        later = (
            "" if change else f" A later result for {place} on this pull request replaces this notice."
        )
        return (
            f"{unused}Nothing was queued. {place} was still locked by run `{busy['run_id']}`, which had "
            f"already ended, {halted}{RECONCILE}{later}{blocked}"
        )
    holder = f"run `{busy['run_id']}`"
    if busy.get("action") in NAMES:
        number = busy.get("pr_number")
        source = f"from [PR #{number}](https://github.com/{run['repo_name']}/pull/{number})"
        holder += f" ({NAMES[busy['action']].lower()} {source if number else 'outside a pull request'})"
    text = f"{unused}Nothing was queued. {place} was in use by {holder}, which held its lock, {halted}"
    if not change:
        which = place if len(run["selection"]) == 1 else "every folder of this request"
        return (
            f"{text} Look for a later result on this pull request first. If there is none for {which}, "
            f"wait for that run's result, then comment `{read_command(run)}`."
        )
    text += " Wait for that run's result"
    if busy.get("confirm_state") == "used":
        return text + "." + blocked
    text += f", then comment `{read_command(run)}`"
    if blocked:
        return text + " to review again." + blocked
    if busy.get("change_unchecked"):
        return text + ". Its reply says whether the change can be requested."
    return text + f" and request the change with `{change_command(run)}`."


def change_command(run):
    """Repeat the request for the same change."""
    names, checkpoint = run.get("selection") or run.get("folders") or ["FOLDER"], run.get("checkpoint")
    if checkpoint:
        return f"cf {run['action']} pipeline {checkpoint['pipeline']} step {checkpoint['step_index']}"
    return f"cf {run['action']} {names[0]}"


def after_failure(run, rows, compact):
    action = run["action"]
    errors = [row for row in rows if row["status"] == "infrastructure_error"]
    reasons = {item.get("reason") for item in [run, *rows]}
    busy = run.get("busy")
    if busy:
        return after_busy(run, busy)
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
    if action in PREVIEW.values() and rows and not rows[0].get("execution_id"):
        return (
            "Correct the cause. If it is in this pull request, push the fix. Then comment "
            f"`{read_command(run)}`."
        )
    return ""


def restriction(run, rows):
    """Say before anything else that a closed gate leaves the preview for review only."""
    if run["action"] not in PREVIEW.values() or run["status"] != "succeeded":
        return ""
    verb = "apply" if run["action"] == "plan" else "destroy"
    pipeline = run.get("pipeline")
    changed = [row for row in rows if pipeline or row["plan"].get("no_change") is not True]
    blocked = [row for row in changed if row.get("change_blocked")]
    if not blocked:
        return ""
    reasons = ". ".join(dict.fromkeys(plain(row["change_blocked"]) for row in blocked))
    cause = f"{verb.capitalize()} is blocked. {reasons}."
    last = max(n for n, row in enumerate(rows, 1) if row.get("change_blocked"))
    if pipeline and last < len(rows):
        # A step needs its own gate and the gate of every later step.
        return f"**Steps 1 to {last} are for review only.** {cause}"
    if not pipeline and len(blocked) < len(changed):
        return f"**For review only: {', '.join(code(row['folder']) for row in blocked)}.** {cause}"
    return (
        f"**This preview is for review only.** {cause} An operator or a config change has to allow it. "
        "Then preview again."
    )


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
        if pipeline:
            # A step needs its own gate and the gate of every later step.
            first = blocked[-1] + 1 if blocked else 1
            if first > len(rows):
                return ""
            start = f"Start with `cf {verb} pipeline {pipeline} step 1`, or continue"
            if blocked:
                start = f"Step {first} can only continue"
            return (
                f"After review and approval, request only the next step. {start} after the last "
                "completed checkpoint. Replan the full pipeline between steps."
            )
        changed = [row for row in rows if row["plan"].get("no_change") is not True]
        ready = [row["folder"] for row in changed if not row.get("change_blocked")]
        if not ready:
            return ""
        return (
            "After review and approval, request one folder with "
            + " or ".join(request(verb, name) for name in ready)
            + ". A separate confirmation follows."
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
    if action in GRACE and rows:
        parts.append(placement(rows[0]))
    if not compact:
        parts.append(restriction(run, rows))
    if run["status"] != "succeeded" and run.get("reason") and not run.get("busy"):
        parts.append(plain(run["reason"]) + ".")
    if action in GRACE and rows and rows[0]["status"] == "succeeded":
        parts.append(verified(run, rows[0]))
    elif listed_all:
        parts.extend(results(run, rows, compact))
    elif action in ("drift", "report"):
        parts.append(f"CloudFormation reported {code(rows[0]['stack_status'])}.")
    if action in GRACE and rows and run["status"] != "succeeded":
        plan = rows[0].get("approved")
        if plan and not dispatch_possible(rows[0]):
            parts.append(
                f"No engine job started, so this run changed nothing. {consented(action, plan)}"
            )
    if run.get("unpreviewed"):
        parts.append(removed(run["unpreviewed"]))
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
        if action in GRACE and rows:
            parts.append(approved(rows[0].get("approved")))
    parts.append(ending)
    return SEPARATOR.join(part for part in parts if part)
