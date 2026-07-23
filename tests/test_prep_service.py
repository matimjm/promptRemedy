"""Prep degradation ladder: the session always gets real questions."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.database import DatabaseManager
from backend.gateway import GatewayService, NetworkPolicyService
from backend.prep import PrepService
from backend.providers import DEFAULT_PROFILE, load_providers_config
from backend.question_gen import QuestionGenerator
from backend.repo_sketch import sketch_workspace
from backend.session_store import (
    build_question_queue,
    ensure_project,
    insert_optimizer_run,
    insert_run_session,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "acme-billing"
    _write(root, "main.py", "print('hi')\n")
    _write(root, "pyproject.toml", '[project]\nname = "acme"\n')
    _write(root, "README.md", "# Acme\n\n## Invoices\n\n## Ledger\n")
    _write(root, "billing/invoice.py", "def total():\n    return 0\n" * 900)
    _write(root, "billing/payment.py", "def charge():\n    return 0\n")
    _write(root, "web/app.js", "console.log(1)\n")
    _write(root, "tests/test_invoice.py", "def test_x():\n    pass\n")
    return root


class _StubBridge:
    def __init__(self) -> None:
        self.messages: list[tuple[str, int]] = []

    def push_prep_status(self, text: str, ready: int) -> None:
        self.messages.append((text, ready))


def _ids(db: DatabaseManager, workspace: Path) -> tuple[str, str]:
    with db.connection() as conn:
        project_id = ensure_project(conn, str(workspace))
        _run_id, session_id = insert_run_session(conn, project_id)
    return project_id, session_id


def _run_prep(db: DatabaseManager, workspace: Path, **kwargs) -> tuple[str, str, _StubBridge, object]:
    project_id, session_id = _ids(db, workspace)
    bridge = _StubBridge()
    service = PrepService(db, bridge=bridge, **kwargs)
    handle = service.start(
        project_id=project_id, session_id=session_id, workspace=str(workspace)
    )
    assert handle.thread is not None
    handle.thread.join(timeout=20.0)
    assert handle.finished.is_set()
    return project_id, session_id, bridge, handle


def test_no_gateway_still_produces_repo_specific_questions(
    db: DatabaseManager, workspace: Path
) -> None:
    """The floor: zero network, zero key, still real questions about this repo."""
    project_id, session_id, bridge, handle = _run_prep(db, workspace)

    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
        rows = conn.execute(
            "SELECT prompt, origin FROM mcq_questions WHERE project_id = ?",
            (project_id,),
        ).fetchall()

    assert handle.degraded_reason == "no_gateway"
    assert handle.first_tranche.is_set()
    assert queue
    assert all(str(r["origin"]) == "derived" for r in rows)
    blob = " ".join(str(r["prompt"]) for r in rows)
    assert "main.py" in blob or "acme-billing" in blob
    assert bridge.messages  # the user was told what was happening


def test_missing_api_key_skips_dispatch_entirely(
    db: DatabaseManager, workspace: Path
) -> None:
    """No key must not reach the gateway: it would poison every free provider."""
    calls: list[str] = []

    class _Gateway:
        policy_service = None

        def complete(self, *a, **k):  # noqa: ANN002, ANN003
            calls.append("complete")
            raise AssertionError("gateway must not be called without a key")

    _pid, _sid, _bridge, handle = _run_prep(
        db,
        workspace,
        gateway=_Gateway(),
        firewall=object(),
        api_key_probe=lambda: False,
        # Consent granted, so the gate reaches the key probe: this test is
        # about credentials, not about consent.
        egress_probe=lambda: "on",
    )
    assert handle.degraded_reason == "no_api_key"
    assert calls == []
    assert handle.status == "No API key — using local analysis"


def test_lockdown_policy_blocks_the_model_lane(
    db: DatabaseManager, workspace: Path
) -> None:
    class _Policy:
        @staticmethod
        def get_policy():  # noqa: ANN205
            class _P:
                value = "LOCKDOWN"

            return _P()

    class _Gateway:
        policy_service = _Policy()

        def complete(self, *a, **k):  # noqa: ANN002, ANN003
            raise AssertionError("no egress under LOCKDOWN")

    _pid, _sid, _bridge, handle = _run_prep(
        db,
        workspace,
        gateway=_Gateway(),
        firewall=object(),
        api_key_probe=lambda: True,
        egress_probe=lambda: "on",
    )
    # Consent is granted here on purpose: it pins that LOCKDOWN outranks it, so
    # the status line can never tell a locked-down user to flip a switch that
    # would not help.
    assert handle.degraded_reason == "lockdown"
    assert "Offline" in handle.status


class _NeverCalledGateway:
    """Fails the test if the model lane dispatches at all."""

    policy_service = None

    def complete(self, *a, **k):  # noqa: ANN002, ANN003
        raise AssertionError("workspace extract dispatched without consent")


def test_no_consent_blocks_every_dispatch(
    db: DatabaseManager, workspace: Path
) -> None:
    """Nothing describing the repo leaves until the engineer has said it may."""
    project_id, session_id, _bridge, handle = _run_prep(
        db,
        workspace,
        gateway=_NeverCalledGateway(),
        firewall=object(),
        api_key_probe=lambda: True,
        # No egress_probe and no app_settings row: the undecided state.
    )
    assert handle.degraded_reason == "consent_unset"
    assert "Settings" in handle.status
    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
    # The derived floor still ran, so a first session is never empty.
    assert queue


def test_consent_off_is_reported_distinctly(
    db: DatabaseManager, workspace: Path
) -> None:
    """"Declined" and "never asked" are different sentences, not one boolean."""
    _pid, _sid, _bridge, handle = _run_prep(
        db,
        workspace,
        gateway=_NeverCalledGateway(),
        firewall=object(),
        api_key_probe=lambda: True,
        egress_probe=lambda: "off",
    )
    assert handle.degraded_reason == "consent_off"
    assert handle.status == "Workspace sharing is off — using local analysis"


def test_unreadable_consent_is_not_consent(
    db: DatabaseManager, workspace: Path
) -> None:
    """The gate fails closed: a probe that raises must not read as approval."""

    def _boom() -> str:
        raise RuntimeError("settings table unreadable")

    _pid, _sid, _bridge, handle = _run_prep(
        db,
        workspace,
        gateway=_NeverCalledGateway(),
        firewall=object(),
        api_key_probe=lambda: True,
        egress_probe=_boom,
    )
    assert handle.degraded_reason == "consent_off"


def test_consent_survives_the_round_trip(
    db: DatabaseManager, workspace: Path
) -> None:
    """What the Settings switch writes is what the next prep run reads."""
    from backend.prep import WORKSPACE_EGRESS_SETTING, workspace_egress_state
    from backend.session_store import write_app_setting

    assert workspace_egress_state(db) == ""  # undecided until asked
    with db.connection() as conn:
        write_app_setting(conn, WORKSPACE_EGRESS_SETTING, "on")
    assert workspace_egress_state(db) == "on"

    # No egress_probe: prep must read app_settings itself, so there is no
    # wiring step between Settings and the gate that could be forgotten.
    _pid, _sid, _bridge, handle = _run_prep(
        db,
        workspace,
        gateway=_NeverCalledGateway(),
        firewall=object(),
        api_key_probe=lambda: False,
    )
    assert handle.degraded_reason == "no_api_key"  # got past consent


def test_generator_failure_leaves_the_derived_tranche_intact(
    db: DatabaseManager, workspace: Path
) -> None:
    class _Gateway:
        policy_service = None

    with patch.object(
        QuestionGenerator, "_complete", side_effect=RuntimeError("gateway exhausted")
    ):
        project_id, session_id, _bridge, handle = _run_prep(
            db,
            workspace,
            gateway=_Gateway(),
            firewall=object(),
            api_key_probe=lambda: True,
            egress_probe=lambda: "on",
        )

    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
    assert handle.degraded_reason == "RuntimeError"
    assert queue  # the derived questions are still there
    assert not handle.llm_used


def test_model_questions_are_persisted_and_lead_the_queue(
    db: DatabaseManager, workspace: Path
) -> None:
    """The upgrade lane: valid model output outranks the derived floor."""
    reply = json.dumps(
        {
            "questions": [
                {
                    "prompt": "Does billing/payment.py own retry policy for a charge?",
                    "knowledge_tag": "architecture",
                    "multi_select": False,
                    "why_this_matters": "Says where retry logic belongs.",
                    "options": [
                        {"label": "Yes, it owns retries", "answer_tag": "owns_retries"},
                        {"label": "No, the caller retries", "answer_tag": "caller_retries"},
                    ],
                }
            ]
        }
    )

    class _Gateway:
        policy_service = None

    with patch.object(QuestionGenerator, "_complete", return_value=reply):
        project_id, session_id, bridge, handle = _run_prep(
            db,
            workspace,
            gateway=_Gateway(),
            firewall=object(),
            api_key_probe=lambda: True,
            egress_probe=lambda: "on",
        )

    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
        first = conn.execute(
            "SELECT origin, prompt, why_this_matters FROM mcq_questions "
            "WHERE question_id = ?",
            (queue[0],),
        ).fetchone()
        generated = conn.execute(
            """
            SELECT COUNT(*) AS n FROM mcq_questions
            WHERE project_id = ? AND origin = 'generated'
            """,
            (project_id,),
        ).fetchone()["n"]

    assert handle.llm_used
    assert str(first["origin"]) == "generated"
    assert "billing/payment.py" in str(first["prompt"])
    assert str(first["why_this_matters"])
    # The stub answers every facet identically, so cross-facet dedupe keeps
    # exactly one copy and then abandons the lane rather than looping.
    assert int(generated) == 1
    assert handle.degraded_reason == "model_unusable"
    assert any("questions ready" in msg for msg, _ in bridge.messages)


def test_model_garbage_never_reaches_the_user(
    db: DatabaseManager, workspace: Path
) -> None:
    """Ungrounded, vague output leaves the derived questions standing alone."""
    reply = json.dumps(
        {
            "questions": [
                {
                    "prompt": "Do you care about code quality in your project?",
                    "knowledge_tag": "conventions",
                    "multi_select": False,
                    "why_this_matters": "",
                    "options": [
                        {"label": "Yes", "answer_tag": "yes_i_do"},
                        {"label": "No", "answer_tag": "no_i_dont"},
                    ],
                }
            ]
        }
    )

    class _Gateway:
        policy_service = None

    with patch.object(QuestionGenerator, "_complete", return_value=reply):
        project_id, session_id, _bridge, handle = _run_prep(
            db,
            workspace,
            gateway=_Gateway(),
            firewall=object(),
            api_key_probe=lambda: True,
            egress_probe=lambda: "on",
        )

    with db.connection() as conn:
        origins = conn.execute(
            "SELECT DISTINCT origin FROM mcq_questions WHERE project_id = ?",
            (project_id,),
        ).fetchall()
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
    assert {str(r["origin"]) for r in origins} == {"derived"}
    assert queue
    assert not handle.llm_used


def test_a_conventions_repo_does_not_burn_the_lane(
    db: DatabaseManager, tmp_path: Path
) -> None:
    """A repo whose conventions live in CLAUDE.md still gets model questions.

    This is the user-visible half of the off-topic rule: before the split the
    validator threw away every draft naming CLAUDE.md, so the lane was paid
    for and then abandoned on exactly the repositories this product targets.
    """
    root = tmp_path / "engine-host"
    _write(root, "main.py", "print('hi')\n")
    _write(root, "CLAUDE.md", "# Conventions\n\n## Style\n")
    _write(root, "engine/rules.py", "RULES = []\n")
    _write(root, "tests/test_rules.py", "def test_x():\n    pass\n")

    reply = json.dumps(
        {
            "questions": [
                {
                    "prompt": "Is CLAUDE.md the authoritative source for engine/ conventions?",
                    "knowledge_tag": "conventions",
                    "multi_select": False,
                    "why_this_matters": "Says which file wins when the two disagree.",
                    "options": [
                        {"label": "Yes, CLAUDE.md wins", "answer_tag": "claude_md_wins"},
                        {"label": "No, engine/rules.py wins", "answer_tag": "code_wins"},
                    ],
                }
            ]
        }
    )

    class _Gateway:
        policy_service = None

    with patch.object(QuestionGenerator, "_complete", return_value=reply):
        project_id, _session_id, _bridge, handle = _run_prep(
            db,
            root,
            gateway=_Gateway(),
            firewall=object(),
            api_key_probe=lambda: True,
            egress_probe=lambda: "on",
        )

    with db.connection() as conn:
        generated = conn.execute(
            """
            SELECT COUNT(*) AS n FROM mcq_questions
            WHERE project_id = ? AND origin = 'generated'
            """,
            (project_id,),
        ).fetchone()["n"]

    assert handle.llm_used
    assert int(generated) >= 1
    # degraded_reason stays 'model_unusable': the stub answers every facet
    # identically, so cross-facet dedupe drops the repeats. See the note on
    # test_model_questions_are_persisted_and_lead_the_queue.


def test_empty_workspace_completes_without_questions(
    db: DatabaseManager, tmp_path: Path
) -> None:
    blank = tmp_path / "blank"
    blank.mkdir()
    project_id, session_id, _bridge, handle = _run_prep(db, blank)
    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
    assert handle.degraded_reason == "empty_workspace"
    assert queue == []  # a legal outcome, not an error


def test_unreadable_workspace_degrades_cleanly(
    db: DatabaseManager, tmp_path: Path
) -> None:
    missing = tmp_path / "gone"
    project_id, session_id = _ids(db, tmp_path)
    service = PrepService(db, bridge=_StubBridge())
    handle = service.start(
        project_id=project_id, session_id=session_id, workspace=str(missing)
    )
    assert handle.thread is not None
    handle.thread.join(timeout=10.0)
    assert handle.degraded_reason == "sketch_failed"
    # Always set, so the graph node never waits out its full timeout.
    assert handle.first_tranche.is_set()
    assert handle.finished.is_set()


def test_generated_questions_use_the_free_profile(db: DatabaseManager) -> None:
    """The zero-cost path is pinned, never inherited from the active profile."""
    generator = QuestionGenerator(db, gateway=None, firewall=None)
    assert generator._profile_name == "test-free"


def test_prep_traffic_does_not_block_the_foreground_run(
    db: DatabaseManager, workspace: Path
) -> None:
    """Free background analysis must never starve the user's own dispatch.

    Prep generates on the zero-cost profile but under the session's own
    project_id, so its tokens land on the same daily counter the foreground run
    is measured against. Before the gate was reordered, a normal analysis burned
    that counter and the next foreground dispatch was hard-blocked on $0 spend.
    """
    project_id, session_id = _ids(db, workspace)

    class _Gateway:
        policy_service = None

    def _burn_free_tokens(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        """Stand in for a free-tier dispatch: real tokens, zero cost."""
        with db.connection() as conn:
            prep_run = insert_optimizer_run(conn, project_id, "prep")
            conn.execute(
                """
                INSERT INTO gateway_attempts
                    (run_id, deployment_id, outcome,
                     tokens_in, tokens_out, cost_usd)
                VALUES (?, 'groq-free', 'delivered', ?, ?, 0.0)
                """,
                (prep_run, 200_000, 100_000),
            )
        return json.dumps({"questions": []})

    with patch.object(QuestionGenerator, "_complete", _burn_free_tokens):
        service = PrepService(
            db,
            bridge=_StubBridge(),
            gateway=_Gateway(),
            firewall=object(),
            api_key_probe=lambda: True,
            egress_probe=lambda: "on",
        )
        handle = service.start(
            project_id=project_id, session_id=session_id, workspace=str(workspace)
        )
        assert handle.thread is not None
        handle.thread.join(timeout=20.0)
        assert handle.finished.is_set()

    with db.connection() as conn:
        burned = conn.execute(
            """
            SELECT COALESCE(SUM(ga.tokens_in + ga.tokens_out), 0) AS toks
            FROM gateway_attempts ga
            JOIN llm_runs lr ON lr.run_id = ga.run_id
            WHERE lr.project_id = ?
            """,
            (project_id,),
        ).fetchone()["toks"]
    # Past the 250k default daily cap: the precondition this test exists for.
    assert int(burned) >= 250_000

    providers = load_providers_config(REPO_ROOT / "providers.toml")
    free_deployments = list(providers.profile(DEFAULT_PROFILE).deployments)
    gw = GatewayService(db, object(), NetworkPolicyService())
    with db.connection() as conn:
        foreground_run = insert_optimizer_run(conn, project_id, "foreground")
    assert gw.budget_gate(foreground_run, project_id, free_deployments)


def test_cached_fingerprint_skips_a_second_analysis(
    db: DatabaseManager, workspace: Path
) -> None:
    """"cached" must mean the pool it points at is actually offerable.

    The generated pool is seeded under a *prior* session, which is how it looks
    in production -- prep stamps every generated row with the session that
    wrote it. Seeding with ``session_id=None`` (as this test used to) hid the
    defect: the queue filtered on that column, so prep skipped the model lane
    saying "reusing the previous analysis" while pointing at rows no session
    could ever serve.
    """
    sketch = sketch_workspace(workspace)
    project_id, session_id = _ids(db, workspace)

    class _Gateway:
        policy_service = None

    # Seed an unasked generated pool for the same fingerprint.
    from backend.question_gen import DraftOption, DraftQuestion, persist_questions
    from backend.repo_sketch import store_sketch
    from backend.session_store import utc_now

    drafts = [
        DraftQuestion(
            prompt=f"Is billing/invoice.py responsible for concern {n} in acme?",
            knowledge_tag="architecture",
            multi_select=False,
            why_this_matters="",
            options=(
                DraftOption(label="Yes", answer_tag=f"yes_{n}_case"),
                DraftOption(label="No", answer_tag=f"no_{n}_case"),
            ),
            origin="generated",
        )
        for n in range(3)
    ]
    with db.connection() as conn:
        store_sketch(conn, project_id, sketch)
        # A real earlier session, exactly as prep would have stamped it.
        _prior_run, prior_session = insert_run_session(conn, project_id)
        cached_ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=prior_session,
            sketch_fingerprint=sketch.fingerprint,
            drafts=drafts,
            now=utc_now(),
        )

    bridge = _StubBridge()
    service = PrepService(
        db,
        bridge=bridge,
        gateway=_Gateway(),
        firewall=object(),
        api_key_probe=lambda: True,
        egress_probe=lambda: "on",
    )
    handle = service.start(
        project_id=project_id, session_id=session_id, workspace=str(workspace)
    )
    assert handle.thread is not None
    handle.thread.join(timeout=20.0)
    assert handle.degraded_reason == "cached"

    # The half the old test never checked: the very rows prep counted must be
    # reachable from *this* session, or "cached" is a permanent lockout of the
    # model lane. Asserting the queue is merely non-empty is not enough -- the
    # derived tranche lands before the cache gate is consulted and would mask
    # an unreachable generated pool.
    with db.connection() as conn:
        queue = build_question_queue(
            conn, project_id=project_id, session_id=session_id
        )
    assert set(cached_ids) <= set(queue)
