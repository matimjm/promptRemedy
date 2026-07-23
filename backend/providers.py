"""Load ``providers.toml`` routing metadata (no secrets)."""

from __future__ import annotations

import logging
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import keyring

__all__ = [
    "BYOK_PROVIDERS",
    "DEFAULT_PROFILE",
    "FREE_PROVIDERS",
    "KEY_PROVIDERS",
    "DeploymentSpec",
    "EmbeddingConfig",
    "ProfileSpec",
    "ProvidersConfig",
    "ProvidersError",
    "api_key_statuses",
    "clear_api_key",
    "default_providers_path",
    "has_api_key",
    "keyring_service_name",
    "load_providers_config",
    "routing_context",
    "store_api_key",
]

logger = logging.getLogger(__name__)

DEFAULT_PROFILE = "test-free"
_KEYRING_SERVICE = "wait-time-optimizer"
_DEFAULT_EMBED_DIMS = 768

# Paid, bring-your-own-key providers. Locked tuple (see test_credentials).
BYOK_PROVIDERS: tuple[str, ...] = ("anthropic", "openai", "google")

# Free-tier providers: a no-cost signup token (no credit card) unlocks these.
# They are the primary, recommended path -- CLAUDE.md mandates preserving the
# zero-cost route, so these lead the Settings UI and the routing order.
FREE_PROVIDERS: tuple[str, ...] = ("groq", "google", "openrouter", "mistral")

# Every provider the UI may hold a keyring secret for, free tier first. ``google``
# is a member of both tiers (one key powers the free Gemini deployments, the
# embedding model, and the paid frontier model); it is surfaced once, as free.
KEY_PROVIDERS: tuple[str, ...] = (
    "groq",
    "google",
    "openrouter",
    "mistral",
    "anthropic",
    "openai",
)

_PROVIDER_LABELS: dict[str, str] = {
    "groq": "Groq",
    "google": "Google Gemini",
    "openrouter": "OpenRouter",
    "mistral": "Mistral",
    "anthropic": "Anthropic",
    "openai": "OpenAI",
}

# "free" providers are the featured no-cost path; "byok" are optional and paid.
_PROVIDER_TIER: dict[str, str] = {
    "groq": "free",
    "google": "free",
    "openrouter": "free",
    "mistral": "free",
    "anthropic": "byok",
    "openai": "byok",
}

# Where to get a token, shown as a hint in Settings (opened in the browser).
_PROVIDER_SIGNUP: dict[str, str] = {
    "groq": "https://console.groq.com/keys",
    "google": "https://aistudio.google.com/apikey",
    "openrouter": "https://openrouter.ai/keys",
    "mistral": "https://console.mistral.ai/api-keys",
    "anthropic": "https://console.anthropic.com/settings/keys",
    "openai": "https://platform.openai.com/api-keys",
}

_PROVIDER_HINT: dict[str, str] = {
    "groq": "Free · fast Llama 3.3 70B",
    "google": "Free tier · Gemini 2.0 Flash · also powers memory",
    "openrouter": "Free · rotating open models",
    "mistral": "Free tier · small models",
    "anthropic": "Paid · Claude",
    "openai": "Paid · GPT-4o",
}


class ProvidersError(Exception):
    """Raised when providers.toml is missing or invalid."""


@dataclass(frozen=True)
class DeploymentSpec:
    """One named deployment from ``[deployments.*]``."""

    deployment_id: str
    provider: str
    model: str
    rpm_cap: int
    base_url: str | None = None
    cost_input: float = 0.0
    cost_output: float = 0.0
    # True when the TOML declared an explicit cost table. A deployment with no
    # declared cost must be treated as priced, otherwise the budget gate would
    # wave through unpriced frontier traffic as "free".
    cost_specified: bool = True

    @property
    def is_zero_cost(self) -> bool:
        return (
            self.cost_specified
            and self.cost_input <= 0.0
            and self.cost_output <= 0.0
        )


@dataclass(frozen=True)
class EmbeddingConfig:
    """Embedding deployment + output dimensionality."""

    deployment_id: str
    dimensions: int = _DEFAULT_EMBED_DIMS


@dataclass(frozen=True)
class ProfileSpec:
    """Named fallback order over deployments."""

    name: str
    deployments: tuple[DeploymentSpec, ...]


