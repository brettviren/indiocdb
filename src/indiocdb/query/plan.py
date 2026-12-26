# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""From a query to what to ask of which site, and what a listing rests on (sections 4.5 and 4.6)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date

from .. import coverage
from ..config import Config, SiteConfig
from ..indexer.core import ensure_site
from ..selector import Selector
from ..selector import parse as parse_selector
from .compile import find_persons, find_taxa, split_account, split_under
from .dates import Range, ago, parse_range
from .parse import Node, Not, Or, Term, Text, expand, parse

#: No more alternatives than this are planned for.
MOST = 64
_PEOPLE = ("person", "speaker", "author", "submitter", "chair")


@dataclass(frozen=True)
class Step:
    """One fetch: a selector of a site, over some days."""

    site: str
    selector: Selector
    days: Range = (None, None)

    def __str__(self) -> str:
        first, last = self.days
        window = "" if self.days == (None, None) else f" {first or ''}..{last or ''}"
        return f"{self.site} {self.selector}{window}"


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    #: Steps that what was asked before satisfies.
    satisfied: list[Step] = field(default_factory=list)
    #: What the user should know: what cannot be planned, or not filtered by the site.
    notes: list[str] = field(default_factory=list)


def alternatives(node: Node) -> list[list[Term]]:
    """The positive terms of a query as alternatives, each a list of terms that must all hold."""
    if isinstance(node, (Not, Text)):
        return [[]]
    if isinstance(node, Term):
        return [[node]]
    if isinstance(node, Or):
        return [a for p in node.parts for a in alternatives(p)][:MOST]
    out: list[list[Term]] = [[]]
    for p in node.parts:
        out = [a + b for a in out for b in alternatives(p)][:MOST]
    return out


def plan(conn: sqlite3.Connection, config: Config, query: str | Node, max_age: int | None = None,
         today: date | None = None, depth: str = "full") -> Plan:
    """What to fetch so that a query's answer is complete."""
    tree = expand(parse(query) if isinstance(query, str) else query, config.scopes)
    out, today = Plan(), today or config.today()
    found: list[Step] = []
    for terms in alternatives(tree):
        found += _Planner(conn, config, today, terms, out.notes).steps()
    for step in dict.fromkeys(found):
        site = config.site(step.site)
        done = coverage.covered(conn, site, ensure_site(conn, site), step.selector, step.days, depth, max_age)
        (out.satisfied if done else out.steps).append(step)
    out.notes = list(dict.fromkeys(out.notes))
    return out


