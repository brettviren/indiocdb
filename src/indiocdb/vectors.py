# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Embeddings: the service, the cache of vectors, and nearest neighbors (section 6.3).

Vectors are kept in ``vectors.sqlite`` by model and by the SHA-256 of exactly the text sent, so nothing is
embedded twice, whatever happens to the index.  The index's ``embedding`` table says what each vector
stands for: a chunk, a unit, or a whole text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import sqlite3
import struct
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass

from . import IndiocdbError
from .config import Config
from .db import HERE, _open, batches, marks, transaction
from .keys import is_local, service_key
from .work import Work

log = logging.getLogger(__name__)

#: sqlite-vec answers with no more neighbors than this.
K_MAX = 4096


# -- the service ----------------------------------------------------------------------------


class Embedder:
    """An OpenAI-compatible ``/v1/embeddings`` service, as ``[embed]`` describes it."""

    def __init__(self, settings: dict) -> None:
        if not settings.get("url") or not settings.get("model"):
            raise IndiocdbError("no embedding service is configured: set url and model in [embed]")
        self.settings = settings
        self.url = settings["url"].rstrip("/").removesuffix("/v1")
        self.model = settings["model"]
        self.identity = settings.get("identity") or self.model
        self.batch = int(settings.get("batch", 32))
        self.timeout = float(settings.get("timeout", 120))
        self.document_prefix = settings.get("document_prefix", "")
        self.query_prefix = settings.get("query_prefix", "")
        self.trusted = settings.get("trusted") is True
        self.local = is_local(self.url)
        self._key: str | None = None

    def __call__(self, texts: list[str]) -> list[list[float]]:
        headers = {"Content-Type": "application/json"}
        self._key = self._key or service_key(self.settings, "embed")
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        body = json.dumps({"model": self.model, "input": texts}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(f"{self.url}/v1/embeddings", body, headers),
                                        timeout=self.timeout) as r:
                data = json.load(r)["data"]
            out = [d["embedding"] for d in sorted(data, key=lambda d: d["index"])]
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
            raise IndiocdbError(f"the embedding service at {self.url} failed: {exc}") from None
        if len(out) != len(texts):
            raise IndiocdbError(f"the embedding service at {self.url} answered {len(out)} of {len(texts)} texts")
        return out


#: Makes the service from the settings; tests put a fake here.
make_embedder: Callable[[dict], Embedder] = Embedder


def configured(config: Config) -> bool:
    return bool(config.embed.get("url") and config.embed.get("model"))


# -- vectors ------------------------------------------------------------------------------------


def pack(v: list[float]) -> bytes:
    return struct.pack(f"<{len(v)}f", *v)


def unpack(blob: bytes) -> tuple[float, ...]:
    return struct.unpack(f"<{len(blob) // 4}f", blob)


def unit_length(v) -> list[float]:
    size = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / size for x in v]


def mean(vectors: list, weights: list[float]) -> list[float]:
    return unit_length([sum(w * x for w, x in zip(weights, column, strict=True))
                        for column in zip(*vectors, strict=True)])


def text_key(sent: str) -> str:
    return hashlib.sha256(sent.encode()).hexdigest()


def pool_key(members: list[tuple[str, float]]) -> str:
    return "pool:" + hashlib.sha256(json.dumps([[k, round(w, 6)] for k, w in members]).encode()).hexdigest()


# -- the cache --------------------------------------------------------------------------------------


