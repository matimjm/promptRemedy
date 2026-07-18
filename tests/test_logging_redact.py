"""Log redaction filter for API-key shapes."""

from __future__ import annotations

import io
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


def test_redacts_github_and_slack_shapes() -> None:
    filt = ApiKeyRedactFilter()
    record = logging.LogRecord(
        name="t",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="ghp_%s and github_pat_%s and xoxb-%s",
        args=("A" * 36, "B" * 24, "1234-abcdefghijkl"),
        exc_info=None,
    )
    assert filt.filter(record) is True
    message = record.getMessage()
    assert "ghp_" not in message
    assert "github_pat_" not in message
    assert "xoxb-" not in message


def test_redacts_through_child_logger_propagation() -> None:
    """The install must cover the propagation path: child logger → root handler.

    Logger-level filters on root never run for propagated records, so this is
    the case a root-only installation silently misses.
    """
    root = logging.getLogger()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(handler)
    try:
        install_api_key_redact_filter()
        child = logging.getLogger("backend.gateway.redact_e2e")
        child.setLevel(logging.INFO)
        child.warning("deployment failed: %s", "sk-" + "a" * 24)
        handler.flush()
        output = stream.getvalue()
    finally:
        root.removeHandler(handler)

    assert "sk-a" not in output
    assert "[REDACTED]" in output


def test_install_idempotent() -> None:
    root = logging.getLogger()
    extra = logging.StreamHandler(io.StringIO())
    root.addHandler(extra)
    try:
        install_api_key_redact_filter()
        install_api_key_redact_filter()
        assert sum(isinstance(f, ApiKeyRedactFilter) for f in root.filters) == 1
        for handler in root.handlers:
            assert (
                sum(isinstance(f, ApiKeyRedactFilter) for f in handler.filters) == 1
            )
    finally:
        root.removeHandler(extra)
