"""The QML shell's view router, driven through a real UiBridge.

These are behavioural, not visual: the offscreen platform does not run the Qt
Quick scene graph, so nothing here asserts pixels. What it does pin is the rule
the old tabbed shell kept breaking -- *a live question always reaches the
screen* -- plus the phase-to-view mapping the rest of the UI is built on.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from PySide6.QtCore import QObject, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle

from backend.bridge import UiBridge

pytestmark = pytest.mark.qt

REPO_ROOT = Path(__file__).resolve().parents[1]
QML_DIR = REPO_ROOT / "qml"


def _question(question_id: str = "q1", *, options: int = 3) -> dict[str, Any]:
    """A payload shaped exactly like orchestrator._load_question_payload."""
    return {
        "kind": "mcq",
        "item_id": question_id,
        "question_id": question_id,
        "prompt": "Is backend/ allowed to import from qml/ in promptRemedy?",
        "category": "architecture",
        "multi_select": False,
        "why_this_matters": "Decides where new code belongs.",
        "options": [
            {"option_id": f"opt{i}", "label": f"Option {i}", "profile_tag": "t"}
            for i in range(options)
        ],
    }


@pytest.fixture
def shell(qt_app: QGuiApplication) -> tuple[QObject, UiBridge, QGuiApplication]:
    """The real Overlay.qml, loaded against a real bridge."""
    QQuickStyle.setStyle("Remedy")
    QQuickStyle.setFallbackStyle("Basic")

    bridge = UiBridge()
    engine = QQmlApplicationEngine()
    engine.addImportPath(str(QML_DIR))
    engine.rootContext().setContextProperty("bridge", bridge)

    # uiReady() fires from Component.onCompleted and would otherwise read the
    # developer's real Windows Credential Manager.
    with patch("backend.bridge.api_key_statuses", return_value=[]):
        engine.load(QUrl.fromLocalFile(str(QML_DIR / "Overlay.qml")))
        roots = engine.rootObjects()

    assert roots, "Overlay.qml failed to load"
    yield roots[0], bridge, qt_app
    engine.deleteLater()


def _view(root: QObject) -> str:
    return root.property("view")


def test_the_app_uses_its_own_controls_style(shell) -> None:
    """Not the stock Fluent style: that one caps how the app can look."""
    assert QQuickStyle.name() == "Remedy"


def test_phase_selects_the_view(shell) -> None:
    root, bridge, app = shell

    assert root.property("visible") is False, "IDLE must hide to the tray"

    bridge.set_phase("PREPARING")
    app.processEvents()
    assert _view(root) == "prep"
    assert root.property("visible") is True

    bridge.set_phase("WAITING")
    app.processEvents()
    assert _view(root) == "run"

    bridge.set_phase("DONE")
    app.processEvents()
    assert _view(root) == "done"


def test_a_question_outranks_the_run_view(shell) -> None:
    root, bridge, app = shell
    bridge.set_phase("WAITING")
    bridge.present_question(_question())
    app.processEvents()
    assert _view(root) == "question"


def test_a_question_clears_settings_mode(shell) -> None:
    """Regression: a question fired while Settings was open used to be
    stranded there until the orchestrator's 300 s answer timeout."""
    root, bridge, app = shell
    bridge.set_phase("ASKING")
    root.setProperty("settingsMode", True)
    app.processEvents()
    assert _view(root) == "settings"

    bridge.present_question(_question("q2"))
    app.processEvents()

    assert root.property("settingsMode") is False
    assert _view(root) == "question"


def test_a_question_reopens_a_dismissed_card(shell) -> None:
    """Regression: dismissing the card mid-wait used to swallow every
    remaining question, which then timed out one by one."""
    root, bridge, app = shell
    bridge.set_phase("ASKING")
    root.setProperty("userHidden", True)
    app.processEvents()
    assert root.property("visible") is False

    bridge.present_question(_question("q3"))
    app.processEvents()

    assert root.property("userHidden") is False
    assert root.property("visible") is True
    assert _view(root) == "question"


def test_selecting_and_confirming_reports_the_right_option(shell) -> None:
    root, bridge, app = shell
    pushed: list[dict[str, Any]] = []

    class _Port:
        def push_answer(self, session_id: str, answer: dict[str, Any]) -> None:
            pushed.append(answer)

    bridge.bind_answer_port(_Port(), session_id="s1")
    bridge.present_question(_question("q4"))
    app.processEvents()

    view = root.findChild(QObject, "questionView")
    assert view is not None

    view.setProperty("selectedIds", ["opt1"])
    app.processEvents()
    assert view.property("canConfirm") is True

    view.metaObject().invokeMethod(view, "confirm")
    app.processEvents()

    assert pushed == [
        {
            "kind": "mcq",
            "question_id": "q4",
            "option_id": "opt1",
            "option_ids": ["opt1"],
        }
    ]


def test_a_new_question_never_inherits_the_previous_selection(shell) -> None:
    """Stale ids would let Confirm submit another question's option_ids."""
    root, bridge, app = shell
    bridge.present_question(_question("q5"))
    app.processEvents()
    view = root.findChild(QObject, "questionView")
    view.setProperty("selectedIds", ["opt0"])
    app.processEvents()

    bridge.present_question(_question("q6"))
    app.processEvents()

    # A JS array crosses as QJSValue, not as a Python list.
    assert view.property("selectedIds").toVariant() == []
    assert view.property("canConfirm") is False


def test_skip_reports_the_current_question(shell) -> None:
    root, bridge, app = shell
    pushed: list[dict[str, Any]] = []

    class _Port:
        def push_answer(self, session_id: str, answer: dict[str, Any]) -> None:
            pushed.append(answer)

    bridge.bind_answer_port(_Port(), session_id="s1")
    bridge.present_question(_question("q7"))
    app.processEvents()

    view = root.findChild(QObject, "questionView")
    view.metaObject().invokeMethod(view, "skip")
    app.processEvents()

    assert pushed == [{"kind": "skip", "question_id": "q7"}]


def test_prep_status_has_its_own_channel(shell) -> None:
    """prepStatus must survive the phase/run-status churn of the graph stream."""
    root, bridge, app = shell
    bridge.set_phase("PREPARING")
    bridge.push_prep_status("Analysing promptRemedy… 4 ready", 4)
    app.processEvents()

    status = root.findChild(QObject, "statusView")
    assert status is not None
    assert status.property("prepText") == "Analysing promptRemedy… 4 ready"
    assert status.property("questionsReady") == 4

    # The graph rewrites both of these on every streamed chunk.
    bridge.set_phase("WAITING")
    bridge.set_run_status("running")
    app.processEvents()
    assert status.property("prepText") == "Analysing promptRemedy… 4 ready"


def test_tray_availability_is_exposed_to_the_shell(shell) -> None:
    """Drives whether the close button hides to the tray or quits."""
    _root, bridge, app = shell
    assert bridge.trayAvailable is True
    bridge.set_tray_available(False)
    app.processEvents()
    assert bridge.trayAvailable is False
