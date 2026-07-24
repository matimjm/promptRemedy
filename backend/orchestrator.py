"""LangGraph wait-session orchestrator for the Wait-Time Optimizer.

Builds ``wait_session_graph`` with SqliteSaver checkpoints in the same
``optimizer.db`` file as application tables. The graph opens by filling its
question queue from the workspace analysis produced by
:class:`~backend.prep.PrepService`, then polls the LLM run, drives the
ask-capture loop through an :class:`AnswerPort`, aggregates profile snapshots,
and finalizes via :class:`MemoryManager`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from queue import Empty, Queue
from typing import Any, Callable, Literal, Protocol, Sequence

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from .budget import budget_bucket
from .database import DatabaseManager
from .memory import MemoryManager
from .models import LlmRunStatus, SessionPhase, WaitSessionState
from .providers import DEFAULT_PROFILE
from .reporter import ReportGenerator
from .session_store import (
    build_question_queue,
    log_question_offered,
    set_question_outcome,
)

__all__ = [
    "AnswerPort",
    "OrchestratorContext",
    "OrchestratorError",
    "QueueAnswerPort",
    "TERMINAL_RUN_STATUSES",
    "build_wait_session_graph",
    "create_checkpointer",
    "should_continue",
]

logger = logging.getLogger(__name__)

TERMINAL_RUN_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "cancelled", "held"}
)

_ANSWER_TIMEOUT_S = 300.0

# How long the conditional edge holds an empty queue open while prep is still
# writing. Prep's own budget is prep.PREP_TOTAL_DEADLINE_S (75s) and it only
# blocks for prep.FIRST_TRANCHE_TIMEOUT_S (8s) at prepare_questions, so without
# this a small workspace ended its session while the model lane was still
# mid-flight. Bounded so a wedged prep thread cannot hold the graph forever.
QUEUE_WAIT_TIMEOUT_S = 30.0
QUEUE_WAIT_POLL_S = 0.25

# Zero-cost posture used when no routing callable is wired (bare test context,
# or a snapshot folded before providers.toml was loaded). Never widen this: it
# is the guaranteed test-free default.
_ZERO_COST_PROVIDERS: dict[str, Any] = {
    "profile": DEFAULT_PROFILE,
    "access_tier": "free_only",
    "providers": [],
}


class OrchestratorError(Exception):
    """Raised when a wait-session graph node fails."""


class AnswerPort(Protocol):
    """Bridge from ``present_question`` to UI (or test harness)."""

    def emit_question(self, session_id: str, payload: dict[str, Any]) -> None: ...

    def wait_for_answer(
        self, session_id: str, *, timeout_s: float
    ) -> dict[str, Any]: ...

    def push_answer(self, session_id: str, answer: dict[str, Any]) -> None: ...


class QueueAnswerPort:
    """Thread-safe per-session answer queues for tests and future UiBridge."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._questions: dict[str, dict[str, Any]] = {}
        self._answers: dict[str, Queue[dict[str, Any]]] = {}
        self._pending_item: dict[str, str] = {}

    def emit_question(self, session_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._questions[session_id] = payload
            self._answers.setdefault(session_id, Queue())
        logger.debug(
            "Question emitted session_id=%s item=%s",
            session_id,
            payload.get("item_id"),
        )

    def wait_for_answer(
        self, session_id: str, *, timeout_s: float
    ) -> dict[str, Any]:
        with self._lock:
            q = self._answers.setdefault(session_id, Queue())
        try:
            return q.get(timeout=timeout_s)
        except Empty as exc:
            raise OrchestratorError(
                f"Timed out after {timeout_s}s waiting for answer "
                f"session_id={session_id}"
            ) from exc

    def push_answer(self, session_id: str, answer: dict[str, Any]) -> None:
        with self._lock:
            q = self._answers.setdefault(session_id, Queue())
        q.put(answer)

    def last_question(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._questions.get(session_id)

    def set_pending_item(self, session_id: str, item_id: str) -> None:
        with self._lock:
            self._pending_item[session_id] = item_id

    def get_pending_item(self, session_id: str) -> str | None:
        with self._lock:
            return self._pending_item.get(session_id)

    def clear_pending_item(self, session_id: str) -> None:
        with self._lock:
            self._pending_item.pop(session_id, None)


@dataclass
class OrchestratorContext:
    """Shared services for graph node closures."""

    db: DatabaseManager
    memory: MemoryManager
    answers: AnswerPort
    answer_timeout_s: float = _ANSWER_TIMEOUT_S
    reporter: ReportGenerator | None = None
    prep: Any = None  # PrepService; optional so tests can build a bare context
    # Live routing facts for the snapshot's providers bucket, supplied by
    # SessionController. None keeps the zero-cost default so a bare test
    # context can never invent a paid tier.
    routing: Callable[[], dict[str, Any]] | None = None
    # Transient capture stash (not part of WaitSessionState / checkpoints).
    _raw_answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    _folded_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def should_continue(state: WaitSessionState) -> Literal["ask", "aggregate"]:
    """Conditional edge after ``poll_llm_run`` (prep-unaware form).

    Kept as the public, side-effect-free statement of the rule for graphs built
    without a :class:`~backend.prep.PrepService`. ``build_wait_session_graph``
    installs :func:`_make_should_continue` instead, which additionally waits a
    live prep thread out before it gives up on an empty queue.
    """
    if state["llm_run_status"] in TERMINAL_RUN_STATUSES or not state["question_queue"]:
        return "aggregate"
    return "ask"


def _queue_probe(ctx: OrchestratorContext, state: WaitSessionState) -> bool | None:
    """Does the database still hold an unasked question for this session?

    ``None`` means the database could not be read at all (a pool closed under
    us at shutdown), which the caller must treat as "stop", never as "poll
    again". Uses the default limit so the MAX_SESSION_QUESTIONS cap is honoured
    -- passing ``limit=1`` would return [] as soon as one question was asked.
    """
    try:
        with ctx.db.connection() as conn:
            return bool(
                build_question_queue(
                    conn,
                    project_id=state["project_id"],
                    session_id=state["session_id"],
                )
            )
    except Exception:  # noqa: BLE001 -- a routing decision must never raise
        logger.exception("Queue probe failed session_id=%s", state["session_id"])
        return None


def _make_should_continue(
    ctx: OrchestratorContext,
) -> Callable[[WaitSessionState], Literal["ask", "aggregate"]]:
    """Build the prep-aware conditional edge installed after ``poll_llm_run``.

    Plain :func:`should_continue` ends the session the instant the queue
    empties. On a small workspace that happens seconds in, while the model lane
    still holds most of its budget, so questions that were about to land were
    thrown away. This variant re-reads the queue while prep runs.

    It returns ``"ask"`` only when the database actually yields a question:
    ``_node_select_next_question`` raises on an empty queue, so a hopeful
    ``"ask"`` would fail the whole session.
    """

    # Named ``should_continue`` on purpose: LangGraph derives the checkpointed
    # branch identifier from this callable's __name__, so renaming it would
    # strand checkpoints written by an earlier build.
    def should_continue(state: WaitSessionState) -> Literal["ask", "aggregate"]:
        if state["llm_run_status"] in TERMINAL_RUN_STATUSES:
            return "aggregate"
        if state["question_queue"]:
            return "ask"
        if ctx.prep is None:
            return "aggregate"

        session_id = state["session_id"]
        deadline = time.monotonic() + QUEUE_WAIT_TIMEOUT_S
        while True:
            # Read the flag before the probe: a prep thread that finishes
            # between the two must still have its last batch picked up.
            finished = ctx.prep.is_finished(session_id)
            found = _queue_probe(ctx, state)
            if found:
                logger.info("Prep landed a late question session_id=%s", session_id)
                return "ask"
            if found is None or finished:
                return "aggregate"
            if time.monotonic() >= deadline:
                logger.info(
                    "Stopped waiting for prep after %.0fs session_id=%s",
                    QUEUE_WAIT_TIMEOUT_S,
                    session_id,
                )
                return "aggregate"
            time.sleep(QUEUE_WAIT_POLL_S)

    return should_continue


def create_checkpointer(db_path: str | Any) -> tuple[SqliteSaver, sqlite3.Connection]:
    """Open a SqliteSaver on the same ``optimizer.db`` as application tables."""
    path = str(db_path)
    conn = sqlite3.connect(path, check_same_thread=False, timeout=30.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    saver = SqliteSaver(conn)
    saver.setup()
    return saver, conn


# ---------------------------------------------------------------------------
# Node implementations
# ---------------------------------------------------------------------------


_NO_QUESTION_REASONS: dict[str, str] = {
    "sketch_failed": "this workspace could not be read",
    "empty_workspace": "there are no files here to analyse",
    "no_api_key": "no API key is configured and local analysis found nothing to ask",
    "no_gateway": "local analysis found nothing to ask about this workspace",
    "lockdown": "the network policy is LOCKDOWN and local analysis found nothing to ask",
    "cancelled": "workspace analysis was cancelled",
    "cached": "every question for this workspace has already been answered",
    "prep_error": "workspace analysis failed",
    "deadline": "workspace analysis ran out of time",
    "model_unusable": "the model produced nothing usable about this workspace",
    "consent_unset": (
        "workspace analysis is not turned on yet (Settings ▸ Workspace analysis)"
    ),
    "consent_off": "workspace sharing is off, and local analysis found nothing to ask",
}


def _no_questions_message(handle: Any) -> str:
    """Explain an empty queue in one line, for the UI and the session report."""
    reason = str(getattr(handle, "degraded_reason", "") or "")
    detail = _NO_QUESTION_REASONS.get(reason)
    if detail is None:
        detail = (
            str(getattr(handle, "status", "") or "")
            or "workspace analysis produced no questions"
        )
    return f"No questions this session — {detail}."


def _node_prepare_questions(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    """Fill the queue from this workspace's analysis before any asking starts.

    Idempotent by design: a pre-filled queue (tests, or a resumed checkpoint)
    passes straight through, so resume never re-runs prep.
    """
    if state["question_queue"]:
        return {}

    handle: Any = None
    if ctx.prep is not None:
        handle = ctx.prep.await_first_tranche(state["session_id"])

    try:
        with ctx.db.connection() as conn:
            queue = build_question_queue(
                conn,
                project_id=state["project_id"],
                session_id=state["session_id"],
            )
    except sqlite3.Error as exc:
        raise OrchestratorError(f"prepare_questions failed: {exc}") from exc

    logger.info(
        "prepare_questions session_id=%s queued=%d",
        state["session_id"],
        len(queue),
    )
    if queue:
        return {"question_queue": queue, "phase": "WAITING", "error": None}

    # An empty queue stays legal -- prep degrades, it never fails -- but it must
    # not be silent. Without this the session runs to DONE, writes a profile
    # snapshot, and files a report saying "No questions were offered" with
    # nothing anywhere saying why. should_continue may still rescue it, in
    # which case select_next_question clears this again.
    message = _no_questions_message(handle)
    logger.warning(
        "prepare_questions produced nothing session_id=%s: %s",
        state["session_id"],
        message,
    )
    return {"question_queue": [], "phase": state["phase"], "error": message}


def _node_poll_llm_run(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    run_id = state["run_id"]
    try:
        with ctx.db.connection() as conn:
            row = conn.execute(
                "SELECT status FROM llm_runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
    except sqlite3.Error as exc:
        raise OrchestratorError(f"poll_llm_run failed: {exc}") from exc

    if row is None:
        raise OrchestratorError(f"Unknown run_id={run_id}")

    status: LlmRunStatus = row["status"]  # type: ignore[assignment]
    phase: SessionPhase = (
        "WAITING" if status not in TERMINAL_RUN_STATUSES else state["phase"]
    )
    logger.debug("poll_llm_run run_id=%s status=%s", run_id, status)
    return {"llm_run_status": status, "phase": phase}


def _node_select_next_question(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    queue = list(state["question_queue"])
    session_id = state["session_id"]

    # Prep keeps writing better questions while the user answers; pull them in
    # so a model-written question can displace a not-yet-asked derived one.
    # Unconditional on purpose. Gating this on "prep is still running" dropped
    # every question the model lane wrote *before* the first answer came back,
    # and after prep.forget() the handle is gone, so is_finished() returned
    # True for reasons that have nothing to do with the queue.
    if ctx.prep is not None:
        try:
            with ctx.db.connection() as conn:
                refreshed = build_question_queue(
                    conn, project_id=state["project_id"], session_id=session_id
                )
            if refreshed:
                queue = refreshed
        except sqlite3.Error:
            logger.exception("Queue refill failed session_id=%s", session_id)

    if not queue:
        raise OrchestratorError("select_next_question called with empty queue")
    item_id = queue.pop(0)

    try:
        with ctx.db.connection() as conn:
            position = conn.execute(
                "SELECT COUNT(*) AS n FROM session_question_log WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            log_question_offered(
                conn, session_id, item_id, int(position["n"] if position else 0)
            )
    except sqlite3.Error:
        logger.exception("Failed logging offered question=%s", item_id)

    if isinstance(ctx.answers, QueueAnswerPort):
        ctx.answers.set_pending_item(state["session_id"], item_id)
    else:
        with ctx._lock:
            ctx._raw_answers[f"pending:{state['session_id']}"] = {"item_id": item_id}
    logger.debug(
        "select_next_question session_id=%s item=%s remaining=%d",
        state["session_id"],
        item_id,
        len(queue),
    )
    # Clears any "no questions" message prepare_questions left behind: prep
    # landed one after all.
    return {"question_queue": queue, "phase": "ASKING", "error": None}


def _load_question_payload(
    ctx: OrchestratorContext, item_id: str
) -> dict[str, Any]:
    with ctx.db.connection() as conn:
        question = conn.execute(
            """
            SELECT question_id, prompt, category, multi_select, why_this_matters
            FROM mcq_questions
            WHERE question_id = ? AND active = 1
            """,
            (item_id,),
        ).fetchone()
        if question is None:
            raise OrchestratorError(f"Unknown question catalog id={item_id}")
        options = conn.execute(
            """
            SELECT option_id, label, profile_tag, sort_order
            FROM mcq_options
            WHERE question_id = ?
            ORDER BY sort_order ASC
            """,
            (item_id,),
        ).fetchall()
        return {
            "kind": "mcq",
            "item_id": item_id,
            "question_id": question["question_id"],
            "prompt": question["prompt"],
            "category": question["category"],
            "multi_select": bool(question["multi_select"]),
            "why_this_matters": question["why_this_matters"] or "",
            "options": [
                {
                    "option_id": o["option_id"],
                    "label": o["label"],
                    "profile_tag": o["profile_tag"],
                }
                for o in options
            ],
        }


def _node_present_question(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    session_id = state["session_id"]
    if isinstance(ctx.answers, QueueAnswerPort):
        item_id = ctx.answers.get_pending_item(session_id)
    else:
        with ctx._lock:
            pending = ctx._raw_answers.pop(f"pending:{session_id}", None)
        item_id = pending.get("item_id") if pending else None
    if not item_id:
        raise OrchestratorError(
            f"No pending question for session_id={session_id}"
        )

    payload = _load_question_payload(ctx, item_id)
    payload["session_id"] = session_id
    ctx.answers.emit_question(session_id, payload)
    raw = ctx.answers.wait_for_answer(
        session_id, timeout_s=ctx.answer_timeout_s
    )
    with ctx._lock:
        ctx._raw_answers[session_id] = {"item_id": item_id, "answer": raw}
    return {"phase": "ASKING"}


def _node_capture_response(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    session_id = state["session_id"]
    with ctx._lock:
        stash = ctx._raw_answers.pop(session_id, None)
    if not stash:
        raise OrchestratorError(
            f"No stashed answer for session_id={session_id}"
        )
    item_id = str(stash["item_id"])
    answer = stash["answer"]
    answered_at = _utc_now()
    deltas = list(state["answers_delta"])

    try:
        with ctx.db.connection() as conn:
            kind = str(answer.get("kind") or "")
            if kind == "skip":
                logger.info(
                    "capture_response skip session_id=%s item=%s",
                    session_id,
                    item_id,
                )
                set_question_outcome(conn, session_id, item_id, "skipped")
            else:
                question_id = str(answer.get("question_id", item_id))
                # Multi-select confirms arrive as one answer carrying
                # option_ids; legacy single-select payloads carry option_id.
                raw_ids = answer.get("option_ids")
                if raw_ids is None:
                    raw_ids = [answer["option_id"]]
                option_ids = [str(x) for x in raw_ids if str(x)]
                if not option_ids:
                    raise OrchestratorError(
                        f"MCQ answer for question_id={question_id} "
                        "carried no option ids"
                    )
                for option_id in option_ids:
                    opt = conn.execute(
                        """
                        SELECT profile_tag, question_id FROM mcq_options
                        WHERE option_id = ?
                        """,
                        (option_id,),
                    ).fetchone()
                    if opt is None or opt["question_id"] != question_id:
                        raise OrchestratorError(
                            f"option_id={option_id} does not belong to "
                            f"question_id={question_id}"
                        )
                    profile_tag = str(opt["profile_tag"])
                    conn.execute(
                        """
                        INSERT INTO mcq_responses (
                            session_id, question_id, option_id, answered_at
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (session_id, question_id, option_id, answered_at),
                    )
                    deltas.append(
                        {
                            "kind": "mcq",
                            "question_id": question_id,
                            "option_id": option_id,
                            "profile_tag": profile_tag,
                            "answered_at": answered_at,
                        }
                    )
                set_question_outcome(conn, session_id, item_id, "answered")
    except OrchestratorError:
        raise
    except (KeyError, TypeError, ValueError, sqlite3.Error) as exc:
        raise OrchestratorError(f"capture_response failed: {exc}") from exc

    if isinstance(ctx.answers, QueueAnswerPort):
        ctx.answers.clear_pending_item(session_id)
    logger.debug(
        "capture_response session_id=%s deltas=%d",
        session_id,
        len(deltas),
    )
    return {"answers_delta": deltas, "phase": "CAPTURING"}


def _routing_bucket(ctx: OrchestratorContext) -> dict[str, Any]:
    """Providers bucket for the snapshot, from the active routing profile."""
    if ctx.routing is None:
        return dict(_ZERO_COST_PROVIDERS)
    try:
        bucket = ctx.routing()
    except Exception:  # noqa: BLE001 -- routing must never fail a session
        logger.exception("routing callable failed; using the zero-cost default")
        return dict(_ZERO_COST_PROVIDERS)
    if not isinstance(bucket, dict) or not bucket.get("access_tier"):
        return dict(_ZERO_COST_PROVIDERS)
    return {
        "profile": str(bucket.get("profile") or DEFAULT_PROFILE),
        "access_tier": str(bucket["access_tier"]),
        "providers": [str(p) for p in (bucket.get("providers") or [])],
    }


def _empty_profile(conn: sqlite3.Connection) -> dict[str, Any]:
    """Fresh profile shell: the providers and budget buckets both start seeded.

    The budget bucket is mirrored from ``app_settings`` -- the only writer of
    the ceilings since the sliders were retired. ``GatewayService`` prefers the
    same setting and treats this copy as a fallback, so the two can never
    disagree about what the user actually authorised.
    """
    return {
        "providers": dict(_ZERO_COST_PROVIDERS),
        "budget": budget_bucket(conn),
        "codebase": {},
        "provenance": {"session_ids": [], "response_counts": {}},
    }


def _node_aggregate_profile(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    project_id = state["project_id"]
    session_id = state["session_id"]
    try:
        with ctx.db.connection() as conn:
            snap = conn.execute(
                """
                SELECT version, profile_json FROM profile_snapshots
                WHERE project_id = ?
                ORDER BY version DESC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            if snap is None:
                profile = _empty_profile(conn)
                prior_version = 0
            else:
                profile = json.loads(snap["profile_json"])
                prior_version = int(snap["version"])

            # The routing profile -- not a retired preference MCQ -- owns this
            # bucket, and it is re-stamped on every snapshot so a Settings-tab
            # profile switch shows up in the very next prompt and report.
            profile["providers"] = _routing_bucket(ctx)

            # One writer, one source: refresh the bucket on every fold so a
            # ceiling raised on the Settings tab reaches the next snapshot (and
            # the session report) instead of freezing at whatever the first
            # snapshot happened to capture.
            profile["budget"] = budget_bucket(conn)

            for delta in state["answers_delta"]:
                if delta.get("kind") != "mcq":
                    # Legacy slider deltas can still arrive from a checkpoint
                    # written before sliders were removed; ignore rather than
                    # KeyError on a replay.
                    continue
                tag = str(delta["profile_tag"])
                if ":" in tag:
                    # Codebase knowledge, namespaced knowledge_tag:answer_tag.
                    # It must never reach the provider fold -- that is exactly
                    # how "classified" and "sustained" ended up listed as LLM
                    # providers under the old catalog.
                    namespace, value = tag.split(":", 1)
                    bucket = profile.setdefault("codebase", {})
                    answers = list(bucket.get(namespace) or [])
                    if value not in answers:
                        answers.append(value)
                    bucket[namespace] = answers
                    continue
                # A non-namespaced tag can only come from a checkpoint written
                # before the preference questionnaire was retired. Routing is
                # owned by providers.toml now, so a replayed legacy tag must
                # not edit the bucket.
                logger.debug("Ignoring legacy non-namespaced profile_tag=%s", tag)

            prov = profile.setdefault("provenance", {})
            sids = list(prov.get("session_ids") or [])
            if session_id not in sids:
                sids.append(session_id)
            prov["session_ids"] = sids
            counts = dict(prov.get("response_counts") or {})
            counts[session_id] = len(state["answers_delta"])
            prov["response_counts"] = counts
    except (json.JSONDecodeError, sqlite3.Error, TypeError, ValueError) as exc:
        raise OrchestratorError(f"aggregate_profile failed: {exc}") from exc

    with ctx._lock:
        ctx._folded_profiles[session_id] = {
            "profile": profile,
            "prior_version": prior_version,
        }
    return {"phase": "AGGREGATING", "profile_version": prior_version}


def _node_persist_snapshot(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    session_id = state["session_id"]
    project_id = state["project_id"]
    with ctx._lock:
        folded = ctx._folded_profiles.pop(session_id, None)
    if folded is None:
        raise OrchestratorError(
            f"No folded profile for session_id={session_id}"
        )
    profile = folded["profile"]
    prior_version = int(folded["prior_version"])
    new_version = prior_version + 1
    profile_json = json.dumps(profile, sort_keys=True, separators=(",", ":"))
    try:
        with ctx.db.connection() as conn:
            conn.execute(
                """
                INSERT INTO profile_snapshots (
                    project_id, version, profile_json
                ) VALUES (?, ?, ?)
                """,
                (project_id, new_version, profile_json),
            )
    except sqlite3.Error as exc:
        raise OrchestratorError(f"persist_snapshot failed: {exc}") from exc

    with ctx._lock:
        ctx._folded_profiles[f"versions:{session_id}"] = {
            "prior": prior_version,
            "new": new_version,
        }
    logger.info(
        "persist_snapshot project_id=%s version=%d",
        project_id,
        new_version,
    )
    return {"profile_version": new_version, "phase": "SNAPSHOT"}


def _node_finalize_session(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict[str, Any]:
    session_id = state["session_id"]
    with ctx._lock:
        versions = ctx._folded_profiles.pop(f"versions:{session_id}", None)
    prior = int(versions["prior"]) if versions else max(0, state["profile_version"] - 1)
    new = int(versions["new"]) if versions else state["profile_version"]
    try:
        ctx.memory.finalize_session(
            session_id=session_id,
            project_id=state["project_id"],
            run_id=state["run_id"],
            answers_delta=state["answers_delta"],
            prior_profile_version=prior,
            new_profile_version=new,
        )
    except Exception as exc:
        raise OrchestratorError(f"finalize_session failed: {exc}") from exc

    # Fire-and-forget codebase-brief regeneration (daemon thread; never blocks
    # DONE). Rewrites CODEBASE.md from this project's active knowledge.
    if ctx.reporter is not None:
        ctx.reporter.schedule(
            session_id=session_id,
            run_id=state["run_id"],
            note=str(state.get("error") or ""),
        )

    # ``error`` is deliberately NOT cleared here. It used to be, which wiped the
    # "no questions" reason out of the last streamed chunk before _run_graph
    # could read it.
    return {"phase": "DONE"}


def build_wait_session_graph(
    ctx: OrchestratorContext,
    *,
    checkpointer: SqliteSaver | None = None,
    interrupt_after: Sequence[str] | None = None,
) -> CompiledStateGraph:
    """Compile ``wait_session_graph`` with optional SqliteSaver checkpointer."""

    def bind(fn: Callable[[OrchestratorContext, WaitSessionState], dict[str, Any]]):
        def _node(state: WaitSessionState) -> dict[str, Any]:
            return fn(ctx, state)

        return _node

    builder: StateGraph = StateGraph(WaitSessionState)
    builder.add_node("prepare_questions", bind(_node_prepare_questions))
    builder.add_node("poll_llm_run", bind(_node_poll_llm_run))
    builder.add_node("select_next_question", bind(_node_select_next_question))
    builder.add_node("present_question", bind(_node_present_question))
    builder.add_node("capture_response", bind(_node_capture_response))
    builder.add_node("aggregate_profile", bind(_node_aggregate_profile))
    builder.add_node("persist_snapshot", bind(_node_persist_snapshot))
    builder.add_node("finalize_session", bind(_node_finalize_session))

    builder.add_edge(START, "prepare_questions")
    builder.add_edge("prepare_questions", "poll_llm_run")
    builder.add_conditional_edges(
        "poll_llm_run",
        _make_should_continue(ctx),
        {"ask": "select_next_question", "aggregate": "aggregate_profile"},
    )
    builder.add_edge("select_next_question", "present_question")
    builder.add_edge("present_question", "capture_response")
    builder.add_edge("capture_response", "poll_llm_run")
    builder.add_edge("aggregate_profile", "persist_snapshot")
    builder.add_edge("persist_snapshot", "finalize_session")
    builder.add_edge("finalize_session", END)

    compile_kwargs: dict[str, Any] = {}
    if checkpointer is not None:
        compile_kwargs["checkpointer"] = checkpointer
    if interrupt_after is not None:
        compile_kwargs["interrupt_after"] = list(interrupt_after)
    return builder.compile(**compile_kwargs)