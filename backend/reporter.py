"""Post-run architectural reporting for the Wait-Time Optimizer.

Extracts session history from SQLite, appends a DESIGN.md log entry, renders a
facade-based Typst report via Jinja2, and optionally compiles a PDF with the
local ``typst`` CLI when present on PATH.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from jinja2 import Environment, FileSystemLoader, StrictUndefined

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

_DESIGN_LOG_HEADING = "## Session report log"
_TEMPLATE_NAME = "session_report.typ.j2"
_TYPST_TIMEOUT_S = 120.0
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


@dataclass(frozen=True)
class ReportPaths:
    """Filesystem artifacts produced by :meth:`ReportGenerator.generate`."""

    typ_path: Path
    pdf_path: Path | None
    design_md: Path


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def typst_escape(value: Any) -> str:
    """Escape free text for Typst content (not raw blocks)."""
    text = "" if value is None else str(value)
    return (
        text.replace("\\", "\\\\")
        .replace("#", "\\#")
        .replace("`", "\\`")
        .replace("@", "\\@")
        .replace("$", "\\$")
    )


class ReportGenerator:
    """Compile Markdown + Typst session reports from database snapshots."""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        repo_root: Path,
        design_md: Path | None = None,
        templates_dir: Path | None = None,
        reports_dir: Path | None = None,
    ) -> None:
        self._db = db
        self._repo_root = Path(repo_root).resolve()
        self._design_md = (
            Path(design_md).resolve()
            if design_md is not None
            else self._repo_root / "DESIGN.md"
        )
        self._templates_dir = (
            Path(templates_dir).resolve()
            if templates_dir is not None
            else Path(__file__).resolve().parent / "templates"
        )
        self._reports_dir = (
            Path(reports_dir).resolve()
            if reports_dir is not None
            else self._repo_root / "reports"
        )
        self._lock = threading.Lock()
        self._md_lock = threading.Lock()
        self._env = Environment(
            loader=FileSystemLoader(str(self._templates_dir)),
            undefined=StrictUndefined,
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self._env.filters["typst_escape"] = typst_escape

    def extract(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
    ) -> SessionReportData:
        """Load snapshot, digest, and gateway rows for a run or session."""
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
        }

    def generate(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
    ) -> ReportPaths:
        """Extract data, sync DESIGN.md, write Typst, optionally compile PDF."""
        data = self.extract(run_id=run_id, session_id=session_id)
        self.append_design_log(data)
        typ_path = self.render_typst(data)
        pdf_path = self.compile_typst(typ_path)
        return ReportPaths(
            typ_path=typ_path,
            pdf_path=pdf_path,
            design_md=self._design_md,
        )

    def schedule(
        self,
        *,
        run_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        """Fire-and-forget report generation on a daemon thread."""

        def _worker() -> None:
            try:
                paths = self.generate(run_id=run_id, session_id=session_id)
                logger.info(
                    "Session report written typ=%s pdf=%s",
                    paths.typ_path,
                    paths.pdf_path,
                )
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

    def append_design_log(self, data: SessionReportData) -> None:
        """Append a structured profile/budget/provider block to DESIGN.md."""
        budget = data["budget_ceilings"]
        providers = data["provider_config"]
        access_tier = providers.get("access_tier", "unknown")
        provider_list = providers.get("providers", [])
        if not isinstance(provider_list, list):
            provider_list = [provider_list]

        budget_bits = ", ".join(
            f"{k}={v}" for k, v in sorted(budget.items())
        ) or "(none)"
        provider_bits = (
            f"access_tier={access_tier}; providers={provider_list}"
        )

        if data["attempts"]:
            attempt_bits = "; ".join(
                f"`{a['deployment_id']}`@{a['fallback_index']} → {a['outcome']}"
                for a in data["attempts"]
            )
        else:
            attempt_bits = "_(none)_"

        digest_line = (data["summary_text"] or "").strip().replace("\n", " ")
        if not digest_line:
            digest_line = "_(no digest)_"

        block = (
            f"\n### Profile v{data['profile_version']} — {data['generated_at']}\n"
            f"- **Session / run:** `{data['session_id']}` / `{data['run_id']}`\n"
            f"- **Budget ceilings:** {budget_bits}\n"
            f"- **Providers:** {provider_bits}\n"
            f"- **Gateway attempts:** {attempt_bits}\n"
            f"- **Digest:** {digest_line}\n"
        )

        with self._md_lock:
            self._ensure_design_log_heading()
            with self._design_md.open("a", encoding="utf-8") as fh:
                fh.write(block)

    def render_typst(self, data: SessionReportData) -> Path:
        """Render the Jinja2 Typst template into ``reports/``."""
        self._reports_dir.mkdir(parents=True, exist_ok=True)
        safe_sid = "".join(
            c if c.isalnum() or c in "-_" else "_" for c in data["session_id"]
        )
        out_name = f"session_{safe_sid}_v{data['profile_version']}.typ"
        typ_path = self._reports_dir / out_name

        profile_json = json.dumps(data["profile"], indent=2, sort_keys=True)
        template = self._env.get_template(_TEMPLATE_NAME)
        rendered = template.render(
            report=data,
            profile_json=profile_json,
            budget=data["budget_ceilings"],
            providers=data["provider_config"],
        )
        with self._lock:
            typ_path.write_text(rendered, encoding="utf-8")
        return typ_path

    def compile_typst(self, typ_path: Path) -> Path | None:
        """Run ``typst compile`` if the CLI is on PATH; never raise."""
        exe = shutil.which("typst")
        if not exe:
            logger.info("typst CLI not on PATH; skipping PDF for %s", typ_path)
            return None

        pdf_path = typ_path.with_suffix(".pdf")
        try:
            proc = subprocess.Popen(
                [exe, "compile", str(typ_path), str(pdf_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        except FileNotFoundError:
            logger.info("typst CLI disappeared from PATH; skipping PDF")
            return None
        except OSError:
            logger.exception("Failed to spawn typst for %s", typ_path)
            return None

        try:
            _stdout, stderr = proc.communicate(timeout=_TYPST_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            logger.warning("typst compile timed out for %s", typ_path)
            return None

        if proc.returncode != 0:
            logger.warning(
                "typst compile failed code=%s stderr=%s",
                proc.returncode,
                (stderr or "").strip()[:500],
            )
            return None

        if not pdf_path.is_file():
            logger.warning("typst reported success but PDF missing: %s", pdf_path)
            return None

        logger.info("Typst PDF written %s", pdf_path)
        return pdf_path

    def _ensure_design_log_heading(self) -> None:
        if not self._design_md.is_file():
            self._design_md.write_text(
                f"# Wait-Time Optimizer — UI Design\n\n{_DESIGN_LOG_HEADING}\n",
                encoding="utf-8",
            )
            return
        text = self._design_md.read_text(encoding="utf-8")
        if _DESIGN_LOG_HEADING in text:
            return
        suffix = "" if text.endswith("\n") else "\n"
        with self._design_md.open("a", encoding="utf-8") as fh:
            fh.write(f"{suffix}\n{_DESIGN_LOG_HEADING}\n")
