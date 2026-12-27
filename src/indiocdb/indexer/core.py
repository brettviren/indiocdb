# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Bringing the index up to date with a dataset (section 5.2)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from .. import IndiocdbError
from ..backends import annex
from ..config import Config, SiteConfig, own_command
from ..db import transaction
from ..query.dates import now_iso
from ..text import store
from ..text.units import whole
from . import docdb, indico
from .rows import Context, PersonRow, RecordRow, TaxonRow, name_key


@dataclass
class Stats:
    paths: int = 0
    records: int = 0
    new: int = 0
    #: Accounts were added or changed: the matcher has work.
    accounts: bool = False
    #: What the user should know.
    warnings: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.paths)


def ensure_site(conn: sqlite3.Connection, site: SiteConfig) -> int:
    """The site's row, brought up to date with the configuration."""
    row = conn.execute("SELECT * FROM site WHERE name = ?", (site.name,)).fetchone()
    want = {"kind": site.backend, "base_url": site.url, "canonical": site.canonical, "dataset": str(site.dataset),
            "prefix": site.prefix}
    if row is None:
        with transaction(conn):
            return conn.execute(
                "INSERT INTO site (name, kind, base_url, canonical, dataset, prefix) VALUES (?, ?, ?, ?, ?, ?)",
                (site.name, *want.values())).lastrowid
    if any(row[k] != v for k, v in want.items()):
        if row["kind"] != site.backend or row["canonical"] != site.canonical:
            raise IndiocdbError(f"site {site.name} was {row['kind']} {row['canonical']} when it was indexed; "
                                "give the other site another name, or 'indiocdb site remove' this one first")
        with transaction(conn):
            conn.execute("UPDATE site SET base_url = ?, dataset = ?, prefix = ?, indexed_commit = NULL "
                         "WHERE site_id = ?", (site.url, str(site.dataset), site.prefix, row["site_id"]))
    return row["site_id"]


def context(site: SiteConfig, config: Config) -> Context:
    return Context(site.canonical, site.url, site.prefix, site.zone, config.zone)


_RECORD = {"docdb": re.compile(r"^doc/\d+/document\.json$"), "indico": re.compile(r"^event/\d+/event\.json$")}
_LISTING = re.compile(r"^category/\d+/category\.json$")
_TREES = ("taxonomy.json", "events.json", "authors.json", "groups.json", "categories.json")


def index(conn: sqlite3.Connection, site: SiteConfig, config: Config, full: bool = False,
          progress: Callable[[str], None] = lambda message: None) -> Stats:
    """Index what changed in a site's dataset since it was last indexed; everything if ``full``."""
    site_id = ensure_site(conn, site)
    top = site.dataset
    head = annex.head(top) if annex.is_dataset(top) else None
    if head is None:
        return Stats()
    annex.sign(top, own_command(config))
    since = conn.execute("SELECT indexed_commit FROM site WHERE site_id = ?", (site_id,)).fetchone()[0]
    full = full or since is None
    if since == head and not full:
        return Stats()
    found = annex.changed(top, None if full else since, site.prefix)
    if found is None:  # history was rewritten
        full, found = True, annex.changed(top, None, site.prefix)
    return _Run(conn, site, config, site_id, progress).run(*found, full, head)


