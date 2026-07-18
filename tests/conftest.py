"""Shared fixtures for Wait-Time Optimizer unit tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from backend.database import DatabaseManager
from backend.session_store import ensure_project, insert_run_session

REPO_ROOT = Path(__file__).resolve().parents[1]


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
