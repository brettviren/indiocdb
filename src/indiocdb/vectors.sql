-- The schema of vectors.sqlite: a cache of vectors by model and text (design, D9).
CREATE TABLE IF NOT EXISTS model (model_id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE, dim INTEGER NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS vector (
  vector_id INTEGER PRIMARY KEY,
  model_id INTEGER NOT NULL REFERENCES model, vec_key TEXT NOT NULL,
  vec BLOB NOT NULL,                    -- little-endian float32, unit length
  UNIQUE (model_id, vec_key)
) STRICT;
