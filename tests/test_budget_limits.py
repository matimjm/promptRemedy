"""Spend ceilings: app_settings is the writer, the snapshot is the fallback."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QCoreApplication

from backend.bridge import UiBridge
from backend.budget import (
    BUDGET_DAILY_TOKENS_K_SETTING,
    BUDGET_MONTHLY_CEILING_SETTING,
    BudgetSettingError,
    write_limits,
)
from backend.database import DatabaseManager
from backend.gateway import BudgetBlockedError, GatewayService, NetworkPolicyService
from backend.memory import MemoryManager
from backend.models import WaitSessionState
from backend.orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    _empty_profile,
    _node_aggregate_profile,
)
from backend.providers import DeploymentSpec
from backend.session import SessionController
from backend.session_store import insert_optimizer_run

REPO_ROOT = Path(__file__).resolve().parents[1]

_PRICED_DEP = DeploymentSpec(
    deployment_id="paid-a",
    provider="openai",
    model="gpt-4o",
    rpm_cap=30,
    cost_input=1.0,
    cost_output=2.0,
)


def _gateway(db: DatabaseManager) -> GatewayService:
    return GatewayService(db, MagicMock(), NetworkPolicyService())


def _seed_snapshot(
    db: DatabaseManager, project_id: str, *, monthly: float, daily_k: float
) -> None:
    profile = {"budget": {
        "monthly_cost_ceiling": monthly,
        "daily_token_budget": daily_k,
    }}
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO profile_snapshots (project_id, version, profile_json)
            VALUES (?, 1, ?)
            """,
            (project_id, json.dumps(profile)),
        )


def _controller(db: DatabaseManager, bridge: UiBridge) -> SessionController:
    return SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        provider_profile=None,
        providers_path=REPO_ROOT / "providers.toml",
    )


def test_budget_gate_uses_app_settings_ceiling(
    db: DatabaseManager, project_id: str
) -> None:
    """A ceiling written from Settings must actually reach a priced dispatch."""
    with db.connection() as conn:
        write_limits(conn, monthly_usd=10.0, daily_tokens_k=250.0)
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    assert gw.budget_gate(run_id, project_id, [_PRICED_DEP]) == [_PRICED_DEP]


def test_budget_gate_default_ceiling_is_zero(
    db: DatabaseManager, project_id: str
) -> None:
    """An install that was never told otherwise cannot spend money."""
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    with pytest.raises(BudgetBlockedError):
        gw.budget_gate(run_id, project_id, [_PRICED_DEP])


def test_app_settings_outrank_profile_snapshot(
    db: DatabaseManager, project_id: str
) -> None:
    _seed_snapshot(db, project_id, monthly=0.0, daily_k=250.0)
    with db.connection() as conn:
        write_limits(conn, monthly_usd=5.0, daily_tokens_k=250.0)
    gw = _gateway(db)
    assert gw._load_budget_limits(project_id)[0] == 5.0
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    assert gw.budget_gate(run_id, project_id, [_PRICED_DEP]) == [_PRICED_DEP]


def test_snapshot_is_the_fallback_when_setting_absent(
    db: DatabaseManager, project_id: str
) -> None:
    """Upgraded installs keep the ceiling their last snapshot recorded."""
    _seed_snapshot(db, project_id, monthly=7.0, daily_k=250.0)
    gw = _gateway(db)
    assert gw._load_budget_limits(project_id)[0] == 7.0


def test_write_limits_rejects_bad_values(db: DatabaseManager) -> None:
    with db.connection() as conn:
        for bad in (-1.0, float("nan"), 10_000.0):
            with pytest.raises(BudgetSettingError):
                write_limits(conn, monthly_usd=bad, daily_tokens_k=250.0)
        with pytest.raises(BudgetSettingError):
            write_limits(conn, monthly_usd=1.0, daily_tokens_k=-5.0)


def test_corrupt_setting_falls_back_not_raises(
    db: DatabaseManager, project_id: str
) -> None:
    """A junk row must degrade to the defaults, never crash a dispatch."""
    with db.connection() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?)",
            (BUDGET_MONTHLY_CEILING_SETTING, "not-a-number"),
        )
    gw = _gateway(db)
    assert gw._load_budget_limits(project_id) == (0.0, 250.0)


def test_empty_profile_seeds_budget_from_app_settings(db: DatabaseManager) -> None:
    with db.connection() as conn:
        write_limits(conn, monthly_usd=12.0, daily_tokens_k=500.0)
        profile = _empty_profile(conn)
    assert profile["budget"] == {
        "monthly_cost_ceiling": 12.0,
        "daily_token_budget": 500.0,
    }


def test_aggregate_profile_refreshes_the_budget_bucket(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """A raised ceiling must reach the next snapshot, not freeze at the first."""
    run_id, session_id = run_session
    _seed_snapshot(db, project_id, monthly=0.0, daily_k=250.0)
    with db.connection() as conn:
        write_limits(conn, monthly_usd=12.0, daily_tokens_k=500.0)

    ctx = OrchestratorContext(db=db, memory=MemoryManager(db), answers=QueueAnswerPort())
    state: WaitSessionState = {
        "session_id": session_id,
        "project_id": project_id,
        "run_id": run_id,
        "llm_run_status": "succeeded",
        "phase": "AGGREGATING",
        "question_queue": [],
        "answers_delta": [],
        "profile_version": 1,
        "error": None,
    }
    _node_aggregate_profile(ctx, state)

    folded = ctx._folded_profiles[session_id]["profile"]
    assert folded["budget"]["monthly_cost_ceiling"] == 12.0
    assert folded["budget"]["daily_token_budget"] == 500.0


def test_set_budget_limits_slot_persists_and_publishes(
    db: DatabaseManager,
) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    ctrl = _controller(db, bridge)
    ctrl.bootstrap()

    bridge.setBudgetLimits(5.0, 300.0)

    assert ctrl.get_budget_limits() == (5.0, 300.0)
    with db.connection() as conn:
        rows = dict(
            conn.execute(
                "SELECT key, value FROM app_settings WHERE key IN (?, ?)",
                (BUDGET_MONTHLY_CEILING_SETTING, BUDGET_DAILY_TOKENS_K_SETTING),
            ).fetchall()
        )
    assert set(rows) == {
        BUDGET_MONTHLY_CEILING_SETTING,
        BUDGET_DAILY_TOKENS_K_SETTING,
    }
    assert bridge.budgetMonthlyUsd == 5.0
    assert bridge.budgetDailyTokensK == 300.0


def test_set_budget_limits_invalid_emits_key_invalid(
    db: DatabaseManager,
) -> None:
    """A rejected ceiling reports through the existing toast, writing nothing."""
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    ctrl = _controller(db, bridge)
    ctrl.bootstrap()

    seen: list[tuple[str, str]] = []
    bridge.keyInvalid.connect(lambda p, r: seen.append((p, r)))

    bridge.setBudgetLimits(-1.0, 250.0)

    assert len(seen) == 1
    assert seen[0][0] == "budget"
    with db.connection() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM app_settings WHERE key IN (?, ?)",
            (BUDGET_MONTHLY_CEILING_SETTING, BUDGET_DAILY_TOKENS_K_SETTING),
        ).fetchone()
    assert int(row["n"]) == 0
    assert bridge.budgetMonthlyUsd == 0.0
