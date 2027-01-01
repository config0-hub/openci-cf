"""Offline end-to-end tests. Drive each transition through a new handler invocation."""

import base64
import contextlib
import hmac
import io
import json
import os
import runpy
import shlex
import subprocess
import sys
import time
import venv
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import boto3
import pytest
from botocore import UNSIGNED
from botocore.awsrequest import AWSResponse
from botocore.config import Config
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.session import get_session
from conftest import ACCOUNT, ARN, CHANGE, DATA, NAME, REGION
from moto import mock_aws

from openci_cf.cloudformation import Failure
from openci_cf.hosted import github, ingress, transport, workflow
from openci_cf.hosted.registry import Registry, folder_key

SHA = "a" * 40
BASE, ANCESTOR = "d" * 40, "f" * 40
ROLE = "arn:aws:sts::111122223333:assumed-role/config0-executor/ci"
FOLDER = "examples/demo"


class FakeStack:
    status = None
    called = None
    token = None

    def __init__(self, name=NAME):
        self.name = name
        self.arn = ARN.replace("/example/", f"/{name}/")

    def describe_stacks(self, StackName):
        if self.status is None:
            assert StackName == self.name
            raise ClientError(
                {
                    "Error": {
                        "Code": "ValidationError",
                        "Message": f"Stack with id {self.name} does not exist",
                    }
                },
                "DescribeStacks",
            )
        assert StackName == self.arn
        return {
            "Stacks": [
                {
                    "StackId": self.arn,
                    "StackName": self.name,
                    "StackStatus": self.status,
                    "Outputs": [{"OutputKey": "URL", "OutputValue": "sensitive-output"}],
                }
            ]
        }

    def validate_template(self, TemplateBody):
        assert TemplateBody == DATA["template_body"]

    def create_change_set(self, **kwargs):
        assert kwargs["Parameters"] == [{"ParameterKey": "Message", "ParameterValue": "private"}]
        self.op = kwargs["ChangeSetType"]
        if self.op == "CREATE":
            self.status = "REVIEW_IN_PROGRESS"
        return {"StackId": self.arn, "Id": CHANGE}

    def describe_change_set(self, **kwargs):
        assert kwargs == {"StackName": self.arn, "ChangeSetName": CHANGE}
        return {
            "StackId": self.arn,
            "ChangeSetId": CHANGE,
            "Status": "CREATE_COMPLETE",
            "ExecutionStatus": "AVAILABLE",
            "Changes": [{"ResourceChange": {"Action": "Add", "LogicalResourceId": "Demo"}}],
        }

    def execute_change_set(self, StackName, ChangeSetName, ClientRequestToken):
        assert StackName == self.arn and ChangeSetName == CHANGE
        self.called = self.op
        self.token = ClientRequestToken
        self.status = self.op + "_COMPLETE"

    def describe_stack_events(self, StackName):
        return {
            "StackEvents": [
                {
                    "StackId": self.arn,
                    "PhysicalResourceId": self.arn,
                    "ResourceType": "AWS::CloudFormation::Stack",
                    "ResourceStatus": self.status,
                    "ClientRequestToken": self.token,
                }
            ]
        }

    def detect_stack_drift(self, StackName):
        assert StackName == self.arn
        return {"StackDriftDetectionId": "abc"}

    def describe_stack_drift_detection_status(self, StackDriftDetectionId):
        return {
            "StackId": self.arn,
            "StackDriftDetectionId": "abc",
            "DetectionStatus": "DETECTION_COMPLETE",
            "StackDriftStatus": "DRIFTED",
        }

    def list_stack_resources(self, StackName):
        return {
            "StackResourceSummaries": [
                {
                    "LogicalResourceId": "Demo",
                    "ResourceType": "AWS::S3::Bucket",
                    "ResourceStatus": "CREATE_COMPLETE",
                }
            ]
        }

    def delete_stack(self, StackName, ClientRequestToken):
        assert StackName == self.arn
        self.called = "DELETE"
        self.status = "DELETE_COMPLETE"


class Thread(list):
    """The PR's comments as GitHub shows them. An edit replaces the text under the same ID."""

    def __init__(self):
        super().__init__()
        self.ids, self.last = [], 0

    def post(self, body):
        self.last += 1
        self.ids.append(self.last)
        self.append(body)
        return self.last

    def patch(self, number, body):
        if number in self.ids:
            self[self.ids.index(number)] = body

    def clear(self):
        super().clear()
        self.ids.clear()


