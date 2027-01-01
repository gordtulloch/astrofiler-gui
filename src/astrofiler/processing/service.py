# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The one entry point for image processing (PROC-010).

Whatever engine runs a job, the service gives it the same guarantees: one job at a time (PROC-130), an output that
appears only when complete (PROC-110), and the engine and version recorded in the file and the log (PROC-090).

It also holds the fallback rules (SDD ADR-006), each job running wholly on one engine:

* Siril is used for a job only when it loaded and does that kind of job; otherwise the internal engine is.
* If Siril crashes during a job it is restarted once and the job run again from its inputs; if it will not restart,
  or crashes again, it is no longer loaded and the whole job runs internally.
* If a job fails on a healthy Siril, its reason is raised (:class:`ProcessingJobFailed`); the caller may run the
  job again with ``use_internal=True``. Nothing switches silently.
* With "Internal only" selected, Siril is never started.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from astrofiler import settings_store
from astrofiler.notices import WARNING, notices_enabled, post_notice

from astrofiler.processing import capabilities
from astrofiler.processing.engine import ProcessingEngine
from astrofiler.processing.internal import InternalEngine
from astrofiler.processing.settings import (
    INTERNAL_ONLY,
    NAMESPACE,
    ProcessingSettings,
    load_settings,
)
from astrofiler.processing.siril.engine import SirilEngine
from astrofiler.processing.siril.process import (
    SirilCommandError,
    SirilCrashed,
    SirilError,
    SirilNotFound,
)
from astrofiler.processing.types import (
    CalibrationRequest,
    MasterRequest,
    MasterResult,
    ProcessingCancelled,
    ProcessingError,
    ProcessingJobFailed,
    Progress,
    StackRequest,
    StackResult,
)

logger = logging.getLogger(__name__)

#: ``IMAGETYP`` of a stacked light frame (LIB-250); a repository scan never takes it for a light.
STACK_IMAGE_TYPE = "STACK"

_WAIT_STEP_S = 0.1


#: Engine states.
LOADING, READY, UNAVAILABLE, DISABLED = "loading", "ready", "unavailable", "disabled"


@dataclass(frozen=True)
class EngineStatus:
    """What the Options page and the Library screens show about Siril."""

    state: str = UNAVAILABLE
    reason: str = "Siril has not been loaded yet"
    siril_version: str = ""
    siril_path: str = ""


class _NoSolver:
    """AstroFiler has no plate solver, so stacks keep the WCS they came with."""

    def is_available(self) -> bool:
        return False

    def missing_message(self) -> str:
        return "AstroFiler has no plate solver."


def _default_solver() -> Any:
    return _NoSolver()


