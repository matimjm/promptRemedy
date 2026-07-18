"""Wait-session graph happy path via QueueAnswerPort."""

from __future__ import annotations

import threading
import time

from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.models import WaitSessionState
from backend.orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    build_wait_session_graph,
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
        if q.get("kind") == "slider":
            port.push_answer(
                session_id,
                {
                    "kind": "slider",
                    "slider_key": q.get("slider_key", item_id),
                    "value": float(q.get("default_value", 0)),
                },
            )
        else:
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
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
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
    graph = build_wait_session_graph(ctx)
    initial: WaitSessionState = {
        "session_id": session_id,
        "project_id": project_id,
        "run_id": run_id,
        "llm_run_status": "running",
        "phase": "WAITING",
        "question_queue": ["monthly_cost_ceiling"],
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
            SELECT version FROM profile_snapshots
            WHERE project_id = ? ORDER BY version DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        responses = conn.execute(
            """
            SELECT COUNT(*) AS n FROM slider_responses
            WHERE session_id = ? AND slider_key = 'monthly_cost_ceiling'
            """,
            (session_id,),
        ).fetchone()["n"]
    assert snap is not None
    assert int(snap["version"]) >= 1
    assert int(responses) == 1
