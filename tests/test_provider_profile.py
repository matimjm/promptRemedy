"""Provider profile resolve / switch / persist."""

from __future__ import annotations

from pathlib import Path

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
