# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Things the tests make: PDF files, a fake embedder, a filled catalog."""

import hashlib
import math
import re
from datetime import date

from indiocdb.fetch import fetch
from indiocdb.selector import Selector

DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))


def pdf(pages: list[str], width: int = 960, height: int = 540) -> bytes:
    """A PDF file with a line of text per line of each page; landscape like slides."""
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>",
               f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(f'{4 + 2 * i} 0 R' for i in range(len(pages)))}] "
               f">>".encode(), b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    for i, text in enumerate(pages):
        lines = " ".join(f"({re.sub(r'[()]', '', x)}) Tj T*" for x in text.splitlines())
        stream = f"BT /F1 24 Tf 30 TL 50 {height - 60} Td {lines} ET".encode("latin-1")
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Contents {5 + 2 * i} 0 R "
                       "/Resources << /Font << /F1 3 0 R >> >> >>".encode())
        objects.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream))
    out, at = b"%PDF-1.4\n", []
    for n, o in enumerate(objects, 1):
        at.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (n, o)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(at) + 1) + b"".join(b"%010d 00000 n \n" % x for x in at)
    return out + b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(at) + 1, xref)


class Embedder:
    """Vectors from words: texts with words in common are near.  Words of one group count as the same."""

    SAME = {"grounding": "earth", "earthing": "earth", "amplifier": "electronics", "preamp": "electronics"}

    def __init__(self, settings: dict) -> None:
        self.settings, self.identity = settings, settings.get("identity") or settings["model"]
        self.document_prefix, self.query_prefix = settings.get("document_prefix", ""), settings.get("query_prefix", "")
        self.trusted, self.local, self.batch = settings.get("trusted") is True, True, 4
        self.sent: list[str] = []

    def __call__(self, texts):
        self.sent += texts
        return [self.vector(t) for t in texts]

    def vector(self, text: str) -> list[float]:
        v = [0.01] * 64
        for w in re.findall(r"[a-z]{3,}", text.lower()):
            v[hashlib.md5(self.SAME.get(w, w).encode()).digest()[0] % 64] += 1
        size = math.sqrt(sum(x * x for x in v))
        return [x / size for x in v]


def fill(work) -> None:
    """Metadata of everything on the two fake sites."""
    dune, bnl = work.config.site("dune"), work.config.site("bnl")
    for s in ("topic:1", "topic:3", "calendar"):
        fetch(work, dune, _selector(s))
    fetch(work, bnl, Selector("category", 7), DECEMBER)


def _selector(text: str) -> Selector:
    kind, _, number = text.partition(":")
    return Selector(kind, int(number)) if number else Selector(kind)
