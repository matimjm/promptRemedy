"""Gateway network-policy and budget gates (no network I/O)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from backend.budget import write_limits
from backend.database import DatabaseManager
from backend.gateway import (
    BudgetBlockedError,
    GatewayService,
    NetworkPolicy,
    NetworkPolicyService,
    PolicyBlockedError,
)
from backend.providers import DeploymentSpec
from backend.session_store import insert_optimizer_run


def _gateway(
    db: DatabaseManager, policy: NetworkPolicyService | None = None
) -> GatewayService:
    return GatewayService(db, MagicMock(), policy or NetworkPolicyService())


_FREE_DEP = DeploymentSpec(
    deployment_id="groq-free",
    provider="groq",
    model="llama",
    rpm_cap=30,
    cost_input=0.0,
    cost_output=0.0,
)
_PRICED_DEP = DeploymentSpec(
    deployment_id="paid-a",
    provider="openai",
    model="gpt-4o",
    rpm_cap=30,
    cost_input=1.0,
    cost_output=2.0,
)


def _record_usage(
    db: DatabaseManager,
    project_id: str,
    *,
    deployment_id: str,
    tokens: int,
    cost_usd: float,
) -> str:
    """Bank a day's usage against the project; returns the spent run_id."""
    with db.connection() as conn:
        spent_run = insert_optimizer_run(conn, project_id, "spent")
        conn.execute(
            """
            INSERT INTO gateway_attempts
                (run_id, deployment_id, outcome, tokens_in, tokens_out, cost_usd)
            VALUES (?, ?, 'delivered', ?, ?, ?)
            """,
            (spent_run, deployment_id, tokens, 0, cost_usd),
        )
    return spent_run


def test_network_policy_lockdown_blocks(
    db: DatabaseManager, project_id: str
) -> None:
    policy = NetworkPolicyService(NetworkPolicy.SCRUBBED_EGRESS)
    gw = _gateway(db, policy)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")

    policy.set_policy(NetworkPolicy.LOCKDOWN)
    with pytest.raises(PolicyBlockedError):
        gw.network_policy_gate(run_id)


def test_network_policy_scrubbed_allows(
    db: DatabaseManager, project_id: str
) -> None:
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    gw.network_policy_gate(run_id)  # does not raise


def test_budget_gate_zero_cost_always_eligible(
    db: DatabaseManager, project_id: str
) -> None:
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    free = DeploymentSpec(
        deployment_id="free-a",
        provider="google",
        model="flash",
        rpm_cap=10,
        cost_input=0.0,
        cost_output=0.0,
    )
    eligible = gw.budget_gate(run_id, project_id, [free])
    assert eligible == [free]


def test_budget_gate_priced_blocked_when_ceiling_zero(
    db: DatabaseManager, project_id: str
) -> None:
    """No budget setting and no snapshot → the $0 default keeps priced deps out."""
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    priced = DeploymentSpec(
        deployment_id="paid-a",
        provider="openai",
        model="gpt-4o",
        rpm_cap=30,
        cost_input=1.0,
        cost_output=2.0,
    )
    with pytest.raises(BudgetBlockedError):
        gw.budget_gate(run_id, project_id, [priced])


def test_free_traffic_never_blocks_zero_cost_deployments(
    db: DatabaseManager, project_id: str
) -> None:
    """Free background traffic past the daily cap must not block a free run."""
    _record_usage(
        db, project_id, deployment_id="groq-free", tokens=300_000, cost_usd=0.0
    )
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    assert gw.budget_gate(run_id, project_id, [_FREE_DEP]) == [_FREE_DEP]


def test_free_tokens_do_not_count_toward_the_daily_cap(
    db: DatabaseManager, project_id: str
) -> None:
    """The cap is a cost control, so zero-cost attempts never draw it down."""
    _record_usage(
        db, project_id, deployment_id="groq-free", tokens=300_000, cost_usd=0.0
    )
    with db.connection() as conn:
        write_limits(conn, monthly_usd=100.0, daily_tokens_k=250.0)
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    assert gw.budget_gate(run_id, project_id, [_PRICED_DEP]) == [_PRICED_DEP]


def test_priced_day_tokens_drop_priced_but_keep_free(
    db: DatabaseManager, project_id: str
) -> None:
    """An exhausted cap degrades the run to the free tier, never kills it."""
    _record_usage(
        db, project_id, deployment_id="paid-a", tokens=300_000, cost_usd=0.01
    )
    with db.connection() as conn:
        write_limits(conn, monthly_usd=100.0, daily_tokens_k=250.0)
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    eligible = gw.budget_gate(run_id, project_id, [_FREE_DEP, _PRICED_DEP])
    assert eligible == [_FREE_DEP]


def test_all_priced_and_cap_hit_still_blocks(
    db: DatabaseManager, project_id: str
) -> None:
    """With nothing free to fall back to, the cap still stops the dispatch."""
    _record_usage(
        db, project_id, deployment_id="paid-a", tokens=300_000, cost_usd=0.01
    )
    with db.connection() as conn:
        write_limits(conn, monthly_usd=100.0, daily_tokens_k=250.0)
    gw = _gateway(db)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")
    with pytest.raises(BudgetBlockedError) as exc:
        gw.budget_gate(run_id, project_id, [_PRICED_DEP])
    assert "Daily token budget exhausted" in str(exc.value)


def test_apply_project_policy_secret_repo() -> None:
    policy = NetworkPolicyService()
    assert policy.apply_project_policy(secret_repo=True) is NetworkPolicy.LOCKDOWN
