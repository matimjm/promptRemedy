"""Manual start/end wait-session bridge slots."""

from __future__ import annotations

from unittest.mock import MagicMock

from PySide6.QtCore import QCoreApplication

from backend.bridge import UiBridge


def test_start_and_end_wait_session_slots() -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app  # keep process-wide app alive for Property/Signal

    bridge = UiBridge()
    port = MagicMock()
    bridge.bind_session(port, workspace=r"C:\demo\workspace")

    bridge.startWaitSession()
    port.on_wait_started.assert_called_once_with(r"C:\demo\workspace")

    bridge.endWaitSession()
    port.on_wait_ended.assert_called_once_with("")


def test_start_without_port_is_safe() -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app
    bridge = UiBridge()
    bridge.startWaitSession()  # no raise
    bridge.endWaitSession()
