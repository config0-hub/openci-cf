"""Single registered repository. Only GitHub JSON and pinned data files cross this boundary."""

import base64
import hashlib
import json
import re
import time
from http.client import HTTPException, HTTPSConnection
from urllib.parse import quote

import yaml

from .. import config
from ..cloudformation import Failure, require

COMMENT_LIMIT = 60000
# GitHub lists at most 3000 files of a pull request, 100 on a page.
FILE_LIMIT, FILE_PAGE = 3000, 100
# Half of the controller's Lambda timeout, so a slow list still leaves time for the reply.
FILE_SECONDS = 240
READ_ERRORS = (Failure, HTTPException, OSError, LookupError, TypeError, ValueError)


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


def unmoved(first, later, sha):
    """A file list describes one commit only if the pull request stays the same around it."""
    require(later["head"]["sha"] == sha, "Head moved")

    def place(pull):
        head, base = pull["head"], pull["base"]
        return (
            pull["state"],
            head["repo"]["full_name"],
            base["repo"]["full_name"],
            base["ref"],
            base["sha"],
            pull["changed_files"],
        )

    require(place(later) == place(first), "Pull request changed while its files were read")


class DataLoader(config.Loader):
    def compose_node(self, parent, index):
        require(not self.check_event(yaml.AliasEvent), "YAML aliases disabled")
        return super().compose_node(parent, index)


class GitHub:
    def __init__(self, settings):
        self.settings = settings
        self.repo = settings["repo"]
        self.states = {}
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo), "Invalid registration")

    def request(self, suffix, body=None, method=None):
        method = method or ("GET" if body is None else "POST")
        conn = HTTPSConnection("api.github.com", timeout=8)
        try:
            conn.request(
                method,
                f"/repos/{self.repo}/{suffix}",
                None if body is None else json.dumps(body).encode(),
                {
                    "Authorization": "Bearer " + self.settings["github_token"],
                    "User-Agent": "openci-cf",
                    "Content-Type": "application/json",
                },
            )
            response = conn.getresponse()
            require(response.status == (201 if method == "POST" else 200), "GitHub request failed")
            # A page of changed files includes their patches. Lists beyond this size fail to parse.
            return json.loads(response.read(2**25))
        finally:
            conn.close()

    def pull(self, pr, actor):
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
        require(re.fullmatch("[0-9a-f]{40}", pull["head"]["sha"]), "Invalid commit")
        return pull

    def head(self, pr, actor, approval=False):
        pull = self.pull(pr, actor)
        sha = pull["head"]["sha"]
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
        return self.request(f"issues/{pr}/comments", {"body": text})

    def edit(self, comment_id, text):
        self.request(f"issues/comments/{comment_id}", {"body": text}, "PATCH")

    def pull_state(self, pr):
        """Read an earlier PR once. Any failure is unknown, never merged."""
        if pr not in self.states:
            try:
                pull = self.request(f"pulls/{pr}")
                merged = pull["merged"] is True
                self.states[pr] = (
                    "merged" if merged else {"open": "open", "closed": "closed"}[pull["state"]]
                )
            except READ_ERRORS:
                self.states[pr] = "unknown"
        return self.states[pr]

    def files(self, pr, expected, deadline):
        """Read every page once. Never treat a partial or repeating list as the whole change."""
        found = []
        for page in range(1, FILE_LIMIT // FILE_PAGE + 2):
            require(time.monotonic() < deadline, "Changed files took too long to read")
            batch = self.request(f"pulls/{pr}/files?per_page={FILE_PAGE}&page={page}")
            for item in batch:
                previous = item["previous_filename"] if item["status"] == "renamed" else None
                found.append((item["filename"], item["status"], previous))
            if len(batch) < FILE_PAGE:
                break
        distinct = {name for name, _, _ in found}
        require(len(found) == len(distinct) == expected, "Incomplete list of changed files")
        return found

    def changed_folders(self, pr, actor, sha):
        """Match the PR's files to registered folders. The hosted parser reads only .openci_cf/.

        GitHub does not say which commit a page describes. Read the list twice, with the pull
        request checked before, between and after. A push that is undone in between shows as a
        difference between the two lists.
        """
        deadline = time.monotonic() + FILE_SECONDS
        pull = self.pull(pr, actor)
        unmoved(pull, pull, sha)
        require(re.fullmatch("[0-9a-f]{40}", pull["base"]["sha"]), "Invalid commit")
        expected = pull["changed_files"]
        require(type(expected) is int and expected <= FILE_LIMIT, "Incomplete list of changed files")
        files = self.files(pr, expected, deadline)
        unmoved(pull, self.request(f"pulls/{pr}"), sha)
        require(
            self.files(pr, expected, deadline) == files,
            "Pull request changed while its files were read",
        )
        unmoved(pull, self.pull(pr, actor), sha)
        names = {name for name, status, _ in files if status != "removed"}
        removed = {name for name, status, _ in files if status == "removed"}
        removed |= {previous for _, status, previous in files if status == "renamed"}
        changed = names | removed
        affected = [
            name
            for name in sorted(self.settings["targets"])
            if any(item.startswith(name + "/.openci_cf/") for item in changed)
        ]
        gone = [name for name in affected if name + "/.openci_cf/config.yaml" in removed - names]
        pipelines = [
            match[1]
            for item in sorted(names)
            if (match := re.fullmatch(r"\.openci_cf/pipelines/([A-Za-z0-9_.-]+)\.yaml", item))
        ]
        return [name for name in affected if name not in gone], gone, pipelines[:5]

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
