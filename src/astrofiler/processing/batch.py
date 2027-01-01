# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Stacking Library sessions without a screen: the Stack session block (PROC-160), automatic stacking (PROC-150),
and the dual-band and finishing steps the Sessions screen uses too."""

from __future__ import annotations

import logging
import os
import queue
import shutil
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrofiler import features

from astrofiler.processing.types import DEEP, ProcessingError, StackRequest, StackResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StackJob:
    """What to stack: Library sessions, or the sessions holding these catalogued frames."""

    session_ids: tuple = ()
    file_ids: tuple = ()
    mode: str = DEEP
    recipe: str = ""                          # a finishing recipe's name; "" = none


@dataclass
class BatchResult:
    outputs: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def stack_dual_band(service: Any, files: list[str], output_path: str, mode: str = DEEP,
                    progress: Callable | None = None) -> tuple[list[str], StackResult]:
    """Split colour frames into Ha and OIII and stack each: ``<output>_Ha.fits`` and ``<output>_OIII.fits``."""
    stem, extension = os.path.splitext(output_path)
    outputs: list[str] = []
    result = StackResult(False)
    work = Path(tempfile.mkdtemp(prefix=".g-dual-", dir=os.path.dirname(os.path.abspath(output_path))))
    try:
        ha, oiii = service.extract_haoiii(files, work, progress)
        for name, frames in (("Ha", ha), ("OIII", oiii)):
            target = f"{stem}_{name}{extension}"
            result = service.stack(StackRequest(files=frames, output_path=target, mode=mode), progress)
            if result:
                outputs.append(target)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return outputs, result


def finish_stacks(service: Any, stacks: list[str], recipe_name: str, progress: Callable | None = None) -> BatchResult:
    """Apply the named recipe: to each of *stacks*, or once to the three it combines."""
    from astrofiler.processing.recipes import COMBINATIONS, find_recipe

    done = BatchResult()
    recipe = find_recipe(recipe_name)
    if recipe is None:
        done.notes.append(f"There is no finishing recipe called {recipe_name!r}.")
        return done
    if not recipe.combine:
        groups = [[path] for path in stacks]
    else:
        group = []
        for letter in COMBINATIONS.get(recipe.combine, ()):
            match = next((path for path in stacks if _filter_of(path).upper().startswith(letter)), None)
            if match is None:
                done.notes.append(f"{recipe.name} needs a stack through a filter beginning with {letter!r}.")
                return done
            group.append(match)
        groups = [group]
    for group in groups:
        try:
            output, notes = service.finish(group, recipe, progress)
        except ProcessingError as e:
            done.notes.append(f"{os.path.basename(group[0])} was not finished. {e}")
            continue
        done.outputs.append(output)
        done.notes.extend(notes)
    return done


def _filter_of(path: str) -> str:
    from astropy.io import fits

    try:
        return str(fits.getheader(path).get("FILTER", "")).strip()
    except OSError:
        return ""


def _session_ids(job: StackJob) -> list[str]:
    """The job's light sessions; for frames only just captured, the sessions are made first."""
    if not job.file_ids:
        return [str(s) for s in job.session_ids]
    from astrofiler.models import fitsFile
    from astrofiler.registrar import LibraryRegistrar

    LibraryRegistrar().create_new_sessions()
    found = fitsFile.select(fitsFile.fitsFileSession).where(
        (fitsFile.fitsFileId.in_(list(job.file_ids))) & (fitsFile.fitsFileType.in_(["LIGHT", "LIGHT FRAME"])))
    return sorted({str(f.fitsFileSession) for f in found if f.fitsFileSession})


