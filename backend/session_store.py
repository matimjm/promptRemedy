"""Pure SQLite helpers for projects, runs, and question queues.

Kept free of PySide6 so unit tests can import without a GUI process.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .memory import uuid7

__all__ = [
    "build_question_queue",
    "ensure_project",
    "insert_optimizer_run",
    "insert_run_session",
    "load_slider_catalog",
    "project_id_for_workspace",
    "utc_now",
]

logger = logging.getLogger(__name__)


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def project_id_for_workspace(workspace: str) -> str:
    resolved = str(Path(workspace).resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return f"ws_{digest}"


def load_slider_catalog(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Active slider definitions as QML catalog rows."""
    rows = conn.execute(
        """
        SELECT slider_key, label, min_value, max_value, step, unit,
               default_value, category
        FROM slider_definitions
        WHERE active = 1
        ORDER BY category ASC, slider_key ASC
        """
    ).fetchall()
    return [
        {
            "sliderKey": str(r["slider_key"]),
            "label": str(r["label"]),
            "min": float(r["min_value"]),
            "max": float(r["max_value"]),
            "step": float(r["step"]),
            "unit": r["unit"] or "",
            "default": float(r["default_value"]),
            "category": str(r["category"]),
        }
        for r in rows
    ]


def build_question_queue(conn: sqlite3.Connection) -> list[str]:
    """Seeded catalog order: all active sliders, then MCQs by weight DESC."""
    sliders = conn.execute(
        """
        SELECT slider_key FROM slider_definitions
        WHERE active = 1
        ORDER BY category ASC, slider_key ASC
        """
    ).fetchall()
    mcqs = conn.execute(
        """
        SELECT question_id FROM mcq_questions
        WHERE active = 1
        ORDER BY weight DESC, question_id ASC
        """
    ).fetchall()
    return [str(r["slider_key"]) for r in sliders] + [
        str(r["question_id"]) for r in mcqs
    ]


def ensure_project(conn: sqlite3.Connection, workspace: str) -> str:
    """Insert or reuse a project keyed by workspace path hash."""
    project_id = project_id_for_workspace(workspace)
    name = Path(workspace).resolve().name or project_id
    existing = conn.execute(
        "SELECT project_id FROM projects WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO projects (project_id, name) VALUES (?, ?)",
            (project_id, name),
        )
        logger.info("Created project_id=%s name=%s", project_id, name)
    return project_id


def insert_run_session(
    conn: sqlite3.Connection, project_id: str
) -> tuple[str, str]:
    """Insert llm_runs + wait_sessions; return (run_id, session_id)."""
    run_id = uuid7()
    session_id = uuid7()
    started = utc_now()
    conn.execute(
        """
        INSERT INTO llm_runs (
            run_id, project_id, provider, model, prompt_hash,
            status, started_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            project_id,
            "external:cursor",
            "cursor-wait",
            "lifecycle-stub",
            "running",
            started,
        ),
    )
    conn.execute(
        """
        INSERT INTO wait_sessions (
            session_id, run_id, phase, started_at
        ) VALUES (?, ?, ?, ?)
        """,
        (session_id, run_id, "WAITING", started),
    )
    return run_id, session_id


def insert_optimizer_run(
    conn: sqlite3.Connection, project_id: str, prompt_hash: str
) -> str:
    """Insert an optimizer-owned llm_runs row; return run_id."""
    run_id = uuid7()
    started = utc_now()
    conn.execute(
        """
        INSERT INTO llm_runs (
            run_id, project_id, provider, model, prompt_hash,
            status, started_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            project_id,
            "test-free",
            "pending",
            prompt_hash,
            "running",
            started,
        ),
    )
    return run_id
