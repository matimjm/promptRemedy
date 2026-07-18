"""RRF helpers, embed queue, and BM25 degradation (offline)."""

from __future__ import annotations

from unittest.mock import MagicMock

from backend.database import DatabaseManager
from backend.memory import (
    EMBEDDING_DIMS,
    MemoryManager,
    cosine_topk,
    pack_f32,
    rrf_fuse,
    unpack_f32,
    uuid7,
)
from backend.session_store import insert_run_session


def test_pack_unpack_roundtrip() -> None:
    vec = [0.1 * i for i in range(EMBEDDING_DIMS)]
    blob = pack_f32(vec)
    out = unpack_f32(blob)
    assert len(out) == EMBEDDING_DIMS
    assert abs(out[0] - 0.0) < 1e-6
    assert abs(out[10] - 1.0) < 1e-6


def test_rrf_fuse_hand_calculated() -> None:
    # List A: a, b, c  → ranks 1,2,3
    # List B: b, a, d  → ranks 1,2,3
    # k=60: a = 1/61 + 1/62, b = 1/62 + 1/61, c = 1/63, d = 1/63
    scores = rrf_fuse([["a", "b", "c"], ["b", "a", "d"]], k=60)
    assert abs(scores["a"] - (1 / 61 + 1 / 62)) < 1e-12
    assert abs(scores["b"] - (1 / 62 + 1 / 61)) < 1e-12
    assert abs(scores["a"] - scores["b"]) < 1e-12
    assert scores["c"] == scores["d"]
    ordered = sorted(scores, key=lambda d: (-scores[d], d))
    assert ordered[0] in ("a", "b")
    assert ordered[1] in ("a", "b")


def test_cosine_topk_orders_by_similarity() -> None:
    query = [1.0, 0.0, 0.0]
    ids = cosine_topk(
        query,
        {
            "near": [0.9, 0.1, 0.0],
            "far": [0.0, 1.0, 0.0],
            "mid": [0.5, 0.5, 0.0],
        },
        limit=2,
    )
    assert ids == ["near", "mid"]


def _seed_digest(
    db: DatabaseManager,
    project_id: str,
    *,
    summary: str,
    created_at: str = "2026-01-15T12:00:00Z",
) -> str:
    with db.connection() as conn:
        _run_id, session_id = insert_run_session(conn, project_id)
        digest_id = uuid7()
        conn.execute(
            """
            INSERT INTO session_digests (
                digest_id, session_id, project_id, digest_json,
                summary_text, token_estimate, created_at
            ) VALUES (?, ?, ?, '{}', ?, 10, ?)
            """,
            (digest_id, session_id, project_id, summary, created_at),
        )
        conn.execute(
            "INSERT INTO digest_fts (digest_id, summary_text) VALUES (?, ?)",
            (digest_id, summary),
        )
        return digest_id


def test_process_embed_queue_stores_vector(
    db: DatabaseManager, project_id: str
) -> None:
    digest_id = _seed_digest(
        db, project_id, summary="Chose free-tier providers only."
    )
    memory = MemoryManager(db)
    memory.enqueue_embed(digest_id)

    fake_vec = [0.0] * EMBEDDING_DIMS
    fake_vec[0] = 1.0
    gateway = MagicMock()
    gateway.embed.return_value = [fake_vec]

    n = memory.process_embed_queue(gateway, limit=4)
    assert n == 1
    gateway.embed.assert_called_once()

    with db.connection() as conn:
        row = conn.execute(
            "SELECT model, dims, embedding FROM digest_vectors WHERE digest_id=?",
            (digest_id,),
        ).fetchone()
        job = conn.execute(
            "SELECT status FROM embed_jobs WHERE digest_id=?",
            (digest_id,),
        ).fetchone()
    assert row is not None
    assert int(row["dims"]) == EMBEDDING_DIMS
    assert unpack_f32(bytes(row["embedding"]))[0] == 1.0
    assert job["status"] == "succeeded"


def test_search_rrf_prefers_vector_match(
    db: DatabaseManager, project_id: str
) -> None:
    _seed_digest(
        db,
        project_id,
        summary="latency budget milliseconds timeout groq",
        created_at="2026-01-10T12:00:00Z",
    )
    semantic = _seed_digest(
        db,
        project_id,
        summary="Preferred free-tier Gemini endpoint for routing",
        created_at="2026-01-11T12:00:00Z",
    )

    # Query text hits lexical via FTS; only semantic has a vector (query-aligned).
    query_vec = [1.0] + [0.0] * (EMBEDDING_DIMS - 1)
    sem_vec = [1.0] + [0.0] * (EMBEDDING_DIMS - 1)

    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO digest_vectors (digest_id, embedding, model, dims)
            VALUES (?, ?, ?, ?)
            """,
            (
                semantic,
                pack_f32(sem_vec),
                "gemini/gemini-embedding-001",
                EMBEDDING_DIMS,
            ),
        )

    gateway = MagicMock()
    gateway.embed.return_value = [query_vec]
    memory = MemoryManager(db, gateway=gateway)
    hits = memory.search_episodes(
        project_id, "latency budget milliseconds", limit=2
    )
    assert hits
    assert hits[0].summary.startswith("Preferred free-tier")
    # Without vectors, BM25 would rank the latency digest first.
    memory_bm25 = MemoryManager(db)
    bm25_hits = memory_bm25.search_episodes(
        project_id, "latency budget milliseconds", limit=1
    )
    assert "latency" in bm25_hits[0].summary.lower()


def test_search_bm25_only_without_gateway(
    db: DatabaseManager, project_id: str
) -> None:
    _seed_digest(
        db,
        project_id,
        summary="Raised latency_budget_ms after Groq timeouts",
    )
    _seed_digest(
        db,
        project_id,
        summary="Confirmed Gemini as preferred free provider",
    )
    memory = MemoryManager(db)  # no gateway → no vector ranker
    hits = memory.search_episodes(project_id, "latency_budget_ms Groq", limit=3)
    assert hits
    assert "latency" in hits[0].summary.lower() or "Groq" in hits[0].summary


def test_ensure_embedding_model_clears_mismatch(
    db: DatabaseManager, project_id: str
) -> None:
    digest_id = _seed_digest(db, project_id, summary="Old vector digest")
    with db.connection() as conn:
        conn.execute(
            """
            INSERT INTO digest_vectors (digest_id, embedding, model, dims)
            VALUES (?, ?, ?, ?)
            """,
            (
                digest_id,
                pack_f32([0.0] * EMBEDDING_DIMS),
                "old-model",
                EMBEDDING_DIMS,
            ),
        )
    memory = MemoryManager(db)
    memory.ensure_embedding_model()
    with db.connection() as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM digest_vectors").fetchone()["n"]
        job = conn.execute(
            "SELECT status FROM embed_jobs WHERE digest_id=?",
            (digest_id,),
        ).fetchone()
    assert int(n) == 0
    assert job is not None
    assert job["status"] == "pending"
