"""Session lifecycle glue: trigger ignition -> DB rows -> graph -> UiBridge.

Owns the composition that turns library modules into one live wait-session loop.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, Slot

from .bridge import UiBridge
from .database import DatabaseManager
from .gateway import CompletionResult, GatewayService, NetworkPolicyService
from .memory import MemoryManager
from .models import WaitSessionState
from .orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    build_wait_session_graph,
    create_checkpointer,
)
from .privacy import PrivacyFirewall
from .prompt_assembly import AssembledPrompt, PromptAssembler
from .providers import (
    DEFAULT_PROFILE,
    ProvidersConfig,
    ProvidersError,
    default_providers_path,
    load_providers_config,
)
from .reporter import ReportGenerator
from .session_store import (
    build_question_queue,
    ensure_project,
    insert_optimizer_run,
    insert_run_session,
    load_slider_catalog,
    utc_now as _utc_now,
)

__all__ = [
    "BridgeAnswerPort",
    "PROVIDER_PROFILE_SETTING",
    "SessionController",
    "SessionError",
    "build_question_queue",
    "ensure_project",
    "insert_optimizer_run",
    "insert_run_session",
    "load_slider_catalog",
    "resolve_provider_profile",
]

logger = logging.getLogger(__name__)

PROVIDER_PROFILE_SETTING = "provider_profile"


def resolve_provider_profile(
    providers: ProvidersConfig,
    db: DatabaseManager,
    *,
    cli_profile: str | None = None,
) -> str:
    """CLI override → app_settings → DEFAULT_PROFILE (validated against TOML)."""
    if cli_profile:
        name = str(cli_profile).strip()
        providers.profile(name)
        return name
    with db.connection() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            (PROVIDER_PROFILE_SETTING,),
        ).fetchone()
    if row is not None:
        stored = str(row["value"] or "").strip()
        if stored:
            try:
                providers.profile(stored)
                return stored
            except ProvidersError:
                logger.warning(
                    "Ignoring invalid stored provider_profile=%r", stored
                )
    return DEFAULT_PROFILE


class SessionError(Exception):
    """Raised when session ignition or row setup fails."""


def _slider_row_for_qml(payload: dict[str, Any]) -> dict[str, Any]:
    """Map orchestrator slider payload to Overlay catalog keys."""
    min_value = float(payload.get("min_value", payload.get("min", 0)))
    return {
        "sliderKey": str(payload.get("slider_key") or payload.get("item_id") or ""),
        "label": str(payload.get("label") or ""),
        "min": min_value,
        "max": float(payload.get("max_value", payload.get("max", 100))),
        "step": float(payload.get("step", 1)),
        "unit": payload.get("unit") or "",
        "default": float(payload.get("default_value", payload.get("default", min_value))),
        "category": payload.get("category") or "",
    }


def _ui_question_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Add camelCase aliases expected by QML without dropping snake_case."""
    out = dict(payload)
    if out.get("kind") == "slider":
        row = _slider_row_for_qml(out)
        out.update(row)
        out["min_value"] = row["min"]
        out["max_value"] = row["max"]
    return out


class BridgeAnswerPort(QueueAnswerPort):
    """QueueAnswerPort that fans questions out to :class:`UiBridge`."""

    def __init__(self, bridge: UiBridge) -> None:
        super().__init__()
        self._bridge = bridge

    def emit_question(self, session_id: str, payload: dict[str, Any]) -> None:
        super().emit_question(session_id, payload)
        ui_payload = _ui_question_payload(payload)
        self._bridge.bind_answer_port(self, session_id=session_id)
        self._bridge.set_phase("ASKING")
        if ui_payload.get("kind") == "slider":
            self._bridge.set_slider_catalog([_slider_row_for_qml(ui_payload)])
        self._bridge.present_question(ui_payload)


