"""Redact common API-key shapes from log output.

Python logger-level filters do **not** run for records propagated from child
loggers -- ``logging.Logger.propagate`` hands records straight to ancestor
*handlers*, skipping ancestor loggers' filters entirely. Attaching only to the
root logger therefore misses every ``backend.*`` module logger. The installer
below attaches the filter to the root logger (covers direct root logging) and
to every root handler (covers the propagation path every module logger uses).
"""

from __future__ import annotations

import logging
import re

__all__ = ["ApiKeyRedactFilter", "install_api_key_redact_filter"]

# sk-… (OpenAI/Anthropic-ish), AIza… (Google), gh*/github_pat (GitHub),
# xox… (Slack), JWT/OAuth bearer shapes, long base64-ish runs.
_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b"),
    re.compile(r"\b(?:eyJ|ya29\.)[A-Za-z0-9_\-\.]{20,}\b"),
    re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
)

_REDACTED = "[REDACTED]"


class ApiKeyRedactFilter(logging.Filter):
    """Redact key shapes from the *composed* message and cached exc text.

    Redacting ``msg`` and ``args`` separately would miss a secret whose prefix
    sits in the format string and whose body arrives as an argument, so the
    filter composes first. ``args`` is cleared only when something was actually
    redacted; clean records keep their structure for downstream formatters.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            composed = record.getMessage()
            redacted = _redact(composed)
            if redacted != composed:
                record.msg = redacted
                record.args = None
            if isinstance(getattr(record, "exc_text", None), str):
                record.exc_text = _redact(record.exc_text)
        except Exception:  # noqa: BLE001 — never break logging
            return True
        return True


def _redact(text: str) -> str:
    out = text
    for pattern in _KEY_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    return out


def install_api_key_redact_filter() -> None:
    """Attach the redact filter to the root logger and its handlers (idempotent).

    Call after logging handlers exist (e.g. after ``logging.basicConfig``);
    handlers added later must be covered by calling this again.
    """
    root = logging.getLogger()
    if not any(isinstance(f, ApiKeyRedactFilter) for f in root.filters):
        root.addFilter(ApiKeyRedactFilter())
    for handler in root.handlers:
        if not any(isinstance(f, ApiKeyRedactFilter) for f in handler.filters):
            handler.addFilter(ApiKeyRedactFilter())
