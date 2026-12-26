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
