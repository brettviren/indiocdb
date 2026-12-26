# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The log of what was asked of the sites, and what follows from it (sections 4.4 and 4.5)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta

from .config import SiteConfig
from .db import marks, transaction
from .query.dates import Range, now_iso, parse_iso
from .selector import TAXON, Selector

#: Selectors of a DocDB site that ask for something other than documents.
_NOT_DOCUMENTS = ("calendar", "authors")


def add(conn: sqlite3.Connection, site_id: int, selector: str, days: Range = (None, None), depth: str = "full",
        state: str = "ok", found: int | None = None, error: str | None = None, asked_at: str | None = None) -> None:
    first, last = (d.isoformat() if d else None for d in days)
    with transaction(conn):
        if selector.startswith(("event:", "doc:")) and state == "ok":  # one per record is enough
            conn.execute("DELETE FROM coverage WHERE site_id = ? AND selector = ? AND state = 'ok'",
                         (site_id, selector))
        conn.execute("INSERT INTO coverage (site_id, selector, first_day, last_day, depth, state, asked_at, found, "
                     "error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (site_id, selector, first, last, depth, state, asked_at or now_iso(), found, error))


def broader(conn: sqlite3.Connection, site_id: int, backend: str, selector: Selector) -> list[str]:
    """The selector and those that include all it selects."""
    out = [str(selector)]
    if kind := TAXON.get(selector.kind):
        out += [f"{selector.kind}:{r[0]}" for r in conn.execute(
            "SELECT a.native_id FROM taxon t JOIN taxon_closure c ON c.descendant = t.taxon_id "
            "JOIN taxon a ON a.taxon_id = c.ancestor WHERE t.site_id = ? AND t.kind = ? AND t.native_id = ? "
            "AND c.hops > 0 ORDER BY c.hops", (site_id, kind, str(selector.number)))]
    if backend == "docdb" and selector.kind not in _NOT_DOCUMENTS and selector.kind != "changed":
        out.append("changed")
    return out


def covered(conn: sqlite3.Connection, site: SiteConfig, site_id: int, selector: Selector, days: Range,
            depth: str = "full", max_age: int | None = None, today: date | None = None) -> bool:
    """Whether what was asked before spans these days (and is young enough).

    DocDB's days are those of last change: asking says nothing of changes made later, so a row reaches
    no further than the day it was asked on, and days still to come are not wanted.
    """
    rows = conn.execute(
        f"SELECT first_day, last_day, asked_at FROM coverage WHERE site_id = ? AND state = 'ok' "
        f"AND selector IN ({marks(names := broader(conn, site_id, site.backend, selector))}) "
        + ("AND depth = 'full'" if depth == "full" else ""), (site_id, *names)).fetchall()
    now = datetime.now(UTC)
    if max_age is not None:
        rows = [r for r in rows if (now - parse_iso(r["asked_at"])).total_seconds() <= max_age]
    if not rows:
        return False
    if selector.kind in _NOT_DOCUMENTS or (selector.kind in ("event", "doc") and site.backend == "indico"):
        return True
    today = today or now.astimezone(site.zone).date()
    since, until = days
    if site.backend == "docdb":
        until = min(until, today) if until else today
        if since and since > until:
            return True
    spans = []
    for r in rows:
        first = date.fromisoformat(r["first_day"]) if r["first_day"] else date.min
        last = date.fromisoformat(r["last_day"]) if r["last_day"] else date.max
        if site.backend == "docdb":
            last = min(last, parse_iso(r["asked_at"]).astimezone(site.zone).date())
        spans.append((first, last))
    reach = (since or date.min)
    for first, last in sorted(spans):
        if first > reach:
            return False
        if last >= (until or date.max):
            return True
        if last >= reach:
            reach = last + timedelta(days=1)
    return False


def latest(conn: sqlite3.Connection, site_id: int, selectors: list[str], ok: bool = True) -> sqlite3.Row | None:
    """The last time any of these selectors was asked."""
    return conn.execute(
        f"SELECT * FROM coverage WHERE site_id = ? AND selector IN ({marks(selectors)}) "
        + ("AND state = 'ok' " if ok else "") + "ORDER BY asked_at DESC, coverage_id DESC LIMIT 1",
        (site_id, *selectors)).fetchone()
