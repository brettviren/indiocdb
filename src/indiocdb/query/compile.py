# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Queries as SQL, with bound parameters only (section 7.1)."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import date

from .. import UsageError
from ..config import Config
from ..db import marks
from ..indexer.rows import name_key
from .dates import instants, parse_range
from .parse import And, Node, Not, Or, Term, Text, expand, parse, walk

ROLES = {"speaker": ("speaker",), "author": ("author", "coauthor"), "submitter": ("submitter", "creator"),
         "chair": ("chair", "convener", "moderator")}

SORTS = {
    "date": "r.first_day IS NULL, r.first_day, r.start_at IS NULL, r.start_at, r.uri",
    "-date": "r.first_day IS NULL, r.first_day DESC, r.start_at DESC, r.uri",
    "modified": "r.modified_at IS NULL, r.modified_at DESC, r.uri",
    "created": "coalesce(r.created_at, r.seen_at) DESC, r.uri",
    "seen": "r.seen_at DESC, r.uri",
    "title": "r.title COLLATE NOCASE, r.uri",
}


@dataclass
class Compiled:
    """A condition on ``record AS r``."""

    where: str
    params: list
    tree: Node
    #: What the user should know: a name fits several persons, a taxon is not known here ...
    notes: list[str] = field(default_factory=list)


def compile_query(conn: sqlite3.Connection, config: Config, query: str | Node, today: date | None = None,
                  hide_gone: bool = True) -> Compiled:
    tree = expand(parse(query) if isinstance(query, str) else query, config.scopes)
    compiler = _Compiler(conn, config, today or config.today())
    where, params = compiler.node(tree)
    if hide_gone and not any(isinstance(n, Term) and n.key == "is" and "gone" in n.values for n in walk(tree)):
        where = f"r.gone_at IS NULL AND ({where})"
    return Compiled(where, params, tree, compiler.notes)


# -- names ---------------------------------------------------------------------------------------


def find_persons(conn: sqlite3.Connection, name: str) -> list[str]:
    """The persons a name (or an ID, or ``me``) stands for."""
    if name.lower() == "me":
        found = [r[0] for r in conn.execute("SELECT person_id FROM person WHERE is_me = 1")]
        if not found:
            raise UsageError("nobody is marked as you: indiocdb people me ACCOUNT")
        return found
    row = conn.execute("SELECT person_id FROM person WHERE person_id = ?1 UNION "
                       "SELECT person_id FROM person_alias WHERE old_id = ?1", (name.lower(),)).fetchone()
    if row:
        return [row[0]]
    key = name_key(name)
    if not key:
        return []
    exact = {r[0] for r in conn.execute(
        "SELECT pa.person_id FROM person_account pa JOIN account a USING (account_id) WHERE a.name_key = ?", (key,))}
    exact |= {r["person_id"] for r in conn.execute("SELECT person_id, display_name FROM person WHERE named_by_user = 1")
              if name_key(r["display_name"]) == key}
    if exact:
        return sorted(exact)
    words = set(key.split())  # part of a name, such as a last name
    return sorted({r["person_id"] for r in conn.execute(
        "SELECT pa.person_id, a.name_key FROM person_account pa JOIN account a USING (account_id) "
        "WHERE a.name_key LIKE ?", (f"%{max(words, key=len)}%",)) if words <= set(r["name_key"].split())})


def find_taxa(conn: sqlite3.Connection, kind: str, value: str, site: str | None = None) -> list[int]:
    """The taxa of a kind with a number or a name (equal, else containing it)."""
    where, params = "t.kind = ?", [kind]
    if site:
        where, params = where + " AND s.name = ?", [*params, site]
    sql = f"SELECT t.taxon_id FROM taxon t JOIN site s USING (site_id) WHERE {where} AND "
    if value.isdigit():
        return [r[0] for r in conn.execute(sql + "t.native_id = ?", (*params, value))]
    exact = [r[0] for r in conn.execute(sql + "t.name = ? COLLATE NOCASE", (*params, value))]
    return exact or [r[0] for r in conn.execute(sql + "instr(lower(t.name), lower(?)) > 0", (*params, value))]


def split_under(value: str) -> tuple[str, str, str]:
    """``SITE/KIND/NUMBER``."""
    parts = value.split("/")
    if len(parts) != 3 or not all(parts):
        raise UsageError(f"under:{value}: write SITE/KIND/NUMBER, such as bnl-indico/category/201")
    kind = {"type": "doctype"}.get(parts[1], parts[1])
    if kind not in ("topic", "category", "eventgroup", "doctype", "keyword"):
        raise UsageError(f"under:{value}: {parts[1]!r} is not topic, category, eventgroup, doctype or keyword")
    return parts[0], kind, parts[2]


