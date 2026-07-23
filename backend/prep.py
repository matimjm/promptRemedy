"""Session prep: analyse the workspace so questions exist before ASKING.

``SessionController.on_wait_started`` runs on the Qt GUI thread and holds the
controller lock, so nothing slow may happen there. :class:`PrepService` owns a
daemon thread per session that walks the workspace, writes a deterministic
tranche of repo-specific questions within a few hundred milliseconds, and then
-- only with the user's explicit consent, and only if a free API key and the
network policy also permit -- spends up to a bounded wall-clock budget upgrading
them with model-written ones.

The deterministic tranche landing first is the whole robustness story: every
later failure degrades to "the derived question stays", never to a placeholder
and never to a hang.

What leaves the machine when that upgrade runs is deliberately small: the
workspace basename, workspace-relative file and directory names, per-directory
counts, the names of configuration files, README/CLAUDE.md headings, and the
answers already recorded for this project. No file contents and no absolute
paths -- see the egress invariant in :mod:`backend.repo_sketch`. Nothing at all
leaves until ``app_settings['workspace_analysis_egress']`` says ``on``.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .memory import knowledge_reconfirm_cutoff
from .question_gen import (
    QuestionGenerator,
    derive_fallback_questions,
    known_answer_lines,
    known_question_prompts,
    persist_questions,
)
from .repo_sketch import RepoSketch, latest_fingerprint, sketch_workspace, store_sketch
from .session_store import insert_optimizer_run, read_app_setting, utc_now

__all__ = [
    "EGRESS_OFF",
    "EGRESS_ON",
    "PREP_TOTAL_DEADLINE_S",
    "PrepHandle",
    "PrepService",
    "WORKSPACE_EGRESS_SETTING",
    "workspace_egress_state",
]

logger = logging.getLogger(__name__)

PREP_TOTAL_DEADLINE_S = 75.0
FIRST_TRANCHE_TIMEOUT_S = 8.0
SKETCH_DEADLINE_S = 3.0
MIN_POOL_FOR_CACHE_HIT = 3

# Consent for the model lane. Three states on purpose: "" (never decided) is not
# the same as "off" -- only the first justifies asking, and the two deserve
# different sentences on screen. Anything unrecognised is treated as "not
# consented": this gate fails closed.
WORKSPACE_EGRESS_SETTING = "workspace_analysis_egress"
EGRESS_ON = "on"
EGRESS_OFF = "off"


def workspace_egress_state(db: Any) -> str:
    """``"on"`` / ``"off"`` / ``""`` (undecided). Never raises.

    An unreadable settings table is not consent, so it resolves to ``"off"``
    rather than to the undecided state -- a broken read must not be answered
    with a disclosure card the user has already dismissed.
    """
    try:
        with db.connection() as conn:
            value = read_app_setting(conn, WORKSPACE_EGRESS_SETTING, "")
    except Exception:  # noqa: BLE001 -- an unreadable setting is not consent
        logger.exception("Could not read %s", WORKSPACE_EGRESS_SETTING)
        return EGRESS_OFF
    value = str(value or "").strip().lower()
    return value if value in (EGRESS_ON, EGRESS_OFF) else ""


@dataclass
class PrepHandle:
    """Live state of one session's prep, readable from any thread."""

    session_id: str
    project_id: str
    workspace: str
    first_tranche: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    # Set by ``PrepService.forget``: the session that owned this prep is over,
    # but the thread may still be alive. Retired handles stay in the registry
    # so ``cancel_all`` can still reach them; ``start`` reaps them once done.
    retired: bool = False
    ready: int = 0
    status: str = ""
    llm_used: bool = False
    degraded_reason: str | None = None
    fingerprint: str = ""


