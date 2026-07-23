"""Turn a :class:`~backend.repo_sketch.RepoSketch` into codebase MCQs.

Two lanes, deliberately unequal:

* **Derived** (``derive_fallback_questions``) is deterministic, offline and
  always runs. It reads only the sketch and emits questions naming real files
  and directories. It is the floor: no API key, LOCKDOWN, a flaky endpoint or
  a model that ignores the schema all degrade to exactly this.
* **Generated** (``QuestionGenerator.generate``) is an upgrade layer. It makes
  at most one small, scoped call per sketch facet through the existing gateway
  on the zero-cost ``test-free`` profile, and every draft must survive a
  grounding check against tokens harvested from the sketch before it is
  persisted.

The model never mints an identifier -- it returns labels and tags, and every
``question_id`` / ``option_id`` is constructed locally.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .memory import KNOWLEDGE_UNKNOWN_TAG, uuid7
from .repo_sketch import FACET_ORDER, RepoSketch, sketch_tokens

__all__ = [
    "DraftOption",
    "DraftQuestion",
    "KNOWLEDGE_TAGS",
    "MAX_SESSION_QUESTIONS",
    "QuestionGenerator",
    "QuestionSchemaError",
    "derive_fallback_questions",
    "known_question_prompts",
    "parse_generated_questions",
    "persist_questions",
]

logger = logging.getLogger(__name__)

MAX_SESSION_QUESTIONS = 6
MAX_QUESTIONS_PER_FACET = 2
MAX_RESPONSE_CHARS = 8_000
MAX_CONSECUTIVE_FAILURES = 2

MIN_PROMPT_CHARS = 25
MAX_PROMPT_CHARS = 160
MAX_LABEL_CHARS = 60
MAX_WHY_CHARS = 120
MIN_OPTIONS = 2
MAX_OPTIONS = 5

KNOWLEDGE_TAGS: frozenset[str] = frozenset(
    {
        "run_test",
        "architecture",
        "conventions",
        "ownership",
        "risk",
        "domain",
        "constraints",
    }
)

_ANSWER_TAG_RE = re.compile(r"^[a-z][a-z0-9_]{2,31}$")

_VAGUE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bdo you (want|care|prefer|like)\b",
        r"\bgood (code|quality|practice)",
        r"\bbest practice",
        r"\bin general\b",
        r"\bgenerally\b",
        r"\bany (other|thoughts)",
        r"\bhow do you feel",
        r"\bwould you like",
        r"\bimportant to you\b",
    )
)

# The old product's vocabulary. A generated question that drifts back into
# provider/budget preferences is off-topic by construction.
#
# Split in two on purpose. A *phrase* contains a space, so it can never be a
# name in this repository -- it is matched against the raw draft. A bare *word*
# can genuinely be this repository's own vocabulary (CLAUDE.md, providers.toml,
# a vendored gemini/ package), so it is matched only after every word the
# sketch itself contains has been masked out.
_OFF_TOPIC_PHRASE_RE = re.compile(
    r"\b(api keys?|token budget|llm providers?|monthly spend|latency budget)\b",
    re.IGNORECASE,
)
_OFF_TOPIC_WORD_RE = re.compile(
    r"\b(openai|anthropic|claude|gemini|groq|mistral|openrouter|byok|"
    r"providers?)\b",
    re.IGNORECASE,
)

_WORD_RE = re.compile(r"[a-z0-9_]+")
_ESCAPE_LABEL = "Not sure / varies"
# Shared with the writer that stores it: memory._upsert_knowledge maps this
# answer_tag to status 'unknown', which is what keeps a declined answer out of
# the system prompt.
_ESCAPE_TAG = KNOWLEDGE_UNKNOWN_TAG

# Directories that hold tests, docs or assets rather than shipped code.
_NON_CODE_DIRS: frozenset[str] = frozenset(
    {
        "tests", "test", "docs", "doc", "examples", "example", "scripts",
        "prompts", "fixtures", "benchmarks", "samples", ".github", ".claude",
    }
)

# Suffixes that count as "real code" for the risk question.
_CODE_SUFFIXES: frozenset[str] = frozenset(
    {
        ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
        ".cs", ".rb", ".php", ".c", ".h", ".cpp", ".hpp", ".swift", ".scala",
        ".qml", ".sql",
    }
)


class QuestionSchemaError(ValueError):
    """Raised when a model draft fails the strict question contract."""


@dataclass(frozen=True)
class DraftOption:
    label: str
    answer_tag: str


@dataclass(frozen=True)
class DraftQuestion:
    prompt: str
    knowledge_tag: str
    multi_select: bool
    why_this_matters: str
    options: tuple[DraftOption, ...]
    origin: str = "generated"
    weight: float = 1.0
    rule_id: str = ""


# ---------------------------------------------------------------------------
# Normalisation and duplicate detection
# ---------------------------------------------------------------------------


def _normalize_prompt(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", str(text).lower()).split())


def _content_words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(_normalize_prompt(text)) if len(w) > 2}


def _is_near_duplicate(prompt: str, others: Sequence[str]) -> bool:
    norm = _normalize_prompt(prompt)
    words = _content_words(prompt)
    for other in others:
        if _normalize_prompt(other) == norm:
            return True
        other_words = _content_words(other)
        if not words or not other_words:
            continue
        union = words | other_words
        if len(words & other_words) / len(union) >= 0.6:
            return True
    return False


# ---------------------------------------------------------------------------
# Strict validation of model output
# ---------------------------------------------------------------------------


def _extract_json_object(raw: str) -> Any:
    """Tolerate the two deviations small models actually make: fences, prose."""
    text = str(raw or "").strip()
    if len(text) > MAX_RESPONSE_CHARS:
        raise QuestionSchemaError("malformed_json")
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    raise QuestionSchemaError("malformed_json")


def _mask_repo_words(text: str, tokens: frozenset[str]) -> str:
    """Lowercase ``text`` with every word the sketch itself contains blanked out.

    Grounding accepts a draft precisely because one of its words is a real name
    in this workspace, so that same word must not then be read as the old
    product's vocabulary. ``CLAUDE.md`` is the case that matters: the sketch
    deliberately feeds it to the model as convention evidence, so a repository
    whose conventions live there could otherwise never get a conventions
    question. Masking to a non-word character keeps the surrounding word
    boundaries intact and stops two neighbours fusing into a phrase.

    ``_WORD_RE`` is lowercase-only, which is why ``text`` is lowered first: the
    set of words masked here is then exactly the set of words the grounding
    check in :func:`_validate_draft` intersects with ``tokens``.
    """
    lowered = str(text).lower()
    if not tokens:
        return lowered
    return _WORD_RE.sub(
        lambda m: "#" if m.group(0) in tokens else m.group(0), lowered
    )


def _is_off_topic(text: str, tokens: frozenset[str]) -> bool:
    """True when ``text`` drifts back into provider/budget preferences."""
    lowered = str(text).lower()
    if _OFF_TOPIC_PHRASE_RE.search(lowered):
        return True
    return bool(_OFF_TOPIC_WORD_RE.search(_mask_repo_words(lowered, tokens)))


def _validate_draft(
    payload: Mapping[str, Any],
    *,
    tokens: frozenset[str],
    seen_prompts: Sequence[str],
) -> DraftQuestion:
    prompt = str(payload.get("prompt") or "").strip()
    if not (MIN_PROMPT_CHARS <= len(prompt) <= MAX_PROMPT_CHARS):
        raise QuestionSchemaError("prompt_length")
    if not prompt.endswith("?"):
        raise QuestionSchemaError("not_a_question")

    # Grounding: the single rule that makes "different repo -> different
    # questions" enforceable rather than aspirational.
    prompt_words = set(_WORD_RE.findall(prompt.lower()))
    if not (prompt_words & tokens):
        raise QuestionSchemaError("ungrounded")

    if any(p.search(prompt) for p in _VAGUE_PATTERNS):
        raise QuestionSchemaError("vague")
    if _is_off_topic(prompt, tokens):
        raise QuestionSchemaError("off_topic")

    tag = str(payload.get("knowledge_tag") or "").strip().lower()
    if tag not in KNOWLEDGE_TAGS:
        raise QuestionSchemaError("bad_tag")

    raw_options = payload.get("options")
    if not isinstance(raw_options, list):
        raise QuestionSchemaError("option_count")
    if not (MIN_OPTIONS <= len(raw_options) <= MAX_OPTIONS):
        raise QuestionSchemaError("option_count")

    options: list[DraftOption] = []
    labels_seen: set[str] = set()
    tags_seen: set[str] = set()
    for raw in raw_options:
        if not isinstance(raw, Mapping):
            raise QuestionSchemaError("bad_option")
        label = str(raw.get("label") or "").strip()
        answer_tag = str(raw.get("answer_tag") or "").strip().lower()
        if not label or len(label) > MAX_LABEL_CHARS:
            raise QuestionSchemaError("label_length")
        if _is_off_topic(label, tokens):
            raise QuestionSchemaError("off_topic")
        if not _ANSWER_TAG_RE.match(answer_tag):
            raise QuestionSchemaError("bad_answer_tag")
        key = label.casefold()
        if key in labels_seen or answer_tag in tags_seen:
            raise QuestionSchemaError("duplicate_option")
        labels_seen.add(key)
        tags_seen.add(answer_tag)
        options.append(DraftOption(label=label, answer_tag=answer_tag))

    if _is_near_duplicate(prompt, seen_prompts):
        raise QuestionSchemaError("duplicate_question")

    why = str(payload.get("why_this_matters") or "").strip()
    if len(why) > MAX_WHY_CHARS:
        why = why[: MAX_WHY_CHARS - 1].rstrip() + "…"

    # Always leave an honest escape hatch, but never as the only real answer.
    if _ESCAPE_TAG not in tags_seen and len(options) < MAX_OPTIONS:
        options.append(DraftOption(label=_ESCAPE_LABEL, answer_tag=_ESCAPE_TAG))

    return DraftQuestion(
        prompt=prompt,
        knowledge_tag=tag,
        multi_select=bool(payload.get("multi_select")),
        why_this_matters=why,
        options=tuple(options),
        origin="generated",
        weight=1.0,
    )


def parse_generated_questions(
    raw: str,
    *,
    sketch: RepoSketch,
    accepted: Sequence[str] = (),
    known: Sequence[str] = (),
) -> list[DraftQuestion]:
    """Parse and validate one facet response.

    Partial credit is deliberate: a two-question batch where one is ungrounded
    yields one accepted question, not zero. Only a parse failure -- which the
    caller can repair -- raises.
    """
    data = _extract_json_object(raw)
    if isinstance(data, Mapping):
        items = data.get("questions", data)
        if isinstance(items, Mapping):
            items = [items]
    else:
        items = data
    if not isinstance(items, list):
        raise QuestionSchemaError("malformed_json")

    seen = list(accepted) + list(known)
    out: list[DraftQuestion] = []
    tokens = sketch_tokens(sketch)
    for item in items:
        if len(out) >= MAX_QUESTIONS_PER_FACET:
            break
        if not isinstance(item, Mapping):
            continue
        try:
            draft = _validate_draft(item, tokens=tokens, seen_prompts=seen)
        except QuestionSchemaError as exc:
            logger.info(
                "Rejected generated question (%s): %.90s",
                exc,
                str(item.get("prompt", "")),
            )
            continue
        out.append(draft)
        seen.append(draft.prompt)
    return out


# ---------------------------------------------------------------------------
# Deterministic lane -- the floor
# ---------------------------------------------------------------------------


def _mk(
    rule_id: str,
    prompt: str,
    tag: str,
    why: str,
    options: Sequence[tuple[str, str]],
) -> DraftQuestion:
    opts = [DraftOption(label=lbl[:MAX_LABEL_CHARS], answer_tag=t) for lbl, t in options]
    if not any(o.answer_tag == _ESCAPE_TAG for o in opts):
        opts.append(DraftOption(label=_ESCAPE_LABEL, answer_tag=_ESCAPE_TAG))
    return DraftQuestion(
        prompt=prompt[:MAX_PROMPT_CHARS],
        knowledge_tag=tag,
        multi_select=False,
        why_this_matters=why[:MAX_WHY_CHARS],
        options=tuple(opts[:MAX_OPTIONS]),
        origin="derived",
        weight=0.5,
        rule_id=rule_id,
    )


def derive_fallback_questions(
    sketch: RepoSketch,
    *,
    known: Sequence[str] = (),
    limit: int = MAX_SESSION_QUESTIONS,
) -> list[DraftQuestion]:
    """Repo-specific questions from the sketch alone -- no network, no model.

    Each rule fires only when its evidence exists and embeds a real name from
    the workspace, so two different repositories never produce the same set.
    """
    if sketch.is_empty():
        return []

    # Layering and ownership questions are only interesting between code
    # directories: "may tests/ import backend/" answers itself.
    source_dirs = [
        (name, count)
        for name, count in sketch.top_dirs
        if name not in (".",) and count > 0 and name.lower() not in _NON_CODE_DIRS
    ]
    config_names = [rel for rel, _ in sketch.config_files]
    candidates: list[DraftQuestion] = []

    # D1 -- how a change is verified.
    test_dirs = sorted({p.split("/", 1)[0] for p in sketch.tree if p.startswith(("tests/", "test/"))})
    runner_cfg = next(
        (c for c in config_names if c in ("pytest.ini", "tox.ini", "pyproject.toml", "package.json")),
        None,
    )
    if test_dirs or runner_cfg:
        where = test_dirs[0] if test_dirs else (runner_cfg or "the project")
        opts = []
        if test_dirs:
            opts.append((f"Full {test_dirs[0]}/ suite", "full_suite"))
            opts.append(("Only the tests covering my change", "targeted_subset"))
        if any(c in ("Makefile", "justfile") for c in config_names):
            opts.append(("A make/just target", "make_target"))
        opts.append(("Manual check only", "manual_only"))
        candidates.append(
            _mk(
                "d1_test",
                f"Before a change ships in {sketch.workspace}, what has to pass in {where}?",
                "run_test",
                "Sets the verification bar an assistant must meet before calling work done.",
                opts,
            )
        )

    # D2 -- the supported way in.
    if sketch.entrypoints:
        entry = sketch.entrypoints[0]
        candidates.append(
            _mk(
                "d2_entry",
                f"Is {entry} the only supported way to start {sketch.workspace}?",
                "run_test",
                "Stops an assistant inventing a second launch path.",
                [
                    ("Yes, it is the single entrypoint", "single_entrypoint"),
                    ("No, other entrypoints are supported", "multiple_entrypoints"),
                    ("It is a library; there is no app entrypoint", "library_only"),
                ],
            )
        )

    # D3 -- layering intent between the two biggest directories.
    if len(source_dirs) >= 2:
        a, b = source_dirs[0][0], source_dirs[1][0]
        candidates.append(
            _mk(
                "d3_layer",
                f"Is {a}/ allowed to import from {b}/ in {sketch.workspace}?",
                "architecture",
                "Decides where new code belongs instead of guessing the layering.",
                [
                    (f"Yes, {a}/ may depend on {b}/", "a_to_b"),
                    (f"No, only {b}/ may depend on {a}/", "b_to_a"),
                    ("Neither direction; they are independent", "independent"),
                ],
            )
        )

    # D4 -- which config is authoritative.
    if len(config_names) >= 2:
        cfg_a, cfg_b = config_names[0], config_names[1]
        candidates.append(
            _mk(
                "d4_config",
                f"Which file is authoritative for {sketch.workspace}: {cfg_a} or {cfg_b}?",
                "conventions",
                "Prevents edits landing in the file the project does not read.",
                [
                    (cfg_a, "first_config"),
                    (cfg_b, "second_config"),
                    ("Both, kept in sync deliberately", "both_synced"),
                ],
            )
        )

    # D5 -- the outsized module.
    architecture = sketch.facet("architecture")
    biggest = None
    if architecture is not None:
        for line in architecture.evidence:
            match = re.match(r"largest module: (\S+) \((\d+) KB\)", line)
            if match and int(match.group(2)) >= 20:
                biggest = match.group(1)
                break
    if biggest:
        candidates.append(
            _mk(
                "d5_hot",
                f"Is {biggest} intentionally large, or is it waiting to be split?",
                "architecture",
                "Tells an assistant whether to extend the file or carve it up.",
                [
                    ("Intentional; keep it cohesive", "intentional"),
                    ("It should be split when touched", "pending_split"),
                    ("Split only if a change gets large", "split_if_needed"),
                ],
            )
        )

    # D6 -- sensitive surface.
    risk = sketch.facet("risk_domain")
    risky_path = None
    if risk is not None:
        for line in risk.evidence:
            if not line.startswith("sensitive path: "):
                continue
            candidate = line.split("sensitive path: ", 1)[1]
            # Prefer real code: an architecture .typ document is not a risky
            # surface, it just happens to have "gateway" in its name.
            if any(candidate.endswith(suffix) for suffix in _CODE_SUFFIXES):
                risky_path = candidate
                break
    if risky_path:
        candidates.append(
            _mk(
                "d6_risk",
                f"Does a change under {risky_path} need review beyond the usual?",
                "risk",
                "Flags where an assistant must stop and ask rather than edit freely.",
                [
                    ("Always; treat it as sensitive", "always_review"),
                    ("Only when behaviour or schema changes", "conditional_review"),
                    ("No, it is ordinary code", "no_special_review"),
                ],
            )
        )

    # D7 -- domain vocabulary from the docs.
    heading_terms: list[str] = []
    if risk is not None:
        for line in risk.evidence:
            if line.startswith("doc heading: "):
                term = line.split("doc heading: ", 1)[1].strip()
                if 3 <= len(term) <= 40:
                    heading_terms.append(term)
    if len(heading_terms) >= 2:
        term = heading_terms[0]
        candidates.append(
            _mk(
                "d7_domain",
                f'In {sketch.workspace}, is "{term}" a component, a process, or a convention?',
                "domain",
                "Fixes a domain word an assistant would otherwise use loosely.",
                [
                    ("A concrete component in the code", "component"),
                    ("A process or workflow", "process"),
                    ("A convention or rule we follow", "convention"),
                ],
            )
        )

    # D8 -- ownership of the largest directory.
    if source_dirs:
        owner_dir = source_dirs[0][0]
        candidates.append(
            _mk(
                "d8_own",
                f"When {owner_dir}/ and its tests disagree in {sketch.workspace}, which wins?",
                "ownership",
                "Says whether tests encode intent or merely describe today's behaviour.",
                [
                    ("The tests; they encode intent", "tests_authoritative"),
                    ("The code; tests get updated", "code_authoritative"),
                    ("Depends; raise it rather than pick", "escalate"),
                ],
            )
        )

    out: list[DraftQuestion] = []
    seen: list[str] = list(known)
    for draft in candidates:
        if len(out) >= limit:
            break
        if _is_near_duplicate(draft.prompt, seen):
            continue
        out.append(draft)
        seen.append(draft.prompt)
    return out


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def _question_id(project_id: str, draft: DraftQuestion) -> str:
    if draft.origin == "derived":
        # Stable per (project, rule, wording): a repeat session re-deriving the
        # same question is an INSERT OR IGNORE no-op rather than a duplicate.
        digest = hashlib.sha1(
            f"{project_id}|{draft.rule_id}|{_normalize_prompt(draft.prompt)}".encode("utf-8")
        ).hexdigest()[:16]
        return f"der_{digest}"
    return f"gen_{uuid7().replace('-', '')[:16]}"


def persist_questions(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    session_id: str,
    sketch_fingerprint: str,
    drafts: Sequence[DraftQuestion],
    now: str,
) -> list[str]:
    """Write drafts to the catalog tables and return their question ids.

    ``profile_tag`` is namespaced ``knowledge_tag:answer_tag``. The colon is the
    discriminator every downstream consumer uses to keep codebase answers out
    of the provider profile -- model output can never contain one, because
    ``answer_tag`` is validated against ``^[a-z][a-z0-9_]{2,31}$``.
    """
    written: list[str] = []
    for draft in drafts:
        question_id = _question_id(project_id, draft)
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO mcq_questions (
                question_id, prompt, category, multi_select, weight, active,
                project_id, session_id, origin, knowledge_tag,
                why_this_matters, sketch_fingerprint, created_at
            ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                question_id,
                draft.prompt,
                draft.knowledge_tag,
                1 if draft.multi_select else 0,
                float(draft.weight),
                project_id,
                session_id if draft.origin == "generated" else None,
                draft.origin,
                draft.knowledge_tag,
                draft.why_this_matters,
                sketch_fingerprint,
                now,
            ),
        )
        if not cursor.rowcount:
            # A derived question already on file: reuse it, do not duplicate.
            written.append(question_id)
            continue
        for index, option in enumerate(draft.options, start=1):
            conn.execute(
                """
                INSERT OR IGNORE INTO mcq_options (
                    option_id, question_id, label, profile_tag, sort_order
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    f"{question_id}_o{index}",
                    question_id,
                    option.label,
                    f"{draft.knowledge_tag}:{option.answer_tag}",
                    index,
                ),
            )
        written.append(question_id)
    return written