class Harness:
    comment_id = 0
    head = SHA
    state = "open"
    now = 0
    approved = True
    invalid_ack = False
    ack = None
    runner_exit = 0
    account = ACCOUNT

    def __init__(self, monkeypatch, tmp_path):
        self.tmp = tmp_path
        self.stack = FakeStack()
        self.second = FakeStack("other")
        self.comments = Thread()
        self.edits = {}
        self.statuses = []
        self.files = []
        self.pulls = {}
        self.updated = datetime.now(timezone.utc)
        self.settings = json.loads(Path("infra/registration.example.json").read_text())
        self.settings.update(webhook_secret="s" * 32, enable_apply=True, external_id="external")
        self.target = self.settings["targets"][FOLDER]
        self.target.update(identity=f"{ACCOUNT}/{REGION}/{NAME}", apply=True, destroy=True)
        self.data = DATA.copy()
        self.pipeline = {"steps": [{"folder": FOLDER}]}
        self.s3 = boto3.client("s3")
        for bucket in ("packaging", "results"):
            self.s3.create_bucket(Bucket=bucket)
        self.db = Registry()
        self.db.table.meta.client.create_table(
            TableName="runs",
            BillingMode="PAY_PER_REQUEST",
            AttributeDefinitions=[
                {"AttributeName": k, "AttributeType": "S"} for k in ("pk", "sk", "gsi1pk", "gsi1sk")
            ],
            KeySchema=self.schema(""),
            GlobalSecondaryIndexes=[
                {
                    "IndexName": "repo_created",
                    "KeySchema": self.schema("gsi1"),
                    "Projection": {"ProjectionType": "ALL"},
                }
            ],
        )
        self.keys = {}
        self.requests = []
        self.assumes = []
        self.outer = {}
        monkeypatch.setattr(boto3, "client", self.aws)
        monkeypatch.setattr(transport, "seal", self.encrypt)
        monkeypatch.setattr(github.GitHub, "request", lambda _, *args: self.github(*args))
        monkeypatch.setattr(time, "sleep", lambda _: None)
        clock = time.time
        from openci_cf.hosted import registry

        for module in (workflow, workflow.gates, registry):
            monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock() + self.now))
        real_collect = transport.collect
        monkeypatch.setattr(
            transport,
            "collect",
            lambda row: real_collect(dict(row, submitted_at=row["submitted_at"] - self.now)),
        )

    @staticmethod
    def schema(prefix):
        return [
            {"AttributeName": prefix + k, "KeyType": t} for k, t in (("pk", "HASH"), ("sk", "RANGE"))
        ]

    def encrypt(self, env, key):
        assert key == "kms" and env["AWS_ACCESS_KEY_ID"] == "target"
        token = os.urandom(16).hex().encode()
        self.keys[token] = env
        return token

    def github(self, path, body=None, method=None):
        if path.startswith("collaborators/"):
            return {"permission": "write"}
        if path == f"compare/{BASE}...{self.head}?per_page=1":
            return {"merge_base_commit": {"sha": ANCESTOR}, "files": self.files[:300]}
        if path in (f"git/trees/{sha}?recursive=1" for sha in (ANCESTOR, self.head)):
            return {"truncated": False, "tree": self.tree(ANCESTOR not in path)}
        if path in self.pulls:
            return self.pulls[path]
        if path.startswith("issues/comments/"):
            assert method == "PATCH"
            number = int(path.split("/")[-1])
            self.edits[number] = body["body"]
            self.comments.patch(number, body["body"])
            return {}
        if path.startswith("statuses/"):
            assert method is None and len(body["description"]) <= 140 and len(body["context"]) <= 255
            self.statuses.append(
                (path.split("/")[1], body["context"], body["state"], body["description"])
            )
            return {"id": len(self.statuses)}
        if path == "pulls/7":
            repo = {"full_name": self.settings["repo"]}
            return {
                "state": self.state,
                "updated_at": self.updated.isoformat(),
                "changed_files": len(self.files),
                "head": {"sha": self.head, "repo": repo},
                "base": {"ref": "main", "sha": BASE, "repo": repo},
                "user": {"login": "author"},
            }
        if path.startswith("pulls/7/reviews"):
            return [
                {
                    "state": "APPROVED" if self.approved else "DISMISSED",
                    "commit_id": self.head,
                    "user": {"login": "reviewer"},
                }
            ]
        if path == "issues/7/comments":
            return {"id": self.comments.post(body["body"])}
        assert path.startswith("contents/") and path.endswith(("?ref=" + SHA, "?ref=" + self.head))
        data = dict(self.data, stack_name="other") if path.startswith("contents/other/") else self.data
        blob = json.dumps(self.pipeline if "pipelines/" in path else data).encode()
        return {
            "type": "file",
            "size": len(blob),
            "encoding": "base64",
            "content": base64.b64encode(blob).decode(),
        }

    def tree(self, head):
        """List self.files as Git stores them before or after the pull request, with its folders."""
        found = {"unchanged/.openci_cf/config.yaml": "0" * 40}
        for item in self.files:
            name, status = item["filename"], item["status"]
            if head and status != "removed":
                found[name] = "2" * 40
            elif not head and status != "added":
                found[item.get("previous_filename", name)] = "1" * 40
        parents = {name.rsplit("/", 1)[0] for name in found if "/" in name}
        content = "4" * 40 if head else "3" * 40
        return [
            *({"path": name, "type": "tree", "mode": "040000", "sha": content} for name in parents),
            *({"path": k, "type": "blob", "mode": "100644", "sha": v} for k, v in found.items()),
        ]

    def aws(self, service, **kwargs):
        if service == "secretsmanager":
            return SimpleNamespace(
                get_secret_value=lambda **k: {"SecretString": json.dumps(self.settings)}
            )
        if service == "stepfunctions":
            return SimpleNamespace(start_execution=self.start)
        if service == "sts":
            return SimpleNamespace(
                assume_role=self.assume,
                get_caller_identity=lambda: {"Account": self.account, "Arn": self.role},
            )
        if service == "lambda":
            return SimpleNamespace(invoke=self.invoke)
        if service == "cloudformation":
            return (
                self.second if json.loads(os.environ["OPENCI_CF_JOB"])["name"] == "other" else self.stack
            )
        assert service == "s3"
        return self.s3

    def assume(self, **kwargs):
        assert kwargs["ExternalId"] == "external"
        self.session = kwargs
        self.assumes.append(kwargs["RoleArn"])
        self.role = f"arn:aws:sts::{ACCOUNT}:assumed-role/{kwargs['RoleArn'].split('/')[-1]}/{kwargs['RoleSessionName']}"
        return {
            "Credentials": {
                "AccessKeyId": "target",
                "SecretAccessKey": "secret",
                "SessionToken": "session",
            }
        }

    def invoke(self, Payload, **kwargs):
        payload = json.loads(Payload)
        assert len(payload) == 8
        self.requests.append(payload)
        ack = self.ack or {
            "status": "ok",
            "trigger_id": "bad" if self.invalid_ack else payload["trigger_id"],
        }
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(ack).encode())}

    def start(self, stateMachineArn, name, input):
        if stateMachineArn == "outer":
            assert json.loads(input) == {"run_id": name}
            self.outer[name] = input
        else:
            assert stateMachineArn == "inner"
            payload = json.loads(input)
            assert payload["execution_target"] == "codebuild" and payload["trigger_id"] == name
            assert payload["sfn_timeout_seconds"] == 2250 and payload["build_timeout_minutes"] == 31
            assert payload["timeout_seconds"] == "1650"
            self.requests.append(payload)
        return {"executionArn": "arn:aws:states:execution:" + name}

    def engine(self, payload):
        trigger = payload["trigger_id"]
        assert payload["s3_package_uri"] == f"s3://packaging/{trigger}.zip"
        assert payload["done_endpoint"] == f"s3://results/{trigger}/done"
        assert json.loads(base64.b64decode(payload["commands_b64"])) == ["python3 -s runner.py"]
        blob = self.s3.get_object(Bucket="packaging", Key=trigger + ".zip")["Body"].read()
        root = self.tmp / trigger
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            assert set(archive.namelist()) == {"cloudformation.py", "runner.py", "secrets.enc.json"}
            env = self.keys[archive.read("secrets.enc.json")]
            archive.extractall(root)
        out = io.StringIO()
        with pytest.MonkeyPatch.context() as patch, contextlib.redirect_stdout(out):
            patch.syspath_prepend(str(root))
            patch.delitem(sys.modules, "cloudformation", raising=False)
            for k, v in env.items():
                patch.setenv(k, v)
            with pytest.raises(SystemExit) as stopped:
                runpy.run_path(str(root / "runner.py"), run_name="__main__")
            sys.modules.pop("cloudformation", None)
            assert stopped.value.code == self.runner_exit, out.getvalue()
        status = "failed" if self.runner_exit else "succeeded"
        result = {
            "trigger_id": trigger,
            "status": status,
            "steps": [
                {
                    "step_name": "step-0",
                    "duration_seconds": 1,
                    "status": status,
                    "exit_code": self.runner_exit,
                    "output": out.getvalue(),
                }
            ],
        }
        self.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(result).encode())
        self.result = result

    def api(self, action="plan", **override):
        body = {
            "trigger_id": "demo",
            "commit_hash": SHA,
            "action": action,
            "folder_mode": "explicit",
            "folders": [FOLDER],
            "idempotency_key": "idempotent-" + action,
        }
        body.update(override)
        return {
            "routeKey": "POST /runs",
            "body": json.dumps(body),
            "requestContext": {"authorizer": {"iam": {"userArn": ROLE}}},
        }

    def hook(self, text, state="open"):
        self.comment_id += 1
        actor = {"login": "ci-service"}
        raw = json.dumps(
            {
                "action": "created",
                "repository": {"full_name": self.settings["repo"]},
                "issue": {"number": 7, "pull_request": {}, "state": state},
                "sender": actor,
                "comment": {
                    "id": self.comment_id,
                    "user": actor,
                    "body": text,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
            }
        ).encode()
        return self.signed(raw, "issue_comment")

    def push(self, action="synchronize", sender="ci-service", **pull):
        """Sign an opened or pushed pull request event."""
        repo = {"full_name": self.settings["repo"]}
        data = {
            "number": 7,
            "updated_at": self.updated.isoformat(),
            "head": {"sha": self.head, "repo": repo},
            "base": {"ref": "main", "repo": repo},
        }
        event = {
            "action": action,
            "repository": repo,
            "sender": {"login": sender},
            "pull_request": {**data, **pull},
        }
        return self.signed(json.dumps(event).encode(), "pull_request")

    @staticmethod
    def signed(raw, kind):
        signature = hmac.digest(b"s" * 32, raw, "sha256").hex()
        return {
            "routeKey": "POST /webhook",
            "headers": {"X-Hub-Signature-256": "sha256=" + signature, "X-GitHub-Event": kind},
            "isBase64Encoded": True,
            "body": base64.b64encode(raw).decode(),
        }

    def accept(self, event):
        response = ingress.handler(event, None)
        assert response["statusCode"] == 202, response
        result = json.loads(response["body"])
        assert result["run_id"] in self.outer
        return result

    def step(self, name, **extra):
        return workflow.handler(dict(run_id=self.run_id, phase=name, **extra), None)

    def run(self, command, expected="succeeded"):
        event = self.hook(command) if isinstance(command, str) else command
        self.run_id = self.accept(event)["run_id"]
        prepared = self.step("prepare")
        if prepared["wait"]:
            self.now += prepared["wait"]
        for folder in prepared["folders"]:
            if self.step("submit", folder=folder)["pending"]:
                assert self.step("poll", folder=folder) == {"pending": True}
                self.engine(self.requests[-1])
                assert self.step("poll", folder=folder) == {"pending": False}
        self.step("finish")
        run = self.db.get("run#" + self.run_id)
        assert run["status"] == expected, run
        self.row = self.db.get(run["pk"], folder_key(FOLDER))
        return run

    def token(self):
        return json.loads(self.comments[-1].split("```json\n")[1].split("\n")[0])["confirm_token"]


@pytest.fixture
def host(monkeypatch, tmp_path):
    for key, value in {
        "AWS_DEFAULT_REGION": REGION,
        "AWS_REGION": REGION,
        "REGISTRATION": "secret",
        "REGISTRY": "runs",
        "WORKFLOW": "outer",
        "PACKAGE_BUCKET": "packaging",
        "DONE_BUCKET": "results",
        "ENGINE_INIT": "init",
        "PREVIEW_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/cf-preview",
        "EXECUTE_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/cf-execute",
        "ENGINE_CODEBUILD_STATE_MACHINE_ARN": "inner",
        "OPENCI_CF_KMS_KEY": "kms",
    }.items():
        monkeypatch.setenv(key, value)
    with mock_aws():
        yield Harness(monkeypatch, tmp_path)


def test_api_and_pr_lifecycle(host):
    h = host
    first = h.run(h.api())
    assert first["status_rank"] == 2 and first["expire_ttl"] - first["created_at"] == 90 * 86400
    assert h.row["stack_id"] == ARN and h.row["plan"]["change_set_id"] == CHANGE
    assert h.stack.called is None and not h.comments
    assert h.accept(h.api()) == {"created": False, "run_id": first["run_id"]}
    assert ingress.handler(h.api(commit_hash="f" * 40), None)["statusCode"] == 409
    h.run("cf apply " + FOLDER, "failed")  # API plan has no PR provenance
    plan = h.run("cf plan pipeline demo")
    assert CHANGE in h.comments[-1]
    intent = h.run("cf apply pipeline demo step 1")
    token = h.token()
    record = h.db.get("intent#" + token)
    assert record["source_run_id"] == plan["run_id"] and record["used"] is False
    assert record["pipeline_sha256"] == github.digest([[FOLDER]])
    assert intent["pipeline_step"] == 1 and intent["command_comment_id"] == 3
    confirmed = h.run("cf apply confirm " + token)
    assert h.stack.called == "CREATE" and h.now >= 15
    assert h.session["RoleArn"] == h.settings["roles"]["execute"]
    assert not {"Policy", "PolicyArns"}.intersection(h.session)
    assert confirmed["step_index"] == 1 and "pipeline_step" not in confirmed
    assert h.db.get("intent#" + token)["used"] is True
    h.run("cf apply confirm " + token, "failed")
    h.run(h.api("report"))
    assert h.row["output_keys"] == ["URL"]
    drift = h.run(h.api("drift"))
    assert h.row["drift_detected"] is True and drift["drift_detected"] is True
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run("cf apply confirm " + h.token())
    assert h.stack.called == "UPDATE"
    h.run("cf plan --destroy " + FOLDER)
    assert h.row["plan"]["resources"] and h.stack.called == "UPDATE"
    h.run("cf destroy " + FOLDER)
    h.run("cf destroy confirm " + h.token())
    assert h.stack.called == "DELETE" and h.now >= 90
    assert h.row["stack_status"] == "DELETE_COMPLETE"
    assert h.assumes.count(h.settings["roles"]["execute"]) == 3
    listed = h.db.table.query(
        IndexName="repo_created",
        KeyConditionExpression="gsi1pk = :pk",
        ExpressionAttributeValues={":pk": "repo#demo"},
    )["Items"]
    assert any(r["run_id"] == confirmed["run_id"] for r in listed)
    exposed = str([h.db.table.scan(), h.comments, h.requests, h.result])
    for secret in ("sensitive-output", "private", h.settings["webhook_secret"]):
        assert secret not in exposed


def test_ingress_refusals(host):
    def status(event):
        return ingress.handler(event, None)["statusCode"]

    assert status(host.api("apply")) == 400
    assert status(host.api(trigger_id="other")) == 403
    assert status(host.api(folders=["../bad"])) == 400
    assert status(host.api(folders=["unregistered"])) == 403
    assert status(host.api(role_arn=ROLE)) == 400
    assert status(dict(host.api(), requestContext={})) == 403
    event = host.hook("cf plan " + FOLDER)
    assert status(dict(event, body=base64.b64encode(b"{}").decode())) == 403
    assert status(host.hook("cf plan x\ncf apply x")) == 400
    assert status(host.hook("cf apply confirm arbitrary")) == 400
    host.settings["operators"] = []
    assert status(event) == 403
    assert not host.outer


@pytest.mark.parametrize("command", ["cf", "cf plna private", "cf plan", "cf apply confirm private"])
def test_invalid_command_replies_once(host, command):
    event = host.hook(command)
    for _ in range(2):
        assert ingress.handler(event, None)["statusCode"] == (200 if command == "cf" else 400)
    (reply,) = host.comments
    assert "cf plan " in reply and "confirm TOKEN" in reply and "private" not in reply
    assert not host.outer


def assert_undispatched(reply):
    assert "not dispatched" in reply and "Correct the cause" in reply
    assert not any(
        s in reply for s in ("private", "Do not resubmit", "unresolved", "lock", "still be running")
    )


@pytest.mark.parametrize("outcome", ["success", "rejected", "uncertain", "invalid_config"])
def test_oversized_review_fails_with_short_reply(host, monkeypatch, outcome):
    h = host
    describe = h.stack.describe_change_set
    if outcome != "success":
        h.settings["targets"]["other"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/other")
    if outcome == "invalid_config":
        read = github.GitHub.file

        def malformed(git, sha, name):
            return "bad: [private" if name.startswith("other/") else read(git, sha, name)

        monkeypatch.setattr(github.GitHub, "file", malformed)

    def large(**kwargs):
        h.invalid_ack = outcome == "uncertain"
        if outcome == "rejected":
            h.ack = {"status": "error", "errors": ["private"]}
        page = describe(**kwargs)
        page["Changes"] = [
            {
                "ResourceChange": {
                    "Action": "Add",
                    "LogicalResourceId": "D" * 230 + str(n),
                    "ResourceType": "AWS::S3::Bucket",
                    "Replacement": "False",
                }
            }
            for n in range(250)
        ]
        return page

    monkeypatch.setattr(h.stack, "describe_change_set", large)
    run = h.run("cf plan " + FOLDER + (",other" if outcome != "success" else ""), "failed")
    assert run["notification_failed"] and "Review too large" in h.comments[-1]
    assert "cf apply" not in h.comments[-1]
    if outcome == "uncertain":
        row = h.db.get(run["pk"], folder_key("other"))
        assert row["status"] == "infrastructure_error" and row["dispatch_possible"]
        assert h.db.get("stack#" + row["identity"])["owner"] == run["run_id"]
        assert "Split" not in h.comments[-1]
        assert all(s in h.comments[-1] for s in ("other", "operator", "lock", "Do not resubmit"))
    elif outcome in ("rejected", "invalid_config"):
        row = h.db.get(run["pk"], folder_key("other"))
        assert row["status"] == "infrastructure_error"
        if outcome == "rejected":
            assert row["dispatch_possible"] is False and "Submission rejected" in h.comments[-1]
        else:
            assert "execution_id" not in row and len(h.requests) == 1
        assert "owner" not in h.db.get("stack#" + h.settings["targets"]["other"]["identity"])
        assert "other" in h.comments[-1]
        assert_undispatched(h.comments[-1])
    else:
        assert "Split" in h.comments[-1]
    h.run("cf apply " + FOLDER, "failed")


@pytest.mark.parametrize("closed_at_creation", [False, True])
def test_closed_pr_cannot_replay_confirmation(host, closed_at_creation):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    token = h.token()
    event = h.hook("cf apply confirm " + token, "closed" if closed_at_creation else "open")
    h.comments.clear()
    h.state = "open" if closed_at_creation else "closed"
    ingress.handler(event, None)
    h.state = "open"
    ingress.handler(event, None)
    assert len(h.outer) == 2 and not h.db.get("intent#" + token)["used"]
    assert len(h.comments) == 1 and "closed" in h.comments[0]


@pytest.mark.parametrize("action,seconds", [("apply", 15), ("destroy", 60)])
def test_confirmation_ack_before_grace(host, action, seconds):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    plan = "cf plan " if action == "apply" else "cf plan --destroy "
    h.run(plan + FOLDER)
    assert "ended" in h.comments[-2] and h.run_id in h.comments[-2]
    assert f"cf {action} {FOLDER}" in h.comments[-1]
    h.run(f"cf {action} " + FOLDER)
    token = h.token()
    event = h.hook(f"cf {action} confirm " + token)
    h.run_id = h.accept(event)["run_id"]
    before = len(h.comments)
    prepared = h.step("prepare")
    assert prepared["wait"] > seconds
    assert h.db.get("intent#" + token)["consumer"] == h.run_id
    assert not h.accept(event)["created"]
    assert h.step("prepare") == prepared
    reply = h.comments[-1]
    assert len(h.comments) == before and len(h.edits) == 2
    assert all(
        s in reply for s in (h.run_id, FOLDER, action.capitalize(), "accepted", f"{seconds} seconds")
    )
    assert f"confirm {token}" not in reply and len(h.requests) == 1
    assert h.token() == token
    h.now += prepared["wait"]
    for _ in range(2):
        assert h.step("submit", folder=FOLDER) == {"pending": True}
    assert len(h.requests) == 2


def test_moved_head_on_pipeline_confirm(host):
    h = host
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo")
    token = h.token()
    h.head = "b" * 40
    h.run("cf apply confirm " + token, "failed")
    assert "Head moved" in h.comments[-1] and "cf plan pipeline demo" in h.comments[-1]
    assert not h.db.get("intent#" + token)["used"]


@pytest.mark.parametrize(
    "command", ["cf drift pipeline demo", f"cf report {FOLDER},other", f"cf plan --destroy {FOLDER}"]
)
def test_moved_head_preserves_read_command(host, command):
    h = host
    h.run_id = h.accept(h.hook(command))["run_id"]
    h.head = "b" * 40
    assert not h.step("prepare")["folders"]
    assert "Head moved" in h.comments[-1] and f"`{command}`" in h.comments[-1]
    assert not h.requests
    if not command.startswith("cf plan"):
        assert "cf plan" not in h.comments[-1]


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_moved_head_reused_token_preserves_reconciliation(host, action, monkeypatch):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    h.run(("cf plan " if action == "apply" else "cf plan --destroy ") + FOLDER)
    h.run(f"cf {action} {FOLDER}")
    token = h.token()
    confirm = f"cf {action} confirm {token}"
    h.run_id = owner = h.accept(h.hook(confirm))["run_id"]
    h.now += h.step("prepare")["wait"]
    assert h.step("submit", folder=FOLDER)["pending"]
    h.step("abort")
    h.run(confirm, "failed")
    assert owner in h.comments[-1] and "Do not resubmit" in h.comments[-1]
    h.run_id = h.accept(h.hook(confirm))["run_id"]
    h.head = "b" * 40
    with monkeypatch.context() as patch:
        patch.setattr(workflow.gates, "token_record", lambda *_: pytest.fail("unverified token lookup"))
        assert not h.step("prepare")["folders"]
    reply = h.comments[-1]
    assert "Head moved" in reply and "Do not resubmit" in reply and "original run" in reply
    assert not any(s in reply for s in (owner, FOLDER, "cf plan", "already used", "FOLDER"))
    other = "destroy" if action == "apply" else "apply"
    h.run(f"cf {other} confirm {token}", "failed")
    assert "Wrong token" in h.comments[-1] and owner not in h.comments[-1]
    h.run(confirm, "failed")
    reply = h.comments[-1]
    assert "already used" in reply and "Do not resubmit" in reply and "cf plan" not in reply
    assert owner not in reply
    assert h.db.get("stack#" + h.target["identity"])["owner"] == owner
    assert h.db.get("intent#" + token)["consumer"] == owner and len(h.requests) == 2


def test_spent_confirmation_cannot_displace_new_intent(host):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    old = "cf apply confirm " + h.token()
    original = h.run(old)
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    fresh = h.token()
    target = "stack#" + h.target["identity"]
    before = h.db.get(target)
    h.approved = False
    h.run(old, "failed")
    assert "Current approval required" in h.comments[-1] and original["run_id"] not in h.comments[-1]
    h.approved = True
    h.run(old, "failed")
    assert original["run_id"] in h.comments[-1] and "cf plan" not in h.comments[-1]
    assert h.db.get(target) == before and not h.db.get("intent#" + fresh)["used"]
    h.run("cf apply confirm " + fresh)
    assert h.stack.called == "UPDATE"


def test_lost_progress_reply_does_not_redrive(host, monkeypatch):
    h = host
    comment = github.GitHub.comment

    def lost(git, pr, text):
        comment(git, pr, text)
        if "accepted" in text:
            raise OSError("private")

    monkeypatch.setattr(github.GitHub, "comment", lost)
    event = h.hook("cf plan " + FOLDER)
    h.run(event)
    h.accept(event)
    h.step("finish")
    assert len(h.comments) == 2 and len(h.requests) == 1
    assert "private" not in str(h.comments)


def test_gate_names_folder_and_controls(host):
    h = host
    h.target["apply"] = False
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER, "failed")
    assert f"registration does not allow apply for `{FOLDER}`" in h.comments[-1]
    h.target["apply"] = True
    h.data["apply"] = {"allow": False}
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER, "failed")
    assert FOLDER in h.comments[-1] and "apply.allow" in h.comments[-1]


