"""Wait-session graph happy path via QueueAnswerPort."""

from __future__ import annotations

import json
import threading
import time

import pytest

from backend import orchestrator
from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.models import WaitSessionState
from backend.orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    _node_aggregate_profile,
    _node_persist_snapshot,
    _node_select_next_question,
    build_wait_session_graph,
)
from backend.question_gen import DraftOption, DraftQuestion, persist_questions
from backend.session_store import utc_now


def _answer_loop(
    port: QueueAnswerPort,
    session_id: str,
    stop: threading.Event,
) -> None:
    seen: set[str] = set()
    while not stop.is_set():
        q = port.last_question(session_id)
        if q is None:
            time.sleep(0.01)
            continue
        item_id = str(q.get("item_id") or "")
        if not item_id or item_id in seen:
            time.sleep(0.01)
            continue
        seen.add(item_id)
        options = q.get("options") or []
        option_id = options[0]["option_id"] if options else ""
        port.push_answer(
            session_id,
            {
                "kind": "mcq",
                "question_id": q.get("question_id", item_id),
                "option_id": option_id,
            },
        )


def test_graph_reaches_done_and_persists_snapshot(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    codebase_questions: list[str],
) -> None:
    run_id, session_id = run_session
    port = QueueAnswerPort()
    stop = threading.Event()
    worker = threading.Thread(
        target=_answer_loop,
        args=(port, session_id, stop),
        daemon=True,
    )
    worker.start()

    # No prep: the conditional edge short-circuits to its prep-unaware rule, so
    # this is also the standing guard for the `ctx.prep is None` fallback.
    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=port,
        answer_timeout_s=15.0,
    )
    graph = build_wait_session_graph(ctx)
    initial: WaitSessionState = {
        "session_id": session_id,
        "project_id": project_id,
        "run_id": run_id,
        "llm_run_status": "running",
        "phase": "WAITING",
        "question_queue": [codebase_questions[0]],
        "answers_delta": [],
        "profile_version": 0,
        "error": None,
    }
    try:
        final: dict | None = None
        for event in graph.stream(initial, stream_mode="values"):
            final = event
        assert final is not None
        assert final["phase"] == "DONE"
        assert final["profile_version"] >= 1
    finally:
        stop.set()
        worker.join(timeout=2.0)

    with db.connection() as conn:
        snap = conn.execute(
            """
            SELECT version, profile_json FROM profile_snapshots
            WHERE project_id = ? ORDER BY version DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        responses = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_responses WHERE session_id = ?",
            (session_id,),
        ).fetchone()["n"]
        knowledge = conn.execute(
            """
            SELECT knowledge_tag, answer_tag FROM project_knowledge
            WHERE project_id = ? AND status = 'active'
            """,
            (project_id,),
        ).fetchall()
        outcome = conn.execute(
            "SELECT outcome FROM session_question_log WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        profile = json.loads(snap["profile_json"])
    assert snap is not None
    assert int(snap["version"]) >= 1
    assert int(responses) == 1
    assert outcome["outcome"] == "answered"
    # The answer becomes durable codebase knowledge, not a provider constraint.
    assert [(r["knowledge_tag"], r["answer_tag"]) for r in knowledge] == [
        ("architecture", "yes_it_may")
    ]
    assert profile["codebase"] == {"architecture": ["yes_it_may"]}
    # No routing callable on a bare context: the zero-cost posture, in full.
    assert profile["providers"] == {
        "profile": "test-free",
        "access_tier": "free_only",
        "providers": [],
    }


# ---------------------------------------------------------------------------
# Prep-aware queue lifecycle
# ---------------------------------------------------------------------------


class _StubHandle:
    """The subset of PrepHandle the graph reads."""

    def __init__(self, degraded_reason: str | None = None, status: str = "") -> None:
        self.degraded_reason = degraded_reason
        self.status = status


class _StubPrep:
    """PrepService stand-in: only ``await_first_tranche`` and ``is_finished``."""

    def __init__(self, *, finished: bool = True, handle: _StubHandle | None = None):
        self._finished = finished
        self.handle = handle if handle is not None else _StubHandle()

    def await_first_tranche(self, session_id: str) -> _StubHandle:
        del session_id
        return self.handle

    def is_finished(self, session_id: str) -> bool:
        del session_id
        return self._finished


def _question(prompt: str, rule_id: str) -> DraftQuestion:
    return DraftQuestion(
        prompt=prompt,
        knowledge_tag="architecture",
        multi_select=False,
        why_this_matters="",
        options=(
            DraftOption(label="Yes, it may", answer_tag="yes_it_may"),
            DraftOption(label="No, never", answer_tag="no_never"),
        ),
        origin="generated",
        weight=1.0,
        rule_id=rule_id,
    )


def _state(
    project_id: str, run_id: str, session_id: str, queue: list[str]
) -> WaitSessionState:
    return {
        "session_id": session_id,
        "project_id": project_id,
        "run_id": run_id,
        "llm_run_status": "running",
        "phase": "WAITING",
        "question_queue": list(queue),
        "answers_delta": [],
        "profile_version": 0,
        "error": None,
    }


def test_select_next_question_refills_after_prep_finished(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    codebase_questions: list[str],
) -> None:
    """A finished prep must not stop the node picking up what prep already wrote.

    The refill used to be gated on ``not ctx.prep.is_finished(...)``, which
    discarded every question the model lane landed *before* the first answer
    came back -- and, after ``prep.forget()``, returned True for reasons that
    have nothing to do with the queue. With the gate in place this call raises
    ``OrchestratorError('select_next_question called with empty queue')``.
    """
    run_id, session_id = run_session
    assert codebase_questions  # rows exist in the database, not in the state
    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=QueueAnswerPort(),
        prep=_StubPrep(finished=True),
    )
    out = _node_select_next_question(ctx, _state(project_id, run_id, session_id, []))
    assert out["phase"] == "ASKING"
    assert out["error"] is None


def test_session_waits_for_a_late_model_question(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
) -> None:
    """The graph holds an empty queue open while prep is still writing.

    Prep blocks ``prepare_questions`` for at most FIRST_TRANCHE_TIMEOUT_S but
    keeps its own 75s budget. Without the bounded wait the conditional edge
    aggregated the instant the queue came back empty, so on a small workspace
    the session ended while the model lane was mid-flight and the questions it
    was about to write were thrown away -- session_question_log stays at 0.
    """
    run_id, session_id = run_session
    prep = _StubPrep(finished=False)

    def _late_writer() -> None:
        time.sleep(0.4)
        with db.connection() as conn:
            persist_questions(
                conn,
                project_id=project_id,
                session_id=session_id,
                sketch_fingerprint="fp-late",
                drafts=[_question("Does backend/prep.py own the model lane?", "late")],
                now=utc_now(),
            )
        prep._finished = True

    port = QueueAnswerPort()
    stop = threading.Event()
    answerer = threading.Thread(
        target=_answer_loop, args=(port, session_id, stop), daemon=True
    )
    answerer.start()
    writer = threading.Thread(target=_late_writer, daemon=True)
    writer.start()

    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=port,
        answer_timeout_s=15.0,
        prep=prep,
    )
    graph = build_wait_session_graph(ctx)
    try:
        final: dict | None = None
        for event in graph.stream(
            _state(project_id, run_id, session_id, []), stream_mode="values"
        ):
            final = event
    finally:
        stop.set()
        answerer.join(timeout=2.0)
        writer.join(timeout=2.0)

    assert final is not None
    assert final["phase"] == "DONE"
    with db.connection() as conn:
        offered = conn.execute(
            "SELECT COUNT(*) AS n FROM session_question_log WHERE session_id = ?",
            (session_id,),
        ).fetchone()["n"]
    assert int(offered) == 1


def test_should_continue_never_asks_with_an_empty_database(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait must give up cleanly, never route a hopeful "ask".

    ``_node_select_next_question`` raises on an empty queue, so an optimistic
    "ask" would fail the whole session rather than end it. The edge only asks
    once the database actually yields a question.
    """
    monkeypatch.setattr(orchestrator, "QUEUE_WAIT_TIMEOUT_S", 0.5)
    run_id, session_id = run_session
    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=QueueAnswerPort(),
        prep=_StubPrep(finished=False),  # never finishes, never writes
    )
    graph = build_wait_session_graph(ctx)
    final: dict | None = None
    for event in graph.stream(
        _state(project_id, run_id, session_id, []), stream_mode="values"
    ):
        final = event
    assert final is not None
    assert final["phase"] == "DONE"


