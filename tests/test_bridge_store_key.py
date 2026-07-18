"""UiBridge storeApiKey must refresh apiKeyStatuses on the GUI thread."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QCoreApplication

from backend.bridge import UiBridge


def test_store_api_key_refreshes_statuses_on_gui_thread() -> None:
    app = QCoreApplication.instance() or QCoreApplication([])
    del app
    main_id = threading.get_ident()

    bridge = UiBridge()
    creds = MagicMock()
    bridge.bind_credentials(creds)

    refresh_threads: list[int] = []
    real_refresh = bridge.refreshApiKeyStatuses

    def tracking_refresh() -> None:
        refresh_threads.append(threading.get_ident())
        with patch("backend.bridge.api_key_statuses", return_value=[]):
            real_refresh()

    bridge.refreshApiKeyStatuses = tracking_refresh  # type: ignore[method-assign]

    with patch("backend.bridge.store_api_key") as store_mock:
        bridge.storeApiKey("openai", "sk-test-key-abcdefghijklmnop")

        deadline = time.time() + 5.0
        while time.time() < deadline:
            with bridge._store_lock:
                if "openai" not in bridge._stores_in_flight:
                    break
            time.sleep(0.01)
        else:
            raise AssertionError("storeApiKey worker did not finish")

        store_mock.assert_called_once()
        creds.validate_api_key.assert_called_once()
        creds.clear_auth_block.assert_called_once_with("openai")

        # keyStored → _on_key_stored is queued onto the GUI thread.
        for _ in range(100):
            QCoreApplication.processEvents()
            if refresh_threads:
                break
            time.sleep(0.01)

    assert refresh_threads == [main_id]