@pytest.mark.parametrize(
    "command,fault",
    [
        ("cf plan " + FOLDER, "yaml"),
        ("cf drift " + FOLDER, "missing"),
        ("cf report " + FOLDER, "timeout"),
        ("cf plan pipeline demo", "yaml"),
        ("cf apply " + FOLDER, "missing"),
    ],
)
def test_failure_reading_inputs_before_dispatch(host, monkeypatch, command, fault):
    h = host
    if command.startswith("cf apply"):
        h.run("cf plan " + FOLDER)
    requests = len(h.requests)

    def broken_file(*args):
        if fault == "timeout":
            raise TimeoutError("private")
        return "bad: [private"

    with monkeypatch.context() as patch:
        if fault == "missing":
            patch.delitem(h.data, "aws_account_id")
        else:
            patch.setattr(github.GitHub, "file", broken_file)
        run = h.run(command, "infrastructure_error")
    assert len(h.requests) == requests
    assert "owner" not in (h.db.get("stack#" + h.target["identity"]) or {})
    assert "drift_detected" not in run and "private" not in str([run, h.row])
    assert_undispatched(h.comments[-1])
    h.run("cf plan " + FOLDER)


@pytest.mark.parametrize("phase", ["submit", "finish", "abort"])
def test_confirmation_stops_after_prepare_before_dispatch(host, phase):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    token = h.token()
    h.run_id = h.accept(h.hook("cf apply confirm " + token))["run_id"]
    h.now += h.step("prepare")["wait"]
    if phase == "submit":
        del h.data["aws_account_id"]
        assert not h.step("submit", folder=FOLDER)["pending"]
    h.step("abort" if phase == "abort" else "finish")
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    assert h.db.get("intent#" + token)["consumer"] == h.run_id
    assert len(h.requests) == 1 and h.stack.called is None
    assert "owner" not in h.db.get("stack#" + h.target["identity"])
    assert_undispatched(h.comments[-1])


