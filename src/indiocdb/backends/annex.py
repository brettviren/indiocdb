# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The git and git-annex commands indiocdb runs on a dataset."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .. import IndiocdbError
from ..db import private_dir

_MD5_KEY = re.compile(r"^MD5E?-s(\d+)(?:-[a-zA-Z]\d+)*--([0-9a-f]{32})")
_SIZE_KEY = re.compile(r"^[A-Z0-9_]+-s(\d+)-")


def run(top: Path, *args: str, check: bool = True, input: str | None = None) -> str:
    try:
        done = subprocess.run(["git", *args], cwd=top, input=input, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise IndiocdbError(f"cannot run git in {top}: {exc}") from None
    if check and done.returncode:
        said = (done.stderr.strip() or done.stdout.strip() or f"exit status {done.returncode}").splitlines()
        raise IndiocdbError(f"git {' '.join(args[:2])} in {top}: {said[-1]}")
    return done.stdout


def is_dataset(top: Path) -> bool:
    return (top / ".git").exists() and bool(run(top, "config", "--get", "annex.uuid", check=False).strip())


def ensure(top: Path, name: str) -> None:
    """Make the dataset if it isn't there; an existing git-annex (or DataLad) one is used as it is."""
    if is_dataset(top):
        return
    if (top / ".git").exists():
        raise IndiocdbError(f"{top} is a git repository without git-annex; run 'git annex init' there")
    if top.exists() and any(top.iterdir()):
        raise IndiocdbError(f"{top} is not empty and not a dataset")
    private_dir(top)
    run(top, "init", "-q")
    run(top, "annex", "init", "-q", f"indiocdb {name}")


def head(top: Path) -> str | None:
    return run(top, "rev-parse", "--verify", "-q", "HEAD", check=False).strip() or None


def is_ancestor(top: Path, commit: str) -> bool:
    done = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], cwd=top, capture_output=True,
                          check=False)
    return done.returncode == 0


