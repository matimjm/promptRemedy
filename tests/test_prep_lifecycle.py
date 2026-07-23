"""PrepService thread lifecycle: a retired prep is still reachable and joinable.

``SessionController.shutdown`` closes the database pool moments after the graph
worker joins. A prep thread owns pooled connections and closes its own
``llm_runs`` row, so everything here exists to make sure no prep thread is
still writing when that happens.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import patch

from backend.database import DatabaseManager
from backend.prep import PrepHandle, PrepService
from backend.session_store import ensure_project, insert_run_session


def _ids(db: DatabaseManager, workspace: Path) -> tuple[str, str]:
    with db.connection() as conn:
        project_id = ensure_project(conn, str(workspace))
        _run_id, session_id = insert_run_session(conn, project_id)
    return project_id, session_id


def _blocking_prepare(self: PrepService, handle: PrepHandle, started: float) -> None:
    """Stand-in for the model lane: runs until someone sets ``cancel``.

    Patched over ``PrepService._prepare``, so the thread, the events and the
    registry are all the real ones -- only the work is fake.
    """
    handle.cancel.wait(timeout=5.0)


def _await_alive(handle: PrepHandle) -> None:
    """Block until the prep thread is genuinely running."""
    assert handle.thread is not None
    for _ in range(200):
        if handle.thread.is_alive():
            return
        time.sleep(0.01)
    raise AssertionError("prep thread never started")


def test_forget_keeps_a_running_prep_cancellable(
    db: DatabaseManager, tmp_path: Path
) -> None:
    """Retiring a session's prep must not hide a live thread from cancel_all.

    ``forget`` used to pop the handle out of the registry the instant the graph
    reached DONE. ``cancel_all`` iterates that registry, so a slow model lane
    became unreachable: it kept dispatching and writing while ``shutdown``
    closed the pool underneath it. Today ``service.handle(...)`` returns None
    here and ``cancel_all`` takes no ``join_timeout_s``.
    """
    project_id, session_id = _ids(db, tmp_path)
    with patch.object(PrepService, "_prepare", _blocking_prepare):
        service = PrepService(db)
        handle = service.start(
            project_id=project_id, session_id=session_id, workspace=str(tmp_path)
        )
        _await_alive(handle)

        service.forget(session_id)
        assert service.handle(session_id) is handle
        assert handle.retired

        service.cancel_all(join_timeout_s=5.0)
        assert handle.finished.is_set()
        assert handle.thread is not None
        assert not handle.thread.is_alive()


def test_start_reaps_finished_retired_handles(
    db: DatabaseManager, tmp_path: Path
) -> None:
    """Retiring keeps the handle only until its thread is done.

    The registry is process-lifetime state, so leaving every retired handle in
    it would grow without bound across sessions. ``start`` reaps the ones whose
    thread has finished; against an unreaped implementation the last assertion
    fails.
    """
    project_id, session_id = _ids(db, tmp_path)
    with patch.object(PrepService, "_prepare", _blocking_prepare):
        service = PrepService(db)
        handle = service.start(
            project_id=project_id, session_id=session_id, workspace=str(tmp_path)
        )
        _await_alive(handle)
        service.forget(session_id)
        service.cancel_all(join_timeout_s=5.0)
        # Still registered: the thread finished, but nothing has swept yet.
        assert service.handle(session_id) is handle

        _same_project, later_session = _ids(db, tmp_path)
        service.start(
            project_id=project_id,
            session_id=later_session,
            workspace=str(tmp_path),
        )
        assert service.handle(session_id) is None
        service.cancel_all(join_timeout_s=5.0)


def test_cancel_all_join_waits_for_the_worker(
    db: DatabaseManager, tmp_path: Path
) -> None:
    """The join has to outlast the thread's last write, not just its cancel.

    This is the ordering ``SessionController.shutdown`` depends on to keep
    ``self._db.close()`` from landing under a live writer: cancelling only asks,
    it does not wait, and prep still has rows to finish after the flag flips.
    """
    order: list[str] = []

    def _slow_prepare(
        self: PrepService, handle: PrepHandle, started: float
    ) -> None:
        handle.cancel.wait(timeout=5.0)
        time.sleep(0.15)  # the last tranche still being written
        order.append("prep-exit")

    project_id, session_id = _ids(db, tmp_path)
    with patch.object(PrepService, "_prepare", _slow_prepare):
        service = PrepService(db)
        handle = service.start(
            project_id=project_id, session_id=session_id, workspace=str(tmp_path)
        )
        _await_alive(handle)
        service.cancel_all(join_timeout_s=5.0)
        order.append("closed")

    assert order == ["prep-exit", "closed"]
