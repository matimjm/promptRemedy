"""Generated-MCQ contract: strict validation, grounding, and the derived floor."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from backend.database import DatabaseManager
from backend.question_gen import (
    MAX_SESSION_QUESTIONS,
    QuestionSchemaError,
    derive_fallback_questions,
    parse_generated_questions,
    persist_questions,
)
from backend.repo_sketch import sketch_tokens, sketch_workspace
from backend.session_store import build_question_queue, ensure_project, insert_run_session, utc_now


def _write(root: Path, rel: str, text: str = "x\n") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "acme-billing"
    _write(root, "main.py", "print('hi')\n")
    _write(root, "pyproject.toml", '[project]\nname = "acme"\n[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    _write(root, "README.md", "# Acme\n\n## Invoices\n\n## Ledger\n")
    _write(root, "billing/__init__.py")
    _write(root, "billing/invoice.py", "def total():\n    return 0\n" * 900)
    _write(root, "billing/payment.py", "def charge():\n    return 0\n")
    _write(root, "web/app.js", "console.log(1)\n")
    _write(root, "tests/test_invoice.py", "def test_x():\n    pass\n")
    _write(root, "Makefile", "test:\n\tpytest\n")
    return root


def _payload(**over: object) -> dict:
    base = {
        "prompt": "Is billing/invoice.py the only module allowed to total a charge?",
        "knowledge_tag": "architecture",
        "multi_select": False,
        "why_this_matters": "Decides where new totalling logic belongs.",
        "options": [
            {"label": "Yes, it owns totalling", "answer_tag": "single_owner"},
            {"label": "No, any module may total", "answer_tag": "shared"},
        ],
    }
    base.update(over)
    return base


def _raw(*questions: dict) -> str:
    return json.dumps({"questions": list(questions)})


# -- happy path -------------------------------------------------------------


def test_valid_draft_is_accepted(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    drafts = parse_generated_questions(_raw(_payload()), sketch=sketch)
    assert len(drafts) == 1
    assert drafts[0].knowledge_tag == "architecture"
    assert drafts[0].origin == "generated"
    # An escape hatch is added when the model forgets one.
    assert drafts[0].options[-1].answer_tag == "unknown"


def test_fenced_and_prose_wrapped_json_is_recovered(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    fenced = "```json\n" + _raw(_payload()) + "\n```"
    prose = "Sure! Here you go:\n" + _raw(_payload())
    assert len(parse_generated_questions(fenced, sketch=sketch)) == 1
    assert len(parse_generated_questions(prose, sketch=sketch)) == 1


def test_bare_array_is_accepted(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    assert len(parse_generated_questions(json.dumps([_payload()]), sketch=sketch)) == 1


def test_unparseable_output_raises_for_repair(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    with pytest.raises(QuestionSchemaError) as exc:
        parse_generated_questions("I'd rather not answer that.", sketch=sketch)
    assert str(exc.value) == "malformed_json"


# -- rejection rules --------------------------------------------------------


@pytest.mark.parametrize(
    "override",
    [
        pytest.param({"prompt": "Do you care about code quality?"}, id="vague"),
        pytest.param(
            {"prompt": "Which LLM provider should this project use for billing?"},
            id="off_topic",
        ),
        pytest.param(
            {"prompt": "Should the service layer own persistence concerns here?"},
            id="ungrounded",
        ),
        pytest.param({"prompt": "Is billing/invoice.py the owner"}, id="not_a_question"),
        pytest.param({"prompt": "Why?"}, id="too_short"),
        pytest.param({"knowledge_tag": "vibes"}, id="bad_tag"),
        pytest.param(
            {"options": [{"label": "Yes", "answer_tag": "only_one"}]}, id="one_option"
        ),
        pytest.param(
            {
                "options": [
                    {"label": "Yes", "answer_tag": "same_tag"},
                    {"label": "Also yes", "answer_tag": "same_tag"},
                ]
            },
            id="duplicate_answer_tag",
        ),
        pytest.param(
            {
                "options": [
                    {"label": "Yes", "answer_tag": "ok_tag"},
                    {"label": "No", "answer_tag": "X"},
                ]
            },
            id="bad_answer_tag",
        ),
    ],
)
def test_bad_drafts_are_dropped(workspace: Path, override: dict) -> None:
    sketch = sketch_workspace(workspace)
    assert parse_generated_questions(_raw(_payload(**override)), sketch=sketch) == []


def test_grounding_is_what_makes_questions_repo_specific(
    workspace: Path, tmp_path: Path
) -> None:
    """The same draft is accepted for its own repo and rejected for another."""
    other = tmp_path / "widget-store"
    _write(other, "manage.py", "import django\n")
    _write(other, "shop/models.py", "class Order:\n    pass\n")

    draft = _raw(_payload())
    assert len(parse_generated_questions(draft, sketch=sketch_workspace(workspace))) == 1
    assert parse_generated_questions(draft, sketch=sketch_workspace(other)) == []


def test_duplicate_and_near_duplicate_questions_are_dropped(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    known = ["Is billing/invoice.py the only module allowed to total a charge?"]
    assert parse_generated_questions(_raw(_payload()), sketch=sketch, known=known) == []

    reworded = _payload(
        prompt="Is billing/invoice.py the only module allowed to total charges?"
    )
    assert parse_generated_questions(_raw(reworded), sketch=sketch, known=known) == []


def test_partial_credit_keeps_the_good_question(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    drafts = parse_generated_questions(
        _raw(_payload(prompt="Do you care about code quality?"), _payload()),
        sketch=sketch,
    )
    assert len(drafts) == 1


def test_at_most_two_questions_per_facet(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    distinct = [
        "Is billing/payment.py the only place a charge is authorised?",
        "Does web/app.js talk to billing directly?",
        "Must tests/test_invoice.py cover every new total rule?",
        "Is the Makefile target the supported way to run acme-billing?",
        "Are README.md ledger docs kept current with billing/?",
    ]
    many = [
        _payload(
            prompt=prompt,
            options=[
                {"label": "Yes", "answer_tag": f"yes_{n}_case"},
                {"label": "No", "answer_tag": f"no_{n}_case"},
            ],
        )
        for n, prompt in enumerate(distinct)
    ]
    assert len(parse_generated_questions(_raw(*many), sketch=sketch)) == 2


# -- this repo's own vocabulary vs the old product's ------------------------


@pytest.fixture
def conventions_repo(tmp_path: Path) -> Path:
    """A repo whose conventions genuinely live in CLAUDE.md.

    The acme-billing fixture cannot stand in for this: it owns none of the
    provider vocabulary, so it can only ever exercise the unmasked branch.
    """
    root = tmp_path / "engine-host"
    _write(root, "main.py", "print('hi')\n")
    _write(root, "CLAUDE.md", "# Conventions\n\n## Style\n")
    _write(root, "engine/rules.py", "RULES = []\n")
    _write(root, "tests/test_rules.py", "def test_x():\n    pass\n")
    return root


def test_a_file_the_sketch_feeds_the_model_is_not_provider_vocabulary(
    conventions_repo: Path,
) -> None:
    """A word that earns grounding cannot also be evidence of provider drift.

    The sketch hands CLAUDE.md to the model as convention evidence, so a repo
    whose conventions live there must be able to be asked about it.
    """
    draft = _payload(
        prompt="Is CLAUDE.md the authoritative source for engine/ conventions?",
        knowledge_tag="conventions",
        options=[
            {"label": "Yes, CLAUDE.md wins", "answer_tag": "claude_md_wins"},
            {"label": "No, engine/rules.py wins", "answer_tag": "code_wins"},
        ],
    )
    sketch = sketch_workspace(conventions_repo)
    assert len(parse_generated_questions(_raw(draft), sketch=sketch)) == 1


def test_option_labels_may_name_repo_files(conventions_repo: Path) -> None:
    """The label call site masks too -- a bare file name is a legal answer."""
    draft = _payload(
        prompt="Which file settles engine/ conventions when they disagree?",
        knowledge_tag="conventions",
        options=[
            {"label": "CLAUDE.md", "answer_tag": "claude_md"},
            {"label": "engine/rules.py", "answer_tag": "engine_rules"},
        ],
    )
    sketch = sketch_workspace(conventions_repo)
    assert len(parse_generated_questions(_raw(draft), sketch=sketch)) == 1


def test_provider_vocabulary_is_rejected_when_it_is_not_this_repo(
    workspace: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The other direction: acme-billing owns none of these words.

    All three drafts are grounded via ``billing``, so the log is what proves
    they died of ``off_topic`` rather than of the grounding rule.
    """
    caplog.set_level(logging.INFO, logger="backend.question_gen")
    sketch = sketch_workspace(workspace)
    for prompt in (
        "Is CLAUDE.md the authoritative source for billing/ conventions?",
        "Should billing/invoice.py fall back to gemini when anthropic fails?",
        "Do BYOK keys belong in billing/payment.py or in the OS keyring?",
    ):
        assert parse_generated_questions(
            _raw(_payload(prompt=prompt)), sketch=sketch
        ) == []
    assert caplog.text.count("off_topic") == 3


