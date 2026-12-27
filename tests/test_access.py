# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Indico events that are opened with an access key."""

import json
import os
import subprocess

import pytest
from click.testing import CliRunner

from indiocdb import IndiocdbError, UsageError
from indiocdb.cli import main
from indiocdb.fetch import fetch
from indiocdb.query.dates import parse_range
from indiocdb.selector import Selector
from indiocdb.service import Service

KEY = "shared secret"


@pytest.fixture
def entry(tmp_path, monkeypatch):
    """A ``pass`` that knows one entry."""
    programs = tmp_path / "bin"
    programs.mkdir()
    (programs / "pass").write_text(
        f"#!/bin/sh\n[ \"$1 $2\" = 'show indico/key' ] || {{ echo 'not there' >&2; exit 1; }}\necho '{KEY}'\n")
    (programs / "pass").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}:{os.environ['PATH']}")


@pytest.fixture
def locked(indico):
    """Two events of category 70 with a key."""
    indico.event(20, "With a key", "2026-12-12", 70, files=[indico.attachment(20, 9, 200, "plan.txt", b"the plan")])
    indico.event(21, "With a key, later", "2026-12-14", 70)
    for n in (20, 21):
        indico.keys[n] = KEY
        indico.events[n]["hasAnyProtection"] = True
    return indico


def run(*args):
    return CliRunner().invoke(main, args)


def records(work, where="1"):
    return [r[0] for r in work.conn.execute(
        f"SELECT native_id FROM record WHERE kind = 'event' AND gone_at IS NULL AND {where} ORDER BY native_id")]


def test_from_the_command_line(work, locked, entry):
    without = run("fetch", "bnl", "event:20")
    assert without.exit_code == 1 and "--access-key-pass NAME" in without.output
    assert records(work) == []

    got = run("fetch", "bnl", "event:20", "--access-key-pass", "indico/key")
    assert got.exit_code == 0, got.output
    assert "1 fetched" in got.output and "category 70 needs an access key" in got.output and KEY not in got.output
    assert records(work) == ["20"]

    # another of the category, and the files, without being told
    assert run("fetch", "bnl", "event:21").exit_code == 0
    here = run("get", "kind:event when:2026-12-12")
    assert here.exit_code == 0, here.output
    assert "category:70: from the command pass show indico/key" in run("site", "check", "bnl").output


def test_a_listing_has_them_once_a_key_is_known(work, locked, entry):
    site, days = work.config.site("bnl"), parse_range("2026-12-01..2026-12-31", work.config.today(), 0)
    got = fetch(work, site, Selector("category", 7), days)
    assert "20" not in records(work) and got.failed == 0
    work.access = {"access_key_pass": "indico/key"}
    fetch(work, site, Selector("event", 20))
    work.access = {}
    fetch(work, site, Selector("category", 7), days)  # the one above theirs
    assert {"20", "21"} <= set(records(work, "depth = 'full'"))

    # the key was changed: what is here stays, and is said to be out of reach
    locked.keys[20] = "new"
    got = fetch(work, site, Selector("category", 70), days, force=True)
    assert "20" in records(work) and got.failed == 1 and any("does not take" in w for w in work.warnings)
    state = "SELECT state, error FROM coverage WHERE selector = 'category:70' AND depth = 'full'"
    assert tuple(work.conn.execute(state).fetchone())[0] == "partial"


def test_a_listing_that_cannot_look_for_them_does_not_take_them_for_gone(work, locked, entry, monkeypatch):
    site, days = work.config.site("bnl"), parse_range("2026-12-01..2026-12-31", work.config.today(), 0)
    work.access = {"access_key_pass": "indico/key"}
    fetch(work, site, Selector("category", 70), days)
    work.access = {}
    assert {"10", "20", "21"} <= set(records(work))
    handler = "annex_indico.client.Client.numbers"

    def refused(self, *args):
        from annex_indico.client import IndicoError
        raise IndicoError("403 Forbidden", 403)
    monkeypatch.setattr(handler, refused)
    locked.events.pop(10)
    fetch(work, site, Selector("category", 70), days)
    assert {"20", "21"} <= set(records(work)) and "10" not in records(work)
    assert any("could not be looked for" in w for w in work.warnings)


def test_a_key_itself_is_not_left_with_a_job(work, locked, entry):
    service = Service(work.config)
    with pytest.raises(UsageError, match="access-key-pass"):
        service.submit("fetch", "bnl", selector="event:20", access_key=KEY)
    service.submit("fetch", "bnl", background=False, selector="event:20", access_key=KEY)
    kept = [json.loads(r[0]) for r in work.conn.execute("SELECT args FROM job")]
    assert kept == [{"selector": "event:20"}] and records(work) == ["20"]
    config = subprocess.run(["git", "config", "--local", "--get-regexp", "accesskey$"], capture_output=True, text=True,
                            cwd=work.config.site("bnl").dataset, check=True).stdout
    assert config.strip().endswith(f"/category/70.accesskey {KEY}")


def test_wrong_use(work, locked):
    for args in (["fetch", "bnl", "event:20", "--access-key", "a", "--access-key-pass", "b"],
                 ["fetch", "--query", "today", "--access-key-pass", "b"], ["refresh", "--access-key-pass", "b"],
                 ["fetch", "dune", "doc:100", "--access-key-pass", "b"]):
        assert run(*args).exit_code == 2, args
    work.access = {"access_key_pass": "b"}
    with pytest.raises(IndiocdbError):
        fetch(work, work.config.site("dune"), Selector("doc", 100))
