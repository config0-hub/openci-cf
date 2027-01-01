"""Describe verified CloudFormation evidence in Markdown. No run state, I/O or raw engine output."""

import re
from datetime import datetime, timezone

# Native resource changes grouped by risk, most destructive first.
KINDS = ("removal", "replacement", "conditional replacement", "update", "addition", "other change")
DESTRUCTIVE = KINDS[:3]
MARKS = dict(zip(KINDS, "--!!+ "))
OPEN_LINES = 25
KNOWN_ACTIONS = ("Add", "Modify", "Remove", "Import")
# Stack.inventory lists no resources in these states.
ABSENT = ("NOT_FOUND", "DELETE_COMPLETE")
UNREAD = (*ABSENT, "DELETE_IN_PROGRESS", "REVIEW_IN_PROGRESS")


def code(value):
    """Keep external text on one line and inside its code span."""
    text = "".join(c if c.isprintable() else " " for c in str(value))
    return "`" + text.replace("`", "'") + "`"


def plain(reason):
    """Explain a closed gate in the operator's words. The registry keeps the short reason."""
    if reason == "Mutations disabled":
        return "Applies and destroys are turned off for this service (`enable_apply`)"
    match = re.fullmatch(r"Folder (`[^`]+`) blocks `(apply|destroy)\.allow`", reason)
    if match:
        return f"The config of {match[1]} does not allow {match[2]} (`{match[2]}.allow`)"
    match = re.fullmatch(r"Target blocks (apply|destroy) for (`[^`]+`)", reason)
    if match:
        return f"The service's registration does not allow {match[1]} for {match[2]}"
    return reason


def count(number, noun):
    return f"{number} {noun}" + ("" if number == 1 else "s")


def kind(change):
    action = change["Action"]
    if action == "Remove":
        return "removal"
    if action == "Add":
        return "addition"
    if action != "Modify":
        return "other change"  # Import, Dynamic and values newer than this release
    replacement = change.get("Replacement")
    if replacement == "True" or (
        replacement is None and change.get("PolicyAction", "").startswith("ReplaceAnd")
    ):
        return "replacement"
    return "conditional replacement" if replacement == "Conditional" else "update"


def tally(plans):
    totals = dict.fromkeys(KINDS, 0)
    for plan in plans:
        for change in plan["changes"]:
            totals[kind(change)] += 1
    return totals


def phrase(totals):
    return ", ".join(count(n, name) for name, n in totals.items() if n) or "no changes"


def nested(plan):
    return sum(c.get("ResourceType") == "AWS::CloudFormation::Stack" for c in plan.get("changes", []))


def destructive(plan):
    return "resources" in plan or any(kind(c) in DESTRUCTIVE for c in plan["changes"])


def unread(plan):
    """Return the stack status if a destroy preview could not list resources. Zero is not proven."""
    status = plan["before"]["StackStatus"] if "resources" in plan else None
    return status if status in UNREAD else None


def unclear(plan):
    """Count changes whose action CloudFormation leaves open, such as Dynamic."""
    return sum(change["Action"] not in KNOWN_ACTIONS for change in plan["changes"])


def outline(plan):
    """One result for a list entry. Counts cover this stack only."""
    if "resources" in plan:
        status = unread(plan)
        if status:
            state = "the stack is already absent" if status in ABSENT else "stack status"
            return f"{state} ({code(status)}), inventory not read"
        return count(len(plan["resources"]), "resource") + " listed"
    text = phrase(tally([plan]))
    if not plan["changes"] and plan.get("no_change") is not True:
        text = "no resource changes listed"
    elif unclear(plan):
        text += f" (effect unknown for {unclear(plan)})"
    return text + (". Changes inside nested stacks are not shown" if nested(plan) else "")


def entry(change):
    name = kind(change)
    parts = [change["LogicalResourceId"], change.get("ResourceType")]
    if name == "conditional replacement":
        parts.append("may be replaced")
    elif name == "replacement":
        parts.append("replaced")
    elif name == "update":
        parts.append(
            "not replaced" if change.get("Replacement") == "False" else "replacement not reported"
        )
    policy = change.get("PolicyAction")
    if policy:
        parts.append("policy " + policy)
        if policy in ("Retain", "ReplaceAndRetain"):
            parts.append("AWS keeps the old resource")
    if change.get("Scope"):
        parts.append("scope " + ", ".join(change["Scope"]))
    text = code(" · ".join(part for part in parts if part))[1:-1]
    return f"{MARKS[name]} {change['Action']} {text}"


