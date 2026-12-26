# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Selectors: what to ask of a site, in its own terms (section 4.1)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import UsageError

#: Kinds of selector by backend, and whether each takes a number.
KINDS = {
    "docdb": {"doc": True, "topic": True, "event": True, "eventgroup": True, "author": True, "type": True,
              "changed": False, "calendar": False, "authors": False},
    "indico": {"event": True, "category": True},
}
#: The taxon each kind of selector stands for.
TAXON = {"topic": "topic", "category": "category", "eventgroup": "eventgroup", "type": "doctype"}
#: Kinds that a name may be given for, in place of a number.
NAMED = {*TAXON, "author"}


@dataclass(frozen=True)
class Selector:
    kind: str
    number: int | None = None
    #: A name still to be looked up, in place of a number.
    name: str | None = None

    def __str__(self) -> str:
        if self.number is not None:
            return f"{self.kind}:{self.number}"
        return f'{self.kind}:"{self.name}"' if self.name else self.kind


_SELECTOR = re.compile(r'^([a-z]+)(?::(?:(\d+)|"([^"]+)"|(.+)))?$')


def parse(text: str, backend: str) -> Selector:
    """A selector as written; page URLs are for the backend's ``from_url``."""
    m = _SELECTOR.match(text.strip())
    kinds = KINDS[backend]
    if not m or m[1] not in kinds:
        raise UsageError(f"{text!r} is not a selector of a {backend} site; use a page's URL or one of "
                         + ", ".join(f"{k}:N" if n else k for k, n in kinds.items()))
    kind, number, name = m[1], m[2], m[3] or m[4]
    if not kinds[kind]:
        if number or name:
            raise UsageError(f"{kind} takes no value")
        return Selector(kind)
    if number:
        return Selector(kind, int(number))
    if not name:
        raise UsageError(f"{kind} needs a number" + (f' or a name, such as {kind}:"NAME"' if kind in NAMED else ""))
    if kind not in NAMED:
        raise UsageError(f"{kind}:{name}: only a number will do")
    return Selector(kind, name=name)
