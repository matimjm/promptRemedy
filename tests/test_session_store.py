"""session_store pure SQL helpers."""

from __future__ import annotations

from pathlib import Path

from backend.database import DatabaseManager
from backend.session_store import (
    build_question_queue,
    ensure_project,
    insert_optimizer_run,
    insert_run_session,
    load_slider_catalog,
    project_id_for_workspace,
)


def test_ensure_project_stable_id(db: DatabaseManager, tmp_path: Path) -> None:
    workspace = tmp_path / "my-project"
    workspace.mkdir()
    with db.connection() as conn:
        a = ensure_project(conn, str(workspace))
        b = ensure_project(conn, str(workspace))
        assert a == b
        assert a == project_id_for_workspace(str(workspace))
        row = conn.execute(
            "SELECT name FROM projects WHERE project_id = ?", (a,)
        ).fetchone()
        assert row["name"] == "my-project"


def test_insert_run_session_rows(db: DatabaseManager, project_id: str) -> None:
    with db.connection() as conn:
        run_id, session_id = insert_run_session(conn, project_id)
        run = conn.execute(
            "SELECT status, provider FROM llm_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        session = conn.execute(
            "SELECT phase, run_id FROM wait_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    assert run["status"] == "running"
    assert run["provider"] == "external:cursor"
    assert session["phase"] == "WAITING"
    assert session["run_id"] == run_id


def test_insert_optimizer_run(db: DatabaseManager, project_id: str) -> None:
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "abc123")
        row = conn.execute(
            "SELECT provider, prompt_hash, model FROM llm_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    assert row["provider"] == "test-free"
    assert row["prompt_hash"] == "abc123"
    assert row["model"] == "pending"


def test_build_question_queue_and_catalog(db: DatabaseManager) -> None:
    with db.connection() as conn:
        queue = build_question_queue(conn)
        catalog = load_slider_catalog(conn)
    assert len(catalog) == 6
    assert len(queue) == 10  # 6 sliders + 4 MCQs
    assert all("sliderKey" in row for row in catalog)
    assert queue[0] in {r["sliderKey"] for r in catalog}