def split_account(value: str) -> tuple[str, str]:
    site, slash, key = value.partition("/")
    if not slash or not key:
        raise UsageError(f"account:{value}: write SITE/KEY, such as dune-docdb/id:77")
    return site, key


_MEDIA = {"pdf": ("application/pdf",), "pptx": ("%presentationml%",), "docx": ("%wordprocessingml%",),
          "xlsx": ("%spreadsheetml%",), "html": ("text/html",), "txt": ("text/plain",)}


def file_type(values) -> tuple[str, list]:
    """A condition on ``file AS f``: one of some types, by extension or media type."""
    tests, params = [], []
    for v in values:
        v = v.lower().lstrip(".")
        escaped = v.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
        if "/" in v:
            tests.append("f.media_type = ?")
            params.append(v)
            continue
        tests.append("lower(f.name) LIKE ? ESCAPE '\\'")
        params.append("%." + escaped)
        for media in _MEDIA.get(v, ()):
            tests.append("f.media_type LIKE ?")
            params.append(media)
    return "(" + " OR ".join(tests) + ")", params


def match_word(word: str, phrase: bool = False, column: str | None = None) -> str | None:
    """A word (or phrase) as an FTS5 expression: quoted, so that nothing in it is FTS5's own syntax.
    None if it has no letter or digit, so nothing to look for."""
    prefix = "*" if word.endswith("*") and not phrase else ""
    word = (word.rstrip("*") if prefix else word).replace("\0", " ")  # which would end the expression
    if not any(c.isalnum() for c in word):
        return None
    quoted = '"' + word.replace('"', '""') + '"' + prefix
    return f"{column} : {quoted}" if column else quoted


_IN_TEXT = ("r.record_id IN (SELECT t.record_id FROM chunk_fts JOIN chunk c ON c.chunk_id = chunk_fts.rowid "
            "JOIN unit u USING (unit_id) JOIN text t USING (text_id) WHERE chunk_fts MATCH ?)")

_TEXT_WITH = "EXISTS (SELECT 1 FROM text t JOIN unit u USING (text_id) WHERE t.record_id = r.record_id AND {})"
_HAS = {
    "file": "EXISTS (SELECT 1 FROM file f WHERE f.record_id = r.record_id AND f.current = 1 AND f.path IS NOT NULL)",
    "local": "EXISTS (SELECT 1 FROM file f WHERE f.record_id = r.record_id AND f.current = 1 AND f.present = 1)",
    "text": _TEXT_WITH.format("t.source = 'extracted'"),
    "summary": _TEXT_WITH.format("t.source = 'summary'"),
    "minutes": _TEXT_WITH.format("t.source = 'minutes'"),
}
_IS = {"protected": "r.protected IS NOT 0", "public": "r.protected = 0", "gone": "r.gone_at IS NOT NULL",
       "listed": "r.depth = 'list'"}


def _empty(node: Node) -> bool:
    return isinstance(node, Text) and match_word(node.words, node.phrase) is None


