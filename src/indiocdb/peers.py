# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Peers: other indiocdb instances with the same site, and what is shared with them (section 4.7).

A peer is named by where its dataset of the site is.  Datasets are shared by git and git-annex, each being a
git remote of the other.  The rest (``exchange``) goes through the ``indiocdb`` at the other end, which is run
there, by ssh if it is on another computer, as ``indiocdb peer-serve``: it answers requests, a line of JSON
each, on its standard input and output.  So only this end needs to reach the other.

What is done at either end is a method of ``End``.  This end calls it, and the other is asked to.
"""

from __future__ import annotations

import contextlib
import getpass
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from . import IndiocdbError, UsageError, __version__, config, db, exchange, files, vectors
from . import fetch as fetching
from .backends import annex, base, merging
from .config import Peer, SiteConfig
from .db import batches
from .work import Work

#: Changes when the two ends could no longer understand each other.
PROTOCOL = 1
_LOCAL = ("localhost", "127.0.0.1")
#: Parts of a path that say nothing of whose it is.
_COMMON = {"sites", "indiocdb", "share", "data", ".local", "annexes", "datasets"}


# -- where a peer is ---------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    """A dataset somewhere: ``path``, or ``[user@]host:path``."""

    path: str
    host: str | None = None

    @classmethod
    def parse(cls, text: str) -> Place:
        before, colon, after = text.partition(":")
        if colon and "/" not in before:  # as scp tells them apart
            if not re.match(r"^([A-Za-z0-9_][\w.-]*@)?[A-Za-z0-9][\w.-]*$", before) or not after:
                raise UsageError(f"{text!r} is not a place: give a path, or [user@]host:path")
            return cls(after, before)
        if not text:
            raise UsageError("give the path of the peer's dataset")
        return cls(str(Path(text).expanduser().absolute()))

    def __str__(self) -> str:
        return f"{self.host}:{self.path}" if self.host else self.path

    @property
    def machine(self) -> str:
        return (self.host or "").rpartition("@")[2]

    def name(self, site: str) -> str:
        """What to call a peer there: its computer, or the account on this one, or a telling part of its path."""
        if self.host:
            user = self.host.rpartition("@")[0]
            return user if user and self.machine in _LOCAL else self.machine.partition(".")[0]
        parts = [p for p in Path(self.path).parts[1:] if p != site and p not in _COMMON]
        return re.sub(r"[^A-Za-z0-9._-]", "-", parts[-1]).strip(".-") if parts else ""


def _shell_path(path: str) -> str:
    """A path as a word of a shell script, the home directory being that of whoever runs it."""
    if path == "~" or path.startswith("~/"):
        return '"$HOME"' + shlex.quote(path[1:])
    return shlex.quote(path)


# -- the other end, from here --------------------------------------------------------------


class Session:
    """The indiocdb at a peer, asked to do things."""

    def __init__(self, place: Place, command: str | None = None, batch: bool = False) -> None:
        self.place = place
        if command is None:  # the dataset tells whose it is (see annex.sign)
            script = (f'PATH="$PATH:$HOME/.local/bin"; c=$(cd && git -C {_shell_path(place.path)} config --local --get '
                      'indiocdb.command 2>/dev/null); eval "exec ${c:-indiocdb} peer-serve"')
        else:
            script = f"exec {command} peer-serve"
        if place.host:  # sh, since the login shell may be another
            ssh = ["ssh", "-o", "ConnectTimeout=10", *(["-o", "BatchMode=yes"] if batch else [])]
            argv = [*ssh, "--", place.host, f"sh -c {shlex.quote(script)}"]
        else:
            argv = ["sh", "-c", script]
        self._said = tempfile.TemporaryFile()  # noqa: SIM115 - closed with the session
        try:
            self._process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._said)
        except OSError as exc:
            raise IndiocdbError(f"{place}: {exc}") from None
        try:
            self.version = self._greeting()
        except BaseException:
            self.close()
            raise

    def _greeting(self) -> str:
        for _ in range(100):  # a login may print something first
            line = self._process.stdout.readline()
            if not line:
                break
            with contextlib.suppress(ValueError, TypeError, KeyError):
                hello = json.loads(line)
                version, protocol = hello["indiocdb"], hello["protocol"]
                if protocol != PROTOCOL:
                    raise IndiocdbError(f"{self.place}: indiocdb is {version} there and {__version__} here, and they "
                                        "don't understand each other: update the older one")
                return version
        why = self._why()
        hint = ""
        if "peer-serve" in why or "not found" in why:
            hint = " (it needs indiocdb 0.2.0 or later there; --remote-command says how to run it)"
        raise IndiocdbError(f"{self.place}: indiocdb doesn't answer: {why or 'it said nothing'}{hint}")

    def _why(self) -> str:
        with contextlib.suppress(subprocess.TimeoutExpired):
            self._process.wait(5)
        self._said.seek(0)
        lines = self._said.read().decode(errors="replace").strip().splitlines()
        return lines[-1] if lines else ""

    def call(self, work: Work, do: str, **args):
        try:
            self._process.stdin.write(json.dumps({"do": do, **args}).encode() + b"\n")
            self._process.stdin.flush()
            line = self._process.stdout.readline()
            answer = json.loads(line) if line else None
        except (OSError, ValueError):
            answer = None
        if not isinstance(answer, dict):
            raise IndiocdbError(f"{self.place}: the connection was lost: {self._why() or 'no reason given'}")
        for w in answer.get("warnings", ()):
            work.warn(f"{self.place}: {w}")
        if "error" in answer:
            raise IndiocdbError(f"{self.place}: {answer['error']}")
        return answer.get("ok")

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self._process.stdin.close()
        try:
            self._process.wait(10)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._process.stdout.close()
        self._said.close()

    def kill(self) -> None:
        self._process.kill()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# -- what is done at an end ------------------------------------------------------------------


class End:
    """An instance, doing what either end has to.  Arguments and answers are what JSON can hold."""

    def __init__(self, work: Work) -> None:
        self.work = work

    def _site(self, name: str) -> SiteConfig:
        return self.work.config.site(name)

    def look(self, site: str, canonical: str) -> dict:
        """Who this is, and what there is of a site; changes nothing."""
        mine = self.work.config.sites.get(site)
        other = next((s.name for s in self.work.config.sites.values() if s.canonical == canonical), None)
        return {"instance": db.setting(self.work.conn, "instance", lambda: str(uuid4())), "version": __version__,
                "site": self._describe(mine) if mine else None, "named": other,
                "shell": shutil.which("git-annex-shell")}

    @staticmethod
    def _describe(s: SiteConfig) -> dict:
        out = {"backend": s.backend, "url": s.url, "canonical": s.canonical, "prefix": s.prefix,
               "timezone": s.timezone, "label": s.label, "dataset": str(s.dataset.absolute()), "uuid": None,
               "branch": None, "head": None}
        if annex.is_dataset(s.dataset):
            out |= {"uuid": annex.run(s.dataset, "config", "--get", "annex.uuid").strip(),
                    "branch": annex.branch(s.dataset), "head": annex.head(s.dataset)}
        return out

    def setup(self, site: str, like: dict, path: str) -> dict:
        """Have a site, as the peer has it, with its dataset at a path."""
        # a path of another computer is relative to the home directory, as for scp
        top = Path.home() / Path(path).expanduser()
        mine = self.work.config.sites.get(site)
        if mine and mine.dataset.expanduser().resolve() != top.resolve():
            raise IndiocdbError(f"the dataset of {site} is {mine.dataset}, not {top}: give that path")
        annex.ensure(top, site)
        if not mine:
            settings = {k: like[k] for k in ("backend", "url", "canonical", "timezone", "label")}
            settings["url"] = base.normalize(settings["backend"], settings["url"])
            self.work.config = config.add_site(self.work.config, site, settings)
            self.work.config = config.set_dataset(self.work.config, site, top)
        annex.sign(top, config.own_command(self.work.config))
        return self._describe(self._site(site))

    def meet(self, site: str, name: str, path: str, peer_site: str, instance: str, uuid: str) -> str | None:
        """Take the one who asks as a peer too, if it can be reached from here; else say why not."""
        s, place = self._site(site), Place.parse(path)
        timer = None
        try:
            with Session(place, batch=True) as there:
                timer = threading.Timer(30, there.kill)
                timer.start()
                found = there.call(self.work, "look", site=peer_site, canonical=s.canonical)
            if found["instance"] != instance:
                return f"{place} is another indiocdb, seen from there"
            annex.add_remote(s.dataset, name, str(place), uuid, found["shell"] if place.host else None)
            self._remember(s, Peer(name, str(place), peer_site if peer_site != site else ""))
        except IndiocdbError as exc:
            return str(exc)
        finally:
            if timer:
                timer.cancel()
        return None

    def _remember(self, s: SiteConfig, peer: Peer) -> None:
        others = [p for p in s.peers if p.name != peer.name]
        self.work.config = config.set_peers(self.work.config, s.name, [*others, peer])

    def merge(self, site: str, name: str, branch: str | None) -> dict:
        """Merge what was brought of a peer's dataset (its branches ``refs/remotes/NAME/…``), and index it."""
        s = self._site(site)
        config.check_peer_name(name)
        with annex.lock(s.dataset, s.name):
            annex.run(s.dataset, "annex", "merge", "-q")
            for told in annex.join_specials(s.dataset, s.backend, s.url):
                self.work.warn(f"{s.name}: {told}")
            if branch:
                self.work.say(f"{s.name}: merging")
                merging.merge(s.dataset, f"refs/remotes/{name}/{branch}", s.prefix, base.make(s).pages,
                              f"indiocdb: merge {name}")
            stats = fetching._index(self.work, s)
        return {"records": stats.records, "new": stats.new}

    def offer(self, site: str) -> dict:
        return exchange.offer(self.work, self._site(site))

    def want(self, site: str, offered: dict) -> dict:
        return exchange.want(self.work, self._site(site), offered)

    def export(self, site: str, wanted: dict) -> dict:
        return exchange.export(self.work, self._site(site), wanted)

    def take(self, site: str, bundle: dict) -> dict:
        return exchange.take(self.work, self._site(site), bundle)

    def link(self) -> int:
        return vectors.link(self.work)

    def refresh(self, site: str) -> int:
        return files.refresh_site(self.work.conn, site)


