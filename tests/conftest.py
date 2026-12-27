# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Fake sites, real git-annex repositories, and a catalog over them in a scratch place."""

import os
import subprocess
import sys
from pathlib import Path

import fakes
import pytest

from indiocdb import config, db
from indiocdb.work import Work


def pytest_addoption(parser):
    parser.addoption("--real", action="store_true", help="also run the tests that need real sites")


def pytest_collection_modifyitems(config, items):
    if not config.getoption("--real"):
        for item in items:
            if "real" in item.keywords:
                item.add_marker(pytest.mark.skip(reason="needs --real"))


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path_factory):
    """None of the user's own settings; a fixed author; this package's programs on PATH; no pauses."""
    home = tmp_path_factory.mktemp("home")
    (home / "gitconfig").write_text("[docdb]\n\tpause = 0\n[indico]\n\tpause = 0\n[init]\n\tdefaultBranch = main\n")
    for k, v in {
        "HOME": home, "XDG_CONFIG_HOME": home / "config", "XDG_STATE_HOME": home / "state",
        "XDG_DATA_HOME": home / "data", "XDG_CACHE_HOME": home / "cache", "GIT_CONFIG_GLOBAL": home / "gitconfig",
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.org", "TZ": "America/New_York",
        "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
    }.items():
        monkeypatch.setenv(k, str(v))
    for k in list(os.environ):
        if k.startswith(("DOCDB_", "INDICO_TOKEN", "INDICO_ACCESS_KEY", "INDIOCDB_")) or k.lower() in (
                "http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.delenv(k)


@pytest.fixture
def docdb():
    with fakes.serve("docdb") as s:
        s.topics.update({1: ("Far Detector", None), 2: ("TPC", 1), 3: ("Computing", None)})
        s.event_groups.update({3: "Collaboration & board", 4: "Reviews"})
        s.access_groups.update({1: "dune", 2: "Public"})
        s.add(100, 1, "TPC noise", "2026-09-01", topics=[2], files={"noise.pdf": b"noise v1"},
              abstract="Noise in the TPC.", keywords=["noise", "tpc"])
        s.add(100, 2, "TPC noise, revised", "2026-10-01", topics=[2],
              files={"noise.txt": b"coherent saturation of the amplifier", "data.csv": b"a,b\n1,2\n"},
              abstract="Noise in the TPC, again.", keywords=["noise", "tpc"], events=[7], xrefto=[200])
        s.add(200, 1, "Far detector overview", "2026-08-01", topics=[1], authors=["Wei Wang", "Jane Doe"],
              files={"overview.md": b"# Intro\n\nAll of it.\n\n# Schedule\n\nInstallation in spring.\n"},
              groups=["dune", "Public"])
        s.add(300, 1, "Computing model", "2026-07-01", topics=[3], authors=["José Núñez"],
              files={"model.txt": b"grid jobs"})
        s.meeting(7, "Collaboration meeting", "20261001", "20261003", place="FNAL")
        s.meeting(8, "Review", "20261110", "20261111")
        s.meeting(55, "Weekly call", "20261225T100000", "20261225T110000", session=True)
        yield s


@pytest.fixture
def indico():
    with fakes.serve("indico") as s:
        s.category(0, "Home")
        s.category(7, "Physics", 0)
        s.category(70, "Detector meetings", 7)
        s.protected.add(12)
        jane, wei = ("Doe, Jane", "a" * 32, "Brookhaven National Laboratory"), ("Wang, Wei", None, "PKU")
        slides = s.attachment(10, 1, 101, "noise.txt", b"noise from grounding", "contributions/501/")
        s.event(10, "Weekly meeting", "2026-12-10", 70, files=[s.attachment(10, 9, 100, "agenda.txt", b"the agenda")],
                contributions=[s.talk(501, "Coherent noise", [jane], "2026-12-10", "15:00:00", [slides]),
                               s.talk(502, "Purity", [wei])],
                note={"html": "<p>Decided to <b>upgrade</b> the pumps.</p>"})
        s.event(11, "Workshop", "2026-12-20", 7, endDate={"date": "2026-12-22", "time": "17:00:00", "tz": "UTC"},
                sessions=[{"id": "31", "title": "Morning", "session": {"db_id": 30, "id": "3", "title": "Morning",
                           "conveners": [{"fullName": "Doe, J.", "emailHash": "a" * 32}]},
                           "startDate": {"date": "2026-12-20", "time": "13:00:00", "tz": "UTC"},
                           "endDate": {"date": "2026-12-20", "time": "16:00:00", "tz": "UTC"},
                           "contributions": [s.talk(503, "Light yield", [jane], subContributions=[
                               {"id": "9", "db_id": 900, "title": "Part one",
                                "speakers": [{"fullName": "Wang, Wei", "emailHash": "", "affiliation": "PKU"}]}])]}])
        s.event(12, "Secret review", "2026-12-11", 70)
        yield s


CONFIG = """
timezone = "America/New_York"

[site.dune]
backend = "docdb"
url = "{docdb}"
timezone = "America/Chicago"
label = "DUNE"

[site.bnl]
backend = "indico"
url = "{indico}"

[scopes]
detector = "under:dune/topic/1 or under:bnl/category/7"
"""


@pytest.fixture
def cfg(docdb, indico, tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(CONFIG.format(docdb=docdb.url("public"), indico=indico.base))
    subprocess.run(["git", "config", "--global", f"indico.{indico.base}.tokencommand", f"echo {fakes.TOKEN}"],
                   check=True)
    os.environ["INDIOCDB_CONFIG"] = str(path)
    yield config.load()
    os.environ.pop("INDIOCDB_CONFIG", None)


@pytest.fixture
def work(cfg):
    conn = db.connect(cfg.database)
    yield Work(conn, cfg)
    conn.close()
