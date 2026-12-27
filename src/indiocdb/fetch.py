# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fetching metadata by selector (sections 4.1 to 4.4)."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from . import IndiocdbError, UsageError, coverage, people
from .backends import annex
from .backends.base import Asked, make
from .config import SiteConfig, Track
from .db import batches, marks
from .indexer import core, indico
from .indexer.rows import local_time, name_key
from .query.dates import Range, local_time_day, parse_iso, parse_range
from .selector import TAXON, Selector, parse
from .work import NeedsConfirmation, Work

BATCH = 50


@dataclass
class Fetched:
    """What a fetch came to."""

    site: str
    selector: str
    #: The records the selector names, here now.
    uris: list[str] = field(default_factory=list)
    found: int = 0
    #: How many of them were asked for (the others were here and fresh enough).
    fetched: int = 0
    new: int = 0
    requests: int = 0
    refused: int = 0
    failed: int = 0


@dataclass
class Estimate:
    site: str
    selector: str
    found: int
    todo: int
    requests: int


# -- selectors --------------------------------------------------------------------------------


def resolve(conn: sqlite3.Connection, site: SiteConfig, text: str) -> Selector:
    """A selector from what the user wrote: a page's URL, a number, or a name known here."""
    if text.startswith(("http://", "https://")):
        return make(site).from_url(text)
    selector = parse(text, site.backend)
    if selector.name is None:
        return selector
    found = named(conn, site, selector.kind, selector.name)
    if len(found) == 1:
        return Selector(selector.kind, int(found[0][0]))
    if not found:
        hint = {"author": f"indiocdb fetch {site.name} authors", "category": "see indiocdb taxa"}.get(
            selector.kind, f"indiocdb taxa {site.name} --remote")
        raise UsageError(f"no {selector.kind} named {selector.name!r} is known at {site.name} (try: {hint})")
    raise UsageError(f"{selector.name!r} may be: " + "; ".join(f"{selector.kind}:{n} {name}" for n, name in found[:20]))


def named(conn: sqlite3.Connection, site: SiteConfig, kind: str, name: str) -> list[tuple[str, str]]:
    """The taxa or authors ``(number, name)`` with a name: those equal to it, else those containing it."""
    if kind == "author":
        rows = [(r["key"][3:], r["display_name"], r["name_key"]) for r in conn.execute(
            "SELECT a.key, a.display_name, a.name_key FROM account a JOIN site s USING (site_id) "
            "WHERE s.name = ? AND a.key LIKE 'id:%' ORDER BY a.account_id", (site.name,))]
        want = name_key(name)
    else:
        rows = [(r["native_id"], r["name"], r["name"].casefold()) for r in conn.execute(
            "SELECT t.native_id, t.name FROM taxon t JOIN site s USING (site_id) WHERE s.name = ? AND t.kind = ? "
            "ORDER BY t.taxon_id", (site.name, TAXON[kind]))]
        want = name.casefold()
    return [r[:2] for r in rows if r[2] == want] or [r[:2] for r in rows if want and want in r[2]]


# -- what needs fetching ------------------------------------------------------------------------


def allowed_age(first: str | None, last: str | None, today: date) -> timedelta | None:
    """How old the copy of an Indico event may be before it is asked for again; None: any age."""
    if not first:
        return None
    start, end = date.fromisoformat(first), date.fromisoformat(last or first)
    if start - timedelta(days=2) <= today <= end + timedelta(days=2):
        return timedelta(hours=1)
    if today < start <= today + timedelta(days=30):
        return timedelta(days=1)
    if today - timedelta(days=30) <= end < today:
        return timedelta(days=3)
    return None