#: What a peer may ask for.
ASKED = ("look", "setup", "meet", "merge", "offer", "want", "export", "take", "link", "refresh")


def serve() -> None:
    """Do what the peer at the other end of standard input asks, until it goes."""
    # nothing that is run from here may read the requests, or write among the answers
    asked, told = os.fdopen(os.dup(0), "rb"), os.fdopen(os.dup(1), "wb")
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(2, 1)
    # a command run by ssh finds less than one typed at a login
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", os.defpath), str(Path(sys.executable).parent),
                                          str(Path.home() / ".local" / "bin")])

    def tell(answer: dict) -> None:
        told.write(json.dumps(answer).encode() + b"\n")
        told.flush()

    settings = config.load()
    with contextlib.closing(db.connect(settings.database)) as conn:
        end = End(Work(conn, settings))
        tell({"indiocdb": __version__, "protocol": PROTOCOL})
        for line in asked:
            end.work.warnings = []
            try:
                request = json.loads(line)
                do = request.pop("do")
                if do not in ASKED:
                    raise IndiocdbError(f"indiocdb {__version__} knows no request {do!r}")
                answer = {"ok": getattr(end, do)(**request)}
            except IndiocdbError as exc:
                answer = {"error": str(exc)}
            except Exception as exc:  # noqa: BLE001 - the other end is to hear of it
                answer = {"error": f"{type(exc).__name__}: {exc}"}
            tell({**answer, "warnings": end.work.warnings})


