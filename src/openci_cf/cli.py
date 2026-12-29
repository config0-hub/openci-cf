"""Local operator CLI. Confirmation and the engine worker share the same target logic."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path

import yaml

from . import cloudformation as cf
from . import config, engine
from .registry import Registry


def target(run):
    stack = cf.Stack(
        run["account"],
        run["region"],
        run["name"],
        run.get("stack_id"),
        time.time() + run["timeout"],
        run["run_id"],
        run["operation"],
    )
    stack.connect()
    return stack


def prepare(store, cfg, action, destroy, prior, run_id, pipeline):
    arn = store.arn(cfg)
    operation = "DELETE" if destroy else ("UPDATE" if arn else "CREATE")
    if action != "plan":
        operation = action.upper()
    run = {k: v for k, v in cfg.items() if k != "inputs"}
    run.update(
        run_id=run_id,
        **pipeline,
        created_at=int(time.time()),
        stack_id=arn,
        operation=operation,
        verb="destroy" if destroy else "apply",
    )
    if action != "plan":
        stack = target(run)
        if action == "drift":
            stack.drift()
        else:
            current = stack.describe()
            if current["StackStatus"] in cf.STABLE:
                stack.outputs(current, cfg["keys"], cf.STABLE)
            else:
                stack.result.update(status=current["StackStatus"], success=True)
            stack.result.update(snapshot=cf.snapshot(current))
        return stack.result

    def record(evidence):
        run.update(stack_id=evidence["stack_id"], change_set_id=evidence["change_set_id"])
        store.save(run, "planning")

    store.begin(run, prior)
    try:
        stack = target(run)
        if destroy:
            run["plan"] = stack.inventory(stack.describe())
        elif arn and (before := stack.describe())["StackStatus"] == "REVIEW_IN_PROGRESS":
            # A pending CREATE already reserved the name. Reuse only our recorded
            # change set and only for exactly the same inputs.
            change = store.pending_create(run)
            run.update(operation="CREATE", change_set_id=change)
            stack.operation = "CREATE"
            run["plan"] = dict(
                stack.review(change),
                stack_id=arn,
                change_set_id=change,
                before={"StackStatus": "NOT_FOUND"},
            )
        else:
            run["plan"] = stack.preview(*cfg["inputs"], record, before if arn else None)
        store.save(run, "planned" if pipeline else "ready")
        return run
    except (Exception, KeyboardInterrupt) as exc:
        run["error"] = cf.diagnostic(exc)
        store.save(run, "failed")
        raise cf.Failure(f"Plan {run['run_id']} failed: {run['error']}") from exc


def mutate(store, args):
    confirm = args.value == "confirm"
    cf.require(confirm == bool(args.token), "Supply a plan ID or confirm TOKEN")
    cf.require(confirm or not args.engine, "Use --engine on confirmation")
    value = args.token if confirm else args.value
    if value == "-":
        value = sys.stdin.readline().strip()

    def check(run):
        if args.engine:
            engine.validate_timeout(run["timeout"])
        cf.require(
            run["account"] in os.getenv("OPENCI_CF_ENABLE_APPLY", "").split(","),
            "Account mutations disabled",
        )
        if run.get("pipeline"):
            cf.require(
                hashlib.sha256(Path(run["pipeline"]).read_bytes()).hexdigest() == run["pipeline_pin"],
                "Pipeline changed",
            )
        latest = config.load(Path(run["path"]), args.action == "apply")
        cf.require(
            latest[args.action] and latest["pin"] == run["pin"], "Folder gate closed or inputs changed"
        )
        cf.require(store.arn(latest) == run["stack_id"], "Recorded ARN changed")

    run = store.approval(args.action, value, confirm, check, args.engine)
    if not confirm:
        return run
    stack = None
    try:
        time.sleep(60 if args.action == "destroy" else 15)
        store.after_grace(run, check, args.engine)
        if args.engine:
            return engine.submit(store, run)
        stack = target(run)
        status = stack.recheck(run["plan"])
        if args.action == "destroy":
            stack.delete(status)
        else:
            stack.execute(run["plan"], run["keys"])
        run["result"] = stack.result
        store.save(run, "succeeded")
        return run
    except (Exception, KeyboardInterrupt) as exc:
        run["error"] = cf.diagnostic(exc)
        if stack and stack.mutation_pending:
            store.save(run, "executing")
            raise cf.Failure(engine.reconcile(run)) from exc
        # Once invoke may have happened, keep the same trigger for collection.
        pending = run.get("state") == "submitting" and not isinstance(exc, engine.ResourceRefused)
        store.save(run, "submitting" if pending else "failed")
        raise cf.Failure(f"Run {run['run_id']}: {run['error']}") from exc


def dispatch(store, args):
    if args.action == "history":
        return store.history()
    if args.action == "abandon":
        return store.abandon(args.run_id)
    if args.action == "show":
        return store.get(args.run_id)
    if args.action == "collect":
        return engine.collect(store, store.get(args.run_id))
    if args.action in ("apply", "destroy"):
        return mutate(store, args)
    destroy = getattr(args, "destroy", False)
    pipeline = {}
    if args.pipeline and args.action == "plan":
        path = Path(args.pipeline).resolve()
        pipeline = {"pipeline": str(path), "pipeline_pin": hashlib.sha256(path.read_bytes()).hexdigest()}
    paths = config.folders(args.paths, args.pipeline, destroy)
    configs = [config.load(path, args.action == "plan" and not destroy) for path in paths]
    cf.require(len({c["identity"] for c in configs}) == len(paths), "Duplicate stack")
    results = []
    ids = [str(uuid.uuid4()) for _ in configs]
    for i, cfg in enumerate(configs):
        if pipeline:
            pipeline["remaining"] = ids[i + 1 :]
        prior = results[-1]["run_id"] if args.pipeline and results and args.action == "plan" else None
        results.append(prepare(store, cfg, args.action, destroy, prior, ids[i], pipeline))
    if pipeline:
        store.publish_pipeline(results)
    return results[0] if len(results) == 1 else results


def main(argv=None):
    parser = argparse.ArgumentParser(prog="openci-cf")
    parser.add_argument(
        "--db", default=os.getenv("OPENCI_CF_DB", "~/.local/state/openci-cf/runs.sqlite")
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "report", "drift"):
        p = commands.add_parser(action)
        p.add_argument("paths", nargs="*")
        p.add_argument("--pipeline")
        if action == "plan":
            p.add_argument("--destroy", action="store_true")
    for action in ("apply", "destroy"):
        p = commands.add_parser(action)
        p.add_argument("value", metavar="RUN_ID_OR_CONFIRM")
        p.add_argument("token", nargs="?", help="use - to read from stdin")
        p.add_argument("--engine", action="store_true", help="submit confirmed work to CodeBuild")
    commands.add_parser("history")
    commands.add_parser(
        "abandon", help="close a local run after verifying work has stopped, without changing AWS"
    ).add_argument("run_id")
    for action in ("show", "collect"):
        commands.add_parser(action).add_argument("run_id")
    console = commands.add_parser("console", help="serve read-only CloudFormation history on loopback")
    console.add_argument("--local", action="store_true", help="read the existing SQLite journal")
    console.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)
    if args.action == "console":
        from .console import serve

        return serve(args, parser)
    try:
        store = Registry(args.db)
        try:
            with store.lease(args.action == "abandon"):
                result = dispatch(store, args)
        finally:
            store.db.close()
        print(json.dumps(result, indent=2))
        return 0
    except cf.WORKER_ERRORS + (sqlite3.Error, subprocess.SubprocessError, yaml.YAMLError) as exc:
        print(json.dumps({"error": cf.diagnostic(exc)}), file=sys.stderr)
        return 1
