# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""A reentrant lock that can be waited for without freezing the window.

The UI thread and the stack queue take the same Library locks. A plain ``with`` blocks the UI thread for as long as the
other job runs, and a job that releases and at once takes the lock again for its next frame can keep it for a whole
batch. Here the waiter is called back while it waits, and turns are taken in order of asking.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_STEP_S = 0.05


class TurnLock:
    def __init__(self) -> None:
        self._free = threading.Condition()
        self._queue: list[tuple[int, object]] = []      # (thread, ticket), first come first served
        self._owner: int | None = None
        self._depth = 0

    def acquire(self, on_wait: Callable[[], object] | None = None) -> bool:
        """Take the lock, calling *on_wait* every so often while another thread has it. Returns False, without the
        lock, if *on_wait* returns False. *on_wait* may pump events that take the lock again on this thread."""
        me = threading.get_ident()
        with self._free:
            if self._owner == me:
                self._depth += 1
                return True
            ticket = (me, object())
            self._queue.append(ticket)
        try:
            while True:
                with self._free:
                    # A nested request on the waiting thread goes with it, or the two would wait for each other.
                    if self._owner is None and self._queue[0][0] == me:
                        self._owner, self._depth = me, 1
                        return True
                    self._free.wait(_STEP_S if on_wait else None)
                    if self._owner is None and self._queue[0][0] == me:
                        continue
                if on_wait and on_wait() is False:
                    return False
        finally:
            with self._free:
                self._queue.remove(ticket)
                self._free.notify_all()

    def release(self) -> None:
        with self._free:
            if self._owner != threading.get_ident():
                raise RuntimeError("release of a TurnLock this thread does not hold")
            self._depth -= 1
            if not self._depth:
                self._owner = None
                self._free.notify_all()

    @contextmanager
    def turn(self, on_wait: Callable[[], object] | None = None) -> Iterator[bool]:
        """``with lock.turn(on_wait) as mine:`` — *mine* is False if the wait was given up."""
        mine = self.acquire(on_wait)
        try:
            yield mine
        finally:
            if mine:
                self.release()
