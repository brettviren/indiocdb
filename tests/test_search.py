# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Files, extraction and search by words (milestone M3), and by meaning (M4)."""

import dataclasses
import json
from pathlib import Path

import pytest
from helpers import DECEMBER, Embedder, fill, pdf

from indiocdb import IndiocdbError, files, search, vectors
from indiocdb.config import services
from indiocdb.fetch import fetch
from indiocdb.indexer import core
from indiocdb.records import by_uri, select
from indiocdb.selector import Selector
from indiocdb.text.extract import ExtractError, extract, sniff
from indiocdb.text.units import chunks, pages, plain, sections
from indiocdb.work import Work

SLIDES = [f"Slide title {n}\nordinary words about nothing much, number {n}" for n in range(1, 15)]
SLIDES[11] = "Grounding\nThe coherent noise was traced to a grounding fault between the crates"


def gets(work, query):
    ids = files.of_records(work.conn, select(work.conn, work.config, query)[0])
    return ids, files.get(work, ids)


@pytest.fixture
def talk(work, indico):
    indico.events[10]["contributions"].append(indico.talk(
        504, "Status of the crates", [("Doe, Jane", "a" * 32, "BNL")], "2026-12-10", "16:00:00",
        [indico.attachment(10, 2, 102, "crates.pdf", pdf(SLIDES), "contributions/504/")]))
    fetch(work, work.config.site("bnl"), Selector("category", 7), DECEMBER)
    ids, moved = gets(work, "under:bnl/category/70")
    assert len(moved.done) == 3 and not moved.failed
    read = files.read(work, ids)
    assert len(read.done) == 3
    return work


def test_a_phrase_on_slide_12(talk):
    found = search.search(talk.conn, talk.config, '"grounding fault between"')
    assert found.by == ["words"]
    hit, = found.hits
    assert hit.record.title == "Status of the crates"
    p = hit.passages[0]
    assert (p.source, p.label, p.heading, p.page) == ("extracted", "slide 12", "Grounding", 12)
    assert p.local_url == f"/file/{p.file.file_id}#page=12"
    assert p.url.endswith("crates.pdf#page=12") and p.url.startswith("http://127.0.0.1")
    assert Path(p.file.local_path).read_bytes().startswith(b"%PDF")
    data = json.loads(json.dumps(hit.json()))
    assert "[grounding fault between]" in data["passages"][0]["snippet"]
    assert "crates" in data["passages"][0]["context"]


def test_words_of_title_people_and_body_combine(talk):
    hits = search.search(talk.conn, talk.config, "doe crates grounding").hits
    assert hits[0].record.title == "Status of the crates"
    assert hits[0].passages[0].label == "slide 12"


def test_some_of_the_words_come_after_all_of_them(talk):
    hits = search.search(talk.conn, talk.config, "grounding zebra").hits
    assert hits and hits[0].matched_by == ["words"]


def test_search_within(talk):
    assert search.search(talk.conn, talk.config, "noise", "site:dune").hits == []
    assert search.search(talk.conn, talk.config, "noise", "when:2026-12-10").hits
    assert search.search(talk.conn, talk.config, "noise", "when:2026-12-11").hits == []


def test_nothing_typed_breaks_the_search(talk):
    for text in ('"', "a AND", "NEAR(", "x:y", "*", "(", "title:", "a\0b", "-"):
        search.search(talk.conn, talk.config, text)


def test_context_adds_neighbors(talk):
    p = search.search(talk.conn, talk.config, '"grounding fault"', context=1).hits[0].passages[0]
    assert "Slide title 11" in p.context and "Slide title 13" in p.context and "Slide title 10\n" not in p.context


def test_reading_again_does_nothing_and_drop_keeps_the_text(talk):
    ids = files.of_records(talk.conn, select(talk.conn, talk.config, "under:bnl/category/70")[0])
    assert files.read(talk, ids).already == 3
    assert len(files.drop(talk, ids).done) == 3
    hit = search.search(talk.conn, talk.config, '"grounding fault"').hits[0]
    assert hit.passages[0].local_url is None and hit.passages[0].url
    assert len(files.get(talk, ids).done) == 3
    assert files.read(talk, ids).already == 3


