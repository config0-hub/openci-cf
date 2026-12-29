"""Single registered repository. Only GitHub JSON and pinned data files cross this boundary."""

import base64
import hashlib
import json
import re
from http.client import HTTPSConnection
from urllib.parse import quote

import yaml

from .. import config
from ..cloudformation import Failure, require

COMMENT_LIMIT = 60000


class ClosedPullRequest(Failure):
    pass


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def path(value):
    require(
        isinstance(value, str)
        and 0 < len(value) <= 192
        and all(
            re.fullmatch(r"[A-Za-z0-9_.-]+", part) and part not in (".", "..", ".git")
            for part in value.split("/")
        ),
        "Invalid path",
    )
    return value


def folders(values):
    require(
        isinstance(values, list) and 0 < len(values) <= 20 and len(set(values)) == len(values),
        "Expected 1 to 20 distinct folders",
    )
    return [path(value) for value in values]


def command(body):
    require(len(body) <= 4096 and len(body.strip().splitlines()) == 1, "Expected one command")
    prefix, action, *args = body.strip().split()
    mutation = action in ("apply", "destroy")
    require(prefix == "cf" and (mutation or action in ("plan", "report", "drift")), "Invalid command")
    if action == "plan" and args[:1] == ["--destroy"]:
        action = "plan_destroy"
        args.pop(0)
    if mutation and args[:1] == ["confirm"]:
        require(len(args) == 2 and re.fullmatch("[0-9a-f]{8}", args[1]), "Invalid confirmation")
        return {"action": action, "confirm": args[1]}
    if args[:1] == ["pipeline"]:
        if mutation:
            if len(args) == 2:
                args.extend(["step", "1"])
            require(
                len(args) == 4 and args[2] == "step" and re.fullmatch("[1-9][0-9]?", args[3]),
                "Invalid step",
            )
            return {"action": action, "pipeline": path(args[1]), "pipeline_step": int(args[3])}
        require(len(args) == 2, "Invalid pipeline")
        return {"action": action, "pipeline": path(args[1])}
    require(len(args) == 1 and (not mutation or "," not in args[0]), "Expected folder")
    return {"action": action, "folders": folders(args[0].split(","))}


class DataLoader(config.Loader):
    def compose_node(self, parent, index):
        require(not self.check_event(yaml.AliasEvent), "YAML aliases disabled")
        return super().compose_node(parent, index)


class GitHub:
    def __init__(self, settings):
        self.settings = settings
        self.repo = settings["repo"]
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo), "Invalid registration")

    def request(self, suffix, body=None):
        conn = HTTPSConnection("api.github.com", timeout=8)
        try:
            conn.request(
                "GET" if body is None else "POST",
                f"/repos/{self.repo}/{suffix}",
                None if body is None else json.dumps(body).encode(),
                {
                    "Authorization": "Bearer " + self.settings["github_token"],
                    "User-Agent": "openci-cf",
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            require(response.status == (200 if body is None else 201), "GitHub request failed")
            return json.loads(response.read(2**20))
        finally:
            conn.close()

    def head(self, pr, actor, approval=False):
        require(actor in self.settings["operators"], "Unauthorized operator")
        permission = self.request(f"collaborators/{quote(actor, safe='')}/permission")
        require(permission["permission"] in ("admin", "write", "maintain"), "Write access required")
        pull = self.request(f"pulls/{pr}")
        if pull["state"] == "closed":
            raise ClosedPullRequest("Pull request closed or merged")
        require(
            pull["state"] == "open"
            and pull["head"]["repo"]["full_name"] == self.repo
            and pull["base"]["repo"]["full_name"] == self.repo
            and pull["base"]["ref"] == self.settings["base"],
            "Untrusted PR",
        )
        sha = pull["head"]["sha"]
        require(re.fullmatch("[0-9a-f]{40}", sha), "Invalid commit")
        if approval and self.settings.get("require_approval", True) is not False:
            latest = {}
            for page in range(1, 11):
                reviews = self.request(f"pulls/{pr}/reviews?per_page=100&page={page}")
                for review in reviews:
                    if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                        latest[review["user"]["login"]] = review
                if len(reviews) < 100:
                    break
            else:
                raise ValueError("Too many reviews")
            require(
                any(
                    user != pull["user"]["login"]
                    and user in self.settings["reviewers"]
                    and review["state"] == "APPROVED"
                    and review["commit_id"] == sha
                    for user, review in latest.items()
                ),
                "Current approval required",
            )
        return sha

    def comment(self, pr, text):
        require(len(text) < COMMENT_LIMIT, "Review too large")
        self.request(f"issues/{pr}/comments", {"body": text})

    def file(self, sha, name):
        blob = self.request(f"contents/{name}?ref={sha}")
        require(
            blob["type"] == "file" and blob["encoding"] == "base64" and blob["size"] <= 100000,
            "Invalid repository file",
        )
        return base64.b64decode(blob["content"]).decode()

    def pipeline(self, sha, name):
        data = yaml.load(self.file(sha, f".openci_cf/pipelines/{path(name)}.yaml"), DataLoader)
        require(list(data) == ["steps"] and isinstance(data["steps"], list), "Invalid pipeline")
        groups = []
        for step in data["steps"]:
            group = step["parallel"] if list(step) == ["parallel"] else [step]
            require(
                isinstance(group, list) and group and all(list(entry) == ["folder"] for entry in group),
                "Invalid pipeline step",
            )
            groups.append([entry["folder"] for entry in group])
        return folders([f for group in groups for f in group]), digest(groups)

    def config(self, sha, folder, template):
        root = path(folder) + "/.openci_cf/"
        data = yaml.load(self.file(sha, root + "config.yaml"), DataLoader)
        cfg = config.parse(data, template, lambda name: self.file(sha, root + path(name)))
        binding = self.settings["targets"][folder]
        require(
            binding["identity"] == cfg["identity"] and 61 <= cfg["timeout"] <= 3300, "Target mismatch"
        )
        cfg["pin"] = digest([cfg["pin"], binding, self.settings["roles"], self.settings["external_id"]])
        return cfg
