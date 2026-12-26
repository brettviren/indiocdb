# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""DocDB's calendar, with what a real site's has in it."""

import pytest

from indiocdb.backends.docdb import calendar_events
from indiocdb.fetch import fetch
from indiocdb.selector import Selector

DAY = "DTSTART;VALUE=DATE:20261001"


ZONE = "TZID=America/Chicago:"


def calendar(*events, uid="Event.1@example"):
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *(x for lines in events for x in (
        "BEGIN:VEVENT", f"UID:{uid}", "SUMMARY:x", *lines, "END:VEVENT")), "END:VCALENDAR", ""]).encode()


@pytest.mark.parametrize("lines, start, end, warned", [
    ([DAY, "DTEND;VALUE=DATE:20261003"], "2026-10-01", "2026-10-02", False),
    ([DAY], "2026-10-01", "2026-10-01", False),
    ([DAY, "DTEND;VALUE=DATE:"], "2026-10-01", "2026-10-01", True),
    ([DAY, "DTEND;VALUE=DATE:00000000"], "2026-10-01", "2026-10-01", True),
    ([DAY, "DTEND;VALUE=DATE:2026-10-03"], "2026-10-01", "2026-10-02", False),
    ([DAY, "DTEND;VALUE=DATE:20260901"], "2026-10-01", "2026-10-01", False),
    ([DAY, "DTEND:20261003T000000"], "2026-10-01", "2026-10-02", False),
    ([DAY, "DTEND:20261003T170000"], "2026-10-01", "2026-10-03", False),
    ([DAY, "DTEND;VALUE=DATE:20261003", "DTEND;VALUE=DATE:20261004"], "2026-10-01", "2026-10-02", False),
    (["DTSTART:20261001T090000", "DTEND:20261001T250000"], "2026-10-01T09:00:00", "2026-10-01T09:00:00", True),
    (["DTSTART:20261001T090000", "DTEND;VALUE=DATE:20261002"], "2026-10-01T09:00:00", "2026-10-02T00:00:00", False),
    (["DTSTART:20261001T090000", "DTEND:20261001T080000"], "2026-10-01T09:00:00", "2026-10-01T09:00:00", False),
    (["DTSTART:20261001T090000", "DTEND:20261001T100000Z"], "2026-10-01T09:00:00", "2026-10-01T10:00:00+00:00", False),
    (["DTSTART;VALUE=DATE:00000000", "DTEND;VALUE=DATE:00000000"], None, None, True),
    (["DTEND;VALUE=DATE:20261003"], None, None, True),
    # as DocDB writes an event: days, the last one included
    ([f"DTSTART:{ZONE}20261001T000000", f"DTEND:{ZONE}20261003T000000"], "2026-10-01", "2026-10-03", False),
    ([f"DTSTART:{ZONE}20261001T000000", f"DTEND:{ZONE}20261001T000000"], "2026-10-01", "2026-10-01", False),
    (["DTSTART:TZID=Mars/Base:20261001T000000", "DTEND:TZID=Mars/Base:20261002T000000"], "2026-10-01", "2026-10-02",
     False),
    ([f"DTSTART:{ZONE}20261301T000000"], None, None, True),
])
def test_days_and_times(lines, start, end, warned):
    warnings = []
    event, = calendar_events(calendar(lines), warnings)
    assert (event["start"], event["end"]) == (start, end) and bool(warnings) == warned


@pytest.mark.parametrize("start, end, expected", [
    ("20260701T090000", "20260701T103000", ("2026-07-01T09:00:00-05:00", "2026-07-01T10:30:00-05:00")),
    ("20261201T090000", "20261201T090100", ("2026-12-01T09:00:00-06:00", "2026-12-01T09:00:00-06:00")),  # no talks
    ("20261201T000000", "20261201T010000", ("2026-12-01T00:00:00-06:00", "2026-12-01T01:00:00-06:00")),
])
def test_sessions_have_times(start, end, expected):
    body = calendar([f"DTSTART:{ZONE}{start}", f"DTEND:{ZONE}{end}"], uid="Session.3@example")
    event, = calendar_events(body)
    assert (event["start"], event["end"]) == expected and event["kind"] == "session" and not event["all_day"]


def test_warnings_count_and_show_the_shape():
    warnings = []
    assert len(calendar_events(calendar([DAY, "DTEND;VALUE=DATE:20261399"]), warnings)) == 1
    assert "1 events whose end" in warnings[0] and "'99999999'" in warnings[0]
    warnings = []
    assert calendar_events(calendar([DAY], uid="Other-12@example"), warnings) == []
    assert "without a number" in warnings[0] and "Other-99" in warnings[0]


def test_bad_dates_do_not_stop_a_fetch(work, docdb):
    site = work.config.site("dune")
    docdb.meeting(7, "Named by a document", "00000000", "00000000")
    docdb.meeting(20, "Good start", "20261201", "")
    docdb.meeting(21, "No days at all", "00000000", "00000000")
    fetch(work, site, Selector("doc", 100))
    got = fetch(work, site, Selector("calendar"))
    assert got.found == 5 and any("cannot be read" in w for w in work.warnings)
    days = {r[0]: tuple(r)[1:] for r in work.conn.execute("SELECT native_id, first_day, last_day FROM record")}
    assert days["7"] == ("2026-10-01", "2026-10-03")  # as the document has it
    assert days["20"] == ("2026-12-01", "2026-12-01") and days["21"] == (None, None)
