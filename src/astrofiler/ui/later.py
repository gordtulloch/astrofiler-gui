# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""A delayed call that is dropped if the window it belongs to is deleted first.

``QTimer.singleShot(ms, callable)`` has no owner, so it still runs after its widgets are gone,
which raises "already deleted" errors and can crash the process.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer


def call_later(owner: QObject, delay_ms: int, action: Callable[[], object]) -> None:
    """Run *action* after *delay_ms*, unless *owner* has been deleted by then."""
    timer = QTimer(owner)
    timer.setSingleShot(True)
    timer.timeout.connect(lambda: (timer.deleteLater(), action()))
    timer.start(delay_ms)
