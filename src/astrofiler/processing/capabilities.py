# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""What is known about each Siril version. The one place for it (SDD ADR-006)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from astrofiler.processing.siril_output import PIPED, log_output

Version = tuple[int, int, int]

MINIMUM_VERSION: Version = (1, 2, 0)


def parse_version(text: str) -> Version | None:
    """The version in ``siril-cli --version`` output ("siril 1.4.6"), or ``None``."""
    match = re.search(r"siril\s+(\d+)\.(\d+)\.(\d+)", text, re.IGNORECASE)
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


def version_text(version: Version) -> str:
    return ".".join(str(part) for part in version)


def noise_weighting(version: str) -> str:
    """The ``stack`` option that weights frames by their noise."""
    major, minor = (int(part) for part in version.split(".")[:2])
    return "-weight=noise" if (major, minor) >= (1, 4) else "-weight_from_noise"


def features(version: Version) -> frozenset[str]:
    """Optional features of *version*. Those not listed here are the same in every supported version."""
    found = set()
    if version >= (1, 4, 0):
        found.add("spcc")            # spectrophotometric colour calibration; 1.2 has pcc only
    return frozenset(found)


def gui_path(siril_cli: str) -> str | None:
    """The Siril program with a window that belongs with *siril_cli*, or ``None``."""
    if not siril_cli:
        return None
    folder = Path(siril_cli).parent
    name = Path(siril_cli).name.replace("siril-cli", "siril")
    found = folder / name
    return str(found) if found.is_file() and name != Path(siril_cli).name else None


def open_in_siril(siril_cli: str, path: str) -> str:
    """Open *path* in Siril's own window (PROC-170). Returns ``""``, or why it could not."""
    program = gui_path(siril_cli)
    if program is None:
        return "The Siril program was not found beside siril-cli."
    try:
        # restore_signals=False: Siril then ignores SIGPIPE, so it survives AstroFiler closing while it is open.
        log_output(subprocess.Popen([program, path], cwd=str(Path(path).parent),
                                    stdin=subprocess.DEVNULL, restore_signals=False, **PIPED))
    except OSError as e:
        return str(e)
    return ""
