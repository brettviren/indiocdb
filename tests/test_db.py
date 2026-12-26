# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The database and the settings (milestone M0)."""

import threading

import pytest

from indiocdb import IndiocdbError, UsageError, config, db


def test_many_open_a_new_database_at_once(tmp_path):
    for n in range(5):
        path, wrong = tmp_path / f"{n}.sqlite", []

        def use(path=path, wrong=wrong):
            try:
                conn = db.connect(path)
                assert conn.execute("SELECT count(*) FROM record").fetchone()[0] == 0
                conn.close()
            except Exception as exc:  # noqa: BLE001
                wrong.append(exc)
        threads = [threading.Thread(target=use) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert wrong == []


def test_a_newer_database_is_refused(tmp_path):
    conn = db.connect(tmp_path / "x.sqlite")
    conn.execute(f"PRAGMA user_version = {db.VERSION + 1}")
    conn.close()
    with pytest.raises(IndiocdbError, match="newer"):
        db.connect(tmp_path / "x.sqlite")


def test_a_failed_transaction_leaves_nothing(tmp_path):
    conn = db.connect(tmp_path / "x.sqlite")
    with pytest.raises(ZeroDivisionError), db.transaction(conn):
        conn.execute("INSERT INTO setting VALUES ('a', 'b')")
        with db.transaction(conn):
            conn.execute("INSERT INTO setting VALUES ('c', 'd')")
        raise ZeroDivisionError
    assert conn.execute("SELECT count(*) FROM setting").fetchone()[0] == 0


@pytest.mark.parametrize("text, match", [
    ("nonsense = 1", "unknown setting"), ("[site.x]\nbackend='docdb'", "http"), ("= 1", "config.toml"),
    ("[site.x]\nbackend='other'\nurl='https://a.example'", "backend"), ("timezone = 'Mars/Base'", "Mars"),
    ("[site.a]\nbackend='docdb'\nurl='https://a.example'\n[site.b]\nbackend='docdb'\nurl='https://a.example/x'",
     "canonical"), ("[limits]\nfile_size = 'big'", "size"), ("[people]\nauto = 'yes'", "auto")])
def test_settings_that_are_wrong_are_told(tmp_path, text, match):
    (tmp_path / "config.toml").write_text(text)
    with pytest.raises(IndiocdbError, match=match):
        config.load(tmp_path / "config.toml")


def test_backends_are_told_from_urls():
    for url, kind in {"https://docs.example.org/cgi-bin/sso": "docdb", "https://indico.example.org": "indico",
                      "https://x.example.org/event/12/": "indico", "https://x.example.org/": None}.items():
        assert config.detect_backend(url) == kind


def test_a_missing_site_names_those_there_are(tmp_path):
    (tmp_path / "config.toml").write_text("[site.one]\nbackend='indico'\nurl='https://i.example'")
    with pytest.raises(UsageError, match="one"):
        config.load(tmp_path / "config.toml").site("two")
