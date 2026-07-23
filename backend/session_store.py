"""Pure SQLite helpers for projects, runs, and question queues.

Kept free of PySide6 so unit tests can import without a GUI process.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .memory import knowledge_reconfirm_cutoff, uuid7

__all__ = [
    "MAX_SESSION_QUESTIONS",
    "build_question_queue",
    "ensure_project",
    "insert_optimizer_run",
    "insert_run_session",
    "log_question_offered",
    "project_id_for_workspace",
    "read_app_setting",
    "set_question_outcome",
    "utc_now",
    "write_app_setting",
]

MAX_SESSION_QUESTIONS = 6

logger = logging.getLogger(__name__)


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def read_app_setting(
    conn: sqlite3.Connection, key: str, default: str = ""
) -> str:
    """One ``app_settings`` value, or ``default`` when the row is absent.

    ``backend.budget`` keeps its own numeric reader rather than calling this: it
    must stay a stdlib-only leaf so ``gateway -> budget`` does not drag this
    module's ``memory`` import into the gateway.
    """
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?", (key,)
    ).fetchone()
    return default if row is None else str(row["value"])


def write_app_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert one ``app_settings`` value."""
    conn.execute(
        """
        INSERT INTO app_settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(key), str(value)),
    )


def project_id_for_workspace(workspace: str) -> str:
    resolved = str(Path(workspace).resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    return f"ws_{digest}"


def build_question_queue(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    session_id: str,
    limit: int = MAX_SESSION_QUESTIONS,
    now: str | None = None,
) -> list[str]:
    """Unasked questions for this workspace, model-written ones first.

    Three exclusions make the queue safe to rebuild mid-session (the prep
    thread keeps adding rows): legacy preference seeds carry ``project_id IS
    NULL`` and can never match; anything already offered this session is in
    ``session_question_log``; anything answered for the project inside the last
    ``KNOWLEDGE_RECONFIRM_DAYS`` days is in ``project_knowledge``.

    ``mcq_questions.session_id`` is deliberately NOT filtered on. It is
    provenance -- which session's prep thread wrote the row -- and matching on
    it dropped every model-written question the moment its session ended, so a
    repo's best questions were generated once and never asked again.

    The knowledge exclusion is a window, not a tombstone. There is no UI to
    correct a fact, so a fact that has not been re-confirmed in a month and a
    half is exactly the one most likely to have rotted (a renamed directory, a
    replaced runner) -- the question comes back and the answer either
    re-confirms it or supersedes it. Rows already marked ``stale`` by decay, and
    rows a later answer superseded, suppress nothing at all: the moment a fact
    leaves prompt assembly it is askable again.

    ``now`` pins the clock (tests, replay); it defaults to the wall clock.
    """
    asked = conn.execute(
        "SELECT COUNT(*) AS n FROM session_question_log WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    remaining = max(0, int(limit) - int(asked["n"] if asked else 0))
    if remaining == 0:
        return []

    cutoff = knowledge_reconfirm_cutoff(now)
    rows = conn.execute(
        """
        SELECT question_id FROM mcq_questions
        WHERE active = 1
          AND project_id = ?
          AND question_id NOT IN (
              SELECT question_id FROM session_question_log WHERE session_id = ?
          )
          AND question_id NOT IN (
              SELECT question_id FROM project_knowledge
              WHERE project_id = ?
                AND status IN ('active', 'unknown')
                AND last_confirmed > ?
          )
        ORDER BY CASE origin
                     WHEN 'generated' THEN 0
                     WHEN 'derived' THEN 1
                     ELSE 2
                 END,
                 weight DESC, created_at ASC, question_id ASC
        LIMIT ?
        """,
        (project_id, session_id, project_id, cutoff, remaining),
    ).fetchall()
    return [str(r["question_id"]) for r in rows]


def log_question_offered(
    conn: sqlite3.Connection, session_id: str, question_id: str, position: int
) -> None:
    """Record that a question was put in front of the user."""
    conn.execute(
        """
        INSERT OR IGNORE INTO session_question_log (
            session_id, question_id, position, offered_at
        ) VALUES (?, ?, ?, ?)
        """,
        (session_id, question_id, position, utc_now()),
    )


def set_question_outcome(
    conn: sqlite3.Connection, session_id: str, question_id: str, outcome: str
) -> None:
    """Close out an offered question ('answered' | 'skipped' | 'timeout')."""
    conn.execute(
        """
        UPDATE session_question_log SET outcome = ?
        WHERE session_id = ? AND question_id = ?
        """,
        (outcome, session_id, question_id),
    )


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
