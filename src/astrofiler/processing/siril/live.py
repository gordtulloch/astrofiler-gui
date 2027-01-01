# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Aligning live-stack frames with Siril (IMG-160).

AstroFiler keeps the running mean; Siril's ``register`` aligns each new frame onto the first. Siril's own
``livestack`` command is not used: on 1.4.6 its normalisation, which cannot be turned off, made stars up to half as
bright again whenever a frame was dithered by a fraction of a pixel.

The live stack has its own ``siril-cli``, so that it never waits for a Library job and no job waits for it.
"""

from __future__ import annotations

import logging
import math
import os
import shutil
import tempfile
import threading
from pathlib import Path
from typing import Any

from astrofiler.processing import capabilities
from astrofiler.processing.siril.process import (
    SirilCommandError,
    SirilError,
    SirilProcess,
)

logger = logging.getLogger(__name__)

#: Added to every pixel, in ADU: Siril takes 0 for "no data" and clips what is below it.
PEDESTAL = 4096.0
_FULL_SCALE = 65536.0


class SirilAligner:
    """One ``siril-cli`` that aligns frames onto a reference. Used by one stack at a time."""

    def __init__(self, executable: str, version: str, work_root: Path, threads: int = 0) -> None:
        self.version = version
        self._executable = executable
        self._work_root = Path(work_root)
        self._threads = threads
        self._process: SirilProcess | None = None
        self._folder: Path | None = None
        self._reference: Any = None          # the array the reference file was written from
        self._count = 0
        self._lock = threading.RLock()

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    def _start(self) -> None:
        if self._process is not None and self._process.alive():
            return
        self.close()
        self._work_root.mkdir(parents=True, exist_ok=True)
        self._folder = Path(tempfile.mkdtemp(prefix="live-", dir=self._work_root))
        self._process = SirilProcess(self._executable, self._folder)
        self._process.start()
        commands = [f"requires {capabilities.version_text(capabilities.MINIMUM_VERSION)}",
                    f'cd "{self._folder.as_posix()}"', "set32bits", "setext fit", "setcompress 0"]
        if self._threads:
            commands.append(f"setcpu {self._threads}")
        for command in commands:
            self._process.command(command)

    def restart(self) -> bool:
        """After a crash: a new process. False if Siril will not come back."""
        with self._lock:
            self.close()
            try:
                self._start()
            except (SirilError, OSError):
                logger.exception("Siril would not restart for the live stack")
                self.close()
                return False
            return True

    def close(self) -> None:
        with self._lock:
            if self._process is not None:
                self._process.close()
                self._process = None
            if self._folder is not None:
                shutil.rmtree(self._folder, ignore_errors=True)
                self._folder = None
            self._reference = None

    def align(self, reference: Any, frame: Any) -> tuple[Any, Any]:
        """``(registered, valid)``: *frame* moved onto *reference*, and the pixels that came from it. Arrays are
        2-D, or ``(height, width, 3)``. Raises :class:`SirilCommandError` when Siril cannot align the frame."""
        import numpy as np
        from astropy.io import fits

        with self._lock:
            self._start()
            assert self._process is not None and self._folder is not None
            folder = self._folder
            self._count += 1
            name = f"f{self._count}"
            try:
                if self._reference is not reference:
                    _write(folder / "reference.fit", reference)
                    self._reference = reference
                first, second = folder / f"{name}_00001.fit", folder / f"{name}_00002.fit"
                try:
                    os.link(folder / "reference.fit", first)        # spares writing the reference every time
                except OSError:
                    shutil.copyfile(folder / "reference.fit", first)
                scale = _write(second, frame)
                # -noclamp: clamping the interpolation raises star fluxes.
                self._process.command(f"register {name} -noclamp")
                try:
                    data = np.array(fits.getdata(folder / f"r_{name}_00002.fit"), dtype=np.float32)
                except OSError as e:
                    raise SirilCommandError("Siril could not align the frame") from e
            except OSError as e:
                raise SirilCommandError(f"Could not use the work folder {folder}: {e}") from e
            finally:
                for path in [*folder.glob(f"{name}_*"), *folder.glob(f"r_{name}_*")]:
                    path.unlink(missing_ok=True)
        if data.ndim == 3:
            data = np.moveaxis(data, 0, -1)
        if data.shape != frame.shape:
            raise SirilCommandError(f"Siril returned a {data.shape} image for a {frame.shape} frame")
        valid = data != 0
        if valid.ndim == 3:
            valid = valid.all(axis=2)
        mask = valid[..., None] if data.ndim == 3 else valid
        return np.where(mask, data * scale - PEDESTAL, 0).astype(np.float32), valid


def _write(path: Path, data: Any) -> float:
    """Write *data* as Siril wants it, and return the ADU that 1.0 in the file stands for."""
    import numpy as np
    from astropy.io import fits

    values = np.nan_to_num(np.asarray(data, dtype=np.float32))
    values = np.maximum(values + PEDESTAL, 1.0)
    peak = float(values.max())
    scale = max(_FULL_SCALE, 2.0 ** math.ceil(math.log2(peak))) if peak > 0 else _FULL_SCALE
    if values.ndim == 3:
        values = np.moveaxis(values, -1, 0)
    fits.PrimaryHDU((values / scale).astype(np.float32)).writeto(path)
    return scale
