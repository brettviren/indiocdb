-- The schema of indiocdb.sqlite (design, Appendix A).  Dates are YYYY-MM-DD; times are ISO 8601 in UTC,
-- ending in Z.  A change here needs a migration in db.py.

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
  abstract TEXT NOT NULL DEFAULT '',    -- or description, as plain text (not in Appendix A)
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
  kind TEXT NOT NULL CHECK (kind IN ('fetch','get','drop','index','extract','embed','summarize','match','taxa')),
  site_id INTEGER REFERENCES site, args TEXT NOT NULL,  -- JSON
  dedupe TEXT NOT NULL,                 -- one queued job for each piece of work
  state TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','running','done','failed','cancelled')),
  progress TEXT, error TEXT, pid INTEGER,
  created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT
) STRICT;
CREATE UNIQUE INDEX job_once ON job(dedupe) WHERE state = 'queued';

-- Not in Appendix A ------------------------------------------------------------
CREATE TABLE person_alias (             -- identities absorbed when persons merged (section 9.3)
  old_id TEXT PRIMARY KEY,
  person_id TEXT NOT NULL
) STRICT;
CREATE TABLE pending_decision (         -- imported, of accounts not known here yet (section 9.5)
  site_a TEXT NOT NULL, key_a TEXT NOT NULL,           -- the site's canonical name
  site_b TEXT NOT NULL, key_b TEXT NOT NULL,
  same INTEGER NOT NULL CHECK (same IN (0,1)),
  source TEXT NOT NULL, decided_at TEXT NOT NULL,
  PRIMARY KEY (site_a, key_a, site_b, key_b)
) STRICT, WITHOUT ROWID;
CREATE TABLE setting (                  -- odds and ends of state: the key that signs feed URLs
  name TEXT PRIMARY KEY, value TEXT NOT NULL
) STRICT, WITHOUT ROWID;
CREATE INDEX file_md5 ON file(md5) WHERE md5 IS NOT NULL;
CREATE INDEX file_path ON file(path) WHERE path IS NOT NULL;
CREATE INDEX record_source ON record(site_id, source_path);
CREATE INDEX record_taxon_record ON record_taxon(record_id);
CREATE INDEX taxon_closure_descendant ON taxon_closure(descendant);
CREATE INDEX text_file ON text(file_id) WHERE file_id IS NOT NULL;
CREATE INDEX relation_dst ON relation(dst);
CREATE INDEX embedding_unit ON embedding(unit_id);
CREATE INDEX embedding_chunk ON embedding(chunk_id);
CREATE INDEX decision_b ON decision(account_b);
CREATE INDEX suggestion_b ON suggestion(account_b);
CREATE INDEX taxon_parent ON taxon(parent_id);
