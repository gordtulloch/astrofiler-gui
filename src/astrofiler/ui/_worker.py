# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Run a blocking catalog query off the UI thread (concurrency model, SDD §2.3).

The Library screens read the whole catalog; on a big repository that takes long enough to freeze the
window. ``run_in_worker`` runs the query on a small thread pool and delivers the result back on
the UI thread. Widgets keep a generation counter so a result that has been superseded by a newer
request (the user changed the sort order while a load was running) is dropped.

The worker threads never hold a Qt object. An earlier version ran a ``QRunnable`` subclass that held a
per-call signal object: Qt deleted the finished runnable on its pool thread while the UI thread was
deleting the signal object, and the two threads tearing down the same PySide wrapper corrupted the heap
and aborted the application. Now a plain ``ThreadPoolExecutor`` runs the query and reports through one
long-lived dispatcher that is created on, and only ever destroyed with, the UI thread.
"""

from __future__ import annotations

import itertools
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from PySide6.QtCore import QObject, Signal

logger = logging.getLogger(__name__)

_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="library-query")
_TOKENS = itertools.count(1)


class _Dispatcher(QObject):
    """Carries a finished job's outcome to the UI thread (a queued signal, since it is emitted from a
    worker thread) and calls that job's callbacks there."""

    finished = Signal(int, object, object)          # token, result, exception (one of the two is None)

    def __init__(self) -> None:
        super().__init__()
        self._pending: dict[int, tuple[QObject, Callable[[Any], None], Callable[[Exception], None] | None]] = {}
        self._lock = threading.Lock()
        self.finished.connect(self._deliver)

    def add(self, owner: QObject, on_done: Callable[[Any], None],
            on_error: Callable[[Exception], None] | None) -> int:
        token = next(_TOKENS)
        with self._lock:
            self._pending[token] = (owner, on_done, on_error)
        return token

    def _deliver(self, token: int, result: Any, exc: Exception | None) -> None:
        from shiboken6 import isValid

        with self._lock:
            entry = self._pending.pop(token, None)
        if entry is None:
            return
        owner, on_done, on_error = entry
        if not isValid(owner):                      # the owning widget is gone: drop the result
            return
        if exc is None:
            on_done(result)
        elif on_error is not None:
            on_error(exc)


def _close_thread_connection() -> None:
    """Close this worker thread's database connection. Peewee keeps one per thread and the pool's threads
    live for the whole run, so a connection left open would keep pointing at the old catalog after the
    database is switched (Library location change); the next query opens one on the current database."""
    try:
        from astrofiler.database import db
        if not db.is_closed():
            db.close()
    except Exception:
        logger.debug("Could not close the Library worker's database connection", exc_info=True)


_dispatcher: _Dispatcher | None = None


def _get_dispatcher() -> _Dispatcher:
    global _dispatcher
    if _dispatcher is None:                         # first call is on the UI thread, so it lives there
        _dispatcher = _Dispatcher()
    return _dispatcher


def run_in_worker(owner: QObject, fn: Callable[[], Any],
                  on_done: Callable[[Any], None], on_error: Callable[[Exception], None] | None = None) -> None:
    """Call *fn* on a worker thread; *on_done(result)* / *on_error(exc)* then run on the UI thread.

    Must be called from the UI thread. The callbacks do not fire once *owner* has been destroyed."""
    dispatcher = _get_dispatcher()
    token = dispatcher.add(owner, on_done, on_error)
    finished = dispatcher.finished                  # bound once here; the worker never touches *owner*

    def job() -> None:
        _close_thread_connection()      # one left open by an earlier job may be on another database
        try:
            result = fn()
        except Exception as exc:                    # reported on the UI thread, never lost in the pool
            logger.exception("Library background query failed")
            finished.emit(token, None, exc)
        else:
            finished.emit(token, result, None)
        finally:
            _close_thread_connection()

    _EXECUTOR.submit(job)
