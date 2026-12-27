# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""What the interfaces call (section 13): it returns dataclasses, and none of them needs SQL."""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from . import IndiocdbError, UsageError, coverage, db, jobs, people, vectors, views
from . import config as configuration
from . import fetch as fetching
from . import files as file_work
from . import search as searching
from .backends import annex, base
from .config import Config, SiteConfig
from .indexer import core
from .query import plan as planning
from .query.compile import compile_query, find_persons, split_account
from .query.dates import Range, parse_range
from .query.parse import quote
from .records import FileItem, Listing, RecordItem, Summary, by_uri, file_item, labeled, listing, load, select
from .selector import Selector
from .services import is_local, usable
from .work import Work


@dataclass
class SiteItem:
    name: str
    backend: str
    url: str
    label: str
    canonical: str
    dataset: str
    records: int
    asked_at: str | None
    tracked: list[str]


@dataclass
class TaxonItem:
    kind: str
    number: str
    name: str
    #: Records in it and below it.
    records: int
    children: int
    asked_at: str | None
    #: The query that lists it, and the selector that fetches it.
    query: str
    selector: str | None
    parts: list[TaxonItem] = field(default_factory=list)

    def json(self) -> dict:
        return {**{k: v for k, v in self.__dict__.items() if k != "parts"}, "parts": [p.json() for p in self.parts]}


@dataclass
class TextItem:
    source: str
    label: str
    tool: str
    fidelity: str
    units: list[tuple[str, str | None, str, int | None]]  # (label, heading, body, page)
    file_id: int | None


@dataclass
class Detail:
    """A record with everything there is to say of it."""

    record: RecordItem
    parts: list[RecordItem]
    relations: list[tuple[str, RecordItem]]
    texts: list[TextItem]
    summaries: list[tuple[str | None, Summary]]  # (file name or None, summary)
    #: Versions of a DocDB document seen or known of: (number, day changed).
    versions: list[tuple[int, str]]
    source: str

    def json(self) -> dict:
        return {**self.record.json(), "abstract": self.record.abstract, "parts": [p.json() for p in self.parts],
                "relations": [{"relation": rel, "uri": r.uri, "title": r.title} for rel, r in self.relations],
                "summaries": [{"file": f, "text": s.text, "model": s.model} for f, s in self.summaries],
                "versions": [{"version": v, "modified": m} for v, m in self.versions], "source": self.source}


@dataclass
class AccountItem:
    account_id: int
    site: str
    label: str
    key: str
    name: str
    affiliation: str | None
    why: str
    records: int
    latest: str | None
    person_id: str

    @property
    def ref(self) -> str:
        return f"{self.site}/{self.key}"


@dataclass
class PersonItem:
    person_id: str
    name: str
    is_me: bool
    records: int
    accounts: list[AccountItem]

    def json(self) -> dict:
        return {"person_id": self.person_id, "name": self.name, "me": self.is_me, "records": self.records,
                "accounts": [{"account": a.ref, "name": a.name, "affiliation": a.affiliation, "why": a.why,
                              "records": a.records} for a in self.accounts]}


@dataclass
class SuggestionCard:
    """One name to decide on, with all the accounts that may be of one person (section 9.4)."""

    name: str
    score: float
    accounts: list[AccountItem]
    evidence: list[str]


@dataclass
class ViewResult:
    view: views.View
    listing: Listing
    coverage: planning.CoverageNote
    #: A refresh was queued, since what the view rests on is older than it allows.
    refreshing: bool = False


