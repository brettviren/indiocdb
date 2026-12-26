# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Texts as units (pages, slides, sections) and units as chunks (sections 6.1 and 6.2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from html.parser import HTMLParser

CHUNK_CHARS = 1500


@dataclass(frozen=True)
class Unit:
    kind: str  # page, slide, section, whole
    label: str
    body: str
    page: int | None = None
    anchor: str | None = None
    heading: str | None = None


# -- HTML -----------------------------------------------------------------------------

_BLOCKS = {"p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "pre",
           "blockquote", "section", "article", "hr", "dt", "dd"}
_SKIPPED = {"script", "style", "head", "template"}


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in _SKIPPED:
            self._skip += 1
        elif tag in _BLOCKS:
            self.out.append("\n- " if tag == "li" else "\n")
        elif tag in ("td", "th"):
            self.out.append(" ")

    def handle_endtag(self, tag):
        if tag in _SKIPPED:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCKS and tag != "br":
            self.out.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.out.append(data)


_MARKUP = re.compile(r"</?[a-zA-Z][^<>]*>|&(#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);")


def plain(text: str | None) -> str:
    """Text that may hold HTML, as plain text with its paragraphs."""
    text = text or ""
    if _MARKUP.search(text):
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = "".join(parser.out)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# -- units ------------------------------------------------------------------------------


def first_line(body: str, longest: int = 120) -> str | None:
    """A page's heading: its first short line, which for slides is usually the title."""
    for line in body.splitlines()[:8]:
        line = " ".join(line.split())
        if 3 <= len(line) <= longest and re.search(r"[^\W\d_]{2}", line):
            return line
    return None


def pages(text: str, kind: str = "page") -> list[Unit]:
    """Units of a text whose pages are separated by form feeds; empty pages are left out."""
    parts = text.split("\f")
    if len(parts) > 1 and not parts[-1].strip():
        parts.pop()
    out = []
    for number, body in enumerate(parts, 1):
        body = _tidy(body)
        if body:
            out.append(Unit(kind, f"{kind} {number}", body, page=number, heading=first_line(body)))
    return out


def _tidy(body: str) -> str:
    """Layout text without its margins and runs of blank lines (columns stay apart)."""
    lines = [re.sub(r" {3,}", "   ", line.strip()) for line in body.replace("\r", "").splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


def _slug(title: str) -> str:
    return re.sub(r"[\s_]+", "-", re.sub(r"[^\w\s-]", "", title.lower())).strip("-")


def sections(markdown: str) -> list[Unit]:
    """Units of a Markdown text: a section for each heading, and what comes before the first."""
    out: list[Unit] = []
    heading: str | None = None
    lines: list[str] = []
    fenced = False

    def close() -> None:
        body = "\n".join(lines).strip()
        if body or heading:
            label = heading or "start"
            out.append(Unit("section", label[:80], body or heading or "", anchor=_slug(label) if heading else None,
                            heading=heading))

    for line in markdown.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        m = None if fenced else _HEADING.match(line)
        if m:
            close()
            heading, lines = m[2], []
        else:
            lines.append(line)
    close()
    if len(out) == 1 and out[0].heading is None:
        return [whole(out[0].body)]
    return out


def whole(body: str, label: str = "text") -> Unit:
    return Unit("whole", label, body.strip())


# -- chunks -------------------------------------------------------------------------------


def _split(text: str, size: int) -> list[str]:
    """A paragraph too long for a chunk: at sentences, else at words, else anywhere."""
    out, current = [], ""
    for piece in re.split(r"(?<=[.!?;:])\s+|\n", text):
        while len(piece) > size:
            cut = piece.rfind(" ", size // 2, size)
            cut = cut if cut > 0 else size
            if current:
                out.append(current)
                current = ""
            out.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        if current and len(current) + len(piece) + 1 > size:
            out.append(current)
            current = piece
        else:
            current = f"{current} {piece}".strip()
    if current:
        out.append(current)
    return out


def chunks(body: str, size: int = CHUNK_CHARS) -> list[str]:
    """A unit's body in pieces of at most about ``size`` characters, split at paragraphs, then sentences."""
    if len(body) <= size:
        return [body]
    out, current = [], ""
    for paragraph in re.split(r"\n\s*\n", body):
        paragraph = paragraph.strip()
        for piece in _split(paragraph, size) if len(paragraph) > size else [paragraph]:
            if not piece:
                continue
            if current and len(current) + len(piece) + 2 > size:
                out.append(current)
                current = piece
            else:
                current = f"{current}\n\n{piece}" if current else piece
    if current:
        out.append(current)
    return out
