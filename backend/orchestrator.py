"""LangGraph wait-session orchestrator for the Wait-Time Optimizer.

Builds ``wait_session_graph`` with SqliteSaver checkpoints in the same
``optimizer.db`` file as application tables. Nodes poll the LLM run, drive the
ask-capture loop through an :class:`AnswerPort`, aggregate profile snapshots,
and finalize via :class:`MemoryManager`.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from queue import Empty, Queue
from typing import Any, Callable, Literal, Protocol, Sequence

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from .database import DatabaseManager
from .memory import MemoryManager
from .models import LlmRunStatus, SessionPhase, WaitSessionState
from .reporter import ReportGenerator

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
    # Transient capture stash (not part of WaitSessionState / checkpoints).
    _raw_answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    _folded_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def should_continue(state: WaitSessionState) -> Literal["ask", "aggregate"]:
    """Conditional edge after ``poll_llm_run``."""
    if state["llm_run_status"] in TERMINAL_RUN_STATUSES or not state["question_queue"]:
        return "aggregate"
    return "ask"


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
    if not queue:
        raise OrchestratorError("select_next_question called with empty queue")
    item_id = queue.pop(0)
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
    return {"question_queue": queue, "phase": "ASKING"}


def _load_question_payload(
    ctx: OrchestratorContext, item_id: str
) -> dict[str, Any]:
    with ctx.db.connection() as conn:
        slider = conn.execute(
            """
            SELECT slider_key, label, min_value, max_value, step, unit,
                   default_value, category
            FROM slider_definitions
            WHERE slider_key = ? AND active = 1
            """,
            (item_id,),
        ).fetchone()
        if slider is not None:
            return {
                "kind": "slider",
                "item_id": item_id,
                "slider_key": slider["slider_key"],
                "label": slider["label"],
                "min_value": slider["min_value"],
                "max_value": slider["max_value"],
                "step": slider["step"],
                "unit": slider["unit"],
                "default_value": slider["default_value"],
                "category": slider["category"],
            }
        question = conn.execute(
            """
            SELECT question_id, prompt, category, multi_select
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


def _validate_slider(
    conn: sqlite3.Connection, slider_key: str, value: float
) -> None:
    row = conn.execute(
        """
        SELECT min_value, max_value, step FROM slider_definitions
        WHERE slider_key = ? AND active = 1
        """,
        (slider_key,),
    ).fetchone()
    if row is None:
        raise OrchestratorError(f"Unknown slider_key={slider_key}")
    if value < float(row["min_value"]) or value > float(row["max_value"]):
        raise OrchestratorError(
            f"Slider {slider_key} value {value} out of range "
            f"[{row['min_value']}, {row['max_value']}]"
        )
    step = float(row["step"])
    if step > 0:
        # Allow floating error around step grid from min.
        offset = value - float(row["min_value"])
        steps = round(offset / step)
        if abs(offset - steps * step) > 1e-6:
            raise OrchestratorError(
                f"Slider {slider_key} value {value} not aligned to step {step}"
            )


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
            elif kind == "slider" or "value" in answer:
                slider_key = str(answer.get("slider_key", item_id))
                value = float(answer["value"])
                _validate_slider(conn, slider_key, value)
                conn.execute(
                    """
                    INSERT INTO slider_responses (
                        session_id, slider_key, value, answered_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (session_id, slider_key, value, answered_at),
                )
                deltas.append(
                    {
                        "kind": "slider",
                        "slider_key": slider_key,
                        "value": value,
                        "answered_at": answered_at,
                    }
                )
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


def _empty_profile(conn: sqlite3.Connection) -> dict[str, Any]:
    sliders = conn.execute(
        """
        SELECT slider_key, default_value, category FROM slider_definitions
        WHERE active = 1
        """
    ).fetchall()
    budget: dict[str, Any] = {}
    service: dict[str, Any] = {}
    quality: dict[str, Any] = {}
    for row in sliders:
        bucket = {
            "budget": budget,
            "service": service,
            "quality": quality,
        }.get(row["category"], budget)
        bucket[row["slider_key"]] = row["default_value"]
    return {
        "providers": {"access_tier": "free_only", "providers": []},
        "budget": budget,
        "service": service,
        "quality": quality,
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

            for delta in state["answers_delta"]:
                if delta.get("kind") == "slider":
                    key = str(delta["slider_key"])
                    value = float(delta["value"])
                    cat_row = conn.execute(
                        "SELECT category FROM slider_definitions WHERE slider_key = ?",
                        (key,),
                    ).fetchone()
                    cat = cat_row["category"] if cat_row else "budget"
                    profile.setdefault(cat, {})[key] = value
                elif delta.get("kind") == "mcq":
                    tag = str(delta["profile_tag"])
                    providers = profile.setdefault("providers", {})
                    if tag in {"free_only", "byok", "mixed"}:
                        providers["access_tier"] = tag
                    else:
                        plist = list(providers.get("providers") or [])
                        if tag not in plist:
                            plist.append(tag)
                        providers["providers"] = plist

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

    # Fire-and-forget architectural report (daemon thread; never blocks DONE).
    if ctx.reporter is not None:
        ctx.reporter.schedule(session_id=session_id, run_id=state["run_id"])

    return {"phase": "DONE", "error": None}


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
    builder.add_node("poll_llm_run", bind(_node_poll_llm_run))
    builder.add_node("select_next_question", bind(_node_select_next_question))
    builder.add_node("present_question", bind(_node_present_question))
    builder.add_node("capture_response", bind(_node_capture_response))
    builder.add_node("aggregate_profile", bind(_node_aggregate_profile))
    builder.add_node("persist_snapshot", bind(_node_persist_snapshot))
    builder.add_node("finalize_session", bind(_node_finalize_session))

    builder.add_edge(START, "poll_llm_run")
    builder.add_conditional_edges(
        "poll_llm_run",
        should_continue,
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