# -- sharing ----------------------------------------------------------------------------------


@dataclass
class Shared:
    """What went one way between this instance and a peer."""

    peer: str
    site: str
    verb: str
    records: int = 0
    new: int = 0
    texts: int = 0
    summaries: int = 0
    vectors: int = 0
    #: Files whose content was copied; None if that was not asked for.
    files: int | None = None

    def __str__(self) -> str:
        def n(count: int, one: str, many: str = "") -> str:
            return f"{count} {one if count == 1 else many or one + 's'}"
        parts = [f"{n(self.records, 'record')} ({self.new} new)", n(self.texts, "text"),
                 n(self.summaries, "summary", "summaries"), n(self.vectors, "vector")]
        if self.files is not None:
            parts.append(n(self.files, "file"))
        return f"{self.peer} {self.site}: {self.verb} {', '.join(parts)}"


@dataclass
class Added:
    peer: Peer
    #: Why the peer can't reach this instance, if it can't.
    one_way: str | None
    shared: list[Shared] = field(default_factory=list)


def _own_name(place: Place, site: SiteConfig) -> str:
    """What the peer is to call this instance."""
    if not place.host:
        return Place(str(site.dataset.absolute())).name(site.name) or "peer"
    if place.machine in _LOCAL:
        return getpass.getuser()
    return config.host_file(Path("x")).stem


def _own_place(place: Place, site: SiteConfig) -> str:
    """Where the peer is to find this instance's dataset, as well as can be guessed."""
    path = str(site.dataset.absolute())
    if not place.host:
        return path
    return f"{getpass.getuser()}@{'localhost' if place.machine in _LOCAL else socket.gethostname()}:{path}"