def test_text_survives_a_new_index_of_the_same_file(talk):
    core.index(talk.conn, talk.config.site("bnl"), talk.config, full=True)
    assert search.search(talk.conn, talk.config, '"grounding fault"').hits


def test_type_chooses_files(talk):
    ids = select(talk.conn, talk.config, "under:bnl/category/70")[0]
    assert len(files.of_records(talk.conn, ids, ["pdf"])) == 1


def test_too_large_a_file_is_skipped(work):
    from indiocdb.config import Limits
    fetch(work, work.config.site("dune"), Selector("doc", 100))
    small = Work(work.conn, dataclasses.replace(work.config, limits=Limits(file_size=20)))
    _, moved = gets(small, "kind:document")
    # DocDB gives no size with some files, so it may be known only when the file is here
    assert len(moved.done) + len(moved.skipped) == 2


def test_the_same_file_at_two_sites_is_related(work, docdb, indico):
    same = b"the same words at both sites"
    docdb.add(400, 1, "Same", "2026-12-01", topics=[3], files={"same.txt": same})
    indico.events[10]["contributions"].append(indico.talk(505, "Same talk", files=[
        indico.attachment(10, 3, 103, "copy.txt", same, "contributions/505/")]))
    fetch(work, work.config.site("dune"), Selector("doc", 400))
    fetch(work, work.config.site("bnl"), Selector("event", 10))
    gets(work, "same")
    rows = work.conn.execute("SELECT a.uri, b.uri FROM relation JOIN record a ON a.record_id = src JOIN record b "
                             "ON b.record_id = dst WHERE rel = 'same_file'").fetchall()
    assert {u.split("/", 1)[1] for r in rows for u in r} == {"doc/400", "event/10/contribution/505"}


# -- extraction -------------------------------------------------------------------------------


def test_extract_kinds(tmp_path):
    from pptx import Presentation
    deck = Presentation()
    for title, body in (("First", "alpha"), ("Second", "beta")):
        s = deck.slides.add_slide(deck.slide_layouts[1])
        s.shapes.title.text, s.placeholders[1].text = title, body
    s.notes_slide.notes_text_frame.text = "say gamma"
    deck.save(tmp_path / "deck.pptx")
    (tmp_path / "wrong.doc").write_bytes(pdf(["Portrait page"], 595, 842))
    (tmp_path / "page.html").write_text("<html><body><h1>Top</h1><p>para</p><h2>Sub</h2><p>more</p></body></html>")
    (tmp_path / "data.bin").write_bytes(bytes(range(256)))
    got = extract(tmp_path / "deck.pptx", sniff(tmp_path / "deck.pptx"))
    assert [(u.label, u.heading) for u in got.units] == [("slide 1", "First"), ("slide 2", "Second")]
    assert "beta" in got.units[1].body and "gamma" in got.units[1].body
    kind = sniff(tmp_path / "wrong.doc")
    assert kind == "application/pdf"  # by its content, not its name
    assert extract(tmp_path / "wrong.doc", kind).units[0].label == "page 1"
    html = extract(tmp_path / "page.html", sniff(tmp_path / "page.html"))
    assert [u.heading for u in html.units] == ["Top", "Sub"]
    assert extract(tmp_path / "data.bin", sniff(tmp_path / "data.bin")).units == []


def test_a_broken_file_is_an_error_of_its_own(tmp_path):
    (tmp_path / "bad.pdf").write_bytes(b"%PDF-1.4\nnot really")
    with pytest.raises(ExtractError):
        extract(tmp_path / "bad.pdf", "application/pdf")


def test_units():
    assert [u.label for u in pages("a\fb\f", "slide")] == ["slide 1", "slide 2"]
    assert [u.heading for u in sections("intro\n\n# A\n\nx\n\n## B\n\ny\n")] == [None, "A", "B"]
    assert plain("<p>a &amp; b<script>evil()</script><br>c</p>") == "a & b\nc"
    parts = chunks("word " * 1000, 300)
    assert all(len(p) <= 300 for p in parts) and " ".join(parts).split() == ["word"] * 1000


# -- meaning ------------------------------------------------------------------------------------


