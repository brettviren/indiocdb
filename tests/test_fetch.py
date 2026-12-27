# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fetching and indexing from the fake sites (milestone M1)."""

import json
from datetime import date

import pytest

from indiocdb import IndiocdbError, UsageError, db, people
from indiocdb.backends import annex
from indiocdb.backends.base import make
from indiocdb.fetch import estimate, fetch, resolve
from indiocdb.indexer import core
from indiocdb.selector import Selector
from indiocdb.service import Service
from indiocdb.work import NeedsConfirmation, Work

DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))


def one(work, sql, *params):
    row = work.conn.execute(sql, params).fetchone()
    return tuple(row) if row else None


def dump(conn):
    """The derived tables, by names rather than numbers and without times of indexing."""
    out = {}
    for name, sql in {
        "record": "SELECT r.uri, r.kind, p.uri, r.depth, r.title, r.url, r.version, r.doctype, r.location, r.start_at, "
                  "r.end_at, r.first_day, r.last_day, r.all_day, r.created_at, r.modified_at, r.protected, "
                  "r.source_path FROM record r LEFT JOIN record p ON p.record_id = r.parent_id",
        "taxon": "SELECT s.name, t.kind, t.native_id, t.name, p.native_id FROM taxon t JOIN site s USING (site_id) "
                 "LEFT JOIN taxon p ON p.taxon_id = t.parent_id",
        "taxa": "SELECT r.uri, t.kind, t.native_id FROM record_taxon JOIN record r USING (record_id) JOIN taxon t "
                "USING (taxon_id)",
        "people": "SELECT r.uri, a.key, a.display_name, a.affiliation, ra.role, ra.position FROM record_account ra "
                  "JOIN record r USING (record_id) JOIN account a USING (account_id)",
        "file": "SELECT r.uri, f.name, f.version, f.path, f.url, f.media_type, f.size, f.md5, f.annex_key, f.present, "
                "f.current FROM file f JOIN record r USING (record_id)",
        "relation": "SELECT a.uri, rel, b.uri FROM relation JOIN record a ON a.record_id = src "
                    "JOIN record b ON b.record_id = dst",
        "chunk": "SELECT r.uri, t.source, u.label, c.title, c.people, c.heading, c.body FROM chunk c JOIN unit u "
                 "USING (unit_id) JOIN text t USING (text_id) JOIN record r USING (record_id)",
    }.items():
        out[name] = sorted(map(repr, (tuple(r) for r in conn.execute(sql))))
    return out


def test_docdb_topic(work, docdb):
    site = work.config.site("dune")
    got = fetch(work, site, Selector("topic", 1))
    assert (got.found, got.fetched, got.refused) == (2, 2 + 1, 0)  # two documents, and the event one names
    host = site.canonical
    assert got.uris == [f"docdb:{host}/doc/100", f"docdb:{host}/doc/200"]
    title, version, modified, day, protected, created = one(
        work, "SELECT title, version, modified_at, first_day, protected, created_at FROM record WHERE uri = ?",
        got.uris[0])
    assert (title, version) == ("TPC noise, revised", 2)
    assert modified == "2026-10-01T15:00:00Z" and day == "2026-10-01"  # 10:00 in Chicago
    assert created == "2026-09-01T15:00:00Z"
    assert protected == 1
    assert one(work, "SELECT protected FROM record WHERE uri = ?", got.uris[1]) == (0,)
    assert one(work, "SELECT count(*) FROM relation WHERE rel = 'cites'") == (1,)
    assert one(work, "SELECT count(*) FROM relation WHERE rel = 'for_event'") == (1,)
    # the topic's ancestors are above the document
    assert one(work, "SELECT count(*) FROM record_taxon rt JOIN taxon_closure c ON c.descendant = rt.taxon_id "
                     "JOIN taxon t ON t.taxon_id = c.ancestor JOIN record r USING (record_id) "
                     "WHERE r.uri = ? AND t.name = 'Far Detector'", got.uris[0]) == (1,)
    assert one(work, "SELECT state, found FROM coverage WHERE selector = 'topic:1'") == ("ok", 2)


def test_asking_again_changes_nothing(work, docdb, indico):
    dune, bnl = work.config.site("dune"), work.config.site("bnl")
    fetch(work, dune, Selector("topic", 1))
    fetch(work, bnl, Selector("category", 7), DECEMBER)
    before, heads = dump(work.conn), [annex.head(s.dataset) for s in (dune, bnl)]
    docdb.log.clear()
    assert fetch(work, dune, Selector("topic", 1)).fetched == 0
    assert docdb.count("ShowDocument") == 0
    fetch(work, bnl, Selector("category", 7), DECEMBER, force=True)
    assert dump(work.conn) == before
    assert [annex.head(s.dataset) for s in (dune, bnl)] == heads