@dataclass
class Space:
    """The vectors of one model, attached to an index's connection."""

    conn: sqlite3.Connection
    model_id: int
    dim: int
    #: The model's ``vec0`` table, or None without sqlite-vec.
    table: str | None

    def missing(self, keys: list[str]) -> set[str]:
        out = set(keys)
        for some in batches(list(out)):
            out -= {r[0] for r in self.conn.execute(
                f"SELECT vec_key FROM vectors.vector WHERE model_id = ? AND vec_key IN ({marks(some)})",
                (self.model_id, *some))}
        return out

    def get(self, keys: list[str]) -> dict[str, tuple[float, ...]]:
        out = {}
        for some in batches(list(dict.fromkeys(keys))):
            out.update((r[0], unpack(r[1])) for r in self.conn.execute(
                f"SELECT vec_key, vec FROM vectors.vector WHERE model_id = ? AND vec_key IN ({marks(some)})",
                (self.model_id, *some)))
        return out

    def put(self, vectors: dict[str, list[float]]) -> None:
        for key, v in vectors.items():
            if len(v) != self.dim:
                raise IndiocdbError(f"the model now gives {len(v)} numbers a vector, not {self.dim}: if it is another "
                                    "model, give it another 'identity' in [embed]")
            blob = pack(v)
            row = self.conn.execute("INSERT OR IGNORE INTO vectors.vector (model_id, vec_key, vec) VALUES (?, ?, ?)",
                                    (self.model_id, key, blob))
            if row.rowcount and self.table:
                self.conn.execute(f"INSERT INTO vectors.{self.table} (rowid, embedding) VALUES (?, ?)",
                                  (row.lastrowid, blob))

    def nearest(self, query: list[float], where: str, params: list, k: int) -> list[sqlite3.Row]:
        """The vectors nearest to a query among those of records ``r`` (texts ``t``, embeddings ``e``) that
        ``where`` allows, with what each stands for: best first."""
        k = max(1, min(k, K_MAX))
        of = "JOIN text t USING (text_id) JOIN record r USING (record_id)"
        if self.table:
            # the filter is applied to the rows searched, and again to what shares a vector with them
            meaning = f"JOIN embedding e ON e.vec_key = v.vec_key {of}"
            return self.conn.execute(
                f"SELECT r.record_id, t.text_id, e.unit_id, e.chunk_id, n.distance FROM (SELECT rowid, distance "
                f"FROM vectors.{self.table} WHERE embedding MATCH ? AND k = ? AND rowid IN (SELECT v.vector_id "
                f"FROM vectors.vector v {meaning} WHERE v.model_id = ? AND {where})) n "
                f"JOIN vectors.vector v ON v.vector_id = n.rowid {meaning} WHERE {where} "
                f"ORDER BY n.distance, e.unit_id IS NULL, e.chunk_id IS NULL",
                (pack(query), k, self.model_id, *params, *params)).fetchall()
        rows = self.conn.execute(
            f"SELECT r.record_id, t.text_id, e.unit_id, e.chunk_id, e.vec_key FROM embedding e {of} WHERE {where}",
            params).fetchall()
        have = self.get([r["vec_key"] for r in rows])
        near = {key: 1 - sum(a * b for a, b in zip(query, v, strict=True)) for key, v in have.items()}
        best = set(sorted(near, key=near.get)[:k])
        out = [{**dict(r), "distance": near[r["vec_key"]]} for r in rows if r["vec_key"] in best]
        return sorted(out, key=lambda r: (r["distance"], r["unit_id"] is None, r["chunk_id"] is None))


def attach(conn: sqlite3.Connection, config: Config) -> bool:
    """Attach ``vectors.sqlite``; whether sqlite-vec is there to search it."""
    if not any(r[1] == "vectors" for r in conn.execute("PRAGMA database_list")):
        cache = _open(config.vectors)
        cache.executescript((HERE / "vectors.sql").read_text(encoding="utf-8"))
        cache.close()
        conn.execute("ATTACH ? AS vectors", (str(config.vectors),))
    if config.embed.get("sqlite_vec") is False:
        return False
    try:
        conn.execute("SELECT vec_version()")
        return True
    except sqlite3.OperationalError:
        pass
    try:
        import sqlite_vec
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except (ImportError, AttributeError, sqlite3.OperationalError) as exc:
        log.info("sqlite-vec is not used: %s", exc)
        return False


def space(conn: sqlite3.Connection, config: Config, identity: str, dim: int | None = None) -> Space | None:
    """A model's vectors; made if ``dim`` is given and there are none yet."""
    vec = attach(conn, config)
    find = "SELECT model_id, dim FROM vectors.model WHERE identity = ?"
    row = conn.execute(find, (identity,)).fetchone()
    if row is None:
        if dim is None:
            return None
        with transaction(conn):
            conn.execute("INSERT OR IGNORE INTO vectors.model (identity, dim) VALUES (?, ?)", (identity, dim))
        row = conn.execute(find, (identity,)).fetchone()
    model_id, have = row
    table = f"vec_{model_id}"
    if vec:
        with transaction(conn):
            conn.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS vectors.{table} USING vec0("
                         f"embedding float[{have}] distance_metric=cosine)")
            # vectors put there by a run without sqlite-vec
            conn.execute(f"INSERT INTO vectors.{table} (rowid, embedding) SELECT vector_id, vec FROM vectors.vector "
                         f"WHERE model_id = ? AND vector_id NOT IN (SELECT rowid FROM vectors.{table})", (model_id,))
    return Space(conn, model_id, have, table if vec else None)


# -- embedding the index -------------------------------------------------------------------------------


@dataclass
class Embedded:
    texts: int = 0
    #: Chunks sent to the service (the others were in the cache).
    sent: int = 0
    #: Protected texts not sent, since the service is not trusted.
    withheld: int = 0


def _sent(prefix: str, title: str, label: str, body: str) -> str:
    """Exactly what is embedded for a chunk."""
    return f"{prefix}{title}\n{label}\n{body}"


