# indiocdb

A personal catalog of the [DocDB](https://github.com/DocDB/DocDB) and [Indico](https://getindico.io) sites you can sign in to. It fetches only what you ask for, keeps it in [git-annex](https://git-annex.branchable.com) datasets, and lets you list, search and subscribe to it across all the sites: by command line, web page, terminal UI, RSS, iCal or JSON.

See [indiocdb-design.md](indiocdb-design.md) for how it works and why.

## Install

It needs Python 3.11 and git-annex 10.20250605 or later. From this directory:

```
uv tool install '.[web,tui,pptx]'
```

| Extra | For |
|---|---|
| `web`, `tui` | The web and terminal interfaces |
| `pptx` | Text of PowerPoint files |
| `pdf` | PyMuPDF (AGPL-3.0) instead of `pdftotext` for PDF files |
| `llm` | Summaries, through [llm](https://llm.datasette.io) |

`pdftotext`, `pandoc`, `tesseract` and LibreOffice are used if they are installed. `indiocdb doctor` tells what is missing.

Signing in is left to [git-annex-remote-docdb](https://github.com/brettviren/git-annex-remote-docdb) and [git-annex-remote-indico](https://github.com/brettviren/git-annex-remote-indico): set up a user name and password command, or an API token, as they describe. indiocdb never stores them.

## Start

```
indiocdb site add dune-docdb https://docs.dunescience.org/cgi-bin/sso --timezone America/Chicago --label DUNE
indiocdb site add bnl-indico https://indico.bnl.gov
indiocdb site check

indiocdb taxa bnl-indico --remote                             # find a category
indiocdb fetch bnl-indico category:201 --when this-month      # what is in it
indiocdb fetch dune-docdb author:"Jane Doe" --text            # with the text of the files
indiocdb fetch dune-docdb calendar                            # the site's own events

indiocdb ls 'kind:event when:today'
indiocdb search 'grounding fault' --in 'when:2026'
indiocdb show URI
indiocdb web                                                  # or: indiocdb tui
```

Give `--dry-run` to see what a fetch would ask for. A listing ends with what it rests on, and what has not been fetched.

## Queries

Terms side by side must all hold; `or`, `not` and brackets work as usual.

| Term | Matches |
|---|---|
| `person:"Jane Doe"`, `person:me`, `speaker:`, `author:`, `chair:` | People, at whichever site |
| `when:today`, `this-week`, `2026-12`, `-7d..+14d`; `modified:`, `created:`, `seen:` | Days |
| `kind:document`, `event`, `session`, `contribution` | What it is |
| `site:NAME`, `under:SITE/category/201`, `topic:"NAME"`, `category:"NAME"`, `in:SCOPE` | Where it is filed |
| `type:pdf`, `has:file`, `has:local`, `has:text`, `has:minutes`, `is:protected`, `is:gone` | State |
| other words, `"a phrase"`, `prefix*` | Its text |

## Views and feeds

```
indiocdb view save today 'kind:event when:today' --layout agenda --max-age 1h
indiocdb view show today
indiocdb view feed today          # addresses for a feed reader or calendar, while `indiocdb web` runs
indiocdb view export today --format ics -o today.ics
```

`export` leaves out protected records unless you say `--include-protected`.

## People

Accounts at different sites are joined when they share an e-mail address or a full name that is not ambiguous. `indiocdb people suggest --ask` goes through the others. `people separate` undoes a wrong join, and it stays undone. `people export` gives your decisions to a colleague.

## Settings

`~/.config/indiocdb/config.toml`:

```toml
timezone = "America/New_York"

[site.bnl-indico]
backend = "indico"
url = "https://indico.bnl.gov"

[[site.bnl-indico.track]]         # asked again by `indiocdb refresh`, such as from cron
selector = "category:201"
window = "-14d..+90d"
text = true

[scopes]
dune = "site:dune-docdb or under:fnal-indico/category/443"

[embed]                           # search by meaning: any OpenAI-compatible service
url = "http://localhost:11434"
model = "nomic-embed-text"
document_prefix = "search_document: "
query_prefix = "search_query: "
trusted = true

[llm]                             # `indiocdb summarize`
model = "…"
trusted = false

[limits]
confirm_requests = 500
file_size = "200M"
summary_tokens = 200000
```

**`trusted`** decides whether text that is protected at its site may be sent to a service. It is false unless you say otherwise, and what a site doesn't say counts as protected. That you may read a document does not mean that you may send it to someone else's computer.

The index is in `~/.local/share/indiocdb`, with the datasets beside it in `sites/`. It can be made again from them with `indiocdb index --full`, except for views and decisions about people: `indiocdb view list --toml` and `indiocdb people export` save those. The database holds protected material in readable form: treat it like your mailbox.

## Development

```
uv run pytest -n 8                 # against fake sites and real git-annex repositories
uv run ruff check
uv run python tools/probe.py       # read-only questions to real sites (design, section 16)
```
