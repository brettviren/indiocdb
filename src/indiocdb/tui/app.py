# SPDX-FileCopyrightText: 2026 Brett Viren
# SPDX-License-Identifier: GPL-3.0-or-later

"""The terminal UI (section 10.3).

Everything that may take a while runs in a thread with a ``Service`` (so an SQLite connection) of its own;
the screen is touched only from the app's own thread.  Fetches and downloads are jobs, as in the web UI.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import Button, DataTable, Footer, Header, Input, Label, OptionList, Static, Tree
from textual.widgets.option_list import Option

from .. import IndiocdbError
from ..config import Config
from ..render import text as layouts
from ..search import OFF, ON
from ..service import Service, person_query, window
from ..views import View

HELP = """\
/  search the texts            :  list what a query names
Enter  open the record         o  open its file (gets it if needed)
O  open the original page      g  get its files, and read them
f  fetch                       s  save the query as a view
m  records similar to this     r  refresh the view, or fetch what is missing
P  people                      J  jobs
Tab  next pane                 q  quit

A query: person:"Jane Doe" when:this-month (kind:document or has:file)"""


class Ask(ModalScreen[dict | None]):
    """One or more lines to fill in."""

    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, title: str, fields: dict[str, tuple[str, str]], note: str = "") -> None:
        super().__init__()
        self.title_, self.fields, self.note = title, fields, note

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog"):
            yield Label(Text(self.title_, style="bold"))
            for name, (label, value) in self.fields.items():
                yield Label(Text(label))
                yield Input(value, id=name)
            if self.note:
                yield Static(Text(self.note, style="dim"))

    def on_mount(self) -> None:
        self.query(Input).first().focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        inputs = list(self.query(Input))
        after = inputs.index(event.input) + 1
        if after < len(inputs):
            inputs[after].focus()
        else:
            self.dismiss({i.id: i.value.strip() for i in inputs})


class Tell(ModalScreen[bool]):
    """Something to read; or, with ``question``, to agree to."""

    BINDINGS = [Binding("escape,q", "dismiss(False)", "Close"), Binding("y", "dismiss(True)", "Yes", show=False),
                Binding("n", "dismiss(False)", "No", show=False)]

    def __init__(self, text: str, question: bool = False) -> None:
        super().__init__()
        self.text, self.question = text, question

    def compose(self) -> ComposeResult:
        with VerticalScroll(classes="dialog"):
            yield Static(Text(self.text))
            if self.question:
                with Horizontal(classes="buttons"):
                    yield Button("Yes (y)", id="yes", variant="primary")
                    yield Button("No (n)", id="no")
            else:
                yield Static(Text("Esc closes this", style="dim"))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")


class _Page(Screen):
    BINDINGS = [Binding("escape", "app.pop_screen", "Back")]

    @property
    def main(self) -> Indiocdb:
        return self.app  # type: ignore[return-value]


class RecordPage(_Page):
    """Everything there is to say of a record."""

    BINDINGS = [Binding("o", "app.open_file", "Open file"), Binding("O", "app.open_page", "Original"),
                Binding("g", "app.get", "Get files"), Binding("t", "text", "Texts")]

    def __init__(self, uri: str) -> None:
        super().__init__()
        self.uri, self.texts = uri, False

    def compose(self) -> ComposeResult:
        with VerticalScroll():
            yield Static(id="detail")
        yield OptionList(id="linked")
        yield Footer()

    def on_mount(self) -> None:
        self.load()

    def action_text(self) -> None:
        self.texts = not self.texts
        self.load()

    def load(self) -> None:
        def get(s: Service):
            found = s.show(self.uri)
            if found.record.depth == "list" and not found.record.gone_at:
                s.submit("fetch", found.record.site, selector=found.record.url)
            return found, layouts.detail(found, s.config.zone, self.texts)
        self.main.ask(get, self.show_detail)

    def show_detail(self, got) -> None:
        found, text = got
        if found.record.depth == "list":
            text = "Only the listing of this was here; the rest is being fetched (J: jobs).\n\n" + text
        self.query_one("#detail", Static).update(Text(text))
        linked = self.query_one("#linked", OptionList)
        linked.clear_options()
        if found.record.parent:
            linked.add_option(Option(Text(f"part of: {found.record.parent[1]}"), found.record.parent[0]))
        seen = {found.record.parent[0]} if found.record.parent else set()
        for kind, r in [("", p) for p in found.parts] + found.relations:
            if r.uri not in seen:
                seen.add(r.uri)
                linked.add_option(Option(Text(f"{kind}: {r.title}" if kind else f"  {r.title}  {layouts.names(r)}"),
                                         r.uri))
        linked.display = linked.option_count > 0

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.app.push_screen(RecordPage(event.option.id))


class JobsPage(_Page):
    """What was asked for, and how it goes."""

    BINDINGS = [Binding("c", "cancel", "Cancel job"), Binding("y", "anyway", "Try again, agreeing")]

    def compose(self) -> ComposeResult:
        yield DataTable(cursor_type="row", id="jobs")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Job", "State", "What", "How it goes")
        self.load()
        self.set_interval(1.5, self.load)

    def load(self) -> None:
        self.main.ask(lambda s: s.jobs(50), self.fill)

    def fill(self, jobs) -> None:
        table = self.query_one(DataTable)
        row = table.cursor_row
        table.clear()
        for j in jobs:
            count = f" {j.done}/{j.total}" if j.total else ""
            table.add_row(str(j.job_id), j.state, Text(j.what), Text((j.error or j.message or j.result) + count),
                          key=str(j.job_id))
        if jobs:
            table.move_cursor(row=min(row, len(jobs) - 1))

    def _chosen(self) -> int | None:
        table = self.query_one(DataTable)
        if not table.row_count:
            return None
        return int(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)

    def action_cancel(self) -> None:
        if (job := self._chosen()) is not None:
            self.main.ask(lambda s: s.cancel(job), lambda _: self.load())

    def action_anyway(self) -> None:
        if (job := self._chosen()) is not None:
            def again(s: Service):
                j = s.job(job)
                if not j.active:
                    s.submit(j.kind, j.site, **{**j.args, "yes": True})
            self.main.ask(again, lambda _: self.load())


class PeoplePage(_Page):
    """Persons, their accounts, and what is to be decided (section 9.4)."""

    BINDINGS = [Binding("/", "find", "Find"), Binding("s", "suggestions", "To decide"), Binding("u", "undo", "Undo")]

    def __init__(self) -> None:
        super().__init__()
        self.saved: list[str] = []
        self.name_ = ""

    def compose(self) -> ComposeResult:
        yield DataTable(cursor_type="row", id="persons")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Name", "Records", "Sites")
        self.load()

    def on_screen_resume(self) -> None:
        self.load()

    def load(self) -> None:
        self.main.ask(lambda s: s.people(self.name_, 300), self.fill)

    def fill(self, people) -> None:
        table = self.query_one(DataTable)
        table.clear()
        for p in people:
            table.add_row(Text(p.name + (" (you)" if p.is_me else "")), str(p.records),
                          Text(", ".join(dict.fromkeys(a.label for a in p.accounts))), key=p.person_id)

    def action_find(self) -> None:
        def then(got) -> None:
            if got:
                self.name_ = got["name"]
                self.load()
        self.app.push_screen(Ask("Find a person", {"name": ("Name (empty: everyone)", self.name_)}), then)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self.app.push_screen(PersonPage(event.row_key.value, self.decide))

    def action_suggestions(self) -> None:
        self.app.push_screen(SuggestionsPage(self.decide))

    def decide(self, do: Callable[[Service], object], then: Callable) -> None:
        """Do something to the decisions, so that it can be undone."""
        def both(s: Service):
            before = s.decisions()
            out = do(s)
            return before, out

        def done(got) -> None:
            self.saved.append(got[0])
            self.notify("Done; u undoes it")
            then(got[1])
        self.main.ask(both, done)

    def action_undo(self) -> None:
        self.undo(lambda _: self.load())

    def undo(self, then: Callable) -> None:
        if not self.saved:
            self.notify("Nothing to undo")
            return
        saved = self.saved.pop()
        self.main.ask(lambda s: s.undo(saved), then)


class PersonPage(_Page):
    """One person: why their accounts are joined, and their records."""

    BINDINGS = [Binding("x", "separate", "Separate account"), Binding("a", "add", "Add someone"),
                Binding("n", "rename", "Rename"), Binding("e", "me", "This is me"),
                Binding("l", "records", "Their records")]

    def __init__(self, person_id: str, decide: Callable) -> None:
        super().__init__()
        self.person_id, self.decide, self.person = person_id, decide, None

    def compose(self) -> ComposeResult:
        yield Static(id="who")
        yield DataTable(cursor_type="row", id="accounts")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Site", "Name there", "Affiliation", "Records", "Joined because")
        self.load()

    def load(self, _=None) -> None:
        self.main.ask(lambda s: s.person(self.person_id), self.fill)

    def fill(self, p) -> None:
        self.person = p
        self.query_one("#who", Static).update(Text(f"{p.name}{' (you)' if p.is_me else ''}   "
                                                   f"{layouts.records(p.records)}", style="bold"))
        table = self.query_one(DataTable)
        table.clear()
        for a in p.accounts:
            table.add_row(a.label, Text(a.name), Text(a.affiliation or ""), str(a.records),
                          "" if a.why == "alone" else a.why, key=str(a.account_id))

    def action_separate(self) -> None:
        if self.person is None or len(self.person.accounts) < 2:
            self.notify("There is only one account")
            return
        account = self.person.accounts[self.query_one(DataTable).cursor_row].account_id
        self.decide(lambda s: s.separate(account), self.load)

    def action_add(self) -> None:
        def then(got) -> None:
            if got and got["name"]:
                self.decide(lambda s: s.join([self.person.accounts[0].account_id,
                                              *(a.account_id for a in s.person(got["name"]).accounts)]), self.load)
        self.app.push_screen(Ask("Who is the same person?", {"name": ("Name, or SITE/KEY of an account", "")}), then)

    def action_rename(self) -> None:
        def then(got) -> None:
            if got:
                self.main.ask(lambda s: s.rename_person(self.person_id, got["name"] or None), self.load)
        self.app.push_screen(Ask("Show them as", {"name": ("Name (empty: the sites' own)", self.person.name)}), then)

    def action_me(self) -> None:
        self.main.ask(lambda s: s.set_me(self.person_id), self.load)

    def action_records(self) -> None:
        self.main.back_to_list()
        self.main.list(person_query(self.person_id))


class SuggestionsPage(_Page):
    """One name at a time: who of these is one person?"""

    BINDINGS = [Binding("a", "all", "All one person"), Binding("d", "different", "All different"),
                Binding("space", "tick", "Tick"), Binding("j", "ticked", "The ticked are one person"),
                Binding("s", "skip", "Skip")]

    def __init__(self, decide: Callable) -> None:
        super().__init__()
        self.decide, self.cards, self.at, self.ticks = decide, [], 0, set()

    def compose(self) -> ComposeResult:
        yield Static(id="card")
        yield DataTable(cursor_type="row", id="choices")
        yield Static(id="evidence")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("", "Site", "Name", "Affiliation", "Records", "Latest")
        self.load()

    def load(self, _=None) -> None:
        self.main.ask(lambda s: s.suggestions(200), self.fill)

    def fill(self, cards) -> None:
        self.cards, self.at, self.ticks = cards, min(self.at, max(0, len(cards) - 1)), set()
        self.draw()

    @property
    def card(self):
        return self.cards[self.at] if self.cards else None

    def draw(self) -> None:
        table = self.query_one(DataTable)
        row = table.cursor_row
        table.clear()
        c = self.card
        title = f"{c.name}   {len(c.accounts)} accounts, not joined   ({self.at + 1} of {len(self.cards)})" if c \
            else "Nothing to decide"
        self.query_one("#card", Static).update(Text(title, style="bold"))
        self.query_one("#evidence", Static).update(Text("\n".join(c.evidence) if c else ""))
        for a in c.accounts if c else ():
            table.add_row("x" if a.account_id in self.ticks else "", a.label, Text(a.name), Text(a.affiliation or ""),
                          str(a.records), Text(a.latest or ""), key=str(a.account_id))
        if c:
            table.move_cursor(row=min(row, len(c.accounts) - 1))

    def _ids(self) -> list[int]:
        return [a.account_id for a in self.card.accounts] if self.card else []

    def action_all(self) -> None:
        if ids := self._ids():
            self.decide(lambda s: s.join(ids), self.load)

    def action_different(self) -> None:
        if ids := self._ids():
            self.decide(lambda s: s.differ(ids), self.load)

    def action_tick(self) -> None:
        if self.card:
            self.ticks ^= {self.card.accounts[self.query_one(DataTable).cursor_row].account_id}
            self.draw()

    def action_ticked(self) -> None:
        ids = sorted(self.ticks)
        if len(ids) < 2:
            self.notify("Tick two or more with space")
            return
        self.decide(lambda s: s.join(ids), self.load)

    def action_skip(self) -> None:
        if self.cards:
            self.at, self.ticks = (self.at + 1) % len(self.cards), set()
            self.draw()


class Indiocdb(App):
    """The main screen: what there is on the left, a list on the right, a preview below it."""

    TITLE = "indiocdb"
    CSS = """
    #tree { width: 34; border-right: solid $panel; }
    #list { height: 2fr; } #about { height: auto; max-height: 5; color: $text-muted; padding: 0 1; }
    #preview { height: 1fr; border-top: solid $panel; padding: 0 1; }
    #linked { height: auto; max-height: 40%; border-top: solid $panel; }
    #detail, #who, #card, #evidence { padding: 0 1; } #evidence { height: auto; max-height: 12; color: $text-muted; }
    #accounts, #choices { height: auto; max-height: 60%; margin: 1 0; }
    Ask, Tell { align: center middle; }
    .dialog { width: 84; max-width: 95%; height: auto; max-height: 85%; padding: 1 2; background: $surface;
              border: round $primary; }
    .buttons { height: auto; margin-top: 1; } .buttons Button { margin-right: 2; }
    """
    BINDINGS = [
        Binding("/", "search", "Search"), Binding(":", "query", "Query"),
        Binding("o", "open_file", "Open file"), Binding("O", "open_page", "Original", show=False),
        Binding("g", "get", "Get files"), Binding("f", "fetch", "Fetch"), Binding("s", "save", "Save view"),
        Binding("m", "similar", "Similar", show=False), Binding("r", "refresh", "Refresh"),
        Binding("P", "people", "People"), Binding("J", "jobs", "Jobs"), Binding("?", "help", "Help"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, config: Config | None = None) -> None:
        super().__init__()
        self.settings = config
        self.query_text = "kind:event when:this-week"
        #: The view that is shown, if it is one.
        self.view: View | None = None
        #: What each row of the list is: a record and the passages that matched.
        self.rows: dict[str, tuple] = {}
        self.missing: list = []
        self.zone = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            yield Tree("indiocdb", id="tree")
            with Vertical():
                yield Static(id="about")
                yield DataTable(id="list", cursor_type="row")
                with VerticalScroll(id="preview"):
                    yield Static(id="passage")
        yield Footer()

    def on_mount(self) -> None:
        self.main_list.add_columns("When", "Site", "Title", "Who")
        tree = self.main_tree
        tree.show_root = False
        self.load_tree()
        self.list(self.query_text)
        tree.focus()

    @property
    def main_list(self) -> DataTable:
        return self.screen_stack[0].query_one("#list", DataTable)

    @property
    def main_tree(self) -> Tree:
        return self.screen_stack[0].query_one("#tree", Tree)

    def _set(self, name: str, text: Text) -> None:
        self.screen_stack[0].query_one(name, Static).update(text)

    # -- work in threads

    @work(thread=True)
    def ask(self, do: Callable[[Service], object], then: Callable | None = None) -> None:
        """Do something with a service, away from the screen; then show what came of it."""
        try:
            with Service(self.settings) as s:
                out = do(s)
        except IndiocdbError as exc:
            self.call_from_thread(self.notify, str(exc), severity="error", timeout=10, markup=False)
            return
        if then:
            self.call_from_thread(then, out)

    # -- the tree

    def load_tree(self) -> None:
        self.ask(lambda s: (s.views(), s.config.sites.values(), s.people("", 30)), self.fill_tree)

    def fill_tree(self, got) -> None:
        views, sites, people = got
        tree = self.main_tree
        tree.clear()
        node = tree.root.add("Views", expand=True)
        for v in views:
            node.add_leaf(Text(v.title), ("view", v.name))
        node = tree.root.add("Sites", expand=True)
        for s in sites:
            node.add(Text(s.label), ("site", s.name, None))
        node = tree.root.add("People")
        for p in people:
            node.add_leaf(Text(p.name), ("query", person_query(p.person_id)))
        tree.root.expand()

    def on_tree_node_expanded(self, event: Tree.NodeExpanded) -> None:
        node, data = event.node, event.node.data
        if not data or data[0] not in ("site", "taxon") or node.children:
            return
        site, below = data[1], data[2]

        def fill(taxa) -> None:
            if node.children:
                return
            for t in taxa:
                label = Text(t.name)
                label.append(f"  {t.records}" if t.records else "", "dim")
                add = node.add if t.children else node.add_leaf
                add(label, ("taxon", site, (t.kind, t.number), t.query, t.selector))
            if not taxa:
                node.add_leaf(Text("nothing known; f fetches", style="dim"))
        self.ask(lambda s: s.taxa(site, below), fill)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        data = event.node.data
        if not data:
            return
        if data[0] == "view":
            self.show_view(data[1])
        elif data[0] == "query":
            self.list(data[1])
        elif data[0] == "taxon":
            self.list(f"{data[3]} kind:event,document", "-date")
        elif data[0] == "site":
            self.list(f"site:{data[1]} kind:event,document", "-date")

    # -- the list

    def back_to_list(self) -> None:
        while len(self.screen_stack) > 1:
            self.pop_screen()

    def list(self, query: str, sort: str = "date") -> None:
        def then(got) -> None:
            self.query_text, self.view = query, None
            self.show_listing(*got)
        self.ask(lambda s: (s.ls(query, sort, 500), s.coverage(query), s.config.zone), then)

    def show_view(self, name: str) -> None:
        def then(got) -> None:
            found, zone = got
            self.view, self.query_text = found.view, found.view.query
            self.show_listing(found.listing, found.coverage, zone, found.view.layout, found.view.title,
                              "being refreshed (J: jobs)" if found.refreshing else "")
        self.ask(lambda s: (s.open_view(name), s.config.zone), then)

    def show_listing(self, found, note, zone, layout: str = "list", title: str = "", more: str = "") -> None:
        self.zone, self.missing = zone, note.missing
        lines = [f"{title or found.query or 'everything'}   {layouts.records(found.total)}"]
        lines += [*found.notes, *note.lines, *note.notes, *([more] if more else [])]
        if note.missing:
            lines.append("r fetches what is missing")
        self._set("#about", Text("\n".join(lines)))
        table = self.main_list
        table.clear()
        self.rows = {}
        if layout == "agenda":
            for day, nodes in layouts.agenda(found.items):
                table.add_row(Text(layouts.day_name(day), style="bold"), "", "", "")
                self.add_nodes(nodes, 0)
        elif layout == "people":
            for name, _, theirs in layouts.by_person(found.items):
                table.add_row("", "", Text(name, style="bold"), layouts.records(len(theirs)))
                for i in theirs:
                    self.add(i, layouts.when(i, zone))
        else:
            for i in found.items:
                self.add(i, layouts.when(i, zone))
        self.focus_list()

    def add_nodes(self, nodes, depth: int) -> None:
        for n in nodes:
            self.add(n.item, "…" if n.continued else layouts.clock(n.item.start_at, self.zone), depth)
            self.add_nodes(n.parts, depth + 1)

    def add(self, item, when: str, depth: int = 0, passages=()) -> None:
        key = f"{len(self.rows)}"
        self.rows[key] = (item, passages)
        style = "dim" if item.gone_at or item.depth == "list" else ""
        self.main_list.add_row(when, item.label, Text("  " * depth + (item.title or item.uri), style=style),
                               Text(layouts.names(item, 2)), key=key)

    def focus_list(self) -> None:
        table = self.main_list
        if self.rows and len(self.screen_stack) == 1:
            table.focus()
        if not self.rows:
            self._set("#passage", Text(""))

    def current(self):
        """The record the user means: that of the open page, else that of the list's row."""
        if isinstance(self.screen, RecordPage):
            return self.screen.uri
        table = self.main_list
        if not table.row_count:
            return None
        got = self.rows.get(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
        return got[0].uri if got else None

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id != "list":
            return
        got = self.rows.get(event.row_key.value) if event.row_key else None
        self._set("#passage", self.preview(*got) if got else Text(""))

    def preview(self, item, passages) -> Text:
        out = Text(item.title, style="bold")
        facts = [layouts.when(item, self.zone), item.location, layouts.names(item, 8), " / ".join(item.where)]
        out.append("\n" + "   ".join(f for f in facts if f), "dim")
        if passages:
            for p in passages:
                file = f"{p.file.name}, " if p.file else ""
                label = f"summary by {p.tool}" if p.source == "summary" else p.label
                out.append(f"\n\n{file}{label}" + (f": {p.heading}" if p.heading else "") + "\n", "bold")
                for n, part in enumerate(p.snippet.replace(OFF, ON).split(ON)):
                    out.append(part, "reverse" if n % 2 else "")
        else:
            if item.abstract:
                out.append("\n\n" + item.abstract)
            if item.summary:
                out.append(f"\n\nSummary, written by a machine ({item.summary.model})\n", "bold")
                out.append(item.summary.text)
        files = [f for f in item.files if f.current]
        if files:
            state = {f.name: "link" if f.path is None else "here" if f.present else "not here" for f in files}
            out.append("\n\n" + "\n".join(f"{name}  {told}" for name, told in state.items()))
        return out

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "list" and (uri := self.current()):
            self.push_screen(RecordPage(uri))

    def show_hits(self, title: str, got) -> None:
        found, zone = got
        self.zone, self.missing, self.view = zone, [], None
        self._set("#about", Text("\n".join([f"{title}   {layouts.records(len(found.hits))}, by "
                                            f"{' and '.join(found.by)}", *found.notes])))
        self.main_list.clear()
        self.rows = {}
        for h in found.hits:
            self.add(h.record, layouts.when(h.record, zone), passages=h.passages)
        self.focus_list()

    # -- actions

    def check_action(self, action: str, parameters) -> bool | None:
        """The list's own keys do nothing while another page is open."""
        own = ("search", "query", "fetch", "save", "similar", "refresh", "people", "jobs")
        return len(self.screen_stack) == 1 or action not in own

    def action_help(self) -> None:
        self.push_screen(Tell(HELP))

    def action_people(self) -> None:
        self.push_screen(PeoplePage())

    def action_jobs(self) -> None:
        self.push_screen(JobsPage())

    def action_search(self) -> None:
        def then(got) -> None:
            if got and got["text"]:
                self.ask(lambda s: (s.search(got["text"], got["within"], limit=50), s.config.zone),
                         partial(self.show_hits, got["text"]))
        self.push_screen(Ask("Search", {"text": ("For", ""), "within": ("Among (a query; empty: everything)", "")}),
                         then)

    def action_query(self) -> None:
        def then(got) -> None:
            if got is not None:
                self.list(got["query"])
        self.push_screen(Ask("List", {"query": ("Query", self.query_text)}, HELP.rpartition("\n")[2]), then)

    def action_similar(self) -> None:
        if uri := self.current():
            self.ask(lambda s: (s.similar(uri, 30), s.config.zone), partial(self.show_hits, "Similar records"))

    def action_open_page(self) -> None:
        if uri := self.current():
            self.ask(lambda s: s.record(uri).url, self.launch)

    def launch(self, target: str) -> None:
        import click
        click.launch(target)

    def action_open_file(self) -> None:
        uri = self.current()
        if not uri:
            return

        def find(s: Service):
            files = [f for f in s.record(uri).files if f.current]
            if not files:
                raise IndiocdbError("it has no file")
            f = files[0]
            if f.path is None:
                return f.url
            if not f.present:
                self.call_from_thread(self.notify, f"getting {f.name}", markup=False)
                s.submit("get", s.record(uri).site, background=False, file=f.file_id)
            if s.safe_path(f.file_id) is None:
                raise IndiocdbError(f"{f.name} could not be got")
            return f.path
        self.ask(find, self.launch)

    def _queued(self, _=None) -> None:
        self.notify("Queued (J: jobs)")

    def action_get(self) -> None:
        if uri := self.current():
            self.ask(lambda s: s.submit("get", s.record(uri).site, uris=[uri], deep=True, text=True), self._queued)

    def action_fetch(self) -> None:
        node = self.main_tree.cursor_node
        data = node.data if node and node.data and node.data[0] in ("site", "taxon") else None
        site = data[1] if data else next(iter(self._sites()), "")
        selector = data[4] or "" if data and data[0] == "taxon" else ""

        def then(got) -> None:
            if got:
                self.ask(partial(self._estimate, got), partial(self._agree, got))
        self.push_screen(Ask("Fetch", {"site": ("Site", site), "selector": ("What: topic:12, category:201, a page's "
                                                                            "address, …", selector),
                                       "when": ("Days: this-month, -7d..+30d, … (empty: any)", ""),
                                       "text": ("With the text of its files? (y)", "")}), then)

    def _sites(self) -> list[str]:
        from .. import config
        return [*(self.settings or config.load()).sites]

    def _estimate(self, got: dict, s: Service):
        selector, days = s.resolve(got["site"], got["selector"]), s.days(got["when"] or None)
        return selector, days, s.estimate(got["site"], selector, days), s.config.limits.confirm_requests

    def _agree(self, got: dict, found) -> None:
        selector, days, e, limit = found

        def go(yes: bool | None) -> None:
            if yes:
                self.ask(lambda s: s.submit("fetch", got["site"], selector=str(selector), **window(days), yes=True,
                                            text=got["text"].lower().startswith("y")), self._queued)
        if e.requests > limit:
            self.push_screen(Tell(f"{e.found} found, {e.todo} to fetch: about {e.requests} requests. Go on?", True), go)
        else:
            go(True)

    def action_refresh(self) -> None:
        if self.view is not None:
            name = self.view.name
            self.ask(lambda s: s.refresh_view(name, background=True), self._queued)
        elif self.missing:
            steps = self.missing
            self.ask(lambda s: s.fetch_steps(steps), self._queued)
        else:
            self.list(self.query_text)

    def action_save(self) -> None:
        def then(got) -> None:
            if got and got["name"]:
                from ..query.dates import parse_age
                self.ask(lambda s: s.save_view(View(got["name"], got["title"] or got["name"], got["query"],
                                                    layout=got["layout"] or "list",
                                                    max_age=parse_age(got["age"] or None))),
                         lambda _: self.load_tree())
        self.push_screen(Ask("Save as a view", {
            "name": ("Name", ""), "title": ("Title", ""), "query": ("Query", self.query_text),
            "layout": ("Layout: list, agenda or people", "list"),
            "age": ("Refresh when older than (1h, 2d; empty: never)", "")}), then)


def run() -> None:
    Indiocdb().run()


__all__ = ["Indiocdb", "run"]
