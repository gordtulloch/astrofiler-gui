# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Stacks calibration frames into masters, with their headers; also the session thumbnail."""

from __future__ import annotations

import datetime
import logging
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..models import fitsFile, fitsSession

logger = logging.getLogger(__name__)


def _extract_image_hdu(hdul):
    """Return ``(hdu, data)`` for the first HDU with 2-D image data, or ``(None, None)``."""
    import numpy as np
    for hdu in hdul:
        data = getattr(hdu, 'data', None)
        if data is None:
            continue
        arr = np.asarray(data)
        # Some writers store a single plane as (1, H, W)
        if arr.ndim == 3 and arr.shape[0] == 1:
            arr = arr[0]
        if arr.ndim != 2:
            continue
        return hdu, arr
    return None, None


def _read_fits_image(file_path: str, primary_only: bool = False):
    """``(data, header)`` for a FITS image. By default the first HDU holding 2-D data is used (for
    data-in-extension files), with its header, or the primary header if it has none;
    ``primary_only`` reads the primary HDU and nothing else."""
    from astropy.io import fits
    with fits.open(file_path) as hdul:
        if primary_only:
            return hdul[0].data, hdul[0].header.copy()
        primary_header = hdul[0].header.copy()
        hdu, data = _extract_image_hdu(hdul)
        if data is None:
            raise ValueError("No 2D image data found in any HDU")
        header = getattr(hdu, 'header', None)
        return data, (header.copy() if header is not None else primary_header)


def _wcs_reproject(data, src_header, ref_full, ref_header):
    """*data* reprojected onto the reference by the two frames' WCS (bilinear), with pixels
    outside its footprint set to NaN, or ``None`` if either frame lacks a celestial WCS or
    ``reproject`` isn't installed."""
    import numpy as np
    if ref_header is None or ref_full is None or data.ndim != 2 or ref_full.ndim != 2:
        return None
    try:
        import warnings

        from astropy.wcs import WCS, FITSFixedWarning
        from reproject import reproject_interp  # type: ignore
        warnings.filterwarnings('ignore', category=FITSFixedWarning)
    except Exception:
        return None
    try:
        src_wcs = WCS(src_header)
        dst_wcs = WCS(ref_header)
        if not (getattr(src_wcs, 'has_celestial', False) and getattr(dst_wcs, 'has_celestial', False)):
            return None
        reproj, footprint = reproject_interp(
            (data.astype(np.float32, copy=False), src_wcs), dst_wcs,
            shape_out=ref_full.shape, order='bilinear',
        )
        aligned = np.asarray(reproj, dtype=np.float32)
        if footprint is not None:
            aligned = aligned.copy()
            aligned[np.asarray(footprint) <= 0] = np.nan
        return aligned
    except Exception:
        return None


def read_stretch_source(stacked_fits_path: str):
    """A stacked FITS file, mono or colour, ready to stretch (``galileo.histogram_stretch.Source``). A colour
    calibrated stack asks for linked channels, which keep its colours."""
    from dataclasses import replace

    import numpy as np
    from astropy.io import fits
    from astrofiler.histogram_stretch import prepare

    with fits.open(stacked_fits_path) as hdul:
        calibrated = bool(hdul[0].header.get('COLORCAL'))
        data = np.asarray(_extract_stack_data(hdul))
        if data.ndim == 3:
            if data.shape[0] in (3, 4):             # FITS stores colour planes first
                data = np.moveaxis(data, 0, -1)
            data = data[..., :3]
        return replace(prepare(data), linked=calibrated)


def write_full_size_jpg(fits_path: str, linked: bool | None = None) -> str:
    """Write the stacked image *fits_path* as a full size JPG of the same name beside it, and return its path
    (LIB-380). It is stretched as the thumbnail is; *linked* overrides whether the channels are stretched together."""
    from astrofiler.histogram_stretch import DEFAULT_STRETCH_LEVEL, autostretch, render
    from PIL import Image

    source = read_stretch_source(fits_path)
    stretch = autostretch(source.histograms, DEFAULT_STRETCH_LEVEL, source.linked if linked is None else linked)
    out_path = f"{os.path.splitext(fits_path)[0]}.jpg"
    Image.fromarray(render(source, stretch)).save(out_path, format="JPEG", quality=95)
    return out_path


