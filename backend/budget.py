"""Spend ceilings: the single writable home of the gateway's budget limits.

The retired slider catalog was the only writer of the profile snapshot's
``budget`` bucket. With sliders gone the leaves had no writer at all, so the
monthly ceiling was pinned at $0 forever and a BYOK key was unreachable. The
limits now live in ``app_settings`` where the Settings tab writes them; the
profile snapshot keeps a mirrored copy for the report and as a fallback for
databases written before this setting existed.

Defaults stay at $0/month: an install that has never been told otherwise is
structurally incapable of spending money (CLAUDE.md zero-cost commitment).

Leaf module by design -- stdlib only. ``backend.gateway`` imports it, and
``backend.session_store``'s generic app_settings accessor is deliberately not
reused here because importing that module drags ``backend.memory`` (and jinja2)
into the gateway's import graph.
"""

from __future__ import annotations

import logging
import math
import sqlite3
from typing import Any

__all__ = [
    "BUDGET_DAILY_TOKENS_K_SETTING",
    "BUDGET_MONTHLY_CEILING_SETTING",
    "DEFAULT_DAILY_TOKEN_BUDGET_K",
    "DEFAULT_MONTHLY_CEILING_USD",
    "MAX_DAILY_TOKENS_K",
    "MAX_MONTHLY_CEILING_USD",
    "BudgetSettingError",
    "budget_bucket",
    "read_limits",
    "read_stored_limits",
    "write_limits",
]

logger = logging.getLogger(__name__)

BUDGET_MONTHLY_CEILING_SETTING = "budget_monthly_ceiling_usd"
BUDGET_DAILY_TOKENS_K_SETTING = "budget_daily_tokens_k"

DEFAULT_MONTHLY_CEILING_USD = 0.0
DEFAULT_DAILY_TOKEN_BUDGET_K = 250.0

# Guard rails for the Settings control: a typo must not authorise real money.
MAX_MONTHLY_CEILING_USD = 1000.0
MAX_DAILY_TOKENS_K = 100_000.0


class BudgetSettingError(Exception):
    """Raised when a proposed ceiling is outside the accepted range."""


def _read_float(conn: sqlite3.Connection, key: str) -> float | None:
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
    except sqlite3.Error:
        logger.exception("Failed reading app_settings key=%s", key)
        return None
    if row is None:
        return None
    try:
        value = float(str(row["value"]).strip())
    except (TypeError, ValueError):
        logger.warning("Ignoring non-numeric app_settings key=%s", key)
        return None
    if not math.isfinite(value) or value < 0.0:
        logger.warning("Ignoring out-of-range app_settings key=%s", key)
        return None
    return value


def read_stored_limits(
    conn: sqlite3.Connection,
) -> tuple[float | None, float | None]:
    """Raw (monthly USD, daily k-tokens) from app_settings; None when unset."""
    return (
        _read_float(conn, BUDGET_MONTHLY_CEILING_SETTING),
        _read_float(conn, BUDGET_DAILY_TOKENS_K_SETTING),
    )


def read_limits(conn: sqlite3.Connection) -> tuple[float, float]:
    """(monthly USD ceiling, daily k-token budget); defaults when unset."""
    monthly, daily_k = read_stored_limits(conn)
    return (
        DEFAULT_MONTHLY_CEILING_USD if monthly is None else monthly,
        DEFAULT_DAILY_TOKEN_BUDGET_K if daily_k is None else daily_k,
    )


def budget_bucket(conn: sqlite3.Connection) -> dict[str, float]:
    """The profile-snapshot ``budget`` bucket, mirrored from app_settings."""
    monthly, daily_k = read_limits(conn)
    return {
        "monthly_cost_ceiling": monthly,
        "daily_token_budget": daily_k,
    }


def _validate(value: Any, *, name: str, maximum: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise BudgetSettingError(f"{name} must be a number") from exc
    if not math.isfinite(number):
        raise BudgetSettingError(f"{name} must be a finite number")
    if number < 0.0:
        raise BudgetSettingError(f"{name} must not be negative")
    if number > maximum:
        raise BudgetSettingError(f"{name} must not exceed {maximum:g}")
    return number


def write_limits(
    conn: sqlite3.Connection,
    *,
    monthly_usd: Any,
    daily_tokens_k: Any,
) -> tuple[float, float]:
    """Validate and persist both ceilings; return the stored pair."""
    monthly = _validate(
        monthly_usd,
        name="Monthly ceiling (USD)",
        maximum=MAX_MONTHLY_CEILING_USD,
    )
    daily_k = _validate(
        daily_tokens_k,
        name="Daily token budget (k)",
        maximum=MAX_DAILY_TOKENS_K,
    )
    conn.executemany(
        """
        INSERT INTO app_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (
            (BUDGET_MONTHLY_CEILING_SETTING, f"{monthly:.6f}"),
            (BUDGET_DAILY_TOKENS_K_SETTING, f"{daily_k:.6f}"),
        ),
    )
    logger.info(
        "Budget limits set monthly_usd=%.2f daily_tokens_k=%.0f",
        monthly,
        daily_k,
    )
    return monthly, daily_k
