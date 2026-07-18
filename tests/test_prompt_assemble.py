"""Prompt assembly golden + empty-block omission."""

from __future__ import annotations

from pathlib import Path

from backend.database import DatabaseManager
from backend.memory import MemoryManager
from backend.prompt_assembly import (
    TEMPLATE_SET_VERSION,
    ConstraintValue,
    PromptAssembler,
    PromptContext,
    SliderGroups,
    seal_hash,
)

GOLDENS = Path(__file__).parent / "goldens"
GOLDEN_PROMPT = GOLDENS / "assembled_prompt_v1_1_0.xml"


def _fixed_context() -> PromptContext:
    return PromptContext(
        project_name="DemoProj",
        profile_version=1,
        generated_at="2026-01-15T12:00:00Z",
        sliders=SliderGroups(
            budget=(
                ConstraintValue(
                    key="monthly_cost_ceiling",
                    label="Monthly API spend ceiling",
                    value=0.0,
                    unit="USD",
                ),
            ),
            service=(),
            quality=(),
        ),
        tags={},
        memory=None,
    )


def test_template_version_is_1_1_0() -> None:
    assert TEMPLATE_SET_VERSION == "1.1.0"


def test_render_matches_golden(repo_root: Path) -> None:
    assembler = PromptAssembler.__new__(PromptAssembler)
    assembler._db = None  # type: ignore[attr-defined]
    assembler._memory = None  # type: ignore[attr-defined]
    from backend.prompt_assembly import build_prompt_env, default_prompts_root

    root = default_prompts_root(repo_root)
    assembler._template_root = root  # type: ignore[attr-defined]
    assembler._env = build_prompt_env(root)  # type: ignore[attr-defined]

    text = assembler.render(_fixed_context())
    expected = GOLDEN_PROMPT.read_text(encoding="utf-8")
    assert text == expected
    assert seal_hash(text) == seal_hash(expected)


def test_assemble_empty_project_omits_constraints(
    db: DatabaseManager, project_id: str, repo_root: Path
) -> None:
    assembler = PromptAssembler(db, memory=MemoryManager(db), repo_root=repo_root)
    assembled = assembler.assemble(project_id)
    assert assembled.template_version == "1.1.0"
    assert "<budget_envelope" not in assembled.text
    assert "<service_expectations" not in assembled.text
    assert "<quality_bar" not in assembled.text
    assert "<memory_context" not in assembled.text
    assert assembled.context.memory is None
