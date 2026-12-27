# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fake DocDB and Indico sites on localhost.

Adapted from the tests of git-annex-remote-docdb and git-annex-remote-indico, and extended with what
indiocdb asks besides: DocDB's calendar and list of authors, stable numbers of authors, and Indico's
tree of categories.
"""

import base64
import hashlib
import html
import json
import re
import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

USER, PASSWORD = "jdoe", "s3cret-pass"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass
class Version:
    title: str
    modified: str
    files: dict[str, bytes] = field(default_factory=dict)
    topics: list[int] = field(default_factory=list)
    authors: list[str] = field(default_factory=lambda: ["Jane Doe"])
    abstract: str = ""
    keywords: list[str] = field(default_factory=list)
    groups: list[str] = field(default_factory=lambda: ["dune"])
    doctype: str = "Talks"
    events: list[int] = field(default_factory=list)
    xrefto: list[int] = field(default_factory=list)


class DocDBSite:
    """What the fake site holds, and what it saw."""

    def __init__(self, port: int):
        self.port = port
        self.base = f"http://127.0.0.1:{port}/cgi-bin/sso"
        self.idp = f"http://localhost:{port}"
        self.topics: dict[int, tuple[str, int | None]] = {}
        self.docs: dict[int, dict[int, Version]] = {}
        self.sessions: set[str] = set()
        self.log: list[str] = []
        self.numbers: dict[str, int] = {}
        self.institutions: dict[str, str] = {}
        self.calendar: list[str] = []
        #: The session that stands in the calendar for an event with only one.
        self.only_session: dict[int, int] = {}
        #: Series of events, and those who may see documents: DocDB calls both groups.
        self.event_groups: dict[int, str] = {}
        self.access_groups: dict[int, str] = {}
        self.captcha = False
        self.cloudflare = False

    def url(self, kind: str = "sso") -> str:
        return f"http://127.0.0.1:{self.port}/cgi-bin/{kind}"

    def add(self, docid: int, version: int, title: str, day: str, **kw) -> Version:
        v = Version(title, f"{day} 10:00:00", **kw)
        self.docs.setdefault(docid, {})[version] = v
        return v

    def count(self, what: str) -> int:
        return sum(1 for line in self.log if what in line)

    def number(self, name: str) -> int:
        """An author's number, the same wherever the name appears."""
        return self.numbers.setdefault(name, 70 + len(self.numbers))

    def meeting(self, number: int, title: str, start: str, end: str, session: bool = False, place: str = "",
                moderators: str = "", topics: str = "") -> None:
        """Put an event in the calendar; days as YYYYMMDD (the end included), times as YYYYMMDDTHHMMSS.

        Written as DocDB does: a zone within the value, and days as midnights.
        """
        start, end = (f"TZID=America/Chicago:{t}" + ("T000000" if len(t) == 8 else "") for t in (start, end))
        query = "sessionid" if session else "conferenceid"
        self.calendar.append("\r\n".join([
            "BEGIN:VEVENT", f"UID:{'Session' if session else 'Event'}.{number}@127.0.0.1", f"SUMMARY:{title}",
            f"DTSTART:{start}", f"DTEND:{end}", *([f"LOCATION:{place}"] if place else []),
            *(f"{k}:" + v.replace(";", "\\;").replace(",", "\\,") for k, v in
              (("X-MODERATORS", moderators), ("X-TOPICS", topics)) if v),
            f"URL:{self.url('public')}/DisplayMeeting?{query}={number}", "END:VEVENT"]))

    # -- DocDB's XML

    def person(self, tag: str, name: str, number: int) -> str:
        first, _, last = name.partition(" ")
        return (f'<{tag} id="{number}"><firstname>{html.escape(first)}</firstname>'
                f'<lastname>{html.escape(last)}</lastname><fullname>{html.escape(name)}</fullname></{tag}>')

    def revision(self, base: str, docid: int, version: int, full: bool) -> str:
        v = self.docs[docid][version]
        out = [f'<docrevision docid="{docid}" version="{version}" modified="{v.modified}" '
               f'href="{base}/ShowDocument?docid={docid}&amp;version={version}">',
               f"<title>{html.escape(v.title)}</title>"]
        if full:
            out.append(f'<doctype id="2"><name>{v.doctype}</name><description>Slides of talks</description></doctype>')
            out += [f'<viewgroup id="{i}"><name>{g}</name><description>{g} group</description></viewgroup>'
                    for i, g in enumerate(v.groups, 1)]
            out.append(self.person("submitter", v.authors[0], self.number(v.authors[0])))
        out += [self.person("author", a, self.number(a)) for a in v.authors]
        if not full:
            return "".join(out) + "</docrevision>"
        for t in v.topics:
            name, parent = self.topics[t]
            out.append(f'<topic id="{t}"' + (f' parentid="{parent}"' if parent else "")
                       + f"><name>{html.escape(name)}</name>"
                       f"<description>{html.escape(name)} long</description></topic>")
        for e in v.events:
            out.append(f'<event id="{e}" eventgroupid="3" start="2026-10-01" end="2026-10-03" '
                       f'href="https://indico.example/event/{e}/"><name>Collaboration meeting</name>'
                       f"<fullname>DUNE collaboration meeting</fullname><location>FNAL</location></event>")
        out.append(f"<abstract>{html.escape(v.abstract)}</abstract>")
        out += [f"<keyword>{html.escape(k)}</keyword>" for k in v.keywords]
        out.append("<note></note>")
        for i, name in enumerate(v.files):
            out.append(f'<file href="{base}/RetrieveFile?docid={docid}&amp;version={version}&amp;'
                       f'filename={quote(name)}" id="{i + 1}" main="{"yes" if i == 0 else "no"}">'
                       f"<name>{html.escape(name)}</name></file>")
        out += [f'<xrefto docid="{x}" shortproject="DUNE"/>' for x in v.xrefto]
        out.append("<publicationinfo></publicationinfo><otherversions>")
        out += [f'<docrevision docid="{docid}" version="{n}" modified="{w.modified}" href="x"/>'
                for n, w in sorted(self.docs[docid].items())]
        out.append("</otherversions></docrevision>")
        return "".join(out)

    def xml(self, base: str, docs: list[tuple[int, int]], full: bool) -> bytes:
        body = "".join(f'<document id="{d}" href="{base}/ShowDocument?docid={d}">{self.revision(base, d, v, full)}'
                       f"</document>" for d, v in docs)
        return (f'<?xml version="1.0" encoding="ISO-8859-1"?>\n<docdb version="8.8.9" href="{base}/" '
                f'project="Deep Underground Neutrino Experiment" shortproject="DUNE">{body}</docdb>').encode("latin-1")

    def below(self, topic: int) -> set[int]:
        out, todo = set(), [topic]
        while todo:
            t = todo.pop()
            out.add(t)
            todo += [k for k, (_, p) in self.topics.items() if p == t]
        return out

    def topic_list(self, base: str) -> bytes:
        def tree(parent, depth) -> str:
            kids = sorted(k for k, (_, p) in self.topics.items() if p == parent)
            if not kids:
                return ""
            items = "".join(f'<li><a href="{base}/ListBy?topicid={k}" title="x">{html.escape(self.topics[k][0])}</a>'
                            f"{tree(k, depth + 1)}</li>" for k in kids)
            return f'<ul class="{depth}-deep">{items}</ul>'
        tops = sorted(k for k, (_, p) in self.topics.items() if p is None)
        cells = "".join(f'<td><strong><a href="{base}/ListBy?topicid={k}" title="{self.topics[k][0]}">'
                        f"{html.escape(self.topics[k][0])}</a></strong>{tree(k, 2)}</td>" for k in tops)
        return (f'<html><head><title>List of Topics</title></head><body><div id="nav"><ul><li>Home</li></ul></div>'
                f"<table><tr>{cells}</tr></table></body></html>").encode()


