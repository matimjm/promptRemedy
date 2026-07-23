"""Wait-Time Optimizer -- application entrypoint (PySide6 + QML overlay).

Runs as a tray-resident background utility: the overlay stays hidden while idle
and pops to screen center only during a detected model wait (or when summoned
from the tray). ``QApplication`` (not ``QGuiApplication``) is required so the
system-tray icon and menu are available.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from PySide6.QtCore import QUrl, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPixmap
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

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

# Accent motif reused from qml/AppTheme/Theme.qml so the tray icon matches.
_ACCENT = "#5AC8E8"
_INK_ON_ACCENT = "#06232E"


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
    """Use the app's own Qt Quick Controls style, ``qml/Remedy``.

    The stock FluentWinUI3 style is image-asset driven and documented by Qt as
    incomplete, which capped how the app could look; ``Remedy`` re-implements
    the handful of controls this UI uses against ``QtQuick.Templates``. It is
    resolved from the QML import path added to the engine below -- no
    ``QT_QUICK_CONTROLS_STYLE_PATH`` needed.

    Dropping the Fluent plugin also measurably shortens startup: loading the
    shell took a median 587 ms under FluentWinUI3 against 404 ms under Remedy
    (three alternating runs each, same machine).

    ``setStyle`` never raises for unknown styles, so a try/except is dead
    code -- ``setFallbackStyle`` is the mechanism Qt actually consults when
    the primary style is missing a control (or missing entirely).
    """
    QQuickStyle.setStyle("Remedy")
    QQuickStyle.setFallbackStyle("Basic")
    logger.info("QQuickStyle=Remedy (fallback=Basic)")


def _tray_icon() -> QIcon:
    """Draw the accent 'ring' motif into a QIcon (no asset file needed)."""
    pix = QPixmap(64, 64)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    try:
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(QColor(_ACCENT)))
        painter.drawEllipse(8, 8, 48, 48)
        painter.setBrush(QBrush(QColor(_INK_ON_ACCENT)))
        painter.drawEllipse(24, 24, 16, 16)
    finally:
        painter.end()
    return QIcon(pix)


def _raise_window(root: object) -> None:
    """Bring the overlay window to the foreground (best effort)."""
    try:
        root.requestActivate()  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        logger.debug("requestActivate unavailable on root window")


def _build_tray(
    app: QApplication,
    bridge: UiBridge,
    root: object,
) -> QSystemTrayIcon:
    """System-tray icon + menu: open/settings, start/end session, quit."""
    tray = QSystemTrayIcon(_tray_icon(), app)
    tray.setToolTip("Wait-Time Optimizer")

    menu = QMenu()
    act_open = menu.addAction("Open / Settings")
    act_start = menu.addAction("Start session")
    act_end = menu.addAction("End session")
    menu.addSeparator()
    act_quit = menu.addAction("Quit")
    tray.setContextMenu(menu)

    def _open_settings() -> None:
        bridge.request_show("settings")
        _raise_window(root)

    def _on_activated(reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            _open_settings()

    act_open.triggered.connect(_open_settings)
    act_start.triggered.connect(bridge.startWaitSession)
    act_end.triggered.connect(bridge.endWaitSession)
    act_quit.triggered.connect(app.quit)
    tray.activated.connect(_on_activated)
    tray.show()
    return tray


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

    app = QApplication(sys.argv)
    app.setApplicationName("Wait-Time Optimizer")
    app.setOrganizationName("WaitTimeOptimizer")
    # Tray-resident: the overlay hides to the tray while idle, so hiding the
    # only window must NOT quit the process. Quit happens from the tray menu.
    app.setQuitOnLastWindowClosed(False)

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

    # Tell the overlay whether a tray exists. Without one, the ✕ button quits
    # the app instead of hiding to a (non-existent) tray -- otherwise there is
    # no UI path to close the process.
    tray_available = QSystemTrayIcon.isSystemTrayAvailable()
    bridge.set_tray_available(tray_available)

    if tray_available:
        tray = _build_tray(app, bridge, root)
        app._tray = tray  # type: ignore[attr-defined] — keep a strong ref alive
    else:
        logger.warning(
            "System tray unavailable; summoning the overlay for settings "
            "(the close button now quits the app)"
        )
        bridge.request_show("settings")

    detector.start()
    bridge.uiReady()
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
