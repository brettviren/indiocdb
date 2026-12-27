# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The command line (section 10.1).

Data goes to stdout and messages to stderr.  The exit status is 0 for success, 1 for an error and 2 for
wrong usage.  Modules are imported within commands, so that each starts quickly.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import click

from . import Cancelled, IndiocdbError, UsageError, __version__


class _Group(click.Group):
    """Prints our errors as one line, with the exit status that fits."""

    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except UsageError as exc:
            click.echo(f"indiocdb: {exc}", err=True)
            ctx.exit(2)
        except IndiocdbError as exc:
            click.echo(f"indiocdb: {exc}", err=True)
            ctx.exit(1)
        except Cancelled:
            click.echo("indiocdb: cancelled", err=True)
            ctx.exit(1)


@click.group(cls=_Group, context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 110})
@click.version_option(__version__, prog_name="indiocdb")
@click.option("--config", "config_file", type=click.Path(path_type=Path, dir_okay=False),
              help="Settings to use instead of ~/.config/indiocdb/config.toml.")
def main(config_file: Path | None) -> None:
    """A personal catalog of DocDB and Indico sites: fetch, search, views and feeds."""
    os.umask(0o077)  # what is kept here is the user's alone
    if config_file:
        os.environ["INDIOCDB_CONFIG"] = str(config_file.resolve())


# -- helpers ---------------------------------------------------------------------------------------


def _service():
    from .service import Service
    service = Service()
    click.get_current_context().call_on_close(service.close)
    return service


def _note(text: str) -> None:
    click.echo(text, err=True)


def _json(data) -> None:
    click.echo(json.dumps(data, indent=2, ensure_ascii=False))


def _tell():
    """Shows progress on one line of a terminal; nothing when stderr is something else."""
    if not sys.stderr.isatty():
        return None

    def tell(message: str, done: int | None = None, total: int | None = None) -> None:
        count = f" {done}/{total}" if total else ""
        width = os.get_terminal_size(sys.stderr.fileno()).columns - 1
        click.echo("\r\x1b[K" + (message + count)[:width], nl=False, err=True)
    return tell


def _agree(yes: bool):
    def agree(requests: int, what: str) -> bool:
        if yes:
            return True
        if not sys.stdin.isatty():
            _note(f"{what}: about {requests} requests; give --yes to go on")
            return False
        _clear()
        return click.confirm(f"{what}: about {requests} requests. Go on?", err=True)
    return agree


def _clear() -> None:
    if sys.stderr.isatty():
        click.echo("\r\x1b[K", nl=False, err=True)


def _run(service, kind: str, site: str | None = None, *, background: bool = False, yes: bool = False, **args) -> None:
    try:
        job_id, result = service.submit(kind, site, background=background, tell=_tell(), agree=_agree(yes), yes=yes,
                                        **args)
    finally:
        _clear()  # so that an error doesn't follow the progress on its line
    _note(f"job {job_id} queued (indiocdb jobs)" if background else result)


def _listing(service, found, layout: str, as_json: bool, uris: bool = True, coverage=None) -> None:
    from .render.text import listing, records
    if as_json:
        out = {"query": found.query, "total": found.total, "records": [i.json() for i in found.items],
               "notes": found.notes}
        if coverage:
            out["coverage"] = coverage.lines
        _json(out)
        return
    if found.items:
        click.echo(listing(found.items, service.config.zone, layout, uris))
    more = f" of {found.total}" if found.total > len(found.items) else ""
    _note(f"{len(found.items)}{more} records" if more else records(len(found.items)))
    for n in found.notes:
        _note(n)
    if coverage:
        _coverage(coverage)


def _coverage(note) -> None:
    for text in [*note.lines, *note.notes]:
        _note(text)
    if note.missing:
        _note(f"{len(note.missing)} fetches would complete this: indiocdb fetch --query …")


def _together(*options):
    def wrap(f):
        for o in reversed(options):
            f = o(f)
        return f
    return wrap


json_option = click.option("--json", "as_json", is_flag=True, help="Print JSON.")
background_option = click.option("--background", is_flag=True, help="Leave it to a worker process.")
yes_option = click.option("--yes", "-y", is_flag=True, help="Go on with a large fetch without asking.")
stage_options = _together(
    click.option("--text", is_flag=True, help="Download, extract text and index it."),
    click.option("--embed", is_flag=True, help="Also embed the texts, for search by meaning."),
    click.option("--summarize", is_flag=True, help="Also summarize the files and events."),
    click.option("--drop", is_flag=True, help="With --text: free the downloaded content after; the text stays."),
    background_option)
