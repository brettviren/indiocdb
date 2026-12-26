# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""An Indico site's JSON as rows: pure functions, without git or a network (sections 3.2 and 5.1)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from urllib.parse import unquote, urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..query.dates import utc_iso
from ..text.units import plain
from .rows import Context, FileRow, PersonRow, RecordRow, TaxonRow, day, display_name, local_time, name_key


def event_uri(ctx: Context, number) -> str:
    return f"indico:{ctx.canonical}/event/{number}"


def moment(when: dict | str | None, ctx: Context) -> str | None:
    """Indico's ``{date, time, tz}`` (or an ISO time) in UTC."""
    if not when:
        return None
    if isinstance(when, str):
        return local_time(when, ctx.site_zone)
    try:
        zone = ZoneInfo(when["tz"]) if when.get("tz") else ctx.site_zone
    except (ZoneInfoNotFoundError, ValueError):
        zone = ctx.site_zone
    try:
        there = datetime.fromisoformat(f"{when['date']}T{when.get('time') or '00:00:00'}")
    except (KeyError, ValueError):
        return None
    return utc_iso(there if there.tzinfo else there.replace(tzinfo=zone))


def _set_times(row: RecordRow, data: dict, ctx: Context) -> bool:
    start, end = moment(data.get("startDate"), ctx), moment(data.get("endDate"), ctx)
    if not start:
        return False
    row.start_at, row.end_at = start, end
    row.first_day, row.last_day = day(start, ctx.zone), day(end, ctx.zone) or day(start, ctx.zone)
    return True


def person(who: dict, role: str) -> PersonRow | None:
    name = who.get("fullName") or who.get("full_name") or who.get("name") or " ".join(
        filter(None, (who.get("first_name") or who.get("firstName"), who.get("last_name") or who.get("familyName"))))
    name = display_name(name or "")
    if not name:
        return None
    affiliation = (who.get("affiliation") or "").strip() or None
    email = (who.get("emailHash") or "").strip().lower() or None
    key = f"email:{email}" if email else f"name:{name_key(name)}|{name_key(affiliation or '')}"
    return PersonRow(key, name, role, affiliation, email)


def _people(record: dict, roles: Iterable[tuple[str, str]]) -> list[PersonRow]:
    out: list[PersonRow] = []
    for field, role in roles:
        found = record.get(field) or ()
        for who in [found] if isinstance(found, dict) else found:
            p = person(who, role)
            if p and not any((p.key, p.role) == (q.key, q.role) for q in out):
                out.append(p)
    return out


def file_path(ctx: Context, url: str) -> str | None:
    """Where the remote puts a file: the path of its download URL (as its ``tree.material_path``)."""
    base, parts = urlsplit(ctx.base_url), urlsplit(urljoin(ctx.base_url + "/", url))
    root = base.path.rstrip("/")
    if (parts.scheme, parts.netloc) != (base.scheme, base.netloc) or not (parts.path + "/").startswith(root + "/"):
        return None
    segments = [unquote(s) for s in parts.path[len(root):].split("/") if s]
    if len(segments) < 3 or segments[0] != "event" or any(
            s in (".", "..") or "/" in s or "\0" in s for s in segments):
        return None
    return "/".join([ctx.prefix, *segments])


def files(ctx: Context, *holders: dict) -> list[FileRow]:
    out: dict[str, FileRow] = {}
    for holder in holders:
        for folder in holder.get("folders") or ():
            for a in folder.get("attachments") or ():
                link = a.get("type") != "file"
                url = a.get("link_url") if link else a.get("download_url")
                if not url:
                    continue
                url = urljoin(ctx.base_url + "/", url)
                out.setdefault(url, FileRow(
                    name=a.get("title") or url if link else a.get("filename") or a.get("title") or url,
                    url=url, path=None if link else file_path(ctx, url),
                    description=plain(a.get("description")) or (
                        a.get("title") if not link and a.get("title") != a.get("filename") else None),
                    media_type=None if link else a.get("content_type"),
                    size=a.get("size") if isinstance(a.get("size"), int) else None,
                    md5=(a.get("checksum") or "").lower() or None,
                    modified_at=local_time(a.get("modified_dt") or "", ctx.site_zone)))
    found = list(out.values())
    if sum(f.path is not None for f in found) == 1:
        found = [FileRow(**{**f.__dict__, "is_main": f.path is not None}) for f in found]
    return found


