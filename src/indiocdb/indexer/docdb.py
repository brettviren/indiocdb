# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""A DocDB site's JSON as rows: pure functions, without git or a network (sections 3.1 and 5.1)."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date
from urllib.parse import quote

from ..text.units import plain
from .rows import Context, FileRow, PersonRow, RecordRow, TaxonRow, day, display_name, local_time, name_key


def document_uri(ctx: Context, docid) -> str:
    return f"docdb:{ctx.canonical}/doc/{docid}"


def event_uri(ctx: Context, number, kind: str = "event") -> str:
    return f"docdb:{ctx.canonical}/{kind}/{number}"


def file_path(ctx: Context, docid, version, name: str) -> str | None:
    """Where the remote puts a file (as its ``tree.file_path``)."""
    name = name.strip().replace("/", "_").replace("\0", "_")
    if name in ("", ".", ".."):
        return None
    return f"{ctx.prefix}/doc/{int(docid)}/v{int(version)}/{name}"


def _person(who: dict, role: str) -> PersonRow | None:
    name = who.get("fullname") or " ".join(filter(None, (who.get("firstname"), who.get("lastname"))))
    if who.get("id") is None or not name:
        return None
    return PersonRow(f"id:{who['id']}", display_name(name), role, affiliation=who.get("institution"))


def protection(version: dict) -> bool | None:
    """Whether a version is not for everyone: unknown if it names no groups that may see it."""
    groups = version.get("viewgroups")
    if not groups:
        return None
    return not any(g.get("name", "").strip().casefold() == "public" for g in groups)


def document(ctx: Context, data: dict, source_path: str) -> tuple[RecordRow, list[TaxonRow]]:
    """``document.json`` as its record (the latest version) and the taxa it names."""
    docid, latest = data["docid"], data["latest"]
    v = data["versions"][str(latest)]
    versions = sorted(h.get("modified", "") for h in data.get("history") or () if h.get("modified"))
    modified = local_time(v.get("modified", ""), ctx.site_zone)
    changed = day(modified, ctx.zone)
    record = RecordRow(
        uri=document_uri(ctx, docid), kind="document", native_id=str(docid), source_path=source_path,
        title=plain(v.get("title")) or f"Document {docid}", url=f"{ctx.base_url}/ShowDocument?docid={docid}",
        version=int(latest), doctype=(v.get("doctype") or {}).get("name"), first_day=changed, last_day=changed,
        modified_at=modified, protected=protection(v),
        # The site doesn't say when a document was made: its first version seen, if that is version 1.
        created_at=local_time(versions[0], ctx.site_zone)
        if versions and any(h.get("version") == 1 for h in data.get("history") or ()) else None,
        abstract=plain(v.get("abstract")), note="\n".join(filter(None, (plain(v.get("note")),
                                                                      plain(v.get("publicationinfo"))))),
        keywords=[k for k in v.get("keywords") or () if k])
    taxa = _topics(v.get("topics") or ())
    record.taxa += [(t.kind, t.native_id) for t in taxa]
    if v.get("doctype"):
        taxa.append(TaxonRow("doctype", str(v["doctype"]["id"]), v["doctype"].get("name") or "?"))
        record.taxa.append(("doctype", str(v["doctype"]["id"])))
    for k in record.keywords:
        taxa.append(TaxonRow("keyword", k.casefold(), k))
        record.taxa.append(("keyword", k.casefold()))
    for e in v.get("events") or ():
        record.relations.append(("for_event", event_uri(ctx, e["id"])))
        if e.get("eventgroupid") is not None:
            record.taxa.append(("eventgroup", str(e["eventgroupid"])))
            taxa.append(TaxonRow("eventgroup", str(e["eventgroupid"]), ""))
    for x in v.get("xrefto") or ():
        same = x.get("shortproject") in (None, "", data.get("project"))
        if same and x.get("docid") is not None and x["docid"] != docid:
            record.relations.append(("cites", document_uri(ctx, x["docid"])))
    for x in v.get("xrefby") or ():
        if x.get("shortproject") in (None, "", data.get("project")) and x.get("docid") not in (None, docid):
            record.relations.append(("cited_by", document_uri(ctx, x["docid"])))
    people = [_person(a, "author") for a in v.get("authors") or ()]
    if v.get("submitter"):
        people.append(_person(v["submitter"], "submitter"))
    record.people = [p for p in people if p]
    for number, version in data["versions"].items():
        for f in version.get("files") or ():
            path = file_path(ctx, docid, number, f.get("name", ""))
            if path is None:
                continue
            record.files.append(FileRow(
                name=f["name"], path=path, version=int(number), description=plain(f.get("description")) or None,
                url=f"{ctx.base_url}/RetrieveFile?docid={docid}&version={number}&filename={quote(f['name'])}",
                is_main=bool(f.get("main")), modified_at=local_time(version.get("modified", ""), ctx.site_zone)))
    return record, taxa