class Service:
    """A catalog: its settings and its database.  Not to be shared between threads."""

    def __init__(self, config: Config | None = None) -> None:
        self.config = config or configuration.load()
        self.conn: sqlite3.Connection = db.connect(self.config.database)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Service:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- sites

    def sites(self) -> list[SiteItem]:
        out = []
        for s in self.config.sites.values():
            site_id = core.ensure_site(self.conn, s)
            n = self.conn.execute("SELECT count(*) FROM record WHERE site_id = ?", (site_id,)).fetchone()[0]
            asked = self.conn.execute("SELECT max(asked_at) FROM coverage WHERE site_id = ? AND state = 'ok'",
                                      (site_id,)).fetchone()[0]
            out.append(SiteItem(s.name, s.backend, s.url, s.label, s.canonical, str(s.dataset), n, asked,
                                [t.selector for t in s.track]))
        return out

    def add_site(self, name: str, url: str, backend: str | None = None, **settings) -> SiteConfig:
        backend = backend or configuration.detect_backend(url)
        if backend is None:
            raise UsageError("the URL doesn't tell a DocDB from an Indico site: give --backend")
        table = {"backend": backend, "url": base.normalize(backend, url), **{k: v for k, v in settings.items() if v}}
        self.config = configuration.add_site(self.config, name, table)
        return self.config.site(name)

    def remove_site(self, name: str) -> Path:
        """Forget a site: its settings and its part of the index.  Where its dataset is, which stays."""
        dataset = self.config.site(name).dataset
        self.config = configuration.remove_site(self.config, name)
        core.remove_site(self.conn, name)
        people.match(self.conn, self.config)
        return dataset

    def check_site(self, name: str) -> list[str]:
        return base.make(self.config.site(name)).check()

    def me_at(self, name: str) -> AccountItem | None:
        """The user's own account at an Indico site, found by their e-mail address there (section 9.3)."""
        site = self.config.site(name)
        if site.backend != "indico":
            return None
        who = base.make(site).who() or {}
        if not who.get("email"):
            return None
        row = self.conn.execute("SELECT account_id FROM account JOIN site USING (site_id) WHERE name = ? AND key = ?",
                                (name, "email:" + people.email_hash(who["email"]))).fetchone()
        return self._accounts([row[0]])[0] if row else None

    # -- taxonomy

    def taxa(self, site: str, below: tuple[str, str] | None = None, depth: int = 1,
             name: str | None = None) -> list[TaxonItem]:
        """The tree of a site's topics or categories: its top, what is below a taxon, or those with a name."""
        s = self.config.site(site)
        site_id = core.ensure_site(self.conn, s)
        tree = "topic" if s.backend == "docdb" else "category"
        if name:
            where = "t.kind IN (?, 'eventgroup', 'doctype') AND instr(lower(t.name), lower(?)) > 0"
            params = [tree, name]
        elif below:
            where = "t.parent_id = (SELECT taxon_id FROM taxon WHERE site_id = ? AND kind = ? AND native_id = ?)"
            params = [site_id, *below]
        else:
            where, params = "t.kind = ? AND t.parent_id IS NULL", [tree]
        out = []
        for r in self.conn.execute(
                f"SELECT t.*, (SELECT count(*) FROM taxon c WHERE c.parent_id = t.taxon_id) AS children, "
                f"(SELECT count(DISTINCT rt.record_id) FROM taxon_closure x JOIN record_taxon rt "
                f"ON rt.taxon_id = x.descendant JOIN record r USING (record_id) WHERE x.ancestor = t.taxon_id "
                f"AND r.gone_at IS NULL AND r.kind IN ('event', 'document')) AS records FROM taxon t "
                f"WHERE t.site_id = ? AND {where} ORDER BY t.name COLLATE NOCASE", (site_id, *params)).fetchall():
            out.append(self._taxon(s, site_id, r, depth))
        return out

    def _taxon(self, s: SiteConfig, site_id: int, r: sqlite3.Row, depth: int) -> TaxonItem:
        kind = {"doctype": "type"}.get(r["kind"], r["kind"])
        selector = Selector(kind, int(r["native_id"])) if r["native_id"].isdigit() else None
        asked = coverage.latest(self.conn, site_id, coverage.broader(self.conn, site_id, s.backend, selector)) \
            if selector else None
        item = TaxonItem(r["kind"], r["native_id"], r["name"] or f"{r['kind']} {r['native_id']}", r["records"],
                         r["children"], asked["asked_at"] if asked else None,
                         f"under:{s.name}/{r['kind']}/{r['native_id']}", str(selector) if selector else None)
        if depth > 1 and r["children"]:
            item.parts = self.taxa(s.name, (r["kind"], r["native_id"]), depth - 1)
        return item

    def taxon_path(self, site: str, kind: str, number: str) -> list[tuple[str, str]]:
        """The (number, name) of a taxon and those above it, from the top."""
        return [(r[0], r[1] or f"{kind} {r[0]}") for r in self.conn.execute(
            "SELECT a.native_id, a.name FROM taxon t JOIN site s USING (site_id) JOIN taxon_closure c "
            "ON c.descendant = t.taxon_id JOIN taxon a ON a.taxon_id = c.ancestor WHERE s.name = ? AND t.kind = ? "
            "AND t.native_id = ? ORDER BY c.hops DESC", (site, kind, number))]

    def fetch_taxa(self, site: str, category: int = 0) -> int:
        """Bring the site's topics, or an Indico category and those just below it, into the index."""
        return self.fetch_taxa_told(site, category)[0]

    def fetch_taxa_told(self, site: str, category: int = 0) -> tuple[int, list[str]]:
        """The same, and what the user should know of it."""
        work = self.work()
        return _ask_taxa(work, self.config.site(site), category), work.warnings

    # -- listing

    def ls(self, query: str = "", sort: str = "date", limit: int | None = 200, offset: int = 0) -> Listing:
        return listing(self.conn, self.config, query, sort, limit, offset)

    def coverage(self, query: str, max_age: int | None = None) -> planning.CoverageNote:
        return planning.describe(self.conn, self.config, query, max_age)

    def search(self, text: str, within: str = "", mode: str = "auto", limit: int = 20,
               context: int = 0) -> searching.Found:
        return searching.search(self.conn, self.config, text, within, mode, limit, context)

    def similar(self, uri: str, limit: int = 10, everything: bool = False, within: str = "") -> searching.Found:
        return searching.similar(self.conn, self.config, by_uri(self.conn, uri), limit, everything, within)

    def record(self, uri: str) -> RecordItem:
        return self._load([by_uri(self.conn, uri)])[0]

    def _load(self, ids: list[int]) -> list[RecordItem]:
        return labeled(load(self.conn, ids), self.config)

    def show(self, uri: str) -> Detail:
        record_id = by_uri(self.conn, uri)
        for f in self.conn.execute("SELECT f.*, s.dataset, s.name AS site FROM file f JOIN record r USING (record_id) "
                                   "JOIN site s USING (site_id) WHERE f.record_id = ? AND f.path IS NOT NULL",
                                   (record_id,)).fetchall():
            if bool(f["present"]) != annex.is_present(Path(f["dataset"]) / f["path"]):
                file_work.refresh_presence(self.conn, f)  # the user may run git-annex too
        record = self._load([record_id])[0]
        parts = self._load([r[0] for r in self.conn.execute(
            "SELECT record_id FROM record WHERE parent_id = ? AND gone_at IS NULL "
            "ORDER BY start_at IS NULL, start_at, record_id", (record_id,))])
        related = self.conn.execute(
            "SELECT rel, dst AS other, 0 AS back FROM relation WHERE src = ?1 UNION ALL "
            "SELECT rel, src, 1 FROM relation WHERE dst = ?1 AND rel <> 'same_file' ORDER BY rel, back",
            (record_id,)).fetchall()
        others = {r.record_id: r for r in self._load([r["other"] for r in related])}
        names = {("for_event", 0): "for", ("for_event", 1): "documents", ("cites", 0): "cites",
                 ("cites", 1): "cited by", ("same_file", 0): "same file as"}
        texts, summaries = [], []
        file_names = {f.file_id: f.name for f in record.files}
        for t in self.conn.execute("SELECT * FROM text WHERE record_id = ? ORDER BY source, file_id", (record_id,)):
            units = [(u["label"], u["heading"], u["body"], u["page"]) for u in self.conn.execute(
                "SELECT * FROM unit WHERE text_id = ? ORDER BY seq", (t["text_id"],))]
            if t["source"] == "summary":
                summaries += [(file_names.get(t["file_id"]), Summary(u[2], t["tool"])) for u in units]
            elif units and t["source"] != "metadata":
                label = file_names.get(t["file_id"], t["source"])
                texts.append(TextItem(t["source"], label, t["tool"], t["fidelity"], units, t["file_id"]))
        site, path = self.conn.execute("SELECT s.dataset, r.source_path FROM record r JOIN site s USING (site_id) "
                                       "WHERE r.record_id = ?", (record_id,)).fetchone()
        source = Path(site) / path
        versions = []
        if record.kind == "document":
            data = annex.read_json(source) or {}
            versions = [(h["version"], h.get("modified", "")[:10]) for h in data.get("history", ())]
        return Detail(record, parts, [(names[r["rel"], r["back"]], others[r["other"]]) for r in related], texts,
                      summaries, versions, str(source))

    def file(self, file_id: int) -> tuple[FileItem, RecordItem]:
        """A file with what it is of, its presence checked on the disk."""
        def row():
            return self.conn.execute("SELECT f.*, s.dataset, s.name AS site, 0 AS has_text FROM file f JOIN record r "
                                     "USING (record_id) JOIN site s USING (site_id) WHERE f.file_id = ?",
                                     (file_id,)).fetchone()
        r = row()
        if r is None:
            raise UsageError(f"no file {file_id}")
        if r["path"]:
            file_work.refresh_presence(self.conn, r)
        return file_item(row()), self._load([r["record_id"]])[0]

    def safe_path(self, file_id: int) -> Path | None:
        """The real place of a file's content if it is here, and within the dataset it is of (section 12)."""
        r = self.conn.execute("SELECT f.path, s.dataset FROM file f JOIN record r USING (record_id) JOIN site s "
                              "USING (site_id) WHERE f.file_id = ?", (file_id,)).fetchone()
        if r is None or not r["path"]:
            return None
        top = Path(r["dataset"]).resolve()
        file = (top / r["path"]).resolve()
        if not file.is_relative_to(top) or not file.is_file() or not annex.is_present(top / r["path"]):
            return None
        objects = top / ".git" / "annex" / "objects"
        if file.is_relative_to(top / ".git") and not file.is_relative_to(objects):
            return None
        return file

    # -- work

    def work(self, say=None, agree=None, check=None) -> Work:
        w = Work(self.conn, self.config, agree=agree)
        if say:
            w.say = say
        if check:
            w.check = check
        return w

    def days(self, when: str | None = None, since: str | None = None, until: str | None = None) -> Range:
        """A window as the user gives it."""
        today, start = self.config.today(), self.config.week_start
        if when:
            if since or until:
                raise UsageError("give --when, or --since and --until")
            return parse_range(when, today, start)
        return (parse_range(since, today, start)[0] if since else None,
                parse_range(until, today, start)[1] if until else None)

    def resolve(self, site: str, selector: str) -> Selector:
        s = self.config.site(site)
        core.ensure_site(self.conn, s)
        return fetching.resolve(self.conn, s, selector)

    def estimate(self, site: str, selector: Selector, days: Range, depth: str = "full",
                 force: bool = False) -> fetching.Estimate:
        return fetching.estimate(self.work(), self.config.site(site), selector, days, depth, force)

    def estimate_summaries(self, query: str, redo: bool = False):
        from .text.summarize import summarize
        ids, _, _ = select(self.conn, self.config, query)
        return summarize(self.work(), ids, redo, dry_run=True)

    def plan(self, query: str, max_age: int | None = None, depth: str = "full") -> planning.Plan:
        return planning.plan(self.conn, self.config, query, max_age, depth=depth)

    def submit(self, kind: str, site: str | None = None, *, background: bool = True, tell=None, agree=None,
               access_key: str | None = None, **args) -> tuple[int, str]:
        """Queue a job for the worker; or do it now, telling how it goes.  The job's number, and what it
        came to.

        ``access_key`` is not kept with the job, so it can only be done now; ``access_key_pass`` among
        ``args`` names an entry of ``pass`` instead.
        """
        if kind not in jobs.KINDS:
            raise UsageError(f"no job {kind!r}")
        if access_key and background:
            raise UsageError("an access key itself is not left with a job: keep it in pass and give its name "
                             "(--access-key-pass), or leave out --background")
        args = {k: v for k, v in args.items() if v not in (None, False, "", [])}
        site_id = core.ensure_site(self.conn, self.config.site(site)) if site else None
        if background:
            job_id = jobs.add(self.conn, kind, site_id, args)
            jobs.start_worker(self.config)
            return job_id, ""
        job_id = jobs.add(self.conn, kind, site_id, args, state="running")
        given = {"access_key": access_key} if access_key else {}
        return job_id, jobs.run(self.conn, self.config, job_id,
                                lambda work, kind, args: perform(work, kind, {**args, **given}), tell, agree)

    def fetch_steps(self, steps: Iterable[planning.Step], *, background: bool = True, tell=None, agree=None,
                    **args) -> list[tuple[int, str]]:
        return [self.submit("fetch", s.site, background=background, tell=tell, agree=agree, selector=str(s.selector),
                            **window(s.days), **args) for s in steps]

    def tracked(self, site: str | None = None) -> list[tuple[str, configuration.Track, Selector, Range]]:
        out = []
        for s in [self.config.site(site)] if site else self.config.sites.values():
            site_id = core.ensure_site(self.conn, s)
            for t in s.track:
                selector = fetching.resolve(self.conn, s, t.selector)
                out.append((s.name, t, selector, fetching.tracked_days(self.work(), s, site_id, selector, t)))
        return out

    def refresh(self, site: str | None = None, *, background: bool = False, tell=None,
                agree=None, **access) -> list[tuple[int, str]]:
        """Ask the tracked selectors again (section 4.4); one that fails doesn't stop the others."""
        out = []
        for name, t, selector, days in self.tracked(site):
            stages = {k: True for k in ("files", "text", "embed", "summarize") if getattr(t, k)}
            try:
                out.append(self.submit("fetch", name, background=background, tell=tell, agree=agree,
                                       selector=str(selector), **window(days),
                                       **({"depth": "list"} if t.depth == "list" else {}), **stages, **access))
            except IndiocdbError as exc:
                out.append((0, f"{name} {selector}: {exc}"))
        return out

    def job(self, job_id: int) -> jobs.Job:
        return jobs.get(self.conn, job_id)

    def jobs(self, limit: int = 50, active: bool = False) -> list[jobs.Job]:
        return jobs.every(self.conn, limit, active)

    def cancel(self, job_id: int) -> None:
        jobs.cancel(self.conn, job_id)

    # -- views

    def views(self) -> list[views.View]:
        return views.every(self.conn)

    def view(self, name: str) -> views.View:
        return views.get(self.conn, name)

    def save_view(self, view: views.View) -> None:
        views.save(self.conn, self.config, view)

    def remove_view(self, name: str) -> None:
        views.remove(self.conn, name)

    def feed_path(self, name: str, kind: str) -> str:
        return views.feed_path(self.conn, name, kind)

    def reset_feed(self, name: str) -> None:
        views.reset_feed(self.conn, name)

    def feed_signature(self, name: str) -> str:
        return views.signature(self.conn, name)

    def dump_views(self) -> str:
        return views.dump(self.conn)

    def load_views(self, text: str) -> list[str]:
        return views.load(self.conn, self.config, text)

    def open_view(self, name: str, refresh: bool = True) -> ViewResult:
        """What a view shows now; if that rests on what is older than the view allows, a refresh is queued."""
        v = views.get(self.conn, name)
        found = self.ls(v.query, v.sort, v.max_rows)
        note = self.coverage(v.query, v.max_age)
        steps = note.missing if v.max_age is not None else []
        if refresh and steps:
            self.fetch_steps(steps)
        return ViewResult(v, found, note, bool(refresh and steps))

    def refresh_view(self, name: str, *, background: bool = False, tell=None, agree=None) -> list[tuple[int, str]]:
        v = views.get(self.conn, name)
        return self.fetch_steps(self.plan(v.query, v.max_age if v.max_age is not None else 0).steps,
                                background=background, tell=tell, agree=agree)

    def feed(self, name: str, kind: str, detail: str = "events", documents: bool = False,
             local: str | None = None, protected: bool = True) -> tuple[str, int]:
        """A view as RSS or iCal (``rss``, ``ics``), and how many protected records were left out."""
        from .render.ical import ical
        from .render.rss import rss
        v = views.get(self.conn, name)
        # a calendar tells events that were called off; hence also those gone
        ids, _, _ = select(self.conn, self.config, v.query, v.sort, v.max_rows, hide_gone=kind != "ics")
        items, left = self._open_only(self._load(ids), protected)
        if kind == "rss":
            return rss(v.title, items, self.config.zone, local=local), left
        # an event's talks tell its speakers, or stand in its place
        here = {i.record_id for i in items}
        parts, _ = self._open_only(self._load([i for i in self._parts(list(here)) if i not in here]), protected)
        return ical(v.title, items + parts, detail, documents), left

    def _parts(self, ids: list[int]) -> list[int]:
        return [r[0] for r in self.conn.execute(
            "WITH RECURSIVE down(id) AS (SELECT value FROM json_each(?) UNION SELECT record_id FROM record "
            "JOIN down ON parent_id = down.id WHERE gone_at IS NULL) SELECT id FROM down", (json.dumps(ids),))]

    @staticmethod
    def _open_only(items: list[RecordItem], protected: bool) -> tuple[list[RecordItem], int]:
        kept = items if protected else [i for i in items if i.protected is False]
        return kept, len(items) - len(kept)

    def export_view(self, name: str, kind: str, protected: bool = False, **options) -> tuple[str, int]:
        """A view as a file to give away; protected records are left out unless asked for (section 8.4)."""
        if kind in ("rss", "ics"):
            return self.feed(name, kind, protected=protected, **options)
        from .render.page import page
        v = views.get(self.conn, name)
        items, left = self._open_only(self.ls(v.query, v.sort, v.max_rows).items, protected)
        return page(v, items, self.config.zone, left), left

    # -- people

    def _accounts(self, ids: Iterable[int]) -> list[AccountItem]:
        out = []
        for i in ids:
            r = self.conn.execute(
                "SELECT a.*, s.name AS site, pa.why, pa.person_id, (SELECT count(DISTINCT record_id) "
                "FROM record_account WHERE account_id = a.account_id) AS records, (SELECT r.title FROM "
                "record_account ra JOIN record r "
                "USING (record_id) WHERE ra.account_id = a.account_id ORDER BY r.first_day DESC LIMIT 1) AS latest "
                "FROM account a JOIN site s USING (site_id) JOIN person_account pa USING (account_id) "
                "WHERE a.account_id = ?", (i,)).fetchone()
            label = self.config.sites[r["site"]].label if r["site"] in self.config.sites else r["site"]
            out.append(AccountItem(i, r["site"], label, r["key"], r["display_name"], r["affiliation"], r["why"],
                                   r["records"], r["latest"], r["person_id"]))
        return out

    def person(self, name: str) -> PersonItem:
        """One person, by ID, name, ``me`` or an account's SITE/KEY."""
        if "/" in name:
            found = [people.person_of(self.conn, self.account(name))]
        else:
            found = find_persons(self.conn, name)
        if not found:
            raise UsageError(f"nobody named {name!r} is known here")
        if len(found) > 1:
            who = [self._person(p) for p in found[:10]]
            raise UsageError(f"{name!r} fits {len(found)} persons: " + "; ".join(
                f"{p.name} ({', '.join(a.ref for a in p.accounts)})" for p in who))
        return self._person(found[0])

    def _person(self, person_id: str) -> PersonItem:
        r = self.conn.execute("SELECT * FROM person WHERE person_id = ?", (person_id,)).fetchone()
        n = self.conn.execute("SELECT count(DISTINCT record_id) FROM record_account JOIN person_account "
                              "USING (account_id) WHERE person_id = ?", (person_id,)).fetchone()[0]
        return PersonItem(person_id, r["display_name"], bool(r["is_me"]), n,
                          self._accounts(people.accounts_of(self.conn, person_id)))

    def people(self, name: str = "", limit: int = 200, everyone: bool = False) -> list[PersonItem]:
        """Persons whose name has these words, those with the most records first; ``everyone``: also those in
        no record (from a site's list of authors)."""
        words = people.name_key(name).split()
        having = "" if everyone or words else "HAVING count(DISTINCT ra.record_id) > 0"
        rows = self.conn.execute(
            f"SELECT p.person_id, group_concat(DISTINCT a.name_key) AS keys, count(DISTINCT ra.record_id) AS n "
            f"FROM person p JOIN person_account pa USING (person_id) JOIN account a USING (account_id) "
            f"LEFT JOIN record_account ra USING (account_id) GROUP BY p.person_id {having} "
            f"ORDER BY p.is_me DESC, n DESC, p.display_name", ()).fetchall()
        return [self._person(r["person_id"]) for r in rows if all(w in r["keys"] for w in words)][:limit]

    def account(self, ref: str) -> int:
        """An account by SITE/KEY."""
        site, key = split_account(ref)
        row = self.conn.execute("SELECT account_id FROM account JOIN site USING (site_id) WHERE name = ? AND key = ?",
                                (site, key)).fetchone()
        if row is None:
            raise UsageError(f"no account {ref} here")
        return row[0]

    def join(self, account_ids: list[int]) -> PersonItem:
        return self._person(people.join(self.conn, self.config, account_ids))

    def join_people(self, names: list[str]) -> PersonItem:
        """Join persons or accounts, each given as ``person`` takes them."""
        ids = [self.account(n) if "/" in n else self.person(n).accounts[0].account_id for n in names]
        return self.join(ids)

    def separate(self, account_id: int) -> PersonItem:
        return self._person(people.separate(self.conn, self.config, account_id))

    def differ(self, account_ids: list[int]) -> None:
        people.differ(self.conn, self.config, account_ids)

    def decisions(self) -> str:
        """The manual decisions as they are, for ``undo``."""
        return people.snapshot(self.conn)

    def undo(self, saved: str) -> None:
        people.restore(self.conn, self.config, saved)

    def rename_person(self, person_id: str, name: str | None) -> None:
        people.rename(self.conn, person_id, name)

    def set_me(self, person_id: str) -> None:
        people.set_me(self.conn, person_id)

    def _suggested(self) -> list[list[sqlite3.Row]]:
        """The suggestions, those about the same name (or the same two) together; the likeliest first.

        Not whatever hangs together: "J. Doe" fits both "Jane Doe" and "John Doe", which are two decisions.
        """
        groups: dict[frozenset[str], list[sqlite3.Row]] = {}
        for r in self.conn.execute(
                "SELECT s.*, a.name_key AS name_a, b.name_key AS name_b FROM suggestion s JOIN account a "
                "ON a.account_id = s.account_a JOIN account b ON b.account_id = s.account_b "
                "ORDER BY s.score DESC, s.account_a, s.account_b"):
            groups.setdefault(frozenset((r["name_a"], r["name_b"])), []).append(r)
        return list(groups.values())

    def count_suggestions(self) -> int:
        return len(self._suggested())

    def suggestions(self, limit: int = 50) -> list[SuggestionCard]:
        """Names to decide on, the likeliest first: one card for all the accounts with a name."""
        return [self._card(rows) for rows in self._suggested()[:limit]]

    def _card(self, rows: list[sqlite3.Row]) -> SuggestionCard:
        accounts = self._accounts(sorted({r[k] for r in rows for k in ("account_a", "account_b")}))
        place = {a.account_id: n for n, a in enumerate(accounts, 1)}
        facts = []
        for r in rows:
            e = json.loads(r["evidence"])
            told = [{"initial": "names fit by initial", "spelling": "names differ by a letter"}.get(e["names"])]
            told += ["same affiliation" if "affiliation" in e else None,
                     f"same title: {e['titles'][0]!r}" if "titles" in e else None,
                     "the same file" if "files" in e else None,
                     "shared co-authors: " + ", ".join(e["coauthors"][:4]) if "coauthors" in e else None]
            facts += [f"{place[r['account_a']]} and {place[r['account_b']]}: {t}" for t in told if t]
        return SuggestionCard(max((a.name for a in accounts), key=len), rows[0]["score"], accounts, facts)

    def export_people(self, everything: bool = False, email: bool = True, query: str | None = None) -> dict:
        chosen = None
        if query is not None:
            c = compile_query(self.conn, self.config, query)
            chosen = {r[0] for r in self.conn.execute(
                f"SELECT DISTINCT pa.person_id FROM record r JOIN record_account ra USING (record_id) "
                f"JOIN person_account pa USING (account_id) WHERE {c.where}", c.params)}
        return people.export(self.conn, everything, email, chosen)

    def plan_import(self, data, source: str) -> people.ImportPlan:
        return people.plan_import(self.conn, self.config, data, source)

    def import_people(self, plan: people.ImportPlan) -> None:
        people.apply_import(self.conn, self.config, plan)

    def withdraw_import(self, source: str) -> int:
        return people.withdraw_import(self.conn, self.config, source)

    # -- state

    def status(self) -> dict:
        one = lambda sql: self.conn.execute(sql).fetchone()[0]  # noqa: E731
        return {
            "database": str(self.config.database), "config": str(self.config.path),
            "sites": [s.__dict__ for s in self.sites()],
            "records": dict(self.conn.execute("SELECT kind, count(*) FROM record WHERE gone_at IS NULL GROUP BY kind "
                                              "ORDER BY kind").fetchall()),
            "gone": one("SELECT count(*) FROM record WHERE gone_at IS NOT NULL"),
            "files": one("SELECT count(*) FROM file WHERE current = 1 AND path IS NOT NULL"),
            "files_here": one("SELECT count(*) FROM file WHERE present = 1"),
            "files_read": one("SELECT count(DISTINCT file_id) FROM text JOIN unit USING (text_id) "
                              "WHERE source = 'extracted'"),
            "texts": one("SELECT count(*) FROM text"),
            "texts_embedded": one("SELECT count(DISTINCT text_id) FROM embedding"),
            "summaries": one("SELECT count(*) FROM text WHERE source = 'summary'"),
            "persons": one("SELECT count(*) FROM person"),
            "suggestions": self.count_suggestions(),
            "views": one("SELECT count(*) FROM view"),
            "jobs": len(self.jobs(active=True)),
        }

    def coverage_log(self, site: str | None = None, limit: int = 100, events: bool = False) -> list[dict]:
        where, params = ["1"], []
        if site:
            self.config.site(site)
            where.append("s.name = ?")
            params.append(site)
        if not events:
            where.append("NOT (s.kind = 'indico' AND c.selector LIKE 'event:%')")
        return [dict(r) for r in self.conn.execute(
            f"SELECT s.name AS site, c.selector, c.first_day, c.last_day, c.depth, c.state, c.asked_at, c.found, "
            f"c.error FROM coverage c JOIN site s USING (site_id) WHERE {' AND '.join(where)} "
            f"ORDER BY c.asked_at DESC, c.coverage_id DESC LIMIT ?", (*params, limit))]

    def doctor(self) -> list[tuple[str, str]]:
        """What may be wrong, or missing: (level, message), level one of ok, note, problem."""
        out = []
        for program, use, needed in (
                ("git-annex", "datasets", True), ("pdftotext", "text of PDF files", False),
                ("pandoc", "text of Word, OpenDocument, HTML and LaTeX files", False),
                ("tesseract", "text of images and scans", False),
                ("soffice", "text of old Office and OpenDocument slides", False)):
            found = shutil.which(program)
            out.append(("ok", f"{program}: {found}") if found else
                       ("problem" if needed else "note", f"{program} is not installed ({use})"))
        for module, extra, use in (("pptx", "pptx", "text of PowerPoint files"), ("flask", "web", "the web UI"),
                                   ("textual", "tui", "the TUI"), ("llm", "llm", "summaries")):
            from importlib.util import find_spec
            if find_spec(module) is None:
                out.append(("note", f"indiocdb[{extra}] is not installed ({use})"))
        self.conn.execute("SELECT 1")
        broken = self.conn.execute("PRAGMA quick_check").fetchone()[0]
        out.append(("ok", "the database is sound") if broken == "ok" else ("problem", f"the database: {broken}"))
        out.append(("ok", "sqlite-vec is used") if vectors.attach(self.conn, self.config) else
                   ("note", "sqlite-vec is not used: vectors are compared in Python, which is slow for many"))
        out.append(("ok", "settings: " + (", ".join(map(str, self.config.files)) or "none")))
        for name, given in (("embed", self.config.embed), ("summarize", self.config.summarize)):
            for s in given:
                where = f"{s.model} at {s.url}" if s.url else f"{s.model} of llm"
                if s not in usable(given):
                    out.append(("note", f"[[{name}]] {where} is never used: it is of another identity than the first "
                                        "one, or is not trusted though the first one is"))
                elif s.trusted and not is_local(s.url):
                    out.append(("note", f"[[{name}]] {where} is trusted, and not on this computer as far as can be "
                                        "told: protected texts are sent to it. Being allowed to read a document does "
                                        "not mean being allowed to send it out"))
        for s in self.config.sites.values():
            if not annex.is_dataset(s.dataset):
                out.append(("note", f"{s.name}: nothing fetched yet"))
                continue
            indexed = self.conn.execute("SELECT indexed_commit FROM site WHERE name = ?", (s.name,)).fetchone()
            if indexed is None or indexed[0] != annex.head(s.dataset):
                out.append(("note", f"{s.name}: the dataset has changes that are not indexed (indiocdb index)"))
            if annex.run(s.dataset, "status", "--porcelain").strip():
                out.append(("note", f"{s.name}: {s.dataset} has changes that are not committed"))
        for r in self.conn.execute("SELECT name FROM site"):
            if r["name"] not in self.config.sites:
                out.append(("note", f"the index has a site {r['name']} that is not in the configuration"))
        return out


