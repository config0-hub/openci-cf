import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import boto3
import pytest
from botocore.stub import Stubber

from openci_cf.cli import main

ACCOUNT = "123456789012"
REGION = "us-east-1"
NAME = "example"
ROOT = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:"
ARN = ROOT + "stack/example/abc-123"
CHANGE = ROOT + "changeSet/test/def-123"
BODY = "Resources: {}"
NOW = datetime(2026, 1, 2, tzinfo=timezone.utc)
DATA = {
    "aws_account_id": ACCOUNT,
    "aws_default_region": REGION,
    "stack_name": NAME,
    "template_body": BODY,
    "parameters": {"Message": "private"},
    "output_keys": ["URL"],
    "capabilities": ["CAPABILITY_IAM"],
    "apply": {"allow": True},
    "destroy": {"allow": True},
}


@pytest.fixture
def aws(monkeypatch, tmp_path, capsys):
    clients = {
        s: boto3.client(s, region_name=REGION, aws_access_key_id="test", aws_secret_access_key="test")
        for s in ["cloudformation", "sts", "s3", "lambda"]
    }

    def client(service, region_name=REGION, **kwargs):
        assert region_name == REGION
        return clients[service]

    monkeypatch.setattr(boto3, "client", client)
    delays = []
    monkeypatch.setattr(time, "sleep", delays.append)
    db = tmp_path / "db"
    config = tmp_path / "config.json"
    config.write_text(json.dumps(DATA))
    monkeypatch.setenv("OPENCI_CF_DB", str(db))
    monkeypatch.setenv("OPENCI_CF_ENABLE_APPLY", ACCOUNT)

    def run(*args, ok=True):
        status = main([str(a) for a in args])
        out, err = capsys.readouterr()
        assert "private" not in out + err
        assert status == (0 if ok else 1), out + err
        return json.loads(out if ok else err)

    with (
        Stubber(clients["cloudformation"]) as cf,
        Stubber(clients["sts"]) as sts,
        Stubber(clients["s3"]) as s3,
        Stubber(clients["lambda"]) as fn,
    ):

        def caller(value=ACCOUNT):
            sts.add_response("get_caller_identity", {"Account": value}, {})

        yield SimpleNamespace(
            cf=cf,
            caller=caller,
            config=config,
            run=run,
            db=db,
            delays=delays,
            s3=s3,
            fn=fn,
            clients=clients,
        )
        for stub in (cf, sts, s3, fn):
            stub.assert_no_pending_responses()


def describe(aws, status="UPDATE_COMPLETE", arn=ARN, **extra):
    stack = {
        "StackId": arn,
        "StackName": NAME,
        "StackStatus": status,
        "CreationTime": NOW,
        "Outputs": [
            {"OutputKey": "URL", "OutputValue": "public"},
            {"OutputKey": "Secret", "OutputValue": "private"},
        ],
    }
    stack.update(extra)
    aws.cf.add_response("describe_stacks", {"Stacks": [stack]}, {"StackName": arn})


def missing(aws, name=NAME):
    aws.cf.add_client_error(
        "describe_stacks",
        "ValidationError",
        f"Stack with id {name} does not exist",
        expected_params={"StackName": name},
    )


def review(aws, mode="ok"):
    first = {
        "ChangeSetId": CHANGE,
        "StackId": ARN,
        "Status": "CREATE_COMPLETE",
        "ExecutionStatus": "AVAILABLE",
    }
    args = {"StackName": ARN, "ChangeSetName": CHANGE}
    if mode == "empty":
        first.update(Status="FAILED", StatusReason="No updates are to be performed.")
    elif mode == "wrong":
        first.update(StackId=ARN + "a")
    elif mode == "stale":
        first.update(ExecutionStatus="OBSOLETE")
    elif mode == "bad":
        first.update(Status="FAILED", StatusReason="private")
    else:
        first.update(
            Changes=[
                {
                    "Type": "Resource",
                    "ResourceChange": {
                        "Action": "Add",
                        "LogicalResourceId": "A",
                        "ResourceType": "AWS::S3::Bucket",
                    },
                }
            ],
            NextToken="next",
        )
    aws.cf.add_response("describe_change_set", first, args)
    if mode == "ok":
        args = dict(args, NextToken="next")
        second = {k: v for k, v in first.items() if k != "NextToken"}
        second["Changes"] = [
            {
                "Type": "Resource",
                "ResourceChange": {
                    "Action": "Modify",
                    "Replacement": "True",
                    "LogicalResourceId": "B",
                    "ResourceType": "AWS::S3::Bucket",
                },
            }
        ]
        aws.cf.add_response("describe_change_set", second, args)


def preview(aws, op="CREATE", mode="ok"):
    from botocore.stub import ANY

    aws.caller()
    if op == "CREATE":
        missing(aws)
    else:
        describe(aws)
    aws.cf.add_response("validate_template", {}, {"TemplateBody": BODY})
    aws.cf.add_response(
        "create_change_set",
        {"StackId": ARN, "Id": CHANGE},
        {
            "StackName": NAME if op == "CREATE" else ARN,
            "ChangeSetType": op,
            "ChangeSetName": ANY,
            "ClientToken": ANY,
            "TemplateBody": BODY,
            "Capabilities": ["CAPABILITY_IAM"],
            "Parameters": [{"ParameterKey": "Message", "ParameterValue": "private"}],
        },
    )
    review(aws, mode)


def execute(aws, status="CREATE_COMPLETE"):
    from botocore.stub import ANY

    tokens = []

    def capture(params, **kwargs):
        tokens.append(params["ClientRequestToken"])

    aws.clients["cloudformation"].meta.events.register(
        "before-parameter-build.cloudformation.ExecuteChangeSet", capture
    )
    aws.cf.add_response(
        "execute_change_set", {}, {"StackName": ARN, "ChangeSetName": CHANGE, "ClientRequestToken": ANY}
    )
    event = {
        "StackId": ARN,
        "StackName": NAME,
        "EventId": "e",
        "PhysicalResourceId": ARN,
        "ResourceType": "AWS::CloudFormation::Stack",
        "Timestamp": NOW,
        "ResourceStatus": "UPDATE_COMPLETE",
        "ClientRequestToken": "previous",
    }
    aws.cf.add_response("describe_stack_events", {"StackEvents": [event]}, {"StackName": ARN})
    current = dict(event, EventId="new", ResourceStatus=status)

    def correlate(parsed, **kwargs):
        if "StackEvents" in parsed and parsed["StackEvents"] == [current]:
            parsed["StackEvents"][0]["ClientRequestToken"] = tokens[-1]

    aws.clients["cloudformation"].meta.events.register(
        "after-call.cloudformation.DescribeStackEvents", correlate
    )
    aws.cf.add_response(
        "describe_stack_events", {"StackEvents": [], "NextToken": "more"}, {"StackName": ARN}
    )
    aws.cf.add_response(
        "describe_stack_events", {"StackEvents": [current]}, {"StackName": ARN, "NextToken": "more"}
    )
    if status in ("CREATE_COMPLETE", "UPDATE_COMPLETE"):
        describe(aws, status)