def test_reindexing_gives_the_same(work, cfg, tmp_path):
    dune, bnl = cfg.site("dune"), cfg.site("bnl")
    fetch(work, dune, Selector("topic", 1))
    fetch(work, dune, Selector("calendar"))
    fetch(work, dune, Selector("topic", 3))
    fetch(work, dune, Selector("authors"))
    fetch(work, bnl, Selector("category", 70), DECEMBER)
    fetch(work, bnl, Selector("category", 0), DECEMBER)
    before = dump(work.conn)
    core.index(work.conn, dune, cfg, full=True)
    core.index(work.conn, bnl, cfg, full=True)
    assert dump(work.conn) == before
    fresh = db.connect(tmp_path / "fresh.sqlite")
    core.index(fresh, dune, cfg)
    core.index(fresh, bnl, cfg)
    assert dump(fresh) == before


def test_indico_category(work, indico):
    site = work.config.site("bnl")
    got = fetch(work, site, Selector("category", 7), DECEMBER)
    assert got.found == 2 and got.fetched == 2
    base = f"indico:{site.canonical}/event"
    kinds = dict(work.conn.execute("SELECT uri, kind FROM record").fetchall())
    assert kinds == {f"{base}/10": "event", f"{base}/10/contribution/501": "contribution",
                     f"{base}/10/contribution/502": "contribution", f"{base}/11": "event",
                     f"{base}/11/session/30/31": "session", f"{base}/11/contribution/503": "contribution",
                     f"{base}/11/contribution/503/sub/900": "contribution"}
    assert one(work, "SELECT p.uri FROM record r JOIN record p ON p.record_id = r.parent_id WHERE r.uri = ?",
               f"{base}/11/contribution/503") == (f"{base}/11/session/30/31",)
    # one without a time of its own has the days of what it is in
    assert one(work, "SELECT first_day, start_at FROM record WHERE uri = ?",
               f"{base}/10/contribution/502") == ("2026-12-10", None)
    assert one(work, "SELECT first_day, last_day FROM record WHERE uri = ?", f"{base}/11") == (
        "2026-12-20", "2026-12-22")
    assert one(work, "SELECT group_concat(name, '/') FROM (SELECT t.name FROM taxon t JOIN taxon_closure c "
                     "ON c.ancestor = t.taxon_id JOIN taxon d ON d.taxon_id = c.descendant "
                     "WHERE d.native_id = '70' ORDER BY hops DESC)") == ("Home/Physics/Detector meetings",)
    text = one(work, "SELECT u.body FROM unit u JOIN text t USING (text_id) JOIN record r USING (record_id) "
                     "WHERE r.uri = ? AND t.source = 'minutes'", f"{base}/10")
    assert text == ("Decided to upgrade the pumps.",)
    path = one(work, "SELECT path FROM file WHERE name = 'noise.txt'")[0]
    assert (site.dataset / path).is_symlink()


def test_listing_then_full(work, indico):
    site = work.config.site("bnl")
    got = fetch(work, site, Selector("category", 7), DECEMBER, depth="list")
    assert got.fetched == 0
    assert dict(work.conn.execute("SELECT native_id, depth FROM record").fetchall()) == {"10": "list", "11": "list"}
    fetch(work, site, Selector("event", 10))
    fetch(work, site, Selector("category", 7), DECEMBER, depth="list")
    assert one(work, "SELECT depth FROM record WHERE native_id = '10'") == ("full",)


def test_a_vanished_event_is_gone_and_can_come_back(work, indico):
    site = work.config.site("bnl")
    fetch(work, site, Selector("category", 7), DECEMBER)
    event = indico.events.pop(10)
    fetch(work, site, Selector("category", 7), DECEMBER)
    gone = {r[0] for r in work.conn.execute("SELECT native_id FROM record WHERE gone_at IS NOT NULL")}
    assert gone == {"10", "501", "502"}
    indico.events[10] = event
    fetch(work, site, Selector("category", 7), DECEMBER)
    assert one(work, "SELECT count(*) FROM record WHERE gone_at IS NOT NULL") == (0,)


def test_a_vanished_contribution_is_gone(work, indico):
    site = work.config.site("bnl")
    fetch(work, site, Selector("event", 10))
    talk = indico.events[10]["contributions"].pop()
    fetch(work, site, Selector("event", 10))
    assert one(work, "SELECT count(*) FROM record WHERE gone_at IS NOT NULL AND native_id = '502'") == (1,)
    indico.events[10]["contributions"].append(talk)
    fetch(work, site, Selector("event", 10))
    assert one(work, "SELECT count(*) FROM record WHERE gone_at IS NOT NULL") == (0,)


