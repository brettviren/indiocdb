# indiocdb: design

`indiocdb` is a personal catalog of one or more DocDB and Indico instances. It fetches metadata and files on request, with the user's own credentials, through the existing git-annex special remotes. It indexes what it fetched in SQLite for browsing and for full-text and semantic search, and it shows saved queries ("views") as web pages, RSS and iCal.

This document is the starting point for an implementation in a new repository. It is self-contained, apart from the two remotes and the WCKB code it points to.

**How far to trust it.** The behavior described for the remotes, WCKB, DocDB and Indico was read from source: DocDB 8.9.0, the Indico 3.3.16 development branch of 2026-12-22, and the remotes at version 0.1.0. No live site was contacted. The SQL in Appendix A and the matcher in Appendix B were run against small test data with SQLite 3.55.0 and sqlite-vec 0.1.9. Points marked **[probe]** need checking against a real site before code depends on them.

Contents:
[1 Scope](#1-scope) ·
[2 Shape and main decisions](#2-shape-and-main-decisions) ·
[3 What the backends can answer](#3-what-the-backends-can-answer) ·
[4 Retrieval](#4-retrieval) ·
[5 Data model](#5-data-model) ·
[6 Text, embeddings and summaries](#6-text-embeddings-and-summaries) ·
[7 Queries and search](#7-queries-and-search) ·
[8 Views, RSS and iCal](#8-views-rss-and-ical) ·
[9 People](#9-people) ·
[10 Interfaces](#10-interfaces) ·
[11 Configuration](#11-configuration) ·
[12 Privacy and security](#12-privacy-and-security) ·
[13 Code layout](#13-code-layout) ·
[14 Reuse from WCKB](#14-reuse-from-wckb) ·
[15 Changes wanted in the remotes](#15-changes-wanted-in-the-remotes) ·
[16 Milestones](#16-milestones) ·
[17 Open questions](#17-open-questions) ·
[Appendix A: schema](#appendix-a-schema) ·
[Appendix B: account matcher](#appendix-b-account-matcher)

## 1 Scope

### 1.1 Requirements

| # | Requirement | Section |
|---|---|---|
| R1 | Access several DocDB and Indico instances through `git-annex-remote-docdb` and `git-annex-remote-indico`, as the user | 3, 4 |
| R2 | Fetch metadata lazily, by a context given in each backend's own taxonomy (a user, an event, a category and those below it, what is new this month) | 4 |
| R3 | Fetch files the same way, separately from metadata | 4 |
| R4 | Index all fetched metadata in a local SQLite database | 5 |
| R5 | Convert fetched files to plain text and index it | 6 |
| R6 | Embed text at the level of whole documents and of slides, pages or sections, for semantic search | 6 |
| R7 | Search results give context text, links to local files and original URLs | 7 |
| R8 | Summarize documents with an LLM, and index the summaries | 6 |
| R9 | Browse by TUI or web UI | 10 |
| R10 | Associate accounts across instances: automatically when clear, and made or broken by hand | 9 |
| R11 | Export and import associations | 9 |
| R12 | Define views as queries, save them, and render them as HTML, RSS and iCal | 8 |

### 1.2 Not in scope

- Writing to DocDB or Indico.
- Serving several users. There is one user per database, and no access control between users.
- Mirroring whole sites. What was not asked for is not here, and the interface says so.
- Knowledge items, provenance and sharing of content. WCKB does those (section 14).

### 1.3 Terms

| Term | Meaning |
|---|---|
| **site** | One DocDB or Indico instance, with a short name such as `dune-docdb` |
| **dataset** | The git-annex repository holding what was fetched from one site |
| **record** | Something listed or opened: a document, event, session or contribution |
| **file** | A file attached to a record ("material" in Indico) |
| **taxon** | A node of a site's own classification: topic, category, event group, document type, keyword |
| **selector** | What to ask of a site, in its own terms: `category:443`, `topic:30` |
| **coverage** | The log of which selectors were asked, for which days, and when |
| **unit** | A slide, page or section of a text |
| **account** | A person as one site knows them |
| **person** | A set of accounts taken to be one human |
| **view** | A saved query with its presentation |

## 2 Shape and main decisions

```
 DocDB sites   Indico sites
      │             │        signed in as the user; credentials stay in git config + pass
 ┌────▼─────────────▼────┐
 │ git-annex remotes     │   annex_docdb, annex_indico (existing packages)
 └────┬──────────────────┘
      │ ingest / annex get
 ┌────▼──────────────────┐
 │ datasets, one per site│   JSON records in git; files annexed, content on demand
 └────┬──────────────────┘
      │ index (changed paths since the last indexed commit)
 ┌────▼──────────────────┐   ┌──────────────────┐
 │ indiocdb.sqlite       │◄──┤ embedding service│
 │ + vectors.sqlite      │◄──┤ LLM service      │
 └────┬──────────────────┘   └──────────────────┘
      │ service layer (Python): query, search, fetch plans, people, views, jobs
   ┌──┴───┬───────┬────────┐
  CLI    TUI   web UI   RSS / iCal / JSON
```

**D1. The datasets are the record; most of the database is derived.** The index is built only from the JSON in the datasets, so a changed schema or a bug is fixed by reindexing, without asking the sites again. The exceptions belong to the user and must survive a rebuild: account decisions, person names, views, summaries (costly to remake) and coverage.

**D2. One dataset per site.** The remotes name a site's tree by its host. Two DocDB instances can share a host under different paths, so separate datasets avoid a collision. It also makes removing a site simple.

**D3. Import the remotes' Python API behind an adapter.** `annex_docdb.ingest.ingest(where, urls, options, progress)` and its Indico twin return structured reports and take a progress callback, which beats parsing command output. Both packages are GPL-3.0-or-later, so **indiocdb must be GPL-3.0-or-later too**. If that is unacceptable, the adapter can run `git docdb` and `git indico` as commands instead. Nothing outside `backends/` may import the remotes.

**D4. Use plain git-annex; do not depend on DataLad.** WCKB runs ingests under `datalad run` for provenance. Here coverage and git history suffice. A DataLad dataset also works as a site's dataset, so a WCKB source directory can be reused by pointing `dataset` at it.

**D5. Lazy by depth.** A record moves through depths, each asked for separately: *listed* → *full* → *files registered* → *files here* → *text indexed* → *embedded* → *summarized*. Nothing advances unless the user asks, a tracked selector says so, or a view is set to refresh.

**D6. One query language for everything.** The same expression lists, filters a search, defines a view and drives a fetch. The CLI, TUI, web UI and feeds are renderings of one result type.

**D7. Never present an incomplete answer as complete.** Because fetching is lazy, an empty list may mean "not fetched". Every listing carries a coverage note (section 4.5).

**D8. Long work runs in jobs.** A fetch can take minutes. Jobs are rows in the database, run by a worker process, so the web UI, TUI and CLI see the same progress. No daemon is required.

**D9. Two database files.** `indiocdb.sqlite` holds the index and the user's own data. `vectors.sqlite` is a cache addressed by model and text hash. It is large, disposable, and survives reindexing.

**D10. Plain technology.** Python 3.11+, `uv`, click, Flask with server-rendered pages that work without JavaScript, Textual for the TUI, SQLite with FTS5, and sqlite-vec.

## 3 What the backends can answer

This section constrains the design most. The two backends answer different questions, and neither covers every case in the requirements directly.

### 3.1 DocDB, through `annex_docdb`

`ingest` takes page URLs:

| URL (after the site's base) | Selects |
|---|---|
| `ShowDocument?docid=N[&version=V]` | One document |
| `ListBy?topicid=N` | A topic, and those below it unless `subtopics=False` |
| `ListBy?eventid=N` | Documents of an event |
| `ListBy?eventgroupid=N` | Documents of a series of events |
| `ListBy?authorid=N`, `ListBy?typeid=N` | Documents of an author, of a document type |
| `Search?...` | What a DocDB search finds |
| `DocumentDatabase` with `since` | Every document changed since a day |

Options: `since`, `until`, `subtopics`, `versions` (`latest`/`all`), `files` (`register`/`download`/`none`), `types`, `limit`, `dry_run`.

- `since` and `until` filter by the **date of last change**, to the day. So "all new metadata this month" is one search.
- One request is made per selection, plus one per new or changed document, plus one for the topic tree. An unchanged document costs nothing more.
- The client pauses 0.2 s before each request, so the ceiling is five requests a second.

Tree of one site (`HOST/` is the prefix):

```
HOST/taxonomy.json              topics (id, name, parentid), and events and doctypes seen on documents
HOST/selections.json            the URLs asked, and the docids each found
HOST/doc/N/document.json        {site, project, docid, latest, history[], versions{"4": {...}}}
HOST/doc/N/vV/FILE              annexed; the key is made from the URL (VURL), so no size or checksum until got
```

A version holds `title`, `modified`, `doctype`, `viewgroups`, `modifygroups`, `submitter`, `authors`, `topics`, `events`, `abstract`, `keywords`, `note`, `publicationinfo`, `files`, `xrefto`, `xrefby` and `references`. Keys with nothing to say are absent. An author is `{id, firstname, lastname, fullname}`. The `id` is stable within the site.

**Gaps:**

1. **DocDB's own calendar is not fetched.** Only events that some document names appear, with dates but no times. "All events today" therefore needs a new call (section 15, U1). DocDB offers `ListEventsBy?allevents=1&format=ical`: note `format`, not `outformat`. The site must have Perl's `Data::ICal` **[probe]**. An event with exactly one session and no breaks is reported as the *session* (`UID:Session.N@…`, `URL:…?sessionid=N`), without its event ID. Asked for by the event's number, `ListEventsBy?eventid=N&format=ical`, the site answers with that session, which gives the link. Times are taken to be local to the site **[probe]**.
2. **There is no author list.** `ListBy?authorid=N` needs an ID. `ListAuthors` is an HTML page of `ListBy?authorid=N` links, with the institution in each link's `title` (U2). Until then, names resolve only to authors already seen.
3. **No e-mail address or login name appears** in the XML, for authors or submitters.
4. **Event groups have only numbers** in the XML. `ListAllMeetings` prints every event group, its name being the text of a link `ListBy?eventgroupid=N` (U6). `ListGroups` is about something else in spite of its name: the groups of people who may see or change documents (`ListBy?groupid=N`), which are the `viewgroup` and `modifygroup` of the XML.

### 3.2 Indico, through `annex_indico`

`ingest` takes an event URL (or anything inside an event) or a category URL. Options: `since`, `until`, `events` (`False`: only the category's listing), `materials` (`all`/`none`), `types`, `max_size`, `dry_run`.

- `since` and `until` filter by the days an **event takes place**. The export API has no "changed since".
- A category includes everything below it. `category/0` is the whole site.
- A listing costs one request per 1000 events. Each full event costs one more **every time**, changed or not: `ingest` re-fetches every event it is given.
- `dry_run` also fetches every event, so it is not a cheap estimate. Listing with `events=False` is.

Tree of one site:

```
HOST/category/N/category.json   {site, category, subcategories, events[]}   events: id, title, type, dates, categoryId, category, url
HOST/event/N/event.json         {site, categoryPath, event{...}}
HOST/event/N/.../FILE           annexed at the path of its download URL; MD5E keys, size known
```

An event has `title`, `description`, `startDate`, `endDate` (each `{date, time, tz}`), `timezone`, `location`, `room`, `creationDate`, `creator`, `chairs`, `keywords`, `note` (minutes, as HTML), `folders` and `hasAnyProtection`. `sessions` holds session blocks, each with `contributions`; contributions outside a session are in the event's own `contributions`. A contribution has `db_id`, `title`, `description`, dates, `speakers`, `primaryauthors`, `coauthors`, `note`, `folders`, `url` and `subContributions`. Each folder has `attachments` with `id`, `download_url`, `modified_dt`, `is_protected`, and `size` and `checksum` (MD5) for files. An attachment may instead be a link.

**Gaps:**

1. **There is no query by person.** "Everything by Jane" means fetching the events of some categories and filtering here. Indico's web search (`/search/api/search`) can filter by person only where the site runs the optional Citadel backend; the built-in search covers titles, descriptions and notes. It could later serve as an extra source of event IDs **[probe]**; do not depend on it.
2. **A speaker has no site-wide ID.** `id` and `db_id` belong to one contribution, and `person_id` to one event. The usable identity is `emailHash`, the unsalted MD5 of the e-mail address, when there is one (section 9.1).
3. **New files on old events go unnoticed** until the event is fetched again. Hence the refresh ages in section 4.4.
4. **A re-uploaded file keeps its URL and path**, with a new key. Git history has the change; the site does not expose the old file.

### 3.3 How requests map

| The user asks | DocDB | Indico |
|---|---|---|
| Metadata for a person | One search by author ID | Tracked or named categories over a period, filtered here |
| An event | Documents of the event | The event |
| Below a category or topic | One search with subtopics | List the category, then fetch its events |
| New this month | Changed since the 1st | Events *taking place* this month in the given categories; also reports events created and attachments modified this month among those fetched |
| Events today | The calendar (U1) | List the category for that day |

The interface must state the Indico meaning of "new", not hide it.

### 3.4 Credentials

indiocdb stores no site credentials. The remotes read them from git config, typically through `pass`:

- DocDB: `docdb.<url>.username`, `.passwordcommand`, `.passwordid`, `.auth`, `.cookiefile`, `.useragent`. Check with `git docdb check URL`.
- Indico: `indico.<url>.tokencommand`, `.tokenid`, `.useragent`. The token needs the scopes `read:legacy_api` and `read:everything`. Check with `git indico check URL`.

**Access keys.** Some Indico events are opened with a key that a group shares. The export API answers for such an event as if there were none, while the event's own page shows a form for the key. So the remote looks at the page of any event it gets nothing for. If there is a form, it tries the keys it has, in this order: the one given for this once, that of the event's category, one for the whole site, those of other categories.

- A key is given to `fetch` or `refresh SITE` with `--access-key-pass NAME` (an entry of `pass`) or `--access-key KEY`. The latter is never kept with a job, so it cannot go with `--background`.
- A key that opened an event is remembered for the event's category, in the dataset's own `.git/config`: `indico.<site>/category/N.accesskeyid` (the `pass` entry) or `.accesskey` (the key, in the clear). From then on it is used for that category without being given, also when files are downloaded. It can be written there, or in `~/.gitconfig`, by hand. `indiocdb site check` lists what is known.
- A category's listing leaves such events out. Where a key may do, the numbers of its events are taken from the category's web page (`category/N/event-list`), which has them all, and those missing from the listing are asked for one by one. That page needs the token's scope `read:everything`. If it cannot be read, the listing says so, and protected events that it lacks are not taken for gone.
- Indico keeps answers of its export API without regard to the session in which a key was given. Requests for opened events therefore carry a random parameter, or the site might answer from before the key, or hand the event to anyone who asks next.

`indiocdb site check` runs the same checks and repeats the remotes' advice. When a site wants a captcha or a second factor, the remote says so, and the job fails with that message.

## 4 Retrieval

### 4.1 Selectors

A selector names something in a site's taxonomy. A page URL from the site is always accepted instead and converted.

| Selector | Sites | Meaning |
|---|---|---|
| `doc:N` | DocDB | A document |
| `topic:N`, `topic:"NAME"` | DocDB | A topic and those below it |
| `event:N` | Both | DocDB: the event's documents. Indico: the event |
| `eventgroup:N` | DocDB | A series |
| `author:N`, `author:"NAME"` | DocDB | An author's documents |
| `type:N`, `type:"NAME"` | DocDB | A document type |
| `category:N`, `category:"NAME"` | Indico | A category and those below it |
| `changed` | DocDB | Everything changed in the window |
| `calendar` | DocDB | The site's events (needs U1) |

A name must match one known taxon or author. With none or several, the command lists candidates and stops. `indiocdb taxa SITE` shows the tree to choose from.

A **window** is `--since DAY --until DAY` or `--when this-month`. Its meaning follows section 3.3: change date for DocDB, event days for Indico.

### 4.2 Asking for metadata and files

```
indiocdb fetch dune-docdb author:"Jane Doe"
indiocdb fetch dune-docdb changed --when this-month
indiocdb fetch bnl-indico category:201 --when this-month
indiocdb fetch bnl-indico event:27078 --files --text
indiocdb fetch --query 'person:"Jane Doe" when:this-month'     # planned over all sites (4.6)
indiocdb get 'under:bnl-indico/category/201 when:today type:pdf'  # files of records already here
```

| Option | Effect |
|---|---|
| `--depth list` | Indico: only the category's listing. DocDB has no cheaper listing depth, so this is an error there |
| `--depth full` (default) | The records, with their files registered |
| `--files` | Also download the files |
| `--text` | Download, extract text and index it. With `--drop`, then free the downloaded content; the text stays |
| `--embed`, `--summarize` | Continue through those stages |
| `--versions all` | DocDB: every version (default: latest) |
| `--dry-run` | Show the plan and its estimated requests, and stop |

### 4.3 What a metadata fetch does

1. Resolve the selector to a URL. Take the site's lock, so one job writes a dataset at a time.
2. **Indico category:** ingest with `events=False`, one commit. Index the listing as records of depth `list`. Where an access key was given, or is known for the category or one below it, also look for the events the listing leaves out for want of a key (section 3.4). Then choose which events need fetching (section 4.4) and ingest their URLs in batches of 50, one commit per batch, so an interrupted job keeps its progress.
3. **DocDB:** ingest the URL with `since`/`until`. The remote already skips unchanged documents.
4. Commit with `repo.commit(top, message)`, where the message names the selector and window.
5. Index the changes (section 5.2) after each commit.
6. Write a `coverage` row, with what was refused or went wrong in `error`:
   - `ok`: the site gave all it is willing to give. **A refused record does not change this.** It is counted in a note (`3 refused: 12, 40, 41`) that listings show.
   - `partial`: some records failed in passing, such as by a timeout, or need another access key, and are worth asking for again.
   - `failed`: the selector itself could not be asked for.

A refusal is a site's answer, not a gap in ours. If it made a row `partial`, the selector would never count as covered, and views with an age limit would ask for the same forbidden records at each refresh. To ask again after your access has changed, fetch the selector again. Indico does not always refuse in words: for an event that you may not see, or that does not exist, it answers with no results. That counts as refused too. It answers the same for an event that needs an access key; that is told apart by the event's page (section 3.4) and counts as failed, since the right key will open it.

Before a job expected to exceed `limits.confirm_requests` (default 500), the CLI asks and the web UI and TUI show a confirmation. The estimate comes from the listing for Indico. For DocDB it is unknown until the search answers, so the job runs the search first through the client's `search()` and counts.

**Performance caution.** Both `ingest` functions rebuild the HTML pages of the *whole* site tree on every call. This grows with the dataset, and indiocdb does not use those pages. Batch the calls, and see U3.

### 4.4 Refreshing

A **tracked** selector is asked again by `indiocdb refresh`, which suits cron or a systemd timer:

```toml
[[site.bnl-indico.track]]
selector = "category:201"
window = "-14d..+90d"       # relative to today
depth = "full"
text = true
```

- **DocDB:** ask from the last successful coverage of that selector, less one day, since `since` has day granularity and the site's clock may differ.
- **Indico:** list the window, then re-fetch an event only when its listing changed or its copy is older than its allowed age:

| Event | Default allowed age |
|---|---|
| Now, or within 2 days either way | 1 hour |
| Starts within 30 days | 1 day |
| Ended within 30 days | 3 days |
| Otherwise | Never automatically; `--force` overrides |

The age of a copy is the `asked_at` of its latest coverage. Every event fetched therefore gets an `event:N` coverage row of its own.

An event missing from a fresh listing of a category and window that used to include it, or refused when fetched, gets `gone_at` and is hidden by default. It is not deleted: it may have moved, or permission may have changed.

### 4.5 Coverage notes

Every listing states, for each site its query touches, what the answer rests on:

```
12 records.  bnl-indico: category 201 asked 2 h ago.  dune-docdb: calendar never fetched.
[f] fetch what is missing (about 1 request)
```

The planner of section 4.6 finds the missing selectors and windows. A window counts as covered when a union of `ok` rows for the same selector, or for an ancestor taxon, spans it.

### 4.6 From a query to a fetch

`plan(query)` turns a query into selectors per site:

1. Take the query's site, `under:`, `person:`, `when:` and `kind:` terms. Terms under `or` are planned separately and merged. Terms under `not`, and free text, are ignored for planning.
2. **DocDB.** Prefer the narrowest: a named document, else authors (each account of the person at that site), else topic or event group, else `changed` over the window. If `kind:event` is allowed, add `calendar`.
3. **Indico.** Use the `under:` categories, else the site's tracked categories, over the window. With neither, plan nothing and say "name a category". Never fall back silently to `category:0`.
4. Drop what coverage already satisfies. Report terms the backend cannot filter by, such as a person at Indico, as "will fetch N events to find these".

### 4.7 Peers

Two instances with the same site (the same backend, canonical name and prefix) can share it. `indiocdb peer add SITE PATH` sets up both ends, where `PATH` is the peer's dataset, or `[user@]host:path`. `indiocdb peers pull|push|sync` then keeps them up to date.

**Reaching the peer.** This end runs `indiocdb peer-serve` there, in a shell or by ssh, and sends it requests as lines of JSON. So only one end needs to reach the other. The first line of the answer tells the version and the protocol's number. Each instance notes in its datasets' `.git/config` the command that runs it (`indiocdb.command`), so the path of a dataset is enough to find its instance.

**Datasets.** Each is a git remote of the other, asked for files before the site is (over ssh at cost 150, against the site's 200). A push goes to `refs/remotes/NAME/` at the peer, which merges it itself, since its branch is checked out. Datasets that were begun apart have no common history, and are merged all the same. Files changed on both sides are settled without asking (`backends/merging.py`):

| File | Outcome |
|---|---|
| `event.json`, annexed files | That of whoever changed it last |
| `document.json` | The later one, with the versions that only the other has |
| Listings, taxonomies and the like | Both joined |
| `index.html` | Made again |

Datasets begun apart also have a special remote each for the site, by the same name. They are renamed by UUID and both enabled, since a file may be known on one only. git-annex uses no special remote set up elsewhere until someone has looked at it. indiocdb does that by comparing the configuration git-annex shows with the site's own URL. One that differs is left alone, and the user is told.

**The rest** (`exchange.py`). One side offers a list, the other says what it wants of it. Records are named by URI, files by path, vectors and summaries by the hash of their text. Of two versions the one made later stays. Vectors are linked to texts without asking a service. Coverage is shared too, being true of the merged dataset. Views, decisions about people and settings are not.

**Limits.** An instance without `[[embed]]` keeps the vectors it is given, but doesn't pass them on.

## 5 Data model

The full schema is in [Appendix A](#appendix-a-schema).

### 5.1 Main relations

```mermaid
erDiagram
  site ||--o{ record : offers
  site ||--o{ taxon : "is classified by"
  site ||--o{ account : knows
  record ||--o{ record : contains
  record ||--o{ file : has
  record }o--o{ taxon : "is under"
  record }o--o{ account : "by, in a role"
  person ||--o{ account : "is"
  record ||--o{ text : has
  file ||--o{ text : has
  text ||--|{ unit : "splits into"
  unit ||--|{ chunk : "splits into"
```

**Records are uniform on purpose.** One table for documents, events, sessions and contributions lets one query list "everything this week". What only one backend has stays in the dataset's JSON, reached through `source_path` for the detail page.

| Source | Record kind | Parent | URI |
|---|---|---|---|
| DocDB document | `document` (latest version) | – | `docdb:HOST/doc/N` |
| DocDB event | `event` | – | `docdb:HOST/event/N` |
| DocDB session known only from the calendar | `event` | – | `docdb:HOST/session/N` |
| Indico event | `event` | – | `indico:HOST/event/N` |
| Indico session block | `session` | event | `indico:HOST/event/N/session/M/K` |
| Indico contribution | `contribution` | session block or event | `indico:HOST/event/N/contribution/DBID` |
| Indico subcontribution | `contribution` | contribution | `…/contribution/DBID/sub/ID` |

`HOST` is the site's `canonical` name, so a URI means the same to another user. A URI, unlike `record_id`, is safe to print, export and bookmark.

### 5.2 Indexing

`index(site)`:

1. List the paths changed between `site.indexed_commit` and `HEAD` with `git diff --name-only -z`. With no indexed commit, take every JSON file. After history was rewritten, do a full reindex.
2. In one transaction, upsert taxa and rebuild `taxon_closure` if a hierarchy changed. For each changed record, upsert it by URI and replace its files, taxa, people and metadata text. Upsert accounts by (`site_id`, `key`). Never renumber or delete an account that a decision names.
3. Set `indexed_commit` in the same transaction, so a crash repeats work and never skips it.
4. If accounts were added or changed, run the matcher (section 9).

`file.present` is a cache. Set it after `get` and `drop`, and check the disk before offering a local link, because the user may run `git annex drop` directly.

### 5.3 Mapping notes

- **Indico walk.** A contribution can appear in a session block and again elsewhere. Key everything by `db_id`. `annex_indico.tree.attachments()` yields each attachment once but without its owner, so indiocdb needs its own walk to keep the parent.
- **HTML fields.** Indico descriptions and minutes are HTML; convert them to text for indexing. DocDB text may contain HTML too.
- **Protection.** `record.protected` is `hasAnyProtection` for an Indico event, and `is_protected` applies to an attachment. For DocDB it is 0 if a view group is named `public` (any case), 1 if there are other groups, and `NULL` if none are listed. **`NULL` is treated as protected** everywhere.
- **Relations.** `for_event` comes from a DocDB version's `events`, `cites` from `xrefto` within the same project, and `same_file` from equal MD5 across records. `same_file` is how one talk in both systems is recognized. DocDB gives no checksum, so it needs the DocDB file to be here.
- **Moderators and topics of DocDB's calendar** are names in a row, set apart by commas: `X-MODERATORS` has full names, `X-TOPICS` topics with those above them (`Far Detector:TPC`). They are kept as they are in `events.json`. The indexer looks up moderators in `authors.json` and topics in `taxonomy.json`, the longest name first, since a topic's name can have a comma in it. A name that is not just one author's or topic's is left out and counted in a warning: a guess would put a meeting under the wrong person. So `person:` and `under:` find calendar entries once `fetch SITE authors` and `taxa SITE --remote` were run.
- **Older DocDB versions** are listed from `history` on the document's page. Only the latest version's text is indexed.

### 5.4 Days and times

`first_day` and `last_day` are what `when:` tests, by overlap: `first_day <= END AND last_day >= START`.

- **Timed events and contributions:** the days in the *user's* time zone, so "today" means the user's today. Exact times are in `start_at` and `end_at`, in UTC.
- **All-day events, and DocDB events with dates only:** the dates as given.
- **Contributions without a time:** the days of their event.
- **Documents:** the day the latest version last changed, for both columns.

DocDB's `modified` has no zone; it is read in the site's configured `timezone`. If the user's zone changes, reindex.

## 6 Text, embeddings and summaries

### 6.1 Extraction

WCKB's `transforms.py` and `ocr.py` are the model. Their logic is good, but the code takes a WCKB `Store` and `Item`, so port the functions rather than import them. Target interface: `extract(path, media_type) -> Extracted(units, tool, fidelity)`.

| Format | Tool | Units |
|---|---|---|
| PDF | PyMuPDF if installed, else `pdftotext -layout` | Pages, which are the slides of a talk. Both separate pages with form feeds |
| PPTX | python-pptx: titles, text, tables, speaker notes | Slides |
| DOCX, ODT, HTML, LaTeX, org, RST | pandoc to Markdown | Sections, by heading |
| Markdown, plain text | As is | Sections, or the whole |
| Images, and PDF pages with almost no text | tesseract | Page or image |
| PPT, DOC, ODP | LibreOffice headless to PDF, if installed | Pages |
| Others | None: metadata only, marked `no text` | – |

- Each result records its tool, version and input hash, so a better extractor can redo selected files.
- Guess the media type from content, then extension. Extensions on these sites are unreliable.
- Extraction runs in a subprocess with a time and memory limit. These are untrusted files, and one bad PDF must not stop a job.
- A PDF page's `heading` is its first short line, which for slides is usually the title.
- Every record also gets a `metadata` text (title, people, taxonomy path, event, abstract or description, keywords, file names) and, where present, a `minutes` text. So a record is searchable before any file is fetched.

PyMuPDF is AGPL-3.0, so make it an optional extra and `pdftotext` the default.

### 6.2 Chunks

A unit becomes one chunk if it fits in `index.chunk_chars` (default 1500), else several, split at paragraphs and then at sentences. Each chunk row repeats the record's title and people, so a query can combine words from both ("saturation doe") and ranking can weight them.

### 6.3 Embedding levels

Vectors are kept at three levels, all in one index per model:

| Level | Vector |
|---|---|
| Chunk | Embedding of the chunk's text, prefixed by the record's title and unit label |
| Unit (slide, page, section) | The chunk's own vector if it has one chunk, else the normalized mean of its chunks' vectors |
| Whole document | The normalized mean of its unit vectors, weighted by the square root of their length |

A mean over a long document is a blurred representation. It serves "documents like this one" better than precise questions. The summary, embedded as a text of its own, is the sharper whole-document vector when it exists. Search both, and report which level matched.

- The service is any OpenAI-compatible `/v1/embeddings` endpoint, as in WCKB's `embed.py`, including its `document_prefix` and `query_prefix` for models that need them. They default to what nomic-embed-text wants if the model is that one.
- Several services may be given for one model. The first that works is used (section 11).
- `vec_key` is the SHA-256 of exactly the text sent, or `pool:` plus the SHA-256 of the member keys and weights. Unchanged text is never embedded twice.
- Each model has its own `vec0` table. A change of model keeps the old vectors.
- For a filtered search, restrict the KNN query with `rowid IN (SELECT …)`. This was tested with sqlite-vec 0.1.9 and returns the nearest *among the filtered rows*, unlike filtering afterwards. sqlite-vec limits `k` to 4096.
- Without sqlite-vec, compare in Python, as WCKB does.

### 6.4 Summaries

- **What:** one summary per file with enough text, and one per event over its contributions' titles, minutes and file summaries.
- **When:** on request (`indiocdb summarize QUERY`), or for selectors and views that ask for it. Never as a side effect of browsing.
- **How:** an OpenAI-compatible `/v1/chat/completions` service, described as those for embedding are (section 11). Without a `url`, simonw's `llm` package is used, as in WCKB, for models of other kinds. If the text exceeds the model's budget, summarize groups of units and then combine.
- **Prompt:** ask for two to four sentences on what was done and found, then key quantities, detectors and named people *as stated in the text*, and "not stated" rather than a guess. Version the prompt.
- **Storage:** the `summary` table, keyed by input hash, the model's `identity` and prompt version. The current one is copied into `text` with source `summary`, so it is indexed like any other text.
- **Display:** always labeled as machine-written, with the model name. A search hit in a summary says so and links to the document.
- **Limits:** most of a physics talk is in its plots, which text extraction misses. The summary must not claim to describe figures. Sending page images to a vision model is a later option.
- **Budget:** `limits.summary_tokens` per job. A dry run prints the count and token estimate.

## 7 Queries and search

### 7.1 The query language

Terms are joined by implicit AND. `or`, `not` and parentheses work as usual. A term with several comma-separated values matches any of them.

| Term | Matches |
|---|---|
| `site:dune-docdb,bnl-indico` | Records of these sites |
| `backend:docdb` | All sites of a kind |
| `in:dune` | A named scope from the configuration: itself a query |
| `kind:event` | `document`, `event`, `session`, `contribution` |
| `under:bnl-indico/category/201` | Anything below a taxon. Also `under:dune-docdb/topic/30` |
| `topic:"Far Detector"`, `category:"DUNE"` | A taxon by name, at any site |
| `person:"Jane Doe"`, `person:me` | Any role, through the person's accounts |
| `speaker:`, `author:`, `submitter:`, `chair:` | One role |
| `account:SITE/KEY` | One account, ignoring associations |
| `when:today` | Event days, or a document's last change (section 5.4) |
| `modified:`, `created:`, `seen:` | Those dates specifically. `seen` is when indiocdb first saw the record |
| `type:pdf` | Records with such a file. With `get`, only those files |
| `doctype:Talks` | DocDB document type |
| `title:noise` | Words in the title |
| `has:file`, `has:local`, `has:text`, `has:summary`, `has:minutes` | State |
| `is:protected`, `is:gone`, `is:listed` | State. `is:gone` records are hidden unless asked for |
| bare words, `"a phrase"` | Full-text search |

**Dates:** `today`, `tomorrow`, `yesterday`, `this-week`, `next-week`, `last-week`, `this-month`, `last-month`, `2026-12-26`, `2026-12`, `2026-12-01..2026-12-31`, `-7d..+14d`, `-30d..`. Relative dates are evaluated when the query runs, in the user's time zone, so a saved view stays relative. `week_start` is configurable.

An unknown term is an error naming the nearest valid one, not a text search.

**Compilation.** Parse to a small tree, then compile to SQL with bound parameters only. Each term is an `EXISTS` or a comparison on `record`:

```sql
-- person:X when:A..B
SELECT r.* FROM record r
WHERE r.gone_at IS NULL
  AND EXISTS (SELECT 1 FROM record_account ra JOIN person_account pa USING (account_id)
              WHERE ra.record_id = r.record_id AND pa.person_id = :person)
  AND r.first_day <= :last AND r.last_day >= :first
ORDER BY r.first_day, r.start_at, r.uri;

-- under:TAXON
EXISTS (SELECT 1 FROM record_taxon rt JOIN taxon_closure tc ON tc.descendant = rt.taxon_id
        WHERE rt.record_id = r.record_id AND tc.ancestor = :taxon)
```

Give sessions and contributions their event's categories in `record_taxon`, so `under:` needs no recursion.

### 7.2 Search

`indiocdb search TEXT [--in QUERY] [--words | --meaning]`. The default is hybrid when embeddings exist, else words only, and it says which.

1. **Words:** FTS5 BM25 over `chunk_fts`, weighted title 5, people 4, heading 3, body 1. Quote each word the user typed, so punctuation is not FTS syntax; a trailing `*` keeps prefix search. If too few records have all the words, add those with some of them, ranked after.
2. **Meaning:** KNN over the vectors of all levels, restricted to the filter.
3. **Fusion:** reciprocal rank fusion with `k = 60`, per record.
4. Group by record. Keep up to three passages each, from different units.

### 7.3 What a result contains

One structure, used by every interface and by `--json`:

```json
{
  "uri": "indico:indico.bnl.gov/event/27078/contribution/103544",
  "kind": "contribution",
  "title": "Coherent noise in the cold electronics",
  "people": [{"name": "Jane Doe", "role": "speaker", "person_id": "…"}],
  "when": {"first_day": "2026-12-10", "start_at": "2026-12-10T15:00:00Z"},
  "where": ["Physics", "Detector meetings"],
  "url": "https://indico.bnl.gov/event/27078/contributions/103544/",
  "parent": {"uri": "indico:indico.bnl.gov/event/27078", "title": "Weekly meeting"},
  "protected": true,
  "matched_by": ["words", "meaning"],
  "passages": [{
    "source": "extracted",
    "label": "slide 12",
    "heading": "Grounding",
    "snippet": "… [noise] traced to a grounding fault between …",
    "context": "the full text of the slide",
    "file": {"name": "noise.pdf", "local_path": "/…/noise.pdf",
             "local_url": "/file/8123#page=12",
             "url": "https://indico.bnl.gov/event/27078/…/noise.pdf#page=12"}
  }],
  "summary": {"text": "…", "model": "…"}
}
```

- `context` is the whole unit. `--context N` adds N neighboring units.
- `local_path` is `null` when the content is not here, and the interface then offers to get it.
- `#page=N` works in browsers' built-in PDF viewers. Add it only for PDFs.

`indiocdb similar URI` finds the nearest records by whole-document vector, leaving out the record itself, its parent and its siblings unless `--all`.

## 8 Views, RSS and iCal

### 8.1 Definition

A view is a query, a sort order, a row limit, a layout and a refresh age. The three examples from the requirements:

```
indiocdb view save today      'kind:event when:today' --layout agenda --max-age 1h
indiocdb view save dune-week  'in:dune when:this-week' --title "DUNE this week"
indiocdb view save jane-month 'person:"Jane Doe" when:this-month (kind:document or has:file)'
```

An experiment rarely equals a site: one laboratory's Indico serves many. Hence named scopes in the configuration:

```toml
[scopes]
dune = "site:dune-docdb or under:fnal-indico/category/443"
```

**Layouts:** `list` (by date), `agenda` (by day, then event, then contributions in time order) and `people` (by person).

**Refreshing.** Opening a view always shows what is here at once. If coverage is older than `max_age`, it queues a refresh through the planner and says so. With no `max_age`, only the user refreshes. `indiocdb refresh --view NAME` does it from cron. A request for a feed never waits for a fetch.

### 8.2 RSS

RSS 2.0, one item per record:

| Element | Value |
|---|---|
| `guid` (`isPermaLink="false"`) | The URI, plus `#v4` for a DocDB version, so a new version is a new item |
| `link` | The original URL, or the local page if the feed asks `?links=local` |
| `title` | The title, prefixed by the site's label |
| `pubDate` | Document: modified. Event or contribution: created if known, else first seen |
| `description` | People, date, place and taxonomy path, then the abstract or summary, escaped |
| `category` | Taxon names |
| `enclosure` | Omitted: files usually need a login |

Sort by `pubDate` descending, whatever the view's own order.

### 8.3 iCal

- One `VEVENT` per event. `?detail=contributions` gives one per timed contribution instead.
- `UID` is the URI plus `@indiocdb`. It must stay stable, or calendars duplicate entries.
- `DTSTART` and `DTEND` in UTC. All-day events use `VALUE=DATE`, whose end date is **exclusive**, so add one day.
- `LAST-MODIFIED` and `DTSTAMP` from the record. `URL` is the original page. `DESCRIPTION` lists speakers and links.
- An event with `gone_at` is sent once more with `STATUS:CANCELLED` for 30 days if it was still to come.
- Documents are left out by default. `?documents=allday` places them on their change day.

Validate feeds in tests by parsing them back with independent libraries.

### 8.4 Reaching a feed

A feed reader cannot log in to the local web UI, so each view has a secret feed URL, `/feed/VIEW/SIG.ics` and `.rss`, where `SIG` is an HMAC of the view name and its `feed_salt`. `indiocdb view feed NAME --reset` changes the salt and cancels old URLs. The URL gives access to that view only.

`indiocdb view export NAME --format html|rss|ics -o FILE` writes a file for a web server or a colleague. **It leaves out protected records unless `--include-protected` is given**, and states how many it left out.

## 9 People

### 9.1 What identifies an account

Neither backend exposes a login name, so matching rests on e-mail hashes and names.

| Site | `account.key`, first that applies | `identified` |
|---|---|---|
| DocDB | `id:<author ID>` | Yes |
| Indico | `email:<emailHash>` | Yes |
| Indico | `name:<normalized name>\|<normalized affiliation>` | No |

*Identified* means the site itself tells this account apart from others with the same name. If login names become available later, add them as another strong rule.

One Indico person can have several accounts: with two addresses, or with and without one. Those are matched like accounts across sites.

### 9.2 Rules

Applied in this order, by the code in Appendix B:

1. **Manual decisions.** "Same" joins, "different" forbids. They always win.
2. **Imported decisions**, except where they contradict a manual one; those are reported.
3. **Equal e-mail hash:** join.
4. **Equal full name:** join if the name is *clear*. That is, it has at least two words, neither the first nor the last is an initial, and no site has two *identified* accounts with it that are not already joined.
5. **Everything else that looks alike is a suggestion**, never a join: equal names that are not clear; names compatible by initial ("J. Doe" and "Jane Doe"); small spelling differences.

A join is refused if it would put two accounts declared "different" in one person, even indirectly. The result is recomputed in full each time, so removing a decision undoes its effects.

Names are compared after folding case and accents, turning "Doe, Jane" into "Jane Doe", and dropping punctuation. Evidence shown for suggestions, and used to order them: same affiliation, the same file or title in both systems, shared co-authors, and events in common.

**Expected errors.** A common name with one account at each of two sites is joined although it may be two people. That is the price of automatic matching, and why each person page shows *why* accounts are joined and offers one-key separation. `people.auto = "email"` turns rule 4 into suggestions.

### 9.3 Persons keep their identity

`person_id` is a UUID that must survive recomputation, since views refer to persons. After matching, each cluster takes the existing person holding most of its accounts, with ties going to a person the user named, then to the lowest UUID. A cluster with none gets a new person. When persons merge, keep the absorbed ID as an alias; add a `person_alias(old_id, person_id)` table for this. `person:"NAME"` resolves by name when the query runs, `person:ID` exactly. If a name fits several persons, the query matches all of them and the listing says so.

`indiocdb people me ACCOUNT` marks the user's own person, for `person:me`. For Indico, `client.who()` gives the user's e-mail address, whose MD5 finds the account, so propose it.

### 9.4 Making it easy

**Suggestions queue** (web `/people/suggestions`, TUI `P` then `s`): one card per *name*, not per pair, so a name with four accounts is one decision.

```
Wei Wang                                             3 accounts, not joined
 [1] dune-docdb  id 412       BNL                    14 documents, latest "Cold box test…"
 [2] bnl-indico  w…@ hash 9f  Brookhaven Nat. Lab.    8 talks, latest "Cold box test…"   same title as 1
 [3] bnl-indico  hash 41      Peking University       2 talks, latest "Neutron flux…"
 [a] all one person   [1 2] choose which are the same   [d] all different   [s] skip
```

**Person page:** accounts with the reason for each, *separate this account*, *add an account* (type-ahead over names), rename, and the person's records at all sites.

- Separating an account records "different" against each remaining account of the person. Without that, a rule would join it again.
- Joining accounts that have a "different" decision replaces that decision.
- Every change can be undone from the page that follows it.

### 9.5 Export and import

```json
{
  "format": "indiocdb-associations/1",
  "exported_at": "2026-12-26T12:00:00Z",
  "persons": [
    {"name": "Jane Doe",
     "accounts": [
       {"site": "docs.dunescience.org", "backend": "docdb", "key": "id:77", "name": "Jane Doe"},
       {"site": "indico.bnl.gov", "backend": "indico", "key": "email:0cc1…", "name": "Jane Doe"}]}],
  "different": [
    [{"site": "docs.dunescience.org", "key": "id:412"}, {"site": "indico.bnl.gov", "key": "email:41ab…"}]]
}
```

- Sites are named by `canonical`, never by the user's own short name.
- By default only **manual** decisions are exported. `--all` adds automatic ones. `--query` limits export to persons in a result.
- **An unsalted MD5 of an e-mail address is easily reversed by guessing**, so the file reveals addresses to anyone who can guess them. `export` says so. `--no-email` drops `email:` accounts, leaving only those with DocDB IDs and names.
- `import` shows what would change and asks first. Decisions get `origin = 'import'` and `source` = the file name, so one import can be withdrawn whole. Accounts not known here yet are kept in a pending table and applied when they first appear.

## 10 Interfaces

All interfaces call the service layer (section 13). None contains SQL or talks to a backend.

### 10.1 CLI

| Command | Does |
|---|---|
| `site add NAME URL`, `list`, `check`, `remove` | Manage sites. `add` detects the backend from the URL |
| `taxa SITE [NAME]` | Browse the taxonomy; `--remote` asks the site |
| `fetch`, `refresh`, `get`, `drop` | Retrieval (section 4) |
| `ls QUERY`, `show URI`, `open URI` | List, detail, open the main file |
| `search TEXT`, `similar URI` | Search (section 7) |
| `summarize QUERY`, `embed`, `index [--full]` | Processing |
| `people list`, `show`, `join`, `separate`, `rename`, `me`, `suggest`, `export`, `import` | Section 9 |
| `view save`, `list`, `show`, `rm`, `feed`, `export` | Section 8 |
| `status`, `coverage`, `jobs`, `doctor` | State and problems |
| `tui`, `web` | Start an interface |

Every listing takes `--json`. Data goes to stdout, messages to stderr. Exit status is 0 for success, 1 for an error and 2 for wrong usage. CLI commands run their job in the foreground with progress, unless `--background`.

### 10.2 Web

Flask, server-rendered, no JavaScript needed. Small scripts may improve pages, such as live job progress, but nothing depends on them.

| Path | Page |
|---|---|
| `/` | Search box, saved views, today's events, coverage summary |
| `/search?q=&in=` | Results with passages and facets (site, kind, person, year) |
| `/ls?q=` | Any query, in any layout; *save as view*; feed links |
| `/r/<uri>` | A record: metadata, people, files, text, summary, relations, original link, *get files*, *fetch again* |
| `/site/<name>/…` | The site's taxonomy as a tree, each node marked fetched or not, with a *fetch* form |
| `/view/<name>` | A saved view |
| `/calendar?month=&q=` | Month grid of events |
| `/people`, `/people/<id>`, `/people/suggestions` | Section 9.4 |
| `/jobs` | Progress, errors, cancel |
| `/file/<id>` | A local file, or an offer to get it |
| `/feed/…` | Section 8.4 |

**Browsers refuse `file://` links from web pages**, so local files are served through `/file/<id>`. The page also shows the local path as text to copy.

### 10.3 TUI

Textual. It calls the service layer directly and needs no web server.

- **Left:** a tree of views, sites with their taxonomies, and people. **Right:** the list. **Below:** a preview of the record or the matching slide's text.
- Keys: `/` search, `:` query, `Enter` open the record, `o` open the file, `O` open the original URL, `g` get files, `f` fetch, `s` save as view, `P` people, `J` jobs, `?` help.
- Blocking calls run in Textual workers, each with its own SQLite connection.

### 10.4 Jobs

- `job` rows are claimed in a `BEGIN IMMEDIATE` transaction. `dedupe` stops the same work being queued twice.
- Whoever queues a job starts a detached `indiocdb worker` if none is alive. The worker exits when the queue is empty. A lock file ensures there is one worker.
- At most one job per site runs at a time; jobs for different sites may run in parallel. Embedding and summarizing have their own slot.
- A `running` job whose process is gone becomes `failed`, and can be repeated safely, since every stage is idempotent.
- Cancelling takes effect between batches.

Use WAL mode, `busy_timeout`, and short write transactions. Never hold one across a network request. Refuse to write the database on a network filesystem, as WCKB does.

## 11 Configuration

`~/.config/indiocdb/config.toml`. Data in `~/.local/share/indiocdb/`: `indiocdb.sqlite` and `sites/NAME/`. Cache in `~/.cache/indiocdb/`: `vectors.sqlite` and logs. The usual XDG variables apply, and `INDIOCDB_CONFIG` selects another file.

```toml
timezone = "America/New_York"
week_start = "monday"

[site.dune-docdb]
backend = "docdb"
url = "https://docs.dunescience.org/cgi-bin/sso"
canonical = "docs.dunescience.org"     # default: the host; must differ if two instances share one
timezone = "America/Chicago"           # of times the site gives without a zone
label = "DUNE"
# dataset = "~/.cache/wckb/docdb/docs.dunescience.org"   # reuse an existing dataset

[[site.dune-docdb.track]]
selector = "changed"
window = "-30d.."

[site.bnl-indico]
backend = "indico"
url = "https://indico.bnl.gov"

[[site.bnl-indico.peer]]                # written to <host>.toml by `peer add`
name = "hokum"
path = "hokum:/srv/bv/annexes/bnl-indico"
# site = "bnl"; command = "/path/to/indiocdb"

[site.fnal-indico]
backend = "indico"
url = "https://indico.fnal.gov"

[scopes]
dune = "site:dune-docdb or under:fnal-indico/category/443"

[[embed]]                               # may repeat: tried in order
url = "http://localhost:8080"           # OpenAI-compatible, with or without /v1
model = "nomic-embed-text-v1.5"         # what this service calls the model
identity = "nomic"                      # what the vectors are kept by; default: model
dimensions = 768
trusted = true                          # may be sent protected text
# api_key_passname = "embed/key"; batch = 32; parallel = 1; timeout = 120
# document_prefix = "…"; query_prefix = "…"

[[summarize]]                           # the same, but for dimensions, batch, parallel and prefixes
url = "http://localhost:8081"           # without it, the model is one of simonw's llm
model = "…"
context_tokens = 24000                  # longer texts are summarized in parts
trusted = false
# options = { temperature = 0 }

[index]
chunk_chars = 1500
sqlite_vec = true

[people]
auto = "name"                           # name, email, off

[limits]
confirm_requests = 500
file_size = "200M"
summary_tokens = 200000
```

**One computer's own settings.** `<host>.toml` beside `config.toml`, named by the short host name (or `$INDIOCDB_HOST`), is read after it, so one directory can serve several computers. It overrides setting by setting, except that a task's services are taken from one file as a whole: a host lists those it uses. This and the keys of `[[embed]]` are orgface's, so its host files can be copied; `trusted`, the prefixes and `timeout` are indiocdb's additions.

**Several services for a task** are tried in order. One may stand in for the first only if it has the same `identity`, since vectors of different models cannot be compared, and only if it is trusted when the first is, so that what may be sent does not depend on which of them is up. `doctor` tells of those never used. A key is `api_key`, `$INDIOCDB_EMBED_API_KEY` or `$INDIOCDB_SUMMARIZE_API_KEY`, or the first line of the pass(1) entry `api_key_passname`.

Views are data, in the database. Sites, scopes and services are configuration, in the file. `indiocdb view save --file views.toml` exports and restores views as text.

## 12 Privacy and security

The database holds protected material in readable form: treat it like the user's mailbox.

1. **Text leaves the machine only by permission.** Embedding and LLM services receive protected text only if marked `trusted = true`. The default is false, and unknown protection counts as protected. This applies to **queries** too, since they can be sensitive: say once when a query goes to a remote service. Skipped records are counted, not silently ignored.
2. **Collaboration rules still apply.** Being able to read a document does not mean being allowed to send it to an outside service. `site check` should remind the user when `trusted` is set for a non-local address.
3. **Files:** database and datasets are created with mode 0700/0600.
4. **Web UI:** bind to 127.0.0.1. Require a token, given once in the URL and then kept in an `HttpOnly` cookie. Check the `Host` header against DNS rebinding, and use a CSRF field on every form. WCKB's `web/__init__.py` does all of this.
5. **Fetched content is hostile.** Escape all site text in templates. Sanitize any HTML shown, such as minutes. Serve files with `Content-Security-Policy: sandbox` and `X-Content-Type-Options: nosniff`. Never serve a path outside a dataset; resolve symlinks first, since annexed files are symlinks into `.git/annex`.
6. **Prompt injection.** Slides can contain instructions. The summarizer gets no tools, and its output is shown as untrusted text and never acted on.
7. **A peer is trusted with everything of a site** (section 4.7): protected records, the text of protected files, and files. `trusted` and the remotes' `shareprotected` say nothing of peers. Its user should be one who may see it all.
8. **Being a good client.** Keep the remotes' pause and retry behavior. Run one job per site. Never fetch a whole site implicitly.

## 13 Code layout

```
src/indiocdb/
  config.py       settings, paths
  db.py           connections, schema, migrations (PRAGMA user_version)
  schema.sql      Appendix A
  peers.py        peers: reaching them, setting them up, pull and push
  exchange.py     texts, summaries, vectors and coverage for peers
  backends/
    base.py       Backend protocol: check, taxa, resolve, estimate, list, fetch, get, drop
    docdb.py      the only module importing annex_docdb
    merging.py    merging a peer's dataset
    indico.py     the only module importing annex_indico
    annex.py      git and git-annex commands: diff, get --json, drop, whereis
  indexer/
    core.py       changed paths, upserts, closure
    docdb.py      document.json, taxonomy.json -> rows   (pure functions)
    indico.py     event.json, category.json -> rows      (pure functions)
  text/           extract.py, ocr.py, units.py (splitting), summarize.py
  services.py     the model services: keys, order, trust
  vectors.py      embedding, cache, KNN, pooling
  query/          parse.py, compile.py, dates.py, plan.py
  search.py       words, meaning, fusion, passages
  people.py       name keys, matcher (Appendix B), decisions, export, import
  views.py        saved views
  render/         rss.py, ical.py, text.py, json.py
  jobs.py         queue, worker
  service.py      what the interfaces call
  cli.py  tui/  web/
tests/
```

Rules that keep this workable:

- Interfaces call `service.py` only. `service.py` returns dataclasses, not rows.
- Turning JSON into rows is done by pure functions, tested from saved JSON without git or a network.
- Imports in `cli.py` are lazy, so commands start quickly.
- One exception type, `IndiocdbError`, is for messages to the user; the CLI prints it as one line.

**Dependencies:** `click`, `sqlite-vec`, `git-annex-remote-docdb`, `git-annex-remote-indico`, `icalendar`. **Extras:** `web` (Flask), `tui` (Textual), `pdf` (PyMuPDF), `pptx` (python-pptx), `llm` (llm). **Programs:** git-annex 10.20250605 or later (WCKB found an earlier Debian package insufficient), and optionally pdftotext, pandoc, tesseract and LibreOffice. RSS is simple enough to write with `xml.etree`.

**Tests.** Both remotes' `tests/conftest.py` contain fakes. DocDB's is a local HTTP server that behaves like a site behind single sign-on, with a model a test can change. Copy and extend these, and use real temporary git-annex repositories. Use a deterministic fake embedder and a fake LLM. Mark tests that need real sites and skip them by default.

## 14 Reuse from WCKB

WCKB is at `~/dev/wckb`; its modules are in `src/kb/`.

| Need | WCKB | How |
|---|---|---|
| Sites as datasets, selections, updates | `docdb.py`, `indico.py`, `docs/howto/docdb.md`, `docs/howto/indico.md` | Read for behavior; drop the DataLad and item layers |
| Extraction and OCR | `transforms.py`, `ocr.py` | Port the `run` methods |
| Embeddings, vector cache, KNN | `embed.py` | Port `Embedder`, the cache and `_nearest`; add levels and filtering |
| Full-text and fusion | `query.py` (`match_expression`, `_fts`), `search.py` | Port |
| LLM settings and secrets | `assistant.py`, `secrets.py` | Port the settings and secret specs |
| Web application and safety | `web/__init__.py`, `web/caps.py`, `web/files.py`, `docs/decisions/0007-web-ui.md` | Port the token, Host, CSRF and sandbox parts |
| Detached jobs | `jobs.py` | Same idea, but rows in the database |

Where indiocdb deliberately differs:

| | WCKB | indiocdb |
|---|---|---|
| Unit of interest | Knowledge items a person or LLM files | Every record fetched |
| Index covers | Items, never whole sources | All fetched metadata |
| Change | Append-only, superseded | Follows the site; history is in git |
| Indico | Files added by hand | Events and contributions indexed at once |

WCKB can use the same datasets as sources. A later `indiocdb` link type in WCKB could cite a record by its URI. Copying code first is fine. If both copies settle, factor out a shared package for extraction and embedding.

## 15 Changes wanted in the remotes

The remotes are the user's own projects, so these are practical. They are followed in the kata projects `gar-docdb` and `gar-indico`. Until each exists, use the interim in the adapter.

| # | Package | Change | Interim | Priority |
|---|---|---|---|---|
| U1 | docdb | Ingest the calendar from `ListEventsBy?allevents=1&format=ical` into `events.json` | Fetch it with the package's signed-in `Client.request()` and write the file from the adapter | **High:** "events today" depends on it |
| U2 | docdb | List authors from `ListAuthors` (ID, name, institution) | Same | **High:** fetching by name depends on it |
| U3 | both | An option not to render HTML | Batch the calls | Medium; grows with the dataset |
| U4 | indico | Fetch events in bulk from `export/categ/ID.json?detail=sessions` (up to 100 a page) | One request per event | Medium |
| U5 | indico | Keep `creationDate`, `chairs`, `folders` and `hasAnyProtection` in the category's event list; the API already sends them | Known only at full depth | Medium: makes listing depth far more useful |
| U6 | docdb | Names of event groups from `ListAllMeetings`, and the access groups from `ListGroups` | Written to `groups.json` by `taxa --remote` | Medium |

For U1, the calendar gives times for events that documents name by ID. Merge by event ID, letting the calendar win for times and `document.json` for the event group. Session entries stay separate records, as in section 5.1, except the only session of an event that a document names. After documents or the calendar were fetched, each such event that the calendar lacks is asked for once (at most 200 in one go), and the answer is kept as `session_of` in `events.json`. The two then are one record, the event's, with the session's times, place, moderators and topics. If the event gets a second session, the calendar lists the event itself, and the link is dropped.

## 16 Milestones

Each ends with something usable and tested.

| M | Delivers | Done when |
|---|---|---|
| **M0** Skeleton | Package, configuration, schema and migrations, `site add/list/check` | The schema loads; `site check` works on one real site of each kind |
| **M1** Metadata | Adapters, `fetch`, `index`, `taxa`, `ls`, `show`, coverage, jobs in the foreground | A DocDB topic and an Indico category index from the fakes; asking again changes nothing; deleting the database and reindexing gives the same records |
| **M2** Queries and views | Language, planner, saved views, RSS, iCal, U1 and U2 (or interims) | The three example views give correct output in text, RSS and iCal, across two sites of each kind |
| **M3** Files and words | `get`, `drop`, extraction, units, full-text search with passages | A phrase on slide 12 is found and reported as slide 12, with working local and original links |
| **M4** Meaning | Vector cache, three levels, hybrid search, `similar` | Filtered semantic search returns only filtered records; reindexing embeds nothing again |
| **M5** People | Matcher, decisions, suggestions, export and import | Appendix B's cases pass; a separated account stays separate after a refetch; export then import into an empty database restores the decisions |
| **M6** Web | All pages, background jobs, feeds | Usable without JavaScript; the tests for token, Host, CSRF, path traversal and hostile HTML pass |
| **M7** TUI | Browse, search, fetch, people | The same tasks as the web UI, by keyboard |
| **M8** Summaries | Summaries, their indexing, privacy gate, budget | An untrusted service is never sent protected text, shown by a test |

M1 to M3 are the core. M4 to M8 depend on them but hardly on each other, so their order can change.

**Probe first**, during M0, on the real sites:

1. Does `ListEventsBy?allevents=1&format=ical` answer, and are its times local?
2. How long does listing a large Indico category take, and how many events a month does it hold?
3. How often do speakers have an `emailHash`? The quality of matching depends on it.
4. How large is a month of `changed` in the DocDB of interest?

## 17 Open questions

Each has a default, so none blocks the start.

| # | Question | Default |
|---|---|---|
| Q1 | Is GPL-3.0-or-later acceptable? It follows from importing the remotes (D3) | Yes |
| Q2 | Should documents and talks that are the same material be shown as one? | Show both, linked by `same_file` |
| Q3 | Index the text of older DocDB versions? | No; latest only |
| Q4 | May names be joined automatically without an e-mail match? | Yes, when clear (9.2) |
| Q5 | Should opening a listed-only event fetch it at once? | Yes: one request, and only when the user opens it |
| Q6 | Keep file contents after extracting text? | Keep, with `drop` available |
| Q7 | Which embedding model and LLM, and are they local? | Set for each computer in its `<host>.toml`. Search works by words until one is set |

## Appendix A: schema

`indiocdb.sqlite`. Open with `PRAGMA foreign_keys = ON`, `journal_mode = WAL` and `busy_timeout = 10000`. Dates are `YYYY-MM-DD`; times are ISO 8601 in UTC, ending in `Z`.

Still to add, as described in the text: `person_alias` (9.3) and pending imported decisions (9.5).

```sql
-- Sites, and what has been asked of them ------------------------------------
CREATE TABLE site (
  site_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE,            -- short name from the config: dune-docdb
  kind TEXT NOT NULL CHECK (kind IN ('docdb','indico')),
  base_url TEXT NOT NULL,               -- as the remote wants it (.../cgi-bin/sso)
  canonical TEXT NOT NULL UNIQUE,       -- names the instance to other users: docs.dunescience.org
  dataset TEXT NOT NULL,                -- path of the git-annex repository
  prefix TEXT NOT NULL,                 -- the site's tree within it
  indexed_commit TEXT                   -- the dataset is indexed up to here
) STRICT;
CREATE TABLE coverage (                 -- what was fetched, and when
  coverage_id INTEGER PRIMARY KEY,
  site_id INTEGER NOT NULL REFERENCES site,
  selector TEXT NOT NULL,               -- canonical: category:443
  first_day TEXT, last_day TEXT,        -- the window asked for; NULL: unbounded
  depth TEXT NOT NULL CHECK (depth IN ('list','full')),
  state TEXT NOT NULL CHECK (state IN ('ok','partial','failed')),
  asked_at TEXT NOT NULL, found INTEGER, error TEXT
) STRICT;
CREATE INDEX coverage_site ON coverage(site_id, selector);

-- Records: everything that can be listed or opened ---------------------------
CREATE TABLE record (
  record_id INTEGER PRIMARY KEY,
  uri TEXT NOT NULL UNIQUE,             -- docdb:HOST/doc/N, indico:HOST/event/N/contribution/M
  site_id INTEGER NOT NULL REFERENCES site,
  kind TEXT NOT NULL CHECK (kind IN ('document','event','session','contribution')),
  native_id TEXT NOT NULL,
  parent_id INTEGER REFERENCES record,  -- contribution -> event
  depth TEXT NOT NULL CHECK (depth IN ('list','full')),
  title TEXT NOT NULL, url TEXT NOT NULL,
  version INTEGER, doctype TEXT, location TEXT,
  start_at TEXT, end_at TEXT,           -- UTC, ISO 8601; NULL for documents
  first_day TEXT, last_day TEXT,        -- what when: matches (section 5.4)
  all_day INTEGER NOT NULL DEFAULT 0,
  created_at TEXT, modified_at TEXT,    -- as the site says, UTC
  seen_at TEXT NOT NULL,                -- first seen here
  protected INTEGER,                    -- 1, 0, or NULL: unknown
  source_path TEXT NOT NULL,            -- the JSON in the dataset this came from
  gone_at TEXT                          -- no longer offered by the site
) STRICT;
CREATE INDEX record_days ON record(first_day, last_day);
CREATE INDEX record_modified ON record(modified_at);
CREATE INDEX record_parent ON record(parent_id);
CREATE TABLE relation (                 -- document for an event, cross-reference, same file
  src INTEGER NOT NULL REFERENCES record ON DELETE CASCADE,
  dst INTEGER NOT NULL REFERENCES record ON DELETE CASCADE,
  rel TEXT NOT NULL CHECK (rel IN ('for_event','cites','same_file')),
  PRIMARY KEY (src, dst, rel)
) STRICT, WITHOUT ROWID;
CREATE TABLE taxon (
  taxon_id INTEGER PRIMARY KEY,
  site_id INTEGER NOT NULL REFERENCES site,
  kind TEXT NOT NULL CHECK (kind IN ('topic','category','eventgroup','doctype','keyword')),
  native_id TEXT NOT NULL, name TEXT NOT NULL,
  parent_id INTEGER REFERENCES taxon,
  UNIQUE (site_id, kind, native_id)
) STRICT;
CREATE TABLE taxon_closure (            -- every ancestor of every taxon, itself included
  ancestor INTEGER NOT NULL REFERENCES taxon ON DELETE CASCADE,
  descendant INTEGER NOT NULL REFERENCES taxon ON DELETE CASCADE,
  hops INTEGER NOT NULL, PRIMARY KEY (ancestor, descendant)
) STRICT, WITHOUT ROWID;
CREATE TABLE record_taxon (
  record_id INTEGER NOT NULL REFERENCES record ON DELETE CASCADE,
  taxon_id INTEGER NOT NULL REFERENCES taxon ON DELETE CASCADE,
  PRIMARY KEY (taxon_id, record_id)
) STRICT, WITHOUT ROWID;
CREATE TABLE file (
  file_id INTEGER PRIMARY KEY,
  record_id INTEGER NOT NULL REFERENCES record ON DELETE CASCADE,
  version INTEGER,                      -- DocDB's; NULL for Indico
  name TEXT NOT NULL, description TEXT, is_main INTEGER NOT NULL DEFAULT 0,
  path TEXT,                            -- in the dataset; NULL: a link, or not registered
  url TEXT NOT NULL, media_type TEXT, size INTEGER,
  annex_key TEXT, md5 TEXT, modified_at TEXT,
  present INTEGER NOT NULL DEFAULT 0,   -- its content is on this machine
  current INTEGER NOT NULL DEFAULT 1    -- of the record's latest version
) STRICT;
CREATE UNIQUE INDEX file_one ON file(record_id, coalesce(version, 0), url);

-- People ----------------------------------------------------------------------
CREATE TABLE account (                  -- a name as one site knows it
  account_id INTEGER PRIMARY KEY,
  site_id INTEGER NOT NULL REFERENCES site,
  key TEXT NOT NULL,                    -- id:77, email:<md5>, name:jane doe|bnl
  display_name TEXT NOT NULL, name_key TEXT NOT NULL,  -- name_key: normalized, for matching
  affiliation TEXT, email_hash TEXT,
  UNIQUE (site_id, key)
) STRICT;
CREATE INDEX account_name ON account(name_key);
CREATE INDEX account_email ON account(email_hash);
CREATE TABLE record_account (
  record_id INTEGER NOT NULL REFERENCES record ON DELETE CASCADE,
  account_id INTEGER NOT NULL REFERENCES account,
  role TEXT NOT NULL CHECK (role IN ('author','coauthor','speaker','submitter','chair','convener','creator','moderator')),
  position INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, record_id, role)
) STRICT, WITHOUT ROWID;
CREATE INDEX record_account_record ON record_account(record_id);
CREATE TABLE person (
  person_id TEXT PRIMARY KEY,           -- a UUID
  display_name TEXT NOT NULL,
  named_by_user INTEGER NOT NULL DEFAULT 0,
  is_me INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE TABLE decision (                 -- what a person said (or imported) of two accounts
  account_a INTEGER NOT NULL REFERENCES account,
  account_b INTEGER NOT NULL REFERENCES account,
  same INTEGER NOT NULL CHECK (same IN (0,1)),
  origin TEXT NOT NULL CHECK (origin IN ('manual','import')),
  source TEXT, decided_at TEXT NOT NULL,
  PRIMARY KEY (account_a, account_b), CHECK (account_a < account_b)
) STRICT, WITHOUT ROWID;
CREATE TABLE person_account (           -- computed from decisions and the rules
  account_id INTEGER PRIMARY KEY REFERENCES account,
  person_id TEXT NOT NULL REFERENCES person,
  why TEXT NOT NULL                     -- alone, manual, import, email, name
) STRICT;
CREATE INDEX person_account_person ON person_account(person_id);
CREATE TABLE suggestion (               -- likely, but not clear enough to link
  account_a INTEGER NOT NULL REFERENCES account,
  account_b INTEGER NOT NULL REFERENCES account,
  score REAL NOT NULL, evidence TEXT NOT NULL,         -- JSON
  PRIMARY KEY (account_a, account_b), CHECK (account_a < account_b)
) STRICT, WITHOUT ROWID;

-- Text, for search ------------------------------------------------------------
CREATE TABLE text (
  text_id INTEGER PRIMARY KEY,
  record_id INTEGER NOT NULL REFERENCES record ON DELETE CASCADE,
  file_id INTEGER REFERENCES file ON DELETE CASCADE,   -- NULL: the record's own text
  source TEXT NOT NULL CHECK (source IN ('metadata','minutes','extracted','summary')),
  tool TEXT NOT NULL,                   -- extractor or model, with its version
  input_hash TEXT NOT NULL,             -- of what it was made from
  fidelity TEXT NOT NULL CHECK (fidelity IN ('exact','extracted','ocr','llm')),
  made_at TEXT NOT NULL
) STRICT;
CREATE UNIQUE INDEX text_one ON text(record_id, coalesce(file_id, 0), source);
CREATE TABLE unit (                     -- a page, slide or section; or all of a short text
  unit_id INTEGER PRIMARY KEY,
  text_id INTEGER NOT NULL REFERENCES text ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('page','slide','section','whole')),
  label TEXT NOT NULL,                  -- "slide 12", "3.2 Noise"
  page INTEGER, anchor TEXT, heading TEXT,
  body TEXT NOT NULL
) STRICT;
CREATE INDEX unit_text ON unit(text_id, seq);
CREATE TABLE chunk (                    -- what is indexed and embedded; most units are one chunk
  chunk_id INTEGER PRIMARY KEY,
  unit_id INTEGER NOT NULL REFERENCES unit ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  title TEXT NOT NULL, people TEXT NOT NULL,           -- repeated from the record, for ranking
  heading TEXT NOT NULL, body TEXT NOT NULL
) STRICT;
CREATE INDEX chunk_unit ON chunk(unit_id);
CREATE VIRTUAL TABLE chunk_fts USING fts5(title, people, heading, body,
  content='chunk', content_rowid='chunk_id', tokenize="porter unicode61 remove_diacritics 2");
CREATE TRIGGER chunk_ai AFTER INSERT ON chunk BEGIN
  INSERT INTO chunk_fts(rowid, title, people, heading, body)
  VALUES (new.chunk_id, new.title, new.people, new.heading, new.body); END;
CREATE TRIGGER chunk_ad AFTER DELETE ON chunk BEGIN
  INSERT INTO chunk_fts(chunk_fts, rowid, title, people, heading, body)
  VALUES ('delete', old.chunk_id, old.title, old.people, old.heading, old.body); END;
CREATE TRIGGER chunk_au AFTER UPDATE ON chunk BEGIN
  INSERT INTO chunk_fts(chunk_fts, rowid, title, people, heading, body)
  VALUES ('delete', old.chunk_id, old.title, old.people, old.heading, old.body);
  INSERT INTO chunk_fts(rowid, title, people, heading, body)
  VALUES (new.chunk_id, new.title, new.people, new.heading, new.body); END;
CREATE TABLE embedding (                -- which vector stands for what
  embedding_id INTEGER PRIMARY KEY,
  text_id INTEGER NOT NULL REFERENCES text ON DELETE CASCADE,
  unit_id INTEGER REFERENCES unit ON DELETE CASCADE,   -- NULL: the whole text
  chunk_id INTEGER REFERENCES chunk ON DELETE CASCADE, -- NULL: the whole unit
  vec_key TEXT NOT NULL                 -- vectors.sqlite: sha256 of the text, or pool:<sha256>
) STRICT;
CREATE INDEX embedding_key ON embedding(vec_key);
CREATE INDEX embedding_text ON embedding(text_id);

-- The user's own, and work in hand ---------------------------------------------
CREATE TABLE summary (                  -- costly to remake, so kept apart from text
  input_hash TEXT NOT NULL, model TEXT NOT NULL, prompt TEXT NOT NULL,  -- prompt: its version
  body TEXT NOT NULL, made_at TEXT NOT NULL,
  PRIMARY KEY (input_hash, model, prompt)
) STRICT, WITHOUT ROWID;
CREATE TABLE view (
  name TEXT PRIMARY KEY, title TEXT NOT NULL,
  query TEXT NOT NULL, sort TEXT NOT NULL DEFAULT 'date', max_rows INTEGER NOT NULL DEFAULT 200,
  layout TEXT NOT NULL DEFAULT 'list' CHECK (layout IN ('list','agenda','people')),
  max_age INTEGER,                      -- seconds before a view asks for a refresh; NULL: never
  feed_salt TEXT NOT NULL               -- changing it cancels the view's feed URLs
) STRICT;
CREATE TABLE job (
  job_id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL CHECK (kind IN ('fetch','get','drop','index','extract','embed','summarize','match')),
  site_id INTEGER REFERENCES site, args TEXT NOT NULL,  -- JSON
  dedupe TEXT NOT NULL,                 -- one queued job for each piece of work
  state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','failed','cancelled')),
  progress TEXT, error TEXT, pid INTEGER,
  created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
) STRICT;
CREATE UNIQUE INDEX job_once ON job(dedupe) WHERE state = 'queued';
```

`vectors.sqlite`, attached as `vectors`:

```sql
CREATE TABLE model (model_id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE, dim INTEGER NOT NULL) STRICT;
CREATE TABLE vector (
  vector_id INTEGER PRIMARY KEY,
  model_id INTEGER NOT NULL REFERENCES model, vec_key TEXT NOT NULL,
  vec BLOB NOT NULL,                    -- little-endian float32, unit length
  UNIQUE (model_id, vec_key)
) STRICT;
-- for each model: CREATE VIRTUAL TABLE vec_<model_id> USING vec0(embedding float[<dim>] distance_metric=cosine);
```

A filtered nearest-neighbor query, as tested:

```sql
SELECT r.uri, e.unit_id, n.distance
FROM (SELECT rowid, distance FROM vectors.vec_1
      WHERE embedding MATCH :query AND k = :k
        AND rowid IN (SELECT v.vector_id FROM vectors.vector v
                      JOIN embedding e USING (vec_key) JOIN text t USING (text_id)
                      JOIN record r USING (record_id)
                      WHERE v.model_id = 1 AND r.kind = 'document')) n
JOIN vectors.vector v ON v.vector_id = n.rowid
JOIN embedding e USING (vec_key) JOIN text t USING (text_id) JOIN record r USING (record_id)
ORDER BY n.distance;
```

The outer joins can bring back records that the filter left out, when two share the same text. Apply the filter to `r` again outside.

## Appendix B: account matcher

A working prototype of rules 1 to 4 of section 9.2, and of suggestions for equal names that are not clear. Suggestions by initial or spelling, and the scoring of evidence, are left to write.

```python
import re, unicodedata, itertools
from collections import defaultdict
def name_key(name):
    if "," in name:                                   # "Doe, Jane" -> "Jane Doe"
        last, _, first = name.partition(","); name = f"{first} {last}"
    s = unicodedata.normalize("NFKD", name.casefold())
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(re.findall(r"[^\W\d_]+", s))
def full(key):
    t = key.split(); return len(t) >= 2 and len(t[0]) > 1 and len(t[-1]) > 1
def match(accounts, decisions):
    """accounts: id -> (site, name, email_hash, identified); decisions: (a, b, same, origin), a < b."""
    parent = {a: a for a in accounts}; members = {a: {a} for a in accounts}; why = {a: "alone" for a in accounts}
    def root(a):
        while parent[a] != a: a = parent[a]
        return a
    vetoes = {frozenset(d[:2]) for d in decisions if not d[2] and d[3] == "manual"}
    def join(a, b, reason):
        ra, rb = root(a), root(b)
        if ra == rb: return True
        if any(frozenset(p) in vetoes for p in itertools.product(members[ra], members[rb])): return False
        parent[rb] = ra; members[ra] |= members.pop(rb)
        for x in (a, b):
            if why[x] == "alone": why[x] = reason
        return True
    refused = []
    for origin in ("manual", "import"):
        if origin == "import": vetoes |= {frozenset(d[:2]) for d in decisions if not d[2] and d[3] == "import"
             and root(d[0]) != root(d[1])}
        for a, b, same, o in sorted(decisions):
            if same and o == origin and not join(a, b, origin): refused.append((a, b, origin))
    by_mail = defaultdict(list); by_name = defaultdict(list)
    for a, (_, n, e, _) in sorted(accounts.items()):
        if e: by_mail[e].append(a)
        by_name[name_key(n)].append(a)
    for group in by_mail.values():
        for b in group[1:]: join(group[0], b, "email")
    suggest = []
    for key, group in sorted(by_name.items()):
        roots = {root(a) for a in group}
        if len(roots) < 2: continue
        # clear: a full name, which no site has for two accounts it tells apart (a DocDB author ID, an
        # Indico e-mail hash) that are not joined yet
        per_site = defaultdict(set)
        for a in group:
            if accounts[a][3]: per_site[accounts[a][0]].add(root(a))
        if full(key) and all(len(r) == 1 for r in per_site.values()):
            for b in group[1:]:
                join(group[0], b, "name")
        else: suggest += [(a, b) for a, b in itertools.combinations(sorted(group), 2) if root(a) != root(b)
                          and frozenset((a, b)) not in vetoes]
    clusters = defaultdict(set)
    for a in accounts: clusters[root(a)].add(a)
    return sorted(map(sorted, clusters.values())), why, suggest, refused
```

Its test cases:

| Accounts | Expected |
|---|---|
| DocDB "Jane Doe"; BNL "Jane Doe" with hash h1; FNAL "J. Doe" with hash h1 | One person: by name and by e-mail |
| The same, plus BNL "Jane Doe" without a hash | Still one person |
| DocDB "J. Doe" | Alone; suggested with the FNAL "J. Doe" |
| DocDB "Wei Wang"; BNL "Wei Wang" with hashes w1 and w2 | Three persons, three suggested pairs |
| DocDB "José Núñez"; FNAL "Nunez, Jose" | One person |
| Manual "different" for DocDB and BNL "Jane Doe" | DocDB alone; BNL and FNAL together |
| Manual "different", then an imported "same" that contradicts it | Manual wins; the import is reported as refused |
