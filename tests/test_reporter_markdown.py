"""ReportGenerator regenerates one codebase brief from project_knowledge.

The brief is a *view* of the active facts, not a per-session log: every run
rewrites the whole file, grouped by knowledge tag, and it carries codebase
knowledge only -- never routing, budgets, gateways, the profile JSON, or
session identity.
"""

from __future__ import annotations

from pathlib import Path

from backend.database import DatabaseManager
from backend.memory import uuid7
from backend.reporter import ReportGenerator
from backend.session_store import ensure_project, insert_run_session, utc_now


def _new_project(conn, tmp_path: Path, name: str = "acme") -> str:
    root = tmp_path / name
    root.mkdir(exist_ok=True)
    return ensure_project(conn, str(root))


def _seed_fact(
    conn,
    project_id: str,
    *,
    tag: str,
    question: str,
    answer: str,
    answer_tag: str,
    confidence: float = 0.7,
    status: str = "active",
) -> None:
    now = utc_now()
    conn.execute(
        """
        INSERT INTO project_knowledge (
            knowledge_id, project_id, question_id, knowledge_tag,
            question_text, answer_label, answer_tag, statement, value_json,
            confidence, evidence_count, first_seen, last_confirmed, status,
            source_session_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, NULL)
        """,
        (
            uuid7(),
            project_id,
            uuid7(),
            tag,
            question,
            answer,
            answer_tag,
            f"{question} {answer}",
            "{}",
            confidence,
            now,
            now,
            status,
        ),
    )


def _brief(
    db: DatabaseManager, project_id: str, tmp_path: Path
) -> tuple[str, ReportGenerator, Path]:
    md = tmp_path / "CODEBASE.md"
    gen = ReportGenerator(db, repo_root=tmp_path, report_md=md)
    gen.generate(project_id=project_id)
    return md.read_text(encoding="utf-8"), gen, md


def test_brief_groups_active_facts_by_tag(db: DatabaseManager, tmp_path: Path) -> None:
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path)
        _seed_fact(
            conn, pid, tag="architecture",
            question="Does backend/ import from qml/ today?",
            answer="No, it does not", answer_tag="imports_absent", confidence=0.70,
        )
        _seed_fact(
            conn, pid, tag="run_test",
            question="Which command runs the tests?",
            answer="pytest, from pyproject.toml", answer_tag="pytest_pyproject",
            confidence=0.85,
        )
        _seed_fact(
            conn, pid, tag="risk",
            question="Should changes under gateway code get extra review?",
            answer="Yes, always flag it", answer_tag="review_always", confidence=0.60,
        )
    text, _, md = _brief(db, pid, tmp_path)

    assert md.is_file()
    first_line = text.splitlines()[0]
    assert first_line.startswith("# ")
    assert "Codebase brief" in first_line
    assert "## Architecture" in text
    assert "## Build & test" in text
    assert "## Risk & review" in text
    assert "Does backend/ import from qml/ today?" in text
    assert "**No, it does not**" in text
    assert "confidence 0.85" in text


def test_brief_excludes_unknown_superseded_and_stale(
    db: DatabaseManager, tmp_path: Path
) -> None:
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path)
        _seed_fact(
            conn, pid, tag="architecture", question="Active layering fact?",
            answer="Yes active", answer_tag="act", status="active",
        )
        _seed_fact(
            conn, pid, tag="architecture", question="Declined fact here?",
            answer="Not sure / varies", answer_tag="unknown", status="unknown",
        )
        _seed_fact(
            conn, pid, tag="conventions", question="Old superseded fact?",
            answer="Old answer", answer_tag="old", status="superseded",
        )
        _seed_fact(
            conn, pid, tag="risk", question="Decayed fact text?",
            answer="Stale answer", answer_tag="stl", status="stale",
        )
    text, _, _ = _brief(db, pid, tmp_path)

    assert "Active layering fact?" in text
    assert "Declined fact here?" not in text
    assert "Old superseded fact?" not in text
    assert "Decayed fact text?" not in text
    # A tag whose only facts are non-active produces no section at all.
    assert "## Conventions" not in text
    assert "## Risk & review" not in text


def test_brief_is_regenerated_never_appended(
    db: DatabaseManager, tmp_path: Path
) -> None:
    md = tmp_path / "CODEBASE.md"
    gen = ReportGenerator(db, repo_root=tmp_path, report_md=md)
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path)
        _seed_fact(
            conn, pid, tag="architecture", question="First fact?",
            answer="First answer", answer_tag="one",
        )
    gen.generate(project_id=pid)
    gen.generate(project_id=pid)
    text = md.read_text(encoding="utf-8")
    # Two runs must not duplicate anything: one title, one copy of the fact.
    assert text.count("Codebase brief") == 1
    assert text.count("First fact?") == 1

    # A superseding change is reflected; the old value drops out of the file.
    with db.connection() as conn:
        conn.execute(
            "UPDATE project_knowledge SET status='superseded' WHERE project_id=?",
            (pid,),
        )
        _seed_fact(
            conn, pid, tag="architecture", question="Second fact?",
            answer="Second answer", answer_tag="two",
        )
    gen.generate(project_id=pid)
    text2 = md.read_text(encoding="utf-8")
    assert "First fact?" not in text2
    assert "Second fact?" in text2


def test_brief_carries_no_routing_or_forensics(
    db: DatabaseManager, tmp_path: Path
) -> None:
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path)
        _seed_fact(
            conn, pid, tag="architecture", question="Layering direction?",
            answer="They are independent", answer_tag="ind",
        )
    text, _, _ = _brief(db, pid, tmp_path)
    for banned in (
        "```json",
        "Profile v",
        "access_tier",
        "gateway_attempts",
        "Provider fallback",
        "profile_json",
        "session_id",
        "run_id",
        "daily_token_budget",
    ):
        assert banned not in text, banned


def test_empty_project_yields_template(db: DatabaseManager, tmp_path: Path) -> None:
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path, name="blank")
    text, _, _ = _brief(db, pid, tmp_path)
    assert "Codebase brief" in text
    assert "No codebase facts confirmed yet" in text


def test_generate_resolves_project_from_session(
    db: DatabaseManager, tmp_path: Path
) -> None:
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path)
        run_id, session_id = insert_run_session(conn, pid)
        _seed_fact(
            conn, pid, tag="run_test", question="Which file starts the app?",
            answer="main.py", answer_tag="mainpy",
        )
    md = tmp_path / "CODEBASE.md"
    gen = ReportGenerator(db, repo_root=tmp_path, report_md=md)
    gen.generate(session_id=session_id, run_id=run_id, note="")
    text = md.read_text(encoding="utf-8")
    assert "Which file starts the app?" in text
    assert "**main.py**" in text


def test_no_typst_or_pdf_is_written(db: DatabaseManager, tmp_path: Path) -> None:
    with db.connection() as conn:
        pid = _new_project(conn, tmp_path)
        _seed_fact(
            conn, pid, tag="architecture", question="Q here?", answer="A", answer_tag="aa"
        )
    _brief(db, pid, tmp_path)
    assert not list(tmp_path.glob("*.typ"))
    assert not list(tmp_path.glob("*.pdf"))