def test_an_event_the_site_says_nothing_of_is_not_fetched(work, indico):
    """Indico answers with no results, not a refusal, for one that is not there or that you may not see."""
    site = work.config.site("bnl")
    with pytest.raises(IndiocdbError, match="no such event"):
        fetch(work, site, Selector("event", 999))
    assert one(work, "SELECT state FROM coverage WHERE selector = 'event:999'") == ("failed",)
    fetch(work, site, Selector("event", 10))
    indico.events.pop(10)  # it has a file here from before
    with pytest.raises(IndiocdbError, match="no such event"):
        fetch(work, site, Selector("event", 10))
    assert one(work, "SELECT gone_at IS NOT NULL FROM record WHERE native_id = '10'") == (1,)


def test_one_event_of_several_that_is_not_shown(work, indico):
    backend = make(work.config.site("bnl"))
    fetch(work, work.config.site("bnl"), Selector("event", 10))
    kept = indico.events.pop(10)
    asked = backend.fetch([10, 11, 999])
    assert asked.gone == [10, 999] and set(asked.denied) == {10, 999}
    indico.events[10] = kept
    assert backend.fetch([10, 11]).denied == {}


def test_names_of_event_groups(work, docdb):
    site = work.config.site("dune")
    name = "SELECT name FROM taxon WHERE kind = 'eventgroup' AND native_id = ?"
    fetch(work, site, Selector("topic", 1))
    assert one(work, name, "3") == ("Collaboration meeting",)  # guessed from its events
    service = Service(work.config)
    assert service.fetch_taxa_told("dune")[1] == []
    assert one(work, name, "3") == ("Collaboration & board",) and one(work, name, "4") == ("Reviews",)
    assert str(resolve(work.conn, site, "eventgroup:reviews")) == "eventgroup:4"
    kept = json.loads((site.dataset / site.prefix / "groups.json").read_text())
    assert kept["groups"] == {"1": {"id": 1, "name": "dune", "description": "dune group"},
                              "2": {"id": 2, "name": "Public", "description": "Public group"}}
    # a page that cannot be read is told, and takes nothing away; neither does another fetch
    docdb.event_groups.clear()
    assert any("ListAllMeetings" in w for w in service.fetch_taxa_told("dune")[1])
    fetch(work, site, Selector("topic", 3))
    assert one(work, name, "4") == ("Reviews",) and one(work, name, "3") == ("Collaboration & board",)


def test_protection(work, indico):
    site = work.config.site("bnl")
    fetch(work, site, Selector("category", 7), DECEMBER)
    fetch(work, site, Selector("event", 12))
    known = dict(work.conn.execute("SELECT native_id, protected FROM record WHERE kind = 'event'").fetchall())
    assert known == {"10": 0, "11": 0, "12": 1}


def test_an_expired_token_says_nothing_of_the_records(work, indico):
    site = work.config.site("bnl")
    fetch(work, site, Selector("category", 7), DECEMBER)
    count = "SELECT count(*) FROM coverage WHERE state = ? AND selector = 'category:7'"
    ok = one(work, count, "ok")
    indico.revoked = True
    with pytest.raises(IndiocdbError):
        fetch(work, site, Selector("category", 7), DECEMBER)
    with pytest.raises(IndiocdbError, match="401"):
        fetch(work, site, Selector("event", 10))
    assert one(work, "SELECT count(*) FROM record WHERE gone_at IS NOT NULL") == (0,)
    assert one(work, count, "ok") == ok and one(work, count, "failed") == (1,)


def test_new_version(work, docdb):
    site = work.config.site("dune")
    fetch(work, site, Selector("doc", 200))
    docdb.add(200, 2, "Far detector overview", "2026-12-24", topics=[1], files={"overview.md": b"# New\n"})
    fetch(work, site, Selector("changed"), (date(2026, 12, 1), None))
    assert one(work, "SELECT version FROM record WHERE native_id = '200'") == (2,)
    assert sorted(tuple(r) for r in work.conn.execute("SELECT version, current FROM file")) == [(1, 0), (2, 1)]


def test_a_refused_document(work, docdb):
    site = work.config.site("dune")
    fetch(work, site, Selector("doc", 300))
    del docdb.docs[300]
    got = fetch(work, site, Selector("doc", 300))
    assert got.refused == 1
    assert one(work, "SELECT gone_at IS NOT NULL FROM record WHERE native_id = '300'") == (1,)


