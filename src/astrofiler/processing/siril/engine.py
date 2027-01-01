# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The Siril engine: loading (find, version, handshake, self-test), one long-lived process, and running commands.

It does masters, light calibration and stacking (:mod:`astrofiler.processing.siril.jobs`); live stacking is internal.
"""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterable
from functools import partial
from pathlib import Path
from typing import Any

from astrofiler.processing import capabilities
from astrofiler.processing.settings import (
    ProcessingSettings,
    remember_selftest,
    selftest_passed,
)
from astrofiler.processing.siril import jobs
from astrofiler.processing.siril.live import SirilAligner
from astrofiler.processing.siril.process import (
    SirilCommandError,
    SirilError,
    SirilNotFound,
    SirilProcess,
    find_siril_cli,
    read_version_output,
)
from astrofiler.processing.types import (
    CalibrationRequest,
    MasterRequest,
    MasterResult,
    Progress,
    StackRequest,
    StackResult,
)

logger = logging.getLogger(__name__)

IDLE_SHUTDOWN_S = 300.0
#: Raised whenever the self-test checks more, so that earlier passes are not trusted.
SELFTEST_REVISION = 3


class SirilEngine:
    """Siril as a processing engine. ``load()`` must succeed before it is used."""

    name = "Siril"
    #: The kinds of job ("master", "calibrate", "stack", "live") this engine does.
    JOBS: frozenset[str] = frozenset({"master", "calibrate", "stack", "live", "finish", "dualband"})

    def __init__(self, settings: ProcessingSettings) -> None:
        self.settings = settings
        self.version = ""
        self.path = ""
        self.features: frozenset[str] = frozenset()
        self._process: SirilProcess | None = None
        self._idle: threading.Timer | None = None
        self._lock = threading.RLock()

    def supports(self, job: str) -> bool:
        return job in self.JOBS

    # -- loading -------------------------------------------------------------------------------

    def load(self) -> None:
        """Find, start and check Siril. Raises :class:`SirilError` with a reason worded for the user."""
        path = find_siril_cli(self.settings.siril_path)
        if not path:
            if self.settings.siril_path:
                raise SirilError(f"siril-cli was not found at {self.settings.siril_path}")
            raise SirilNotFound("Siril is not installed, or siril-cli was not found")
        version = capabilities.parse_version(read_version_output(path))
        if version is None:
            raise SirilError(f"{path} did not report a Siril version")
        if version < capabilities.MINIMUM_VERSION:
            raise SirilError(f"Siril {capabilities.version_text(version)} is too old; "
                             f"{capabilities.version_text(capabilities.MINIMUM_VERSION)} or later is needed")
        self.path, self.version = path, capabilities.version_text(version)
        self.features = capabilities.features(version)
        try:
            self.start()
            key = f"{SELFTEST_REVISION}|{path}|{self.version}|{os.path.getmtime(path)}"
            if not selftest_passed(key):
                self._selftest()
                remember_selftest(key)
        except BaseException:
            self.shutdown()
            raise
        self._rest()
        atexit.register(self.shutdown)

    def start(self) -> None:
        """Start the process if it is not running."""
        with self._lock:
            self._cancel_idle()
            if self._process is None:
                self._process = SirilProcess(self.path, self.settings.work_path())
            if not self._process.alive():
                self._process.start()
                self._process.command(f"requires {capabilities.version_text(capabilities.MINIMUM_VERSION)}")
                if self.settings.threads:
                    self._process.command(f"setcpu {self.settings.threads}")

    def restart(self) -> bool:
        """After a crash: start a new process. False if Siril will not come back."""
        with self._lock:
            if self._process is not None:
                self._process.kill()
            try:
                self.start()
            except SirilError:
                logger.exception("Siril would not restart")
                return False
            return True

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_idle()
            if self._process is not None:
                self._process.close()

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    # -- running -------------------------------------------------------------------------------

    def run(self, commands: Iterable[str], on_line: Callable[[str], None] | None = None) -> None:
        """Run *commands* in order in the long-lived process, starting it if it has been shut down."""
        with self._lock:
            try:
                self.start()
                assert self._process is not None
                for command in commands:
                    self._process.command(command, on_line)
            finally:
                self._rest()

    def _rest(self) -> None:
        """Shut the process down after a while with nothing to do."""
        self._cancel_idle()
        self._idle = threading.Timer(IDLE_SHUTDOWN_S, self.shutdown)
        self._idle.daemon = True
        self._idle.start()

    def _cancel_idle(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None

    # -- jobs ----------------------------------------------------------------------------------

    def combine_master(self, request: MasterRequest, progress: Progress | None = None) -> MasterResult:
        return jobs.combine_master(self, request, progress)

    def finish(self, images: list, recipe: Any, wcs: dict, preview_path: str | None,
               progress: Progress | None = None) -> tuple[Any, list[str]]:
        from astrofiler.processing.siril import finish

        return finish.finish(self, images, recipe, wcs, preview_path, progress)

    def calibrate_colour(self, image: Any, wcs: dict) -> Any:
        from astrofiler.processing.siril import finish

        return finish.calibrate_colour(self, image, wcs)

    def combine_color(self, images: dict, kind: str, calibrate: Any = None, progress: Progress | None = None) -> Any:
        from astrofiler.processing.siril import finish

        return finish.combine_color(self, images, kind, calibrate, progress)

    def extract_haoiii(self, files: list[str], out_dir: Path, progress: Progress | None = None) -> tuple[list, list]:
        from astrofiler.processing.siril import finish

        return finish.extract_haoiii(self, files, out_dir, progress)

    def live_aligner(self) -> SirilAligner:
        """A live stack's own aligner, with its own process."""
        return SirilAligner(self.path, self.version, self.settings.work_path(), self.settings.threads)

    def stack(self, request: StackRequest, progress: Progress | None = None) -> StackResult:
        return jobs.stack(self, request, progress)

    def calibrate_light(self, request: CalibrationRequest,
                        progress: Callable[[str], None] | None = None) -> dict[str, Any]:
        from astrofiler.core.light_calibration import calibrate_light_frame

        return calibrate_light_frame(
            light_path=request.light_path, dark_master=request.dark_master, flat_master=request.flat_master,
            bias_master=request.bias_master, flat_dark_master=request.flat_dark_master,
            output_path=request.output_path, progress_callback=progress,
            calibrator=partial(jobs.calibrate, self), method=self.name)

    # -- self-test -----------------------------------------------------------------------------

    def _selftest(self) -> None:
        """Combine and calibrate small synthetic frames, by the same code as real jobs, and check the numbers."""
        import numpy as np
        from astropy.io import fits

        work = self.settings.work_path()
        work.mkdir(parents=True, exist_ok=True)
        folder = Path(tempfile.mkdtemp(prefix="selftest-", dir=work))
        try:
            y, x = np.mgrid[0:64, 0:64]
            ramp = (y + x).astype(np.float64)                      # so a flipped or shifted result shows
            files = []
            for index in range(3):
                files.append(str(folder / f"frame{index}.fits"))
                fits.PrimaryHDU((1500 + 10 * (index - 1) + ramp).astype(np.uint16)).writeto(files[-1])
            out = str(folder / "master.fits")
            self.combine_master(MasterRequest(files=files, output_path=out, kind="bias"))
            master = np.asarray(fits.getdata(out), dtype=np.float64)
            # Flat where Siril takes its normalisation from, the middle, is 1; only the edges differ.
            divisor = np.where(x < 8, 0.5, np.where(x >= 56, 2.0, 1.0))
            calibrated = jobs.calibrate(self, master, np.full(master.shape, 2000.0), divisor * 1000 + 100,
                                        np.full(master.shape, 100.0))
            for result, expected in ((master, 1500 + ramp), (calibrated, (ramp - 500) / divisor)):
                if result.shape != expected.shape or np.abs(result - expected).max() > 0.5:
                    raise SirilError("Siril failed its self-test: combining and calibrating test frames gave wrong values")
        except SirilCommandError as e:
            raise SirilError(f"Siril failed its self-test. {e}") from e
        except OSError as e:
            raise SirilError(f"Siril failed its self-test: {e}") from e
        finally:
            shutil.rmtree(folder, ignore_errors=True)
