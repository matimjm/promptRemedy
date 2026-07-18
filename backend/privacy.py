"""Vault-and-tokenize privacy firewall for the Wait-Time Optimizer.

Detects sensitive spans with Presidio (blank spaCy NLP -- no model download),
replaces them with reversible ``[[VLT:ENTITY:ID6]]`` placeholders, and seals
plaintext under AES-256-GCM in ``vault_mappings``. The master key lives only in
the OS credential store via ``keyring``.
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
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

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

FIREWALL_VERSION = "2.0.0"

_KEYRING_SERVICE = "wait-time-optimizer"
_KEYRING_USERNAME = "vault-master-key"
_MASTER_KEY_BYTES = 32
_NONCE_BYTES = 12  # 96-bit GCM nonce
_SCORE_FLOOR = 0.5
_VLT_TOKEN_RE = re.compile(r"\[\[VLT:[A-Z_]+:[A-Z2-7]{6}\]\]")
# Max incomplete placeholder tail kept across stream chunks.
_MAX_VLT_TOKEN_LEN = len("[[VLT:PROPRIETARY_TERM:XXXXXX]]") + 8

VaultWriter = Callable[[str, str, str, bytes, bytes], None]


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
    """Detect provider API keys, PEM headers, and key/secret assignments."""

    PATTERNS = [
        Pattern("anthropic", r"sk-ant-[A-Za-z0-9\-_]{20,}", 0.95),
        Pattern("openai", r"sk-[A-Za-z0-9]{20,}", 0.90),
        Pattern("google", r"AIza[0-9A-Za-z\-_]{35}", 0.95),
        Pattern("github", r"gh[pousr]_[A-Za-z0-9]{36,}", 0.95),
        Pattern("aws", r"AKIA[0-9A-Z]{16}", 0.95),
        Pattern("pem", r"-----BEGIN [A-Z ]*PRIVATE KEY-----", 1.00),
        Pattern(
            "assignment",
            r"(?i)(?:api[_-]?key|secret|token|password)"
            r"\s*[=:]\s*['\"]?[A-Za-z0-9+/\-_.]{16,}",
            0.60,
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
    """Load or lazily create the 256-bit vault master key in the OS keyring."""
    try:
        existing = keyring.get_password(_KEYRING_SERVICE, _KEYRING_USERNAME)
    except Exception as exc:  # noqa: BLE001 -- keyring backends vary widely
        raise VaultKeyError(
            f"Failed to read vault master key from keyring: {exc}"
        ) from exc

    if existing:
        try:
            key = base64.b64decode(existing.encode("ascii"), validate=True)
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

    key = secrets.token_bytes(_MASTER_KEY_BYTES)
    encoded = base64.b64encode(key).decode("ascii")
    try:
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_USERNAME, encoded)
    except Exception as exc:  # noqa: BLE001
        raise VaultKeyError(
            f"Failed to store vault master key in keyring: {exc}"
        ) from exc
    logger.info("Generated and stored new vault master key in OS keyring")
    return key


def compute_id6(master_key: bytes, run_id: str, plaintext: str) -> str:
    """Deterministic 6-char id: HMAC-SHA256 truncated, base32, first 6 chars."""
    digest = hmac.new(
        master_key,
        f"{run_id}{plaintext}".encode("utf-8"),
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
    """Presidio operator that vaults plaintext and emits a VLT placeholder."""

    def operate(self, text: str, params: dict[str, Any] | None = None) -> str:
        if not params:
            raise PrivacyFirewallError("VaultTokenize requires operator params")
        run_id = params.get("run_id")
        master_key = params.get("master_key")
        store: VaultWriter | None = params.get("store_mapping")
        entity_type = params.get("entity_type")
        if not isinstance(run_id, str) or not run_id:
            raise PrivacyFirewallError("VaultTokenize missing run_id")
        if not isinstance(master_key, (bytes, bytearray)) or not master_key:
            raise PrivacyFirewallError("VaultTokenize missing master_key")
        if store is None or not callable(store):
            raise PrivacyFirewallError("VaultTokenize missing store_mapping")
        if not isinstance(entity_type, str) or not entity_type:
            raise PrivacyFirewallError("VaultTokenize missing entity_type")

        id6 = compute_id6(bytes(master_key), run_id, text)
        token = format_vlt_token(entity_type, id6)
        ciphertext, nonce = encrypt_vault_value(
            bytes(master_key),
            token=token,
            run_id=run_id,
            plaintext=text,
        )
        store(token, run_id, entity_type, ciphertext, nonce)
        return token

    def operator_name(self) -> str:
        return "vault_tokenize"

    def operator_type(self) -> OperatorType:
        return OperatorType.Anonymize

    def validate(self, params: dict[str, Any] | None = None) -> None:
        if not params:
            raise ValueError("VaultTokenize params are required")
        for key in ("run_id", "master_key", "store_mapping"):
            if key not in params:
                raise ValueError(f"VaultTokenize missing required param: {key}")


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

        self._refresh_analyzer_if_needed()
        master_key = resolve_master_key()
        inserted_tokens: set[str] = set()

        def store_mapping(
            token: str,
            mapping_run_id: str,
            entity_type: str,
            ciphertext: bytes,
            nonce: bytes,
        ) -> None:
            try:
                with self._db.connection() as conn:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO vault_mappings (
                            token, run_id, entity_type, ciphertext, nonce
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (token, mapping_run_id, entity_type, ciphertext, nonce),
                    )
            except sqlite3.Error as exc:
                raise PrivacyFirewallError(
                    f"Failed to persist vault mapping for {token!r}: {exc}"
                ) from exc
            inserted_tokens.add(token)

        try:
            results = self._analyzer.analyze(
                text=artifact,
                language="en",
                score_threshold=_SCORE_FLOOR,
            )
        except Exception as exc:
            raise PrivacyFirewallError(f"Presidio analyze failed: {exc}") from exc

        operator_params: dict[str, Any] = {
            "run_id": run_id,
            "master_key": master_key,
            "store_mapping": store_mapping,
        }
        operators: dict[str, OperatorConfig] = {
            "DEFAULT": OperatorConfig("vault_tokenize", operator_params),
        }

        try:
            anonymized = self._anonymizer.anonymize(
                text=artifact,
                analyzer_results=results,
                operators=operators,
            )
        except PrivacyFirewallError:
            raise
        except Exception as exc:
            raise PrivacyFirewallError(
                f"Presidio anonymize / vault tokenize failed: {exc}"
            ) from exc

        scrubbed_text = anonymized.text
        digest = hashlib.sha256(scrubbed_text.encode("utf-8")).hexdigest()
        certificate = ScrubCertificate(
            firewall_version=FIREWALL_VERSION,
            recognizer_set_hash=self._recognizer_hash,
            mapping_count=len(inserted_tokens),
            scrubbed_sha256=digest,
        )
        logger.info(
            "Scrub complete run_id=%s mappings=%d spans=%d",
            run_id,
            certificate.mapping_count,
            len(results),
        )
        return ScrubbedArtifact(text=scrubbed_text, certificate=certificate)

    def restore(self, response: str, run_id: str) -> RestoreResult:
        """Replace VLT tokens with vault plaintext for ``run_id``."""
        if not run_id:
            raise PrivacyFirewallError("run_id is required for restore")
        if response is None:
            raise PrivacyFirewallError("response is required for restore")

        master_key = resolve_master_key()
        restored_count = 0
        warning_count = 0

        def _replace(match: re.Match[str]) -> str:
            nonlocal restored_count, warning_count
            token = match.group(0)
            try:
                with self._db.connection() as conn:
                    row = conn.execute(
                        """
                        SELECT ciphertext, nonce FROM vault_mappings
                        WHERE token = ? AND run_id = ?
                        """,
                        (token, run_id),
                    ).fetchone()
            except sqlite3.Error as exc:
                logger.error("Vault lookup failed for %s: %s", token, exc)
                warning_count += 1
                return token

            if row is None:
                logger.warning(
                    "Unmatched vault token left literal run_id=%s token=%s",
                    run_id,
                    token,
                )
                warning_count += 1
                return token

            try:
                plaintext = decrypt_vault_value(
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
        # Hold back a suffix that might be an incomplete [[VLT:...]] token.
        hold_from = len(combined)
        open_idx = combined.rfind("[[")
        if open_idx >= 0:
            tail = combined[open_idx:]
            if "]]" not in tail and len(tail) <= _MAX_VLT_TOKEN_LEN:
                hold_from = open_idx

        emit = combined[:hold_from]
        buffer.pending = combined[hold_from:]
        if not emit:
            return ""
        result = self.restore(emit, run_id)
        return result.text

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
