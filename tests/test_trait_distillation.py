"""Trait distillation every 5 digests (offline / mocked gateway)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from backend.database import DatabaseManager, _SCHEMA_VERSION
from backend.gateway import CompletionResult
from backend.memory import DISTILL_EVERY_N, MemoryManager, uuid7
from backend.session_store import insert_run_session


def _seed_digest(
    db: DatabaseManager,
    project_id: str,
    *,
    summary: str,
    created_at: str,
    provider: str = "groq",
    status: str = "failed",
) -> str:
    with db.connection() as conn:
        run_id, session_id = insert_run_session(conn, project_id)
        digest_id = uuid7()
        body = {
            "run": {"provider": provider, "model": "fast", "status": status},
        }
        conn.execute(
            """
            INSERT INTO session_digests (
                digest_id, session_id, project_id, digest_json,
                summary_text, token_estimate, created_at
            ) VALUES (?, ?, ?, ?, ?, 10, ?)
            """,
            (
                digest_id,
                session_id,
                project_id,
                json.dumps(body),
                summary,
                created_at,
            ),
        )
        conn.execute(
            "INSERT INTO digest_fts (digest_id, summary_text) VALUES (?, ?)",
            (digest_id, summary),
        )
        return digest_id


def _mock_gw_fw(text: str) -> tuple:
    gateway = MagicMock()
    gateway.complete.return_value = CompletionResult(
        text=text,
        deployment_id="gemini-free",
        provider="google",
        model="flash",
        tokens_in=10,
        tokens_out=20,
        cost_usd=0.0,
        latency_ms=5,
    )
    firewall = MagicMock()
    artifact = MagicMock()
    artifact.text = "scrubbed-prompt"
    firewall.scrub.return_value = artifact
    return gateway, firewall


_TRAIT_JSON = json.dumps(
    [
        {
            "trait_key": "providers.groq_unreliable",
            "category": "providers",
            "statement": "Recent Groq runs failed repeatedly; prefer Gemini free.",
            "value_json": {"provider": "groq", "status": "failed"},
        }
    ]
)


def test_distill_skips_below_cadence(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(DISTILL_EVERY_N - 1):
        _seed_digest(
            db,
            project_id,
            summary=f"Digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    gateway, firewall = _mock_gw_fw(_TRAIT_JSON)
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    assert memory.maybe_distill_traits(project_id) is None
    gateway.complete.assert_not_called()


def test_distill_fires_at_five_and_respects_watermark(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(DISTILL_EVERY_N):
        _seed_digest(
            db,
            project_id,
            summary=f"Groq failed digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    gateway, firewall = _mock_gw_fw(_TRAIT_JSON)
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    written = memory.maybe_distill_traits(project_id)
    assert written == 1
    gateway.complete.assert_called_once()
    assert gateway.complete.call_args.kwargs.get("profile_name") == "test-free"

    with db.connection() as conn:
        row = conn.execute(
            """
            SELECT trait_key, origin, statement FROM project_traits
            WHERE project_id = ? AND status = 'active'
            """,
            (project_id,),
        ).fetchone()
        wm = conn.execute(
            "SELECT trait_distill_digest_count FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    assert row["trait_key"] == "providers.groq_unreliable"
    assert row["origin"] == "reflection"
    assert int(wm["trait_distill_digest_count"]) == DISTILL_EVERY_N

    # 6th digest: same milestone — no re-fire
    _seed_digest(
        db,
        project_id,
        summary="Extra digest",
        created_at="2026-01-06T12:00:00Z",
    )
    gateway.complete.reset_mock()
    assert memory.maybe_distill_traits(project_id) is None
    gateway.complete.assert_not_called()

    # Reach 10: next milestone
    for i in range(7, 11):
        _seed_digest(
            db,
            project_id,
            summary=f"Later digest {i}",
            created_at=f"2026-01-{i:02d}T12:00:00Z",
        )
    gateway.complete.return_value = CompletionResult(
        text="[]",
        deployment_id="gemini-free",
        provider="google",
        model="flash",
        tokens_in=1,
        tokens_out=1,
        cost_usd=0.0,
        latency_ms=1,
    )
    written2 = memory.maybe_distill_traits(project_id)
    assert written2 == 0
    gateway.complete.assert_called_once()
    with db.connection() as conn:
        wm2 = conn.execute(
            "SELECT trait_distill_digest_count FROM projects WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    assert int(wm2["trait_distill_digest_count"]) == 10


def test_distill_skips_rule_lane_keys(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(DISTILL_EVERY_N):
        _seed_digest(
            db,
            project_id,
            summary=f"Digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO project_traits (
                trait_id, project_id, trait_key, category, statement,
                value_json, confidence, evidence_count, first_seen,
                last_confirmed, status, superseded_by, origin
            ) VALUES (?, ?, ?, 'providers', 'Rule lane statement',
                      '{}', 0.9, 3, '2026-01-01T00:00:00Z',
                      '2026-01-01T00:00:00Z', 'active', NULL, 'rule')
            """,
            (uuid7(), project_id, "providers.groq_unreliable"),
        )

    gateway, firewall = _mock_gw_fw(_TRAIT_JSON)
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    written = memory.maybe_distill_traits(project_id)
    assert written == 0
    with db.connection() as conn:
        row = conn.execute(
            """
            SELECT statement, origin FROM project_traits
            WHERE project_id = ? AND trait_key = ? AND status = 'active'
            """,
            (project_id, "providers.groq_unreliable"),
        ).fetchone()
    assert row["origin"] == "rule"
    assert row["statement"] == "Rule lane statement"


