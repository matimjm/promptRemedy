"""Gateway service: network policy, budget gate, LiteLLM dispatch, attempt ledger.

``GatewayService`` is the sole component allowed to open network connections for
optimizer-owned LLM calls. Wait-session question *generation* dispatches through
here too, on the zero-cost profile, under two invariants the gateway itself does
not enforce and cannot see:

* *Consent.* The workspace extract does not leave until the user has turned
  workspace analysis on. Enforced before the request is built, in
  ``PrepService._llm_blocked_reason`` (:mod:`backend.prep`), backed by the
  ``workspace_analysis_egress`` row in ``app_settings``.
* *Minimisation.* The extract carries workspace-relative names, counts and
  document headings only -- never a line read from a configuration or source
  file. Enforced in ``_build_facets`` (:mod:`backend.repo_sketch`), whose
  ``SketchFacet.evidence`` is the only sketch field that reaches a prompt.

The gate must stay in prep, not here: a consent check inside ``complete`` would
also block the memory, embedding and reflection lanes and break the ``test-free``
end-to-end path. The deterministic question lane in :mod:`backend.question_gen`
still runs entirely offline, and is what the session falls back to under
LOCKDOWN, without consent, or with no key configured.

Concurrency contract: no lock is ever held across network I/O or sleeps. The
instance lock guards only configuration snapshots (providers/profile) and the
auth-block set; :class:`CooldownLedger` is internally synchronized. Multiple
worker threads (dispatch, embed drain, reflection, prep) may call into the
gateway concurrently without serializing each other's network time.

Budget note: both ceilings gate *priced* deployments only. A zero-cost
deployment is never removed by the budget gate, so free background lanes can
never starve the foreground run.
"""

from __future__ import annotations

import logging
import random
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Sequence

import keyring

from .budget import (
    DEFAULT_DAILY_TOKEN_BUDGET_K,
    DEFAULT_MONTHLY_CEILING_USD,
    read_stored_limits,
)
from .database import DatabaseManager
from .models import ScrubbedArtifact
from .privacy import (
    PrivacyFirewall,
    ScrubCertificateError,
    verify_scrub_certificate,
)
from .providers import (
    DEFAULT_PROFILE,
    DeploymentSpec,
    ProvidersConfig,
    keyring_service_name,
)

__all__ = [
    "BudgetBlockedError",
    "CompletionResult",
    "CooldownLedger",
    "GatewayError",
    "GatewayExhaustedError",
    "GatewayInvalidRequestError",
    "GatewayService",
    "NetworkPolicy",
    "NetworkPolicyService",
    "PolicyBlockedError",
    "dispatch_scrubbed_prompt",
]

logger = logging.getLogger(__name__)

_COMPLETION_TIMEOUT_S = 30.0
_TIMEOUT_RETRY_DELAY_S = 2.0
_COOLDOWN_RATE_LIMITED_S = 60.0
_COOLDOWN_UNAVAILABLE_S = 30.0
_RATE_LIMIT_MAX_RETRIES = 2
_RETRY_AFTER_SLEEP_CAP_S = 20.0
_BACKOFF_BASE_S = 1.0
_BACKOFF_CAP_S = 20.0

# Models already registered with litellm's zero-cost price override; guarded so
# the registration runs once per process instead of once per completion.
_ZERO_COST_REGISTERED: set[str] = set()
_ZERO_COST_REGISTER_LOCK = threading.Lock()


class NetworkPolicy(str, Enum):
    """Two-state network egress policy (privacy_firewall_architecture)."""

    SCRUBBED_EGRESS = "SCRUBBED_EGRESS"
    LOCKDOWN = "LOCKDOWN"


class GatewayError(Exception):
    """Base error for gateway-layer failures."""


class PolicyBlockedError(GatewayError):
    """Raised before any socket is opened when LOCKDOWN is active."""

    outcome: Literal["policy_blocked"] = "policy_blocked"

    def __init__(self, run_id: str, message: str | None = None) -> None:
        self.run_id = run_id
        super().__init__(
            message
            or f"Network policy LOCKDOWN blocked dispatch for run_id={run_id}"
        )


class BudgetBlockedError(GatewayError):
    """Raised when budget_gate leaves no eligible deployments."""

    outcome: Literal["budget_blocked"] = "budget_blocked"

    def __init__(self, run_id: str, message: str | None = None) -> None:
        self.run_id = run_id
        super().__init__(
            message
            or f"Budget gate blocked dispatch for run_id={run_id}"
        )


class GatewayExhaustedError(GatewayError):
    """Raised when every deployment in the fallback order failed."""

    def __init__(self, run_id: str, message: str | None = None) -> None:
        self.run_id = run_id
        super().__init__(
            message
            or f"All gateway deployments exhausted for run_id={run_id}"
        )


class GatewayInvalidRequestError(GatewayError):
    """Raised on 400-other: fail the run with no failover."""

    outcome: Literal["invalid_request"] = "invalid_request"

    def __init__(
        self,
        run_id: str,
        deployment_id: str,
        message: str | None = None,
    ) -> None:
        self.run_id = run_id
        self.deployment_id = deployment_id
        super().__init__(
            message
            or (
                f"Invalid request on deployment={deployment_id} "
                f"for run_id={run_id}"
            )
        )