def known_question_prompts(
    conn: sqlite3.Connection, project_id: str, *, limit: int = 60
) -> list[str]:
    """Prompts already answered for this project (feeds duplicate rejection)."""
    rows = conn.execute(
        """
        -- 'unknown' counts: a question the engineer declined must still read as
        -- "already asked" or the model just regenerates a paraphrase of it
        -- inside the suppression window. 'stale' is deliberately excluded --
        -- a decayed fact should be re-generatable.
        SELECT DISTINCT question_text FROM project_knowledge
        WHERE project_id = ? AND status IN ('active', 'unknown')
        ORDER BY last_confirmed DESC
        LIMIT ?
        """,
        (project_id, limit),
    ).fetchall()
    return [str(r["question_text"]) for r in rows]


def known_answer_lines(
    conn: sqlite3.Connection, project_id: str, *, limit: int = 12
) -> list[str]:
    """Compact "question -> answer" lines for the ALREADY KNOWN prompt block."""
    rows = conn.execute(
        """
        -- 'active' only: never hand the model "Q -> Not sure / varies" as an
        -- established fact. Declined answers still suppress duplicates (see
        -- known_question_prompts), they just are not knowledge.
        SELECT question_text, answer_label FROM project_knowledge
        WHERE project_id = ? AND status = 'active'
        ORDER BY last_confirmed DESC
        LIMIT ?
        """,
        (project_id, limit),
    ).fetchall()
    return [f"{r['question_text']} -> {r['answer_label']}" for r in rows]