def test_legacy_execution_id_preserves_uncertainty(host):
    h = host
    h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    assert h.step("submit", folder=FOLDER)["pending"]
    row = h.db.get("run#" + h.run_id, folder_key(FOLDER))
    del row["dispatch_possible"]
    h.db.put(row)
    h.step("finish")
    assert "Do not resubmit" in h.comments[-1] and "not dispatched" not in h.comments[-1]
    assert h.db.get("stack#" + h.target["identity"])["owner"] == h.run_id


def test_pr_abort_and_busy_preserve_uncertain_owner(host):
    h = host
    h.run_id = owner = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.comments.clear()
    h.step("abort")
    h.step("abort")
    (reply,) = h.comments
    assert "interrupted" in reply and owner in reply and "resubmit" in reply
    h.run("cf plan " + FOLDER, "failed")
    assert "Target busy" in h.comments[-1] and "lock" in h.comments[-1]
    assert len(h.requests) == 1 and h.db.get("stack#" + h.target["identity"])["owner"] == owner


def test_undisclosed_error_and_lost_result(host, monkeypatch):
    h = host

    def fail(*args):
        raise Failure("private")

    monkeypatch.setattr(transport, "collect", fail)
    run = h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.step("poll", folder=FOLDER)
    h.step("finish")
    assert "private" not in str([h.comments, h.db.table.scan()])
    assert "resubmit" in h.comments[-1] and h.db.get("stack#" + h.target["identity"])["owner"] == run


def test_poll_replay_preserves_terminal_evidence(host):
    h = host
    h.run_id = h.accept(h.hook("cf plan " + FOLDER))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    row = h.db.get("run#" + h.run_id, folder_key(FOLDER))
    assert h.step("poll", folder=FOLDER) == {"pending": False}
    assert h.db.get("run#" + h.run_id, folder_key(FOLDER)) == row
    h.step("finish")
    assert len(h.requests) == 1


def test_after_grace_head_recheck(host):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    token = h.token()
    h.run_id = h.accept(h.hook("cf apply confirm " + token))["run_id"]
    prepared = h.step("prepare")
    assert prepared["wait"] >= 15
    h.now += prepared["wait"]
    h.head = "b" * 40
    assert not h.step("submit", folder=FOLDER)["pending"]
    h.step("finish")
    assert h.db.get("run#" + h.run_id)["status"] == "failed"
    assert h.db.get("intent#" + token)["used"] is True
    assert h.stack.called is None
    assert "Head moved" in h.comments[-1] and "cf plan " + FOLDER in h.comments[-1]


def test_gates(host):
    h = host
    h.run("cf apply pipeline demo", "failed")
    assert "Missing plan" in h.comments[-1] and "cf plan pipeline demo" in h.comments[-1]
    h.run("cf plan pipeline demo")
    h.approved = False
    h.run("cf apply pipeline demo", "failed")
    assert "Current approval required" in h.comments[-1]
    h.approved = True
    h.settings["enable_apply"] = False
    h.run("cf apply pipeline demo", "failed")
    assert "turned off for this service" in h.comments[-1]
    h.settings["enable_apply"] = True
    h.run("cf apply pipeline demo")
    token = h.token()
    h.run("cf destroy confirm " + token, "failed")
    h.data["parameters"] = {"Message": "different"}
    h.run("cf apply confirm " + token, "failed")
    h.data = DATA.copy()
    h.now += 610
    h.run("cf apply confirm " + token, "failed")
    assert "expired" in h.comments[-1]
    assert not h.db.get("intent#" + token)["used"]
    h.now += 3600
    h.run("cf apply pipeline demo", "failed")
    assert "expired" in h.comments[-1] and "cf plan pipeline demo" in h.comments[-1]


def test_bad_ack(host):
    host.invalid_ack = True
    host.run(host.api(), "infrastructure_error")
    assert "stack_id" not in host.row
    assert host.db.get("stack#" + host.target["identity"])["owner"] == host.run_id


def test_corrupt_proof(host):
    h = host
    h.run(h.api())
    step = h.result["steps"][0]
    for bad in [
        {"trigger_id": "other"},
        {"status": "failed"},
        {"error": "leak"},
        {"steps": []},
        {"steps": [dict(step, exit_code=1)]},
        {"steps": [dict(step, output=step["output"] * 2)]},
        {"steps": [dict(step, output=step["output"].replace(ACCOUNT, "111111111111"))]},
    ]:
        with pytest.raises((Failure, ValueError)):
            transport.proof(h.row, dict(h.result, **bad))


def test_two_checkpoint_pipeline_and_reverse_delete(host):
    h = host
    h.settings["targets"]["other"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/other")
    h.pipeline = {"steps": [{"parallel": [{"folder": FOLDER}, {"folder": "other"}]}]}
    for action, command, first, second, terminal in [
        ("apply", "cf plan pipeline demo", h.stack, h.second, "CREATE"),
        ("destroy", "cf plan --destroy pipeline demo", h.second, h.stack, "DELETE"),
    ]:
        h.run(command)
        assert f"Step 1 · **`{'other' if action == 'destroy' else FOLDER}`**" in h.comments[-1]
        assert f"cf {action} pipeline demo step 1" in h.comments[-1]
        h.run(f"cf {action} pipeline demo step 2", "failed")
        assert f"cf {action} pipeline demo step 1" in h.comments[-1]
        assert f"`{'other' if action == 'destroy' else FOLDER}`" in h.comments[-1]
        h.run(f"cf {action} pipeline demo step 1")
        assert first.arn in h.comments[-1] and second.arn not in h.comments[-1]
        h.run(f"cf {action} confirm " + h.token())
        assert first.called == terminal and second.called != terminal
        assert "Checkpoint 1/2 complete" in h.comments[-1]
        assert h.comments[-1].index(command) < h.comments[-1].index(f"cf {action} pipeline demo step 2")
        h.run(f"cf {action} pipeline demo step 2", "failed")
        assert command in h.comments[-1] and "step 1" not in h.comments[-1]
        h.now += 2
        h.run(command)
        h.run(f"cf {action} pipeline demo step 2")
        assert second.arn in h.comments[-1] and first.arn not in h.comments[-1]
        h.run(f"cf {action} confirm " + h.token())
        assert second.called == terminal
        assert "2/2" in h.comments[-1] and "step 3" not in h.comments[-1]


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("scope", [FOLDER, "pipeline demo"])
@pytest.mark.parametrize("fault", ["repo", "trigger_id", "post"])
def test_unpublished_preview_cannot_issue_intent(host, monkeypatch, action, scope, fault):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    plan = ("cf plan " if action == "apply" else "cf plan --destroy ") + scope
    h.run_id = plan_id = h.accept(h.hook(plan))["run_id"]
    h.step("prepare")
    h.step("submit", folder=FOLDER)
    h.engine(h.requests[-1])
    h.step("poll", folder=FOLDER)
    with monkeypatch.context() as patch:
        if fault == "post":

            def offline(*args):
                raise OSError

            patch.setattr(h, "github", offline)
        else:
            patch.setitem(h.settings, fault, "other/repo" if fault == "repo" else "other")
        h.step("finish")
    h.step("finish")
    assert len(h.comments) == 1 and "accepted" in h.comments[0]
    rejected = h.run(f"cf {action} {scope}", "failed")
    assert "intent_id" not in rejected and len(h.requests) == 1
    source = h.db.get("run#" + plan_id)
    assert source["status"] == "failed" and source["notification_failed"]
    fresh = h.run(plan)
    assert h.run(f"cf {action} {scope}")["source_run_id"] == fresh["run_id"]


@pytest.mark.parametrize("change", ["unpublished", "dismissed", "automation"])
def test_pipeline_rechecks_publication_and_review_after_grace(host, change):
    h = host
    if change == "automation":
        h.settings["require_approval"] = False
        h.approved = False
    source = h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 1")
    token = h.token()
    h.run_id = h.accept(h.hook("cf apply confirm " + token))["run_id"]
    wait = h.step("prepare")["wait"]
    assert wait > 15 and h.db.get("intent#" + token)["used"]
    if change == "unpublished":
        source.pop("review_published")
        h.db.put(source)
    elif change == "dismissed":
        h.approved = False
    h.now += wait
    permitted = change == "automation"
    assert h.step("submit", folder=FOLDER)["pending"] is permitted
    assert (h.settings["roles"]["execute"] in h.assumes) is permitted


def test_reseeded_destroy_intent_uses_recorded_arn(host):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    h.run("cf plan --destroy " + FOLDER)
    h.target["stack_id"] = ARN + "-other"
    h.run("cf destroy " + FOLDER, "failed")
    source = h.run("cf plan --destroy " + FOLDER)
    h.run("cf destroy " + FOLDER)
    text, block = h.comments[-1].split("```json\n")
    assert all(value in text for value in (ARN, ACCOUNT, REGION, FOLDER, SHA, source["run_id"]))
    assert h.target["stack_id"] not in text
    assert "**DESTROY" in text and "1 resource" in text
    assert set(json.loads(block.splitlines()[0])) == {
        "intent_id",
        "confirm_token",
        "expires_at",
        "pipeline",
        "step",
    }
    h.run("cf destroy confirm " + h.token())
    assert h.stack.called == "DELETE" and h.row["stack_id"] == ARN


def test_apply_intent_counts_destructive_changes_without_blocking(host, monkeypatch):
    h = host
    h.target.update(stack_id=ARN, destroy=False)
    h.data["destroy"] = {"allow": False}
    h.stack.status = "CREATE_COMPLETE"
    describe = h.stack.describe_change_set
    changes = [
        {"Action": "Remove", "LogicalResourceId": "Old", "PolicyAction": "Delete"},
        {
            "Action": "Modify",
            "LogicalResourceId": "New",
            "Replacement": "True",
            "PolicyAction": "ReplaceAndDelete",
        },
        {"Action": "Modify", "LogicalResourceId": "Maybe", "Replacement": "Conditional"},
    ]
    monkeypatch.setattr(
        h.stack,
        "describe_change_set",
        lambda **kw: dict(describe(**kw), Changes=[{"ResourceChange": change} for change in changes]),
    )
    source = h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    text = h.comments[-1]
    assert all(
        value in text
        for value in (
            ARN,
            source["run_id"],
            SHA,
            "1 removal",
            "1 replacement",
            "1 conditional replacement",
        )
    )
    h.run("cf apply confirm " + h.token())
    assert h.stack.called == "UPDATE"


def test_changed_drift_recommends_fresh_preview(host):
    host.target["stack_id"] = ARN
    host.stack.status = "CREATE_COMPLETE"
    host.run("cf drift pipeline demo")
    assert "DRIFTED" in host.comments[-1] and "fresh preview" in host.comments[-1]
    assert host.stack.called is None


def test_partial_create_and_failed_engine(host):
    h = host
    h.run(h.api())
    marker = h.result["steps"][0]
    preview = marker["output"].splitlines()[0]
    raw = dict(
        h.result, status="failed", steps=[dict(marker, status="failed", output=preview, exit_code=1)]
    )
    assert transport.proof(h.row, raw) == {
        "status": "failed",
        "stack_id": ARN,
        "install_unconfirmed": True,
    }
    assert transport.proof(h.row, dict(raw, steps=[], error="error")) == {"status": "failed"}
    with pytest.raises(Failure):
        transport.proof(h.row, dict(raw, steps=[dict(raw["steps"][0], output=preview + "\n" + preview)]))


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("marker", ["short", "long", "killed", "deadline"])
def test_mutation_timeout_keeps_owner(host, monkeypatch, action, marker):
    h = host
    if action == "destroy":
        h.target["stack_id"] = ARN
        h.stack.status = "CREATE_COMPLETE"
    plan = ("cf plan " if action == "apply" else "cf plan --destroy ") + FOLDER
    h.run(plan)
    h.run(f"cf {action} " + FOLDER)
    token = h.token()
    execute = h.engine

    def timeout(payload):
        # The target call happened, but only a fallback or partial result reached Poll.
        execute(payload)
        trigger = payload["trigger_id"]
        raw = {"trigger_id": trigger, "status": "failed", "steps": []}
        if marker in ("short", "long"):
            context = {"Cause": "private" * (500 if marker == "long" else 1), "Error": "States.Timeout"}
            raw["error"] = "codebuild_timed_out_without_result: terminal_context=" + json.dumps(context)
        else:
            step = h.result["steps"][0]
            lines = step["output"].splitlines()
            if marker == "killed":
                raw["error"] = (
                    "execution timed out at 1650 seconds: deadline passed while step-0 was running; killed"
                )
                lines.pop()
            else:
                prefix, result = lines[-1].split("=", 1)
                terminal = json.loads(result)
                terminal.update(success=False, error="CloudFormation deadline reached")
                lines[-1] = prefix + "=" + json.dumps(terminal)
            raw["steps"] = [
                dict(
                    step,
                    status="failed",
                    exit_code=-9 if marker == "killed" else 1,
                    output="\n".join(lines),
                )
            ]
        h.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(raw).encode())

    monkeypatch.setattr(h, "engine", timeout)
    run = h.run(f"cf {action} confirm " + token, "infrastructure_error")
    assert h.stack.called == ("CREATE" if action == "apply" else "DELETE")
    assert h.db.get("intent#" + token)["used"]
    h.step("finish")
    target = h.db.get("stack#" + h.target["identity"])
    assert target["owner"] == run["run_id"] and target["arn"] == ARN
    assert "mutation_run_id" not in target
    if action == "apply" and marker in ("killed", "deadline"):
        assert target["install_unconfirmed"] and h.row["stack_id"] == ARN
    if marker in ("short", "long"):
        assert h.row["reason"] == "codebuild_timed_out_without_result"
    assert "private" not in str((run, h.row, h.comments))
    assert "Do not resubmit" in h.comments[-1] and ARN in h.comments[-1]
    h.run(plan, "failed")
    assert "Target busy" in h.comments[-1] and len(h.requests) == 2


