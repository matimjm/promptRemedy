"""Vault-and-tokenize privacy firewall for the Wait-Time Optimizer.

Detects sensitive spans with Presidio (blank spaCy NLP -- no model download),
replaces them with reversible ``[[VLT:ENTITY:ID6]]`` placeholders, and seals
plaintext under AES-256-GCM in ``vault_mappings``. The master key lives only in
the OS credential store via ``keyring`` and is cached in transient process
memory; it is never written to disk, logs, or SQLite.

Security invariants
-------------------
* AES-256-GCM with a fresh 96-bit nonce per row; AAD binds ``token + run_id``
  so a ciphertext cannot be replayed under another token or run.
* id6 collisions (same token, different plaintext) are detected by
  decrypt-and-compare and resolved with a deterministic counter salt --
  a restore can never substitute the wrong secret.
* ``scrub`` is serialized behind a lock: Presidio engines are not documented
  as thread-safe and the recognizer registry is hot-swapped on glossary edits.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import keyring
import spacy
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from presidio_analyzer import (
    AnalyzerEngine,
    Pattern,
    PatternRecognizer,
    RecognizerRegistry,
)
from presidio_analyzer.nlp_engine import NlpEngine, SpacyNlpEngine
from presidio_anonymizer import AnonymizerEngine
from presidio_anonymizer.entities import OperatorConfig
from presidio_anonymizer.operators import Operator, OperatorType

from .database import DatabaseManager
from .models import ScrubCertificate, ScrubbedArtifact

__all__ = [
    "FIREWALL_VERSION",
    "ApiKeyRecognizer",
    "FilesystemPathRecognizer",
    "InternalEndpointRecognizer",
    "PrivacyFirewall",
    "PrivacyFirewallError",
    "RestoreResult",
    "ScrubCertificateError",
    "StreamRestoreBuffer",
    "VaultIntegrityError",
    "VaultKeyError",
    "VaultTokenize",
    "compute_id6",
    "decrypt_vault_value",
    "encrypt_vault_value",
    "resolve_master_key",
]

logger = logging.getLogger(__name__)

FIREWALL_VERSION = "2.1.0"

_KEYRING_SERVICE = "wait-time-optimizer"
_KEYRING_USERNAME = "vault-master-key"
_MASTER_KEY_BYTES = 32
_NONCE_BYTES = 12  # 96-bit GCM nonce
_SCORE_FLOOR = 0.5
_VLT_TOKEN_RE = re.compile(r"\[\[VLT:[A-Z_]+:[A-Z2-7]{6}\]\]")
# Max incomplete placeholder tail kept across stream chunks.
_MAX_VLT_TOKEN_LEN = len("[[VLT:INTERNAL_ENDPOINT:XXXXXX]]") + 8
# Deterministic counter-salt attempts before declaring the id space exhausted.
_MAX_ID6_SALT = 8

# Process-wide master-key cache. Guarded by _MASTER_KEY_LOCK so concurrent
# first-run scrubs cannot race two different generated keys into the keyring
# (the loser's mappings would be permanently undecryptable).
_MASTER_KEY_LOCK = threading.Lock()
_master_key_cache: bytes | None = None

# ``vault_value(plaintext, entity_type) -> token`` supplied to VaultTokenize.
VaultValueFn = Callable[[str, str], str]


class PrivacyFirewallError(Exception):
    """Base error for privacy-firewall failures."""


class VaultKeyError(PrivacyFirewallError):
    """Raised when the vault master key cannot be resolved or created."""


class VaultIntegrityError(PrivacyFirewallError):
    """Raised when AES-GCM authentication fails (tamper / wrong AAD)."""


class ScrubCertificateError(PrivacyFirewallError):
    """Raised when a scrub certificate is missing or does not match text."""


# ---------------------------------------------------------------------------
# Recognizers
# ---------------------------------------------------------------------------


class ApiKeyRecognizer(PatternRecognizer):
    """Detect provider API keys, tokens, PEM headers, and secret assignments."""

    PATTERNS = [
        Pattern("anthropic", r"sk-ant-[A-Za-z0-9\-_]{20,}", 0.95),
        # Covers legacy sk-…, project sk-proj-…, service-account and admin keys.
        Pattern("openai", r"sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}", 0.90),
        Pattern("google", r"AIza[0-9A-Za-z\-_]{35}", 0.95),
        Pattern("github", r"gh[pousr]_[A-Za-z0-9]{36,}", 0.95),
        Pattern("github_fine_grained", r"github_pat_[A-Za-z0-9_]{36,}", 0.95),
        Pattern("aws", r"AKIA[0-9A-Z]{16}", 0.95),
        Pattern("slack", r"xox[baprs]-[A-Za-z0-9\-]{10,}", 0.90),
        Pattern(
            "jwt",
            r"eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
            0.90,
        ),
        Pattern("pem", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", 1.00),
        Pattern(
            "assignment",
            r"(?i)(?:api[_-]?key|secret|token|password)"
            r"\s*[=:]\s*['\"]?[A-Za-z0-9+/\-_.]{16,}",
            0.60,
        ),
        Pattern(
            "bearer_header",
            r"(?i)\bauthorization\s*:\s*bearer\s+[A-Za-z0-9._\-+/=]{16,}",
            0.90,
        ),
    ]

    def __init__(self) -> None:
        super().__init__(supported_entity="API_KEY", patterns=self.PATTERNS)


class InternalEndpointRecognizer(PatternRecognizer):
    """Detect internal hostnames, RFC-1918 addresses, and credentialed URLs."""

    PATTERNS = [
        Pattern(
            "corp_or_internal_host",
            r"(?i)\b[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.(?:corp|internal)\b",
            0.85,
        ),
        Pattern(
            "rfc1918_10",
            r"\b10(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}\b",
            0.85,
        ),
        Pattern(
            "rfc1918_172",
            r"\b172\.(?:1[6-9]|2\d|3[0-1])(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2}\b",
            0.85,
        ),
        Pattern(
            "rfc1918_192",
            r"\b192\.168(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){2}\b",
            0.85,
        ),
        Pattern(
            "credentialed_url",
            r"(?i)\b(?:https?|postgres(?:ql)?|mysql|mongodb|redis|amqp)"
            r"://[^\s/@:]+:[^\s/@]+@[^\s/]+",
            0.85,
        ),
    ]

    def __init__(self) -> None:
        super().__init__(
            supported_entity="INTERNAL_ENDPOINT",
            patterns=self.PATTERNS,
        )


class FilesystemPathRecognizer(PatternRecognizer):
    """Detect absolute Windows drive paths and UNC shares."""

    PATTERNS = [
        Pattern(
            "windows_drive",
            r"(?i)\b[a-z]:\\(?:[^\s<>:\"|?*\\/]+\\)*[^\s<>:\"|?*\\/]*",
            0.70,
        ),
        Pattern(
            "unc_share",
            r"\\\\[^\s\\/]+\\[^\s\\/]+(?:\\[^\s\\/]+)*",
            0.70,
        ),
    ]

    def __init__(self) -> None:
        super().__init__(
            supported_entity="FILESYSTEM_PATH",
            patterns=self.PATTERNS,
        )


# ---------------------------------------------------------------------------
# Crypto helpers
# ---------------------------------------------------------------------------


def resolve_master_key() -> bytes:
    """Load (or lazily create) the 256-bit vault master key from the OS keyring.

    The key is cached in process memory after the first resolution. Creation is
    serialized behind a process lock, and after a write the stored value is
    re-read and adopted so that a concurrent writer (another process) cannot
    leave this process holding a key that never landed in the keyring.
    """
    global _master_key_cache
    cached = _master_key_cache
    if cached is not None:
        return cached

    with _MASTER_KEY_LOCK:
        if _master_key_cache is not None:
            return _master_key_cache

        existing = _read_keyring_master_key()
        if existing is not None:
            _master_key_cache = existing
            return existing

        candidate = secrets.token_bytes(_MASTER_KEY_BYTES)
        encoded = base64.b64encode(candidate).decode("ascii")
        try:
            keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, encoded)
        except Exception as exc:  # noqa: BLE001 -- keyring backends vary widely
            raise VaultKeyError(
                f"Failed to store vault master key in keyring: {exc}"
            ) from exc

        stored = _read_keyring_master_key()
        if stored is None:
            raise VaultKeyError(
                "Vault master key write did not persist in the keyring"
            )
        _master_key_cache = stored
        logger.info("Generated and stored new vault master key in OS keyring")
        return stored


def _read_keyring_master_key() -> bytes | None:
    try:
        raw = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except Exception as exc:  # noqa: BLE001 -- keyring backends vary widely
        raise VaultKeyError(
            f"Failed to read vault master key from keyring: {exc}"
        ) from exc
    if not raw:
        return None
    try:
        key = base64.b64decode(raw.encode("ascii"), validate=True)
    except Exception as exc:
        raise VaultKeyError(
            "Vault master key in keyring is not valid base64"
        ) from exc
    if len(key) != _MASTER_KEY_BYTES:
        raise VaultKeyError(
            f"Vault master key has unexpected length {len(key)} "
            f"(expected {_MASTER_KEY_BYTES})"
        )
    return key


def _reset_master_key_cache() -> None:
    """Test hook: drop the process cache so the next call re-reads the keyring."""
    global _master_key_cache
    with _MASTER_KEY_LOCK:
        _master_key_cache = None


def compute_id6(
    master_key: bytes, run_id: str, plaintext: str, *, salt: int = 0
) -> str:
    """Deterministic 6-char id: HMAC-SHA256 truncated, base32, first 6 chars.

    ``salt`` > 0 derives an alternate id for the same plaintext when the
    unsalted id collides with a different plaintext in the same run.
    """
    material = f"{run_id}{plaintext}"
    if salt:
        material = f"{material}\x00{salt}"
    digest = hmac.new(
        master_key,
        material.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    encoded = base64.b32encode(digest[:4]).decode("ascii").rstrip("=").upper()
    return encoded[:6]


def _aad(token: str, run_id: str) -> bytes:
    return f"{token}{run_id}".encode("utf-8")


def encrypt_vault_value(
    master_key: bytes,
    *,
    token: str,
    run_id: str,
    plaintext: str,
) -> tuple[bytes, bytes]:
    """AES-256-GCM seal. Returns ``(ciphertext, nonce)``."""
    nonce = os.urandom(_NONCE_BYTES)
    aesgcm = AESGCM(master_key)
    ciphertext = aesgcm.encrypt(
        nonce,
        plaintext.encode("utf-8"),
        _aad(token, run_id),
    )
    return ciphertext, nonce


def decrypt_vault_value(
    master_key: bytes,
    *,
    token: str,
    run_id: str,
    ciphertext: bytes,
    nonce: bytes,
) -> str:
    """AES-256-GCM open. Raises :class:`VaultIntegrityError` on tamper."""
    if len(nonce) != _NONCE_BYTES:
        raise VaultIntegrityError(
            f"Invalid nonce length {len(nonce)} (expected {_NONCE_BYTES})"
        )
    aesgcm = AESGCM(master_key)
    try:
        plaintext = aesgcm.decrypt(nonce, ciphertext, _aad(token, run_id))
    except InvalidTag as exc:
        raise VaultIntegrityError(
            f"AES-GCM authentication failed for token {token!r} "
            f"(tampered ciphertext, wrong key, or mismatched AAD)"
        ) from exc
    return plaintext.decode("utf-8")


def format_vlt_token(entity_type: str, id6: str) -> str:
    return f"[[VLT:{entity_type}:{id6}]]"


# ---------------------------------------------------------------------------
# VaultTokenize operator
# ---------------------------------------------------------------------------


class VaultTokenize(Operator):
    """Presidio operator that vaults plaintext and emits a VLT placeholder.

    The heavy lifting (id derivation, collision resolution, sealing, storage)
    lives in the ``vault_value`` callable supplied by :class:`PrivacyFirewall`;
    the operator itself stays a thin adapter so Presidio never touches key
    material or database handles directly.
    """

    def operate(self, text: str, params: dict[str, Any] | None = None) -> str:
        if not params:
            raise PrivacyFirewallError("VaultTokenize requires operator params")
        vault_value: VaultValueFn | None = params.get("vault_value")
        entity_type = params.get("entity_type")
        if vault_value is None or not callable(vault_value):
            raise PrivacyFirewallError("VaultTokenize missing vault_value")
        if not isinstance(entity_type, str) or not entity_type:
            raise PrivacyFirewallError("VaultTokenize missing entity_type")
        return vault_value(text, entity_type)

    def operator_name(self) -> str:
        return "vault_tokenize"

    def operator_type(self) -> OperatorType:
        return OperatorType.Anonymize

    def validate(self, params: dict[str, Any] | None = None) -> None:
        if not params:
            raise ValueError("VaultTokenize params are required")
        if "vault_value" not in params:
            raise ValueError("VaultTokenize missing required param: vault_value")


# ---------------------------------------------------------------------------
# Restore helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RestoreResult:
    """Outcome of restoring vault tokens in a response body."""

    text: str
    restored_count: int
    warning_count: int


@dataclass
class StreamRestoreBuffer:
    """Hold-back buffer for VLT placeholders split across stream chunks."""

    pending: str = ""


# ---------------------------------------------------------------------------
# PrivacyFirewall
# ---------------------------------------------------------------------------


def _build_blank_nlp_engine() -> NlpEngine:
    """Mount a blank English spaCy pipeline (tokenization only, no download)."""

    class BlankSpacyNlpEngine(SpacyNlpEngine):
        """SpacyNlpEngine that never downloads; uses ``spacy.blank('en')``."""

        def load(self) -> None:
            self.nlp = {"en": spacy.blank("en")}

    engine = BlankSpacyNlpEngine(
        models=[{"lang_code": "en", "model_name": "blank:en"}]
    )
    engine.load()
    return engine


def _recognizer_set_hash(glossary_terms: Sequence[str]) -> str:
    payload = "|".join(
        [
            FIREWALL_VERSION,
            "API_KEY",
            "INTERNAL_ENDPOINT",
            "FILESYSTEM_PATH",
            "PROPRIETARY_TERM",
            "EMAIL_ADDRESS",
            "IP_ADDRESS",
            *sorted(t.lower() for t in glossary_terms),
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class PrivacyFirewall:
    """Seam class: ``scrub`` outbound prompts, ``restore`` inbound responses."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db
        self._lock = threading.RLock()
        self._nlp_engine = _build_blank_nlp_engine()
        self._anonymizer = AnonymizerEngine()
        # Register custom operator once on the anonymizer's operators factory.
        self._anonymizer.add_anonymizer(VaultTokenize)
        self._analyzer = self._build_analyzer(glossary_terms=())
        self._recognizer_hash = _recognizer_set_hash(())

    def _load_glossary_terms(self) -> tuple[str, ...]:
        try:
            with self._db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT term FROM privacy_glossary
                    WHERE active = 1
                    ORDER BY term COLLATE NOCASE
                    """
                ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("Failed to load privacy_glossary: %s", exc)
            return ()
        return tuple(str(row["term"]) for row in rows)

    def _build_analyzer(
        self, *, glossary_terms: Sequence[str]
    ) -> AnalyzerEngine:
        registry = RecognizerRegistry()
        registry.load_predefined_recognizers(
            nlp_engine=self._nlp_engine,
            languages=["en"],
        )
        # Keep only EMAIL_ADDRESS and IP_ADDRESS from the built-in set.
        supported = {"EMAIL_ADDRESS", "IP_ADDRESS"}
        to_remove = [
            r
            for r in list(registry.recognizers)
            if getattr(r, "supported_entities", None)
            and not supported.intersection(set(r.supported_entities))
        ]
        for recognizer in to_remove:
            try:
                registry.remove_recognizer(recognizer.name)
            except Exception:  # noqa: BLE001 -- API differs across versions
                if recognizer in registry.recognizers:
                    registry.recognizers.remove(recognizer)

        registry.add_recognizer(ApiKeyRecognizer())
        registry.add_recognizer(InternalEndpointRecognizer())
        registry.add_recognizer(FilesystemPathRecognizer())
        if glossary_terms:
            registry.add_recognizer(
                PatternRecognizer(
                    supported_entity="PROPRIETARY_TERM",
                    deny_list=list(glossary_terms),
                    name="ProprietaryTermRecognizer",
                )
            )

        return AnalyzerEngine(
            registry=registry,
            nlp_engine=self._nlp_engine,
            supported_languages=["en"],
        )

    def _refresh_analyzer_if_needed(self) -> None:
        terms = self._load_glossary_terms()
        new_hash = _recognizer_set_hash(terms)
        if new_hash != self._recognizer_hash:
            self._analyzer = self._build_analyzer(glossary_terms=terms)
            self._recognizer_hash = new_hash
            logger.info(
                "Rebuilt Presidio analyzer; glossary_terms=%d hash=%s",
                len(terms),
                new_hash[:12],
            )

    def scrub(self, artifact: str, run_id: str) -> ScrubbedArtifact:
        """Detect sensitive spans, vault plaintext, return scrubbed artifact."""
        if not run_id:
            raise PrivacyFirewallError("run_id is required for scrub")
        if artifact is None:
            raise PrivacyFirewallError("artifact is required for scrub")

        master_key = resolve_master_key()
        with self._lock:
            self._refresh_analyzer_if_needed()
            try:
                results = self._analyzer.analyze(
                    text=artifact,
                    language="en",
                    score_threshold=_SCORE_FLOOR,
                )
            except Exception as exc:
                raise PrivacyFirewallError(
                    f"Presidio analyze failed: {exc}"
                ) from exc

            vaulted_tokens: set[str] = set()
            try:
                # One pooled connection for every mapping in this scrub: fewer
                # checkouts and one atomic commit on context exit.
                with self._db.connection() as conn:

                    def vault_value(plaintext: str, entity_type: str) -> str:
                        token = self._seal_mapping(
                            conn,
                            master_key=master_key,
                            run_id=run_id,
                            plaintext=plaintext,
                            entity_type=entity_type,
                        )
                        vaulted_tokens.add(token)
                        return token

                    anonymized = self._anonymizer.anonymize(
                        text=artifact,
                        analyzer_results=results,
                        operators={
                            "DEFAULT": OperatorConfig(
                                "vault_tokenize",
                                {"vault_value": vault_value},
                            ),
                        },
                    )
            except PrivacyFirewallError:
                raise
            except sqlite3.Error as exc:
                raise PrivacyFirewallError(
                    f"Failed to persist vault mappings for run_id={run_id}: {exc}"
                ) from exc
            except Exception as exc:
                raise PrivacyFirewallError(
                    f"Presidio anonymize / vault tokenize failed: {exc}"
                ) from exc

            scrubbed_text = anonymized.text
            recognizer_hash = self._recognizer_hash

        digest = hashlib.sha256(scrubbed_text.encode("utf-8")).hexdigest()
        certificate = ScrubCertificate(
            firewall_version=FIREWALL_VERSION,
            recognizer_set_hash=recognizer_hash,
            mapping_count=len(vaulted_tokens),
            scrubbed_sha256=digest,
        )
        logger.info(
            "Scrub complete run_id=%s mappings=%d spans=%d",
            run_id,
            certificate.mapping_count,
            len(results),
        )
        return ScrubbedArtifact(text=scrubbed_text, certificate=certificate)

    def _seal_mapping(
        self,
        conn: sqlite3.Connection,
        *,
        master_key: bytes,
        run_id: str,
        plaintext: str,
        entity_type: str,
    ) -> str:
        """Vault ``plaintext`` under a collision-free token and return it.

        The unsalted id6 is tried first (stable dedup for repeated spans). If
        the token row already exists it is decrypted and compared: identical
        plaintext reuses the token; different plaintext bumps a deterministic
        counter salt so a restore can never yield the wrong secret.
        """
        for salt in range(_MAX_ID6_SALT):
            id6 = compute_id6(master_key, run_id, plaintext, salt=salt)
            token = format_vlt_token(entity_type, id6)
            row = conn.execute(
                """
                SELECT ciphertext, nonce FROM vault_mappings
                WHERE token = ? AND run_id = ?
                """,
                (token, run_id),
            ).fetchone()

            if row is None:
                ciphertext, nonce = encrypt_vault_value(
                    master_key,
                    token=token,
                    run_id=run_id,
                    plaintext=plaintext,
                )
                try:
                    conn.execute(
                        """
                        INSERT INTO vault_mappings (
                            token, run_id, entity_type, ciphertext, nonce
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (token, run_id, entity_type, ciphertext, nonce),
                    )
                except sqlite3.IntegrityError:
                    # Lost a cross-process race for this token; re-check it.
                    continue
                return token

            try:
                existing = decrypt_vault_value(
                    master_key,
                    token=token,
                    run_id=run_id,
                    ciphertext=bytes(row["ciphertext"]),
                    nonce=bytes(row["nonce"]),
                )
            except VaultIntegrityError:
                logger.warning(
                    "Undecryptable vault row for token=%s; salting id6", token
                )
                continue
            if existing == plaintext:
                return token
            logger.info(
                "id6 collision for run_id=%s entity=%s; salting", run_id, entity_type
            )

        raise PrivacyFirewallError(
            f"Exhausted {_MAX_ID6_SALT} id6 salts for run_id={run_id}; "
            "vault token space collision"
        )

    def restore(self, response: str, run_id: str) -> RestoreResult:
        """Replace VLT tokens with vault plaintext for ``run_id``.

        All distinct tokens are fetched in one query and decrypted once each;
        unmatched or integrity-failing tokens are left literal and counted as
        warnings (one per occurrence).
        """
        if not run_id:
            raise PrivacyFirewallError("run_id is required for restore")
        if response is None:
            raise PrivacyFirewallError("response is required for restore")

        tokens = sorted({m.group(0) for m in _VLT_TOKEN_RE.finditer(response)})
        if not tokens:
            return RestoreResult(text=response, restored_count=0, warning_count=0)

        master_key = resolve_master_key()
        rows: list[sqlite3.Row] = []
        try:
            with self._db.connection() as conn:
                placeholders = ",".join("?" for _ in tokens)
                rows = conn.execute(
                    f"""
                    SELECT token, ciphertext, nonce FROM vault_mappings
                    WHERE run_id = ? AND token IN ({placeholders})
                    """,
                    (run_id, *tokens),
                ).fetchall()
        except sqlite3.Error as exc:
            logger.error("Vault lookup failed run_id=%s: %s", run_id, exc)

        plaintext_by_token: dict[str, str] = {}
        for row in rows:
            token = str(row["token"])
            try:
                plaintext_by_token[token] = decrypt_vault_value(
                    master_key,
                    token=token,
                    run_id=run_id,
                    ciphertext=bytes(row["ciphertext"]),
                    nonce=bytes(row["nonce"]),
                )
            except VaultIntegrityError:
                logger.exception(
                    "Vault integrity failure during restore run_id=%s token=%s",
                    run_id,
                    token,
                )

        restored_count = 0
        warning_count = 0

        def _replace(match: re.Match[str]) -> str:
            nonlocal restored_count, warning_count
            token = match.group(0)
            plaintext = plaintext_by_token.get(token)
            if plaintext is None:
                logger.warning(
                    "Unrestorable vault token left literal run_id=%s token=%s",
                    run_id,
                    token,
                )
                warning_count += 1
                return token
            restored_count += 1
            return plaintext

        restored_text = _VLT_TOKEN_RE.sub(_replace, response)
        return RestoreResult(
            text=restored_text,
            restored_count=restored_count,
            warning_count=warning_count,
        )

    def restore_stream_chunk(
        self,
        chunk: str,
        run_id: str,
        *,
        buffer: StreamRestoreBuffer,
    ) -> str:
        """Restore tokens in a stream chunk, holding back incomplete tails."""
        combined = buffer.pending + chunk
        hold_from = len(combined)
        # Hold back a suffix that might be an incomplete [[VLT:...]] token.
        open_idx = combined.rfind("[[")
        if open_idx >= 0:
            tail = combined[open_idx:]
            if "]]" not in tail and len(tail) <= _MAX_VLT_TOKEN_LEN:
                hold_from = open_idx
        # A lone trailing "[" may become "[[" with the next chunk.
        if hold_from == len(combined) and combined.endswith("["):
            hold_from = len(combined) - 1

        emit = combined[:hold_from]
        buffer.pending = combined[hold_from:]
        if not emit:
            return ""
        return self.restore(emit, run_id).text

    def flush_stream_buffer(
        self,
        run_id: str,
        *,
        buffer: StreamRestoreBuffer,
    ) -> str:
        """Flush any held-back stream tail through restore."""
        if not buffer.pending:
            return ""
        pending = buffer.pending
        buffer.pending = ""
        return self.restore(pending, run_id).text

    @staticmethod
    def assert_scrub_certificate(artifact: ScrubbedArtifact) -> None:
        """Refuse dispatch when the certificate does not match the text."""
        if artifact.certificate is None:
            raise ScrubCertificateError("Scrub certificate is missing")
        digest = hashlib.sha256(artifact.text.encode("utf-8")).hexdigest()
        if digest != artifact.certificate.scrubbed_sha256:
            raise ScrubCertificateError(
                "Scrub certificate hash does not match artifact text"
            )


def verify_scrub_certificate(artifact: ScrubbedArtifact) -> None:
    """Module-level alias used by the gateway gate."""
    PrivacyFirewall.assert_scrub_certificate(artifact)
