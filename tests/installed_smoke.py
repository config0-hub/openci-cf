"""Drive the installed wheel across processes using only loopback AWS Query endpoints."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs

ACCOUNT = "123456789012"
NAME = "openci-cf-example"
BASE = f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:"
ARN = BASE + f"stack/{NAME}/abc-123"
CHANGE = BASE + "changeSet/preview/abc-123"
EXAMPLE = Path(__file__).resolve().parents[1] / "examples/demo"


class Query(BaseHTTPRequestHandler):
    def do_POST(self):
        request = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        assert self.headers["Authorization"].startswith("AWS4-HMAC-SHA256")
        (action,) = request["Action"]
        self.server.actions.append(action)
        if action == "GetCallerIdentity":
            fields = f"<Account>{ACCOUNT}</Account>"
        elif action == "DescribeStacks":
            if request["StackName"] == [NAME]:
                self.reply(
                    400,
                    f"<ErrorResponse><Error><Code>ValidationError</Code>"
                    f"<Message>Stack with id {NAME} does not exist</Message></Error></ErrorResponse>",
                )
                return
            assert request["StackName"] == [ARN]
            status = "CREATE_COMPLETE" if self.server.token else "REVIEW_IN_PROGRESS"
            fields = (
                f"<Stacks><member><StackName>{NAME}</StackName><StackId>{ARN}</StackId>"
                f"<StackStatus>{status}</StackStatus><CreationTime>2026-01-01T00:00:00Z</CreationTime>"
                "<Outputs><member><OutputKey>ParameterName</OutputKey><OutputValue>param</OutputValue>"
                "</member></Outputs></member></Stacks>"
            )
        elif action == "ValidateTemplate":
            assert "!Ref Message" in request["TemplateBody"][0]
            fields = ""
        elif action == "CreateChangeSet":
            assert request["ChangeSetType"] == ["CREATE"]
            assert request["Parameters.member.1.ParameterValue"] == ["hello"]
            fields = f"<Id>{CHANGE}</Id><StackId>{ARN}</StackId>"
        elif action == "DescribeChangeSet":
            assert request["ChangeSetName"] == [CHANGE]
            fields = (
                f"<ChangeSetId>{CHANGE}</ChangeSetId><StackId>{ARN}</StackId>"
                "<Status>CREATE_COMPLETE</Status><ExecutionStatus>AVAILABLE</ExecutionStatus>"
                "<Changes><member><ResourceChange><Action>Add</Action><LogicalResourceId>Greeting</LogicalResourceId>"
                "<ResourceType>AWS::SSM::Parameter</ResourceType></ResourceChange></member></Changes>"
            )
        elif action == "ExecuteChangeSet":
            assert request["ChangeSetName"] == [CHANGE] and request["StackName"] == [ARN]
            (self.server.token,) = request["ClientRequestToken"]
            fields = ""
        elif action == "DescribeStackEvents":
            fields = (
                f"<StackEvents><member><StackId>{ARN}</StackId><PhysicalResourceId>{ARN}</PhysicalResourceId>"
                f"<ClientRequestToken>{self.server.token}</ClientRequestToken>"
                "<ResourceType>AWS::CloudFormation::Stack</ResourceType>"
                "<ResourceStatus>CREATE_COMPLETE</ResourceStatus></member></StackEvents>"
            )
        else:
            raise AssertionError(action)
        self.reply(
            200, f"<{action}Response><{action}Result>{fields}</{action}Result></{action}Response>"
        )

    def reply(self, code, response):
        self.send_response(code)
        self.send_header("Content-Type", "text/xml")
        self.end_headers()
        self.wfile.write(response.encode())


def smoke():
    with HTTPServer(("127.0.0.1", 0), Query) as server:
        server.token = None
        server.actions = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        env = {
            "PATH": os.environ["PATH"],
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "test",
            "AWS_CONFIG_FILE": "/dev/null",
            "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_MAX_ATTEMPTS": "1",
            "AWS_ENDPOINT_URL": endpoint,
            "OPENCI_CF_DB": str(Path.cwd() / "smoke.sqlite"),
            "OPENCI_CF_ENABLE_APPLY": ACCOUNT,
        }

        def run(*args, token=None):
            result = subprocess.run(
                ["openci-cf", *args],
                input=token,
                check=False,
                env=env,
                text=True,
                capture_output=True,
                timeout=45,
            )
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

        plan = run("plan", EXAMPLE)
        assert plan["plan"]["changes"][0]["LogicalResourceId"] == "Greeting"
        approval = run("apply", plan["run_id"])
        assert "ExecuteChangeSet" not in server.actions
        result = run("apply", "confirm", "-", token=approval["confirm"])
        assert result["result"]["outputs"] == {"ParameterName": "param"}
        assert server.actions.count("ExecuteChangeSet") == 1
        assert run("show", plan["run_id"])["state"] == "succeeded"
        server.shutdown()


if __name__ == "__main__":
    smoke()