def test_calendar_and_authors(work, docdb):
    site = work.config.site("dune")
    fetch(work, site, Selector("doc", 100))
    # what the document says of the event: days only
    assert one(work, "SELECT all_day, first_day, last_day FROM record WHERE native_id = '7'") == (
        1, "2026-10-01", "2026-10-03")
    fetch(work, site, Selector("calendar"))
    # the calendar has days for events too, and only sessions have times, which are Chicago's
    assert one(work, "SELECT all_day, first_day, last_day, title, location FROM record WHERE native_id = '7'") == (
        1, "2026-10-01", "2026-10-03", "DUNE collaboration meeting", "FNAL")
    assert one(work, "SELECT all_day, first_day, last_day FROM record WHERE native_id = '8'") == (
        1, "2026-11-10", "2026-11-11")
    assert one(work, "SELECT uri, start_at FROM record WHERE native_id = 'session 55'") == (
        f"docdb:{site.canonical}/session/55", "2026-12-25T16:00:00Z")
    assert one(work, "SELECT count(*) FROM record_taxon JOIN record USING (record_id) WHERE native_id = '7'") == (1,)
    docdb.institutions["Wei Wang"] = "BNL"
    docdb.number("Wei Wang")
    fetch(work, site, Selector("authors"))
    assert one(work, "SELECT affiliation FROM account WHERE display_name = 'Wei Wang'") == ("BNL",)
    assert resolve(work.conn, site, 'author:"wei wang"') == Selector("author", docdb.number("Wei Wang"))
    docdb.calendar.pop(1)
    fetch(work, site, Selector("calendar"))
    assert one(work, "SELECT gone_at IS NOT NULL FROM record WHERE native_id = '8'") == (1,)


def test_names_and_urls_resolve(work, docdb, indico):
    dune, bnl = work.config.site("dune"), work.config.site("bnl")
    with pytest.raises(UsageError, match="no topic named"):
        resolve(work.conn, dune, 'topic:"TPC"')
    fetch(work, dune, Selector("topic", 1))
    assert resolve(work.conn, dune, 'topic:"tpc"') == Selector("topic", 2)
    assert resolve(work.conn, dune, f"{dune.url}/ShowDocument?docid=100&version=2") == Selector("doc", 100)
    assert resolve(work.conn, bnl, f"{bnl.url}/event/10/contributions/501/") == Selector("event", 10)
    with pytest.raises(IndiocdbError):
        resolve(work.conn, bnl, "https://example.org/event/10/")


def test_a_large_fetch_wants_agreement(work, cfg):
    from dataclasses import replace

    from indiocdb.config import Limits
    small = replace(cfg, limits=Limits(confirm_requests=1))
    asked = []
    with pytest.raises(NeedsConfirmation):
        fetch(Work(work.conn, small), cfg.site("dune"), Selector("topic", 1))
    fetch(Work(work.conn, small, agree=lambda n, what: asked.append(n) or True), cfg.site("dune"), Selector("topic", 1))
    assert asked == [4]


def test_estimate_changes_nothing(work, docdb, indico):
    dune, bnl = work.config.site("dune"), work.config.site("bnl")
    e = estimate(work, dune, Selector("topic", 1))
    assert (e.found, e.todo) == (2, 2)
    fetch(work, dune, Selector("topic", 1))
    assert estimate(work, dune, Selector("topic", 1)).todo == 0
    assert estimate(work, bnl, Selector("category", 7), DECEMBER).todo == 2
    assert not bnl.dataset.exists()


def test_behind_single_sign_on(work, docdb, cfg, tmp_path, monkeypatch):
    import subprocess
    from dataclasses import replace

    import fakes
    monkeypatch.setenv("DOCDB_PASSWORD_127_0_0_1", fakes.PASSWORD)
    subprocess.run(["git", "config", "--global", f"docdb.http://127.0.0.1:{docdb.port}.username", fakes.USER],
                   check=True)
    from indiocdb.backends.base import make
    site = replace(cfg.site("dune"), url=docdb.url("sso"), dataset=tmp_path / "sso")
    assert "fnal-services" in make(site).check()[0]
    fetch(work, site, Selector("calendar"))
    assert one(work, "SELECT count(*) FROM record") == (3,)


def test_persons_across_sites(work):
    fetch(work, work.config.site("dune"), Selector("topic", 1))
    fetch(work, work.config.site("bnl"), Selector("category", 7), DECEMBER)
    rows = work.conn.execute("SELECT p.display_name, count(*) FROM person p JOIN person_account USING (person_id) "
                             "GROUP BY person_id ORDER BY 1").fetchall()
    assert [tuple(r) for r in rows] == [("Carol Chair", 1), ("Jane Doe", 2), ("Wei Wang", 2)]
    assert people.match(work.conn, work.config).refused == []