class ProcessingService:
    """Runs processing jobs on the chosen engine."""

    def __init__(self, engine: ProcessingEngine | None = None,
                 siril_factory: Callable[[ProcessingSettings], Any] = SirilEngine) -> None:
        #: The engine used when Siril is not. ``engine`` replaces it, for tests.
        self._internal: ProcessingEngine = engine or InternalEngine()
        self._siril_factory = siril_factory
        self._siril: Any = None
        self._status = EngineStatus()
        self._load_lock = threading.Lock()
        self._told = False
        self._failure = ""
        self._solver_factory: Callable[[], Any] = _default_solver
        self._forced = threading.local()
        # Re-entrant: the Library screens run jobs on the UI thread and pump events while they do.
        self._lock = threading.RLock()

    # -- which engine ----------------------------------------------------------------------------

    @property
    def status(self) -> EngineStatus:
        return self._status

    @property
    def engine_name(self) -> str:
        """The engine that does most of the work at the moment."""
        return self._siril.name if self._siril is not None and self._siril.JOBS else self._internal.name

    @property
    def engine_version(self) -> str:
        return self._siril.version if self._siril is not None and self._siril.JOBS else self._internal.version

    def describe(self) -> str:
        """One line on the engine in use and why, for the Options and Library screens."""
        status = self._status
        if status.state == DISABLED:
            return "Processing engine: Internal (Internal only is selected)"
        if status.state == LOADING:
            return "Processing engine: Internal while Siril is loading"
        if status.state == UNAVAILABLE:
            return f"Processing engine: Internal. {status.reason}"
        if self._siril is not None and self._siril.JOBS:
            return f"Processing engine: Siril {status.siril_version}"
        return (f"Processing engine: Internal. Siril {status.siril_version} is loaded, but this version of AstroFiler "
                "does not use it for any job yet")

    def load(self, *, background: bool = True) -> threading.Thread | None:
        """(Re)load Siril from the current settings; with *background* the caller does not wait."""
        settings = load_settings()           # on the calling thread, which owns the database connection
        if not background:
            self._load(settings)
            return None
        self._status = EngineStatus(LOADING, "Siril is loading")
        thread = threading.Thread(target=self._load, args=(settings,), daemon=True, name="siril-load")
        thread.start()
        return thread

    def _load(self, settings: ProcessingSettings) -> None:
        with self._load_lock:
            with self._lock:                 # never take an engine from under a running job
                old, self._siril = self._siril, None
            if old is not None:
                old.shutdown()
            if settings.engine == INTERNAL_ONLY:
                self._status = EngineStatus(DISABLED, "Internal only is selected")
                logger.info(self.describe())
                return
            # Jobs asked for meanwhile do not wait: they run internally.
            self._status = EngineStatus(LOADING, "Siril is loading")
            siril = self._siril_factory(settings)
            try:
                siril.load()
            except SirilNotFound as e:
                self._unavailable(str(e), siril, not_installed=True)
                return
            except SirilError as e:
                self._unavailable(str(e), siril)
                return
            except Exception as e:
                logger.exception("Loading Siril failed")
                self._unavailable(f"Siril could not be loaded: {e}", siril)
                return
            self._siril = siril
            self._status = EngineStatus(READY, "", siril.version, siril.path)
            logger.info(self.describe())

    def _unavailable(self, reason: str, siril: Any, *, not_installed: bool = False) -> None:
        self._status = EngineStatus(UNAVAILABLE, reason, siril.version, siril.path)
        self._siril = None
        logger.warning("Using the internal processing engine: %s", reason)
        # Told only if Siril would otherwise have done some of the work: once a run that it has failed, but only
        # once ever that it is not installed, which is the user's choice to make.
        if not siril.JOBS or self._told:
            return
        self._told = True
        if not_installed:
            if settings_store.get_setting(NAMESPACE, "told_not_installed"):
                return
            if notices_enabled():                        # a notice posted now would be dropped, unseen
                settings_store.set_setting(NAMESPACE, "told_not_installed", True)
            reason += ". Installing Siril 1.2 or later (free, from siril.org) is recommended."
        post_notice("processing.fallback", "Using AstroFiler's own processing", reason, WARNING)

    def shutdown(self) -> None:
        if self._siril is not None:
            self._siril.shutdown()

    def availability(self, job: str, *, has_internal: bool = True) -> tuple[bool, str]:
        """``(enabled, why not)`` for a control: whether *job* can be done, by Siril or else internally."""
        if has_internal or (self._siril is not None and self._siril.supports(job)):
            return True, ""
        if self._status.state == READY:
            return False, f"Siril {self._status.siril_version} cannot do this"
        return False, f"This needs Siril. {self._status.reason}"

    def _choose(self, job: str, use_internal: bool) -> Any:
        use_internal = use_internal or getattr(self._forced, "internal", False)
        if not use_internal and self._siril is not None and self._siril.supports(job):
            return self._siril
        return self._internal

    @contextmanager
    def internal_only(self) -> Iterator[None]:
        """Run this thread's jobs internally: the user's "Try with the internal engine"."""
        before = getattr(self._forced, "internal", False)
        self._forced.internal = True
        try:
            yield
        finally:
            self._forced.internal = before

    def take_failure(self) -> str:
        """Siril's reason for the last job it failed since this was last asked, or ``""``."""
        reason, self._failure = self._failure, ""
        return reason

    def _dispatch(self, job: str, use_internal: bool, attempt: Callable[[Any], bool]) -> bool:
        """Run *attempt* on one engine, applying the fallback rules."""
        engine = self._choose(job, use_internal)
        if engine is self._internal:
            return attempt(engine)
        for first_try in (True, False):
            try:
                return attempt(engine)
            except SirilCommandError as e:
                self._failure = str(e)
                logger.warning("Siril could not do a %s job: %s", job, e)
                raise ProcessingJobFailed(str(e)) from e
            except SirilCrashed as e:
                logger.warning("Siril crashed during a %s job: %s", job, e)
                if first_try and engine.restart():
                    logger.info("Siril restarted; running the job again from its inputs")
                    continue
                self._unavailable(f"Siril stopped working: {e}", engine)
                engine.shutdown()
                return attempt(self._internal)
        raise ProcessingError("unreachable")  # pragma: no cover

    # -- jobs ----------------------------------------------------------------------------------

    def combine_master(self, request: MasterRequest, progress: Progress | None = None, *,
                       use_internal: bool = False) -> MasterResult:
        result = MasterResult(False)

        def attempt(engine: Any) -> bool:
            def job(part: str, report: Any) -> bool:
                nonlocal result
                result = engine.combine_master(replace(request, output_path=part), report)
                return result.success

            return self._produce(engine, f"{request.kind} master", request.output_path, progress, job)

        with self._turn(progress):
            ok = self._dispatch("master", use_internal, attempt)
        return replace(result, success=ok)

    def stack(self, request: StackRequest, progress: Progress | None = None, *,
              use_internal: bool = False) -> StackResult:
        """Stack light frames. The result is true when it was made, and says which frames were left out."""
        result = StackResult(False)

        def attempt(engine: Any) -> bool:
            def job(part: str, report: Any) -> bool:
                nonlocal result
                result = engine.stack(replace(request, output_path=part), report)
                if result.success and engine is not self._internal:
                    note = self._calibrate_colour(engine, part, request.thumbnail_id, report)
                    if note:
                        result = replace(result, notes=[*result.notes, note])
                return result.success

            return self._produce(engine, f"{request.mode} stack", request.output_path, progress, job,
                                 IMAGETYP=STACK_IMAGE_TYPE)

        with self._turn(progress):
            ok = self._dispatch("stack", use_internal, attempt)
        for path, why in result.left_out:
            logger.warning("Left out of %s: %s -- %s", request.output_path, path, why)
        if ok and request.jpg:
            notes = list(result.notes)
            self._full_size_jpg(request.output_path, notes)
            result = replace(result, notes=notes)
        return replace(result, success=ok)

    def _calibrate_colour(self, engine: Any, path: str, thumbnail_id: str | None, report: Any) -> str:
        """Photometric colour calibration of a colour stack Siril has just made (PROC-180), in place. Returns why
        it was not done, or ``""``. The stack is kept either way."""
        import numpy as np
        from astropy.io import fits

        from astrofiler.processing import stacking

        data, _ = stacking.read_image(path)
        if data.ndim != 3:
            return ""
        if report:
            report(99, 100, "Calibrating colour...")
        wcs, problem = self._plate_solution(path, data.shape[1:])
        if problem:
            return f"Colour calibration was left out: the stack could not be plate solved. {problem}"
        try:
            calibrated = engine.calibrate_colour(data, wcs)
        except SirilCommandError as e:
            logger.warning("Siril could not calibrate the colour of %s: %s", path, e)
            return ("Colour calibration was left out: Siril could not do it. It needs a star catalogue, either "
                    "installed for Siril or online; the log has Siril's reason.")
        covered = data != 0                  # zero means no frame reached the pixel, and stays so
        with fits.open(path, mode="update") as hdul:
            header = hdul[0].header
            hdul[0].data = np.where(covered, calibrated, 0.0).astype(np.float32)
            for key in ("CDELT1", "CDELT2", "CROTA1", "CROTA2", "PC1_1", "PC1_2", "PC2_1", "PC2_2"):
                header.remove(key, ignore_missing=True)
            header.update(wcs)
            header["COLORCAL"] = ("Photometric", "Colour calibrated by Siril")
        if thumbnail_id:
            from astrofiler.core.master_manager import get_master_manager

            get_master_manager()._write_light_session_thumbnail(path, str(thumbnail_id))
        return ""

    def calibrate_light(self, request: CalibrationRequest, progress: Callable[[str], None] | None = None, *,
                        use_internal: bool = False) -> dict[str, Any]:
        output = request.output_path or os.path.join(os.path.dirname(request.light_path),
                                                     f"cal_{os.path.basename(request.light_path)}")
        result: dict[str, Any] = {}

        def attempt(engine: Any) -> bool:
            def job(part: str, report: Any) -> bool:
                nonlocal result
                result = engine.calibrate_light(replace(request, output_path=part), report)
                return bool(result.get("success"))

            return self._produce(engine, "calibrated frame", output, progress, job)

        waiting = (lambda _c, _t, message: progress(message)) if progress else None
        with self._turn(waiting):
            ok = self._dispatch("calibrate", use_internal, attempt)
        if not ok:
            return result if result.get("error") else {"error": "The frame could not be calibrated"}
        return {**result, "output_path": output, "input_path": request.light_path}

    # -- finishing (Siril only) ----------------------------------------------------------------

    def extract_haoiii(self, files: list[str], out_dir: Path, progress: Progress | None = None) -> tuple[list, list]:
        """Split colour dual-band frames into Ha and OIII files in *out_dir*. Siril only."""
        self._siril_for("dualband")
        with self._turn(progress):
            made: list = []
            self._dispatch("dualband", False, lambda e: bool(made.append(self._siril_only(e).extract_haoiii(
                files, out_dir, progress))) or True)
            return made[-1]

    def finish(self, inputs: list[str], recipe: Any, progress: Progress | None = None) -> tuple[str, list[str]]:
        """Apply *recipe* to one stack, or to three mono stacks it combines into colour. Returns the new file, beside
        the first input, and notes on any step left out. The inputs are not changed."""
        from astrofiler.processing import stacking

        self._siril_for("finish")
        with self._turn(progress):
            images, header = [], None
            for path in inputs:
                data, found = stacking.read_image(path)
                images.append(data if data.ndim == 3 else data[None])
                header = header if header is not None else found
            if len({image.shape for image in images}) > 1:
                raise ProcessingError("The stacks to combine are not the same size")
            notes: list[str] = []
            wcs: dict = {}
            if recipe.colour and (len(images) == 3 or images[0].shape[0] == 3):
                wcs, problem = self._plate_solution(inputs[0], images[0].shape[1:])
                if problem:
                    notes.append(f"The image could not be plate solved: {problem}")
            stem = os.path.splitext(inputs[0])[0]
            if recipe.combine:
                stem = f"{stem}_{recipe.combine.upper()}"
            output, preview = f"{stem}_finished.fits", f"{stem}_preview.jpg"
            preview_part = os.path.join(os.path.dirname(os.path.abspath(preview)), f".g-{uuid.uuid4().hex[:8]}.jpg")

            calibrated = False

            def job(part: str, report: Any) -> bool:
                def attempt(engine: Any) -> bool:
                    nonlocal calibrated
                    finished, left_out = self._siril_only(engine).finish(
                        images, recipe, wcs, preview_part if recipe.preview else None, report)
                    notes.extend(left_out)
                    calibrated = bool(recipe.colour and wcs) and not any("olour calibration" in n for n in left_out)
                    self._write_finished(part, finished, header, wcs, recipe, left_out)
                    return True

                return self._dispatch("finish", False, attempt)

            try:
                if not self._produce(self._siril, "finished image", output, progress, job):
                    raise ProcessingError("The finished image was not made")
                if os.path.exists(preview_part):
                    os.replace(preview_part, preview)
            finally:
                with contextlib.suppress(OSError):
                    os.remove(preview_part)
            self._full_size_jpg(output, notes, calibrated)
            return output, notes

    def color_image(self, stacks: dict[str, str], kind: str, output_path: str,
                    progress: Progress | None = None) -> list[str]:
        """Combine mono stacks, keyed by channel, into the LRGB or SHO image *output_path* (LIB-310). Siril only.
        Returns notes on anything left out."""
        from astropy.io import fits

        from astrofiler.processing import stacking

        self._siril_for("finish")
        notes: list[str] = []
        with self._turn(progress):
            images, header = {}, None
            for channel, path in stacks.items():
                images[channel], found = stacking.read_image(path)
                header = header if header is not None else found

            def job(part: str, report: Any) -> bool:
                def attempt(engine: Any) -> bool:
                    wcs: dict = {}
                    calibrated = False

                    def calibrate(rgb: Any) -> Any:
                        nonlocal wcs, calibrated
                        with tempfile.TemporaryDirectory(prefix="galileo_color_") as folder:
                            sample = os.path.join(folder, "rgb.fits")
                            fits.PrimaryHDU(rgb.astype("float32")).writeto(sample)
                            wcs, problem = self._plate_solution(sample, rgb.shape[1:])
                        if not problem:
                            try:
                                result = engine.calibrate_colour(rgb, wcs)
                                calibrated = True
                                return result
                            except SirilCommandError as e:
                                logger.warning("Siril could not calibrate the colour: %s", e)
                                problem = "Siril could not do it; the log has its reason."
                        notes.append(f"Color calibration was left out. {problem}")
                        return None

                    data = self._siril_only(engine).combine_color(
                        images, kind, calibrate if kind == "LRGB" else None, report)
                    cards = header.copy() if header is not None else fits.Header()
                    for key in ("BAYERPAT", "XBAYROFF", "YBAYROFF", "BZERO", "BSCALE", "COLORCAL"):
                        cards.remove(key, ignore_missing=True)
                    cards.update(wcs)
                    cards["FILTER"] = kind
                    cards["IMAGETYP"] = "STACK"        # never taken for a light by a rescan
                    if calibrated:
                        cards["COLORCAL"] = ("Photometric", "Colour calibrated by Siril")
                    fits.PrimaryHDU(data, cards).writeto(part, overwrite=True)
                    return True

                return self._dispatch("finish", False, attempt)

            if not self._produce(self._siril, f"{kind} color image", output_path, progress, job):
                raise ProcessingError("The color image was not made")
            self._full_size_jpg(output_path, notes)
        return notes

    @staticmethod
    def _full_size_jpg(path: str, notes: list[str], linked: bool | None = None) -> None:
        """Also save the stacked or color image *path* as a JPG, if Options > Library > Processing asks for it (LIB-380).
        A failure is added to *notes*: the image itself has been made."""
        from astrofiler.config import get_setting

        if get_setting("create_full_size_jpg").lower() not in ("true", "1", "yes", "on"):
            return
        try:
            from astrofiler.core.master_stacking import write_full_size_jpg

            logger.info("Full size JPG saved as %s", write_full_size_jpg(path, linked))
        except Exception as e:
            logger.warning("Could not make a JPG of %s", path, exc_info=True)
            notes.append(f"The full size JPG could not be made. {e}")

    def _siril_for(self, job: str) -> Any:
        engine = self._choose(job, False)
        if engine is self._internal:
            raise ProcessingError(self.availability(job, has_internal=False)[1] or "This needs Siril.")
        return engine

    def _siril_only(self, engine: Any) -> Any:
        """Refuse the internal engine where _dispatch falls back to it: it has no such job."""
        if engine is self._internal:
            raise ProcessingError(f"Siril stopped working, and this needs it. {self._status.reason}")
        return engine

    @staticmethod
    def _write_finished(path: str, data: Any, header: Any, wcs: dict, recipe: Any, left_out: list[str]) -> None:
        from astropy.io import fits

        cards = header.copy() if header is not None else fits.Header()
        for key in ("BAYERPAT", "XBAYROFF", "YBAYROFF", "BZERO", "BSCALE"):
            cards.remove(key, ignore_missing=True)
        cards.update(wcs)
        if recipe.combine:
            cards["FILTER"] = recipe.combine.upper()
        cards["IMAGETYP"] = "STACK"           # never taken for a light by a rescan
        cards.add_history(f"AstroFiler recipe: {recipe.name}: {', '.join(recipe.steps())}")
        for note in left_out:
            cards.add_history(note.encode("ascii", "replace").decode()[:200])
        fits.PrimaryHDU(data[0] if data.shape[0] == 1 else data, cards).writeto(path, overwrite=True)

    def _plate_solution(self, path: str, shape: tuple) -> tuple[dict, str]:
        """``(WCS header cards, "")`` from the Pier's chosen solver, or ``({}, why not)``."""
        import asyncio
        import tempfile

        from shutil import copyfile as _normalise_fits

        try:
            solver = self._solver_factory()
            if not solver.is_available():
                return {}, solver.missing_message()
            with tempfile.TemporaryDirectory(prefix="galileo_finish_") as folder:
                copy = Path(folder) / "solve.fits"
                _normalise_fits(Path(path), copy)
                result = asyncio.run(solver.solve(copy))
        except Exception as e:
            logger.warning("Could not plate solve %s", path, exc_info=True)
            return {}, str(e)
        if not result.success or result.cd is None:
            return {}, result.failure_reason or "the solver gave no orientation"
        height, width = shape
        cd = result.cd
        return {"CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN", "CUNIT1": "deg", "CUNIT2": "deg", "EQUINOX": 2000.0,
                "CRVAL1": result.ra_deg, "CRVAL2": result.dec_deg, "CRPIX1": (width + 1) / 2,
                "CRPIX2": (height + 1) / 2, "CD1_1": cd[0], "CD1_2": cd[1], "CD2_1": cd[2], "CD2_2": cd[3]}, ""

    # -- Siril's own window --------------------------------------------------------------------

    def can_open_in_siril(self) -> bool:
        return capabilities.gui_path(self._status.siril_path) is not None

    def open_in_siril(self, path: str) -> str:
        """Open *path* in Siril (PROC-170); ``""``, or why it could not."""
        return capabilities.open_in_siril(self._status.siril_path, path)

    # -- live stacking -------------------------------------------------------------------------

    def live_stacker(self) -> Any:
        """A live stack; its engine is chosen when its first frame arrives."""
        from astrofiler.processing.live import ServiceLiveStacker

        return ServiceLiveStacker(self)

    def live_aligner(self) -> Any:
        """What aligns a new live stack's frames: Siril's, or ``None`` for the internal stacker."""
        engine = self._choose("live", False)
        return None if engine is self._internal else engine.live_aligner()

    def live_failed(self, reason: str) -> None:
        """Siril stopped during a live stack and would not come back."""
        from astrofiler.notices import WARNING, post_notice

        siril = self._siril
        if siril is not None:
            self._unavailable(f"Siril stopped working: {reason}", siril)
            siril.shutdown()
        post_notice("processing.live_restarted", "Live stack restarted",
                    "Siril stopped working, so the live stack was started again with the built-in engine.", WARNING)

    def mosaic_stacker(self, cols: int, rows: int, overlap_pct: float, sky: Any = None) -> Any:
        return self._internal.mosaic_stacker(cols, rows, overlap_pct, sky=sky)

    # -- the guarantees ------------------------------------------------------------------------

    @contextmanager
    def _turn(self, progress: Progress | None) -> Iterator[None]:
        """Wait for any other job to finish, reporting the wait (which also lets the user cancel it)."""
        while not self._lock.acquire(timeout=_WAIT_STEP_S):
            if progress:
                try:
                    progress(0, 100, "Waiting for another processing job to finish...")
                except Exception as e:
                    raise ProcessingCancelled(str(e)) from e
        try:
            yield
        finally:
            self._lock.release()

    def _produce(self, engine: Any, what: str, output_path: str, progress: Callable | None,
                 job: Callable[[str, Any], bool], **cards: str) -> bool:
        """Run *job* writing under a temporary name, and move its output into place only if it finished."""
        cancelled: list[BaseException] = []

        def report(*args: Any) -> None:
            assert progress is not None
            try:
                progress(*args)
            except BaseException as e:
                cancelled.append(e)
                raise

        folder = os.path.dirname(os.path.abspath(output_path))
        os.makedirs(folder, exist_ok=True)
        # Beside the output and with a short name: a longer path would take a Library file past the 260 characters
        # Windows allows, though the output itself fits.
        part = os.path.join(folder, f".g-{uuid.uuid4().hex[:8]}{os.path.splitext(output_path)[1]}")
        try:
            try:
                ok = job(part, report if progress else None)
            except Exception:
                if not cancelled:
                    raise
                ok = False
            # The engines catch exceptions to log them, so a cancel is detected here rather than relied on to escape.
            if cancelled:
                raise ProcessingCancelled(str(cancelled[0])) from cancelled[0]
            if not ok or not os.path.exists(part):
                return False
            self._record_engine(engine, part, cards)
            os.replace(part, output_path)
            logger.info("%s engine %s made the %s %s", engine.name, engine.version, what, output_path)
            return True
        finally:
            with contextlib.suppress(OSError):
                os.remove(part)

    @staticmethod
    def _record_engine(engine: Any, path: str, cards: dict[str, str]) -> None:
        from astropy.io import fits

        try:
            with fits.open(path, mode="update", do_not_scale_image_data=True) as hdul:
                header = hdul[0].header
                header["PROCENG"] = (engine.name, "Processing engine")
                header["PROCVER"] = (engine.version, "Processing engine version")
                header.update(cards)
        except Exception:
            logger.warning("Could not record the processing engine in %s", path, exc_info=True)


_service: ProcessingService | None = None
_service_lock = threading.Lock()


def get_processing_service() -> ProcessingService:
    """The process-wide service, so that the one-job-at-a-time rule covers every caller."""
    global _service
    with _service_lock:
        if _service is None:
            _service = ProcessingService()
        return _service