class DocDBHandler(BaseHTTPRequestHandler):
    site: DocDBSite

    def log_message(self, *args):
        pass

    def _send(self, status, body: bytes = b"", kind="text/html; charset=utf-8", headers=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, where: str, headers=()):
        self._send(303, b"<html><title>303 See Other</title></html>", headers=[("Location", where), *headers])

    def _cookies(self) -> dict[str, str]:
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k:
                out[k] = v
        return out

    def _host(self) -> str:
        return (self.headers.get("Host") or "").split(":")[0]

    def do_GET(self):
        self._handle(None)

    def do_POST(self):
        size = int(self.headers.get("Content-Length") or 0)
        self._handle({k: v[0] for k, v in parse_qs(self.rfile.read(size).decode()).items()})

    def _handle(self, form):
        s = self.site
        parts = urlsplit(self.path)
        path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        s.log.append(f"{self.command} {self._host()} {self.path}")
        if s.cloudflare:
            return self._send(403, b"<html><head><title>Just a moment...</title></head></html>",
                              headers=[("cf-mitigated", "challenge"), ("Server", "cloudflare")])
        if self._host() == "localhost":
            return self._idp(path, query, form)
        if path == "/mellon/login":
            target = s.idp + "/idp/SSO.saml2?" + urlencode({"SAMLRequest": "req", "RelayState": query["ReturnTo"]})
            return self._redirect(target, [("Set-Cookie", "mellon-cookie=cookietest; Path=/")])
        if path == "/mellon/postResponse":
            if not form or not form.get("SAMLResponse", "").startswith("ok-"):
                return self._send(400, b"<html><title>Bad SAML</title></html>")
            session = secrets.token_hex(8)
            s.sessions.add(session)
            return self._redirect(form["RelayState"], [("Set-Cookie", f"mellon-sso={session}; Path=/; HttpOnly")])
        if path.startswith("/cgi-bin/sso/"):
            if self._cookies().get("mellon-sso") not in s.sessions:
                here = f"http://127.0.0.1:{s.port}{self.path}"
                return self._redirect(f"/mellon/login?{urlencode({'ReturnTo': here, 'IdP': s.idp + '/idp'})}")
            return self._docdb(path.split("/", 3)[2], path.rsplit("/", 1)[1], query)
        if path.startswith("/cgi-bin/private/"):
            expected = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
            if self.headers.get("Authorization") != expected:
                return self._send(401, b"<html><title>401 Unauthorized</title></html>",
                                  headers=[("WWW-Authenticate", 'Basic realm="DocDB"')])
            return self._docdb("private", path.rsplit("/", 1)[1], query)
        if path.startswith("/cgi-bin/public/"):
            return self._docdb("public", path.rsplit("/", 1)[1], query)
        return self._send(404, b"<html><title>Not Found</title></html>")

    def _idp(self, path, query, form):
        s = self.site
        captcha = f'<div id="captchaEnabled" hidden>{"true" if s.captcha else "false"}</div>'
        if path == "/idp/SSO.saml2":
            options = "".join(f'<option value="{v}">{t}</option>' for v, t in (
                ("ad..FormBased", "a. Services Username and Password"), ("ad..KrbOrForm", "c. Kerberos")))
            page = (f'<html><head><title>Select Authentication System</title></head><body>'
                    f'<form method="GET" action="/idp/x1/resumeSAML20/idp/SSO.ping">'
                    f'<select name="pfidpadapterid">{options}</select>'
                    f'<input type="checkbox" name="rememberChoice" value="true" unchecked />'
                    f'<input type="submit" value="Continue"/></form></body></html>')
            relay = query.get("RelayState", "")
            return self._send(200, page.encode(), headers=[("Set-Cookie", f"PF={quote(relay)}; Path=/")])
        if path == "/idp/x1/resumeSAML20/idp/SSO.ping":
            relay = parse_qs("r=" + self._cookies().get("PF", ""))["r"][0]
            login = (f'<html><head><title>Sign On</title></head><body>{captcha}{{error}}'
                     f'<form method="POST" action="/idp/x1/resumeSAML20/idp/SSO.ping" autocomplete="off">'
                     f'<input id="username" type="text" name="pf.username" value=""/>'
                     f'<input id="password" type="password" name="pf.pass"/>'
                     f'<input type="hidden" name="pf.ok" value=""/><input type="hidden" name="pf.cancel" value=""/>'
                     f'<input type="hidden" name="pf.adapterId" value="FormBased"/></form></body></html>')
            if form is None:
                if query.get("pfidpadapterid") != "ad..FormBased":
                    return self._send(200, b"<html><title>Kerberos</title><body>no form here</body></html>")
                return self._send(200, login.replace("{error}", "").encode())
            if form.get("pf.ok") != "clicked" or (form.get("pf.username"), form.get("pf.pass")) != (USER, PASSWORD):
                error = ('<div class="ping-messages"><div class="ping-error">We didn\'t recognize the username '
                         'or password you entered. Please try again.</div></div>')
                return self._send(200, login.replace("{error}", error).encode())
            page = (f'<html><head><title>Submit Form</title></head><body onload="document.forms[0].submit()">'
                    f'<form method="post" action="http://127.0.0.1:{s.port}/mellon/postResponse">'
                    f'<input type="hidden" name="SAMLResponse" value="ok-{secrets.token_hex(4)}"/>'
                    f'<input type="hidden" name="RelayState" value="{html.escape(relay)}"/>'
                    f'<noscript><input type="submit" value="Resume"/></noscript></form></body></html>')
            return self._send(200, page.encode())
        return self._send(404, b"<html><title>IdP: not found</title></html>")

    def _docdb(self, kind, script, q):
        s = self.site
        base = s.url(kind)
        if script == "DocumentDatabase":
            return self._send(200, b"<html><head><title>DUNE DocDB</title></head><body>DocDB</body></html>")
        if script == "ListTopics":
            return self._send(200, s.topic_list(base))
        if script == "ShowDocument" and q.get("outformat", "").lower() == "xml":
            d = int(q["docid"])
            versions = s.docs.get(d, {})
            v = int(q["version"]) if "version" in q else (max(versions) if versions else 0)
            found = [(d, v)] if v in versions else []
            return self._send(200, s.xml(base, found, True), "text/xml")
        if script == "Search" and q.get("outformat", "").lower() == "xml":
            wanted = set()
            for k in ("topics",):
                if k in q:
                    t = int(q[k])
                    wanted |= s.below(t) if q.get("includesubtopics") else {t}
            found = []
            for d, versions in sorted(s.docs.items()):
                v = max(versions)
                rev = versions[v]
                if wanted and not set(rev.topics) & wanted:
                    continue
                if "authors" in q and int(q["authors"]) not in [s.number(a) for a in rev.authors]:
                    continue
                if "events" in q and int(q["events"]) not in rev.events:
                    continue
                if "afteryear" in q:
                    after = f"{q['afteryear']}-{MONTHS.index(q['aftermonth']) + 1:02d}-{int(q['afterday']):02d}"
                    if max(w.modified for w in versions.values()) <= after:
                        continue
                if "beforeyear" in q:
                    before = f"{q['beforeyear']}-{MONTHS.index(q['beforemonth']) + 1:02d}-{int(q['beforeday']):02d}"
                    if rev.modified[:10] > before:
                        continue
                found.append((d, v))
            return self._send(200, s.xml(base, found, False), "text/xml")
        if script == "ListEventsBy" and q.get("format") == "ical":
            entries = s.calendar
            if number := q.get("eventid"):  # empty if there is none, or none for you
                only = s.only_session.get(int(number))
                want = f"Session.{only}@" if only else f"Event.{number}@"
                entries = [e for e in entries if f"UID:{want}" in e]
            text = "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//fake//DocDB//", *entries,
                                "END:VCALENDAR", ""])
            return self._send(200, text.encode(), "text/calendar")
        if script == "ListAllMeetings":  # as MeetingHTML.pm's EventsByGroup writes it
            cells = "".join(f'<td><table><tr><td colspan="4"><strong><a href="{base}/ListBy?eventgroupid={n}">'
                            f'{html.escape(g)}</a></strong></td></tr><tr><th><a href="{base}/ListAllMeetings?'
                            f'eventgroupid={n}">...more information...</a></th></tr></table></td>'
                            for n, g in s.event_groups.items())
            return self._send(200, f"<html><body><table><tr>{cells}</tr></table></body></html>".encode())
        if script == "ListGroups":
            rows = "".join(f'<tr><td><a href="{base}/ListBy?groupid={n}" title="{g} group">{g}</a></td>'
                           f"<td>{g} group</td></tr>" for n, g in s.access_groups.items())
            return self._send(200, f"<html><body><table>{rows}</table></body></html>".encode())
        if script == "ListAuthors":
            links = "".join(f'<li><a href="{base}/ListBy?authorid={n}" title="{s.institutions.get(a, "")}">'
                            f"{html.escape(a.partition(' ')[2])}, {html.escape(a.partition(' ')[0])}</a></li>"
                            for a, n in s.numbers.items())
            return self._send(200, f"<html><body><ul>{links}</ul></body></html>".encode())
        if script == "RetrieveFile":
            d, v, name = int(q["docid"]), int(q["version"]), q.get("filename", "")
            data = s.docs.get(d, {}).get(v)
            if data is None or name not in data.files:
                return self._send(200, b"<html><title>File Retrieve Results</title><body>DocDB "
                                       b'<dl class="warning"><dt>No appropriate file was found.</dt></dl>'
                                       b"</body></html>")
            return self._send(200, data.files[name], "application/pdf")
        return self._send(404, b"<html><title>DocDB: no such script</title></html>")


