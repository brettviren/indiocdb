# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Search by words and by meaning, with passages (sections 7.2 and 7.3)."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from . import IndiocdbError, UsageError, vectors
from .config import Config
from .query.compile import Compiled, compile_query, match_word
from .records import FileItem, RecordItem, file_item, labeled, load

#: The weights of a chunk's title, people, heading and body in ranking.
WEIGHTS = "5.0, 4.0, 3.0, 1.0"
#: Reciprocal rank fusion's constant.
RRF = 60
PASSAGES = 3
#: What marks a matched word within a snippet, until a renderer replaces it.
ON, OFF = "\x02", "\x03"


@dataclass
class Passage:
    source: str  # metadata, minutes, extracted, summary
    label: str
    heading: str | None
    snippet: str  # matched words between ON and OFF
    context: str
    level: str = "unit"  # what matched: chunk, unit or document
    file: FileItem | None = None
    page: int | None = None
    tool: str = ""

    def _page(self) -> str:
        """``#page=N`` works in the PDF viewers of browsers, so only for PDF files."""
        pdf = self.file and (self.file.media_type == "application/pdf" or self.file.name.lower().endswith(".pdf"))
        return f"#page={self.page}" if pdf and self.page else ""

    @property
    def url(self) -> str | None:
        return self.file.url + self._page() if self.file else None

    @property
    def local_url(self) -> str | None:
        return f"/file/{self.file.file_id}{self._page()}" if self.file and self.file.present else None

    def json(self) -> dict:
        out = {"source": self.source, "label": self.label, "heading": self.heading,
               "snippet": self.snippet.replace(ON, "[").replace(OFF, "]"), "context": self.context,
               "level": self.level}
        if self.file:
            out["file"] = {"name": self.file.name, "local_path": self.file.local_path, "local_url": self.local_url,
                           "url": self.url}
        if self.source == "summary":
            out["model"] = self.tool
        return out


@dataclass
class Hit:
    record: RecordItem
    matched_by: list[str]
    score: float
    passages: list[Passage] = field(default_factory=list)

    def json(self) -> dict:
        return {**self.record.json(), "matched_by": self.matched_by, "score": round(self.score, 5),
                "passages": [p.json() for p in self.passages]}


@dataclass
class Found:
    hits: list[Hit]
    #: How it was searched: words, meaning.
    by: list[str]
    notes: list[str]
    #: Of all hits: how many by site, kind, year.
    facets: dict[str, dict[str, int]] = field(default_factory=dict)


@dataclass
class _Match:
    """A place where a record matched."""

    unit_id: int | None
    chunk_id: int | None
    text_id: int
    level: str
    expression: str | None = None  # the FTS5 expression, to make a snippet with


def _words(text: str) -> list[str]:
    """What the user typed, as FTS5 expressions: quoted phrases stay together."""
    out = []
    for phrase, word in re.findall(r'"([^"]*)"|([^\s"]+)', text):
        if match := match_word(phrase, True) if phrase else match_word(word):
            out.append(match)
    return out


def by_words(conn: sqlite3.Connection, text: str, only: Compiled, limit: int) -> dict[int, list[_Match]]:
    """The records with the words, best first; those with only some of them after."""
    words = _words(text)
    if not words:
        return {}
    out: dict[int, list[_Match]] = {}
    for expression in dict.fromkeys((" AND ".join(words), " OR ".join(words))):
        fresh: dict[int, list[_Match]] = defaultdict(list)
        for r in conn.execute(
                f"SELECT r.record_id, t.text_id, u.unit_id, c.chunk_id FROM chunk_fts "
                f"JOIN chunk c ON c.chunk_id = chunk_fts.rowid JOIN unit u USING (unit_id) JOIN text t USING (text_id) "
                f"JOIN record r USING (record_id) WHERE chunk_fts MATCH ? AND {only.where} "
                f"ORDER BY bm25(chunk_fts, {WEIGHTS}), c.chunk_id LIMIT ?", (expression, *only.params, limit * 30)):
            if r["record_id"] not in out:
                fresh[r["record_id"]].append(_Match(r["unit_id"], r["chunk_id"], r["text_id"], "chunk", expression))
        out.update(fresh)
        if len(out) >= limit:
            break
    return out


