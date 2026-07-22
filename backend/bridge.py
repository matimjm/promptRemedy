"""UiBridge -- lean Qt signal/slot pipe between QML and the Python backend.

Holds no visual logic. QML binds to properties and invokes slots; the
orchestrator pushes state through helpers that emit queued signals.

Threading contract: every slot invoked from QML must return quickly. Anything
that can block -- network validation of a BYOK key, keyring writes -- runs on a
daemon worker thread and reports back through queued signals; the Qt event
loop is never stalled by this class.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Protocol

from PySide6.QtCore import Property, QObject, Signal, Slot

from .orchestrator import AnswerPort, QueueAnswerPort
from .providers import (
    ProvidersError,
    api_key_statuses,
    clear_api_key,
    store_api_key,
)

__all__ = ["CredentialPort", "ProfilePort", "SessionPort", "UiBridge"]

logger = logging.getLogger(__name__)


class CredentialPort(Protocol):
    """Validate-then-store path for BYOK keys (implemented by GatewayService)."""

    def validate_api_key(self, provider: str, key: str) -> None: ...

    def clear_auth_block(self, provider: str) -> None: ...


class ProfilePort(Protocol):
    """providers.toml profile list / switch (SessionController)."""

    def list_provider_profiles(self) -> list[str]: ...

    def active_provider_profile(self) -> str: ...

    def set_provider_profile(self, name: str) -> None: ...


class SessionPort(Protocol):
    """Wait-session ignition (detector or manual Start/End)."""

    def on_wait_started(self, workspace: str) -> None: ...

    def on_wait_ended(self, workspace: str) -> None: ...


class UiBridge(QObject):
    """Data pipe: signals to QML, slots from QML, optional AnswerPort sink."""

    # -- Python -> QML --------------------------------------------------------
    questionPayload = Signal("QVariant")
    runStatusChanged = Signal(str)
    sessionPhaseChanged = Signal(str)
    profileSnapshotCreated = Signal(int)
    keyInvalid = Signal(str, str)
    keyStored = Signal(str)
    # Tray/menu -> QML window control. The overlay hides to the tray while idle;
    # these summon it (mode: "settings" | "session") or send it back.
    panelRequested = Signal(str)
    panelHidden = Signal()

    # Property notify
    _sessionPhaseNotify = Signal()
    _runStatusTextNotify = Signal()
    _sliderCatalogNotify = Signal()
    _apiKeyStatusesNotify = Signal()
    _providerProfilesNotify = Signal()
    _activeProviderProfileNotify = Signal()
    _trayAvailableNotify = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        answer_port: AnswerPort | None = None,
        session_id: str = "default",
    ) -> None:
        super().__init__(parent)
        self._answers: AnswerPort = answer_port or QueueAnswerPort()
        self._session_id = session_id
        self._session_phase = "IDLE"
        self._run_status_text = "idle"
        self._slider_catalog: list[dict[str, Any]] = []
        self._api_key_statuses: list[dict[str, Any]] = []
        self._provider_profiles: list[dict[str, Any]] = []
        self._active_provider_profile = ""
        # Whether a system tray exists. When False, the overlay's ✕ quits the
        # app (there is no tray to restore a hidden window from). Defaults True
        # so the hide-to-tray path is the default in tests/harnesses.
        self._tray_available = True
        self._credentials: CredentialPort | None = None
        self._profiles: ProfilePort | None = None
        self._session: SessionPort | None = None
        self._workspace: str = ""
        self._ready = False
        self._store_lock = threading.Lock()
        self._stores_in_flight: set[str] = set()
        # Queued onto this QObject's thread when emitted from a worker.
        self.keyStored.connect(self._on_key_stored)

    # -- Properties -----------------------------------------------------------

    def _get_session_phase(self) -> str:
        return self._session_phase

    def _set_session_phase_prop(self, value: str) -> None:
        if value == self._session_phase:
            return
        self._session_phase = value
        self._sessionPhaseNotify.emit()
        self.sessionPhaseChanged.emit(value)

    sessionPhase = Property(
        str, _get_session_phase, _set_session_phase_prop, notify=_sessionPhaseNotify
    )

    def _get_run_status_text(self) -> str:
        return self._run_status_text

    def _set_run_status_text_prop(self, value: str) -> None:
        if value == self._run_status_text:
            return
        self._run_status_text = value
        self._runStatusTextNotify.emit()
        self.runStatusChanged.emit(value)

    runStatusText = Property(
        str, _get_run_status_text, _set_run_status_text_prop, notify=_runStatusTextNotify
    )

    def _get_slider_catalog(self) -> list:
        return list(self._slider_catalog)

    def _set_slider_catalog(self, value: list) -> None:
        self._slider_catalog = list(value or [])
        self._sliderCatalogNotify.emit()

    sliderCatalog = Property(
        "QVariantList",
        _get_slider_catalog,
        _set_slider_catalog,
        notify=_sliderCatalogNotify,
    )

    def _get_api_key_statuses(self) -> list:
        return list(self._api_key_statuses)

    def _set_api_key_statuses(self, value: list) -> None:
        self._api_key_statuses = list(value or [])
        self._apiKeyStatusesNotify.emit()

    apiKeyStatuses = Property(
        "QVariantList",
        _get_api_key_statuses,
        _set_api_key_statuses,
        notify=_apiKeyStatusesNotify,
    )

    def _get_provider_profiles(self) -> list:
        return list(self._provider_profiles)

    def _set_provider_profiles_prop(self, value: list) -> None:
        self._provider_profiles = list(value or [])
        self._providerProfilesNotify.emit()

    providerProfiles = Property(
        "QVariantList",
        _get_provider_profiles,
        _set_provider_profiles_prop,
        notify=_providerProfilesNotify,
    )

    def _get_active_provider_profile(self) -> str:
        return self._active_provider_profile

    def _set_active_provider_profile_prop(self, value: str) -> None:
        name = str(value or "")
        if name == self._active_provider_profile:
            return
        self._active_provider_profile = name
        self._activeProviderProfileNotify.emit()

    activeProviderProfile = Property(
        str,
        _get_active_provider_profile,
        _set_active_provider_profile_prop,
        notify=_activeProviderProfileNotify,
    )

    def _get_tray_available(self) -> bool:
        return self._tray_available

    def _set_tray_available_prop(self, value: bool) -> None:
        val = bool(value)
        if val == self._tray_available:
            return
        self._tray_available = val
        self._trayAvailableNotify.emit()

    trayAvailable = Property(
        bool,
        _get_tray_available,
        _set_tray_available_prop,
        notify=_trayAvailableNotify,
    )

    @property
    def answer_port(self) -> AnswerPort:
        return self._answers

    def bind_answer_port(self, port: AnswerPort, *, session_id: str | None = None) -> None:
        self._answers = port
        if session_id is not None:
            self._session_id = session_id

    def bind_credentials(self, port: CredentialPort | None) -> None:
        self._credentials = port

    def bind_profiles(self, port: ProfilePort | None) -> None:
        self._profiles = port

    def bind_session(
        self, port: SessionPort | None, *, workspace: str = ""
    ) -> None:
        self._session = port
        self._workspace = str(workspace or "")

    # -- Orchestrator helpers (imperative side stays in Python) ---------------

    def set_phase(self, phase: str) -> None:
        self._set_session_phase_prop(phase)

    def set_run_status(self, status: str) -> None:
        self._set_run_status_text_prop(status)

    def present_question(self, question: dict[str, Any]) -> None:
        self.questionPayload.emit(question)

    def notify_snapshot(self, version: int) -> None:
        self.profileSnapshotCreated.emit(int(version))

    def request_show(self, mode: str = "settings") -> None:
        """Ask the QML overlay to show itself (invoked from the tray menu)."""
        self.panelRequested.emit(str(mode or "settings"))

    def request_hide(self) -> None:
        """Ask the QML overlay to hide back to the tray."""
        self.panelHidden.emit()

    def set_tray_available(self, available: bool) -> None:
        """Record whether a system tray exists (drives the ✕ quit fallback)."""
        self._set_tray_available_prop(available)

    def set_slider_catalog(self, rows: list[dict[str, Any]]) -> None:
        self._set_slider_catalog(rows)

    def set_api_key_statuses(self, rows: list[dict[str, Any]]) -> None:
        self._set_api_key_statuses(rows)

    def set_provider_profiles(self, rows: list[dict[str, Any]]) -> None:
        self._set_provider_profiles_prop(rows)

    def set_active_provider_profile(self, name: str) -> None:
        self._set_active_provider_profile_prop(name)

    # -- Slots (QML -> Python) ------------------------------------------------

    @Slot()
    def uiReady(self) -> None:
        self._ready = True
        self.refreshApiKeyStatuses()
        self.refreshProviderProfiles()
        logger.info("UiBridge uiReady")

    @Slot()
    def startWaitSession(self) -> None:
        if self._session is None:
            logger.warning("startWaitSession: session port not bound")
            return
        workspace = self._workspace or "."
        logger.info("startWaitSession workspace=%s", workspace)
        try:
            self._session.on_wait_started(workspace)
        except Exception:  # noqa: BLE001
            logger.exception("startWaitSession failed")

    @Slot()
    def endWaitSession(self) -> None:
        if self._session is None:
            logger.warning("endWaitSession: session port not bound")
            return
        logger.info("endWaitSession")
        try:
            self._session.on_wait_ended("")
        except Exception:  # noqa: BLE001
            logger.exception("endWaitSession failed")

    @Slot()
    def refreshApiKeyStatuses(self) -> None:
        try:
            self._set_api_key_statuses(api_key_statuses())
        except Exception:  # noqa: BLE001
            logger.exception("refreshApiKeyStatuses failed")
            self._set_api_key_statuses([])

    @Slot()
    def refreshProviderProfiles(self) -> None:
        if self._profiles is None:
            return
        try:
            names = self._profiles.list_provider_profiles()
            self._set_provider_profiles_prop([{"name": n} for n in names])
            self._set_active_provider_profile_prop(
                self._profiles.active_provider_profile()
            )
        except Exception:  # noqa: BLE001
            logger.exception("refreshProviderProfiles failed")

    @Slot(str)
    def setProviderProfile(self, name: str) -> None:
        name_s = str(name or "").strip()
        if self._profiles is None:
            self.keyInvalid.emit("profile", "Profile service not ready")
            return
        try:
            self._profiles.set_provider_profile(name_s)
            self.refreshProviderProfiles()
            logger.info("setProviderProfile succeeded name=%s", name_s)
        except Exception as exc:  # noqa: BLE001
            reason = str(exc) or "Invalid profile"
            logger.warning("setProviderProfile failed name=%s: %s", name_s, reason)
            self.keyInvalid.emit("profile", reason)

    @Slot(str, str)
    def storeApiKey(self, provider: str, key: str) -> None:
        """Validate against the provider API, then persist to the OS keyring.

        Validation is a real HTTPS round trip (up to 30s) so the whole flow
        runs on a daemon worker; results come back via the ``keyStored`` /
        ``keyInvalid`` queued signals. The key itself lives only in the worker
        frame until ``keyring`` hands it to the Credential Manager.
        """
        provider_s = str(provider or "").strip().lower()
        key_s = str(key or "")
        if self._credentials is None:
            self.keyInvalid.emit(provider_s, "Credentials service not ready")
            return

        with self._store_lock:
            if provider_s in self._stores_in_flight:
                logger.info(
                    "storeApiKey ignored; validation in flight provider=%s",
                    provider_s,
                )
                return
            self._stores_in_flight.add(provider_s)

        credentials = self._credentials

        def _validate_and_store() -> None:
            try:
                credentials.validate_api_key(provider_s, key_s)
                store_api_key(provider_s, key_s)
                credentials.clear_auth_block(provider_s)
                # Property updates belong on the GUI thread -- keyStored is
                # auto-queued to ``_on_key_stored``, which refreshes statuses.
                self.keyStored.emit(provider_s)
                logger.info("storeApiKey succeeded provider=%s", provider_s)
            except Exception as exc:  # noqa: BLE001
                reason = str(exc) or "Validation failed"
                logger.warning(
                    "storeApiKey failed provider=%s: %s", provider_s, reason
                )
                self.keyInvalid.emit(provider_s, reason)
            finally:
                with self._store_lock:
                    self._stores_in_flight.discard(provider_s)

        threading.Thread(
            target=_validate_and_store,
            name=f"api-key-store-{provider_s}",
            daemon=True,
        ).start()

    @Slot(str)
    def _on_key_stored(self, _provider: str) -> None:
        """GUI-thread follow-up for a successful async ``storeApiKey``."""
        self.refreshApiKeyStatuses()

    @Slot(str)
    def clearApiKey(self, provider: str) -> None:
        provider_s = str(provider or "").strip().lower()
        try:
            clear_api_key(provider_s)
            if self._credentials is not None:
                self._credentials.clear_auth_block(provider_s)
            self.refreshApiKeyStatuses()
        except ProvidersError as exc:
            self.keyInvalid.emit(provider_s, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("clearApiKey failed provider=%s", provider_s)
            self.keyInvalid.emit(provider_s, str(exc))

    @Slot(str, float)
    def sliderCommitted(self, slider_key: str, value: float) -> None:
        logger.debug("sliderCommitted key=%s value=%s", slider_key, value)
        self.set_phase("CAPTURING")
        try:
            self._answers.push_answer(
                self._session_id,
                {
                    "kind": "slider",
                    "slider_key": slider_key,
                    "value": float(value),
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to push slider answer")

    @Slot(str, "QVariantList")
    def mcqSelected(self, question_id: str, option_ids: list) -> None:
        """Push exactly one answer per question.

        Multi-select picks travel as a single ``option_ids`` payload; pushing
        one answer per option would leave orphaned entries in the queue and
        misattribute them to the next question.
        """
        ids = [str(x) for x in (option_ids or [])]
        logger.debug("mcqSelected question=%s options=%s", question_id, ids)
        if not ids:
            return
        self.set_phase("CAPTURING")
        try:
            self._answers.push_answer(
                self._session_id,
                {
                    "kind": "mcq",
                    "question_id": question_id,
                    "option_id": ids[0],
                    "option_ids": ids,
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to push MCQ answer")

    @Slot(str)
    def questionSkipped(self, question_id: str) -> None:
        logger.debug("questionSkipped question=%s", question_id)
        try:
            self._answers.push_answer(
                self._session_id,
                {
                    "kind": "skip",
                    "question_id": question_id,
                },
            )
        except Exception:  # noqa: BLE001
            logger.exception("Failed to push skip")