# -- Indico ----------------------------------------------------------------------

TOKEN = "indp_secret-test-token"
#: A token with the scope read:legacy_api only: good for the export API, refused by web pages.
NARROW = "indp_narrow-test-token"
#: What Indico puts in the forms of someone who is not signed in.
CSRF = "00000000-0000-0000-0000-000000000000"


class IndicoSite:
    """What the fake site holds: events by number, files by path, categories by number."""

    def __init__(self, base: str):
        self.base = base
        self.events: dict[int, dict] = {}
        self.files: dict[str, bytes] = {}
        self.categories: dict[int, dict] = {}
        self.protected: set[int] = set()
        #: The access keys of the events that need one, and by session (its cookie) those given in it.
        self.keys: dict[int, str] = {}
        self.sessions: dict[str, dict[int, str]] = {}
        #: The token no longer works: every request is answered with 401.
        self.revoked = False
        self.log: list[str] = []

    def attachment(self, event: int, folder: int, number: int, name: str, data: bytes, where: str = "",
                   checksum=True) -> dict:
        path = f"/event/{event}/{where}attachments/{folder}/{number}/{quote(name)}"
        self.files[path] = data
        record = {"_type": "attachment", "id": number, "type": "file", "title": name, "filename": name,
                  "download_url": self.base + path, "content_type": "application/pdf", "size": len(data),
                  "modified_dt": "2026-10-01T10:00:00+00:00", "is_protected": event in self.protected}
        if checksum:
            record["checksum"] = hashlib.md5(data).hexdigest()
        return record

    def upload(self, record: dict, data: bytes) -> None:
        """Upload a file again: same URL, other bytes."""
        self.files[urlsplit(record["download_url"]).path] = data
        record.update(size=len(data), checksum=hashlib.md5(data).hexdigest())

    def category(self, number: int, title: str, parent: int | None = None, protected: bool = False) -> None:
        """A category; its events are those of the categories below it too."""
        path = [*(self.categories[parent]["info"]["path"] if parent is not None else ()),
                {"id": number, "title": title}]
        self.categories[number] = {"info": {"id": number, "title": title, "path": path}, "below": {number},
                                   "parent": parent}
        while parent is not None:
            self.categories[parent]["below"].add(number)
            parent = self.categories[parent]["parent"]

    def talk(self, number: int, title: str, speakers=(), day: str = "", time: str = "10:00:00", files=(),
             **more) -> dict:
        """A contribution; speakers are (name, e-mail hash or None, affiliation)."""
        when = {"startDate": {"date": day, "time": time, "tz": "UTC"},
                "endDate": {"date": day, "time": time, "tz": "UTC"}} if day else {}
        return {"_type": "Contribution", "id": str(number), "db_id": number, "title": title, "description": "",
                "speakers": [{"fullName": n, "emailHash": h, "affiliation": a} for n, h, a in speakers],
                "primaryauthors": [], "coauthors": [], "keywords": [],
                "folders": [{"_type": "folder", "id": number, "attachments": list(files)}] if files else [],
                **when, **more}

    def event(self, number: int, title: str, day: str, category: int = 7, files=(), contributions=(), **more) -> dict:
        record = {
            "_type": "Conference", "id": str(number), "title": title, "categoryId": category,
            "category": "Group meetings", "url": f"{self.base}/event/{number}/",
            "startDate": {"date": day, "time": "10:00:00", "tz": "UTC"},
            "endDate": {"date": day, "time": "11:00:00", "tz": "UTC"},
            "description": f'<p>See <a href="{self.base}/event/{number}/contributions/501/">the talk</a>.</p>',
            "chairs": [{"fullName": "Chair, Carol", "emailHash": "c" * 32, "affiliation": "BNL"}],
            "material": [{"repeat": True}],
            "folders": [{"_type": "folder", "id": 9, "title": None, "attachments": list(files)}],
            "contributions": list(contributions), "sessions": [],
            "creationDate": {"date": "2026-01-05", "time": "09:00:00", "tz": "UTC"},
            "hasAnyProtection": number in self.protected,
        }
        record.update(more)
        self.events[number] = record
        return record


