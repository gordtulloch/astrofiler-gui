# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Image processing: one service over interchangeable engines (PROC-010, SDD Section 4.34). No Qt."""

from astrofiler.processing.service import (
    STACK_IMAGE_TYPE,
    EngineStatus,
    ProcessingService,
    get_processing_service,
)
from astrofiler.processing.types import (
    DEEP,
    PHOTOMETRIC,
    CalibrationRequest,
    MasterRequest,
    MasterResult,
    ProcessingCancelled,
    ProcessingError,
    ProcessingJobFailed,
    StackRequest,
    StackResult,
)

__all__ = [
    "DEEP",
    "PHOTOMETRIC",
    "STACK_IMAGE_TYPE",
    "CalibrationRequest",
    "EngineStatus",
    "MasterRequest",
    "MasterResult",
    "ProcessingCancelled",
    "ProcessingError",
    "ProcessingJobFailed",
    "ProcessingService",
    "StackRequest", "StackResult",
    "get_processing_service",
]
