# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The jobs Siril does: combining calibration frames into a master, light calibration, and
registering and combining a stack.

Siril only computes pixels. Frames are copied into a work folder as plain float FITS, and AstroFiler writes the result
with the same header cards as the internal engine, so which engine ran does not change the shape of a file.

Siril holds float data in the range 0 to 1: it clips a stack or a quotient to it, and takes a file with large values
to be in other units. So everything handed over is scaled into that range, by powers of two, which loses nothing.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrofiler.processing import capabilities
from astrofiler.processing.siril.process import SirilCommandError
from astrofiler.processing.types import (
    PHOTOMETRIC,
    MasterRequest,
    MasterResult,
    ProcessingError,
    Progress,
    StackRequest,
    StackResult,
)

if TYPE_CHECKING:
    from astrofiler.processing.siril.engine import SirilEngine

logger = logging.getLogger(__name__)

#: ADU that becomes 1.0 in the files Siril reads; holds 16-bit data.
FULL_SCALE = 65536.0
#: A flat, normalised to a median of 1, is staged at this so that its bright pixels stay below 1.
FLAT_SCALE = 1.0 / 8
#: Room in the quotient for a light divided by the darkest flat pixel allowed (0.1 of the median).
HEADROOM = 1.0 / 16

_PROGRESS = re.compile(r"progress:\s*([\d.]+)%")
_REJECTION = re.compile(r"Pixel rejection in channel.*?([\d.]+)% - ([\d.]+)%")


@contextmanager
def _staging(engine: SirilEngine, job: str, needed_bytes: int) -> Iterator[Path]:
    """A new folder in the work folder, removed afterwards; refuses a job the disk has no room for."""
    work = engine.settings.work_path()
    try:
        work.mkdir(parents=True, exist_ok=True)
        free = shutil.disk_usage(work).free
        if free < needed_bytes:
            raise SirilCommandError(f"The work folder {work} has {free / 1e9:.1f} GB free; this needs about "
                                    f"{needed_bytes / 1e9:.1f} GB")
        folder = Path(tempfile.mkdtemp(prefix=f"{job}-", dir=work))
        try:
            yield folder
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    except OSError as e:
        raise SirilCommandError(f"Could not use the work folder {work}: {e}") from e


def _write(path: Path, data: Any) -> None:
    import numpy as np
    from astropy.io import fits

    fits.PrimaryHDU(np.nan_to_num(data).astype(np.float32)).writeto(path)


def _commands(engine: SirilEngine, folder: Path, *commands: str, on_line: Any = None) -> None:
    engine.run([f'cd "{folder.as_posix()}"', "set32bits", "setext fit", "setcompress 0", *commands,
                f'cd "{engine.settings.work_path().as_posix()}"'], on_line)


def _result(folder: Path, name: str = "result") -> Any:
    import numpy as np
    from astropy.io import fits

    try:
        return np.array(fits.getdata(folder / f"{name}.fit"), dtype=np.float64)
    except OSError as e:
        raise SirilCommandError("Siril reported success but wrote no result") from e


def _correction_for(path: str, files: list[str], shape: tuple) -> Any:
    """The flat-dark or bias to subtract from every flat, or ``None``: a master is never half corrected."""
    from astrofiler.core.master_stacking import _read_fits_image

    try:
        correction = _read_fits_image(path)[0].astype("float32")
        if correction.shape == shape and all(_read_fits_image(f)[0].shape == shape for f in files):
            return correction
        logger.warning("The flats and %s differ in size; flats are left uncorrected", os.path.basename(path))
    except Exception:
        logger.warning("Could not apply %s; flats are left uncorrected", path, exc_info=True)
    return None


