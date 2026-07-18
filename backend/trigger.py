"""Stealth IDE trigger hook -- detect heavy Cursor waits without invading the IDE.

Layer 1: ``watchdog`` Observer (Windows ``ReadDirectoryChangesW``) with
ignore-glob filtering. Layer 2: sliding-window burst coalesce. Layer 3:
IDLE/ARMED/TRIGGERED/ENDED classifier with event-gated ``psutil`` corroboration.
``TriggerDetector`` exposes queued Qt signals from a dedicated ``QThread``.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable

import psutil
from PySide6.QtCore import QMetaObject, QObject, Qt, QThread, Signal, Slot
from watchdog.events import FileSystemEvent, PatternMatchingEventHandler
from watchdog.observers import Observer

__all__ = [
    "ClassifierState",
    "TriggerConfig",
    "TriggerDetector",
    "TriggerError",
    "cursor_has_hot_child",
    "default_cursor_storage",
    "discover_cursor_root_pids",
]

logger = logging.getLogger(__name__)

_CPU_SAMPLE_INTERVAL_S = 0.1
_OBSERVER_JOIN_TIMEOUT_S = 5.0
_THREAD_WAIT_TIMEOUT_MS = 10_000


class TriggerError(Exception):
    """Raised when the trigger detector cannot start or reconfigure."""


class ClassifierState(str, Enum):
    IDLE = "IDLE"
    ARMED = "ARMED"
    TRIGGERED = "TRIGGERED"
    ENDED = "ENDED"


@dataclass(frozen=True)
class TriggerConfig:
    """Immutable detector configuration (values, not control flow)."""

    workspace_roots: tuple[Path, ...]
    cursor_storage: tuple[Path, ...]
    ignore_globs: tuple[str, ...] = (
        "*/.git/*",
        "*/node_modules/*",
        "*/dist/*",
        "*/build/*",
        "*/.venv/*",
        "*/__pycache__/*",
        "*.tmp",
        "*.swp",
        "*~",
    )
    arm_burst: int = 6
    arm_window_s: float = 1.5
    heavy_cpu_pct: float = 12.0
    quiescent_s: float = 8.0


def default_cursor_storage() -> tuple[Path, ...]:
    """Resolve Cursor's well-known storage tree on this machine."""
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
        base = appdata / "Cursor"
    else:
        base = Path.home() / ".config" / "Cursor"
    return (base / "logs", base / "User" / "workspaceStorage")


def discover_cursor_root_pids() -> list[int]:
    """Return PIDs whose process name looks like a Cursor / VS Code root."""
    roots: list[int] = []
    try:
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = (proc.info.get("name") or "").lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
            if not name:
                continue
            stem = name.replace(".exe", "")
            if stem == "cursor" or stem.startswith("cursor helper"):
                roots.append(int(proc.info["pid"]))
            elif stem == "code" or stem.startswith("code helper"):
                roots.append(int(proc.info["pid"]))
    except Exception:  # noqa: BLE001 -- process_iter can fail under load
        logger.exception("discover_cursor_root_pids failed")
    return roots


def cursor_has_hot_child(
    root_pids: Iterable[int],
    cpu_pct: float,
    *,
    sample_interval_s: float = _CPU_SAMPLE_INTERVAL_S,
) -> bool:
    """True if any descendant of a Cursor root holds sustained CPU. Event-gated.

    All descendants are sampled over one shared interval (prime with
    ``cpu_percent(None)``, sleep once, read again) instead of blocking
    ``sample_interval_s`` per child -- an IDE with dozens of helper processes
    is measured in ~100ms, not seconds.
    """
    children: list[psutil.Process] = []
    for root in root_pids:
        try:
            proc = psutil.Process(int(root))
            children.extend(proc.children(recursive=True))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if not children:
        return False

    primed: list[psutil.Process] = []
    for child in children:
        try:
            child.cpu_percent(interval=None)  # prime the per-process counter
            primed.append(child)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if not primed:
        return False

    time.sleep(max(0.0, sample_interval_s))
    for child in primed:
        try:
            if child.cpu_percent(interval=None) >= cpu_pct:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return False


# ---------------------------------------------------------------------------
# Layer 1 -- signal handler
# ---------------------------------------------------------------------------


