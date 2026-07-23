"""Jinja sealed system-prompt assembly from answered project constraints."""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape as _xml_escape

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .database import DatabaseManager
from .gateway import CompletionResult, GatewayService
from .memory import MemoryManager, uuid7
from .models import MemoryBundle
from .privacy import PrivacyFirewall
from .providers import DEFAULT_PROFILE

__all__ = [
    "AssemblyError",
    "AssembledPrompt",
    "KnowledgeFact",
    "PromptAssembler",
    "PromptContext",
    "ProviderContext",
    "TEMPLATE_SET_VERSION",
    "build_prompt_env",
    "default_prompts_root",
]

logger = logging.getLogger(__name__)

# saxutils.escape covers & < > only. XML also requires " to be escaped inside a
# double-quoted attribute value, and every attribute in prompts/ is
# double-quoted: a derived d7_domain question such as
#   In widgetco, is "Widget Ledger" a component, a process, or a convention?
# closed question="..." early and made ET.fromstring reject that project's
# prompt permanently. ' is deliberately left literal -- no template uses
# single-quoted attributes (test_prompt_assemble guards that), and &apos; on
# every English apostrophe would corrupt the prose the model actually reads.
_ATTR_ENTITIES = {'"': "&quot;"}

# 2.1.0: attribute values escape "; <provider_context> now carries the active
# routing profile instead of retired preference-MCQ tags.
TEMPLATE_SET_VERSION = "2.1.0"
_DEFAULT_USER_MESSAGE = "Acknowledge the project constraints."


class AssemblyError(Exception):
    """Raised when prompt context load, render, or XML validation fails."""


@dataclass(frozen=True)
class KnowledgeFact:
    """One thing the user told us about their codebase."""

    tag: str
    question: str
    answer: str
    confidence: float


@dataclass(frozen=True)
class ProviderContext:
    """Where this app can actually send traffic, from providers.toml."""

    access_tier: str  # free_only | byok | mixed
    profile: str  # routing profile name, e.g. test-free
    providers: tuple[str, ...]


@dataclass(frozen=True)
class PromptContext:
    """Sole Jinja input for system_prompt.xml.j2."""

    project_name: str
    profile_version: int
    generated_at: str
    providers: ProviderContext | None = None
    knowledge: tuple[KnowledgeFact, ...] = ()
    memory: MemoryBundle | None = None


@dataclass(frozen=True)
class AssembledPrompt:
    """Sealed system prompt bytes metadata."""

    text: str
    prompt_hash: str
    template_version: str
    context: PromptContext


def default_prompts_root(repo_root: Path | None = None) -> Path:
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    return (root / "prompts").resolve()