def by_meaning(conn: sqlite3.Connection, known: vectors.Space, query: list[float], only: Compiled,
               limit: int, extra: str = "", params: tuple = ()) -> dict[int, list[_Match]]:
    out: dict[int, list[_Match]] = defaultdict(list)
    for r in known.nearest(query, f"({only.where}){extra}", [*only.params, *params], limit * 20):
        level = "chunk" if r["chunk_id"] is not None else "unit" if r["unit_id"] is not None else "document"
        out[r["record_id"]].append(_Match(r["unit_id"], r["chunk_id"], r["text_id"], level))
    return out


def fuse(rankings: list[dict[int, list[_Match]]]) -> list[tuple[int, float]]:
    """Reciprocal rank fusion of rankings of records."""
    scores: dict[int, float] = defaultdict(float)
    for ranking in rankings:
        for rank, record_id in enumerate(ranking, 1):
            scores[record_id] += 1 / (RRF + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def search(conn: sqlite3.Connection, config: Config, text: str, within: str = "", mode: str = "auto",
           limit: int = 20, context: int = 0, embedder=None) -> Found:
    """Records about something, best first.

    ``mode``: ``words``, ``meaning``, or ``auto``: both when there are embeddings.  ``context``: how many
    units before and after each passage to give with it.
    """
    if not text.strip():
        raise UsageError("nothing to search for")
    only = compile_query(conn, config, within)
    notes, rankings = list(only.notes), {}
    known = query = None
    if mode != "words":
        known, query, why = _ask(conn, config, text, embedder)
        if known is None:
            if mode == "meaning":
                raise IndiocdbError(why)
            if vectors.configured(config):
                notes.append(f"searched by words only: {why}")
        elif not (embedder or vectors.make_embedder(config.embed)).local:
            notes.append(f"the search was sent to {config.embed.get('url')}")
    deep = max(limit * 3, 50)
    if mode != "meaning":
        rankings["words"] = by_words(conn, text, only, deep)
    if known is not None:
        rankings["meaning"] = by_meaning(conn, known, query, only, deep)
    order = fuse(list(rankings.values()))
    records = {r.record_id: r for r in labeled(load(conn, [i for i, _ in order]), config)}
    hits = []
    for record_id, score in order[:limit]:
        by = [name for name, ranking in rankings.items() if record_id in ranking]
        matches = [m for name in by for m in rankings[name][record_id]]
        hits.append(Hit(records[record_id], by, score, _passages(conn, matches, context)))
    facets = {"site": _count(r.site for r in records.values()), "kind": _count(r.kind for r in records.values()),
              "year": _count((r.first_day or "")[:4] for r in records.values()),
              "person": dict(list(_count(p.name for r in records.values()
                                         for p in {p.name: p for p in r.people}.values()).items())[:10])}
    return Found(hits, list(rankings), notes, facets)


def _count(values) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        if v:
            out[v] += 1
    return dict(sorted(out.items(), key=lambda kv: (-kv[1], kv[0])))


def _ask(conn, config: Config, text: str, embedder):
    """The configured model's vectors and the query's own; or why there are none."""
    if embedder is None and not vectors.configured(config):
        return None, None, "no embedding service is configured ([embed])"
    try:
        embedder = embedder or vectors.make_embedder(config.embed)
        known = vectors.space(conn, config, embedder.identity)
        if known is None or not conn.execute("SELECT 1 FROM embedding LIMIT 1").fetchone():
            return None, None, "nothing is embedded yet (indiocdb embed)"
        query = vectors.unit_length(embedder([embedder.query_prefix + text])[0])
        if len(query) != known.dim:
            return None, None, "the model's vectors have changed size; give it another identity in [embed]"
        return known, query, ""
    except IndiocdbError as exc:
        return None, None, str(exc)


def _passages(conn: sqlite3.Connection, matches: list[_Match], context: int) -> list[Passage]:
    """Up to three passages from different units.

    Those in files come before what only describes the record; and one that matched by nothing but the
    title and people repeated in every chunk is shown only if there is no better.
    """
    out: list[tuple[bool, bool, int, Passage]] = []
    seen: set[int] = set()
    for n, m in enumerate(matches):
        if m.unit_id in seen or len(out) >= 4 * PASSAGES:
            continue
        if m.unit_id is None:  # a whole text: show its beginning, unless a part of it is shown
            if any(x.level != "document" and x.text_id == m.text_id for x in matches):
                continue
            m.unit_id = conn.execute("SELECT unit_id FROM unit WHERE text_id = ? ORDER BY seq LIMIT 1",
                                     (m.text_id,)).fetchone()[0]
            if m.unit_id in seen:
                continue
        seen.add(m.unit_id)
        p = _passage(conn, m, context)
        poor = m.expression is not None and ON not in p.snippet
        out.append((poor, p.source == "metadata", n, p))
    out.sort(key=lambda t: t[:3])
    good = [p for poor, _, _, p in out if not poor]
    return (good or [p for *_, p in out[:1]])[:PASSAGES]


def _passage(conn: sqlite3.Connection, m: _Match, context: int) -> Passage:
    u = conn.execute("SELECT u.*, t.source, t.tool, t.file_id FROM unit u JOIN text t USING (text_id) "
                     "WHERE u.unit_id = ?", (m.unit_id,)).fetchone()
    snippet = None
    if m.expression:
        row = conn.execute("SELECT snippet(chunk_fts, 3, ?, ?, ' … ', 28) FROM chunk_fts WHERE chunk_fts MATCH ? "
                           "AND rowid = ?", (ON, OFF, m.expression, m.chunk_id)).fetchone()
        snippet = row and row[0]
    if not snippet:
        body = u["body"]
        if m.chunk_id is not None:
            body = conn.execute("SELECT body FROM chunk WHERE chunk_id = ?", (m.chunk_id,)).fetchone()[0]
        body = " ".join(body.split())
        snippet = body if len(body) <= 240 else body[:240].rsplit(" ", 1)[0] + " …"
    around = u["body"]
    if context:
        around = "\n\n".join(r[0] for r in conn.execute(
            "SELECT body FROM unit WHERE text_id = ? AND seq BETWEEN ? AND ? ORDER BY seq",
            (u["text_id"], u["seq"] - context, u["seq"] + context)))
    file = None
    if u["file_id"]:
        file = file_item(conn.execute(
            "SELECT f.*, s.dataset, 1 AS has_text FROM file f JOIN record r USING (record_id) "
            "JOIN site s USING (site_id) WHERE f.file_id = ?", (u["file_id"],)).fetchone())
    return Passage(u["source"], u["label"], u["heading"], " ".join(snippet.split()), around, m.level, file, u["page"],
                   u["tool"])


def similar(conn: sqlite3.Connection, config: Config, record_id: int, limit: int = 10,
            everything: bool = False, within: str = "") -> Found:
    """The records nearest to one by whole-document vectors.

    Its own parent and siblings (and parts) are left out unless ``everything``: they are near for being
    of one event.  Nothing is sent to the embedding service.
    """
    if not vectors.configured(config):
        raise IndiocdbError("no embedding service is configured ([embed])")
    embedder = vectors.make_embedder(config.embed)
    known = vectors.space(conn, config, embedder.identity)
    query = vectors.whole_vector(conn, known, record_id) if known else None
    if query is None:
        raise IndiocdbError("the record is not embedded yet (indiocdb embed)")
    only = compile_query(conn, config, within)
    extra, params = " AND e.unit_id IS NULL AND r.record_id <> ?", (record_id,)
    if not everything:
        family = ("WITH RECURSIVE up(id) AS (SELECT ? UNION SELECT parent_id FROM record JOIN up ON record_id = up.id "
                  "WHERE parent_id IS NOT NULL), down(id) AS (SELECT id FROM up UNION SELECT record_id FROM record "
                  "JOIN down ON parent_id = down.id) SELECT id FROM down")
        extra += f" AND r.record_id NOT IN ({family})"
        params = (record_id, record_id)
    ranking = by_meaning(conn, known, query, only, limit, extra, params)
    order = list(ranking)[:limit]
    records = labeled(load(conn, order), config)
    hits = [Hit(r, ["meaning"], 1 / n, _passages(conn, ranking[r.record_id], 0)) for n, r in enumerate(records, 1)]
    return Found(hits, ["meaning"], list(only.notes))