def combine_master(engine: SirilEngine, request: MasterRequest, progress: Progress | None = None) -> MasterResult:
    """Winsorized sigma clipping (3, 3) without normalisation; flats are first scaled to a median of 1."""
    import numpy as np
    from astropy.io import fits

    from astrofiler.core.master_stacking import (
        MasterStackingMixin,
        _read_fits_image,
        add_master_cards,
    )

    report = progress or (lambda _current, _total, _message: None)
    kind, flat = request.kind, request.kind == "flat"
    first = MasterStackingMixin._first_readable_frame(request.files)
    if first is None:
        logger.error("No valid input frames contained 2D image data")
        return MasterResult(False)
    header, shape, _ = first

    needed = math.prod(shape) * 4 * (len(request.files) + 4)
    with _staging(engine, "master", needed) as folder:
        correction = _correction_for(request.correction_path, request.files, shape) if request.correction_path else None
        covered = np.zeros(shape, dtype=bool)
        count = 0
        for index, path in enumerate(request.files):
            report(25 + 30 * index // len(request.files), 100, f"Preparing {kind} frames for Siril...")
            try:
                data = _read_fits_image(path)[0].astype(np.float32)
            except Exception as e:
                logger.warning("Skipping corrupted/unreadable file %s: %s", path, e)
                continue
            if data.shape != shape:
                logger.warning("Skipping file with different dimensions: %s", path)
                continue
            if correction is not None:
                data = data - correction
            covered |= np.isfinite(data)
            if flat:
                median = float(np.median(data))
                if not median > 0:
                    raise SirilCommandError(f"The flat {os.path.basename(path)} has no signal")
                data = data / median * FLAT_SCALE
            else:
                if float(np.nanmax(data)) >= FULL_SCALE:
                    raise SirilCommandError(f"{os.path.basename(path)} holds values above 65535, which Siril clips")
                data = data / FULL_SCALE
            count += 1
            _write(folder / f"frame_{count:05d}.fit", data)
        if not count:
            logger.error("No valid frames loaded")
            return MasterResult(False)
        if count == 1:                                   # Siril does not take one file as a sequence
            shutil.copyfile(folder / "frame_00001.fit", folder / "frame_00002.fit")

        rejected: list[float] = []
        furthest = 0.0

        def on_line(line: str) -> None:
            nonlocal furthest
            found = _REJECTION.search(line)
            if found:
                rejected.append(float(found[1]) + float(found[2]))
            step = _PROGRESS.search(line)
            if step:
                furthest = max(furthest, float(step[1]))      # Siril draws several bars; never go back
                report(55 + int(furthest / 4), 100, "Siril is combining the frames...")

        _commands(engine, folder, "stack frame rej w 3 3 -nonorm -out=result", on_line=on_line)
        master = _result(folder) * (1.0 / FLAT_SCALE if flat else FULL_SCALE)

    if master.shape != shape:
        raise SirilCommandError(f"Siril returned a {master.shape} image from {shape} frames")
    add_master_cards(header, kind, count, "Winsorized sigma clipping (sigma_low=3.0, sigma_high=3.0)",
                     rejected[-1] if rejected else 0.0, int(np.count_nonzero(~covered)))
    header.remove("BZERO", ignore_missing=True)
    header.remove("BSCALE", ignore_missing=True)
    fits.PrimaryHDU(data=master.astype(np.float32), header=header).writeto(request.output_path, overwrite=True)
    report(100, 100, "Master frame created successfully")
    return MasterResult(True, correction is not None)


def calibrate(engine: SirilEngine, light: Any, subtrahend: Any = None, flat: Any = None, pedestal: Any = None,
              kind: str = "dark") -> Any:
    """*light* calibrated by Siril's ``calibrate_single``, in ADU. *subtrahend* is the master *kind* (``dark`` or
    ``bias``). *flat* is the master flat, which Siril normalises itself; *pedestal* is the flat-dark or bias still
    to come off it, which Siril does first. Any of the last three may be ``None``."""
    import numpy as np

    if float(np.nanmax(light)) >= FULL_SCALE:
        raise SirilCommandError("The frame holds values above 65535, which Siril clips")
    scale = HEADROOM / FULL_SCALE                        # room for the quotient; negative values are kept

    with _staging(engine, "calibrate", light.size * 4 * 7) as folder:
        _write(folder / "light.fit", light * scale)
        commands, options = [], []
        if subtrahend is not None:
            _write(folder / "subtract.fit", subtrahend * scale)
            options.append(f"-{kind}=subtract")
        if flat is not None:
            brightest = max(float(np.nanmax(flat)), float(np.nanmax(pedestal)) if pedestal is not None else 0.0, 1.0)
            flat_scale = 2.0 ** -math.ceil(math.log2(brightest))
            _write(folder / "flat.fit", flat * flat_scale)
            name = "flat"
            if pedestal is not None:
                _write(folder / "pedestal.fit", pedestal * flat_scale)
                commands.append("calibrate_single flat -bias=pedestal -prefix=clean_")
                name = "clean_flat"
            options.append(f"-flat={name}")
        commands.append(" ".join(["calibrate_single light", *options, "-prefix=result_"]))
        _commands(engine, folder, *commands)
        result = _result(folder, "result_light")
    if result.shape != light.shape:
        raise SirilCommandError(f"Siril returned a {result.shape} image from a {light.shape} frame")
    return result / scale


_STACK_METHODS = {"percentile": "rej p 0.2 0.1", "winsorized": "rej w 3 3", "none": "rej n 0 0"}


def stack(engine: SirilEngine, request: StackRequest, progress: Progress | None = None) -> StackResult:
    """Register with Siril's star alignment and stack without normalisation (the frames are already matched). A
    frame Siril cannot align is left out."""
    import numpy as np

    from astrofiler.processing import stacking

    report = progress or (lambda _current, _total, _message: None)
    try:
        prepared = stacking.prepare(request)
        channels, height, width = prepared.shape
        needed = channels * height * width * 4 * 2 * (len(request.files) + 1)
        # Siril holds 0 to 1, so the brightest value any frame can reach becomes less than 1.
        full = 2.0 ** math.ceil(math.log2(max(prepared.ceiling + 1.0, FULL_SCALE)))
        with _staging(engine, "stack", needed) as folder:
            staged: list = []
            reference = 0
            for index, frame in enumerate(prepared.frames()):
                report(5 + 40 * index // len(request.files), 100,
                       f"Preparing frame {index + 1}/{len(request.files)} for Siril...")
                planes = frame.data / full                   # Siril wants a mono frame as a plane, not a cube
                _write(folder / f"light_{len(staged) + 1:05d}.fit", planes[0] if channels == 1 else planes)
                frame.data = None
                staged.append(frame)
                if frame.path == prepared.reference:
                    reference = len(staged)
            if len(staged) < 2 or not reference:
                raise ProcessingError("Fewer than two frames can be used, so there is nothing to stack")

            furthest, low, rejected = 0.0, 45, []

            def on_line(line: str) -> None:
                nonlocal furthest
                found = _REJECTION.search(line)
                if found:
                    rejected.append(float(found[1]) + float(found[2]))
                step = _PROGRESS.search(line)
                if step:
                    furthest = max(furthest, float(step[1]))
                    report(low + int(furthest / 4), 100, "Siril is stacking the frames...")

            # Siril's clamping of its interpolation raises star fluxes by about 1 %, so photometry goes without;
            # a deep stack keeps it, for the dark rings it prevents round stars.
            register = "register light -noclamp" if request.mode == PHOTOMETRIC else "register light"
            _commands(engine, folder, f"setref light {reference}", register, on_line=on_line)
            used = []
            for number, frame in enumerate(staged, start=1):
                if (folder / f"r_light_{number:05d}.fit").exists():
                    used.append(frame)
                else:
                    prepared.left_out.append((frame.path, "Siril could not align it to the reference (too few stars)"))
            if len(used) < 2:
                raise SirilCommandError("Siril could align fewer than two frames, so there is nothing to stack")

            rejection = stacking.rejection_for(request.mode, len(used))
            options = "-nonorm"
            if request.mode != PHOTOMETRIC and rejection != stacking.NONE:
                options += " " + capabilities.noise_weighting(engine.version)
            furthest, low = 0.0, 70
            _commands(engine, folder, f"stack r_light {_STACK_METHODS[rejection]} {options} -out=result",
                      on_line=on_line)
            combined = _result(folder)
        if combined.ndim == 2:
            combined = combined[None]
        if combined.shape != prepared.shape:
            raise SirilCommandError(f"Siril returned a {combined.shape} image from {prepared.shape} frames")
        covered = combined > 0                               # the pedestal keeps every real pixel above zero
        combined = np.where(covered, combined * full - prepared.pedestal, 0.0)
        result = stacking.write_stack(request, prepared, combined, used, rejection, rejected[-1] if rejected else 0.0)
    except OSError as e:
        raise SirilCommandError(f"Stacking with Siril failed: {e}") from e
    report(100, 100, "Stack created")
    return result
