"""DatabaseManager init / seed / WAL smoke."""

from __future__ import annotations

from pathlib import Path

from backend.database import DatabaseManager


def test_initialize_sets_user_version_7(db: DatabaseManager) -> None:
    with db.connection() as conn:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    assert version == 7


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


def test_seeds_sliders_and_mcqs(db: DatabaseManager) -> None:
    with db.connection() as conn:
        sliders = conn.execute(
            "SELECT COUNT(*) AS n FROM slider_definitions WHERE active = 1"
        ).fetchone()["n"]
        mcqs = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_questions WHERE active = 1"
        ).fetchone()["n"]
        options = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_options"
        ).fetchone()["n"]
    assert sliders == 6
    assert mcqs == 4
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
        sliders = conn.execute(
            "SELECT COUNT(*) AS n FROM slider_definitions"
        ).fetchone()["n"]
    second.close()
    assert version == 7
    assert sliders == 6
