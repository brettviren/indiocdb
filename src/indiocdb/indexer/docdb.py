# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""A DocDB site's JSON as rows: pure functions, without git or a network (sections 3.1 and 5.1)."""

from __future__ import annotations

from datetime import date
from urllib.parse import quote

from ..text.units import plain
from .rows import Context, FileRow, PersonRow, RecordRow, TaxonRow, day, display_name, local_time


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


def taxonomy(data: dict) -> list[TaxonRow]:
    """The taxa of ``taxonomy.json``."""
    out = _topics((data.get("topics") or {}).values())
    out += [TaxonRow("doctype", str(d["id"]), d.get("name") or f"type {d['id']}")
            for d in (data.get("doctypes") or {}).values()]
    groups: dict[str, list[str]] = {}
    for e in (data.get("events") or {}).values():
        if e.get("eventgroupid") is not None:
            groups.setdefault(str(e["eventgroupid"]), []).append(e.get("name") or "")
    # DocDB's XML gives a group's number only; when all its events have one name, that is likely the group's
    out += [TaxonRow("eventgroup", g, names[0] if len(set(names)) == 1 and names[0] else f"event group {g}")
            for g, names in sorted(groups.items())]
    return out


def _title(e: dict) -> str:
    return plain(e.get("fullname") or e.get("name") or e.get("title")) or f"Event {e['id']}"


def events(ctx: Context, taxonomy_data: dict | None, calendar: dict | None) -> list[RecordRow]:
    """The site's events: those documents name (days only), and those of its calendar, which wins for times.

    Sessions the calendar reports without their event stay records of their own.
    """
    seen = (taxonomy_data or {}).get("events") or {}
    known = {str(e["id"]): e for e in (calendar or {}).get("events") or () if e["kind"] == "event"}
    out = []
    for number in sorted(set(seen) | set(known), key=int):
        named, listed = seen.get(number), known.get(number)
        source = "events.json" if listed else "taxonomy.json"
        row = RecordRow(
            uri=event_uri(ctx, number), kind="event", native_id=number, source_path=f"{ctx.prefix}/{source}",
            title=_title(named) if named else _title(listed),
            url=(listed or {}).get("url") or f"{ctx.base_url}/DisplayMeeting?conferenceid={number}",
            location=(listed or {}).get("location") or (named or {}).get("location"),
            abstract=plain((named or {}).get("description") or (listed or {}).get("description")))
        if listed and (listed["start"] or not named):
            _times(ctx, row, listed)
        else:
            row.all_day, row.first_day = True, _day(named.get("start"))
            row.last_day = _day(named.get("end")) or row.first_day
        if named and named.get("eventgroupid") is not None:
            row.taxa.append(("eventgroup", str(named["eventgroupid"])))
        out.append(row)
    for s in (calendar or {}).get("events") or ():
        if s["kind"] != "session":
            continue
        row = RecordRow(uri=event_uri(ctx, s["id"], "session"), kind="event", native_id=f"session {s['id']}",
                        source_path=f"{ctx.prefix}/events.json", title=_title(s),
                        url=s.get("url") or f"{ctx.base_url}/DisplayMeeting?sessionid={s['id']}",
                        location=s.get("location"), abstract=plain(s.get("description")))
        _times(ctx, row, s)
        out.append(row)
    return out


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
