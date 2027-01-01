# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""
commands.download - Command line utility to download files from smart telescopes

This script connects to smart telescopes and downloads FITS files to the incoming folder.
Supports SeeStar, StellarMate, DWARF, Celestron Origin and SFTP servers (SMB, FTP and SFTP).

Usage:
    python -m commands.download [options]

Options:
    -h, --help              Show this help message and exit
    -v, --verbose           Enable verbose logging
    -c, --config            Path to configuration file (default: astrofiler.ini in the AstroFiler config folder)
    -t, --telescope TYPE    Telescope type: SeeStar, StellarMate, DWARF 3, Celestron Origin, SFTP
    -H, --hostname HOST     Hostname or IP address of telescope
    -n, --network RANGE     Network range to scan (e.g., 192.168.1.0/24)
    -d, --destination DIR   Download destination folder
    --delete                Delete files from telescope after download
    --dry-run               Show what would be downloaded without downloading

Telescope Types:
    SeeStar     - SeeStar S50 smart telescope (SMB protocol)
    StellarMate - StellarMate device (SMB protocol)
    DWARF 3     - DWARF 3 / DWARF Mini smart telescope (FTP protocol)
    Celestron Origin - Celestron Origin smart telescope (anonymous FTP; address from --hostname or Options > Library)
    SFTP        - any SFTP server (needs --hostname; account, key and folder come from Options > Library)

Examples:
    # Download from SeeStar with auto-discovery
    python -m commands.download -t SeeStar -v

    # Download from DWARF 3 at default IP
    python -m commands.download -t "DWARF 3" -v

    # Download from StellarMate at specific IP
    python -m commands.download -t StellarMate -H 192.168.1.100

    # Dry run to see what files are available
    python -m commands.download -t SeeStar --dry-run -v
