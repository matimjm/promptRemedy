"""project_knowledge lifecycle: consolidation, escape answers, decay.

Covers the three rules the rest of the codebase leans on: a multi-select
confirm retires exactly the options the engineer did *not* pick, an explicit
"Not sure / varies" is a declined answer rather than a fact, and an
unconfirmed fact ages out of the prompt and back into the question queue.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from backend.database import DatabaseManager
from backend.memory import KNOWLEDGE_RECONFIRM_DAYS, MemoryManager
from backend.prompt_assembly import PromptAssembler
from backend.question_gen import DraftOption, DraftQuestion, persist_questions
from backend.session_store import (
    build_question_queue,
    ensure_project,
    insert_run_session,
    utc_now,
)

_OWNERSHIP_OPTIONS = (
    ("backend/", "backend_dir"),
    ("qml/", "qml_dir"),
    ("tests/", "tests_dir"),
)


def _persist_ownership_question(
    db: DatabaseManager,
    project_id: str,
    session_id: str,
    *,
    options: tuple[tuple[str, str], ...] = _OWNERSHIP_OPTIONS,
) -> str:
    """A multi-select question with one option per tag; returns its id."""
    draft = DraftQuestion(
        prompt="Which directories under promptRemedy hold hand-written code?",
        knowledge_tag="ownership",
        multi_select=True,
        why_this_matters="Marks which trees are safe to edit by hand.",
        options=tuple(
            DraftOption(label=label, answer_tag=tag) for label, tag in options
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


def _deltas(
    db: DatabaseManager, question_id: str, answer_tags: tuple[str, ...]
) -> list[dict[str, str]]:
    """Answer deltas for the named tags, in the order given."""
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT option_id, profile_tag FROM mcq_options WHERE question_id = ?",
            (question_id,),
        ).fetchall()
    by_tag = {str(r["profile_tag"]).split(":", 1)[1]: r for r in rows}
    return [
        {
            "kind": "mcq",
            "question_id": question_id,
            "option_id": str(by_tag[tag]["option_id"]),
            "profile_tag": str(by_tag[tag]["profile_tag"]),
        }
        for tag in answer_tags
    ]


def _consolidate(
    db: DatabaseManager,
    memory: MemoryManager,
    *,
    project_id: str,
    session_id: str,
    deltas: list[dict[str, str]],
) -> None:
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        memory._rule_lane_consolidate(
            conn,
            project_id=project_id,
            session_id=session_id,
            answers_delta=deltas,
        )
        conn.commit()


def _knowledge(db: DatabaseManager, project_id: str) -> list[dict[str, object]]:
    """Every knowledge row for the project, superseded ones included."""
    with db.connection() as conn:
        rows = conn.execute(
            """
            SELECT answer_tag, status, evidence_count, first_seen,
                   source_session_id
            FROM project_knowledge
            WHERE project_id = ?
            ORDER BY answer_tag ASC, status ASC
            """,
            (project_id,),
        ).fetchall()
    return [
        {
            "answer_tag": str(r["answer_tag"]),
            "status": str(r["status"]),
            "evidence_count": int(r["evidence_count"]),
            "first_seen": str(r["first_seen"]),
            "source_session_id": r["source_session_id"],
        }
        for r in rows
    ]


def _by_tag(rows: list[dict[str, object]]) -> dict[str, dict[str, object]]:
    by_tag = {str(r["answer_tag"]): r for r in rows}
    assert len(by_tag) == len(rows), f"duplicate answer_tag rows: {rows}"
    return by_tag


def test_reconfirmed_option_survives_a_sibling_supersede(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """Re-picking an option must not retire it via its own sibling's sweep."""
    _run_id, session_a = run_session
    question_id = _persist_ownership_question(db, project_id, session_a)
    memory = MemoryManager(db)

    _consolidate(
        db,
        memory,
        project_id=project_id,
        session_id=session_a,
        deltas=_deltas(db, question_id, ("backend_dir", "qml_dir")),
    )
    first_seen = _by_tag(_knowledge(db, project_id))["backend_dir"]["first_seen"]

    with db.connection() as conn:
        _, session_b = insert_run_session(conn, project_id)
    _consolidate(
        db,
        memory,
        project_id=project_id,
        session_id=session_b,
        deltas=_deltas(db, question_id, ("backend_dir", "tests_dir")),
    )

    facts = _by_tag(_knowledge(db, project_id))
    # Re-picked: still injected, with its history intact.
    assert facts["backend_dir"]["status"] == "active"
    assert facts["backend_dir"]["evidence_count"] == 2
    assert facts["backend_dir"]["first_seen"] == first_seen
    # F15: provenance follows the confirmation, not the first sighting.
    assert facts["backend_dir"]["source_session_id"] == session_b
    assert facts["tests_dir"]["status"] == "active"
    # Retired: the one option the engineer did NOT pick this time.
    assert facts["qml_dir"]["status"] == "superseded"


