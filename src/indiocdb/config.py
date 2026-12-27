# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Settings and where things are (section 11)."""

from __future__ import annotations

import os
import re
import shlex
import socket
import sys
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
                 "ListEventsBy", "ListAllMeetings", "ListGroups", "DisplayMeeting", "ShowCalendar")
_SITE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _home(variable: str, *default: str) -> Path:
    base = os.environ.get(variable)
    return (Path(base) if base else Path.home().joinpath(*default)) / APP


def config_path() -> Path:
    given = os.environ.get("INDIOCDB_CONFIG")
    return Path(given).expanduser() if given else _home("XDG_CONFIG_HOME", ".config") / "config.toml"


def host_file(path: Path) -> Path:
    """The file beside the settings that is for this computer only, ``<host>.toml`` (as orgface has).

    The host is its short name, as ``hostname -s`` prints it, or ``$INDIOCDB_HOST``.
    """
    return path.with_name((os.environ.get("INDIOCDB_HOST") or socket.gethostname().partition(".")[0]) + ".toml")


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
class Peer:
    """Another indiocdb that has the same site: one ``[[site.NAME.peer]]``.  See ``peers``."""

    name: str
    #: Its dataset of the site: a path, or ``[user@]host:path``.
    path: str
    #: What it calls the site; empty: the same as here.
    site: str = ""
    #: What runs indiocdb there; None: found out from the dataset.
    command: str | None = None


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
    peers: tuple[Peer, ...] = ()

    @property
    def zone(self) -> ZoneInfo:
        return zone(self.timezone)

    @property
    def prefix(self) -> str:
        """The site's tree within its dataset, as the remotes name it."""
        return urlsplit(self.url).netloc.replace(":", "_")


@dataclass(frozen=True)
class Service:
    """A service with a model: one ``[[embed]]`` or ``[[summarize]]`` table.  See ``services``."""

    model: str
    #: The address of an OpenAI-compatible service, with or without ``/v1``.  None, for summaries only:
    #: the model is one that simonw's ``llm`` knows.
    url: str | None = None
    #: Which model this is, whatever the service calls it: vectors and summaries are kept by it.
    identity: str = ""
    api_key: str | None = field(default=None, repr=False)
    #: The pass(1) entry whose first line is the key.
    api_key_passname: str | None = None
    timeout: float = 120.0
    #: Whether it may be sent text that is protected at its site.
    trusted: bool = False
    # -- embed
    #: How many numbers a vector has; if given, other vectors are refused.
    dimensions: int | None = None
    #: Texts a request, and requests at once.
    batch: int = 32
    parallel: int = 1
    document_prefix: str = ""
    query_prefix: str = ""
    # -- summarize
    #: Longer texts are summarized in parts.
    context_tokens: int = 24_000
    #: Sent along with each request, such as ``temperature``.
    options: dict = field(default_factory=dict, hash=False)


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
    #: The services for each task, in the order to try.
    embed: tuple[Service, ...] = ()
    summarize: tuple[Service, ...] = ()
    #: The most characters of a chunk, and whether sqlite-vec may be used.
    chunk_chars: int = 1500
    sqlite_vec: bool = True
    #: The files the settings came from.
    files: tuple[Path, ...] = ()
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
    _known(where, table, {"backend", "url", "canonical", "timezone", "label", "dataset", "track", "peer"})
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
    peers: list[Peer] = []
    for p in table.get("peer", ()):
        _known(f"[[site.{name}.peer]]", p, set(Peer.__dataclass_fields__))
        if not all(isinstance(v, str) for v in p.values()) or not p.get("name") or not p.get("path"):
            raise IndiocdbError(f"[[site.{name}.peer]]: needs a name and a path")
        check_peer_name(p["name"])
        if any(q.name == p["name"] for q in peers):
            raise IndiocdbError(f"[[site.{name}.peer]]: two are named {p['name']}")
        peers.append(Peer(**p))
    dataset = Path(table["dataset"]).expanduser() if "dataset" in table else data / "sites" / name
    return SiteConfig(name=name, backend=table["backend"], url=url,
                      canonical=table.get("canonical") or urlsplit(url).netloc, dataset=dataset,
                      timezone=table.get("timezone", default_zone), label=table.get("label", name),
                      track=tuple(tracks), peers=tuple(peers))


def check_peer_name(name: str) -> str:
    if not _SITE_NAME.match(name) or name == "all" or name.endswith((".lock", ".")) or ".." in name:
        raise UsageError(f"{name!r} can't name a peer: use letters, digits, '.', '_' and '-', and not 'all'")
    return name


_SERVICE = {"model": str, "url": str, "identity": str, "api_key": str, "api_key_passname": str,
            "timeout": (int, float), "trusted": bool}
_SERVICES = {
    "embed": {**_SERVICE, "dimensions": int, "batch": int, "parallel": int, "document_prefix": str,
              "query_prefix": str},
    "summarize": {**_SERVICE, "context_tokens": int, "options": dict},
}


