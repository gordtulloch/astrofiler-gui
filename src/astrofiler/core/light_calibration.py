#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""
Light Frame Calibration Module for AstroFiler

Applies master calibration frames to light frames (LIB-060). One implementation serves the Sessions screen and the
command line.

    Calibrated = (Light - Dark) / (Flat / median(Flat))

A dark master holds the bias as well as the thermal signal, so the bias is subtracted only when there is no dark,
never both. A flat that was not calibrated before stacking (no ``FLATCORR``) first has its flat-dark, or else the
bias, subtracted. The output is float32 ADU and keeps negative values: nothing is shifted or clipped.

``calibrate_light_frame`` is called through ``astrofiler.processing`` only; the rest of this module chooses masters and
keeps the catalog, whichever engine does the arithmetic.
"""

import hashlib
import logging
import os
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

import numpy as np
from astropy.io import fits

from astrofiler.core.turn_lock import TurnLock
from astrofiler.processing.types import EngineError, ProcessingJobFailed

from ..models import fitsFile as FitsFileModel
from ..models import fitsSession as FitsSessionModel
from ..models.masters import Masters
from ..models.source_file import CALIBRATED_FROM, CALIBRATED_WITH
from . import archive, galuid, lineage
from .compress_files import get_fits_compressor
from .utils import (
    fits_image_data as _fits_image_data,
)
from .utils import (
    is_calibrated,
    normalize_file_path,
)

logger = logging.getLogger(__name__)

def calibrate_light_frame(light_path: str, dark_master: str | None = None,
                         flat_master: str | None = None, bias_master: str | None = None,
                         flat_dark_master: str | None = None,
                         output_path: str | None = None, progress_callback: Callable | None = None,
                         calibrator: Callable | None = None, method: str = "Numpy") -> dict:
    """
    Calibrate a single light frame using master calibration frames.

    Returns ``{"success": True, "output_path": ..., ...}`` or ``{"error": reason}``. A master that cannot be applied
    (a different size, say) is left out and not recorded in the header; if none can be applied it is an error.

    ``calibrator(light, subtrahend, flat, flat_pedestal, kind=...)`` does the whole calibration instead, so a
    processing engine (Siril) can do it; choosing the masters and writing the file stay here.
    """
    report = progress_callback or (lambda _message: None)
    try:
        report(f"Starting calibration of {os.path.basename(light_path)}")

        # Validate input file
        if not os.path.exists(light_path):
            return {"error": f"Light frame file not found: {light_path}"}

        # Load light frame with proper data type preservation
        report("Loading light frame...")

        with fits.open(light_path) as hdul:
            # The image may not be in the primary HDU (multi-extension files, and AstroFiler's own
            # tile-compressed files whose primary HDU is empty).
            original_data, image_header = _fits_image_data(hdul)
            if original_data is None:
                return {"error": "No image data found in light frame"}
            light_header = image_header.copy()

            # Convert to float64 for precision during calibration
            light_data = original_data.astype(np.float64)

        if light_data.size == 0:
            return {"error": "No image data found in light frame"}

        subtrahend = divisor = None
        calibration_steps: list[str] = []
        used: dict[str, str | None] = {"bias": None, "dark": None, "flat": None, "flat_dark": None}

        def attempt(what: str, apply):
            report(f"Applying {what} correction...")
            try:
                return apply()
            except Exception as e:
                logger.exception("Failed to apply %s correction", what)
                report(f"Warning: Failed to apply {what} correction: {e}")
                return None

        # STEP 1: the dark, which holds the bias too; only without a dark, the bias.
        for kind, path, label in (("dark", dark_master, "DARK"), ("bias", bias_master, "BIAS")):
            if path and os.path.exists(path):
                master = attempt(kind, partial(_read_subtrahend, light_data.shape, path, label, calibration_steps))
                if master is not None:
                    subtrahend, used[kind] = master, path
                    break

        # STEP 2: flat-field correction. AstroFiler's own arithmetic divides by the flat normalised to its full-frame
        # median; a *calibrator* is given the flat as it is and normalises it itself.
        flat = flat_pedestal = None
        if flat_master and os.path.exists(flat_master):
            if calibrator is None:
                found = attempt("flat", partial(_flat_divisor, light_data.shape, flat_master, calibration_steps,
                                                flat_dark_master, bias_master))
                if found is not None:
                    divisor, pedestal = found
            else:
                found = attempt("flat", partial(_flat_parts, light_data.shape, flat_master, flat_dark_master,
                                                bias_master))
                if found is not None:
                    flat, correction, pedestal = found
                    flat_pedestal = correction
                    note = f", {pedestal[0].replace('_', '-')} subtracted" if pedestal else ""
                    calibration_steps.append(f"FLAT: {os.path.basename(flat_master)} (normalised by {method}{note})")
            if found is not None:
                used["flat"] = flat_master
                if pedestal:
                    used[pedestal[0]] = pedestal[1]

        if not calibration_steps:
            return {"error": "None of the calibration masters could be applied to this frame"}

        if calibrator is None:
            calibrated_data = _numpy_arithmetic(light_data, subtrahend, divisor)
        else:
            calibrated_data = calibrator(light_data, subtrahend, flat, flat_pedestal,
                                         kind="bias" if used["bias"] and subtrahend is not None else "dark")

        if not output_path:
            base_dir = os.path.dirname(light_path)
            base_name = os.path.basename(light_path)
            output_path = os.path.join(base_dir, f"cal_{base_name}")

        report("Updating FITS header...")

        _update_calibrated_frame_header(
            light_header,
            calibration_steps,
            used["bias"],
            used["dark"],
            used["flat"],
            used["flat_dark"],
            calibrated_data,
            light_path
        )
        light_header['CALMETOD'] = method

        report("Saving calibrated frame...")

        stats = _write_calibrated_frame(calibrated_data, light_header, output_path)

        report(f"Calibration complete: {os.path.basename(output_path)}")

        return {
            "success": True,
            "output_path": output_path,
            "input_path": light_path,
            "calibration_steps": calibration_steps,
            "method": method,
            "noise_level": stats["std"],
            "mean_level": stats["mean"],
            "dynamic_range": stats["range"],
            "data_min": stats["min"],
            "data_max": stats["max"]
        }

    except EngineError:
        raise                        # the processing service applies its fallback rules
    except Exception as e:
        logger.exception("Failed to calibrate light frame")
        return {"error": f"Failed to calibrate light frame: {e!s}"}


def _read_master_array(path: str) -> tuple[np.ndarray, fits.Header]:
    """Image data (as float64) and header of a master calibration frame."""
    with fits.open(path) as hdul:
        data, header = _fits_image_data(hdul)
        if data is None:
            raise ValueError(f"No image data found in {os.path.basename(path)}")
        return data.astype(np.float64), header.copy()


def _numpy_arithmetic(light: np.ndarray, subtrahend: np.ndarray | None, divisor: np.ndarray | None) -> np.ndarray:
    data = light if subtrahend is None else light - subtrahend
    return data if divisor is None else data / divisor


def _read_subtrahend(shape: tuple, path: str, label: str, steps: list[str]) -> np.ndarray:
    """The master at *path*, to be subtracted from a light of *shape*, recording it in *steps*."""
    master, _ = _read_master_array(path)
    if master.shape != shape:
        raise ValueError(f"{label.title()} frame shape {master.shape} doesn't match light frame {shape}")
    steps.append(f"{label}: {os.path.basename(path)}")
    return master


# Normalised flat pixels below this are clamped, so a dead/vignetted pixel cannot blow the light up.
_FLAT_CLAMP_THRESHOLD = 0.1


def _flat_pedestal(flat: np.ndarray, flat_dark_master: str | None, bias_master: str | None) -> tuple | None:
    """``(kind, path, data)`` of what to take off an uncalibrated flat: the flat-dark, else the bias."""
    for kind, path in (("flat_dark", flat_dark_master), ("bias", bias_master)):
        if not (path and os.path.exists(path)):
            continue
        try:
            data, _ = _read_master_array(path)
        except Exception:
            logger.warning("Could not read %s", path, exc_info=True)
            continue
        if data.shape == flat.shape:
            # A flat no brighter than the correction cannot contain it: it arrived already calibrated,
            # usually normalised to about 1, without the FLATCORR mark AstroFiler's own masters carry.
            if np.median(flat) <= np.median(data):
                logger.info("The flat is already calibrated, so %s is not subtracted from it", os.path.basename(path))
                return None
            return kind, path, data
        logger.warning("%s is %s but the flat is %s; not subtracted from the flat", path, data.shape, flat.shape)
    return None


def _flat_parts(shape: tuple, flat_master: str, flat_dark_master: str | None,
                bias_master: str | None) -> tuple[np.ndarray, np.ndarray | None, tuple[str, str] | None]:
    """The master flat for a light of *shape*, the flat-dark or bias still to be taken off it (or ``None``), and the
    ``(kind, path)`` of that master."""
    flat_data, flat_header = _read_master_array(flat_master)
    if flat_data.shape != shape:
        raise ValueError(f"Flat frame shape {flat_data.shape} doesn't match light frame {shape}")

    correction = used = None
    # A master with FLATCORR was made from flats already less their flat-dark or bias.
    if not flat_header.get("FLATCORR"):
        found = _flat_pedestal(flat_data, flat_dark_master, bias_master)
        if found:
            kind, path, correction = found
            used = (kind, path)
    if np.median(flat_data if correction is None else flat_data - correction) <= 0:
        raise ValueError("Flat frame median is zero or negative")
    return flat_data, correction, used


def _flat_divisor(shape: tuple, flat_master: str, steps: list[str], flat_dark_master: str | None,
                  bias_master: str | None) -> tuple[np.ndarray, tuple[str, str] | None]:
    """The flat normalised by its full-frame median, to divide a light of *shape* by, and the ``(kind, path)`` of
    the master that had to be subtracted from the flat first, if any."""
    flat_data, correction, pedestal = _flat_parts(shape, flat_master, flat_dark_master, bias_master)
    note = ""
    if correction is not None:
        flat_data = flat_data - correction
        note = f", {pedestal[0].replace('_', '-')} subtracted"

    median = np.median(flat_data)
    normalized = flat_data / median
    low = normalized < _FLAT_CLAMP_THRESHOLD
    if np.any(low):
        logger.warning("Flat frame has %d pixels below threshold, clamping to %s", np.sum(low), _FLAT_CLAMP_THRESHOLD)
        normalized = np.clip(normalized, _FLAT_CLAMP_THRESHOLD, None)
    steps.append(f"FLAT: {os.path.basename(flat_master)} (median: {median:.4g}{note})")
    return normalized, pedestal


def _write_calibrated_frame(calibrated: np.ndarray, header: fits.Header, output_path: str) -> dict[str, float]:
    """Write *calibrated* as float32 FITS, negative values included; returns its statistics."""
    data_min = float(np.min(calibrated))
    data_max = float(np.max(calibrated))
    stats = {"min": data_min, "max": data_max, "range": data_max - data_min,
             "mean": float(np.mean(calibrated)), "std": float(np.std(calibrated))}
    logger.info("Calibrated data statistics: min=%.2f, max=%.2f, mean=%.2f", data_min, data_max, stats["mean"])

    header.remove("BZERO", ignore_missing=True)
    header.remove("BSCALE", ignore_missing=True)
    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    fits.PrimaryHDU(data=calibrated.astype(np.float32), header=header).writeto(output_path, overwrite=True)
    return stats


def _save_with_retries(operation) -> None:
    """Run a catalog write in one transaction, retrying while the database is locked."""
    database = FitsFileModel._meta.database
    for attempt in range(5):
        try:
            with database.atomic():
                operation()
            return
        except Exception as e:
            if "database is locked" not in str(e).lower() or attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


#: Columns a calibrated frame does not take from its source: they describe the file or its own state.
_OWN_COLUMNS = frozenset({
    "fitsFileId", "fitsFileName", "fitsFileHash", "fitsFileOriginalHash", "fitsFileHidden", "fitsFileHiddenReason",
    "fitsFileCalibrated", "fitsFileCalibrationDate", "fitsFileCloudURL", "fitsFileOriginalFile",
    "fitsFileOriginalCloudURL", "fitsFileLocation", "fitsFileHolderNode", "fitsFileWCS", "fitsFileCompressed"})


def _describe_output(output_path: str) -> dict:
    """The columns that depend on the calibrated file itself."""
    header = fits.getheader(output_path, 0)
    return {"fitsFileWCS": galuid.has_wcs(header),
            "fitsFileCompressed": get_fits_compressor().is_compressed(output_path)}


def _plain_name(path: str) -> str:
    """The calibrated frame's name: the source's, without any external compression suffix."""
    stem, extension = os.path.splitext(path)
    return stem if extension.lower() in (".gz", ".xz", ".bz2", ".zip") else path


def _verify_output(output_path: str, source_path: str) -> None:
    """Refuse a calibrated file that cannot be read or is not the shape of its source."""
    def shape(path):
        with fits.open(path, memmap=False) as hdul:
            return next(hdu.data.shape for hdu in hdul if hdu.data is not None)

    made, expected = shape(output_path), shape(source_path)
    if made[-2:] != expected[-2:]:
        raise ProcessingJobFailed(f"The calibrated image is {made} but its source is {expected}")


def _recalibrated(record, made: str, output: str, masters: dict[str, str | None]) -> None:
    """Put the redone file *made* in place of the calibrated frame *record*."""
    galuid.stamp(made, record.fitsFileId, lineage.source_ids(record.fitsFileId, CALIBRATED_FROM))
    described = _describe_output(made)
    digest = lineage.file_sha256(made)
    os.replace(made, output)

    def write() -> None:
        record.fitsFileCalibrated = 1
        record.fitsFileCalibrationDate = datetime.now(UTC).replace(tzinfo=None)
        record.fitsFileHash = digest
        for column, value in described.items():
            setattr(record, column, value)
        record.save()
        lineage.record(record.fitsFileId, CALIBRATED_WITH, lineage.masters_named_in(fits.getheader(output, 0)))

    _save_with_retries(write)


def _first_calibration(record, made: str, output: str, masters: dict[str, str | None]) -> str:
    """Move the source *record* to ``Archive``, put the calibrated file *made* under its name and catalog it
    (LIB-350). Returns the calibrated frame's path. The raw file exists in full at every step."""
    result_id = galuid.new_id()
    lineage.stamp_frame(record)
    galuid.stamp(made, result_id, [record.fitsFileId])
    digest = lineage.file_sha256(made)
    described = _describe_output(made)

    source = os.path.abspath(record.fitsFileName)
    hidden_at = archive.unused_path(archive.archive_path(source))
    if os.path.normcase(output) != os.path.normcase(source):
        output = archive.unused_path(output)
    with archive.operation([(source, hidden_at), (made, output)], [made]) as move:
        move.run()

        def write() -> None:
            fields = {f: getattr(record, f) for f in FitsFileModel._meta.fields if f not in _OWN_COLUMNS}
            record.fitsFileName = normalize_file_path(hidden_at)
            # An earlier version could flag the original without changing it; it is not calibrated.
            record.fitsFileCalibrated, record.fitsFileCalibrationDate = 0, None
            record.fitsFileHidden, record.fitsFileHiddenReason = True, 'calibrated'
            record.save()
            FitsFileModel.create(
                **fields, **described, fitsFileId=result_id, fitsFileName=normalize_file_path(output),
                fitsFileCalibrated=1, fitsFileHash=digest, fitsFileHidden=False,
                fitsFileCalibrationDate=datetime.now(UTC).replace(tzinfo=None),
                fitsFileOriginalCloudURL=record.fitsFileCloudURL)
            lineage.record(result_id, CALIBRATED_FROM, [(record.fitsFileId, output)])
            lineage.record(result_id, CALIBRATED_WITH, lineage.masters_named_in(fits.getheader(output, 0)))

        move.commit(write)
    return output


