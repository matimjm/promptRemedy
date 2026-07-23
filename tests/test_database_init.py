"""DatabaseManager init / seed / WAL smoke."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.database import DatabaseManager, SchemaInitializationError


def test_initialize_sets_user_version_9(db: DatabaseManager) -> None:
    with db.connection() as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    assert version == 9


def test_v5_embedding_tables_exist(db: DatabaseManager) -> None:
    with db.connection() as conn:
        for name in ("app_settings", "digest_vectors", "embed_jobs"):
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            assert row is not None
        model = conn.execute(
            "SELECT value FROM app_settings WHERE key='embedding_model'"
        ).fetchone()
        dims = conn.execute(
            "SELECT value FROM app_settings WHERE key='embedding_dims'"
        ).fetchone()
    assert model["value"] == "gemini/gemini-embedding-001"
    assert dims["value"] == "768"


def test_v6_epoch_summaries_exist(db: DatabaseManager) -> None:
    with db.connection() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            ("epoch_summaries",),
        ).fetchone()
    assert row is not None


def test_v7_trait_origin_and_watermark(db: DatabaseManager) -> None:
    with db.connection() as conn:
        project_cols = {
            str(r[1]) for r in conn.execute("PRAGMA table_info(projects)").fetchall()
        }
        trait_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(project_traits)").fetchall()
        }
    assert "trait_distill_digest_count" in project_cols
    assert "origin" in trait_cols


def test_v8_codebase_tables_exist(db: DatabaseManager) -> None:
    with db.connection() as conn:
        for name in ("repo_sketches", "project_knowledge", "session_question_log"):
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            assert row is not None, name
        mcq_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(mcq_questions)").fetchall()
        }
    assert {"project_id", "origin", "knowledge_tag", "sketch_fingerprint"} <= mcq_cols


def test_slider_tables_are_gone(db: DatabaseManager) -> None:
    """Sliders are removed from the product, not merely hidden."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT name FROM sqlite_master
            WHERE type='table' AND name IN
                ('slider_definitions', 'slider_responses')
            """
        ).fetchall()
    assert rows == []


def test_preference_seeds_are_retired_not_active(db: DatabaseManager) -> None:
    """The old questionnaire survives for its FK, but can never be queued."""
    with db.connection() as conn:
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_questions WHERE active = 1"
        ).fetchone()["n"]
        seeds = conn.execute(
            """
            SELECT COUNT(*) AS n FROM mcq_questions
            WHERE origin = 'seed' AND active = 0 AND project_id IS NULL
            """
        ).fetchone()["n"]
        options = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_options"
        ).fetchone()["n"]
    assert active == 0
    assert seeds == 4
    assert options >= 12


def test_wal_mode_enabled(db: DatabaseManager) -> None:
    with db.connection() as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_reopen_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "optimizer.db"
    first = DatabaseManager(path)
    first.initialize_database()
    first.close()

    second = DatabaseManager(path)
    second.initialize_database()
    with second.connection() as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        seeds = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_questions WHERE origin = 'seed'"
        ).fetchone()["n"]
    second.close()
    assert version == 9
    assert seeds == 4  # reseeding must not duplicate


# --- v9: project_knowledge.status gained 'unknown' -------------------------

_V8_KNOWLEDGE_DDL = """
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
                    CHECK (status IN ('active', 'superseded', 'stale')),
  superseded_by     TEXT REFERENCES project_knowledge(knowledge_id),
  source_session_id TEXT
)
"""


def _insert_fact(conn, knowledge_id: str, answer_tag: str, status: str) -> None:
    conn.execute(
        """
        INSERT INTO project_knowledge (
            knowledge_id, project_id, question_id, knowledge_tag,
            question_text, answer_label, answer_tag, statement, value_json,
            first_seen, last_confirmed, status
        ) VALUES (?, 'p1', 'q1', 'architecture', 'q', 'a', ?, 's', '{}',
                  '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', ?)
        """,
        (knowledge_id, answer_tag, status),
    )


def test_v9_knowledge_status_allows_unknown(db: DatabaseManager) -> None:
    """Fresh installs (schema.sql, not the migration) get the widened CHECK."""
    with db.connection() as conn:
        conn.execute("INSERT INTO projects (project_id, name) VALUES ('p1', 'p')")
        _insert_fact(conn, "k1", "unknown", "unknown")
        with pytest.raises(sqlite3.IntegrityError):
            _insert_fact(conn, "k2", "yes_option", "bogus")
        conn.rollback()


def test_migrate_v8_to_v9_rebuilds_a_real_v8_file(tmp_path: Path) -> None:
    """The rebuild must reclassify legacy escape answers and stay re-runnable.

    Built by hand rather than by the v7->v8 migration because
    ``_migrate_v7_to_v8`` uses CREATE TABLE IF NOT EXISTS -- the exact reason
    the widened CHECK could not be folded into v8.
    """
    path = tmp_path / "v8.db"
    manager = DatabaseManager(path)
    manager.initialize_database()
    with manager.connection() as conn:
        conn.execute("DROP INDEX IF EXISTS idx_knowledge_one_active")
        conn.execute("DROP INDEX IF EXISTS idx_knowledge_project_tag")
        conn.execute("DROP TABLE project_knowledge")
        conn.execute(_V8_KNOWLEDGE_DDL)
        conn.execute("INSERT INTO projects (project_id, name) VALUES ('p1', 'p')")
        # The row that is being injected into prompts today as a fact.
        _insert_fact(conn, "k1", "unknown", "active")
        _insert_fact(conn, "k2", "yes_option", "active")
        conn.execute("PRAGMA user_version = 8")
        conn.commit()

        manager._migrate_v8_to_v9(conn)
        manager._migrate_v8_to_v9(conn)  # idempotent

        ddl = str(
            conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='table' AND name='project_knowledge'"
            ).fetchone()["sql"]
        )
        index_ddl = str(
            conn.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type='index' AND name='idx_knowledge_one_active'"
            ).fetchone()["sql"]
        )
        rows = {
            str(r["knowledge_id"]): str(r["status"])
            for r in conn.execute(
                "SELECT knowledge_id, status FROM project_knowledge"
            ).fetchall()
        }
        violations = conn.execute(
            "PRAGMA foreign_key_check(project_knowledge)"
        ).fetchall()
        fk_on = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    manager.close()

    assert "'unknown'" in ddl
    assert "IN ('active', 'unknown')" in index_ddl
    assert rows == {"k1": "unknown", "k2": "active"}  # no rows lost
    assert violations == []
    assert fk_on == 1  # the pragma is restored, not left off


def test_migrate_v8_to_v9_raises_when_the_table_is_missing(tmp_path: Path) -> None:
    """A rebuild interrupted between DROP and RENAME must not read as 'done'."""
    path = tmp_path / "broken.db"
    manager = DatabaseManager(path)
    manager.initialize_database()
    with manager.connection() as conn:
        conn.execute("DROP INDEX IF EXISTS idx_knowledge_one_active")
        conn.execute("DROP INDEX IF EXISTS idx_knowledge_project_tag")
        conn.execute("DROP TABLE project_knowledge")
        conn.commit()
        with pytest.raises(SchemaInitializationError):
            manager._migrate_v8_to_v9(conn)
    manager.close()