def note(record: dict) -> str:
    """Minutes, which are HTML, as text."""
    found = record.get("note") or {}
    return plain(found if isinstance(found, str) else found.get("html") or found.get("content"))


def _strings(found) -> list[str]:
    return [str(k) for k in ([found] if isinstance(found, str) else found or ()) if k]


def category_path(steps: Iterable[dict]) -> list[TaxonRow]:
    out, above = [], None
    for step in steps:
        if step.get("id") is None:
            continue
        number = str(step["id"])
        out.append(TaxonRow("category", number, step.get("title") or step.get("name") or "", above))
        above = number
    return out


def event(ctx: Context, data: dict, source_path: str) -> tuple[list[RecordRow], list[TaxonRow]]:
    """``event.json`` as the event's record and those of its sessions and contributions, and its taxa."""
    e = data["event"]
    number = str(e["id"])
    taxa = category_path(data.get("categoryPath") or ())
    keywords = _strings(e.get("keywords"))
    if e.get("categoryId") is not None and not any(t.native_id == str(e["categoryId"]) for t in taxa):
        above = taxa[-1].native_id if taxa else None
        taxa.append(TaxonRow("category", str(e["categoryId"]), e.get("category") or "", above))
    mine = [("category", str(e["categoryId"]))] if e.get("categoryId") is not None else []
    protected = e.get("hasAnyProtection")
    top = RecordRow(
        uri=event_uri(ctx, number), kind="event", native_id=number, source_path=source_path,
        title=plain(e.get("title")) or f"Event {number}", url=e.get("url") or f"{ctx.base_url}/event/{number}/",
        location=_place(e), protected=protected if isinstance(protected, bool) else None,
        created_at=moment(e.get("creationDate"), ctx), taxa=mine + [("keyword", k.casefold()) for k in keywords],
        people=_people(e, (("chairs", "chair"), ("creator", "creator"))), files=files(ctx, e),
        abstract=plain(e.get("description")), keywords=keywords, minutes=note(e))
    taxa += [TaxonRow("keyword", k.casefold(), k) for k in keywords]
    _set_times(top, e, ctx)
    rows: dict[str, RecordRow] = {top.uri: top}

    def add(row: RecordRow, record: dict, parent: RecordRow) -> RecordRow:
        """Fill in what a part of the event takes from what holds it, and keep it once."""
        if row.uri in rows:
            return rows[row.uri]
        if not _set_times(row, record, ctx):
            row.first_day, row.last_day = parent.first_day, parent.last_day
        row.parent, row.protected, row.source_path = parent.uri, top.protected, source_path
        row.location = _place(record) or parent.location
        row.taxa = mine + [("keyword", k.casefold()) for k in row.keywords]
        taxa.extend(TaxonRow("keyword", k.casefold(), k) for k in row.keywords)
        row.modified_at = max((f.modified_at for f in row.files if f.modified_at), default=None)
        rows[row.uri] = row
        return row

    def contribution(c: dict, parent: RecordRow) -> None:
        ident = c.get("db_id") or c.get("id")
        if ident is None:
            return
        uri = f"{top.uri}/contribution/{ident}"
        row = add(RecordRow(
            uri=uri, kind="contribution", native_id=str(ident), source_path=source_path,
            title=plain(c.get("title")) or f"Contribution {ident}",
            url=c.get("url") or f"{ctx.base_url}/event/{number}/contributions/{ident}/",
            people=_people(c, (("speakers", "speaker"), ("primaryauthors", "author"), ("coauthors", "coauthor"))),
            files=files(ctx, c), abstract=plain(c.get("description")), keywords=_strings(c.get("keywords")),
            minutes=note(c)), c, parent)
        for s in c.get("subContributions") or ():
            sub = s.get("db_id") or s.get("id")
            if sub is None:
                continue
            add(RecordRow(
                uri=f"{uri}/sub/{sub}", kind="contribution", native_id=f"{ident}/{sub}", source_path=source_path,
                title=plain(s.get("title")) or f"Part {sub}", url=s.get("url") or row.url,
                people=_people(s, (("speakers", "speaker"), ("primaryauthors", "author"),
                                   ("coauthors", "coauthor"))),
                files=files(ctx, s), abstract=plain(s.get("description")), minutes=note(s)), s, row)

    for block in e.get("sessions") or ():
        session = block.get("session") if isinstance(block.get("session"), dict) else {}
        whose = session.get("db_id") or session.get("id") or block.get("db_id") or block.get("id")
        which = block.get("id") or whose
        if whose is None:
            continue
        row = add(RecordRow(
            uri=f"{top.uri}/session/{whose}/{which}", kind="session", native_id=f"{whose}/{which}",
            source_path=source_path, title=plain(block.get("title") or session.get("title")) or f"Session {whose}",
            url=block.get("url") or session.get("url") or f"{ctx.base_url}/event/{number}/sessions/{whose}/",
            people=_people({**session, **block}, (("conveners", "convener"), ("sessionConveners", "convener"))),
            files=files(ctx, block, session), minutes=note(block) or note(session),
            abstract=plain(block.get("description") or session.get("description"))), block, top)
        for c in block.get("contributions") or ():
            contribution(c, row)
    for c in e.get("contributions") or ():
        contribution(c, top)
    top.modified_at = max((m for r in rows.values() for m in
                           [r.modified_at, *(f.modified_at for f in r.files)] if m), default=None)
    return list(rows.values()), taxa