def changed(top: Path, since: str | None, prefix: str) -> tuple[list[str], list[str]] | None:
    """The paths (written, deleted) below ``prefix`` since a commit; None if history was rewritten."""
    if since is None:
        out = run(top, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", prefix)
        return [p for p in out.split("\0") if p], []
    if not is_ancestor(top, since):
        return None
    out = run(top, "diff", "--name-status", "--no-renames", "-z", since, "HEAD", "--", prefix).split("\0")
    written, deleted = [], []
    for status, path in zip(out[::2], out[1::2], strict=False):
        (deleted if status == "D" else written).append(path)
    return written, deleted


def commit(top: Path, message: str) -> bool:
    if not run(top, "diff", "--cached", "--name-only").strip():
        return False
    run(top, "commit", "-q", "-m", message)
    return True


def add_text(top: Path, paths: Iterable[str]) -> None:
    """Add text files to git itself, whatever ``annex.largefiles`` says."""
    if paths := list(paths):
        run(top, "annex", "add", "--force-small", "--quiet", "--", *paths)


def write_json(top: Path, path: str, data) -> bool:
    """Write (and stage) a JSON file of the dataset, if that changes it."""
    file = top / path
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if file.is_file() and file.read_text(encoding="utf-8") == text:
        return False
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    add_text(top, [path])
    return True


def read_json(file: Path):
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def lock(top: Path, name: str, wait: bool = True) -> Iterator[None]:
    """One writer of a dataset at a time (section 4.3)."""
    folder = Path(run(top, "rev-parse", "--absolute-git-dir").strip())
    with open(folder / "indiocdb.lock", "w", encoding="ascii") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise IndiocdbError(f"{name}: another job is writing this site's dataset") from None
        yield


# -- content ------------------------------------------------------------------------------


def key_of(file: Path) -> str | None:
    """The key of an annexed file, read from its link or its pointer."""
    try:
        if file.is_symlink():
            target = os.readlink(file)
            return os.path.basename(target) if "annex/objects/" in target else None
        if file.is_file() and file.stat().st_size < 32768:
            first = file.open("rb").readline().decode("utf-8", "replace").strip()
            if first.startswith("/annex/objects/"):
                return first.rsplit("/", 1)[-1]
    except OSError:
        pass
    return None


def is_present(file: Path) -> bool:
    """Whether a file's content is on this machine."""
    if file.is_symlink():
        return file.exists()
    return file.is_file() and key_of(file) is None


def key_facts(key: str | None) -> tuple[int | None, str | None]:
    """The (size, MD5) a key tells."""
    if not key:
        return None, None
    if m := _MD5_KEY.match(key):
        return int(m[1]), m[2]
    m = _SIZE_KEY.match(key)
    return (int(m[1]) if m else None), None


def md5(file: Path) -> str:
    with open(file, "rb") as f:
        return hashlib.file_digest(f, lambda: hashlib.md5(usedforsecurity=False)).hexdigest()


def _batch(top: Path, command: list[str], paths: list[str], each: Callable[[str, str | None], None]) -> None:
    """Run a git-annex command on paths, reporting ``(path, why it failed or None)`` as each is done.

    With ``-z``, git-annex answers only when its input has ended, so it is given all the paths at once.
    It answers in their order, with an empty line where there is nothing to do.
    """
    left = list(paths)
    with tempfile.TemporaryFile() as asked, tempfile.TemporaryFile() as errors:
        asked.write(b"".join(p.encode() + b"\0" for p in paths))
        asked.seek(0)
        with subprocess.Popen(["git", "annex", *command, "--json", "--json-error-messages", "--batch", "-z"],
                              cwd=top, stdin=asked, stdout=subprocess.PIPE, stderr=errors, text=True) as p:
            try:
                for line in p.stdout:
                    if not left:
                        break
                    path, why = left.pop(0), None
                    if line.strip() and not (said := json.loads(line)).get("success"):
                        why = ("; ".join(m.strip() for m in said.get("error-messages") or []) or said.get("note")
                               or "failed")
                    each(path, why)
            except BaseException:
                p.kill()
                raise
        errors.seek(0)
        told = errors.read().decode(errors="replace").strip()
    for path in left:
        each(path, told.splitlines()[-1] if told else "git-annex stopped")


def get(top: Path, paths: list[str], each: Callable[[str, str | None], None]) -> None:
    _batch(top, ["get"], paths, each)


def drop(top: Path, paths: list[str], each: Callable[[str, str | None], None]) -> None:
    """Free files' content; git-annex first checks that the site still has it."""
    _batch(top, ["drop"], paths, each)


# -- peers ----------------------------------------------------------------------------------


def sign(top: Path, command: str) -> None:
    """Note in the dataset which command runs the indiocdb whose it is, for a peer that knows only the dataset."""
    if run(top, "config", "--local", "--get", "indiocdb.command", check=False).strip() != command:
        run(top, "config", "--local", "indiocdb.command", command, check=False)


def branch(top: Path) -> str:
    return run(top, "symbolic-ref", "--short", "HEAD").strip()


def add_remote(top: Path, name: str, url: str, uuid: str, shell: str | None = None) -> None:
    """Add a peer's dataset as a git remote, or see that it is there."""
    have = run(top, "config", "--get", f"remote.{name}.url", check=False).strip()
    if have and have != url:
        raise IndiocdbError(f"{top} has a git remote {name} already, of {have}: give the peer another --name")
    if run(top, "config", "--get", f"remote.{name}.annex-externaltype", check=False).strip():
        raise IndiocdbError(f"{top} has a special remote {name}: give the peer another --name")
    if not have:
        run(top, "remote", "add", "--no-tags", name, url)
    settings = {"annex-uuid": uuid}
    if shell:  # over ssh: less than the 200 of the site itself, so asked before it
        settings |= {"annex-cost": "150", "annex-shell": shell, "annex-ssh-options": "-o ConnectTimeout=10"}
    for k, v in settings.items():
        run(top, "config", f"remote.{name}.{k}", v)


@dataclass
class _Special:
    """A special remote that git-annex knows of, enabled here (with a section of .git/config) or not."""

    uuid: str
    name: str
    url: str
    section: str | None


def _specials(top: Path, kind: str) -> list[_Special]:
    """The special remotes of a kind."""
    sections = {}
    for line in run(top, "config", "--get-regexp", r"^remote\..*\.annex-uuid$", check=False).splitlines():
        key, _, uuid = line.partition(" ")
        if run(top, "config", "--get", key.removesuffix("uuid") + "externaltype", check=False).strip():
            sections[uuid.strip()] = key.removeprefix("remote.").removesuffix(".annex-uuid")
    out = []
    for line in run(top, "cat-file", "-p", "git-annex:remote.log", check=False).splitlines():
        uuid, _, rest = line.partition(" ")
        f = dict(x.split("=", 1) for x in rest.split() if "=" in x)
        if f.get("type") == "external" and f.get("externaltype") == kind:
            out.append(_Special(uuid, f.get("name", uuid), f.get("url", "").rstrip("/"), sections.get(uuid)))
    return out


def join_specials(top: Path, kind: str, url: str) -> list[str]:
    """Make the special remotes of a site usable together, after another dataset's were merged in.

    Each dataset that was made by fetching has a special remote of its own for the site, all of one name, which
    nothing could then be told by.  So where there are several, each is named by its UUID too: all peers come to
    the same names.  None keeps the old name, since git-annex goes on knowing the one that is enabled here by the
    name it had when it was verified.  Those not enabled here are, since files may be known on them only.
    Returns what the user has to see to.
    """
    found = _specials(top, kind)
    for s in found:
        if len(found) > 1 and not s.name.endswith(f"-{s.uuid[:8]}"):
            new = f"{s.name}-{s.uuid[:8]}"
            run(top, "annex", "renameremote", s.uuid, new)
            run(top, "annex", "describe", s.uuid, new)  # which is shown, and was the old name
    found = _specials(top, kind)
    told = []
    for s in found:
        if s.section and s.section != s.name:
            run(top, "config", "--rename-section", f"remote.{s.section}", f"remote.{s.name}")
        if not s.section:
            if s.url != url:
                told.append(f"the peer's special remote {s.name} is of {s.url}, not {url}, and was not enabled; if "
                            f"you want it: git -C {top} annex enableremote {s.name}")
                continue
            run(top, "annex", "enableremote", s.name)
        verified = run(top, "config", "--get", f"remote.{s.name}.annex-verified", check=False).strip()
        if verified in ("manual", "automatic") and not _verify(top, s.name, kind, url):
            told.append(f"the special remote {s.name} is not what the settings of the site say; look at it "
                        f"with: git -C {top} annex verifyremote {s.name}")
    return told


def _verify(top: Path, name: str, kind: str, url: str) -> bool:
    """Tell git-annex that a special remote set up elsewhere is safe, if it is.

    git-annex uses none that nobody looked at: it could be a place where files leak to.  What to look at is
    whether it is the site that the user's own settings name, and nothing more; only then is it said to be safe,
    by the ID that git-annex gave with just that configuration.
    """
    said = run(top, "annex", "verifyremote", name, check=False)
    given = dict(x.split("=", 1) for line in said.splitlines() for x in line.split() if re.match(r"^[a-z]+=", x))
    number = re.search(r"--safe (\S+)", said)
    expected = {"type": "external", "externaltype": kind, "encryption": "none", "url": url}
    if not number or {k: v.rstrip("/") for k, v in given.items() if k not in ("autoenable", "name")} != expected:
        return False
    run(top, "annex", "verifyremote", name, "--safe", number[1])
    return True