class _SignalHandler(PatternMatchingEventHandler):
    """Forward path/kind metadata only; never open file bytes."""

    def __init__(
        self,
        sink: Callable[[str, str], None],
        ignore: Iterable[str],
    ) -> None:
        super().__init__(
            ignore_patterns=list(ignore),
            ignore_directories=False,
        )
        self._sink = sink

    def on_any_event(self, event: FileSystemEvent) -> None:
        # Directory-modified events fire for every child change and would
        # double-count bursts; creates/moves/deletes still pass through.
        if getattr(event, "is_directory", False) and event.event_type == "modified":
            return
        src = getattr(event, "src_path", None)
        if not src:
            return
        try:
            self._sink(str(src), str(event.event_type))
        except Exception:  # noqa: BLE001 -- never crash the observer thread
            logger.exception("Signal sink failed for path=%s", src)


# ---------------------------------------------------------------------------
# Layer 2 -- sliding-window burst coalescer
# ---------------------------------------------------------------------------


class _BurstCoalescer:
    """Collapse rapid FS events into one armed signal per burst window."""

    def __init__(
        self,
        *,
        arm_burst: int,
        arm_window_s: float,
        on_armed: Callable[[], None],
    ) -> None:
        self._arm_burst = arm_burst
        self._arm_window_s = arm_window_s
        self._on_armed = on_armed
        self._lock = threading.Lock()
        self._events: deque[float] = deque()
        self._armed_latched = False
        self._last_event_at: float | None = None
        self._reset_timer: threading.Timer | None = None

    @property
    def last_event_at(self) -> float | None:
        with self._lock:
            return self._last_event_at

    def note_event(self) -> None:
        now = time.monotonic()
        fire = False
        with self._lock:
            self._last_event_at = now
            self._events.append(now)
            cutoff = now - self._arm_window_s
            while self._events and self._events[0] < cutoff:
                self._events.popleft()
            if len(self._events) >= self._arm_burst and not self._armed_latched:
                self._armed_latched = True
                fire = True
                self._restart_reset_timer_locked()
        if fire:
            try:
                self._on_armed()
            except Exception:  # noqa: BLE001
                logger.exception("on_armed callback failed")

    def _restart_reset_timer_locked(self) -> None:
        if self._reset_timer is not None:
            self._reset_timer.cancel()
        timer = threading.Timer(self._arm_window_s, self._clear_latch)
        timer.daemon = True
        self._reset_timer = timer
        timer.start()

    def _clear_latch(self) -> None:
        with self._lock:
            self._armed_latched = False
            self._reset_timer = None

    def cancel(self) -> None:
        with self._lock:
            if self._reset_timer is not None:
                self._reset_timer.cancel()
                self._reset_timer = None
            self._armed_latched = False
            self._events.clear()


# ---------------------------------------------------------------------------
# Layer 3 -- classifier + engine
# ---------------------------------------------------------------------------


WaitCallback = Callable[[str], None]