def test_empty_queue_carries_its_reason_to_done(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
) -> None:
    """A session with nothing to ask says why, all the way through to DONE.

    Two erasures had to be fixed for this to hold: ``prepare_questions`` never
    set ``error`` at all, and ``finalize_session`` returned ``error: None``.
    WaitSessionState is a plain TypedDict with no reducers, so last-value-wins
    would have wiped the reason out of the final streamed chunk even once
    prepare_questions started writing it.
    """
    run_id, session_id = run_session
    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=QueueAnswerPort(),
        prep=_StubPrep(
            finished=True, handle=_StubHandle(degraded_reason="empty_workspace")
        ),
    )
    graph = build_wait_session_graph(ctx)
    final: dict | None = None
    for event in graph.stream(
        _state(project_id, run_id, session_id, []), stream_mode="values"
    ):
        final = event
    assert final is not None
    assert final["phase"] == "DONE"
    assert "no files" in (final["error"] or "")


# ---------------------------------------------------------------------------
# Routing bucket on the profile snapshot
# ---------------------------------------------------------------------------


def _fold_and_persist(
    ctx: OrchestratorContext, state: WaitSessionState
) -> dict:
    """Run aggregate → persist and return the stored profile_json."""
    _node_aggregate_profile(ctx, state)
    _node_persist_snapshot(ctx, state)
    with ctx.db.connection() as conn:
        row = conn.execute(
            """
            SELECT profile_json FROM profile_snapshots
            WHERE project_id = ? ORDER BY version DESC LIMIT 1
            """,
            (state["project_id"],),
        ).fetchone()
    return json.loads(row["profile_json"])


