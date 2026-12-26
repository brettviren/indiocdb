# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Settings and where things are (section 11)."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import IndiocdbError, UsageError
from .query.dates import WEEKDAYS

APP = "indiocdb"
BACKENDS = ("docdb", "indico")
#: Scripts of a DocDB site: a URL naming one is of such a site.
DOCDB_SCRIPTS = ("DocumentDatabase", "ShowDocument", "RetrieveFile", "ListBy", "Search", "ListTopics", "ListAuthors",
                 "ListEventsBy", "ListAllMeetings", "DisplayMeeting", "ShowCalendar")
_SITE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _home(variable: str, *default: str) -> Path:
    base = os.environ.get(variable)
    return (Path(base) if base else Path.home().joinpath(*default)) / APP


def config_path() -> Path:
    given = os.environ.get("INDIOCDB_CONFIG")
    return Path(given).expanduser() if given else _home("XDG_CONFIG_HOME", ".config") / "config.toml"


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise IndiocdbError(f"no time zone {name!r}") from None


def local_zone_name() -> str:
    """The name of this computer's time zone, as far as it can be told."""
    if name := os.environ.get("TZ", "").lstrip(":"):
        return name
    try:
        return str(Path("/etc/localtime").resolve()).split("zoneinfo/", 1)[1]
    except (IndexError, OSError):
        return "UTC"


@dataclass(frozen=True)
class Track:
    """A selector ``refresh`` asks again (section 4.4)."""

    selector: str
    window: str | None = None
    depth: str = "full"
    files: bool = False
    text: bool = False
    embed: bool = False
    summarize: bool = False


@dataclass(frozen=True)
class SiteConfig:
    name: str
    backend: str
    url: str
    canonical: str
    dataset: Path
    timezone: str
    label: str
    track: tuple[Track, ...] = ()

    @property
    def zone(self) -> ZoneInfo:
        return zone(self.timezone)

    @property
    def prefix(self) -> str:
        """The site's tree within its dataset, as the remotes name it."""
        return urlsplit(self.url).netloc.replace(":", "_")


@dataclass(frozen=True)
class Limits:
    confirm_requests: int = 500
    file_size: int | None = 200 * 1024**2
    summary_tokens: int = 200_000


@dataclass(frozen=True)
class Config:
    path: Path
    data: Path
    cache: Path
    timezone: str = "UTC"
    week_start: str = "monday"
    sites: dict[str, SiteConfig] = field(default_factory=dict)
    scopes: dict[str, str] = field(default_factory=dict)
    embed: dict = field(default_factory=dict)
    llm: dict = field(default_factory=dict)
    people_auto: str = "name"
    limits: Limits = Limits()
    #: Where the web UI listens, on 127.0.0.1.
    port: int = 8765

    @property
    def zone(self) -> ZoneInfo:
        return zone(self.timezone)

    @property
    def database(self) -> Path:
        return self.data / "indiocdb.sqlite"

    @property
    def vectors(self) -> Path:
        return self.cache / "vectors.sqlite"

    def today(self) -> date:
        return datetime.now(self.zone).date()

    def site(self, name: str) -> SiteConfig:
        try:
            return self.sites[name]
        except KeyError:
            known = ", ".join(self.sites) or "none; see 'indiocdb site add'"
            raise UsageError(f"no site {name!r} (configured: {known})") from None


_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?$", re.IGNORECASE)


def parse_size(text: str | int | None) -> int | None:
    if text is None or isinstance(text, int):
        return text
    m = _SIZE.match(str(text).strip())
    if not m:
        raise UsageError(f"{text!r} is not a size; try 200M")
    return int(float(m[1]) * 1024 ** " kmgt".index(m[2].lower() or " "))


def _known(where: str, table: dict, allowed: set[str]) -> None:
    if unknown := sorted(set(table) - allowed):
        raise IndiocdbError(f"{where}: unknown setting {', '.join(unknown)}")