class TriggerEngine:
    """Non-Qt core: observer + coalescer + state machine."""

    def __init__(
        self,
        config: TriggerConfig,
        *,
        on_wait_started: WaitCallback,
        on_wait_ended: WaitCallback,
    ) -> None:
        self._config = config
        self._on_wait_started = on_wait_started
        self._on_wait_ended = on_wait_ended
        self._lock = threading.RLock()
        self._state = ClassifierState.IDLE
        self._active_workspace: str = "."
        self._armed_at: float | None = None
        self._stop = threading.Event()
        self._observer: Observer | None = None
        self._handler: _SignalHandler | None = None
        self._watches: dict[str, object] = {}
        self._workspace_roots: tuple[Path, ...] = tuple(
            Path(p).resolve() for p in config.workspace_roots
        )
        self._coalescer = _BurstCoalescer(
            arm_burst=config.arm_burst,
            arm_window_s=config.arm_window_s,
            on_armed=self._on_burst_armed,
        )
        self._worker: threading.Thread | None = None
        self._wake = threading.Event()

    @property
    def state(self) -> ClassifierState:
        with self._lock:
            return self._state

    @property
    def config(self) -> TriggerConfig:
        return self._config

    def start(self) -> None:
        with self._lock:
            if self._observer is not None:
                return
            self._stop.clear()
            self._build_observer_locked()
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="trigger-classifier",
                daemon=True,
            )
            self._worker.start()
        logger.info(
            "TriggerEngine started workspaces=%d storage=%d",
            len(self._workspace_roots),
            len(self._config.cursor_storage),
        )

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        self._coalescer.cancel()
        with self._lock:
            observer = self._observer
            self._observer = None
            self._watches.clear()
        if observer is not None:
            try:
                observer.stop()
            except Exception:  # noqa: BLE001
                logger.exception("Observer.stop() failed")
            try:
                observer.join(timeout=_OBSERVER_JOIN_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                logger.exception("Observer.join() failed")
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=_OBSERVER_JOIN_TIMEOUT_S)
        self._worker = None
        logger.info("TriggerEngine stopped")

    def update_workspace_roots(self, roots: Iterable[Path]) -> None:
        """Reschedule workspace watches without tearing down the Observer."""
        resolved = tuple(Path(p).resolve() for p in roots)
        with self._lock:
            self._workspace_roots = resolved
            # Rebuild config with new roots (frozen dataclass).
            self._config = TriggerConfig(
                workspace_roots=resolved,
                cursor_storage=self._config.cursor_storage,
                ignore_globs=self._config.ignore_globs,
                arm_burst=self._config.arm_burst,
                arm_window_s=self._config.arm_window_s,
                heavy_cpu_pct=self._config.heavy_cpu_pct,
                quiescent_s=self._config.quiescent_s,
            )
            if self._observer is not None:
                self._reschedule_watches_locked()

    def _build_observer_locked(self) -> None:
        handler = _SignalHandler(self._on_fs_event, self._config.ignore_globs)
        observer = Observer()
        self._handler = handler
        self._observer = observer
        self._watches.clear()
        self._reschedule_watches_locked()
        observer.start()

    def _reschedule_watches_locked(self) -> None:
        assert self._observer is not None and self._handler is not None
        desired: dict[str, Path] = {}
        for root in list(self._workspace_roots) + list(self._config.cursor_storage):
            path = Path(root)
            if not path.exists():
                logger.debug("Skip missing watch path %s", path)
                continue
            desired[str(path.resolve())] = path.resolve()

        # Unschedule removed.
        for key in list(self._watches):
            if key not in desired:
                watch = self._watches.pop(key)
                try:
                    self._observer.unschedule(watch)
                except Exception:  # noqa: BLE001
                    logger.exception("unschedule failed for %s", key)

        # Schedule new.
        for key, path in desired.items():
            if key in self._watches:
                continue
            try:
                watch = self._observer.schedule(
                    self._handler, str(path), recursive=True
                )
                self._watches[key] = watch
                logger.debug("Scheduled watch %s", path)
            except Exception:  # noqa: BLE001
                logger.exception("Failed to schedule watch on %s", path)

    def _ensure_observer_alive(self) -> None:
        with self._lock:
            observer = self._observer
            if observer is None or self._stop.is_set():
                return
            if observer.is_alive():
                return
            logger.warning("Watchdog observer died; rebuilding from TriggerConfig")
            try:
                observer.stop()
                observer.join(timeout=1.0)
            except Exception:  # noqa: BLE001
                pass
            self._build_observer_locked()

    def _on_fs_event(self, src_path: str, event_type: str) -> None:
        if self._stop.is_set():
            return
        self._ensure_observer_alive()
        workspace = self._attribute_workspace(src_path)
        with self._lock:
            self._active_workspace = workspace
        self._coalescer.note_event()
        self._wake.set()
        logger.debug("FS event type=%s path=%s ws=%s", event_type, src_path, workspace)

    def _attribute_workspace(self, src_path: str) -> str:
        try:
            path = Path(src_path).resolve()
        except OSError:
            path = Path(src_path)
        best: Path | None = None
        for root in self._workspace_roots:
            try:
                path.relative_to(root)
            except ValueError:
                continue
            if best is None or len(root.parts) > len(best.parts):
                best = root
        if best is not None:
            return str(best)
        if self._workspace_roots:
            return str(self._workspace_roots[0])
        return "."

    def _on_burst_armed(self) -> None:
        with self._lock:
            if self._state is ClassifierState.IDLE:
                self._state = ClassifierState.ARMED
                self._armed_at = time.monotonic()
                logger.info(
                    "Classifier ARMED workspace=%s",
                    self._active_workspace,
                )
        self._wake.set()

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=0.25)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self._tick()
            except Exception:  # noqa: BLE001
                logger.exception("Classifier tick failed")

    def _tick(self) -> None:
        with self._lock:
            state = self._state
            armed_at = self._armed_at
            workspace = self._active_workspace
            heavy = self._config.heavy_cpu_pct
            arm_window = self._config.arm_window_s
            quiescent = self._config.quiescent_s

        last_event = self._coalescer.last_event_at
        now = time.monotonic()

        if state is ClassifierState.ARMED:
            # Event-gated corroboration only while armed / triggered.
            roots = discover_cursor_root_pids()
            hot = cursor_has_hot_child(roots, heavy)
            sustained = (
                armed_at is not None
                and last_event is not None
                and (now - armed_at) >= arm_window
                and (now - last_event) < arm_window
            )
            if hot or sustained:
                with self._lock:
                    if self._state is ClassifierState.ARMED:
                        self._state = ClassifierState.TRIGGERED
                        workspace = self._active_workspace
                logger.info(
                    "Classifier TRIGGERED workspace=%s hot=%s sustained=%s",
                    workspace,
                    hot,
                    sustained,
                )
                try:
                    self._on_wait_started(workspace)
                except Exception:  # noqa: BLE001
                    logger.exception("on_wait_started failed")
            return

        if state is ClassifierState.TRIGGERED:
            roots = discover_cursor_root_pids()
            hot = cursor_has_hot_child(roots, heavy)
            silent = last_event is None or (now - last_event) >= quiescent
            if silent and not hot:
                with self._lock:
                    if self._state is ClassifierState.TRIGGERED:
                        self._state = ClassifierState.ENDED
                        workspace = self._active_workspace
                logger.info("Classifier ENDED workspace=%s", workspace)
                try:
                    self._on_wait_ended(workspace)
                except Exception:  # noqa: BLE001
                    logger.exception("on_wait_ended failed")
                with self._lock:
                    self._state = ClassifierState.IDLE
                    self._armed_at = None
                logger.info("Classifier reset to IDLE")


