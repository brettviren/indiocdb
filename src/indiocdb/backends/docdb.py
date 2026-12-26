# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""DocDB sites, through ``annex_docdb``: the only module that imports it.

Two things the remote does not ingest yet are fetched here with its signed-in client (design, section
15, U1 and U2) and written beside its own files:

``HOST/events.json``
    The site's calendar, from ``ListEventsBy?allevents=1&format=ical``.
``HOST/authors.json``
    The authors, from the links of the ``ListAuthors`` page.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from annex_docdb import auth, ingest, records, repo, settings, tree
from annex_docdb.client import DocDBError

from .. import IndiocdbError
from ..selector import Selector
from . import annex
from .base import Asked, Backend, Progress, quiet

EVENTS_JSON, AUTHORS_JSON = "events.json", "authors.json"
ERRORS = (DocDBError, ingest.IngestError, settings.SettingsError, auth.AuthError, repo.RepoError,
          records.RecordError, tree.TreeError)

_PAGES = {"doc": "ShowDocument?docid={}", "topic": "ListBy?topicid={}", "event": "ListBy?eventid={}",
          "eventgroup": "ListBy?eventgroupid={}", "author": "ListBy?authorid={}", "type": "ListBy?typeid={}",
          "changed": "DocumentDatabase", "calendar": "ListEventsBy?allevents=1", "authors": "ListAuthors"}


class DocDB(Backend):
    kind = "docdb"

    @staticmethod
    def normalize(url: str) -> str:
        try:
            return settings.normalize(url)
        except settings.SettingsError as exc:
            raise IndiocdbError(str(exc)) from None

    def _client(self, **options):
        return settings.site(self.site.url, cwd=self.top if self.top.exists() else None).client(**options)

    def check(self) -> list[str]:
        try:
            client = self._client(retries=1)
            client.login()
            # finds nothing: is DocDB's XML there?
            client.search(dict(ingest._dates(date(2100, 1, 1), None)))
        except ERRORS as exc:
            raise IndiocdbError(f"{exc} (see: git docdb check {self.site.url})") from None
        if client.logged_in:
            client.save_session()
        how = "no login needed" if client.auth in ("none", "auto") else f"signed in by {client.auth}"
        return [f"answers; {how}", *client.warnings]

    def url(self, selector: Selector) -> str:
        return f"{self.site.url}/{_PAGES[selector.kind].format(selector.number)}"

    def from_url(self, url: str) -> Selector:
        parts = urlsplit(url)
        if self.normalize(url) != self.site.url:
            raise self._not_ours(url)
        script = parts.path.rstrip("/").rsplit("/", 1)[-1]
        query = parse_qs(parts.query)

        def number(name: str) -> int | None:
            value = query.get(name, [""])[0]
            return int(value) if value.isdigit() else None

        for kind, name in (("doc", "docid"), ("topic", "topicid"), ("event", "eventid"), ("event", "conferenceid"),
                           ("eventgroup", "eventgroupid"), ("author", "authorid"), ("type", "typeid")):
            if (n := number(name)) is not None:
                return Selector(kind, n)
        if script == "ListAuthors":
            return Selector("authors")
        if script in ("ListEventsBy", "ListAllMeetings", "ShowCalendar"):
            return Selector("calendar")
        if script == "DocumentDatabase" or url.rstrip("/") == self.site.url:
            return Selector("changed")
        raise self._not_ours(url)

    # -- documents

    def _params(self, selector: Selector, since: date | None, until: date | None) -> dict:
        t = ingest.target(self.url(selector))
        return dict(ingest._pairs(t.params + tuple(ingest._dates(since, until))))

    def count(self, selector, since, until):
        if selector.kind == "doc":
            return [(selector.number, "")]
        try:
            rows = self._client().search(self._params(selector, since, until))
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        return [(r["docid"], f"{r.get('version')} {r.get('modified', '')}") for r in rows]

    def fetch(self, selector: Selector, since: date | None, until: date | None, versions: str = "latest",
              message: str = "", progress: Progress = quiet) -> Asked:
        """Bring the documents a selector names into the dataset; the remote skips those unchanged."""
        url = self.url(selector)
        options = ingest.Options(since=since, until=until, versions=versions, files="register")
        try:
            reports = ingest.ingest(self.top, [url], options, progress)
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        out = Asked()
        for r in reports:
            out.denied.update({int(k): v for k, v in r.denied.items()})
            out.requests += r.requests
            out.warnings += r.warnings
        out.gone = list(out.denied)  # DocDB says "not there, or not for you" of these; failures raise
        chosen = annex.read_json(self.top / self.prefix / tree.SELECTIONS_JSON) or {}
        out.found = list(chosen.get("selections", {}).get(url, {}).get("docids", []))
        out.committed = annex.commit(self.top, message or str(selector))
        return out

    # -- what the remote does not ingest

    def _write(self, name: str, data: dict, message: str) -> bool:
        annex.write_json(self.top, f"{self.prefix}/{name}", data)
        return annex.commit(self.top, message)

    def taxa(self, progress=quiet) -> Asked:
        progress("the list of topics")
        client = self._client()
        try:
            topics = client.topics()
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        old = annex.read_json(self.top / self.prefix / tree.TAXONOMY_JSON)
        data = tree.taxonomy_record(self.site.url, old, topics, [])
        done = self._write(tree.TAXONOMY_JSON, data, "Topics")
        return Asked(found=[int(k) for k in topics], requests=client.requests, committed=done)

    def calendar(self, progress: Progress = quiet) -> Asked:
        """Bring the site's own events into ``events.json`` (U1)."""
        progress("the calendar")
        client = self._client()
        try:
            response, _ = client.request(client.url("ListEventsBy", allevents=1, format="ical"))
        except ERRORS as exc:
            raise IndiocdbError(f"the calendar could not be had: {exc}") from None
        warnings: list[str] = []
        events = calendar_events(response.body, warnings)
        done = self._write(EVENTS_JSON, {"site": self.site.url, "events": events}, "Calendar")
        return Asked(found=[e["id"] for e in events], warnings=warnings, requests=client.requests, committed=done)

    def authors(self, progress: Progress = quiet) -> Asked:
        """Bring the site's list of authors into ``authors.json`` (U2)."""
        progress("the list of authors")
        client = self._client()
        try:
            response, _ = client.request(client.url("ListAuthors"))
        except ERRORS as exc:
            raise IndiocdbError(f"the list of authors could not be had: {exc}") from None
        authors = author_list(response.text)
        if not authors:
            raise IndiocdbError(f"{response.url}: no authors found on the page")
        done = self._write(AUTHORS_JSON, {"site": self.site.url, "authors": authors}, "Authors")
        return Asked(found=[a["id"] for a in authors], requests=client.requests, committed=done)


