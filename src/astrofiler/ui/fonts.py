# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""The user's text size (Options > General, UI-040), and everything that scales with it.

One number, in points, is stored. The theme stylesheet uses it for ordinary
text; headings, painted labels and widget-level styles scale from it with
:func:`pt`, :func:`px` and :func:`grow`.
"""

from __future__ import annotations

import sys

from astrofiler import settings_store

NAMESPACE, KEY = "general", "font_size"
MINIMUM, MAXIMUM = 7, 24
_DESIGN_POINTS = 9      # the size the interface's other sizes were chosen against

_size: int | None = None


def default_size() -> int:
    """macOS draws a point at 72 per inch, not 96, so it needs more of them for the same text."""
    return 12 if sys.platform == "darwin" else _DESIGN_POINTS


def _clamp(value: int) -> int:
    return max(MINIMUM, min(MAXIMUM, value))


def load() -> None:
    """Read the saved size; call once the database is open."""
    global _size
    try:
        saved = settings_store.get_setting(NAMESPACE, KEY)
        _size = None if saved is None else _clamp(int(saved))
    except (TypeError, ValueError):
        _size = None


def size() -> int:
    return default_size() if _size is None else _size


def set_size(value: int) -> bool:
    """Use and save *value*; returns ``False`` if it could not be saved (it still applies now)."""
    global _size
    _size = _clamp(int(value))
    return settings_store.set_setting(NAMESPACE, KEY, _size)


def reset() -> None:
    global _size
    _size = None
    settings_store.delete_setting(NAMESPACE, KEY)


def pt(design_points: float) -> float:
    """A point size that was chosen for 9 pt body text, at the user's size."""
    return design_points * size() / _DESIGN_POINTS


def px(design_pixels: float) -> int:
    """A pixel size that was chosen for the default text size, at the user's size."""
    return round(design_pixels * size() / default_size())


def nav_width() -> int:
    """The sidebars' width: 74 px, plus what a long label such as "Notifications" grows by."""
    return 74 + max(0, px(100) - 100)


def taller(design_height: int) -> int:
    """For a bar or button holding one line of text: add only what that line grows by."""
    return design_height + max(0, px(16) - 16)