def build_prompt_env(template_root: Path) -> Environment:
    """Immutable StrictUndefined Jinja environment for the prompts/ tree."""
    env = Environment(
        loader=FileSystemLoader(str(template_root)),
        undefined=StrictUndefined,
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
        auto_reload=False,
    )
    # One always-safe filter, used at every site. A second attribute-only
    # filter would only reintroduce the wrong-filter-at-one-site mistake that
    # left question="..." unescaped in the first place.
    env.filters["xml_escape"] = lambda v: _xml_escape(str(v), _ATTR_ENTITIES)
    env.globals["template_version"] = TEMPLATE_SET_VERSION
    return env


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def seal_hash(text: str) -> str:
    """SHA-256 of UTF-8 sealed plaintext (persisted as llm_runs.prompt_hash)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PromptAssembler:
    """Load answered constraints → render sealed XML → optional gateway dispatch."""

    def __init__(
        self,
        db: DatabaseManager,
        *,
        template_root: Path | None = None,
        repo_root: Path | None = None,
        memory: MemoryManager | None = None,
        routing: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self._db = db
        self._memory = memory if memory is not None else MemoryManager(db)
        self._routing = routing
        root = (
            Path(template_root).resolve()
            if template_root is not None
            else default_prompts_root(repo_root)
        )
        if not root.is_dir():
            raise AssemblyError(f"prompts directory missing: {root}")
        self._template_root = root
        self._env = build_prompt_env(root)

    @property
    def template_root(self) -> Path:
        return self._template_root

    def load_context(
        self,
        project_id: str,
        *,
        query: str | None = None,
        token_budget: int = 2000,
    ) -> PromptContext:
        """Build PromptContext from latest snapshot + answered response rows."""
        if not project_id:
            raise AssemblyError("project_id is required")

        with self._db.connection() as conn:
            project = conn.execute(
                "SELECT name FROM projects WHERE project_id = ?",
                (project_id,),
            ).fetchone()
            if project is None:
                raise AssemblyError(f"Unknown project_id={project_id}")

            snap = conn.execute(
                """
                SELECT version, profile_json, created_at FROM profile_snapshots
                WHERE project_id = ?
                ORDER BY version DESC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            profile_version = int(snap["version"]) if snap else 0
            generated_at = (
                str(snap["created_at"]) if snap is not None else _utc_now()
            )
            profile: dict[str, Any] = {}
            if snap is not None:
                try:
                    parsed = json.loads(str(snap["profile_json"]))
                    if isinstance(parsed, dict):
                        profile = parsed
                except json.JSONDecodeError as exc:
                    raise AssemblyError(
                        f"Invalid profile_json for project_id={project_id}"
                    ) from exc

            knowledge_rows = conn.execute(
                """
                SELECT knowledge_tag, question_text, answer_label, confidence
                FROM project_knowledge
                WHERE project_id = ? AND status = 'active'
                ORDER BY confidence DESC, knowledge_tag ASC, question_text ASC
                LIMIT 20
                """,
                (project_id,),
            ).fetchall()

        knowledge = tuple(
            KnowledgeFact(
                tag=str(r["knowledge_tag"]),
                question=str(r["question_text"]),
                answer=str(r["answer_label"]),
                confidence=float(r["confidence"]),
            )
            for r in knowledge_rows
        )

        provider_ctx = self._provider_context(profile)
        try:
            memory = self._memory.retrieve_for_prompt(
                project_id, query=query, token_budget=token_budget
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Memory retrieval failed project_id=%s: %s", project_id, exc)
            memory = None
        return PromptContext(
            project_name=str(project["name"]),
            profile_version=profile_version,
            generated_at=generated_at,
            providers=provider_ctx,
            knowledge=knowledge,
            memory=memory,
        )

    def _provider_context(self, profile: dict[str, Any]) -> ProviderContext | None:
        """Live routing profile first, snapshot providers bucket second.

        The preference MCQs that used to answer "which tier?" are retired, so
        this never consults mcq_responses again. A caller built without a
        routing callable (tests, one-shot CLI assembly) still gets whatever the
        last snapshot recorded, and a project with neither gets no block at all
        rather than an invented tier.
        """
        bucket: Any = None
        if self._routing is not None:
            try:
                bucket = self._routing()
            except Exception as exc:  # noqa: BLE001 — never fail an assemble
                logger.warning("Routing callable failed: %s", exc)
                bucket = None
        if not isinstance(bucket, dict):
            bucket = profile.get("providers")
        if not isinstance(bucket, dict):
            return None
        tier = str(bucket.get("access_tier") or "").strip()
        if not tier:
            return None
        raw = bucket.get("providers")
        names = (
            tuple(str(p) for p in raw if str(p)) if isinstance(raw, list) else ()
        )
        # A pre-2.1 snapshot bucket has no "profile" key, and the only writer
        # it could have had is the zero-cost seed in _empty_profile.
        return ProviderContext(
            access_tier=tier,
            profile=str(bucket.get("profile") or DEFAULT_PROFILE),
            providers=names,
        )

    def render(self, ctx: PromptContext) -> str:
        """Render system_prompt.xml.j2 and validate well-formed XML."""
        template = self._env.get_template("system_prompt.xml.j2")
        try:
            text = template.render(ctx=ctx)
        except Exception as exc:  # noqa: BLE001 — surface as AssemblyError
            raise AssemblyError(f"Jinja render failed: {exc}") from exc
        try:
            ET.fromstring(text)
        except ET.ParseError as exc:
            raise AssemblyError(f"Rendered prompt is not well-formed XML: {exc}") from exc
        return text

    def assemble(
        self,
        project_id: str,
        *,
        query: str | None = None,
        token_budget: int = 2000,
    ) -> AssembledPrompt:
        """Load context, render, seal with SHA-256."""
        ctx = self.load_context(
            project_id, query=query, token_budget=token_budget
        )
        text = self.render(ctx)
        digest = seal_hash(text)
        logger.info(
            "Assembled prompt project_id=%s version=%d hash=%s… memory=%s",
            project_id,
            ctx.profile_version,
            digest[:12],
            bool(ctx.memory),
        )
        return AssembledPrompt(
            text=text,
            prompt_hash=digest,
            template_version=TEMPLATE_SET_VERSION,
            context=ctx,
        )

    def assemble_and_dispatch(
        self,
        firewall: PrivacyFirewall,
        gateway: GatewayService,
        *,
        project_id: str,
        run_id: str,
        profile_name: str | None = None,
        update_run: bool = True,
        user_message: str | None = None,
        assembled: AssembledPrompt | None = None,
        token_budget: int = 2000,
    ) -> CompletionResult:
        """Assemble (or reuse), persist prompt_hash, scrub, and gateway-complete."""
        user = user_message or _DEFAULT_USER_MESSAGE
        sealed = assembled or self.assemble(
            project_id, query=user_message, token_budget=token_budget
        )
        with self._db.connection() as conn:
            conn.execute(
                "UPDATE llm_runs SET prompt_hash = ? WHERE run_id = ?",
                (sealed.prompt_hash, run_id),
            )
            if sealed.context.memory is not None:
                self._record_memory_injection(
                    conn,
                    run_id=run_id,
                    project_id=project_id,
                    bundle=sealed.context.memory,
                )
        artifact = firewall.scrub(sealed.text, run_id)
        return gateway.complete(
            artifact,
            run_id,
            project_id=project_id,
            profile_name=profile_name,
            update_run=update_run,
            messages=[
                {"role": "system", "content": artifact.text},
                {"role": "user", "content": user},
            ],
        )

    def _record_memory_injection(
        self,
        conn: sqlite3.Connection,
        *,
        run_id: str,
        project_id: str,
        bundle: MemoryBundle,
    ) -> None:
        """Best-effort audit row; never raises into the dispatch path."""
        try:
            conn.execute(
                """
                INSERT INTO memory_injections (
                    injection_id, run_id, project_id, bundle_hash,
                    token_total, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    uuid7(),
                    run_id,
                    project_id,
                    bundle.bundle_hash,
                    int(bundle.token_estimate),
                    _utc_now(),
                ),
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "Failed to record memory_injections run_id=%s", run_id
            )


