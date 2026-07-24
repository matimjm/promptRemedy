"""Post-session codebase brief for the Wait-Time Optimizer.

Regenerates a single Markdown file (``CODEBASE.md`` at the repo root) from the
confirmed codebase facts in ``project_knowledge``. It is a *view* of the
database, not a log: every session rewrites the whole file from the active
facts, so it never grows a per-session diary and never duplicates knowledge.

Nothing about routing, budgets, providers, gateways, digests or session
identity is ever written here -- those live in Settings and the database. The
brief carries only codebase knowledge, so it is safe to commit as context for
an LLM working on this repository.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .database import DatabaseManager

__all__ = [
    "ReportGenerator",
    "ReportPaths",
    "ReporterError",
]

logger = logging.getLogger(__name__)

_REPORT_FILENAME = "CODEBASE.md"

# Human section titles per knowledge_tag. This order is the order sections
# appear in the brief; a tag with no active facts is omitted entirely.
_TAG_TITLES: tuple[tuple[str, str], ...] = (
    ("architecture", "Architecture"),
    ("conventions", "Conventions"),
    ("run_test", "Build & test"),
    ("ownership", "Ownership & policy"),
    ("risk", "Risk & review"),
    ("domain", "Domain vocabulary"),
    ("constraints", "Constraints"),
)
_KNOWN_TAGS = frozenset(tag for tag, _ in _TAG_TITLES)


class ReporterError(Exception):
    """Raised when brief regeneration fails."""


@dataclass(frozen=True)
class ReportPaths:
    """Filesystem artifact produced by :meth:`ReportGenerator.generate`."""

    md_path: Path


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class ReportGenerator:
    """Regenerate the codebase brief from active ``project_knowledge``."""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        repo_root: Path,
        report_md: Path | None = None,
    ) -> None:
        self._db = db
        self._repo_root = Path(repo_root).resolve()
        self._report_md = (
            Path(report_md).resolve()
            if report_md is not None
            else self._repo_root / _REPORT_FILENAME
        )
        self._md_lock = threading.Lock()

    @property
    def report_md(self) -> Path:
        return self._report_md

    def _resolve_project_id(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str | None,
        session_id: str | None,
    ) -> str:
        """Map a run or session to its project (the brief is per-project)."""
        if session_id is not None:
            row = conn.execute(
                """
                SELECT lr.project_id AS project_id
                FROM wait_sessions ws
                JOIN llm_runs lr ON lr.run_id = ws.run_id
                WHERE ws.session_id = ?
                """,
                (session_id,),
            ).fetchone()
        elif run_id is not None:
            row = conn.execute(
                "SELECT project_id FROM llm_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        else:
            raise ReporterError("Provide run_id and/or session_id")
        if row is None:
            key = f"session_id={session_id}" if session_id else f"run_id={run_id}"
            raise ReporterError(f"No project found for {key}")
        return str(row["project_id"])

    def render_brief(self, project_id: str) -> str:
        """Build the whole Markdown brief from this project's active facts."""
        with self._db.connection() as conn:
            project = conn.execute(
                "SELECT name FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT knowledge_tag, question_text, answer_label, confidence
                FROM project_knowledge
                WHERE project_id = ? AND status = 'active'
                ORDER BY knowledge_tag ASC, confidence DESC, last_confirmed DESC
                """,
                (project_id,),
            ).fetchall()

        name = str(project["name"]) if project is not None else project_id
        by_tag: dict[str, list[tuple[str, str, float]]] = {}
        for row in rows:
            by_tag.setdefault(str(row["knowledge_tag"]), []).append(
                (
                    str(row["question_text"]),
                    str(row["answer_label"]),
                    float(row["confidence"]),
                )
            )

        lines: list[str] = [
            f"# {name} — Codebase brief",
            "",
            "_Auto-generated from wait-session answers. The source of truth is the "
            "project's knowledge store; edits here are overwritten. Only confirmed "
            "facts appear._",
            "",
        ]

        def _emit(tag: str, title: str) -> None:
            lines.append(f"## {title}")
            lines.append("")
            for question, answer, confidence in by_tag[tag]:
                lines.append(
                    f"- {question} → **{answer}** _(confidence {confidence:.2f})_"
                )
            lines.append("")

        wrote_any = False
        for tag, title in _TAG_TITLES:
            if by_tag.get(tag):
                wrote_any = True
                _emit(tag, title)
        # Any tag outside the known set still surfaces, so a future knowledge_tag
        # is never silently dropped from the brief.
        for tag in sorted(set(by_tag) - _KNOWN_TAGS):
            wrote_any = True
            _emit(tag, tag)

        if not wrote_any:
            lines.append(
                "_No codebase facts confirmed yet. Answer a wait session to "
                "populate this._"
            )
            lines.append("")

        lines.append(f"_Generated {_utc_now()}._")
        lines.append("")
        return "\n".join(lines)

    def write_brief(self, text: str) -> None:
        """Atomically replace the brief file (thread-safe)."""
        with self._md_lock:
            self._report_md.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._report_md.with_name(self._report_md.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self._report_md)

    def generate(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        note: str = "",
    ) -> ReportPaths:
        """Regenerate the brief for one project and return its path.

        ``note`` is accepted for call-site compatibility but not written: the
        brief is a knowledge view, not a session log, so there is no per-session
        prose to record.
        """
        if project_id is None:
            with self._db.connection() as conn:
                project_id = self._resolve_project_id(
                    conn, run_id=run_id, session_id=session_id
                )
        self.write_brief(self.render_brief(project_id))
        return ReportPaths(md_path=self._report_md)

    def schedule(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        note: str = "",
    ) -> None:
        """Fire-and-forget brief regeneration on a daemon thread."""

        def _worker() -> None:
            try:
                paths = self.generate(
                    run_id=run_id, session_id=session_id, note=note
                )
                logger.info("Codebase brief regenerated md=%s", paths.md_path)
            except Exception:  # noqa: BLE001 -- never raise into the graph
                logger.exception(
                    "Brief regeneration failed run_id=%s session_id=%s",
                    run_id,
                    session_id,
                )

        thread = threading.Thread(
            target=_worker,
            name="codebase-brief",
            daemon=True,
        )
        thread.start()
