"""BYOK keyring helpers (mocked keyring; no OS vault writes)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from backend.providers import (
    BYOK_PROVIDERS,
    ProvidersError,
    api_key_statuses,
    clear_api_key,
    has_api_key,
    store_api_key,
)


def test_byok_providers_locked() -> None:
    assert BYOK_PROVIDERS == ("anthropic", "openai", "google")


def test_store_has_clear_roundtrip() -> None:
    vault: dict[tuple[str, str], str] = {}

    def _get(service: str, user: str) -> str | None:
        return vault.get((service, user))

    def _set(service: str, user: str, password: str) -> None:
        vault[(service, user)] = password

    def _delete(service: str, user: str) -> None:
        vault.pop((service, user), None)

    with (
        patch("backend.providers.keyring.get_password", side_effect=_get),
        patch("backend.providers.keyring.set_password", side_effect=_set),
        patch("backend.providers.keyring.delete_password", side_effect=_delete),
    ):
        assert has_api_key("openai") is False
        store_api_key("openai", " sk-test-key-1234567890 ")
        assert has_api_key("openai") is True
        statuses = api_key_statuses()
        by_provider = {r["provider"]: r for r in statuses}
        assert by_provider["openai"]["configured"] is True
        assert by_provider["anthropic"]["configured"] is False
        assert "sk-test" not in str(statuses)
        clear_api_key("openai")
        assert has_api_key("openai") is False


def test_unknown_provider_rejected() -> None:
    with pytest.raises(ProvidersError):
        store_api_key("groq", "secret")
    with pytest.raises(ProvidersError):
        has_api_key("nope")


def test_empty_key_rejected() -> None:
    with pytest.raises(ProvidersError):
        store_api_key("google", "   ")