class _Planner:
    def __init__(self, conn, config: Config, today: date, terms: list[Term], notes: list[str]) -> None:
        self.conn, self.config, self.today, self.notes = conn, config, today, notes
        self.terms: dict[str, list[tuple[str, ...]]] = {}
        for t in terms:
            self.terms.setdefault(t.key, []).append(t.values)

    def values(self, *keys: str) -> list[str]:
        return [v for k in keys for values in self.terms.get(k, ()) for v in values]

    def sites(self) -> list[SiteConfig]:
        out = list(self.config.sites.values())
        for values in self.terms.get("site", ()):
            out = [s for s in out if s.name in values]
        for values in self.terms.get("backend", ()):
            out = [s for s in out if s.backend in values]
        for values in self.terms.get("under", ()):
            out = [s for s in out if s.name in {split_under(v)[0] for v in values}]
        for values in self.terms.get("account", ()):
            out = [s for s in out if s.name in {split_account(v)[0] for v in values}]
        if "topic" in self.terms or "doctype" in self.terms:
            out = [s for s in out if s.backend == "docdb"]
        if "category" in self.terms:
            out = [s for s in out if s.backend == "indico"]
        return out

    def days(self, *keys: str) -> Range | None:
        """The days all of these terms allow, None if there is no such term."""
        first, last, any_ = None, None, False
        for key in keys:
            for values in self.terms.get(key, ()):
                ranges = [parse_range(v, self.today, self.config.week_start) for v in values]
                a = min((r[0] for r in ranges), key=lambda d: d or date.min)
                b = max((r[1] for r in ranges), key=lambda d: d or date.max)
                first = max(filter(None, (first, a)), default=None)
                last = min(filter(None, (last, b)), default=None)
                any_ = True
        return (first, last) if any_ else None

    def steps(self) -> list[Step]:
        kinds = set(self.values("kind"))
        out: list[Step] = []
        for site in self.sites():
            out += self._docdb(site, kinds) if site.backend == "docdb" else self._indico(site, kinds)
        return out

    def _accounts(self, site: SiteConfig) -> tuple[list[str], list[str]]:
        """The accounts at a site of the persons named, and the names nobody there has."""
        keys = [split_account(v)[1] for v in self.values("account")]
        missing = []
        for name in self.values(*_PEOPLE):
            found = [r[0] for p in find_persons(self.conn, name) for r in self.conn.execute(
                "SELECT a.key FROM person_account pa JOIN account a USING (account_id) JOIN site s USING (site_id) "
                "WHERE pa.person_id = ? AND s.name = ? ORDER BY a.account_id", (p, site.name))]
            keys += found
            if not found:
                missing.append(name)
        return list(dict.fromkeys(keys)), missing

    def _taxa(self, site: SiteConfig, *kinds: str) -> list[tuple[str, str]]:
        """The (kind, number) of the taxa of a site that are named."""
        out = []
        for v in self.values("under"):
            name, kind, native = split_under(v)
            if name == site.name and kind in kinds:
                out.append((kind, native))
        for key in ("topic", "category", "doctype"):
            if key in kinds:
                for v in self.values(key):
                    out += [(key, r[0]) for t in find_taxa(self.conn, key, v, site.name) for r in
                            self.conn.execute("SELECT native_id FROM taxon WHERE taxon_id = ?", (t,))]
        return [t for t in dict.fromkeys(out) if t[1].isdigit()]

    def _docdb(self, site: SiteConfig, kinds: set[str]) -> list[Step]:
        out = []
        people = any(k in self.terms for k in (*_PEOPLE, "account"))
        if (not kinds or "event" in kinds) and not people:
            groups = self._taxa(site, "topic", "doctype")
            if not groups and "topic" not in self.terms and "doctype" not in self.terms:
                out.append(Step(site.name, Selector("calendar")))
        if kinds and "document" not in kinds:
            return out
        days = self.days("when", "modified")
        window = days or (None, None)
        if people:
            keys, missing = self._accounts(site)
            if missing:
                self.notes.append(f"{site.name}: no author named {', '.join(missing)} is known; the list of authors "
                                  "may tell")
                out.append(Step(site.name, Selector("authors")))
            return out + [Step(site.name, Selector("author", int(k[3:])), window) for k in keys
                          if k.startswith("id:") and k[3:].isdigit()]
        kind_of = {"topic": "topic", "eventgroup": "eventgroup", "doctype": "type"}
        if taxa := self._taxa(site, *kind_of):
            # several kinds of taxon must all hold: any one of them finds the documents
            narrowest = next(k for k in kind_of if any(t[0] == k for t in taxa))
            return out + [Step(site.name, Selector(kind_of[k], int(n)), window) for k, n in taxa if k == narrowest]
        if any(k in self.terms for k in ("under", "topic", "doctype")):
            self.notes.append(f"{site.name}: the topic or type is not known here yet: "
                              f"indiocdb taxa {site.name} --remote")
        elif days and days[0]:
            out.append(Step(site.name, Selector("changed"), window))
        else:
            self.notes.append(f"{site.name}: name a topic, a person or a first day to fetch documents")
        return out

    def _indico(self, site: SiteConfig, kinds: set[str]) -> list[Step]:
        if kinds == {"document"}:
            return []
        numbers = [n for _, n in self._taxa(site, "category")]
        if not numbers and ("category" in self.terms or "under" in self.terms):
            self.notes.append(f"{site.name}: no such category is known here yet: indiocdb taxa {site.name} --remote")
            return []
        if not numbers:
            tracked = [parse_selector(t.selector, "indico") for t in site.track
                       if not t.selector.startswith(("http:", "https:"))]
            numbers = [str(s.number) for s in tracked if s.kind == "category" and s.number is not None]
        if not numbers:
            self.notes.append(f"{site.name}: name a category to fetch events (under:{site.name}/category/N)")
            return []
        days = self.days("when") or (None, None)
        if days == (None, None):
            self.notes.append(f"{site.name}: without when:, all years of the category are asked for")
        people = self.values(*_PEOPLE, "account")
        if people:
            self.notes.append(f"{site.name}: Indico cannot be asked by person: all events of the category in those "
                              "days are fetched to find them")
        return [Step(site.name, Selector("category", int(n)), days) for n in numbers]


# -- notes under a listing ------------------------------------------------------------------------------


@dataclass
class CoverageNote:
    """What an answer rests on at the sites it touches (section 4.5)."""

    lines: list[str]
    missing: list[Step]
    notes: list[str]

    @property
    def complete(self) -> bool:
        return not self.missing and not self.notes


def describe(conn: sqlite3.Connection, config: Config, query: str | Node, max_age: int | None = None) -> CoverageNote:
    found = plan(conn, config, query, max_age)
    lines = []
    for step, done in [(s, True) for s in found.satisfied] + [(s, False) for s in found.steps]:
        site = config.site(step.site)
        site_id = ensure_site(conn, site)
        row = coverage.latest(conn, site_id, coverage.broader(conn, site_id, site.backend, step.selector))
        what = taxon_label(conn, site, step.selector)
        if row is None:
            lines.append(f"{step.site}: {what} never fetched")
            continue
        asked = f"asked {ago(row['asked_at'])}"
        refused = f" ({row['error']})" if row["error"] and "refused" in row["error"] else ""
        lines.append(f"{step.site}: {what} {asked}{refused}" + ("" if done else ", but not for all of these days, or "
                                                               "too long ago"))
    return CoverageNote(lines, found.steps, found.notes)


def taxon_label(conn: sqlite3.Connection, site: SiteConfig, selector: Selector) -> str:
    """A selector for people: with the name of what it numbers, when that is known."""
    from ..selector import TAXON
    if selector.kind == "changed":
        return "changes"
    if selector.kind == "authors":
        return "list of authors"
    name = None
    if kind := TAXON.get(selector.kind):
        name = conn.execute("SELECT t.name FROM taxon t JOIN site s USING (site_id) WHERE s.name = ? AND t.kind = ? "
                            "AND t.native_id = ?", (site.name, kind, str(selector.number))).fetchone()
    elif selector.kind == "author":
        name = conn.execute("SELECT a.display_name FROM account a JOIN site s USING (site_id) WHERE s.name = ? "
                            "AND a.key = ?", (site.name, f"id:{selector.number}")).fetchone()
    number = f" {selector.number}" if selector.number is not None else ""
    return f"{selector.kind}{number}" + (f" ({name[0]})" if name and name[0] else "")
