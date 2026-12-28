"""Offline end-to-end tests. Drive each transition through a new handler invocation."""

import base64
import contextlib
import hmac
import io
import json
import os
import runpy
import sys
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError
from conftest import ACCOUNT, ARN, CHANGE, DATA, NAME, REGION
from moto import mock_aws

from openci_cf.cloudformation import Failure
from openci_cf.hosted import github, ingress, transport, workflow
from openci_cf.hosted.registry import Registry, folder_key

SHA = "a" * 40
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
                dict(
                    Error={
                        "Code": "ValidationError",
                        "Message": f"Stack with id {self.name} does not exist",
                    }
                ),
                "DescribeStacks",
            )
        assert StackName == self.arn
        return {
            "Stacks": [
                dict(
                    StackId=self.arn,
                    StackName=self.name,
                    StackStatus=self.status,
                    Outputs=[dict(OutputKey="URL", OutputValue="sensitive-output")],
                )
            ]
        }

    def validate_template(self, TemplateBody):
        assert TemplateBody == DATA["template_body"]

    def create_change_set(self, **kwargs):
        assert kwargs["Parameters"] == [dict(ParameterKey="Message", ParameterValue="private")]
        self.op = kwargs["ChangeSetType"]
        if self.op == "CREATE":
            self.status = "REVIEW_IN_PROGRESS"
        return dict(StackId=self.arn, Id=CHANGE)

    def describe_change_set(self, **kwargs):
        assert kwargs == dict(StackName=self.arn, ChangeSetName=CHANGE)
        return dict(
            StackId=self.arn,
            ChangeSetId=CHANGE,
            Status="CREATE_COMPLETE",
            ExecutionStatus="AVAILABLE",
            Changes=[dict(ResourceChange=dict(Action="Add", LogicalResourceId="Demo"))],
        )

    def execute_change_set(self, StackName, ChangeSetName, ClientRequestToken):
        assert StackName == self.arn and ChangeSetName == CHANGE
        self.called = self.op
        self.token = ClientRequestToken
        self.status = self.op + "_COMPLETE"

    def describe_stack_events(self, StackName):
        return dict(
            StackEvents=[
                dict(
                    StackId=self.arn,
                    PhysicalResourceId=self.arn,
                    ResourceType="AWS::CloudFormation::Stack",
                    ResourceStatus=self.status,
                    ClientRequestToken=self.token,
                )
            ]
        )

    def detect_stack_drift(self, StackName):
        assert StackName == self.arn
        return {"StackDriftDetectionId": "abc"}

    def describe_stack_drift_detection_status(self, StackDriftDetectionId):
        return dict(
            StackId=self.arn,
            StackDriftDetectionId="abc",
            DetectionStatus="DETECTION_COMPLETE",
            StackDriftStatus="DRIFTED",
        )

    def list_stack_resources(self, StackName):
        return {
            "StackResourceSummaries": [
                dict(
                    LogicalResourceId="Demo",
                    ResourceType="AWS::S3::Bucket",
                    ResourceStatus="CREATE_COMPLETE",
                )
            ]
        }

    def delete_stack(self, StackName, ClientRequestToken):
        assert StackName == self.arn
        self.called = "DELETE"
        self.status = "DELETE_COMPLETE"


