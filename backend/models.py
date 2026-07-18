"""Frozen input models and LangGraph wait-session state for the Wait-Time Optimizer.

These types are the data contracts shared by the UI bridge, SQLite persistence
layer, and the ``wait_session_graph`` orchestrator. Catalog presentation
metadata lives on :class:`SliderDefinition`; captured answers are minimal
:class:`SliderResponse` events. Orchestrator progress is tracked as a plain
serialisable :class:`WaitSessionState` dict.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, TypedDict

__all__ = [
    "EpisodeItem",
    "EpochSummary",
    "LlmRunStatus",
    "McqAnswerDelta",
    "MemoryBundle",
    "NetworkPolicyName",
    "ScrubCertificate",
    "ScrubbedArtifact",
    "SessionDigest",
    "SessionPhase",
    "SliderAnswerDelta",
    "SliderCategory",
    "SliderDefinition",
    "SliderResponse",
    "TraitCategory",
    "TraitItem",
    "TraitStatus",
    "WaitSessionState",
]

LlmRunStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "held",
]

NetworkPolicyName = Literal["SCRUBBED_EGRESS", "LOCKDOWN"]

SessionPhase = Literal[
    "IDLE",
    "WAITING",
    "ASKING",
    "CAPTURING",
    "AGGREGATING",
    "SNAPSHOT",
    "DONE",
]

SliderCategory = Literal["budget", "service", "quality"]

TraitCategory = Literal["budget", "service", "quality", "providers", "workflow"]

TraitStatus = Literal["active", "decayed", "superseded"]


@dataclass(frozen=True)
class SliderDefinition:
    """Catalog entry describing a continuous project-constraint slider.

    Definitions are rows in ``slider_definitions`` (data, not code). Soft-delete
    via ``active`` keeps historical responses referencing retired keys valid.
    """

    slider_key: str
    label: str
    min_value: float
    max_value: float
    step: float
    unit: str | None
    default_value: float
    category: SliderCategory
    active: bool


@dataclass(frozen=True)
class SliderResponse:
    """Append-only answer event for a single slider in a wait session."""

    session_id: str
    slider_key: str
    value: float
    answered_at: str  # ISO-8601 UTC


@dataclass(frozen=True)
class ScrubCertificate:
    """Stamp proving an artifact passed through the privacy firewall."""

    firewall_version: str
    recognizer_set_hash: str
    mapping_count: int
    scrubbed_sha256: str


@dataclass(frozen=True)
class ScrubbedArtifact:
    """Scrubbed prompt text plus its verification certificate."""

    text: str
    certificate: ScrubCertificate


class SliderAnswerDelta(TypedDict):
    """One slider answer captured this session, not yet aggregated."""

    kind: Literal["slider"]
    slider_key: str
    value: float
    answered_at: str


class McqAnswerDelta(TypedDict):
    """One MCQ option pick captured this session, not yet aggregated."""

    kind: Literal["mcq"]
    question_id: str
    option_id: str
    profile_tag: str
    answered_at: str


@dataclass(frozen=True)
class TraitItem:
    """Semantic-memory trait ready for prompt injection (read path)."""

    trait_key: str
    statement: str
    confidence: float
    evidence_count: int
    last_confirmed: str


@dataclass(frozen=True)
class EpisodeItem:
    """Episodic digest selected for prompt injection."""

    session_id: str
    summary: str
    relevance: float
    ended_at: str


@dataclass(frozen=True)
class EpochSummary:
    """Active (or historical) rolled epoch for a project."""

    epoch_id: str
    project_id: str
    first_session_at: str
    last_session_at: str
    session_count: int
    summary_text: str
    token_estimate: int
    superseded: bool
    created_at: str


@dataclass(frozen=True)
class MemoryBundle:
    """Consolidated cross-session memory for the sealed envelope."""

    consolidated_at: str
    traits: tuple[TraitItem, ...]
    epoch_summary: str | None
    episodes: tuple[EpisodeItem, ...]
    token_estimate: int
    bundle_hash: str


@dataclass(frozen=True)
class SessionDigest:
    """Episodic memory record produced at session close."""

    digest_id: str
    session_id: str
    project_id: str
    digest_json: str
    summary_text: str
    token_estimate: int
    created_at: str


class WaitSessionState(TypedDict):
    """LangGraph state for ``wait_session_graph``.

    Checkpointed into the same SQLite file as application data so a crash
    mid-session resumes exactly where it stopped.
    """

    session_id: str
    project_id: str
    run_id: str
    llm_run_status: LlmRunStatus
    phase: SessionPhase
    question_queue: list[str]
    answers_delta: list[dict[str, Any]]
    profile_version: int
    error: str | None