def _place(record: dict) -> str | None:
    where = [record.get("location"), record.get("roomFullname") or record.get("room")]
    return ", ".join(dict.fromkeys(str(w).strip() for w in where if w and str(w).strip())) or None


def category(ctx: Context, data: dict, source_path: str) -> tuple[list[RecordRow], list[TaxonRow]]:
    """``category.json`` as the listed events (depth ``list``) and the categories it names."""
    me = data.get("category") or {}
    path = me.get("path") or [*(me.get("parent_path") or ()), me]
    if me.get("id") is not None and not any(str(s.get("id")) == str(me["id"]) for s in path):
        path = [*path, me]
    taxa = category_path(path)
    number = str(me["id"]) if me.get("id") is not None else None
    for s in data.get("subcategories") or ():
        if s.get("id") is not None:
            taxa.append(TaxonRow("category", str(s["id"]), s.get("title") or "", number))
    known = {t.native_id for t in taxa}
    rows = []
    for e in data.get("events") or ():
        below = str(e["categoryId"]) if e.get("categoryId") is not None else number
        if below is not None and below not in known:
            # somewhere below this one; categories.json or the event itself may say where
            taxa.append(TaxonRow("category", below, e.get("category") or "", number, guess=True))
            known.add(below)
        row = RecordRow(
            uri=event_uri(ctx, e["id"]), kind="event", native_id=str(e["id"]), depth="list", source_path=source_path,
            title=plain(e.get("title")) or f"Event {e['id']}", url=e.get("url") or f"{ctx.base_url}/event/{e['id']}/",
            taxa=[("category", below)] if below is not None else [])
        _set_times(row, e, ctx)
        rows.append(row)
    return rows, taxa


def categories(data: dict) -> list[TaxonRow]:
    """The categories of ``categories.json`` (see ``backends.indico``), each with its parent."""
    return [TaxonRow("category", str(c["id"]), c.get("title") or "",
                     str(c["parentid"]) if c.get("parentid") is not None else None)
            for c in (data.get("categories") or {}).values()]