@pytest.fixture
def meaning(monkeypatch):
    made = []
    monkeypatch.setattr(vectors, "make_embedder", lambda s: made.append(Embedder(s)) or made[-1])
    return made


def with_embed(work, sqlite_vec=True, **settings) -> Work:
    return Work(work.conn, dataclasses.replace(work.config, sqlite_vec=sqlite_vec, embed=services(
        "embed", {"url": "http://localhost:1", "model": "fake", "trusted": True, **settings})))


@pytest.mark.parametrize("extension", [True, False])
def test_meaning(talk, meaning, extension):
    work = with_embed(talk, sqlite_vec=extension)
    fetch(work, work.config.site("dune"), Selector("topic", 1))
    done = vectors.embed(work)
    assert done.sent > 10 and not done.withheld
    assert (vectors.space(work.conn, work.config, "fake").table is not None) == extension
    found = search.search(work.conn, work.config, "earthing problems of electronics crates")
    assert found.by == ["words", "meaning"]
    only = search.search(work.conn, work.config, "earthing fault crates coherent", mode="meaning")
    assert only.hits[0].record.title == "Status of the crates"
    assert only.hits[0].passages[0].label == "slide 12"
    # a filter restricts the search itself: something is found however far it is
    far = search.search(work.conn, work.config, "earthing fault crates", "kind:document", mode="meaning", limit=5)
    assert {h.record.kind for h in far.hits} == {"document"} and len(far.hits) == 2
    # nothing is embedded twice, not even after a new index
    assert vectors.embed(work).sent == 0
    core.index(work.conn, work.config.site("bnl"), work.config, full=True)
    assert vectors.embed(work).sent == 0


def test_similar(talk, meaning):
    work = with_embed(talk)
    fetch(work, work.config.site("dune"), Selector("topic", 1))
    ids = files.of_records(work.conn, select(work.conn, work.config, "site:dune")[0])
    files.get(work, ids)
    files.read(work, ids)
    vectors.embed(work)
    uri = f"indico:{work.config.site('bnl').canonical}/event/10/contribution/504"
    mine = by_uri(work.conn, uri)
    near = search.similar(work.conn, work.config, mine)
    assert near.hits and not any("/event/10" in h.record.uri for h in near.hits)
    assert any("/event/10" in h.record.uri for h in search.similar(work.conn, work.config, mine, everything=True).hits)


def test_protected_text_is_not_sent_without_trust(work, meaning):
    fill(work)
    w = with_embed(work, trusted=False)
    done = vectors.embed(w)
    assert done.withheld and any("not trusted" in x for x in w.warnings)
    sent = " ".join(meaning[-1].sent)
    assert "Far detector overview" in sent  # the public one
    assert "TPC noise" not in sent and "Computing model" not in sent


def test_without_a_service(work):
    fill(work)
    assert search.search(work.conn, work.config, "noise").by == ["words"]
    with pytest.raises(IndiocdbError, match="no embedding service"):
        search.search(work.conn, work.config, "noise", mode="meaning")


def test_a_service_that_is_down_leaves_words(work, monkeypatch):
    fill(work)
    monkeypatch.setattr(vectors, "make_embedder", Embedder)
    w = with_embed(work)
    vectors.embed(w)

    class Down(Embedder):
        def __call__(self, texts):
            raise IndiocdbError("down")
    monkeypatch.setattr(vectors, "make_embedder", Down)
    found = search.search(w.conn, w.config, "noise")
    assert found.by == ["words"] and found.hits and any("down" in n for n in found.notes)


@pytest.mark.parametrize("way", ["_pdf_pymupdf", "_pdf_poppler"])
def test_both_ways_to_read_a_pdf(tmp_path, way):
    from indiocdb.text import extract as module
    (tmp_path / "x.pdf").write_bytes(pdf(SLIDES))
    bodies, landscape, picture, tool = getattr(module, way)(tmp_path / "x.pdf")
    assert landscape and tool and len(bodies) == 14
    unit = pages("\f".join(bodies) + "\f", "slide")[11]
    assert (unit.label, unit.heading) == ("slide 12", "Grounding")
    # what is read by OCR, had the page no text of its own
    assert "Grounding" in module._ocr(picture(11, tmp_path))
