# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""DocDB's calendar, with what a real site's has in it."""

import pytest

from indiocdb import IndiocdbError
from indiocdb.backends.docdb import calendar_events
from indiocdb.fetch import fetch
from indiocdb.records import select
from indiocdb.selector import Selector
from indiocdb.service import Service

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


def test_moderators_and_topics(work, docdb):
    """The calendar gives names: they are of use where they are one author's or topic's."""
    site = work.config.site("dune")
    docdb.topics.update({4: ("Noise, light & sound", 2), 5: ("TPC", 3)})
    for name in ("Jane Doe", "Wei Wang", "Ann Other"):
        docdb.number(name)
    docdb.meeting(60, "Noise call", "20261227T090000", "20261227T100000", session=True,
                  moderators="Jane Doe, Wei Wang, No One",
                  topics="Far Detector:TPC:Noise&#x2c; light &#x26; sound, Computing",
                  place="Room 1&#x2c; hall")
    docdb.meeting(61, "TPC week", "20261228", "20261229", moderators="Ann Other", topics="Far Detector:TPC, Nothing")

    def of(number):
        people = [tuple(r) for r in work.conn.execute(
            "SELECT a.display_name, ra.role FROM record_account ra JOIN account a USING (account_id) JOIN record r "
            "USING (record_id) WHERE r.native_id = ? ORDER BY ra.position", (number,))]
        topics = [r[0] for r in work.conn.execute(
            "SELECT t.native_id FROM record_taxon rt JOIN taxon t USING (taxon_id) JOIN record r USING (record_id) "
            "WHERE r.native_id = ? AND t.kind = 'topic' ORDER BY t.native_id", (number,))]
        return people, topics

    fetch(work, site, Selector("calendar"))
    assert of("session 60") == ([], []) and any("fetch them first" in w for w in work.warnings)
    Service(work.config).fetch_taxa("dune")
    work.warnings.clear()
    fetch(work, site, Selector("authors"))
    assert of("session 60") == ([("Jane Doe", "moderator"), ("Wei Wang", "moderator")], ["3", "4"])
    place = work.conn.execute("SELECT location FROM record WHERE native_id = 'session 60'").fetchone()[0]
    assert place == "Room 1, hall"
    assert of("61") == ([("Ann Other", "moderator")], ["2"])  # not the other TPC
    told = [w for w in work.warnings if "left out" in w]
    assert len(told) == 2 and "1 of the calendar's moderators" in told[0]
    assert "No One" in told[0] and "Nothing" in told[1]
    found, _, _ = select(work.conn, work.config, "kind:event under:dune/topic/1 person:\"Jane Doe\"")
    assert len(found) == 1


def test_an_event_with_one_session_is_one_record(work, docdb):
    """The calendar gives it as the session, without the number by which documents name it."""
    site = work.config.site("dune")
    docdb.meeting(90, "Collaboration meeting", "20261001T130000", "20261001T140000", session=True, place="Zoom")
    docdb.only_session[9] = 90
    docdb.add(400, 1, "Slides for it", "2026-09-30", topics=[2], events=[9, 11])

    def meetings():
        return {r[0]: tuple(r)[1:] for r in work.conn.execute(
            "SELECT native_id, start_at, all_day FROM record WHERE kind = 'event' AND gone_at IS NULL "
            "AND native_id IN ('9', '11', 'session 90')")}

    fetch(work, site, Selector("doc", 400))  # no calendar yet: nothing to link
    assert docdb.count("eventid=") == 0 and set(meetings()) == {"9", "11"}

    fetch(work, site, Selector("calendar"))
    assert meetings() == {"9": ("2026-10-01T18:00:00Z", 0), "11": (None, 1)}  # 11: the site says nothing
    assert docdb.count("eventid=") == 2 and work.warnings == []
    row = work.conn.execute("SELECT title, location, url FROM record WHERE native_id = '9'").fetchone()
    assert tuple(row) == ("DUNE collaboration meeting", "Zoom", f"{site.url}/DisplayMeeting?conferenceid=9")
    linked = work.conn.execute("SELECT count(*) FROM relation x JOIN record e ON e.record_id = x.dst "
                               "WHERE x.rel = 'for_event' AND e.native_id = '9'").fetchone()
    assert linked[0] == 1  # the document

    # answers are kept; a new calendar asks again only where there was none
    fetch(work, site, Selector("doc", 400))
    assert docdb.count("eventid=") == 2
    fetch(work, site, Selector("calendar"))
    assert docdb.count("eventid=9") == 1 and docdb.count("eventid=11") == 2

    # it gets a second session: the calendar has the event itself, and each session
    del docdb.only_session[9]
    docdb.meeting(9, "Collaboration meeting", "20261001", "20261001")
    fetch(work, site, Selector("calendar"))
    assert meetings()["9"] == (None, 1) and meetings()["session 90"] == ("2026-10-01T18:00:00Z", 0)


def test_a_session_in_the_calendar_before_the_document(work, docdb):
    """The session was a record of its own: it goes, and is not told as called off."""
    site = work.config.site("dune")
    docdb.meeting(90, "Collaboration meeting", "20261001T130000", "20261001T140000", session=True)
    docdb.only_session[9] = 90
    fetch(work, site, Selector("calendar"))
    of = "SELECT count(*) FROM record WHERE native_id = ?"
    assert work.conn.execute(of, ("session 90",)).fetchone()[0] == 1
    docdb.add(400, 1, "Slides for it", "2026-09-30", topics=[2], events=[9])
    fetch(work, site, Selector("doc", 400))
    assert work.conn.execute(of, ("session 90",)).fetchone()[0] == 0
    assert work.conn.execute("SELECT start_at FROM record WHERE native_id = '9'").fetchone()[0] is not None


def test_links_that_cannot_be_asked_for_do_not_stop_a_fetch(work, docdb, monkeypatch):
    site = work.config.site("dune")
    fetch(work, site, Selector("calendar"))
    monkeypatch.setattr("indiocdb.backends.docdb.LINKS", 1)
    docdb.add(400, 1, "Slides", "2026-09-30", topics=[2], events=[9, 11, 12])
    fetch(work, site, Selector("doc", 400))
    assert any("2 more events" in w for w in work.warnings)
    work.warnings.clear()
    monkeypatch.setattr("indiocdb.backends.docdb.calendar_events",
                        lambda *a: (_ for _ in ()).throw(IndiocdbError("not a calendar")))
    got = fetch(work, site, Selector("doc", 400))
    assert got.found == 1 and any("tried again" in w for w in work.warnings)