@pytest.mark.parametrize("action", ["apply", "destroy"])
@pytest.mark.parametrize("failure", ["preflight", "observation", "terminal"])
def test_mutation_read_failure_ownership(host, monkeypatch, action, failure):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    applying = action == "apply"
    h.run(("cf plan " if applying else "cf plan --destroy ") + FOLDER)
    h.run(f"cf {action} {FOLDER}")
    token = h.token()
    request = "execute_change_set" if applying else "delete_stack"
    observe = "describe_stack_events" if applying else "describe_stacks"
    original = getattr(h.stack, request)

    def timeout(**kwargs):
        raise ReadTimeoutError(endpoint_url="https://private.invalid")

    def accept(**kwargs):
        original(**kwargs)
        if failure == "terminal":
            h.stack.status = "UPDATE_ROLLBACK_COMPLETE" if applying else "DELETE_FAILED"
        else:
            h.stack.status = h.stack.called + "_IN_PROGRESS"
            monkeypatch.setattr(h.stack, observe, timeout)

    if failure == "preflight":
        monkeypatch.setattr(h.stack, "describe_stacks", timeout)
    else:
        monkeypatch.setattr(h.stack, request, accept)
    h.runner_exit = 1
    unknown = failure == "observation"
    run = h.run(f"cf {action} confirm {token}", "infrastructure_error" if unknown else "failed")
    assert h.db.get("intent#" + token)["used"]
    assert (h.stack.called is None) is (failure == "preflight")
    h.step("finish")
    target = h.db.get("stack#" + h.target["identity"])
    assert "mutation_run_id" not in target
    assert "private" not in str((h.row, h.comments))
    if unknown:
        assert h.stack.status == ("UPDATE_IN_PROGRESS" if applying else "DELETE_IN_PROGRESS")
        assert target["owner"] == run["run_id"]
        assert all(
            word in h.comments[-1] for word in ("operator", "Do not resubmit", ARN, run["run_id"])
        )
        h.run("cf plan --destroy " + FOLDER, "failed")
        assert "Target busy" in h.comments[-1] and len(h.requests) == 2
    else:
        assert "owner" not in target and "Do not resubmit" not in h.comments[-1]


@pytest.mark.parametrize("operation", ["CREATE", "UPDATE", "DELETE"])
@pytest.mark.parametrize("reply, attempts", [("dropped", 3), ("retry_denied", 2), ("denied", 1)])
def test_mutation_sdk_reply_ownership(host, monkeypatch, operation, reply, attempts):
    h = host
    if operation != "CREATE":
        h.target["stack_id"] = ARN
        h.stack.status = "CREATE_COMPLETE"
    delete = operation == "DELETE"
    verb = "destroy" if delete else "apply"
    h.run(("cf plan --destroy " if delete else "cf plan ") + FOLDER)
    h.run(f"cf {verb} {FOLDER}")
    token = h.token()
    client = get_session().create_client(
        "cloudformation",
        region_name=REGION,
        endpoint_url="https://example.invalid",
        config=Config(signature_version=UNSIGNED, retries={"total_max_attempts": 3, "mode": "standard"}),
    )
    tokens = []

    def send(request, **kwargs):
        fields = parse_qs(request.body.decode() if isinstance(request.body, bytes) else request.body)
        assert fields["StackName"] == [ARN]
        assert fields["Action"] == ["DeleteStack" if delete else "ExecuteChangeSet"]
        if not delete:
            assert fields["ChangeSetName"] == [CHANGE]
        tokens.append(fields["ClientRequestToken"][0])
        if reply == "denied" or (reply == "retry_denied" and len(tokens) > 1):
            body = b"<ErrorResponse><Error><Code>AccessDenied</Code><Message>private</Message></Error></ErrorResponse>"
            return AWSResponse(request.url, 403, {}, SimpleNamespace(stream=lambda: [body]))
        h.stack.status = operation + "_IN_PROGRESS"
        raise ReadTimeoutError(endpoint_url=request.url)

    monkeypatch.setattr(client._endpoint.http_session, "send", send)
    method = "delete_stack" if delete else "execute_change_set"
    monkeypatch.setattr(h.stack, method, getattr(client, method))
    h.runner_exit = 1
    uncertain = reply != "denied"
    run = h.run(f"cf {verb} confirm {token}", "infrastructure_error" if uncertain else "failed")
    assert len(tokens) == attempts and len(set(tokens)) == 1
    assert h.db.get("intent#" + token)["consumer"] == run["run_id"]
    target = h.db.get("stack#" + h.target["identity"])
    assert target["arn"] == ARN and "mutation_run_id" not in target
    assert ("Do not resubmit" in h.comments[-1]) is uncertain
    assert "private" not in str((h.row, h.comments))
    if uncertain:
        assert target["owner"] == run["run_id"]
        if operation == "CREATE":
            assert target["install_unconfirmed"] and h.row["stack_id"] == ARN
        h.run("cf plan --destroy " + FOLDER, "failed")
        assert "Target busy" in h.comments[-1] and len(h.requests) == 2
    else:
        assert "owner" not in target


def test_long_failure_class_and_object_limit(host):
    h = host
    h.run(h.api())
    trigger = h.row["execution_id"]
    for size in (3000, 1000000):
        raw = {
            "trigger_id": trigger,
            "status": "failed",
            "steps": [],
            "error": "codebuild_failed_without_result: terminal_context="
            + json.dumps({"Error": "States.TaskFailed", "Cause": "private" + "x" * size}),
        }
        h.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(raw).encode())
        if size == 3000:
            assert transport.collect(h.row) == {
                "status": "failed",
                "reason": "codebuild_failed_without_result",
            }
        else:
            with pytest.raises(Failure, match="oversized"):
                transport.collect(h.row)


def test_unregistered_stack_and_wrong_account(host):
    h = host
    h.data["cloudformation_stack_id"] = ARN
    h.run(h.api(), "failed")
    assert not h.assumes
    h.data = DATA.copy()
    h.account = "111111111111"
    h.run("cf plan " + FOLDER, "infrastructure_error")
    assert not h.requests


def test_supersession_and_target_lock(host):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    old = h.token()
    h.run("cf apply " + FOLDER)
    fresh = h.token()
    h.run("cf apply confirm " + old, "failed")
    h.run_id = h.accept(h.hook("cf apply confirm " + fresh))["run_id"]
    assert h.step("prepare")["wait"] >= 15
    owner = h.run_id
    h.run("cf plan " + FOLDER, "failed")
    assert h.db.get("stack#" + h.target["identity"])["owner"] == owner
    assert h.stack.called is None


