"""Read folder inputs without executing repository code."""

import hashlib
import json
from pathlib import Path

import yaml

from .cloudformation import Failure, require, validate_identity, validate_inputs, validate_keys

PROBLEMS_SHOWN = 10


class Problems(Failure):
    """Everything wrong with one config. It names fields and never repeats a value."""

    def __init__(self, found, unreadable):
        super().__init__("; ".join(message for _, message in found))
        # A missing field or a value that does not parse leaves no config to judge.
        self.found, self.unreadable = found, unreadable

    def located(self, name, text):
        """Describe the problems in file order, with the line of each field that is present."""
        root = yaml.compose(text, yaml.SafeLoader)
        pairs = root.value if isinstance(root, yaml.MappingNode) else []
        lines = {str(key.value): key.start_mark.line + 1 for key, _ in pairs}
        found = sorted((lines.get(str(field), 0), message) for field, message in self.found)
        shown = [f"line {line}: {text}" if line else text for line, text in found[:PROBLEMS_SHOWN]]
        more = len(found) - len(shown)
        number = f"{len(found)} problem" + ("" if len(found) == 1 else "s")
        return f"{number} in {name}. " + "; ".join(shown) + (f"; {more} more not shown" if more else "")


class InvalidPath(Failure):
    """The config names a file that cannot be read from its place. Its text never repeats the value."""


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        seen = set()
        for key, _ in node.value:
            name = (key.tag, str(key.value))
            require(name not in seen, f"Duplicate configuration key at line {key.start_mark.line + 1}")
            seen.add(name)
        require(len(mapping) == len(node.value), "Duplicate configuration key")
        return mapping


def document(path):
    data = yaml.load(path.read_text(), Loader)
    require(isinstance(data, dict), "Expected a mapping")
    return data


def inside(root, name):
    require(isinstance(name, str) and name and not Path(name).is_absolute(), "Expected a relative path")
    path = (root / name).resolve()
    require(path.is_relative_to(root), "Path outside folder")
    return path


def folders(paths, pipeline, reverse):
    if not pipeline:
        require(paths, "Supply a config file, folder or --pipeline")
        return [Path(p) for p in paths]
    require(not paths, "Use --pipeline alone")
    path = Path(pipeline).resolve()
    data = document(path)
    require(list(data) == ["steps"] and isinstance(data["steps"], list), "Invalid pipeline")
    steps = []
    for step in data["steps"]:
        group = step["parallel"] if list(step) == ["parallel"] else [step]
        require(isinstance(group, list) and group, "Invalid pipeline step")
        for item in group:
            require(list(item) == ["folder"], "Expected folder")
            steps.append(inside(path.parent, item["folder"]))
    require(0 < len(steps) <= 20, "Expected 1 to 20 folders")
    return steps[::-1] if reverse else steps


def load(path, template=True):
    if path.is_dir():
        path = inside(path.resolve(), ".openci_cf/config.yaml")
    path = path.resolve()
    return dict(
        parse(document(path), template, lambda name: inside(path.parent, name).read_text()),
        path=str(path),
    )


FIELDS = {
    "stack_name",
    "aws_default_region",
    "aws_account_id",
    "cloudformation_stack_id",
    "template",
    "template_body",
    "parameters",
    "output_keys",
    "capabilities",
    "apply",
    "destroy",
    "timeout",
}


def parse(data, template, read_template, timeouts=None):
    """Validate the same inputs from a local folder or a pinned Git blob. Report every problem at once.

    The hosted service passes the shortest and longest timeout it can run.
    """
    if not isinstance(data, dict):
        raise Problems([("", "Expected a mapping")], True)
    found, unreadable = [], []

    def check(field, validate, *args):
        try:
            validate(*args)
        except Failure as exc:
            found.append((field, str(exc)))

    for field in data:
        check(field, require, field in FIELDS, "Unknown config field")
    for field in ("aws_account_id", "aws_default_region", "stack_name"):
        if field not in data:
            unreadable.append((field, f"`{field}` is missing"))
    account, region, name = (
        data.get(field) for field in ("aws_account_id", "aws_default_region", "stack_name")
    )
    # One valid stand-in for the other parts makes each message name its own field.
    parts = {
        "aws_account_id": (account, "us-east-1", "a"),
        "aws_default_region": ("0" * 12, region, "a"),
        "stack_name": ("0" * 12, "us-east-1", name),
    }
    for field, identity in parts.items():
        if field in data:
            check(field, validate_identity, *identity)
    arn = data.get("cloudformation_stack_id")
    if not unreadable and not any(field in parts for field, _ in found):
        check("cloudformation_stack_id", validate_identity, account, region, name, arn)
    timeout = data.get("timeout", 1650)
    shortest, longest = timeouts or (1, None)
    limits = f"from {shortest} to {longest}" if longest else "above 0"
    check(
        "timeout",
        require,
        type(timeout) is int and shortest <= timeout and (longest is None or timeout <= longest),
        f"`timeout` must be a whole number of seconds {limits}",
    )
    keys = data.get("output_keys", [])
    if isinstance(keys, str):
        keys = [k.strip() for k in keys.split(",")] if keys else []
    check("output_keys", validate_keys, keys)
    for verb in ("apply", "destroy"):
        gate = data.get(verb, {"allow": False})
        check(
            verb,
            require,
            isinstance(gate, dict) and list(gate) == ["allow"] and type(gate["allow"]) is bool,
            f"Use allow: true or false inside {verb}",
        )
    body, params, caps = (
        data.get("template_body"),
        data.get("parameters", {}),
        data.get("capabilities", []),
    )
    if template:
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except ValueError:
                unreadable.append(("parameters", "Parameters are not valid JSON"))
                params = {}
        check("parameters", validate_inputs, "-", params, [], [])
        check("capabilities", validate_inputs, "-", {}, caps, [])
        source = "template_body"
        if "template" in data:
            source = "template"
            check(source, require, "template_body" not in data, "Provide one template")
            try:
                body = read_template(data["template"])
            except InvalidPath as exc:
                body = "-"
                found.append((source, str(exc)))
            except Failure:
                # The read can fail for reasons outside this file. Alone, it keeps its own message.
                if not found and not unreadable:
                    raise
                body = "-"
                found.append((source, "The template was not read"))
        check(source, validate_inputs, body, {}, [], [])
    if found or unreadable:
        raise Problems(found + unreadable, bool(unreadable))
    pin = hashlib.sha256(json.dumps([data, body], sort_keys=True).encode()).hexdigest()
    # A new plan may enable an operator gate on a pending CREATE. Reopening its
    # existing AWS artifact requires identical AWS inputs, while every intent
    # still binds the whole config, including gates and selected outputs.
    artifact_pin = hashlib.sha256(json.dumps([body, params, caps], sort_keys=True).encode()).hexdigest()
    return {
        "artifact_pin": artifact_pin,
        "capabilities": caps if template else [],
        "identity": f"{account}/{region}/{name}",
        "account": account,
        "region": region,
        "name": name,
        "arn": arn,
        "timeout": timeout,
        "keys": keys,
        "pin": pin,
        "apply": data.get("apply", {}).get("allow", False),
        "destroy": data.get("destroy", {}).get("allow", False),
        "inputs": (body, params, caps),
    }
