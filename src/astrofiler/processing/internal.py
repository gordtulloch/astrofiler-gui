# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""AstroFiler's own processing functions as a :class:`~astrofiler.processing.engine.ProcessingEngine`."""

from __future__ import annotations

import logging
import shutil
import tempfile
from collections.abc import Callable
from typing import Any

from astrofiler import __version__

from astrofiler.processing.types import (
    CalibrationRequest,
    MasterRequest,
    MasterResult,
    ProcessingError,
    Progress,
    StackRequest,
    StackResult,
)

logger = logging.getLogger(__name__)


class InternalEngine:
    """Wraps the numpy/astroalign functions in ``astrofiler.core`` and ``galileo.livestack``."""

    name = "Internal"
    version = __version__

    def combine_master(self, request: MasterRequest, progress: Progress | None = None) -> MasterResult:
        from astrofiler.core.master_manager import get_master_manager

        manager = get_master_manager()
        files, corrected, work_dir = request.files, False, None
        try:
            if request.correction_path:
                work_dir = tempfile.mkdtemp(prefix="galileo_flats_")
                copies = manager._calibrated_flat_copies(files, request.correction_path, work_dir)
                if copies:
                    files, corrected = copies, True
            ok = manager._create_master_sigma_clip(files, request.output_path, request.kind, progress)
        finally:
            if work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)
        return MasterResult(bool(ok), corrected)

    def calibrate_light(self, request: CalibrationRequest,
                        progress: Callable[[str], None] | None = None) -> dict[str, Any]:
        from astrofiler.core.light_calibration import calibrate_light_frame

        return calibrate_light_frame(
            light_path=request.light_path, dark_master=request.dark_master, flat_master=request.flat_master,
            bias_master=request.bias_master, flat_dark_master=request.flat_dark_master,
            output_path=request.output_path, progress_callback=progress)

    def stack(self, request: StackRequest, progress: Progress | None = None) -> StackResult:
        from astrofiler.processing.stacking import stack_internal

        try:
            return stack_internal(request, progress)
        except ProcessingError:
            raise
        except Exception as e:
            logger.exception("Stacking failed")
            raise ProcessingError(f"Stacking failed: {e}") from e

    def live_stacker(self) -> Any:
        from astrofiler.livestack import LiveStacker

        return LiveStacker()

    def mosaic_stacker(self, cols: int, rows: int, overlap_pct: float, sky: Any = None) -> Any:
        from astrofiler.livestack import MosaicStacker

        return MosaicStacker(cols, rows, overlap_pct, sky=sky)
