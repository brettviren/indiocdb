# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Views, RSS and iCal (section 8)."""

import dataclasses
from datetime import UTC, date, datetime

import feedparser
import pytest
import vobject
from helpers import fill

from indiocdb import UsageError
from indiocdb.config import Config
from indiocdb.fetch import fetch
from indiocdb.render.page import page as render
from indiocdb.render.rss import rss
from indiocdb.selector import Selector
from indiocdb.service import Service
from indiocdb.views import View


@pytest.fixture
def service(work, monkeypatch):
    fill(work)
    monkeypatch.setattr(Config, "today", lambda self: date(2026, 12, 21))
    with Service(work.config) as s:
        s.save_view(View("today", "Today", "kind:event when:today", layout="agenda", max_age=3600))
        s.save_view(View("week", "DUNE & friends <this week>", "in:detector when:this-month"))
        s.save_view(View("jane", "Jane", 'person:"Jane Doe" (kind:document or has:file)'))
        s.save_view(View("all", "All events", "kind:event"))
        yield s


def calendar(text):
    return {str(e.uid.value).split("/", 1)[1]: e for e in vobject.readOne(text).vevent_list}


def test_the_three_views(service):
    def titles(name):
        return [i.title for i in service.open_view(name, refresh=False).listing.items]
    assert titles("today") == ["Workshop"]
    assert titles("week") == ["Weekly meeting", "Coherent noise", "Purity", "Workshop", "Morning", "Light yield",
                              "Part one"]
    assert titles("jane") == ["Far detector overview", "TPC noise, revised", "Coherent noise"]


def test_rss(service, docdb):
    text, _ = service.feed("jane", "rss")
    feed = feedparser.parse(text)
    assert not feed.bozo and feed.version == "rss20"
    guids = [e.id for e in feed.entries]
    assert any(g.endswith("/doc/100#v2") for g in guids)
    # newest first, whatever the view's order
    assert [e.published_parsed for e in feed.entries] == sorted((e.published_parsed for e in feed.entries),
                                                                reverse=True)
    noise = next(e for e in feed.entries if "/doc/100" in e.id)
    assert noise.title == "[DUNE] TPC noise, revised" and "docid=100" in noise.link
    assert "Noise in the TPC, again." in noise.description and "Jane Doe" in noise.description
    assert {"Far Detector", "TPC"} <= {t.term for t in noise.tags}
    local, _ = service.feed("jane", "rss", local="http://127.0.0.1:8765")
    assert feedparser.parse(local).entries[0].link.startswith("http://127.0.0.1:8765/r/")


def test_a_new_version_is_a_new_item(service, work, docdb):
    docdb.add(100, 3, "TPC noise, final", "2026-12-20", topics=[2], files={})
    fetch(work, work.config.site("dune"), Selector("doc", 100))
    ids = [e.id.split("/", 1)[1] for e in feedparser.parse(service.feed("jane", "rss")[0]).entries]
    assert "doc/100#v3" in ids and "doc/100#v2" not in ids


def test_hostile_titles_stay_text(service, work, docdb):
    docdb.add(600, 1, "<script>alert(1)</script> & \"x\"", "2026-12-20", authors=["Jane Doe"], topics=[3],
              abstract="]]> <img src=x onerror=alert(1)>")
    fetch(work, work.config.site("dune"), Selector("doc", 600))
    feed = feedparser.parse(service.feed("jane", "rss")[0], sanitize_html=False)
    entry = next(e for e in feed.entries if "/doc/600" in e.id)
    assert not feed.bozo and "]]" in entry.description and "<img" not in entry.description
    item = service.record(entry.id.partition("#")[0])
    item.title, item.url, item.location = "<script>alert(1)</script>", "javascript:alert(1)", '"><img src=x>'
    page = render(service.view("jane"), [item], service.config.zone)
    assert "<script" not in page and "&lt;script&gt;" in page and "javascript:" not in page and "<img" not in page
    assert not feedparser.parse(rss("a\0b", [item], service.config.zone)).bozo