def _match(place: Place, name: str, info: dict, site: SiteConfig, own: str) -> dict:
    """See that what is at the other end can be a peer for this site; what it has of it."""
    if info["instance"] == own:
        raise IndiocdbError(f"{place} leads to this same indiocdb: if another one has that dataset, run 'indiocdb "
                            "index' there once so that it is known, or give --remote-command")
    there = info["site"]
    if there is None:
        if info["named"]:
            raise IndiocdbError(f"{place}: the site is named {info['named']} there: give --remote-site {info['named']}")
        return {}
    for k in ("backend", "canonical", "prefix"):
        if there[k] != getattr(site, k):
            raise IndiocdbError(f"{place}: its site {name} is {there['canonical']} ({there['backend']}), not "
                                f"{site.canonical} ({site.backend})")
    return there


def add(work: Work, site_name: str, path: str, remote_site: str | None = None, name: str | None = None,
        command: str | None = None, back: str | None = None) -> Added:
    """Make another instance a peer for a site, set up both ends, and share what each has.

    It may be done again, to finish what was interrupted.
    """
    near = End(work)
    site, place, there_name = work.config.site(site_name), Place.parse(path), remote_site or site_name
    name = config.check_peer_name(name or place.name(site.name) or place.name(""))
    if any(p.name == name and p.path != str(place) and Place.parse(p.path).host != place.host for p in site.peers):
        raise UsageError(f"{site_name} has a peer {name} already: give this one another --name")
    if not place.host and Path(place.path).resolve() == site.dataset.resolve():
        raise UsageError(f"{place} is the dataset of {site_name} here: give that of the other indiocdb")
    with Session(place, command) as far:
        own = near.look(site_name, site.canonical)["instance"]
        info = far.call(work, "look", site=there_name, canonical=site.canonical)
        _match(place, there_name, info, site, own)
        annex.ensure(site.dataset, site.name)
        here = near._describe(site)
        annex.sign(site.dataset, config.own_command(work.config))
        there = far.call(work, "setup", site=there_name, like=here, path=place.path)
        place = Place(there["dataset"], place.host)
        annex.add_remote(site.dataset, name, str(place), there["uuid"], info["shell"] if place.host else None)
        peer = Peer(name, str(place), there_name if there_name != site_name else "", command)
        near._remember(site, peer)
        one_way = far.call(work, "meet", site=there_name, name=_own_name(place, site),
                           path=back or _own_place(place, site), peer_site=site_name, instance=own, uuid=here["uuid"])
        out = Added(peer, one_way)
        site = work.config.site(site_name)
        out.shared = [_pull(work, site, peer, far, False), _push(work, site, peer, far, False)]
    return out


def remove(work: Work, name: str, site_name: str | None = None) -> list[str]:
    """Forget a peer here; it is not told.  The sites it was a peer for."""
    out = []
    for site, peer in chosen(work, [name], site_name):
        work.config = config.set_peers(work.config, site.name, [p for p in site.peers if p != peer])
        if annex.run(site.dataset, "config", "--get", f"remote.{name}.url", check=False).strip() == peer.path:
            annex.run(site.dataset, "remote", "remove", name)
        out.append(site.name)
    return out


def chosen(work: Work, names: Iterable[str], site_name: str | None = None) -> list[tuple[SiteConfig, Peer]]:
    """The pairs that names of peers stand for, ``all`` (or none) being every one."""
    names = set(names) or {"all"}
    sites = [work.config.site(site_name)] if site_name else list(work.config.sites.values())
    pairs = [(s, p) for s in sites for p in s.peers]
    if unknown := sorted(names - {"all"} - {p.name for _, p in pairs}):
        known = ", ".join(sorted({p.name for _, p in pairs})) or "none; see 'indiocdb peer add'"
        raise UsageError(f"no peer {', '.join(unknown)} (there are: {known})")
    return [(s, p) for s, p in pairs if "all" in names or p.name in names]


def share(work: Work, site: SiteConfig, peer: Peer, pull: bool, push: bool, content: bool = False) -> list[Shared]:
    """Bring what a peer has here, take there what is here, or do both in that order."""
    annex.ensure(site.dataset, site.name)
    out = []
    with Session(Place.parse(peer.path), peer.command) as far:
        if pull:
            out.append(_pull(work, site, peer, far, content))
        if push:
            out.append(_push(work, site, peer, far, content))
    return out