def entries(plan):
    """Return complete lines, destructive changes first."""
    if "resources" in plan:
        return [
            code(" · ".join((r["LogicalResourceId"], r["ResourceType"], r["ResourceStatus"])))[1:-1]
            for r in plan["resources"]
        ]
    return [entry(c) for c in sorted(plan["changes"], key=lambda c: KINDS.index(kind(c)))]


def fence(plan, lines):
    # An inventory does not say what AWS will delete, so it has no change color.
    return f"```{'text' if 'resources' in plan else 'diff'}\n" + "\n".join(lines) + "\n```"


def named(plan, room):
    """Name what a change removes or replaces, or what a destroy's inventory holds, in the room left."""
    lines = entries(plan)
    if "resources" not in plan:
        # Entries are sorted, so the destructive ones are at the front.
        lines = lines[: sum(tally([plan])[name] for name in DESTRUCTIVE)]
    shown = []
    room -= 100  # The fence and the notice below
    for line in lines[:OPEN_LINES]:
        room -= len(line) + 1
        if room < 0:
            break
        shown.append(line)
    parts = [fence(plan, shown)] if shown else []
    if len(shown) < len(lines):
        parts.append(f"{len(lines) - len(shown)} of {len(lines)} entries are not shown here.")
    return "\n\n".join(parts)


def moment(seconds):
    return f"{datetime.fromtimestamp(seconds, timezone.utc):%Y-%m-%d %H:%M:%S} UTC"


def link(repo, pr, comment_id):
    """GitHub's own address of a comment that it confirmed."""
    return f"https://github.com/{repo}/pull/{pr}#issuecomment-{comment_id}"


def folded(title, body):
    return f"<details><summary>{title}</summary>\n\n{body}\n\n</details>"


def impact(plan):
    status = unread(plan)
    if status:
        return (
            f"**DESTROY this stack.** Its status was {code(status)}, so the preview did not read an "
            "inventory. "
            + (
                "The stack was already absent."
                if status in ABSENT
                else "It can still have resources. Deletion can cause permanent data loss. "
                "Check the stack in CloudFormation."
            )
        )
    if "resources" in plan:
        return (
            f"**DESTROY this stack.** The inventory lists {count(len(plan['resources']), 'resource')}. "
            "Deletion can cause permanent data loss. Check each resource's deletion policy."
        )
    if plan.get("no_change") is True:
        return "This change set has no changes."
    if not plan["changes"]:
        return (
            "This change set lists no resource changes. It can still be executed and can change other "
            "parts of the stack, such as outputs."
        )
    totals = tally([plan])
    removals, replacements, conditional = (count(totals[name], name) for name in DESTRUCTIVE)
    text = f"This change set lists {removals}, {replacements} and {conditional}."
    if destructive(plan):
        text = f"**{text}**"
    if unclear(plan):
        text += f" CloudFormation did not classify the effect of {count(unclear(plan), 'change')}."
    if nested(plan):
        text += " Changes inside nested stacks are not counted."
    return text


def unmerged(repo, findings, action, several=False):
    """Advise about folders last applied from another PR. Findings are (folder, plan, apply)."""
    if not findings:
        return ""
    lines = [
        "[!WARNING]",
        "**Another pull request last applied to "
        + ("this stack" if len(findings) == 1 else "these stacks")
        + (
            " and may not be merged**"
            if all(apply["state"] == "unknown" for _, _, apply in findings)
            else " and is not merged**"
        ),
        "",
    ]
    states = {
        "open": "open, not merged",
        "closed": "closed without merging",
        "unknown": "merge status could not be checked",
    }
    for folder, plan, apply in findings:
        number = apply["pr_number"]
        when = datetime.fromtimestamp(apply["applied_at"], timezone.utc)
        lines.append(
            f"- {code(folder)}: [PR #{number}](https://github.com/{repo}/pull/{number}), "
            f"{states[apply['state']]}, applied {when:%Y-%m-%d %H:%M} UTC."
            # A heading for one folder already has this count. A total for several folders does not.
            + (f" This folder: {outline(plan)}." if several else "")
        )
    lines.append("")
    if action in ("destroy", "plan_destroy"):
        lines.append(
            "A confirmed destroy can delete resources from that pull request, even after it is merged. "
            "Do not confirm if they should stay."
        )
    else:
        lines.append(
            "If this branch lacks those changes, applying it can remove or revert them. To keep them, "
            "merge that pull request, update this branch and preview again."
        )
    lines.append("This notice changes no approval, lock or confirmation.")
    return "\n".join(f"> {line}".rstrip() for line in lines)