class _Run:
    def __init__(self, conn, site: SiteConfig, config: Config, site_id: int, progress) -> None:
        self.conn, self.site, self.site_id, self.progress = conn, site, site_id, progress
        self.ctx = context(site, config)
        self.top = site.dataset
        self.now = now_iso()
        self.stats = Stats()
        self.touched: set[int] = set()
        self.relations: list[tuple[int, list[tuple[str, str]]]] = []
        self.rows: list[tuple[int, RecordRow]] = []
        self.taxon_ids: dict[tuple[str, str], int] = {
            (r["kind"], r["native_id"]): r["taxon_id"] for r in
            conn.execute("SELECT kind, native_id, taxon_id FROM taxon WHERE site_id = ?", (site_id,))}
        self.changed_taxa: set[int] = set()

    def _json(self, name: str):
        return annex.read_json(self.top / self.site.prefix / name)

    def _wanted(self, paths: list[str]) -> list[str]:
        """The JSON records among paths, relative to the site's prefix."""
        inside = [p[len(self.site.prefix) + 1:] for p in paths]
        return [p for p in inside if p in _TREES or _RECORD[self.site.backend].match(p)
                or (self.site.backend == "indico" and _LISTING.match(p))]

    def run(self, written: list[str], deleted: list[str], full: bool, head: str) -> Stats:
        paths = self._wanted(written)
        self.stats.paths = len(paths)
        with transaction(self.conn):
            self._delete_sources([f"{self.site.prefix}/{p}" for p in self._wanted(deleted) if p not in _TREES])
            read = self._docdb if self.site.backend == "docdb" else self._indico
            read(set(paths), full)
            for record_id, relations in self.relations:
                self._relate(record_id, relations)
            if full:
                self._delete([r[0] for r in self.conn.execute(
                    "SELECT record_id FROM record WHERE site_id = ?", (self.site_id,)) if r[0] not in self.touched])
            for record_id, row in self.rows:
                self._metadata(record_id, row)
            if self.rows:
                same_files(self.conn)
            self.conn.execute("UPDATE site SET indexed_commit = ? WHERE site_id = ?", (head, self.site_id))
        self.stats.records = len(self.rows)
        return self.stats

    # -- the two trees

    def _docdb(self, paths: set[str], full: bool) -> None:
        taxonomy, calendar = self._json("taxonomy.json"), self._json("events.json")
        records = {p for p in paths if p not in _TREES}
        taxa: list[TaxonRow] = []
        if paths & {"taxonomy.json", "groups.json"}:
            taxa = docdb.taxonomy(taxonomy or {}, self._json("groups.json"))
        read = {}
        for p in sorted(records):
            if data := self._json(p):
                read[p] = docdb.document(self.ctx, data, f"{self.site.prefix}/{p}")
                named = {(t.kind, t.native_id) for t in taxa}
                taxa += [t for t in read[p][1] if (t.kind, t.native_id) not in named]
        self._taxa(taxa)
        for p in self._below_changed() - records:
            if data := self._json(p):
                read[p] = docdb.document(self.ctx, data, f"{self.site.prefix}/{p}")
        if paths & {"taxonomy.json", "events.json", "groups.json", "authors.json"}:
            names = docdb.Names.of(taxonomy, self._json("authors.json"))
            rows = docdb.events(self.ctx, taxonomy, calendar, names)
            if paths & {"events.json", "authors.json", "groups.json"}:  # documents change taxonomy.json often
                self.stats.warnings += names.warnings()
            for row in rows:
                self._record(row)
            now = {row.uri for row in rows}
            mark_offered(self.conn, sorted(now))
            # a session that is now part of its event's record is not gone, only no longer one of its own
            merged = {docdb.event_uri(self.ctx, s["id"], "session") for s in docdb.linked(calendar).values()} - now
            self._delete([r["record_id"] for r in self.conn.execute(
                "SELECT record_id, uri FROM record WHERE site_id = ? AND kind = 'event'", (self.site_id,))
                if r["uri"] in merged])
            self._gone([r["record_id"] for r in self.conn.execute(
                "SELECT record_id, uri FROM record WHERE site_id = ? AND kind = 'event' AND gone_at IS NULL",
                (self.site_id,)) if r["uri"] not in now])
        if "authors.json" in paths and (data := self._json("authors.json")):
            for p in docdb.authors(data):
                self._account(p)
        for n, p in enumerate(sorted(read), 1):
            if n % 200 == 0:
                self.progress(f"indexing: {n} of {len(read)} documents")
            self._record(read[p][0])

    def _indico(self, paths: set[str], full: bool) -> None:
        read: dict[str, tuple[list[RecordRow], list[TaxonRow]]] = {}

        def load(p: str) -> None:
            data = self._json(p)
            if data:
                reader = indico.category if _LISTING.match(p) else indico.event
                read[p] = reader(self.ctx, data, f"{self.site.prefix}/{p}")

        for p in sorted(paths - set(_TREES)):
            load(p)
        taxa = [t for p in sorted(read) for t in read[p][1]]
        if data := self._json("categories.json"):
            taxa += indico.categories(data)
        self._taxa(taxa)
        for p in self._below_changed() - set(read):
            load(p)
        listings = sorted(p for p in read if _LISTING.match(p))
        for p in listings:
            for row in read[p][0]:
                if (self.top / self.site.prefix / "event" / row.native_id / "event.json").is_file():
                    continue  # the full record tells more
                self._record(row)
        events = sorted(set(read) - set(listings))
        for n, p in enumerate(events, 1):
            if n % 100 == 0:
                self.progress(f"indexing: {n} of {len(events)} events")
            rows = read[p][0]
            ids = {self._record(row, inside=i > 0) for i, row in enumerate(rows)}
            top = rows[0].uri
            self._gone([r[0] for r in self.conn.execute(
                "SELECT record_id FROM record WHERE uri GLOB ? AND gone_at IS NULL", (_glob(top) + "/*",))
                if r[0] not in ids])

    # -- rows

    def _below_changed(self) -> set[str]:
        """The files of records under a taxon that was renamed or moved: their texts name it."""
        if not self.changed_taxa:
            return set()
        ids = ",".join(map(str, sorted(self.changed_taxa)))
        cut = len(self.site.prefix) + 1
        return {r[0][cut:] for r in self.conn.execute(
            f"SELECT DISTINCT r.source_path FROM taxon_closure c JOIN record_taxon rt ON rt.taxon_id = c.descendant "
            f"JOIN record r USING (record_id) WHERE c.ancestor IN ({ids})")
            if r[0][cut:] not in _TREES and (self.top / r[0]).is_file()}

    def _taxa(self, taxa: list[TaxonRow]) -> None:
        conn, moved = self.conn, False
        for t in taxa:
            key = (t.kind, t.native_id)
            if key not in self.taxon_ids:
                self.taxon_ids[key] = conn.execute(
                    "INSERT INTO taxon (site_id, kind, native_id, name) VALUES (?, ?, ?, ?)",
                    (self.site_id, *key, t.name)).lastrowid
                moved = True
        for t in taxa:
            taxon_id = self.taxon_ids[t.kind, t.native_id]
            have = conn.execute("SELECT name, parent_id FROM taxon WHERE taxon_id = ?", (taxon_id,)).fetchone()
            if t.name and t.name != have["name"]:
                conn.execute("UPDATE taxon SET name = ? WHERE taxon_id = ?", (t.name, taxon_id))
                self.changed_taxa.add(taxon_id)
            if t.parent is None or t.parent == t.native_id or (t.guess and have["parent_id"] is not None):
                continue
            parent = self.taxon_ids.get((t.kind, t.parent))
            if parent is None:
                parent = self.taxon_ids[t.kind, t.parent] = conn.execute(
                    "INSERT INTO taxon (site_id, kind, native_id, name) VALUES (?, ?, ?, '')",
                    (self.site_id, t.kind, t.parent)).lastrowid
            if parent != have["parent_id"]:
                conn.execute("UPDATE taxon SET parent_id = ? WHERE taxon_id = ?", (parent, taxon_id))
                self.changed_taxa.add(taxon_id)
                moved = True
        if moved:
            closure(conn, self.site_id)

    def _account(self, p: PersonRow) -> int:
        conn = self.conn
        have = conn.execute("SELECT account_id, display_name, affiliation FROM account WHERE site_id = ? AND key = ?",
                            (self.site_id, p.key)).fetchone()
        if have is None:
            self.stats.accounts = True
            return conn.execute(
                "INSERT INTO account (site_id, key, display_name, name_key, affiliation, email_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (self.site_id, p.key, p.name, name_key(p.name), p.affiliation, p.email_hash)).lastrowid
        # one account may be written several ways: keep the fullest, whatever order they come in
        name = max(have["display_name"], p.name, key=lambda n: (len(name_key(n)), n))
        affiliation = max(have["affiliation"] or "", p.affiliation or "", key=lambda a: (len(a), a)) or None
        if (name, affiliation) != (have["display_name"], have["affiliation"]):
            self.stats.accounts |= name != have["display_name"]
            conn.execute("UPDATE account SET display_name = ?, name_key = ?, affiliation = ? WHERE account_id = ?",
                         (name, name_key(name), affiliation, have["account_id"]))
        return have["account_id"]

    def _record(self, row: RecordRow, inside: bool = False) -> int:
        """Insert or replace a record with all that belongs to it.  ``inside``: it is a part of an event, and
        being in its event's JSON means it is still offered."""
        conn = self.conn
        parent = None
        if row.parent:
            parent = conn.execute("SELECT record_id FROM record WHERE uri = ?", (row.parent,)).fetchone()[0]
        values = {
            "site_id": self.site_id, "kind": row.kind, "native_id": row.native_id, "parent_id": parent,
            "depth": row.depth, "title": row.title, "url": row.url,
            "abstract": row.abstract, "version": row.version, "doctype": row.doctype,
            "location": row.location, "start_at": row.start_at, "end_at": row.end_at, "first_day": row.first_day,
            "last_day": row.last_day, "all_day": int(row.all_day), "created_at": row.created_at,
            "modified_at": row.modified_at, "protected": None if row.protected is None else int(row.protected),
            "source_path": row.source_path}
        have = conn.execute("SELECT record_id, gone_at, parent_id FROM record WHERE uri = ?", (row.uri,)).fetchone()
        if have is None:
            record_id = conn.execute(
                f"INSERT INTO record (uri, seen_at, {', '.join(values)}) VALUES (?, ?, {', '.join('?' * len(values))})",
                (row.uri, self.now, *values.values())).lastrowid
            self.stats.new += 1
        else:
            record_id = have["record_id"]
            conn.execute(f"UPDATE record SET {', '.join(f'{k} = ?' for k in values)} WHERE record_id = ?",
                         (*values.values(), record_id))
            if inside and have["gone_at"]:
                above = conn.execute("SELECT gone_at FROM record WHERE record_id = ?", (parent,)).fetchone()[0]
                conn.execute("UPDATE record SET gone_at = ? WHERE record_id = ?", (above, record_id))
        conn.execute("DELETE FROM record_taxon WHERE record_id = ?", (record_id,))
        for kind, native in dict.fromkeys(row.taxa):
            conn.execute("INSERT INTO record_taxon (record_id, taxon_id) VALUES (?, ?)",
                         (record_id, self._taxon(kind, native)))
        conn.execute("DELETE FROM record_account WHERE record_id = ?", (record_id,))
        for position, p in enumerate(row.people):
            conn.execute("INSERT OR IGNORE INTO record_account (record_id, account_id, role, position) "
                         "VALUES (?, ?, ?, ?)", (record_id, self._account(p), p.role, position))
        self._files(record_id, row)
        self.relations.append((record_id, row.relations))
        self.touched.add(record_id)
        self.rows.append((record_id, row))
        return record_id

    def _taxon(self, kind: str, native: str) -> int:
        if (kind, native) not in self.taxon_ids:
            self._taxa([TaxonRow(kind, native, "")])
        return self.taxon_ids[kind, native]

    def _files(self, record_id: int, row: RecordRow) -> None:
        conn = self.conn
        have = {(r["version"], r["url"]): r for r in conn.execute(
            "SELECT * FROM file WHERE record_id = ?", (record_id,))}
        for f in row.files:
            file = self.top / f.path if f.path else None
            key = annex.key_of(file) if file else None
            present = bool(file and annex.is_present(file))
            size, md5 = annex.key_facts(key)
            old = have.pop((f.version, f.url), None)
            same_content = old is not None and old["annex_key"] == key
            values = {
                "name": f.name, "description": f.description, "is_main": int(f.is_main), "path": f.path,
                "media_type": f.media_type or (old["media_type"] if old else None),
                "size": f.size if f.size is not None else size if size is not None else (
                    old["size"] if same_content else None),
                "annex_key": key, "md5": f.md5 or md5 or (old["md5"] if same_content else None),
                "modified_at": f.modified_at, "present": int(present),
                "current": int(f.version is None or f.version == row.version)}
            if old is None:
                conn.execute(f"INSERT INTO file (record_id, version, url, {', '.join(values)}) "
                             f"VALUES (?, ?, ?, {', '.join('?' * len(values))})",
                             (record_id, f.version, f.url, *values.values()))
                continue
            if values["md5"] != old["md5"] and old["md5"] or not values["current"]:
                conn.execute("DELETE FROM text WHERE file_id = ?", (old["file_id"],))  # it was of other bytes
            conn.execute(f"UPDATE file SET {', '.join(f'{k} = ?' for k in values)} WHERE file_id = ?",
                         (*values.values(), old["file_id"]))
        for old in have.values():
            conn.execute("DELETE FROM file WHERE file_id = ?", (old["file_id"],))

    def _relate(self, record_id: int, relations: list[tuple[str, str]]) -> None:
        self.conn.execute("DELETE FROM relation WHERE src = ? AND rel <> 'same_file'", (record_id,))
        for rel, uri in relations:
            other = self.conn.execute("SELECT record_id FROM record WHERE uri = ?", (uri,)).fetchone()
            if other is None:
                continue
            src, dst = (other[0], record_id) if rel == "cited_by" else (record_id, other[0])
            self.conn.execute("INSERT OR IGNORE INTO relation VALUES (?, ?, ?)",
                              (src, dst, "cites" if rel == "cited_by" else rel))

    def _metadata(self, record_id: int, row: RecordRow) -> None:
        """The texts every record has before any file is fetched (section 6.1)."""
        conn = self.conn
        paths = [r[0] for r in conn.execute(
            "SELECT (SELECT group_concat(name, ' / ') FROM (SELECT a.name FROM taxon_closure c JOIN taxon a "
            "ON a.taxon_id = c.ancestor WHERE c.descendant = t.taxon_id AND a.name <> '' ORDER BY c.hops DESC)) "
            "FROM record_taxon rt JOIN taxon t USING (taxon_id) WHERE rt.record_id = ? AND t.kind <> 'keyword' "
            "ORDER BY t.kind, t.native_id", (record_id,)) if r[0]]
        above = [r[0] for r in conn.execute(
            "WITH RECURSIVE up(id, n) AS (SELECT parent_id, 1 FROM record WHERE record_id = ?1 UNION ALL "
            "SELECT r.parent_id, n + 1 FROM record r JOIN up ON r.record_id = up.id) "
            "SELECT r.title FROM up JOIN record r ON r.record_id = up.id ORDER BY n DESC", (record_id,))]
        above += [r[0] for r in conn.execute(
            "SELECT e.title FROM relation x JOIN record e ON e.record_id = x.dst WHERE x.src = ? "
            "AND x.rel = 'for_event' ORDER BY e.uri", (record_id,))]
        title, people = store.facts(conn, record_id)
        parts = [title, row.abstract, row.note, "People: " + people if people else "",
                 "Event: " + "; ".join(above) if above else "", "Under: " + "; ".join(paths) if paths else "",
                 "Keywords: " + ", ".join(row.keywords) if row.keywords else "",
                 "Place: " + row.location if row.location else "",
                 "Files: " + ", ".join(f.name for f in row.files if f.version in (None, row.version))
                 if row.files else ""]
        body = "\n\n".join(p for p in parts if p)
        store.put(conn, record_id, "metadata", [whole(body, "description")], tool="indiocdb/1",
                  input_hash=store.digest(title, people, body))
        if row.minutes:
            store.put(conn, record_id, "minutes", [whole(row.minutes, "minutes")], tool="indiocdb/1",
                      input_hash=store.digest(row.minutes))
        else:
            store.remove(conn, record_id, "minutes")
        store.refresh_facts(conn, record_id)

    # -- what is no longer there

    def _gone(self, ids: list[int]) -> None:
        self.conn.executemany("UPDATE record SET gone_at = ? WHERE record_id = ?", [(self.now, i) for i in ids])

    def _delete_sources(self, sources: list[str]) -> None:
        for source in sources:
            self._delete([r[0] for r in self.conn.execute(
                "SELECT record_id FROM record WHERE site_id = ? AND source_path = ?", (self.site_id, source))])

    def _delete(self, ids: list[int]) -> None:
        delete_records(self.conn, ids)


def _glob(text: str) -> str:
    """Text as a GLOB pattern that matches itself."""
    return re.sub(r"([*?\[])", r"[\1]", text)


def delete_records(conn: sqlite3.Connection, ids: list[int]) -> None:
    for record_id in ids:
        conn.execute("UPDATE record SET parent_id = NULL WHERE parent_id = ?", (record_id,))
        conn.execute("DELETE FROM record WHERE record_id = ?", (record_id,))


def closure(conn: sqlite3.Connection, site_id: int) -> None:
    """Every ancestor of every taxon of a site, anew."""
    conn.execute("DELETE FROM taxon_closure WHERE descendant IN (SELECT taxon_id FROM taxon WHERE site_id = ?)",
                 (site_id,))
    conn.execute(
        "INSERT INTO taxon_closure (ancestor, descendant, hops) "
        "WITH RECURSIVE up(a, d, hops) AS (SELECT taxon_id, taxon_id, 0 FROM taxon WHERE site_id = ? UNION ALL "
        "SELECT t.parent_id, up.d, up.hops + 1 FROM up JOIN taxon t ON t.taxon_id = up.a "
        "WHERE t.parent_id IS NOT NULL AND up.hops < 40) SELECT a, d, min(hops) FROM up GROUP BY a, d", (site_id,))


def same_files(conn: sqlite3.Connection) -> None:
    """Relate records that hold the same file: how a talk that is in two systems is recognized."""
    conn.execute("DELETE FROM relation WHERE rel = 'same_file'")
    conn.execute(
        "INSERT OR IGNORE INTO relation (src, dst, rel) SELECT a.record_id, b.record_id, 'same_file' "
        "FROM file a JOIN file b ON b.md5 = a.md5 AND b.record_id <> a.record_id "
        "WHERE a.md5 IS NOT NULL AND a.current = 1 AND b.current = 1")


def mark_gone(conn: sqlite3.Connection, uris: list[str], when: str | None = None) -> None:
    """The site no longer offers these records (nor what is in them)."""
    when = when or now_iso()
    for uri in uris:
        conn.execute("UPDATE record SET gone_at = ? WHERE gone_at IS NULL AND (uri = ? OR uri GLOB ?)",
                     (when, uri, _glob(uri) + "/*"))


def mark_offered(conn: sqlite3.Connection, uris: list[str]) -> None:
    """The site offers these records (again); parts that went before their event did stay gone."""
    for uri in uris:
        row = conn.execute("SELECT gone_at FROM record WHERE uri = ?", (uri,)).fetchone()
        if row and row[0]:
            conn.execute("UPDATE record SET gone_at = NULL WHERE gone_at = ? AND (uri = ? OR uri GLOB ?)",
                         (row[0], uri, _glob(uri) + "/*"))


def remove_site(conn: sqlite3.Connection, name: str) -> None:
    """Forget a site.  Decisions about its accounts are kept, to apply if it comes back."""
    row = conn.execute("SELECT site_id FROM site WHERE name = ?", (name,)).fetchone()
    if row is None:
        return
    site_id = row[0]
    mine = "(SELECT account_id FROM account WHERE site_id = ?)"
    with transaction(conn):
        conn.execute(
            "INSERT OR REPLACE INTO pending_decision SELECT sa.canonical, a.key, sb.canonical, b.key, d.same, "
            "coalesce(d.source, ''), d.decided_at FROM decision d JOIN account a ON a.account_id = d.account_a "
            "JOIN account b ON b.account_id = d.account_b JOIN site sa ON sa.site_id = a.site_id "
            f"JOIN site sb ON sb.site_id = b.site_id WHERE d.account_a IN {mine} OR d.account_b IN {mine}",
            (site_id, site_id))
        delete_records(conn, [r[0] for r in conn.execute("SELECT record_id FROM record WHERE site_id = ?",
                                                         (site_id,))])
        for table in ("decision", "suggestion"):
            conn.execute(f"DELETE FROM {table} WHERE account_a IN {mine} OR account_b IN {mine}", (site_id, site_id))
        conn.execute(f"DELETE FROM person_account WHERE account_id IN {mine}", (site_id,))
        conn.execute("UPDATE taxon SET parent_id = NULL WHERE site_id = ?", (site_id,))
        for table in ("account", "taxon", "coverage", "job"):
            conn.execute(f"DELETE FROM {table} WHERE site_id = ?", (site_id,))
        conn.execute("DELETE FROM site WHERE site_id = ?", (site_id,))