def test_knowledge_consolidation_is_order_independent(
    db: DatabaseManager, tmp_path: Path
) -> None:
    """Delta order cannot change what a multi-select confirm leaves behind."""
    memory = MemoryManager(db)
    results: list[list[tuple[str, str, int]]] = []

    for name, order in (
        ("forward", ("backend_dir", "tests_dir")),
        ("reversed", ("tests_dir", "backend_dir")),
    ):
        workspace = tmp_path / name
        workspace.mkdir()
        with db.connection() as conn:
            pid = ensure_project(conn, str(workspace))
            _, session_a = insert_run_session(conn, pid)
        question_id = _persist_ownership_question(db, pid, session_a)
        _consolidate(
            db,
            memory,
            project_id=pid,
            session_id=session_a,
            deltas=_deltas(db, question_id, ("backend_dir", "qml_dir")),
        )
        with db.connection() as conn:
            _, session_b = insert_run_session(conn, pid)
        _consolidate(
            db,
            memory,
            project_id=pid,
            session_id=session_b,
            deltas=_deltas(db, question_id, order),
        )
        results.append(
            sorted(
                (
                    str(row["answer_tag"]),
                    str(row["status"]),
                    int(row["evidence_count"]),
                )
                for row in _knowledge(db, pid)
            )
        )
        with db.connection() as conn:
            dupes = conn.execute(
                """
                SELECT COUNT(*) AS n FROM (
                    SELECT question_id, answer_tag FROM project_knowledge
                    WHERE project_id = ? AND status IN ('active', 'unknown')
                    GROUP BY question_id, answer_tag HAVING COUNT(*) > 1
                )
                """,
                (pid,),
            ).fetchone()
        assert int(dupes["n"]) == 0

    assert results[0] == results[1]
    # Not merely equal: both must be the *correct* outcome, one row per option
    # with backend_dir's two confirmations preserved.
    assert results[0] == [
        ("backend_dir", "active", 2),
        ("qml_dir", "superseded", 1),
        ("tests_dir", "active", 1),
    ]


def test_escape_answer_never_reaches_the_prompt(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    repo_root: Path,
) -> None:
    """"Not sure / varies" is a declined answer, never an authoritative fact."""
    _run_id, session_id = run_session
    question_id = _persist_ownership_question(
        db,
        project_id,
        session_id,
        options=(("backend/", "backend_dir"), ("Not sure / varies", "unknown")),
    )
    memory = MemoryManager(db)
    _consolidate(
        db,
        memory,
        project_id=project_id,
        session_id=session_id,
        deltas=_deltas(db, question_id, ("unknown",)),
    )

    with db.connection() as conn:
        row = conn.execute(
            "SELECT status FROM project_knowledge WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    assert str(row["status"]) == "unknown"

    assembler = PromptAssembler(db, memory=memory, repo_root=repo_root)
    assert assembler.load_context(project_id).knowledge == ()
    text = assembler.assemble(project_id).text
    assert "Not sure / varies" not in text
    assert "<codebase_knowledge>" not in text


def test_escape_answer_is_re_asked_after_the_window(
    db: DatabaseManager, project_id: str, run_session: tuple[str, str]
) -> None:
    """Declining holds the question back for the window, not forever."""
    _run_id, session_id = run_session
    question_id = _persist_ownership_question(
        db,
        project_id,
        session_id,
        options=(("backend/", "backend_dir"), ("Not sure / varies", "unknown")),
    )
    _consolidate(
        db,
        MemoryManager(db),
        project_id=project_id,
        session_id=session_id,
        deltas=_deltas(db, question_id, ("unknown",)),
    )

    with db.connection() as conn:
        _, later = insert_run_session(conn, project_id)
        inside = build_question_queue(conn, project_id=project_id, session_id=later)
        after = datetime.now(timezone.utc) + timedelta(
            days=KNOWLEDGE_RECONFIRM_DAYS + 1
        )
        outside = build_question_queue(
            conn,
            project_id=project_id,
            session_id=later,
            now=after.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        )
    assert inside == []
    assert question_id in outside


def test_unconfirmed_knowledge_decays_out_of_the_prompt(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    """A fact nobody re-confirms goes 'stale' and leaves the injected prompt."""
    old = (
        (datetime.now(timezone.utc) - timedelta(days=200))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO project_knowledge (
                knowledge_id, project_id, question_id, knowledge_tag,
                question_text, answer_label, answer_tag, statement, value_json,
                confidence, first_seen, last_confirmed
            ) VALUES ('k1', ?, 'gen_1', 'run_test',
                      'What must pass before a change ships?',
                      'Full tests/ suite', 'full_suite', 'stmt', '{}',
                      0.55, ?, ?)
            """,
            (project_id, old, old),
        )
        # 17 silent sessions is past the half-life threshold for confidence
        # 0.55 (0.55 * 0.5 ** (17 / 24) == 0.336 < DECAY_THRESHOLD).
        for index in range(17):
            _run_id, session_id = insert_run_session(conn, project_id)
            conn.execute(
                """
                INSERT INTO session_digests (
                    digest_id, session_id, project_id, digest_json,
                    summary_text, token_estimate, created_at
                ) VALUES (?, ?, ?, '{}', 's', 10, ?)
                """,
                (f"d{index}", session_id, project_id, utc_now()),
            )
        conn.commit()

    memory = MemoryManager(db)
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        memory._apply_decay(conn, project_id=project_id)
        conn.commit()

    with db.connection() as conn:
        row = conn.execute(
            "SELECT status FROM project_knowledge WHERE knowledge_id = 'k1'"
        ).fetchone()
    assert str(row["status"]) == "stale"

    assembler = PromptAssembler(db, memory=memory, repo_root=repo_root)
    assert assembler.load_context(project_id).knowledge == ()