_calibration_lock = TurnLock()


def calibrate_catalogued_light(record, masters: dict[str, str | None],
                               progress_callback: Callable | None = None, *, redo: bool = True,
                               cancelled: Callable[[], bool] | None = None) -> dict:
    """Calibrate the cataloged light *record* with *masters* and catalog the result.

    The calibrated frame takes the source's name and the source moves to ``Archive``. A frame that is already a
    calibrated copy is redone from its source, never calibrated a second time; unless *redo* is False, when it is
    left alone and the result says ``skipped``. *progress_callback* is called while another calibration has the
    turn, and *cancelled* then ends the wait.
    """
    # A queued stack and the Calibrate action can reach the same frame: one at a time, each seeing what the last did.
    def waiting() -> bool:
        if progress_callback:
            progress_callback("Waiting for another calibration to finish...")
        return not (cancelled and cancelled())

    with _calibration_lock.turn(waiting) as mine:
        if not mine:
            return {"error": "Calibration was cancelled", "cancelled": True}
        current = _current_frame(record)
        if current is None:
            return {"error": "The frame was hidden while it was waiting to be calibrated"}
        # The caller's record can be out of date: ask the one the catalog has now.
        if not redo and is_calibrated(current):
            return {"success": True, "skipped": True, "output_path": os.path.abspath(current.fitsFileName)}
        return _calibrate_light(current, masters, progress_callback)