@dataclass(frozen=True)
class ProvidersConfig:
    """Parsed providers.toml."""

    path: Path
    deployments: dict[str, DeploymentSpec]
    profiles: dict[str, tuple[str, ...]]
    embedding: EmbeddingConfig

    def profile(self, name: str) -> ProfileSpec:
        order = self.profiles.get(name)
        if order is None:
            known = ", ".join(sorted(self.profiles)) or "(none)"
            raise ProvidersError(f"Unknown profile {name!r}; known: {known}")
        resolved: list[DeploymentSpec] = []
        for dep_id in order:
            spec = self.deployments.get(dep_id)
            if spec is None:
                raise ProvidersError(
                    f"Profile {name!r} references unknown deployment {dep_id!r}"
                )
            resolved.append(spec)
        return ProfileSpec(name=name, deployments=tuple(resolved))

    def embedding_deployment(self) -> DeploymentSpec:
        dep = self.deployments.get(self.embedding.deployment_id)
        if dep is None:
            raise ProvidersError(
                f"embedding.deployment {self.embedding.deployment_id!r} "
                "not found in [deployments]"
            )
        return dep


def default_providers_path(repo_root: Path | None = None) -> Path:
    """``WTO_PROVIDERS`` env, else ``{repo_root}/providers.toml``."""
    env = os.environ.get("WTO_PROVIDERS")
    if env:
        return Path(env).expanduser().resolve()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    return (root / "providers.toml").resolve()


