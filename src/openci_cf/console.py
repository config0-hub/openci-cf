"""Read-only operator snapshots. Never open the CLI's writable Registry here."""

import json
import os
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from .engine import reconcile
from .hosted.registry import folder_key
from .hosted.report import RECONCILE, confirmation, dispatch_possible, ended

STATIC = Path(__file__).with_name("console_assets")
TYPES = {
    ".svg": "image/svg+xml",
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".woff2": "font/woff2",
}


def fields(source, names):
    return {k: source[k] for k in names.split() if isinstance(source.get(k), (str, int, Decimal))}


def advice(row):
    """Expose only the earlier PR's number, state and times."""
    found = row.get("unmerged")
    return {"unmerged": fields(found, "pr_number applied_at state checked_at")} if found else {}


def evidence(row):
    # Plans can contain nested structures. Do not forward inputs, output values,
    # diagnostic messages, intent records or opaque engine payloads.
    public = fields(row, "operation account region name stack_id change_set_id") | advice(row)
    plan = row.get("plan") or (row.get("approved") if row.get("action") in ("apply", "destroy") else {})
    if plan:
        public.update(fields(plan, "change_set_id"))
        public["before"] = fields(
            plan.get("before", {}),
            "StackStatus CreationTime LastUpdatedTime EnableTerminationProtection",
        )
        if isinstance(plan.get("no_change"), bool):
            public["no_change"] = plan["no_change"]
        for key in ("changes", "resources"):
            if key in plan:
                public[key] = []
                for item in plan[key]:
                    change = fields(
                        item,
                        "Action LogicalResourceId ResourceType ResourceStatus Replacement PolicyAction",
                    )
                    if isinstance(item.get("Scope"), list):
                        change["Scope"] = [s for s in item["Scope"] if isinstance(s, str)]
                    public[key].append(change)
    return public


def local_history(path):
    path = Path(path).expanduser().absolute()
    info = path.lstat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError("Journal must be private to its owner")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        for run_id, state, raw in db.execute("SELECT id,state,data FROM runs ORDER BY rowid DESC"):
            run = json.loads(raw)
            result = fields(run.get("result", {}), "status")
            metadata = fields(run, "created_at path")
            row = dict(
                evidence(run),
                run_id=run_id,
                status=state,
                created_at=metadata["created_at"],
                folder=metadata["path"],
                stack_status=result.get("status"),
                action="plan_destroy" if run["operation"] == "DELETE" else "plan",
            )
            if state in ("executing", "submitting") and run.get("error"):
                row["reconciliation"] = reconcile(run)
            yield row