def _current_frame(record):
    """*record* as the catalog has it now. If it was calibrated since it was loaded, that is its calibrated copy,
    which is then redone from the original; ``None`` if it has been hidden for any other reason."""
    fresh = FitsFileModel.get_or_none(FitsFileModel.fitsFileId == record.fitsFileId)
    if fresh is None:
        return record
    if fresh.fitsFileHidden and not record.fitsFileHidden:
        return archive.calibrated_copy(fresh)
    return fresh


def _calibrate_light(record, masters: dict[str, str | None], progress_callback: Callable | None) -> dict:
    from astrofiler.processing import CalibrationRequest, get_processing_service

    source = record.fitsFileName
    if not source:
        return {"error": "The catalog entry has no file"}
    output = os.path.abspath(_plain_name(source))
    redo_from = lineage.calibration_source(record) if is_calibrated(record) else None
    if redo_from:
        if not os.path.exists(redo_from):
            return {"error": "The original frame is no longer on disk, so it cannot be calibrated again"}
        source, output = redo_from, os.path.abspath(record.fitsFileName)

    try:
        os.makedirs(os.path.dirname(output), exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=archive.WORK_PREFIX, dir=os.path.dirname(output),
                                         ignore_cleanup_errors=True) as work:
            made = os.path.join(work, os.path.basename(output))
            result = get_processing_service().calibrate_light(CalibrationRequest(
                light_path=source, output_path=made, dark_master=masters.get("dark"),
                flat_master=masters.get("flat"), bias_master=masters.get("bias"),
                flat_dark_master=masters.get("flat_dark")), progress_callback)
            if not result.get("success"):
                return result
            made = result["output_path"]
            _verify_output(made, source)
            if redo_from:
                _recalibrated(record, made, output, masters)
            else:
                output = _first_calibration(record, made, output, masters)
            result["output_path"] = output
    except ProcessingJobFailed as e:
        return {"error": str(e)}             # one frame's failure must not end the session
    except (OSError, archive.ArchiveError) as e:
        logger.exception("Calibrating %s failed; its files are as they were", source)
        return {"error": str(e)}
    return result


