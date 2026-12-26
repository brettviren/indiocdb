# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The query language, as a small tree (section 7.1)."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from .. import UsageError

#: Terms and what they are for (``indiocdb help query`` and the web UI show this).
TERMS = {
    "site": "records of these sites: site:dune-docdb,bnl-indico",
    "backend": "all sites of a kind: backend:docdb",
    "in": "a named scope of the configuration: in:dune",
    "kind": "document, event, session or contribution",
    "under": "anything below a taxon: under:bnl-indico/category/201",
    "topic": 'a DocDB topic by name or number, and those below it: topic:"Far Detector"',
    "category": 'an Indico category by name or number, and those below it: category:"DUNE"',
    "person": 'any role, through a person\'s accounts: person:"Jane Doe", person:me',
    "speaker": "one role: a speaker",
    "author": "one role: an author or co-author",
    "submitter": "one role: who submitted a document or made an event",
    "chair": "one role: who chairs or convenes",
    "account": "one account, ignoring associations: account:SITE/KEY",
    "when": "event days, or a document's last change: when:today, when:2026-12, when:-7d..+14d",
    "modified": "the day of the last change",
    "created": "the day it was made",
    "seen": "the day indiocdb first saw it",
    "type": "with a file of a type: type:pdf",
    "doctype": "a DocDB document type: doctype:Talks",
    "keyword": "with a keyword",
    "title": "words in the title: title:noise",
    "has": "file, local (a file here), text, summary or minutes",
    "is": "protected, public, gone or listed (known from a listing only)",
}
CHOICES = {
    "backend": ("docdb", "indico"),
    "kind": ("document", "event", "session", "contribution"),
    "has": ("file", "local", "text", "summary", "minutes"),
    "is": ("protected", "public", "gone", "listed"),
}


@dataclass(frozen=True)
class Term:
    key: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class Text:
    words: str
    phrase: bool = False


@dataclass(frozen=True)
class Not:
    part: Node


@dataclass(frozen=True)
class And:
    parts: tuple[Node, ...]


@dataclass(frozen=True)
class Or:
    parts: tuple[Node, ...]


Node = Term | Text | Not | And | Or
EVERYTHING = And(())

_TOKEN = re.compile(r"""
    \s*(?:
      (?P<paren>[()])
    | (?P<key>[A-Za-z][A-Za-z-]*):(?=\S)(?P<values>(?:"[^"]*"|[^\s",()]+|,)+)
    | (?P<phrase>"[^"]*")
    | (?P<word>[^\s()"]+)
    )""", re.VERBOSE)
_VALUE = re.compile(r'((?:"[^"]*"|[^,"])+)')


def _tokens(text: str):
    at = 0
    while text[at:].strip():
        m = _TOKEN.match(text, at)
        if not m:
            raise UsageError(f"the query stops making sense at {text[at:].strip()[:20]!r} (an open quote?)")
        yield m
        at = m.end()


def _term(key: str, written: str) -> Term:
    key = key.lower()
    if key not in TERMS:
        near = difflib.get_close_matches(key, TERMS, n=1, cutoff=0.5)
        raise UsageError(f"there is no term {key!r}" + (f"; did you mean {near[0]!r}?" if near else
                                                       f"; the terms are {', '.join(TERMS)}")
                         + f' (to search for the words, quote them: "{key}:{written}")')
    values = tuple(v.replace('"', "").strip() for v in _VALUE.findall(written))
    values = tuple(v for v in values if v)
    if not values:
        raise UsageError(f"{key}: needs a value")
    if key in CHOICES:
        values = tuple(v.lower() for v in values)
        for v in values:
            if v not in CHOICES[key]:
                near = difflib.get_close_matches(v, CHOICES[key], n=1)
                raise UsageError(f"{key}:{v}: " + (f"did you mean {near[0]!r}?" if near else
                                                   f"one of {', '.join(CHOICES[key])}"))
    return Term(key, values)


def parse(text: str) -> Node:
    """A query as a tree; an empty one selects everything."""
    tokens = [(m.lastgroup, m) for m in _tokens(text or "")]
    at = 0

    def word(i: int) -> str | None:
        """The operator at a place, if there is one."""
        if i < len(tokens) and tokens[i][1]["word"] and tokens[i][1]["word"].lower() in ("and", "or", "not"):
            return tokens[i][1]["word"].lower()
        return None

    def either() -> Node:
        nonlocal at
        parts = [both()]
        while word(at) == "or":
            at += 1
            parts.append(both())
        return parts[0] if len(parts) == 1 else Or(tuple(parts))

    def both() -> Node:
        nonlocal at
        parts = []
        while at < len(tokens) and tokens[at][1]["paren"] != ")" and word(at) != "or":
            if word(at) == "and":
                at += 1
                continue
            parts.append(one())
        if not parts:
            raise UsageError("the query has nothing where a term should be (around 'or', 'not' or brackets)")
        return parts[0] if len(parts) == 1 else And(tuple(parts))

    def one() -> Node:
        nonlocal at
        if at >= len(tokens):
            raise UsageError("the query ends where a term should be")
        if word(at) == "not":
            at += 1
            return Not(one())
        m = tokens[at][1]
        at += 1
        if m["paren"] == "(":
            inner = either()
            if at >= len(tokens) or tokens[at][1]["paren"] != ")":
                raise UsageError("a bracket is not closed")
            at += 1
            return inner
        if m["paren"]:
            raise UsageError("a bracket is closed that was not opened")
        if m["key"]:
            return _term(m["key"], m["values"])
        if m["phrase"]:
            return Text(m["phrase"].strip('"'), phrase=True)
        return Text(m["word"])

    if not tokens:
        return EVERYTHING
    tree = either()
    if at < len(tokens):
        raise UsageError("a bracket is closed that was not opened")
    return tree


def expand(node: Node, scopes: dict[str, str], within: tuple[str, ...] = ()) -> Node:
    """The tree with ``in:NAME`` replaced by the scopes named."""
    if isinstance(node, Term) and node.key == "in":
        parts = []
        for name in node.values:
            if name not in scopes:
                raise UsageError(f"no scope {name!r} in the configuration (there are: {', '.join(scopes) or 'none'})")
            if name in within:
                raise UsageError(f"the scope {name!r} is defined by itself")
            parts.append(expand(parse(scopes[name]), scopes, (*within, name)))
        return parts[0] if len(parts) == 1 else Or(tuple(parts))
    if isinstance(node, (And, Or)):
        return type(node)(tuple(expand(p, scopes, within) for p in node.parts))
    if isinstance(node, Not):
        return Not(expand(node.part, scopes, within))
    return node


def walk(node: Node):
    yield node
    for part in node.parts if isinstance(node, (And, Or)) else [node.part] if isinstance(node, Not) else []:
        yield from walk(part)


def quote(value: str) -> str:
    """A value as a query writes it."""
    value = value.replace('"', "")
    return f'"{value}"' if re.search(r'[\s,()]', value) or not value else value