class Harness:
    comment_id = 0
    head = SHA
    now = 0
    approved = True
    invalid_ack = False
    account = ACCOUNT

    def __init__(self, monkeypatch, tmp_path):
        self.tmp = tmp_path
        self.stack = FakeStack()
        self.second = FakeStack("other")
        self.comments = []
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
                dict(AttributeName=k, AttributeType="S") for k in ("pk", "sk", "gsi1pk", "gsi1sk")
            ],
            KeySchema=self.schema(""),
            GlobalSecondaryIndexes=[
                dict(
                    IndexName="repo_created",
                    KeySchema=self.schema("gsi1"),
                    Projection=dict(ProjectionType="ALL"),
                )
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
        return [dict(AttributeName=prefix + k, KeyType=t) for k, t in (("pk", "HASH"), ("sk", "RANGE"))]

    def encrypt(self, env, key):
        assert key == "kms" and env["AWS_ACCESS_KEY_ID"] == "target"
        token = os.urandom(16).hex().encode()
        self.keys[token] = env
        return token

    def github(self, path, body=None):
        if path.startswith("collaborators/"):
            return {"permission": "write"}
        if path == "pulls/7":
            repo = dict(full_name=self.settings["repo"])
            return dict(
                state="open",
                head=dict(sha=self.head, repo=repo),
                base=dict(ref="main", repo=repo),
                user=dict(login="author"),
            )
        if path.startswith("pulls/7/reviews"):
            return [
                dict(
                    state="APPROVED" if self.approved else "DISMISSED",
                    commit_id=self.head,
                    user=dict(login="reviewer"),
                )
            ]
        if path == "issues/7/comments":
            self.comments.append(body["body"])
            return {}
        assert path.startswith("contents/") and path.endswith("?ref=" + SHA)
        data = dict(self.data, stack_name="other") if path.startswith("contents/other/") else self.data
        blob = json.dumps(self.pipeline if "pipelines/" in path else data).encode()
        return dict(
            type="file", size=len(blob), encoding="base64", content=base64.b64encode(blob).decode()
        )

    def aws(self, service, **kwargs):
        if service == "secretsmanager":
            return SimpleNamespace(
                get_secret_value=lambda **k: dict(SecretString=json.dumps(self.settings))
            )
        if service == "stepfunctions":
            return SimpleNamespace(start_execution=self.start)
        if service == "sts":
            return SimpleNamespace(
                assume_role=self.assume,
                get_caller_identity=lambda: dict(Account=self.account, Arn=self.role),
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
        self.assumes.append(kwargs["RoleArn"])
        self.role = f"arn:aws:sts::{ACCOUNT}:assumed-role/{kwargs['RoleArn'].split('/')[-1]}/{kwargs['RoleSessionName']}"
        return dict(
            Credentials=dict(AccessKeyId="target", SecretAccessKey="secret", SessionToken="session")
        )

    def invoke(self, Payload, **kwargs):
        payload = json.loads(Payload)
        assert len(payload) == 8
        self.requests.append(payload)
        ack = dict(status="ok", trigger_id="bad" if self.invalid_ack else payload["trigger_id"])
        return dict(StatusCode=200, Payload=io.BytesIO(json.dumps(ack).encode()))

    def start(self, stateMachineArn, name, input):
        if stateMachineArn == "outer":
            assert json.loads(input) == dict(run_id=name)
            self.outer[name] = input
        else:
            assert stateMachineArn == "inner"
            payload = json.loads(input)
            assert payload["execution_target"] == "codebuild" and payload["trigger_id"] == name
            assert payload["sfn_timeout_seconds"] == 2250 and payload["build_timeout_minutes"] == 31
            assert payload["timeout_seconds"] == "1650"
            self.requests.append(payload)
        return dict(executionArn="arn:aws:states:execution:" + name)

    def engine(self, payload):
        trigger = payload["trigger_id"]
        assert payload["s3_package_uri"] == f"s3://packaging/{trigger}.zip"
        assert payload["done_endpoint"] == f"s3://results/{trigger}/done"
        assert json.loads(base64.b64decode(payload["commands_b64"])) == ["python3 -E -s runner.py"]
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
            assert stopped.value.code == 0, out.getvalue()
        result = dict(
            trigger_id=trigger,
            status="succeeded",
            steps=[
                dict(
                    step_name="step-0",
                    duration_seconds=1,
                    status="succeeded",
                    exit_code=0,
                    output=out.getvalue(),
                )
            ],
        )
        self.s3.put_object(Bucket="results", Key=trigger + "/done", Body=json.dumps(result).encode())
        self.result = result

    def api(self, action="plan", **override):
        body = dict(
            trigger_id="demo",
            commit_hash=SHA,
            action=action,
            folder_mode="explicit",
            folders=[FOLDER],
            idempotency_key="idempotent-" + action,
        )
        body.update(override)
        return dict(
            routeKey="POST /runs",
            body=json.dumps(body),
            requestContext=dict(authorizer=dict(iam=dict(userArn=ROLE))),
        )

    def hook(self, text):
        self.comment_id += 1
        actor = dict(login="ci-service")
        raw = json.dumps(
            dict(
                action="created",
                repository=dict(full_name=self.settings["repo"]),
                issue=dict(number=7, pull_request={}),
                sender=actor,
                comment=dict(
                    id=self.comment_id,
                    user=actor,
                    body=text,
                    created_at=datetime.now(timezone.utc).isoformat(),
                ),
            )
        ).encode()
        signature = hmac.digest(b"s" * 32, raw, "sha256").hex()
        return dict(
            routeKey="POST /webhook",
            headers={"X-Hub-Signature-256": "sha256=" + signature, "X-GitHub-Event": "issue_comment"},
            isBase64Encoded=True,
            body=base64.b64encode(raw).decode(),
        )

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
    for key, value in dict(
        AWS_DEFAULT_REGION=REGION,
        REGISTRATION="secret",
        REGISTRY="runs",
        WORKFLOW="outer",
        PACKAGE_BUCKET="packaging",
        DONE_BUCKET="results",
        ENGINE_INIT="init",
        ENGINE_CODEBUILD_STATE_MACHINE_ARN="inner",
        OPENCI_CF_KMS_KEY="kms",
    ).items():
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


def test_gates(host):
    h = host
    h.run("cf plan pipeline demo")
    h.approved = False
    h.run("cf apply pipeline demo", "failed")
    h.approved = True
    h.settings["enable_apply"] = False
    h.run("cf apply pipeline demo", "failed")
    h.settings["enable_apply"] = True
    h.run("cf apply pipeline demo")
    token = h.token()
    h.run("cf destroy confirm " + token, "failed")
    h.data["parameters"] = {"Message": "different"}
    h.run("cf apply confirm " + token, "failed")
    h.data = DATA.copy()
    h.now += 610
    h.run("cf apply confirm " + token, "failed")
    assert not h.db.get("intent#" + token)["used"]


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
        dict(trigger_id="other"),
        dict(status="failed"),
        dict(error="leak"),
        dict(steps=[]),
        dict(steps=[dict(step, exit_code=1)]),
        dict(steps=[dict(step, output=step["output"] * 2)]),
        dict(steps=[dict(step, output=step["output"].replace(ACCOUNT, "111111111111"))]),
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
        h.run(f"cf {action} pipeline demo step 2", "failed")
        h.run(f"cf {action} pipeline demo step 1")
        h.run(f"cf {action} confirm " + h.token())
        assert first.called == terminal and second.called != terminal
        h.run(f"cf {action} pipeline demo step 2", "failed")
        h.now += 2
        h.run(command)
        h.run(f"cf {action} pipeline demo step 2")
        h.run(f"cf {action} confirm " + h.token())
        assert second.called == terminal


def test_partial_create_and_failed_engine(host):
    h = host
    h.run(h.api())
    marker = h.result["steps"][0]
    preview = marker["output"].splitlines()[0]
    raw = dict(
        h.result, status="failed", steps=[dict(marker, status="failed", output=preview, exit_code=1)]
    )
    assert transport.proof(h.row, raw) == dict(status="failed", stack_id=ARN, install_unconfirmed=True)
    assert transport.proof(h.row, dict(raw, steps=[], error="error")) == dict(status="failed")
    with pytest.raises(Failure):
        transport.proof(h.row, dict(raw, steps=[dict(raw["steps"][0], output=preview + "\n" + preview)]))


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
