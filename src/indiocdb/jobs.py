# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Long work as rows of the database, and the worker that does it (section 10.4).

The worker starts a process of its own for each job: at most one per site, and one for embedding and
summarizing.  It ends when nothing is queued.  A job run by the CLI in the foreground is a row too, so
every interface sees it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import Cancelled, IndiocdbError, UsageError, db
from .config import Config
from .query.dates import now_iso, utc_iso
from .work import NeedsConfirmation, Work

KINDS = ("fetch", "get", "drop", "index", "extract", "embed", "summarize", "match", "taxa")
#: Finished jobs are forgotten after this long.
KEEP = timedelta(days=30)


@dataclass
class Job:
    job_id: int
    kind: str
    site: str | None
    args: dict
    state: str
    message: str
    done: int | None
    total: int | None
    result: str
    error: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    pid: int | None = None

    @property
    def active(self) -> bool:
        return self.state in ("queued", "running")

    @property
    def what(self) -> str:
        """The job, for people."""
        a = self.args
        told = a.get("selector") or a.get("query") or a.get("what") or ", ".join(a.get("uris", ())) or ""
        days = "" if not (a.get("since") or a.get("until")) else f" {a.get('since') or ''}..{a.get('until') or ''}"
        return " ".join(filter(None, (self.kind, self.site, told + days))).strip()

    def json(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def _job(r: sqlite3.Row) -> Job:
    progress = json.loads(r["progress"]) if r["progress"] else {}
    return Job(r["job_id"], r["kind"], r["site"], json.loads(r["args"]), r["state"], progress.get("message", ""),
               progress.get("done"), progress.get("total"), progress.get("result", ""), r["error"], r["created_at"],
               r["started_at"], r["finished_at"], r["pid"])


_SELECT = "SELECT j.*, s.name AS site FROM job j LEFT JOIN site s USING (site_id) "


def every(conn: sqlite3.Connection, limit: int = 50, active: bool = False) -> list[Job]:
    reap(conn)
    where = "WHERE j.state IN ('queued', 'running') " if active else ""
    return [_job(r) for r in conn.execute(_SELECT + where + "ORDER BY j.job_id DESC LIMIT ?", (limit,))]


def get(conn: sqlite3.Connection, job_id: int) -> Job:
    row = conn.execute(_SELECT + "WHERE j.job_id = ?", (job_id,)).fetchone()
    if row is None:
        raise UsageError(f"no job {job_id}")
    return _job(row)


def alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a child that ended and was not waited for
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii", errors="replace")
        return stat.rpartition(")")[2].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def reap(conn: sqlite3.Connection) -> None:
    """A running job whose process is gone has failed; every stage can be repeated safely."""
    for r in conn.execute("SELECT job_id, pid FROM job WHERE state = 'running'").fetchall():
        if not alive(r["pid"]):
            with db.transaction(conn):
                conn.execute("UPDATE job SET state = 'failed', error = 'its process ended', finished_at = ? "
                             "WHERE job_id = ? AND state = 'running'", (now_iso(), r["job_id"]))


def add(conn: sqlite3.Connection, kind: str, site_id: int | None, args: dict, state: str = "queued") -> int:
    """Put a job in the queue; the same work queued already is not queued twice."""
    text = json.dumps(args, sort_keys=True)
    dedupe = f"{kind} {site_id or ''} {text}"
    with db.transaction(conn):
        old = conn.execute("SELECT job_id FROM job WHERE dedupe = ? AND state = 'queued'", (dedupe,)).fetchone()
        if old and state == "queued":
            return old[0]
        conn.execute("DELETE FROM job WHERE finished_at < ?", (utc_iso(datetime.now(UTC) - KEEP),))
        running = state == "running"
        return conn.execute(
            "INSERT INTO job (kind, site_id, args, dedupe, state, pid, created_at, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, site_id, text, dedupe, state, os.getpid() if running else None, now_iso(),
             now_iso() if running else None)).lastrowid


def cancel(conn: sqlite3.Connection, job_id: int) -> None:
    """Take a job off the queue, or have a running one stop after its present batch."""
    get(conn, job_id)
    with db.transaction(conn):
        conn.execute("UPDATE job SET state = 'cancelled', finished_at = ? WHERE job_id = ? "
                     "AND state IN ('queued', 'running')", (now_iso(), job_id))


# -- running one ---------------------------------------------------------------------------------