class _Compiler:
    def __init__(self, conn: sqlite3.Connection, config: Config, today: date) -> None:
        self.conn, self.config, self.today = conn, config, today
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def node(self, node: Node) -> tuple[str, list]:
        if isinstance(node, (And, Or)):
            # bare punctuation says nothing: under "or" it must not stand for every record
            told = [p for p in node.parts if not _empty(p)]
            if not told:
                return "1", []
            parts = [self.node(p) for p in told]
            glue = " AND " if isinstance(node, And) else " OR "
            return "(" + glue.join(sql for sql, _ in parts) + ")", [x for _, params in parts for x in params]
        if isinstance(node, Not):
            if _empty(node.part):
                return "1", []
            sql, params = self.node(node.part)
            return f"NOT ({sql})", params
        if isinstance(node, Text):
            match = match_word(node.words, node.phrase)
            return (_IN_TEXT, [match]) if match else ("1", [])
        return getattr(self, "_" + node.key)(node.values)

    def _site(self, values):
        for v in values:
            self.config.site(v)
        return (f"r.site_id IN (SELECT site_id FROM site WHERE name IN ({marks(values)}))", list(values))

    def _backend(self, values):
        return f"r.site_id IN (SELECT site_id FROM site WHERE kind IN ({marks(values)}))", list(values)

    def _kind(self, values):
        return f"r.kind IN ({marks(values)})", list(values)

    def _below(self, taxa: list[int]) -> tuple[str, list]:
        if not taxa:
            return "0", []
        return (f"EXISTS (SELECT 1 FROM record_taxon rt JOIN taxon_closure tc ON tc.descendant = rt.taxon_id "
                f"WHERE rt.record_id = r.record_id AND tc.ancestor IN ({marks(taxa)}))", taxa)

    def _under(self, values):
        taxa = []
        for v in values:
            site, kind, native = split_under(v)
            self.config.site(site)
            found = [r[0] for r in self.conn.execute(
                "SELECT t.taxon_id FROM taxon t JOIN site s USING (site_id) WHERE s.name = ? AND t.kind = ? "
                "AND t.native_id = ?", (site, kind, native.casefold() if kind == "keyword" else native))]
            if not found:
                self.note(f"{v} is not known here yet")
            taxa += found
        return self._below(taxa)

    def _named_taxon(self, kind: str, values, what: str | None = None):
        taxa = []
        for v in values:
            found = find_taxa(self.conn, kind, v)
            if not found:
                self.note(f"no {what or kind} {v!r} is known here yet")
            taxa += found
        return self._below(taxa)

    def _topic(self, values):
        return self._named_taxon("topic", values)

    def _category(self, values):
        return self._named_taxon("category", values)

    def _doctype(self, values):
        return self._named_taxon("doctype", values, "document type")

    def _keyword(self, values):
        taxa = [r[0] for r in self.conn.execute(
            f"SELECT taxon_id FROM taxon WHERE kind = 'keyword' AND native_id IN ({marks(values)})",
            [v.casefold() for v in values])]
        return self._below(taxa)

    def _people(self, values, roles: tuple[str, ...] | None = None):
        persons = []
        for v in values:
            found = find_persons(self.conn, v)
            if not found:
                self.note(f"nobody named {v!r} is known here yet")
            elif len(found) > 1:
                self.note(f"{v!r} fits {len(found)} persons; all of them are included")
            persons += found
        if not persons:
            return "0", []
        role = f" AND ra.role IN ({marks(roles)})" if roles else ""
        return (f"EXISTS (SELECT 1 FROM record_account ra JOIN person_account pa USING (account_id) "
                f"WHERE ra.record_id = r.record_id AND pa.person_id IN ({marks(persons)}){role})",
                [*persons, *(roles or ())])

    def _person(self, values):
        return self._people(values)

    def _speaker(self, values):
        return self._people(values, ROLES["speaker"])

    def _author(self, values):
        return self._people(values, ROLES["author"])

    def _submitter(self, values):
        return self._people(values, ROLES["submitter"])

    def _chair(self, values):
        return self._people(values, ROLES["chair"])

    def _account(self, values):
        tests, params = [], []
        for v in values:
            site, key = split_account(v)
            self.config.site(site)
            tests.append("(s.name = ? AND a.key = ?)")
            params += [site, key]
        return ("EXISTS (SELECT 1 FROM record_account ra JOIN account a USING (account_id) JOIN site s "
                f"ON s.site_id = a.site_id WHERE ra.record_id = r.record_id AND ({' OR '.join(tests)}))", params)

    def _ranges(self, values):
        return [parse_range(v, self.today, self.config.week_start) for v in values]

    def _when(self, values):
        tests, params = [], []
        for first, last in self._ranges(values):
            parts = ["r.first_day IS NOT NULL"]
            if last:
                parts.append("r.first_day <= ?")
                params.append(last.isoformat())
            if first:
                parts.append("r.last_day >= ?")
                params.append(first.isoformat())
            tests.append(" AND ".join(parts))
        return "(" + " OR ".join(f"({t})" for t in tests) + ")", params

    def _instants(self, column: str, values):
        tests, params = [], []
        for days in self._ranges(values):
            start, end = instants(days, self.config.zone)
            parts = [f"{column} IS NOT NULL"]
            if start:
                parts.append(f"{column} >= ?")
                params.append(start)
            if end:
                parts.append(f"{column} < ?")
                params.append(end)
            tests.append(" AND ".join(parts))
        return "(" + " OR ".join(f"({t})" for t in tests) + ")", params

    def _modified(self, values):
        return self._instants("r.modified_at", values)

    def _created(self, values):
        return self._instants("r.created_at", values)

    def _seen(self, values):
        return self._instants("r.seen_at", values)

    def _type(self, values):
        test, params = file_type(values)
        return (f"EXISTS (SELECT 1 FROM file f WHERE f.record_id = r.record_id AND f.current = 1 "
                f"AND f.path IS NOT NULL AND {test})", params)

    def _title(self, values):
        tests, params = [], []
        for v in values:
            words = [w for w in v.split() if any(c.isalnum() for c in w)]
            tests.append("(" + (" AND ".join("r.title LIKE ? ESCAPE '\\'" for _ in words) or "1") + ")")
            params += ["%" + w.rstrip("*").replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
                       for w in words]
        return "(" + " OR ".join(tests) + ")", params

    def _has(self, values):
        return "(" + " OR ".join(_HAS[v] for v in values) + ")", []

    def _is(self, values):
        return "(" + " OR ".join(_IS[v] for v in values) + ")", []


def terms(tree: Node, key: str) -> list[Term]:
    return [n for n in walk(tree) if isinstance(n, Term) and n.key == key]
