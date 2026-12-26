# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The pages, and what their forms do."""

from __future__ import annotations

import calendar as months
import secrets
from datetime import date, timedelta
from urllib.parse import quote, urlencode

from flask import Blueprint, Response, abort, current_app, redirect, render_template, request, send_file
from markupsafe import Markup, escape

from .. import IndiocdbError
from ..query.dates import WEEKDAYS, add_months, ago, parse_age, parse_iso
from ..render import text as layouts
from ..render.page import safe_url
from ..render.rss import record_path
from ..search import OFF, ON
from ..views import LAYOUTS, View
from . import _local, _same, service

bp = Blueprint("pages", __name__)
PAGE = 100


def install(app) -> None:
    """What the templates use."""
    def here(**change) -> str:
        args = {**request.args.to_dict(), **change}
        rest = urlencode({k: v for k, v in args.items() if v not in (None, "")})
        return request.path + ("?" + rest if rest else "")

    def marked(snippet: str) -> Markup:
        return Markup(str(escape(snippet)).replace(ON, "<mark>").replace(OFF, "</mark>"))

    def moment(iso: str | None) -> str:
        return parse_iso(iso).astimezone(service().config.zone).strftime("%Y-%m-%d %H:%M") if iso else ""

    app.jinja_env.filters.update(marked=marked, records=layouts.records, moment=moment, ago=ago, safe_url=safe_url,
                                 day_name=layouts.day_name, urlquote=lambda s: quote(s, safe=""))
    app.jinja_env.globals.update(
        here=here, record_path=record_path, names=layouts.names, sites=lambda: service().config.sites.values(),
        when=lambda i: layouts.when(i, service().config.zone), clock=lambda m: layouts.clock(m, service().config.zone),
        agenda=layouts.agenda, by_day=layouts.by_day, by_person=layouts.by_person,
        ls_url=lambda q, **more: "/ls?" + urlencode({"q": q, **more}), layouts=LAYOUTS)


# -- looking ----------------------------------------------------------------------------------


@bp.get("/")
def home():
    s = service()
    return render_template("home.html", views=s.views(), today=s.ls("kind:event when:today", limit=50),
                           note=s.coverage("kind:event when:today"), status=s.status())


@bp.get("/search")
def search():
    s, q, within = service(), request.args.get("q", ""), request.args.get("in", "")
    by = request.args.get("by", "auto")
    found = s.search(q, within, by if by in ("auto", "words", "meaning") else "auto", limit=30) if q.strip() else None

    def narrower(key: str, value: str) -> str:
        from ..query.parse import quote as quoted
        term = {"year": f"when:{value}"}.get(key) or f"{key}:{quoted(value)}"
        rest = f"({within}) {term}" if " or " in within else f"{within} {term}".strip()
        return "/search?" + urlencode({"q": q, "in": rest, "by": by})
    return render_template("search.html", q=q, within=within, by=by, found=found, narrower=narrower)


@bp.get("/ls")
def ls():
    s, q = service(), request.args.get("q", "")
    layout = request.args.get("layout", "list")
    offset = max(0, request.args.get("offset", 0, type=int))
    sort = request.args.get("sort", "date")
    return render_template("ls.html", q=q, layout=layout if layout in LAYOUTS else "list", sort=sort, offset=offset,
                           listing=s.ls(q, sort, PAGE, offset), note=s.coverage(q), page=PAGE)


@bp.get("/r/<path:uri>")
def record(uri: str):
    s = service()
    found = s.show(uri)
    job = None
    if found.record.depth == "list" and not found.record.gone_at:
        # opening one that is only listed fetches it: one request, since the user asked for it (Q5)
        job, _ = s.submit("fetch", found.record.site, selector=found.record.url)
    return render_template("record.html", d=found, r=found.record, job=job, person_records=s.config)


@bp.get("/similar/<path:uri>")
def similar(uri: str):
    s = service()
    return render_template("similar.html", r=s.record(uri), found=s.similar(uri, 20, "all" in request.args))


@bp.get("/site/<name>", defaults={"kind": None, "number": None})
@bp.get("/site/<name>/<kind>/<number>")
def site(name: str, kind: str | None, number: str | None):
    s = service()
    here = s.config.site(name)
    find = request.args.get("find", "").strip()
    path = s.taxon_path(name, kind, number) if kind else []
    if kind and not path:
        abort(404, f"Nothing is known of {kind} {number} here.")
    taxa = s.taxa(name, name=find) if find else s.taxa(name, (kind, number) if kind else None, depth=1 if kind else 2)
    query = f"under:{name}/{kind}/{number}" if kind else f"site:{name}"
    return render_template("site.html", site=here, kind=kind, number=number, path=path, taxa=taxa, find=find,
                           query=query, listing=s.ls(f"{query} kind:event,document", "-date", 30) if kind else None,
                           selector=f"{ {'doctype': 'type'}.get(kind, kind)}:{number}" if kind else None)


