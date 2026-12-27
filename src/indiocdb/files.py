# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Files: getting, dropping, and reading them into the index (sections 4.2, 5.2 and 6.1)."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .backends import annex
from .db import batches, marks, transaction
from .indexer import core
from .text import store
from .text.extract import ExtractError, extract, sniff
from .work import Work


@dataclass
class Moved:
    """What getting, dropping or reading files came to."""

    done: list[int] = field(default_factory=list)
    already: int = 0
    skipped: dict[int, str] = field(default_factory=dict)
    failed: dict[int, str] = field(default_factory=dict)


def of_records(conn: sqlite3.Connection, record_ids: list[int], types: list[str] | None = None) -> list[int]:
    """The files (of current versions, not links) of records, perhaps only of some types."""
    from .query.compile import file_type
    out: list[int] = []
    test, params = file_type(types) if types else ("1", [])
    for some in batches(record_ids):
        out += [r[0] for r in conn.execute(
            f"SELECT f.file_id FROM file f WHERE f.record_id IN ({marks(some)}) AND f.current = 1 "
            f"AND f.path IS NOT NULL AND {test} ORDER BY f.file_id", (*some, *params))]
    return out


def _rows(conn: sqlite3.Connection, file_ids: list[int]) -> list[sqlite3.Row]:
    out = []
    for some in batches(list(dict.fromkeys(file_ids))):
        out += conn.execute(f"SELECT f.*, s.name AS site, s.dataset FROM file f JOIN record r USING (record_id) "
                            f"JOIN site s USING (site_id) WHERE f.file_id IN ({marks(some)}) "
                            "AND f.path IS NOT NULL", some)
    return out


def refresh_presence(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """Bring what the index says of a file's content in line with the disk; whether it is here."""
    file = Path(row["dataset"]) / row["path"]
    present, key = annex.is_present(file), annex.key_of(file)
    size, md5 = annex.key_facts(key)
    if present:
        size = file.stat().st_size
        if md5 is None and (row["md5"] is None or key != row["annex_key"]):
            md5 = annex.md5(file)
    size, md5 = size if size is not None else row["size"], md5 or row["md5"]
    if (int(present), key, size, md5) != (row["present"], row["annex_key"], row["size"], row["md5"]):
        with transaction(conn):
            conn.execute("UPDATE file SET present = ?, annex_key = ?, size = ?, md5 = ? WHERE file_id = ?",
                         (int(present), key, size, md5, row["file_id"]))
    return present


def refresh_site(conn: sqlite3.Connection, site: str) -> int:
    """The same for all files of a site, whose content something else may have brought; how many had changed."""
    n = 0
    for row in conn.execute("SELECT f.*, s.name AS site, s.dataset FROM file f JOIN record r USING (record_id) "
                            "JOIN site s USING (site_id) WHERE s.name = ? AND f.path IS NOT NULL", (site,)).fetchall():
        if bool(row["present"]) != annex.is_present(Path(row["dataset"]) / row["path"]):
            refresh_presence(conn, row)
            n += 1
    return n


def _move(work: Work, file_ids: list[int], command, want: bool, verb: str) -> Moved:
    out = Moved()
    by_site: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for row in _rows(work.conn, file_ids):
        if refresh_presence(work.conn, row) == want:
            out.already += 1
        elif want and work.config.limits.file_size and (row["size"] or 0) > work.config.limits.file_size:
            out.skipped[row["file_id"]] = f"{row['name']}: larger than limits.file_size"
        else:
            by_site[row["site"], row["dataset"]].append(row)
    total, count = sum(map(len, by_site.values())), 0
    for (site, dataset), rows in sorted(by_site.items()):
        top = Path(dataset)
        with annex.lock(top, site):
            for some in batches(rows, 20):
                work.check()
                by_path = {r["path"]: r for r in some}

                def each(path: str, why: str | None, by_path=by_path, site=site) -> None:
                    nonlocal count
                    count += 1
                    row = by_path[path]
                    work.say(f"{site}: {verb} {row['name']}", count, total)
                    here = refresh_presence(work.conn, row)
                    if here == want:
                        out.done.append(row["file_id"])
                    else:
                        out.failed[row["file_id"]] = f"{row['name']}: {why or 'failed'}"
                command(top, list(by_path), each)
    if out.done:
        with transaction(work.conn):
            core.same_files(work.conn)
    return out


def get(work: Work, file_ids: list[int]) -> Moved:
    """Download files' content."""
    return _move(work, file_ids, annex.get, True, "getting")


def drop(work: Work, file_ids: list[int]) -> Moved:
    """Free files' content; their text stays indexed, and the content can be had again."""
    return _move(work, file_ids, annex.drop, False, "dropping")


def read(work: Work, file_ids: list[int], redo: bool = False) -> Moved:
    """Extract and index the text of files that are here, unless that was done."""
    out = Moved()
    rows = _rows(work.conn, file_ids)
    for n, row in enumerate(rows, 1):
        work.check()
        if not row["current"]:
            continue
        if not refresh_presence(work.conn, row):
            out.skipped[row["file_id"]] = f"{row['name']}: not here"
            continue
        row = _rows(work.conn, [row["file_id"]])[0]  # with its checksum
        file = Path(row["dataset"]) / row["path"]
        old = work.conn.execute("SELECT input_hash FROM text WHERE file_id = ? AND source = 'extracted'",
                                (row["file_id"],)).fetchone()
        if old and old[0] == row["md5"] and not redo:
            out.already += 1
            continue
        work.say(f"reading {row['name']}", n, len(rows))
        kind = sniff(file, row["name"])
        try:
            got = extract(file, kind)
        except ExtractError as exc:
            out.failed[row["file_id"]] = f"{row['name']}: {exc}"
            continue
        with transaction(work.conn):
            if kind:
                work.conn.execute("UPDATE file SET media_type = ? WHERE file_id = ?", (kind, row["file_id"]))
            store.put(work.conn, row["record_id"], "extracted", got.units, tool=got.tool, input_hash=row["md5"],
                      file_id=row["file_id"], fidelity=got.fidelity,
                      size=work.config.chunk_chars)
        if got.units:
            out.done.append(row["file_id"])
        else:
            out.skipped[row["file_id"]] = f"{row['name']}: no text"
    return out
