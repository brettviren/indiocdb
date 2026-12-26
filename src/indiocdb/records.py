# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Records as the interfaces show them, and the queries that list them (sections 7.1 and 7.3)."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import UsageError
from .config import Config
from .db import batches, marks
from .query.compile import SORTS, compile_query
from .query.parse import Node


@dataclass
class PersonRef:
    name: str
    role: str
    person_id: str | None


@dataclass
class FileItem:
    file_id: int
    name: str
    url: str
    #: Where its content is, or would be, on this machine; None for a link.
    path: str | None
    present: bool
    version: int | None = None
    description: str | None = None
    media_type: str | None = None
    size: int | None = None
    is_main: bool = False
    current: bool = True
    has_text: bool = False
    modified_at: str | None = None

    @property
    def local_path(self) -> str | None:
        return self.path if self.present else None

    def json(self) -> dict:
        return {"file_id": self.file_id, "name": self.name, "url": self.url, "local_path": self.local_path,
                "local_url": f"/file/{self.file_id}" if self.present else None, "link": self.path is None,
                **{k: v for k in ("version", "description", "media_type", "size", "modified_at")
                   if (v := getattr(self, k)) is not None}}


@dataclass
class Summary:
    text: str
    model: str


@dataclass
class RecordItem:
    record_id: int
    uri: str
    kind: str
    title: str
    url: str
    site: str
    label: str
    backend: str
    depth: str
    first_day: str | None
    last_day: str | None
    start_at: str | None
    end_at: str | None
    all_day: bool
    created_at: str | None
    modified_at: str | None
    seen_at: str
    location: str | None
    version: int | None
    doctype: str | None
    protected: bool | None  # None: the site doesn't say, which counts as protected
    gone_at: str | None
    parent: tuple[str, str] | None = None  # (URI, title)
    people: list[PersonRef] = field(default_factory=list)
    where: list[str] = field(default_factory=list)
    files: list[FileItem] = field(default_factory=list)
    summary: Summary | None = None
    abstract: str = ""

    def json(self) -> dict:
        when = {k: v for k in ("first_day", "last_day", "start_at", "end_at") if (v := getattr(self, k))}
        if self.all_day:
            when["all_day"] = True
        out = {
            "uri": self.uri, "kind": self.kind, "site": self.site, "title": self.title,
            "people": [{"name": p.name, "role": p.role, "person_id": p.person_id} for p in self.people],
            "when": when, "where": self.where, "url": self.url,
            "parent": {"uri": self.parent[0], "title": self.parent[1]} if self.parent else None,
            "protected": self.protected is not False, "depth": self.depth,
            "files": [f.json() for f in self.files if f.current]}
        for k in ("location", "version", "doctype", "created_at", "modified_at", "gone_at"):
            if (v := getattr(self, k)) is not None:
                out[k] = v
        if self.summary:
            out["summary"] = {"text": self.summary.text, "model": self.summary.model}
        return out


@dataclass
class Listing:
    query: str
    items: list[RecordItem]
    total: int
    notes: list[str]


def load(conn: sqlite3.Connection, ids: list[int]) -> list[RecordItem]:
    """Records by number, in the order given."""
    found: dict[int, RecordItem] = {}
    for some in batches(ids):
        found.update(_load(conn, some))
    return [found[i] for i in ids if i in found]


