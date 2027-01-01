# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Masters from the frames one calibration run added to the Library (CAL-140)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from astrofiler.core.master_actions import MIN_SOURCE_FRAMES
from astrofiler.core.master_manager import get_master_manager
from astrofiler.models import fitsFile, fitsSession

logger = logging.getLogger(__name__)

# A calibration session's object name -> master type. Flats come last: they are calibrated with the
# flat-dark (and bias) masters, so those have to exist first.
_TYPES = {"Bias": "bias", "Dark": "dark", "FlatDark": "flatdark", "Flat": "flat"}
_ORDER = tuple(_TYPES.values())


@dataclass
class RunMasters:
    created: int = 0
    #: Why a group of the run's frames has no master, worded for the user.
    problems: list[str] = field(default_factory=list)

    def summary(self) -> str:
        text = f"{self.created} master(s) created."
        if self.problems:
            text += " " + "; ".join(self.problems) + "."
        return text


def create_masters_for_frames(file_ids: list[str], progress: Callable[[str], None] | None = None) -> RunMasters:
    """Put the frames *file_ids* into calibration sessions and stack one master from each, using only
    those frames (earlier ones that share a session are left out)."""
    from astrofiler.core import fitsProcessing

    result = RunMasters()
    if not file_ids:
        return result
    if progress:
        progress("Grouping the frames into sessions")
    fitsProcessing().createCalibrationSessions()

    groups: dict[str, list[str]] = {}
    for frame in fitsFile.select().where(fitsFile.fitsFileId.in_(file_ids) & fitsFile.not_user_hidden()):
        if frame.fitsFileSession:
            groups.setdefault(str(frame.fitsFileSession), []).append(frame.fitsFileId)

    jobs = []
    for session_id, ids in groups.items():
        session = fitsSession.get_by_id(session_id)
        cal_type = _TYPES.get(str(session.fitsSessionObjectName))
        if cal_type:
            jobs.append((cal_type, session, ids))
    jobs.sort(key=lambda job: _ORDER.index(job[0]))

    for number, (cal_type, session, ids) in enumerate(jobs, 1):
        label = f"{cal_type} master {number} of {len(jobs)}"
        if len(ids) < MIN_SOURCE_FRAMES:
            result.problems.append(f"no {cal_type} master at {session.fitsSessionExposure} s: "
                                   f"it needs at least {MIN_SOURCE_FRAMES} frames")
            continue

        def report(done, total, message, *, label=label):
            if progress:
                progress(f"Creating {label}: {message}")

        if progress:
            progress(f"Creating {label}")
        master = get_master_manager().create_master_from_session(
            str(session.fitsSessionId), cal_type, MIN_SOURCE_FRAMES, report, frame_ids=ids)
        if master:
            result.created += 1
        else:
            result.problems.append(f"the {cal_type} master at {session.fitsSessionExposure} s failed (see the log)")
    logger.info("Masters for the run's %d frame(s): %s", len(file_ids), result.summary())
    return result
