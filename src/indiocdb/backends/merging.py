# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Merging the dataset of a peer (section 4.7).

Both may have fetched, even the same records, and each may have begun its dataset by itself.  Nobody is to
be asked to resolve a conflict, so what git would do line by line is done here file by file:

* A record (``event.json``, ``document.json``) is as whoever fetched it last has it; the versions of a
  document that only the other saw are kept.
* What gathers things over time (listings, taxonomies) has those of both.
* Pages are made again from the records.
* Any other file, such as an annexed one that was uploaded again, is that of whoever changed it last.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from .. import IndiocdbError
from . import annex

#: The tree with nothing in it: what datasets begun apart have in common.
EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
_GATHERING = {"categories.json", "taxonomy.json", "events.json", "groups.json", "authors.json", "selections.json"}


def merge(top: Path, theirs: str, prefix: str, pages: Callable[[], None], message: str) -> bool:
    """Merge a commit into the dataset's branch; whether there was anything new.  Call it with the lock held."""
    theirs = annex.run(top, "rev-parse", "--verify", f"{theirs}^{{commit}}").strip()
    ours = annex.head(top)
    if ours and annex.is_ancestor(top, theirs):
        return False
    if annex.run(top, "status", "--porcelain", "--untracked-files=no").strip():
        raise IndiocdbError(f"{top} has changes that are not committed: commit or undo them first")
    if ours is None or annex.run(top, "merge-base", ours, theirs, check=False).strip() == ours:
        annex.run(top, "merge", "-q", "--ff-only", theirs)
        return True
    base = annex.run(top, "merge-base", ours, theirs, check=False).strip() or EMPTY
    was, mine, other = _tree(top, base), _tree(top, ours), _tree(top, theirs)
    both = [p for p in sorted(mine.keys() | other.keys()) if mine.get(p) != other.get(p)
            and mine.get(p) != was.get(p) and other.get(p) != was.get(p)]
    began = subprocess.run(["git", "merge", "-q", "--no-commit", "--no-ff", "--allow-unrelated-histories", "-X",
                            "no-renames", theirs], cwd=top, capture_output=True, text=True, check=False)
    try:
        if annex.run(top, "rev-parse", "--verify", "-q", "MERGE_HEAD", check=False).strip() != theirs:
            raise IndiocdbError(f"{top}: git could not merge: {(began.stderr or began.stdout).strip()}")
        _resolve(top, both, ours, theirs, mine, other, prefix)
        if left := annex.run(top, "ls-files", "-u", "-z").strip("\0"):
            raise IndiocdbError(f"{top}: could not merge {left.split(chr(0))[0].partition(chr(9))[2]}")
        pages()
        annex.run(top, "commit", "-q", "-m", message)
    except BaseException:
        annex.run(top, "merge", "--abort", check=False)
        raise
    return True


def _tree(top: Path, commit: str) -> dict[str, str]:
    """What a commit has at each path (its mode and hash)."""
    out = {}
    for line in annex.run(top, "ls-tree", "-r", "-z", commit).split("\0"):
        if line:
            what, _, path = line.partition("\t")
            out[path] = what
    return out


def _resolve(top: Path, both: list[str], ours: str, theirs: str, mine: dict, other: dict, prefix: str) -> None:
    """Settle the files changed on both sides, whether or not git found a conflict in them."""
    take: dict[str, list[str]] = {ours: [], theirs: []}
    texts: dict[str, str] = {}
    for path in both:
        if path not in mine or path not in other:  # changed there, and gone here: keep it
            take[ours if path in mine else theirs].append(path)
            continue
        if PurePosixPath(path).name == "index.html":
            take[ours].append(path)
            continue
        new, old = (ours, theirs) if _changed(top, ours, path) >= _changed(top, theirs, path) else (theirs, ours)
        take[new].append(path)
        if path.startswith(prefix + "/") and path.endswith(".json"):
            try:
                a, b = (json.loads(annex.run(top, "cat-file", "blob", f"{c}:{path}")) for c in (new, old))
            except ValueError:
                continue
            if (data := join(PurePosixPath(path).name, a, b)) != a:
                texts[path] = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    for commit, paths in take.items():
        if paths:
            _checkout(top, commit, paths)
    for path, text in texts.items():
        (top / path).write_text(text, encoding="utf-8")
    annex.add_text(top, texts)


def _checkout(top: Path, commit: str, paths: list[str]) -> None:
    done = subprocess.run(["git", "checkout", "-q", commit, "--pathspec-from-file=-", "--pathspec-file-nul"], cwd=top,
                          input="\0".join(f":(literal){p}" for p in paths).encode(), capture_output=True, check=False)
    if done.returncode:
        raise IndiocdbError(f"git checkout in {top}: {done.stderr.decode(errors='replace').strip()}")


def _changed(top: Path, commit: str, path: str) -> int:
    return int(annex.run(top, "log", "-1", "--format=%ct", commit, "--", path).strip() or 0)


def join(name: str, new, old):
    """What a file is to hold, given the later and the earlier of two."""
    if not isinstance(new, dict) or not isinstance(old, dict):
        return new
    if name == "category.json":
        listed = {str(e.get("id")): e for d in (old, new) for e in d.get("events") or ()}
        return {**new, "events": sorted(listed.values(), key=_event_order)}
    if name == "document.json":
        versions = {**(old.get("versions") or {}), **(new.get("versions") or {})}
        history = {h["version"]: h for d in (old, new) for h in d.get("history") or ()}
        return {**new, "latest": max((int(v) for v in versions), default=new.get("latest")),
                "history": [history[v] for v in sorted(history)],
                "versions": {v: versions[v] for v in sorted(versions, key=int, reverse=True)}}
    return _both(new, old) if name in _GATHERING else new


def _event_order(event: dict) -> tuple[str, int]:
    start = event.get("startDate") or {}
    return f"{start.get('date', '')} {(start.get('time') or '')[:5]}".strip(), int(event["id"])


def _both(new: dict, old: dict) -> dict:
    out = {k: _both(v, old[k]) if isinstance(v, dict) and isinstance(old.get(k), dict) else v for k, v in new.items()}
    out.update((k, v) for k, v in old.items() if k not in new)
    if out and all(str(k).isdigit() for k in out):
        out = {k: out[k] for k in sorted(out, key=int)}
    return out
