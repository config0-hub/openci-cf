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
FILE_LIMIT = 3000
# GitHub compares two commits with at most 300 files and does not say when it left some out.
COMPARE_LIMIT = 300
# The controller's Lambda timeout, see infra/hosted.yaml.
CONTROLLER_SECONDS = 480
# Half of it, so slow answers still leave time for the reply.
FILE_SECONDS = 240
# No optional request starts with less time left. It covers what follows the last one: that request's own
# timeouts, saving the run, releasing up to 20 folders and editing one comment twice.
SPARE_SECONDS = 90
READ_ERRORS = (Failure, HTTPException, OSError, LookupError, TypeError, ValueError)
# The shortest and longest job the engine accepts, see transport.credentials.
TIMEOUTS = (61, 3300)


class ClosedPullRequest(Failure):
    pass


class Refused(Failure):
    """GitHub does not let this token do this."""


class Unreadable(ValueError):
    """A config that cannot be read at all. Its text names the place and never quotes the file."""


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
    """The compared commits are the pull request's only if it stays the same around the reads."""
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
    def __init__(self, settings, context=None):
        self.settings = settings
        self.context = context
        self.started = time.monotonic()
        self.repo = settings["repo"]
        self.states = {}
        require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo), "Invalid registration")

    def spare(self):
        """Tell whether the controller has time for one more optional request."""
        if self.context:
            left = self.context.get_remaining_time_in_millis() / 1000
        else:
            left = CONTROLLER_SECONDS - (time.monotonic() - self.started)
        return left > SPARE_SECONDS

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
            if response.status in (401, 403, 404):
                raise Refused("GitHub request failed")
            require(response.status == (201 if method == "POST" else 200), "GitHub request failed")
            # A comparison includes patches, and a tree names every file. Larger answers fail to parse.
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
        require(len(text) < COMMENT_LIMIT, "Review too large")
        call = (f"issues/comments/{comment_id}", {"body": text}, "PATCH")
        try:
            self.request(*call)
        except Refused:
            raise
        except READ_ERRORS:
            # GitHub may have saved it and lost the answer. The same text can be set once more.
            self.request(*call)

    def statuses(self, sha, items):
        """Post finished commit statuses. Return the cause for each folder whose status is missing."""
        missing = {}
        refused = False
        for folder, status in items:
            if refused:
                # One refusal answers for the token. Any other failure says nothing about the next folder.
                missing[folder] = "refused"
            elif not self.spare():
                missing[folder] = "no_time"
            else:
                try:
                    self.request(f"statuses/{sha}", status)
                except READ_ERRORS as exc:
                    refused = isinstance(exc, Refused)
                    missing[folder] = "refused" if refused else "unconfirmed"
        return missing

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

    def compared(self, base, sha, expected, read):
        """Return the files present at the head and the files gone, between two fixed commits.

        The pull request's own file list follows its current head, so its pages can describe
        different commits. Commit SHAs in the request leave nothing to move.
        """
        comparison = read(f"compare/{base}...{sha}?per_page=1")
        if expected < COMPARE_LIMIT:
            files = comparison["files"]
            require(
                len(files) == len({item["filename"] for item in files}) == expected,
                "Incomplete list of changed files",
            )
            names = {item["filename"] for item in files if item["status"] != "removed"}
            removed = {item["filename"] for item in files if item["status"] == "removed"}
            removed |= {item["previous_filename"] for item in files if item["status"] == "renamed"}
            return names, removed
        # Compare from the merge base, or later changes on the base branch would count as well.
        ancestor = comparison["merge_base_commit"]["sha"]
        require(re.fullmatch("[0-9a-f]{40}", ancestor), "Invalid commit")
        before, after = self.tree(ancestor, read), self.tree(sha, read)
        # A rename shows as one file gone and one file added, which selects the same folders.
        return {name for name in after if after[name] != before.get(name)}, before.keys() - after.keys()

    def tree(self, sha, read):
        """Map the files that can select a folder or a pipeline to their mode and content SHA."""
        listing = read(f"git/trees/{sha}?recursive=1")
        require(listing["truncated"] is False, "Incomplete list of changed files")
        return {
            item["path"]: (item["mode"], item["sha"])
            for item in listing["tree"]
            if item["type"] != "tree" and ".openci_cf/" in item["path"]
        }

    def changed_folders(self, pr, actor, sha):
        """Match the PR's files to registered folders. The hosted parser reads only .openci_cf/."""
        deadline = time.monotonic() + FILE_SECONDS

        def timely(answer):
            require(time.monotonic() < deadline, "Changed files took too long to read")
            return answer

        pull = timely(self.pull(pr, actor))
        unmoved(pull, pull, sha)
        base, expected = pull["base"]["sha"], pull["changed_files"]
        require(re.fullmatch("[0-9a-f]{40}", base), "Invalid commit")
        require(type(expected) is int and expected <= FILE_LIMIT, "Incomplete list of changed files")
        names, removed = self.compared(base, sha, expected, lambda suffix: timely(self.request(suffix)))
        unmoved(pull, timely(self.pull(pr, actor)), sha)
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
        text = self.file(sha, root + "config.yaml")
        try:
            data = yaml.load(text, DataLoader)
        except yaml.MarkedYAMLError as exc:
            # The parser's own message can quote the file.
            mark = exc.problem_mark or exc.context_mark
            place = f" at line {mark.line + 1}" if mark else ""
            raise Unreadable(f"`{root}config.yaml` is not valid YAML{place}") from None
        except Failure as exc:
            raise Failure(f"`{root}config.yaml`: {exc}") from None

        def read_template(name):
            try:
                place = root + path(name)
            except Failure:
                raise config.InvalidPath(
                    "`template` must be a relative path inside `.openci_cf/`, without `..`. Use letters, "
                    "digits, `.`, `_` and `-` in each name, and at most 192 characters"
                ) from None
            return self.file(sha, place)

        try:
            cfg = config.parse(data, template, read_template, TIMEOUTS)
        except config.Problems as exc:
            report = exc.located(f"`{root}config.yaml`", text)
            raise (Unreadable if exc.unreadable else Failure)(report) from None
        binding = self.settings["targets"][folder]
        require(binding["identity"] == cfg["identity"], "Target mismatch")
        cfg["pin"] = digest([cfg["pin"], binding, self.settings["roles"], self.settings["external_id"]])
        return cfg
