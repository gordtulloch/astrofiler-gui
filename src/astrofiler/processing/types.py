# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Requests, results and errors of the processing service (PROC-010). No Qt."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

#: Progress of a master or stack job: ``(current, total, message)``. Raising from it cancels the job.
Progress = Callable[[int, int, str], None]

#: Starts the line a command prints when Siril failed one of its jobs; the Calibration screen looks for it.
SIRIL_FAILED_MARKER = "Siril could not do a job: "

DEEP = "deep"
PHOTOMETRIC = "photometric"


class EngineError(RuntimeError):
    """An engine itself failed. Library functions let it through, so the service can apply its fallback rules."""


class ProcessingError(RuntimeError):
    """A processing job could not be done; the message is worded for the user."""


class ProcessingJobFailed(ProcessingError):
    """A job failed on a healthy engine that is not the internal one. It may be run again internally."""


class ProcessingCancelled(ProcessingError):
    """The progress callback raised, so the job was abandoned and its output discarded."""


@dataclass(frozen=True)
class MasterRequest:
    """Combine the frames of one calibration session into a master."""

    files: list[str]
    output_path: str
    kind: str                                  # "bias" | "dark" | "flat" | "flatdark"
    #: A flat-dark or bias master to subtract from each flat before combining, and which it is.
    correction_path: str | None = None


@dataclass(frozen=True)
class MasterResult:
    success: bool
    flat_corrected: bool = False               # correction_path was subtracted from every flat


@dataclass(frozen=True)
class CalibrationRequest:
    """Calibrate one light frame."""

    light_path: str
    output_path: str | None = None             # default: ``cal_<name>`` beside the light
    dark_master: str | None = None
    flat_master: str | None = None
    bias_master: str | None = None
    flat_dark_master: str | None = None


@dataclass(frozen=True)
class StackRequest:
    """Register and combine light frames."""

    files: list[str]
    output_path: str
    mode: str = DEEP                           # DEEP (clipped mean) or PHOTOMETRIC (plain mean)
    reference_path: str | None = None
    thumbnail_id: str | None = None            # also write Thumbnails/<id>.png
    green_only: bool = False                   # keep only the green plane of colour frames (photometry)
    jpg: bool = True                     # a JPG too, if the Library settings ask (LIB-380); False for working stacks


@dataclass(frozen=True)
class StackResult:
    """True when the stack was made. ``left_out`` is ``(path, why)`` for each frame not in it; ``notes`` says
    what else the user should know, such as colour calibration that could not be done."""

    success: bool
    used: int = 0
    left_out: list = field(default_factory=list)
    notes: list = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.success
