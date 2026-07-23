-- Wait-Time Optimizer -- local SQLite schema (user_version = 9)
--
-- Contract:
--   * Single file: optimizer.db
--   * Opened with PRAGMA journal_mode = WAL and PRAGMA foreign_keys = ON
--   * All identity PKs are UUIDv7 TEXT strings (time-ordered, offline-safe)
--   * All timestamps are ISO-8601 UTC (datetime('now') defaults are acceptable)
--   * Schema migrations are tracked via PRAGMA user_version (this file = 9)
--
-- Design principles:
--   * Questions are derived per workspace, not authored: mcq_questions rows are
--     generated from repo_sketches each session (origin 'generated'/'derived')
--   * Responses are append-only events (never overwrite an answer)
--   * project_knowledge holds durable codebase facts learned from answers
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

-- Question catalog (derived per workspace) -----------------------------------

CREATE TABLE mcq_questions (
  question_id   TEXT PRIMARY KEY,
  prompt        TEXT NOT NULL,
  category      TEXT NOT NULL,       -- knowledge_tag for derived/generated rows
  multi_select  INTEGER NOT NULL DEFAULT 0
                CHECK (multi_select IN (0, 1)),
  weight        REAL NOT NULL DEFAULT 1.0,
  active        INTEGER NOT NULL DEFAULT 1
                CHECK (active IN (0, 1)),
  -- NULL project_id marks a legacy preference seed: retired, never queued.
  project_id    TEXT REFERENCES projects(project_id),
  session_id    TEXT,
  origin        TEXT NOT NULL DEFAULT 'seed'
                CHECK (origin IN ('seed', 'derived', 'generated')),
  knowledge_tag TEXT,
  why_this_matters TEXT,
  sketch_fingerprint TEXT,
  created_at    TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z'
);

CREATE INDEX idx_mcq_questions_project
  ON mcq_questions(project_id, active, origin);

CREATE TABLE mcq_options (
  option_id     TEXT PRIMARY KEY,
  question_id   TEXT NOT NULL
                REFERENCES mcq_questions(question_id) ON DELETE CASCADE,
  label         TEXT NOT NULL,
  profile_tag   TEXT NOT NULL,       -- token the aggregator writes to the profile
  sort_order    INTEGER NOT NULL DEFAULT 0
);

-- Append-only response log ---------------------------------------------------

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

-- Codebase analysis + durable project knowledge ------------------------------

CREATE TABLE repo_sketches (
  fingerprint TEXT PRIMARY KEY,       -- sha256 over (relpath, size) manifest
  project_id  TEXT NOT NULL
              REFERENCES projects(project_id) ON DELETE CASCADE,
  sketch_json TEXT NOT NULL,
  file_count  INTEGER NOT NULL,
  truncated   INTEGER NOT NULL DEFAULT 0
              CHECK (truncated IN (0, 1)),
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX idx_repo_sketches_project
  ON repo_sketches(project_id, created_at DESC);

-- Durable answers about the codebase. Deliberately NOT project_traits: they do
-- not compete with provider traits for the memory budget and are keyed per
-- answered option (multi-select writes N rows). status: 'active' is injected
-- into prompts; 'superseded' was contradicted by a later answer; 'stale' aged
-- out of the injection set and is immediately askable again; 'unknown' is an
-- explicit "Not sure / varies" -- never injected, but it does hold the question
-- back for the re-confirmation window.
CREATE TABLE project_knowledge (
  knowledge_id      TEXT PRIMARY KEY,
  project_id        TEXT NOT NULL
                    REFERENCES projects(project_id) ON DELETE CASCADE,
  question_id       TEXT NOT NULL,
  knowledge_tag     TEXT NOT NULL,
  question_text     TEXT NOT NULL,
  answer_label      TEXT NOT NULL,
  answer_tag        TEXT NOT NULL,
  statement         TEXT NOT NULL,
  value_json        TEXT NOT NULL,
  confidence        REAL NOT NULL DEFAULT 0.55
                    CHECK (confidence >= 0.0 AND confidence <= 1.0),
  evidence_count    INTEGER NOT NULL DEFAULT 1,
  first_seen        TEXT NOT NULL,
  last_confirmed    TEXT NOT NULL,
  status            TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'superseded', 'stale',
                                      'unknown')),
  superseded_by     TEXT REFERENCES project_knowledge(knowledge_id),
  source_session_id TEXT
);

-- 'unknown' is inside the uniqueness scope: without it a declined answer could
-- accumulate duplicate rows and the re-confirm lookup would pick arbitrarily.
CREATE UNIQUE INDEX idx_knowledge_one_active
  ON project_knowledge(project_id, question_id, answer_tag)
  WHERE status IN ('active', 'unknown');

CREATE INDEX idx_knowledge_project_tag
  ON project_knowledge(project_id, knowledge_tag, status);

-- What was actually offered this session: makes the streaming queue refill
-- safe (a question can never be offered twice) and feeds the report.
CREATE TABLE session_question_log (
  session_id  TEXT NOT NULL
              REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
  question_id TEXT NOT NULL,
  position    INTEGER NOT NULL,
  offered_at  TEXT NOT NULL,
  outcome     TEXT NOT NULL DEFAULT 'offered'
              CHECK (outcome IN ('offered', 'answered', 'skipped', 'timeout')),
  PRIMARY KEY (session_id, question_id)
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

CREATE INDEX idx_mcq_responses_session    ON mcq_responses(session_id);
CREATE INDEX idx_mcq_options_question     ON mcq_options(question_id);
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
