"""Epoch reflection roll + retrieve wiring (offline / mocked gateway)."""

from __future__ import annotations

from unittest.mock import MagicMock

from backend.database import DatabaseManager
from backend.gateway import CompletionResult
from backend.memory import (
    EPOCH_TOKEN_CAP,
    RECENT_HORIZON,
    MemoryManager,
    _hard_trim_to_tokens,
    _trim_memory_budget,
    uuid7,
)
from backend.models import EpisodeItem, TraitItem
from backend.session_store import insert_run_session


def _seed_digest(
    db: DatabaseManager,
    project_id: str,
    *,
    summary: str,
    created_at: str,
) -> str:
    with db.connection() as conn:
        _run_id, session_id = insert_run_session(conn, project_id)
        digest_id = uuid7()
        conn.execute(
            """
            INSERT INTO session_digests (
                digest_id, session_id, project_id, digest_json,
                summary_text, token_estimate, created_at
            ) VALUES (?, ?, ?, '{}', ?, 10, ?)
            """,
            (digest_id, session_id, project_id, summary, created_at),
        )
        conn.execute(
            "INSERT INTO digest_fts (digest_id, summary_text) VALUES (?, ?)",
            (digest_id, summary),
        )
        return digest_id


def _mock_gw_fw(summary: str = "Rolled epoch covering early sessions.") -> tuple:
    gateway = MagicMock()
    gateway.complete.return_value = CompletionResult(
        text=summary,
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


def test_hard_trim_respects_cap() -> None:
    huge = "Word. " * 500
    trimmed = _hard_trim_to_tokens(huge, max_tokens=EPOCH_TOKEN_CAP)
    from backend.memory import estimate_tokens

    assert estimate_tokens(trimmed) <= EPOCH_TOKEN_CAP + 5


def test_maybe_roll_below_horizon_skips(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(RECENT_HORIZON):
        _seed_digest(
            db,
            project_id,
            summary=f"Digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    gateway, firewall = _mock_gw_fw()
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    assert memory.maybe_roll_epoch(project_id) is None
    gateway.complete.assert_not_called()


def test_maybe_roll_creates_epoch_and_supersedes(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(RECENT_HORIZON + 5):
        _seed_digest(
            db,
            project_id,
            summary=f"Digest number {i} about routing",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    gateway, firewall = _mock_gw_fw("First epoch summary about routing.")
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    epoch = memory.maybe_roll_epoch(project_id)
    assert epoch is not None
    assert epoch.superseded is False
    assert "routing" in epoch.summary_text
    assert epoch.session_count == 5  # excess = 13-8 = 5
    gateway.complete.assert_called_once()

    # Second roll with more digests should supersede.
    for i in range(RECENT_HORIZON + 5, RECENT_HORIZON + 15):
        day = i + 1
        month = 1 if day <= 28 else 2
        day_n = day if day <= 28 else day - 28
        _seed_digest(
            db,
            project_id,
            summary=f"Later digest {i}",
            created_at=f"2026-{month:02d}-{day_n:02d}T12:00:00Z",
        )
    gateway.complete.return_value = CompletionResult(
        text="Second epoch summary.",
        deployment_id="gemini-free",
        provider="google",
        model="flash",
        tokens_in=10,
        tokens_out=20,
        cost_usd=0.0,
        latency_ms=5,
    )
    second = memory.maybe_roll_epoch(project_id)
    assert second is not None
    with db.connection() as conn:
        active = conn.execute(
            "SELECT COUNT(*) AS n FROM epoch_summaries WHERE superseded=0"
        ).fetchone()["n"]
        superseded = conn.execute(
            "SELECT COUNT(*) AS n FROM epoch_summaries WHERE superseded=1"
        ).fetchone()["n"]
    assert int(active) == 1
    assert int(superseded) >= 1


def test_retrieve_includes_epoch_excludes_covered(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(RECENT_HORIZON + 5):
        _seed_digest(
            db,
            project_id,
            summary=f"Covered digest {i}" if i < 5 else f"Recent digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    gateway, firewall = _mock_gw_fw("Epoch text for retrieve.")
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    memory.maybe_roll_epoch(project_id)

    bundle = memory.retrieve_for_prompt(project_id, query="")
    assert bundle is not None
    assert bundle.epoch_summary == "Epoch text for retrieve."
    for ep in bundle.episodes:
        assert "Covered digest" not in ep.summary


def test_roll_failure_leaves_no_epoch(
    db: DatabaseManager, project_id: str
) -> None:
    for i in range(RECENT_HORIZON + 3):
        _seed_digest(
            db,
            project_id,
            summary=f"Digest {i}",
            created_at=f"2026-01-{i + 1:02d}T12:00:00Z",
        )
    gateway = MagicMock()
    gateway.complete.side_effect = RuntimeError("network down")
    firewall = MagicMock()
    firewall.scrub.return_value = MagicMock(text="x")
    memory = MemoryManager(db, gateway=gateway, firewall=firewall)
    assert memory.maybe_roll_epoch(project_id) is None
    with db.connection() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM epoch_summaries").fetchone()["n"]
    assert int(n) == 0


def test_trim_drops_epoch_first() -> None:
    traits = [
        TraitItem(
            trait_key="k1",
            statement="short",
            confidence=0.9,
            evidence_count=1,
            last_confirmed="2026-01-15T12:00:00Z",
        )
    ]
    episodes = [
        EpisodeItem(
            session_id="s1",
            summary="ep",
            relevance=1.0,
            ended_at="2026-01-15T12:00:00Z",
        )
    ]
    _t, _e, epoch = _trim_memory_budget(
        list(traits),
        list(episodes),
        "epoch " + ("z" * 2000),
        token_budget=50,
    )
    assert epoch is None