# -- pure functions ----------------------------------------------------------------------


def calendar_events(body: bytes, warnings: list[str] | None = None) -> list[dict]:
    """The events of DocDB's calendar, as kept in ``events.json``.

    ``start`` and ``end`` are days (``all_day``, both included) or times, with an offset if the site gives
    a zone.  An event with one session and no breaks is reported by DocDB as that *session*, without its
    event's number.

    What DocDB writes (``VEntryOutput.pm``) is not quite iCal.  Zones are within the value,
    ``DTSTART:TZID=America/Chicago:20261001T090000``.  An event has days only, but is written from midnight
    to midnight, the end being its last day and not the day after.  Only sessions have times, and one
    without talks is said to take a minute.

    What cannot be read costs no more than itself: without a good end an event ends as it starts, and
    without a good start it is kept without days (None).  ``warnings`` gets how many there were, and what
    they look like.
    """
    from icalendar import Calendar
    if b"BEGIN:VCALENDAR" not in body[:2000]:
        raise IndiocdbError("the site did not answer with a calendar (is Perl's Data::ICal installed there?)")
    try:
        parsed = Calendar.from_ical(body)
    except ValueError as exc:
        raise IndiocdbError(f"the site's calendar could not be read: {exc}") from None
    found = {}
    bad: dict[str, list[str]] = {}
    for item in parsed.walk("VEVENT"):
        uid, url = str(item.get("UID", "")), str(item.get("URL", ""))
        kind, number = _event_id(uid, url)
        if number is None:
            bad.setdefault("without a number, left out", []).append(uid.partition("@")[0])
            continue
        start, end = _when(item, "DTSTART"), _when(item, "DTEND")
        if start is None:
            bad.setdefault("whose start cannot be read, kept without days", []).append(_raw(item, "DTSTART"))
        elif end is None and item.get("DTEND") is not None:
            bad.setdefault("whose end cannot be read, taken to end as they start", []).append(_raw(item, "DTEND"))
        if kind == "event" and _midnight(start) and (end is None or _midnight(end)):
            start, end = start.date(), max(start.date(), (end or start).date())
        elif kind == "session" and end is not None and end == start + timedelta(minutes=1):
            end = start
        else:
            start, end = _span(start, end)
        all_day = not isinstance(start, datetime)
        event = {"id": number, "kind": kind, "title": str(item.get("SUMMARY", "")).strip(), "all_day": all_day,
                 "start": start and start.isoformat(), "end": end and end.isoformat()}
        for key, name in (("LOCATION", "location"), ("DESCRIPTION", "description")):
            if text := str(item.get(key, "")).strip():
                event[name] = text
        if url:
            event["url"] = url
        found[kind, number] = event
    if warnings is not None:
        for what, values in bad.items():
            shapes = Counter(re.sub(r"\d", "9", v)[:40] for v in values).most_common(3)
            warnings.append(f"the calendar has {len(values)} events {what} ("
                            + ", ".join(f"{n} like {shape!r}" for shape, n in shapes) + ")")
    return [found[k] for k in sorted(found)]