def calibrate_session_lights(session_id: str, progress_callback: Callable | None = None,
                            force_recalibrate: bool = False) -> dict:
    """
    Calibrate all light frames in a session using available master frames.

    Args:
        session_id (str): Database ID of the session to calibrate
        progress_callback (callable, optional): Callback for progress updates
        force_recalibrate (bool): If True, recalibrate even if already calibrated

    Returns:
        dict: Calibration results with statistics
    """
    try:
        if progress_callback:
            progress_callback(f"Starting calibration for session {session_id}")

        # Get session and check if it exists
        try:
            FitsSessionModel.get(FitsSessionModel.fitsSessionId == session_id)
        except FitsSessionModel.DoesNotExist:
            return {"error": f"Session {session_id} not found"}

        # Check for master frames
        master_frames = get_session_master_frames(session_id)
        if not any(master_frames.values()):
            return {"error": "No master calibration frames available for this session"}

        # Get light frames from session
        light_files = FitsFileModel.select().where(
            (FitsFileModel.fitsFileSession == session_id) &
            (FitsFileModel.fitsFileHidden == False) &
            (~FitsFileModel.fitsFileType.contains('BIAS')) &
            (~FitsFileModel.fitsFileType.contains('DARK')) &
            (~FitsFileModel.fitsFileType.contains('FLAT'))
        )

        lights = list(light_files)
        if not lights:
            return {"error": "No light frames found in session"}

        total_lights = len(lights)
        calibrated_count = 0
        skipped_count = 0
        error_count = 0
        results = []

        for i, light_file in enumerate(lights, 1):
            if progress_callback:
                progress_callback(f"Processing light frame {i}/{total_lights}: {os.path.basename(light_file.fitsFileName or '')}")

            # Check if already calibrated (unless forcing recalibration)
            if not force_recalibrate and is_calibrated(light_file):
                if progress_callback:
                    progress_callback(f"Skipping already calibrated: {os.path.basename(light_file.fitsFileName or '')}")
                skipped_count += 1
                continue

            result = calibrate_catalogued_light(light_file, master_frames, progress_callback,
                                                redo=force_recalibrate)

            if result.get('skipped'):
                skipped_count += 1
            elif result.get('success'):
                calibrated_count += 1
                results.append({
                    "light_file": os.path.basename(light_file.fitsFileName or ''),
                    "output_file": os.path.basename(result['output_path']),
                    "calibration_steps": result['calibration_steps'],
                    "noise_level": result['noise_level']
                })
            else:
                error_count += 1
                if progress_callback:
                    progress_callback(f"Error calibrating {os.path.basename(light_file.fitsFileName or '')}: {result.get('error', 'Unknown error')}")

        if progress_callback:
            progress_callback(f"Calibration complete: {calibrated_count} processed, {skipped_count} skipped, {error_count} errors")

        return {
            "success": True,
            "session_id": session_id,
            "total_lights": total_lights,
            "calibrated_count": calibrated_count,
            "skipped_count": skipped_count,
            "error_count": error_count,
            "results": results,
            "master_frames_used": {k: os.path.basename(v) if v else None for k, v in master_frames.items()}
        }

    except Exception as e:
        return {"error": f"Failed to calibrate session lights: {e!s}"}


