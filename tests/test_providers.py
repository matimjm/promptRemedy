"""providers.toml loading — preserve test-free."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.providers import (
    DEFAULT_PROFILE,
    ProvidersError,
    load_providers_config,
    routing_context,
)


def test_load_providers_has_test_free(repo_root: Path) -> None:
    cfg = load_providers_config(repo_root / "providers.toml")
    assert DEFAULT_PROFILE == "test-free"
    assert "test-free" in cfg.profiles
    profile = cfg.profile("test-free")
    assert profile.name == "test-free"
    assert profile.deployments
    assert all(d.is_zero_cost for d in profile.deployments)
    assert cfg.embedding.deployment_id == "gemini-embed"
    assert cfg.embedding.dimensions == 768
    assert cfg.embedding_deployment().model == "gemini/gemini-embedding-001"
    assert cfg.embedding_deployment().is_zero_cost



def test_missing_providers_raises(tmp_path: Path) -> None:
    with pytest.raises(ProvidersError):
        load_providers_config(tmp_path / "nope.toml")


def test_routing_context_tiers(repo_root: Path) -> None:
    """What the prompt and the profile snapshot are told about routing.

    Nothing derived this from providers.toml before: the snapshot bucket was
    seeded `free_only` and only a preference MCQ could change it, and no
    preference MCQ has existed since v8. The test-free assertion doubles as a
    hard guard on the zero-cost contract -- it fails the moment a priced
    deployment is added to that profile.
    """
    cfg = load_providers_config(repo_root / "providers.toml")
    assert routing_context(cfg, DEFAULT_PROFILE) == {
        "profile": "test-free",
        "access_tier": "free_only",
        "providers": ["groq", "google", "openrouter", "mistral"],
    }
    mixed = routing_context(cfg, "default")
    assert mixed["access_tier"] == "mixed"
    assert "anthropic" in mixed["providers"]


def test_routing_context_without_spend_is_free_only(repo_root: Path) -> None:
    """A $0 ceiling makes `default` reachable only through its free lane.

    gateway.budget_gate drops every priced deployment while the monthly
    ceiling is zero, so calling that state "mixed" would tell the model it has
    BYOK reach the gateway is about to refuse.
    """
    cfg = load_providers_config(repo_root / "providers.toml")
    grounded = routing_context(cfg, "default", spend_authorised=False)
    assert grounded["access_tier"] == "free_only"
    assert grounded["providers"] == ["groq", "google", "openrouter", "mistral"]


def test_routing_context_unknown_profile_raises(repo_root: Path) -> None:
    cfg = load_providers_config(repo_root / "providers.toml")
    with pytest.raises(ProvidersError):
        routing_context(cfg, "no-such-profile")
