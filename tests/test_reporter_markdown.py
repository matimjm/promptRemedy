"""ReportGenerator writes a single rolling Markdown file (no Typst/PDF)."""

from __future__ import annotations

import json
from pathlib import Path

from backend.database import DatabaseManager
from backend.reporter import ReportGenerator


def _seed(db: DatabaseManager, project_id: str, run_id: str, session_id: str) -> None:
    profile = {
        "budget": {"monthly_cost_ceiling": 0.0, "daily_token_budget": 250.0},
        "providers": {
            "profile": "test-free",
            "access_tier": "free_only",
            "providers": ["free_open"],
        },
        "service": {},
        "quality": {},
    }
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO profile_snapshots (project_id, version, profile_json)
            VALUES (?, ?, ?)
            """,
            (project_id, 1, json.dumps(profile)),
        )
        conn.execute(
            """
            INSERT INTO session_digests (
                digest_id, session_id, project_id, digest_json,
                summary_text, token_estimate
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "dg-1",
                session_id,
                project_id,
                json.dumps({"note": "n"}),
                "Prefer free endpoints.",
                42,
            ),
        )
        conn.execute(
            """
            INSERT INTO gateway_attempts (
                run_id, deployment_id, fallback_index, outcome,
                http_status, latency_ms, tokens_in, tokens_out, cost_usd
            ) VALUES (?, ?, 0, 'delivered', 200, 812, 1200, 300, 0.0)
            """,
            (run_id, "groq-free"),
        )


def test_reporter_appends_single_markdown(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    tmp_path: Path,
) -> None:
    run_id, session_id = run_session
    _seed(db, project_id, run_id, session_id)

    report_md = tmp_path / "session_reports.md"
    gen = ReportGenerator(db, repo_root=tmp_path, report_md=report_md)

    paths = gen.generate(session_id=session_id, run_id=run_id)
    assert paths.md_path == report_md
    assert report_md.is_file()

    text = report_md.read_text(encoding="utf-8")
    assert text.startswith("# Wait-Time Optimizer — Session Reports")
    assert "## Profile v1" in text
    assert "`groq-free`" in text          # attempts table cell
    assert "delivered" in text
    # The routing profile the snapshot was stamped with, not just its tier:
    # "free_only" alone cannot distinguish test-free from a $0-ceiling default.
    assert "profile=`test-free`" in text
    assert "access_tier=`free_only`" in text
    assert "Prefer free endpoints." in text
    assert "```json" in text               # profile JSON fence
    # No Typst/PDF artifacts are produced.
    assert not list(tmp_path.glob("*.typ"))
    assert not list(tmp_path.glob("*.pdf"))


def test_reporter_is_single_file_append(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    tmp_path: Path,
) -> None:
    run_id, session_id = run_session
    _seed(db, project_id, run_id, session_id)

    report_md = tmp_path / "session_reports.md"
    gen = ReportGenerator(db, repo_root=tmp_path, report_md=report_md)

    gen.generate(session_id=session_id, run_id=run_id)
    gen.generate(session_id=session_id, run_id=run_id)

    text = report_md.read_text(encoding="utf-8")
    # Header written exactly once; each run appends one dated section.
    assert text.count("# Wait-Time Optimizer — Session Reports") == 1
    assert text.count("## Profile v1") == 2


def test_report_records_why_no_questions(
    db: DatabaseManager,
    project_id: str,
    run_session: tuple[str, str],
    tmp_path: Path,
) -> None:
    """A session that offered nothing says *why*, not merely that it did not.

    ``degraded_reason`` has no database home -- it lives on the in-process
    PrepHandle -- so the reason travels as a keyword from finalize_session.
    Before it did, the report recorded "_No questions were offered_" with
    nothing anywhere explaining it, and ``generate`` took no ``note`` at all.
    """
    run_id, session_id = run_session
    _seed(db, project_id, run_id, session_id)

    report_md = tmp_path / "session_reports.md"
    gen = ReportGenerator(db, repo_root=tmp_path, report_md=report_md)
    gen.generate(
        session_id=session_id,
        run_id=run_id,
        note="No questions this session — there are no files here to analyse.",
    )

    text = report_md.read_text(encoding="utf-8")
    assert "_No questions were offered in this session._" in text
    assert "there are no files here to analyse" in text