# ---------------------------------------------------------------------------
# LLM lane
# ---------------------------------------------------------------------------


def default_prompts_root(repo_root: Path | None = None) -> Path:
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    return (root / "prompts").resolve()


@dataclass
class GenerationOutcome:
    """What the LLM lane managed to do, for status and reporting."""

    accepted: int = 0
    calls: int = 0
    degraded_reason: str | None = None
    question_ids: list[str] = field(default_factory=list)


class QuestionGenerator:
    """Chunked, validated MCQ generation over the zero-cost free profile."""

    def __init__(
        self,
        db: Any,
        *,
        gateway: Any,
        firewall: Any,
        prompts_root: Path | None = None,
        repo_root: Path | None = None,
        profile_name: str = "test-free",
    ) -> None:
        self._db = db
        self._gateway = gateway
        self._firewall = firewall
        self._profile_name = profile_name
        root = (
            Path(prompts_root).resolve()
            if prompts_root is not None
            else default_prompts_root(repo_root)
        )
        self._env = Environment(
            loader=FileSystemLoader(str(root)),
            undefined=StrictUndefined,
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def _render(self, name: str, **ctx: Any) -> str:
        return self._env.get_template(name).render(**ctx)

    def _complete(self, system_text: str, user_text: str, *, run_id: str, project_id: str) -> str:
        """Scrub both messages, dispatch, and restore vault tokens in the reply."""
        sys_art = self._firewall.scrub(system_text, run_id)
        usr_art = self._firewall.scrub(user_text, run_id)
        result = self._gateway.complete(
            sys_art,
            run_id,
            project_id=project_id,
            profile_name=self._profile_name,
            update_run=False,
            messages=[
                {"role": "system", "content": sys_art.text},
                {"role": "user", "content": usr_art.text},
            ],
        )
        return str(self._firewall.restore(str(result.text or ""), run_id).text)

    def generate(
        self,
        *,
        project_id: str,
        session_id: str,
        sketch: RepoSketch,
        run_id: str,
        known: Sequence[str],
        known_lines: Sequence[str],
        deadline_monotonic: float,
        cancel: threading.Event | None = None,
        on_batch: Callable[[list[str]], None] | None = None,
        now_fn: Callable[[], str],
    ) -> GenerationOutcome:
        """One scoped call per facet; persist and report each batch as it lands.

        Never raises: a dead gateway, a rate limit or a model that cannot follow
        the schema all resolve to a ``degraded_reason`` and whatever questions
        already landed.
        """
        outcome = GenerationOutcome()
        accepted_prompts: list[str] = []
        consecutive_failures = 0

        for facet_name in FACET_ORDER:
            if cancel is not None and cancel.is_set():
                outcome.degraded_reason = outcome.degraded_reason or "cancelled"
                break
            if time.monotonic() >= deadline_monotonic:
                outcome.degraded_reason = outcome.degraded_reason or "deadline"
                logger.info("Question generation hit its deadline after %d calls", outcome.calls)
                break
            if outcome.accepted >= MAX_SESSION_QUESTIONS:
                break
            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                outcome.degraded_reason = outcome.degraded_reason or "model_unusable"
                logger.info("Abandoning generation after %d empty facets", consecutive_failures)
                break

            facet = sketch.facet(facet_name)
            if facet is None or not facet.evidence:
                continue

            system_text = self._render("qgen_system.j2")
            user_text = self._render(
                "qgen_facet.j2",
                sketch=sketch,
                facet=facet,
                known=list(known_lines)[:10],
                asked=accepted_prompts[:8],
                max_questions=MAX_QUESTIONS_PER_FACET,
            )

            drafts: list[DraftQuestion] = []
            try:
                outcome.calls += 1
                raw = self._complete(
                    system_text, user_text, run_id=run_id, project_id=project_id
                )
                try:
                    drafts = parse_generated_questions(
                        raw, sketch=sketch, accepted=accepted_prompts, known=known
                    )
                except QuestionSchemaError as exc:
                    if str(exc) != "malformed_json":
                        raise
                    # Exactly one repair attempt, and only for a parse failure.
                    outcome.calls += 1
                    repaired = self._complete(
                        system_text,
                        self._render("qgen_repair.j2", reason=str(exc), offending=raw[:1200]),
                        run_id=run_id,
                        project_id=project_id,
                    )
                    drafts = parse_generated_questions(
                        repaired, sketch=sketch, accepted=accepted_prompts, known=known
                    )
            except QuestionSchemaError as exc:
                logger.info("Facet %s produced no usable questions (%s)", facet_name, exc)
                consecutive_failures += 1
                continue
            except Exception as exc:  # noqa: BLE001 -- the lane is best-effort
                # A dead gateway will not revive inside one prep window, so this
                # is terminal for the whole lane rather than for one facet.
                logger.info("Question generation stopped at facet %s: %s", facet_name, exc)
                outcome.degraded_reason = type(exc).__name__
                break

            if not drafts:
                consecutive_failures += 1
                continue
            consecutive_failures = 0

            room = MAX_SESSION_QUESTIONS - outcome.accepted
            drafts = drafts[:room]
            try:
                with self._db.connection() as conn:
                    ids = persist_questions(
                        conn,
                        project_id=project_id,
                        session_id=session_id,
                        sketch_fingerprint=sketch.fingerprint,
                        drafts=drafts,
                        now=now_fn(),
                    )
            except sqlite3.Error:
                logger.exception("Failed persisting generated questions")
                continue

            outcome.accepted += len(ids)
            outcome.question_ids.extend(ids)
            accepted_prompts.extend(d.prompt for d in drafts)
            if on_batch is not None and ids:
                try:
                    on_batch(list(ids))
                except Exception:  # noqa: BLE001
                    logger.exception("on_batch callback failed")

        logger.info(
            "Question generation finished accepted=%d calls=%d degraded=%s",
            outcome.accepted,
            outcome.calls,
            outcome.degraded_reason,
        )
        return outcome
