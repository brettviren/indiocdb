# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The terminal UI (milestone M7), by keyboard."""

import dataclasses

import pytest
from helpers import DECEMBER, fill
from textual.widgets import DataTable, Static, Tree

from indiocdb import files, jobs
from indiocdb.fetch import fetch
from indiocdb.records import select
from indiocdb.selector import Selector
from indiocdb.service import Service
from indiocdb.tui.app import Indiocdb, JobsPage, PeoplePage, PersonPage, RecordPage, SuggestionsPage
from indiocdb.views import View


@pytest.fixture
def app(work, docdb, monkeypatch):
    docdb.add(500, 1, "Light [bold]yield[/bold] [/x]", "2026-12-02", topics=[3], authors=["W. Wang"])
    fill(work)
    ids = files.of_records(work.conn, select(work.conn, work.config, "kind:contribution")[0])
    files.get(work, ids)
    files.read(work, ids)
    with Service(work.config) as s:
        s.save_view(View("dec", "December", "kind:event,contribution when:2026-12", layout="agenda"))
    monkeypatch.setattr(jobs, "start_worker", lambda config: None)
    app = Indiocdb(work.config)
    app.opened = []
    monkeypatch.setattr(app, "launch", app.opened.append)
    return app


async def settle(app, pilot):
    for _ in range(3):
        await app.workers.wait_for_complete()
        await pilot.pause()


async def say(app, pilot, *lines):
    """Fill in a dialog."""
    for text in lines:
        app.screen.focused.value = text
        await pilot.press("enter")
        await pilot.pause()
    await settle(app, pilot)


def titles(app):
    return [item.title for item, _ in app.rows.values()]


async def test_browse(app):
    async with app.run_test(size=(140, 45)) as pilot:
        await settle(app, pilot)
        tree = app.query_one("#tree", Tree)
        assert [str(n.label) for n in tree.root.children] == ["Views", "Sites", "People"]
        app.show_view("dec")
        await settle(app, pilot)
        assert "Workshop" in titles(app) and "Coherent noise" in titles(app)
        dune = tree.root.children[1].children[0]
        dune.expand()
        await settle(app, pilot)
        assert [str(n.label).split("  ")[0] for n in dune.children] == ["Computing", "Far Detector"]
        tree.select_node(dune.children[1])
        app.on_tree_node_selected(Tree.NodeSelected(dune.children[1]))
        await settle(app, pilot)
        assert set(titles(app)) == {"TPC noise, revised", "Far detector overview"}
        await pilot.press("enter")
        await settle(app, pilot)
        assert isinstance(app.screen, RecordPage)
        assert "TPC noise, revised" in str(app.screen.query_one("#detail", Static).render())
        await pilot.press("escape", "O")
        await settle(app, pilot)
        assert "docid=100" in app.opened[0]
        await pilot.press("o")
        await settle(app, pilot)
        assert app.opened[1].endswith("noise.txt")


async def test_search_and_query(app):
    async with app.run_test(size=(140, 45)) as pilot:
        await settle(app, pilot)
        await pilot.press("slash")
        await say(app, pilot, "grounding", "")
        assert titles(app) == ["Coherent noise"]
        assert "noise from grounding" in str(app.query_one("#passage", Static).render())
        await pilot.press("colon")
        await say(app, pilot, "kind:document title:light")
        assert titles(app) == ["Light [bold]yield[/bold] [/x]"]  # a site's text is not markup
        await pilot.press("s")
        await say(app, pilot, "light", "Light [/x]", "kind:document title:light", "list", "")
        assert "Light [/x]" in [str(n.label) for n in app.query_one("#tree", Tree).root.children[0].children]
        await pilot.press("colon")
        await say(app, pilot, "persn:x")  # told, and nothing breaks
        assert titles(app)


async def test_fetch_get_and_jobs(app, work):
    async with app.run_test(size=(140, 45)) as pilot:
        await settle(app, pilot)
        await pilot.press("f")
        await say(app, pilot, "bnl", "category:7", "2027-01", "")
        await pilot.press("colon")
        await say(app, pilot, "title:overview")
        await pilot.press("g")
        await settle(app, pilot)
        with Service(work.config) as s:
            assert [j.kind for j in s.jobs()] == ["get", "fetch"]
        await pilot.press("J")
        await settle(app, pilot)
        assert isinstance(app.screen, JobsPage) and app.screen.query_one(DataTable).row_count == 2
        await pilot.press("c")
        await settle(app, pilot)
        with Service(work.config) as s:
            assert s.jobs()[0].state == "cancelled"


async def test_people(app, work):
    async with app.run_test(size=(140, 45)) as pilot:
        await settle(app, pilot)
        await pilot.press("P")
        await settle(app, pilot)
        assert isinstance(app.screen, PeoplePage)
        await pilot.press("slash")
        await say(app, pilot, "jane")
        await pilot.press("enter")
        await settle(app, pilot)
        assert isinstance(app.screen, PersonPage) and len(app.screen.person.accounts) == 2
        await pilot.press("x")
        await settle(app, pilot)
        assert len(app.screen.person.accounts) == 1
        await pilot.press("escape", "u")
        await settle(app, pilot)
        with Service(work.config) as s:
            assert len(s.person("Jane Doe").accounts) == 2
        await pilot.press("s")
        await settle(app, pilot)
        assert isinstance(app.screen, SuggestionsPage) and "Wang" in app.screen.card.name
        await pilot.press("a")
        await settle(app, pilot)
        assert app.screen.card is None
        with Service(work.config) as s:
            assert len(s.person("Wei Wang").accounts) == 3


async def test_a_listed_event_and_an_empty_catalog(work, monkeypatch, tmp_path):
    from textual.app import App
    monkeypatch.setattr(jobs, "start_worker", lambda config: None)
    fetch(work, work.config.site("bnl"), Selector("category", 7), DECEMBER, depth="list")
    app = Indiocdb(work.config)
    async with app.run_test(size=(100, 30)) as pilot:
        await settle(app, pilot)
        app.list("kind:event")
        await settle(app, pilot)
        await pilot.press("enter")
        await settle(app, pilot)
        assert "being fetched" in str(app.screen.query_one("#detail", Static).render())
    empty = Indiocdb(dataclasses.replace(work.config, sites={}, data=tmp_path / "none"))
    assert isinstance(empty, App)
    async with empty.run_test(size=(100, 30)) as pilot:
        await settle(empty, pilot)
        await pilot.press("enter", "o", "O", "g", "m", "r", "question_mark", "escape")
        await settle(empty, pilot)
