"""session_store pure SQL helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.database import DatabaseManager
from backend.memory import KNOWLEDGE_RECONFIRM_DAYS
from backend.question_gen import DraftOption, DraftQuestion, persist_questions
from backend.session_store import (
    build_question_queue,
    ensure_project,
    insert_optimizer_run,
    insert_run_session,
    log_question_offered,
    project_id_for_workspace,
    utc_now,
)


def _draft(prompt: str, tag: str = "architecture", rule_id: str = "r1") -> DraftQuestion:
    return DraftQuestion(
        prompt=prompt,
        knowledge_tag=tag,
        multi_select=False,
        why_this_matters="",
        options=(
            DraftOption(label="Yes", answer_tag="yes_option"),
            DraftOption(label="No", answer_tag="no_option"),
        ),
        origin="derived",
        weight=0.5,
        rule_id=rule_id,
    )


def test_ensure_project_stable_id(db: DatabaseManager, tmp_path: Path) -> None:
    workspace = tmp_path / "my-project"
    workspace.mkdir()
    with db.connection() as conn:
        a = ensure_project(conn, str(workspace))
        b = ensure_project(conn, str(workspace))
        assert a == b
        assert a == project_id_for_workspace(str(workspace))
        row = conn.execute(
            "SELECT name FROM projects WHERE project_id = ?", (a,)
        ).fetchone()
        assert row["name"] == "my-project"


def test_insert_run_session_rows(db: DatabaseManager, project_id: str) -> None:
    with db.connection() as conn:
        run_id, session_id = insert_run_session(conn, project_id)
        run = conn.execute(
            "SELECT status, provider FROM llm_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        session = conn.execute(
            "SELECT phase, run_id FROM wait_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    assert run["status"] == "running"
    assert run["provider"] == "external:cursor"
    assert session["phase"] == "WAITING"
    assert session["run_id"] == run_id


def test_insert_optimizer_run(db: DatabaseManager, project_id: str) -> None:
    with db.connection() as conn:
        run_id = insert_optimizer_run(conn, project_id, "abc123")
        row = conn.execute(
            "SELECT provider, prompt_hash, model FROM llm_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
    assert row["provider"] == "test-free"
    assert row["prompt_hash"] == "abc123"
    assert row["model"] == "pending"


def test_queue_is_empty_before_any_analysis(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """The retired preference seeds must never reach a wait session."""
    _run_id, session_id = run_session
    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
        seeds = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_questions WHERE origin = 'seed'"
        ).fetchone()
    assert queue == []
    assert int(seeds["n"]) == 4  # present, but inactive and project-less


def test_queue_returns_generated_before_derived(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    _run_id, session_id = run_session
    generated = DraftQuestion(
        prompt="Does backend/orchestrator.py own every graph node?",
        knowledge_tag="architecture",
        multi_select=False,
        why_this_matters="",
        options=(
            DraftOption(label="Yes", answer_tag="yes_option"),
            DraftOption(label="No", answer_tag="no_option"),
        ),
        origin="generated",
        weight=1.0,
    )
    with db.connection() as conn:
        persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fp",
            drafts=[_draft("Is qml/ allowed to import from backend/?"), generated],
            now=utc_now(),
        )
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
        first = conn.execute(
            "SELECT origin FROM mcq_questions WHERE question_id = ?", (queue[0],)
        ).fetchone()
    assert len(queue) == 2
    assert first["origin"] == "generated"


def test_offered_questions_leave_the_queue(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    _run_id, session_id = run_session
    with db.connection() as conn:
        ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fp",
            drafts=[
                _draft("Is qml/ allowed to import from backend/?", rule_id="a"),
                _draft("Is main.py the only entrypoint for promptRemedy?", rule_id="b"),
            ],
            now=utc_now(),
        )
        log_question_offered(conn, session_id, ids[0], 0)
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
    assert ids[0] not in queue
    assert ids[1] in queue


def test_generated_questions_reach_a_later_session(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """A model-written question outlives the session whose prep wrote it.

    ``mcq_questions.session_id`` is provenance, never a filter. When the queue
    matched on it, every ``origin='generated'`` row became unreachable the
    moment its session ended -- so the expensive lane wrote questions once and
    nobody was ever asked them, while prep still counted those rows and
    reported "cached" forever after.
    """
    _run_id, session_id = run_session
    generated = DraftQuestion(
        prompt="Does backend/orchestrator.py own every graph node?",
        knowledge_tag="architecture",
        multi_select=False,
        why_this_matters="",
        options=(
            DraftOption(label="Yes", answer_tag="yes_option"),
            DraftOption(label="No", answer_tag="no_option"),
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
            drafts=[generated],
            now=utc_now(),
        )
        stamped = conn.execute(
            "SELECT session_id FROM mcq_questions WHERE question_id = ?", (ids[0],)
        ).fetchone()
        _, later_session = insert_run_session(conn, project_id)
        queue = build_question_queue(
            conn, project_id=project_id, session_id=later_session
        )
    # The provenance stamp is still written -- it is simply not consulted.
    assert stamped["session_id"] == session_id
    assert ids[0] in queue


def _insert_knowledge(
    conn,
    *,
    knowledge_id: str,
    project_id: str,
    question_id: str,
    last_confirmed: str,
    status: str = "active",
) -> None:
    conn.execute(
        """
        INSERT INTO project_knowledge (
            knowledge_id, project_id, question_id, knowledge_tag,
            question_text, answer_label, answer_tag, statement, value_json,
            first_seen, last_confirmed, status
        ) VALUES (?, ?, ?, 'architecture', 'q', 'a', 'yes_option', 's', '{}',
                  ?, ?, ?)
        """,
        (
            knowledge_id,
            project_id,
            question_id,
            last_confirmed,
            last_confirmed,
            status,
        ),
    )


def _days_ago(days: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(days=days)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def test_recently_answered_questions_stay_out_of_the_queue(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """Answering suppresses a question for KNOWLEDGE_RECONFIRM_DAYS, not forever."""
    _run_id, session_id = run_session
    with db.connection() as conn:
        ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fp",
            drafts=[_draft("Is qml/ allowed to import from backend/?")],
            now=utc_now(),
        )
        _insert_knowledge(
            conn,
            knowledge_id="k1",
            project_id=project_id,
            question_id=ids[0],
            last_confirmed=utc_now(),
        )
        # A later session in the same project must not re-offer it yet.
        _, later_session = insert_run_session(conn, project_id)
        queue = build_question_queue(
            conn, project_id=project_id, session_id=later_session
        )
    assert queue == []


def test_stale_answers_return_to_the_queue(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """Past the window an answer is offered again so it can be corrected."""
    _run_id, session_id = run_session
    with db.connection() as conn:
        ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fp",
            drafts=[_draft("Is qml/ allowed to import from backend/?")],
            now=utc_now(),
        )
        _insert_knowledge(
            conn,
            knowledge_id="k1",
            project_id=project_id,
            question_id=ids[0],
            last_confirmed=_days_ago(KNOWLEDGE_RECONFIRM_DAYS + 15),
        )
        _, later_session = insert_run_session(conn, project_id)
        queue = build_question_queue(
            conn, project_id=project_id, session_id=later_session
        )
    assert ids[0] in queue


def test_decayed_knowledge_is_immediately_askable(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """'stale' means askable now: a fact must never be invisible AND uncorrectable.

    This pins the status half of the exclusion. Drop it and keep only the
    45-day window and a fact that decay pulled out of the prompt on session 16
    stays unaskable for another month -- simultaneously invisible to the model
    and impossible for the engineer to correct.
    """
    _run_id, session_id = run_session
    with db.connection() as conn:
        ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint="fp",
            drafts=[_draft("Is qml/ allowed to import from backend/?")],
            now=utc_now(),
        )
        # Fresh last_confirmed, but decay has already pulled it out of the
        # prompt -- the window must not keep holding the question back.
        _insert_knowledge(
            conn,
            knowledge_id="k1",
            project_id=project_id,
            question_id=ids[0],
            last_confirmed=utc_now(),
            status="stale",
        )
        _, later_session = insert_run_session(conn, project_id)
        queue = build_question_queue(
            conn, project_id=project_id, session_id=later_session
        )
    assert ids[0] in queue