def stale_events(work: Work, site: SiteConfig, site_id: int, events: Iterable[int], listed: dict[int, tuple],
                 force: bool = False) -> list[int]:
    """The events to fetch: not here in full, changed in the listing, or too old (section 4.4).

    ``listed`` has the (title, start, end) the listing gave.
    """
    conn, now, today = work.conn, datetime.now(UTC), work.config.today()
    ctx = core.context(site, work.config)
    out = []
    for n in events:
        row = conn.execute("SELECT depth, title, start_at, end_at, first_day, last_day FROM record WHERE uri = ?",
                           (indico.event_uri(ctx, n),)).fetchone()
        if force or row is None or row["depth"] != "full":
            out.append(n)
            continue
        if n in listed and listed[n] != (row["title"], row["start_at"], row["end_at"]):
            out.append(n)
            continue
        age = allowed_age(row["first_day"], row["last_day"], today)
        asked = coverage.latest(conn, site_id, [f"event:{n}"])
        if age is not None and (asked is None or now - parse_iso(asked["asked_at"]) > age):
            out.append(n)
    return out


def _listing(site: SiteConfig, ctx, category: int) -> dict[int, tuple]:
    data = annex.read_json(site.dataset / site.prefix / f"category/{category}/category.json") or {}
    rows, _ = indico.category(ctx, data, "")
    return {int(r.native_id): (r.title, r.start_at, r.end_at) for r in rows}


# -- fetching -----------------------------------------------------------------------------------------


def _index(work: Work, site: SiteConfig) -> core.Stats:
    stats = core.index(work.conn, site, work.config, progress=work.say)
    if stats.accounts:
        people.match(work.conn, work.config)
    for w in stats.warnings:
        work.warn(f"{site.name}: {w}")
    return stats


def _message(site: SiteConfig, selector: Selector, days: Range) -> str:
    window = "" if days == (None, None) else f" {days[0] or ''}..{days[1] or ''}"
    return f"indiocdb fetch {site.name} {selector}{window}"


def estimate(work: Work, site: SiteConfig, selector: Selector, days: Range = (None, None), depth: str = "full",
             force: bool = False) -> Estimate:
    """What a fetch would ask for, found out by asking for the listing only; nothing is changed."""
    site_id = core.ensure_site(work.conn, site)
    if selector.kind in ("calendar", "authors"):
        return Estimate(site.name, str(selector), 1, 1, 1)
    rows = make(site).count(selector, *days)
    if site.backend == "docdb":
        todo = len(_changed_documents(work.conn, site, work.config, rows))
        return Estimate(site.name, str(selector), len(rows), todo, 2 + todo)
    pages = 0 if selector.kind == "event" else 1 + len(rows) // 1000
    todo = 0 if depth == "list" else len(stale_events(work, site, site_id, [n for n, _ in rows], {}, force))
    return Estimate(site.name, str(selector), len(rows), todo, pages + todo)


def _changed_documents(conn, site: SiteConfig, config, rows: list[tuple[int, str]]) -> list[int]:
    out = []
    for docid, mark in rows:
        version, _, modified = mark.partition(" ")
        have = conn.execute("SELECT version, modified_at FROM record WHERE uri = ?",
                            (f"docdb:{site.canonical}/doc/{docid}",)).fetchone()
        if have is None or not mark or (str(have["version"]), have["modified_at"]) != (
                version, local_time(modified, site.zone)):
            out.append(docid)
    return out


def fetch(work: Work, site: SiteConfig, selector: Selector, days: Range = (None, None), *, depth: str = "full",
          versions: str = "latest", force: bool = False) -> Fetched:
    """Ask a site for what a selector names, keep it in the dataset and index it."""
    if depth == "list" and not (site.backend == "indico" and selector.kind == "category"):
        raise UsageError("only an Indico category has a listing without its records; leave out --depth list")
    if selector.kind == "changed" and days[0] is None:
        raise UsageError("'changed' needs a first day (--since DAY, or --when this-month)")
    if work.access and site.backend != "indico":
        raise UsageError(f"{site.name} is no Indico site: it has no access keys")
    annex.ensure(site.dataset, site.name)
    site_id = core.ensure_site(work.conn, site)
    with annex.lock(site.dataset, site.name):
        _index(work, site)  # what another program may have brought in
        try:
            if site.backend == "docdb":
                return _docdb(work, site, site_id, selector, days, versions)
            return _indico(work, site, site_id, selector, days, depth, force)
        except IndiocdbError as exc:
            if not isinstance(exc, (NeedsConfirmation, UsageError)):
                coverage.add(work.conn, site_id, str(selector), days, depth, "failed", error=str(exc))
            raise