@bp.get("/view/<name>")
def view(name: str):
    s = service()
    found = s.open_view(name)
    return render_template("view.html", v=found.view, listing=found.listing, note=found.coverage,
                           refreshing=found.refreshing, feeds={k: s.feed_path(name, k) for k in ("rss", "ics")})


@bp.get("/calendar")
def calendar():
    s, q = service(), request.args.get("q", "").strip()
    today = s.config.today()
    try:
        first = date.fromisoformat(request.args.get("month", f"{today:%Y-%m}") + "-01")
    except ValueError:
        abort(400, "A month is written 2026-12.")
    # whole weeks, so also the days of the months beside it
    start = WEEKDAYS.index(s.config.week_start)
    grid = [w for w in months.Calendar(start).monthdatescalendar(first.year, first.month)]
    query = f"{f'({q}) ' if q else ''}kind:event when:{grid[0][0]}..{grid[-1][-1]}"
    listing = s.ls(query, limit=2000)
    days = {day: [n.item for n in nodes]
            for day, nodes in layouts.agenda(listing.items, (f"{grid[0][0]}", f"{grid[-1][-1]}"))}
    return render_template("calendar.html", q=q, first=first, grid=grid, days=days, today=today, listing=listing,
                           before=f"{first - timedelta(days=1):%Y-%m}", after=f"{add_months(first, 1):%Y-%m}",
                           weekdays=[WEEKDAYS[(start + n) % 7][:3].capitalize() for n in range(7)],
                           note=s.coverage(query), query=query)


@bp.get("/people")
def people():
    name = request.args.get("name", "").strip()
    return render_template("people.html", people=service().people(name, 200), name=name,
                           waiting=service().count_suggestions())


@bp.get("/people/suggestions")
def suggestions():
    return render_template("suggestions.html", cards=service().suggestions(30), undo=request.args.get("undo"))


@bp.get("/people/<person_id>")
def person(person_id: str):
    s = service()
    p = s.person(person_id)
    find = request.args.get("find", "").strip()
    others = [o for o in s.people(find, 20, everyone=True) if o.person_id != p.person_id] if find else []
    return render_template("person.html", p=p, find=find, others=others, undo=request.args.get("undo"),
                           listing=s.ls(f"person:{p.person_id}", "-date", 100))


@bp.get("/jobs")
def jobs():
    found = service().jobs(50)
    return render_template("jobs.html", jobs=found, active=any(j.active for j in found))


@bp.get("/file/<int:file_id>")
def file(file_id: int):
    s = service()
    f, r = s.file(file_id)
    path = s.safe_path(file_id) if f.present else None
    if path is None:
        return render_template("file.html", f=f, r=r), 404 if f.present else 200
    answer = send_file(path, mimetype=f.media_type or "application/octet-stream", download_name=f.name,
                       conditional=True, as_attachment="download" in request.args)
    # whatever a site's file is, it runs nothing, loads nothing from elsewhere, and is not of our origin
    answer.headers["Content-Security-Policy"] = ("sandbox; default-src 'none'; style-src 'unsafe-inline'; "
                                                 "img-src data:; frame-ancestors 'none'")
    return answer


@bp.get("/feed/<name>/<signature>.<any(rss, ics):kind>")
def feed(name: str, signature: str, kind: str):
    s = service()
    try:
        right = s.feed_signature(name)
    except IndiocdbError:
        right = ""
    if not right or not _same(signature, right):
        abort(404, "No such feed.")
    if kind == "rss":
        local = request.host_url if request.args.get("links") == "local" else None
        body, _ = s.feed(name, kind, local=local)
        return Response(body, mimetype="application/rss+xml")
    detail = "contributions" if request.args.get("detail") == "contributions" else "events"
    body, _ = s.feed(name, kind, detail, request.args.get("documents") == "allday")
    return Response(body, mimetype="text/calendar")


# -- doing ------------------------------------------------------------------------------------------


