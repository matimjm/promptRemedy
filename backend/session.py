"""Session lifecycle glue: trigger ignition -> DB rows -> graph -> UiBridge.

Owns the composition that turns library modules into one live wait-session loop.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Slot

from .bridge import UiBridge
from .budget import read_limits, write_limits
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
from .prep import (
    EGRESS_OFF,
    EGRESS_ON,
    WORKSPACE_EGRESS_SETTING,
    PrepService,
    workspace_egress_state as _workspace_egress_state,
)
from .privacy import PrivacyFirewall
from .prompt_assembly import AssembledPrompt, PromptAssembler
from .providers import (
    DEFAULT_PROFILE,
    KEY_PROVIDERS,
    ProvidersConfig,
    ProvidersError,
    default_providers_path,
    has_api_key,
    load_providers_config,
    routing_context,
)
from .reporter import ReportGenerator
from .session_store import (
    build_question_queue,
    ensure_project,
    insert_optimizer_run,
    insert_run_session,
    utc_now as _utc_now,
    write_app_setting,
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
    "resolve_provider_profile",
]

logger = logging.getLogger(__name__)

PROVIDER_PROFILE_SETTING = "provider_profile"

# shutdown() runs on the GUI thread from ``aboutToQuit``: long enough for a prep
# thread to reach its next cancel checkpoint, short enough not to hang the quit.
_PREP_JOIN_TIMEOUT_S = 3.0

# Reported before providers.toml is loaded and whenever the active profile
# cannot be resolved; mirrors orchestrator._ZERO_COST_PROVIDERS. Understating
# reach is always safe, overstating it is not.
_ZERO_COST_ROUTING: dict[str, Any] = {
    "profile": DEFAULT_PROFILE,
    "access_tier": "free_only",
    "providers": [],
}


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


def _prep_key_probe(
    providers: ProvidersConfig, profile_name: str
) -> Callable[[], bool]:
    """Build prep's credential probe for one routing profile.

    Prep is pinned to ``profile_name`` -- the zero-cost ``test-free`` profile,
    whose deployments are free-tier only (groq / google / openrouter /
    mistral). A probe that accepted *any* keyring entry let a BYOK-only user
    (an Anthropic key and nothing else) through: every free deployment then
    failed auth and took a process-lifetime block in
    ``GatewayService._add_auth_block`` -- including ``google``, which the
    memory lanes need for embeddings. So check only the providers this profile
    can actually reach.

    Resolution stays lazy (the probe runs on the prep thread, so a key added in
    Settings takes effect on the next session without a restart) and fails
    closed on every error.
    """

    def _probe() -> bool:
        try:
            deployments = providers.profile(profile_name).deployments
        except ProvidersError:
            logger.exception("Prep profile %r is unusable", profile_name)
            return False
        reachable = sorted({d.provider for d in deployments} & set(KEY_PROVIDERS))
        if not reachable:
            logger.warning(
                "Prep profile %r has no keyring-backed provider", profile_name
            )
            return False
        try:
            return any(has_api_key(name) for name in reachable)
        except Exception:  # noqa: BLE001 -- keyring backends vary
            logger.exception("Could not read API key statuses")
            return False

    return _probe


class BridgeAnswerPort(QueueAnswerPort):
    """QueueAnswerPort that fans questions out to :class:`UiBridge`."""

    def __init__(self, bridge: UiBridge) -> None:
        super().__init__()
        self._bridge = bridge

    def emit_question(self, session_id: str, payload: dict[str, Any]) -> None:
        super().emit_question(session_id, payload)
        self._bridge.bind_answer_port(self, session_id=session_id)
        self._bridge.set_phase("ASKING")
        self._bridge.present_question(dict(payload))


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
        self._prep: PrepService | None = None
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

    def routing_snapshot(self) -> dict[str, Any]:
        """Access tier and provider names for the active routing profile.

        Read by the orchestrator (profile snapshot) and by the assembler (the
        ``<provider_context>`` block). Falls back to the zero-cost posture
        before bootstrap has loaded providers.toml, so nothing ever claims paid
        access it does not have.

        The spend ceiling is folded in for the same reason the zero-spend trait
        folds it in (see on_wait_started): while the ceiling is $0 the gateway's
        budget gate drops every priced deployment, so calling the `default`
        profile "mixed" would promise the model BYOK reach the gateway is about
        to refuse.
        """
        providers = self._providers
        if providers is None:
            return dict(_ZERO_COST_ROUTING)
        try:
            monthly_usd, _daily_k = self.get_budget_limits()
        except sqlite3.Error:
            logger.exception("Budget read failed; reporting zero-cost routing")
            monthly_usd = 0.0
        try:
            return routing_context(
                providers,
                self._provider_profile,
                spend_authorised=monthly_usd > 0.0,
            )
        except ProvidersError:
            logger.exception(
                "Unknown routing profile %s; reporting zero-cost",
                self._provider_profile,
            )
            return dict(_ZERO_COST_ROUTING)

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

    def _push_budget_to_bridge(self) -> None:
        monthly, daily_k = self.get_budget_limits()
        self._bridge.set_budget_display(monthly, daily_k)

    # -- workspace-analysis consent -------------------------------------------

    def workspace_egress_state(self) -> str:
        """``"on"`` / ``"off"`` / ``""`` when the user has not decided yet."""
        return _workspace_egress_state(self._db)

    def set_workspace_egress(self, enabled: bool) -> None:
        """Persist the user's decision and reflect confirmed state to the UI.

        Writing *either* value also records that a decision was made, which is
        what retires the one-time disclosure. There is no third write that means
        "ask me later": the undecided state exists only before the first click.
        """
        value = EGRESS_ON if enabled else EGRESS_OFF
        with self._db.connection() as conn:
            write_app_setting(conn, WORKSPACE_EGRESS_SETTING, value)
        self._push_consent_to_bridge()
        logger.info("Workspace analysis egress set to %s", value)

    def _push_consent_to_bridge(self) -> None:
        state = self.workspace_egress_state()
        self._bridge.set_workspace_egress(
            enabled=state == EGRESS_ON,
            decided=state in (EGRESS_ON, EGRESS_OFF),
        )

    def get_budget_limits(self) -> tuple[float, float]:
        """Effective (monthly USD ceiling, daily k-token budget)."""
        with self._db.connection() as conn:
            return read_limits(conn)

    def set_budget_limits(
        self, monthly_usd: float, daily_tokens_k: float
    ) -> None:
        """Validate and persist the spend ceilings to ``app_settings``.

        The gateway reads that table on every dispatch, so there is no cache
        to invalidate -- the next budget_gate already sees the new value.
        """
        with self._db.connection() as conn:
            monthly, daily_k = write_limits(
                conn, monthly_usd=monthly_usd, daily_tokens_k=daily_tokens_k
            )
        self._push_budget_to_bridge()
        logger.info(
            "Budget ceilings set monthly_usd=%.2f daily_tokens_k=%.0f",
            monthly,
            daily_k,
        )

    def bootstrap(self) -> None:
        """Initialize DB, gateway, prep service, orchestrator context, graph."""
        self._db.initialize_database()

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
        self._assembler = PromptAssembler(
            self._db,
            repo_root=self._repo_root,
            routing=self.routing_snapshot,
        )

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
        self._bridge.bind_budget(self)
        self._bridge.bind_consent(self)
        self._bridge.bind_session(self, workspace=str(self._repo_root))
        self._bridge.refreshApiKeyStatuses()
        self._push_profiles_to_bridge()
        self._push_budget_to_bridge()
        self._push_consent_to_bridge()

        self._prep = PrepService(
            self._db,
            gateway=self._gateway,
            firewall=self._firewall,
            bridge=self._bridge,
            repo_root=self._repo_root,
            # Pinned, never inherited from the active profile: CLAUDE.md
            # guarantees the zero-cost route, and the probe below must
            # interrogate exactly the profile prep will dispatch on, so the
            # two are given the same constant rather than allowed to drift.
            profile_name=DEFAULT_PROFILE,
            api_key_probe=_prep_key_probe(self._providers, DEFAULT_PROFILE),
        )

        self._ctx = OrchestratorContext(
            db=self._db,
            memory=self._memory,
            answers=self._answers,
            reporter=self._reporter,
            prep=self._prep,
            routing=self.routing_snapshot,
        )
        saver, cp_conn = create_checkpointer(self._db.db_path)
        self._checkpointer_conn = cp_conn
        self._graph = build_wait_session_graph(self._ctx, checkpointer=saver)
        logger.info(
            "SessionController bootstrapped db=%s profile=%s",
            self._db.db_path,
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
            # Clear the previous session's prep prose (including any "no
            # questions" reason) so it cannot be misread as this session's.
            self._bridge.push_prep_status("", 0)
            # Matches state["phase"], so the graph's first streamed chunk
            # re-affirms this rather than clobbering it.
            self._bridge.set_phase("PREPARING")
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
        # Ask prep to stop first: it checks between steps, so the joins below
        # are realistic instead of always timing out mid-write.
        if self._prep is not None:
            self._prep.cancel_all()
        with self._lock:
            worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2.0)
        # Then wait for the prep threads themselves. They own pooled
        # connections and close their own llm_runs row; closing the pool
        # underneath one produced DatabaseError tracebacks and left that row
        # stuck at 'running'.
        if self._prep is not None:
            self._prep.cancel_all(join_timeout_s=_PREP_JOIN_TIMEOUT_S)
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
        """Fast SQLite only -- this runs on the GUI thread under the lock."""
        if self._graph is None or self._ctx is None:
            raise SessionError("SessionController.bootstrap() was not called")

        with self._db.connection() as conn:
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

        # The zero-spend commitment used to be inferred from a slider answer.
        # It now holds when either lever guarantees it: a profile with no
        # priced deployment, or a $0 ceiling that strips priced ones at the
        # gate. Deriving it from the profile alone would assert "free tier
        # only" into every prompt for a user who just authorised spend.
        if self._memory is not None:
            monthly_usd, _daily_k = self.get_budget_limits()
            self._memory.ensure_zero_spend_trait(
                project_id,
                zero_spend=(
                    self._provider_profile == DEFAULT_PROFILE
                    or monthly_usd <= 0.0
                ),
            )

        # Analysis starts now, on its own thread, so questions exist by the
        # time the graph reaches ASKING. An empty queue is a legal outcome:
        # prepare_questions fills it, and should_continue routes an empty one
        # straight to aggregation rather than failing the session.
        if self._prep is not None:
            self._prep.start(
                project_id=project_id, session_id=session_id, workspace=workspace
            )

        return {
            "session_id": session_id,
            "project_id": project_id,
            "run_id": run_id,
            "llm_run_status": "running",
            "phase": "PREPARING",
            "question_queue": [],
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
                # prepStatus is the one channel the IDLE reset in `finally`
                # does not rewrite -- which is exactly why the "no questions"
                # reason goes there rather than into phase or run status. QML
                # falls back to bridge.prepStatus for the Questions-tab
                # placeholder, so the user reads it.
                message = str(final.get("error") or "")
                if message:
                    self._bridge.push_prep_status(message, 0)
                    logger.warning(
                        "Wait session ended with no questions session_id=%s: %s",
                        session_id,
                        message,
                    )
            logger.info("Wait session graph finished session_id=%s", session_id)
        finally:
            if self._prep is not None:
                self._prep.forget(session_id)
            with self._lock:
                self._active_run_id = None
                self._active_session_id = None
                self._worker = None
            # Return to IDLE so the pill shows Start for the next demo loop.
            self._bridge.set_phase("IDLE")
            self._bridge.set_run_status("idle")
