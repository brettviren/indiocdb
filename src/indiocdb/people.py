# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Which accounts are one person (section 9).

``cluster`` and ``suggestions`` are pure; ``match`` applies them to the database.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import sqlite3
import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from . import IndiocdbError, UsageError
from .config import Config
from .db import transaction
from .indexer.rows import name_key
from .query.dates import now_iso

FORMAT = "indiocdb-associations/1"


@dataclass(frozen=True)
class Account:
    """What the matcher knows of an account."""

    site: object
    name_key: str
    email_hash: str | None = None
    #: The site itself tells this account apart from others of the same name.
    identified: bool = False


@dataclass
class Matching:
    clusters: list[list[int]]
    why: dict[int, str]
    #: Pairs with equal names that are not clear enough to join.
    unclear: list[tuple[int, int]] = field(default_factory=list)
    #: Decisions that contradict stronger ones: (a, b, origin).
    refused: list[tuple[int, int, str]] = field(default_factory=list)


def full(key: str) -> bool:
    """Whether a name is whole: two words at least, neither the first nor the last an initial."""
    words = key.split()
    return len(words) >= 2 and len(words[0]) > 1 and len(words[-1]) > 1


def cluster(accounts: dict[int, Account], decisions: list[tuple[int, int, bool, str]], auto: str = "name") -> Matching:
    """Join accounts by the rules of section 9.2, in their order (after the design's Appendix B).

    ``decisions`` are (a, b, same, origin) with a < b; ``auto``: which rules join by themselves
    (``name``: e-mail and name; ``email``; ``off``).
    """
    parent = {a: a for a in accounts}
    members = {a: {a} for a in accounts}
    out = Matching([], {a: "alone" for a in accounts})
    different: dict[int, set[int]] = defaultdict(set)

    def forbid(a: int, b: int) -> None:
        different[a].add(b)
        different[b].add(a)

    def root(a: int) -> int:
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def join(a: int, b: int, reason: str) -> bool:
        ra, rb = root(a), root(b)
        if ra == rb:
            return True
        if any(not different[x].isdisjoint(members[rb]) for x in members[ra] if x in different):
            return False
        parent[rb] = ra
        members[ra] |= members.pop(rb)
        for x in (a, b):
            if out.why[x] == "alone":
                out.why[x] = reason
        return True

    decisions = sorted(d for d in decisions if d[0] in accounts and d[1] in accounts)
    for a, b, same, origin in decisions:
        if not same and origin == "manual":
            forbid(a, b)
    for origin in ("manual", "import"):
        if origin == "import":
            for a, b, same, o in decisions:
                if not same and o == "import":
                    if root(a) == root(b):
                        out.refused.append((a, b, origin))
                    else:
                        forbid(a, b)
        for a, b, same, o in decisions:
            if same and o == origin and not join(a, b, origin):
                out.refused.append((a, b, origin))

    by_mail, by_name = defaultdict(list), defaultdict(list)
    for a, who in sorted(accounts.items()):
        if who.email_hash:
            by_mail[who.email_hash].append(a)
        if who.name_key:
            by_name[who.name_key].append(a)
    if auto != "off":
        for group in by_mail.values():
            for b in group[1:]:
                join(group[0], b, "email")
    for key, group in sorted(by_name.items()):
        if len({root(a) for a in group}) < 2:
            continue
        # clear: a whole name that no site has for two accounts which it tells apart and which are not joined
        per_site = defaultdict(set)
        for a in group:
            if accounts[a].identified:
                per_site[accounts[a].site].add(root(a))
        if auto == "name" and full(key) and all(len(r) == 1 for r in per_site.values()):
            for a, b in itertools.combinations(group, 2):  # each pair: one veto must not keep the others apart
                join(a, b, "name")
        else:
            out.unclear += [(a, b) for a, b in itertools.combinations(sorted(group), 2)
                            if root(a) != root(b) and b not in different.get(a, ())]
    found = defaultdict(list)
    for a in sorted(accounts):
        found[root(a)].append(a)
    out.clusters = sorted(found.values())
    return out