def _there(work: Work, site: SiteConfig, peer: Peer, far: Session) -> dict:
    info = far.call(work, "look", site=peer.site or site.name, canonical=site.canonical)
    own = End(work).look(site.name, site.canonical)["instance"]
    there = _match(far.place, peer.site or site.name, info, site, own)
    if not there or not there["uuid"] or there["dataset"] != Place.parse(peer.path).path:
        raise IndiocdbError(f"{peer.path} is no longer the dataset of {peer.site or site.name} there: "
                            "see 'indiocdb peer add'")
    annex.add_remote(site.dataset, peer.name, peer.path, there["uuid"], info["shell"] if far.place.host else None)
    return there


def _pull(work: Work, site: SiteConfig, peer: Peer, far: Session, content: bool) -> Shared:
    near, theirs = End(work), peer.site or site.name
    there = _there(work, site, peer, far)
    out = Shared(peer.name, site.name, "pulled")
    work.say(f"{peer.name}: asking what there is of {site.name}")
    offered = far.call(work, "offer", site=theirs)  # before the dataset, so that it has all that is offered
    work.say(f"{peer.name}: fetching the dataset of {site.name}")
    annex.run(site.dataset, "fetch", "-q", peer.name)
    got = near.merge(site.name, peer.name, there["branch"] if there["head"] else None)
    out.records, out.new = got["records"], got["new"]
    _carry(work, out, offered, lambda do, **a: far.call(work, do, site=theirs, **a),
           lambda do, **a: getattr(near, do)(site=site.name, **a), near.link)
    if content:
        _content(work, site, peer, ["get", f"--from={peer.name}"])
        out.files = near.refresh(site.name)
    return out


def _push(work: Work, site: SiteConfig, peer: Peer, far: Session, content: bool) -> Shared:
    near, theirs = End(work), peer.site or site.name
    _there(work, site, peer, far)
    out = Shared(peer.name, site.name, "pushed")
    me = _own_name(far.place, site)
    offered = near.offer(site.name)
    head = annex.head(site.dataset)
    branch = annex.branch(site.dataset) if head else None
    work.say(f"{peer.name}: sending the dataset of {site.name}")
    # not to its branches, one of which is checked out there: it merges them itself
    refs = [f"+refs/heads/{b}:refs/remotes/{me}/{b}" for b in (branch, "git-annex") if b]
    annex.run(site.dataset, "push", "-q", peer.name, *refs)
    got = far.call(work, "merge", site=theirs, name=me, branch=branch)
    out.records, out.new = got["records"], got["new"]
    _carry(work, out, offered, lambda do, **a: getattr(near, do)(site=site.name, **a),
           lambda do, **a: far.call(work, do, site=theirs, **a), lambda: far.call(work, "link"))
    if content:
        _content(work, site, peer, ["copy", f"--to={peer.name}"])
        out.files = far.call(work, "refresh", site=theirs)
    return out


def _carry(work: Work, out: Shared, offered: dict, source, sink, link) -> None:
    """Carry from one end to the other what it wants of what is offered, a part at a time."""
    wanted = sink("want", offered={k: v for k, v in offered.items() if k != "coverage"})
    sink("take", bundle={"coverage": offered["coverage"]})
    parts = [{"summaries": some} for some in batches(wanted["summaries"], 200)]
    parts += [{"vectors": {identity: some}} for identity, keys in wanted["vectors"].items()
              for some in batches(keys, 256)]
    parts += [{"texts": some} for some in batches(wanted["texts"], 20)]
    for n, part in enumerate(parts):
        work.check()
        work.say(f"{out.peer}: texts, summaries and vectors of {out.site}", n, len(parts))
        took = sink("take", bundle=source("export", wanted=part))
        out.texts, out.summaries, out.vectors = (out.texts + took["texts"], out.summaries + took["summaries"],
                                                 out.vectors + took["vectors"])
    link()


def _content(work: Work, site: SiteConfig, peer: Peer, command: list[str]) -> None:
    work.say(f"{peer.name}: copying the files of {site.name}")
    limit = work.config.limits.file_size
    only = ["--not", f"--largerthan={limit}"] if limit else []
    done = subprocess.run(["git", "annex", *command, "-q", *only, "--", site.prefix], cwd=site.dataset,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False)
    if done.returncode:
        said = (done.stderr.strip() or done.stdout.strip() or "no reason given").splitlines()[-1]
        work.warn(f"{peer.name}: some files of {site.name} could not be copied: {said}")
