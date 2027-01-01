# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""
XISF file format handler for AstroFiler.

Converts XISF files to FITS format for processing.
"""

import logging
import os

from ....exceptions import FileProcessingError
from ....types import FilePath
from .. import BaseFileFormatHandler

logger = logging.getLogger(__name__)


class XisfFileHandler(BaseFileFormatHandler):
    """Handler for XISF format files."""

    def _get_supported_extensions(self) -> list[str]:
        """XISF file extensions."""
        return ['.xisf']

    def get_format_name(self) -> str:
        """Format name for XISF files."""
        return "XISF"

    def _process_file_internal(self, file_path: FilePath) -> FilePath:
        """
        Convert XISF file to FITS format.

        Args:
            file_path: Path to XISF file

        Returns:
            Path to converted FITS file

        Raises:
            FileProcessingError: If conversion fails or XISF support not available
        """
        try:
            from ....file_formats.xisfFile import XISFConverter
        except ImportError as exc:
            raise FileProcessingError(
                "XISF conversion not available. Install xisfFile package.",
                file_path=str(file_path),
                error_code="XISF_SUPPORT_MISSING"
            ) from exc

        try:
            # Create output path
            fits_path = os.path.splitext(file_path)[0] + '.fits'

            # Convert the file
            # XISFConverter reads the file in its constructor and convert_to_fits() returns the path it wrote
            written = XISFConverter(str(file_path)).convert_to_fits(fits_path)

            if written and os.path.exists(written):
                logger.info(f"Successfully converted XISF to FITS: {written}")
                return written
            raise FileProcessingError(
                "XISF conversion failed - no FITS file was written",
                file_path=str(file_path),
                error_code="XISF_CONVERSION_FAILED"
            )

        except FileProcessingError:
            # Re-raise our custom exceptions
            raise
        except Exception as e:
            raise FileProcessingError(
                f"Error during XISF conversion: {e}",
                file_path=str(file_path),
                error_code="XISF_CONVERSION_ERROR"
            ) from e