# ---------------------------------------------------------------------------
# Qt integration
# ---------------------------------------------------------------------------


class TriggerDetector(QObject):
    """Background IDE wait detector; signals are the only egress to the app."""

    waitStarted = Signal(str)  # workspace path that lit up
    waitEnded = Signal(str)

    def __init__(
        self,
        config: TriggerConfig,
        parent: QObject | None = None,
    ) -> None:
        # No QObject parent: required so moveToThread() is legal.
        super().__init__(None)
        del parent  # reserved for future ownership graphs
        self._config = config
        self._engine: TriggerEngine | None = None
        self._thread = QThread()
        self._thread.setObjectName("TriggerDetectorThread")
        self.moveToThread(self._thread)
        self._thread.started.connect(self._on_thread_started)
        self._started = False
        self._lock = threading.Lock()

    @property
    def config(self) -> TriggerConfig:
        return self._config

    def start(self) -> None:
        """Build watches on the detector thread and begin listening."""
        with self._lock:
            if self._started:
                return
            self._started = True
        if not self._thread.isRunning():
            self._thread.start()
        else:
            # Thread already running (restart): invoke start on that thread.
            QMetaObject.invokeMethod(
                self, "_on_thread_started", Qt.ConnectionType.QueuedConnection
            )

    def stop(self) -> None:
        """Stop the observer and join the background thread cleanly."""
        with self._lock:
            self._started = False
        # Engine teardown is thread-safe (Observer.stop/join); do not block on
        # the QThread event loop, which can deadlock under BlockingQueuedConnection.
        self._shutdown_engine()
        if self._thread.isRunning():
            self._thread.quit()
            if not self._thread.wait(_THREAD_WAIT_TIMEOUT_MS):
                logger.warning(
                    "TriggerDetector QThread did not exit within %dms",
                    _THREAD_WAIT_TIMEOUT_MS,
                )
        logger.info("TriggerDetector stopped")

    @Slot()
    def _on_thread_started(self) -> None:
        with self._lock:
            if not self._started:
                return
            if self._engine is not None:
                return
            engine = TriggerEngine(
                self._config,
                on_wait_started=self._emit_wait_started,
                on_wait_ended=self._emit_wait_ended,
            )
            self._engine = engine
        try:
            engine.start()
        except Exception as exc:
            logger.exception("TriggerEngine.start failed")
            raise TriggerError(f"Failed to start trigger engine: {exc}") from exc

    @Slot()
    def _shutdown_engine(self) -> None:
        engine = self._engine
        self._engine = None
        if engine is not None:
            engine.stop()

    def _emit_wait_started(self, workspace: str) -> None:
        # Qt signals are thread-safe; Auto/QueuedConnection delivers to receivers.
        self.waitStarted.emit(workspace)

    def _emit_wait_ended(self, workspace: str) -> None:
        self.waitEnded.emit(workspace)

    def update_workspace_roots(self, roots: Iterable[Path]) -> None:
        engine = self._engine
        if engine is None:
            # Update config for next start.
            self._config = TriggerConfig(
                workspace_roots=tuple(Path(p) for p in roots),
                cursor_storage=self._config.cursor_storage,
                ignore_globs=self._config.ignore_globs,
                arm_burst=self._config.arm_burst,
                arm_window_s=self._config.arm_window_s,
                heavy_cpu_pct=self._config.heavy_cpu_pct,
                quiescent_s=self._config.quiescent_s,
            )
            return
        engine.update_workspace_roots(roots)