@dataclass
class CooldownLedger:
    """Thread-safe deployment_id → expiry (monotonic) map."""

    _until: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    def mark(
        self,
        deployment_id: str,
        *,
        seconds: float,
        now: float | None = None,
    ) -> None:
        t = time.monotonic() if now is None else now
        expiry = t + max(0.0, float(seconds))
        with self._lock:
            prev = self._until.get(deployment_id)
            if prev is None or expiry > prev:
                self._until[deployment_id] = expiry

    def is_cooling(
        self, deployment_id: str, *, now: float | None = None
    ) -> bool:
        t = time.monotonic() if now is None else now
        with self._lock:
            expiry = self._until.get(deployment_id)
            if expiry is None:
                return False
            if t >= expiry:
                del self._until[deployment_id]
                return False
            return True

    def clear_expired(self, *, now: float | None = None) -> None:
        t = time.monotonic() if now is None else now
        with self._lock:
            for dep_id in [k for k, exp in self._until.items() if t >= exp]:
                del self._until[dep_id]


@dataclass(frozen=True)
class CompletionResult:
    """Successful LiteLLM completion for an optimizer dispatch."""

    text: str
    deployment_id: str
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    latency_ms: int


class NetworkPolicyService:
    """Single source of truth for the active network egress policy."""

    def __init__(
        self,
        initial: NetworkPolicy = NetworkPolicy.SCRUBBED_EGRESS,
    ) -> None:
        self._lock = threading.RLock()
        self._policy = initial
        logger.info("NetworkPolicyService started policy=%s", self._policy.value)

    def get_policy(self) -> NetworkPolicy:
        with self._lock:
            return self._policy

    def set_policy(self, policy: NetworkPolicy | str) -> NetworkPolicy:
        """Set and return the confirmed policy."""
        resolved = (
            policy
            if isinstance(policy, NetworkPolicy)
            else NetworkPolicy(str(policy))
        )
        with self._lock:
            previous = self._policy
            self._policy = resolved
        if previous != resolved:
            logger.info(
                "Network policy changed %s -> %s",
                previous.value,
                resolved.value,
            )
        return resolved

    def apply_project_policy(self, *, secret_repo: bool) -> NetworkPolicy:
        """Force LOCKDOWN when opening a Secret Repo project."""
        if secret_repo:
            return self.set_policy(NetworkPolicy.LOCKDOWN)
        return self.get_policy()