def test_lambda_lane_and_replay(host):
    h = host
    h.data["timeout"] = 600
    event = h.hook("cf plan " + FOLDER)
    run = h.run(event)
    assert h.requests[-1]["execution_target"] == "lambda"
    assert h.accept(event) == {"created": False, "run_id": run["run_id"]}


def test_unsafe_inputs(host):
    h = host
    h.data.pop("template_body")
    h.data["template"] = "../runner.py"
    h.run("cf plan " + FOLDER, "failed")
    assert not h.assumes
    with pytest.raises(Failure):
        github.command("cf plan pipeline ../unsafe")


def test_engine_pythonpath(host):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run("cf apply confirm " + h.token())
    clean = h.tmp / "clean"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(clean)
    for request in h.requests:
        (command,) = json.loads(base64.b64decode(request["commands_b64"]))
        env = next(
            env
            for env in h.keys.values()
            if json.loads(env["OPENCI_CF_JOB"])["execution_id"] == request["trigger_id"]
        )
        result = subprocess.run(
            shlex.split(command),
            cwd=h.tmp / request["trigger_id"],
            check=False,
            env={
                "PATH": str(clean / "bin"),
                "PYTHONPATH": str(Path(boto3.__file__).parent.parent),
                "OPENCI_CF_JOB": env["OPENCI_CF_JOB"],
            },
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 1 and not result.stderr, result.stderr
        assert result.stdout.startswith("CONFIG0_CLOUDFORMATION_RESULT=")
        assert json.loads(result.stdout.split("=", 1)[1])["success"] is False


def two_targets(h, action="apply"):
    h.settings["targets"]["other"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/other")
    h.pipeline = {"steps": [{"folder": FOLDER}, {"folder": "other"}]}
    plan = "cf plan pipeline demo"
    if action == "destroy":
        h.target["stack_id"] = ARN
        h.settings["targets"]["other"]["stack_id"] = h.second.arn
        h.stack.status = h.second.status = "CREATE_COMPLETE"
        plan = "cf plan --destroy pipeline demo"
    h.run(plan)
    h.run(f"cf {action} pipeline demo step 1")
    return plan


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_no_credit_on_terminal_write_failure(host, monkeypatch, action):
    h = host
    plan = two_targets(h, action)
    first = h.stack if action == "apply" else h.second
    start = len(h.comments)
    put = Registry.put

    def fault(db, row, **kwargs):
        if row.get("confirm") and row.get("status") == "succeeded":
            raise RuntimeError("terminal write failed")
        put(db, row, **kwargs)

    monkeypatch.setattr(Registry, "put", fault)
    with pytest.raises(RuntimeError, match="workflow task failed"):
        h.run(f"cf {action} confirm " + h.token())
    assert not h.db.get("run#" + h.run_id, "summary")
    h.step("abort")
    h.step("abort")
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    assert len(h.comments) == start and len(h.requests) == 3
    reply = h.comments[-1]
    assert "infrastructure_error" in reply and "No checkpoint credit" in reply
    assert first.status in reply and first.arn in reply
    assert "succeeded" not in reply and "step 2" not in reply
    h.now += 2
    h.run(plan)
    h.run(f"cf {action} pipeline demo step 2", "failed")
    assert "No current checkpoint" in h.comments[-1]
    h.run(f"cf {action} pipeline demo step 1")


def test_lost_confirmation_reply_preserves_checkpoint(host, monkeypatch):
    h = host
    two_targets(h)
    post = h.github
    start = len(h.comments)

    def lost_response(path, body=None, *method):
        result = post(path, body, *method)
        if body and "Checkpoint 1/2 complete" in body["body"]:
            assert h.db.get("run#" + h.run_id)["status"] == "succeeded"
            raise OSError("lost GitHub response")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(h, "github", lost_response)
        run = h.run("cf apply confirm " + h.token())
    assert run["notification_failed"]
    h.step("abort")
    h.step("finish")
    assert h.db.get(run["pk"]) == run and len(h.requests) == 3
    # Neither the edit nor the new comment was confirmed, so the first comment says so.
    (reply,) = h.comments[start:]
    assert "cf apply pipeline demo step 2" in reply
    assert "could not be confirmed" in h.comments[start - 1]
    h.now += 2
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2")


def test_replaced_predecessor_invalidates_suffix(host):
    h = host
    two_targets(h)
    h.run("cf apply confirm " + h.token())
    h.run("cf plan --destroy " + FOLDER)
    h.run("cf destroy " + FOLDER)
    h.run("cf destroy confirm " + h.token())
    h.stack = FakeStack()
    h.stack.arn = ARN + "-new"
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2", "failed")
    h.run("cf apply pipeline demo step 1")
    h.run("cf apply confirm " + h.token())
    h.now += 2
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2")
    h.run("cf apply confirm " + h.token())
    assert h.second.called == "CREATE"


def test_expired_predecessor_before_replan_requires_restart(host):
    h = host
    two_targets(h)
    prior = h.run("cf apply confirm " + h.token())
    h.now += 90 * 86400 + 120
    for key in ("meta", folder_key(FOLDER)):
        assert h.db.get(prior["pk"], key)["expire_ttl"] < workflow.time.time()

    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2", "failed")
    assert h.second.called is None
    h.run("cf apply pipeline demo step 1")
    replacement = h.run("cf apply confirm " + h.token())
    h.now += 2
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2")
    completed = h.run("cf apply confirm " + h.token())
    assert completed["predecessors"] == [replacement["run_id"]]
    assert h.second.called == "CREATE"


@pytest.mark.parametrize("key", ["meta", folder_key(FOLDER)], ids=["run", "folder"])
@pytest.mark.parametrize("during_grace", [False, True], ids=["at-consumption", "after-grace"])
def test_predecessor_expiry_blocks_confirmation(host, key, during_grace):
    h = host
    two_targets(h)
    prior = h.run("cf apply confirm " + h.token())
    # Normally the run expires first. Isolate the folder deadline as well.
    deadline = prior["expire_ttl"]
    if key != "meta":
        deadline -= 60
        h.db.table.update_item(
            Key={"pk": prior["pk"], "sk": key},
            UpdateExpression="SET expire_ttl = :deadline",
            ExpressionAttributeValues={":deadline": deadline},
        )
    h.now += deadline - int(workflow.time.time()) - 8
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2")
    token = h.token()
    requests = len(h.requests)
    if not during_grace:
        h.now += 8
    h.run("cf apply confirm " + token, "failed")
    assert h.db.get(prior["pk"], key)["expire_ttl"] <= workflow.time.time()
    intent = h.db.get("intent#" + token)
    assert intent["expires_at"] > workflow.time.time()
    assert intent["used"] is during_grace
    assert len(h.requests) == requests
    assert h.second.called is None


@pytest.mark.parametrize("ttl", [None, "9999999999", Decimal("9999999999.5")])
def test_invalid_predecessor_retention_denies_intent(host, ttl):
    h = host
    two_targets(h)
    prior = h.run("cf apply confirm " + h.token())
    if ttl is None:
        del prior["expire_ttl"]
    else:
        prior["expire_ttl"] = ttl
    h.db.table.put_item(Item=prior)
    h.now += 2
    h.run("cf plan pipeline demo")
    h.run("cf apply pipeline demo step 2", "failed")


def test_restart_completed_pipeline(host):
    h = host
    for plan, verb in [("plan", "apply"), ("plan --destroy", "destroy"), ("plan", "apply")]:
        h.run(f"cf {plan} pipeline demo")
        h.run(f"cf {verb} pipeline demo")
        confirm = f"cf {verb} confirm " + h.token()
        original = h.run(confirm)
        requests = len(h.requests)
        h.run(confirm, "failed")
        reply = h.comments[-1]
        assert "Token already used" in reply and original["run_id"] in reply
        assert "cf plan" not in reply and "Missing plan" not in reply
        assert len(h.requests) == requests and h.db.get(original["pk"]) == original
        if verb == "destroy":
            h.stack = FakeStack()
            h.stack.arn = ARN + "-new"


@pytest.mark.parametrize("error", ["sts", "refusal", "denied"])
@pytest.mark.parametrize("pr", [False, True])
def test_known_undispatched_releases(host, error, pr, monkeypatch):
    h = host
    with monkeypatch.context() as patch:
        if error == "sts":
            patch.setattr(h, "account", "999999999999")
        elif error == "refusal":
            patch.setattr(h, "ack", {"status": "error", "errors": ["bucket not allowed"]})
        else:

            def denied(**kwargs):
                raise ClientError(
                    {
                        "Error": {"Code": "AccessDeniedException", "Message": "denied"},
                        "ResponseMetadata": {"HTTPStatusCode": 403, "RetryAttempts": 0},
                    },
                    "Invoke",
                )

            patch.setattr(h, "invoke", denied)
        h.run("cf plan " + FOLDER if pr else h.api(), "infrastructure_error")
        if pr:
            assert "Do not resubmit" not in h.comments[-1] and "lock" not in h.comments[-1]
            assert "not dispatched" in h.comments[-1] and "bucket not allowed" not in h.comments[-1]
    assert "owner" not in h.db.get("stack#" + h.target["identity"])
    h.run("cf plan " + FOLDER)


@pytest.mark.parametrize(
    "ack",
    [
        {"status": "error", "error": "dispatch failed"},
        {"status": "error", "errors": []},
        {"status": "error", "errors": ["bad"], "extra": 1},
    ],
)
@pytest.mark.parametrize("pr", [False, True])
def test_uncertain_ack_locks(host, ack, pr):
    host.ack = ack
    host.run("cf plan " + FOLDER if pr else host.api(), "infrastructure_error")
    if pr:
        assert "Do not resubmit" in host.comments[-1] and "lock" in host.comments[-1]
    assert host.db.get("stack#" + host.target["identity"])["owner"] == host.run_id


def test_mixed_dispatch_preserves_uncertain_warning(host, monkeypatch):
    h = host
    h.settings["targets"]["other"] = dict(h.target, identity=f"{ACCOUNT}/{REGION}/other")
    invoke = h.invoke

    def respond(**kwargs):
        h.ack = {"status": "error", "errors": ["private"]} if h.requests else None
        return invoke(**kwargs)

    h.invalid_ack = True
    monkeypatch.setattr(h, "invoke", respond)
    run = h.run("cf plan " + FOLDER + ",other", "infrastructure_error")
    rows = [h.db.get(run["pk"], folder_key(folder)) for folder in run["jobs"]]
    for reply in (h.comments[-1], workflow.summary(run, rows, compact=True)):
        assert "Submission rejected" in reply and "Submission unconfirmed" in reply
        assert "Do not resubmit" in reply and "new request" not in reply
    assert h.db.get("stack#" + h.target["identity"])["owner"] == run["run_id"]
    assert "owner" not in h.db.get("stack#" + rows[1]["identity"])


def terminal_event(run_id, status="ABORTED"):
    prefix = f"arn:aws:states:{REGION}:{ACCOUNT}"
    return {
        "source": "aws.states",
        "detail-type": "Step Functions Execution Status Change",
        "detail": {
            "stateMachineArn": prefix + ":stateMachine:outer",
            "executionArn": prefix + ":execution:outer:" + run_id,
            "name": run_id,
            "status": status,
        },
    }


@pytest.mark.parametrize("status", ["ABORTED", "TIMED_OUT", "FAILED"])
def test_terminal_during_grace(host, status, monkeypatch):
    h = host
    two_targets(h)
    h.run_id = h.accept(h.hook("cf apply confirm " + h.token()))["run_id"]
    assert h.step("prepare")["wait"] >= 15
    event = terminal_event(h.run_id, status)
    monkeypatch.setenv("WORKFLOW", event["detail"]["stateMachineArn"])
    for _ in range(2):
        workflow.finalize_event(event, None)
    monkeypatch.setenv("WORKFLOW", "outer")
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    h.run("cf plan pipeline demo")


def test_changed_pending_create_only_reopens_original_review(host, monkeypatch):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    token = h.token()
    monkeypatch.setattr(h.stack, "create_change_set", lambda **kw: pytest.fail("replaced review"))
    h.data["template_body"] += "\n# edit"
    h.runner_exit = 1
    h.run("cf plan " + FOLDER, "failed")
    reply = h.comments[-1]
    assert "REVIEW_IN_PROGRESS" in reply and "inputs changed" in reply
    assert "original" in reply and "cf plan " + FOLDER in reply and "operator" in reply
    h.run("cf apply confirm " + token, "failed")
    h.runner_exit = 0
    h.data = DATA.copy()
    h.run("cf plan " + FOLDER)
    assert h.row["plan"]["change_set_id"] == CHANGE and h.stack.called is None


def test_failed_initial_create_has_no_saved_review(host, monkeypatch):
    h = host
    describe = h.stack.describe_change_set
    monkeypatch.setattr(
        h.stack,
        "describe_change_set",
        lambda **kw: dict(describe(**kw), Status="FAILED", StatusReason="private"),
    )
    h.runner_exit = 1
    h.run("cf plan " + FOLDER, "failed")
    first = h.comments[-1]
    h.run("cf plan " + FOLDER, "failed")
    assert "Change set not executable" in first and ARN in first
    assert "REVIEW_IN_PROGRESS" in h.comments[-1]
    for reply in (first, h.comments[-1]):
        assert "no saved" in reply and "operator" in reply and "cf report " + FOLDER in reply
        assert "private" not in reply
    assert h.stack.called is None and "pending" not in h.db.get("stack#" + h.target["identity"])


def test_failed_drift_has_safe_reason(host, monkeypatch):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    h.runner_exit = 1
    detect = h.stack.describe_stack_drift_detection_status
    monkeypatch.setattr(
        h.stack,
        "describe_stack_drift_detection_status",
        lambda **kw: dict(detect(**kw), DetectionStatus="DETECTION_FAILED"),
    )
    run = h.run("cf drift " + FOLDER, "failed")
    assert "drift_detected" not in run and "Drift detection incomplete" in h.comments[-1]
    assert "fresh preview" in h.comments[-1]
    step = h.result["steps"][0]
    step["output"] = step["output"].replace("Drift detection incomplete", "private")
    assert "private" not in str(transport.proof(h.row, h.result))


def test_replan_after_consumed_create(host, monkeypatch):
    h = host
    h.data["output_keys"] = ["Missing"]
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.runner_exit = 1
    h.run("cf apply confirm " + h.token(), "failed")
    assert h.stack.status == "CREATE_COMPLETE"
    assert "Requested stack output missing" in h.comments[-1]
    assert h.db.get("stack#" + h.target["identity"])["install_unconfirmed"]
    h.runner_exit = 0
    h.data["output_keys"] = ["URL"]
    monkeypatch.setattr(sys.modules[__name__], "CHANGE", CHANGE + "-fresh")
    h.run("cf plan " + FOLDER)
    assert h.row["operation"] == "UPDATE" and h.row["stack_id"] == ARN
    assert "pending" not in h.db.get("stack#" + h.target["identity"])
    h.run("cf apply " + FOLDER)
    h.run("cf apply confirm " + h.token())
    assert h.stack.called == "UPDATE"


@pytest.mark.parametrize("action", ["apply", "destroy"])
def test_expiry_at_consumption(host, action):
    h = host
    if action == "apply":
        h.run("cf plan " + FOLDER)
    if action == "destroy":
        h.target["stack_id"] = ARN
        h.stack.status = "CREATE_COMPLETE"
        h.run("cf plan --destroy " + FOLDER)
    h.run(f"cf {action} " + FOLDER)
    h.now += 590
    h.run(f"cf {action} confirm " + h.token())
    assert h.stack.called


def test_lane_swap(host):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    roles = h.settings["roles"]
    roles["preview"], roles["execute"] = roles["execute"], roles["preview"]
    h.run(h.api("report"), "infrastructure_error")
    assert not h.assumes


def allows(statements, action, resource=ARN, *, called_via_last=None):
    for statement in statements:
        pattern = (
            statement["Resource"]
            .replace("${AWS::AccountId}", ACCOUNT)
            .replace("${AWS::Region}", REGION)
            .replace("${TargetName}", NAME)
        )
        actions = statement["Action"]
        if isinstance(actions, str):
            actions = [actions]
        if fnmatchcase(resource, pattern) and any(
            fnmatchcase(action.lower(), item.lower()) for item in actions
        ):
            assert statement["Effect"] == "Allow"
            if "Condition" in statement:
                assert action == "secretsmanager:GetSecretValue"
                service = "cloudformation.amazonaws.com"
                assert statement["Condition"] == {"StringEquals": {"aws:CalledViaLast": service}}
                if called_via_last != service:
                    continue
            return True
    return False


def session_statements(session):
    from moto.iam.aws_managed_policies import aws_managed_policies_data

    statements = json.loads(session.get("Policy", '{"Statement":[]}'))["Statement"]
    for entry in session.get("PolicyArns", []):
        assert entry == {"arn": "arn:aws:iam::aws:policy/ReadOnlyAccess"}
        managed = json.loads(aws_managed_policies_data)["ReadOnlyAccess"]["Document"]
        statements.extend(managed["Statement"])
    assert statements, "unrestricted target session"
    return statements


@pytest.mark.parametrize(
    "granted,via,success",
    [
        (True, "cloudformation.amazonaws.com", True),
        (False, "cloudformation.amazonaws.com", False),
        (True, None, False),
        (True, "lambda.amazonaws.com", False),
    ],
    ids=["forwarded", "missing-role-grant", "missing-context", "other-service"],
)
def test_signed_secret_drift(host, monkeypatch, granted, via, success):
    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    status = h.stack.describe_stack_drift_detection_status
    secret = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:demo-AbCdEf"
    # Model the AWS::SecretsManager::Secret read handler without a stack service role.
    reads = ("secretsmanager:DescribeSecret", "secretsmanager:GetSecretValue")
    role = reads if granted else reads[:1]

    def check_reads(**kwargs):
        page = status(**kwargs)
        statements = session_statements(h.session)
        for action in reads:
            if action not in role or not allows(statements, action, secret, called_via_last=via):
                page.update(DetectionStatus="DETECTION_FAILED", DetectionStatusReason="private-detail")
        return page

    monkeypatch.setattr(h.stack, "describe_stack_drift_detection_status", check_reads)
    h.runner_exit = 0 if success else 1
    run = h.run("cf drift " + FOLDER, "succeeded" if success else "failed")
    assert h.assumes == [h.settings["roles"]["preview"]]
    if success:
        assert run["drift_detected"] is True
    else:
        assert "drift_detected" not in run and "Drift detection incomplete" in h.comments[-1]
    assert "private-detail" not in str((h.result, h.comments, run, h.row))
    assert h.stack.called is None and "owner" not in h.db.get("stack#" + h.target["identity"])


def test_drift_session_secret_scope():
    job = {"action": "drift", "account": "111122223333", "region": "ap-northeast-1"}
    session = transport.preview_session(job)
    assert len(session["Policy"]) + sum(len(item["arn"]) for item in session["PolicyArns"]) <= 2048
    statements = session_statements(session)
    secret = "arn:aws:secretsmanager:ap-northeast-1:111122223333:secret:demo-AbCdEf"
    read = "secretsmanager:GetSecretValue"
    via = "cloudformation.amazonaws.com"
    assert allows(statements, read, secret, called_via_last=via)
    assert not allows(statements, read, secret)
    for other in (
        secret.replace("ap-northeast-1", REGION),
        secret.replace("111122223333", ACCOUNT),
        secret.replace(":secret:", ":other:"),
    ):
        assert not allows(statements, read, other, called_via_last=via)
    for action in ("PutSecretValue", "UpdateSecret", "DeleteSecret"):
        assert not allows(statements, "secretsmanager:" + action, secret, called_via_last=via)
    key = "arn:aws:kms:ap-northeast-1:111122223333:key/example"
    assert not allows(statements, "kms:Decrypt", key, called_via_last=via)
    assert not allows(statements, "kms:Decrypt", key)


@pytest.mark.parametrize(
    "transform,granted",
    [
        ("AWS::Serverless-2016-10-31", True),
        ({"Name": "AWS::Include", "Parameters": {"Location": "s3://example/snippet"}}, True),
        ("AWS::Serverless-2016-10-31", False),
    ],
    ids=["sam", "include", "missing-role-grant"],
)
def test_signed_transform_plan(host, monkeypatch, transform, granted):
    h = host
    body = json.dumps({"Transform": transform, "Resources": {}})
    h.data["template_body"] = body
    monkeypatch.setitem(DATA, "template_body", body)
    create = h.stack.create_change_set
    checked = []

    def authorize(**kwargs):
        # CloudFormation checks both resources against the role and the STS session.
        spec = json.loads(kwargs["TemplateBody"])["Transform"]
        name = spec if isinstance(spec, str) else spec["Name"]
        resource = f"arn:aws:cloudformation:{REGION}:aws:transform/{name.removeprefix('AWS::')}"
        role = {ARN, resource} if granted else {ARN}
        statements = session_statements(h.session)
        for target in (ARN, resource):
            checked.append(target)
            if target not in role or not allows(statements, "cloudformation:CreateChangeSet", target):
                raise ClientError({"Error": {"Code": "AccessDenied"}}, "CreateChangeSet")
        return create(**kwargs)

    monkeypatch.setattr(h.stack, "create_change_set", authorize)
    h.runner_exit = 0 if granted else 1
    h.run("cf plan " + FOLDER, "succeeded" if granted else "failed")
    assert len(checked) == 2
    assert (CHANGE in h.comments[-1]) is granted
    assert h.stack.called is None


def test_plan_session_transform_scope_and_size():
    job = {"action": "plan", "account": ACCOUNT, "region": "ap-southeast-2", "name": "A" * 128}
    session = transport.preview_session(job)
    assert len(session["Policy"]) + sum(len(item["arn"]) for item in session["PolicyArns"]) <= 2048
    statements = session_statements(session)
    action = "cloudformation:CreateChangeSet"
    transform = "arn:aws:cloudformation:ap-southeast-2:aws:transform/LanguageExtensions"
    assert allows(statements, action, transform)
    assert not allows(statements, action, transform.replace("ap-southeast-2", REGION))
    assert not allows(statements, action, transform.replace("arn:aws:", "arn:aws-cn:"))
    assert not allows(statements, action, transform.replace(":aws:transform", f":{ACCOUNT}:transform"))


def test_read_session_intersects_target_roles(host, monkeypatch):
    import yaml

    h = host
    h.target["stack_id"] = ARN
    h.stack.status = "CREATE_COMPLETE"
    template = yaml.load(Path("infra/demo-roles.yaml").read_text(), yaml.BaseLoader)
    resources = template["Resources"]
    shared = resources["SharedReads"]["Properties"]
    assert shared["Roles"] == ["Preview", "Execute"]

    def role(name):
        (policy,) = resources[name]["Properties"]["Policies"]
        return policy["PolicyDocument"]["Statement"] + shared["PolicyDocument"]["Statement"]

    preview, execute = role("Preview"), role("Execute")
    parameter = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/{NAME}-value"
    secret = f"arn:aws:secretsmanager:{REGION}:{ACCOUNT}:secret:demo-AbCdEf"
    via = "cloudformation.amazonaws.com"
    assert not allows(preview, "secretsmanager:GetSecretValue", secret, called_via_last=via)
    writes = [
        ("cloudformation:ExecuteChangeSet", ARN),
        ("cloudformation:DeleteStack", ARN),
        *[
            (action, parameter)
            for action in (
                "ssm:PutParameter",
                "ssm:DeleteParameter",
                "ssm:AddTagsToResource",
                "ssm:RemoveTagsFromResource",
            )
        ],
    ]
    for action, resource in writes:
        assert allows(execute, action, resource) and not allows(preview, action, resource)

    # Both mappings agree, but the configured preview role has execution grants.
    roles = h.settings["roles"]
    roles["preview"], roles["execute"] = roles["execute"], roles["preview"]
    for lane, arn in roles.items():
        monkeypatch.setenv(lane.upper() + "_ROLE_ARN", arn)
    for verb, required in {
        "plan": ["ValidateTemplate", "DescribeStacks", "CreateChangeSet", "DescribeChangeSet"],
        "drift": [
            "DetectStackDrift",
            "DetectStackResourceDrift",
            "DescribeStackDriftDetectionStatus",
            "GetTemplate",
        ],
        "report": ["DescribeStacks"],
        "plan --destroy": ["DescribeStacks", "ListStackResources"],
    }.items():
        h.run(f"cf {verb} {FOLDER}")
        assert h.session["RoleArn"] == roles["preview"]
        statements = session_statements(h.session)
        transform = f"arn:aws:cloudformation:{REGION}:aws:transform/Include"
        assert allows(statements, "cloudformation:CreateChangeSet", transform) is (verb == "plan")
        assert allows(statements, "secretsmanager:GetSecretValue", secret, called_via_last=via) is (
            verb == "drift"
        )
        for action, resource in writes + [
            ("cloudformation:UpdateStack", ARN),
            ("lambda:InvokeFunction", f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:macro"),
            ("ec2:RunInstances", "*"),
            ("s3:PutObject", "*"),
            ("iam:PassRole", "*"),
            ("sts:AssumeRole", "*"),
        ]:
            assert not allows(statements, action, resource), action
        for name in required:
            action = "cloudformation:" + name
            assert allows(preview, action) and allows(statements, action), action
        assert allows(statements, "cloudformation:CreateChangeSet") is (verb == "plan")
        assert not allows(statements, "cloudformation:CreateChangeSet", h.second.arn)
        if verb in ("drift", "plan"):
            assert allows(preview, "ssm:GetParameter", parameter)
            assert allows(statements, "ssm:GetParameter", parameter)
            assert allows(statements, "ec2:DescribeInstances", "*")
        assert "owner" not in h.db.get("stack#" + h.target["identity"])
    assert h.stack.called is None
    roles["preview"], roles["execute"] = roles["execute"], roles["preview"]
    for lane, arn in roles.items():
        monkeypatch.setenv(lane.upper() + "_ROLE_ARN", arn)
    h.run("cf plan --destroy " + FOLDER)
    h.run("cf destroy " + FOLDER)
    h.run("cf destroy confirm " + h.token())
    assert h.session["RoleArn"] == roles["execute"]
    assert not {"Policy", "PolicyArns"}.intersection(h.session)


def test_late_submit_cannot_cross_abort(host, monkeypatch):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")

    def interrupted(job, env):
        h.step("abort")
        return b"sealed"

    monkeypatch.setattr(transport, "package", interrupted)
    assert not h.step("submit", folder=FOLDER)["pending"]
    assert not h.requests
    assert "owner" not in h.db.get("stack#" + h.target["identity"])


def test_no_late_locks_after_abort(host):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")
    stale = h.db.get("run#" + h.run_id)
    h.step("abort")
    with pytest.raises(ClientError, match="TransactionCanceledException"):
        h.db.lock(stale, h.target["identity"])


def test_terminal_event_rejects_other_workflows_and_preserves_pending(host, monkeypatch):
    h = host
    h.run_id = h.accept(h.api())["run_id"]
    h.step("prepare")
    assert h.step("submit", folder=FOLDER)["pending"]
    event = terminal_event(h.run_id)
    monkeypatch.setenv("WORKFLOW", event["detail"]["stateMachineArn"])
    wrong = {**event, "detail": {**event["detail"], "name": "1" * 64}}
    with pytest.raises(Failure):
        workflow.finalize_event(wrong, None)
    workflow.finalize_event(event, None)
    assert h.db.get("stack#" + h.target["identity"])["owner"] == h.run_id
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"


@pytest.mark.parametrize(
    "code,attempts,locked",
    [
        ("AccessDeniedException", 0, False),
        ("AccessDeniedException", 1, True),
        ("ExecutionAlreadyExists", 0, True),
        ("StateMachineDoesNotExist", 0, False),
    ],
)
def test_codebuild_rejections(host, monkeypatch, code, attempts, locked):
    h = host
    h.run("cf plan " + FOLDER)
    h.run("cf apply " + FOLDER)
    h.run_id = h.accept(h.hook("cf apply confirm " + h.token()))["run_id"]
    h.now += h.step("prepare")["wait"]

    def denied(**kwargs):
        raise ClientError(
            {
                "Error": {"Code": code, "Message": "private"},
                "ResponseMetadata": {"HTTPStatusCode": 400, "RetryAttempts": attempts},
            },
            "StartExecution",
        )

    monkeypatch.setattr(h, "start", denied)
    h.step("submit", folder=FOLDER)
    h.step("finish")
    assert ("owner" in h.db.get("stack#" + h.target["identity"])) is locked
    assert h.db.get("run#" + h.run_id)["status"] == "infrastructure_error"
    assert ("Do not resubmit" in h.comments[-1]) is locked
    assert ("not dispatched" in h.comments[-1]) is not locked
    assert "private" not in h.comments[-1]


def test_template_routes_workflow_failures_and_roles():
    import yaml

    class TemplateLoader(yaml.SafeLoader):
        pass

    TemplateLoader.add_multi_constructor(
        "!", lambda loader, tag, node: {tag: loader.construct_scalar(node)}
    )
    resources = yaml.load(Path("infra/hosted.yaml").read_text(), TemplateLoader)["Resources"]
    controller = resources["Controller"]["Properties"]["Environment"]["Variables"]
    assert controller["PREVIEW_ROLE_ARN"] == {"Ref": "PreviewRoleArn"}
    assert controller["EXECUTE_ROLE_ARN"] == {"Ref": "ExecuteRoleArn"}
    rule = resources["TerminalEvents"]["Properties"]
    assert rule["EventPattern"]["detail"] == {
        "status": ["ABORTED", "TIMED_OUT", "FAILED"],
        "stateMachineArn": [{"Ref": "Workflow"}],
    }
    assert rule["Targets"][0]["Arn"] == {"GetAtt": "Finalizer.Arn"}
    finalizer = resources["Finalizer"]["Properties"]
    assert finalizer["Handler"] == "openci_cf.hosted.workflow.finalize_event"
    assert finalizer["Environment"]["Variables"]["WORKFLOW"] == {"Ref": "Workflow"}
    permission = resources["FinalizerPermission"]["Properties"]
    assert permission["Principal"] == "events.amazonaws.com"
    assert permission["SourceArn"] == {"GetAtt": "TerminalEvents.Arn"}
    states = resources["Workflow"]["Properties"]["Definition"]["States"]
    tasks = states["Folders"]["ItemProcessor"]["States"]
    assert "Retry" not in tasks["Submit"] and "Retry" not in states["Prepare"]
    (retry,) = tasks["Poll"]["Retry"]
    assert retry["MaxAttempts"] == 3 and set(retry["ErrorEquals"]) == {
        "Lambda.ServiceException",
        "Lambda.AWSLambdaException",
        "Lambda.SdkClientException",
        "Lambda.TooManyRequestsException",
    }
