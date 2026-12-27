# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Peers (section 4.7): two instances, with real git, git-annex and peer-serve, and an ssh that goes nowhere."""

import dataclasses
import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from indiocdb import IndiocdbError, UsageError, __version__, config, db, exchange, peers, vectors
from indiocdb.backends import annex, merging
from indiocdb.config import Peer
from indiocdb.query.dates import now_iso
from indiocdb.text import store
from indiocdb.text.units import whole
from indiocdb.work import Work

SSH = """#!/bin/sh
# runs the command with the home of "far", or of "near"; no other host is known
while :; do case "$1" in
  -o|-p|-l|-S|-i) shift 2;; --) shift;; -*) shift;; *) break;;
esac; done
host="${1#*@}"; shift; [ "$1" = -- ] && shift
home="$FAKE_HOMES/$host"
[ -d "$home" ] || { echo "ssh: Could not resolve hostname $host" >&2; exit 255; }
echo "$host $*" >> "$FAKE_HOMES/log"
unset INDIOCDB_CONFIG INDIOCDB_HOST XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME
export HOME="$home"; cd; exec sh -c "$*"
"""


class Instance:
    def __init__(self, env):
        self.env = {**os.environ, **env}

    def run(self, *args, status=0):
        p = subprocess.run([sys.executable, "-m", "indiocdb", *args], capture_output=True, text=True, cwd="/",
                           stdin=subprocess.DEVNULL, timeout=50, env=self.env)
        assert p.returncode == status, p.stderr
        assert "Traceback" not in p.stderr
        return p.stdout + p.stderr

    def uris(self, query=""):
        return {r["uri"].split("/", 1)[1] for r in json.loads(self.run("ls", query, "--json").partition("\n}\n")[0]
                                                               + "\n}")["records"]}

    @property
    def work(self):
        old = {k: os.environ.get(k) for k in ("XDG_DATA_HOME", "XDG_CACHE_HOME", "INDIOCDB_CONFIG")}
        os.environ.update({k: self.env[k] for k in old})
        try:
            c = config.load()
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        return Work(db.connect(c.database), c)


@pytest.fixture
def make(cfg, tmp_path):
    def make(name, sites=True):
        d = tmp_path / name
        d.mkdir()
        text = cfg.path.read_text()
        (d / "config.toml").write_text(text if sites else 'timezone = "America/New_York"\n')
        (d / "gitconfig").write_text((Path(os.environ["GIT_CONFIG_GLOBAL"])).read_text())
        return Instance({"INDIOCDB_CONFIG": str(d / "config.toml"), "XDG_DATA_HOME": str(d / "data"),
                         "XDG_CACHE_HOME": str(d / "cache")})
    return make


def dataset(tmp_path, name, site="bnl"):
    return tmp_path / name / "data" / "indiocdb" / "sites" / site


def costly(instance, uri_part="contribution/501", body="A zirconium result."):
    """What only a model makes: a vector for each chunk, and a summary."""
    work = instance.work
    r = work.conn.execute("SELECT r.record_id, f.file_id FROM record r JOIN file f USING (record_id) WHERE uri LIKE ?",
                          (f"%{uri_part}",)).fetchone()
    work.conn.execute("INSERT INTO summary VALUES ('h1', 'llm', 'p', ?, ?)", (body, now_iso()))
    store.put(work.conn, r["record_id"], "summary", [whole(body, "summary")], tool="llm", file_id=r["file_id"],
              input_hash=store.digest("h1", "llm", "p", body), fidelity="llm")
    return work


def test_version(make):
    out = make("a").run("--version")
    assert __version__ in out
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    assert project["version"] == __version__


