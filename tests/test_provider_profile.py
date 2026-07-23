"""Provider profile resolve / switch / persist."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from PySide6.QtCore import QCoreApplication

from backend.bridge import UiBridge
from backend.database import DatabaseManager
from backend.providers import (
    DEFAULT_PROFILE,
    ProvidersError,
    load_providers_config,
)
from backend.session import (
    PROVIDER_PROFILE_SETTING,
    SessionController,
    _prep_key_probe,
    resolve_provider_profile,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def providers():
    return load_providers_config(REPO_ROOT / "providers.toml")


def test_resolve_defaults_to_test_free(
    db: DatabaseManager, providers
) -> None:
    assert resolve_provider_profile(providers, db) == DEFAULT_PROFILE


def test_resolve_uses_app_settings(
    db: DatabaseManager, providers
) -> None:
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (PROVIDER_PROFILE_SETTING, "default"),
        )
    assert resolve_provider_profile(providers, db) == "default"


def test_resolve_cli_overrides_settings(
    db: DatabaseManager, providers
) -> None:
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (PROVIDER_PROFILE_SETTING, "default"),
        )
    assert (
        resolve_provider_profile(providers, db, cli_profile="test-free")
        == "test-free"
    )


def test_resolve_ignores_invalid_stored(
    db: DatabaseManager, providers
) -> None:
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (PROVIDER_PROFILE_SETTING, "no-such-profile"),
        )
    assert resolve_provider_profile(providers, db) == DEFAULT_PROFILE


def test_set_provider_profile_syncs_gateway_and_settings(
    db: DatabaseManager,
) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    # Point DatabaseManager at fixture db by constructing controller with it
    ctrl = SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        provider_profile=None,
        providers_path=REPO_ROOT / "providers.toml",
    )
    ctrl.bootstrap()
    assert "test-free" in ctrl.list_provider_profiles()
    assert ctrl.active_provider_profile() == DEFAULT_PROFILE

    ctrl.set_provider_profile("default")
    assert ctrl.active_provider_profile() == "default"
    assert ctrl.gateway is not None
    assert ctrl.gateway.profile_name == "default"
    with db.connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (PROVIDER_PROFILE_SETTING,),
        ).fetchone()
    assert row["value"] == "default"
    assert bridge.activeProviderProfile == "default"


def test_set_invalid_profile_raises(
    db: DatabaseManager,
) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    ctrl = SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        providers_path=REPO_ROOT / "providers.toml",
    )
    ctrl.bootstrap()
    before = ctrl.active_provider_profile()
    with pytest.raises(ProvidersError):
        ctrl.set_provider_profile("not-a-real-profile")
    assert ctrl.active_provider_profile() == before


def test_bootstrap_reads_persisted_profile(
    db: DatabaseManager,
) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (PROVIDER_PROFILE_SETTING, "default"),
        )

    bridge = UiBridge()
    ctrl = SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        provider_profile=None,
        providers_path=REPO_ROOT / "providers.toml",
    )
    ctrl.bootstrap()
    assert ctrl.active_provider_profile() == "default"
    assert ctrl.gateway is not None
    assert ctrl.gateway.profile_name == "default"


def test_bridge_set_provider_profile_slot(
    db: DatabaseManager,
) -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    ctrl = SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        providers_path=REPO_ROOT / "providers.toml",
    )
    ctrl.bootstrap()
    bridge.setProviderProfile("default")
    assert ctrl.active_provider_profile() == "default"
    assert bridge.activeProviderProfile == "default"


def test_prep_probe_only_counts_the_prep_profile_providers(providers) -> None:
    """Prep dispatches on `test-free`, so only its providers may clear the gate.

    The old probe accepted any keyring entry. A BYOK-only user (an Anthropic
    key and nothing else) therefore passed it, every free deployment then
    failed auth, and each took a process-lifetime block in the gateway --
    including `google`, which the embedding deployment shares, so the memory
    lanes' drain died with them.
    """
    probe = _prep_key_probe(providers, DEFAULT_PROFILE)
    with patch("backend.session.has_api_key", side_effect=lambda p: p == "anthropic"):
        assert probe() is False
    with patch("backend.session.has_api_key", side_effect=lambda p: p == "groq"):
        assert probe() is True


def test_prep_probe_fails_closed(providers) -> None:
    """Never dispatch on a profile we cannot read or a keyring we cannot reach.

    A false positive here is not a failed request: it is a permanent auth block
    on the whole free tier, so both failure modes must answer False.
    """
    assert _prep_key_probe(providers, "no-such-profile")() is False
    with patch("backend.session.has_api_key", side_effect=RuntimeError("no backend")):
        assert _prep_key_probe(providers, DEFAULT_PROFILE)() is False


def test_routing_snapshot_follows_set_provider_profile(
    db: DatabaseManager,
) -> None:
    """The Settings tab → prompt path: switching profiles changes the block.

    ``<provider_context>`` had never rendered (every persisted profile_tag is
    namespaced, so the tag derivation it keyed on dropped every row) and the
    snapshot bucket said `free_only` whatever the live profile was.
    """
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    ctrl = SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        providers_path=REPO_ROOT / "providers.toml",
    )
    ctrl.bootstrap()
    ctrl.set_budget_limits(10.0, 250.0)

    assert ctrl.routing_snapshot() == {
        "profile": "test-free",
        "access_tier": "free_only",
        "providers": ["groq", "google", "openrouter", "mistral"],
    }

    ctrl.set_provider_profile("default")
    live = ctrl.routing_snapshot()
    assert live["profile"] == "default"
    assert live["access_tier"] == "mixed"
    assert "anthropic" in live["providers"]


def test_routing_snapshot_is_free_only_while_the_ceiling_is_zero(
    db: DatabaseManager,
) -> None:
    """Don't promise BYOK reach the budget gate is going to refuse.

    With the default $0 ceiling ``budget_gate`` strips every priced deployment,
    so the `default` profile is effectively its free lane -- exactly the same
    reasoning that makes ``ensure_zero_spend_trait`` look at both levers.
    """
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    bridge = UiBridge()
    ctrl = SessionController(
        bridge=bridge,
        repo_root=REPO_ROOT,
        db=db,
        providers_path=REPO_ROOT / "providers.toml",
    )
    ctrl.bootstrap()
    ctrl.set_provider_profile("default")

    grounded = ctrl.routing_snapshot()
    assert grounded["profile"] == "default"
    assert grounded["access_tier"] == "free_only"
    assert "anthropic" not in grounded["providers"]

    ctrl.set_budget_limits(5.0, 250.0)
    assert ctrl.routing_snapshot()["access_tier"] == "mixed"


def test_routing_snapshot_before_bootstrap_is_zero_cost(
    db: DatabaseManager,
) -> None:
    """No providers.toml loaded yet → claim nothing beyond the free tier."""
    app = QCoreApplication.instance() or QCoreApplication([])
    del app

    ctrl = SessionController(
        bridge=UiBridge(),
        repo_root=REPO_ROOT,
        db=db,
        providers_path=REPO_ROOT / "providers.toml",
    )
    assert ctrl.routing_snapshot() == {
        "profile": DEFAULT_PROFILE,
        "access_tier": "free_only",
        "providers": [],
    }