def embed(work: Work, record_ids: list[int] | None = None, embedder: Embedder | None = None) -> Embedded:
    """Embed the texts of records (or of all) that have no vectors by the configured model yet."""
    conn, out = work.conn, Embedded()
    embedder = embedder or make_embedder(work.config.embed)
    _forget_other_prefix(conn, embedder.document_prefix)
    known = space(conn, work.config, embedder.identity)
    todo: list[int] = []
    chosen = "" if record_ids is None else "AND t.record_id IN (SELECT value FROM json_each(?))"
    params = [] if record_ids is None else [json.dumps(record_ids)]
    model = known.model_id if known else -1
    for r in conn.execute(
            f"SELECT t.text_id, r.protected FROM text t JOIN record r USING (record_id) "
            f"WHERE EXISTS (SELECT 1 FROM unit u WHERE u.text_id = t.text_id) {chosen} "
            f"AND (NOT EXISTS (SELECT 1 FROM embedding e WHERE e.text_id = t.text_id) OR EXISTS "
            f"(SELECT 1 FROM embedding e WHERE e.text_id = t.text_id AND NOT EXISTS (SELECT 1 FROM vectors.vector v "
            f"WHERE v.model_id = ? AND v.vec_key = e.vec_key))) ORDER BY t.text_id", (*params, model)).fetchall():
        if r["protected"] != 0 and not embedder.trusted:
            out.withheld += 1
        else:
            todo.append(r["text_id"])
    for n, some in enumerate(batches(todo, 64)):
        work.check()
        work.say("embedding", n * 64, len(todo))
        known = _embed_texts(work, embedder, known, some, out)
        out.texts += len(some)
    if out.withheld:
        work.warn(f"{out.withheld} texts are protected (or may be) and were not sent: [embed] is not trusted")
    return out


def _forget_other_prefix(conn: sqlite3.Connection, prefix: str) -> None:
    """The prefix is part of what is embedded: with another one, what stands for what starts over."""
    row = conn.execute("SELECT value FROM setting WHERE name = 'document_prefix'").fetchone()
    if row is None or row[0] != prefix:
        with transaction(conn):
            conn.execute("DELETE FROM embedding")
            conn.execute("INSERT OR REPLACE INTO setting VALUES ('document_prefix', ?)", (prefix,))


def _embed_texts(work: Work, embedder: Embedder, known: Space | None, text_ids: list[int], out: Embedded) -> Space:
    conn = work.conn
    units: dict[int, dict[int, list[tuple[int, str, str]]]] = {t: {} for t in text_ids}
    for r in conn.execute(
            f"SELECT u.text_id, u.unit_id, u.label, c.chunk_id, c.title, c.body FROM unit u "
            f"JOIN chunk c USING (unit_id) WHERE u.text_id IN ({marks(text_ids)}) ORDER BY u.text_id, u.seq, "
            f"c.seq", text_ids):
        sent = _sent(embedder.document_prefix, r["title"], r["label"], r["body"])
        units[r["text_id"]].setdefault(r["unit_id"], []).append((r["chunk_id"], text_key(sent), sent))
    texts = {key: sent for us in units.values() for cs in us.values() for _, key, sent in cs}
    todo = sorted(known.missing(list(texts))) if known else sorted(texts)
    made: dict[str, list[float]] = {}
    for some in batches(todo, embedder.batch):  # no transaction is open while the service works
        work.check()
        for key, v in zip(some, embedder([texts[k] for k in some]), strict=True):
            made[key] = unit_length(v)
    out.sent += len(todo)
    if known is None:
        known = space(conn, work.config, embedder.identity, len(next(iter(made.values()))))
    vectors = {**known.get([k for k in texts if k not in made]), **made}
    rows = []
    for text_id, us in units.items():
        whole: list[tuple[str, float]] = []
        for unit_id, chunks in us.items():
            if len(chunks) == 1:
                key = chunks[0][1]
            else:
                rows += [(text_id, unit_id, chunk_id, k) for chunk_id, k, _ in chunks]
                key = _pool([(k, 1.0) for _, k, _ in chunks], vectors, made)
            rows.append((text_id, unit_id, None, key))
            whole.append((key, math.sqrt(sum(len(s) for _, _, s in chunks))))
        if whole:
            rows.append((text_id, None, None, whole[0][0] if len(whole) == 1 else _pool(whole, vectors, made)))
    with transaction(conn):
        known.put(made)
        conn.execute(f"DELETE FROM embedding WHERE text_id IN ({marks(text_ids)})", text_ids)
        # a text replaced meanwhile by another job has lost its units: leave it for the next run
        conn.executemany("INSERT INTO embedding (text_id, unit_id, chunk_id, vec_key) SELECT ?1, ?2, ?3, ?4 "
                         "WHERE EXISTS (SELECT 1 FROM text WHERE text_id = ?1) AND (?2 IS NULL OR EXISTS "
                         "(SELECT 1 FROM unit WHERE unit_id = ?2))", rows)
    return known


def _pool(members: list[tuple[str, float]], vectors: dict, made: dict) -> str:
    key = pool_key(members)
    if key not in vectors:
        vectors[key] = made[key] = mean([vectors[k] for k, _ in members], [w for _, w in members])
    return key


def whole_vector(conn: sqlite3.Connection, known: Space, record_id: int) -> list[float] | None:
    """One vector for a record: that of its summary, else of its files' texts, else of its description."""
    for sources in (("summary",), ("extracted", "minutes"), ("metadata",)):
        keys = [r[0] for r in conn.execute(
            f"SELECT e.vec_key FROM embedding e JOIN text t USING (text_id) WHERE t.record_id = ? "
            f"AND e.unit_id IS NULL AND t.source IN ({marks(sources)})", (record_id, *sources))]
        if found := list(known.get(keys).values()):
            return mean(found, [1.0] * len(found))
    return None