def _topics(topics) -> list[TaxonRow]:
    return [TaxonRow("topic", str(t["id"]), plain(t.get("name")) or f"topic {t['id']}",
                     str(t["parentid"]) if t.get("parentid") is not None else None) for t in topics]


def taxonomy(data: dict, groups: dict | None = None) -> list[TaxonRow]:
    """The taxa of ``taxonomy.json``, and the event groups ``groups.json`` names."""
    out = _topics((data.get("topics") or {}).values())
    out += [TaxonRow("doctype", str(d["id"]), d.get("name") or f"type {d['id']}")
            for d in (data.get("doctypes") or {}).values()]
    named = (groups or {}).get("eventgroups") or {}
    seen: dict[str, list[str]] = {}
    for e in (data.get("events") or {}).values():
        if e.get("eventgroupid") is not None:
            seen.setdefault(str(e["eventgroupid"]), []).append(e.get("name") or "")
    out += [TaxonRow("eventgroup", g, plain(n.get("name"))) for g, n in sorted(named.items())]
    # DocDB's XML gives a group's number only; when all its events have one name, that is likely the group's
    out += [TaxonRow("eventgroup", g, names[0] if len(set(names)) == 1 and names[0] else f"event group {g}")
            for g, names in sorted(seen.items()) if g not in named]
    return out


def _title(e: dict) -> str:
    return plain(e.get("fullname") or e.get("name") or e.get("title")) or f"Event {e['id']}"


@dataclass
class Names:
    """Whose the names in the calendar are.

    It gives a moderator by full name, and a topic by the names from the top down, ``Detector:TPC``; several of
    them are set apart by commas, which can also be within a name.  A name that is not just one author's or
    topic's is of no use, and goes to ``lost``.
    """

    authors: dict[str, set[PersonRow]] = field(default_factory=lambda: defaultdict(set))
    topics: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    lost: dict[str, set[str]] = field(default_factory=lambda: {"moderators": set(), "topics": set()})

    @classmethod
    def of(cls, taxonomy_data: dict | None, authors_data: dict | None) -> Names:
        out = cls()
        for a in authors(authors_data or {}):
            out.authors[name_key(a.name)].add(a)
        topics = {str(k): t for k, t in ((taxonomy_data or {}).get("topics") or {}).items()}
        for number in topics:
            path, at = [], number
            while at in topics and len(path) < 20:
                path.insert(0, plain(topics[at].get("name")))
                at = str(topics[at].get("parentid"))
            out.topics[_folded(":".join(path))].add(number)
        return out

    def _split(self, what: str, text: str | None, known: dict[str, set], fold) -> list:
        parts, out = [p.strip() for p in plain(text).split(",") if p.strip()], []
        while parts:
            for n in range(len(parts), 0, -1):  # the longest name first
                name = fold(", ".join(parts[:n]))
                if found := known.get(name) if name else None:
                    break
            if found and len(found) == 1:
                out += found
            else:
                self.lost[what].add(", ".join(parts[:n]))
            parts = parts[n:]
        return list(dict.fromkeys(out))

    def give(self, row: RecordRow, listed: dict) -> None:
        """Give an event its moderators and topics."""
        people = self._split("moderators", listed.get("moderators"), self.authors, _whole)
        row.people = [replace(p, role="moderator") for p in people]
        row.taxa += [("topic", n) for n in self._split("topics", listed.get("topics"), self.topics, _folded)]

    def warnings(self) -> list[str]:
        out = []
        for what, whose, known in (("moderators", "authors", self.authors), ("topics", "topics", self.topics)):
            if lost := sorted(self.lost[what]):
                some = "; ".join(lost[:3]) + ("; …" if len(lost) > 3 else "")
                out.append(f"{len(lost)} of the calendar's {what} are not just one of the site's {whose}, and are left "
                           f"out: {some}" + ("" if known else f" (the site's {whose} are not here: fetch them first)"))
        return out


