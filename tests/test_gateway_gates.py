"""Gateway network-policy and budget gates (no network I/O)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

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
    """Default profile has monthly_cost_ceiling 0 → no headroom for priced deps."""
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


def test_apply_project_policy_secret_repo() -> None:
    policy = NetworkPolicyService()
    assert policy.apply_project_policy(secret_repo=True) is NetworkPolicy.LOCKDOWN
