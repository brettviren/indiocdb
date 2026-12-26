# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The web UI (milestone M6): its pages, and what keeps others out."""

import os
import re
import time

import pytest
from helpers import DECEMBER, fill, pdf

from indiocdb import files, jobs
from indiocdb.fetch import fetch
from indiocdb.records import select
from indiocdb.selector import Selector
from indiocdb.service import Service
from indiocdb.views import View
from indiocdb.web import create_app

BASE = "http://127.0.0.1:8765"


@pytest.fixture
def app(work, indico):
    indico.events[10]["contributions"].append(indico.talk(
        504, "Crates", [("Doe, Jane", "a" * 32, "BNL")], "2026-12-10", "16:00:00",
        [indico.attachment(10, 2, 102, "crates.pdf", pdf(["One", "Two\ngrounding fault"]), "contributions/504/")]))
    fill(work)
    ids = files.of_records(work.conn, select(work.conn, work.config, "title:crates")[0])
    files.get(work, ids)
    files.read(work, ids)
    with Service(work.config) as s:
        s.save_view(View("dec", "December", "kind:event when:2026-12", layout="agenda"))
    app = create_app(work.config, "right-token")
    app.testing = True
    return app


@pytest.fixture
def web(app):
    client = app.test_client()
    assert client.get("/?token=right-token", base_url=BASE).status_code == 302
    return client


@pytest.fixture
def queued(monkeypatch):
    """Jobs are queued and nobody does them."""
    monkeypatch.setattr(jobs, "start_worker", lambda config: None)


def get(client, url, status=200):
    answer = client.get(url, base_url=BASE)
    assert answer.status_code == status, answer.text
    return answer.text


def post(client, app, url, status=303, **form):
    answer = client.post(url, data={"csrf": app.config["CSRF"], **form}, base_url=BASE)
    assert answer.status_code == status, answer.text
    return answer


def uri(work, native):
    return work.conn.execute("SELECT uri FROM record WHERE native_id = ?", (native,)).fetchone()[0]


# -- who may come in ----------------------------------------------------------------------


def test_the_token(app):
    client = app.test_client()
    assert client.get("/", base_url=BASE).status_code == 403
    assert client.get("/?token=wrong", base_url=BASE).status_code == 403
    answer = client.get("/ls?q=noise&token=right-token", base_url=BASE)
    assert answer.location == "/ls?q=noise"  # it doesn't stay in the address
    cookie = answer.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite" in cookie
    assert client.get("/", base_url=BASE).status_code == 200
    assert "Weekly" not in app.test_client().get("/ls?q=kind:event", base_url=BASE).text


def test_the_host_header(web):
    for host in ("evil.example", "127.0.0.1.evil.example", "localhost.evil.example:8765", "[::1].evil"):
        assert web.get("/?token=right-token", base_url=BASE, headers={"Host": host}).status_code == 400


def test_forms_want_the_csrf_field(web, app, queued):
    form = {"site": "dune", "selector": "topic:1"}
    assert web.post("/do/fetch", data=form, base_url=BASE).status_code == 400
    assert web.post("/do/fetch", data={**form, "csrf": "x"}, base_url=BASE).status_code == 400
    post(web, app, "/do/fetch", **form)
    assert web.get("/do/fetch", base_url=BASE).status_code == 405


def test_no_redirect_elsewhere(web, app):
    person = re.search(r"/people/([0-9a-f-]{36})", get(web, "/people"))[1]
    for to in ("//evil.example", "https://evil.example", "/\\evil.example", "\\\\evil", "/a\r\nX: y"):
        answer = post(web, app, "/do/people", what="rename", person=person, name="X", next=to)
        assert "evil" not in answer.location and answer.location.startswith("/"), to
        there = web.get(f"/{to}?token=right-token", base_url=BASE).headers.get("Location", "/")
        assert there[:2] not in ("//", "/\\"), to


def test_headers(web):
    h = web.get("/", base_url=BASE).headers
    assert "default-src 'none'" in h["Content-Security-Policy"] and h["Referrer-Policy"] == "no-referrer"
    assert h["Cache-Control"] == "no-store"


# -- files -------------------------------------------------------------------------------------