def _extract_stack_data(hdul):
    """The first HDU's image, of two or three dimensions."""
    for hdu in hdul:
        data = getattr(hdu, 'data', None)
        if data is not None and getattr(data, 'ndim', 0) in (2, 3):
            return data
    raise ValueError("No image data found in any HDU")


def add_master_cards(header, cal_type: str, n_frames: int, method: str, rejected_percent: float, n_uncovered: int):
    """The header cards every new master or deep stack carries, whichever engine combined it."""
    header['HISTORY'] = f'Master {cal_type} created from {n_frames} files'
    header['NFILES'] = n_frames
    header['CREATOR'] = 'AstroFiler Internal Stacking'
    header['METHOD'] = method
    header['REJECTED'] = f'{rejected_percent:.3f}%'
    header['NODATA'] = (n_uncovered, 'Pixels with no data in any frame, written as 0')
    header['DATE'] = datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat()


class MasterStackingMixin:
    """Stacks calibration frames into masters, with their headers; also the session thumbnail."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """Type checking only: the attributes this mixin uses are supplied by the class it is mixed into."""

    def _write_light_session_thumbnail(self, stacked_fits_path: str, session_id: str, width_px: int = 150,
                                       stretch: list | None = None) -> str | None:
        """Write a PNG thumbnail for a stacked FITS file into the repository Thumbnails folder.

        The thumbnail is *width_px* wide, keeps the aspect ratio, is in colour for a colour stack and is named
        "<session_id>.png". It is stretched as the Histogram window's Autostretch does, or with *stretch*
        (one ``StretchParams`` per channel) if the user chose their own.
        """
        try:
            if not stacked_fits_path or not os.path.exists(stacked_fits_path) or not session_id:
                return None

            import numpy as np
            from astrofiler import thumbnail_processing
            from astrofiler.histogram_stretch import (
                DEFAULT_STRETCH_LEVEL,
                autostretch,
                render,
            )
            from PIL import Image

            source = read_stretch_source(stacked_fits_path)
            if stretch is None:
                stretch = autostretch(source.histograms, DEFAULT_STRETCH_LEVEL, source.linked)
            im = Image.fromarray(render(source, stretch))
            height = max(1, round(width_px * im.height / im.width))
            out_path = os.path.join(self._get_thumbnails_directory(), f"{session_id}.png")
            thumbnail_processing.supersede(out_path)
            im.resize((width_px, height), Image.Resampling.LANCZOS).save(out_path, format='PNG')
            found = thumbnail_processing.active()        # a plugin's denoiser, say (PLUG-270)
            if found is not None:
                owner, processor = found
                larger = min(width_px * processor.oversample, im.width)
                copy = im.resize((larger, max(1, round(larger * im.height / im.width))), Image.Resampling.LANCZOS)
                thumbnail_processing.submit(out_path, os.path.splitext(os.path.basename(stacked_fits_path))[0],
                                            np.asarray(copy), (width_px, height), owner, processor)
            return out_path

        except Exception as e:
            logger.warning(f"Failed to write thumbnail for session {session_id}: {e}")
            return None

    def _create_master_sigma_clip(
        self,
        file_paths: list[str],
        output_path: str,
        cal_type: str,
        progress_callback: Callable | None = None,
    ) -> bool:
        """
        Create a calibration master using sigma-clipped averaging. Light frames are stacked by
        ``astrofiler.processing.stacking``.

        Args:
            file_paths: List of input FITS file paths
            output_path: Output path for master frame
            cal_type: Type of calibration
            progress_callback: Progress reporting function

        Returns:
            True if successful, False otherwise
        """
        try:
            import numpy as np
            from astropy.io import fits

            if not file_paths:
                logger.error("No input files provided")
                return False

            logger.info(f"Creating {cal_type} master from {len(file_paths)} files using sigma-clipped stacking")

            if progress_callback:
                progress_callback(25, 100, f"Loading {len(file_paths)} {cal_type} frames...")

            first = self._first_readable_frame(file_paths)
            if first is None:
                logger.error("No valid input frames contained 2D image data")
                return False
            header, data_shape, _ = first

            if progress_callback:
                progress_callback(30, 100, "Computing statistics (pass 1/2)...")

            # First pass: validate files and compute frame medians for flats
            valid_files, frame_medians = self._validate_stack_frames(file_paths, data_shape, cal_type, progress_callback)
            if not valid_files:
                logger.error("No valid frames loaded")
                return False

            n_frames = len(valid_files)
            logger.info(f"Processing {n_frames} valid frames")

            if progress_callback:
                progress_callback(40, 100, "Computing sigma clipping bounds...")

            # Process frames in chunks small enough to fit in memory (up to 20 at a time)
            max_chunk_size = min(20, len(file_paths))
            # Flats are scaled to a median of 1 before both passes, so the clip bounds match the data they clip.
            median, std = self._chunked_median_and_std(valid_files, data_shape, max_chunk_size, progress_callback,
                                                       frame_medians if cal_type == 'flat' else None)

            # Sigma clipping parameters
            sigma_low = 3.0
            sigma_high = 3.0
            lower_bound = median - sigma_low * std
            upper_bound = median + sigma_high * std

            logger.info("Sigma clipping bounds computed")

            if progress_callback:
                progress_callback(60, 100, f"Combining {n_frames} frames with sigma clipping (pass 2/2)...")

            # Pass 2 - Accumulate with sigma clipping
            logger.info("Pass 2: Combining frames with sigma clipping...")
            accumulator, count, rejected_pixels, total_pixels = self._accumulate_clipped(
                valid_files, data_shape, cal_type, frame_medians, lower_bound, upper_bound, progress_callback)

            rejection_rate = (rejected_pixels / total_pixels) * 100 if total_pixels > 0 else 0
            logger.info(f"Sigma clipping: {rejected_pixels}/{total_pixels} pixels rejected ({rejection_rate:.3f}%)")

            if progress_callback:
                progress_callback(80, 100, "Computing final master frame...")

            master_data, n_uncovered = self._finalize_master_data(accumulator, count, median)

            if cal_type == 'flat':
                logger.info("Applied multiplicative normalization for flat frames")
            else:
                logger.info("Applied additive combination for bias/dark frames")

            if progress_callback:
                progress_callback(80, 100, "Saving master frame...")

            # Update header with metadata
            add_master_cards(header, cal_type, n_frames,
                             f'Sigma-clipped mean (sigma_low={sigma_low}, sigma_high={sigma_high})',
                             rejection_rate, n_uncovered)

            # Masters are float32: integers would throw away what stacking gains.
            output_data = master_data.astype(np.float32)

            # Save master frame
            hdu = fits.PrimaryHDU(data=output_data, header=header)
            hdu.writeto(output_path, overwrite=True)

            logger.info(f"Internal stacking: Master {cal_type} created successfully: {output_path}")
            logger.info(f"  Output shape: {output_data.shape}, dtype: {output_data.dtype}")
            logger.info(f"  Data range: [{np.min(output_data):.1f}, {np.max(output_data):.1f}]")
            logger.info(f"  Mean: {np.mean(output_data):.1f}, Median: {np.median(output_data):.1f}")

            if progress_callback:
                progress_callback(100, 100, "Master frame created successfully")

            return True

        except Exception:
            logger.exception("Error in sigma-clipped master creation")
            return False

    @staticmethod
    def _first_readable_frame(file_paths: list[str]):
        """``(header, shape, path)`` of the first readable frame (it sets the stack's dimensions), or ``None``."""
        for candidate_path in file_paths:
            try:
                data0, header0 = _read_fits_image(candidate_path)
            except Exception as e:
                logger.warning(f"Skipping unreadable FITS frame {candidate_path}: {e}")
                continue
            logger.info(f"Frame dimensions: {data0.shape}, dtype: {data0.dtype}")
            return header0, data0.shape, candidate_path
        return None

    @staticmethod
    def _validate_stack_frames(file_paths: list[str], data_shape, cal_type: str, progress_callback):
        """Pass 1: keep the readable frames of the right shape; for flats also record each frame's median."""
        import numpy as np

        valid_files: list[str] = []
        frame_medians: list[float] = []
        logger.info("Pass 1: Validating files and computing frame medians...")
        for i, file_path in enumerate(file_paths):
            try:
                try:
                    data, _hdr = _read_fits_image(file_path)
                except Exception as e:
                    logger.warning(f"Skipping corrupted/unreadable file {file_path}: {e}")
                    continue

                if data.shape != data_shape:
                    logger.warning(f"Skipping file with different dimensions: {file_path}")
                    continue

                valid_files.append(file_path)
                if cal_type == 'flat':
                    frame_medians.append(float(np.median(data)))

                if (i + 1) % 10 == 0 and progress_callback:
                    progress = 30 + int((i + 1) / len(file_paths) * 10)
                    progress_callback(progress, 100, f"Validating: {i+1}/{len(file_paths)} files...")
            except Exception as e:
                logger.warning(f"Skipping corrupted file {file_path}: {e}")
                continue
        return valid_files, frame_medians

    @staticmethod
    def _chunked_median_and_std(valid_files: list[str], data_shape, max_chunk_size: int, progress_callback,
                                scales: list[float] | None = None):
        """Per-pixel median and standard deviation of the stack, computed a chunk of frames at a time."""
        import numpy as np

        n_frames = len(valid_files)
        logger.info(f"Computing statistics in chunks of {max_chunk_size} frames...")
        median = None
        M2 = None  # For Welford's online variance algorithm
        samples = np.zeros(data_shape, dtype=np.uint32)   # frames contributing to M2, per pixel

        for chunk_start in range(0, n_frames, max_chunk_size):
            chunk_end = min(chunk_start + max_chunk_size, n_frames)
            chunk_files = valid_files[chunk_start:chunk_end]

            chunk_data = [_read_fits_image(fp)[0].astype(np.float32, copy=False) for fp in chunk_files]
            if scales is not None:
                chunk_data = [data / scale for data, scale in zip(chunk_data, scales[chunk_start:chunk_end],
                                                                  strict=True)]

            chunk_array = np.array(chunk_data)
            samples += np.isfinite(chunk_array).sum(axis=0, dtype=np.uint32)

            # Update running statistics
            if median is None:
                median = np.median(chunk_array, axis=0)
                M2 = np.sum((chunk_array - median[np.newaxis, ...]) ** 2, axis=0)
            else:
                # Combine statistics from chunks
                median = (median + np.median(chunk_array, axis=0)) / 2  # Approximate for speed
                M2 += np.sum((chunk_array - median[np.newaxis, ...]) ** 2, axis=0)

            del chunk_data, chunk_array

            if progress_callback:
                progress = 40 + int((chunk_end / n_frames) * 20)
                progress_callback(progress, 100, f"Statistics: {chunk_end}/{n_frames} frames...")

        std = np.sqrt(M2 / np.maximum(samples, 1))
        return median, std

    @staticmethod
    def _accumulate_clipped(valid_files: list[str], data_shape, cal_type: str, frame_medians: list[float],
                            lower_bound, upper_bound, progress_callback):
        """Pass 2: sum the pixels inside the clip bounds. Returns ``(accumulator, count, rejected, total)``."""
        import numpy as np

        n_frames = len(valid_files)
        accumulator = np.zeros(data_shape, dtype=np.float32)
        count = np.zeros(data_shape, dtype=np.uint16)
        rejected_pixels = 0
        total_pixels = 0

        def _pass2_frames():
            """``(data, error)`` per valid file, in order."""
            for fp in valid_files:
                try:
                    yield _read_fits_image(fp)[0].astype(np.float32, copy=False), None
                except Exception as e:
                    yield None, f"{type(e).__name__}: {e}"

        for i, (file_path, (data, error)) in enumerate(zip(valid_files, _pass2_frames(), strict=True)):
            if error is not None:
                logger.warning(f"Error processing {file_path}: {error}")
                continue
            try:
                # Apply flat normalization if needed
                if cal_type == 'flat':
                    data = data / frame_medians[i]

                # Apply sigma clipping mask
                mask = np.isfinite(data) & (data >= lower_bound) & (data <= upper_bound)

                # Accumulate valid pixels
                accumulator += np.where(mask, data, 0)
                count += mask.astype(np.uint16)

                rejected_pixels += np.sum(~mask)
                total_pixels += data.size

                if (i + 1) % 5 == 0 and progress_callback:
                    progress = 60 + int((i + 1) / n_frames * 20)
                    progress_callback(progress, 100, f"Pass 2: {i+1}/{n_frames} frames...")

            except Exception as e:
                logger.warning(f"Error processing {file_path}: {e}")
                continue
        return accumulator, count, rejected_pixels, total_pixels

    @staticmethod
    def _finalize_master_data(accumulator, count, median):
        """Mean of the accepted pixels, with gaps filled from the median. Returns ``(master_data, n_uncovered)``."""
        import numpy as np

        # Compute final master without triggering divide-by-zero warnings.
        # Note: np.where would still evaluate (accumulator / count) for all pixels.
        master_data = np.empty_like(accumulator, dtype=np.float32)
        np.divide(accumulator, count, out=master_data, where=(count > 0))
        if median is not None:
            master_data[count == 0] = median[count == 0] if hasattr(median, 'shape') else median

        # Replace any remaining NaN/Inf (e.g. from pathological inputs) with median.
        if median is not None:
            master_data = np.where(np.isfinite(master_data), master_data, median)

        # Pixels that are still not finite had no data in any frame: write them as 0.
        uncovered = ~np.isfinite(master_data)
        n_uncovered = int(np.count_nonzero(uncovered))
        if n_uncovered:
            master_data = np.where(uncovered, 0.0, master_data).astype(np.float32, copy=False)
            logger.info(f"{n_uncovered} pixel(s) had no data in any frame; written as 0")
        return master_data, n_uncovered

    def _update_master_header(self, master_path: str, session: fitsSession,
                            files: list[fitsFile], cal_type: str):
        """
        Update master frame FITS header with comprehensive metadata.

        Args:
            master_path: Path to master frame file
            session: Source session
            files: List of input files
            cal_type: Type of calibration
        """
        try:
            from astropy.io import fits

            with fits.open(master_path, mode='update') as hdul:
                header = hdul[0].header

                # Basic master frame info
                header['IMAGETYP'] = f'Master {cal_type.title()}'
                header['MSTTYPE'] = cal_type.upper()
                header['NFILES'] = len(files)
                header['CREATOR'] = 'AstroFiler Advanced Master Manager'
                header['VERSION'] = '2.0.0'
                header['DATE'] = datetime.datetime.now(datetime.UTC).replace(tzinfo=None).isoformat()

                # Session information
                header['TELESCOP'] = session.fitsSessionTelescope
                header['INSTRUME'] = session.fitsSessionImager
                header['SESSID'] = str(session.fitsSessionId)

                # Equipment settings
                if session.fitsSessionExposure:
                    header['EXPTIME'] = session.fitsSessionExposure
                if session.fitsSessionFilter:
                    header['FILTER'] = session.fitsSessionFilter
                if session.fitsSessionBinningX:
                    header['XBINNING'] = session.fitsSessionBinningX
                if session.fitsSessionBinningY:
                    header['YBINNING'] = session.fitsSessionBinningY
                if session.fitsSessionCCDTemp:
                    header['CCD-TEMP'] = session.fitsSessionCCDTemp
                if session.fitsSessionGain:
                    header['GAIN'] = session.fitsSessionGain
                if session.fitsSessionOffset:
                    header['OFFSET'] = session.fitsSessionOffset

                # File statistics
                total_size = sum(os.path.getsize(f.fitsFileName) for f in files
                                 if f.fitsFileName and os.path.exists(f.fitsFileName))
                header['TOTSIZE'] = total_size

                # Add history
                header['HISTORY'] = f'Master {cal_type} created from {len(files)} frames'
                header['HISTORY'] = f'Source session: {session.fitsSessionId}'
                header['HISTORY'] = f'Processing date: {datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")}'

                # Add comment
                header['COMMENT'] = 'Created by AstroFiler Master Frame Manager v2.0'

        except Exception:
            logger.exception("Error updating master frame header")
