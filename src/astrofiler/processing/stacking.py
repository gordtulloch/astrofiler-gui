# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""What every engine's stack shares (LIB-250), and the internal engine's own registration and combining. No Qt.

Frames are prepared the same way whichever engine stacks them: read from whatever HDU holds the image, debayered if
they are colour mosaics, brought to the reference frame's exposure and sky level, and lifted by a pedestal so that no
real pixel is zero (zero means "no data" to the combine). The engine then registers and combines, and the result is
written here, so both engines give files of the same shape.

Rejection in a deep stack depends on how many frames there are: percentile clipping for 3 to 5, winsorized sigma
clipping from 6, and none for 2. A photometric stack is a plain mean, which keeps flux linear.
"""

from __future__ import annotations

import datetime
import logging
import math
import os
import shutil
import tempfile
import warnings
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from astrofiler.compute import imap_cpu

from astrofiler.processing.types import (
    PHOTOMETRIC,
    ProcessingError,
    Progress,
    StackRequest,
    StackResult,
)

logger = logging.getLogger(__name__)

PERCENTILE, WINSORIZED, NONE = "percentile", "winsorized", "none"
PERCENTILE_LOW, PERCENTILE_HIGH = 0.2, 0.1
SIGMA = 3.0
WINSORIZED_FROM = 6

#: The least a sky pixel reads once the pedestal is added, and the pedestal in units of the reference's noise, which
#: makes the percentile limits (a fraction of the level) come to several sigma.
MINIMUM_LEVEL = 500.0
PEDESTAL_SIGMAS = 40.0

_STRIP_BYTES = 192 * 1024 * 1024


def rejection_for(mode: str, frames: int) -> str:
    if mode == PHOTOMETRIC or frames < 3:
        return NONE
    return PERCENTILE if frames < WINSORIZED_FROM else WINSORIZED


def describe_method(mode: str, rejection: str) -> str:
    if mode == PHOTOMETRIC:
        return "Registered mean (no clipping)"
    return {PERCENTILE: f"Percentile clipping ({PERCENTILE_LOW}, {PERCENTILE_HIGH}), noise weighted",
            WINSORIZED: f"Winsorized sigma clipping ({SIGMA}, {SIGMA}), noise weighted",
            NONE: "Registered mean"}[rejection]


def read_image(path: str) -> tuple[Any, Any]:
    """``(data, header)`` of the first HDU holding an image: a plane, or three colour planes."""
    import numpy as np
    from astropy.io import fits

    with fits.open(path) as hdul:
        primary = hdul[0].header.copy()
        for hdu in hdul:
            data = getattr(hdu, "data", None)
            if data is None:
                continue
            data = np.asarray(data)
            if data.ndim == 3 and data.shape[0] == 1:
                data = data[0]
            if data.ndim == 2 or (data.ndim == 3 and data.shape[0] == 3):
                return data.astype(np.float32), hdu.header.copy() if hdu.header is not None else primary
    raise ValueError("No image data found in any HDU")


def _planes(data: Any, header: Any, green_only: bool) -> tuple[Any, bool]:
    """*data* as ``(channels, height, width)``, and whether it was debayered."""
    from astrofiler.debayer import debayer, pattern_from_cfa

    if data.ndim == 2:
        pattern = pattern_from_cfa(str(header.get("BAYERPAT", "")).strip(), int(header.get("XBAYROFF", 0) or 0),
                                   int(header.get("YBAYROFF", 0) or 0))
        if pattern is None:
            return data[None], False
        data = debayer(data, pattern).transpose(2, 0, 1)
        debayered = True
    else:
        debayered = False
    return (data[1:2] if green_only else data), debayered


def _exposure(header: Any) -> float:
    for key in ("EXPTIME", "EXPOSURE"):
        try:
            value = float(header.get(key))
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    return 0.0


def _sky_and_noise(plane: Any) -> tuple[float, float]:
    import numpy as np

    sample = plane[::4, ::4] if plane.size > 100_000 else plane
    sample = sample[np.isfinite(sample)]
    if not sample.size:
        return 0.0, 0.0
    sky = float(np.median(sample))
    return sky, float(1.4826 * np.median(np.abs(sample - sky)))


@dataclass
class Frame:
    """One frame ready to register: ``data`` is ``(channels, height, width)``, matched and with the pedestal."""

    path: str
    data: Any
    header: Any
    exposure: float
    noise: float


@dataclass
class Prepared:
    """What preparing the frames of a request learnt about them."""

    reference: str
    header: Any                      # of the reference frame, whose geometry the result has
    shape: tuple
    exposure: float
    pedestal: float
    ceiling: float                   # no prepared value is above this
    debayered: bool
    _sky: list = field(default_factory=list)
    _request: StackRequest | None = None
    left_out: list = field(default_factory=list)

    def frames(self) -> Iterator[Frame]:
        """The frames one at a time; the reference is among them. What cannot be used is added to ``left_out``."""
        import numpy as np

        assert self._request is not None
        for path in self._request.files:
            try:
                data, header = read_image(path)
                data, _ = _planes(data, header, self._request.green_only)
            except Exception as e:
                logger.warning("Leaving out %s: %s", path, e)
                self.left_out.append((path, "it could not be read"))
                continue
            if data.shape != self.shape:
                self.left_out.append((path, "its size or colour layout differs from the reference's"))
                continue
            exposure = _exposure(header)
            scale = self.exposure / exposure if exposure and self.exposure else 1.0
            data = np.array(data, dtype=np.float32) * scale
            noise = 0.0
            for channel, sky in enumerate(self._sky):
                level, spread = _sky_and_noise(data[channel])
                data[channel] += sky - level + self.pedestal
                noise = noise or spread
            yield Frame(path, data, header, exposure, noise)


def prepare(request: StackRequest) -> Prepared:
    """Read the reference and work out how the others are matched to it."""
    from astropy.io import fits

    candidates = list(request.files)
    if request.reference_path in candidates:
        candidates.insert(0, request.reference_path)
    for reference in candidates:
        try:
            data, header = read_image(reference)
            break
        except Exception as e:
            logger.warning("Cannot use %s as the reference: %s", reference, e)
    else:
        raise ProcessingError("None of the frames could be read")
    data, debayered = _planes(data, header, request.green_only)

    exposure = _exposure(header)
    longest_scale = 1.0
    for path in request.files:
        try:
            with fits.open(path) as hdul:
                other = next((t for t in (_exposure(h.header) for h in hdul) if t), 0.0)
        except Exception:
            logger.debug("Could not read the exposure of %s", path, exc_info=True)
            continue
        if other and exposure:
            longest_scale = max(longest_scale, exposure / other)

    levels = [_sky_and_noise(plane) for plane in data]
    pedestal = max(0.0, *(max(MINIMUM_LEVEL, PEDESTAL_SIGMAS * noise) - sky for sky, noise in levels))
    return Prepared(reference=reference, header=header, shape=data.shape, exposure=exposure, pedestal=pedestal,
                    ceiling=65535.0 * longest_scale + pedestal, debayered=debayered,
                    _sky=[sky for sky, _ in levels], _request=request)


def check_space(folder: str | os.PathLike, needed_bytes: int) -> None:
    free = shutil.disk_usage(folder).free
    if free < needed_bytes:
        raise ProcessingError(f"{folder} has {free / 1e9:.1f} GB free; stacking these frames needs about "
                              f"{needed_bytes / 1e9:.1f} GB")


def write_stack(request: StackRequest, prepared: Prepared, combined: Any, used: list[Frame], rejection: str,
                rejected_percent: float) -> StackResult:
    """Write *combined* (``(channels, height, width)``, pedestal already removed) as the stack."""
    import numpy as np
    from astropy.io import fits

    header = prepared.header.copy()
    dropped = ["BZERO", "BSCALE"]
    if prepared.debayered:
        dropped += ["BAYERPAT", "XBAYROFF", "YBAYROFF"]
    for key in dropped:
        header.remove(key, ignore_missing=True)
    total = sum(f.exposure for f in used)
    header["NFILES"] = len(used)
    header["NCOMBINE"] = (len(used), "Frames combined")
    header["STACKCNT"] = (len(used), "Frames combined")
    if prepared.exposure:
        header["EXPTIME"] = (prepared.exposure, "[s] Exposure the pixel values correspond to")
        header["LIVETIME"] = (total, "[s] Total exposure in the stack")
    times = []
    for frame in used:
        try:
            times.append(datetime.datetime.fromisoformat(str(frame.header.get("DATE-OBS", "")).rstrip("Z")))
        except ValueError:
            break
    if times and len(times) == len(used):
        mean = times[0] + sum((t - times[0] for t in times), datetime.timedelta()) / len(times)
        header["DATE-AVG"] = (mean.isoformat(timespec="milliseconds"), "Mean DATE-OBS of the stacked frames")
    header["METHOD"] = describe_method(request.mode, rejection)
    header["REJECTED"] = f"{rejected_percent:.3f}%"
    header["REFPATH"] = os.path.basename(prepared.reference)[:68]
    header["CREATOR"] = "AstroFiler Stacking"
    header["HISTORY"] = f"Stack of {len(used)} frames"

    data = np.asarray(combined, dtype=np.float32)
    fits.PrimaryHDU(data=data[0] if data.shape[0] == 1 else data, header=header).writeto(request.output_path,
                                                                                        overwrite=True)
    if request.thumbnail_id:
        from astrofiler.core.master_manager import get_master_manager

        get_master_manager()._write_light_session_thumbnail(request.output_path, str(request.thumbnail_id))
    return StackResult(True, len(used), list(prepared.left_out))


# -- the internal engine -------------------------------------------------------------------------------------------

def register_frame(frame_path: str, reference_path: str, out_path: str, header_text: str,
                   reference_header_text: str) -> str | None:
    """Align the frame saved at *frame_path* to the reference and save it, NaN where it does not reach. Returns why
    it could not be aligned, or ``None``. Module level so it can run in the CPU worker pool."""
    import astroalign as aa  # type: ignore
    import numpy as np
    from astropy.io import fits

    from astrofiler.core.master_stacking import _wcs_reproject

    data = np.load(frame_path)
    reference = np.load(reference_path)
    match = min(1, data.shape[0] - 1)                      # green for colour, the only plane otherwise
    try:
        transform, _ = aa.find_transform(data[match], reference[match])
        aligned = np.empty_like(data)
        for channel in range(data.shape[0]):
            plane, footprint = aa.apply_transform(transform, data[channel], reference[channel], fill_value=np.nan)
            aligned[channel] = plane
            aligned[channel][footprint] = np.nan
    except Exception as e:
        source, target = fits.Header.fromstring(header_text), fits.Header.fromstring(reference_header_text)
        planes = [_wcs_reproject(data[c], source, reference[c], target) for c in range(data.shape[0])]
        if any(plane is None for plane in planes):
            logger.debug("Could not register %s", frame_path, exc_info=True)
            return f"it could not be aligned to the reference ({type(e).__name__})"
        aligned = np.stack(planes)
    np.save(out_path, aligned)
    return None


def _winsorized_keep(cube: Any) -> Any:
    """Which values of ``cube`` (frames first) are within 3 sigma of the median, sigma taken from a winsorized copy."""
    import numpy as np

    centre = np.nanmedian(cube, axis=0)
    spread = np.nanstd(cube, axis=0)
    for _ in range(5):
        clipped = np.clip(cube, centre - 1.5 * spread, centre + 1.5 * spread)
        new = 1.134 * np.nanstd(clipped, axis=0)
        centre = np.nanmedian(clipped, axis=0)
        settled = np.all(np.abs(new - spread) <= 0.0005 * np.maximum(spread, 1e-6))
        spread = new
        if settled:
            break
    return np.abs(cube - centre) <= SIGMA * spread


def combine(paths: list[str], weights: list[float], rejection: str, report: Progress) -> tuple[Any, float]:
    """The weighted mean of the registered frames at *paths*, strip by strip, and the percentage rejected. A pixel no
    frame covers comes back NaN."""
    import numpy as np

    frames = [np.load(p, mmap_mode="r") for p in paths]
    channels, height, width = frames[0].shape
    rows = max(1, _STRIP_BYTES // (len(frames) * channels * width * 4))
    weight = np.asarray(weights, dtype=np.float32)[:, None, None, None]
    result = np.empty((channels, height, width), dtype=np.float32)
    rejected = total = 0
    for top in range(0, height, rows):
        cube = np.stack([np.asarray(f[:, top:top + rows]) for f in frames])
        keep = np.isfinite(cube)
        covered = int(keep.sum())
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)          # pixels no frame covers
            if rejection == WINSORIZED:
                keep &= _winsorized_keep(cube)
            elif rejection == PERCENTILE:
                centre = np.nanmedian(cube, axis=0)
                keep &= (centre - cube <= PERCENTILE_LOW * centre) & (cube - centre <= PERCENTILE_HIGH * centre)
        rejected += covered - int(keep.sum())
        total += covered
        summed = np.where(keep, cube, 0.0) * weight
        with np.errstate(invalid="ignore", divide="ignore"):
            result[:, top:top + rows] = summed.sum(axis=0) / (keep * weight).sum(axis=0)
        report(70 + int(25 * min(top + rows, height) / height), 100, "Combining the frames...")
    return result, 100.0 * rejected / total if total else 0.0


def stack_internal(request: StackRequest, progress: Progress | None = None) -> StackResult:
    """Register with astroalign (WCS as a fallback) and combine. A frame that cannot be aligned is left out."""
    import numpy as np

    report = progress or (lambda _current, _total, _message: None)
    prepared = prepare(request)
    work = tempfile.mkdtemp(prefix="registration-", dir=os.path.dirname(os.path.abspath(request.output_path)))
    try:
        check_space(work, math.prod(prepared.shape) * 4 * 2 * len(request.files))
        staged: list[tuple[Frame, str]] = []
        for index, frame in enumerate(prepared.frames()):
            report(5 + 40 * index // len(request.files), 100, f"Preparing frame {index + 1}/{len(request.files)}...")
            path = os.path.join(work, f"frame{index}.npy")
            np.save(path, frame.data)
            frame.data = None
            staged.append((frame, path))
        reference = next((path for frame, path in staged if frame.path == prepared.reference), None)
        if reference is None:
            raise ProcessingError("The reference frame could not be used")

        reference_header = prepared.header.tostring()
        jobs = [(path, reference, path[:-4] + "-aligned.npy", frame.header.tostring(), reference_header)
                for frame, path in staged if path != reference]
        errors = dict(zip((job[0] for job in jobs), imap_cpu(register_frame, jobs), strict=True))

        used: list[Frame] = []
        aligned: list[str] = []
        for number, (frame, path) in enumerate(staged, start=1):
            report(45 + 25 * number // len(staged), 100, f"Stacking {number}/{len(staged)} frames...")
            if path == reference:
                aligned.append(path)
            elif errors[path] is None:
                aligned.append(path[:-4] + "-aligned.npy")
            else:
                prepared.left_out.append((frame.path, errors[path]))
                continue
            used.append(frame)
        if len(used) < 2:
            raise ProcessingError("Fewer than two frames could be aligned, so there is nothing to stack")

        rejection = rejection_for(request.mode, len(used))
        weights = [1.0 if request.mode == PHOTOMETRIC or not f.noise else 1.0 / f.noise ** 2 for f in used]
        combined, rejected = combine(aligned, weights, rejection, report)
        combined = np.where(np.isfinite(combined), combined - prepared.pedestal, 0.0)
        result = write_stack(request, prepared, combined, used, rejection, rejected)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    report(100, 100, "Stack created")
    return result