access_options = _together(
    click.option("--access-key-pass", metavar="NAME",
                 help="For Indico events opened with an access key: the entry of pass that has it. It is then "
                      "remembered for the event's category."),
    click.option("--access-key", metavar="KEY", help="The access key itself (kept in the clear; seen in `ps`)."))
window_options = _together(
    click.option("--when", help="A window: today, this-month, 2026-10, -7d..+30d, …"),
    click.option("--since", help="The first day of the window."),
    click.option("--until", help="The last day of the window."))
layout_option = click.option("--layout", type=click.Choice(["list", "agenda", "people"]), default="list",
                             show_default=True)
sort_option = click.option("--sort", default="date", show_default=True,
                           help="date, -date, modified, created, seen or title.")


# -- sites -------------------------------------------------------------------------------------------


@main.group()
def site() -> None:
    """Manage the sites."""


@site.command("add")
@click.argument("name")
@click.argument("url")
@click.option("--backend", type=click.Choice(["docdb", "indico"]), help="If the URL doesn't tell.")
@click.option("--timezone", help="Of the times the site gives without a zone.")
@click.option("--label", help="A short name for people.")
@click.option("--canonical", help="Another identity than the host, where two instances share one.")
@click.option("--dataset", help="An existing dataset to use.")
def site_add(name: str, url: str, **settings) -> None:
    """Add a site to the configuration."""
    s = _service().add_site(name, url, **settings)
    _note(f"{s.name}: {s.backend} at {s.url}, times in {s.timezone}; dataset {s.dataset}")
    _note(f"next: indiocdb site check {s.name}")


@site.command("list")
@json_option
def site_list(as_json: bool) -> None:
    """List the sites."""
    found = _service().sites()
    if as_json:
        _json([s.__dict__ for s in found])
        return
    for s in found:
        click.echo(f"{s.name}  {s.backend}  {s.url}  {s.records} records  asked {s.asked_at or 'never'}")


@site.command("check")
@click.argument("names", nargs=-1)
def site_check(names: tuple[str, ...]) -> None:
    """Sign in to sites (default: all) and tell what works."""
    service = _service()
    bad = 0
    for name in names or service.config.sites:
        try:
            for text in service.check_site(name):
                click.echo(f"{name}: {text}")
            if me := service.me_at(name):
                _note(f"{name}: you seem to be {me.ref} ({me.name}): indiocdb people me {me.ref}")
        except IndiocdbError as exc:
            bad += 1
            _note(f"{name}: {exc}")
    for level, text in service.doctor():
        if "is trusted" in text:
            _note(f"{level}: {text}")
    if bad:
        raise IndiocdbError(f"{bad} of the sites did not work")


@site.command("remove")
@click.argument("name")
@click.confirmation_option(prompt="Forget the site and its part of the index?")
def site_remove(name: str) -> None:
    """Forget a site. Its dataset stays where it is."""
    dataset = _service().remove_site(name)
    _note(f"{name} is forgotten; its dataset stays in {dataset}")


@main.command()
@click.argument("site_name", metavar="SITE")
@click.argument("name", required=False)
@click.option("--remote", is_flag=True, help="Ask the site first.")
@click.option("--category", type=int, default=0, help="With --remote, for Indico: the category to ask for.")
@click.option("--depth", type=int, default=3, show_default=True, help="How deep to show the tree.")
@json_option
def taxa(site_name: str, name: str | None, remote: bool, category: int, depth: int, as_json: bool) -> None:
    """Browse a site's topics or categories, or find those with NAME."""
    service = _service()
    if remote:
        for warning in service.fetch_taxa_told(site_name, category)[1]:
            _note(warning)
    found = service.taxa(site_name, depth=1 if name else depth, name=name)
    if as_json:
        _json([t.json() for t in found])
        return

    def show(items, level: int) -> None:
        for t in items:
            click.echo(f"{'  ' * level}{t.name}  {t.selector or t.number}" + (f"  {t.records} records" if t.records
                                                                             else ""))
            show(t.parts, level + 1)
    show(found, 0)
    if not found:
        _note("nothing known" + ("" if remote else "; --remote asks the site"))


# -- peers -------------------------------------------------------------------------------------------


@main.group("peer")
def peer_group() -> None:
    """Share sites with other indiocdb instances (also: peers)."""


main.add_command(peer_group, "peers")


