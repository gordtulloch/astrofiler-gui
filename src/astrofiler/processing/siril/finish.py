# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Finishing a stack with Siril (PROC-140), and dual-band extraction from colour frames."""

from __future__ import annotations

import logging
import math
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrofiler.processing.siril import jobs
from astrofiler.processing.siril.process import SirilCommandError

if TYPE_CHECKING:
    from astrofiler.processing.siril.engine import SirilEngine

logger = logging.getLogger(__name__)

_CATALOGUE_KEY = "catalogue_"


def user_catalogues() -> list[str]:
    """``set`` commands giving our Siril the local star catalogues the user set up in theirs. Their settings file is
    only read."""
    home = Path.home()
    if sys.platform == "win32":
        folder = Path(os.environ.get("LOCALAPPDATA", "")) / "siril"
    elif sys.platform == "darwin":
        folder = home / "Library" / "Application Support" / "org.siril.Siril" / "siril"
    else:
        folder = home / ".config" / "siril"
    commands: list[str] = []
    for config in sorted(folder.glob("config*.ini"))[-1:]:
        for line in config.read_text(encoding="utf-8", errors="replace").splitlines():
            key, separator, value = line.partition("=")
            path = Path(os.path.expanduser(value.strip()))
            if separator and key.startswith(_CATALOGUE_KEY) and value.strip() and path.exists():
                commands.append(f'set "core.{key.strip()}={path.as_posix()}"')
    return commands


def _scale_for(peak: float) -> float:
    return max(jobs.FULL_SCALE, 2.0 ** math.ceil(math.log2(peak))) if peak > 0 else jobs.FULL_SCALE


def _colour_calibrate(engine: SirilEngine, run: Any) -> tuple[bool, str]:
    """Photometric colour calibration of ``image.fit`` in the work folder: ``(True, "")``, or why not. Siril 1.4's
    spectrophotometric method is tried first, then PCC."""
    catalogues = user_catalogues()
    reason = ""
    for method in (["spcc"] if "spcc" in engine.features else []) + ["pcc"]:
        try:
            run(*catalogues, "load image", method, "save image")
            return True, ""
        except SirilCommandError as e:
            reason = str(e)
            logger.warning("Siril %s failed: %s", method, e)
    return False, ("It needs a star catalogue, either installed for Siril or online. "
                   f"{reason}")


def calibrate_colour(engine: SirilEngine, image: Any, wcs: dict) -> Any:
    """*image* (``(3, H, W)``, plate solved as *wcs*) colour calibrated, in the same units. Raises
    :class:`SirilCommandError` if Siril cannot."""
    import numpy as np
    from astropy.io import fits

    scale = _scale_for(float(np.nanmax(image)))
    with jobs._staging(engine, "colour", image.nbytes * 8) as folder:
        hdu = fits.PrimaryHDU(np.clip(np.nan_to_num(image) / scale, 0.0, 1.0).astype(np.float32))
        hdu.header.update(wcs)
        hdu.writeto(folder / "image.fit")
        done, why = _colour_calibrate(engine, lambda *commands: jobs._commands(engine, folder, *commands))
        if not done:
            raise SirilCommandError(why)
        return np.array(fits.getdata(folder / "image.fit"), dtype=np.float32) * scale


def finish(engine: SirilEngine, images: list[Any], recipe: Any, wcs: dict, preview_path: str | None,
           progress: Any = None) -> tuple[Any, list[str]]:
    """``(finished, notes)``: apply *recipe* to *images* — one ``(C, H, W)`` array, or three mono ones in red, green,
    blue order. *wcs* is the header cards of the plate solution. The result is linear, ``(C, H, W)``, in the input's
    units; a step that could not be done is left out and named in *notes*."""
    import numpy as np
    from astropy.io import fits

    notes: list[str] = []
    scale = _scale_for(max(float(np.nanmax(image)) for image in images))
    size = sum(image.nbytes for image in images)
    with jobs._staging(engine, "finish", size * 8) as folder:

        def run(*commands: str) -> None:
            jobs._commands(engine, folder, *commands)

        def step(number: int, label: str) -> None:
            if progress:
                progress(number, 100, label)

        def write(name: str, image: Any, cards: dict) -> None:
            data = np.clip(np.nan_to_num(image) / scale, 0.0, 1.0).astype(np.float32)
            hdu = fits.PrimaryHDU(data[0] if data.shape[0] == 1 else data)
            for key, value in cards.items():
                hdu.header[key] = value
            hdu.writeto(folder / name)

        if len(images) == 3:
            step(5, "Combining the filters...")
            for index, image in enumerate(images, start=1):
                write(f"channel_{index:05d}.fit", image, {})
            run("setref channel 1", "register channel -noclamp")
            aligned = [folder / f"r_channel_{index:05d}.fit" for index in range(1, 4)]
            if not all(path.exists() for path in aligned):
                raise SirilCommandError("Siril could not line up the three filter stacks")
            run("rgbcomp r_channel_00001 r_channel_00002 r_channel_00003 -out=image")
            combined = folder / "image.fit"
            if wcs:
                with fits.open(combined, mode="update") as hdul:
                    hdul[0].header.update(wcs)
            channels = 3
        else:
            write("image.fit", images[0], wcs)
            channels = images[0].shape[0]

        if recipe.background:
            step(30, "Removing the background...")
            run("load image", "subsky 1", "save image")

        calibrated = False
        if recipe.colour:
            if channels != 3:
                notes.append("Colour calibration was left out: this is not a colour image.")
            elif not wcs:
                notes.append("Colour calibration was left out: the image could not be plate solved.")
            else:
                step(50, "Calibrating colour...")
                calibrated, why = _colour_calibrate(engine, run)
                if not calibrated:
                    notes.append(f"Colour calibration was left out. {why}")

        if recipe.denoise:
            step(70, "Removing noise...")
            run("load image", "denoise", "save image")

        finished = np.array(fits.getdata(folder / "image.fit"), dtype=np.float32) * scale
        if finished.ndim == 2:
            finished = finished[None]
        if recipe.preview and preview_path:
            step(90, "Making the preview...")
            linked = " -linked" if calibrated else ""      # unlinked would undo the colour calibration
            run("load image", f"autostretch{linked}", "savejpg preview 92")
            shutil.copyfile(folder / "preview.jpg", preview_path)
    return finished, notes