def test_snapshot_records_the_active_routing_profile(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
) -> None:
    """The bucket follows providers.toml, not a retired preference answer.

    It used to be seeded `free_only` and only ever edited by a non-namespaced
    profile_tag -- a tag nothing has written since the questionnaire was
    retired -- so the snapshot (and reporter.py's Routing line) claimed
    `free_only` no matter which profile was actually live.
    """
    run_id, session_id = run_session
    bucket = {
        "profile": "default",
        "access_tier": "mixed",
        "providers": ["groq", "anthropic"],
    }
    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=QueueAnswerPort(),
        routing=lambda: dict(bucket),
    )
    profile = _fold_and_persist(ctx, _state(project_id, run_id, session_id, []))
    assert profile["providers"] == bucket


def test_snapshot_defaults_to_zero_cost_without_routing(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
) -> None:
    """A context with no routing wired must never invent paid reach."""
    run_id, session_id = run_session
    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=QueueAnswerPort(),
    )
    profile = _fold_and_persist(ctx, _state(project_id, run_id, session_id, []))
    assert profile["providers"] == {
        "profile": "test-free",
        "access_tier": "free_only",
        "providers": [],
    }


def test_snapshot_falls_back_to_zero_cost_when_routing_raises(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
) -> None:
    """A broken routing callable degrades; it never fails the session."""
    run_id, session_id = run_session

    def _boom() -> dict:
        raise RuntimeError("providers.toml went away")

    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=QueueAnswerPort(),
        routing=_boom,
    )
    profile = _fold_and_persist(ctx, _state(project_id, run_id, session_id, []))
    assert profile["providers"]["access_tier"] == "free_only"
