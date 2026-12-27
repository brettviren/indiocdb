# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The command line and the worker (sections 10.1 and 10.4)."""

import json
import os
import subprocess
import sys
import time

import fakes
import pytest

from indiocdb import Cancelled, db, jobs
from indiocdb.service import Service


@pytest.fixture
def run(cfg):
    def run(*args, status=0, **options):
        p = subprocess.run([sys.executable, "-m", "indiocdb", *args], capture_output=True, text=True, cwd="/",
                           stdin=subprocess.DEVNULL, timeout=50, **options)
        assert p.returncode == status, p.stderr
        assert "Traceback" not in p.stderr
        return p.stdout, p.stderr
    return run


def test_a_session(run, tmp_path):
    out, err = run("fetch", "dune", 'topic:1', "--text")
    assert out == "" and "2 found" in err and "read" in err
    run("fetch", "bnl", "category:7", "--when", "2026-12")
    out, err = run("ls", "kind:document", "under:dune/topic/1")
    assert "TPC noise, revised" in out and "2 records" in err and "asked" in err
    data = json.loads(run("ls", "kind:document", "--json")[0])
    assert data["total"] == 2 and data["records"][0]["uri"].startswith("docdb:")
    uri = data["records"][1]["uri"]
    out, _ = run("show", uri, "--text")
    assert "coherent saturation" in out and "Jane Doe" in out
    assert json.loads(run("show", uri, "--json")[0])["versions"]
    out, _ = run("search", "saturation")
    assert "[saturation]" in out and "noise.txt" in out
    assert json.loads(run("search", "saturation", "--json")[0])["hits"][0]["passages"]
    run("view", "save", "dec", "when:2026-12 kind:event", "--layout", "agenda", "--title", "December")
    assert "Fri" not in run("view", "show", "dec")[1]
    assert "Weekly meeting" in run("view", "show", "dec")[0]
    assert run("view", "feed", "dec")[0].count("/feed/dec/") == 2
    target = tmp_path / "dec.html"
    _, err = run("view", "export", "dec", "-o", str(target), "--include-protected")
    assert "Weekly meeting" in target.read_text()
    assert "bnl" in run("people", "show", "Jane Doe")[0]
    assert "Far Detector" in run("taxa", "dune")[0]
    assert "TPC" in run("taxa", "dune", "tpc")[0]
    assert json.loads(run("status", "--json")[0])["files_read"] >= 2
    assert "topic:1" in run("coverage", "dune")[0]
    assert "done" in run("jobs")[0]
    assert "git-annex" in run("doctor")[0]


def test_mistakes(run):
    assert run("ls", "persn:x", status=2)[1].startswith("indiocdb: ")
    run("fetch", "nowhere", "topic:1", status=2)
    run("fetch", "dune", status=2)
    run("show", "docdb:nothing/doc/1", status=2)
    assert "no such event" in run("fetch", "bnl", "event:999", status=1)[1]
    assert run("ls", "--nonsense", status=2)[1]


def test_sites(run, docdb, cfg):
    run("site", "add", "sso", docdb.url("sso"), "--backend", "docdb", "--canonical", "another", status=0)
    assert "[site.sso]" in cfg.path.read_text()
    assert "sso" in run("site", "list")[0]
    _, err = run("site", "check", "dune", "bnl")
    assert fakes.TOKEN not in err
    run("site", "add", "sso", "https://example.org/x", "--backend", "docdb", status=2)
    run("site", "remove", "sso", "--yes")
    assert "sso" not in cfg.path.read_text() and "timezone" in cfg.path.read_text()


def test_a_dry_run_and_a_query(run):
    out, _ = run("fetch", "dune", "topic:1", "--dry-run")
    assert "2 to fetch" in out
    out, _ = run("fetch", "--query", "under:bnl/category/7 when:2026-12", "--dry-run")
    assert "category:7" in out
    run("fetch", "--query", "under:bnl/category/7 when:2026-12")
    assert "nothing to fetch" in run("fetch", "--query", "under:bnl/category/7 when:2026-12")[1]