@peer_group.command("add")
@click.argument("site_name", metavar="SITE")
@click.argument("path")
@click.option("--remote-site", help="What the peer calls the site, if not the same.")
@click.option("--name", help="What to call the peer (default: its host, or taken from the path).")
@click.option("--remote-command", help="What runs indiocdb there, if it isn't found by itself.")
@click.option("--back", metavar="PATH", help="Where the peer finds this instance's dataset, if not as guessed.")
def peer_add(site_name: str, path: str, remote_site: str | None, name: str | None, remote_command: str | None,
             back: str | None) -> None:
    """Make the indiocdb with the dataset at PATH a peer for SITE, and share what each has.

    PATH is a directory, or [USER@]HOST:PATH. If the peer has no such site yet, it is set up there with its
    dataset at PATH. Everything of the site is shared, protected material included.
    """
    from . import peers
    work = _service().work(say=_tell())
    try:
        added = peers.add(work, site_name, path, remote_site, name, remote_command, back)
    finally:
        _clear()
        for w in work.warnings:
            _note(w)
    for s in added.shared:
        _note(str(s))
    _note(f"{added.peer.name} is a peer for {site_name}: indiocdb peers sync {added.peer.name}")
    if added.one_way:
        _note(f"it can't reach this instance, so pull and push from here only ({added.one_way})")


@peer_group.command("list")
@json_option
def peer_list(as_json: bool) -> None:
    """List the peers."""
    from . import peers
    found = peers.chosen(_service().work(), [])
    if as_json:
        _json([{"name": p.name, "site": s.name, "remote_site": p.site or s.name, "path": p.path} for s, p in found])
        return
    for s, p in found:
        click.echo(f"{p.name}  {s.name}  {p.path}" + (f"  ({p.site} there)" if p.site else ""))


@peer_group.command("remove")
@click.argument("name")
@click.option("--site", "site_name", help="Only for this site.")
def peer_remove(name: str, site_name: str | None) -> None:
    """Forget a peer here. What was shared stays, and the peer isn't told."""
    from . import peers
    _note(f"{name} is no longer a peer for {', '.join(peers.remove(_service().work(), name, site_name))}")


def _share(names: tuple[str, ...], site_name: str | None, content: bool, pull: bool, push: bool) -> None:
    from . import peers
    service, bad = _service(), 0
    pairs = peers.chosen(service.work(), names, site_name)
    if not pairs:
        _note("there are no peers; see: indiocdb peer add")
    for site, peer in pairs:
        work = service.work(say=_tell())
        try:
            told = [str(s) for s in peers.share(work, site, peer, pull, push, content)]
        except IndiocdbError as exc:  # the others may do
            bad += 1
            told = [f"{peer.name} {site.name}: {exc}"]
        _clear()
        for line in [*work.warnings, *told]:
            _note(line)
    if bad:
        raise IndiocdbError(f"{bad} of {len(pairs)} did not work")


share_options = _together(
    click.argument("names", metavar="[all|NAME]...", nargs=-1),
    click.option("--site", "site_name", help="Only this site."),
    click.option("--files", "content", is_flag=True, help="Also copy the files' content; else 'get' does when asked."))


@peer_group.command("pull")
@share_options
def peer_pull(names: tuple[str, ...], site_name: str | None, content: bool) -> None:
    """Bring here what peers have (default: all)."""
    _share(names, site_name, content, True, False)


@peer_group.command("push")
@share_options
def peer_push(names: tuple[str, ...], site_name: str | None, content: bool) -> None:
    """Take to peers what is here (default: all)."""
    _share(names, site_name, content, False, True)


@peer_group.command("sync")
@share_options
def peer_sync(names: tuple[str, ...], site_name: str | None, content: bool) -> None:
    """Pull from peers, then push to them (default: all)."""
    _share(names, site_name, content, True, True)


@main.command("peer-serve", hidden=True)
def peer_serve() -> None:
    """Answer a peer's requests on standard input (run by the peer)."""
    from .peers import serve
    serve()


# -- retrieval -------------------------------------------------------------------------------------------


@main.command()
@click.argument("site_name", metavar="SITE", required=False)
@click.argument("selector", required=False)
@click.option("--query", help="Fetch what answering a query needs, over all sites.")
@window_options
@click.option("--depth", type=click.Choice(["list", "full"]), default="full", show_default=True,
              help="list: only a category's listing (Indico).")
