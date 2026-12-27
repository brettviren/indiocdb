# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Keeping texts in the index, split into units and chunks."""

from __future__ import annotations

import hashlib
import sqlite3

from ..db import transaction
from ..query.dates import now_iso
from .units import CHUNK_CHARS, Unit, chunks


def digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def facts(conn: sqlite3.Connection, record_id: int) -> tuple[str, str]:
    """The (title, people) every chunk of a record repeats."""
    title = conn.execute("SELECT title FROM record WHERE record_id = ?", (record_id,)).fetchone()[0]
    names = conn.execute("SELECT DISTINCT a.display_name FROM record_account ra JOIN account a USING (account_id) "
                         "WHERE ra.record_id = ? AND ra.role NOT IN ('creator', 'submitter') "
                         "ORDER BY ra.position", (record_id,)).fetchall()
    return title, ", ".join(n for n, in names)


def put(conn: sqlite3.Connection, record_id: int, source: str, units: list[Unit], *, tool: str, input_hash: str,
        file_id: int | None = None, fidelity: str = "exact", size: int = CHUNK_CHARS,
        made_at: str | None = None) -> bool:
    """Keep a text of a record (or of its file) in place of the one there; whether anything changed."""
    old = conn.execute("SELECT text_id, tool, input_hash FROM text WHERE record_id = ? AND coalesce(file_id, 0) = ? "
                       "AND source = ?", (record_id, file_id or 0, source)).fetchone()
    if old and (old["tool"], old["input_hash"]) == (tool, input_hash):
        return False
    title, people = facts(conn, record_id)
    with transaction(conn):
        if old:
            conn.execute("DELETE FROM text WHERE text_id = ?", (old["text_id"],))
        text_id = conn.execute(
            "INSERT INTO text (record_id, file_id, source, tool, input_hash, fidelity, made_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (record_id, file_id, source, tool, input_hash, fidelity, made_at or now_iso())).lastrowid
        for seq, u in enumerate(units):
            unit_id = conn.execute(
                "INSERT INTO unit (text_id, seq, kind, label, page, anchor, heading, body) VALUES (?,?,?,?,?,?,?,?)",
                (text_id, seq, u.kind, u.label, u.page, u.anchor, u.heading, u.body)).lastrowid
            conn.executemany(
                "INSERT INTO chunk (unit_id, seq, title, people, heading, body) VALUES (?, ?, ?, ?, ?, ?)",
                [(unit_id, i, title, people, u.heading or "", body) for i, body in enumerate(chunks(u.body, size))])
    return True


def remove(conn: sqlite3.Connection, record_id: int, source: str, file_id: int | None = None) -> None:
    conn.execute("DELETE FROM text WHERE record_id = ? AND coalesce(file_id, 0) = ? AND source = ?",
                 (record_id, file_id or 0, source))


def refresh_facts(conn: sqlite3.Connection, record_id: int) -> None:
    """Bring the title and people that a record's chunks repeat up to date."""
    title, people = facts(conn, record_id)
    stale = [r[0] for r in conn.execute(
        "SELECT DISTINCT t.text_id FROM text t JOIN unit u USING (text_id) JOIN chunk c USING (unit_id) "
        "WHERE t.record_id = ? AND (c.title <> ? OR c.people <> ?)", (record_id, title, people))]
    for text_id in stale:
        conn.execute("UPDATE chunk SET title = ?, people = ? WHERE unit_id IN "
                     "(SELECT unit_id FROM unit WHERE text_id = ?)", (title, people, text_id))
        conn.execute("DELETE FROM embedding WHERE text_id = ?", (text_id,))  # the title is part of what is embedded