def test_a_file_is_served_in_a_sandbox(web, work):
    n, name = work.conn.execute("SELECT file_id, name FROM file WHERE present = 1").fetchone()
    answer = web.get(f"/file/{n}", base_url=BASE)
    assert answer.data.startswith(b"%PDF") and answer.mimetype == "application/pdf"
    assert answer.headers["Content-Security-Policy"].startswith("sandbox;")
    assert answer.headers["X-Content-Type-Options"] == "nosniff"
    assert name in web.get(f"/file/{n}?download", base_url=BASE).headers["Content-Disposition"]


def test_a_file_that_is_not_here_is_offered(web, app, work, queued):
    n = work.conn.execute("SELECT file_id FROM file WHERE present = 0 AND path IS NOT NULL").fetchone()[0]
    assert "not on this computer" in get(web, f"/file/{n}")
    post(web, app, "/do/get", file=n)
    assert "get" in get(web, "/jobs")


def test_nothing_outside_a_dataset_is_served(web, work, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("do not serve")
    n, path = work.conn.execute("SELECT file_id, path FROM file WHERE present = 1").fetchone()
    top = work.config.site("bnl").dataset
    link = top / path
    os.unlink(link)
    link.symlink_to(secret)
    assert "do not serve" not in web.get(f"/file/{n}", base_url=BASE).text
    for bad in ("../../../../../../etc/passwd", ".git/config", str(secret)):
        work.conn.execute("UPDATE file SET path = ?, present = 1 WHERE file_id = ?", (bad, n))
        answer = web.get(f"/file/{n}", base_url=BASE)
        assert "root:" not in answer.text and "[core]" not in answer.text and "do not serve" not in answer.text
    assert web.get("/static/../../config.py", base_url=BASE).status_code == 404


# -- pages -----------------------------------------------------------------------------------------


def test_every_page(web, work):
    person = re.search(r"/people/([0-9a-f-]{36})", get(web, "/people"))[1]
    for url, words in {
        "/": "December", "/search": "Among", "/search?q=grounding": "<mark>grounding</mark>",
        "/ls?q=kind:event": "Workshop", "/ls?q=kind:event&layout=agenda": "Workshop",
        "/ls?q=when:2026-12&layout=people": "Jane Doe", "/view/dec": "/feed/dec/",
        "/calendar?month=2026-12": "Workshop", "/calendar?month=2026-12&q=site:dune": "Weekly call",
        "/people?name=doe": "Jane Doe", "/people/suggestions": "decide", f"/people/{person}": "Joined because",
        "/jobs": "Jobs", "/site/dune": "Far Detector", "/site/dune/topic/1": "TPC noise",
        "/site/bnl/category/70": "Detector meetings", "/site/bnl?find=physics": "Physics",
        "/r/" + uri(work, "10"): "Decided to upgrade the pumps", "/r/" + uri(work, "100"): "Noise in the TPC",
        "/r/" + uri(work, "504"): "grounding fault", "/r/" + uri(work, "session 55"): "Weekly call",
    }.items():
        text = get(web, url)
        assert words in text, url
        assert "<script" not in text
    assert "crates.pdf, slide 2" in get(web, "/search?q=grounding")
    assert "#page=2" in get(web, "/search?q=grounding")


MISTAKES = [("/ls?q=persn:x", 400), ("/r/docdb:x/doc/1", 400), ("/view/none", 400),
            ("/site/none", 400), ("/site/dune/topic/99", 404), ("/file/999", 400),
            ("/calendar?month=x", 400), ("/nothing", 404), ("/similar/x", 400)]


def test_mistakes(web):
    for url, status in MISTAKES:
        assert "Traceback" not in get(web, url, status)


def test_hostile_text_is_escaped(web, work, docdb, indico):
    bad = '"><script>alert(1)</script><img src=x onerror=alert(1)>'
    docdb.add(600, 1, f"a &lt;script&gt;alert(1)&lt;/script&gt; {bad}", "2026-12-20", authors=["<b>Eve</b> Bad"],
              topics=[3], abstract=bad, keywords=["<i>k</i>"], files={"<img src=x>.txt": b"<script>alert(1)</script>"})
    indico.event(14, bad, "2026-12-21", 7, location="<script>x</script>", note={"html": bad},
                 contributions=[indico.talk(590, bad, [("<script>, Eve", None, "<b>")])])
    fetch(work, work.config.site("dune"), Selector("doc", 600))
    fetch(work, work.config.site("bnl"), Selector("category", 7), DECEMBER)
    ids = files.of_records(work.conn, select(work.conn, work.config, "site:dune modified:2026-12-20")[0])
    files.get(work, ids)
    files.read(work, ids)
    for url in ("/ls?q=when:2026-12", "/ls?q=when:2026-12&layout=people", "/calendar?month=2026-12",
                "/r/" + uri(work, "600"), "/r/" + uri(work, "14"), "/search?q=alert", "/people",
                "/people?name=<script>", "/search?q=<script>alert(1)</script>&in=<b>", "/ls?q=\"<script>\""):
        text = web.get(url, base_url=BASE).text
        assert "<script" not in text and "<img" not in text and "<b>" not in text, url


def test_fetching_and_views(web, app, work, queued):
    post(web, app, "/do/fetch", site="bnl", selector="category:7", when="2027-01")
    post(web, app, "/do/fetch", query="under:bnl/category/7 when:2027-02")
    text = get(web, "/jobs")
    assert "2027-01-01..2027-01-31" in text and "2027-02-01..2027-02-28" in text
    job = re.search(r'name="job" value="(\d+)"', text)[1]
    post(web, app, "/do/cancel", job=job)
    assert "cancelled" in get(web, "/jobs")
    assert post(web, app, "/do/view", name="new", query="kind:document", layout="list").location == "/view/new"
    assert "3 records" in get(web, "/view/new")
    post(web, app, "/do/view/remove", name="new")
    get(web, "/view/new", 400)
    post(web, app, "/do/view", name="bad/name", query="", status=400)


def test_a_listed_event_is_fetched_when_opened(web, work, indico, queued):
    indico.event(15, "Only listed", "2027-05-05", 7)
    from datetime import date
    fetch(work, work.config.site("bnl"), Selector("category", 7), (date(2027, 5, 1), date(2027, 5, 31)), depth="list")
    assert "is being fetched" in get(web, "/r/" + uri(work, "15"))
    assert "fetch bnl" in get(web, "/jobs")


def test_people_can_be_separated_and_that_undone(web, app, work):
    person = re.search(r'/people/([0-9a-f-]{36})">Jane Doe', get(web, "/people"))[1]
    text = get(web, f"/people/{person}")
    assert "same name" in text
    account = re.findall(r'name="account" value="(\d+)"', text)[1]
    answer = post(web, app, "/do/people", what="separate", account=account, next=f"/people/{person}")
    text = get(web, answer.location)
    assert "Undo" in text and "same name" not in text
    undo = re.search(r'name="undo" value="([^"]+)"', text)[1]
    post(web, app, "/do/people", what="undo", undo=undo, next="/people")
    assert "same name" in get(web, f"/people/{person}")
    post(web, app, "/do/people", what="undo", undo=undo, status=500)


# -- feeds ---------------------------------------------------------------------------------------------


def test_a_feed_needs_only_its_address(app, web):
    paths = re.findall(r'href="(/feed/[^"]+)"', get(web, "/view/dec"))
    stranger = app.test_client()
    for path in set(paths):
        answer = stranger.get(path, base_url=BASE)
        assert answer.status_code == 200 and "Workshop" in answer.text
        assert stranger.get(path.replace("/dec/", "/none/"), base_url=BASE).status_code == 404
        wrong = re.sub(r"/[0-9a-f]{40}\.", "/" + "0" * 40 + ".", path)
        assert stranger.get(wrong, base_url=BASE).status_code == 404
        assert stranger.get(path, base_url="http://evil.example").status_code == 400
    rss = next(p for p in paths if p.endswith("rss"))
    assert f"{BASE}/r/" in stranger.get(rss + "?links=local", base_url=BASE).text
    post(web, app, "/do/view/reset", name="dec")
    assert stranger.get(rss, base_url=BASE).status_code == 404


def test_a_job_from_a_page_runs(web, app, work, docdb):
    docdb.add(800, 1, "Late addition", "2026-12-24", topics=[1])
    post(web, app, "/do/fetch", site="dune", selector="topic:1", text="1")
    end = time.monotonic() + 40
    while time.monotonic() < end and 'http-equiv="refresh"' in get(web, "/jobs"):
        time.sleep(0.3)
    assert "Late addition" in get(web, "/ls?q=kind:document"), get(web, "/jobs")