def get_session_master_frames(session_id: str) -> dict[str, str | None]:
    """
    Get the paths to master calibration frames for a session.

    This function looks for master frames that match the session's characteristics
    (telescope, instrument, binning, etc.) and returns their file paths.

    Args:
        session_id (str): Database ID of the session

    Returns:
        dict: Paths to master frames (dark, flat, flat_dark, bias) or None if not available
    """
    try:
        session = FitsSessionModel.get(FitsSessionModel.fitsSessionId == session_id)

        masters: dict[str, str | None] = {"dark": None, "flat": None, "flat_dark": None, "bias": None}

        # Get session characteristics for matching
        criteria = session.get_calibration_criteria()

        # Look for matching master frames based on session characteristics
        for master_type in ['dark', 'flat', 'bias']:
            master_query = Masters.select().where(
                (Masters.master_type == master_type) &
                (Masters.telescope == criteria.get('telescope')) &
                (Masters.instrument == criteria.get('instrument')) &
                (Masters.binning_x == criteria.get('binning_x')) &
                (Masters.binning_y == criteria.get('binning_y')) &
                (Masters.hidden == False)
            )

            # Additional criteria for specific master types
            if master_type == 'dark':
                master_query = master_query.where(Masters.exposure_time == criteria.get('exposure_time'))
            elif master_type == 'flat':
                master_query = master_query.where(Masters.filter_name == criteria.get('filter_name'))

            # Get the most recent master
            master_query = master_query.order_by(Masters.creation_date.desc())

            if master_query.exists():
                master = master_query.first()
                if master.master_path and os.path.exists(master.master_path):
                    masters[master_type] = master.master_path

        # The flat-dark belonging to the session's flat
        from .master_manager import get_master_manager
        masters['flat_dark'] = get_master_manager().flat_dark_master_for_light(session)

    except Exception:
        logger.exception("Error getting session master frames")

    return masters