def services(task: str, tables: dict | list) -> tuple[Service, ...]:
    """The services of ``[[embed]]`` or ``[[summarize]]``; a single table counts as a list of one."""
    out = []
    for table in tables if isinstance(tables, list) else [tables]:
        where, known = f"[[{task}]]", _SERVICES[task]
        if not isinstance(table, dict):
            raise IndiocdbError(f"{where} must be a table")
        _known(where, table, set(known))
        for name, value in table.items():
            kind = known[name]
            if not isinstance(value, kind) or (isinstance(value, bool) and kind is not bool):
                raise IndiocdbError(f"{where}: {name} = {value!r} is not of the right kind")
            if isinstance(value, int | float) and kind is not bool and value <= 0:
                raise IndiocdbError(f"{where}: {name} must be more than 0")
        if not table.get("model"):
            raise IndiocdbError(f"{where}: needs a model")
        if "url" in table or task == "embed":
            parts = urlsplit(table.get("url", ""))
            if parts.scheme not in ("http", "https") or not parts.netloc:
                raise IndiocdbError(f"{where}: url must be the service's http(s) address")
        given = {"identity": table["model"], **table}
        if task == "embed" and "nomic" in f"{given['identity']} {given['model']}".lower():
            # what this model was trained with; orgface always sends these
            given = {"document_prefix": "search_document: ", "query_prefix": "search_query: ", **given}
        out.append(Service(**given))
    return tuple(out)


def _read(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (tomllib.TOMLDecodeError, OSError) as exc:
        raise IndiocdbError(f"{path}: {exc}") from None


def _over(under: dict, over: dict, whole: tuple[str, ...] = ()) -> dict:
    """Settings over others: table by table and key by key, but for those of ``whole`` and lists."""
    out = dict(under)
    for k, v in over.items():
        both = isinstance(v, dict) and isinstance(out.get(k), dict) and k not in whole
        out[k] = _over(out[k], v) if both else v
    return out


def load(path: Path | None = None) -> Config:
    """The settings: ``config.toml``, and over them those for this computer (``host_file``).

    The services of a task are taken from one of the files as a whole: a host's file lists those that host
    uses, rather than adding to another's.
    """
    path = path or config_path()
    data, cache = _home("XDG_DATA_HOME", ".local", "share"), _home("XDG_CACHE_HOME", ".cache")
    files = tuple(p for p in dict.fromkeys((path, host_file(path))) if p.exists())
    raw: dict = {}
    for p in files:
        found = _read(p)
        _known(str(p), found, {"timezone", "week_start", "site", "scopes", "embed", "summarize", "index", "people",
                               "limits", "web"})
        raw = _over(raw, found, tuple(_SERVICES))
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
    index = raw.get("index", {})
    _known("[index]", index, {"chunk_chars", "sqlite_vec"})
    auto = raw.get("people", {}).get("auto", "name")
    if auto not in ("name", "email", "off"):
        raise IndiocdbError("[people] auto is name, email or off")
    config = Config(path=path, data=data, cache=cache, timezone=zone_name, week_start=week_start, sites=sites,
                    scopes=dict(raw.get("scopes", {})), embed=services("embed", raw.get("embed", [])),
                    summarize=services("summarize", raw.get("summarize", [])),
                    chunk_chars=int(index.get("chunk_chars", 1500)), sqlite_vec=index.get("sqlite_vec") is not False,
                    files=files, people_auto=auto, limits=Limits(**limits),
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


def _filled(table: dict) -> dict:
    """Settings without tables that hold nothing."""
    out = {k: _filled(v) if isinstance(v, dict) else v for k, v in table.items()}
    return {k: v for k, v in out.items() if v != {}}


def _write(path: Path, doc) -> None:
    import tomlkit
    text = tomlkit.dumps(doc)
    if _filled(tomllib.loads(text)) != _filled(doc.unwrap()):  # rather than spoil a file that a person wrote
        raise IndiocdbError(f"{path} could not be changed safely: edit it by hand")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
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
    if name not in doc.get("site", {}):
        raise UsageError(f"{name} is not in {config.path} but in {host_file(config.path)}: remove it there")
    del doc["site"][name]
    _write(config.path, doc)
    here = host_file(config.path)  # what is left there would be a site without a URL
    if name in (doc := _edit(here)).get("site", {}):
        del doc["site"][name]
        _write(here, doc)
    return load(config.path)


def _set_here(config: Config, site: str, key: str, value) -> Config:
    """Set something of a site for this computer only: paths and peers seldom hold on another."""
    import tomlkit
    config.site(site)
    here = host_file(config.path)
    doc = _edit(here)
    sites = doc.setdefault("site", tomlkit.table(is_super_table=True))
    if site not in sites:
        sites[site] = tomlkit.table()
    sites[site][key] = value
    _write(here, doc)
    return load(config.path)


def set_dataset(config: Config, site: str, dataset: Path) -> Config:
    return _set_here(config, site, "dataset", str(dataset))


def set_peers(config: Config, site: str, peers: list[Peer]) -> Config:
    """Write all the peers of a site: the list in the host's file stands in place of that in ``config.toml``."""
    import tomlkit
    tables = tomlkit.aot()
    for p in peers:
        table = tomlkit.table()
        for k in ("name", "path", "site", "command"):
            if v := getattr(p, k):
                table.add(k, v)
        tables.append(table)
    return _set_here(config, site, "peer", tables if peers else tomlkit.array())


def own_command(config: Config) -> str:
    """A shell command that runs this very instance: its program, with its settings, index and cache."""
    program = Path(sys.executable).with_name(APP)
    run = [str(program)] if program.exists() else [sys.executable, "-m", APP]
    env = {"INDIOCDB_CONFIG": config.path.absolute(), "XDG_DATA_HOME": config.data.parent.absolute(),
           "XDG_CACHE_HOME": config.cache.parent.absolute()}
    if host := os.environ.get("INDIOCDB_HOST"):
        env["INDIOCDB_HOST"] = host
    return shlex.join(["env", *(f"{k}={v}" for k, v in env.items()), *run])