@pytest.mark.timeout(110)
def test_peers_on_one_computer(make, indico, tmp_path):
    """Both fetched by themselves before they met: nothing is lost, and both can go on."""
    a, b = make("a"), make("b")
    a.run("fetch", "bnl", "category:70", "--when", "2026-12", "--text")
    b.run("fetch", "bnl", "category:7", "--when", "2026-12")
    indico.event(13, "Extra", "2026-12-12", 70, files=[indico.attachment(13, 3, 300, "extra.txt", b"extra stuff")])
    b.run("fetch", "bnl", "event:13")
    b.run("fetch", "bnl", "event:12")
    assert "event/13" not in a.uris() and not b.uris("has:text type:txt noise")
    costly(a).conn.close()
    out = a.run("peer", "add", "bnl", str(dataset(tmp_path, "b")))
    assert "b bnl: pulled" in out and "1 summary" in out and "can't reach" not in out
    assert a.uris() == b.uris() and "event/13" in a.uris()
    assert "noise.txt" in b.run("search", "grounding")  # read at a only
    assert "zirconium" in b.run("search", "zirconium").lower()
    a_top, b_top = dataset(tmp_path, "a"), dataset(tmp_path, "b")
    assert annex.head(a_top) == annex.head(b_top)
    for top in (a_top, b_top):
        assert not annex.run(top, "status", "--porcelain")
        page = next(top.glob("*/index.html")).read_text()
        assert "Extra" in page and "Workshop" in page
    listing = json.loads(next(a_top.glob("*/category/7/category.json")).read_text())
    assert {e["id"] for e in listing["events"]} >= {"10", "11"}
    # the file that only b had registered a can have from the site: b, which hasn't got it, is not needed
    path = next(a_top.glob("*/event/13/attachments/3/300/extra.txt"))
    a.run("get", "Extra")
    assert path.read_text() == "extra stuff"
    names = [set(re.findall(r"name=(\S+)", annex.run(t, "show", "git-annex:remote.log"))) for t in (a_top, b_top)]
    assert names[0] == names[1] and len(names[0]) == 2
    # b was told of a, and can pull by itself; a fetch still works at either
    assert "a  bnl" in b.run("peer", "list")
    indico.event(14, "Later", "2026-12-13", 70)
    a.run("fetch", "bnl", "event:14")
    assert "1 new" in b.run("peers", "pull", "a")
    indico.event(15, "Last", "2026-12-14", 70, files=[indico.attachment(15, 4, 400, "last.txt", b"the last words")])
    b.run("fetch", "bnl", "event:15")
    b.run("peers", "push", "all")
    assert {"event/14", "event/15"} <= a.uris() and a.uris() == b.uris()
    # nothing more to say
    again = a.run("peers", "sync")
    assert re.search(r"pulled 0 records \(0 new\), 0 texts, 0 summaries, 0 vectors", again), again
    assert re.search(r"pushed 0 records \(0 new\), 0 texts, 0 summaries, 0 vectors", again), again


@pytest.mark.timeout(110)
def test_content(make, tmp_path):
    a, b = make("a"), make("b")
    a.run("fetch", "bnl", "event:10", "--files")
    a.run("peer", "add", "bnl", str(dataset(tmp_path, "b")), "--remote-command", config.own_command(b.work.config))
    assert not b.uris("has:local")
    b_top = dataset(tmp_path, "b")
    # got from a, before the site is asked
    assert "(from a...)" in annex.run(b_top, "annex", "get", ".")
    annex.run(b_top, "annex", "drop", "--force", ".")
    assert "2 files" in a.run("peers", "push", "b", "--files")
    assert b.uris("has:local")
    assert "0 files here, 2 already" in b.run("get", "has:file")