def _update_calibrated_frame_header(header, calibration_steps: list[str], bias_master: str | None,
                                   dark_master: str | None, flat_master: str | None,
                                   flat_dark_master: str | None,
                                   calibrated_data: np.ndarray, light_path: str) -> None:
    """
    Update FITS header of calibrated light frame with comprehensive metadata.

    Adds astronomy-standard headers for calibrated light frames including:
    - Calibration identification and status
    - Master frame references with full paths and checksums
    - Processing history and timestamps
    - Quality metrics and statistics
    - Software version and processing parameters

    Args:
        header: FITS header object to update
        calibration_steps: List of calibration steps applied
        bias_master: Path to bias master (or None)
        dark_master: Path to dark master (or None)
        flat_master: Path to flat master (or None)
        flat_dark_master: Path to flat-dark master (or None)
        calibrated_data: Calibrated image data array
        light_path: Original light frame path
    """

    # =================================================================
    # PRIMARY CALIBRATION IDENTIFICATION
    # =================================================================

    header['CALIBRAT'] = (True, 'Frame has been calibrated')
    header['CALDATE'] = (datetime.now(UTC).replace(tzinfo=None).isoformat(), 'Calibration processing date/time')
    header['CALSOFTW'] = ('AstroFiler', 'Calibration software name')
    header['CALVER'] = ('1.3.0', 'Calibration software version')

    # Processing history
    header['HISTORY'] = f'Calibrated by AstroFiler on {datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")}'
    header['HISTORY'] = f'Original file: {os.path.basename(light_path)}'

    # =================================================================
    # CALIBRATION STEPS AND MASTER FRAME REFERENCES
    # =================================================================

    # Count masters used and create summary
    master_count = 0
    masters_used = []

    if bias_master and os.path.exists(bias_master):
        master_count += 1
        masters_used.append("BIAS")
        header['BIASMAST'] = (os.path.basename(bias_master), 'Master bias frame filename')
        header['BIASREF'] = (bias_master, 'Full path to master bias frame')

        # Add bias master hash for verification
        try:
            with open(bias_master, 'rb') as f:
                bias_hash = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()[:16]  # Truncate for FITS
            header['BIASMD5'] = (bias_hash, 'MD5 checksum of bias master (truncated)')
        except Exception:
            logger.debug("Could not hash bias master %s", bias_master, exc_info=True)

    if dark_master and os.path.exists(dark_master):
        master_count += 1
        masters_used.append("DARK")
        header['DARKMAST'] = (os.path.basename(dark_master), 'Master dark frame filename')
        header['DARKREF'] = (dark_master, 'Full path to master dark frame')

        try:
            with open(dark_master, 'rb') as f:
                dark_hash = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()[:16]
            header['DARKMD5'] = (dark_hash, 'MD5 checksum of dark master (truncated)')
        except Exception:
            logger.debug("Could not hash dark master %s", dark_master, exc_info=True)

    if flat_master and os.path.exists(flat_master):
        master_count += 1
        masters_used.append("FLAT")
        header['FLATMAST'] = (os.path.basename(flat_master), 'Master flat frame filename')
        header['FLATREF'] = (flat_master, 'Full path to master flat frame')

        try:
            with open(flat_master, 'rb') as f:
                flat_hash = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()[:16]
            header['FLATMD5'] = (flat_hash, 'MD5 checksum of flat master (truncated)')
        except Exception:
            logger.debug("Could not hash flat master %s", flat_master, exc_info=True)

    if flat_dark_master and os.path.exists(flat_dark_master):
        header['FDARKMST'] = (os.path.basename(flat_dark_master), 'Master flat-dark frame filename')
        header['FDARKREF'] = (flat_dark_master, 'Full path to master flat-dark frame')

    # Summary information
    header['CALMAST'] = (master_count, 'Number of master frames used')
    header['CALSTEPS'] = (' + '.join(masters_used), 'Calibration steps applied')

    # =================================================================
    # IMAGE STATISTICS AND QUALITY METRICS
    # =================================================================

    # Calculate comprehensive statistics
    header['DATAMIN'] = (float(np.min(calibrated_data)), 'Minimum pixel value after calibration')
    header['DATAMAX'] = (float(np.max(calibrated_data)), 'Maximum pixel value after calibration')
    header['DATAMEAN'] = (float(np.mean(calibrated_data)), 'Mean pixel value after calibration')
    header['DATASTD'] = (float(np.std(calibrated_data)), 'Standard deviation after calibration')
    header['DATAMEDIAN'] = (float(np.median(calibrated_data)), 'Median pixel value after calibration')

    # Calculate percentiles for dynamic range assessment
    try:
        p1, p99 = np.percentile(calibrated_data, [1, 99])
        header['DATARANG'] = (float(p99 - p1), 'Dynamic range (99th - 1st percentile)')
        header['DATAP01'] = (float(p1), '1st percentile pixel value')
        header['DATAP99'] = (float(p99), '99th percentile pixel value')
    except Exception:
        logger.debug("Could not compute dynamic-range percentiles", exc_info=True)

    # =================================================================
    # PROCESSING METADATA
    # =================================================================

    # Add calibration step details to history
    for step in calibration_steps:
        header['HISTORY'] = f'Applied {step}'

    # Processing environment info
    header['PROCENV'] = ('Python/AstroFiler', 'Processing environment')

    # Mark as processed
    header['PROCTYPE'] = ('CALIBRATED', 'Type of processing applied')
    header['PROCSTAT'] = ('COMPLETE', 'Processing status')


