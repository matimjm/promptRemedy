"""Shared fixtures for Wait-Time Optimizer unit tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

# Headless by default so a test run never opens a window on the developer's
# desktop or fails on a machine with no display.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# One QGuiApplication for the whole session, created before any test imports.
#
# Several tests call `QCoreApplication.instance() or QCoreApplication([])`. Qt
# permits exactly one application object per process, and QML needs a *GUI*
# one -- so whichever test ran first used to decide whether a later QML test
# could run at all. Creating the GUI-capable instance here removes that
# ordering dependency: `instance()` now always returns something QML can use,
# and QGuiApplication satisfies every `QCoreApplication` call site.
from PySide6.QtGui import QGuiApplication  # noqa: E402

_QT_APP = QGuiApplication.instance() or QGuiApplication([])

from backend.database import DatabaseManager  # noqa: E402
from backend.question_gen import (  # noqa: E402
    DraftOption,
    DraftQuestion,
    persist_questions,
)
from backend.session_store import (  # noqa: E402
    ensure_project,
    insert_run_session,
    utc_now,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def qt_app() -> QGuiApplication:
    """The process-wide Qt application (see the note above)."""
    return _QT_APP


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture
def db(tmp_path: Path) -> DatabaseManager:
    """Fresh optimizer.db under tmp_path (never the user DB)."""
    manager = DatabaseManager(tmp_path / "optimizer.db")
    manager.initialize_database()
    yield manager
    manager.close()


@pytest.fixture
def project_id(db: DatabaseManager) -> str:
    with db.connection() as conn:
        return ensure_project(conn, str(REPO_ROOT / "fixtures" / "demo-workspace"))


@pytest.fixture
def run_session(db: DatabaseManager, project_id: str) -> tuple[str, str]:
    """Return (run_id, session_id) for a seeded wait session."""
    with db.connection() as conn:
        return insert_run_session(conn, project_id)


def make_codebase_question(
    prompt: str,
    *,
    tag: str = "architecture",
    rule_id: str = "r1",
    origin: str = "derived",
    options: tuple[tuple[str, str], ...] = (
        ("Yes, it may", "yes_it_may"),
        ("No, never", "no_never"),
    ),
) -> DraftQuestion:
    """A validated draft, as the derived lane would produce it."""
    return DraftQuestion(
        prompt=prompt,
        knowledge_tag=tag,
        multi_select=False,
        why_this_matters="",
        options=tuple(DraftOption(label=lbl, answer_tag=t) for lbl, t in options),
        origin=origin,
        weight=0.5 if origin == "derived" else 1.0,
        rule_id=rule_id,
    )


@pytest.fixture
def codebase_questions(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> list[str]:
    """Two persisted, project-scoped codebase questions; returns their ids."""
    _run_id, session_id = run_session
    with db.connection() as conn:
        return persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fingerprint-test",
            drafts=[
                make_codebase_question(
                    "Is backend/ allowed to import from qml/?", rule_id="layer"
                ),
                make_codebase_question(
                    "Is main.py the only supported entrypoint?",
                    tag="run_test",
                    rule_id="entry",
                ),
            ],
            now=utc_now(),
        )