# -- look-alikes ------------------------------------------------------------------------------------


def compatible(a: str, b: str) -> bool:
    """Whether two different names may be one with initials: "j doe" and "jane doe", "jane q doe"."""
    x, y = a.split(), b.split()
    if len(x) < 2 or len(y) < 2 or x[-1] != y[-1]:
        return False
    first, other = x[0], y[0]
    if first == other:
        return True  # one of them has a middle name
    return first[0] == other[0] and min(len(first), len(other)) == 1


def close(a: str, b: str) -> bool:
    """Whether two words differ by one letter (added, dropped, changed) or by two neighbors swapped."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    if len(a) == len(b):
        return a[i + 1:] == b[i + 1:] or (a[i:i + 2] == b[i:i + 2][::-1] and a[i + 2:] == b[i + 2:])
    longer, shorter = (a, b) if len(a) > len(b) else (b, a)
    return longer[i + 1:] == shorter[i:]


def look_alikes(names: set[str]) -> list[tuple[str, str, str]]:
    """Pairs of different names that may be one person's: (a, b, "initial" or "spelling")."""
    by_last, by_first = defaultdict(list), defaultdict(list)
    for n in sorted(names):
        words = n.split()
        if len(words) >= 2:
            by_last[words[-1]].append(n)
            if len(words[0]) > 1:
                by_first[words[0]].append(n)
    out = {}
    for group in by_last.values():
        for a, b in itertools.combinations(group, 2):
            if compatible(a, b):
                out[a, b] = "initial"
            elif min(len(a.split()[0]), len(b.split()[0])) >= 4 and close(a.split()[0], b.split()[0]):
                out[a, b] = "spelling"
    for group in by_first.values():
        for a, b in itertools.combinations(group, 2):
            if min(len(a.split()[-1]), len(b.split()[-1])) >= 5 and close(a.split()[-1], b.split()[-1]):
                out.setdefault((a, b), "spelling")
    return [(a, b, how) for (a, b), how in sorted(out.items())]


# -- the database ------------------------------------------------------------------------------------------


def _accounts(conn: sqlite3.Connection) -> dict[int, Account]:
    return {r["account_id"]: Account(r["site_id"], r["name_key"], r["email_hash"], not r["key"].startswith("name:"))
            for r in conn.execute("SELECT account_id, site_id, key, name_key, email_hash FROM account")}


def match(conn: sqlite3.Connection, config: Config) -> Matching:
    """Work out anew which accounts are one person, keeping persons' identities (section 9.3)."""
    with transaction(conn):
        _apply_pending(conn)
        accounts = _accounts(conn)
        decisions = [(r["account_a"], r["account_b"], bool(r["same"]), r["origin"])
                     for r in conn.execute("SELECT * FROM decision")]
        found = cluster(accounts, decisions, config.people_auto)
        _keep_persons(conn, found)
        _suggest(conn, accounts, found, decisions)
    return found


