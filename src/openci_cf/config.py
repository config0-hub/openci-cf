"""Read folder inputs without executing repository code."""

import hashlib
import json
from pathlib import Path

import yaml

from .cloudformation import require, validate_identity, validate_inputs, validate_keys


class Loader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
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


def parse(data, template, read_template):
    """Validate the same inputs from a local folder or a pinned Git blob."""
    require(
        set(data)
        <= {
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
        },
        "Unknown config field",
    )
    account, region, name = data["aws_account_id"], data["aws_default_region"], data["stack_name"]
    arn = data.get("cloudformation_stack_id")
    validate_identity(account, region, name, arn)
    timeout = data.get("timeout", 1650)
    require(type(timeout) is int and timeout > 0, "Invalid timeout")
    keys = data.get("output_keys", [])
    if isinstance(keys, str):
        keys = [k.strip() for k in keys.split(",")] if keys else []
    validate_keys(keys)
    for verb in ("apply", "destroy"):
        gate = data.get(verb, {"allow": False})
        require(
            isinstance(gate, dict) and list(gate) == ["allow"] and type(gate["allow"]) is bool,
            "Use allow: true or false inside apply and destroy",
        )
    body, params, caps = (
        data.get("template_body"),
        data.get("parameters", {}),
        data.get("capabilities", []),
    )
    if template:
        if "template" in data:
            require("template_body" not in data, "Provide one template")
            body = read_template(data["template"])
        if isinstance(params, str):
            params = json.loads(params)
        validate_inputs(body, params, caps, keys)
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
