# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""Indico sites, through ``annex_indico``: the only module that imports it.

A category's listing is made here with the remote's client rather than by its ``ingest``: that keeps the
events listed earlier in ``category.json`` without saying which are in *this* listing, which is what tells
that an event is gone (section 4.4).  The file written is the same.  Beside it goes

``HOST/categories.json``
    The categories seen and the parent of each: ``category.json`` names the category of every event
    listed below it, but not the way there.

An event that is opened with an access key is opened by the remote (``annex_indico.access``), which also
remembers the key for the event's category, in the dataset's ``.git/config``.
"""

from __future__ import annotations

import re
from datetime import date

from annex_indico import ingest, repo, settings, tree
from annex_indico.client import IndicoError

from .. import IndiocdbError
from ..selector import Selector
from . import annex
from .base import Asked, Backend, Progress, quiet

CATEGORIES_JSON = "categories.json"
ERRORS = (IndicoError, ingest.IngestError, settings.SettingsError, repo.RepoError, tree.TreeError)

#: HTTP statuses that mean a record is not offered (any more), rather than a passing failure.  401 is not
#: one: a token that expired would make everything look gone.
_GONE = re.compile(r": (403|404|410) |: the site shows you no such event")


class Indico(Backend):
    kind = "indico"

    @staticmethod
    def normalize(url: str) -> str:
        try:
            return ingest.target(url).base
        except ingest.IngestError:
            try:
                return settings.normalize(url)
            except settings.SettingsError as exc:
                raise IndiocdbError(str(exc)) from None

    def _client(self, **options):
        cwd = self.top if self.top.exists() else None
        return settings.site(self.site.url, cwd=cwd, **self.access).client(**options)

    def check(self) -> list[str]:
        try:
            client = self._client(retries=1)
            client.get("export/categ/0.json", detail="events", limit=1)
            user = client.who() if client.authenticated else None
        except ERRORS as exc:
            raise IndiocdbError(f"{exc} (see: git indico check {self.site.url})") from None
        keys = [f"access key for {'any event' if k.category is None else f'category:{k.category}'}: from {k.source}"
                for k in client.keys.known]
        if not client.authenticated:
            return ["answers; no token, so only what is public", *keys]
        if not user:
            return ["answers, but the token identifies no one (expired? wrong site?)", *keys]
        name = user.get("full_name") or " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
        return [f"answers; signed in as {name or 'someone without a name'}", *keys]

    def who(self) -> dict | None:
        """The user as the site knows them (section 9.3), or None without a token."""
        try:
            client = self._client(retries=1)
            return client.who() if client.authenticated else None
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None

    def url(self, selector: Selector) -> str:
        return f"{self.site.url}/{selector.kind}/{selector.number}/"

    def from_url(self, url: str) -> Selector:
        try:
            t = ingest.target(url)
        except ingest.IngestError:
            raise self._not_ours(url) from None
        if t.base != self.site.url:
            raise self._not_ours(url)
        return Selector(t.kind, t.number)

    # -- listings

    def count(self, selector, since, until):
        if selector.kind == "event":
            return [(selector.number, "")]
        try:
            events = {int(e["id"]): e for e in self._client().events(selector.number, since, until, "events")}
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        return [(n, "") for n in events]

    def listing(self, category: int, since: date | None, until: date | None, message: str = "",
             progress: Progress = quiet) -> Asked:
        """Bring a category's listing for some days into the dataset; ``found`` is this listing's events."""
        out = Asked()
        paths: dict[str, list[dict]] = {}
        file = f"{self.prefix}/category/{category}/{tree.CATEGORY_JSON}"
        old = annex.read_json(self.top / file)
        progress(f"category {category}")
        try:
            client = self._client()
            try:
                info = client.category(category)
            except IndicoError as exc:
                if exc.status is None:
                    raise
                info = None
                out.warnings.append(f"category {category}: {exc}; described from its events instead")
            listed = {int(e["id"]): e for e in client.events(category, since, until, "events", paths=paths)}
            told = len(out.warnings)
            hidden = ingest.unlisted(client, category, since, until, listed, paths, out.warnings.append)
            out.unsure = len(out.warnings) > told
            listed.update(hidden)
            out.warnings += ingest.remember(self.top, self.site.url, client, list(hidden.values()))
            out.denied = {int(n): why for n, why in client.denied.items()}
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        if info is None:
            info = ingest._category_from(category, paths, old)
        annex.write_json(self.top, file, tree.category_record(self.site.url, info, listed.values(), old))
        self._categories(info, paths)
        out.committed = annex.commit(self.top, message or f"category:{category}")
        out.found, out.requests = sorted(listed), client.requests
        progress(f"category {category}: {len(listed)} events")
        return out

    def _categories(self, info: dict, paths: dict[str, list[dict]]) -> None:
        """Keep where the categories just seen are."""
        file = f"{self.prefix}/{CATEGORIES_JSON}"
        known = (annex.read_json(self.top / file) or {}).get("categories", {})
        merged = {k: dict(v) for k, v in known.items()}

        def chain(steps) -> None:
            above = None
            for step in steps:
                if step.get("id") is None:
                    continue
                keep = merged.setdefault(str(step["id"]), {"id": int(step["id"])})
                if step.get("title"):
                    keep["title"] = step["title"]
                if above is not None:
                    keep["parentid"] = above
                above = int(step["id"])

        for path in paths.values():
            chain(path)
        me = info.get("category") or {}
        if me.get("id") is not None:
            steps = me.get("path") or [*(me.get("parent_path") or ()), me]
            chain(steps if any(str(s.get("id")) == str(me["id"]) for s in steps) else [*steps, me])
            for s in info.get("subcategories") or ():
                chain([me, s])
        data = {"site": self.site.url, "categories": {k: merged[k] for k in sorted(merged, key=int)}}
        annex.write_json(self.top, file, data)

    def taxa(self, progress=quiet, category: int = 0) -> Asked:
        """Bring a category and those just below it into the dataset (the whole tree is not to be had)."""
        progress(f"category {category}")
        try:
            client = self._client()
            info = client.category(category)
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        self._categories(info, {})
        done = annex.commit(self.top, f"Categories below {category}")
        return Asked(found=[int(s["id"]) for s in info.get("subcategories") or ()], requests=client.requests,
                     committed=done)

    def pages(self) -> None:
        try:
            ingest.rerender(self.top, [self.prefix])
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None

    # -- events

    def fetch(self, events: list[int], message: str = "", progress: Progress = quiet) -> Asked:
        """Bring events, with their timetables, into the dataset; files are registered, not downloaded."""
        urls = [self.url(Selector("event", n)) for n in events]
        try:
            reports = ingest.ingest(self.top, urls, ingest.Options(**self.access), progress)
        except ERRORS as exc:
            raise IndiocdbError(str(exc)) from None
        out = Asked(found=list(events))
        locked: set[int] = set()
        for r in reports:
            out.denied.update({int(k): v for k, v in r.denied.items()})
            locked |= {int(n) for n in r.locked}
            out.requests += r.requests
            out.warnings += [w for w in r.warnings if w not in r.denied.values()]
        # one for which the right key is missing is still offered
        out.gone = [n for n, why in out.denied.items() if n not in locked and _GONE.search(why)
                    and "gateway" not in why]
        out.committed = annex.commit(self.top, message or f"{len(events)} events")
        return out

