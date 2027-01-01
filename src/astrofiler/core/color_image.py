# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Which filters make an object's LRGB or SHO color image (LIB-310), and where that image is remembered."""

from __future__ import annotations

import os
import re

from astrofiler import settings_store

NAMESPACE = "library_color"

#: Kind of image -> its channels: red, green, blue and, for LRGB, luminance.
KINDS = {"LRGB": ("R", "G", "B", "L"), "SHO": ("S", "H", "O")}

#: Channel -> what a FILTER name must be, with case, punctuation and bandwidth removed.
_NAMES = {
    "L": r"l|lum|luminance|clear",
    "R": r"r|red",
    "G": r"g|green",
    "B": r"b|blue",
    "S": r"s|sii|s2|sul(ph|f)ur(ii)?",
    "H": r"h|ha|halpha|hydrogenalpha",
    "O": r"o|oiii|o3|oxygen(iii)?",
}

CHANNEL_NAMES = {"L": "Luminance", "R": "Red", "G": "Green", "B": "Blue", "S": "SII", "H": "Ha", "O": "OIII"}


def channel_of(filter_name: str | None, kind: str) -> str | None:
    """The channel of a *kind* image that *filter_name* gives, or ``None``."""
    name = re.sub(r"\d+(\.\d+)?\s*nm", "", str(filter_name or "").lower())
    name = re.sub(r"[^a-z0-9]", "", name)
    return next((channel for channel in KINDS[kind] if re.fullmatch(_NAMES[channel], name)), None)


def thumbnail_id(object_name: str) -> str:
    from astrofiler.core.utils import sanitize_filesystem_name

    return f"color_{sanitize_filesystem_name(object_name)}"


def remember(object_name: str, kind: str, path: str) -> None:
    settings_store.set_setting(NAMESPACE, object_name, {"kind": kind, "fits": path})


def forget(object_name: str) -> None:
    settings_store.delete_setting(NAMESPACE, object_name)


def recall(object_name: str) -> dict | None:
    """``{"kind": ..., "fits": ...}`` for the object's color image, if it has one that is still on disk."""
    found = settings_store.get_setting(NAMESPACE, object_name)
    if not found or found.get("kind") not in KINDS or not os.path.exists(found.get("fits", "")):
        return None
    return found