def load_providers_config(path: Path | str) -> ProvidersConfig:
    """Parse TOML into typed deployment/profile specs."""
    cfg_path = Path(path).resolve()
    if not cfg_path.is_file():
        raise ProvidersError(f"providers.toml not found: {cfg_path}")

    raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    deployments_raw = raw.get("deployments") or {}
    profiles_raw = raw.get("profiles") or {}
    embedding_raw = raw.get("embedding")
    if not isinstance(deployments_raw, dict) or not isinstance(profiles_raw, dict):
        raise ProvidersError("providers.toml must define [deployments] and [profiles]")
    if not isinstance(embedding_raw, dict):
        raise ProvidersError("providers.toml must define [embedding]")

    deployments: dict[str, DeploymentSpec] = {}
    for dep_id, body in deployments_raw.items():
        if not isinstance(body, dict):
            raise ProvidersError(f"deployment {dep_id!r} must be a table")
        cost_specified = "cost" in body
        cost = body.get("cost") or {}
        if not isinstance(cost, dict):
            raise ProvidersError(f"deployment {dep_id!r} cost must be a table")
        try:
            deployments[str(dep_id)] = DeploymentSpec(
                deployment_id=str(dep_id),
                provider=str(body["provider"]),
                model=str(body["model"]),
                rpm_cap=int(body.get("rpm_cap", 30)),
                base_url=(
                    str(body["base_url"]) if body.get("base_url") is not None else None
                ),
                cost_input=float(cost.get("input", 0.0)),
                cost_output=float(cost.get("output", 0.0)),
                cost_specified=cost_specified,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ProvidersError(f"Invalid deployment {dep_id!r}: {exc}") from exc

    profiles: dict[str, tuple[str, ...]] = {}
    for name, body in profiles_raw.items():
        if not isinstance(body, dict):
            raise ProvidersError(f"profile {name!r} must be a table")
        order = body.get("fallback_order")
        if not isinstance(order, list) or not order:
            raise ProvidersError(
                f"profile {name!r} needs a non-empty fallback_order list"
            )
        profiles[str(name)] = tuple(str(x) for x in order)

    if DEFAULT_PROFILE not in profiles:
        raise ProvidersError(
            f"providers.toml must define [profiles.{DEFAULT_PROFILE}]"
        )

    try:
        emb_dep = str(embedding_raw["deployment"])
        emb_dims = int(embedding_raw.get("dimensions", _DEFAULT_EMBED_DIMS))
    except (KeyError, TypeError, ValueError) as exc:
        raise ProvidersError(f"Invalid [embedding] table: {exc}") from exc
    if emb_dims <= 0:
        raise ProvidersError("embedding.dimensions must be > 0")
    if emb_dep not in deployments:
        raise ProvidersError(
            f"[embedding] deployment {emb_dep!r} not found in [deployments]"
        )

    config = ProvidersConfig(
        path=cfg_path,
        deployments=deployments,
        profiles=profiles,
        embedding=EmbeddingConfig(deployment_id=emb_dep, dimensions=emb_dims),
    )
    logger.info(
        "Loaded providers.toml path=%s profiles=%s deployments=%d embed=%s dims=%d",
        cfg_path,
        sorted(profiles),
        len(deployments),
        emb_dep,
        emb_dims,
    )
    return config


def routing_context(
    config: ProvidersConfig,
    profile_name: str,
    *,
    spend_authorised: bool = True,
) -> dict[str, Any]:
    """Describe where a routing profile can actually send traffic.

    The four preference MCQs that used to answer "which tier?" are retired, so
    providers.toml is the only truth about routing.

    ``spend_authorised`` is the caller's answer to "is there any money to
    spend?". With a $0 monthly ceiling ``GatewayService.budget_gate`` drops
    every priced deployment, so reporting ``mixed`` would promise the model
    BYOK reach the gateway is about to refuse; the reachable set is then
    exactly the zero-cost deployments. Callers with no view of the budget leave
    it True and get the pure providers.toml derivation.
    """
    spec = config.profile(profile_name)
    reachable = [
        dep for dep in spec.deployments if spend_authorised or dep.is_zero_cost
    ]
    zero = [dep for dep in reachable if dep.is_zero_cost]
    if not reachable or len(zero) == len(reachable):
        tier = "free_only"
    elif not zero:
        tier = "byok"
    else:
        tier = "mixed"
    names: list[str] = []
    for dep in reachable:
        if dep.provider not in names:
            names.append(dep.provider)
    return {"profile": profile_name, "access_tier": tier, "providers": names}


def keyring_service_name() -> str:
    return _KEYRING_SERVICE


def _require_key_provider(provider: str) -> str:
    name = str(provider or "").strip().lower()
    if name not in KEY_PROVIDERS:
        known = ", ".join(KEY_PROVIDERS)
        raise ProvidersError(f"Unknown provider {provider!r}; known: {known}")
    return name


def has_api_key(provider: str) -> bool:
    """Return True when a non-empty key exists in the OS keyring."""
    name = _require_key_provider(provider)
    try:
        secret = keyring.get_password(_KEYRING_SERVICE, name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("keyring get_password failed provider=%s: %s", name, exc)
        return False
    return bool(secret and str(secret).strip())


def store_api_key(provider: str, key: str) -> None:
    """Persist a validated API key (caller must validate first)."""
    name = _require_key_provider(provider)
    cleaned = str(key or "").strip()
    if not cleaned:
        raise ProvidersError("API key must not be empty")
    try:
        keyring.set_password(_KEYRING_SERVICE, name, cleaned)
    except Exception as exc:  # noqa: BLE001
        raise ProvidersError(f"Failed to store API key for {name}: {exc}") from exc
    logger.info("Stored API key for provider=%s", name)


def clear_api_key(provider: str) -> None:
    """Remove a provider key from the keyring (missing key is a no-op)."""
    name = _require_key_provider(provider)
    try:
        keyring.delete_password(_KEYRING_SERVICE, name)
    except Exception as exc:  # noqa: BLE001 — backends vary; missing is fine
        delete_err = getattr(keyring.errors, "PasswordDeleteError", None)
        if delete_err is not None and isinstance(exc, delete_err):
            logger.debug("No keyring entry to delete provider=%s", name)
        else:
            logger.debug("keyring delete_password provider=%s: %s", name, exc)
    logger.info("Cleared API key for provider=%s", name)


def api_key_statuses() -> list[dict[str, Any]]:
    """Status rows for the Settings UI (never includes secret values).

    Ordered free-tier first (the recommended zero-cost path), then paid BYOK.
    Each row carries a ``tier`` ("free"/"byok"), a human ``hint``, and the
    ``signup_url`` where a token can be obtained.
    """
    rows: list[dict[str, Any]] = []
    for provider in KEY_PROVIDERS:
        rows.append(
            {
                "provider": provider,
                "label": _PROVIDER_LABELS.get(provider, provider),
                "tier": _PROVIDER_TIER.get(provider, "byok"),
                "hint": _PROVIDER_HINT.get(provider, ""),
                "signup_url": _PROVIDER_SIGNUP.get(provider, ""),
                "configured": has_api_key(provider),
            }
        )
    return rows