"""

import argparse
import configparser
import logging
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # not first: astrofiler.py would shadow the package
import setup_path  # noqa: F401 - puts src/ on the import path
from astrofiler.core import fitsProcessing
from astrofiler.models import Mapping as MappingModel
from astrofiler.services.telescope import SmartTelescopeManager
from astropy.io import fits as astropy_fits

from commands._common import get_log_path, load_config


def apply_mappings_to_fits(file_path):
    """
    Apply header mappings to a FITS file before registration.

    This function reads the FITS header, applies any defined mappings
    from the database, and updates the FITS file with the new values.
    This ensures files are named correctly during registration.

    Args:
        file_path: Path to the FITS file

    Returns:
        bool: True if any mappings were applied, False otherwise
    """
    logger = logging.getLogger(__name__)

    try:
        # Get all mappings from database
        mappings = list(MappingModel.select())

        if not mappings:
            logger.debug(f"No mappings defined, skipping header mapping for {os.path.basename(file_path)}")
            return False

        # Open FITS file and apply mappings
        changes_made = False
        with astropy_fits.open(file_path, mode='update') as hdul:
            header = hdul[0].header

            # Apply each mapping
            for mapping in mappings:
                card = mapping.card
                current = mapping.current
                replace = mapping.replace

                # Skip if no replacement value
                if not replace:
                    continue

                # Check if this card exists in the header
                if card in header:
                    header_value = str(header[card]).strip()

                    # Check if the current value matches (or if current is None/empty for default mapping)
                    if current:
                        # Specific value mapping (including "Unknown" mappings)
                        if header_value.upper() == current.upper():
                            header[card] = replace
                            logger.info(f"Applied mapping to {os.path.basename(file_path)}: {card} '{current}' -> '{replace}'")
                            changes_made = True
                    else:
                        # Default mapping for null/empty values - replace if current value is empty/none
                        if not header_value or header_value.upper() in ['', 'NONE', 'NULL', 'UNKNOWN']:
                            header[card] = replace
                            logger.info(f"Applied default mapping to {os.path.basename(file_path)}: {card} (empty/unknown) -> '{replace}'")
                            changes_made = True
                else:
                    # Card doesn't exist in header
                    if not current or current == '':
                        # We have a default mapping (empty current) and card is missing - add it
                        header[card] = replace
                        header.comments[card] = 'Added via AstroFiler mapping'
                        logger.info(f"Added missing card to {os.path.basename(file_path)}: {card} -> '{replace}'")
                        changes_made = True
                    elif current.upper() == 'UNKNOWN':
                        # We have an "Unknown" mapping and card is missing - treat missing as Unknown
                        header[card] = replace
                        header.comments[card] = 'Added via AstroFiler mapping'
                        logger.info(f"Added missing card (Unknown mapping) to {os.path.basename(file_path)}: {card} -> '{replace}'")
                        changes_made = True

            if changes_made:
                hdul.flush()

        return changes_made

    except Exception:
        logger.exception(f"Error applying mappings to {file_path}")
        return False

def setup_logging(verbose=False):
    """Configure logging based on verbosity level."""
    level = logging.DEBUG if verbose else logging.INFO

    # Configure root logger - using central library.log
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.FileHandler(get_log_path(), mode='a', encoding='utf-8'),
            logging.StreamHandler(sys.stdout)
        ]
    )

    # Reduce noise from some libraries
    logging.getLogger('urllib3').setLevel(logging.WARNING)
    logging.getLogger('SMB').setLevel(logging.WARNING)

def get_destination_folder(config, override_path=None):
    """Get destination folder from config or override."""
    if override_path:
        return override_path

    try:
        source_folder = config.get('DEFAULT', 'source')
        if not source_folder:
            raise ValueError("source folder not configured")
        return source_folder
    except (configparser.NoOptionError, configparser.NoSectionError) as exc:
        raise ValueError("source folder not found in configuration") from exc

def download_files(telescope_type, hostname, network, destination, delete_files=False, dry_run=False):
    """Download files from smart telescope."""
    logger = logging.getLogger(__name__)

    # Initialize smart telescope manager
    manager = SmartTelescopeManager()

    logger.info(f"Starting download from {telescope_type} telescope")

    # Find telescope
    if hostname:
        logger.info(f"Using provided hostname: {hostname}")
        ip, error = manager.find_telescope(telescope_type, hostname=hostname)
    else:
        logger.info(f"Scanning network for {telescope_type} telescope...")
        ip, error = manager.find_telescope(telescope_type, network_range=network)

    if error:
        logger.error(f"Failed to find telescope: {error}")
        return False

    if not ip:
        logger.error(f"No {telescope_type} telescope found")
        return False

    logger.info(f"Found {telescope_type} telescope at {ip}")

    # Get file list
    logger.info("Scanning for FITS files...")
    fits_files, error = manager.get_fits_files(telescope_type, ip)

    if error:
        logger.error(f"Failed to get file list: {error}")
        return False

    if not fits_files:
        logger.info("No FITS files found on telescope")
        return True

    logger.info(f"Found {len(fits_files)} FITS files")

    if dry_run:
        logger.info("DRY RUN - Files that would be downloaded:")
        for i, file_info in enumerate(fits_files, 1):
            size_mb = file_info.get('size', 0) / (1024 * 1024)
            logger.info(f"  {i:3d}. {file_info['name']} ({size_mb:.1f} MB)")
        return True

    # Create destination directory if it doesn't exist
    os.makedirs(destination, exist_ok=True)

    # Download files
    downloaded_count = 0
    failed_count = 0
    registered_count = 0

    for i, file_info in enumerate(fits_files, 1):
        file_name = file_info['name']
        logger.info(f"Downloading {i}/{len(fits_files)}: {file_name}")

        # Create local file path, preserving the telescope's folder structure
        local_dir = os.path.join(destination, file_info.get('folder_name', 'unknown'))
        os.makedirs(local_dir, exist_ok=True)
        local_path = os.path.join(local_dir, file_name)

        # Download file
        success, error = manager.download_file(telescope_type, ip, file_info, local_path)

        if success:
            downloaded_count += 1
            logger.info(f"Downloaded: {file_name}")

            # Unzip if necessary
            if file_name.lower().endswith('.zip'):
                try:
                    import zipfile
                    zip_dir = os.path.dirname(local_path)
                    zip_to_delete = local_path

                    with zipfile.ZipFile(local_path, 'r') as zip_ref:
                        file_list = zip_ref.namelist()
                        zip_ref.extractall(zip_dir)

                        # Find extracted FITS files
                        for extracted_file in file_list:
                            if extracted_file.lower().endswith(('.fit', '.fits')):
                                extracted_path = os.path.join(zip_dir, extracted_file)
                                if os.path.exists(extracted_path):
                                    logger.info(f"Extracted: {extracted_file}")
                                    local_path = extracted_path
                                    break

                    # Remove zip file after the ZipFile is closed (Windows-friendly)
                    try:
                        os.remove(zip_to_delete)
                    except Exception as e:
                        logger.warning(f"Could not remove zip file {zip_to_delete}: {e}")

                except Exception as e:
                    logger.warning(f"Error extracting {file_name}: {e}")

            # Apply mappings to FITS header before registration
            if local_path.lower().endswith(('.fit', '.fits')):
                try:
                    apply_mappings_to_fits(local_path)
                except Exception as e:
                    logger.warning(f"Error applying mappings to {file_name}: {e}")

            # Register in database
            try:
                processor = fitsProcessing()
                root_dir = os.path.dirname(local_path)
                file_name_only = os.path.basename(local_path)

                registered_id = processor.registerFitsImage(
                    root_dir, file_name_only, moveFiles=True, precalibrated=telescope_type == 'SeeStar')
                if registered_id:
                    registered_count += 1
                    logger.info(f"Registered in database: {file_name_only}")

            except Exception as e:
                logger.warning(f"Failed to register {file_name_only}: {e}")

            # Delete from telescope if requested
            if delete_files:
                delete_success, delete_error = manager.delete_file(telescope_type, ip, file_info)
                if delete_success:
                    logger.info(f"Deleted from telescope: {file_name}")
                else:
                    logger.warning(f"Failed to delete {file_name}: {delete_error}")

        else:
            failed_count += 1
            logger.error(f"Failed to download {file_name}: {error}")

    manager.close_sftp_sessions()
    logger.info(f"Download completed: {downloaded_count} downloaded, {registered_count} registered, {failed_count} failed")
    return failed_count == 0

def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Download files from smart telescopes",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )

    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Enable verbose logging')
    parser.add_argument('-c', '--config', default=None,
                        help='Path to configuration file (default: astrofiler.ini in the AstroFiler config folder)')
    parser.add_argument('-t', '--telescope', required=True,
                        choices=['SeeStar', 'StellarMate', 'DWARF 3', 'Celestron Origin', 'SFTP'],
                        help='Telescope type')
    parser.add_argument('-H', '--hostname',
                        help='Hostname or IP address of telescope')
    parser.add_argument('-n', '--network',
                        help='Network range to scan (e.g., 192.168.1.0/24)')
    parser.add_argument('-d', '--destination',
                        help='Download destination folder')
    parser.add_argument('--delete', action='store_true',
                        help='Delete files from telescope after download')
    parser.add_argument('--dry-run', action='store_true',
                        help='Show what would be downloaded without downloading')

    args = parser.parse_args()

    # Setup logging
    setup_logging(args.verbose)
    logger = logging.getLogger(__name__)

    try:
        # Load configuration
        config = load_config(args.config)
        logger.info(f"Loaded configuration from {args.config or 'astrofiler.ini'}")

        # Get destination folder
        destination = get_destination_folder(config, args.destination)
        logger.info(f"Destination folder: {destination}")

        # Download files
        success = download_files(
            telescope_type=args.telescope,
            hostname=args.hostname,
            network=args.network,
            destination=destination,
            delete_files=args.delete,
            dry_run=args.dry_run
        )

        if success:
            logger.info("Download operation completed successfully")
            return 0
        else:
            logger.error("Download operation failed")
            return 1

    except Exception:
        logger.exception("Error")
        if args.verbose:
            import traceback
            traceback.print_exc()
        return 1

if __name__ == "__main__":
    sys.exit(main())
