-- Wait-Time Optimizer -- local SQLite schema (user_version = 7)
--
-- Contract:
--   * Single file: optimizer.db
--   * Opened with PRAGMA journal_mode = WAL and PRAGMA foreign_keys = ON
--   * All identity PKs are UUIDv7 TEXT strings (time-ordered, offline-safe)
--   * All timestamps are ISO-8601 UTC (datetime('now') defaults are acceptable)
--   * Schema migrations are tracked via PRAGMA user_version (this file = 7)
--
-- Design principles:
--   * Catalogs are rows, not code (slider_definitions, mcq_questions, mcq_options)
--   * Responses are append-only events (never overwrite an answer)
--   * profile_snapshots holds derived, versioned aggregations only
--   * vault_mappings stores AES-256-GCM ciphertext only (never privacy firewall)

-- Identity & run tracking ----------------------------------------------------

CREATE TABLE projects (
  project_id    TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  archived      INTEGER NOT NULL DEFAULT 0
                CHECK (archived IN (0, 1)),
  secret_repo   INTEGER NOT NULL DEFAULT 0
                CHECK (secret_repo IN (0, 1)),
  trait_distill_digest_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE llm_runs (
  -- The coding prompt being waited on
  run_id        TEXT PRIMARY KEY,
  project_id    TEXT NOT NULL
                REFERENCES projects(project_id) ON DELETE RESTRICT,
  provider      TEXT NOT NULL,       -- "anthropic" | "openai" | "google" | free endpoint id
  model         TEXT NOT NULL,
  prompt_hash   TEXT NOT NULL,
  status        TEXT NOT NULL
                CHECK (status IN (
                  'queued', 'running', 'succeeded', 'failed', 'cancelled', 'held'
                )),
  started_at    TEXT NOT NULL,
  finished_at   TEXT
);

CREATE TABLE wait_sessions (
  -- One interactive Q&A window per run
  session_id    TEXT PRIMARY KEY,
  run_id        TEXT NOT NULL
                REFERENCES llm_runs(run_id) ON DELETE CASCADE,
  phase         TEXT NOT NULL DEFAULT 'IDLE'
                CHECK (phase IN (
                  'IDLE', 'WAITING', 'ASKING', 'CAPTURING',
                  'AGGREGATING', 'SNAPSHOT', 'DONE'
                )),
  started_at    TEXT NOT NULL,
  ended_at      TEXT
);

-- Question catalogs (data, not code) -----------------------------------------

CREATE TABLE slider_definitions (
  slider_key    TEXT PRIMARY KEY,
  label         TEXT NOT NULL,
  min_value     REAL NOT NULL,
  max_value     REAL NOT NULL,
  step          REAL NOT NULL,
  unit          TEXT,
  default_value REAL NOT NULL,
  category      TEXT NOT NULL
                CHECK (category IN ('budget', 'service', 'quality')),
  active        INTEGER NOT NULL DEFAULT 1
                CHECK (active IN (0, 1)),
  CHECK (min_value < max_value),
  CHECK (step > 0)
);

CREATE TABLE mcq_questions (
  question_id   TEXT PRIMARY KEY,
  prompt        TEXT NOT NULL,
  category      TEXT NOT NULL,
  multi_select  INTEGER NOT NULL DEFAULT 0
                CHECK (multi_select IN (0, 1)),
  weight        REAL NOT NULL DEFAULT 1.0,
  active        INTEGER NOT NULL DEFAULT 1
                CHECK (active IN (0, 1))
);

CREATE TABLE mcq_options (
  option_id     TEXT PRIMARY KEY,
  question_id   TEXT NOT NULL
                REFERENCES mcq_questions(question_id) ON DELETE CASCADE,
  label         TEXT NOT NULL,
  profile_tag   TEXT NOT NULL,       -- token the aggregator writes to the profile
  sort_order    INTEGER NOT NULL DEFAULT 0
);

-- Append-only response log ---------------------------------------------------

CREATE TABLE slider_responses (
  response_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL
                REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
  slider_key    TEXT NOT NULL
                REFERENCES slider_definitions(slider_key) ON DELETE RESTRICT,
  value         REAL NOT NULL,
  answered_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE mcq_responses (
  response_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id    TEXT NOT NULL
                REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
  question_id   TEXT NOT NULL
                REFERENCES mcq_questions(question_id) ON DELETE RESTRICT,
  option_id     TEXT NOT NULL
                REFERENCES mcq_options(option_id) ON DELETE RESTRICT,
  answered_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Derived, versioned profile -------------------------------------------------

CREATE TABLE profile_snapshots (
  snapshot_id   INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id    TEXT NOT NULL
                REFERENCES projects(project_id) ON DELETE RESTRICT,
  version       INTEGER NOT NULL,
  profile_json  TEXT NOT NULL,       -- canonical aggregation, reproducible
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (project_id, version)
);

-- Gateway attempt log (api_gateway_architecture) -----------------------------

CREATE TABLE gateway_attempts (
  attempt_id     INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id         TEXT NOT NULL
                 REFERENCES llm_runs(run_id) ON DELETE CASCADE,
  deployment_id  TEXT NOT NULL,      -- e.g. "anthropic-frontier", "groq-free"
  fallback_index INTEGER NOT NULL DEFAULT 0,
  outcome        TEXT NOT NULL
                 CHECK (outcome IN (
                   'delivered', 'rate_limited', 'unavailable', 'timeout',
                   'auth_failed', 'invalid_request', 'budget_blocked',
                   'policy_blocked'
                 )),
  http_status    INTEGER,            -- NULL for timeouts and budget blocks
  latency_ms     INTEGER,
  tokens_in      INTEGER NOT NULL DEFAULT 0,
  tokens_out     INTEGER NOT NULL DEFAULT 0,
  cost_usd       REAL NOT NULL DEFAULT 0.0,
  attempted_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Privacy vault (privacy_firewall_architecture) ------------------------------

CREATE TABLE vault_mappings (
  token        TEXT PRIMARY KEY,     -- "[[VLT:API_KEY:J7QF4A]]"
  run_id       TEXT NOT NULL
               REFERENCES llm_runs(run_id) ON DELETE CASCADE,
  entity_type  TEXT NOT NULL,
  ciphertext   BLOB NOT NULL,        -- AES-256-GCM sealed plaintext
  nonce        BLOB NOT NULL,        -- 96-bit, fresh per row, never reused
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE privacy_glossary (
  term_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  term         TEXT NOT NULL UNIQUE,
  entity_type  TEXT NOT NULL DEFAULT 'PROPRIETARY_TERM',
  added_at     TEXT NOT NULL DEFAULT (datetime('now')),
  active       INTEGER NOT NULL DEFAULT 1
               CHECK (active IN (0, 1))
);

-- Cross-session memory (context_memory_architecture) -------------------------

CREATE TABLE session_digests (
  digest_id      TEXT PRIMARY KEY,
  session_id     TEXT NOT NULL UNIQUE
                 REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
  project_id     TEXT NOT NULL
                 REFERENCES projects(project_id) ON DELETE RESTRICT,
  digest_json    TEXT NOT NULL,
  summary_text   TEXT NOT NULL,
  token_estimate INTEGER NOT NULL,
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE VIRTUAL TABLE digest_fts USING fts5(
  digest_id UNINDEXED,
  summary_text
);

CREATE TABLE project_traits (
  trait_id       TEXT PRIMARY KEY,
  project_id     TEXT NOT NULL
                 REFERENCES projects(project_id) ON DELETE CASCADE,
  trait_key      TEXT NOT NULL,
  category       TEXT NOT NULL
                 CHECK (category IN (
                   'budget', 'service', 'quality', 'providers', 'workflow'
                 )),
  statement      TEXT NOT NULL,
  value_json     TEXT,
  confidence     REAL NOT NULL
                 CHECK (confidence >= 0.0 AND confidence <= 1.0),
  evidence_count INTEGER NOT NULL DEFAULT 1,
  first_seen     TEXT NOT NULL,
  last_confirmed TEXT NOT NULL,
  status         TEXT NOT NULL DEFAULT 'active'
                 CHECK (status IN ('active', 'decayed', 'superseded')),
  superseded_by  TEXT REFERENCES project_traits(trait_id),
  origin         TEXT NOT NULL DEFAULT 'rule'
                 CHECK (origin IN ('rule', 'reflection'))
);

CREATE UNIQUE INDEX idx_traits_one_active_per_key
  ON project_traits(project_id, trait_key) WHERE status = 'active';

-- Performance indexes --------------------------------------------------------

CREATE INDEX idx_slider_responses_session ON slider_responses(session_id);
CREATE INDEX idx_mcq_responses_session    ON mcq_responses(session_id);
CREATE INDEX idx_gateway_attempts_run     ON gateway_attempts(run_id);
CREATE INDEX idx_vault_run                ON vault_mappings(run_id);

CREATE INDEX idx_llm_runs_project         ON llm_runs(project_id);
CREATE INDEX idx_wait_sessions_run        ON wait_sessions(run_id);
CREATE INDEX idx_profile_snapshots_project ON profile_snapshots(project_id);
CREATE INDEX idx_session_digests_project  ON session_digests(project_id);
CREATE INDEX idx_project_traits_project   ON project_traits(project_id);

-- Memory injection audit (Batch 10) ------------------------------------------

CREATE TABLE memory_injections (
  injection_id   TEXT PRIMARY KEY,
  run_id         TEXT NOT NULL
                 REFERENCES llm_runs(run_id) ON DELETE CASCADE,
  project_id     TEXT NOT NULL
                 REFERENCES projects(project_id) ON DELETE RESTRICT,
  bundle_hash    TEXT NOT NULL,
  token_total    INTEGER NOT NULL,
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_memory_injections_run ON memory_injections(run_id);
CREATE INDEX idx_memory_injections_project ON memory_injections(project_id);

-- Embeddings enrichment (Batch 12) -------------------------------------------

CREATE TABLE app_settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE digest_vectors (
  digest_id TEXT PRIMARY KEY
            REFERENCES session_digests(digest_id) ON DELETE CASCADE,
  embedding BLOB NOT NULL,
  model     TEXT NOT NULL,
  dims      INTEGER NOT NULL CHECK (dims = 768)
);

CREATE TABLE embed_jobs (
  job_id          TEXT PRIMARY KEY,
  digest_id       TEXT NOT NULL UNIQUE
                  REFERENCES session_digests(digest_id) ON DELETE CASCADE,
  status          TEXT NOT NULL
                  CHECK (status IN ('pending', 'succeeded', 'failed')),
  attempts        INTEGER NOT NULL DEFAULT 0,
  last_error      TEXT,
  next_attempt_at TEXT NOT NULL,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);

CREATE INDEX idx_embed_jobs_due ON embed_jobs(status, next_attempt_at);

INSERT INTO app_settings (key, value) VALUES
  ('embedding_model', 'gemini/gemini-embedding-001'),
  ('embedding_dims', '768');

-- Epoch summaries (Batch 14 reflection) --------------------------------------

CREATE TABLE epoch_summaries (
  epoch_id         TEXT PRIMARY KEY,
  project_id       TEXT NOT NULL
                   REFERENCES projects(project_id) ON DELETE CASCADE,
  first_session_at TEXT NOT NULL,
  last_session_at  TEXT NOT NULL,
  session_count    INTEGER NOT NULL,
  summary_text     TEXT NOT NULL,
  token_estimate   INTEGER NOT NULL,
  superseded       INTEGER NOT NULL DEFAULT 0
                   CHECK (superseded IN (0, 1)),
  created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_epoch_summaries_project
  ON epoch_summaries(project_id, superseded);