def test_multi_word_provider_phrases_survive_a_repo_that_owns_the_word(
    tmp_path: Path,
) -> None:
    """Masking must not disarm the phrase branch.

    A phrase contains a space and a sketch token never can, so phrases are
    matched on the raw draft -- otherwise a repo shipping ``provider.py`` could
    be asked which LLM provider to use.
    """
    root = tmp_path / "plugin-host"
    _write(root, "main.py", "print('hi')\n")
    _write(root, "provider.py", "class Provider:\n    pass\n")
    _write(root, "budget.py", "LIMIT = 1\n")
    _write(root, "engine/rules.py", "RULES = []\n")

    sketch = sketch_workspace(root)
    tokens = sketch_tokens(sketch)
    assert "provider" in tokens and "budget" in tokens  # masking is engaged

    for prompt in (
        "Which LLM provider should provider.py delegate to for billing?",
        "What token budget should provider.py enforce for each engine run?",
    ):
        assert parse_generated_questions(
            _raw(_payload(prompt=prompt)), sketch=sketch
        ) == []


# -- deterministic floor ----------------------------------------------------


def test_derived_questions_name_real_files(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    drafts = derive_fallback_questions(sketch)
    assert drafts
    assert len(drafts) <= MAX_SESSION_QUESTIONS
    blob = " ".join(d.prompt for d in drafts)
    assert "main.py" in blob
    assert "acme-billing" in blob
    for draft in drafts:
        assert draft.origin == "derived"
        assert draft.prompt.endswith("?")
        assert 2 <= len(draft.options) <= 5
        assert draft.options[-1].answer_tag == "unknown"


def test_derived_questions_differ_between_repos(
    workspace: Path, tmp_path: Path
) -> None:
    other = tmp_path / "widget-store"
    _write(other, "manage.py", "import django\n")
    _write(other, "shop/models.py", "class Order:\n    pass\n")
    _write(other, "shop/views.py", "def index():\n    return 1\n")
    _write(other, "package.json", '{"name":"widget-store"}\n')

    a = {d.prompt for d in derive_fallback_questions(sketch_workspace(workspace))}
    b = {d.prompt for d in derive_fallback_questions(sketch_workspace(other))}
    assert a and b
    assert a.isdisjoint(b)


def test_derived_questions_skip_what_is_already_known(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    everything = derive_fallback_questions(sketch)
    fewer = derive_fallback_questions(sketch, known=[everything[0].prompt])
    assert everything[0].prompt not in {d.prompt for d in fewer}
    # More rules fire than fit in one session, so skipping a known question
    # promotes the next unasked one rather than shortening the session.
    assert len(fewer) == len(everything)


def test_known_questions_can_exhaust_the_pool(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    everything = derive_fallback_questions(sketch, limit=99)
    assert derive_fallback_questions(
        sketch, known=[d.prompt for d in everything]
    ) == []


def test_empty_workspace_yields_no_questions(tmp_path: Path) -> None:
    blank = tmp_path / "blank"
    blank.mkdir()
    assert derive_fallback_questions(sketch_workspace(blank)) == []


# -- persistence ------------------------------------------------------------


def test_persisted_questions_namespace_their_tags(
    db: DatabaseManager, workspace: Path
) -> None:
    sketch = sketch_workspace(workspace)
    drafts = derive_fallback_questions(sketch)
    with db.connection() as conn:
        project_id = ensure_project(conn, str(workspace))
        _run_id, session_id = insert_run_session(conn, project_id)
        ids = persist_questions(
            conn,
            project_id=project_id,
            session_id=session_id,
            sketch_fingerprint=sketch.fingerprint,
            drafts=drafts,
            now=utc_now(),
        )
        tags = conn.execute(
            """
            SELECT profile_tag FROM mcq_options
            WHERE question_id IN (SELECT question_id FROM mcq_questions
                                  WHERE project_id = ?)
            """,
            (project_id,),
        ).fetchall()
    assert len(ids) == len(drafts)
    # The colon is the discriminator that keeps codebase answers out of the
    # provider profile; a model can never produce one.
    assert all(":" in str(r["profile_tag"]) for r in tags)


def test_rederiving_the_same_repo_does_not_duplicate(
    db: DatabaseManager, workspace: Path
) -> None:
    sketch = sketch_workspace(workspace)
    drafts = derive_fallback_questions(sketch)
    with db.connection() as conn:
        project_id = ensure_project(conn, str(workspace))
        _run, first_session = insert_run_session(conn, project_id)
        first = persist_questions(
            conn,
            project_id=project_id,
            session_id=first_session,
            sketch_fingerprint=sketch.fingerprint,
            drafts=drafts,
            now=utc_now(),
        )
        _run2, second_session = insert_run_session(conn, project_id)
        second = persist_questions(
            conn,
            project_id=project_id,
            session_id=second_session,
            sketch_fingerprint=sketch.fingerprint,
            drafts=drafts,
            now=utc_now(),
        )
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM mcq_questions WHERE project_id = ?",
            (project_id,),
        ).fetchone()["n"]
    assert first == second  # derived ids are stable per repo
    assert int(total) == len(drafts)


def test_two_workspaces_get_different_queues(
    db: DatabaseManager, workspace: Path, tmp_path: Path
) -> None:
    """Acceptance criterion: starting in another repo asks other questions."""
    other = tmp_path / "widget-store"
    _write(other, "manage.py", "import django\n")
    _write(other, "shop/models.py", "class Order:\n    pass\n")
    _write(other, "shop/views.py", "def index():\n    return 1\n")
    _write(other, "package.json", '{"name":"widget-store"}\n')

    prompts: list[set[str]] = []
    for root in (workspace, other):
        sketch = sketch_workspace(root)
        with db.connection() as conn:
            project_id = ensure_project(conn, str(root))
            _run, session_id = insert_run_session(conn, project_id)
            persist_questions(
                conn,
                project_id=project_id,
                session_id=session_id,
                sketch_fingerprint=sketch.fingerprint,
                drafts=derive_fallback_questions(sketch),
                now=utc_now(),
            )
            queue = build_question_queue(
                conn, project_id=project_id, session_id=session_id
            )
            rows = conn.execute(
                "SELECT prompt FROM mcq_questions WHERE question_id IN "
                f"({','.join('?' * len(queue))})",
                queue,
            ).fetchall()
        assert queue
        prompts.append({str(r["prompt"]) for r in rows})

    assert prompts[0].isdisjoint(prompts[1])


def test_rendered_facet_prompt_carries_no_file_contents(db, tmp_path) -> None:
    """The assertion at the true egress boundary: what the model actually gets.

    ``test_config_file_contents_never_reach_facet_evidence`` guards the sketch;
    this guards the rendered prompt, so a future template change that started
    interpolating ``sketch.config_files`` or ``sketch.doc_excerpt`` fails here
    rather than in production.
    """
    from backend.question_gen import QuestionGenerator
    from backend.repo_sketch import FACET_ORDER, sketch_workspace

    root = tmp_path / "widgetco"
    root.mkdir()
    (root / "docker-compose.yml").write_text(
        "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: hunter2\n",
        encoding="utf-8",
    )
    (root / "Makefile").write_text(
        "export AWS_SECRET_ACCESS_KEY=abc123\n", encoding="utf-8"
    )
    (root / "requirements.txt").write_text(
        "--index-url https://ci:tok3n@pypi.internal/simple\n", encoding="utf-8"
    )
    (root / "main.py").write_text("print('hi')\n", encoding="utf-8")

    sketch = sketch_workspace(root)
    generator = QuestionGenerator(db, gateway=None, firewall=None)
    for name in FACET_ORDER:
        facet = sketch.facet(name)
        assert facet is not None
        rendered = generator._render(
            "qgen_facet.j2",
            sketch=sketch,
            facet=facet,
            known=[],
            asked=[],
            max_questions=2,
        )
        for secret in (
            "hunter2",
            "POSTGRES_PASSWORD",
            "AWS_SECRET_ACCESS_KEY",
            "abc123",
            "pypi.internal",
            "tok3n",
        ):
            assert secret not in rendered, f"{secret!r} reached the {name} prompt"


# -- answerability rubric: FACT vs POLICY -----------------------------------


def test_derived_facts_carry_no_intent_language(workspace: Path) -> None:
    """Every derived FACT question must be settleable by observation."""
    from backend.question_gen import _INTENT_PATTERNS

    drafts = derive_fallback_questions(sketch_workspace(workspace), limit=99)
    fact_prompts = [d.prompt for d in drafts if d.kind == "fact"]
    assert fact_prompts
    for prompt in fact_prompts:
        for pattern in _INTENT_PATTERNS:
            assert not pattern.search(prompt), (prompt, pattern.pattern)


def test_derived_policy_questions_are_forward_looking(workspace: Path) -> None:
    """Derived POLICY questions read as honest going-forward rules."""
    from backend.question_gen import _POLICY_ESCAPE_LABEL, _POLICY_MARKER_RE

    drafts = derive_fallback_questions(sketch_workspace(workspace), limit=99)
    policy = [d for d in drafts if d.kind == "policy"]
    assert policy  # the risk (d6) and test-failure (d8) rules fire for this repo
    for draft in policy:
        assert _POLICY_MARKER_RE.search(draft.prompt), draft.prompt
        # The opt-out is "No preference", not "Not sure", and stays 'unknown'.
        assert draft.options[-1].label == _POLICY_ESCAPE_LABEL
        assert draft.options[-1].answer_tag == "unknown"


def test_derived_layering_question_is_observable(workspace: Path) -> None:
    """The flagship layering question names two real dirs and asks about today."""
    drafts = derive_fallback_questions(sketch_workspace(workspace), limit=99)
    layering = [d for d in drafts if d.rule_id == "d3_layer"]
    assert len(layering) == 1
    draft = layering[0]
    assert draft.kind == "fact"
    assert "import from" in draft.prompt and "today?" in draft.prompt
    tags = {o.answer_tag for o in draft.options}
    assert {"imports_present", "imports_absent"} <= tags


def test_generated_intent_questions_are_rejected(workspace: Path) -> None:
    """A fact tagged question that asks intent/motive/prediction is dropped."""
    sketch = sketch_workspace(workspace)
    for prompt in (
        "Is billing/invoice.py intentionally large?",
        "Should billing/invoice.py own charge totalling?",
        "Why did billing/invoice.py grow so large?",
    ):
        assert (
            parse_generated_questions(_raw(_payload(prompt=prompt)), sketch=sketch) == []
        )


def test_generated_policy_question_is_accepted(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    draft = _payload(
        prompt="Going forward, should billing/invoice.py own all charge totalling?",
        kind="policy",
        knowledge_tag="ownership",
        options=[
            {"label": "Yes, it should own it", "answer_tag": "owns_it"},
            {"label": "No, spread it out", "answer_tag": "spread_out"},
        ],
    )
    drafts = parse_generated_questions(_raw(draft), sketch=sketch)
    assert len(drafts) == 1
    assert drafts[0].kind == "policy"
    assert drafts[0].options[-1].label == "No preference"
    assert drafts[0].options[-1].answer_tag == "unknown"


def test_generated_policy_without_normative_marker_is_rejected(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    draft = _payload(
        prompt="Does billing/invoice.py own all charge totalling?", kind="policy"
    )
    assert parse_generated_questions(_raw(draft), sketch=sketch) == []


def test_generated_aota_and_absolute_options_are_rejected(workspace: Path) -> None:
    sketch = sketch_workspace(workspace)
    aota = _payload(
        options=[
            {"label": "billing/invoice.py", "answer_tag": "invoice_owns"},
            {"label": "All of the above", "answer_tag": "all_above"},
        ]
    )
    absolute = _payload(
        options=[
            {"label": "It is always the sole owner", "answer_tag": "always_owner"},
            {"label": "It shares totalling", "answer_tag": "shares_total"},
        ]
    )
    assert parse_generated_questions(_raw(aota), sketch=sketch) == []
    assert parse_generated_questions(_raw(absolute), sketch=sketch) == []
