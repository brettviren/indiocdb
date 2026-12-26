# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Days and ranges of days, as the query language and windows write them (section 7.1).

A range is a pair of days, both included; ``None`` is unbounded.
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from .. import UsageError

Range = tuple[date | None, date | None]

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
NAMES = ("today", "tomorrow", "yesterday", "this-week", "next-week", "last-week", "this-month", "next-month",
         "last-month", "this-year", "last-year")

_OFFSET = re.compile(r"^([+-])(\d+)([dwmy])$")
_DAY = re.compile(r"^(\d{4})-(\d\d)-(\d\d)$")
_MONTH = re.compile(r"^(\d{4})-(\d\d)$")
_YEAR = re.compile(r"^(\d{4})$")


def add_months(day: date, n: int) -> date:
    month = day.year * 12 + day.month - 1 + n
    year, month = divmod(month, 12)
    return date(year, month + 1, min(day.day, calendar.monthrange(year, month + 1)[1]))


def month_range(year: int, month: int) -> tuple[date, date]:
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _named(word: str, today: date, week_start: str) -> tuple[date, date] | None:
    one = timedelta(days=1)
    if word == "today":
        return today, today
    if word == "tomorrow":
        return today + one, today + one
    if word == "yesterday":
        return today - one, today - one
    which, _, unit = word.partition("-")
    step = {"last": -1, "this": 0, "next": 1}.get(which)
    if step is None or word not in NAMES:
        return None
    if unit == "week":
        first = today - timedelta(days=(today.weekday() - WEEKDAYS.index(week_start)) % 7) + timedelta(weeks=step)
        return first, first + timedelta(days=6)
    if unit == "month":
        there = add_months(today.replace(day=1), step)
        return month_range(there.year, there.month)
    return date(today.year + step, 1, 1), date(today.year + step, 12, 31)


def _single(word: str, today: date, week_start: str) -> tuple[date, date]:
    """A word as the days it covers (one day, a week, a month ...)."""
    if found := _named(word, today, week_start):
        return found
    try:
        if m := _OFFSET.match(word):
            n = int(m[1] + m[2])
            day = {"d": lambda: today + timedelta(days=n), "w": lambda: today + timedelta(weeks=n),
                   "m": lambda: add_months(today, n), "y": lambda: add_months(today, 12 * n)}[m[3]]()
            return day, day
        if m := _DAY.match(word):
            day = date(int(m[1]), int(m[2]), int(m[3]))
            return day, day
        if m := _MONTH.match(word):
            return month_range(int(m[1]), int(m[2]))
        if m := _YEAR.match(word):
            return date(int(m[1]), 1, 1), date(int(m[1]), 12, 31)
    except (ValueError, OverflowError) as exc:
        raise UsageError(f"{word!r}: {exc}") from None
    raise UsageError(f"{word!r} is not a day or range of days; try today, this-week, last-month, 2026-12, "
                     "2026-12-01..2026-12-31, -7d..+14d")


def parse_range(text: str, today: date, week_start: str = "monday") -> Range:
    """The days a range names: ``today``, ``2026-12``, ``A..B``, ``-30d..``."""
    text = text.strip().lower()
    if ".." not in text:
        return _single(text, today, week_start)
    a, _, b = text.partition("..")
    first = _single(a, today, week_start)[0] if a else None
    last = _single(b, today, week_start)[1] if b else None
    if first is None and last is None:
        raise UsageError("'..' names no days")
    if first and last and first > last:
        raise UsageError(f"{text!r} ends before it starts")
    return first, last


def is_relative(text: str) -> bool:
    """Whether a range moves with the day it is evaluated on."""
    return any(p in NAMES or _OFFSET.match(p) for p in text.strip().lower().split("..") if p)


# -- times ------------------------------------------------------------------------


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return utc_iso(datetime.now(UTC))


def parse_iso(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def day_of(text: str, zone: ZoneInfo) -> str:
    """The day, in a time zone, of a time in UTC."""
    return parse_iso(text).astimezone(zone).date().isoformat()


def instants(days: Range, zone: ZoneInfo) -> tuple[str | None, str | None]:
    """The first instant of a range of days and the first after it, in UTC."""
    first, last = days
    start = utc_iso(datetime.combine(first, time(), zone)) if first else None
    end = utc_iso(datetime.combine(last + timedelta(days=1), time(), zone)) if last else None
    return start, end


def ago(text: str, now: datetime | None = None) -> str:
    """How long ago a time was, for people."""
    seconds = ((now or datetime.now(UTC)) - parse_iso(text)).total_seconds()
    for size, unit in ((86400, "d"), (3600, "h"), (60, "min")):
        if seconds >= size:
            return f"{int(seconds // size)} {unit} ago"
    return "just now"


_AGE = re.compile(r"^(\d+)\s*(s|min|m|h|d|w)?$")


def parse_age(text: str | int | None) -> int | None:
    """An age as seconds: ``1h``, ``30min``, ``2d``."""
    if text is None or isinstance(text, int):
        return text
    m = _AGE.match(text.strip().lower())
    if not m:
        raise UsageError(f"{text!r} is not an age; try 30min, 1h, 2d")
    return int(m[1]) * {"s": 1, None: 1, "m": 60, "min": 60, "h": 3600, "d": 86400, "w": 604800}[m[2]]


def local_time_day(text: str, zone: ZoneInfo) -> date:
    """The day, in a time zone, of a time in UTC, as a date."""
    return parse_iso(text).astimezone(zone).date()
