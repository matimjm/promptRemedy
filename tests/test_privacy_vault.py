"""Privacy firewall vault: scrub/restore roundtrip, AAD binding, collisions.

All keyring traffic is faked in-memory -- these tests never touch the OS
credential store.
"""

from __future__ import annotations

import base64

import pytest

import backend.privacy as privacy
from backend.database import DatabaseManager
from backend.privacy import (
    PrivacyFirewall,
    ScrubCertificateError,
    StreamRestoreBuffer,
    compute_id6,
)
from backend.models import ScrubbedArtifact
from backend.session_store import insert_optimizer_run

_SECRET = "sk-abcdefghijklmnopqrstuvwxyz012345"
_EMAIL = "dev@example.com"


@pytest.fixture
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, str], str]:
    """In-memory keyring for backend.privacy; resets the master-key cache."""
    store: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(
        privacy.keyring,
        "get_password",
        lambda service, user: store.get((service, user)),
    )
    monkeypatch.setattr(
        privacy.keyring,
        "set_password",
        lambda service, user, value: store.__setitem__((service, user), value),
    )
    privacy._reset_master_key_cache()
    yield store
    privacy._reset_master_key_cache()


@pytest.fixture
def firewall(db: DatabaseManager, fake_keyring: dict) -> PrivacyFirewall:
    return PrivacyFirewall(db)


def _run(db: DatabaseManager, project_id: str) -> str:
    with db.connection() as conn:
        return insert_optimizer_run(conn, project_id, "hash")


def test_scrub_restore_roundtrip(
    db: DatabaseManager, project_id: str, firewall: PrivacyFirewall
) -> None:
    run_id = _run(db, project_id)
    text = f"Deploy with {_SECRET} and notify {_EMAIL} please."

    artifact = firewall.scrub(text, run_id)
    assert _SECRET not in artifact.text
    assert _EMAIL not in artifact.text
    assert "[[VLT:" in artifact.text
    assert artifact.certificate.mapping_count >= 2

    restored = firewall.restore(artifact.text, run_id)
    assert restored.text == text
    assert restored.warning_count == 0
    assert restored.restored_count >= 2


def test_restore_is_run_scoped(
    db: DatabaseManager, project_id: str, firewall: PrivacyFirewall
) -> None:
    """AAD binds token+run_id: another run cannot resolve foreign tokens."""
    run_a = _run(db, project_id)
    run_b = _run(db, project_id)
    artifact = firewall.scrub(f"key {_SECRET} here", run_a)

    crossed = firewall.restore(artifact.text, run_b)
    assert _SECRET not in crossed.text
    assert crossed.restored_count == 0
    assert crossed.warning_count >= 1


def test_tampered_ciphertext_left_literal(
    db: DatabaseManager, project_id: str, firewall: PrivacyFirewall
) -> None:
    run_id = _run(db, project_id)
    artifact = firewall.scrub(f"key {_SECRET} here", run_id)

    with db.connection() as conn:
        row = conn.execute(
            "SELECT token, ciphertext FROM vault_mappings WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        tampered = bytes(row["ciphertext"])
        tampered = bytes([tampered[0] ^ 0xFF]) + tampered[1:]
        conn.execute(
            "UPDATE vault_mappings SET ciphertext = ? WHERE token = ?",
            (tampered, row["token"]),
        )

    restored = firewall.restore(artifact.text, run_id)
    assert _SECRET not in restored.text
    assert restored.warning_count >= 1


def test_id6_collision_never_returns_wrong_secret(
    db: DatabaseManager,
    project_id: str,
    firewall: PrivacyFirewall,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two different plaintexts forced onto one unsalted id6 must both survive."""
    run_id = _run(db, project_id)
    email_a = "alice@example.com"
    email_b = "bob@example.com"

    def colliding_id6(
        master_key: bytes, rid: str, plaintext: str, *, salt: int = 0
    ) -> str:
        if salt == 0:
            return "AAAAAA"
        return compute_id6(master_key, rid, plaintext, salt=salt)

    monkeypatch.setattr(privacy, "compute_id6", colliding_id6)
    text = f"mail {email_a} and {email_b}"
    artifact = firewall.scrub(text, run_id)
    assert email_a not in artifact.text
    assert email_b not in artifact.text

    restored = firewall.restore(artifact.text, run_id)
    assert restored.text == text
    assert restored.warning_count == 0


def test_repeated_span_dedupes_to_one_mapping(
    db: DatabaseManager, project_id: str, firewall: PrivacyFirewall
) -> None:
    run_id = _run(db, project_id)
    artifact = firewall.scrub(f"{_EMAIL} then again {_EMAIL}", run_id)
    assert artifact.certificate.mapping_count == 1
    assert firewall.restore(artifact.text, run_id).restored_count == 2


def test_stream_restore_across_split_tokens(
    db: DatabaseManager, project_id: str, firewall: PrivacyFirewall
) -> None:
    run_id = _run(db, project_id)
    text = f"contact {_EMAIL} now"
    artifact = firewall.scrub(text, run_id)

    token_start = artifact.text.index("[[VLT:")
    # Split mid-token, including a chunk boundary right after a lone "[".
    cut_points = [token_start + 1, token_start + 9]
    chunks = [
        artifact.text[: cut_points[0]],
        artifact.text[cut_points[0] : cut_points[1]],
        artifact.text[cut_points[1] :],
    ]

    buffer = StreamRestoreBuffer()
    out = "".join(
        firewall.restore_stream_chunk(chunk, run_id, buffer=buffer)
        for chunk in chunks
    )
    out += firewall.flush_stream_buffer(run_id, buffer=buffer)
    assert out == text


def test_certificate_rejects_mutated_text(
    db: DatabaseManager, project_id: str, firewall: PrivacyFirewall
) -> None:
    run_id = _run(db, project_id)
    artifact = firewall.scrub("plain text, nothing sensitive", run_id)
    mutated = ScrubbedArtifact(
        text=artifact.text + " tampered",
        certificate=artifact.certificate,
    )
    with pytest.raises(ScrubCertificateError):
        PrivacyFirewall.assert_scrub_certificate(mutated)


def test_master_key_cached_and_stable(fake_keyring: dict) -> None:
    key_one = privacy.resolve_master_key()
    key_two = privacy.resolve_master_key()
    assert key_one == key_two
    assert len(key_one) == 32
    assert len(fake_keyring) == 1
    # The stored value is base64 of exactly the 256-bit key.
    stored = next(iter(fake_keyring.values()))
    assert base64.b64decode(stored, validate=True) == key_one