def run_stack_job(job: StackJob, service: Any = None, progress: Callable | None = None) -> BatchResult:
    """Stack each object and filter among the job's sessions, calibrating any session not yet calibrated."""
    from astrofiler.core.light_calibration import calibrate_session_lights
    from astrofiler.core.utils import (
        best_hfr_reference_path,
        sanitize_filesystem_name,
        session_light_frames,
    )
    from astrofiler.models import fitsSession
    from astrofiler.processing.service import get_processing_service

    service = service or get_processing_service()
    done = BatchResult()
    groups: dict[tuple, list] = {}
    for session_id in _session_ids(job):
        session = fitsSession.get_or_none(fitsSession.fitsSessionId == session_id)
        if session is None:
            continue
        name = session.fitsSessionObjectName or "Unknown"
        groups.setdefault((name, session.fitsSessionFilter or ""), []).append(session)

    stacks: dict[str, list[str]] = {}
    for (name, filter_name), sessions in sorted(groups.items()):
        frames = []
        for session in sorted(sessions, key=lambda s: str(s.fitsSessionDate or "")):
            ready = "itelescope" in (session.fitsSessionTelescope or "").lower()
            found = session_light_frames(session, calibrated_only=not ready)
            if not found and not ready:
                calibrate_session_lights(session.fitsSessionId)
                found = session_light_frames(session, calibrated_only=True)
            frames += found
        files = [f.fitsFileName for f in frames if f.fitsFileName and os.path.exists(f.fitsFileName)]
        label = f"{name} {filter_name}".strip()
        if len(files) < 2:
            done.notes.append(f"{label}: fewer than 2 calibrated frames, so nothing was stacked.")
            continue
        parts = ["stack", sanitize_filesystem_name(name), sanitize_filesystem_name(filter_name) if filter_name else "",
                 str(sessions[-1].fitsSessionDate or "unknown_date")]
        output = os.path.join(os.path.dirname(files[0]), "_".join(p for p in parts if p) + ".fits")
        try:
            result = service.stack(StackRequest(files=files, output_path=output, mode=job.mode,
                                                reference_path=best_hfr_reference_path(frames)), progress)
        except ProcessingError as e:
            done.notes.append(f"{label}: {e}")
            continue
        if not result:
            done.notes.append(f"{label}: the stack failed (see the log).")
            continue
        done.notes.extend(f"{label}: {note}" for note in result.notes)
        if result.left_out:
            done.notes.append(f"{label}: {len(result.left_out)} frame(s) were left out.")
        stacks.setdefault(name, []).append(output)
        done.outputs.append(output)

    if job.recipe and features.is_enabled("finishing"):
        for outputs in stacks.values():
            finished = finish_stacks(service, outputs, job.recipe, progress)
            done.outputs += finished.outputs
            done.notes += finished.notes
    return done


class StackQueue:
    """Stack jobs, done one at a time on their own thread so that nothing waits for them."""

    def __init__(self) -> None:
        self._jobs: queue.Queue[StackJob] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def submit(self, job: StackJob) -> None:
        """Queue *job* and return at once; a notice reports how it went."""
        with self._lock:
            self._jobs.put(job)
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._work, daemon=True, name="stack-queue")
                self._thread.start()

    def join(self) -> None:
        """Wait for everything queued (tests)."""
        self._jobs.join()

    def _work(self) -> None:
        from astrofiler.notices import SUCCESS, WARNING, post_notice

        while True:
            job = self._jobs.get()
            try:
                done = run_stack_job(job)
                detail = "; ".join([*(os.path.basename(p) for p in done.outputs), *done.notes])
                if done.outputs:
                    post_notice("processing.stack_done", "Stacking finished", detail, SUCCESS)
                else:
                    post_notice("processing.stack_failed", "Nothing was stacked", detail or "No light frames.", WARNING)
            except Exception as e:
                logger.exception("A queued stack failed")
                post_notice("processing.stack_failed", "Stacking failed", str(e), WARNING)
            finally:
                self._jobs.task_done()


_queue: StackQueue | None = None


def get_stack_queue() -> StackQueue:
    global _queue
    if _queue is None:
        _queue = StackQueue()
    return _queue