def test_refresh_what_is_tracked(run, cfg):
    text = cfg.path.read_text().replace("[scopes]", '[[site.dune.track]]\nselector = "changed"\nwindow = "-3650d.."\n\n'
                                                    '[scopes]')
    cfg.path.write_text(text)
    assert "3 found" in run("refresh")[1]


# -- the worker --------------------------------------------------------------------------------


def wait(service, *ids, seconds=40):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = [service.job(i) for i in ids]
        if not any(j.active for j in found):
            return found
        time.sleep(0.2)
    raise AssertionError([service.job(i) for i in ids])


def test_the_worker_does_what_is_queued(cfg):
    with Service(cfg) as s:
        a, _ = s.submit("fetch", "dune", selector="topic:1")
        b, _ = s.submit("fetch", "bnl", selector="category:7", since="2026-12-01", until="2026-12-31", text=True)
        c, _ = s.submit("fetch", "dune", selector="topic:999")
        done = wait(s, a, b, c)
        assert [j.state for j in done][:2] == ["done", "done"], done
        assert "2 found" in done[0].result
        assert s.ls("has:text").total == 2
        assert s.jobs(active=True) == []


def test_a_job_whose_process_is_gone_has_failed(cfg):
    with Service(cfg) as s:
        job = jobs.add(s.conn, "index", None, {}, state="running")
        gone = subprocess.Popen(["true"])
        gone.wait()
        s.conn.execute("UPDATE job SET pid = ? WHERE job_id = ?", (gone.pid, job))
        assert s.jobs()[0].state == "failed"


def test_cancelling(cfg, monkeypatch):
    monkeypatch.setattr(jobs, "start_worker", lambda config: None)
    with Service(cfg) as s:
        job, _ = s.submit("fetch", "dune", selector="topic:1")
        assert s.submit("fetch", "dune", selector="topic:1")[0] == job  # queued already
        s.cancel(job)
        assert s.job(job).state == "cancelled" and jobs.claim(s.conn) is None
        running = jobs.add(s.conn, "index", None, {}, state="running")

        def perform(work, kind, args):
            s.cancel(running)
            work.check()
        with pytest.raises(Cancelled):
            jobs.run(s.conn, cfg, running, perform)
        assert s.job(running).state == "cancelled"


def test_one_job_a_site_at_a_time(cfg):
    conn = db.connect(cfg.database)
    from indiocdb.indexer.core import ensure_site
    dune, bnl = (ensure_site(conn, cfg.site(n)) for n in ("dune", "bnl"))
    first = jobs.add(conn, "fetch", dune, {"selector": "topic:1"})
    second = jobs.add(conn, "fetch", dune, {"selector": "topic:2"})
    third = jobs.add(conn, "fetch", bnl, {"selector": "event:10"})
    models = [jobs.add(conn, k, None, {}) for k in ("embed", "summarize")]
    assert [jobs.claim(conn) for _ in range(4)] == [first, third, models[0], None]
    assert second


def test_a_large_job_waits_for_agreement(cfg):
    cfg.path.write_text(cfg.path.read_text() + "\n[limits]\nconfirm_requests = 1\n")
    with Service() as s:
        job, _ = s.submit("fetch", "dune", selector="topic:1")
        failed, = wait(s, job)
        assert failed.state == "failed" and "confirm" in failed.error
        again, _ = s.submit("fetch", "dune", selector="topic:1", yes=True)
        assert wait(s, again)[0].state == "done"


def test_files_are_the_users_alone(run, cfg):
    run("fetch", "dune", "doc:100")
    assert os.stat(cfg.database).st_mode & 0o077 == 0
    assert os.stat(cfg.data).st_mode & 0o077 == 0
    assert os.stat(cfg.site("dune").dataset).st_mode & 0o077 == 0
