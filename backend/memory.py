"""Cross-session memory: session digests and offline rule-lane consolidation.

Triggered by ``finalize_session`` in the wait-session graph. Digests promote
working-memory ``answers_delta`` into episodic rows; the rule lane upserts
``project_traits`` with confirmation / contradiction / decay semantics.
"""

from __future__ import annotations

import json
import logging
import math
import re
import secrets
import sqlite3
import struct
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from .database import DatabaseManager
from .models import (
    EpisodeItem,
    EpochSummary,
    KnowledgeItem,
    MemoryBundle,
    SessionDigest,
    TraitCategory,
    TraitItem,
)

if TYPE_CHECKING:
    from .gateway import GatewayService
    from .privacy import PrivacyFirewall

__all__ = [
    "CONFIRMATION_CLOSE_FRACTION",
    "DECAY_HALF_LIFE_SESSIONS",
    "DECAY_THRESHOLD",
    "DISTILL_EVERY_N",
    "EMBEDDING_DIMS",
    "EPOCH_TOKEN_CAP",
    "FOLD_BATCH_SIZE",
    "KNOWLEDGE_RECONFIRM_DAYS",
    "KNOWLEDGE_UNKNOWN_TAG",
    "MODERATE_CONFIDENCE",
    "RECENT_HORIZON",
    "RRF_K",
    "TRAIT_STATEMENT_TOKEN_CAP",
    "MemoryStoreError",
    "MemoryManager",
    "cosine_topk",
    "estimate_tokens",
    "knowledge_reconfirm_cutoff",
    "pack_f32",
    "rrf_fuse",
    "unpack_f32",
    "uuid7",
]

logger = logging.getLogger(__name__)

CONFIRMATION_CLOSE_FRACTION = 0.30
MODERATE_CONFIDENCE = 0.55
DECAY_HALF_LIFE_SESSIONS = 24.0
DECAY_THRESHOLD = 0.35
# A codebase fact suppresses its question for this long. After that the question
# is offered again and the answer either re-confirms it (+0.15) or supersedes it.
# Calendar days, not sessions: a renamed directory rots a fact whether or not the
# engineer ran a wait session that week.
KNOWLEDGE_RECONFIRM_DAYS = 45
# answer_tag of the auto-appended "Not sure / varies" escape option. It is a
# declined answer, not a fact: _upsert_knowledge stores it with status
# 'unknown' so prompt assembly (status = 'active') can never quote it, and
# question_gen imports it from here so the tag has exactly one definition.
KNOWLEDGE_UNKNOWN_TAG = "unknown"
_FLOAT_TOL = 1e-9
RRF_K = 60
EMBEDDING_DIMS = 768
RECENT_HORIZON = 8
FOLD_BATCH_SIZE = 10
EPOCH_TOKEN_CAP = 300
DISTILL_EVERY_N = 5
TRAIT_STATEMENT_TOKEN_CAP = 200
_EMBED_SETTING_MODEL = "embedding_model"
_EMBED_SETTING_DIMS = "embedding_dims"
_DEFAULT_EMBED_MODEL = "gemini/gemini-embedding-001"
_MAX_EMBED_ATTEMPTS = 5
_REFLECTION_TEMPLATE = "reflection_epoch.j2"
_TRAIT_DISTILL_TEMPLATE = "reflection_traits.j2"
_TRAIT_CATEGORIES = frozenset(
    {"budget", "service", "quality", "providers", "workflow"}
)
_TRAIT_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")

ZERO_SPEND_STATEMENT = (
    "The project runs exclusively on free-tier quotas with a monthly "
    "API spend ceiling of zero."
)


class MemoryStoreError(Exception):
    """Raised when digest building or rule-lane consolidation fails.

    Deliberately not named ``MemoryError``: shadowing the builtin would let
    ``except`` clauses in this module silently swallow real out-of-memory
    conditions as store failures.
    """


