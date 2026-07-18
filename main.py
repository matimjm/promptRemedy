"""Wait-Time Optimizer -- application entrypoint (PySide6 + QML overlay)."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

# Repo root on sys.path for `backend` package imports.
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from backend.bridge import UiBridge  # noqa: E402
from backend.logging_redact import install_api_key_redact_filter  # noqa: E402
from backend.providers import DEFAULT_PROFILE  # noqa: E402
from backend.session import SessionController  # noqa: E402
from backend.trigger import (  # noqa: E402
    TriggerConfig,
    TriggerDetector,
    default_cursor_storage,
)

logger = logging.getLogger(__name__)

# DWM constants (Windows 11 Mica / acrylic transient backdrop)
_DWMWA_SYSTEMBACKDROP_TYPE = 38
_DWMSBT_TRANSIENTWINDOW = 3


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Wait-Time Optimizer")
    parser.add_argument(
        "--provider-profile",
        default=None,
        help=(
            f"Active providers.toml profile (overrides app_settings; "
            f"default resolve: settings → {DEFAULT_PROFILE})"
        ),
    )
    args, unknown = parser.parse_known_args(argv)
    # Leave remaining flags for Qt.
    if unknown:
        sys.argv = [sys.argv[0], *unknown]
    return args


def _apply_style() -> None:
    """Prefer FluentWinUI3 with Material as the resolution fallback.

    ``setStyle`` never raises for unknown styles, so a try/except is dead
    code -- ``setFallbackStyle`` is the mechanism Qt actually consults when
    the primary style is missing a control (or missing entirely).
    """
    QQuickStyle.setStyle("FluentWinUI3")
    QQuickStyle.setFallbackStyle("Material")
    logger.info("QQuickStyle=FluentWinUI3 (fallback=Material)")


def apply_mica_backdrop(win_id: int) -> bool:
    """Enable DWMSBT_TRANSIENTWINDOW on a frameless HWND. Returns True on success."""
    if os.name != "nt" or not win_id:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        dwmapi = ctypes.WinDLL("dwmapi")
        value = wintypes.DWORD(_DWMSBT_TRANSIENTWINDOW)
        result = dwmapi.DwmSetWindowAttribute(
            wintypes.HWND(int(win_id)),
            wintypes.DWORD(_DWMWA_SYSTEMBACKDROP_TYPE),
            ctypes.byref(value),
            ctypes.sizeof(value),
        )
        if result != 0:
            logger.warning("DwmSetWindowAttribute failed HRESULT=%s", result)
            return False
        logger.info("Mica/transient backdrop applied hwnd=%s", win_id)
        return True
    except Exception:  # noqa: BLE001
        logger.exception("Mica backdrop unavailable")
        return False


def main() -> int:
    args = _parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Must run after basicConfig so the filter lands on the root handler --
    # propagated records from backend.* loggers bypass root-logger filters.
    install_api_key_redact_filter()
    _apply_style()

    app = QGuiApplication(sys.argv)
    app.setApplicationName("Wait-Time Optimizer")
    app.setOrganizationName("WaitTimeOptimizer")

    bridge = UiBridge()
    controller = SessionController(
        bridge=bridge,
        repo_root=_ROOT,
        parent=app,
        provider_profile=args.provider_profile,
    )
    controller.bootstrap()

    trigger_config = TriggerConfig(
        workspace_roots=(_ROOT,),
        cursor_storage=default_cursor_storage(),
    )
    detector = TriggerDetector(trigger_config, parent=app)
    detector.waitStarted.connect(
        controller.on_wait_started, Qt.ConnectionType.QueuedConnection
    )
    detector.waitEnded.connect(
        controller.on_wait_ended, Qt.ConnectionType.QueuedConnection
    )

    def _shutdown() -> None:
        logger.info("Shutting down trigger and session controller")
        try:
            detector.stop()
        except Exception:  # noqa: BLE001
            logger.exception("TriggerDetector.stop failed")
        try:
            controller.shutdown()
        except Exception:  # noqa: BLE001
            logger.exception("SessionController.shutdown failed")

    app.aboutToQuit.connect(_shutdown)

    qml_dir = _ROOT / "qml"
    engine = QQmlApplicationEngine()
    engine.addImportPath(str(qml_dir))
    engine.rootContext().setContextProperty("bridge", bridge)

    overlay = qml_dir / "Overlay.qml"
    engine.load(QUrl.fromLocalFile(str(overlay)))
    if not engine.rootObjects():
        logger.error("Failed to load %s", overlay)
        _shutdown()
        return 1

    root = engine.rootObjects()[0]
    try:
        wid = int(root.winId())  # type: ignore[attr-defined]
        apply_mica_backdrop(wid)
    except Exception:  # noqa: BLE001
        logger.exception("Could not apply Mica to root window")

    detector.start()
    bridge.uiReady()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
