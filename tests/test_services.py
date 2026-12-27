# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The services with models: how they are described, and how they are asked."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from indiocdb import IndiocdbError, config
from indiocdb.services import Services
from indiocdb.text.summarize import make_ask
from indiocdb.vectors import Embedder

#: As orgface has them: the settings of one computer in a file of its own.
HAIKU = """
[[embed]]
identity = "nomic"
url = "https://api.example.org/v1"
model = "nomic-embed-text"
dimensions = 768
api_key_passname = "some/key"
batch = 64
parallel = 4
"""


@pytest.fixture
def server():
    """An OpenAI-compatible service that remembers what it was asked."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.seen.append((self.path, self.headers.get("Authorization"), body))
            if self.path.endswith("/embeddings"):
                n = len(body["input"])
                out = {"data": [{"index": i, "embedding": [float(i), 1.0]} for i in reversed(range(n))]}
            else:
                out = {"choices": [{"message": {"role": "assistant", "content": "It works."}}]}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    s.seen, s.url = [], f"http://127.0.0.1:{s.server_port}"
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


@pytest.fixture
def down():
    """The address of a service that is not running."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{s.getsockname()[1]}"


# -- settings


def test_a_hosts_file_is_over_the_common_one(tmp_path, monkeypatch):
    base = tmp_path / "config.toml"
    base.write_text("""timezone = "America/New_York"
[embed]
url = "http://localhost:8080"
model = "other"
[[summarize]]
url = "http://localhost:8081/v1"
model = "m"
[limits]
confirm_requests = 7
summary_tokens = 9
[site.one]
backend = "indico"
url = "https://i.example.org"
""")
    (tmp_path / "haiku.toml").write_text(HAIKU + "[limits]\nsummary_tokens = 10\n[site.one]\nlabel = 'ONE'\n")
    monkeypatch.setenv("INDIOCDB_HOST", "elsewhere")
    here = config.load(base)
    assert [s.model for s in here.embed] == ["other"] and here.files == (base,)
    monkeypatch.setenv("INDIOCDB_HOST", "haiku")
    c = config.load(base)
    # a task's services are those of the host alone; the rest is taken setting by setting
    assert [(s.identity, s.model, s.dimensions, s.batch, s.parallel) for s in c.embed] == [
        ("nomic", "nomic-embed-text", 768, 64, 4)]
    assert not c.embed[0].trusted and c.embed[0].query_prefix == "search_query: "
    assert [s.identity for s in c.summarize] == ["m"]
    assert (c.limits.confirm_requests, c.limits.summary_tokens, c.site("one").label) == (7, 10, "ONE")
    assert c.files == (base, tmp_path / "haiku.toml")


def test_the_host_is_this_computer_by_its_short_name(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "wcgpu0.example.org")
    assert config.host_file(tmp_path / "config.toml") == tmp_path / "wcgpu0.toml"


def test_a_hosts_file_is_enough(tmp_path, monkeypatch):
    (tmp_path / "haiku.toml").write_text(HAIKU)
    monkeypatch.setenv("INDIOCDB_HOST", "haiku")
    assert config.load(tmp_path / "config.toml").embed[0].api_key_passname == "some/key"


@pytest.mark.parametrize("text, match", [
    ("[[embed]]\nmodel = 'm'", "url"), ("[[embed]]\nurl = 'http://x'", "model"),
    ("[[embed]]\nurl = 'http://x'\nmodel = 'm'\nkey = 'k'", "unknown setting key"),
    ("[[embed]]\nurl = 'http://x'\nmodel = 'm'\ntrusted = 'yes'", "trusted"),
    ("[[embed]]\nurl = 'http://x'\nmodel = 'm'\nbatch = true", "batch"),
    ("[[summarize]]\nmodel = 'm'\nparallel = 0", "unknown"), ("[[embed]]\nurl = 'http://x'\nmodel = 'm'\nbatch = 0",
                                                              "more than 0"), ("embed = 3", "embed")])
def test_services_that_are_wrong_are_told(tmp_path, text, match):
    (tmp_path / "config.toml").write_text(text)
    with pytest.raises(IndiocdbError, match=match):
        config.load(tmp_path / "config.toml")


# -- asking


def embed(*tables) -> Embedder:
    return Embedder(config.services("embed", [{"model": "m", **t} for t in tables]))


def test_embedding(server):
    e = embed({"url": server.url + "/v1/", "api_key": "sekrit", "dimensions": 2})
    assert e(["a", "b"]) == [[0.0, 1.0], [1.0, 1.0]]  # in the order asked
    assert server.seen == [("/v1/embeddings", "Bearer sekrit", {"model": "m", "input": ["a", "b"]})]
    with pytest.raises(IndiocdbError, match="2 numbers, not 768"):
        embed({"url": server.url, "dimensions": 768})(["a"])


def test_one_that_is_down_is_passed_over(server, down):
    e = embed({"url": down, "identity": "x"}, {"url": server.url, "identity": "x", "model": "its-name"})
    assert e.url == down and e(["a"]) == [[0.0, 1.0]]
    assert e.url == server.url and server.seen[0][2]["model"] == "its-name"
    with pytest.raises(IndiocdbError, match="failed"):
        embed({"url": down})(["a"])


def test_what_may_not_stand_in(server, down):
    """Another model's vectors would be of no use; one not trusted would be sent what the first may have."""
    for other in ({"identity": "y"}, {"identity": "x", "trusted": False}):
        with pytest.raises(IndiocdbError, match="failed"):
            embed({"url": down, "identity": "x", "trusted": True}, {"url": server.url, "trusted": True, **other})(["a"])
    assert server.seen == []


def test_the_key_is_asked_of_pass_once_and_late(server, tmp_path, monkeypatch):
    log = tmp_path / "log"
    (tmp_path / "pass").write_text(f'#!/bin/sh\necho "$@" >> {log}\n[ "$2" = good ] && printf "k\\nnotes\\n"\n')
    (tmp_path / "pass").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    e = embed({"url": server.url, "api_key_passname": "good"})
    assert not log.exists()
    e(["a"]), e(["b"])
    assert log.read_text() == "show good\n" and {s[1] for s in server.seen} == {"Bearer k"}
    with pytest.raises(IndiocdbError, match="pass gave no key"):
        embed({"url": server.url, "api_key_passname": "bad"})(["a"])
    monkeypatch.setenv("INDIOCDB_EMBED_API_KEY", "env")
    embed({"url": server.url, "api_key_passname": "bad"})(["a"])
    assert server.seen[-1][1] == "Bearer env"


def test_summarizing(server, down):
    ask = make_ask(Services(config.services("summarize", [
        {"url": down, "model": "m"}, {"url": server.url, "model": "m", "options": {"temperature": 0}}]), "summarize"))
    assert ask("rules", "text") == "It works."
    path, key, body = server.seen[0]
    assert (path, key, body["temperature"]) == ("/v1/chat/completions", None, 0)
    assert [m["content"] for m in body["messages"]] == ["rules", "text"]


def test_without_a_url_the_model_is_one_of_llm():
    ask = make_ask(Services(config.services("summarize", {"model": "no-such-model"}), "summarize"))
    with pytest.raises(IndiocdbError, match="not known to llm"):
        ask("rules", "text")
