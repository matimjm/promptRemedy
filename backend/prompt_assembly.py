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
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .database import DatabaseManager
from .gateway import CompletionResult, GatewayService
from .memory import MemoryManager, uuid7
from .models import MemoryBundle
from .privacy import PrivacyFirewall

__all__ = [
    "AssemblyError",
    "AssembledPrompt",
    "ConstraintValue",
    "PromptAssembler",
    "PromptContext",
    "SliderGroups",
    "TEMPLATE_SET_VERSION",
    "build_prompt_env",
    "default_prompts_root",
]

logger = logging.getLogger(__name__)

TEMPLATE_SET_VERSION = "1.1.0"
_DEFAULT_USER_MESSAGE = "Acknowledge the project constraints."


class AssemblyError(Exception):
    """Raised when prompt context load, render, or XML validation fails."""


@dataclass(frozen=True)
class ConstraintValue:
    """One answered slider constraint."""

    key: str
    label: str
    value: float
    unit: str | None


@dataclass(frozen=True)
class SliderGroups:
    """Category buckets for template attribute access (``ctx.sliders.budget``)."""

    budget: tuple[ConstraintValue, ...] = ()
    service: tuple[ConstraintValue, ...] = ()
    quality: tuple[ConstraintValue, ...] = ()


@dataclass(frozen=True)
class PromptContext:
    """Sole Jinja input for system_prompt.xml.j2."""

    project_name: str
    profile_version: int
    generated_at: str
    sliders: SliderGroups
    tags: dict[str, tuple[str, ...]]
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
    env.filters["xml_escape"] = lambda v: _xml_escape(str(v))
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
    ) -> None:
        self._db = db
        self._memory = memory if memory is not None else MemoryManager(db)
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

            answered_sliders = conn.execute(
                """
                SELECT DISTINCT sr.slider_key
                FROM slider_responses sr
                JOIN wait_sessions ws ON ws.session_id = sr.session_id
                JOIN llm_runs lr ON lr.run_id = ws.run_id
                WHERE lr.project_id = ?
                """,
                (project_id,),
            ).fetchall()
            answered_keys = {str(r["slider_key"]) for r in answered_sliders}

            defs = conn.execute(
                """
                SELECT slider_key, label, unit, category, default_value
                FROM slider_definitions
                WHERE active = 1
                """
            ).fetchall()
            def_by_key = {str(r["slider_key"]): r for r in defs}

            # Latest response value per key (fallback if snapshot lacks leaf).
            latest_values: dict[str, float] = {}
            for row in conn.execute(
                """
                SELECT sr.slider_key, sr.value, sr.answered_at
                FROM slider_responses sr
                JOIN wait_sessions ws ON ws.session_id = sr.session_id
                JOIN llm_runs lr ON lr.run_id = ws.run_id
                WHERE lr.project_id = ?
                ORDER BY sr.answered_at ASC
                """,
                (project_id,),
            ).fetchall():
                latest_values[str(row["slider_key"])] = float(row["value"])

            buckets: dict[str, list[ConstraintValue]] = {
                "budget": [],
                "service": [],
                "quality": [],
            }
            for key in sorted(answered_keys):
                meta = def_by_key.get(key)
                if meta is None:
                    continue
                category = str(meta["category"])
                if category not in buckets:
                    continue
                value = _resolve_slider_value(profile, category, key, latest_values)
                if value is None:
                    continue
                unit = meta["unit"]
                buckets[category].append(
                    ConstraintValue(
                        key=key,
                        label=str(meta["label"]),
                        value=float(value),
                        unit=str(unit) if unit is not None else None,
                    )
                )

            mcq_tags = conn.execute(
                """
                SELECT mq.category, mo.profile_tag
                FROM mcq_responses mr
                JOIN mcq_options mo ON mo.option_id = mr.option_id
                JOIN mcq_questions mq ON mq.question_id = mr.question_id
                JOIN wait_sessions ws ON ws.session_id = mr.session_id
                JOIN llm_runs lr ON lr.run_id = ws.run_id
                WHERE lr.project_id = ?
                ORDER BY mq.category ASC, mo.profile_tag ASC
                """,
                (project_id,),
            ).fetchall()

        tags: dict[str, list[str]] = {}
        for row in mcq_tags:
            cat = str(row["category"])
            tag = str(row["profile_tag"])
            tags.setdefault(cat, [])
            if tag not in tags[cat]:
                tags[cat].append(tag)

        # Snapshot providers only when MCQ answers exist for providers category.
        if tags.get("providers") or any(
            t in ("free_only", "byok", "mixed")
            for vals in tags.values()
            for t in vals
        ):
            providers = profile.get("providers")
            if isinstance(providers, dict):
                tier = providers.get("access_tier")
                if tier:
                    tags.setdefault("providers", [])
                    if str(tier) not in tags["providers"]:
                        tags["providers"].insert(0, str(tier))
                plist = providers.get("providers")
                if isinstance(plist, list):
                    tags.setdefault("providers", [])
                    for p in plist:
                        s = str(p)
                        if s and s not in tags["providers"]:
                            tags["providers"].append(s)

        frozen_tags = {
            k: tuple(v) for k, v in sorted((k, v) for k, v in tags.items() if v)
        }
        sliders = SliderGroups(
            budget=tuple(sorted(buckets["budget"], key=lambda c: c.key)),
            service=tuple(sorted(buckets["service"], key=lambda c: c.key)),
            quality=tuple(sorted(buckets["quality"], key=lambda c: c.key)),
        )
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
            sliders=sliders,
            tags=frozen_tags,
            memory=memory,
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


def _resolve_slider_value(
    profile: dict[str, Any],
    category: str,
    key: str,
    latest_values: dict[str, float],
) -> float | None:
    bucket = profile.get(category)
    if isinstance(bucket, dict) and key in bucket:
        try:
            return float(bucket[key])
        except (TypeError, ValueError):
            pass
    if key in latest_values:
        return latest_values[key]
    return None