def combine_color(engine: SirilEngine, images: dict[str, Any], kind: str, calibrate: Any = None,
                  progress: Any = None) -> Any:
    """``(3, H, W)`` color from mono stacks keyed by channel (``R G B L`` or ``S H O``), in their units (LIB-310).
    Siril lines them up, takes the sky gradient off each and combines them; *calibrate* (``rgb -> rgb``) is applied
    to the red, green and blue before the luminance goes on."""
    import numpy as np
    from astropy.io import fits

    order = ("R", "G", "B", "L") if kind == "LRGB" else ("S", "H", "O")
    scale = _scale_for(max(float(np.nanmax(images[c])) for c in order))
    with jobs._staging(engine, "color", sum(images[c].nbytes for c in order) * 10) as folder:

        def run(*commands: str) -> None:
            jobs._commands(engine, folder, *commands)

        def step(number: int, label: str) -> None:
            if progress:
                progress(number, 100, label)

        def write(name: str, data: Any) -> None:
            data = np.clip(np.nan_to_num(data) / scale, 0.0, 1.0).astype(np.float32)
            fits.PrimaryHDU(data).writeto(folder / name, overwrite=True)

        step(5, "Lining up the filters...")
        for number, channel in enumerate(order, start=1):
            write(f"channel_{number:05d}.fit", np.squeeze(images[channel]))
        run("setref channel 1", "register channel -noclamp")
        numbers = range(1, len(order) + 1)
        if not all((folder / f"r_channel_{number:05d}.fit").exists() for number in numbers):
            raise SirilCommandError("Siril could not line up the filter stacks")

        # Where a filter's frame does not reach after alignment there is no color to show.
        covered = np.logical_and.reduce([fits.getdata(folder / f"r_channel_{number:05d}.fit") > 0 for number in numbers])

        step(35, "Removing the background...")
        for number in numbers:
            run(f"load r_channel_{number:05d}", "subsky 1", f"save flat_{number}")

        step(60, "Combining the filters...")
        run("rgbcomp flat_1 flat_2 flat_3 -out=rgb")
        result = "rgb"
        if calibrate is not None:
            step(70, "Calibrating colour...")
            calibrated = calibrate(np.array(fits.getdata(folder / "rgb.fit"), dtype=np.float32) * scale)
            if calibrated is not None:
                write("rgb.fit", calibrated)
        if kind == "LRGB":
            step(85, "Adding the luminance...")
            run("rgbcomp -lum=flat_4 rgb -out=lrgb")
            result = "lrgb"
        return np.array(fits.getdata(folder / f"{result}.fit"), dtype=np.float32) * covered * scale


def extract_haoiii(engine: SirilEngine, files: list[str], out_dir: Path, progress: Any = None) -> tuple[list, list]:
    """``(Ha files, OIII files)``: split each calibrated colour frame taken through a dual-band filter. Both sets are
    at the OIII size, Ha being enlarged."""
    import numpy as np
    from astropy.io import fits

    from astrofiler.processing import stacking

    ha, oiii = [], []
    out_dir.mkdir(parents=True, exist_ok=True)
    with jobs._staging(engine, "dualband", os.path.getsize(files[0]) * 16) as folder:
        for index, path in enumerate(files, start=1):
            if progress:
                progress(int(100 * (index - 1) / len(files)), 100, "Extracting Ha and OIII...")
            data, header = stacking.read_image(path)
            data = np.asarray(data, dtype=np.float32)
            if data.ndim == 3 and data.shape[0] == 1:
                data = data[0]
            pattern = str(header.get("BAYERPAT", "")).strip()
            if data.ndim != 2 or not pattern:
                raise SirilCommandError(f"{os.path.basename(path)} is not a colour camera's raw frame")
            scale = _scale_for(float(np.nanmax(data)))
            hdu = fits.PrimaryHDU(np.clip(data / scale, 0.0, 1.0).astype(np.float32))
            hdu.header["BAYERPAT"] = pattern
            for key in ("XBAYROFF", "YBAYROFF", "ROWORDER"):
                if key in header:
                    hdu.header[key] = header[key]
            hdu.writeto(folder / "cfa.fit", overwrite=True)
            jobs._commands(engine, folder, "load cfa", "extract_HaOIII -resample=ha")
            for prefix, collected in (("Ha", ha), ("OIII", oiii)):
                made = sorted(folder.glob(f"{prefix}_*.fit"))
                if not made:
                    raise SirilCommandError(f"Siril made no {prefix} image from {os.path.basename(path)}")
                plane = np.array(fits.getdata(made[0]), dtype=np.float32) * scale
                made[0].unlink()
                cards = header.copy()
                for key in ("BAYERPAT", "XBAYROFF", "YBAYROFF", "BZERO", "BSCALE"):
                    cards.remove(key, ignore_missing=True)
                cards["FILTER"] = prefix
                target = out_dir / f"{prefix}_{index:05d}.fits"
                fits.PrimaryHDU(plane, cards).writeto(target, overwrite=True)
                collected.append(str(target))
    return ha, oiii
