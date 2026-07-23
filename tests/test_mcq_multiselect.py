"""Multi-select MCQ answers travel as one payload and land as N responses."""

from __future__ import annotations

import json

from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.models import WaitSessionState
from backend.orchestrator import (
    OrchestratorContext,
    QueueAnswerPort,
    build_wait_session_graph,
)
from backend.question_gen import DraftOption, DraftQuestion, persist_questions
from backend.session_store import utc_now


def _multi_select_question(
    db: DatabaseManager, project_id: str, session_id: str
) -> str:
    draft = DraftQuestion(
        prompt="Which directories under promptRemedy hold hand-written code?",
        knowledge_tag="ownership",
        multi_select=True,
        why_this_matters="Marks which trees are safe to edit by hand.",
        options=(
            DraftOption(label="backend/", answer_tag="backend_dir"),
            DraftOption(label="qml/", answer_tag="qml_dir"),
            DraftOption(label="tests/", answer_tag="tests_dir"),
        ),
        origin="generated",
        weight=1.0,
    )
    with db.connection() as conn:
        ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fp",
            drafts=[draft],
            now=utc_now(),
        )
    return ids[0]


def test_multiselect_confirm_records_every_option(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    run_id, session_id = run_session
    question_id = _multi_select_question(db, project_id, session_id)

    with db.connection() as conn:
        option_rows = conn.execute(
            """
            SELECT option_id, profile_tag FROM mcq_options
            WHERE question_id = ?
            ORDER BY sort_order ASC
            LIMIT 2
            """,
            (question_id,),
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
            "question_id": question_id,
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
        "question_queue": [question_id],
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
            (session_id, question_id),
        ).fetchall()
        snap = conn.execute(
            """
            SELECT profile_json FROM profile_snapshots
            WHERE project_id = ? ORDER BY version DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        knowledge = conn.execute(
            """
            SELECT answer_tag FROM project_knowledge
            WHERE project_id = ? AND status = 'active'
            ORDER BY answer_tag ASC
            """,
            (project_id,),
        ).fetchall()
    assert {str(r["option_id"]) for r in rows} == set(picked_ids)

    profile = json.loads(str(snap["profile_json"]))
    # Every picked tag is namespaced, so it lands under codebase -- never in
    # the provider list.
    assert all(":" in tag for tag in picked_tags)
    assert set(profile["codebase"]["ownership"]) == {
        tag.split(":", 1)[1] for tag in picked_tags
    }
    assert profile.get("providers", {}).get("providers") == []
    # Multi-select writes one durable fact per selected option.
    assert [str(r["answer_tag"]) for r in knowledge] == ["backend_dir", "qml_dir"]
