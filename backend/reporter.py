"""Post-run session reporting for the Wait-Time Optimizer.

Extracts session history from SQLite and appends one entry to a single, rolling
Markdown file (``session_reports.md`` at the repo root). No Typst, no PDF -- a
plain, human-readable log the user can open in any editor.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from .database import DatabaseManager

__all__ = [
    "GatewayAttemptRow",
    "ReportGenerator",
    "ReportPaths",
    "ReporterError",
    "SessionReportData",
    "SnapshotSummary",
]

logger = logging.getLogger(__name__)

_REPORT_FILENAME = "session_reports.md"
_REPORT_TITLE = "# Wait-Time Optimizer — Session Reports"
_REPORT_INTRO = (
    "_A single running log of wait-session outcomes. "
    "Newest entries at the bottom._"
)
_RECENT_SNAPSHOTS = 8


class ReporterError(Exception):
    """Raised when report extraction or generation fails."""


class GatewayAttemptRow(TypedDict):
    attempt_id: int
    deployment_id: str
    fallback_index: int
    outcome: str
    http_status: int | None
    latency_ms: int | None
    tokens_in: int
    tokens_out: int
    cost_usd: float
    attempted_at: str


class SnapshotSummary(TypedDict):
    version: int
    created_at: str
    profile: dict[str, Any]


class SessionReportData(TypedDict):
    session_id: str
    project_id: str
    run_id: str
    generated_at: str
    profile_version: int
    profile: dict[str, Any]
    recent_snapshots: list[SnapshotSummary]
    summary_text: str
    digest: dict[str, Any]
    token_estimate: int
    attempts: list[GatewayAttemptRow]
    provider: str | None
    model: str | None
    run_status: str | None
    budget_ceilings: dict[str, Any]
    provider_config: dict[str, Any]
    questions_asked: list[dict[str, Any]]
    knowledge: list[dict[str, Any]]
    # Why the session produced no questions, when it produced none. Not in the
    # database: it comes from WaitSessionState["error"] via finalize_session.
    note: str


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


def _md_cell(value: Any) -> str:
    """Stringify a value for a Markdown table cell (pipes/newlines neutralized)."""
    text = "—" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ").strip() or "—"


class ReportGenerator:
    """Append Markdown session reports built from database snapshots."""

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

    def extract(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        note: str = "",
    ) -> SessionReportData:
        """Load snapshot, digest, and gateway rows for a run or session.

        ``note`` is caller-supplied context that has no database home -- today,
        the reason a session offered no questions.
        """
        if run_id is None and session_id is None:
            raise ReporterError("Provide run_id and/or session_id")

        with self._db.connection() as conn:
            # Prefer session_id when both are supplied (finalize passes both).
            if session_id is not None:
                identity = conn.execute(
                    """
                    SELECT ws.session_id, ws.run_id, lr.project_id,
                           lr.provider, lr.model, lr.status
                    FROM wait_sessions ws
                    JOIN llm_runs lr ON lr.run_id = ws.run_id
                    WHERE ws.session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
            else:
                identity = conn.execute(
                    """
                    SELECT ws.session_id, ws.run_id, lr.project_id,
                           lr.provider, lr.model, lr.status
                    FROM wait_sessions ws
                    JOIN llm_runs lr ON lr.run_id = ws.run_id
                    WHERE ws.run_id = ?
                    """,
                    (run_id,),
                ).fetchone()

            if identity is None:
                key = f"session_id={session_id}" if session_id else f"run_id={run_id}"
                raise ReporterError(f"No wait session found for {key}")

            sid = str(identity["session_id"])
            rid = str(identity["run_id"])
            project_id = str(identity["project_id"])

            digest_row = conn.execute(
                """
                SELECT digest_json, summary_text, token_estimate
                FROM session_digests
                WHERE session_id = ?
                """,
                (sid,),
            ).fetchone()

            snap_row = conn.execute(
                """
                SELECT version, profile_json, created_at
                FROM profile_snapshots
                WHERE project_id = ?
                ORDER BY version DESC
                LIMIT 1
                """,
                (project_id,),
            ).fetchone()

            recent_rows = conn.execute(
                """
                SELECT version, profile_json, created_at
                FROM profile_snapshots
                WHERE project_id = ?
                ORDER BY version DESC
                LIMIT ?
                """,
                (project_id, _RECENT_SNAPSHOTS),
            ).fetchall()

            attempt_rows = conn.execute(
                """
                SELECT attempt_id, deployment_id, fallback_index, outcome,
                       http_status, latency_ms, tokens_in, tokens_out,
                       cost_usd, attempted_at
                FROM gateway_attempts
                WHERE run_id = ?
                ORDER BY fallback_index ASC, attempt_id ASC
                """,
                (rid,),
            ).fetchall()

        if snap_row is None:
            profile: dict[str, Any] = {}
            profile_version = 0
        else:
            try:
                profile = json.loads(str(snap_row["profile_json"]))
            except json.JSONDecodeError as exc:
                raise ReporterError(
                    f"Invalid profile_json for project_id={project_id}"
                ) from exc
            if not isinstance(profile, dict):
                raise ReporterError("profile_json must be a JSON object")
            profile_version = int(snap_row["version"])

        if digest_row is None:
            digest: dict[str, Any] = {}
            summary_text = ""
            token_estimate = 0
        else:
            try:
                digest = json.loads(str(digest_row["digest_json"]))
            except json.JSONDecodeError as exc:
                raise ReporterError(
                    f"Invalid digest_json for session_id={sid}"
                ) from exc
            if not isinstance(digest, dict):
                raise ReporterError("digest_json must be a JSON object")
            summary_text = str(digest_row["summary_text"] or "")
            token_estimate = int(digest_row["token_estimate"] or 0)

        recent: list[SnapshotSummary] = []
        for row in recent_rows:
            try:
                p = json.loads(str(row["profile_json"]))
            except json.JSONDecodeError:
                p = {}
            if not isinstance(p, dict):
                p = {}
            recent.append(
                {
                    "version": int(row["version"]),
                    "created_at": str(row["created_at"]),
                    "profile": p,
                }
            )

        attempts: list[GatewayAttemptRow] = []
        for row in attempt_rows:
            attempts.append(
                {
                    "attempt_id": int(row["attempt_id"]),
                    "deployment_id": str(row["deployment_id"]),
                    "fallback_index": int(row["fallback_index"]),
                    "outcome": str(row["outcome"]),
                    "http_status": (
                        int(row["http_status"])
                        if row["http_status"] is not None
                        else None
                    ),
                    "latency_ms": (
                        int(row["latency_ms"])
                        if row["latency_ms"] is not None
                        else None
                    ),
                    "tokens_in": int(row["tokens_in"] or 0),
                    "tokens_out": int(row["tokens_out"] or 0),
                    "cost_usd": float(row["cost_usd"] or 0.0),
                    "attempted_at": str(row["attempted_at"]),
                }
            )

        budget = profile.get("budget") if isinstance(profile.get("budget"), dict) else {}
        providers = (
            profile.get("providers")
            if isinstance(profile.get("providers"), dict)
            else {}
        )

        with self._db.connection() as conn:
            asked_rows = conn.execute(
                """
                SELECT l.question_id, l.outcome, q.prompt, q.origin
                FROM session_question_log l
                LEFT JOIN mcq_questions q ON q.question_id = l.question_id
                WHERE l.session_id = ?
                ORDER BY l.position ASC
                """,
                (sid,),
            ).fetchall()
            knowledge_rows = conn.execute(
                """
                SELECT knowledge_tag, statement, confidence
                FROM project_knowledge
                WHERE project_id = ? AND status = 'active'
                ORDER BY last_confirmed DESC, knowledge_tag ASC
                LIMIT 20
                """,
                (project_id,),
            ).fetchall()

        questions_asked = [
            {
                "question_id": str(r["question_id"]),
                "prompt": str(r["prompt"] or r["question_id"]),
                "outcome": str(r["outcome"]),
                "origin": str(r["origin"] or "unknown"),
            }
            for r in asked_rows
        ]
        knowledge = [
            {
                "tag": str(r["knowledge_tag"]),
                "statement": str(r["statement"]),
                "confidence": float(r["confidence"]),
            }
            for r in knowledge_rows
        ]

        return {
            "session_id": sid,
            "project_id": project_id,
            "run_id": rid,
            "generated_at": _utc_now(),
            "profile_version": profile_version,
            "profile": profile,
            "recent_snapshots": recent,
            "summary_text": summary_text,
            "digest": digest,
            "token_estimate": token_estimate,
            "attempts": attempts,
            "provider": (
                str(identity["provider"]) if identity["provider"] is not None else None
            ),
            "model": str(identity["model"]) if identity["model"] is not None else None,
            "run_status": (
                str(identity["status"]) if identity["status"] is not None else None
            ),
            "budget_ceilings": dict(budget),
            "provider_config": dict(providers),
            "questions_asked": questions_asked,
            "knowledge": knowledge,
            "note": str(note or ""),
        }

    def generate(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        note: str = "",
    ) -> ReportPaths:
        """Extract data and append one Markdown entry to the rolling report."""
        data = self.extract(run_id=run_id, session_id=session_id, note=note)
        self.append_markdown(data)
        return ReportPaths(md_path=self._report_md)

    def schedule(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
        note: str = "",
    ) -> None:
        """Fire-and-forget report generation on a daemon thread."""

        def _worker() -> None:
            try:
                paths = self.generate(
                    run_id=run_id, session_id=session_id, note=note
                )
                logger.info("Session report appended md=%s", paths.md_path)
            except Exception:  # noqa: BLE001 — never raise into the graph
                logger.exception(
                    "Session reporter failed run_id=%s session_id=%s",
                    run_id,
                    session_id,
                )

        thread = threading.Thread(
            target=_worker,
            name="session-reporter",
            daemon=True,
        )
        thread.start()

    def render_markdown(self, data: SessionReportData) -> str:
        """Build one Markdown section for a finished wait session."""
        budget = data["budget_ceilings"]
        providers = data["provider_config"]
        access_tier = providers.get("access_tier", "unknown")
        provider_list = providers.get("providers", [])
        if not isinstance(provider_list, list):
            provider_list = [provider_list]

        budget_bits = (
            ", ".join(f"`{k}` = {v}" for k, v in sorted(budget.items()))
            or "_(none)_"
        )

        lines: list[str] = [
            "---",
            "",
            f"## Profile v{data['profile_version']} · {data['generated_at']}",
            "",
            f"- **Project:** `{data['project_id']}`",
            f"- **Session / run:** `{data['session_id']}` / `{data['run_id']}`",
            f"- **Provider / model:** {data['provider'] or '—'} / "
            f"{data['model'] or '—'}",
            f"- **Run status:** {data['run_status'] or '—'}",
            f"- **Digest tokens:** {data['token_estimate']}",
            "",
            "### Questions asked",
        ]

        if data.get("questions_asked"):
            lines.append("| Question | Source | Outcome |")
            lines.append("|---|---|---|")
            for q in data["questions_asked"]:
                lines.append(
                    f"| {_md_cell(q['prompt'])} "
                    f"| {_md_cell(q['origin'])} "
                    f"| {_md_cell(q['outcome'])} |"
                )
        else:
            lines.append("_No questions were offered in this session._")
            note = str(data.get("note") or "").strip()
            if note:
                lines.append("")
                lines.append(f"> {note}")

        lines.extend(["", "### Codebase knowledge"])
        if data.get("knowledge"):
            for fact in data["knowledge"]:
                lines.append(
                    f"- `{fact['tag']}` — {fact['statement']} "
                    f"_(confidence {fact['confidence']:.2f})_"
                )
        else:
            lines.append("_Nothing learned about this codebase yet._")

        lines.extend(
            [
                "",
                "### Routing",
                f"- **Budget ceilings:** {budget_bits}",
                f"- **Provider fallback:** profile=`{providers.get('profile', '—')}`; "
                f"access_tier=`{access_tier}`; providers={provider_list}",
                "",
                "### Gateway attempts",
            ]
        )

        if data["attempts"]:
            lines.append(
                "| Deployment | Fallback | Outcome | Latency ms | "
                "Tokens (in/out) | Cost USD |"
            )
            lines.append("|---|---|---|---|---|---|")
            for a in data["attempts"]:
                latency = a["latency_ms"] if a["latency_ms"] is not None else "—"
                lines.append(
                    f"| `{_md_cell(a['deployment_id'])}` "
                    f"| {a['fallback_index']} "
                    f"| {_md_cell(a['outcome'])} "
                    f"| {latency} "
                    f"| {a['tokens_in']}/{a['tokens_out']} "
                    f"| {a['cost_usd']:.4f} |"
                )
        else:
            lines.append("_No gateway attempts were recorded for this run._")

        digest_line = (data["summary_text"] or "").strip()
        lines.extend(
            [
                "",
                "### Digest",
                digest_line if digest_line else "_No session digest available._",
                "",
                "<details><summary>Profile snapshot JSON</summary>",
                "",
                "```json",
                json.dumps(data["profile"], indent=2, sort_keys=True),
                "```",
                "",
                "</details>",
                "",
            ]
        )
        return "\n".join(lines)

    def append_markdown(self, data: SessionReportData) -> None:
        """Append one entry to the single rolling report file (thread-safe)."""
        section = self.render_markdown(data)
        with self._md_lock:
            self._ensure_report_header()
            with self._report_md.open("a", encoding="utf-8") as fh:
                fh.write("\n" + section)

    def _ensure_report_header(self) -> None:
        if self._report_md.is_file():
            return
        self._report_md.parent.mkdir(parents=True, exist_ok=True)
        self._report_md.write_text(
            f"{_REPORT_TITLE}\n\n{_REPORT_INTRO}\n",
            encoding="utf-8",
        )