class IndicoHandler(BaseHTTPRequestHandler):
    site: IndicoSite

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, kind="application/json", head=False):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data).encode())

    def _authorized(self, web: bool = False) -> bool:
        given = self.headers.get("Authorization")
        return given == f"Bearer {TOKEN}" or (not web and given == f"Bearer {NARROW}")

    def _scope_refused(self, head=False) -> bool:
        """Indico refuses a token without the scope a web page needs, even for a public page."""
        if self.headers.get("Authorization") == f"Bearer {NARROW}":
            body = json.dumps({"message": "The request requires higher privileges than provided by "
                                          "the access token."}).encode()
            self._send(403, body, head=head)
            return True
        return False

    def _session(self) -> str | None:
        m = re.search(r"indico_session=(\w+)", self.headers.get("Cookie") or "")
        return m[1] if m else None

    def _locked(self, number: int, session: str | None = None) -> bool:
        """Whether an event needs an access key that was not given in the session."""
        given = self.site.sessions.get(session or self._session(), {})
        return number in self.site.keys and given.get(number) != self.site.keys[number]

    def _key_form(self, number: int, head=False):
        self._send(200, f"""<html><form action="/event/{number}/key-access" method="post">
            <input type="hidden" value="{CSRF}" name="csrf_token"><input type="password" name="access_key">
            </form></html>""".encode(), "text/html; charset=utf-8", head)

    def do_POST(self):
        path = urlsplit(self.path).path
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        self.site.log.append(f"POST {path}")
        m = re.fullmatch(r"/event/(\d+)/key-access", path)
        if not m:
            return self._json({"message": "not found"}, 404)
        if self.headers.get("Authorization"):  # neither token may write
            return self._json({"message": "The request requires higher privileges than provided"}, 403)
        if form.get("csrf_token") != CSRF:
            return self._json({"message": "It looks like there was a problem with your current session"}, 400)
        session = self._session() or f"s{len(self.site.sessions)}"
        self.site.sessions.setdefault(session, {})[int(m[1])] = form.get("access_key", "")
        body = json.dumps({"valid": not self._locked(int(m[1]), session)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", f"indico_session={session}; Path=/; HttpOnly")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _event_page(self, number: int, head: bool):
        if number not in self.site.events:
            return self._send(404, b"<html><title>Not Found</title></html>", "text/html", head)
        if self._locked(number):
            return self._key_form(number, head)
        if number in self.site.protected and not self._authorized(web=True):
            self.send_response(302)
            self.send_header("Location", "/login/")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        return self._send(200, b"<html>The event</html>", "text/html", head)

    def _event_list(self, category: int, query: dict):
        """The events on a category's page: also those the asker may not see."""
        if not query.get("before") and not query.get("after"):
            return self._json({"message": "before or after must be given"}, 400)
        shown = [(n, e) for n, e in self.site.events.items() if e["categoryId"] == category
                 and query.get("after", "0") <= e["startDate"]["date"][:7] < query.get("before", "9")]
        return self._json({"success": True, "html": "".join(
            f'<li><a class="icon-calendar" href="/event/{n}/event.ics"></a>'
            f'<a href="{self.site.base}/event/{n}/">{e["title"]}</a></li>' for n, e in shown)})

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        if self.site.revoked:
            return self._send(401, b'{"error": "invalid_token"}', head=head)
        parts = urlsplit(self.path)
        path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.site.log.append(path)
        if path.startswith("/export/event/"):
            number = int(path.split("/")[-1].removesuffix(".json"))
            if number in self.site.protected and not self._authorized():
                return self._json({"message": "Access denied"}, 403)
            found = [self.site.events[number]] if number in self.site.events and not self._locked(number) else []
            return self._json({"count": len(found), "results": found})
        if path.startswith("/export/categ/"):
            number = int(path.split("/")[-1].removesuffix(".json"))
            first, last = query.get("from", "0000"), query.get("to", "9999")
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", 1000))
            listed = [{k: v for k, v in e.items() if k not in ("contributions", "sessions")}
                      for e in self.site.events.values()
                      if e["categoryId"] in self.site.categories.get(number, {}).get("below", {number})
                      and first <= e["startDate"]["date"] <= last and int(e["id"]) not in self.site.protected
                      and not self._locked(int(e["id"]))]
            page = listed[offset:offset + limit]
            info = {"eventCategories": [
                {"categoryId": n, "path": [{"id": s["id"], "name": s["title"]}
                                           for s in self.site.categories[n]["info"]["path"]]}
                for n in sorted({e["categoryId"] for e in page}) if n in self.site.categories]}
            return self._json({"count": len(page), "results": page, "additionalInfo": info})
        if path.startswith("/category/") and path.endswith("/info"):
            if self._scope_refused():
                return
            number = int(path.split("/")[2])
            c = self.site.categories.get(number)
            if not c:
                return self._json({"message": "not found"}, 404)
            return self._json({"category": c["info"], "subcategories": [
                {"id": n, "title": k["info"]["title"]} for n, k in self.site.categories.items()
                if k["parent"] == number], "success": True})
        if m := re.fullmatch(r"/category/(\d+)/event-list", path):
            return None if self._scope_refused() else self._event_list(int(m[1]), query)
        if m := re.fullmatch(r"/event/(\d+)/", path):
            return self._event_page(int(m[1]), head)
        if path == "/api/user/":
            return self._json({"full_name": "Jane Doe", "email": "jane@example.org"} if self._authorized() else None)
        if path in self.site.files:
            if self._scope_refused(head):
                return
            number = int(path.split("/")[2])
            if self._locked(number):
                return self._key_form(number, head)
            if number in self.site.protected and not self._authorized(web=True):
                return self._send(403, b"<html><title>Forbidden</title></html>", "text/html", head)
            return self._send(200, self.site.files[path], "application/octet-stream", head)
        if unquote(path) != path and quote(unquote(path)) in self.site.files:
            return self._send(200, self.site.files[quote(unquote(path))], "application/octet-stream", head)
        return self._json({"message": "not found"}, 404)


@contextmanager
def serve(kind: str):
    """A fake site of a kind (``docdb``, ``indico``), answering while the context lasts."""
    handler, site = {"docdb": (DocDBHandler, DocDBSite), "indico": (IndicoHandler, IndicoSite)}[kind]
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    s = site(port) if kind == "docdb" else site(f"http://127.0.0.1:{port}")
    server.RequestHandlerClass = type("H", (handler,), {"site": s})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield s
    finally:
        server.shutdown()
        server.server_close()