def find_light_sessions_for_calibration() -> list[str]:
    """
    Find all light frame sessions that could benefit from calibration.

    Returns:
        list: List of session IDs for light frame sessions
    """
    try:
        # Light sessions are those that don't have calibration object names
        calibration_types = ['bias', 'Bias', 'BIAS', 'dark', 'Dark', 'DARK', 'flat', 'Flat', 'FLAT',
                             'FlatDark', 'FLATDARK', 'DarkFlat', 'DARKFLAT']
        light_sessions = FitsSessionModel.select().where(
            ~FitsSessionModel.fitsSessionObjectName.in_(calibration_types)
        )

        return [session.fitsSessionId for session in light_sessions]

    except Exception:
        logger.exception("Error finding light sessions")
        return []


def get_calibration_statistics() -> dict:
    """
    Get statistics about light frame calibration status.

    Returns:
        dict: Statistics about calibrated vs uncalibrated light frames
    """
    try:
        # Get all light frames (non-calibration frames)
        calibration_types = ['BIAS', 'DARK', 'FLAT', 'FLATDARK', 'DARKFLAT']
        all_lights = FitsFileModel.select().where(
            (~FitsFileModel.fitsFileType.in_(calibration_types)) &
            (FitsFileModel.fitsFileHidden == False)
        )

        total_lights = all_lights.count()

        # Count calibrated frames
        calibrated_lights = FitsFileModel.select().where(
            (~FitsFileModel.fitsFileType.in_(calibration_types)) &
            (FitsFileModel.fitsFileHidden == False) &
            (FitsFileModel.fitsFileCalibrated == 1)
        )

        calibrated_count = calibrated_lights.count()
        uncalibrated_count = total_lights - calibrated_count

        return {
            "total_light_frames": total_lights,
            "calibrated_frames": calibrated_count,
            "uncalibrated_frames": uncalibrated_count,
            "calibration_percentage": (calibrated_count / total_lights * 100) if total_lights > 0 else 0
        }

    except Exception:
        logger.exception("Error getting calibration statistics")
        return {
            "total_light_frames": 0,
            "calibrated_frames": 0,
            "uncalibrated_frames": 0,
            "calibration_percentage": 0
        }
