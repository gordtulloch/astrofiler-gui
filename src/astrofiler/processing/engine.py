# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The port every processing engine implements (SDD ADR-006).

An engine only turns input files into an output file. Choosing masters, catalog records, soft-delete and header keys
stay outside it, so results have the same shape whichever engine ran.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from astrofiler.processing.types import (
    CalibrationRequest,
    MasterRequest,
    MasterResult,
    Progress,
    StackRequest,
    StackResult,
)


class ProcessingEngine(Protocol):
    name: str
    version: str

    def combine_master(self, request: MasterRequest, progress: Progress | None) -> MasterResult: ...

    def calibrate_light(self, request: CalibrationRequest, progress: Callable[[str], None] | None) -> dict[str, Any]:
        """``{"success": True, "output_path": ..., ...}`` or ``{"error": reason}``."""
        ...

    def stack(self, request: StackRequest, progress: Progress | None) -> StackResult: ...

    def live_stacker(self) -> Any: ...

    def mosaic_stacker(self, cols: int, rows: int, overlap_pct: float, sky: Any = None) -> Any: ...