@click.option("--versions", type=click.Choice(["latest", "all"]), default="latest", show_default=True)
@click.option("--force", is_flag=True, help="Also what is here and fresh enough.")
@click.option("--files", is_flag=True, help="Also download the files.")
@access_options
@stage_options
@yes_option
@click.option("--dry-run", is_flag=True, help="Show what would be fetched, and stop.")
def fetch(site_name, selector, query, when, since, until, depth, versions, force, dry_run, yes, background,
          access_key_pass, access_key, **stages) -> None:
    """Fetch metadata: SITE and a SELECTOR such as topic:12, category:201, changed or a page's URL."""
    service, access = _service(), _access(access_key_pass, access_key)
    options = {**stages, "force": force, "versions": versions if versions != "latest" else None,
               "depth": depth if depth != "full" else None}
    if query is not None:
        if site_name or when or since or until:
            raise UsageError("--query stands alone: say the site and the days in the query")
        if access:
            raise UsageError("give an access key with SITE and SELECTOR: it is of one site")
        plan = service.plan(query, 0 if force else None, depth)
        for n in plan.notes:
            _note(n)
        if not plan.steps:
            _note("nothing to fetch")
        for step in plan.steps:
            if dry_run:
                click.echo(str(step))
            else:
                _run(service, "fetch", step.site, background=background, yes=yes, selector=str(step.selector),
                     **_window(step.days), **options)
        return
    if not (site_name and selector):
        raise UsageError("give SITE and SELECTOR, or --query")
    chosen, days = service.resolve(site_name, selector), service.days(when, since, until)
    if dry_run:
        e = service.estimate(site_name, chosen, days, depth, force)
        click.echo(f"{e.site} {e.selector}: {e.found} found, {e.todo} to fetch, about {e.requests} requests")
        return
    _run(service, "fetch", site_name, background=background, yes=yes, selector=str(chosen), **_window(days), **options,
         **access)


def _access(entry: str | None, key: str | None) -> dict[str, str]:
    if entry and key:
        raise UsageError("give --access-key-pass or --access-key, not both")
    return {k: v for k, v in (("access_key_pass", entry), ("access_key", key)) if v}


def _window(days) -> dict:
    from .service import window
    return window(days)


@main.command()
@click.argument("site_name", metavar="[SITE]", required=False)
@click.option("--view", help="What a view rests on, instead of what is tracked.")
@access_options
@yes_option
@background_option
def refresh(site_name: str | None, view: str | None, access_key_pass: str | None, access_key: str | None, yes: bool,
            background: bool) -> None:
    """Ask again for what is tracked in the configuration."""
    service, access = _service(), _access(access_key_pass, access_key)
    if access and (view or not site_name):
        raise UsageError("give an access key with SITE: it is of one site")
    options = {"background": background, "tell": _tell(), "agree": _agree(yes)}
    done = service.refresh_view(view, **options) if view else service.refresh(site_name, **options, **access)
    _clear()
    for job_id, result in done:
        _note(result or f"job {job_id} queued")
    if not done:
        _note("nothing to refresh")
    if any(job_id == 0 for job_id, _ in done):
        raise IndiocdbError("some of it failed")


@main.command()
@click.argument("query")
@stage_options
def get(query: str, background: bool, **stages) -> None:
    """Download the files of records here: get 'under:bnl/category/201 when:today type:pdf'."""
    _run(_service(), "get", background=background, query=query, **stages)


@main.command()
@click.argument("query")
@background_option
def drop(query: str, background: bool) -> None:
    """Free the content of downloaded files; what was read from them stays."""
    _run(_service(), "drop", background=background, query=query)


# -- listing -----------------------------------------------------------------------------------------------


@main.command()
@click.argument("query", nargs=-1)
@sort_option
@layout_option
@click.option("--limit", type=int, default=200, show_default=True)
@click.option("--offset", type=int, default=0)
@click.option("--uris/--no-uris", default=True, show_default=True)
@json_option
def ls(query: tuple[str, ...], sort: str, layout: str, limit: int, offset: int, uris: bool, as_json: bool) -> None:
    """List records: ls 'kind:event when:today'."""
    service, text = _service(), " ".join(query)
    _listing(service, service.ls(text, sort, limit, offset), layout, as_json, uris, service.coverage(text))


@main.command()
@click.argument("uri")
@click.option("--text", is_flag=True, help="Also the text of its files.")
@json_option
def show(uri: str, text: bool, as_json: bool) -> None:
    """Show a record, by its URI or its page's URL."""
    from .render.text import detail
    service = _service()
    found = service.show(uri)
    if as_json:
        data = found.json()
        if text:
            data["texts"] = [{"source": t.source, "file": t.label, "tool": t.tool, "units": [
                {"label": label, "heading": heading, "body": body} for label, heading, body, _ in t.units]}
                for t in found.texts]
        _json(data)
    else:
        click.echo(detail(found, service.config.zone, text))