def index_keys(table, trigger):
    query = {
        "IndexName": "repo_created",
        "KeyConditionExpression": "gsi1pk = :scope",
        "ExpressionAttributeValues": {":scope": "repo#" + trigger},
        "ProjectionExpression": "pk, sk",
        "ScanIndexForward": False,
    }
    while True:
        page = table.query(**query)
        for key in page["Items"]:
            if key["sk"] == "meta" and re.fullmatch(r"run#[a-f0-9]{64}", key["pk"]):
                yield key
        if not page.get("LastEvaluatedKey"):
            break
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def hosted_history(table_name, trigger):
    table = boto3.resource("dynamodb", region_name=os.getenv("AWS_REGION")).Table(table_name)
    for key in index_keys(table, trigger):
        run = table.get_item(Key=key, ConsistentRead=True).get("Item")
        if not run or run.get("trigger_id") != trigger or key["pk"] != "run#" + run["run_id"]:
            continue
        base = fields(
            run,
            "run_id repo_name action actor commit_hash ingress_source created_at updated_at status pipeline "
            "trigger_event requester skipped",
        )
        busy = run.get("busy")
        if busy:
            base.update(skipped="target_busy", busy_folder=busy["folder"], busy_run=busy["run_id"])
            base.update({"busy_" + k: v for k, v in fields(busy, "action pr_number").items()})
        notification = run.get("notification_target", {})
        if notification.get("type") == "github_pr":
            base.update(fields(notification, "pr_number"))
        folders = run.get("selection", run.get("folders", []))
        if run["action"] in ("apply", "destroy"):
            base["request_only"] = "confirm" not in run
            confirmed = confirmation(run)
            if confirmed == "accepted":
                base.update(fields(run, "source_run_id"))
            elif confirmed:
                base["confirmation"] = confirmed
            base.update(advice(run))
            # Requests have no jobs. Prepare saves the whole pipeline in execution
            # order (already reversed for destroy) before checking the selected step.
            checkpoint = run.get("checkpoint", {})
            if checkpoint:
                base.update(fields(checkpoint, "pipeline step_index step_count"))
                folders = [
                    name for step, name in enumerate(folders, 1) if step == checkpoint["step_index"]
                ]
            elif len(folders) > 1:
                folders = []
        folders = run.get("jobs") or folders
        if not folders:
            yield dict(base, folder="")
        for name in folders:
            target = dict(base, folder=name)
            if run.get("selection") and run.get("pipeline") and "request_only" not in base:
                # Selection keeps the order in which the steps can be confirmed.
                target.update(
                    step_index=run["selection"].index(name) + 1, step_count=len(run["selection"])
                )
            if len(folders) > 1:
                target["folder_key"] = folder_key(name).replace("folder#", ".")
            item = table.get_item(Key={"pk": key["pk"], "sk": folder_key(name)}, ConsistentRead=True)
            row = item.get("Item", {})
            if row.get("folder") == name and row.get("action", run["action"]) == run["action"]:
                target.update(evidence(row))
                target.update(fields(row, "execution_id submitted_at stack_status detection_id arn"))
                target["folder_status"] = fields(row, "status").get("status")
                if row.get("status") == "infrastructure_error" and dispatch_possible(row):
                    target["reconciliation"] = "Dispatch may be unresolved." + RECONCILE
                if "confirm" in run and row.get("status") in ("failed", "infrastructure_error"):
                    # The reason stays private. Only these two facts about the change leave the registry.
                    if ended(row):
                        target["ended_status"] = ended(row)
                    elif not dispatch_possible(row):
                        target["not_started"] = True
                if run["action"] == "drift" and row.get("status") == "succeeded":
                    detected = row.get("drift_detected")
                    expected = "DRIFTED" if detected else "IN_SYNC"
                    if isinstance(detected, bool) and row.get("stack_status", expected) == expected:
                        target["drift_detected"] = detected
            yield target


def snapshot(table, trigger, path):
    try:
        history = hosted_history(table, trigger) if table else local_history(path)
        return 200, {
            "runs": list(history),
            "source": "DynamoDB" if table else "SQLite",
            "at": int(time()),
        }
    except FileNotFoundError:
        message = (
            "Journal not found. Retry checks the same path. "
            "Restart with the correct path using openci-cf --db PATH console --local "
            "or omit --db to use OPENCI_CF_DB or the default journal."
        )
    except (PermissionError, sqlite3.Error):
        message = "Cannot read journal. Check the file, ownership and private permissions."
    except ClientError as error:
        if error.response["Error"]["Code"] == "ResourceNotFoundException":
            message = "Registry table or repo_created index not found. Check table and region."
        else:
            message = "Registry read failed. Check AWS credentials and Query and GetItem permissions."
    except BotoCoreError:
        message = "Cannot connect to DynamoDB. Check AWS credentials, region and network."
    except (KeyError, TypeError, ValueError, AttributeError):
        message = "Cannot read the run records. Check the registry format."
    return 503, {"error": message}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Request URLs are never logged.
        return

    def do_GET(self):
        host = f"127.0.0.1:{self.server.server_port}"
        if (
            self.headers.get("Host") != host
            or self.headers.get("Origin", "http://" + host) != "http://" + host
            or self.headers.get("Sec-Fetch-Site", "none") not in ("none", "same-origin")
        ):
            self.send_error(403)
            return
        if self.path == "/api/history":
            code, body = snapshot(*self.server.source)
            self.reply(code, "application/json", json.dumps(body, default=int).encode())
        elif self.path in self.server.assets:
            asset = self.server.assets[self.path]
            self.reply(200, TYPES[asset.suffix], asset.read_bytes())
        else:
            self.send_error(404)

    def reply(self, code, mime, body):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)


def serve(args, parser):
    table = os.getenv("OPENCI_REGISTRY_TABLE")
    trigger = os.getenv("OPENCI_TRIGGER_ID")
    if args.local:
        table = trigger = None
    elif not table or not trigger:
        parser.error("Set OPENCI_REGISTRY_TABLE and OPENCI_TRIGGER_ID or use console --local")
    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.source = table, trigger, args.db
        server.assets = {"/" + p.name: p for p in STATIC.iterdir() if p.suffix in TYPES}
        server.assets["/"] = STATIC / "index.html"
        print(f"OpenCI CloudFormation at http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
