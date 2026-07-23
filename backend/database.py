"""Thread-safe SQLite access for the Wait-Time Optimizer.

Provides a connection-pooled :class:`DatabaseManager` that enables WAL mode and
foreign keys on every connection, applies :file:`schema.sql` when
``user_version`` is zero, and migrates older files forward.

Wait-session questions are no longer authored here: they are derived per
workspace by :mod:`backend.question_gen`. The legacy preference MCQs survive
only as retired (``active = 0``) rows so historical ``mcq_responses`` keep
their RESTRICT foreign key.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Iterator

__all__ = [
    "DatabaseError",
    "DatabaseManager",
    "SchemaInitializationError",
    "SeedError",
    "default_db_path",
]

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 9
_DEFAULT_EMBEDDING_MODEL = "gemini/gemini-embedding-001"
_DEFAULT_EMBEDDING_DIMS = "768"
_SCHEMA_FILENAME = "schema.sql"
_DEFAULT_POOL_SIZE = 4
_CHECKOUT_TIMEOUT_S = 30.0

# ---------------------------------------------------------------------------
# Retired preference catalog
#
# These four questions were the old wait-session questionnaire. They are the
# wrong product -- a wait session now asks about the user's codebase -- so they
# are seeded inactive and can never enter a question queue (build_question_queue
# filters on project_id, which is NULL for every seed). They are kept, not
# deleted, because mcq_responses.question_id is ON DELETE RESTRICT and older
# databases have answers pointing at them.
#
# (question_id, prompt, category, multi_select, weight,
#  options: list[(option_id, label, profile_tag, sort_order)])
_MCQ_SEEDS: tuple[
    tuple[
        str,
        str,
        str,
        int,
        float,
        tuple[tuple[str, str, str, int], ...],
    ],
    ...,
] = (
    (
        "provider_access_tier",
        "Which provider access model should this project use?",
        "providers",
        0,
        1.0,
        (
            ("opt_access_free_only", "Free tiers only", "free_only", 0),
            ("opt_access_byok", "Bring-your-own-key (BYOK)", "byok", 1),
            ("opt_access_mixed", "Mixed (free + BYOK)", "mixed", 2),
        ),
    ),
    (
        "preferred_providers",
        "Which LLM providers are preferred for this project?",
        "providers",
        1,
        1.0,
        (
            ("opt_prov_anthropic", "Anthropic Claude", "anthropic", 0),
            ("opt_prov_openai", "OpenAI ChatGPT", "openai", 1),
            ("opt_prov_google", "Google Gemini", "google", 2),
            (
                "opt_prov_free_open",
                "Free open endpoints (Groq, OpenRouter, ...)",
                "free_open",
                3,
            ),
        ),
    ),
    (
        "data_sensitivity",
        "What is the highest data-sensitivity class this project handles?",
        "privacy",
        0,
        1.0,
        (
            ("opt_sens_public", "Public", "public", 0),
            ("opt_sens_internal", "Internal", "internal", 1),
            ("opt_sens_regulated", "Regulated", "regulated", 2),
            ("opt_sens_classified", "Classified", "classified", 3),
        ),
    ),
    (
        "usage_intensity",
        "How intensively will this project call LLM APIs?",
        "service",
        0,
        1.0,
        (
            ("opt_usage_occasional", "Occasional", "occasional", 0),
            ("opt_usage_daily_bursts", "Daily bursts", "daily_bursts", 1),
            ("opt_usage_sustained", "Sustained", "sustained", 2),
        ),
    ),
)


class DatabaseError(Exception):
    """Base error for database-layer failures."""


class SchemaInitializationError(DatabaseError):
    """Raised when schema DDL cannot be applied."""


class SeedError(DatabaseError):
    """Raised when catalog seed data cannot be written."""


def default_db_path() -> Path:
    """Return the platform-local path for ``optimizer.db``."""
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return root / "WaitTimeOptimizer" / "optimizer.db"


class DatabaseManager:
    """Thread-safe SQLite manager with a fixed-size connection pool.

    Parameters
    ----------
    db_path:
        Path to ``optimizer.db``. Parent directories are created on initialise.
    pool_size:
        Number of pooled connections (must be >= 1).
    checkout_timeout:
        Seconds to wait for a free connection before raising :class:`DatabaseError`.
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        pool_size: int = _DEFAULT_POOL_SIZE,
        checkout_timeout: float = _CHECKOUT_TIMEOUT_S,
    ) -> None:
        if pool_size < 1:
            raise ValueError(f"pool_size must be >= 1, got {pool_size}")
        if checkout_timeout <= 0:
            raise ValueError(
                f"checkout_timeout must be > 0, got {checkout_timeout}"
            )

        self._db_path = Path(db_path) if db_path is not None else default_db_path()
        self._pool_size = pool_size
        self._checkout_timeout = checkout_timeout
        self._pool: Queue[sqlite3.Connection] = Queue(maxsize=pool_size)
        self._lock = threading.RLock()
        self._closed = False
        self._pool_created = False
        self._initialized = False
        self._schema_path = Path(__file__).with_name(_SCHEMA_FILENAME)

        logger.debug(
            "DatabaseManager created path=%s pool_size=%d",
            self._db_path,
            pool_size,
        )

    @property
    def db_path(self) -> Path:
        """Filesystem path of the managed SQLite database."""
        return self._db_path

    def initialize_database(self) -> None:
        """Create the DB file if needed, apply schema at version 0, then seed.

        Safe to call more than once: DDL runs only when ``user_version`` is 0;
        catalog seeds are idempotent via ``INSERT OR IGNORE`` / emptiness checks.
        """
        with self._lock:
            if self._closed:
                raise DatabaseError("DatabaseManager is closed")

            try:
                self._db_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise SchemaInitializationError(
                    f"Cannot create database directory {self._db_path.parent}: {exc}"
                ) from exc

            if not self._pool_created:
                self._create_pool()

            try:
                with self.connection() as conn:
                    user_version = self._read_user_version(conn)
                    logger.info(
                        "Opening database path=%s user_version=%d",
                        self._db_path,
                        user_version,
                    )

                    if user_version == 0:
                        self._apply_schema(conn)
                        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                        conn.commit()
                        logger.info(
                            "Schema applied; user_version set to %d",
                            _SCHEMA_VERSION,
                        )
                    elif user_version < _SCHEMA_VERSION:
                        self._migrate_schema(conn, from_version=user_version)
                    elif user_version > _SCHEMA_VERSION:
                        logger.warning(
                            "Database user_version=%d is ahead of code version %d",
                            user_version,
                            _SCHEMA_VERSION,
                        )

                    self._seed_catalogs(conn)
                    self._initialized = True
            except DatabaseError:
                raise
            except sqlite3.Error as exc:
                raise SchemaInitializationError(
                    f"Failed to initialise database at {self._db_path}: {exc}"
                ) from exc

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Check out a pooled connection for the duration of the ``with`` block."""
        if self._closed:
            raise DatabaseError("DatabaseManager is closed")
        if not self._pool_created:
            with self._lock:
                if not self._pool_created:
                    self._create_pool()

        try:
            conn = self._pool.get(timeout=self._checkout_timeout)
        except Empty as exc:
            raise DatabaseError(
                f"Timed out after {self._checkout_timeout}s waiting for a "
                "database connection from the pool"
            ) from exc

        try:
            # Re-assert foreign_keys: SQLite resets this per-connection and some
            # drivers clear it after certain operations.
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    logger.exception("Rollback failed after connection error")
            raise
        finally:
            if self._closed:
                self._safe_close(conn)
            else:
                try:
                    self._pool.put_nowait(conn)
                except Full:
                    self._safe_close(conn)

    def close(self) -> None:
        """Drain the pool and close every connection."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._pool_created = False
            self._initialized = False
            closed = 0
            while True:
                try:
                    conn = self._pool.get_nowait()
                except Empty:
                    break
                self._safe_close(conn)
                closed += 1
            logger.info("DatabaseManager closed; released %d connections", closed)

    # -- internals ------------------------------------------------------------

    def _create_pool(self) -> None:
        """Populate the connection pool. Caller must hold ``self._lock`` when
        racing with other threads, or be the sole initialiser.
        """
        if self._closed:
            raise DatabaseError("DatabaseManager is closed")
        if self._pool_created:
            return

        # Drain any partial pool from a failed prior attempt.
        while True:
            try:
                old = self._pool.get_nowait()
            except Empty:
                break
            self._safe_close(old)

        created: list[sqlite3.Connection] = []
        try:
            for _ in range(self._pool_size):
                conn = self._open_connection()
                created.append(conn)
                self._pool.put(conn)
            self._pool_created = True
            logger.debug(
                "Connection pool ready size=%d path=%s",
                self._pool_size,
                self._db_path,
            )
        except Exception:
            self._pool_created = False
            for conn in created:
                self._safe_close(conn)
            while True:
                try:
                    self._pool.get_nowait()
                except Empty:
                    break
            raise

    def _open_connection(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                self._db_path,
                check_same_thread=False,
                timeout=self._checkout_timeout,
            )
        except sqlite3.Error as exc:
            raise DatabaseError(
                f"Cannot open SQLite database at {self._db_path}: {exc}"
            ) from exc

        try:
            conn.execute("PRAGMA journal_mode = WAL")
            # NORMAL is the recommended WAL pairing: fsync at checkpoint, not
            # per-commit. Consistency is preserved on app crash; only the very
            # last commits may be lost on OS/power failure.
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.row_factory = sqlite3.Row
            # Verify foreign_keys stuck.
            row = conn.execute("PRAGMA foreign_keys").fetchone()
            if row is None or int(row[0]) != 1:
                raise DatabaseError(
                    "PRAGMA foreign_keys = ON did not take effect on this connection"
                )
        except (sqlite3.Error, DatabaseError):
            self._safe_close(conn)
            raise
        return conn

    @staticmethod
    def _read_user_version(conn: sqlite3.Connection) -> int:
        row = conn.execute("PRAGMA user_version").fetchone()
        if row is None:
            return 0
        return int(row[0])

    def _apply_schema(self, conn: sqlite3.Connection) -> None:
        if not self._schema_path.is_file():
            raise SchemaInitializationError(
                f"Schema file not found: {self._schema_path}"
            )
        try:
            ddl = self._schema_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SchemaInitializationError(
                f"Cannot read schema file {self._schema_path}: {exc}"
            ) from exc

        if not ddl.strip():
            raise SchemaInitializationError(
                f"Schema file is empty: {self._schema_path}"
            )

        try:
            conn.executescript(ddl)
            conn.commit()
        except sqlite3.Error as exc:
            raise SchemaInitializationError(
                f"Failed to execute schema DDL from {self._schema_path}: {exc}"
            ) from exc

        logger.info("Executed schema DDL from %s", self._schema_path)

    def _migrate_schema(self, conn: sqlite3.Connection, *, from_version: int) -> None:
        """Apply incremental migrations until ``user_version`` reaches current."""
        version = from_version
        try:
            while version < _SCHEMA_VERSION:
                next_version = version + 1
                if next_version == 2:
                    self._migrate_v1_to_v2(conn)
                elif next_version == 3:
                    self._migrate_v2_to_v3(conn)
                elif next_version == 4:
                    self._migrate_v3_to_v4(conn)
                elif next_version == 5:
                    self._migrate_v4_to_v5(conn)
                elif next_version == 6:
                    self._migrate_v5_to_v6(conn)
                elif next_version == 7:
                    self._migrate_v6_to_v7(conn)
                elif next_version == 8:
                    self._migrate_v7_to_v8(conn)
                elif next_version == 9:
                    self._migrate_v8_to_v9(conn)
                else:
                    raise SchemaInitializationError(
                        f"No migration path from user_version={version} "
                        f"to {next_version}"
                    )
                conn.execute(f"PRAGMA user_version = {next_version}")
                conn.commit()
                logger.info(
                    "Migrated database user_version %d -> %d",
                    version,
                    next_version,
                )
                version = next_version
        except SchemaInitializationError:
            raise
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.exception("Rollback failed after migration error")
            raise SchemaInitializationError(
                f"Migration from user_version={from_version} failed: {exc}"
            ) from exc

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> None:
        """Add vault tables, secret_repo, held status, and policy_blocked."""
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            # projects.secret_repo ------------------------------------------------
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(projects)").fetchall()
            }
            if "secret_repo" not in cols:
                conn.execute(
                    """
                    ALTER TABLE projects
                    ADD COLUMN secret_repo INTEGER NOT NULL DEFAULT 0
                    """
                )

            # llm_runs: recreate to widen status CHECK with 'held' --------------
            conn.execute(
                """
                CREATE TABLE llm_runs_v2 (
                  run_id        TEXT PRIMARY KEY,
                  project_id    TEXT NOT NULL
                                REFERENCES projects(project_id) ON DELETE RESTRICT,
                  provider      TEXT NOT NULL,
                  model         TEXT NOT NULL,
                  prompt_hash   TEXT NOT NULL,
                  status        TEXT NOT NULL
                                CHECK (status IN (
                                  'queued', 'running', 'succeeded',
                                  'failed', 'cancelled', 'held'
                                )),
                  started_at    TEXT NOT NULL,
                  finished_at   TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO llm_runs_v2 (
                    run_id, project_id, provider, model, prompt_hash,
                    status, started_at, finished_at
                )
                SELECT
                    run_id, project_id, provider, model, prompt_hash,
                    status, started_at, finished_at
                FROM llm_runs
                """
            )
            conn.execute("DROP TABLE llm_runs")
            conn.execute("ALTER TABLE llm_runs_v2 RENAME TO llm_runs")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_llm_runs_project ON llm_runs(project_id)"
            )

            # gateway_attempts: recreate to add policy_blocked ------------------
            conn.execute(
                """
                CREATE TABLE gateway_attempts_v2 (
                  attempt_id     INTEGER PRIMARY KEY AUTOINCREMENT,
                  run_id         TEXT NOT NULL
                                 REFERENCES llm_runs(run_id) ON DELETE CASCADE,
                  deployment_id  TEXT NOT NULL,
                  fallback_index INTEGER NOT NULL DEFAULT 0,
                  outcome        TEXT NOT NULL
                                 CHECK (outcome IN (
                                   'delivered', 'rate_limited', 'unavailable',
                                   'timeout', 'auth_failed', 'invalid_request',
                                   'budget_blocked', 'policy_blocked'
                                 )),
                  http_status    INTEGER,
                  latency_ms     INTEGER,
                  tokens_in      INTEGER NOT NULL DEFAULT 0,
                  tokens_out     INTEGER NOT NULL DEFAULT 0,
                  cost_usd       REAL NOT NULL DEFAULT 0.0,
                  attempted_at   TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                """
                INSERT INTO gateway_attempts_v2 (
                    attempt_id, run_id, deployment_id, fallback_index, outcome,
                    http_status, latency_ms, tokens_in, tokens_out, cost_usd,
                    attempted_at
                )
                SELECT
                    attempt_id, run_id, deployment_id, fallback_index, outcome,
                    http_status, latency_ms, tokens_in, tokens_out, cost_usd,
                    attempted_at
                FROM gateway_attempts
                """
            )
            conn.execute("DROP TABLE gateway_attempts")
            conn.execute(
                "ALTER TABLE gateway_attempts_v2 RENAME TO gateway_attempts"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_gateway_attempts_run "
                "ON gateway_attempts(run_id)"
            )

            # Privacy vault tables ----------------------------------------------
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS vault_mappings (
                  token        TEXT PRIMARY KEY,
                  run_id       TEXT NOT NULL
                               REFERENCES llm_runs(run_id) ON DELETE CASCADE,
                  entity_type  TEXT NOT NULL,
                  ciphertext   BLOB NOT NULL,
                  nonce        BLOB NOT NULL,
                  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_vault_run ON vault_mappings(run_id)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS privacy_glossary (
                  term_id      INTEGER PRIMARY KEY AUTOINCREMENT,
                  term         TEXT NOT NULL UNIQUE,
                  entity_type  TEXT NOT NULL DEFAULT 'PROPRIETARY_TERM',
                  added_at     TEXT NOT NULL DEFAULT (datetime('now')),
                  active       INTEGER NOT NULL DEFAULT 1
                               CHECK (active IN (0, 1))
                )
                """
            )
            conn.commit()
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_v2_to_v3(self, conn: sqlite3.Connection) -> None:
        """Add session_digests, digest_fts, and project_traits."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_digests (
              digest_id      TEXT PRIMARY KEY,
              session_id     TEXT NOT NULL UNIQUE
                             REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
              project_id     TEXT NOT NULL
                             REFERENCES projects(project_id) ON DELETE RESTRICT,
              digest_json    TEXT NOT NULL,
              summary_text   TEXT NOT NULL,
              token_estimate INTEGER NOT NULL,
              created_at     TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        # FTS5 virtual tables cannot use IF NOT EXISTS reliably across versions;
        # create only when missing.
        fts = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='digest_fts'"
        ).fetchone()
        if fts is None:
            conn.execute(
                """
                CREATE VIRTUAL TABLE digest_fts USING fts5(
                  digest_id UNINDEXED,
                  summary_text
                )
                """
            )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS project_traits (
              trait_id       TEXT PRIMARY KEY,
              project_id     TEXT NOT NULL
                             REFERENCES projects(project_id) ON DELETE CASCADE,
              trait_key      TEXT NOT NULL,
              category       TEXT NOT NULL
                             CHECK (category IN (
                               'budget', 'service', 'quality',
                               'providers', 'workflow'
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
              superseded_by  TEXT REFERENCES project_traits(trait_id)
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_traits_one_active_per_key
              ON project_traits(project_id, trait_key) WHERE status = 'active'
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_session_digests_project "
            "ON session_digests(project_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_project_traits_project "
            "ON project_traits(project_id)"
        )
        conn.commit()

    def _migrate_v3_to_v4(self, conn: sqlite3.Connection) -> None:
        """Add memory_injections audit table."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_injections (
              injection_id   TEXT PRIMARY KEY,
              run_id         TEXT NOT NULL
                             REFERENCES llm_runs(run_id) ON DELETE CASCADE,
              project_id     TEXT NOT NULL
                             REFERENCES projects(project_id) ON DELETE RESTRICT,
              bundle_hash    TEXT NOT NULL,
              token_total    INTEGER NOT NULL,
              created_at     TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_injections_run "
            "ON memory_injections(run_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_injections_project "
            "ON memory_injections(project_id)"
        )
        conn.commit()

    def _migrate_v4_to_v5(self, conn: sqlite3.Connection) -> None:
        """Add app_settings, digest_vectors, and embed_jobs."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
              key   TEXT PRIMARY KEY,
              value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS digest_vectors (
              digest_id TEXT PRIMARY KEY
                        REFERENCES session_digests(digest_id) ON DELETE CASCADE,
              embedding BLOB NOT NULL,
              model     TEXT NOT NULL,
              dims      INTEGER NOT NULL CHECK (dims = 768)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS embed_jobs (
              job_id          TEXT PRIMARY KEY,
              digest_id       TEXT NOT NULL UNIQUE
                              REFERENCES session_digests(digest_id)
                              ON DELETE CASCADE,
              status          TEXT NOT NULL
                              CHECK (status IN (
                                'pending', 'succeeded', 'failed'
                              )),
              attempts        INTEGER NOT NULL DEFAULT 0,
              last_error      TEXT,
              next_attempt_at TEXT NOT NULL,
              created_at      TEXT NOT NULL,
              updated_at      TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_embed_jobs_due "
            "ON embed_jobs(status, next_attempt_at)"
        )
        self._seed_embedding_settings(conn)
        conn.commit()

    def _migrate_v5_to_v6(self, conn: sqlite3.Connection) -> None:
        """Add epoch_summaries for reflection compaction."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS epoch_summaries (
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
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_epoch_summaries_project "
            "ON epoch_summaries(project_id, superseded)"
        )
        conn.commit()

    def _migrate_v6_to_v7(self, conn: sqlite3.Connection) -> None:
        """Trait distillation provenance + per-project watermark."""
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(projects)").fetchall()
        }
        if "trait_distill_digest_count" not in cols:
            conn.execute(
                """
                ALTER TABLE projects
                ADD COLUMN trait_distill_digest_count INTEGER NOT NULL DEFAULT 0
                """
            )
        trait_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(project_traits)").fetchall()
        }
        if "origin" not in trait_cols:
            conn.execute(
                """
                ALTER TABLE project_traits
                ADD COLUMN origin TEXT NOT NULL DEFAULT 'rule'
                """
            )
        conn.commit()

    def _migrate_v7_to_v8(self, conn: sqlite3.Connection) -> None:
        """Per-workspace generated questions; sliders retired for good.

        Re-runnable: every ALTER is guarded by ``PRAGMA table_info`` and every
        CREATE is ``IF NOT EXISTS``. ``PRAGMA user_version`` is set by the
        caller, not here.
        """
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(mcq_questions)").fetchall()
        }
        # SQLite forbids a non-constant DEFAULT in ALTER TABLE ADD COLUMN, so
        # created_at takes an epoch literal rather than datetime('now').
        additions = (
            ("project_id", "TEXT REFERENCES projects(project_id)"),
            ("session_id", "TEXT"),
            ("origin", "TEXT NOT NULL DEFAULT 'seed'"),
            ("knowledge_tag", "TEXT"),
            ("why_this_matters", "TEXT"),
            ("sketch_fingerprint", "TEXT"),
            ("created_at", "TEXT NOT NULL DEFAULT '1970-01-01T00:00:00Z'"),
        )
        for name, decl in additions:
            if name not in cols:
                conn.execute(f"ALTER TABLE mcq_questions ADD COLUMN {name} {decl}")

        # Retire the legacy preference questionnaire. DELETE is impossible --
        # mcq_responses.question_id is ON DELETE RESTRICT.
        conn.execute(
            """
            UPDATE mcq_questions
            SET active = 0, origin = 'seed'
            WHERE project_id IS NULL
            """
        )

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_mcq_questions_project
              ON mcq_questions(project_id, active, origin)
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_mcq_options_question
              ON mcq_options(question_id)
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS repo_sketches (
              fingerprint TEXT PRIMARY KEY,
              project_id  TEXT NOT NULL
                          REFERENCES projects(project_id) ON DELETE CASCADE,
              sketch_json TEXT NOT NULL,
              file_count  INTEGER NOT NULL,
              truncated   INTEGER NOT NULL DEFAULT 0
                          CHECK (truncated IN (0, 1)),
              created_at  TEXT NOT NULL DEFAULT (datetime('now'))
            )
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_repo_sketches_project
              ON repo_sketches(project_id, created_at DESC)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS project_knowledge (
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
                                CHECK (status IN ('active', 'superseded', 'stale')),
              superseded_by     TEXT REFERENCES project_knowledge(knowledge_id),
              source_session_id TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_one_active
              ON project_knowledge(project_id, question_id, answer_tag)
              WHERE status = 'active'
            """
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_knowledge_project_tag
              ON project_knowledge(project_id, knowledge_tag, status)
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS session_question_log (
              session_id  TEXT NOT NULL
                          REFERENCES wait_sessions(session_id) ON DELETE CASCADE,
              question_id TEXT NOT NULL,
              position    INTEGER NOT NULL,
              offered_at  TEXT NOT NULL,
              outcome     TEXT NOT NULL DEFAULT 'offered'
                          CHECK (outcome IN ('offered', 'answered', 'skipped', 'timeout')),
              PRIMARY KEY (session_id, question_id)
            )
            """
        )

        # Sliders are gone from the product. Responses drop first: their
        # slider_key FK is ON DELETE RESTRICT.
        conn.execute("DROP INDEX IF EXISTS idx_slider_responses_session")
        conn.execute("DROP TABLE IF EXISTS slider_responses")
        conn.execute("DROP TABLE IF EXISTS slider_definitions")

        # LangGraph checkpoints from before this migration hold slider keys in
        # question_queue and kind='slider' answer deltas; resuming one would
        # raise OrchestratorError on an unknown catalog id.
        for table in ("writes", "checkpoint_writes", "checkpoint_blobs", "checkpoints"):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()
            if exists is not None:
                conn.execute(f"DELETE FROM {table}")

        conn.commit()
        logger.info("Migrated to schema v8: per-workspace questions, sliders dropped")

    def _migrate_v8_to_v9(self, conn: sqlite3.Connection) -> None:
        """Widen project_knowledge.status with 'unknown' and re-key its index.

        An explicit "Not sure / varies" is a declined answer, not a fact, and it
        needs a status of its own: 'stale' now means "askable right now" while
        'unknown' means "do not ask again until the window expires".

        SQLite cannot ALTER a CHECK constraint, so the table is rebuilt. This is
        NOT folded into ``_migrate_v7_to_v8``: that migration uses CREATE TABLE
        IF NOT EXISTS, so editing its DDL is a silent no-op on any database that
        already reached v8 -- and the first declined answer on such a file would
        fail the CHECK inside ``finalize_session``'s transaction, taking the
        digest write down with it.

        Re-runnable: the rebuild is skipped when the stored DDL already admits
        'unknown', and the scratch table is dropped first so a retried attempt
        starts clean. A *missing* table raises rather than returning -- treating
        it as "already migrated" would record an interrupted rebuild as done and
        leave the table gone forever.
        """
        row = conn.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'project_knowledge'
            """
        ).fetchone()
        if row is None:
            raise SchemaInitializationError(
                "project_knowledge is missing at user_version=8; the table was "
                "either dropped by hand or a previous v9 rebuild was "
                "interrupted between DROP and RENAME"
            )
        if "'unknown'" in str(row["sql"]):
            return

        # Python's sqlite3 does not open an implicit transaction for DDL, so a
        # bare DROP TABLE autocommits on its own and a failure before the RENAME
        # is unrecoverable. BEGIN IMMEDIATE makes the whole rebuild one unit.
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        # superseded_by references project_knowledge, a name that does not exist
        # between the DROP and the RENAME. The modern ALTER TABLE ... RENAME
        # re-parses the schema and can fail there; the legacy behaviour does
        # not, and pinning it makes the outcome the same on every SQLite build.
        conn.execute("PRAGMA legacy_alter_table = ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE IF EXISTS project_knowledge_v9")
            conn.execute(
                """
                CREATE TABLE project_knowledge_v9 (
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
                                    CHECK (status IN ('active', 'superseded',
                                                      'stale', 'unknown')),
                  superseded_by     TEXT REFERENCES project_knowledge(knowledge_id),
                  source_session_id TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO project_knowledge_v9 (
                    knowledge_id, project_id, question_id, knowledge_tag,
                    question_text, answer_label, answer_tag, statement,
                    value_json, confidence, evidence_count, first_seen,
                    last_confirmed, status, superseded_by, source_session_id
                )
                SELECT
                    knowledge_id, project_id, question_id, knowledge_tag,
                    question_text, answer_label, answer_tag, statement,
                    value_json, confidence, evidence_count, first_seen,
                    last_confirmed, status, superseded_by, source_session_id
                FROM project_knowledge
                """
            )
            conn.execute("DROP INDEX IF EXISTS idx_knowledge_one_active")
            conn.execute("DROP INDEX IF EXISTS idx_knowledge_project_tag")
            conn.execute("DROP TABLE project_knowledge")
            conn.execute(
                "ALTER TABLE project_knowledge_v9 RENAME TO project_knowledge"
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_one_active
                  ON project_knowledge(project_id, question_id, answer_tag)
                  WHERE status IN ('active', 'unknown')
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_knowledge_project_tag
                  ON project_knowledge(project_id, knowledge_tag, status)
                """
            )
            # Escape answers written before this migration are indistinguishable
            # from facts and are being injected today; reclassify them so they
            # leave the prompt at the same moment the code stops writing them.
            conn.execute(
                """
                UPDATE project_knowledge SET status = 'unknown'
                WHERE status = 'active' AND answer_tag = 'unknown'
                """
            )
            violations = conn.execute(
                "PRAGMA foreign_key_check(project_knowledge)"
            ).fetchall()
            if violations:
                raise SchemaInitializationError(
                    f"project_knowledge rebuild left {len(violations)} dangling "
                    "foreign key rows"
                )
            conn.commit()
        except BaseException as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.exception("Rollback failed during the v9 rebuild")
            if isinstance(exc, SchemaInitializationError):
                raise
            raise SchemaInitializationError(
                f"project_knowledge rebuild for schema v9 failed: {exc}"
            ) from exc
        finally:
            # Both pragmas are no-ops inside a transaction, so they can only be
            # restored once the commit or rollback above has closed it.
            conn.execute("PRAGMA legacy_alter_table = OFF")
            conn.execute("PRAGMA foreign_keys = ON")
        logger.info(
            "Migrated to schema v9: project_knowledge.status gained 'unknown'"
        )

    @staticmethod
    def _seed_embedding_settings(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)
            """,
            ("embedding_model", _DEFAULT_EMBEDDING_MODEL),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)
            """,
            ("embedding_dims", _DEFAULT_EMBEDDING_DIMS),
        )

    def _seed_catalogs(self, conn: sqlite3.Connection) -> None:
        """Insert the retired preference catalog when it is absent."""
        try:
            mcq_count, option_count = self._seed_mcqs(conn)
            conn.commit()
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                logger.exception("Rollback failed after seed error")
            raise SeedError(f"Failed to seed catalogs: {exc}") from exc

        logger.info(
            "Catalog seed complete questions_inserted=%d options_inserted=%d",
            mcq_count,
            option_count,
        )

    def _seed_mcqs(self, conn: sqlite3.Connection) -> tuple[int, int]:
        # Counts seeds only: generated/derived rows must never suppress this,
        # or a fresh machine that generates first would skip the seed forever.
        existing = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_questions WHERE origin = 'seed'"
        ).fetchone()
        if existing is not None and int(existing["n"]) > 0:
            logger.debug(
                "Preference seeds already present (%d rows); skipping seed",
                int(existing["n"]),
            )
            return 0, 0

        questions_inserted = 0
        options_inserted = 0
        for (
            question_id,
            prompt,
            category,
            multi_select,
            weight,
            options,
        ) in _MCQ_SEEDS:
            q_cursor = conn.execute(
                """
                INSERT OR IGNORE INTO mcq_questions (
                    question_id, prompt, category, multi_select, weight,
                    active, origin, created_at
                ) VALUES (?, ?, ?, ?, ?, 0, 'seed', '1970-01-01T00:00:00Z')
                """,
                (question_id, prompt, category, multi_select, weight),
            )
            questions_inserted += (
                q_cursor.rowcount if q_cursor.rowcount is not None else 0
            )
            for option_id, label, profile_tag, sort_order in options:
                o_cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO mcq_options (
                        option_id, question_id, label, profile_tag, sort_order
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (option_id, question_id, label, profile_tag, sort_order),
                )
                options_inserted += (
                    o_cursor.rowcount if o_cursor.rowcount is not None else 0
                )
        return questions_inserted, options_inserted

    @staticmethod
    def _safe_close(conn: sqlite3.Connection) -> None:
        try:
            conn.close()
        except sqlite3.Error:
            logger.exception("Error while closing SQLite connection")

    def __enter__(self) -> DatabaseManager:
        self.initialize_database()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