def uuid7() -> str:
    """Generate a time-ordered UUIDv7 string (no external dependency)."""
    # RFC 9562 layout: 48-bit unix ms | ver(4)=7 | 12 random | var(2)=10 | 62 random
    unix_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    uuid_int = (unix_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    hex_str = f"{uuid_int:032x}"
    return (
        f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-"
        f"{hex_str[16:20]}-{hex_str[20:32]}"
    )


def estimate_tokens(text: str) -> int:
    """Token estimator from the memory blueprint: ceil(len/4 * 1.15)."""
    if not text:
        return 0
    return int(math.ceil(len(text) / 4.0 * 1.15))


def pack_f32(vec: Sequence[float]) -> bytes:
    """Little-endian float32 blob for ``digest_vectors.embedding``."""
    return struct.pack(f"<{len(vec)}f", *[float(x) for x in vec])


def unpack_f32(blob: bytes) -> list[float]:
    if len(blob) % 4 != 0:
        raise MemoryStoreError(f"embedding blob length {len(blob)} not divisible by 4")
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def rrf_fuse(
    rank_lists: Sequence[Sequence[str]], *, k: int = RRF_K
) -> dict[str, float]:
    """Reciprocal rank fusion over ordered id lists (rank 1 = best)."""
    scores: dict[str, float] = {}
    for ranks in rank_lists:
        for rank, doc_id in enumerate(ranks, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return scores


def cosine_topk(
    query: Sequence[float],
    id_to_vec: Mapping[str, Sequence[float]],
    *,
    limit: int,
) -> list[str]:
    """Return digest ids ordered by cosine similarity (desc)."""
    if limit <= 0 or not id_to_vec:
        return []
    q = [float(x) for x in query]
    q_norm = math.sqrt(sum(x * x for x in q))
    if q_norm <= 0.0:
        return []
    scored: list[tuple[float, str]] = []
    for doc_id, vec in id_to_vec.items():
        v = [float(x) for x in vec]
        if len(v) != len(q):
            continue
        v_norm = math.sqrt(sum(x * x for x in v))
        if v_norm <= 0.0:
            continue
        dot = sum(a * b for a, b in zip(q, v, strict=True))
        scored.append((dot / (q_norm * v_norm), doc_id))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [doc_id for _, doc_id in scored[:limit]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def knowledge_reconfirm_cutoff(now: str | None = None) -> str:
    """Timestamp before which an answered question becomes askable again.

    Emitted in the same wire format as :func:`_utc_now`
    (``YYYY-MM-DDTHH:MM:SSZ``) so it can be compared lexicographically against
    ``project_knowledge.last_confirmed`` without parsing every row.
    """
    moment = (
        datetime.fromisoformat(now.replace("Z", "+00:00"))
        if now
        else datetime.now(timezone.utc)
    )
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    cutoff = moment - timedelta(days=KNOWLEDGE_RECONFIRM_DAYS)
    return cutoff.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, float) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) <= _FLOAT_TOL
    if isinstance(right, float) and isinstance(left, (int, float)):
        return abs(float(left) - float(right)) <= _FLOAT_TOL
    return left == right


def _payloads_equal(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    if set(a.keys()) != set(b.keys()):
        return False
    return all(_values_equal(a[k], b[k]) for k in a)


# ---------------------------------------------------------------------------
# Trait mapping (table-driven)
# ---------------------------------------------------------------------------

_MCQ_CATEGORY_TO_TRAIT: dict[str, TraitCategory] = {
    "providers": "providers",
    "privacy": "workflow",
    "service": "service",
}


def _mcq_statement(question_id: str, profile_tag: str) -> str:
    return f"For {question_id}, the selected profile tag is {profile_tag}."


def _hard_trim_to_tokens(text: str, *, max_tokens: int = EPOCH_TOKEN_CAP) -> str:
    """Trim text until estimate_tokens is within ``max_tokens``."""
    cleaned = (text or "").strip()
    if estimate_tokens(cleaned) <= max_tokens:
        return cleaned
    # Prefer sentence boundaries; fall back to character cut.
    parts = [p.strip() for p in cleaned.replace("\n", " ").split(".") if p.strip()]
    built: list[str] = []
    for part in parts:
        candidate = ". ".join(built + [part]).strip()
        if built and not candidate.endswith("."):
            candidate += "."
        if estimate_tokens(candidate) > max_tokens:
            break
        built.append(part)
    if built:
        out = ". ".join(built)
        if not out.endswith("."):
            out += "."
        if estimate_tokens(out) <= max_tokens:
            return out
    # Character budget from estimator: tokens ≈ ceil(len/4 * 1.15)
    max_chars = max(64, int(max_tokens / 1.15 * 4))
    return cleaned[:max_chars].rstrip() + "…"


def _parse_trait_distill_payload(text: str) -> list[dict[str, Any]]:
    """Extract a JSON array of trait objects from model output."""
    raw = (text or "").strip()
    if not raw:
        return []
    candidates = [raw]
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, re.IGNORECASE)
    if fence:
        candidates.insert(0, fence.group(1).strip())
    bracket = re.search(r"\[[\s\S]*\]", raw)
    if bracket:
        candidates.insert(0, bracket.group(0))

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "traits" in parsed:
            parsed = parsed["traits"]
        if not isinstance(parsed, list):
            continue
        out: list[dict[str, Any]] = []
        for item in parsed[:5]:
            if isinstance(item, dict):
                out.append(item)
        return out
    return []


class MemoryManager:
    """Builds session digests and consolidates traits via the offline rule lane."""

    def __init__(
        self,
        db: DatabaseManager,
        gateway: GatewayService | None = None,
        firewall: PrivacyFirewall | None = None,
        *,
        prompts_root: Path | None = None,
    ) -> None:
        self._db = db
        self._gateway = gateway
        self._firewall = firewall
        self._drain_lock = threading.Lock()
        self._reflection_lock = threading.Lock()
        root = (
            Path(prompts_root).resolve()
            if prompts_root is not None
            else Path(__file__).resolve().parents[1] / "prompts"
        )
        self._prompts_root = root
        self._reflection_env = Environment(
            loader=FileSystemLoader(str(root)),
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
            auto_reload=False,
        )

    def set_gateway(self, gateway: GatewayService | None) -> None:
        self._gateway = gateway

    def set_firewall(self, firewall: PrivacyFirewall | None) -> None:
        self._firewall = firewall

    def finalize_session(
        self,
        *,
        session_id: str,
        project_id: str,
        run_id: str,
        answers_delta: Sequence[Mapping[str, Any]],
        prior_profile_version: int,
        new_profile_version: int,
    ) -> SessionDigest:
        """Digest + rule lane + session close in one transaction."""
        if not session_id or not project_id or not run_id:
            raise MemoryStoreError("session_id, project_id, and run_id are required")

        try:
            with self._db.connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                digest = self._write_digest(
                    conn,
                    session_id=session_id,
                    project_id=project_id,
                    run_id=run_id,
                    answers_delta=list(answers_delta),
                    prior_profile_version=prior_profile_version,
                    new_profile_version=new_profile_version,
                )
                self._rule_lane_consolidate(
                    conn,
                    project_id=project_id,
                    session_id=session_id,
                    answers_delta=list(answers_delta),
                )
                self._apply_decay(conn, project_id=project_id)
                ended = _utc_now()
                conn.execute(
                    """
                    UPDATE wait_sessions
                    SET phase = 'DONE', ended_at = ?
                    WHERE session_id = ?
                    """,
                    (ended, session_id),
                )
                conn.commit()
        except MemoryStoreError:
            raise
        except sqlite3.Error as exc:
            raise MemoryStoreError(f"finalize_session failed: {exc}") from exc

        self.enqueue_embed(digest.digest_id)
        self.schedule_embed_drain()
        self.schedule_reflection(project_id)

        logger.info(
            "Session finalized session_id=%s digest_id=%s answers=%d",
            session_id,
            digest.digest_id,
            len(answers_delta),
        )
        return digest

    def schedule_embed_drain(self) -> None:
        """Fire-and-forget embed queue drain (daemon thread)."""
        if self._gateway is None:
            return

        def _run() -> None:
            try:
                self.process_embed_queue(self._gateway, limit=8)
            except Exception:  # noqa: BLE001
                logger.exception("embed queue drain failed")

        threading.Thread(target=_run, name="embed-drain", daemon=True).start()

    def schedule_reflection(self, project_id: str) -> None:
        """Fire-and-forget trait distillation then epoch roll for one project."""
        if not project_id:
            return

        def _run() -> None:
            try:
                self.maybe_distill_traits(project_id)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "trait distillation failed project_id=%s", project_id
                )
            try:
                self.maybe_roll_epoch(project_id)
            except Exception:  # noqa: BLE001
                logger.exception("reflection roll failed project_id=%s", project_id)

        threading.Thread(
            target=_run, name=f"reflect-{project_id[:12]}", daemon=True
        ).start()

    def schedule_reflection_scan(self) -> None:
        """Bootstrap: distill/roll any project with enough digests."""
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT project_id, COUNT(*) AS n
                FROM session_digests
                GROUP BY project_id
                HAVING n >= ?
                """,
                (DISTILL_EVERY_N,),
            ).fetchall()
        for row in rows:
            self.schedule_reflection(str(row["project_id"]))

    def get_active_epoch(self, project_id: str) -> EpochSummary | None:
        """Return the non-superseded epoch for ``project_id``, if any."""
        if not project_id:
            raise MemoryStoreError("project_id is required")
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT epoch_id, project_id, first_session_at, last_session_at,
                       session_count, summary_text, token_estimate, superseded,
                       created_at
                FROM epoch_summaries
                WHERE project_id = ? AND superseded = 0
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (project_id,),
            ).fetchone()
        if row is None:
            return None
        return EpochSummary(
            epoch_id=str(row["epoch_id"]),
            project_id=str(row["project_id"]),
            first_session_at=str(row["first_session_at"]),
            last_session_at=str(row["last_session_at"]),
            session_count=int(row["session_count"]),
            summary_text=str(row["summary_text"]),
            token_estimate=int(row["token_estimate"]),
            superseded=bool(row["superseded"]),
            created_at=str(row["created_at"]),
        )

    def maybe_distill_traits(
        self,
        project_id: str,
        gateway: GatewayService | None = None,
        firewall: PrivacyFirewall | None = None,
    ) -> int | None:
        """Every DISTILL_EVERY_N digests: LLM → reflection-origin traits."""
        if not project_id:
            raise MemoryStoreError("project_id is required")
        gw = gateway if gateway is not None else self._gateway
        fw = firewall if firewall is not None else self._firewall
        if gw is None or fw is None:
            logger.debug(
                "maybe_distill_traits skipped (no gateway/firewall) project_id=%s",
                project_id,
            )
            return None

        if not self._reflection_lock.acquire(blocking=False):
            return None
        try:
            digest_count, watermark = self._distill_progress(project_id)
            if digest_count < DISTILL_EVERY_N:
                return None
            if digest_count // DISTILL_EVERY_N <= watermark // DISTILL_EVERY_N:
                return None

            digests = self._load_recent_digests_for_distill(project_id)
            if not digests:
                return None

            prompt = self._render_trait_distill_prompt(digests=digests)
            run_id = self._insert_embed_run(project_id, "reflect:traits")
            artifact = fw.scrub(prompt, run_id)
            result = gw.complete(
                artifact,
                run_id,
                project_id=project_id,
                profile_name="test-free",
                update_run=True,
                messages=[{"role": "user", "content": artifact.text}],
            )
            items = _parse_trait_distill_payload(str(result.text or ""))
            written = 0
            now = _utc_now()
            with self._db.connection() as conn:
                for item in items:
                    if self._upsert_reflection_trait(
                        conn, project_id=project_id, item=item, now=now
                    ):
                        written += 1
                conn.execute(
                    """
                    UPDATE projects
                    SET trait_distill_digest_count = ?
                    WHERE project_id = ?
                    """,
                    (digest_count, project_id),
                )
            logger.info(
                "Distilled %d reflection traits project_id=%s digests=%d",
                written,
                project_id,
                digest_count,
            )
            return written
        except Exception:  # noqa: BLE001
            logger.exception("maybe_distill_traits failed project_id=%s", project_id)
            return None
        finally:
            self._reflection_lock.release()

    def _distill_progress(self, project_id: str) -> tuple[int, int]:
        with self._db.connection() as conn:
            count_row = conn.execute(
                """
                SELECT COUNT(*) AS n FROM session_digests WHERE project_id = ?
                """,
                (project_id,),
            ).fetchone()
            wm_row = conn.execute(
                """
                SELECT trait_distill_digest_count FROM projects WHERE project_id = ?
                """,
                (project_id,),
            ).fetchone()
        digest_count = int(count_row["n"]) if count_row else 0
        watermark = int(wm_row["trait_distill_digest_count"]) if wm_row else 0
        return digest_count, watermark

    def _load_recent_digests_for_distill(
        self, project_id: str
    ) -> list[dict[str, Any]]:
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT digest_id, summary_text, digest_json, created_at
                FROM session_digests
                WHERE project_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (project_id, DISTILL_EVERY_N),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in reversed(rows):
            run: dict[str, Any] = {}
            try:
                body = json.loads(str(row["digest_json"] or "{}"))
                if isinstance(body, dict):
                    raw_run = body.get("run") or {}
                    if isinstance(raw_run, dict):
                        run = {
                            "provider": str(raw_run.get("provider") or ""),
                            "model": str(raw_run.get("model") or ""),
                            "status": str(raw_run.get("status") or ""),
                        }
            except json.JSONDecodeError:
                run = {}
            out.append(
                {
                    "digest_id": str(row["digest_id"]),
                    "summary_text": str(row["summary_text"] or ""),
                    "created_at": str(row["created_at"]),
                    "run": run,
                }
            )
        return out

    def _render_trait_distill_prompt(
        self, *, digests: Sequence[Mapping[str, Any]]
    ) -> str:
        template = self._reflection_env.get_template(_TRAIT_DISTILL_TEMPLATE)
        return template.render(digests=list(digests))

    def _upsert_reflection_trait(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        item: Mapping[str, Any],
        now: str,
    ) -> bool:
        trait_key = str(item.get("trait_key") or "").strip().lower()
        category = str(item.get("category") or "").strip().lower()
        statement = str(item.get("statement") or "").strip()
        if not trait_key or not _TRAIT_KEY_RE.match(trait_key):
            return False
        if category not in _TRAIT_CATEGORIES:
            return False
        if not statement:
            return False
        statement = _hard_trim_to_tokens(
            statement, max_tokens=TRAIT_STATEMENT_TOKEN_CAP
        )
        raw_value = item.get("value_json")
        if isinstance(raw_value, Mapping):
            value_payload: dict[str, Any] = dict(raw_value)
        elif raw_value is None:
            value_payload = {"statement": statement}
        else:
            value_payload = {"raw": raw_value}

        active = conn.execute(
            """
            SELECT trait_id, origin, value_json, confidence
            FROM project_traits
            WHERE project_id = ? AND trait_key = ? AND status = 'active'
            """,
            (project_id, trait_key),
        ).fetchone()
        if active is not None and str(active["origin"] or "rule") == "rule":
            logger.debug(
                "Skip reflection trait overwrite of rule-lane key=%s", trait_key
            )
            return False

        self._upsert_trait(
            conn,
            project_id=project_id,
            trait_key=trait_key,
            category=category,  # type: ignore[arg-type]
            statement=statement,
            value_payload=value_payload,
            now=now,
            origin="reflection",
        )
        return True

    def maybe_roll_epoch(
        self,
        project_id: str,
        gateway: GatewayService | None = None,
        firewall: PrivacyFirewall | None = None,
    ) -> EpochSummary | None:
        """Fold oldest uncovered digests into a new epoch when past horizon."""
        if not project_id:
            raise MemoryStoreError("project_id is required")
        gw = gateway if gateway is not None else self._gateway
        fw = firewall if firewall is not None else self._firewall
        if gw is None or fw is None:
            logger.debug(
                "maybe_roll_epoch skipped (no gateway/firewall) project_id=%s",
                project_id,
            )
            return None

        if not self._reflection_lock.acquire(blocking=False):
            return None
        try:
            batch = self._select_fold_batch(project_id)
            if not batch:
                return None
            prior = self.get_active_epoch(project_id)
            prompt = self._render_reflection_prompt(
                prior_epoch=prior.summary_text if prior else None,
                digests=batch,
            )
            run_id = self._insert_embed_run(project_id, "reflect:epoch")
            artifact = fw.scrub(prompt, run_id)
            result = gw.complete(
                artifact,
                run_id,
                project_id=project_id,
                profile_name="test-free",
                update_run=True,
                messages=[{"role": "user", "content": artifact.text}],
            )
            summary = _hard_trim_to_tokens(
                str(result.text or "").strip(), max_tokens=EPOCH_TOKEN_CAP
            )
            if not summary:
                logger.warning("Empty reflection summary project_id=%s", project_id)
                return None
            return self._persist_epoch(
                project_id=project_id,
                digests=batch,
                prior=prior,
                summary_text=summary,
            )
        except Exception:  # noqa: BLE001
            logger.exception("maybe_roll_epoch failed project_id=%s", project_id)
            return None
        finally:
            self._reflection_lock.release()

    def _select_fold_batch(
        self, project_id: str
    ) -> list[dict[str, str]]:
        """Oldest uncovered digests to fold, or empty if under horizon."""
        with self._db.connection() as conn:
            active = conn.execute(
                """
                SELECT last_session_at FROM epoch_summaries
                WHERE project_id = ? AND superseded = 0
                ORDER BY created_at DESC LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            cutoff = str(active["last_session_at"]) if active else None
            if cutoff:
                rows = conn.execute(
                    """
                    SELECT digest_id, summary_text, created_at
                    FROM session_digests
                    WHERE project_id = ? AND created_at > ?
                    ORDER BY created_at ASC
                    """,
                    (project_id, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT digest_id, summary_text, created_at
                    FROM session_digests
                    WHERE project_id = ?
                    ORDER BY created_at ASC
                    """,
                    (project_id,),
                ).fetchall()
        uncovered = [
            {
                "digest_id": str(r["digest_id"]),
                "summary_text": str(r["summary_text"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
        if len(uncovered) <= RECENT_HORIZON:
            return []
        excess = len(uncovered) - RECENT_HORIZON
        fold_n = min(FOLD_BATCH_SIZE, excess)
        return uncovered[:fold_n]

    def _render_reflection_prompt(
        self,
        *,
        prior_epoch: str | None,
        digests: Sequence[Mapping[str, str]],
    ) -> str:
        template = self._reflection_env.get_template(_REFLECTION_TEMPLATE)
        return template.render(prior_epoch=prior_epoch, digests=list(digests))

    def _persist_epoch(
        self,
        *,
        project_id: str,
        digests: Sequence[Mapping[str, str]],
        prior: EpochSummary | None,
        summary_text: str,
    ) -> EpochSummary:
        first_at = digests[0]["created_at"]
        last_at = digests[-1]["created_at"]
        session_count = len(digests)
        if prior is not None:
            first_at = min(prior.first_session_at, first_at)
            session_count = prior.session_count + len(digests)
        token_estimate = estimate_tokens(summary_text)
        epoch_id = uuid7()
        created_at = _utc_now()
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE epoch_summaries
                SET superseded = 1
                WHERE project_id = ? AND superseded = 0
                """,
                (project_id,),
            )
            conn.execute(
                """
                INSERT INTO epoch_summaries (
                    epoch_id, project_id, first_session_at, last_session_at,
                    session_count, summary_text, token_estimate, superseded,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    epoch_id,
                    project_id,
                    first_at,
                    last_at,
                    session_count,
                    summary_text,
                    token_estimate,
                    created_at,
                ),
            )
        logger.info(
            "Epoch rolled project_id=%s epoch_id=%s folded=%d tokens=%d",
            project_id,
            epoch_id,
            len(digests),
            token_estimate,
        )
        return EpochSummary(
            epoch_id=epoch_id,
            project_id=project_id,
            first_session_at=first_at,
            last_session_at=last_at,
            session_count=session_count,
            summary_text=summary_text,
            token_estimate=token_estimate,
            superseded=False,
            created_at=created_at,
        )

    def enqueue_embed(self, digest_id: str) -> None:
        """Idempotent pending embed job for ``digest_id``."""
        if not digest_id:
            raise MemoryStoreError("digest_id is required")
        now = _utc_now()
        with self._db.connection() as conn:
            existing = conn.execute(
                "SELECT job_id FROM embed_jobs WHERE digest_id = ?",
                (digest_id,),
            ).fetchone()
            if existing is not None:
                return
            conn.execute(
                """
                INSERT INTO embed_jobs (
                    job_id, digest_id, status, attempts, last_error,
                    next_attempt_at, created_at, updated_at
                ) VALUES (?, ?, 'pending', 0, NULL, ?, ?, ?)
                """,
                (uuid7(), digest_id, now, now, now),
            )

    def ensure_embedding_model(self) -> None:
        """Drop vectors and requeue when configured model/dims change."""
        with self._db.connection() as conn:
            model = self._setting(conn, _EMBED_SETTING_MODEL, _DEFAULT_EMBED_MODEL)
            dims_s = self._setting(conn, _EMBED_SETTING_DIMS, str(EMBEDDING_DIMS))
            try:
                dims = int(dims_s)
            except ValueError:
                dims = EMBEDDING_DIMS

            mismatch = conn.execute(
                """
                SELECT COUNT(*) AS n FROM digest_vectors
                WHERE model != ? OR dims != ?
                """,
                (model, dims),
            ).fetchone()
            n = int(mismatch["n"]) if mismatch else 0
            if n == 0:
                return

            logger.warning(
                "Embedding model/dims changed; dropping %d vectors for re-embed",
                n,
            )
            conn.execute("DELETE FROM digest_vectors")
            now = _utc_now()
            missing = conn.execute(
                """
                SELECT sd.digest_id
                FROM session_digests sd
                LEFT JOIN digest_vectors dv ON dv.digest_id = sd.digest_id
                WHERE dv.digest_id IS NULL
                """
            ).fetchall()
            for row in missing:
                digest_id = str(row["digest_id"])
                existing = conn.execute(
                    "SELECT job_id, status FROM embed_jobs WHERE digest_id = ?",
                    (digest_id,),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO embed_jobs (
                            job_id, digest_id, status, attempts, last_error,
                            next_attempt_at, created_at, updated_at
                        ) VALUES (?, ?, 'pending', 0, NULL, ?, ?, ?)
                        """,
                        (uuid7(), digest_id, now, now, now),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE embed_jobs
                        SET status = 'pending', attempts = 0, last_error = NULL,
                            next_attempt_at = ?, updated_at = ?
                        WHERE digest_id = ?
                        """,
                        (now, now, digest_id),
                    )

    def process_embed_queue(
        self,
        gateway: GatewayService | None = None,
        *,
        limit: int = 8,
    ) -> int:
        """Process due embed jobs; return number succeeded."""
        gw = gateway if gateway is not None else self._gateway
        if gw is None:
            return 0
        self.ensure_embedding_model()
        if not self._drain_lock.acquire(blocking=False):
            return 0
        succeeded = 0
        try:
            now = _utc_now()
            with self._db.connection() as conn:
                jobs = conn.execute(
                    """
                    SELECT ej.job_id, ej.digest_id, ej.attempts, sd.summary_text,
                           sd.project_id
                    FROM embed_jobs ej
                    JOIN session_digests sd ON sd.digest_id = ej.digest_id
                    WHERE ej.status = 'pending'
                      AND ej.next_attempt_at <= ?
                    ORDER BY ej.next_attempt_at ASC
                    LIMIT ?
                    """,
                    (now, max(0, limit)),
                ).fetchall()
                model = self._setting(conn, _EMBED_SETTING_MODEL, _DEFAULT_EMBED_MODEL)
                dims = int(
                    self._setting(conn, _EMBED_SETTING_DIMS, str(EMBEDDING_DIMS))
                )

            for job in jobs:
                job_id = str(job["job_id"])
                digest_id = str(job["digest_id"])
                attempts = int(job["attempts"])
                summary = str(job["summary_text"])
                project_id = str(job["project_id"])
                try:
                    run_id = self._insert_embed_run(
                        project_id, f"embed:{digest_id}"
                    )
                    vectors = gw.embed([summary], run_id=run_id)
                    if not vectors:
                        raise MemoryStoreError("embed returned empty vectors")
                    blob = pack_f32(vectors[0])
                    if len(vectors[0]) != dims:
                        raise MemoryStoreError(
                            f"embed dims {len(vectors[0])} != configured {dims}"
                        )
                    done_at = _utc_now()
                    with self._db.connection() as conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO digest_vectors (
                                digest_id, embedding, model, dims
                            ) VALUES (?, ?, ?, ?)
                            """,
                            (digest_id, blob, model, dims),
                        )
                        conn.execute(
                            """
                            UPDATE embed_jobs
                            SET status = 'succeeded', attempts = ?,
                                last_error = NULL, updated_at = ?
                            WHERE job_id = ?
                            """,
                            (attempts + 1, done_at, job_id),
                        )
                    succeeded += 1
                except Exception as exc:  # noqa: BLE001
                    attempts += 1
                    delay = min(3600, 2**attempts)
                    next_at = (
                        datetime.now(timezone.utc) + timedelta(seconds=delay)
                    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                    status = "failed" if attempts >= _MAX_EMBED_ATTEMPTS else "pending"
                    with self._db.connection() as conn:
                        conn.execute(
                            """
                            UPDATE embed_jobs
                            SET status = ?, attempts = ?, last_error = ?,
                                next_attempt_at = ?, updated_at = ?
                            WHERE job_id = ?
                            """,
                            (
                                status,
                                attempts,
                                str(exc)[:500],
                                next_at,
                                _utc_now(),
                                job_id,
                            ),
                        )
                    logger.warning(
                        "embed job failed job_id=%s attempts=%d status=%s: %s",
                        job_id,
                        attempts,
                        status,
                        exc,
                    )
        finally:
            self._drain_lock.release()
        return succeeded

    @staticmethod
    def _setting(conn: sqlite3.Connection, key: str, default: str) -> str:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return default
        return str(row["value"])

    def _insert_embed_run(self, project_id: str, prompt_hash: str) -> str:
        """Insert an optimizer-owned llm_runs row for embed audit."""
        run_id = uuid7()
        started = _utc_now()
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO llm_runs (
                    run_id, project_id, provider, model, prompt_hash,
                    status, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    project_id,
                    "test-free",
                    "embed",
                    prompt_hash,
                    "running",
                    started,
                ),
            )
        return run_id

    # -- digest ---------------------------------------------------------------

    def _write_digest(
        self,
        conn: sqlite3.Connection,
        *,
        session_id: str,
        project_id: str,
        run_id: str,
        answers_delta: list[Mapping[str, Any]],
        prior_profile_version: int,
        new_profile_version: int,
    ) -> SessionDigest:
        run = conn.execute(
            """
            SELECT provider, model, status FROM llm_runs WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        if run is None:
            raise MemoryStoreError(f"llm_runs row missing for run_id={run_id}")

        digest_body = {
            "session_id": session_id,
            "project_id": project_id,
            "run_id": run_id,
            "prior_profile_version": prior_profile_version,
            "new_profile_version": new_profile_version,
            "run": {
                "provider": run["provider"],
                "model": run["model"],
                "status": run["status"],
            },
            "answers": list(answers_delta),
        }
        digest_json = json.dumps(digest_body, sort_keys=True, separators=(",", ":"))
        summary_text = self._render_summary(
            conn,
            answers_delta=answers_delta,
            provider=str(run["provider"]),
            model=str(run["model"]),
            status=str(run["status"]),
        )
        token_estimate = estimate_tokens(summary_text)
        digest_id = uuid7()
        created_at = _utc_now()

        conn.execute(
            """
            INSERT INTO session_digests (
                digest_id, session_id, project_id, digest_json,
                summary_text, token_estimate, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest_id,
                session_id,
                project_id,
                digest_json,
                summary_text,
                token_estimate,
                created_at,
            ),
        )
        conn.execute(
            """
            INSERT INTO digest_fts (digest_id, summary_text) VALUES (?, ?)
            """,
            (digest_id, summary_text),
        )
        return SessionDigest(
            digest_id=digest_id,
            session_id=session_id,
            project_id=project_id,
            digest_json=digest_json,
            summary_text=summary_text,
            token_estimate=token_estimate,
            created_at=created_at,
        )

    def _render_summary(
        self,
        conn: sqlite3.Connection,
        *,
        answers_delta: Sequence[Mapping[str, Any]],
        provider: str,
        model: str,
        status: str,
    ) -> str:
        sentences: list[str] = []
        for answer in answers_delta:
            if answer.get("kind") != "mcq":
                continue
            tag = str(answer.get("profile_tag", ""))
            qid = str(answer.get("question_id", ""))
            if ":" in tag:
                row = conn.execute(
                    """
                    SELECT q.prompt AS prompt, o.label AS label
                    FROM mcq_questions q
                    JOIN mcq_options o ON o.option_id = ?
                    WHERE q.question_id = ?
                    """,
                    (str(answer.get("option_id", "")), qid),
                ).fetchone()
                if row is not None:
                    sentences.append(f"{row['prompt']} {row['label']}.")
                    continue
            sentences.append(f"Selected {tag} for {qid}.")
        sentences.append(f"Run via {provider}/{model} ended {status}.")
        # Keep at most two sentences (prefer answer + run, or first answer + run).
        if len(sentences) == 1:
            return sentences[0]
        if len(sentences) == 2:
            return " ".join(sentences)
        return f"{sentences[0]} {sentences[-1]}"

    # -- rule lane ------------------------------------------------------------

    def _rule_lane_consolidate(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        answers_delta: Sequence[Mapping[str, Any]],
        session_id: str = "",
    ) -> None:
        now = _utc_now()
        knowledge: list[Mapping[str, Any]] = []
        for answer in answers_delta:
            if answer.get("kind") != "mcq":
                continue
            # A namespaced profile_tag ("architecture:single_module") marks a
            # codebase answer. Those become durable knowledge; only the legacy
            # preference vocabulary still folds into traits.
            if ":" in str(answer.get("profile_tag", "")):
                knowledge.append(answer)
            else:
                self._upsert_mcq_trait(conn, project_id, answer, now)
        if knowledge:
            self._consolidate_knowledge(
                conn, project_id, knowledge, now, session_id=session_id
            )

    def _consolidate_knowledge(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        answers: Sequence[Mapping[str, Any]],
        now: str,
        *,
        session_id: str = "",
    ) -> None:
        """Retire contradicted answers once per question, then upsert each pick.

        The sweep runs before any row of this batch exists, so the outcome does
        not depend on the order the deltas arrive in. A multi-select confirm can
        neither retire its own siblings (the per-delta sweep did, via their
        older ``source_session_id``) nor silently reset the history of an option
        that was merely re-picked.
        """
        selected: dict[str, list[str]] = {}
        for answer in answers:
            question_id = str(answer.get("question_id") or "")
            profile_tag = str(answer.get("profile_tag") or "")
            if not question_id or ":" not in profile_tag:
                raise MemoryStoreError(
                    f"Malformed codebase answer delta question_id={question_id!r}"
                )
            answer_tag = profile_tag.split(":", 1)[1]
            tags = selected.setdefault(question_id, [])
            if answer_tag not in tags:
                tags.append(answer_tag)

        for question_id, tags in selected.items():
            placeholders = ",".join("?" for _ in tags)
            conn.execute(
                f"""
                UPDATE project_knowledge SET status = 'superseded'
                WHERE project_id = ? AND question_id = ?
                  AND status IN ('active', 'unknown', 'stale')
                  AND answer_tag NOT IN ({placeholders})
                """,
                (project_id, question_id, *tags),
            )

        for answer in answers:
            self._upsert_knowledge(
                conn, project_id, answer, now, session_id=session_id
            )

    def _upsert_knowledge(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        answer: Mapping[str, Any],
        now: str,
        *,
        session_id: str = "",
    ) -> None:
        """Record one answered codebase question as a durable project fact.

        Runs inside ``finalize_session``'s transaction, so the knowledge write
        is atomic with the digest. Call it through ``_consolidate_knowledge``:
        retiring the options the engineer did *not* pick is that method's job,
        and doing it here, per delta, is what made a multi-select confirm
        supersede its own re-affirmed sibling.
        """
        question_id = str(answer.get("question_id") or "")
        option_id = str(answer.get("option_id") or "")
        profile_tag = str(answer.get("profile_tag") or "")
        if not question_id or not option_id or ":" not in profile_tag:
            raise MemoryStoreError(
                f"Malformed codebase answer delta question_id={question_id!r}"
            )
        knowledge_tag, answer_tag = profile_tag.split(":", 1)

        row = conn.execute(
            """
            SELECT q.prompt AS prompt, o.label AS label
            FROM mcq_questions q
            JOIN mcq_options o ON o.question_id = q.question_id
            WHERE q.question_id = ? AND o.option_id = ?
            """,
            (question_id, option_id),
        ).fetchone()
        if row is None:
            raise MemoryStoreError(
                f"No catalog row for question_id={question_id} option_id={option_id}"
            )
        question_text = str(row["prompt"])
        answer_label = str(row["label"])
        statement = f"{question_text} {answer_label}"
        value_json = json.dumps(
            {
                "question_id": question_id,
                "option_id": option_id,
                "knowledge_tag": knowledge_tag,
                "answer_tag": answer_tag,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

        target_status = (
            "unknown" if answer_tag == KNOWLEDGE_UNKNOWN_TAG else "active"
        )
        existing = conn.execute(
            """
            SELECT knowledge_id, evidence_count, confidence
            FROM project_knowledge
            WHERE project_id = ? AND question_id = ? AND answer_tag = ?
              AND status IN ('active', 'unknown', 'stale')
            ORDER BY last_confirmed DESC, knowledge_id DESC
            LIMIT 1
            """,
            (project_id, question_id, answer_tag),
        ).fetchone()
        if existing is not None:
            # Re-confirmed: the same answer given again is stronger evidence.
            # source_session_id follows the confirmation (it is provenance, and
            # a stale one used to make the row look like an older session's).
            # status is rewritten from the answer_tag, so a decayed fact revives
            # with its history and an escape answer can never be promoted.
            conn.execute(
                """
                UPDATE project_knowledge
                SET evidence_count = ?, confidence = ?, last_confirmed = ?,
                    statement = ?, answer_label = ?, question_text = ?,
                    status = ?,
                    source_session_id = COALESCE(?, source_session_id)
                WHERE knowledge_id = ?
                """,
                (
                    int(existing["evidence_count"]) + 1,
                    min(1.0, float(existing["confidence"]) + 0.15),
                    now,
                    statement,
                    answer_label,
                    question_text,
                    target_status,
                    session_id or None,
                    str(existing["knowledge_id"]),
                ),
            )
            return

        conn.execute(
            """
            INSERT INTO project_knowledge (
                knowledge_id, project_id, question_id, knowledge_tag,
                question_text, answer_label, answer_tag, statement, value_json,
                confidence, evidence_count, first_seen, last_confirmed,
                status, source_session_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (
                uuid7(),
                project_id,
                question_id,
                knowledge_tag,
                question_text,
                answer_label,
                answer_tag,
                statement,
                value_json,
                0.55,
                now,
                now,
                target_status,
                session_id or None,
            ),
        )

    def list_knowledge(
        self, project_id: str, *, limit: int = 20
    ) -> list[KnowledgeItem]:
        """Active codebase facts, most recently confirmed first."""
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT question_id, knowledge_tag, question_text, answer_label,
                       answer_tag, statement, confidence, last_confirmed
                FROM project_knowledge
                WHERE project_id = ? AND status = 'active'
                ORDER BY confidence DESC, last_confirmed DESC
                LIMIT ?
                """,
                (project_id, limit),
            ).fetchall()
        return [
            KnowledgeItem(
                question_id=str(r["question_id"]),
                knowledge_tag=str(r["knowledge_tag"]),
                question_text=str(r["question_text"]),
                answer_label=str(r["answer_label"]),
                answer_tag=str(r["answer_tag"]),
                statement=str(r["statement"]),
                confidence=float(r["confidence"]),
                last_confirmed=str(r["last_confirmed"]),
            )
            for r in rows
        ]

    def ensure_zero_spend_trait(self, project_id: str, *, zero_spend: bool) -> None:
        """Keep the zero-spend commitment trait in step with the two levers.

        The monthly-ceiling slider used to be the only writer of this trait.
        The guarantee now follows the routing profile *or* the ``app_settings``
        monthly ceiling: either a profile with no priced deployment, or a $0
        ceiling that strips priced deployments at the budget gate.
        """
        if not project_id:
            return
        now = _utc_now()
        try:
            with self._db.connection() as conn:
                if zero_spend:
                    self._upsert_trait(
                        conn,
                        project_id=project_id,
                        trait_key="budget.zero_spend_commitment",
                        category="budget",
                        statement=ZERO_SPEND_STATEMENT,
                        value_payload={"monthly_cost_ceiling": 0.0},
                        now=now,
                    )
                else:
                    conn.execute(
                        """
                        UPDATE project_traits SET status = 'superseded'
                        WHERE project_id = ?
                          AND trait_key = 'budget.zero_spend_commitment'
                          AND status = 'active'
                        """,
                        (project_id,),
                    )
        except sqlite3.Error:
            logger.exception("ensure_zero_spend_trait failed project_id=%s", project_id)

    def _upsert_mcq_trait(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        answer: Mapping[str, Any],
        now: str,
    ) -> None:
        question_id = str(answer["question_id"])
        option_id = str(answer["option_id"])
        profile_tag = str(answer["profile_tag"])
        q_row = conn.execute(
            "SELECT category FROM mcq_questions WHERE question_id = ?",
            (question_id,),
        ).fetchone()
        q_category = str(q_row["category"]) if q_row else "providers"
        trait_category = _MCQ_CATEGORY_TO_TRAIT.get(q_category, "workflow")
        if trait_category == "providers":
            trait_key = f"providers.{profile_tag}"
        elif q_category == "privacy":
            trait_key = f"privacy.{profile_tag}"
            trait_category = "workflow"
        else:
            trait_key = f"service.{profile_tag}"
        payload = {
            "question_id": question_id,
            "option_id": option_id,
            "profile_tag": profile_tag,
        }
        statement = _mcq_statement(question_id, profile_tag)
        self._upsert_trait(
            conn,
            project_id=project_id,
            trait_key=trait_key,
            category=trait_category,
            statement=statement,
            value_payload=payload,
            now=now,
        )

    def _upsert_trait(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        trait_key: str,
        category: TraitCategory,
        statement: str,
        value_payload: Mapping[str, Any],
        now: str,
        origin: str = "rule",
    ) -> None:
        value_json = json.dumps(value_payload, sort_keys=True, separators=(",", ":"))
        origin_s = origin if origin in ("rule", "reflection") else "rule"
        active = conn.execute(
            """
            SELECT trait_id, value_json, confidence, evidence_count, origin
            FROM project_traits
            WHERE project_id = ? AND trait_key = ? AND status = 'active'
            """,
            (project_id, trait_key),
        ).fetchone()

        if active is None:
            # First sight, or re-activate from decayed: insert new active row.
            self._insert_trait(
                conn,
                project_id=project_id,
                trait_key=trait_key,
                category=category,
                statement=statement,
                value_json=value_json,
                confidence=MODERATE_CONFIDENCE,
                evidence_count=1,
                now=now,
                origin=origin_s,
            )
            return

        try:
            old_payload = json.loads(active["value_json"] or "{}")
        except json.JSONDecodeError:
            old_payload = {}

        if _payloads_equal(old_payload, dict(value_payload)):
            # Confirmation: asymptotic confidence bump.
            old_c = float(active["confidence"])
            new_c = old_c + CONFIRMATION_CLOSE_FRACTION * (1.0 - old_c)
            conn.execute(
                """
                UPDATE project_traits
                SET confidence = ?,
                    evidence_count = evidence_count + 1,
                    last_confirmed = ?
                WHERE trait_id = ?
                """,
                (new_c, now, active["trait_id"]),
            )
            return

        # Contradiction: release active slot, insert successor, link superseded_by.
        new_id = uuid7()
        conn.execute(
            """
            UPDATE project_traits
            SET status = 'superseded', superseded_by = NULL
            WHERE trait_id = ?
            """,
            (active["trait_id"],),
        )
        conn.execute(
            """
            INSERT INTO project_traits (
                trait_id, project_id, trait_key, category, statement,
                value_json, confidence, evidence_count, first_seen,
                last_confirmed, status, superseded_by, origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'active', NULL, ?)
            """,
            (
                new_id,
                project_id,
                trait_key,
                category,
                statement,
                value_json,
                MODERATE_CONFIDENCE,
                now,
                now,
                origin_s,
            ),
        )
        conn.execute(
            """
            UPDATE project_traits
            SET superseded_by = ?
            WHERE trait_id = ?
            """,
            (new_id, active["trait_id"]),
        )

    def _insert_trait(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        trait_key: str,
        category: TraitCategory,
        statement: str,
        value_json: str,
        confidence: float,
        evidence_count: int,
        now: str,
        origin: str = "rule",
    ) -> str:
        trait_id = uuid7()
        origin_s = origin if origin in ("rule", "reflection") else "rule"
        conn.execute(
            """
            INSERT INTO project_traits (
                trait_id, project_id, trait_key, category, statement,
                value_json, confidence, evidence_count, first_seen,
                last_confirmed, status, superseded_by, origin
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', NULL, ?)
            """,
            (
                trait_id,
                project_id,
                trait_key,
                category,
                statement,
                value_json,
                confidence,
                evidence_count,
                now,
                now,
                origin_s,
            ),
        )
        return trait_id

    def _apply_decay(self, conn: sqlite3.Connection, *, project_id: str) -> None:
        active_traits = conn.execute(
            """
            SELECT trait_id, confidence, last_confirmed
            FROM project_traits
            WHERE project_id = ? AND status = 'active'
            """,
            (project_id,),
        ).fetchall()
        for trait in active_traits:
            last_confirmed = str(trait["last_confirmed"])
            sessions_since = conn.execute(
                """
                SELECT COUNT(*) AS n FROM session_digests
                WHERE project_id = ? AND created_at > ?
                """,
                (project_id, last_confirmed),
            ).fetchone()
            n = int(sessions_since["n"]) if sessions_since else 0
            confidence = float(trait["confidence"])
            effective = confidence * (0.5 ** (n / DECAY_HALF_LIFE_SESSIONS))
            if effective < DECAY_THRESHOLD:
                conn.execute(
                    """
                    UPDATE project_traits SET status = 'decayed'
                    WHERE trait_id = ?
                    """,
                    (trait["trait_id"],),
                )
                logger.info(
                    "Trait decayed trait_id=%s effective=%.3f sessions_since=%d",
                    trait["trait_id"],
                    effective,
                    n,
                )

        # Codebase facts age on the same curve. They are not deleted: 'stale'
        # drops them out of prompt_assembly.load_context (status = 'active') and
        # hands the question straight back to build_question_queue, which lets a
        # rotted fact be corrected -- the only correction path there is.
        active_facts = conn.execute(
            """
            SELECT knowledge_id, confidence, last_confirmed
            FROM project_knowledge
            WHERE project_id = ? AND status = 'active'
            """,
            (project_id,),
        ).fetchall()
        for fact in active_facts:
            last_confirmed = str(fact["last_confirmed"])
            sessions_since = conn.execute(
                """
                SELECT COUNT(*) AS n FROM session_digests
                WHERE project_id = ? AND created_at > ?
                """,
                (project_id, last_confirmed),
            ).fetchone()
            n = int(sessions_since["n"]) if sessions_since else 0
            confidence = float(fact["confidence"])
            effective = confidence * (0.5 ** (n / DECAY_HALF_LIFE_SESSIONS))
            if effective < DECAY_THRESHOLD:
                conn.execute(
                    "UPDATE project_knowledge SET status = 'stale' "
                    "WHERE knowledge_id = ?",
                    (fact["knowledge_id"],),
                )
                logger.info(
                    "Knowledge stale knowledge_id=%s effective=%.3f "
                    "sessions_since=%d",
                    fact["knowledge_id"],
                    effective,
                    n,
                )

    # -- Prompt injection read path -------------------------------------------

    def list_active_traits(
        self, project_id: str, *, limit: int = 12
    ) -> list[TraitItem]:
        """Always-load tier: top active traits by effective confidence."""
        if not project_id:
            raise MemoryStoreError("project_id is required")
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT trait_key, statement, confidence, evidence_count,
                       last_confirmed
                FROM project_traits
                WHERE project_id = ? AND status = 'active'
                """,
                (project_id,),
            ).fetchall()
            ranked: list[tuple[float, TraitItem]] = []
            for row in rows:
                last_confirmed = str(row["last_confirmed"])
                sessions_since = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM session_digests
                    WHERE project_id = ? AND created_at > ?
                    """,
                    (project_id, last_confirmed),
                ).fetchone()
                n = int(sessions_since["n"]) if sessions_since else 0
                confidence = float(row["confidence"])
                effective = confidence * (0.5 ** (n / DECAY_HALF_LIFE_SESSIONS))
                ranked.append(
                    (
                        effective,
                        TraitItem(
                            trait_key=str(row["trait_key"]),
                            statement=str(row["statement"]),
                            confidence=confidence,
                            evidence_count=int(row["evidence_count"]),
                            last_confirmed=last_confirmed,
                        ),
                    )
                )
        ranked.sort(key=lambda pair: (-pair[0], pair[1].trait_key))
        selected = [item for _, item in ranked[: max(0, limit)]]
        selected.sort(key=lambda t: t.trait_key)
        return selected

    def search_episodes(
        self, project_id: str, query: str, *, limit: int = 3
    ) -> list[EpisodeItem]:
        """Query-conditioned digests via BM25 (+ optional RRF with vectors)."""
        if not project_id:
            raise MemoryStoreError("project_id is required")
        limit = max(0, limit)
        q = (query or "").strip()
        with self._db.connection() as conn:
            cutoff = self._epoch_coverage_cutoff(conn, project_id)
            if not q:
                if cutoff:
                    rows = conn.execute(
                        """
                        SELECT sd.session_id, sd.summary_text, sd.created_at,
                               COALESCE(ws.ended_at, sd.created_at) AS ended_at
                        FROM session_digests sd
                        LEFT JOIN wait_sessions ws ON ws.session_id = sd.session_id
                        WHERE sd.project_id = ?
                          AND sd.created_at > ?
                        ORDER BY sd.created_at DESC
                        LIMIT ?
                        """,
                        (project_id, cutoff, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT sd.session_id, sd.summary_text, sd.created_at,
                               COALESCE(ws.ended_at, sd.created_at) AS ended_at
                        FROM session_digests sd
                        LEFT JOIN wait_sessions ws ON ws.session_id = sd.session_id
                        WHERE sd.project_id = ?
                        ORDER BY sd.created_at DESC
                        LIMIT ?
                        """,
                        (project_id, limit),
                    ).fetchall()
                episodes: list[EpisodeItem] = []
                for idx, row in enumerate(rows):
                    relevance = 1.0 / (1.0 + idx)
                    episodes.append(
                        EpisodeItem(
                            session_id=str(row["session_id"]),
                            summary=str(row["summary_text"]),
                            relevance=relevance,
                            ended_at=str(row["ended_at"]),
                        )
                    )
                return episodes

            pool = max(limit * 4, 12)
            lexical_ids = self._bm25_rank_ids(
                conn, project_id, q, pool, cutoff=cutoff
            )
            vector_ids = self._vector_rank_ids(
                conn, project_id, q, pool, cutoff=cutoff
            )

            rank_lists: list[list[str]] = []
            if lexical_ids:
                rank_lists.append(lexical_ids)
            if vector_ids:
                rank_lists.append(vector_ids)
            if not rank_lists:
                return self.search_episodes(project_id, "", limit=limit)

            fused = rrf_fuse(rank_lists, k=RRF_K)
            meta_rows = conn.execute(
                """
                SELECT sd.digest_id, sd.session_id, sd.summary_text, sd.created_at,
                       COALESCE(ws.ended_at, sd.created_at) AS ended_at
                FROM session_digests sd
                LEFT JOIN wait_sessions ws ON ws.session_id = sd.session_id
                WHERE sd.project_id = ?
                  AND sd.digest_id IN ({placeholders})
                """.format(
                    placeholders=",".join("?" for _ in fused)
                ),
                (project_id, *fused.keys()),
            ).fetchall()
            by_id = {str(r["digest_id"]): r for r in meta_rows}

            scored: list[EpisodeItem] = []
            for digest_id, rrf_score in fused.items():
                row = by_id.get(digest_id)
                if row is None:
                    continue
                created = str(row["created_at"])
                if cutoff and created <= cutoff:
                    continue
                age_sessions = conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM session_digests
                    WHERE project_id = ? AND created_at > ?
                    """,
                    (project_id, created),
                ).fetchone()
                age = int(age_sessions["n"]) if age_sessions else 0
                recency = 0.5 ** (age / 12.0)
                scored.append(
                    EpisodeItem(
                        session_id=str(row["session_id"]),
                        summary=str(row["summary_text"]),
                        relevance=float(rrf_score) * recency,
                        ended_at=str(row["ended_at"]),
                    )
                )
            scored.sort(key=lambda e: (-e.relevance, e.ended_at))
            return scored[:limit]

    @staticmethod
    def _epoch_coverage_cutoff(
        conn: sqlite3.Connection, project_id: str
    ) -> str | None:
        row = conn.execute(
            """
            SELECT last_session_at FROM epoch_summaries
            WHERE project_id = ? AND superseded = 0
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_id,),
        ).fetchone()
        return str(row["last_session_at"]) if row else None

    def _bm25_rank_ids(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        query: str,
        pool: int,
        *,
        cutoff: str | None = None,
    ) -> list[str]:
        # Quote each term as an FTS5 phrase so user punctuation (-, *, NEAR,
        # parentheses) is matched literally instead of raising syntax errors.
        terms = re.findall(r"[^\s\"']+", query)
        if not terms:
            return []
        fts_query = " ".join('"{}"'.format(t.replace('"', '""')) for t in terms)
        try:
            if cutoff:
                rows = conn.execute(
                    """
                    SELECT sd.digest_id, bm25(digest_fts) AS rank
                    FROM digest_fts
                    JOIN session_digests sd ON sd.digest_id = digest_fts.digest_id
                    WHERE digest_fts MATCH ?
                      AND sd.project_id = ?
                      AND sd.created_at > ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (fts_query, project_id, cutoff, pool),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT sd.digest_id, bm25(digest_fts) AS rank
                    FROM digest_fts
                    JOIN session_digests sd ON sd.digest_id = digest_fts.digest_id
                    WHERE digest_fts MATCH ?
                      AND sd.project_id = ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (fts_query, project_id, pool),
                ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("FTS search failed project_id=%s: %s", project_id, exc)
            return []
        return [str(r["digest_id"]) for r in rows]

    def _vector_rank_ids(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        query: str,
        pool: int,
        *,
        cutoff: str | None = None,
    ) -> list[str]:
        if self._gateway is None:
            return []
        if cutoff:
            count = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM digest_vectors dv
                JOIN session_digests sd ON sd.digest_id = dv.digest_id
                WHERE sd.project_id = ? AND sd.created_at > ?
                """,
                (project_id, cutoff),
            ).fetchone()
        else:
            count = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM digest_vectors dv
                JOIN session_digests sd ON sd.digest_id = dv.digest_id
                WHERE sd.project_id = ?
                """,
                (project_id,),
            ).fetchone()
        if count is None or int(count["n"]) == 0:
            return []

        if cutoff:
            rows = conn.execute(
                """
                SELECT dv.digest_id, dv.embedding
                FROM digest_vectors dv
                JOIN session_digests sd ON sd.digest_id = dv.digest_id
                WHERE sd.project_id = ? AND sd.created_at > ?
                """,
                (project_id, cutoff),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT dv.digest_id, dv.embedding
                FROM digest_vectors dv
                JOIN session_digests sd ON sd.digest_id = dv.digest_id
                WHERE sd.project_id = ?
                """,
                (project_id,),
            ).fetchall()
        id_to_vec: dict[str, list[float]] = {}
        for row in rows:
            try:
                id_to_vec[str(row["digest_id"])] = unpack_f32(bytes(row["embedding"]))
            except MemoryStoreError:
                logger.warning(
                    "Skipping corrupt embedding digest_id=%s", row["digest_id"]
                )

        if not id_to_vec:
            return []

        try:
            run_id = self._insert_embed_run(project_id, "embed:query")
            vectors = self._gateway.embed([query], run_id=run_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Query embed failed; BM25-only project_id=%s: %s",
                project_id,
                exc,
            )
            return []
        if not vectors:
            return []
        return cosine_topk(vectors[0], id_to_vec, limit=pool)

    def retrieve_for_prompt(
        self,
        project_id: str,
        *,
        query: str | None = None,
        token_budget: int = 2000,
    ) -> MemoryBundle | None:
        """Build a budgeted MemoryBundle for sealed-prompt injection."""
        traits = self.list_active_traits(project_id, limit=12)
        episodes = self.search_episodes(
            project_id, query or "", limit=3
        )
        active = self.get_active_epoch(project_id)
        epoch_summary = active.summary_text if active is not None else None
        if not traits and not episodes and not epoch_summary:
            return None

        traits_t = list(traits)
        episodes_t = list(episodes)
        traits_t, episodes_t, epoch_summary = _trim_memory_budget(
            traits_t,
            episodes_t,
            epoch_summary,
            token_budget=min(2000, max(0, token_budget)),
        )
        if not traits_t and not episodes_t and not epoch_summary:
            return None

        traits_sorted = tuple(sorted(traits_t, key=lambda t: t.trait_key))
        episodes_sorted = tuple(
            sorted(episodes_t, key=lambda e: e.ended_at, reverse=True)
        )
        stamps = [t.last_confirmed for t in traits_sorted] + [
            e.ended_at for e in episodes_sorted
        ]
        if active is not None:
            stamps.append(active.created_at)
        consolidated_at = max(stamps) if stamps else _utc_now()
        token_estimate = _bundle_token_estimate(
            traits_sorted, episodes_sorted, epoch_summary
        )
        bundle_hash = _bundle_hash(
            consolidated_at=consolidated_at,
            traits=traits_sorted,
            epoch_summary=epoch_summary,
            episodes=episodes_sorted,
        )
        return MemoryBundle(
            consolidated_at=consolidated_at,
            traits=traits_sorted,
            epoch_summary=epoch_summary,
            episodes=episodes_sorted,
            token_estimate=token_estimate,
            bundle_hash=bundle_hash,
        )


def _bundle_token_estimate(
    traits: Sequence[TraitItem],
    episodes: Sequence[EpisodeItem],
    epoch_summary: str | None,
) -> int:
    total = estimate_tokens(epoch_summary or "")
    total += sum(estimate_tokens(t.statement) for t in traits)
    total += sum(estimate_tokens(e.summary) for e in episodes)
    return total


def _trim_memory_budget(
    traits: list[TraitItem],
    episodes: list[EpisodeItem],
    epoch_summary: str | None,
    *,
    token_budget: int,
) -> tuple[list[TraitItem], list[EpisodeItem], str | None]:
    """Trim epoch → episodes → traits; keep ≥3 traits when available."""
    epoch_cap = 300
    episodes_cap = 450
    traits_cap = 500
    hard = token_budget

    def _tok() -> int:
        return _bundle_token_estimate(traits, episodes, epoch_summary)

    # Soft class caps first.
    if epoch_summary and estimate_tokens(epoch_summary) > epoch_cap:
        epoch_summary = None
    while episodes and sum(estimate_tokens(e.summary) for e in episodes) > episodes_cap:
        # Drop lowest relevance.
        episodes.sort(key=lambda e: e.relevance)
        episodes.pop(0)
    while (
        len(traits) > 3
        and sum(estimate_tokens(t.statement) for t in traits) > traits_cap
    ):
        # Drop last by key order (deterministic); prefer keeping high-confidence.
        traits.sort(key=lambda t: t.confidence)
        traits.pop(0)

    while _tok() > hard:
        if epoch_summary:
            epoch_summary = None
            continue
        if episodes:
            episodes.sort(key=lambda e: e.relevance)
            episodes.pop(0)
            continue
        if len(traits) > 3:
            traits.sort(key=lambda t: t.confidence)
            traits.pop(0)
            continue
        break
    return traits, episodes, epoch_summary


def _bundle_hash(
    *,
    consolidated_at: str,
    traits: Sequence[TraitItem],
    epoch_summary: str | None,
    episodes: Sequence[EpisodeItem],
) -> str:
    import hashlib

    payload = {
        "consolidated_at": consolidated_at,
        "epoch_summary": epoch_summary,
        "traits": [
            {
                "trait_key": t.trait_key,
                "statement": t.statement,
                "confidence": t.confidence,
                "evidence_count": t.evidence_count,
                "last_confirmed": t.last_confirmed,
            }
            for t in traits
        ],
        "episodes": [
            {
                "session_id": e.session_id,
                "summary": e.summary,
                "relevance": e.relevance,
                "ended_at": e.ended_at,
            }
            for e in episodes
        ],
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
