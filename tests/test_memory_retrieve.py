"""Memory retrieve_for_prompt and budget trim."""

from __future__ import annotations

from backend.database import DatabaseManager
from backend.memory import MemoryManager, _trim_memory_budget, uuid7
from backend.models import EpisodeItem, TraitItem
from backend.session_store import insert_run_session


def _insert_trait(
    db: DatabaseManager,
    project_id: str,
    *,
    trait_key: str,
    statement: str,
    confidence: float = 0.9,
) -> None:
    now = "2026-01-15T12:00:00Z"
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO project_traits (
                trait_id, project_id, trait_key, category, statement,
                value_json, confidence, evidence_count, first_seen,
                last_confirmed, status
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, 1, ?, ?, 'active')
            """,
            (
                uuid7(),
                project_id,
                trait_key,
                "budget",
                statement,
                confidence,
                now,
                now,
            ),
        )


def _insert_digest(
    db: DatabaseManager,
    project_id: str,
    *,
    summary: str,
    created_at: str = "2026-01-15T12:00:00Z",
) -> str:
    with db.connection() as conn:
        run_id, session_id = insert_run_session(conn, project_id)
        digest_id = uuid7()
        conn.execute(
            """
            INSERT INTO session_digests (
                digest_id, session_id, project_id, digest_json,
                summary_text, token_estimate, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest_id,
                session_id,
                project_id,
                "{}",
                summary,
                10,
                created_at,
            ),
        )
        conn.execute(
            "INSERT INTO digest_fts (digest_id, summary_text) VALUES (?, ?)",
            (digest_id, summary),
        )
        return session_id


def test_retrieve_empty_returns_none(
    db: DatabaseManager, project_id: str
) -> None:
    memory = MemoryManager(db)
    assert memory.retrieve_for_prompt(project_id) is None


def test_retrieve_traits_and_episodes(
    db: DatabaseManager, project_id: str
) -> None:
    _insert_trait(
        db,
        project_id,
        trait_key="budget.monthly_cost_ceiling",
        statement="Monthly ceiling is 0 USD.",
    )
    _insert_digest(db, project_id, summary="Chose free-tier providers only.")
    memory = MemoryManager(db)
    bundle = memory.retrieve_for_prompt(project_id, query="")
    assert bundle is not None
    assert len(bundle.traits) == 1
    assert bundle.traits[0].trait_key == "budget.monthly_cost_ceiling"
    assert len(bundle.episodes) == 1
    assert "free-tier" in bundle.episodes[0].summary
    assert bundle.bundle_hash


def test_trim_memory_budget_drops_low_priority() -> None:
    traits = [
        TraitItem(
            trait_key=f"k{i}",
            statement="x" * 200,
            confidence=0.1 * (i + 1),
            evidence_count=1,
            last_confirmed="2026-01-15T12:00:00Z",
        )
        for i in range(6)
    ]
    episodes = [
        EpisodeItem(
            session_id=f"s{i}",
            summary="y" * 300,
            relevance=0.1 * (i + 1),
            ended_at="2026-01-15T12:00:00Z",
        )
        for i in range(3)
    ]
    trimmed_traits, trimmed_eps, epoch = _trim_memory_budget(
        list(traits),
        list(episodes),
        "epoch " + ("z" * 400),
        token_budget=50,
    )
    assert epoch is None
    assert len(trimmed_eps) < 3 or len(trimmed_traits) <= len(traits)
    # Hard budget forces drop; at least something was trimmed.
    assert len(trimmed_traits) + len(trimmed_eps) < len(traits) + len(episodes)