def _keep_persons(conn: sqlite3.Connection, found: Matching) -> None:
    before = dict(conn.execute("SELECT account_id, person_id FROM person_account").fetchall())
    persons = {r["person_id"]: r for r in conn.execute("SELECT * FROM person")}
    names = dict(conn.execute("SELECT account_id, display_name FROM account").fetchall())
    # the largest shares choose first, so a person split in two stays with most of its accounts
    claims = []
    for i, members in enumerate(found.clusters):
        shares: dict[str, int] = defaultdict(int)
        for a in members:
            if a in before:
                shares[before[a]] += 1
        claims += [(-n, -(persons[p]["named_by_user"] or persons[p]["is_me"]), p, i) for p, n in shares.items()]
    taken: dict[int, str] = {}
    used: set[str] = set()
    for _, _, p, i in sorted(claims):
        if i not in taken and p not in used:
            taken[i] = p
            used.add(p)
    absorbed: list[tuple[str, str]] = []
    for _, _, p, i in sorted(claims):
        if p not in used:
            absorbed.append((p, taken[i]))
            used.add(p)
    conn.execute("DELETE FROM person_account")
    for i, members in enumerate(found.clusters):
        best = max((names[a] for a in members), key=lambda n: (len(name_key(n)), n))
        if i not in taken:
            taken[i] = str(uuid.uuid4())
            conn.execute("INSERT INTO person (person_id, display_name) VALUES (?, ?)", (taken[i], best))
        elif not persons[taken[i]]["named_by_user"] and persons[taken[i]]["display_name"] != best:
            conn.execute("UPDATE person SET display_name = ? WHERE person_id = ?", (best, taken[i]))
        conn.executemany("INSERT INTO person_account VALUES (?, ?, ?)",
                         [(a, taken[i], found.why[a]) for a in members])
    for old, new in absorbed:
        conn.execute("UPDATE person_alias SET person_id = ? WHERE person_id = ?", (new, old))
        conn.execute("INSERT OR REPLACE INTO person_alias VALUES (?, ?)", (old, new))
        if persons[old]["is_me"]:
            conn.execute("UPDATE person SET is_me = 1 WHERE person_id = ?", (new,))
        if persons[old]["named_by_user"] and not persons[new]["named_by_user"]:
            conn.execute("UPDATE person SET display_name = ?, named_by_user = 1 WHERE person_id = ?",
                         (persons[old]["display_name"], new))
    conn.execute("DELETE FROM person WHERE person_id NOT IN (SELECT person_id FROM person_account)")


def _suggest(conn: sqlite3.Connection, accounts: dict[int, Account], found: Matching, decisions) -> None:
    where = {a: i for i, members in enumerate(found.clusters) for a in members}
    apart = {(a, b) for a, b, same, _ in decisions if not same}
    pairs = {p: "name" for p in found.unclear}
    by_name = defaultdict(list)
    for a, who in accounts.items():
        by_name[who.name_key].append(a)
    for x, y, how in look_alikes(set(by_name)):
        for a in by_name[x]:
            for b in by_name[y]:
                pairs.setdefault((min(a, b), max(a, b)), how)
    # an account in no record (from a site's list of authors) is of no interest unless the other is in one
    active = {r[0] for r in conn.execute("SELECT DISTINCT account_id FROM record_account")}
    conn.execute("DELETE FROM suggestion")
    rows = []
    for (a, b), how in pairs.items():
        if where[a] == where[b] or (a, b) in apart or not (a in active or b in active):
            continue
        if any((min(x, y), max(x, y)) in apart for x in found.clusters[where[a]] for y in found.clusters[where[b]]):
            continue
        score, evidence = _evidence(conn, a, b, how)
        rows.append((a, b, score, json.dumps(evidence)))
    conn.executemany("INSERT INTO suggestion VALUES (?, ?, ?, ?)", rows)


_BASE = {"name": 0.5, "initial": 0.3, "spelling": 0.2}