def window(days: Range) -> dict[str, str]:
    """Days as a job's arguments."""
    return {k: d.isoformat() for k, d in zip(("since", "until"), days, strict=True) if d}


# -- doing jobs ------------------------------------------------------------------------------------


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _told(moved: file_work.Moved, verb: str) -> str:
    out = [f"{_plural(len(moved.done), 'file')} {verb}"]
    if moved.already:
        out.append(f"{moved.already} already")
    if moved.skipped:
        out.append(f"{len(moved.skipped)} skipped")
    if moved.failed:
        out.append(f"{len(moved.failed)} failed")
    return ", ".join(out)


def _ask_taxa(work: Work, s: SiteConfig, category: int) -> int:
    annex.ensure(s.dataset, s.name)
    with annex.lock(s.dataset, s.name):
        backend = base.make(s)
        asked = backend.taxa() if s.backend == "docdb" else backend.taxa(category=category)
        fetching._index(work, s)
    for w in asked.warnings:
        work.warn(f"{s.name}: {w}")
    return len(asked.found)


def perform(work: Work, kind: str, args: dict) -> str:
    """Do a job; what it came to, for people."""
    conn, config = work.conn, work.config
    if kind == "fetch":
        site = config.site(args["site"])
        selector = fetching.resolve(conn, site, args["selector"])
        days = tuple(date.fromisoformat(args[k]) if args.get(k) else None for k in ("since", "until"))
        work.access = {k: args[k] for k in ("access_key", "access_key_pass") if args.get(k)}
        if args.get("yes"):
            work.agree = lambda requests, what: True
        got = fetching.fetch(work, site, selector, days, depth=args.get("depth", "full"),
                             versions=args.get("versions", "latest"), force=bool(args.get("force")))
        told = [f"{site.name} {selector}: {got.found} found, {got.fetched} fetched, {got.new} new, "
                f"{_plural(got.requests, 'request')}"]
        if got.refused:
            told.append(f"{got.refused} refused")
        if got.failed:
            told.append(f"{got.failed} failed")
        stages = [k for k in ("files", "text", "embed", "summarize", "drop") if args.get(k)]
        if stages:
            told += _stages(work, fetching.descendants(conn, got.uris), stages, args.get("types"))
        return "; ".join(told)
    if kind == "index":
        sites = [config.site(args["site"])] if args.get("site") else list(config.sites.values())
        told, changed = [], False
        for site in sites:
            if annex.is_dataset(site.dataset):
                with annex.lock(site.dataset, site.name):
                    stats = core.index(conn, site, config, full=bool(args.get("full")), progress=work.say)
                changed |= stats.accounts
                for w in stats.warnings:
                    work.warn(f"{site.name}: {w}")
                told.append(f"{site.name}: {_plural(stats.records, 'record')} indexed, {stats.new} new")
        if changed or args.get("full"):
            people.match(conn, config)
        return "; ".join(told) or "nothing to index"
    if kind == "taxa":
        return f"{_ask_taxa(work, config.site(args['site']), int(args.get('category', 0)))} topics or categories"
    if kind == "match":
        found = people.match(conn, config)
        return f"{_plural(len(found.clusters), 'person', 'persons')}"
    ids, _, _ = select(conn, config, args["query"]) if args.get("query") is not None else (None, 0, [])
    if ids is None and args.get("uris"):
        ids = [by_uri(conn, u) for u in args["uris"]]
        if args.get("deep"):
            ids = fetching.descendants(conn, args["uris"])
    types = args.get("types") or _types(args.get("query"))
    if kind in ("get", "drop"):
        if args.get("file"):
            chosen = [args["file"]]
        else:
            chosen = file_work.of_records(conn, ids or [], types)
        moved = (file_work.get if kind == "get" else file_work.drop)(work, chosen)
        _complain(work, moved)
        told = [_told(moved, "here" if kind == "get" else "dropped")]
        if kind == "get":
            stages = [k for k in ("text", "embed", "summarize", "drop") if args.get(k)]
            if "text" in stages:
                read = file_work.read(work, chosen)
                _complain(work, read)
                told.append(_told(read, "read"))
            whose = ids if ids is not None else [r[0] for r in conn.execute(
                "SELECT record_id FROM file WHERE file_id = ?", (args["file"],))]
            told += _stages(work, whose, [s for s in stages if s not in ("text", "drop")], types)
            if "drop" in stages:
                told.append(_told(file_work.drop(work, chosen), "dropped"))
        return "; ".join(told)
    if kind == "extract":
        moved = file_work.read(work, file_work.of_records(conn, ids or [], types), redo=bool(args.get("redo")))
        _complain(work, moved)
        return _told(moved, "read")
    if kind == "embed":
        done = vectors.embed(work, ids)
        return f"{_plural(done.texts, 'text')} embedded, {_plural(done.sent, 'piece')} sent"
    if kind == "summarize":
        return _summarize(work, ids or [], bool(args.get("redo")))
    raise UsageError(f"no job {kind!r}")


