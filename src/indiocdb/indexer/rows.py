# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""What the pure functions that read a dataset's JSON give: rows by name, not yet by number."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from ..query.dates import utc_iso


@dataclass(frozen=True)
class Context:
    """What reading a site's JSON depends on besides the JSON."""

    canonical: str
    base_url: str
    prefix: str
    #: The zone of times the site gives without one.
    site_zone: ZoneInfo
    #: The user's zone, in which days are told.
    zone: ZoneInfo


@dataclass(frozen=True)
class TaxonRow:
    kind: str
    native_id: str
    name: str
    parent: str | None = None  # native_id, of the same kind
    #: The parent is only known to be somewhere above: any other knowledge of it is better.
    guess: bool = False


@dataclass(frozen=True)
class PersonRow:
    key: str
    name: str
    role: str
    affiliation: str | None = None
    email_hash: str | None = None


@dataclass(frozen=True)
class FileRow:
    name: str
    url: str
    path: str | None = None
    version: int | None = None
    description: str | None = None
    is_main: bool = False
    media_type: str | None = None
    size: int | None = None
    md5: str | None = None
    modified_at: str | None = None


@dataclass
class RecordRow:
    uri: str
    kind: str
    native_id: str
    title: str
    url: str
    source_path: str
    depth: str = "full"
    parent: str | None = None  # a URI
    version: int | None = None
    doctype: str | None = None
    location: str | None = None
    start_at: str | None = None
    end_at: str | None = None
    first_day: str | None = None
    last_day: str | None = None
    all_day: bool = False
    created_at: str | None = None
    modified_at: str | None = None
    protected: bool | None = None
    taxa: list[tuple[str, str]] = field(default_factory=list)  # (kind, native_id)
    people: list[PersonRow] = field(default_factory=list)
    files: list[FileRow] = field(default_factory=list)
    relations: list[tuple[str, str]] = field(default_factory=list)  # (relation, URI); cited_by is cites reversed
    #: What the site says of it: the abstract or description, as plain text.
    abstract: str = ""
    note: str = ""  # a DocDB note: searched, but not minutes
    keywords: list[str] = field(default_factory=list)
    minutes: str = ""


# -- names ------------------------------------------------------------------------------------


def name_key(name: str) -> str:
    """A name as compared: case and accents folded, "Doe, Jane" as "Jane Doe", no punctuation."""
    if "," in name:
        last, _, first = name.partition(",")
        name = f"{first} {last}"
    folded = unicodedata.normalize("NFKD", name.casefold())
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W\d_]+", folded))


def display_name(name: str) -> str:
    """ "Doe, Jane" as "Jane Doe"."""
    last, comma, first = name.partition(",")
    return " ".join((f"{first} {last}" if comma else name).split())


# -- times --------------------------------------------------------------------------------------


def local_time(text: str, site_zone: ZoneInfo) -> str | None:
    """A time as a site writes it, in UTC; one without an offset is in the site's zone."""
    try:
        when = datetime.fromisoformat(text.strip())
    except (ValueError, AttributeError):
        return None
    return utc_iso(when if when.tzinfo else when.replace(tzinfo=site_zone))


def day(moment: str | None, zone: ZoneInfo) -> str | None:
    if not moment:
        return None
    return datetime.fromisoformat(moment).astimezone(zone).date().isoformat()


def midnight(day_text: str, zone: ZoneInfo) -> str:
    return utc_iso(datetime.combine(date.fromisoformat(day_text), time(), zone).astimezone(UTC))
