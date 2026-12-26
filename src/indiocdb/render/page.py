# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""A view as one HTML file, for a web server or a colleague (section 8.4).

Everything a site said is escaped; the page has no script and loads nothing.
"""

from __future__ import annotations

from datetime import datetime
from html import escape
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..records import RecordItem
from ..views import View
from .text import Node, agenda, by_day, by_person, clock, day_name, names, records, when

STYLE = """
:root { color-scheme: light dark; --fg: #1c1c1c; --bg: #fff; --dim: #5f5f5f; --line: #ddd; --link: #0b57a4; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #ddd; --bg: #161616; --dim: #9a9a9a; --line: #333; --link: #8ab4f8; } }
body { font: 16px/1.5 system-ui, sans-serif; color: var(--fg); background: var(--bg); max-width: 54rem;
       margin: 2rem auto; padding: 0 1rem; }
a { color: var(--link); } h2 { font-size: 1.05rem; border-bottom: 1px solid var(--line); margin-top: 2rem; }
ul { list-style: none; padding-left: 0; } ul ul { padding-left: 1.5rem; } li { margin: .35rem 0; }
.dim { color: var(--dim); font-size: .92em; }
"""


def safe_url(url: str) -> str:
    """A site's URL if a browser may be sent there, else nothing."""
    return url if urlsplit(url).scheme in ("http", "https") else ""


def _entry(item: RecordItem, zone: ZoneInfo, day: bool, continued: bool = False) -> str:
    facts = [when(item, zone) if day else "" if continued else clock(item.start_at, zone), names(item),
             item.location, item.label]
    title = escape(item.title)
    if url := safe_url(item.url):
        title = f'<a href="{escape(url)}">{title}</a>'
    return f'{title} <span class="dim">{escape(" · ".join(f for f in facts if f))}</span>'


def _tree(nodes: list[Node], zone: ZoneInfo) -> str:
    entries = (_entry(n.item, zone, False, n.continued) + (_tree(n.parts, zone) if n.parts else "") for n in nodes)
    return "<ul>" + "".join(f"<li>{e}</li>" for e in entries) + "</ul>"


def _list(items: list[RecordItem], zone: ZoneInfo, day: bool) -> str:
    return "<ul>" + "".join(f"<li>{_entry(i, zone, day)}</li>" for i in items) + "</ul>"


def page(view: View, items: list[RecordItem], zone: ZoneInfo, left_out: int = 0) -> str:
    if view.layout == "agenda":
        body = "".join(f"<h2>{escape(day_name(d))}</h2>{_tree(nodes, zone)}" for d, nodes in agenda(items))
    elif view.layout == "people":
        body = "".join(f"<h2>{escape(name)}</h2>{_list(theirs, zone, True)}" for name, _, theirs in by_person(items))
    else:
        body = "".join(f"<h2>{escape(day_name(d))}</h2>{_list(some, zone, False)}" for d, some in by_day(items))
    made = datetime.now(zone).strftime("%Y-%m-%d %H:%M %Z")
    note = f"{records(len(items))}, made {made} by indiocdb." + (
        f" {left_out} protected records are left out." if left_out else "")
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><title>{escape(view.title)}</title>'
            f'<meta name="viewport" content="width=device-width, initial-scale=1"><style>{STYLE}</style></head>'
            f'<body><h1>{escape(view.title)}</h1>{body or "<p>Nothing.</p>"}<p class="dim">{escape(note)}</p>'
            "</body></html>\n")
