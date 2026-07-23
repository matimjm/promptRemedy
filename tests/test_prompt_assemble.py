"""Prompt assembly golden + empty-block omission."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.prompt_assembly import (
    TEMPLATE_SET_VERSION,
    KnowledgeFact,
    PromptAssembler,
    PromptContext,
    ProviderContext,
    seal_hash,
)

GOLDENS = Path(__file__).parent / "goldens"
GOLDEN_PROMPT = GOLDENS / "assembled_prompt_v2_1_0.xml"
GOLDEN_ROUTING = GOLDENS / "assembled_prompt_v2_1_0_routing.xml"

# The wording the derived d7_domain rule produces for a project whose sketch
# names a capitalised component; the embedded quotes are what broke F1.
QUOTED_QUESTION = (
    'In widgetco, is "Widget Ledger" a component, a process, or a convention?'
)

# Attribute interpolations that legitimately skip xml_escape, with the reason.
# Anything else appearing in an attribute must be escaped -- see
# test_every_attribute_interpolation_is_escaped.
_UNESCAPED_ATTR_ALLOWLIST = {
    "template_version": "module constant",
    "ctx.profile_version": "int",
    "'%.2f' | format(fact.confidence)": "float, formatted",
    "t.confidence": "float (models.TraitItem)",
    "t.evidence_count": "int (models.TraitItem)",
    "e.relevance": "float (models.EpisodeItem)",
}


def _fixed_context() -> PromptContext:
    return PromptContext(
        project_name="DemoProj",
        profile_version=1,
        generated_at="2026-01-15T12:00:00Z",
        providers=None,
        knowledge=(
            KnowledgeFact(
                tag="architecture",
                question="Is backend/ allowed to import from qml/?",
                answer="No, only qml/ may depend on backend/",
                confidence=0.55,
            ),
        ),
        memory=None,
    )


def _routing_context() -> PromptContext:
    """The fixed context plus live routing facts and a quoted question."""
    return PromptContext(
        project_name="DemoProj",
        profile_version=2,
        generated_at="2026-01-15T12:00:00Z",
        providers=ProviderContext(
            access_tier="free_only",
            profile="test-free",
            providers=("groq", "google"),
        ),
        knowledge=(
            KnowledgeFact(
                tag="architecture",
                question="Is backend/ allowed to import from qml/?",
                answer="No, only qml/ may depend on backend/",
                confidence=0.55,
            ),
            KnowledgeFact(
                tag="domain",
                question=QUOTED_QUESTION,
                answer='A component, owned by "billing"',
                confidence=0.40,
            ),
        ),
        memory=None,
    )


def _render_only_assembler(repo_root: Path) -> PromptAssembler:
    """PromptAssembler with just enough wiring to call render()."""
    from backend.prompt_assembly import build_prompt_env, default_prompts_root

    assembler = PromptAssembler.__new__(PromptAssembler)
    assembler._db = None  # type: ignore[attr-defined]
    assembler._memory = None  # type: ignore[attr-defined]
    assembler._routing = None  # type: ignore[attr-defined]
    root = default_prompts_root(repo_root)
    assembler._template_root = root  # type: ignore[attr-defined]
    assembler._env = build_prompt_env(root)  # type: ignore[attr-defined]
    return assembler


def test_template_version_is_2_1_0() -> None:
    assert TEMPLATE_SET_VERSION == "2.1.0"


def test_render_matches_golden(repo_root: Path) -> None:
    assembler = _render_only_assembler(repo_root)

    text = assembler.render(_fixed_context())
    expected = GOLDEN_PROMPT.read_text(encoding="utf-8")
    assert text == expected
    assert seal_hash(text) == seal_hash(expected)


def test_render_matches_routing_golden(repo_root: Path) -> None:
    assembler = _render_only_assembler(repo_root)

    text = assembler.render(_routing_context())
    expected = GOLDEN_ROUTING.read_text(encoding="utf-8")
    assert text == expected
    assert seal_hash(text) == seal_hash(expected)


def test_quoted_question_still_assembles(repo_root: Path) -> None:
    """A question containing a double quote must not break the envelope.

    Before the filter escaped `"`, the attribute closed early and every
    assemble for that project raised AssemblyError: not well-formed (invalid
    token).
    """
    assembler = _render_only_assembler(repo_root)
    text = assembler.render(_routing_context())

    assert "&quot;Widget Ledger&quot;" in text
    root = ET.fromstring(text)  # raises on the pre-fix output
    questions = [f.get("question") for f in root.iter("fact")]
    assert QUOTED_QUESTION in questions


def test_assemble_survives_a_quoted_answer_from_the_db(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    """The whole load_context -> render path, not just the template."""
    from backend.session_store import utc_now

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO project_knowledge (
                knowledge_id, project_id, question_id, knowledge_tag,
                question_text, answer_label, answer_tag, statement, value_json,
                first_seen, last_confirmed
            ) VALUES ('k-quote', ?, 'gen_q', 'domain',
                      ?, 'Ledger & Billing', 'ledger', 'stmt', '{}', ?, ?)
            """,
            (project_id, QUOTED_QUESTION, utc_now(), utc_now()),
        )
    assembler = PromptAssembler(db, memory=MemoryManager(db), repo_root=repo_root)
    assembled = assembler.assemble(project_id)

    assert "&quot;Widget Ledger&quot;" in assembled.text
    assert "Ledger &amp; Billing" in assembled.text
    root = ET.fromstring(assembled.text)
    assert [f.get("question") for f in root.iter("fact")] == [QUOTED_QUESTION]