def _refusals(asked: Asked) -> tuple[str, str | None]:
    """The state and note of a coverage row.  A record refused for good does not make it partial, or what
    the user may not see would be asked for for ever."""
    passing = [n for n in asked.denied if n not in asked.gone]
    notes = []
    if asked.gone:
        notes.append(f"{len(asked.gone)} refused: " + ", ".join(map(str, sorted(asked.gone)[:20])))
    if passing:
        notes.append(f"{len(passing)} failed: " + "; ".join(asked.denied[n] for n in passing[:5]))
    return "partial" if passing else "ok", "; ".join([*notes, *asked.warnings[:5]]) or None


def _docdb(work: Work, site: SiteConfig, site_id: int, selector: Selector, days: Range, versions: str) -> Fetched:
    backend = make(site)
    out = Fetched(site.name, str(selector))
    if selector.kind in ("calendar", "authors"):
        asked = getattr(backend, selector.kind)(work.say)
        days = (None, None)
    else:
        if selector.kind != "doc":
            work.say(f"{site.name}: searching")
            rows = backend.count(selector, *days)
            todo = len(_changed_documents(work.conn, site, work.config, rows))
            work.confirm(2 + todo, f"{site.name} {selector}: {todo} new or changed documents of {len(rows)}")
            work.check()
        asked = backend.fetch(selector, *days, versions, _message(site, selector, days), work.say)
        out.uris = [f"docdb:{site.canonical}/doc/{n}" for n in asked.found if n not in asked.denied]
    if selector.kind != "authors":  # new documents, or a new calendar, may tell of events
        links = backend.link_sessions(work.say)
        asked.requests += links.requests
        asked.warnings += links.warnings
    stats = _index(work, site)
    core.mark_gone(work.conn, [f"docdb:{site.canonical}/doc/{n}" for n in asked.gone])
    core.mark_offered(work.conn, out.uris)
    state, note = _refusals(asked)
    coverage.add(work.conn, site_id, str(selector), days, "full", state, len(asked.found), note)
    for w in asked.warnings:
        work.warn(f"{site.name}: {w}")
    out.found, out.fetched, out.new = len(asked.found), stats.records, stats.new
    out.requests, out.refused = asked.requests, len(asked.gone)
    out.failed = len(asked.denied) - len(asked.gone)
    return out


