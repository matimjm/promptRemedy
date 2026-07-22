"""GatewayService.validate_api_key offline tests."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from backend.database import DatabaseManager
from backend.gateway import GatewayError, GatewayService, NetworkPolicy, NetworkPolicyService, PolicyBlockedError


def _gateway(
    db: DatabaseManager, policy: NetworkPolicyService | None = None
) -> GatewayService:
    return GatewayService(db, MagicMock(), policy or NetworkPolicyService())


class _FakeResp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def test_validate_api_key_success(db: DatabaseManager) -> None:
    gw = _gateway(db)
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResp(200)

    with patch("httpx.Client", return_value=fake_client):
        gw.validate_api_key("openai", "sk-valid-key-abcdefghijklmnop")
    fake_client.get.assert_called_once()


def test_validate_api_key_unauthorized(db: DatabaseManager) -> None:
    gw = _gateway(db)
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResp(401)

    with patch("httpx.Client", return_value=fake_client):
        with pytest.raises(GatewayError, match="Invalid API key"):
            gw.validate_api_key("anthropic", "bad-key")


def test_validate_lockdown_blocks(db: DatabaseManager) -> None:
    policy = NetworkPolicyService(NetworkPolicy.LOCKDOWN)
    gw = _gateway(db, policy)
    with pytest.raises(PolicyBlockedError):
        gw.validate_api_key("google", "AIzaSyDummyKeyForTestOnly123456")


def test_validate_free_provider_success(db: DatabaseManager) -> None:
    gw = _gateway(db)
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResp(200)

    with patch("httpx.Client", return_value=fake_client):
        gw.validate_api_key("groq", "gsk-free-token-abcdefghij")

    url, kwargs = fake_client.get.call_args
    # Header-based auth against Groq's OpenAI-compatible models endpoint.
    assert "groq.com" in url[0]
    assert kwargs["headers"]["Authorization"].startswith("Bearer ")


def test_validate_openrouter_uses_key_endpoint(db: DatabaseManager) -> None:
    gw = _gateway(db)
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResp(200)

    with patch("httpx.Client", return_value=fake_client):
        gw.validate_api_key("openrouter", "sk-or-token-abcdefghij")

    url, kwargs = fake_client.get.call_args
    # /models is public on OpenRouter, so a bad key must be probed against the
    # authenticated key-info endpoint (/api/v1/key), not /models.
    assert url[0].endswith("/api/v1/key")
    assert kwargs["headers"]["Authorization"].startswith("Bearer ")


def test_validate_unknown_provider(db: DatabaseManager) -> None:
    gw = _gateway(db)
    with pytest.raises(GatewayError, match="Unsupported"):
        gw.validate_api_key("cohere", "x")