def _load(conn: sqlite3.Connection, ids: list[int]) -> dict[int, RecordItem]:
    these = marks(ids)
    out = {}
    for r in conn.execute(
            f"SELECT r.*, s.name AS site, s.kind AS backend, p.uri AS parent_uri, p.title AS parent_title "
            f"FROM record r JOIN site s USING (site_id) LEFT JOIN record p ON p.record_id = r.parent_id "
            f"WHERE r.record_id IN ({these})", ids):
        out[r["record_id"]] = RecordItem(
            **{k: r[k] for k in ("record_id", "uri", "kind", "title", "url", "site", "backend", "depth", "first_day",
                                 "last_day", "start_at", "end_at", "created_at", "modified_at", "seen_at", "location",
                                 "version", "doctype", "gone_at", "abstract")},
            label=r["site"], all_day=bool(r["all_day"]),
            protected=None if r["protected"] is None else bool(r["protected"]),
            parent=(r["parent_uri"], r["parent_title"]) if r["parent_uri"] else None)
    for r in conn.execute(
            f"SELECT ra.record_id, ra.role, a.display_name, pa.person_id FROM record_account ra "
            f"JOIN account a USING (account_id) LEFT JOIN person_account pa USING (account_id) "
            f"WHERE ra.record_id IN ({these}) ORDER BY ra.record_id, ra.position", ids):
        out[r["record_id"]].people.append(PersonRef(r["display_name"], r["role"], r["person_id"]))
    paths: dict[int, list[str]] = defaultdict(list)
    for r in conn.execute(
            f"SELECT rt.record_id, a.name FROM record_taxon rt JOIN taxon t USING (taxon_id) "
            f"JOIN taxon_closure c ON c.descendant = t.taxon_id JOIN taxon a ON a.taxon_id = c.ancestor "
            f"WHERE rt.record_id IN ({these}) AND t.kind IN ('topic', 'category', 'eventgroup') AND a.name <> '' "
            f"ORDER BY rt.record_id, t.kind, t.native_id, c.hops DESC", ids):
        paths[r["record_id"]].append(r["name"])
    for i, names in paths.items():
        out[i].where = list(dict.fromkeys(names))
    for r in conn.execute(
            f"SELECT f.*, s.dataset, EXISTS (SELECT 1 FROM text t JOIN unit u USING (text_id) "
            f"WHERE t.file_id = f.file_id AND t.source = 'extracted') AS has_text FROM file f "
            f"JOIN record r USING (record_id) JOIN site s USING (site_id) WHERE f.record_id IN ({these}) "
            f"ORDER BY f.record_id, f.version DESC, f.is_main DESC, f.file_id", ids):
        out[r["record_id"]].files.append(file_item(r))
    for r in conn.execute(
            f"SELECT t.record_id, t.tool, u.body FROM text t JOIN unit u USING (text_id) "
            f"WHERE t.record_id IN ({these}) AND t.source = 'summary' "
            f"ORDER BY t.file_id IS NOT NULL DESC, t.file_id DESC",
            ids):
        out[r["record_id"]].summary = Summary(r["body"], r["tool"])  # the record's own comes last, and stays
    return out


def file_item(r: sqlite3.Row) -> FileItem:
    return FileItem(r["file_id"], r["name"], r["url"], str(Path(r["dataset"]) / r["path"]) if r["path"] else None,
                    bool(r["present"]), r["version"], r["description"], r["media_type"], r["size"],
                    bool(r["is_main"]), bool(r["current"]), bool(r["has_text"]), r["modified_at"])


def labeled(items: list[RecordItem], config: Config) -> list[RecordItem]:
    """The records with their sites' labels for people."""
    for item in items:
        if item.site in config.sites:
            item.label = config.sites[item.site].label
    return items


def select(conn: sqlite3.Connection, config: Config, query: str | Node, sort: str = "date",
           limit: int | None = None, offset: int = 0, today: date | None = None,
           hide_gone: bool = True) -> tuple[list[int], int, list[str]]:
    """The numbers of the records a query names, how many there are in all, and notes for the user."""
    if sort not in SORTS:
        raise UsageError(f"no order {sort!r}; one of {', '.join(SORTS)}")
    c = compile_query(conn, config, query, today, hide_gone)
    total = conn.execute(f"SELECT count(*) FROM record r WHERE {c.where}", c.params).fetchone()[0]
    ids = [r[0] for r in conn.execute(
        f"SELECT r.record_id FROM record r WHERE {c.where} ORDER BY {SORTS[sort]} LIMIT ? OFFSET ?",
        (*c.params, -1 if limit is None else limit, offset))]
    return ids, total, c.notes


def listing(conn: sqlite3.Connection, config: Config, query: str, sort: str = "date", limit: int | None = 200,
            offset: int = 0) -> Listing:
    ids, total, notes = select(conn, config, query, sort, limit, offset)
    return Listing(query, labeled(load(conn, ids), config), total, notes)


def by_uri(conn: sqlite3.Connection, uri: str) -> int:
    """A record by its URI, or by the URL of its page."""
    row = conn.execute("SELECT record_id FROM record WHERE uri = ?1 UNION ALL "
                       "SELECT record_id FROM record WHERE rtrim(url, '/') = rtrim(?1, '/') LIMIT 1", (uri,)).fetchone()
    if row is None:
        raise UsageError(f"no record {uri} here (indiocdb fetch gets records)")
    return row[0]