def run(conn: sqlite3.Connection, config: Config, job_id: int, perform: Callable[[Work, str, dict], str],
        tell: Callable | None = None, agree: Callable | None = None) -> str:
    """Do a job that is marked as running, keeping its row up to date; what it came to."""
    job = get(conn, job_id)
    last = [0.0]

    def say(message: str, done: int | None = None, total: int | None = None) -> None:
        if tell:
            tell(message, done, total)
        if time.monotonic() - last[0] < 0.5 or conn.in_transaction:
            return
        last[0] = time.monotonic()
        progress = json.dumps({"message": message, "done": done, "total": total})
        conn.execute("UPDATE job SET progress = ? WHERE job_id = ?", (progress, job_id))

    def check() -> None:
        row = conn.execute("SELECT state FROM job WHERE job_id = ?", (job_id,)).fetchone()
        if row is None or row[0] == "cancelled":
            raise Cancelled

    def finish(state: str, result: str = "", error: str | None = None) -> None:
        with db.transaction(conn):
            conn.execute("UPDATE job SET state = ?, progress = ?, error = ?, finished_at = ? WHERE job_id = ? "
                         "AND state = 'running'",
                         (state, json.dumps({"result": result}), error, now_iso(), job_id))

    work = Work(conn, config, say, check, agree)
    try:
        result = perform(work, job.kind, {**job.args, "site": job.site})
    except Cancelled:
        finish("cancelled")
        raise
    except NeedsConfirmation as exc:
        finish("failed", error=str(exc))
        raise
    except IndiocdbError as exc:
        finish("failed", error=str(exc))
        raise
    except KeyboardInterrupt:
        finish("cancelled")
        raise
    except BaseException as exc:
        finish("failed", error=f"{type(exc).__name__}: {exc}")
        raise
    if work.warnings:
        result = "\n".join([result, *work.warnings])
    finish("done", result)
    return result


# -- the worker --------------------------------------------------------------------------------------


def _slot(row: sqlite3.Row) -> str:
    if row["kind"] in ("embed", "summarize"):
        return "models"
    return f"site {row['site_id']}" if row["site_id"] else "local"


def claim(conn: sqlite3.Connection) -> int | None:
    """Mark the first queued job whose slot is free as running, for this process."""
    with db.transaction(conn):
        busy = {_slot(r) for r in conn.execute("SELECT * FROM job WHERE state = 'running'")}
        for r in conn.execute("SELECT * FROM job WHERE state = 'queued' ORDER BY job_id"):
            if _slot(r) not in busy:
                conn.execute("UPDATE job SET state = 'running', pid = ?, started_at = ? WHERE job_id = ?",
                             (os.getpid(), now_iso(), r["job_id"]))
                return r["job_id"]
    return None


def _log(config: Config) -> Path:
    return db.private_dir(config.cache / "logs") / "worker.log"


def _command(config: Config, *args: str) -> tuple[list[str], dict]:
    return [sys.executable, "-m", "indiocdb", *args], {**os.environ, "INDIOCDB_CONFIG": str(config.path)}


def start_worker(config: Config) -> None:
    """Start a worker, detached from this process, unless one is there (which its lock tells)."""
    argv, env = _command(config, "worker")
    with open(_log(config), "ab") as log:
        subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                         cwd="/")


@contextlib.contextmanager
def _only_worker(config: Config):
    db.private_dir(config.data)
    with open(config.data / "worker.lock", "w", encoding="ascii") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def worker(config: Config, pause: float = 0.3) -> int:
    """Do what is queued, until nothing is; how many jobs were done.  At once back if a worker is there."""
    conn = db.connect(config.database)
    children: dict[int, subprocess.Popen] = {}
    count = 0
    while True:
        with _only_worker(config) as mine:
            if not mine:
                return 0
            idle = 0
            while children or idle < 3:
                for job_id, child in list(children.items()):
                    if child.poll() is not None:
                        del children[job_id]
                        count += 1
                reap(conn)
                job_id = claim(conn)
                if job_id is None:
                    idle += 1
                    time.sleep(pause)
                    continue
                idle = 0
                argv, env = _command(config, "worker", "--job", str(job_id))
                child = children[job_id] = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL)
                conn.execute("UPDATE job SET pid = ? WHERE job_id = ? AND state = 'running'", (child.pid, job_id))
        # one queued just now, by someone who found the lock still held, would wait for ever
        if not conn.execute("SELECT 1 FROM job WHERE state = 'queued'").fetchone():
            conn.close()
            return count