@main.command("open")
@click.argument("uri")
@click.option("--web", is_flag=True, help="The original page, not the file.")
@click.option("--file", "name", help="Which file, by name (default: the main one).")
def open_(uri: str, web: bool, name: str | None) -> None:
    """Open a record's main file, getting it if needed."""
    service = _service()
    record = service.record(uri)
    if web:
        click.launch(record.url)
        return
    files = [f for f in record.files if f.current and (name is None or f.name == name)]
    if not files:
        raise UsageError(f"{uri} has no file" + (f" named {name}" if name else ""))
    chosen = files[0]
    if chosen.path is None:
        click.launch(chosen.url)
        return
    if not chosen.present:
        _run(service, "get", record.site, file=chosen.file_id)
    path = service.safe_path(chosen.file_id)
    if path is None:
        raise IndiocdbError(f"{chosen.name} could not be got")
    _note(chosen.path)
    click.launch(chosen.path)


@main.command()
@click.argument("text", nargs=-1, required=True)
@click.option("--in", "within", default="", help="Search only among what a query names.")
@click.option("--words", "by", flag_value="words", help="By words only.")
@click.option("--meaning", "by", flag_value="meaning", help="By meaning only (needs embeddings).")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--context", type=int, default=0, help="Units to show around each passage, in JSON.")
@json_option
def search(text: tuple[str, ...], within: str, by: str | None, limit: int, context: int, as_json: bool) -> None:
    """Search titles, people, files' texts, minutes and summaries."""
    service = _service()
    _hits(service, service.search(" ".join(text), within, by or "auto", limit, context), as_json, " ".join(text))


@main.command()
@click.argument("uri")
@click.option("--in", "within", default="", help="Only among what a query names.")
@click.option("--limit", type=int, default=10, show_default=True)
@click.option("--all", "everything", is_flag=True, help="Also its own event's other talks.")
@json_option
def similar(uri: str, within: str, limit: int, everything: bool, as_json: bool) -> None:
    """Records nearest in meaning to one (needs embeddings)."""
    service = _service()
    _hits(service, service.similar(uri, limit, everything, within), as_json, uri)


def _hits(service, found, as_json: bool, query: str) -> None:
    from .render.text import hits, records
    if as_json:
        _json({"query": query, "by": found.by, "hits": [h.json() for h in found.hits], "facets": found.facets,
               "notes": found.notes})
        return
    if found.hits:
        click.echo(hits(found.hits, service.config.zone, sys.stdout.isatty()))
    _note(records(len(found.hits)))
    for n in found.notes:
        _note(n)


# -- processing ----------------------------------------------------------------------------------------------


@main.command()
@click.argument("query")
@click.option("--redo", is_flag=True, help="Also those summarized before.")
@click.option("--dry-run", is_flag=True, help="Tell how many, and about how many tokens.")
@background_option
def summarize(query: str, redo: bool, dry_run: bool, background: bool) -> None:
    """Summarize the files, and the events, a query names."""
    service = _service()
    if dry_run:
        plan = service.estimate_summaries(query, redo)
        click.echo(f"{plan.done} to make, about {plan.tokens} tokens; {plan.already} there already, "
                   f"{plan.withheld} records withheld")
        return
    _run(service, "summarize", background=background, query=query, redo=redo)


@main.command()
@click.argument("query", required=False)
@background_option
def embed(query: str | None, background: bool) -> None:
    """Embed the texts (of what a query names, or all) that have no vectors yet."""
    _run(_service(), "embed", background=background, query=query)


@main.command()
@click.argument("query")
@click.option("--redo", is_flag=True, help="Also files read before.")
@background_option
def extract(query: str, redo: bool, background: bool) -> None:
    """Read the text of files that are here."""
    _run(_service(), "extract", background=background, query=query, redo=redo)


@main.command()
@click.argument("site_name", metavar="[SITE]", required=False)
@click.option("--full", is_flag=True, help="Everything, not only what changed.")
@background_option
def index(site_name: str | None, full: bool, background: bool) -> None:
    """Bring the index up to the datasets."""
    _run(_service(), "index", site_name, background=background, full=full)


# -- people ------------------------------------------------------------------------------------------------------


@main.group("people")
def people_group() -> None:
    """Who is who across the sites. ACCOUNT is SITE/KEY, as `people show` prints it."""


