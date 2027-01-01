# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""
Advanced Master Calibration Frame Management Module

This module provides advanced master calibration frame operations including:
- Astropy-based sigma-clipped and simple-average master frame creation
- Intelligent matching of master frames to sessions
- Validation and quality assessment of master frames
- Cleanup and maintenance operations
- Statistics and analytics for master frame management
"""

import datetime
import logging
import os
import re

from astrofiler.config import load_config as load_library_config

try:
    import winreg  # For checking Windows Developer Mode
except ImportError:
    winreg = None  # type: ignore[assignment]  # Not on Windows
from collections.abc import Callable
from typing import Any

from astrofiler.core import archive, galuid, lineage
from astrofiler.core.master_maintenance import (
    MasterMaintenanceMixin,
)
from astrofiler.core.master_stacking import (
    MasterStackingMixin,
)
from astrofiler.core.session_processing import flat_exposures
from astrofiler.core.utils import session_to_calibration_criteria

from ..models import Masters, fitsFile, fitsSession
from ..models.fits_file import HIDDEN_STACKED
from ..models.source_file import STACKED_FROM

logger = logging.getLogger(__name__)


def _get_config():
    """Get configuration from the library settings file."""
    config = load_library_config()
    return config


# ---------------------------------------------------------------------------
# Light-frame registration, run in the CPU worker pool (galileo.core.compute)
# ---------------------------------------------------------------------------
# astroalign holds the GIL for 4-8 s per full frame, so from the stacking QThread it froze the
# UI for the whole stack (NFR-PERF-020). The worker reads each frame, and the reference, from disk
# itself, so only paths go in. The reference is deliberately re-read per frame rather than cached:
# a cache would leave every idle worker holding a full-size frame after the stack finished, and the
# re-read (from the OS file cache) costs about 2% of a registration.


def _free_master_path(path: str, session_id: str) -> str:
    """*path*, unless a file there belongs to something else. Only *session_id*'s own master is written over: the
    name has no gain or offset, so another session's master can have it. A session that was given a numbered name
    gets that file again."""
    def key(value: str) -> str:
        return os.path.normcase(os.path.abspath(value))

    owners: dict[str, set[str]] = {}
    for m in Masters.select():
        if m.master_path:
            owners.setdefault(key(m.master_path), set()).add(str(m.source_session_id))

    stem, extension = os.path.splitext(key(path))
    numbered = re.compile(re.escape(stem) + r"( \(\d+\))?" + re.escape(extension))
    mine = sorted((found for found, sessions in owners.items()
                   if sessions == {session_id} and numbered.fullmatch(found) and os.path.exists(found)),
                  key=lambda found: (len(found), found))
    if mine:
        directory, name = os.path.split(path)
        suffix = os.path.splitext(mine[0])[0][len(stem):]          # "" or " (n)"; keeps the name's own capitals
        root, ending = os.path.splitext(name)
        return os.path.join(directory, f"{root}{suffix}{ending}")
    return archive.unused_path(path)


class MasterFrameManager(MasterMaintenanceMixin, MasterStackingMixin):
    """Advanced manager class for master calibration frame operations."""

    def __init__(self):
        """Initialize the master frame manager."""
        self.config = _get_config()

    @property
    def masters_dir(self) -> str:
        """The repository's Masters folder as configured now: this object outlives a change of repository."""
        return self._get_master_calibration_path()

    def _get_master_calibration_path(self) -> str:
        """
        Get the path to the master calibration frames directory.

        Returns:
            str: Path to the Masters directory within the repository folder
        """
        try:
            config = _get_config()
            repo_folder = config.get('DEFAULT', 'repo', fallback='.')
        except Exception as e:
            logger.warning(f"Could not get repository folder from config: {e}")
            repo_folder = os.getcwd()

        masters_dir = os.path.join(repo_folder, 'Masters')
        # Don't create the directory here - let it be created when actually needed
        return masters_dir

    def _ensure_masters_directory_exists(self) -> str:
        """
        Ensure the Masters directory exists and return its path.

        Returns:
            str: Path to the Masters directory
        """
        masters_dir = self.masters_dir
        os.makedirs(masters_dir, exist_ok=True)
        return masters_dir

    def _get_thumbnails_directory(self) -> str:
        """Return the Thumbnails directory path under the configured repository, creating it if needed."""
        try:
            config = _get_config()
            repo_folder = config.get('DEFAULT', 'repo', fallback='.')
        except Exception as e:
            logger.warning(f"Could not get repository folder from config: {e}")
            repo_folder = os.getcwd()

        thumbs_dir = os.path.join(repo_folder, 'Thumbnails')
        os.makedirs(thumbs_dir, exist_ok=True)
        return thumbs_dir


    def find_matching_master(self, session_data: dict[str, Any], cal_type: str) -> Masters | None:
        """
        Find a matching master frame for the given session and calibration type.

        Args:
            session_data: Session data with equipment and settings
            cal_type: Type of calibration ('bias', 'dark', 'flat')

        Returns:
            Matching master frame or None
        """
        try:
            criteria = {
                'exposure_time': session_data.get('exposure_time') if cal_type in ('dark', 'flatdark') else None,
                'filter_name': session_data.get('filter_name') if cal_type == 'flat' else None,
                'binning_x': session_data.get('binning_x'),
                'binning_y': session_data.get('binning_y'),
                'ccd_temp': session_data.get('ccd_temp'),
                'gain': session_data.get('gain'),
                'offset': session_data.get('offset')
            }

            # Remove None values
            criteria = {k: v for k, v in criteria.items() if v is not None}

            return Masters.find_matching_master(
                telescope=session_data.get('telescope'),
                instrument=session_data.get('instrument'),
                master_type=cal_type,
                **criteria
            )

        except Exception:
            logger.exception("Error finding matching master")
            return None

    # Exposure difference (seconds) within which a flat-dark master is taken to match a flat session.
    _FLAT_DARK_EXPOSURE_TOLERANCE_S = 0.001

    def find_flat_dark_master(self, flat_session) -> str | None:
        """The path of the flat-dark master for *flat_session*, or ``None``.

        The master of the flat-dark session linked to it, else any flat-dark master of the same telescope,
        camera and binning at the exposure of one of its flats (the latest first, :func:`flat_exposures`):
        imported masters have no session, and dark flats taken after midnight are not linked."""
        def usable(master) -> bool:
            return bool(master and master.master_path and os.path.exists(master.master_path))

        if flat_session.fitsDarkSession:
            linked = fitsSession.get_or_none(fitsSession.fitsSessionId == flat_session.fitsDarkSession)
            if linked is not None:
                master = self.find_matching_master(session_to_calibration_criteria(linked), 'flatdark')
                if usable(master):
                    return master.master_path

        flat_darks = list(Masters.select().where(
            (Masters.master_type == 'flatdark') & (Masters.hidden == False)
            & (Masters.telescope == flat_session.fitsSessionTelescope)
            & (Masters.instrument == flat_session.fitsSessionImager)
            & (Masters.binning_x == flat_session.fitsSessionBinningX)
            & (Masters.binning_y == flat_session.fitsSessionBinningY)).order_by(Masters.creation_date.desc()))
        for exposure in flat_exposures(flat_session):
            for master in flat_darks:
                try:
                    close = abs(float(master.exposure_time) - float(exposure)) <= self._FLAT_DARK_EXPOSURE_TOLERANCE_S
                except (TypeError, ValueError):
                    continue
                if close and usable(master):
                    return master.master_path
        return None

    def flat_dark_master_for_light(self, light_session) -> str | None:
        """The flat-dark master belonging to a light session's flat (LIB-180), or ``None``."""
        if not light_session.fitsFlatSession:
            return None
        flat_session = fitsSession.get_or_none(fitsSession.fitsSessionId == light_session.fitsFlatSession)
        return self.find_flat_dark_master(flat_session) if flat_session is not None else None

    def _find_flat_correction(self, session) -> tuple[str, str] | None:
        """The master to subtract from each frame of a flat session before stacking: ``(path, kind)``.

        A flat-dark master (a dark at the flats' exposure, so it holds their bias *and* thermal
        signal) is preferred; failing that the bias master. Both must come from the same telescope,
        camera and binning, and a flat-dark's exposure must match that of one of the session's flats,
        the latest first (:func:`flat_exposures`). ``None`` if neither exists."""
        def usable(master) -> bool:
            return bool(master and master.master_path and os.path.exists(master.master_path))

        base = (Masters.telescope == session.fitsSessionTelescope) & (Masters.instrument == session.fitsSessionImager) \
            & (Masters.binning_x == session.fitsSessionBinningX) & (Masters.binning_y == session.fitsSessionBinningY) \
            & (Masters.hidden == False)
        flat_dark = self.find_flat_dark_master(session)
        if flat_dark:
            return flat_dark, 'flatdark'
        bias = Masters.select().where(base & (Masters.master_type == 'bias')).order_by(Masters.creation_date.desc()).first()
        if usable(bias):
            return bias.master_path, 'bias'
        return None

    @staticmethod
    def _calibrated_flat_copies(file_paths: list[str], correction_path: str, work_dir: str) -> list[str] | None:
        """Write each flat less the *correction_path* master as a float32 FITS in *work_dir* and return
        the copies' paths; ``None`` (nothing to use) if the master or any flat can't be read or the
        shapes differ, so a master is never half corrected."""
        import numpy as np
        from astropy.io import fits
        try:
            with fits.open(correction_path) as hdul:
                correction = next(h.data for h in hdul if h.data is not None and h.data.ndim == 2).astype(np.float32)
        except Exception:
            logger.exception("Could not read the flat correction master %s", correction_path)
            return None
        copies = []
        for index, path in enumerate(file_paths):
            try:
                with fits.open(path) as hdul:
                    data = next(h.data for h in hdul if h.data is not None and h.data.ndim == 2)
                if data.shape != correction.shape:
                    logger.warning("Flat %s is %s but the correction master is %s; flats are left uncorrected",
                                   os.path.basename(path), data.shape, correction.shape)
                    return None
                out = os.path.join(work_dir, f"flat_{index:04d}.fits")
                fits.PrimaryHDU(data.astype(np.float32) - correction).writeto(out)
                copies.append(out)
            except Exception:
                logger.exception("Could not calibrate flat %s", path)
                return None
        return copies

    def create_master_from_session(self, session_id: str, cal_type: str,
                                 min_files: int = 2,
                                 progress_callback: Callable | None = None,
                                 verbose: bool = False, frame_ids: list[str] | None = None) -> Masters | None:
        """
        Create a master calibration frame from a session's files using sigma-clipped stacking.

        Args:
            session_id: Session ID to create master from
            cal_type: Type of calibration ('bias', 'dark', 'flat')
            min_files: Minimum number of files required
            progress_callback: Progress reporting function
            verbose: Enable verbose output showing which files are used

        Returns:
            Created master frame record or None if creation failed
        """
        try:
            if progress_callback:
                progress_callback(0, 100, f"Starting {cal_type} master creation...")

            # Get session and files
            session = fitsSession.get_by_id(session_id)
            if frame_ids:
                # Recreating a master: the frames recorded as its sources (LIB-340).
                chosen = fitsFile.fitsFileId.in_(frame_ids)
            else:
                chosen = ((fitsFile.fitsFileSession == session.fitsSessionId)
                          & fitsFile.fitsFileObject.contains(cal_type.upper()))
            files = list(fitsFile.select().where(chosen & fitsFile.not_user_hidden()))

            if len(files) < min_files:
                logger.warning(f"Not enough files for {cal_type} master: {len(files)} < {min_files}")
                return None

            if progress_callback:
                progress_callback(10, 100, f"Found {len(files)} {cal_type} frames...")

            # Verbose output: List all files being used to create the master
            if verbose:
                logger.info(f"\n{'='*80}")
                logger.info(f"Creating {cal_type.upper()} master from {len(files)} files:")
                logger.info(f"Session ID: {session_id}")
                logger.info(f"Telescope: {session.fitsSessionTelescope}")
                logger.info(f"Camera: {session.fitsSessionImager}")
                logger.info(f"Exposure: {session.fitsSessionExposure}s")
                logger.info(f"Binning: {session.fitsSessionBinningX}x{session.fitsSessionBinningY}")
                logger.info(f"Temperature: {session.fitsSessionCCDTemp}°C")
                logger.info("\nFiles being stacked:")
                for i, f in enumerate(files, 1):
                    logger.info(f"  {i:3d}. {os.path.basename(f.fitsFileName or '')}")
                    if verbose and cal_type.lower() in ('dark', 'flatdark'):
                        # For dark frames, also show exposure time from file
                        logger.info(f"       Exposure: {f.fitsFileExpTime}s, Temp: {f.fitsFileCCDTemp}°C")
                logger.info(f"{'='*80}\n")

            # Generate output filename with Master prefix using session date not current date
            if session.fitsSessionDate:
                # Use the session date (observation date) instead of current date
                timestamp = session.fitsSessionDate.strftime("%Y%m%d")
            else:
                # Fallback to current date if session date is not available
                timestamp = datetime.datetime.now().astimezone().strftime("%Y%m%d")
                logger.warning(f"Session {session_id} has no date, using current date for master filename")

            # Clean telescope and imager names for filename compatibility
            telescope_clean = (session.fitsSessionTelescope or "").replace(" ", "_").replace("\\", "_").replace("@", "_").replace("/", "_")
            imager_clean = (session.fitsSessionImager or "").replace(" ", "_").replace("\\", "_").replace("@", "_").replace("/", "_")

            # Build filename following the same pattern as calibration frames in fitsFile registration
            if cal_type.lower() == 'flat':
                # For flats: Master-Flat-[Telescope]-[Instrument]-[Filter]-[Date]-[Exposure]s-[XBinning]x[YBinning]-t[CCDTemp].fits
                filter_name = session.fitsSessionFilter or "OSC"
                output_filename = f"Master-Flat-{telescope_clean}-{imager_clean}-{filter_name}-{timestamp}-{session.fitsSessionExposure}s-{session.fitsSessionBinningX}x{session.fitsSessionBinningY}-t{session.fitsSessionCCDTemp}.fits"
            else:
                # For bias/dark: Master-[Type]-[Telescope]-[Instrument]-[Date]-[Exposure]s-[XBinning]x[YBinning]-t[CCDTemp].fits
                output_filename = f"Master-{cal_type.title()}-{telescope_clean}-{imager_clean}-{timestamp}-{session.fitsSessionExposure}s-{session.fitsSessionBinningX}x{session.fitsSessionBinningY}-t{session.fitsSessionCCDTemp}.fits"

            # Ensure Masters directory exists before creating the file
            masters_dir = self._ensure_masters_directory_exists()
            output_path = _free_master_path(os.path.join(masters_dir, output_filename), str(session.fitsSessionId))
            output_filename = os.path.basename(output_path)

            # Extract file paths
            file_paths = [f.fitsFileName for f in files if f.fitsFileName]

            if progress_callback:
                progress_callback(20, 100, "Creating master frame...")

            # Flats carry their own bias and thermal signal: take it out before stacking, so the master
            # flat is purely the illumination pattern. Light calibration is told (FLATCORR) not to
            # subtract the flat-dark a second time.
            correction = None
            if cal_type.lower() == 'flat':
                correction = self._find_flat_correction(session)
                if correction is None:
                    logger.warning("No flat-dark or bias master matches flat session %s; its flats are stacked "
                                   "uncorrected. Create the flat-dark/bias masters first and use Force to redo it.",
                                   session_id)

            from astrofiler.processing import MasterRequest, get_processing_service

            result = get_processing_service().combine_master(
                MasterRequest(files=file_paths, output_path=output_path, kind=cal_type,
                              correction_path=correction[0] if correction else None),
                progress_callback)
            success = result.success
            flat_correction = correction if result.flat_corrected else None
            if flat_correction:
                logger.info("Flats for session %s were calibrated with the %s master %s before stacking",
                            session_id, flat_correction[1], os.path.basename(flat_correction[0]))

            if not success or not os.path.exists(output_path):
                logger.error(f"Failed to create master {cal_type} frame")
                return None

            if progress_callback:
                progress_callback(80, 100, "Updating FITS header...")

            # Update FITS header with metadata
            self._update_master_header(output_path, session, files, cal_type)
            if flat_correction is not None:
                from astropy.io import fits
                with fits.open(output_path, mode='update') as hdul:
                    hdul[0].header['FLATCORR'] = (flat_correction[1].upper(), 'Subtracted from each flat before stacking')
                    hdul[0].header['FLATCORF'] = (os.path.basename(flat_correction[0])[:68], 'Correction master used')

            # Identity and sources go into the files before the record hashes the master (LIB-340).
            for source_file in files:
                lineage.stamp_frame(source_file)
            master_uid = galuid.new_id()
            galuid.stamp(output_path, master_uid, [f.fitsFileId for f in files])

            if progress_callback:
                progress_callback(90, 100, "Saving master frame record...")

            # Create database record
            session_data = {
                'session_id': str(session.fitsSessionId),
                'telescope': session.fitsSessionTelescope,
                'instrument': session.fitsSessionImager,
                'exposure_time': session.fitsSessionExposure,
                'filter_name': session.fitsSessionFilter,
                'binning_x': session.fitsSessionBinningX,
                'binning_y': session.fitsSessionBinningY,
                'ccd_temp': session.fitsSessionCCDTemp,
                'gain': session.fitsSessionGain,
                'offset': session.fitsSessionOffset
            }

            master_record = Masters.create_master_record(
                master_path=output_path,
                session_data=session_data,
                cal_type=cal_type,
                file_count=len(files),
                galuid=master_uid
            )
            lineage.record(master_uid, STACKED_FROM, [(f.fitsFileId, f.fitsFileName) for f in files])

            # Hide the source frames now that the master holds them (LIB-350)
            if progress_callback:
                progress_callback(95, 100, f"Moving {len(files)} source frames to Archive...")

            unmoved = 0
            for source_file in files:
                try:
                    unmoved += not archive.hide(source_file, HIDDEN_STACKED)
                except Exception as e:
                    logger.warning(f"Failed to hide source file {source_file.fitsFileName}: {e}")
            if unmoved:
                logger.warning("%d source frames of %s are hidden but could not be moved to Archive",
                               unmoved, output_filename)

            if progress_callback:
                progress_callback(100, 100, f"Master {cal_type} frame created successfully")

            logger.info(f"Created master {cal_type} frame: {output_filename}")
            return master_record

        except Exception:
            logger.exception(f"Error creating master {cal_type} frame")
            if progress_callback:
                progress_callback(100, 100, f"Error creating master {cal_type} frame")
            return None


# Singleton instance
_master_manager_instance = None

def get_master_manager() -> MasterFrameManager:
    """Get a singleton instance of the master frame manager."""
    global _master_manager_instance
    if _master_manager_instance is None:
        _master_manager_instance = MasterFrameManager()
    return _master_manager_instance