class SessionController(QObject):
    """Composition root for wait-session ignition and graph execution."""

    def __init__(
        self,
        *,
        bridge: UiBridge,
        repo_root: Path,
        parent: QObject | None = None,
        db: DatabaseManager | None = None,
        provider_profile: str | None = None,
        providers_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self._bridge = bridge
        self._repo_root = Path(repo_root).resolve()
        self._db = db if db is not None else DatabaseManager()
        self._cli_provider_profile = (
            str(provider_profile).strip() if provider_profile else None
        ) or None
        self._provider_profile = DEFAULT_PROFILE
        self._providers_path = (
            Path(providers_path).resolve()
            if providers_path is not None
            else default_providers_path(self._repo_root)
        )
        self._memory: MemoryManager | None = None
        self._reporter: ReportGenerator | None = None
        self._answers: BridgeAnswerPort | None = None
        self._ctx: OrchestratorContext | None = None
        self._graph: Any = None
        self._checkpointer_conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._worker: threading.Thread | None = None
        self._active_run_id: str | None = None
        self._active_session_id: str | None = None
        self._full_slider_catalog: list[dict[str, Any]] = []
        self._policy: NetworkPolicyService | None = None
        self._firewall: PrivacyFirewall | None = None
        self._gateway: GatewayService | None = None
        self._providers: ProvidersConfig | None = None
        self._assembler: PromptAssembler | None = None

    @property
    def db(self) -> DatabaseManager:
        return self._db

    @property
    def gateway(self) -> GatewayService | None:
        return self._gateway

    @property
    def firewall(self) -> PrivacyFirewall | None:
        return self._firewall

    @property
    def assembler(self) -> PromptAssembler | None:
        return self._assembler

    def list_provider_profiles(self) -> list[str]:
        if self._providers is None:
            return [DEFAULT_PROFILE]
        return sorted(self._providers.profiles.keys())

    def active_provider_profile(self) -> str:
        return self._provider_profile

    def set_provider_profile(self, name: str) -> None:
        """Validate, apply to gateway + controller, persist to app_settings."""
        if self._providers is None or self._gateway is None:
            raise SessionError("SessionController.bootstrap() was not called")
        cleaned = str(name or "").strip()
        if not cleaned:
            raise ProvidersError("provider profile name is required")
        self._providers.profile(cleaned)
        self._provider_profile = cleaned
        self._gateway.set_profile(cleaned)
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (PROVIDER_PROFILE_SETTING, cleaned),
            )
        self._push_profiles_to_bridge()
        logger.info("Active provider profile set to %s", cleaned)

    def _push_profiles_to_bridge(self) -> None:
        self._bridge.set_provider_profiles(
            [{"name": n} for n in self.list_provider_profiles()]
        )
        self._bridge.set_active_provider_profile(self._provider_profile)

    def bootstrap(self) -> None:
        """Initialize DB, catalog, gateway, orchestrator context, and graph."""
        self._db.initialize_database()
        with self._db.connection() as conn:
            self._full_slider_catalog = load_slider_catalog(conn)
        self._bridge.set_slider_catalog(self._full_slider_catalog)

        self._providers = load_providers_config(self._providers_path)
        self._provider_profile = resolve_provider_profile(
            self._providers,
            self._db,
            cli_profile=self._cli_provider_profile,
        )
        self._policy = NetworkPolicyService()
        self._firewall = PrivacyFirewall(self._db)
        self._gateway = GatewayService(
            self._db,
            self._firewall,
            self._policy,
            providers=self._providers,
            profile_name=self._provider_profile,
        )
        self._assembler = PromptAssembler(self._db, repo_root=self._repo_root)

        self._memory = MemoryManager(
            self._db, gateway=self._gateway, firewall=self._firewall
        )
        self._memory.ensure_embedding_model()
        self._memory.schedule_embed_drain()
        self._memory.schedule_reflection_scan()
        self._reporter = ReportGenerator(self._db, repo_root=self._repo_root)
        self._answers = BridgeAnswerPort(self._bridge)
        self._bridge.bind_answer_port(self._answers)
        self._bridge.bind_credentials(self._gateway)
        self._bridge.bind_profiles(self)
        self._bridge.bind_session(self, workspace=str(self._repo_root))
        self._bridge.refreshApiKeyStatuses()
        self._push_profiles_to_bridge()

        self._ctx = OrchestratorContext(
            db=self._db,
            memory=self._memory,
            answers=self._answers,
            reporter=self._reporter,
        )
        saver, cp_conn = create_checkpointer(self._db.db_path)
        self._checkpointer_conn = cp_conn
        self._graph = build_wait_session_graph(self._ctx, checkpointer=saver)
        logger.info(
            "SessionController bootstrapped db=%s catalog=%d profile=%s",
            self._db.db_path,
            len(self._full_slider_catalog),
            self._provider_profile,
        )

    def assemble_prompt(
        self,
        project_id: str,
        *,
        query: str | None = None,
        token_budget: int = 2000,
    ) -> AssembledPrompt:
        """Seal a system prompt for ``project_id`` from answered constraints."""
        if self._assembler is None:
            raise SessionError("SessionController.bootstrap() was not called")
        return self._assembler.assemble(
            project_id, query=query, token_budget=token_budget
        )

    def dispatch_assembled(
        self,
        project_id: str,
        *,
        user_message: str | None = None,
        token_budget: int = 2000,
    ) -> CompletionResult:
        """Insert optimizer run, assemble, scrub, and gateway-complete."""
        if self._assembler is None or self._firewall is None or self._gateway is None:
            raise SessionError("SessionController.bootstrap() was not called")
        assembled = self._assembler.assemble(
            project_id, query=user_message, token_budget=token_budget
        )
        with self._db.connection() as conn:
            run_id = insert_optimizer_run(
                conn, project_id, assembled.prompt_hash
            )
        return self._assembler.assemble_and_dispatch(
            self._firewall,
            self._gateway,
            project_id=project_id,
            run_id=run_id,
            profile_name=self._provider_profile,
            update_run=True,
            user_message=user_message,
            assembled=assembled,
            token_budget=token_budget,
        )

    @Slot(str)
    def on_wait_started(self, workspace: str) -> None:
        """Ignite a wait session for ``workspace`` (one at a time)."""
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                logger.info(
                    "Ignoring waitStarted; session already active session_id=%s",
                    self._active_session_id,
                )
                return
            try:
                state = self._prepare_session(workspace)
            except SessionError:
                logger.exception("Failed to prepare wait session")
                return
            except Exception:  # noqa: BLE001
                logger.exception("Unexpected failure preparing wait session")
                return

            self._active_run_id = state["run_id"]
            self._active_session_id = state["session_id"]
            assert self._answers is not None
            self._bridge.bind_answer_port(
                self._answers, session_id=state["session_id"]
            )
            self._bridge.set_phase("WAITING")
            self._bridge.set_run_status("running")

            worker = threading.Thread(
                target=self._run_graph,
                args=(state,),
                name="wait-session-graph",
                daemon=True,
            )
            self._worker = worker
            worker.start()
            logger.info(
                "Wait session started workspace=%s session_id=%s run_id=%s",
                workspace,
                state["session_id"],
                state["run_id"],
            )

    @Slot(str)
    def on_wait_ended(self, workspace: str) -> None:
        """Mark the active LLM run terminal so the graph can aggregate."""
        del workspace  # workspace is informational; active run is authoritative
        with self._lock:
            run_id = self._active_run_id
        if not run_id:
            logger.debug("waitEnded with no active run; ignoring")
            return
        try:
            with self._db.connection() as conn:
                conn.execute(
                    """
                    UPDATE llm_runs
                    SET status = 'succeeded', finished_at = ?
                    WHERE run_id = ?
                      AND status NOT IN (
                          'succeeded', 'failed', 'cancelled', 'held'
                      )
                    """,
                    (_utc_now(), run_id),
                )
            logger.info("Marked run_id=%s succeeded (waitEnded)", run_id)
        except Exception:  # noqa: BLE001
            logger.exception("Failed to mark run terminal run_id=%s", run_id)

    def shutdown(self) -> None:
        """Release checkpointer connection and close the database pool."""
        with self._lock:
            worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        if self._checkpointer_conn is not None:
            try:
                self._checkpointer_conn.close()
            except Exception:  # noqa: BLE001
                logger.exception("Failed closing checkpointer connection")
            self._checkpointer_conn = None
        try:
            self._db.close()
        except Exception:  # noqa: BLE001
            logger.exception("Failed closing DatabaseManager")

    def _prepare_session(self, workspace: str) -> WaitSessionState:
        if self._graph is None or self._ctx is None:
            raise SessionError("SessionController.bootstrap() was not called")

        with self._db.connection() as conn:
            queue = build_question_queue(conn)
            if not queue:
                raise SessionError("Question catalog is empty; cannot start session")
            project_id = ensure_project(conn, workspace)
            run_id, session_id = insert_run_session(conn, project_id)
            snap = conn.execute(
                """
                SELECT version FROM profile_snapshots
                WHERE project_id = ?
                ORDER BY version DESC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            profile_version = int(snap["version"]) if snap else 0

        return {
            "session_id": session_id,
            "project_id": project_id,
            "run_id": run_id,
            "llm_run_status": "running",
            "phase": "WAITING",
            "question_queue": queue,
            "answers_delta": [],
            "profile_version": profile_version,
            "error": None,
        }

    def _run_graph(self, state: WaitSessionState) -> None:
        session_id = state["session_id"]
        config = {"configurable": {"thread_id": session_id}}
        final: WaitSessionState | None = None
        try:
            assert self._graph is not None
            for chunk in self._graph.stream(
                state, config, stream_mode="values"
            ):
                final = chunk  # type: ignore[assignment]
                phase = str(chunk.get("phase") or "")
                status = str(chunk.get("llm_run_status") or "")
                if phase:
                    self._bridge.set_phase(phase)
                if status:
                    self._bridge.set_run_status(status)
        except Exception:  # noqa: BLE001 — never crash the Qt process
            logger.exception(
                "wait_session_graph failed session_id=%s", session_id
            )
            self._bridge.set_phase("DONE")
            self._bridge.set_run_status("failed")
        else:
            if final is not None:
                version = int(final.get("profile_version") or 0)
                if version > 0:
                    self._bridge.notify_snapshot(version)
                self._bridge.set_phase(str(final.get("phase") or "DONE"))
                self._bridge.set_run_status(
                    str(final.get("llm_run_status") or "succeeded")
                )
            # Restore full catalog after single-question ASKING swaps.
            self._bridge.set_slider_catalog(self._full_slider_catalog)
            logger.info("Wait session graph finished session_id=%s", session_id)
        finally:
            with self._lock:
                self._active_run_id = None
                self._active_session_id = None
                self._worker = None
            # Return to IDLE so the pill shows Start for the next demo loop.
            self._bridge.set_phase("IDLE")
            self._bridge.set_run_status("idle")