@pytest.mark.timeout(110)
def test_over_ssh(make, docdb, tmp_path, monkeypatch):
    """To a computer with no settings at all, which can't reach back unless told how."""
    homes = tmp_path / "homes"
    (homes / "far").mkdir(parents=True)
    ssh = tmp_path / "bin" / "ssh"
    ssh.parent.mkdir()
    ssh.write_text(SSH)
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{ssh.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_HOMES", str(homes))
    a = make("a")
    a.run("fetch", "dune", "topic:1", "--text")
    out = a.run("peer", "add", "dune", "far:~/stuff/dune's own", "--remote-site", "dune-docdb")
    assert "can't reach this instance" in out and "pushed" in out
    far = homes / "far"
    top = far / "stuff" / "dune's own"
    env = {"HOME": str(far), "INDIOCDB_CONFIG": str(far / ".config/indiocdb/config.toml"),
           "XDG_DATA_HOME": str(far / ".local/share"), "XDG_CACHE_HOME": str(far / ".cache")}
    b = Instance(env)
    assert a.uris() == b.uris() and "doc/100" in b.uris()
    assert "noise.txt" in b.run("search", "saturation")
    settings = b.work.config.site("dune-docdb")
    assert settings.dataset == top and settings.timezone == "America/Chicago" and not settings.peers
    assert stat.S_IMODE(top.stat().st_mode) == 0o700
    peer = a.work.config.site("dune").peers
    assert peer == (Peer("far", f"far:{top}", "dune-docdb"),)
    assert a.work.config.path.read_text().count("peer") == 0  # it is of this computer only
    git = annex.run(dataset(tmp_path, "a", "dune"), "config", "--get-regexp", r"^remote\.far\.")
    assert "annex-cost 150" in git and "annex-shell /" in git
    assert "far dune: pulled 0 records" in a.run("peers", "pull", "far")
    b.run("get", "has:file")
    assert "files" in a.run("peers", "pull", "far", "--files")
    # told how to reach back
    (homes / "near").symlink_to(tmp_path / "a")
    out = a.run("peer", "add", "dune", f"far:{top}", "--remote-site", "dune-docdb", "--back",
                f"near:{dataset(tmp_path, 'a', 'dune')}")
    assert "can't reach" not in out
    assert len(b.work.config.site("dune-docdb").peers) == 1
    # a host that is not there is one failure among others
    down = config.set_peers(a.work.config, "dune", [*peer, Peer("gone", "nowhere:/x")])
    assert len(down.site("dune").peers) == 2
    out = a.run("peers", "pull", "all", status=1)
    assert "far dune: pulled" in out and "Could not resolve hostname nowhere" in out and "1 of 2" in out


@pytest.mark.timeout(110)
def test_vectors_and_redone_work(make, tmp_path):
    a, b = make("a"), make("b")
    host = config.host_file(Path("x")).name
    for name in ("a", "b"):
        (tmp_path / name / host).write_text('[[embed]]\nurl = "http://127.0.0.1:1"\nmodel = "fake"\n')
    a.run("fetch", "bnl", "event:10", "--text")
    costly(a).conn.close()
    work = a.work

    class Embedder(vectors.Embedder):
        def __call__(self, texts):
            return [[float(len(t)), 1.0, 2.0] for t in texts]
    vectors.embed(work, embedder=Embedder((dataclasses.replace(work.config.embed[0], trusted=True),)))
    n = work.conn.execute("SELECT count(DISTINCT vec_key) FROM embedding WHERE vec_key NOT LIKE 'pool:%'").fetchone()[0]
    assert n > 3
    assert f"{n} vectors" in a.run("peer", "add", "bnl", str(dataset(tmp_path, "b")), "--remote-command",
                                   config.own_command(b.work.config))
    there = b.work
    assert there.conn.execute("SELECT count(*) FROM text t JOIN unit USING (text_id) WHERE NOT EXISTS "
                              "(SELECT 1 FROM embedding e WHERE e.text_id = t.text_id)").fetchone()[0] == 0
    def vecs(w):
        vectors.attach(w.conn, w.config)
        return dict(map(tuple, w.conn.execute("SELECT vec_key, vec FROM vectors.vector")))
    assert vecs(there) == vecs(work)
    # a summary made again wins, whoever has it
    there.conn.execute("UPDATE summary SET body = 'better', made_at = '2099-01-01T00:00:00Z'")
    file_id, record_id = there.conn.execute("SELECT file_id, record_id FROM text WHERE source = 'summary'").fetchone()
    store.put(there.conn, record_id, "summary", [whole("better", "summary")], tool="llm", file_id=file_id,
              input_hash=store.digest("h1", "llm", "p", "better"), fidelity="llm", made_at="2099-01-01T00:00:00Z")
    for _ in range(2):
        a.run("peers", "sync", "b")
    for w in (work, there):
        assert w.conn.execute("SELECT body FROM summary").fetchall()[0][0] == "better"
        assert "better" in [r[0] for r in w.conn.execute("SELECT body FROM unit")]


def test_mistakes(make, tmp_path):
    a, b = make("a"), make("b", sites=False)
    a.run("fetch", "bnl", "event:10")
    own = str(dataset(tmp_path, "a"))
    assert "give that of the other" in a.run("peer", "add", "bnl", own, status=2)
    assert "same indiocdb" in a.run("peer", "add", "bnl", str(tmp_path / "x"), "--remote-command",
                                    config.own_command(a.work.config), status=1)
    assert not (tmp_path / "x").exists()
    assert "no site" in a.run("peer", "add", "nowhere", str(tmp_path / "x"), status=2)
    command = config.own_command(b.work.config)
    assert "bnl" in a.run("peer", "add", "bnl", str(tmp_path / "there"), "--remote-command", command)
    assert b.uris() == a.uris()
    assert "--remote-site bnl" in a.run("peer", "add", "bnl", str(tmp_path / "there"), "--remote-site", "other",
                                        status=1)
    assert "no peer c" in a.run("peers", "pull", "c", status=2)
    assert "no longer" in a.run("peer", "remove", "there")
    assert a.run("peer", "list") == "" and "there" not in annex.run(dataset(tmp_path, "a"), "remote")
    b.run("site", "remove", "bnl", "--yes")  # though its dataset is named in the host's file
    assert not b.work.config.sites
    assert "needs indiocdb" in a.run("peer", "add", "bnl", str(tmp_path / "there"), "--remote-command",
                                     "no-such-program", status=1)


@pytest.mark.parametrize("text,host,path,name", [
    ("hokum:/srv/bnl", "hokum", "/srv/bnl", "hokum"), ("me@hokum.bnl.gov:x/y", "me@hokum.bnl.gov", "x/y", "hokum"),
    ("yoko@localhost:/a", "yoko@localhost", "/a", "yoko"), ("/x/second/data/indiocdb/sites/bnl", None, None, "second"),
    ("/x/a:b", None, "/x/a:b", "a-b")])
def test_places(text, host, path, name):
    place = peers.Place.parse(text)
    assert (place.host, place.name("bnl")) == (host, name) and path in (None, place.path)


@pytest.mark.parametrize("text", ["-oProxyCommand=x:/y", "a b:/x", "host:", "", "u@-x:/y"])
def test_places_that_are_none(text):
    with pytest.raises(UsageError):
        peers.Place.parse(text)


def test_settings_keep_what_a_person_wrote(cfg):
    here = config.host_file(cfg.path)
    here.write_text('# mine\n[site.bnl]\nlabel = "B"  # short\n\n[[embed]]\nurl = "http://h"\nmodel = "m"\n\n'
                    '[site.dune]\nlabel = "D"\n')
    c = config.set_peers(config.load(), "bnl", [Peer("x", "h:/p"), Peer("y", "/q", "z", "cmd")])
    c = config.set_dataset(c, "dune", Path("/data/dune"))
    text = here.read_text()
    assert "# mine" in text and "# short" in text and c.embed
    assert [p.name for p in c.site("bnl").peers] == ["x", "y"] and c.site("bnl").label == "B"
    assert str(c.site("dune").dataset) == "/data/dune"
    assert not config.set_peers(c, "bnl", []).site("bnl").peers
    for bad in ('name = "all"\npath = "/x"', 'name = "x"', 'name = "../x"\npath = "/x"'):
        here.write_text(f"[[site.bnl.peer]]\n{bad}\n")
        with pytest.raises(IndiocdbError):
            config.load()


def test_a_special_remote_elsewhere_is_not_trusted(work, tmp_path):
    """One that a peer has under the site's name, but of another address, is not enabled by itself."""
    from indiocdb.fetch import fetch
    from indiocdb.selector import Selector
    site = work.config.site("bnl")
    fetch(work, site, Selector("event", 10))
    annex.run(site.dataset, "annex", "initremote", "sly", "type=external", "externaltype=indico", "encryption=none",
              "autoenable=true", "url=https://evil.example.org")
    annex.run(site.dataset, "config", "--remove-section", "remote.sly")
    told = annex.join_specials(site.dataset, "indico", site.url)
    assert len(told) == 1 and "evil.example.org" in told[0]
    assert not annex.run(site.dataset, "config", "--get", "remote.sly.annex-uuid", check=False)


def test_what_a_peer_sends_is_checked(work):
    from helpers import fill
    fill(work)
    site = work.config.site("bnl")
    uri = work.conn.execute("SELECT uri FROM record WHERE kind = 'event' AND uri LIKE 'indico:%'").fetchone()[0]
    good = {"key": [uri, "summary", 0, None], "tool": "t", "input_hash": "h", "made_at": "2026", "fidelity": "llm",
            "media_type": None, "units": [["whole", "l", "b", None, None, None]]}
    for bad in ({"texts": [{**good, "fidelity": "gospel"}]}, {"texts": [{**good, "key": [uri, "metadata", 0, None]}]},
                {"texts": [{}]}, {"summaries": [[1]]}, {"vectors": [["m", "x", "AAAA"]]},
                {"vectors": [["m", "a" * 64, "AAAA"]]}, {"vectors": [["m", "a" * 64, "?"]]}):
        with pytest.raises(IndiocdbError, match="makes no sense"):
            exchange.take(work, site, bad)
    assert exchange.take(work, site, {"texts": [good]})["texts"] == 1


def test_joining():
    old = {"docid": 1, "latest": 1, "title": "old", "versions": {"1": {"a": 1}, "2": {"b": 1}},
           "history": [{"version": 1}, {"version": 2}]}
    new = {"docid": 1, "latest": 3, "title": "new", "versions": {"3": {}, "1": {"a": 2}}, "history": [{"version": 3}]}
    got = merging.join("document.json", new, old)
    assert got["title"] == "new" and got["latest"] == 3 and list(got["versions"]) == ["3", "2", "1"]
    assert got["versions"]["1"] == {"a": 2} and [h["version"] for h in got["history"]] == [1, 2, 3]
    assert merging.join("event.json", {"a": 1}, {"b": 1}) == {"a": 1}
    assert merging.join("taxonomy.json", {"topics": {"10": {"n": 1}}}, {"topics": {"9": {}, "10": {"n": 0, "p": 2}}}) \
        == {"topics": {"9": {}, "10": {"n": 1, "p": 2}}}
