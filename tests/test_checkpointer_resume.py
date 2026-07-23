"""Crash-resume smoke: SqliteSaver mid-session, reopen, finish to DONE."""

from __future__ import annotations

import threading
import time

import pytest

from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.models import WaitSessionState
from backend.orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    build_wait_session_graph,
    create_checkpointer,
)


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
        port.push_answer(
            session_id,
            {
                "kind": "mcq",
                "question_id": q.get("question_id", item_id),
                "option_id": options[0]["option_id"] if options else "",
            },
        )


@pytest.mark.slow
def test_checkpointer_resume_after_capture(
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

    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=port,
        answer_timeout_s=15.0,
    )
    config = {"configurable": {"thread_id": session_id}}
    initial: WaitSessionState = {
        "session_id": session_id,
        "project_id": project_id,
        "run_id": run_id,
        "llm_run_status": "running",
        "phase": "WAITING",
        # A pre-filled queue passes straight through prepare_questions, which
        # is what makes resume skip prep entirely.
        "question_queue": list(codebase_questions),
        "answers_delta": [],
        "profile_version": 0,
        "error": None,
    }

    saver, cp_conn = create_checkpointer(db.db_path)
    try:
        graph = build_wait_session_graph(
            ctx,
            checkpointer=saver,
            interrupt_after=["capture_response"],
        )
        # First leg: ask + capture first slider, then interrupt.
        list(graph.stream(initial, config, stream_mode="values"))
        mid = graph.get_state(config)
        assert mid.values.get("phase") == "CAPTURING"
        assert len(mid.values.get("answers_delta") or []) == 1
        assert len(mid.values.get("question_queue") or []) == 1
    finally:
        cp_conn.close()

    # Simulate process crash: drop graph/saver, reopen checkpointer.
    saver2, cp_conn2 = create_checkpointer(db.db_path)
    try:
        graph2 = build_wait_session_graph(ctx, checkpointer=saver2)
        final: dict | None = None
        for event in graph2.stream(None, config, stream_mode="values"):
            final = event
        assert final is not None
        assert final["phase"] == "DONE"
        assert final["profile_version"] >= 1
        assert len(final.get("answers_delta") or []) == 2
    finally:
        stop.set()
        worker.join(timeout=2.0)
        cp_conn2.close()
