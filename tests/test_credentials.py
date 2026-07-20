"""BYOK keyring helpers (mocked keyring; no OS vault writes)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from backend.providers import (
    BYOK_PROVIDERS,
    FREE_PROVIDERS,
    KEY_PROVIDERS,
    ProvidersError,
    api_key_statuses,
    clear_api_key,
    has_api_key,
    store_api_key,
)


def test_byok_providers_locked() -> None:
    assert BYOK_PROVIDERS == ("anthropic", "openai", "google")


def test_free_providers_are_the_lead_tier() -> None:
    # Free-tier providers are the featured no-cost path and must be storable.
    assert FREE_PROVIDERS == ("groq", "google", "openrouter", "mistral")
    for provider in FREE_PROVIDERS:
        assert provider in KEY_PROVIDERS
    # KEY_PROVIDERS lists every free provider before any paid-only one.
    first_paid = min(
        KEY_PROVIDERS.index(p) for p in BYOK_PROVIDERS if p not in FREE_PROVIDERS
    )
    last_free = max(KEY_PROVIDERS.index(p) for p in FREE_PROVIDERS)
    assert last_free < first_paid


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
        # Free-tier providers are now first-class keyring citizens.
        assert has_api_key("groq") is False
        store_api_key("groq", " gsk-free-token-1234567890 ")
        assert has_api_key("groq") is True
        statuses = api_key_statuses()
        by_provider = {r["provider"]: r for r in statuses}
        assert by_provider["openai"]["configured"] is True
        assert by_provider["groq"]["configured"] is True
        assert by_provider["anthropic"]["configured"] is False
        # Free rows are tagged and lead the list; secrets never leak into rows.
        assert statuses[0]["tier"] == "free"
        assert by_provider["groq"]["tier"] == "free"
        assert by_provider["openai"]["tier"] == "byok"
        assert by_provider["groq"]["signup_url"].startswith("https://")
        assert "sk-test" not in str(statuses)
        assert "gsk-free" not in str(statuses)
        clear_api_key("openai")
        assert has_api_key("openai") is False


def test_unknown_provider_rejected() -> None:
    # A provider outside the free + BYOK allow-list is still refused.
    with pytest.raises(ProvidersError):
        store_api_key("cohere", "secret")
    with pytest.raises(ProvidersError):
        has_api_key("nope")


def test_empty_key_rejected() -> None:
    with pytest.raises(ProvidersError):
        store_api_key("google", "   ")
