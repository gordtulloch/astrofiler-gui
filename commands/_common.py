# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Helpers shared by the library command-line utilities (LIB-130, EXT-140).

AstroFiler's utilities each carried their own ``sys.path`` bootstrap, log-file
name and ``astrofiler.ini`` lookup. Here they all read the same library settings
the GUI edits (astrofiler.ini, or the file named by ``-c/--config``)
and append to the AstroFiler log.
"""

from __future__ import annotations

import sys

import os

import configparser

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # not first: astrofiler.py would shadow the package
import setup_path  # noqa: F401 - puts src/ on the import path
from astrofiler.config import get_config_path, set_config_path
from astrofiler.config import load_config as _load_library_config
from astrofiler.paths import get_log_path

__all__ = ["get_log_path", "load_config"]


def load_config(config_path: str | None = None) -> configparser.ConfigParser:
    """Select the settings file (``-c/--config``, default ``astrofiler.ini``) and load it.

    Selecting it also redirects every later read of the settings inside ``astrofiler`` to the
    same file. Raises :class:`FileNotFoundError` if a named file doesn't exist, so a mistyped
    ``--config`` fails loudly rather than silently running on defaults.
    """
    if config_path:
        set_config_path(config_path)
        if not get_config_path().is_file():
            raise FileNotFoundError(f"Configuration not found: {get_config_path()}")
    return _load_library_config()