def _person(p, as_json: bool) -> None:
    if as_json:
        _json(p.json())
        return
    click.echo(f"{p.name}{' (you)' if p.is_me else ''}  {p.records} records  {p.person_id}")
    for a in p.accounts:
        click.echo(f"  {a.ref}  {a.name}  {a.affiliation or ''}  {a.records} records  [{a.why}]")


@people_group.command("list")
@click.argument("name", required=False, default="")
@click.option("--limit", type=int, default=100, show_default=True)
@json_option
def people_list(name: str, limit: int, as_json: bool) -> None:
    """List persons, those in the most records first."""
    found = _service().people(name, limit)
    if as_json:
        _json([p.json() for p in found])
        return
    for p in found:
        sites = ", ".join(dict.fromkeys(a.site for a in p.accounts))
        click.echo(f"{p.name}{' (you)' if p.is_me else ''}  {p.records} records  {sites}")


@people_group.command("show")
@click.argument("name")
@json_option
def people_show(name: str, as_json: bool) -> None:
    """Show a person's accounts, and why they are joined."""
    _person(_service().person(name), as_json)


@people_group.command("join")
@click.argument("names", nargs=-1, required=True)
def people_join(names: tuple[str, ...]) -> None:
    """Say that persons or accounts are the same person."""
    if len(names) < 2:
        raise UsageError("give two or more")
    _person(_service().join_people(list(names)), False)


@people_group.command("separate")
@click.argument("account")
def people_separate(account: str) -> None:
    """Say that an account is not of the person it is joined to."""
    service = _service()
    _person(service.separate(service.account(account)), False)


@people_group.command("rename")
@click.argument("person")
@click.argument("name", required=False)
def people_rename(person: str, name: str | None) -> None:
    """Give a person the name to show; without NAME, the sites' own again."""
    service = _service()
    p = service.person(person)
    service.rename_person(p.person_id, name)
    _person(service.person(p.person_id), False)


@people_group.command("me")
@click.argument("person")
def people_me(person: str) -> None:
    """Say which person you are, for person:me."""
    service = _service()
    p = service.person(person)
    service.set_me(p.person_id)
    _note(f"you are {p.name}")


@people_group.command("suggest")
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--ask", is_flag=True, help="Decide on them one by one.")
@json_option
def people_suggest(limit: int, ask: bool, as_json: bool) -> None:
    """Names that may be of one person."""
    service = _service()
    cards = service.suggestions(limit)
    if as_json:
        _json([{"name": c.name, "accounts": [a.ref for a in c.accounts], "evidence": c.evidence} for c in cards])
        return
    for c in cards:
        click.echo(f"{c.name}  {len(c.accounts)} accounts, not joined")
        for n, a in enumerate(c.accounts, 1):
            latest = f', latest "{a.latest}"' if a.latest else ""
            click.echo(f" [{n}] {a.ref}  {a.name}  {a.affiliation or ''}  {a.records} records{latest}")
        for e in c.evidence:
            click.echo(f"     {e}")
        if not ask:
            continue
        said = click.prompt("[a] all one person, [1 2] these are the same, [d] all different, [s] skip, [q] stop",
                            default="s", err=True).strip().lower()
        ids = [a.account_id for a in c.accounts]
        if said == "q":
            break
        if said == "a":
            service.join(ids)
        elif said == "d":
            service.differ(ids)
        elif all(w.isdigit() and 0 < int(w) <= len(ids) for w in said.split()) and len(set(said.split())) > 1:
            service.join([ids[int(w) - 1] for w in dict.fromkeys(said.split())])
        elif said != "s":
            _note("not understood; skipped")
    if not cards:
        _note("nothing to decide")