def _evidence(conn: sqlite3.Connection, a: int, b: int, how: str) -> tuple[float, dict]:
    """Why two accounts may be one person, and how likely that looks (section 9.2)."""
    score, evidence = _BASE[how], {"names": how}
    one, two = (conn.execute("SELECT affiliation FROM account WHERE account_id = ?", (x,)).fetchone()[0]
                for x in (a, b))
    if one and two and _affiliation(one) & _affiliation(two):
        score += 0.2
        evidence["affiliation"] = [one, two]
    titles = [r[0] for r in conn.execute(
        "SELECT DISTINCT r1.title FROM record_account x JOIN record r1 ON r1.record_id = x.record_id "
        "JOIN record_account y ON y.account_id = ?2 JOIN record r2 ON r2.record_id = y.record_id "
        "WHERE x.account_id = ?1 AND r1.record_id <> r2.record_id AND r1.site_id <> r2.site_id "
        "AND length(r1.title) > 8 AND lower(r1.title) = lower(r2.title) LIMIT 5", (a, b))]
    if titles:
        score += 0.4
        evidence["titles"] = titles
    files = conn.execute(
        "SELECT count(DISTINCT x.record_id) FROM record_account x JOIN relation l ON l.src = x.record_id "
        "AND l.rel = 'same_file' JOIN record_account y ON y.record_id = l.dst AND y.account_id = ? "
        "WHERE x.account_id = ?", (b, a)).fetchone()[0]
    if files:
        score += 0.4
        evidence["files"] = files
    others = "SELECT DISTINCT o.name_key FROM record_account x JOIN record_account z USING (record_id) " \
             "JOIN account o ON o.account_id = z.account_id WHERE x.account_id = ? AND z.account_id <> x.account_id"
    shared = {r[0] for r in conn.execute(others, (a,))} & {r[0] for r in conn.execute(others, (b,))}
    if shared:
        score += min(0.3, 0.1 * len(shared))
        evidence["coauthors"] = sorted(shared)[:10]
    return round(min(score, 1.0), 2), evidence


def _affiliation(text: str) -> set[str]:
    """What of an affiliation tells it from others: its words that are not those of all of them."""
    common = {"university", "univ", "of", "the", "national", "nat", "natl", "laboratory", "lab", "labs", "institute",
              "inst", "for", "and", "department", "dept", "physics", "science", "college", "state", "de", "di"}
    return {w for w in name_key(text).split() if len(w) > 2 and w not in common}


# -- what the user decides --------------------------------------------------------------------------------------


def person_of(conn: sqlite3.Connection, account_id: int) -> str:
    return conn.execute("SELECT person_id FROM person_account WHERE account_id = ?", (account_id,)).fetchone()[0]


def accounts_of(conn: sqlite3.Connection, person_id: str) -> list[int]:
    return [r[0] for r in conn.execute("SELECT account_id FROM person_account WHERE person_id = ? "
                                       "ORDER BY account_id", (person_id,))]


def decide(conn: sqlite3.Connection, pairs: list[tuple[int, int]], same: bool, origin: str = "manual",
           source: str | None = None) -> None:
    with transaction(conn):
        for a, b in pairs:
            if a == b:
                continue
            conn.execute("INSERT OR REPLACE INTO decision VALUES (?, ?, ?, ?, ?, ?)",
                         (min(a, b), max(a, b), int(same), origin, source, now_iso()))


def join(conn: sqlite3.Connection, config: Config, account_ids: list[int]) -> str:
    """Say that accounts are one person; that replaces any "different" between their persons."""
    if len(set(account_ids)) < 2:
        raise UsageError("joining takes two accounts at least")
    with transaction(conn):
        groups = [accounts_of(conn, p) for p in dict.fromkeys(person_of(conn, a) for a in account_ids)]
        for one, two in itertools.combinations(groups, 2):
            for a, b in itertools.product(one, two):
                conn.execute("DELETE FROM decision WHERE account_a = ? AND account_b = ? AND same = 0",
                             (min(a, b), max(a, b)))
        decide(conn, list(itertools.pairwise(dict.fromkeys(account_ids))), True)
        match(conn, config)
        return person_of(conn, account_ids[0])


def separate(conn: sqlite3.Connection, config: Config, account_id: int) -> str:
    """Say that an account is not of the person it is in: "different" from each of the person's others, or a
    rule would join it again."""
    with transaction(conn):
        rest = [a for a in accounts_of(conn, person_of(conn, account_id)) if a != account_id]
        if not rest:
            raise UsageError("the account is alone already")
        decide(conn, [(account_id, a) for a in rest], False)
        match(conn, config)
        return person_of(conn, account_id)


def differ(conn: sqlite3.Connection, config: Config, account_ids: list[int]) -> None:
    """Say that accounts are each of another person."""
    with transaction(conn):
        decide(conn, list(itertools.combinations(sorted(set(account_ids)), 2)), False)
        match(conn, config)


