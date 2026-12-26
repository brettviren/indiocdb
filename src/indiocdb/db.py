# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Connections, the schema and its migrations (sections 5 and 10.4)."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path

from . import IndiocdbError

HERE = Path(__file__).parent
#: ``PRAGMA user_version`` of the schema in schema.sql.
VERSION = 1
#: From a version to the next: SQL that takes a database there.
MIGRATIONS: dict[int, str] = {}

NETWORK_FS = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afs", "ceph", "lustre", "gpfs", "fuse.sshfs", "9p", "beegfs"}


def fs_type(path: Path) -> str:
    """The type of the filesystem a path is on, or '' if it can't be told."""
    path = path.resolve()
    best, kind = "", ""
    try:
        mounts = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for line in mounts:
        fields = line.split()
        if len(fields) < 3:
            continue
        point = fields[1].replace("\\040", " ")
        if (path == Path(point) or path.is_relative_to(point)) and len(point) >= len(best):
            best, kind = point, fields[2]
    return kind


def refuse_network(folder: Path) -> None:
    kind = fs_type(folder)
    if (kind in NETWORK_FS or kind.startswith("nfs")) and not os.environ.get("INDIOCDB_ALLOW_NETWORK_FS"):
        raise IndiocdbError(f"{folder} is on a network filesystem ({kind}), where SQLite is not safe; set "
                            "XDG_DATA_HOME to a local disk (INDIOCDB_ALLOW_NETWORK_FS=1 overrides)")


def private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def _open(path: Path) -> sqlite3.Connection:
    private_dir(path.parent)
    refuse_network(path.parent)
    if not path.exists():
        with contextlib.suppress(FileExistsError):
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    _wal(conn)
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _wal(conn: sqlite3.Connection, patience: float = 10.0) -> None:
    """Switch a new database to WAL.  SQLite doesn't wait for others doing the same, so this does."""
    end = time.monotonic() + patience
    while conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            if time.monotonic() > end:
                raise
            time.sleep(0.02)


def connect(path: Path) -> sqlite3.Connection:
    """The index, made or brought up to date if needed."""
    conn = _open(path)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version > VERSION:
        conn.close()
        raise IndiocdbError(f"{path} was written by a newer indiocdb (schema {version}, this one knows {VERSION})")
    if version < VERSION:
        with transaction(conn):
            version = conn.execute("PRAGMA user_version").fetchone()[0]  # another process may have been first
            if version == 0:
                _script(conn, (HERE / "schema.sql").read_text(encoding="utf-8"))
            else:
                for v in range(version, VERSION):
                    _script(conn, MIGRATIONS[v])
            conn.execute(f"PRAGMA user_version = {VERSION}")
    return conn


def _script(conn: sqlite3.Connection, sql: str) -> None:
    """Run a script within the open transaction (``executescript`` would commit it)."""
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""


@contextlib.contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """A write transaction; within another one, part of it."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def marks(items) -> str:
    """``?, ?, ?`` for a list of parameters."""
    return ", ".join("?" * len(items))


def batches(items: list, size: int = 500) -> Iterator[list]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def setting(conn: sqlite3.Connection, name: str, make) -> str:
    """A value kept in the database, made on first use."""
    row = conn.execute("SELECT value FROM setting WHERE name = ?", (name,)).fetchone()
    if row is None:
        with transaction(conn):
            conn.execute("INSERT OR IGNORE INTO setting VALUES (?, ?)", (name, make()))
        row = conn.execute("SELECT value FROM setting WHERE name = ?", (name,)).fetchone()
    return row[0]
