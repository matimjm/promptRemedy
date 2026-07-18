"""providers.toml loading — preserve test-free."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.providers import DEFAULT_PROFILE, ProvidersError, load_providers_config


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
