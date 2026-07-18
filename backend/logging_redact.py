"""Root-logger filter that redacts common API-key shapes from log records."""

from __future__ import annotations

import logging
import re

__all__ = ["ApiKeyRedactFilter", "install_api_key_redact_filter"]

# sk-… (OpenAI/Anthropic-ish), AIza… (Google), long base64-ish runs.
_KEY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b"),
    re.compile(r"\b(?:eyJ|ya29\.)[A-Za-z0-9_\-\.]{20,}\b"),
    re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}\b"),
)

_REDACTED = "[REDACTED]"


class ApiKeyRedactFilter(logging.Filter):
    """Replace known key shapes in ``record.getMessage()`` args and msg."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = _redact(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {
                        k: _redact(v) if isinstance(v, str) else v
                        for k, v in record.args.items()
                    }
                elif isinstance(record.args, tuple):
                    record.args = tuple(
                        _redact(a) if isinstance(a, str) else a for a in record.args
                    )
        except Exception:  # noqa: BLE001 — never break logging
            return True
        return True


def _redact(text: str) -> str:
    out = text
    for pattern in _KEY_PATTERNS:
        out = pattern.sub(_REDACTED, out)
    return out


def install_api_key_redact_filter() -> None:
    """Attach the redact filter to the root logger (idempotent)."""
    root = logging.getLogger()
    for existing in root.filters:
        if isinstance(existing, ApiKeyRedactFilter):
            return
    root.addFilter(ApiKeyRedactFilter())