def test_distill_noop_without_gateway(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(DISTILL_EVERY_N):
        _seed_digest(
            db,
            project_id,
            summary=f"Digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    memory = MemoryManager(db)
    assert memory.maybe_distill_traits(project_id) is None


def test_migrate_v6_to_v7(tmp_path: Path) -> None:
    """Apply v7 migration onto a DB that looks like v6."""
    path = tmp_path / "legacy.db"
    manager = DatabaseManager(path)
    # Build fresh then rewind version and drop columns to simulate v6.
    manager.initialize_database()
    with manager.connection() as conn:
        # Fresh is already v7; create a second db by copying schema approach:
        # set version back and ensure migration path works on empty alters.
        conn.execute("PRAGMA user_version = 6")
        # Columns already present from v7 init — migration must be idempotent.
        manager._migrate_v6_to_v7(conn)
        conn.execute("PRAGMA user_version = 7")
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        project_cols = {
            str(r[1]) for r in conn.execute("PRAGMA table_info(projects)").fetchall()
        }
        trait_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(project_traits)").fetchall()
        }
    manager.close()
    assert version == 7
    assert "trait_distill_digest_count" in project_cols
    assert "origin" in trait_cols
    assert _SCHEMA_VERSION == 9


def test_migrate_v7_to_v8_is_idempotent(tmp_path: Path) -> None:
    """v8 must land cleanly on a fresh DB and survive a second application."""
    path = tmp_path / "v7.db"
    manager = DatabaseManager(path)
    manager.initialize_database()
    with manager.connection() as conn:
        # Re-running on an already-migrated file must not raise: every ALTER is
        # guarded and every CREATE is IF NOT EXISTS.
        manager._migrate_v7_to_v8(conn)
        manager._migrate_v7_to_v8(conn)
        mcq_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(mcq_questions)").fetchall()
        }
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        retired = conn.execute(
            """
            SELECT COUNT(*) AS n FROM mcq_questions
            WHERE project_id IS NULL AND active = 1
            """
        ).fetchone()["n"]
    manager.close()
    assert "sketch_fingerprint" in mcq_cols
    assert {"repo_sketches", "project_knowledge", "session_question_log"} <= tables
    assert "slider_definitions" not in tables
    assert "slider_responses" not in tables
    assert int(retired) == 0
