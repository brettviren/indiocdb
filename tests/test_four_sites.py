# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The design's three example views over two sites of each kind (milestone M2)."""

import subprocess
from datetime import date

import fakes
import feedparser
import vobject
from helpers import DECEMBER

from indiocdb import config
from indiocdb.config import Config
from indiocdb.fetch import fetch
from indiocdb.selector import Selector
from indiocdb.service import Service
from indiocdb.views import View

EXTRA = """
[site.lab]
backend = "docdb"
url = "{docdb}"
[site.fnal]
backend = "indico"
url = "{indico}"
"""


def test_the_three_views_over_four_sites(cfg, docdb, indico, monkeypatch, capsys):
    monkeypatch.setattr(Config, "today", lambda self: date(2026, 12, 10))
    with fakes.serve("docdb") as lab, fakes.serve("indico") as fnal:
        lab.topics[1] = ("Far Detector", None)
        lab.add(100, 1, "The same number elsewhere", "2026-12-09", topics=[1], authors=["Jane Doe"],
                files={"x.txt": b"x"})
        lab.meeting(7, "Lab tour", "20261210", "20261210")
        fnal.category(443, "DUNE")
        fnal.event(10, "Beam meeting", "2026-12-10", 443, contributions=[
            fnal.talk(501, "Beam tilt", [("Doe, J.", "a" * 32, "")], "2026-12-10", "18:00:00",
                      [fnal.attachment(10, 1, 7, "tilt.txt", b"tilt", "contributions/501/")])])
        text = cfg.path.read_text().replace("[scopes]", EXTRA.format(docdb=lab.url("public"), indico=fnal.base)
                                            + '[scopes]\ndune = "site:dune or under:fnal/category/443"')
        cfg.path.write_text(text)
        subprocess.run(["git", "config", "--global", f"indico.{fnal.base}.tokencommand", f"echo {fakes.TOKEN}"],
                       check=True)
        with Service(config.load()) as s:
            for name in ("dune", "lab"):
                for selector in (Selector("topic", 1), Selector("calendar")):
                    fetch(s.work(), s.config.site(name), selector)
            fetch(s.work(), s.config.site("bnl"), Selector("category", 70), DECEMBER)
            fetch(s.work(), s.config.site("fnal"), Selector("category", 443), DECEMBER)
            s.save_view(View("today", "Today", "kind:event when:today", layout="agenda"))
            s.save_view(View("dune-week", "DUNE this week", "in:dune when:this-week"))
            s.save_view(View("jane", "Jane", 'person:"Jane Doe" when:this-month (kind:document or has:file)'))
            expected = {"today": {"Lab tour", "Weekly meeting", "Beam meeting"},
                        "dune-week": {"Beam meeting", "Beam tilt"},
                        # J. Doe at fnal is Jane Doe by e-mail; the two documents 100 are not one
                        "jane": {"The same number elsewhere", "Coherent noise", "Beam tilt"}}
            from indiocdb.render.text import listing
            for name, titles in expected.items():
                found = s.open_view(name, refresh=False)
                assert {i.title for i in found.listing.items} == titles, name
                shown = listing(found.listing.items, s.config.zone, found.view.layout)
                assert all(t in shown for t in titles)
                feed = feedparser.parse(s.feed(name, "rss")[0])
                assert {e.title.partition("] ")[2] for e in feed.entries} == titles
                assert len({e.id for e in feed.entries}) == len(titles)
            events = vobject.readOne(s.feed("today", "ics")[0]).vevent_list
            assert {e.summary.value for e in events} == expected["today"]
            talks = vobject.readOne(s.feed("dune-week", "ics", "contributions")[0]).vevent_list
            assert [e.summary.value for e in talks] == ["Beam tilt (J. Doe)"]
            assert {a.site for a in s.person("Jane Doe").accounts} == {"dune", "lab", "bnl", "fnal"}