def _indico(work: Work, site: SiteConfig, site_id: int, selector: Selector, days: Range, depth: str,
            force: bool) -> Fetched:
    backend, ctx = make(site), core.context(site, work.config)
    backend.access = work.access
    out, total = Fetched(site.name, str(selector)), Asked()
    message = _message(site, selector, days)
    if selector.kind == "event":
        todo = total.found = [selector.number]
    else:
        total = backend.listing(selector.number, *days, message, work.say)
        out.new += _index(work, site).new
        coverage.add(work.conn, site_id, str(selector), days, "list", "ok", len(total.found))
        core.mark_offered(work.conn, [indico.event_uri(ctx, n) for n in total.found])
        core.mark_gone(work.conn, _vanished(
            work, site, site_id, ctx, selector.number, days, {*total.found, *total.denied}, total.unsure))
        todo = [] if depth == "list" else stale_events(
            work, site, site_id, total.found, _listing(site, ctx, selector.number), force)
        work.confirm(len(todo), f"{site.name} {selector}: {len(todo)} events of {len(total.found)}")
    for number, batch in enumerate(batches(todo, BATCH)):
        work.check()
        work.say(f"{site.name}: events", number * BATCH, len(todo))
        asked = backend.fetch(batch, f"{message} ({number * BATCH + len(batch)} of {len(todo)})", work.say)
        stats = _index(work, site)
        core.mark_gone(work.conn, [indico.event_uri(ctx, n) for n in asked.gone])
        got = [n for n in batch if n not in asked.denied]
        core.mark_offered(work.conn, [indico.event_uri(ctx, n) for n in got])
        for n in got:
            coverage.add(work.conn, site_id, f"event:{n}", found=1)
        total.add(asked)
        out.new += stats.new
        out.fetched += len(got)
    if depth == "full" and selector.kind == "category":
        state, note = _refusals(total)
        coverage.add(work.conn, site_id, str(selector), days, "full", state, len(total.found), note)
    elif total.denied:
        raise IndiocdbError(f"{site.name} {selector}: {next(iter(total.denied.values()))}")
    for w in [*total.warnings, *(why for n, why in total.denied.items() if n not in total.gone)][:20]:
        work.warn(f"{site.name}: {w}")
    out.uris = [indico.event_uri(ctx, n) for n in total.found if n not in total.denied]
    out.found, out.requests, out.refused = len(total.found), total.requests, len(total.gone)
    out.failed = len(total.denied) - len(total.gone)
    return out


def _vanished(work: Work, site: SiteConfig, site_id: int, ctx, category: int, days: Range,
              listed: set[int], unsure: bool = False) -> list[str]:
    """The events here that a fresh listing of their category and days should have named but did not.

    The site judges days in a zone of its own, so events at the window's very ends are left alone.  So are
    protected ones if the listing is ``unsure``: they may only want an access key.
    """
    first = (days[0] + timedelta(days=1)).isoformat() if days[0] else "0000"
    last = (days[1] if days[1] else date.today() + timedelta(days=366)) - timedelta(days=1)
    return [r["uri"] for r in work.conn.execute(
        "SELECT DISTINCT r.uri, r.native_id FROM record r JOIN record_taxon rt USING (record_id) "
        "JOIN taxon_closure c ON c.descendant = rt.taxon_id JOIN taxon t ON t.taxon_id = c.ancestor "
        "WHERE r.site_id = ? AND r.kind = 'event' AND r.gone_at IS NULL AND t.kind = 'category' AND t.native_id = ? "
        "AND r.first_day >= ? AND r.last_day <= ? " + ("AND r.protected IS NOT 1" if unsure else ""),
        (site_id, str(category), first, last.isoformat()))
        if int(r["native_id"]) not in listed]


# -- asking again ---------------------------------------------------------------------------------------


def tracked_days(work: Work, site: SiteConfig, site_id: int, selector: Selector, track: Track) -> Range:
    """The days a tracked selector is asked for now (section 4.4)."""
    days = parse_range(track.window, work.config.today(), work.config.week_start) if track.window else (None, None)
    if site.backend != "docdb" or selector.kind in ("calendar", "authors", "doc"):
        return days
    last = coverage.latest(work.conn, site_id, [str(selector)])
    if last is None or not coverage.covered(work.conn, site, site_id, selector,
                                            (days[0], local_time_day(last["asked_at"], site.zone))):
        return days
    # one day less: the site knows days only, and its clock may differ
    since = local_time_day(last["asked_at"], site.zone) - timedelta(days=1)
    return max(since, days[0]) if days[0] else since, days[1]


def descendants(conn: sqlite3.Connection, uris: list[str]) -> list[int]:
    """The records with these URIs and all that is in them."""
    out: list[int] = []
    for some in batches(uris):
        out += [r[0] for r in conn.execute(
            f"WITH RECURSIVE down(id) AS (SELECT record_id FROM record WHERE uri IN ({marks(some)}) UNION "
            "SELECT r.record_id FROM record r JOIN down ON r.parent_id = down.id) SELECT id FROM down", some)]
    return out