def _site(name: str, table: dict, data: Path, default_zone: str) -> SiteConfig:
    where = f"[site.{name}]"
    _known(where, table, {"backend", "url", "canonical", "timezone", "label", "dataset", "track"})
    if not _SITE_NAME.match(name):
        raise IndiocdbError(f"{where}: a site's name is letters, digits, '.', '_' and '-'")
    url = str(table.get("url", "")).rstrip("/")
    if urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).netloc:
        raise IndiocdbError(f"{where}: url must be the site's http(s) address")
    if table.get("backend") not in BACKENDS:
        raise IndiocdbError(f"{where}: backend must be one of {', '.join(BACKENDS)}")
    tracks = []
    for t in table.get("track", ()):
        _known(f"[[site.{name}.track]]", t, set(Track.__dataclass_fields__))
        if "selector" not in t:
            raise IndiocdbError(f"[[site.{name}.track]]: needs a selector")
        if t.get("depth", "full") not in ("list", "full"):
            raise IndiocdbError(f"[[site.{name}.track]]: depth is list or full")
        tracks.append(Track(**t))
    dataset = Path(table["dataset"]).expanduser() if "dataset" in table else data / "sites" / name
    return SiteConfig(name=name, backend=table["backend"], url=url,
                      canonical=table.get("canonical") or urlsplit(url).netloc, dataset=dataset,
                      timezone=table.get("timezone", default_zone), label=table.get("label", name),
                      track=tuple(tracks))


def load(path: Path | None = None) -> Config:
    path = path or config_path()
    data, cache = _home("XDG_DATA_HOME", ".local", "share"), _home("XDG_CACHE_HOME", ".cache")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise IndiocdbError(f"{path}: {exc}") from None
    _known(str(path), raw, {"timezone", "week_start", "site", "scopes", "embed", "llm", "people", "limits", "web"})
    zone_name = raw.get("timezone") or local_zone_name()
    week_start = str(raw.get("week_start", "monday")).lower()
    if week_start not in WEEKDAYS:
        raise IndiocdbError(f"{path}: week_start must be a day of the week")
    sites = {n: _site(n, t, data, zone_name) for n, t in raw.get("site", {}).items()}
    by_canonical: dict[str, str] = {}
    for s in sites.values():
        if other := by_canonical.get(s.canonical):
            raise IndiocdbError(f"sites {other} and {s.name} are both {s.canonical}: give one another 'canonical'")
        by_canonical[s.canonical] = s.name
    limits = raw.get("limits", {})
    _known("[limits]", limits, set(Limits.__dataclass_fields__))
    if "file_size" in limits:
        limits = {**limits, "file_size": parse_size(limits["file_size"])}
    auto = raw.get("people", {}).get("auto", "name")
    if auto not in ("name", "email", "off"):
        raise IndiocdbError("[people] auto is name, email or off")
    config = Config(path=path, data=data, cache=cache, timezone=zone_name, week_start=week_start, sites=sites,
                    scopes=dict(raw.get("scopes", {})), embed=dict(raw.get("embed", {})),
                    llm=dict(raw.get("llm", {})), people_auto=auto, limits=Limits(**limits),
                    port=int(raw.get("web", {}).get("port", 8765)))
    config.zone  # noqa: B018 - complain now, not in the middle of something
    for s in sites.values():
        s.zone  # noqa: B018
    return config


# -- changing the file ----------------------------------------------------------------


def detect_backend(url: str) -> str | None:
    """The kind of site a URL is of, told from the URL alone."""
    parts = urlsplit(url)
    if "/cgi-bin/" in parts.path + "/" or parts.path.rstrip("/").rsplit("/", 1)[-1] in DOCDB_SCRIPTS:
        return "docdb"
    if "indico" in parts.netloc.lower() or re.search(r"/(event|category)/\d+", parts.path):
        return "indico"
    return "docdb" if "docdb" in url.lower() else None


def _edit(path: Path):
    import tomlkit
    return tomlkit.parse(path.read_text(encoding="utf-8")) if path.exists() else tomlkit.document()


def _write(path: Path, doc) -> None:
    import tomlkit
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(tomlkit.dumps(doc), encoding="utf-8")
    temporary.replace(path.resolve())


def add_site(config: Config, name: str, settings: dict) -> Config:
    """Write a site into the configuration file, if the result makes sense."""
    import tomlkit
    if name in config.sites:
        raise UsageError(f"there is a site {name} already")
    new = _site(name, settings, config.data, config.timezone)
    for s in config.sites.values():
        if s.canonical == new.canonical:
            raise UsageError(f"{s.name} is {s.canonical} already; give --canonical if this is another site there")
    doc = _edit(config.path)
    sites = doc.setdefault("site", tomlkit.table(is_super_table=True))
    table = tomlkit.table()
    for k, v in settings.items():
        table.add(k, v)
    sites[name] = table
    _write(config.path, doc)
    return load(config.path)


def remove_site(config: Config, name: str) -> Config:
    config.site(name)
    doc = _edit(config.path)
    del doc["site"][name]
    _write(config.path, doc)
    return load(config.path)
