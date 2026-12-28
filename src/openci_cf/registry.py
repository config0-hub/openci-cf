"""Single-host journal. Only this trusted database supplies executable plans."""

import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

from .cloudformation import Failure, require


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Registry:
    def __init__(self, path):
        path = Path(path).expanduser()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        require(
            path.stat().st_mode & 0o077 == 0 and path.stat().st_uid == os.getuid(),
            "Registry must be private to its owner",
        )
        self.path = path
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
              id TEXT PRIMARY KEY, target TEXT, state TEXT, data TEXT,
              token TEXT UNIQUE, expires INTEGER, prior TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active ON runs(target)
                WHERE state IN ('planning','executing','submitting','submitted');
            CREATE TABLE IF NOT EXISTS stacks (target TEXT PRIMARY KEY, arn TEXT);
        """)

    def lease(self, exclusive):
        # Shared across normal CLI invocations. Manual recovery must not race
        # even a local process still in its post-confirmation grace period.
        handle = self.path.open("rb")
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            handle.close()
            raise Failure("Registry busy during manual recovery") from exc
        return handle

    def abandon(self, run_id):
        with self.db:
            changed = self.db.execute(
                """UPDATE runs SET state='abandoned',token=NULL WHERE id=?
                   AND state IN ('planning','planned','ready','executing','submitting','submitted')""",
                (run_id,),
            )
            require(changed.rowcount, "No open run to abandon")
        return self.get(run_id)

    def arn(self, cfg):
        row = self.db.execute("SELECT arn FROM stacks WHERE target=?", (cfg["identity"],)).fetchone()
        if row and cfg["arn"]:
            require(row[0] == cfg["arn"], "Recorded ARN conflicts with local identity")
        return row[0] if row else cfg["arn"]

    def get(self, run_id):
        row = self.db.execute("SELECT data,state FROM runs WHERE id=?", (run_id,)).fetchone()
        require(row, "Unknown run")
        return dict(json.loads(row[0]), state=row[1])

    def history(self):
        return [
            {"run_id": r, "target": t, "state": s}
            for r, t, s in self.db.execute(
                "SELECT id,target,state FROM runs ORDER BY rowid DESC LIMIT 100"
            )
        ]

    def pending_create(self, run):
        rows = self.db.execute(
            "SELECT data FROM runs WHERE target=? ORDER BY rowid DESC", (run["identity"],)
        )
        for row in rows:
            old = json.loads(row[0])
            if (
                old["operation"] == "CREATE"
                and old.get("stack_id") == run["stack_id"]
                and old.get("artifact_pin") == run["artifact_pin"]
                and old.get("change_set_id")
            ):
                return old["change_set_id"]
        raise Failure("Pending CREATE has no matching recorded change set for these inputs")

    def begin(self, run, prior):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            require(self.arn(run) == run["stack_id"], "Recorded ARN changed")
            active = self.db.execute(
                "SELECT id FROM runs WHERE target=? AND state IN ('planning','executing','submitting','submitted')",
                (run["identity"],),
            ).fetchone()
            if active:
                raise Failure(f"Target busy in run {active[0]}")
            self.db.execute(
                "INSERT INTO runs(id,target,state,data,prior) VALUES(?,?,?,?,?)",
                (run["run_id"], run["identity"], "planning", json.dumps(run), prior),
            )
            self.db.execute(
                "UPDATE runs SET state='superseded',token=NULL WHERE target=? AND state IN ('ready','planned')",
                (run["identity"],),
            )

    def save(self, run, state):
        with self.db:
            run["state"] = state
            changed = self.db.execute(
                """UPDATE runs SET state=?,data=? WHERE id=?
                   AND state IN ('planning','executing','submitting','submitted')""",
                (state, json.dumps(run), run["run_id"]),
            )
            require(changed.rowcount, "Run already closed")
            if (run["operation"] == "CREATE" and run.get("stack_id")) or (
                run["operation"] == "UPDATE" and state == "succeeded"
            ):
                # UPDATE can start with an explicit ARN and an empty journal.
                # Verify any existing binding in the same transaction as the result.
                self.db.execute(
                    "INSERT OR IGNORE INTO stacks VALUES(?,?)", (run["identity"], run["stack_id"])
                )
                require(self.arn(run) == run["stack_id"], "Recorded ARN changed")
            if run["operation"] == "DELETE" and state == "succeeded":
                self.db.execute(
                    "DELETE FROM stacks WHERE target=? AND arn=?", (run["identity"], run["stack_id"])
                )

    def publish_pipeline(self, runs):
        with self.db:
            for run in runs:
                row = self.db.execute(
                    "UPDATE runs SET state='ready' WHERE id=? AND state='planned'", (run["run_id"],)
                )
                require(row.rowcount == 1, "Pipeline superseded")
                run["state"] = "ready"

    def _check_checkpoints(self, run):
        (prior,) = self.db.execute("SELECT prior FROM runs WHERE id=?", (run["run_id"],)).fetchone()
        require(not prior or self.get(prior)["state"] == "succeeded", "Previous checkpoint incomplete")
        if run.get("pipeline"):
            for later in run["remaining"]:
                require(self.get(later)["state"] == "ready", "Later checkpoint superseded")

    def after_grace(self, run, check, remote):
        # Other folders can be replanned while this run is paused.
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            current = self.get(run["run_id"])
            expected = "submitting" if remote else "executing"
            require(current["state"] == expected, "Confirmation no longer active")
            self._check_checkpoints(current)
            check(current)

    def approval(self, verb, value, confirm, check, remote):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if confirm:
                row = self.db.execute(
                    "SELECT id FROM runs WHERE token=? AND expires>?", (digest(value), time.time())
                ).fetchone()
                require(row, "Invalid, expired or consumed confirmation")
                value = row[0]
            run = self.get(value)
            require(run["state"] == "ready" and run["verb"] == verb, "No matching ready plan")
            self._check_checkpoints(run)
            check(run)
            if not confirm:
                token = secrets.token_hex(32)
                expires = int(time.time()) + 600
                self.db.execute(
                    "UPDATE runs SET token=?,expires=? WHERE id=?", (digest(token), expires, value)
                )
                return {"run_id": value, "confirm": token, "expires": expires, "plan": run["plan"]}
            self.db.execute(
                "UPDATE runs SET token=NULL,state=? WHERE id=?",
                ("submitting" if remote else "executing", value),
            )
            return run