def _types(query: str | None) -> list[str] | None:
    """A ``type:`` in a query for files also chooses among them (section 7.1)."""
    if not query:
        return None
    from .query.parse import And, Term, parse
    tree = parse(query)
    parts = tree.parts if isinstance(tree, And) else (tree,)
    found = [v for p in parts if isinstance(p, Term) and p.key == "type" for v in p.values]
    return found or None


def _complain(work: Work, moved: file_work.Moved) -> None:
    for why in list(moved.failed.values())[:20]:
        work.warn(why)
    for why in list(moved.skipped.values())[:20]:
        if not why.endswith(": no text"):
            work.warn(why)


def _stages(work: Work, ids: list[int], stages: list[str], types: list[str] | None) -> list[str]:
    """Take records through the stages after fetching (section 2, D5)."""
    told = []
    if {"files", "text"} & set(stages):
        chosen = file_work.of_records(work.conn, ids, types)
        moved = file_work.get(work, chosen)
        _complain(work, moved)
        told.append(_told(moved, "here"))
        if "text" in stages:
            read = file_work.read(work, chosen)
            _complain(work, read)
            told.append(_told(read, "read"))
            if "drop" in stages:
                told.append(_told(file_work.drop(work, chosen), "dropped"))
    if "summarize" in stages:
        told.append(_summarize(work, ids, False))
    if "embed" in stages:  # last, so that the summaries are embedded too
        done = vectors.embed(work, ids)
        told.append(f"{_plural(done.texts, 'text')} embedded")
    return told


def _summarize(work: Work, ids: list[int], redo: bool) -> str:
    from .text.summarize import summarize
    done = summarize(work, ids, redo)
    for why in done.failed[:20]:
        work.warn(why)
    told = [f"{_plural(done.done, 'summary', 'summaries')} made (about {done.tokens} tokens)"]
    told += [f"{n} {what}" for n, what in ((done.already, "there already"), (done.short, "too short"),
                                           (done.withheld, "withheld"), (len(done.failed), "failed")) if n]
    return ", ".join(told)


def person_query(name: str) -> str:
    return f"person:{quote(name)}"


Tell = Callable[[str, int | None, int | None], None]