def snapshot(conn: sqlite3.Connection) -> str:
    """The manual decisions as they are, to go back to (``restore``)."""
    return json.dumps([list(r) for r in conn.execute(
        "SELECT account_a, account_b, same, source, decided_at FROM decision WHERE origin = 'manual'")])


def restore(conn: sqlite3.Connection, config: Config, saved: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM decision WHERE origin = 'manual'")
        conn.executemany("INSERT OR REPLACE INTO decision VALUES (?, ?, ?, 'manual', ?, ?)", json.loads(saved))
        match(conn, config)


def rename(conn: sqlite3.Connection, person_id: str, name: str | None) -> None:
    """Give a person a name of the user's choice; without one, go back to the sites'."""
    with transaction(conn):
        if name:
            conn.execute("UPDATE person SET display_name = ?, named_by_user = 1 WHERE person_id = ?",
                         (name, person_id))
        else:
            conn.execute("UPDATE person SET named_by_user = 0 WHERE person_id = ?", (person_id,))


def set_me(conn: sqlite3.Connection, person_id: str) -> None:
    with transaction(conn):
        conn.execute("UPDATE person SET is_me = (person_id = ?)", (person_id,))


def email_hash(address: str) -> str:
    """An e-mail address as Indico tells it."""
    return hashlib.md5(address.strip().lower().encode(), usedforsecurity=False).hexdigest()


# -- export and import (section 9.5) -------------------------------------------------------------------------------


def export(conn: sqlite3.Connection, everything: bool = False, email: bool = True,
           person_ids: set[str] | None = None) -> dict:
    """Associations as data for another user; only manual decisions unless ``everything``."""
    rows = {r["account_id"]: r for r in conn.execute(
        "SELECT a.account_id, a.key, a.display_name, s.canonical, s.kind, pa.person_id FROM account a "
        "JOIN site s USING (site_id) JOIN person_account pa USING (account_id)")}

    def told(a: int) -> bool:
        return (email or not rows[a]["key"].startswith("email:")) and (
            person_ids is None or rows[a]["person_id"] in person_ids)

    def ref(a: int, name: bool = False) -> dict:
        r = rows[a]
        return {"site": r["canonical"], **({"backend": r["kind"]} if name else {}), "key": r["key"],
                **({"name": r["display_name"]} if name else {})}

    decisions = conn.execute("SELECT * FROM decision WHERE origin = 'manual' OR ?", (int(everything),)).fetchall()
    names = dict(conn.execute("SELECT person_id, display_name FROM person").fetchall())
    groups: dict[str, set[int]] = defaultdict(set)
    if everything:
        for a, r in rows.items():
            groups[r["person_id"]].add(a)
    else:
        for d in decisions:
            if d["same"]:
                groups[rows[d["account_a"]]["person_id"]] |= {d["account_a"], d["account_b"]}
    persons = [{"name": names[p], "accounts": [ref(a, True) for a in sorted(g)]}
               for p, group in groups.items() if len(g := {a for a in group if told(a)}) > 1]
    return {"format": FORMAT, "exported_at": now_iso(),
            "persons": sorted(persons, key=lambda p: (name_key(p["name"]), p["name"])),
            "different": [[ref(d["account_a"]), ref(d["account_b"])] for d in decisions
                          if not d["same"] and told(d["account_a"]) and told(d["account_b"])]}


@dataclass
class ImportPlan:
    """What importing associations would do."""

    source: str
    #: (site, key, site, key, same)
    decisions: list[tuple[str, str, str, str, bool]]
    new: int = 0
    known: int = 0
    #: Contradicted by a manual decision, so without effect: descriptions.
    contradicted: list[str] = field(default_factory=list)
    #: About accounts not known here yet; kept until they are.
    pending: int = 0


def read_import(data, source: str) -> list[tuple[str, str, str, str, bool]]:
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise IndiocdbError(f"{source}: not a file of associations ({FORMAT})")
    out = []
    try:
        for p in data.get("persons", ()):
            refs = [(str(a["site"]), str(a["key"])) for a in p["accounts"]]
            out += [(*a, *b, True) for a, b in itertools.pairwise(refs)]
        out += [(str(a["site"]), str(a["key"]), str(b["site"]), str(b["key"]), False)
                for a, b in data.get("different", ())]
    except (KeyError, TypeError, ValueError):
        raise IndiocdbError(f"{source}: the associations are not as they should be") from None
    return out


def _find(conn: sqlite3.Connection, site: str, key: str) -> int | None:
    row = conn.execute("SELECT account_id FROM account JOIN site USING (site_id) WHERE canonical = ? AND key = ?",
                       (site, key)).fetchone()
    return row[0] if row else None


def plan_import(conn: sqlite3.Connection, config: Config, data, source: str) -> ImportPlan:
    plan = ImportPlan(source, read_import(data, source))
    manual = {(r["account_a"], r["account_b"]): bool(r["same"])
              for r in conn.execute("SELECT * FROM decision WHERE origin = 'manual'")}
    there = {(r["account_a"], r["account_b"], bool(r["same"])) for r in conn.execute("SELECT * FROM decision")}
    hypothetical = [(r["account_a"], r["account_b"], bool(r["same"]), r["origin"])
                    for r in conn.execute("SELECT * FROM decision")]
    names = dict(conn.execute("SELECT account_id, display_name FROM account").fetchall())
    for sa, ka, sb, kb, same in plan.decisions:
        a, b = _find(conn, sa, ka), _find(conn, sb, kb)
        if a is None or b is None:
            plan.pending += 1
            continue
        pair = min(a, b), max(a, b)
        if (*pair, same) in there:
            plan.known += 1
        elif pair not in manual:
            hypothetical.append((*pair, same, "import"))
            plan.new += 1
        else:
            plan.contradicted.append(f"{names[a]} ({sa} {ka}) and {names[b]} ({sb} {kb})")
    refused = cluster(_accounts(conn), hypothetical, config.people_auto).refused
    plan.contradicted += [f"{names[a]} and {names[b]}" for a, b, origin in refused if origin == "import"]
    return plan


def apply_import(conn: sqlite3.Connection, config: Config, plan: ImportPlan) -> Matching:
    with transaction(conn):
        conn.executemany("INSERT OR REPLACE INTO pending_decision VALUES (?, ?, ?, ?, ?, ?, ?)",
                         [(*d[:4], int(d[4]), plan.source, now_iso()) for d in plan.decisions])
        return match(conn, config)


def withdraw_import(conn: sqlite3.Connection, config: Config, source: str) -> int:
    """Undo an import whole; how many decisions that took away."""
    with transaction(conn):
        n = conn.execute("DELETE FROM decision WHERE origin = 'import' AND source = ?", (source,)).rowcount
        n += conn.execute("DELETE FROM pending_decision WHERE source = ?", (source,)).rowcount
        match(conn, config)
    return n


def _apply_pending(conn: sqlite3.Connection) -> None:
    """Turn waiting decisions into real ones where both accounts are known by now.

    Those without a source were the user's own, kept when a site was removed.
    """
    for r in conn.execute("SELECT * FROM pending_decision").fetchall():
        a, b = _find(conn, r["site_a"], r["key_a"]), _find(conn, r["site_b"], r["key_b"])
        if a is None or b is None:
            continue
        origin = "import" if r["source"] else "manual"
        if a != b:
            conn.execute(
                "INSERT INTO decision VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO UPDATE SET same = excluded.same, "
                "origin = excluded.origin, source = excluded.source, decided_at = excluded.decided_at "
                "WHERE decision.origin = 'import'",
                (min(a, b), max(a, b), r["same"], origin, r["source"] or None, r["decided_at"]))
        conn.execute("DELETE FROM pending_decision WHERE site_a = ? AND key_a = ? AND site_b = ? AND key_b = ?",
                     (r["site_a"], r["key_a"], r["site_b"], r["key_b"]))