@people_group.command("export")
@click.option("-o", "--output", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--all", "everything", is_flag=True, help="Also what was joined automatically.")
@click.option("--no-email", is_flag=True, help="Leave out accounts known by a hash of their e-mail address.")
@click.option("--query", help="Only persons in what a query names.")
def people_export(output: Path | None, everything: bool, no_email: bool, query: str | None) -> None:
    """Write the decisions on who is who, for a colleague."""
    data = _service().export_people(everything, not no_email, query)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if output:
        output.write_text(text, encoding="utf-8")
    else:
        click.echo(text, nl=False)
    _note(f"{len(data['persons'])} persons, {len(data['different'])} pairs that differ")
    if "email:" in text:
        _note("it has hashes of e-mail addresses, which are easily guessed back: --no-email leaves them out")


@people_group.command("import")
@click.argument("file", type=click.Path(path_type=Path, exists=True, dir_okay=False), required=False)
@click.option("--withdraw", metavar="SOURCE", help="Take back an earlier import, by its file name.")
@click.option("--yes", "-y", is_flag=True)
def people_import(file: Path | None, withdraw: str | None, yes: bool) -> None:
    """Take over decisions someone exported."""
    service = _service()
    if withdraw:
        _note(f"{service.withdraw_import(withdraw)} decisions withdrawn")
        return
    if not file:
        raise UsageError("give a file, or --withdraw")
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise IndiocdbError(f"{file} is not JSON: {exc}") from None
    plan = service.plan_import(data, file.name)
    _note(f"{plan.new} new decisions, {plan.known} known, {plan.pending} about accounts not here yet")
    for text in plan.contradicted:
        _note(f"your own decision stands: {text}")
    if plan.decisions and (yes or click.confirm("Take them over?", err=True)):
        service.import_people(plan)


# -- views ------------------------------------------------------------------------------------------------------


@main.group()
def view() -> None:
    """Saved queries, and their feeds."""


@view.command("save")
@click.argument("name", required=False)
@click.argument("query", required=False)
@click.option("--title")
@click.option("--sort", default=None)
@layout_option
@click.option("--limit", "max_rows", type=int, default=200, show_default=True)
@click.option("--max-age", help="Refresh it when opened, if what it rests on is older: 1h, 2d.")
@click.option("--file", type=click.Path(path_type=Path, exists=True, dir_okay=False), help="Restore views from a file.")
def view_save(name, query, title, sort, layout, max_rows, max_age, file) -> None:
    """Save a view: view save today 'kind:event when:today' --layout agenda."""
    from .query.dates import parse_age
    from .views import View
    service = _service()
    if file:
        _note("saved " + ", ".join(service.load_views(file.read_text(encoding="utf-8"))))
        return
    if not name or query is None:
        raise UsageError("give NAME and QUERY, or --file")
    service.save_view(View(name, title or name, query, sort or "date", max_rows, layout, parse_age(max_age)))


@view.command("list")
@json_option
@click.option("--toml", is_flag=True, help="As text, for `view save --file`.")
def view_list(as_json: bool, toml: bool) -> None:
    """List the views."""
    service = _service()
    if toml:
        click.echo(service.dump_views(), nl=False)
    elif as_json:
        _json([v.__dict__ for v in service.views()])
    else:
        for v in service.views():
            click.echo(f"{v.name}  {v.title}  [{v.layout}]  {v.query}")


@view.command("show")
@click.argument("name")
@click.option("--refresh/--no-refresh", default=True, help="Whether to refresh in the background if too old.")
@json_option
def view_show(name: str, refresh: bool, as_json: bool) -> None:
    """Show what is in a view now."""
    service = _service()
    found = service.open_view(name, refresh)
    _listing(service, found.listing, found.view.layout, as_json, coverage=found.coverage)
    if found.refreshing:
        _note("it is being refreshed in the background (indiocdb jobs)")


@view.command("rm")
@click.argument("name")
def view_rm(name: str) -> None:
    """Remove a view."""
    _service().remove_view(name)


@view.command("feed")
@click.argument("name")
@click.option("--reset", is_flag=True, help="Cancel the addresses given out before.")
@click.option("--base", help="Of the web UI (default: http://127.0.0.1:PORT as configured).")
def view_feed(name: str, reset: bool, base: str | None) -> None:
    """Print the secret addresses of a view's feeds, served by `indiocdb web`."""
    service = _service()
    if reset:
        service.reset_feed(name)
    base = base or f"http://127.0.0.1:{service.config.port}"
    for kind in ("rss", "ics"):
        click.echo(base.rstrip("/") + service.feed_path(name, kind))


@view.command("export")
@click.argument("name")
@click.option("--format", "kind", type=click.Choice(["html", "rss", "ics"]), default="html", show_default=True)
@click.option("-o", "--output", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--include-protected", is_flag=True, help="Also records that not everyone may see.")
@click.option("--detail", type=click.Choice(["events", "contributions"]), default="events", help="For ics.")
@click.option("--documents", is_flag=True, help="For ics: documents too, on the days they changed.")
def view_export(name, kind, output, include_protected, detail, documents) -> None:
    """Write a view as a file for a web server or a colleague."""
    options = {"detail": detail, "documents": documents} if kind == "ics" else {}
    text, left = _service().export_view(name, kind, include_protected, **options)
    if output:
        output.write_text(text, encoding="utf-8", newline="")
    else:
        click.echo(text, nl=False)
    if left:
        _note(f"{left} protected records are left out (--include-protected)")


# -- state ---------------------------------------------------------------------------------------------------------


@main.command()
@json_option
def status(as_json: bool) -> None:
    """What is here."""
    found = _service().status()
    if as_json:
        _json(found)
        return
    for s in found["sites"]:
        click.echo(f"{s['name']}: {s['records']} records, asked {s['asked_at'] or 'never'}")
    click.echo("records: " + (", ".join(f"{n} {k}s" for k, n in found["records"].items()) or "none")
               + (f" ({found['gone']} gone from their sites)" if found["gone"] else ""))
    click.echo(f"files: {found['files']}, of which {found['files_here']} here and {found['files_read']} read")
    click.echo(f"texts: {found['texts']}, of which {found['texts_embedded']} embedded; {found['summaries']} summaries")
    click.echo(f"people: {found['persons']}, {found['suggestions']} suggestions")
    click.echo(f"views: {found['views']}; jobs queued or running: {found['jobs']}")


@main.command()
@click.argument("site_name", metavar="[SITE]", required=False)
@click.option("--query", help="What a query rests on.")
@click.option("--events", is_flag=True, help="Also each Indico event fetched.")
@click.option("--limit", type=int, default=50, show_default=True)
@json_option
def coverage(site_name: str | None, query: str | None, events: bool, limit: int, as_json: bool) -> None:
    """What the sites were asked for, and when."""
    service = _service()
    if query is not None:
        note = service.coverage(query)
        if as_json:
            _json({"lines": note.lines, "missing": [str(s) for s in note.missing], "notes": note.notes})
            return
        for text in [*note.lines, *note.notes, *(f"missing: {s}" for s in note.missing)]:
            click.echo(text)
        return
    found = service.coverage_log(site_name, limit, events)
    if as_json:
        _json(found)
        return
    for c in found:
        days = f"  {c['first_day'] or ''}..{c['last_day'] or ''}" if c["first_day"] or c["last_day"] else ""
        click.echo(f"{c['asked_at']}  {c['site']}  {c['selector']}{days}  {c['depth']}  {c['state']}"
                   + (f"  {c['found']} found" if c["found"] is not None else "") + (f"  {c['error']}" if c["error"]
                                                                                    else ""))


@main.command()
@click.argument("job_id", type=int, required=False)
@click.option("--cancel", is_flag=True, help="Stop the job after its present batch.")
@click.option("--limit", type=int, default=20, show_default=True)
@json_option
def jobs(job_id: int | None, cancel: bool, limit: int, as_json: bool) -> None:
    """Show jobs, or cancel one."""
    service = _service()
    if cancel:
        if job_id is None:
            raise UsageError("which job?")
        service.cancel(job_id)
    found = [service.job(job_id)] if job_id is not None else service.jobs(limit)
    if as_json:
        _json([j.json() for j in found])
        return
    for j in found:
        count = f" {j.done}/{j.total}" if j.total else ""
        click.echo(f"{j.job_id}  {j.state}  {j.what}  {j.error or j.message or j.result}{count}")


@main.command()
def doctor() -> None:
    """Look for what is wrong or missing."""
    problems = 0
    for level, text in _service().doctor():
        click.echo(f"{level}: {text}")
        problems += level == "problem"
    if problems:
        raise IndiocdbError(f"{problems} problems")


# -- interfaces ----------------------------------------------------------------------------------------------------


@main.command()
@click.option("--port", type=int, help="Default: [web] port, 8765.")
@click.option("--open/--no-open", "launch", default=True, show_default=True, help="Open a browser.")
def web(port: int | None, launch: bool) -> None:
    """Serve the web UI on this computer."""
    try:
        from .web.serve import serve
    except ImportError:
        raise IndiocdbError("the web UI needs the extra indiocdb[web]") from None
    serve(port, launch)


@main.command()
def tui() -> None:
    """Start the terminal UI."""
    try:
        from .tui.app import run
    except ImportError:
        raise IndiocdbError("the terminal UI needs the extra indiocdb[tui]") from None
    run()


@main.command(hidden=True)
@click.option("--job", "job_id", type=int)
def worker(job_id: int | None) -> None:
    """Do the queued jobs (started by whoever queues one)."""
    from . import config, jobs
    if job_id is None:
        jobs.worker(config.load())
        return
    from .service import perform
    service = _service()
    try:
        jobs.run(service.conn, service.config, job_id, perform)
    except (IndiocdbError, Cancelled):
        pass  # the job's row says it
