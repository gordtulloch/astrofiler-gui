# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""The permanent identity AstroFiler writes into the header of every file it catalogs (LIB-340).

``GALUID`` is the file's catalog ID; ``GSRC0001``… are the IDs of the frames it was made from. Unlike a path or a
content hash, they survive a rename, a move, compression and a header correction.

A header is never edited in place on the only copy: the cards go into a temporary copy, whose pixels are checked
against the original before it replaces it.
"""

from __future__ import annotations

import logging
import os
import shutil
import uuid
from collections.abc import Sequence

import numpy as np
from astropy.io import fits

logger = logging.getLogger(__name__)

CARD = "GALUID"
SOURCE_PREFIX = "GSRC"
_MAX_SOURCES = 9999
_TEMP_SUFFIX = ".galtmp"          # not a FITS suffix, so a scan running at the same time skips it


def new_id() -> str:
    return str(uuid.uuid4())


def read(header) -> str | None:
    """The ID in *header*, or ``None``."""
    value = str(header.get(CARD, "") or "").strip()
    return value or None


def read_sources(header) -> list[str]:
    """The source IDs in *header*, in the order written."""
    keys = sorted(k for k in header if k.startswith(SOURCE_PREFIX) and k[len(SOURCE_PREFIX):].isdigit())
    return [str(header[k]).strip() for k in keys]


def _same_pixels(first: str, second: str) -> bool:
    with fits.open(first, memmap=False) as a, fits.open(second, memmap=False) as b:
        if len(a) != len(b):
            return False
        for one, two in zip(a, b, strict=True):
            if (one.data is None) != (two.data is None):
                return False
            if one.data is None:
                continue
            x, y = np.asarray(one.data), np.asarray(two.data)
            if x.shape != y.shape or x.dtype != y.dtype or x.tobytes() != y.tobytes():
                return False
    return True


def stamp(path: str, galuid: str, sources: Sequence[str] | None = None) -> bool:
    """Write *galuid* (and, when given, the *sources*) into the primary header of the file at *path*.

    Returns False, leaving the file as it was, if it cannot be done: a read-only or unreadable file, or a copy
    whose pixels do not match.
    """
    temp = path + _TEMP_SUFFIX
    try:
        if not os.access(path, os.W_OK):
            raise OSError("the file is read-only")
        shutil.copy2(path, temp)
        with fits.open(temp, mode="update", do_not_scale_image_data=True) as hdul:
            header = hdul[0].header
            header[CARD] = (galuid, "AstroFiler permanent file ID")
            if sources is not None:
                for key in [k for k in header if k.startswith(SOURCE_PREFIX) and k[len(SOURCE_PREFIX):].isdigit()]:
                    del header[key]
                for number, source in enumerate(sources[:_MAX_SOURCES], 1):
                    header[f"{SOURCE_PREFIX}{number:04d}"] = (source, "Source frame ID")
        if not _same_pixels(path, temp):
            raise ValueError("the rewritten copy's pixels differ from the original")
        os.replace(temp, path)
        return True
    except Exception:
        logger.warning("Could not write the AstroFiler ID into %s; the file is unchanged", path, exc_info=True)
        return False
    finally:
        if os.path.exists(temp):
            try:
                os.remove(temp)
            except OSError:
                logger.warning("Could not remove %s", temp, exc_info=True)


def has_wcs(header) -> bool:
    """Whether *header* holds a celestial WCS. Mount coordinates such as ``OBJCTRA`` do not count."""
    from astropy.wcs import WCS

    if not str(header.get("CTYPE1", "")).startswith(("RA", "DEC", "GLON", "GLAT")):
        return False
    try:
        return bool(WCS(header, naxis=2).has_celestial)
    except Exception:
        logger.debug("Unusable WCS in header", exc_info=True)
        return False