def test_no_template_uses_single_quoted_attributes(repo_root: Path) -> None:
    """Licenses leaving the apostrophe unescaped in xml_escape.

    `'` can only terminate an attribute value inside a single-quoted attribute.
    No template has one, so escaping it would only turn every English
    contraction in the prose the model reads into `&apos;`. This test is what
    makes that safe: a single-quoted attribute must fail here rather than
    silently reopen F1.
    """
    offenders = [
        p.name
        for p in sorted((repo_root / "prompts").glob("*.j2"))
        if re.search(r"='\{\{", p.read_text(encoding="utf-8"))
    ]
    assert offenders == []


def test_every_attribute_interpolation_is_escaped(repo_root: Path) -> None:
    """Any new attribute interpolation must be escaped or documented numeric."""
    pattern = re.compile(r'\w+="\{\{([^}]*)\}\}"')
    raw: list[tuple[str, str]] = []
    for path in sorted((repo_root / "prompts").glob("*.j2")):
        for expr in pattern.findall(path.read_text(encoding="utf-8")):
            cleaned = expr.strip()
            if "xml_escape" in cleaned:
                continue
            if cleaned in _UNESCAPED_ATTR_ALLOWLIST:
                continue
            raw.append((path.name, cleaned))
    assert raw == []


def test_assemble_empty_project_omits_constraints(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    assembler = PromptAssembler(db, memory=MemoryManager(db), repo_root=repo_root)
    assembled = assembler.assemble(project_id)
    assert assembled.template_version == "2.1.0"
    assert "<codebase_knowledge" not in assembled.text
    assert "<memory_context" not in assembled.text
    # No snapshot and no routing callable: claim nothing about routing at all.
    assert "<provider_context" not in assembled.text
    # The slider-era constraint blocks are gone for good, not merely empty.
    assert "<budget_envelope" not in assembled.text
    assert "<service_expectations" not in assembled.text
    assert "<quality_bar" not in assembled.text
    assert assembled.context.memory is None
    assert assembled.context.providers is None


def test_answered_knowledge_reaches_the_prompt(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    from backend.session_store import utc_now

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO project_knowledge (
                knowledge_id, project_id, question_id, knowledge_tag,
                question_text, answer_label, answer_tag, statement, value_json,
                first_seen, last_confirmed
            ) VALUES ('k1', ?, 'gen_1', 'run_test',
                      'What must pass before a change ships in promptRemedy?',
                      'Full tests/ suite', 'full_suite', 'stmt', '{}', ?, ?)
            """,
            (project_id, utc_now(), utc_now()),
        )
    assembler = PromptAssembler(db, memory=MemoryManager(db), repo_root=repo_root)
    assembled = assembler.assemble(project_id)
    assert "<codebase_knowledge>" in assembled.text
    assert "Full tests/ suite" in assembled.text
    assert 'tag="run_test"' in assembled.text
    # Nothing routing-related exists for this project, so nothing is claimed.
    assert "<provider_context" not in assembled.text


def test_provider_context_comes_from_the_routing_profile(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    """The block the app actually ships: derived from providers.toml.

    Every profile_tag persisted since v8 is namespaced, so the old MCQ-tag
    derivation dropped 100% of its rows and this block had never rendered.
    """
    assembler = PromptAssembler(
        db,
        memory=MemoryManager(db),
        repo_root=repo_root,
        routing=lambda: {
            "profile": "test-free",
            "access_tier": "free_only",
            "providers": ["groq", "google"],
        },
    )
    assembled = assembler.assemble(project_id)

    assert '<provider_context access_tier="free_only"' in assembled.text
    assert 'routing_profile="test-free"' in assembled.text
    assert "<provider>groq</provider>" in assembled.text
    assert assembled.context.providers is not None
    assert assembled.context.providers.access_tier == "free_only"
    assert assembled.context.providers.providers == ("groq", "google")


def test_provider_context_falls_back_to_the_snapshot(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    """Callers with no routing callable still describe the last snapshot."""
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO profile_snapshots (project_id, version, profile_json)
            VALUES (?, ?, ?)
            """,
            (
                project_id,
                1,
                json.dumps(
                    {
                        "providers": {
                            "profile": "default",
                            "access_tier": "mixed",
                            "providers": ["groq", "anthropic"],
                        }
                    }
                ),
            ),
        )
    assembler = PromptAssembler(db, memory=MemoryManager(db), repo_root=repo_root)
    assembled = assembler.assemble(project_id)

    assert '<provider_context access_tier="mixed"' in assembled.text
    assert 'routing_profile="default"' in assembled.text
    assert "<provider>anthropic</provider>" in assembled.text


def test_answered_codebase_question_never_becomes_a_provider(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    """Namespaced answers stay codebase knowledge now provider context is back.

    This is the rule that stopped "classified" and "sustained" being listed as
    LLM providers under the old catalog; restoring the block must not undo it.
    """
    from backend.session_store import utc_now

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO project_knowledge (
                knowledge_id, project_id, question_id, knowledge_tag,
                question_text, answer_label, answer_tag, statement, value_json,
                first_seen, last_confirmed
            ) VALUES ('k2', ?, 'gen_2', 'run_test',
                      'What must pass before a change ships in promptRemedy?',
                      'Full tests/ suite', 'full_suite', 'stmt', '{}', ?, ?)
            """,
            (project_id, utc_now(), utc_now()),
        )
    assembler = PromptAssembler(
        db,
        memory=MemoryManager(db),
        repo_root=repo_root,
        routing=lambda: {
            "profile": "test-free",
            "access_tier": "free_only",
            "providers": ["groq"],
        },
    )
    assembled = assembler.assemble(project_id)

    assert "<provider>groq</provider>" in assembled.text
    assert "<provider>full_suite</provider>" not in assembled.text
    assert "Full tests/ suite" in assembled.text
