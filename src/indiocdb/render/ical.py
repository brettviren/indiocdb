# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""A listing as iCal (section 8.3)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from ..query.dates import parse_iso
from ..records import RecordItem
from .text import names

#: For how long an event that was called off is still told, as cancelled.
CANCELLED_DAYS = 30


def wanted(items: list[RecordItem], detail: str = "events", documents: bool = False) -> list[RecordItem]:
    """The records a calendar shows: events, or their timed contributions; documents only if asked for."""
    out = []
    for i in items:
        if i.kind == "document":
            keep = documents
        elif detail == "contributions":
            # an event stands for itself where none of its contributions has a time
            keep = i.kind == "contribution" and i.start_at is not None or i.kind == "event" and not any(
                j.kind == "contribution" and j.start_at and j.uri.startswith(i.uri + "/") for j in items)
        else:
            keep = i.kind == "event"
        if keep and i.first_day:
            out.append(i)
    return out


def ical(title: str, items: list[RecordItem], detail: str = "events", documents: bool = False,
         now: datetime | None = None) -> str:
    from icalendar import Calendar, Event, vText
    now = now or datetime.now(UTC)
    calendar = Calendar()
    calendar.add("prodid", "-//indiocdb//indiocdb//EN")
    calendar.add("version", "2.0")
    calendar.add("x-wr-calname", title)
    for item in wanted(items, detail, documents):
        gone = parse_iso(item.gone_at) if item.gone_at else None
        if gone and ((now - gone).days > CANCELLED_DAYS or gone.date().isoformat() > (item.last_day or "")):
            continue
        e = Event()
        e.add("uid", vText(f"{item.uri}@indiocdb"))
        e.add("summary", f"{item.title}" + (f" ({who})" if item.kind != "event" and (who := names(item)) else ""))
        changed = item.gone_at or item.modified_at or item.seen_at
        # calendars tell a change by these: they must not move unless something did
        e.add("dtstamp", parse_iso(changed))
        e.add("last-modified", parse_iso(changed))
        if item.start_at and not item.all_day:
            start = parse_iso(item.start_at)
            e.add("dtstart", start)
            e.add("dtend", max(start, parse_iso(item.end_at or item.start_at)))
        else:
            e.add("dtstart", date.fromisoformat(item.first_day))
            # iCal's last day is the day after
            e.add("dtend", date.fromisoformat(item.last_day or item.first_day) + timedelta(days=1))
        e.add("url", item.url)
        if item.location:
            e.add("location", item.location)
        if gone:
            e.add("status", "CANCELLED")
        speakers = [f"{j.title} ({names(j)})" for j in items
                    if j.kind == "contribution" and j.uri.startswith(item.uri + "/") and names(j)]
        lines = [names(item, 10), " / ".join(item.where), *speakers, item.url]
        e.add("description", "\n".join(line for line in lines if line))
        e.add("categories", [item.label, *item.where[-1:]])
        calendar.add_component(e)
    return calendar.to_ical().decode("utf-8")