class PrepService:
    """Owns the prep threads and the status they report to the UI."""

    def __init__(
        self,
        db: Any,
        *,
        gateway: Any = None,
        firewall: Any = None,
        bridge: Any = None,
        repo_root: Path | None = None,
        profile_name: str = "test-free",
        api_key_probe: Callable[[], bool] | None = None,
        egress_probe: Callable[[], str] | None = None,
        total_deadline_s: float = PREP_TOTAL_DEADLINE_S,
    ) -> None:
        self._db = db
        self._gateway = gateway
        self._firewall = firewall
        self._bridge = bridge
        self._repo_root = repo_root
        self._profile_name = profile_name
        self._api_key_probe = api_key_probe
        # Test seam only. Production leaves this None and the state is read
        # from app_settings, so there is no wiring step to forget.
        self._egress_probe = egress_probe
        self._total_deadline_s = total_deadline_s
        self._lock = threading.RLock()
        self._handles: dict[str, PrepHandle] = {}

    # -- lifecycle ----------------------------------------------------------

    def start(self, *, project_id: str, session_id: str, workspace: str) -> PrepHandle:
        """Kick off prep for a session. Returns immediately."""
        with self._lock:
            self._reap_retired_locked()
            existing = self._handles.get(session_id)
            if existing is not None:
                return existing
            handle = PrepHandle(
                session_id=session_id, project_id=project_id, workspace=workspace
            )
            thread = threading.Thread(
                target=self._run,
                args=(handle,),
                name=f"prep-{session_id[:8]}",
                daemon=True,
            )
            handle.thread = thread
            self._handles[session_id] = handle
        thread.start()
        return handle

    def handle(self, session_id: str) -> PrepHandle | None:
        with self._lock:
            return self._handles.get(session_id)

    def is_finished(self, session_id: str) -> bool:
        handle = self.handle(session_id)
        return handle is None or handle.finished.is_set()

    def await_first_tranche(
        self, session_id: str, timeout_s: float = FIRST_TRANCHE_TIMEOUT_S
    ) -> PrepHandle | None:
        """Block briefly for the deterministic tranche, never for the model."""
        handle = self.handle(session_id)
        if handle is None:
            return None
        if not handle.first_tranche.wait(timeout=timeout_s):
            logger.info(
                "Prep first tranche not ready after %.1fs session_id=%s",
                timeout_s,
                session_id,
            )
        return handle

    def cancel_all(self, *, join_timeout_s: float | None = None) -> None:
        """Ask every live prep thread to stop at its next checkpoint.

        Pass ``join_timeout_s`` to also wait for them. Shutdown must: a prep
        thread holds pooled database connections, so closing the pool while one
        is still dispatching raises DatabaseError out of ``_finish_run`` and
        strands its ``llm_runs`` row at 'running'.
        """
        with self._lock:
            handles = list(self._handles.values())
        for handle in handles:
            handle.cancel.set()
        if join_timeout_s is None:
            return
        deadline = time.monotonic() + float(join_timeout_s)
        for handle in handles:
            thread = handle.thread
            if thread is None:
                continue
            remaining = deadline - time.monotonic()
            if remaining > 0:
                thread.join(timeout=remaining)
            if thread.is_alive():
                logger.warning(
                    "Prep thread still running after cancel session_id=%s",
                    handle.session_id,
                )

    def forget(self, session_id: str) -> None:
        """Retire a session's prep without losing track of a live thread.

        The graph reaches DONE long before a slow model lane does. Popping the
        handle here hid a running thread from :meth:`cancel_all`, so it kept
        dispatching and writing while ``SessionController.shutdown`` closed the
        database. A finished handle is dropped now; a live one is cancelled and
        left in the registry until :meth:`start` reaps it.
        """
        with self._lock:
            handle = self._handles.get(session_id)
            if handle is None:
                return
            if handle.finished.is_set():
                self._handles.pop(session_id, None)
                return
            handle.retired = True
        handle.cancel.set()
        logger.info("Prep retired while still running session_id=%s", session_id)

    def _reap_retired_locked(self) -> None:
        """Drop retired handles whose thread finished. Caller holds the lock."""
        done = [
            sid
            for sid, handle in self._handles.items()
            if handle.retired and handle.finished.is_set()
        ]
        for sid in done:
            self._handles.pop(sid, None)
        if done:
            logger.debug("Reaped %d finished prep handle(s)", len(done))

    # -- worker -------------------------------------------------------------

    def _status(self, handle: PrepHandle, text: str) -> None:
        handle.status = text
        if self._bridge is not None:
            try:
                self._bridge.push_prep_status(text, handle.ready)
            except Exception:  # noqa: BLE001 -- status must never break prep
                logger.exception("Failed pushing prep status")

    def _run(self, handle: PrepHandle) -> None:
        started = time.monotonic()
        try:
            self._prepare(handle, started)
        except Exception:  # noqa: BLE001 -- this thread must never escape
            logger.exception("Prep failed session_id=%s", handle.session_id)
            handle.degraded_reason = handle.degraded_reason or "prep_error"
            self._status(handle, "Analysis unavailable — asking what we can")
        finally:
            # Set unconditionally: a crash before the tranche must not leave
            # the graph node waiting out its full timeout.
            handle.first_tranche.set()
            handle.finished.set()

    def _prepare(self, handle: PrepHandle, started: float) -> None:
        self._status(handle, "Reading the workspace…")
        try:
            sketch = sketch_workspace(handle.workspace, deadline_s=SKETCH_DEADLINE_S)
        except (OSError, ValueError) as exc:
            logger.warning("Cannot sketch workspace %s: %s", handle.workspace, exc)
            handle.degraded_reason = "sketch_failed"
            self._status(handle, "Workspace could not be read")
            return
        handle.fingerprint = sketch.fingerprint

        if handle.cancel.is_set():
            handle.degraded_reason = "cancelled"
            return

        with self._db.connection() as conn:
            previous = latest_fingerprint(conn, handle.project_id)
            store_sketch(conn, handle.project_id, sketch)
            known_prompts = known_question_prompts(conn, handle.project_id)
            known_lines = known_answer_lines(conn, handle.project_id)

        # -- deterministic tranche: always, and first ------------------------
        self._status(handle, f"Preparing questions about {sketch.workspace}…")
        derived = derive_fallback_questions(sketch, known=known_prompts)
        if derived:
            with self._db.connection() as conn:
                ids = persist_questions(
                    conn,
                    project_id=handle.project_id,
                    session_id=handle.session_id,
                    sketch_fingerprint=sketch.fingerprint,
                    drafts=derived,
                    now=utc_now(),
                )
            handle.ready = len(ids)
        elif sketch.is_empty():
            handle.degraded_reason = "empty_workspace"
            self._status(handle, "Nothing to analyse in this workspace")
            return
        handle.first_tranche.set()

        # -- pre-flight gates for the model lane -----------------------------
        reason = self._llm_blocked_reason(conn_sketch=sketch, previous=previous, handle=handle)
        if reason is not None:
            handle.degraded_reason = reason
            self._status(handle, _STATUS_FOR_REASON.get(reason, "Using local analysis"))
            return

        # -- upgrade lane -----------------------------------------------------
        # The one line that names the egress, shown at the moment it happens.
        # _on_batch below reverts to the progress wording once work lands.
        self._status(
            handle,
            f"Sending {sketch.workspace}'s file and folder names to the free "
            f"model — no file contents",
        )
        with self._db.connection() as conn:
            run_id = insert_optimizer_run(
                conn, handle.project_id, f"qgen:{sketch.fingerprint[:12]}"
            )

        generator = QuestionGenerator(
            self._db,
            gateway=self._gateway,
            firewall=self._firewall,
            repo_root=self._repo_root,
            profile_name=self._profile_name,
        )

        def _on_batch(ids: list[str]) -> None:
            handle.ready += len(ids)
            handle.llm_used = True
            self._status(
                handle, f"Analysing {sketch.workspace}… {handle.ready} ready"
            )

        outcome = generator.generate(
            project_id=handle.project_id,
            session_id=handle.session_id,
            sketch=sketch,
            run_id=run_id,
            known=known_prompts,
            known_lines=known_lines,
            deadline_monotonic=started + self._total_deadline_s,
            cancel=handle.cancel,
            on_batch=_on_batch,
            now_fn=utc_now,
        )
        handle.degraded_reason = outcome.degraded_reason
        self._finish_run(run_id, succeeded=outcome.accepted > 0)

        if outcome.accepted:
            self._status(handle, f"{handle.ready} questions ready")
        else:
            self._status(handle, "Using local analysis")

    def _llm_blocked_reason(
        self, *, conn_sketch: RepoSketch, previous: str | None, handle: PrepHandle
    ) -> str | None:
        """Why the model lane must not run, or None to proceed.

        Order decides which single sentence the user is shown, so it is chosen
        rather than incidental: a global no-egress policy outranks a per-feature
        choice, which outranks a missing credential, which outranks a cache hit.
        Telling a user in LOCKDOWN to "turn on workspace analysis" would be a
        lie, and telling a user with no consent that they lack an API key would
        hide the decision that is actually theirs to make.
        """
        if handle.cancel.is_set():
            return "cancelled"
        if self._gateway is None or self._firewall is None:
            return "no_gateway"
        if conn_sketch.is_empty():
            return "empty_workspace"

        try:
            service = self._gateway.policy_service
            if service is not None and str(service.get_policy().value) == "LOCKDOWN":
                return "lockdown"
        except Exception:  # noqa: BLE001
            logger.debug("Could not read network policy; assuming egress allowed")

        # This is the only lane that describes the user's own repository to a
        # third party. It does not run until they have said it may.
        state = self._egress_state()
        if state != EGRESS_ON:
            return "consent_off" if state == EGRESS_OFF else "consent_unset"

        # A no-key dispatch would surface as a bare "all deployments exhausted"
        # and would poison every free provider with a sticky auth block for the
        # rest of the process, breaking the memory lanes too.
        if self._api_key_probe is not None:
            try:
                if not self._api_key_probe():
                    return "no_api_key"
            except Exception:  # noqa: BLE001
                logger.exception("API key probe failed")
                return "no_api_key"

        if previous == conn_sketch.fingerprint:
            with self._db.connection() as conn:
                # The exclusion must mirror build_question_queue exactly, or
                # prep declares "cached" over questions the queue then refuses
                # to offer and the engineer gets fewer than the pool claims.
                row = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM mcq_questions q
                    WHERE q.project_id = ? AND q.active = 1
                      AND q.origin = 'generated'
                      AND q.question_id NOT IN (
                          SELECT question_id FROM project_knowledge
                          WHERE project_id = ?
                            AND status IN ('active', 'unknown')
                            AND last_confirmed > ?
                      )
                    """,
                    (
                        handle.project_id,
                        handle.project_id,
                        knowledge_reconfirm_cutoff(),
                    ),
                ).fetchone()
            if row is not None and int(row["n"]) >= MIN_POOL_FOR_CACHE_HIT:
                return "cached"
        return None

    def _egress_state(self) -> str:
        """Consent state, fail-closed: any error or absent setting is not 'on'."""
        if self._egress_probe is not None:
            try:
                value = str(self._egress_probe() or "").strip().lower()
            except Exception:  # noqa: BLE001
                logger.exception("Workspace egress probe failed")
                return EGRESS_OFF
            return value if value in (EGRESS_ON, EGRESS_OFF) else ""
        return workspace_egress_state(self._db)

    def _finish_run(self, run_id: str, *, succeeded: bool) -> None:
        """Close the prep run row -- the gateway leaves it open on purpose."""
        try:
            with self._db.connection() as conn:
                conn.execute(
                    """
                    UPDATE llm_runs SET status = ?, finished_at = ?
                    WHERE run_id = ? AND status NOT IN
                        ('succeeded', 'failed', 'cancelled', 'held')
                    """,
                    ("succeeded" if succeeded else "failed", utc_now(), run_id),
                )
        except Exception:  # noqa: BLE001
            logger.exception("Failed closing prep run_id=%s", run_id)


_STATUS_FOR_REASON: dict[str, str] = {
    "no_api_key": "No API key — using local analysis",
    "no_gateway": "Using local analysis",
    "lockdown": "Offline mode — using local analysis",
    "consent_unset": (
        "Local analysis only — Settings ▸ Workspace analysis decides whether "
        "this repo's file names may be shared"
    ),
    "consent_off": "Workspace sharing is off — using local analysis",
    "cached": "Reusing the previous analysis",
    "empty_workspace": "Nothing to analyse in this workspace",
    "cancelled": "Analysis cancelled",
}