def _folded(name: str) -> str:
    return " ".join(name.casefold().split())


def _whole(name: str) -> str:
    """A full name as compared; the calendar never writes "Doe, Jane", so a comma means more than one."""
    return "" if "," in name else name_key(name)


def events(ctx: Context, taxonomy_data: dict | None, calendar: dict | None,
           names: Names | None = None) -> list[RecordRow]:
    """The site's events: those documents name (days only), and those of its calendar, which wins for times.

    An event with one session is in the calendar as that session.  Where it is known which (``session_of``),
    the two are one record: the event's, which documents refer to, with what the calendar says of the
    session.  Other sessions are records of their own.  ``names`` tells whose the names of moderators and
    topics are, and is told which are no one's.
    """
    names = names or Names.of(taxonomy_data, None)
    seen = (taxonomy_data or {}).get("events") or {}
    known = {str(e["id"]): e for e in (calendar or {}).get("events") or () if e["kind"] == "event"}
    only = {number: s for number, s in linked(calendar).items() if number in seen}
    known |= only
    out = []
    for number in sorted(set(seen) | set(known), key=int):
        named, listed = seen.get(number), known.get(number)
        source = "events.json" if listed else "taxonomy.json"
        row = RecordRow(
            uri=event_uri(ctx, number), kind="event", native_id=number, source_path=f"{ctx.prefix}/{source}",
            title=_title(named) if named else _title(listed),
            url=((listed or {}).get("url") if number not in only else None)
            or f"{ctx.base_url}/DisplayMeeting?conferenceid={number}",
            location=plain((listed or {}).get("location") or (named or {}).get("location")) or None,
            abstract=plain((named or {}).get("description") or (listed or {}).get("description")))
        if listed and (listed["start"] or not named):
            _times(ctx, row, listed)
        else:
            row.all_day, row.first_day = True, _day(named.get("start"))
            row.last_day = _day(named.get("end")) or row.first_day
        if named and named.get("eventgroupid") is not None:
            row.taxa.append(("eventgroup", str(named["eventgroupid"])))
        names.give(row, listed or {})
        out.append(row)
    merged = {s["id"] for s in only.values()}
    for s in (calendar or {}).get("events") or ():
        if s["kind"] != "session" or s["id"] in merged:
            continue
        row = RecordRow(uri=event_uri(ctx, s["id"], "session"), kind="event", native_id=f"session {s['id']}",
                        source_path=f"{ctx.prefix}/events.json", title=_title(s),
                        url=s.get("url") or f"{ctx.base_url}/DisplayMeeting?sessionid={s['id']}",
                        location=plain(s.get("location")) or None, abstract=plain(s.get("description")))
        _times(ctx, row, s)
        names.give(row, s)
        out.append(row)
    return out


def linked(calendar: dict | None) -> dict[str, dict]:
    """The only session of an event, by the event's number, where that is known."""
    listed = {(e["kind"], e["id"]): e for e in (calendar or {}).get("events") or ()}
    return {n: listed["session", s] for n, s in ((calendar or {}).get("session_of") or {}).items()
            if ("session", s) in listed and ("event", int(n)) not in listed}


def _day(text: str | None) -> str | None:
    try:
        return date.fromisoformat((text or "")[:10]).isoformat()
    except ValueError:
        return None


def _times(ctx: Context, row: RecordRow, e: dict) -> None:
    if e["all_day"]:
        row.all_day, row.first_day, row.last_day = True, _day(e["start"]), _day(e["end"])
        return
    row.start_at, row.end_at = local_time(e["start"], ctx.site_zone), local_time(e["end"], ctx.site_zone)
    row.first_day = day(row.start_at, ctx.zone)
    row.last_day = day(row.end_at, ctx.zone) or row.first_day


def authors(data: dict) -> list[PersonRow]:
    """The accounts of ``authors.json``."""
    return [PersonRow(f"id:{a['id']}", display_name(a["name"]), "", affiliation=a.get("institution"))
            for a in data.get("authors") or ()]