class GatewayService:
    """Sole network-facing component for optimizer LLM dispatches."""

    def __init__(
        self,
        db: DatabaseManager,
        firewall: PrivacyFirewall,
        policy: NetworkPolicyService | None = None,
        *,
        providers: ProvidersConfig | None = None,
        profile_name: str = DEFAULT_PROFILE,
    ) -> None:
        self._db = db
        self._firewall = firewall
        self._policy = policy or NetworkPolicyService()
        self._providers = providers
        self._profile_name = profile_name or DEFAULT_PROFILE
        self._lock = threading.RLock()
        self._cooldown = CooldownLedger()
        self._auth_blocked: set[str] = set()

    @property
    def cooldown(self) -> CooldownLedger:
        return self._cooldown

    def clear_auth_block(self, provider: str) -> None:
        """Re-admit a provider after keyring credentials change."""
        name = str(provider or "").strip().lower()
        if not name:
            return
        with self._lock:
            self._auth_blocked.discard(name)
        logger.info("Cleared auth block for provider=%s", name)

    @property
    def policy_service(self) -> NetworkPolicyService:
        return self._policy

    @property
    def firewall(self) -> PrivacyFirewall:
        return self._firewall

    @property
    def profile_name(self) -> str:
        with self._lock:
            return self._profile_name

    def set_profile(self, name: str) -> None:
        with self._lock:
            if self._providers is not None:
                # Validate early.
                self._providers.profile(name)
            self._profile_name = name
        logger.info("Gateway active profile=%s", name)

    def set_providers(self, providers: ProvidersConfig) -> None:
        with self._lock:
            self._providers = providers
            self._providers.profile(self._profile_name)

    def _snapshot_config(
        self, profile_name: str | None
    ) -> tuple[ProvidersConfig, str]:
        """Copy the provider config refs under lock for one dispatch."""
        with self._lock:
            providers = self._providers
            name = profile_name or self._profile_name
        if providers is None:
            raise GatewayError("ProvidersConfig is not configured on GatewayService")
        return providers, name

    def _is_auth_blocked(self, provider: str) -> bool:
        with self._lock:
            return provider in self._auth_blocked

    def _add_auth_block(self, provider: str) -> None:
        with self._lock:
            self._auth_blocked.add(provider)

    def network_policy_gate(self, run_id: str) -> None:
        """First gate on every request: LOCKDOWN raises before any network I/O."""
        if not run_id:
            raise GatewayError("run_id is required for network_policy_gate")

        policy = self._policy.get_policy()
        if policy is not NetworkPolicy.LOCKDOWN:
            return

        logger.warning(
            "network_policy_gate blocked run_id=%s policy=LOCKDOWN",
            run_id,
        )
        self._record_policy_block(run_id)
        raise PolicyBlockedError(run_id)

    def assert_ready_to_dispatch(self, artifact: ScrubbedArtifact, run_id: str) -> None:
        """Run policy gate then scrub-certificate check -- still no network I/O."""
        self.network_policy_gate(run_id)
        try:
            verify_scrub_certificate(artifact)
        except ScrubCertificateError:
            logger.error(
                "Dispatch refused: scrub certificate invalid run_id=%s",
                run_id,
            )
            raise

    def budget_gate(
        self,
        run_id: str,
        project_id: str,
        candidates: Sequence[DeploymentSpec],
    ) -> list[DeploymentSpec]:
        """Filter deployments by monthly cost ceiling and daily token budget.

        Both limits are cost controls, so both are evaluated per deployment and
        apply only to priced ones. A zero-cost deployment cannot breach a spend
        ceiling, so it stays eligible whatever the day's counters say --
        otherwise free background traffic (prep's question generation, the
        reflection lanes) would hard-block the user's own foreground run on zero
        actual spend.
        """
        if not candidates:
            self._record_budget_block(run_id)
            raise BudgetBlockedError(run_id, "No candidate deployments")

        ceiling_usd, daily_token_budget_k = self._load_budget_limits(project_id)
        month_spend, day_tokens = self._usage_totals(project_id)

        daily_token_cap = int(daily_token_budget_k * 1000)
        day_tokens_exhausted = day_tokens >= daily_token_cap > 0
        if day_tokens_exhausted:
            logger.warning(
                "budget_gate priced day tokens exhausted project_id=%s "
                "used=%d cap=%d; priced deployments dropped",
                project_id,
                day_tokens,
                daily_token_cap,
            )

        remaining_usd = max(0.0, float(ceiling_usd) - float(month_spend))
        eligible: list[DeploymentSpec] = []
        for dep in candidates:
            if dep.is_zero_cost:
                eligible.append(dep)
                continue
            # Priced deployments only when BOTH cost controls leave headroom.
            if remaining_usd > 0.0 and not day_tokens_exhausted:
                eligible.append(dep)

        if not eligible:
            logger.warning(
                "budget_gate no eligible deployments run_id=%s ceiling=%.4f "
                "spend=%.4f day_tokens=%d cap=%d",
                run_id,
                ceiling_usd,
                month_spend,
                day_tokens,
                daily_token_cap,
            )
            self._record_budget_block(run_id)
            raise BudgetBlockedError(
                run_id,
                "Daily token budget exhausted"
                if day_tokens_exhausted
                else "Monthly cost ceiling reached",
            )

        return eligible

    def complete(
        self,
        artifact: ScrubbedArtifact,
        run_id: str,
        *,
        project_id: str,
        messages: list[dict[str, str]] | None = None,
        update_run: bool = False,
        profile_name: str | None = None,
    ) -> CompletionResult:
        """Dispatch scrubbed text through the active provider profile."""
        self.assert_ready_to_dispatch(artifact, run_id)
        providers, active_profile = self._snapshot_config(profile_name)
        profile = providers.profile(active_profile)
        eligible = self.budget_gate(run_id, project_id, profile.deployments)

        chat_messages = messages or [
            {"role": "user", "content": artifact.text},
        ]

        last_error: Exception | None = None
        for index, dep in enumerate(eligible):
            if self._cooldown.is_cooling(dep.deployment_id):
                logger.debug(
                    "Skipping cooling deployment=%s", dep.deployment_id
                )
                continue
            if self._is_auth_blocked(dep.provider):
                logger.debug(
                    "Skipping auth-blocked provider=%s deployment=%s",
                    dep.provider,
                    dep.deployment_id,
                )
                continue

            api_key = self._resolve_api_key(dep.provider)
            if not api_key:
                self._record_attempt(
                    run_id=run_id,
                    deployment_id=dep.deployment_id,
                    fallback_index=index,
                    outcome="auth_failed",
                )
                self._add_auth_block(dep.provider)
                logger.info(
                    "No keyring credential for provider=%s; skipping %s",
                    dep.provider,
                    dep.deployment_id,
                )
                continue

            try:
                result = self._try_deployment(
                    dep,
                    run_id=run_id,
                    fallback_index=index,
                    messages=chat_messages,
                    api_key=api_key,
                )
            except GatewayInvalidRequestError:
                raise
            except Exception as exc:  # noqa: BLE001 — mapped per attempt
                last_error = exc
                logger.warning(
                    "Deployment %s failed: %s",
                    dep.deployment_id,
                    exc,
                )
                continue

            if update_run:
                self._update_run_success(
                    run_id,
                    provider=result.provider,
                    model=result.model,
                )
            logger.info(
                "Gateway delivered run_id=%s deployment=%s latency_ms=%d",
                run_id,
                result.deployment_id,
                result.latency_ms,
            )
            return result

        raise GatewayExhaustedError(
            run_id,
            message=(
                f"All gateway deployments exhausted for run_id={run_id}"
                + (f": {last_error}" if last_error else "")
            ),
        )

    def embed(self, texts: Sequence[str], *, run_id: str) -> list[list[float]]:
        """Embed texts via the configured embedding deployment (policy gate only)."""
        if not run_id:
            raise GatewayError("run_id is required for embed")
        cleaned = [str(t) for t in texts]
        if not cleaned:
            raise GatewayError("embed requires at least one text")

        self.network_policy_gate(run_id)
        providers, _ = self._snapshot_config(None)
        dep = providers.embedding_deployment()
        dims = int(providers.embedding.dimensions)
        api_key = self._resolve_api_key(dep.provider)
        if not api_key:
            self._record_attempt(
                run_id=run_id,
                deployment_id=dep.deployment_id,
                fallback_index=0,
                outcome="auth_failed",
            )
            raise GatewayError(
                f"No keyring credential for embedding provider={dep.provider}"
            )

        started = time.perf_counter()
        try:
            vectors = self._litellm_embedding(dep, cleaned, api_key, dims)
            latency_ms = int((time.perf_counter() - started) * 1000)
            self._record_attempt(
                run_id=run_id,
                deployment_id=dep.deployment_id,
                fallback_index=0,
                outcome="delivered",
                latency_ms=latency_ms,
                tokens_in=sum(len(t) for t in cleaned) // 4,
                tokens_out=0,
                cost_usd=0.0,
                http_status=200,
            )
            return vectors
        except Exception as exc:
            latency_ms = int((time.perf_counter() - started) * 1000)
            outcome, http_status = _map_litellm_error(exc)
            self._record_attempt(
                run_id=run_id,
                deployment_id=dep.deployment_id,
                fallback_index=0,
                outcome=outcome,
                latency_ms=latency_ms,
                http_status=http_status,
            )
            raise

    def _litellm_embedding(
        self,
        dep: DeploymentSpec,
        texts: list[str],
        api_key: str,
        dimensions: int,
    ) -> list[list[float]]:
        try:
            import litellm
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "litellm unavailable (%s); using OpenAI-compatible embed fallback",
                exc,
            )
            return self._openai_compatible_embedding(dep, texts, api_key, dimensions)

        kwargs: dict[str, Any] = {
            "model": dep.model,
            "input": texts,
            "api_key": api_key,
            "timeout": _COMPLETION_TIMEOUT_S,
            "dimensions": dimensions,
        }
        if dep.base_url:
            kwargs["api_base"] = dep.base_url
        try:
            response = litellm.embedding(**kwargs)
        except Exception as exc:
            if "No module named 'litellm" in str(exc) or isinstance(
                exc, ModuleNotFoundError
            ):
                logger.warning("litellm runtime error; embed HTTP fallback: %s", exc)
                return self._openai_compatible_embedding(
                    dep, texts, api_key, dimensions
                )
            raise
        return _parse_embeddings(response, expected_dims=dimensions)

    def _openai_compatible_embedding(
        self,
        dep: DeploymentSpec,
        texts: list[str],
        api_key: str,
        dimensions: int,
    ) -> list[list[float]]:
        import httpx

        base, model = _openai_compatible_endpoint(dep)
        url = f"{base.rstrip('/')}/embeddings"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": model,
            "input": texts,
            "dimensions": dimensions,
        }
        with httpx.Client(timeout=_COMPLETION_TIMEOUT_S) as client:
            resp = client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                err = RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                setattr(err, "status_code", resp.status_code)
                raise err
            return _parse_embeddings(resp.json(), expected_dims=dimensions)

    def _try_deployment(
        self,
        dep: DeploymentSpec,
        *,
        run_id: str,
        fallback_index: int,
        messages: list[dict[str, str]],
        api_key: str,
    ) -> CompletionResult:
        """One deployment with timeout / 429 same-dep retries, then cooldown."""
        attempt = 0
        rate_retries = 0
        while True:
            attempt += 1
            started = time.perf_counter()
            try:
                response = self._litellm_completion(dep, messages, api_key)
                latency_ms = int((time.perf_counter() - started) * 1000)
                text, tokens_in, tokens_out = _parse_completion(response)
                cost = self._compute_cost(
                    dep, response, tokens_in=tokens_in, tokens_out=tokens_out
                )
                self._record_attempt(
                    run_id=run_id,
                    deployment_id=dep.deployment_id,
                    fallback_index=fallback_index,
                    outcome="delivered",
                    latency_ms=latency_ms,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost,
                    http_status=200,
                )
                return CompletionResult(
                    text=text,
                    deployment_id=dep.deployment_id,
                    provider=dep.provider,
                    model=dep.model,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                )
            except Exception as exc:
                latency_ms = int((time.perf_counter() - started) * 1000)
                outcome, http_status = _map_litellm_error(exc)
                self._record_attempt(
                    run_id=run_id,
                    deployment_id=dep.deployment_id,
                    fallback_index=fallback_index,
                    outcome=outcome,
                    latency_ms=latency_ms,
                    http_status=http_status,
                )
                if (
                    outcome == "rate_limited"
                    and rate_retries < _RATE_LIMIT_MAX_RETRIES
                ):
                    rate_retries += 1
                    delay = _rate_limit_backoff(exc, rate_retries)
                    logger.info(
                        "rate_limited retry %d/%d deployment=%s sleep=%.2fs",
                        rate_retries,
                        _RATE_LIMIT_MAX_RETRIES,
                        dep.deployment_id,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                if outcome == "timeout" and attempt < 2:
                    time.sleep(_TIMEOUT_RETRY_DELAY_S)
                    continue

                self._apply_terminal_outcome(dep, outcome, exc)
                if outcome == "invalid_request":
                    raise GatewayInvalidRequestError(
                        run_id, dep.deployment_id, str(exc)
                    ) from exc
                raise

    def _apply_terminal_outcome(
        self,
        dep: DeploymentSpec,
        outcome: str,
        exc: Exception,
    ) -> None:
        """Write cooldown / auth block after same-dep retries are spent."""
        if outcome == "rate_limited":
            ra = _retry_after_seconds(exc)
            seconds = max(_COOLDOWN_RATE_LIMITED_S, float(ra or 0.0))
            self._cooldown.mark(dep.deployment_id, seconds=seconds)
            logger.info(
                "Cooldown %ss after rate_limited deployment=%s",
                seconds,
                dep.deployment_id,
            )
        elif outcome in ("unavailable", "timeout"):
            self._cooldown.mark(
                dep.deployment_id, seconds=_COOLDOWN_UNAVAILABLE_S
            )
            logger.info(
                "Cooldown %ss after %s deployment=%s",
                _COOLDOWN_UNAVAILABLE_S,
                outcome,
                dep.deployment_id,
            )
        elif outcome == "auth_failed":
            self._add_auth_block(dep.provider)
            logger.warning(
                "Auth-blocked provider=%s after deployment=%s",
                dep.provider,
                dep.deployment_id,
            )

    def _litellm_completion(
        self,
        dep: DeploymentSpec,
        messages: list[dict[str, str]],
        api_key: str,
    ) -> Any:
        try:
            import litellm
        except Exception as exc:  # noqa: BLE001 — broken/partial installs on some platforms
            logger.warning(
                "litellm unavailable (%s); using OpenAI-compatible HTTP fallback",
                exc,
            )
            return self._openai_compatible_completion(dep, messages, api_key)

        kwargs: dict[str, Any] = {
            "model": dep.model,
            "messages": messages,
            "api_key": api_key,
            "timeout": _COMPLETION_TIMEOUT_S,
        }
        if dep.base_url:
            kwargs["api_base"] = dep.base_url
        # Free-tier price overrides keep SUM(cost_usd) at zero for zero-cost deps.
        if dep.is_zero_cost:
            self._register_zero_cost_model(litellm, dep)
        try:
            return litellm.completion(**kwargs)
        except Exception as exc:
            # Fall back when litellm imports but provider transforms are broken.
            if "No module named 'litellm" in str(exc) or isinstance(
                exc, ModuleNotFoundError
            ):
                logger.warning("litellm runtime error; HTTP fallback: %s", exc)
                return self._openai_compatible_completion(dep, messages, api_key)
            raise

    @staticmethod
    def _register_zero_cost_model(litellm: Any, dep: DeploymentSpec) -> None:
        with _ZERO_COST_REGISTER_LOCK:
            if dep.model in _ZERO_COST_REGISTERED:
                return
            try:
                litellm.register_model(
                    {
                        dep.model: {
                            "max_tokens": 8192,
                            "input_cost_per_token": 0.0,
                            "output_cost_per_token": 0.0,
                            "litellm_provider": dep.provider,
                            "mode": "chat",
                        }
                    }
                )
                _ZERO_COST_REGISTERED.add(dep.model)
            except Exception:  # noqa: BLE001
                logger.debug("litellm.register_model skipped for %s", dep.model)

    def _openai_compatible_completion(
        self,
        dep: DeploymentSpec,
        messages: list[dict[str, str]],
        api_key: str,
    ) -> dict[str, Any]:
        """Minimal chat Completions client when LiteLLM cannot load."""
        import httpx

        base, model = _openai_compatible_endpoint(dep)
        url = f"{base.rstrip('/')}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        if dep.provider == "openrouter":
            headers["HTTP-Referer"] = "https://github.com/wait-time-optimizer"
            headers["X-Title"] = "Wait-Time Optimizer"

        payload = {"model": model, "messages": messages}
        with httpx.Client(timeout=_COMPLETION_TIMEOUT_S) as client:
            resp = client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                err = RuntimeError(
                    f"HTTP {resp.status_code}: {resp.text[:300]}"
                )
                setattr(err, "status_code", resp.status_code)
                raise err
            return resp.json()

    def _compute_cost(
        self,
        dep: DeploymentSpec,
        response: Any,
        *,
        tokens_in: int,
        tokens_out: int,
    ) -> float:
        """Cost for the budget ledger: litellm pricing, else declared TOML rates.

        Never returns 0 for a priced deployment when token counts are known --
        an undercounted ledger would let spend sail past the monthly ceiling.
        """
        if dep.is_zero_cost:
            return 0.0
        try:
            import litellm

            cost = float(litellm.completion_cost(completion_response=response) or 0.0)
            if cost > 0.0:
                return cost
        except Exception:  # noqa: BLE001
            logger.debug(
                "litellm completion_cost unavailable for %s", dep.deployment_id
            )
        return max(
            0.0,
            dep.cost_input * float(tokens_in) + dep.cost_output * float(tokens_out),
        )

    def _resolve_api_key(self, provider: str) -> str | None:
        """Fetch the provider secret from the OS keyring.

        The secret stays in transient memory: it is passed to the HTTP client
        and never persisted, logged, or attached to exception messages.
        """
        try:
            secret = keyring.get_password(keyring_service_name(), provider)
        except Exception:  # noqa: BLE001
            logger.exception("keyring get_password failed provider=%s", provider)
            return None
        if secret is None or not str(secret).strip():
            return None
        return str(secret)

    def validate_api_key(self, provider: str, key: str) -> None:
        """Cheap authenticated ping that 401s on a bad key; no keyring write.

        Covers the free-tier providers (Groq, OpenRouter, Mistral, Google) as
        well as the paid BYOK ones. All providers authenticate via request
        headers -- never URL query parameters, which leak into proxy logs and
        exception strings.
        """
        from .providers import KEY_PROVIDERS

        name = str(provider or "").strip().lower()
        if name not in KEY_PROVIDERS:
            raise GatewayError(f"Unsupported provider: {provider}")
        cleaned = str(key or "").strip()
        if not cleaned:
            raise GatewayError("API key must not be empty")

        if self._policy.get_policy() is NetworkPolicy.LOCKDOWN:
            raise PolicyBlockedError(
                "validate",
                "Network policy LOCKDOWN blocked API key validation",
            )

        url, headers = _validation_probe(name, cleaned)

        import httpx

        try:
            with httpx.Client(timeout=_COMPLETION_TIMEOUT_S) as client:
                resp = client.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            raise GatewayError(f"Validation timed out for {name}") from exc
        except httpx.HTTPError as exc:
            raise GatewayError(
                f"Validation network error for {name}: {type(exc).__name__}"
            ) from exc

        if resp.status_code in (401, 403):
            raise GatewayError(f"Invalid API key for {name} (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            raise GatewayError(
                f"Validation failed for {name} (HTTP {resp.status_code})"
            )
        logger.info("API key validated for provider=%s", name)

    def _load_budget_limits(self, project_id: str) -> tuple[float, float]:
        """Return (monthly_cost_ceiling USD, daily_token_budget in k tokens).

        ``app_settings`` is authoritative: it is the only surface the user can
        actually write (Settings tab -> ``UiBridge.setBudgetLimits``). The newest
        profile snapshot is the per-project fallback for databases written before
        that setting existed, so an upgraded install keeps the ceiling it had.
        """
        stored_ceiling: float | None = None
        stored_daily_k: float | None = None
        try:
            with self._db.connection() as conn:
                stored_ceiling, stored_daily_k = read_stored_limits(conn)
        except sqlite3.Error:
            logger.exception("Failed reading budget settings from app_settings")
        if stored_ceiling is not None and stored_daily_k is not None:
            return stored_ceiling, stored_daily_k

        snap_ceiling, snap_daily_k = self._budget_from_snapshot(project_id)
        return (
            snap_ceiling if stored_ceiling is None else stored_ceiling,
            snap_daily_k if stored_daily_k is None else stored_daily_k,
        )

    def _budget_from_snapshot(self, project_id: str) -> tuple[float, float]:
        """Budget leaves from the newest profile snapshot, else the defaults."""
        ceiling = DEFAULT_MONTHLY_CEILING_USD
        daily_k = DEFAULT_DAILY_TOKEN_BUDGET_K
        try:
            with self._db.connection() as conn:
                row = conn.execute(
                    """
                    SELECT profile_json FROM profile_snapshots
                    WHERE project_id = ?
                    ORDER BY version DESC LIMIT 1
                    """,
                    (project_id,),
                ).fetchone()
        except sqlite3.Error:
            logger.exception("Failed reading profile snapshot for budget")
            return ceiling, daily_k

        if row is None:
            return ceiling, daily_k

        import json

        try:
            profile = json.loads(str(row["profile_json"]))
        except json.JSONDecodeError:
            return ceiling, daily_k
        budget = profile.get("budget") if isinstance(profile, dict) else None
        if isinstance(budget, dict):
            try:
                ceiling = float(budget.get("monthly_cost_ceiling", ceiling))
            except (TypeError, ValueError):
                pass
            try:
                daily_k = float(budget.get("daily_token_budget", daily_k))
            except (TypeError, ValueError):
                pass
        return ceiling, daily_k

    def _usage_totals(self, project_id: str) -> tuple[float, int]:
        """Month cost_usd sum and PRICED day-token sum for the project.

        Only attempts that actually cost money (``cost_usd > 0``) count toward
        the day's tokens. The daily cap is a cost control, and free-tier traffic
        costs nothing, so counting it would let background question generation
        spend a budget it never touches.
        """
        now = datetime.now(timezone.utc)
        month_prefix = now.strftime("%Y-%m")
        day_prefix = now.strftime("%Y-%m-%d")
        month_spend = 0.0
        day_tokens = 0
        try:
            with self._db.connection() as conn:
                mrow = conn.execute(
                    """
                    SELECT COALESCE(SUM(ga.cost_usd), 0.0) AS spend
                    FROM gateway_attempts ga
                    JOIN llm_runs lr ON lr.run_id = ga.run_id
                    WHERE lr.project_id = ?
                      AND ga.attempted_at >= ?
                    """,
                    (project_id, f"{month_prefix}-01"),
                ).fetchone()
                drow = conn.execute(
                    """
                    SELECT COALESCE(SUM(ga.tokens_in + ga.tokens_out), 0) AS toks
                    FROM gateway_attempts ga
                    JOIN llm_runs lr ON lr.run_id = ga.run_id
                    WHERE lr.project_id = ?
                      AND ga.attempted_at >= ?
                      AND ga.cost_usd > 0
                    """,
                    (project_id, day_prefix),
                ).fetchone()
            if mrow is not None:
                month_spend = float(mrow["spend"] or 0.0)
            if drow is not None:
                day_tokens = int(drow["toks"] or 0)
        except sqlite3.Error:
            logger.exception("Failed computing usage totals project_id=%s", project_id)
        return month_spend, day_tokens

    def _record_attempt(
        self,
        *,
        run_id: str,
        deployment_id: str,
        fallback_index: int,
        outcome: str,
        http_status: int | None = None,
        latency_ms: int | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        cost_usd: float = 0.0,
    ) -> None:
        try:
            with self._db.connection() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM llm_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if exists is None:
                    logger.warning(
                        "Skipping attempt log for unknown run_id=%s", run_id
                    )
                    return
                conn.execute(
                    """
                    INSERT INTO gateway_attempts (
                        run_id, deployment_id, fallback_index, outcome,
                        http_status, latency_ms, tokens_in, tokens_out, cost_usd
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        deployment_id,
                        fallback_index,
                        outcome,
                        http_status,
                        latency_ms,
                        tokens_in,
                        tokens_out,
                        cost_usd,
                    ),
                )
        except sqlite3.Error:
            logger.exception(
                "Failed to record gateway attempt run_id=%s deployment=%s",
                run_id,
                deployment_id,
            )

    def _record_policy_block(self, run_id: str) -> None:
        """Persist policy_blocked attempt and hold the run when possible."""
        try:
            with self._db.connection() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM llm_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if exists is None:
                    logger.warning(
                        "policy_blocked for unknown run_id=%s; "
                        "skipping attempt log",
                        run_id,
                    )
                    return

                conn.execute(
                    """
                    INSERT INTO gateway_attempts (
                        run_id, deployment_id, fallback_index, outcome,
                        http_status, latency_ms, tokens_in, tokens_out, cost_usd
                    ) VALUES (?, ?, 0, 'policy_blocked', NULL, NULL, 0, 0, 0.0)
                    """,
                    (run_id, "network-policy-gate"),
                )
                conn.execute(
                    """
                    UPDATE llm_runs
                    SET status = 'held'
                    WHERE run_id = ?
                      AND status NOT IN ('succeeded', 'failed', 'cancelled')
                    """,
                    (run_id,),
                )
        except sqlite3.Error:
            logger.exception(
                "Failed to record policy_blocked attempt for run_id=%s",
                run_id,
            )

    def _record_budget_block(self, run_id: str) -> None:
        try:
            with self._db.connection() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM llm_runs WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if exists is None:
                    return
                conn.execute(
                    """
                    INSERT INTO gateway_attempts (
                        run_id, deployment_id, fallback_index, outcome,
                        http_status, latency_ms, tokens_in, tokens_out, cost_usd
                    ) VALUES (?, ?, 0, 'budget_blocked', NULL, NULL, 0, 0, 0.0)
                    """,
                    (run_id, "budget-gate"),
                )
                conn.execute(
                    """
                    UPDATE llm_runs
                    SET status = 'held'
                    WHERE run_id = ?
                      AND status NOT IN ('succeeded', 'failed', 'cancelled')
                    """,
                    (run_id,),
                )
        except sqlite3.Error:
            logger.exception(
                "Failed to record budget_blocked attempt for run_id=%s",
                run_id,
            )

    def _update_run_success(
        self, run_id: str, *, provider: str, model: str
    ) -> None:
        finished = (
            datetime.now(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
        try:
            with self._db.connection() as conn:
                conn.execute(
                    """
                    UPDATE llm_runs
                    SET provider = ?, model = ?, status = 'succeeded',
                        finished_at = ?
                    WHERE run_id = ?
                    """,
                    (provider, model, finished, run_id),
                )
        except sqlite3.Error:
            logger.exception("Failed to update llm_runs after delivery")


def dispatch_scrubbed_prompt(
    firewall: PrivacyFirewall,
    gateway: GatewayService,
    *,
    run_id: str,
    project_id: str,
    text: str,
    profile_name: str | None = None,
    update_run: bool = False,
    user_message: str | None = None,
    messages: list[dict[str, str]] | None = None,
) -> CompletionResult:
    """Scrub plaintext then dispatch through the gateway."""
    artifact = firewall.scrub(text, run_id)
    if messages is None and user_message is not None:
        messages = [
            {"role": "system", "content": artifact.text},
            {"role": "user", "content": user_message},
        ]
    return gateway.complete(
        artifact,
        run_id,
        project_id=project_id,
        profile_name=profile_name,
        update_run=update_run,
        messages=messages,
    )


def _validation_probe(provider: str, key: str) -> tuple[str, dict[str, str]]:
    """(url, headers) for a cheap authenticated GET that 401s on a bad key.

    Header-based auth only. OpenRouter's ``/models`` is public, so its key is
    probed against the authenticated key-info endpoint (``/api/v1/key``)
    instead -- this returns 200 for a valid key (including free-tier keys) and
    401 for a bad one.
    """
    probes: dict[str, tuple[str, dict[str, str]]] = {
        "openai": (
            "https://api.openai.com/v1/models",
            {"Authorization": f"Bearer {key}"},
        ),
        "anthropic": (
            "https://api.anthropic.com/v1/models",
            {"x-api-key": key, "anthropic-version": "2023-06-01"},
        ),
        "google": (
            "https://generativelanguage.googleapis.com/v1beta/models",
            {"x-goog-api-key": key},
        ),
        "groq": (
            "https://api.groq.com/openai/v1/models",
            {"Authorization": f"Bearer {key}"},
        ),
        "mistral": (
            "https://api.mistral.ai/v1/models",
            {"Authorization": f"Bearer {key}"},
        ),
        "openrouter": (
            "https://openrouter.ai/api/v1/key",
            {"Authorization": f"Bearer {key}"},
        ),
    }
    probe = probes.get(provider)
    if probe is None:
        raise GatewayError(f"No validation endpoint for provider={provider}")
    return probe


def _openai_compatible_endpoint(dep: DeploymentSpec) -> tuple[str, str]:
    """Return (api_base, model_id) for OpenAI-compatible chat Completions."""
    model = dep.model
    # Strip litellm-style provider prefixes when present.
    for prefix in (
        "groq/",
        "openrouter/",
        "mistral/",
        "gemini/",
        "openai/",
        "anthropic/",
    ):
        if model.startswith(prefix):
            model = model[len(prefix) :]
            break

    if dep.base_url:
        return dep.base_url.rstrip("/"), model

    bases = {
        "groq": "https://api.groq.com/openai/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "mistral": "https://api.mistral.ai/v1",
        "openai": "https://api.openai.com/v1",
        "google": "https://generativelanguage.googleapis.com/v1beta/openai",
    }
    base = bases.get(dep.provider)
    if not base:
        raise GatewayError(
            f"No OpenAI-compatible base URL for provider={dep.provider}"
        )
    return base, model


def _parse_embeddings(response: Any, *, expected_dims: int) -> list[list[float]]:
    """Extract embedding vectors; truncate or reject wrong dimensionality."""
    data: Any
    if isinstance(response, dict):
        data = response.get("data") or []
    else:
        data = getattr(response, "data", None) or []
    if not data:
        raise GatewayError("Embedding response contained no vectors")

    vectors: list[list[float]] = []
    for item in data:
        if isinstance(item, dict):
            raw = item.get("embedding")
        else:
            raw = getattr(item, "embedding", None)
        if raw is None:
            raise GatewayError("Embedding item missing embedding field")
        vec = [float(x) for x in raw]
        if len(vec) > expected_dims:
            vec = vec[:expected_dims]
        if len(vec) != expected_dims:
            raise GatewayError(
                f"Embedding dims {len(vec)} != expected {expected_dims}"
            )
        vectors.append(vec)
    return vectors


def _parse_completion(response: Any) -> tuple[str, int, int]:
    """Extract (text, tokens_in, tokens_out) from a chat completion response.

    Tolerates dict- and object-shaped responses; raises :class:`GatewayError`
    when no message content can be located instead of passing provider debris
    downstream as if it were model output.
    """
    text: str | None = None
    try:
        if isinstance(response, dict):
            choices = response.get("choices") or []
            if choices:
                message = (choices[0] or {}).get("message") or {}
                content = message.get("content")
                if content is not None:
                    text = str(content)
        else:
            choices = getattr(response, "choices", None)
            if choices:
                message = choices[0].message
                content = getattr(message, "content", None)
                if content is None and hasattr(message, "get"):
                    content = message.get("content")
                if content is not None:
                    text = str(content)
    except Exception:  # noqa: BLE001 — treated as an unparseable response below
        text = None
    if text is None:
        raise GatewayError("Completion response contained no message content")

    tokens_in = 0
    tokens_out = 0
    try:
        if isinstance(response, dict):
            usage = response.get("usage") or {}
            tokens_in = int(usage.get("prompt_tokens") or 0)
            tokens_out = int(usage.get("completion_tokens") or 0)
        else:
            usage = getattr(response, "usage", None)
            if usage is not None:
                tokens_in = int(getattr(usage, "prompt_tokens", 0) or 0)
                tokens_out = int(getattr(usage, "completion_tokens", 0) or 0)
    except Exception:  # noqa: BLE001 — usage is best-effort metadata
        tokens_in = 0
        tokens_out = 0
    return text, tokens_in, tokens_out


def _retry_after_seconds(exc: Exception) -> float | None:
    """Best-effort Retry-After extraction from provider exceptions."""
    for attr in ("retry_after", "retry_after_seconds"):
        val = getattr(exc, attr, None)
        if val is None:
            continue
        try:
            return float(val)
        except (TypeError, ValueError):
            continue

    headers = getattr(exc, "headers", None)
    if headers is None:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None) if response is not None else None
    if headers is not None:
        try:
            raw = headers.get("Retry-After") or headers.get("retry-after")
        except Exception:  # noqa: BLE001
            raw = None
        if raw is not None:
            try:
                return float(raw)
            except (TypeError, ValueError):
                pass

    match = re.search(
        r"retry[- ]after[=:\s]+(\d+(?:\.\d+)?)",
        str(exc),
        re.IGNORECASE,
    )
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            return None
    return None


def _rate_limit_backoff(exc: Exception, retry_number: int) -> float:
    """Sleep for same-dep 429 retry: short Retry-After or full-jitter backoff."""
    ra = _retry_after_seconds(exc)
    if ra is not None and ra <= _RETRY_AFTER_SLEEP_CAP_S:
        return max(0.0, ra)
    expo = min(_BACKOFF_CAP_S, _BACKOFF_BASE_S * (2 ** max(0, retry_number - 1)))
    return random.uniform(0.0, expo)


def _map_litellm_error(exc: Exception) -> tuple[str, int | None]:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    status: int | None = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(exc, "status", None)
    try:
        status_i = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_i = None

    if "timeout" in name or "timeout" in msg:
        return "timeout", status_i
    if status_i == 429 or "rate" in msg or "rate_limit" in name:
        return "rate_limited", status_i or 429
    if status_i in (401, 403) or "auth" in name or "unauthorized" in msg:
        return "auth_failed", status_i
    if status_i == 400 or "invalid" in name or "badrequest" in name:
        return "invalid_request", status_i or 400
    if status_i in (500, 502, 503) or "unavailable" in msg:
        return "unavailable", status_i
    return "unavailable", status_i
