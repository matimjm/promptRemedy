"""Failover cooldown ledger and select_deployment skip (no network)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from backend.database import DatabaseManager
from backend.gateway import (
    CooldownLedger,
    GatewayInvalidRequestError,
    GatewayService,
    NetworkPolicyService,
)
from backend.models import ScrubCertificate, ScrubbedArtifact
from backend.providers import DeploymentSpec, EmbeddingConfig, ProvidersConfig
from backend.session_store import insert_optimizer_run


def _artifact(text: str = "hello") -> ScrubbedArtifact:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ScrubbedArtifact(
        text=text,
        certificate=ScrubCertificate(
            firewall_version="2.0.0",
            recognizer_set_hash="test",
            mapping_count=0,
            scrubbed_sha256=digest,
        ),
    )


def _dep(dep_id: str, provider: str = "google") -> DeploymentSpec:
    return DeploymentSpec(
        deployment_id=dep_id,
        provider=provider,
        model=f"model-{dep_id}",
        rpm_cap=30,
        cost_input=0.0,
        cost_output=0.0,
    )


def _providers(*deps: DeploymentSpec, profile: str = "test-free") -> ProvidersConfig:
    order = tuple(d.deployment_id for d in deps)
    return ProvidersConfig(
        path=Path("memory://test"),
        deployments={d.deployment_id: d for d in deps},
        profiles={profile: order},
        embedding=EmbeddingConfig(deployment_id=deps[0].deployment_id, dimensions=8),
    )


def _gateway(
    db: DatabaseManager, *deps: DeploymentSpec, profile: str = "test-free"
) -> GatewayService:
    providers = _providers(*deps, profile=profile)
    return GatewayService(
        db,
        MagicMock(),
        NetworkPolicyService(),
        providers=providers,
        profile_name=profile,
    )


def _ok_response(text: str = "ok") -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(content=text))]
    resp.usage = MagicMock(prompt_tokens=1, completion_tokens=1)
    return resp


def test_cooldown_ledger_ttl() -> None:
    ledger = CooldownLedger()
    now = 1000.0
    ledger.mark("dep-a", seconds=30.0, now=now)
    assert ledger.is_cooling("dep-a", now=now + 1.0)
    assert not ledger.is_cooling("dep-a", now=now + 30.0)


def test_failover_skips_cooling_deployment(
    db: DatabaseManager, project_id: str
) -> None:
    a = _dep("free-a", "google")
    b = _dep("free-b", "groq")
    gw = _gateway(db, a, b)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")

    calls: list[str] = []

    def fake_complete(dep, messages, api_key):  # noqa: ANN001
        calls.append(dep.deployment_id)
        if dep.deployment_id == "free-a":
            err = RuntimeError("service unavailable")
            setattr(err, "status_code", 503)
            raise err
        return _ok_response("from-b")

    with (
        patch.object(gw, "_resolve_api_key", return_value="sk-test"),
        patch.object(gw, "_litellm_completion", side_effect=fake_complete),
        patch("backend.gateway.time.sleep"),
    ):
        result = gw.complete(_artifact(), run_id, project_id=project_id)

    assert result.deployment_id == "free-b"
    assert calls == ["free-a", "free-b"]
    assert gw.cooldown.is_cooling("free-a")

    calls.clear()
    with (
        patch.object(gw, "_resolve_api_key", return_value="sk-test"),
        patch.object(gw, "_litellm_completion", side_effect=fake_complete),
        patch("backend.gateway.time.sleep"),
    ):
        result2 = gw.complete(_artifact(), run_id, project_id=project_id)

    assert result2.deployment_id == "free-b"
    assert calls == ["free-b"]


def test_rate_limited_retries_then_cooldown(
    db: DatabaseManager, project_id: str
) -> None:
    a = _dep("free-a")
    b = _dep("free-b", "groq")
    gw = _gateway(db, a, b)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")

    a_calls = 0

    def fake_complete(dep, messages, api_key):  # noqa: ANN001
        nonlocal a_calls
        if dep.deployment_id == "free-a":
            a_calls += 1
            err = RuntimeError("rate limited retry-after: 5")
            setattr(err, "status_code", 429)
            setattr(err, "retry_after", 5)
            raise err
        return _ok_response()

    with (
        patch.object(gw, "_resolve_api_key", return_value="sk-test"),
        patch.object(gw, "_litellm_completion", side_effect=fake_complete),
        patch("backend.gateway.time.sleep") as sleep_mock,
    ):
        result = gw.complete(_artifact(), run_id, project_id=project_id)

    assert result.deployment_id == "free-b"
    assert a_calls == 3  # initial + 2 retries
    assert sleep_mock.call_count == 2
    assert gw.cooldown.is_cooling("free-a")


def test_invalid_request_fails_without_failover(
    db: DatabaseManager, project_id: str
) -> None:
    a = _dep("free-a")
    b = _dep("free-b", "groq")
    gw = _gateway(db, a, b)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")

    calls: list[str] = []

    def fake_complete(dep, messages, api_key):  # noqa: ANN001
        calls.append(dep.deployment_id)
        err = RuntimeError("bad request")
        setattr(err, "status_code", 400)
        raise err

    with (
        patch.object(gw, "_resolve_api_key", return_value="sk-test"),
        patch.object(gw, "_litellm_completion", side_effect=fake_complete),
        patch("backend.gateway.time.sleep"),
    ):
        with pytest.raises(GatewayInvalidRequestError):
            gw.complete(_artifact(), run_id, project_id=project_id)

    assert calls == ["free-a"]


def test_auth_block_skips_same_provider_until_cleared(
    db: DatabaseManager, project_id: str
) -> None:
    a = _dep("free-a", "google")
    b = _dep("free-b", "google")
    c = _dep("free-c", "groq")
    gw = _gateway(db, a, b, c)
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "hash")

    calls: list[str] = []

    def fake_complete(dep, messages, api_key):  # noqa: ANN001
        calls.append(dep.deployment_id)
        if dep.provider == "google":
            err = RuntimeError("unauthorized")
            setattr(err, "status_code", 401)
            raise err
        return _ok_response("from-c")

    with (
        patch.object(gw, "_resolve_api_key", return_value="sk-test"),
        patch.object(gw, "_litellm_completion", side_effect=fake_complete),
        patch("backend.gateway.time.sleep"),
    ):
        result = gw.complete(_artifact(), run_id, project_id=project_id)

    assert result.deployment_id == "free-c"
    assert calls == ["free-a", "free-c"]  # free-b skipped (same provider)

    gw.clear_auth_block("google")
    calls.clear()

    with (
        patch.object(gw, "_resolve_api_key", return_value="sk-test"),
        patch.object(gw, "_litellm_completion", side_effect=fake_complete),
        patch("backend.gateway.time.sleep"),
    ):
        result2 = gw.complete(_artifact(), run_id, project_id=project_id)

    assert result2.deployment_id == "free-c"
    assert calls[0] == "free-a"  # google tried again after clear
