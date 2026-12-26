# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Listings and layouts, as data for pages and as plain text (section 8.1)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from ..query.dates import parse_iso
from ..records import RecordItem

#: Roles worth showing beside a title, best first.
SHOWN = ("speaker", "author", "coauthor", "convener", "chair", "submitter", "creator")


def records(n: int) -> str:
    return f"{n} record" if n == 1 else f"{n} records"


def names(item: RecordItem, most: int = 4) -> str:
    """The people of a record in short: those of the first role it has."""
    for roles in (("speaker",), ("author", "coauthor"), ("convener", "chair", "moderator"), ("submitter", "creator")):
        found = list(dict.fromkeys(p.name for p in item.people if p.role in roles))
        if found:
            return ", ".join(found[:most]) + (f" and {len(found) - most} more" if len(found) > most else "")
    return ""


def clock(moment: str | None, zone: ZoneInfo) -> str:
    return parse_iso(moment).astimezone(zone).strftime("%H:%M") if moment else ""


def when(item: RecordItem, zone: ZoneInfo) -> str:
    """When a record is, for people."""
    if not item.first_day:
        return ""
    if item.last_day and item.last_day != item.first_day:
        return f"{item.first_day} – {item.last_day}"
    start = clock(item.start_at, zone)
    return f"{item.first_day} {start}".strip()


@dataclass
class Node:
    """A record in an agenda, with what is in it."""

    item: RecordItem
    parts: list[Node] = field(default_factory=list)
    #: It began on an earlier day than the one it is listed under.
    continued: bool = False


def _time_order(node: Node):
    return node.item.start_at is None, node.item.start_at or "", node.item.uri


def nest(items: list[RecordItem], day: str = "") -> list[Node]:
    """Records under the records they are parts of, where those are listed too."""
    nodes = {i.uri: Node(i, continued=bool(day and i.first_day and i.first_day < day)) for i in items}
    top = []
    for node in nodes.values():
        # the nearest ancestor listed: a contribution's session block may not be
        parent, uri = None, node.item.parent[0] if node.item.parent else None
        if uri:
            parent = nodes.get(uri) or next((nodes[u] for u in sorted(nodes, key=len, reverse=True)
                                             if node.item.uri.startswith(u + "/")), None)
        (parent.parts if parent else top).append(node)
    for node in nodes.values():
        node.parts.sort(key=_time_order)
    return sorted(top, key=_time_order)


def agenda(items: list[RecordItem], within: tuple[str, str] | None = None) -> list[tuple[str, list[Node]]]:
    """Records by day, then event, then contributions in time order.

    An event of several days is under each of them (of those ``within``, if given); its contributions
    are under their own.
    """
    days: dict[str, list[RecordItem]] = defaultdict(list)
    for i in items:
        if not i.first_day:
            days[""].append(i)
            continue
        first, last = date.fromisoformat(i.first_day), date.fromisoformat(i.last_day or i.first_day)
        if within:
            first, last = max(first, date.fromisoformat(within[0])), min(last, date.fromisoformat(within[1]))
        if i.kind == "contribution" and i.start_at is None and first != last:
            last = first  # without a time of its own, it is listed once
        while first <= last:
            days[first.isoformat()].append(i)
            first += timedelta(days=1)
    return [(d, nest(days[d], d)) for d in sorted(days, key=lambda d: (not d, d))]


def by_day(items: list[RecordItem]) -> list[tuple[str, list[RecordItem]]]:
    out: dict[str, list[RecordItem]] = {}
    for i in items:
        out.setdefault(i.first_day or "", []).append(i)
    return list(out.items())


def by_person(items: list[RecordItem]) -> list[tuple[str, str | None, list[RecordItem]]]:
    """(name, person, records) for each person, those with the most records first."""
    found: dict[str, tuple[str, str | None, list[RecordItem]]] = {}
    for i in items:
        for p in {(p.person_id or p.name): p for p in i.people if p.role not in ("creator", "submitter")}.values():
            found.setdefault(p.person_id or p.name, (p.name, p.person_id, []))[2].append(i)
    return sorted(found.values(), key=lambda t: (-len(t[2]), t[0]))


def day_name(day: str) -> str:
    return date.fromisoformat(day).strftime("%a %Y-%m-%d") if day else "no date"


# -- as text -------------------------------------------------------------------------------------


