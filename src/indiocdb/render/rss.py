# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""A listing as RSS 2.0 (section 8.2)."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from email.utils import format_datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from ..query.dates import parse_iso
from ..records import RecordItem
from .text import names, when

#: Characters XML 1.0 has no place for.
_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def clean(text: str) -> str:
    return _ILLEGAL.sub("", text)


def published(item: RecordItem) -> str:
    """A document: when it was changed.  An event or part of one: when it was made, else first seen."""
    if item.kind == "document":
        return item.modified_at or item.seen_at
    return item.created_at or item.seen_at


def guid(item: RecordItem) -> str:
    """The URI, with a document's version, so that a new version is a new item."""
    return item.uri + (f"#v{item.version}" if item.version is not None else "")


def record_path(uri: str) -> str:
    return "/r/" + quote(uri, safe="/:")


def rss(title: str, items: list[RecordItem], zone: ZoneInfo, link: str = "", local: str | None = None,
        now: datetime | None = None) -> str:
    """``local``: the address of the web UI, for links to its pages instead of the sites'."""
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")

    def add(parent: ET.Element, tag: str, text: str, **attributes: str) -> None:
        ET.SubElement(parent, tag, attributes).text = clean(text)

    add(channel, "title", title)
    add(channel, "link", link or local or "https://localhost/")
    add(channel, "description", f"{title} (indiocdb)")
    add(channel, "generator", "indiocdb")
    add(channel, "lastBuildDate", format_datetime(now or datetime.now(UTC)))
    for item in sorted(items, key=lambda i: (published(i), i.uri), reverse=True):
        e = ET.SubElement(channel, "item")
        add(e, "title", f"[{item.label}] {item.title}")
        add(e, "link", local.rstrip("/") + record_path(item.uri) if local else item.url)
        add(e, "guid", guid(item), isPermaLink="false")
        add(e, "pubDate", format_datetime(parse_iso(published(item))))
        facts = [names(item, 10), when(item, zone), item.location, " / ".join(item.where)]
        body = ["<p>" + html.escape(" · ".join(f for f in facts if f)) + "</p>"]
        if item.abstract:
            body += [f"<p>{html.escape(p)}</p>" for p in item.abstract.split("\n\n")]
        elif item.summary:
            body.append(f"<p>{html.escape(item.summary.text)}</p>"
                        f"<p><em>Written by a machine ({html.escape(item.summary.model)}).</em></p>")
        add(e, "description", "".join(body))
        for name in item.where:
            add(e, "category", name)
    ET.indent(root)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"
