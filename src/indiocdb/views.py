# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Saved queries, and the secret addresses of their feeds (section 8)."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import tomllib
from dataclasses import asdict, dataclass

from . import IndiocdbError, UsageError, db
from .config import Config
from .query.compile import SORTS, compile_query
from .query.dates import parse_age

LAYOUTS = ("list", "agenda", "people")
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]*$", re.IGNORECASE)


@dataclass
class View:
    name: str
    title: str
    query: str
    sort: str = "date"
    max_rows: int = 200
    layout: str = "list"
    max_age: int | None = None  # seconds


def _view(row: sqlite3.Row) -> View:
    return View(**{k: row[k] for k in View.__dataclass_fields__})


def save(conn: sqlite3.Connection, config: Config, view: View) -> None:
    """Keep a view, in place of one with its name (whose feed addresses stay good)."""
    if not _NAME.match(view.name):
        raise UsageError("a view's name is letters, digits, '.', '_' and '-'")
    if view.layout not in LAYOUTS:
        raise UsageError(f"no layout {view.layout!r}; one of {', '.join(LAYOUTS)}")
    if view.sort not in SORTS:
        raise UsageError(f"no order {view.sort!r}; one of {', '.join(SORTS)}")
    compile_query(conn, config, view.query)  # complain now, not when it is opened
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO view (name, title, query, sort, max_rows, layout, max_age, feed_salt) "
            "VALUES (:name, :title, :query, :sort, :max_rows, :layout, :max_age, :salt) "
            "ON CONFLICT (name) DO UPDATE SET title = excluded.title, query = excluded.query, sort = "
            "excluded.sort, max_rows = excluded.max_rows, "
            "layout = excluded.layout, max_age = excluded.max_age", {**asdict(view), "salt": secrets.token_hex(16)})


def every(conn: sqlite3.Connection) -> list[View]:
    return [_view(r) for r in conn.execute("SELECT * FROM view ORDER BY name")]


def get(conn: sqlite3.Connection, name: str) -> View:
    row = conn.execute("SELECT * FROM view WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise UsageError(f"no view {name!r} (indiocdb view list)")
    return _view(row)


def remove(conn: sqlite3.Connection, name: str) -> None:
    get(conn, name)
    with db.transaction(conn):
        conn.execute("DELETE FROM view WHERE name = ?", (name,))


# -- as text ------------------------------------------------------------------------------


def dump(conn: sqlite3.Connection) -> str:
    """Every view as TOML, for ``load``."""
    import tomlkit
    doc = tomlkit.document()
    for v in every(conn):
        table = tomlkit.table()
        for k, value in asdict(v).items():
            if k != "name" and value is not None:
                table.add(k, value)
        doc.add(v.name, table)
    return tomlkit.dumps(doc)


def load(conn: sqlite3.Connection, config: Config, text: str) -> list[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise IndiocdbError(f"the views could not be read: {exc}") from None
    with db.transaction(conn):
        for name, table in data.items():
            if not isinstance(table, dict) or "query" not in table or set(table) - set(View.__dataclass_fields__):
                raise IndiocdbError(f"the view {name} is not as it should be")
            table["max_age"] = parse_age(table.get("max_age"))
            save(conn, config, View(**{"title": name, **table, "name": name}))
    return list(data)


# -- feeds ------------------------------------------------------------------------------------


def signature(conn: sqlite3.Connection, name: str) -> str:
    """What makes a feed's address secret: it grants that view only, until the salt changes."""
    row = conn.execute("SELECT feed_salt FROM view WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise UsageError(f"no view {name!r}")
    key = db.setting(conn, "feed_key", lambda: secrets.token_hex(32))
    return hmac.new(bytes.fromhex(key), f"{name}\0{row[0]}".encode(), hashlib.sha256).hexdigest()[:40]


def feed_path(conn: sqlite3.Connection, name: str, kind: str) -> str:
    return f"/feed/{name}/{signature(conn, name)}.{kind}"


def reset_feed(conn: sqlite3.Connection, name: str) -> None:
    """Cancel a view's feed addresses; new ones take their place."""
    get(conn, name)
    with db.transaction(conn):
        conn.execute("UPDATE view SET feed_salt = ? WHERE name = ?", (secrets.token_hex(16), name))