def line(item: RecordItem, zone: ZoneInfo, show_day: bool = True, continued: bool = False) -> str:
    marks = "".join(m for m, on in (("*", any(f.present for f in item.files)), ("~", item.depth == "list"),
                                    ("✗", item.gone_at is not None)) if on)
    start = when(item, zone) if show_day else "…" if continued else clock(item.start_at, zone)
    who = names(item)
    return "  ".join(p for p in (start, f"[{item.label}]", item.title + (f" ({who})" if who else ""), marks) if p)


def listing(items: list[RecordItem], zone: ZoneInfo, layout: str = "list", uris: bool = True) -> str:
    out: list[str] = []

    def add(item: RecordItem, depth: int, show_day: bool, continued: bool = False) -> None:
        out.append("  " * depth + line(item, zone, show_day, continued))
        if uris:
            out.append("  " * depth + "    " + item.uri)

    def tree(nodes: list[Node], depth: int) -> None:
        for n in nodes:
            add(n.item, depth, False, n.continued)
            tree(n.parts, depth + 1)

    if layout == "agenda":
        for day, nodes in agenda(items):
            out.append(day_name(day))
            tree(nodes, 1)
    elif layout == "people":
        for name, _, theirs in by_person(items):
            out.append(f"{name} ({len(theirs)})")
            for i in theirs:
                add(i, 1, True)
    else:
        for i in items:
            add(i, 0, True)
    return "\n".join(out)


def hits(found, zone: ZoneInfo, color: bool = False) -> str:
    """Search results with their passages."""
    from ..search import OFF, ON
    on, off = ("\x1b[1m", "\x1b[0m") if color else ("[", "]")
    out = []
    for n, h in enumerate(found, 1):
        out.append(f"{n}. {line(h.record, zone)}")
        out.append(f"    {h.record.uri}  (by {' and '.join(h.matched_by)})")
        for p in h.passages:
            where = " ".join(x for x in (p.file.name if p.file else p.source, p.label if p.file else None,
                                         f"“{p.heading}”" if p.heading else None) if x)
            out.append(f"    {where}: {p.snippet.replace(ON, on).replace(OFF, off)}")
            if p.file:
                out.append(f"      {p.file.local_path or p.url}")
    return "\n".join(out)


def detail(d, zone: ZoneInfo, text: bool = False) -> str:
    """A record with everything that is known of it (a ``service.Detail``)."""
    r = d.record
    out = [r.title, f"  {r.uri}", f"  {r.url}"]

    def fact(name: str, value) -> None:
        if value:
            out.append(f"  {name}: {value}")
    fact("site", r.label)
    fact("kind", r.doctype or r.kind)
    fact("when", when(r, zone))
    fact("place", r.location)
    fact("in", " / ".join(r.where))
    fact("part of", f"{r.parent[1]} ({r.parent[0]})" if r.parent else None)
    fact("version", r.version)
    fact("changed", r.modified_at)
    fact("access", {None: "not known (treated as protected)", True: "protected", False: "public"}[r.protected])
    fact("gone from the site since", r.gone_at)
    roles: dict[str, list[str]] = {}
    for p in r.people:
        roles.setdefault(p.role, []).append(p.name)
    for role, people in roles.items():
        fact(role, ", ".join(dict.fromkeys(people)))
    if r.abstract:
        out += ["", *("  " + x for x in r.abstract.splitlines())]
    for name, s in d.summaries:
        out += ["", f"  Summary{f' of {name}' if name else ''} (written by {s.model}):",
                *("  " + x for x in s.text.splitlines())]
    current = [f for f in r.files if f.current]
    if current:
        out += ["", "  Files:"]
        for f in current:
            state = "link" if f.path is None else f.path if f.present else "not here"
            out.append(f"    {f.name}  {f.description or ''}  {state}".rstrip())
    if d.parts:
        out += ["", "  Parts:", *("    " + line(p, zone) for p in d.parts)]
    if d.relations:
        out += ["", "  Related:", *(f"    {rel}: {o.title} ({o.uri})" for rel, o in d.relations)]
    if text:
        for t in d.texts:
            out += ["", f"== {t.label} ({t.tool})"]
            for label, heading, body, _ in t.units:
                out += [f"-- {label}" + (f": {heading}" if heading else ""), body]
    return "\n".join(out)
