# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""What peers tell each other of a site beyond its dataset (section 4.7).

That is what is costly to make, or can't be made again: the texts read from files, summaries, vectors, and
what the site was asked for.  One side offers a list of what it has, the other says what it wants of it, and
that is exported from the one and imported into the other.  All of it is JSON.  Records are named by URI and
files by their path in the dataset, which are the same everywhere; the dataset is merged before.
"""

from __future__ import annotations

import base64
import binascii
import re
import sqlite3

from . import IndiocdbError, vectors
from .config import SiteConfig
from .db import batches, marks, transaction
from .indexer import core
from .text import store
from .text.units import Unit
from .work import Work

#: Texts that are not made from the dataset by indexing it.
SOURCES = ("extracted", "summary")
_KEY = re.compile(r"^[0-9a-f]{64}$")
_COVERAGE = ("selector", "first_day", "last_day", "depth", "asked_at", "found")

_TEXTS = """SELECT t.text_id, r.record_id, r.uri, t.source, f.file_id, coalesce(f.version, 0) AS version, f.path,
t.tool, t.input_hash, t.made_at, t.fidelity, f.media_type FROM text t JOIN record r USING (record_id)
LEFT JOIN file f ON f.file_id = t.file_id
WHERE r.site_id = ? AND t.source IN ('extracted', 'summary') AND (t.file_id IS NULL OR f.path IS NOT NULL)"""


def _texts(conn: sqlite3.Connection, site_id: int) -> dict[tuple, sqlite3.Row]:
    return {(r["uri"], r["source"], r["version"], r["path"]): r for r in conn.execute(_TEXTS, (site_id,))}


def offer(work: Work, site: SiteConfig) -> dict:
    """What there is here of a site."""
    conn, site_id = work.conn, core.ensure_site(work.conn, site)
    texts = _texts(conn, site_id)
    # only summaries of this site: the others are the business of the peers of theirs
    used = {r["input_hash"] for r in texts.values() if r["source"] == "summary"}
    summaries = [[r["input_hash"], r["model"], r["prompt"], r["made_at"]] for r in conn.execute("SELECT * FROM summary")
                 if store.digest(r["input_hash"], r["model"], r["prompt"], r["body"]) in used]
    vectors.attach(conn, work.config)
    keys: dict[str, dict] = {}
    for r in conn.execute(
            "SELECT m.identity, m.dim, v.vec_key FROM vectors.vector v JOIN vectors.model m USING (model_id) "
            "WHERE v.vec_key NOT LIKE 'pool:%' AND v.vec_key IN (SELECT e.vec_key FROM embedding e "
            "JOIN text t USING (text_id) JOIN record r USING (record_id) WHERE r.site_id = ?)", (site_id,)):
        keys.setdefault(r["identity"], {"dim": r["dim"], "keys": []})["keys"].append(r["vec_key"])
    asked = conn.execute(f"SELECT {', '.join(_COVERAGE)} FROM coverage WHERE site_id = ? AND state = 'ok' "
                         "ORDER BY asked_at, coverage_id", (site_id,))
    return {"texts": [[*k, r["tool"], r["input_hash"], r["made_at"]] for k, r in texts.items()],
            "summaries": summaries, "vectors": keys, "coverage": [list(r) for r in asked]}


def want(work: Work, site: SiteConfig, offered: dict) -> dict:
    """What of an offer is new here, or made later than what is here."""
    conn, site_id = work.conn, core.ensure_site(work.conn, site)
    here = _texts(conn, site_id)
    records = {r[0] for r in conn.execute("SELECT uri FROM record WHERE site_id = ?", (site_id,))}
    files = {tuple(r) for r in conn.execute(
        "SELECT r.uri, coalesce(f.version, 0), f.path FROM file f JOIN record r USING (record_id) "
        "WHERE r.site_id = ? AND f.path IS NOT NULL", (site_id,))}
    texts = []
    for uri, source, version, path, tool, input_hash, made_at in offered["texts"]:
        if uri not in records or (path is not None and (uri, version, path) not in files):
            continue
        mine = here.get((uri, source, version, path))
        if mine is None or ((mine["tool"], mine["input_hash"]) != (tool, input_hash) and made_at > mine["made_at"]):
            texts.append([uri, source, version, path])
    have = {(r[0], r[1], r[2]): r[3] for r in conn.execute("SELECT input_hash, model, prompt, made_at FROM summary")}
    summaries = [[h, m, p] for h, m, p, made_at in offered["summaries"] if made_at > have.get((h, m, p), "")]
    keys = {}
    for identity, given in offered["vectors"].items():
        known = vectors.space(conn, work.config, identity)
        if known and known.dim != given["dim"]:
            work.warn(f"{site.name}: vectors of {identity} have {given['dim']} numbers at the peer and {known.dim} "
                      "here, and are left out: another model needs another 'identity' in [[embed]]")
            continue
        if new := sorted(known.missing(given["keys"]) if known else given["keys"]):
            keys[identity] = new
    return {"texts": texts, "summaries": summaries, "vectors": keys}


def export(work: Work, site: SiteConfig, wanted: dict) -> dict:
    """The things themselves."""
    conn, site_id = work.conn, core.ensure_site(work.conn, site)
    out: dict[str, list] = {"texts": [], "summaries": [], "vectors": []}
    here = _texts(conn, site_id) if wanted.get("texts") else {}
    for key in map(tuple, wanted.get("texts", ())):
        if r := here.get(key):
            units = [list(u) for u in conn.execute(
                "SELECT kind, label, body, page, anchor, heading FROM unit WHERE text_id = ? ORDER BY seq",
                (r["text_id"],))]
            out["texts"].append({"key": list(key), "tool": r["tool"], "input_hash": r["input_hash"],
                                 "made_at": r["made_at"], "fidelity": r["fidelity"], "media_type": r["media_type"],
                                 "units": units})
    for h, m, p in wanted.get("summaries", ()):
        out["summaries"] += [list(r) for r in conn.execute(
            "SELECT * FROM summary WHERE input_hash = ? AND model = ? AND prompt = ?", (h, m, p))]
    if wanted.get("vectors"):
        vectors.attach(conn, work.config)
    for identity, keys in wanted.get("vectors", {}).items():
        for some in batches(keys):
            out["vectors"] += [[identity, r[0], base64.b64encode(r[1]).decode()] for r in conn.execute(
                f"SELECT v.vec_key, v.vec FROM vectors.vector v JOIN vectors.model m USING (model_id) "
                f"WHERE m.identity = ? AND v.vec_key IN ({marks(some)})", (identity, *some))]
    return out


def take(work: Work, site: SiteConfig, bundle: dict) -> dict[str, int]:
    """Keep what was exported elsewhere; how much of each there was."""
    conn, site_id = work.conn, core.ensure_site(work.conn, site)
    try:
        with transaction(conn):
            _coverage(conn, site_id, bundle.get("coverage", ()))
            conn.executemany("INSERT INTO summary VALUES (?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET "
                             "body = excluded.body, made_at = excluded.made_at WHERE excluded.made_at > made_at",
                             bundle.get("summaries", ()))
            for t in bundle.get("texts", ()):
                _text(work, site_id, t)
        _vectors(work, bundle.get("vectors", ()))
    except (sqlite3.IntegrityError, sqlite3.ProgrammingError, KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise IndiocdbError(f"{site.name}: what the peer sent makes no sense: {exc!r}") from None
    return {k: len(bundle.get(k, ())) for k in ("texts", "summaries", "vectors")}


def _text(work: Work, site_id: int, t: dict) -> None:
    uri, source, version, path = t["key"]
    if source not in SOURCES:
        raise ValueError(source)
    row = work.conn.execute("SELECT record_id FROM record WHERE uri = ? AND site_id = ?", (uri, site_id)).fetchone()
    file = None
    if row and path is not None:
        file = work.conn.execute("SELECT file_id FROM file WHERE record_id = ? AND coalesce(version, 0) = ? "
                                 "AND path = ?", (row[0], version, path)).fetchone()
    if row is None or (path is not None and file is None):
        return  # gone meanwhile
    if file and t["media_type"]:
        work.conn.execute("UPDATE file SET media_type = coalesce(media_type, ?) WHERE file_id = ?",
                          (t["media_type"], file[0]))
    store.put(work.conn, row[0], source, [Unit(*u) for u in t["units"]], tool=t["tool"], input_hash=t["input_hash"],
              file_id=file[0] if file else None, fidelity=t["fidelity"], size=work.config.chunk_chars,
              made_at=t["made_at"])


def _vectors(work: Work, given: list) -> None:
    by_model: dict[str, dict[str, tuple[float, ...]]] = {}
    for identity, key, blob in given:
        if not _KEY.match(key):
            raise ValueError(f"{key!r} is no key of a vector")
        raw = base64.b64decode(blob, validate=True)
        if not raw or len(raw) % 4:
            raise ValueError("a vector is cut short")
        by_model.setdefault(identity, {})[key] = vectors.unpack(raw)
    for identity, new in by_model.items():
        known = vectors.space(work.conn, work.config, identity, len(next(iter(new.values()))))
        with transaction(work.conn):
            known.put(new)


def _coverage(conn: sqlite3.Connection, site_id: int, rows: list) -> None:
    """What the peer asked the site for was asked for here too, since the dataset has it now."""
    known = {tuple(r) for r in conn.execute("SELECT selector, first_day, last_day, depth, asked_at FROM coverage "
                                            "WHERE site_id = ? AND state = 'ok'", (site_id,))}
    single = {r[0]: r[4] for r in known if r[0].startswith(("event:", "doc:"))}  # of these the latest is kept
    for selector, first, last, depth, asked_at, found in rows:
        if (selector, first, last, depth, asked_at) in known or asked_at <= single.get(selector, ""):
            continue
        if selector.startswith(("event:", "doc:")):
            conn.execute("DELETE FROM coverage WHERE site_id = ? AND selector = ? AND state = 'ok'",
                         (site_id, selector))
        conn.execute("INSERT INTO coverage (site_id, selector, first_day, last_day, depth, state, asked_at, found) "
                     "VALUES (?, ?, ?, ?, ?, 'ok', ?, ?)", (site_id, selector, first, last, depth, asked_at, found))
