"""Multi-select MCQ answers travel as one payload and land as N responses."""

from __future__ import annotations

from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.models import WaitSessionState
from backend.orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    build_wait_session_graph,
)

_QUESTION_ID = "preferred_providers"  # seeded multi_select catalog question


def test_multiselect_confirm_records_every_option(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    run_id, session_id = run_session
    with db.connection() as conn:
        option_rows = conn.execute(
            """
            SELECT option_id, profile_tag FROM mcq_options
            WHERE question_id = ?
            ORDER BY sort_order ASC
            LIMIT 2
            """,
            (_QUESTION_ID,),
        ).fetchall()
    assert len(option_rows) == 2
    picked_ids = [str(r["option_id"]) for r in option_rows]
    picked_tags = {str(r["profile_tag"]) for r in option_rows}

    port = QueueAnswerPort()
    # One answer for the whole confirm; queued before the graph asks.
    port.push_answer(
        session_id,
        {
            "kind": "mcq",
            "question_id": _QUESTION_ID,
            "option_ids": picked_ids,
        },
    )

    ctx = OrchestratorContext(
        db=db,
        memory=MemoryManager(db),
        answers=port,
        answer_timeout_s=10.0,
    )
    graph = build_wait_session_graph(ctx)
    initial: WaitSessionState = {
        "session_id": session_id,
        "project_id": project_id,
        "run_id": run_id,
        "llm_run_status": "running",
        "phase": "WAITING",
        "question_queue": [_QUESTION_ID],
        "answers_delta": [],
        "profile_version": 0,
        "error": None,
    }
    final: dict | None = None
    for event in graph.stream(initial, stream_mode="values"):
        final = event

    assert final is not None
    assert final["phase"] == "DONE"
    mcq_deltas = [d for d in final["answers_delta"] if d.get("kind") == "mcq"]
    assert {d["option_id"] for d in mcq_deltas} == set(picked_ids)

    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT option_id FROM mcq_responses
            WHERE session_id = ? AND question_id = ?
            """,
            (session_id, _QUESTION_ID),
        ).fetchall()
        snap = conn.execute(
            """
            SELECT profile_json FROM profile_snapshots
            WHERE project_id = ? ORDER BY version DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
    assert {str(r["option_id"]) for r in rows} == set(picked_ids)

    import json

    profile = json.loads(str(snap["profile_json"]))
    recorded = set(profile.get("providers", {}).get("providers") or [])
    # access-tier tags fold elsewhere; provider tags must all be present.
    assert picked_tags <= recorded | {"free_only", "byok", "mixed"}