def test_ical(service):
    events = calendar(service.feed("all", "ics")[0])
    assert set(events) == {"event/10@indiocdb", "event/11@indiocdb", "event/7@indiocdb", "event/8@indiocdb",
                           "session/55@indiocdb"}
    meeting = events["event/7@indiocdb"]
    assert (meeting.dtstart.value, meeting.dtend.value) == (date(2026, 10, 1), date(2026, 10, 4))
    assert events["session/55@indiocdb"].dtstart.value == datetime(2026, 12, 25, 16, 0, tzinfo=UTC)
    assert meeting.location.value == "FNAL"
    whole = events["event/8@indiocdb"]
    assert (whole.dtstart.value, whole.dtend.value) == (date(2026, 11, 10), date(2026, 11, 12))  # the end excluded
    assert "Coherent noise" in events["event/10@indiocdb"].description.value
    assert service.feed("all", "ics")[0] == service.feed("all", "ics")[0]  # nothing changed, nothing changes


def test_ical_of_contributions_and_documents(service):
    events = calendar(service.feed("all", "ics", detail="contributions")[0])
    assert "event/10/contribution/501@indiocdb" in events and "event/10@indiocdb" not in events
    assert "event/8@indiocdb" in events  # it has no contributions: it stands for itself
    service.save_view(View("docs", "Docs", "kind:document"))
    assert not hasattr(vobject.readOne(service.feed("docs", "ics")[0]), "vevent")
    days = calendar(service.feed("docs", "ics", documents=True)[0])
    assert days["doc/100@indiocdb"].dtstart.value == date(2026, 10, 1)


def test_an_event_called_off_is_told_once_more(service, work, indico):
    del indico.events[11]
    indico.event(13, "In the far future", "2099-01-05", 7)
    bnl = work.config.site("bnl")
    fetch(work, bnl, Selector("category", 7), (date(2099, 1, 1), date(2099, 1, 31)))
    del indico.events[13]
    fetch(work, bnl, Selector("category", 7), (date(2099, 1, 1), date(2099, 1, 31)))
    assert "In the far future" not in [i.title for i in service.open_view("all").listing.items]
    assert calendar(service.feed("all", "ics")[0])["event/13@indiocdb"].status.value == "CANCELLED"


def test_export_leaves_out_what_is_protected(service):
    page, left = service.export_view("jane", "html")
    assert left == 1 and "Far detector overview" in page and "TPC noise" not in page
    assert "1 protected records are left out" in page
    page, left = service.export_view("jane", "html", protected=True)
    assert left == 0 and "TPC noise" in page
    text, left = service.export_view("jane", "rss")
    assert left == 1 and "TPC noise" not in text


def test_views_as_text(service, work, tmp_path):
    text = service.dump_views()
    with Service(dataclasses.replace(work.config, data=tmp_path / "other")) as other:
        assert set(other.load_views(text)) == {"today", "week", "jane", "all"}
        assert other.views() == service.views()


def test_a_view_that_makes_no_sense_is_refused(service):
    for bad in (View("x", "x", "nope:1"), View("../x", "x", ""), View("x", "x", "", layout="wide"),
                View("x", "x", "", sort="none")):
        with pytest.raises(UsageError):
            service.save_view(bad)


def test_feed_addresses(service):
    old = service.feed_path("jane", "rss")
    service.save_view(View("jane", "Other title", "kind:event"))
    assert service.feed_path("jane", "rss") == old != service.feed_path("all", "rss").replace("all", "jane")
    service.reset_feed("jane")
    assert service.feed_path("jane", "rss") != old


def test_opening_an_old_view_queues_a_refresh(service, work, monkeypatch):
    from indiocdb import jobs
    started = []
    monkeypatch.setattr(jobs, "start_worker", started.append)
    assert not service.open_view("all").refreshing  # it has no max_age
    service.save_view(View("new", "New", "under:bnl/category/7 when:2027-03", max_age=3600))
    assert service.open_view("new").refreshing and started
    assert [j.kind for j in service.jobs()] == ["fetch"]
    service.open_view("new")
    assert len(service.jobs()) == 1  # not queued twice
    fetch(work, work.config.site("bnl"), Selector("category", 7), (date(2027, 3, 1), date(2027, 3, 31)))
    assert not service.open_view("new").refreshing