#: A zone where DocDB puts it.
_ZONED = re.compile(r"^TZID=([^:;]+):(\d{8}T\d{6})$")


def _first(item, key: str):
    value = item.get(key)
    return value[0] if isinstance(value, list) and value else value  # given twice


def _raw(item, key: str) -> str:
    return str(_first(item, key) or "")


def _when(item, key: str) -> date | datetime | None:
    """A day or time of an event, or None: icalendar gives what it cannot read as text."""
    try:
        value = getattr(_first(item, key), "dt", None)
    except ValueError:  # which newer icalendar raises for what it could not read
        value = None
    if isinstance(value, date):  # which a datetime is too
        return value
    text = _raw(item, key).strip()
    if m := _ZONED.match(text):
        try:
            when = datetime.strptime(m[2], "%Y%m%dT%H%M%S")
        except ValueError:
            return None
        try:
            return when.replace(tzinfo=ZoneInfo(m[1]))
        except (KeyError, ValueError, OSError):  # a zone not known here: the site's, then
            return when
    for read in (date.fromisoformat, datetime.fromisoformat):  # such as 2026-10-02, which is not iCal's way
        try:
            return read(text)
        except ValueError:
            continue
    return None


def _midnight(when: date | datetime | None) -> bool:
    return isinstance(when, datetime) and when.time() == time.min


def _span(start: date | datetime | None, end: date | datetime | None) -> tuple:
    """A start and an end of one kind, in order, the last day included."""
    if start is None or end is None:
        return start, start
    if isinstance(start, datetime):
        if not isinstance(end, datetime):
            end = datetime(end.year, end.month, end.day, tzinfo=start.tzinfo)
        # with a zone on one of them only, they cannot be compared
        return start, start if (start.tzinfo is None) == (end.tzinfo is None) and end < start else end
    # iCal's end of a whole day is the day after, or the midnight before that
    if isinstance(end, datetime):
        end = end.date() if end.time() != time.min else end.date() - timedelta(days=1)
    else:
        end -= timedelta(days=1)
    return start, max(start, end)


def _event_id(uid: str, url: str) -> tuple[str, int | None]:
    query = parse_qs(urlsplit(url).query)
    for name, kind in (("sessionid", "session"), ("conferenceid", "event"), ("eventid", "event")):
        if query.get(name, [""])[0].isdigit():
            return kind, int(query[name][0])
    m = re.match(r"^(Session|Event|Conference|Meeting)\.(\d+)@", uid)
    if m:
        return ("session" if m[1] == "Session" else "event"), int(m[2])
    return "event", None


class _Authors(HTMLParser):
    """Links ``ListBy?authorid=N``: the text is a name, the title an institution."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: dict[int, dict] = {}
        self._link: tuple[int, str] | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        a = dict(attrs)
        number = parse_qs(urlsplit(a.get("href") or "").query).get("authorid", [""])[0]
        if number.isdigit():
            self._link, self._text = (int(number), a.get("title") or ""), []

    def handle_data(self, data):
        if self._link:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._link:
            number, institution = self._link
            if name := " ".join("".join(self._text).split()):
                self.found.setdefault(number, {"id": number, "name": name, **(
                    {"institution": " ".join(institution.split())} if institution.strip() else {})})
            self._link = None


def author_list(page: str) -> list[dict]:
    parser = _Authors()
    parser.feed(page)
    parser.close()
    return [parser.found[k] for k in sorted(parser.found)]


