"""Log redaction filter for API-key shapes."""

from __future__ import annotations

import logging

from backend.logging_redact import ApiKeyRedactFilter, install_api_key_redact_filter


def test_redacts_sk_and_aiza_prefixes() -> None:
    filt = ApiKeyRedactFilter()
    record = logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="key sk-abcdefghijklmnopqrstuvwxyz01 and AIzaSyAbCdEfGhIjKlMnOpQrStUvWxYz012345",
        args=(),
        exc_info=None,
    )
    assert filt.filter(record) is True
    assert "sk-" not in record.getMessage()
    assert "AIza" not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()


def test_install_idempotent() -> None:
    install_api_key_redact_filter()
    install_api_key_redact_filter()
    root = logging.getLogger()
    assert sum(isinstance(f, ApiKeyRedactFilter) for f in root.filters) == 1