def _back(default: str = "/", **more):
    to = _local(request.form.get("next") or default)
    if more:
        base, _, query = to.partition("?")
        kept = [p for p in query.split("&") if p and p.partition("=")[0] not in more]
        to = base + "?" + "&".join([*kept, urlencode(more)])
    return redirect(to, 303)


def _on(name: str) -> bool:
    return bool(request.form.get(name))


@bp.post("/do/fetch")
def do_fetch():
    """A selector of a site; or what a query needs; or a job that wanted agreement, again."""
    s, form = service(), request.form
    stages = {k: _on(k) for k in ("files", "text", "embed", "summarize", "force")}
    if again := form.get("job", type=int):
        job = s.job(again)
        s.submit(job.kind, job.site, **{**job.args, "yes": True})
    elif "query" in form:
        plan = s.plan(form["query"])
        if not plan.steps:
            raise IndiocdbError("nothing to fetch for this. " + " ".join(plan.notes))
        s.fetch_steps(plan.steps, **stages)
    else:
        name = form["site"]
        selector = s.resolve(name, form.get("selector", "").strip())
        days = s.days(form.get("when") or None, form.get("since") or None, form.get("until") or None)
        from ..service import window
        s.submit("fetch", name, selector=str(selector), depth="list" if form.get("depth") == "list" else None,
                 **window(days), **stages)
    return redirect("/jobs", 303)


@bp.post("/do/taxa")
def do_taxa():
    service().submit("taxa", request.form["site"], category=request.form.get("category", 0, type=int))
    return redirect("/jobs", 303)


@bp.post("/do/get")
def do_get():
    """The files of a record (with those of its parts), of what a query names, or one file."""
    s, form = service(), request.form
    stages = {"text": _on("text"), "embed": _on("embed"), "summarize": _on("summarize")}
    if uri := form.get("uri"):
        s.submit("get", s.record(uri).site, uris=[uri], deep=True, **stages)
    elif file_id := form.get("file", type=int):
        s.submit("get", s.file(file_id)[1].site, file=file_id, **stages)
    else:
        s.submit("get", query=form["query"], **stages)
    return redirect("/jobs", 303)


@bp.post("/do/drop")
def do_drop():
    s = service()
    s.submit("drop", s.record(request.form["uri"]).site, uris=[request.form["uri"]], deep=True)
    return redirect("/jobs", 303)


@bp.post("/do/cancel")
def do_cancel():
    service().cancel(request.form.get("job", 0, type=int))
    return redirect("/jobs", 303)


@bp.post("/do/view")
def do_view():
    form = request.form
    name = form.get("name", "").strip()
    service().save_view(View(name, form.get("title", "").strip() or name, form.get("query", ""),
                             form.get("sort") or "date", form.get("max_rows", 200, type=int),
                             form.get("layout") or "list", parse_age(form.get("max_age", "").strip() or None)))
    return redirect(f"/view/{quote(name)}", 303)


@bp.post("/do/view/refresh")
def do_view_refresh():
    service().refresh_view(request.form["name"], background=True)
    return redirect("/jobs", 303)


@bp.post("/do/view/reset")
def do_view_reset():
    service().reset_feed(request.form["name"])
    return redirect(f"/view/{quote(request.form['name'])}", 303)


@bp.post("/do/view/remove")
def do_view_remove():
    service().remove_view(request.form["name"])
    return redirect("/", 303)


def _undoable() -> str:
    """Keep the decisions as they are now; the key to have them back from the page that follows."""
    kept = current_app.config["UNDO"]
    key = secrets.token_urlsafe(8)
    kept[key] = service().decisions()
    while len(kept) > 50:
        kept.popitem(last=False)
    return key


@bp.post("/do/people")
def do_people():
    s, form = service(), request.form
    what, ids = form.get("what"), list(dict.fromkeys(form.getlist("account", type=int)))
    if what == "undo":
        saved = current_app.config["UNDO"].pop(form.get("undo", ""), None)
        if saved is None:
            raise IndiocdbError("that can no longer be undone")
        s.undo(saved)
        return _back("/people")
    if what == "rename":
        s.rename_person(form["person"], form.get("name", "").strip() or None)
        return _back("/people")
    if what == "me":
        s.set_me(form["person"])
        return _back("/people")
    key = _undoable()
    if what == "separate" and len(ids) == 1:
        s.separate(ids[0])
    elif what == "same" and len(ids) > 1:
        s.join(ids)
    elif what == "different" and len(ids) > 1:
        s.differ(ids)
    else:
        raise IndiocdbError("choose two or more accounts")
    return _back("/people", undo=key)
