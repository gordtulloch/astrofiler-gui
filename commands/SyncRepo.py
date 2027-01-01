# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""
commands.sync_repo - Command line utility to synchronize repository database with existing files

This script scans the repository folder for existing FITS and XISF files and updates the database
to match the actual files on disk. It does not move any files but ensures the database accurately
reflects what's currently in the repository.

Usage:
    python -m commands.sync_repo [options]

Options:
    -h, --help      Show this help message and exit
    -v, --verbose   Enable verbose logging
    -c, --config    Path to configuration file (default: astrofiler.ini in the AstroFiler config folder)
    -r, --repo      Override repository folder path
    -n, --clear     Clear database before sync (recommended for clean sync)

Requirements:
    - astrofiler.ini configuration file (Options > Library)
    - Valid repository folder path
    - Write permissions to repository folder

Example:
    # Sync repository with default settings
    python -m commands.sync_repo

    # Sync with verbose output and clear database first
    python -m commands.sync_repo -v -n

    # Sync with custom config file
    python -m commands.sync_repo -c /path/to/config.ini

    # Sync specific repository folder
    python -m commands.sync_repo -r /path/to/repository
"""

import argparse
import logging
import os
import sys
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # not first: astrofiler.py would shadow the package
import setup_path  # noqa: F401 - puts src/ on the import path
from astrofiler.core import fitsProcessing
from astrofiler.core.reconcile import reconcile
from astrofiler.database import setup_database

from commands._common import get_log_path, load_config


def setup_logging(verbose=False):
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    format_str = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

    # Configure logging - using central library.log
    logging.basicConfig(
        level=level,
        format=format_str,
        handlers=[
            logging.FileHandler(get_log_path(), mode='a', encoding='utf-8'),
            logging.StreamHandler(sys.stdout)
        ]
    )

    return logging.getLogger(__name__)

def validate_paths(repo_folder):
    """Validate repository folder path."""
    if not os.path.exists(repo_folder):
        raise FileNotFoundError(f"Repository folder does not exist: {repo_folder}")

    # Check write permissions
    if not os.access(repo_folder, os.W_OK):
        raise PermissionError(f"No write permission for repository folder: {repo_folder}")

def main():
    """Main function to sync repository database from command line."""
    parser = argparse.ArgumentParser(
        description="Synchronize repository database with existing FITS and XISF files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python -m commands.sync_repo                     # Sync with default settings
    python -m commands.sync_repo -v                  # Verbose output
    python -m commands.sync_repo -c custom.ini       # Custom config file
    python -m commands.sync_repo -r /path/to/repo    # Override repository folder
        """
    )

    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Enable verbose logging')
    parser.add_argument('-c', '--config', default=None,
                        help='Path to configuration file (default: astrofiler.ini in the AstroFiler config folder)')
    parser.add_argument('-r', '--repo',
                        help='Override repository folder path')
    parser.add_argument('-n', '--clear', action='store_true',
                        help="Accepted for old scripts; the catalog is no longer cleared")

    args = parser.parse_args()

    # Setup logging
    logger = setup_logging(args.verbose)

    try:
        logger.info("=== AstroFiler Repository Sync Starting ===")
        logger.info(f"Started at: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}")


        # Load configuration
        logger.info(f"Loading configuration from: {args.config or 'astrofiler.ini'}")
        config = load_config(args.config)

        # Get repository folder path
        repo_folder = args.repo or config.get('DEFAULT', 'repo', fallback='.')

        # Convert to absolute path
        repo_folder = os.path.abspath(repo_folder)

        logger.info(f"Repository folder: {repo_folder}")

        # Validate paths
        validate_paths(repo_folder)

        # Setup database
        logger.info("Setting up database...")
        setup_database()

        if args.clear:
            logger.warning("--clear no longer clears the catalog: records are kept so that hidden frames and "
                           "their history are not lost. Syncing without clearing.")

        # Create processor instance
        processor = fitsProcessing()

        # Override repository folder path if specified
        if args.repo:
            processor.repoFolder = repo_folder

        logger.info("Starting repository sync...")
        report = reconcile(processor.file_processor)

        logger.info("=== Repository Sync Complete ===\n%s", report.summary())
        if report.details():
            logger.info(report.details())
        if not report.scanned:
            logger.warning("No FITS or XISF files found to synchronize!")
            return 1
        return 0

    except KeyboardInterrupt:
        logger.info("Operation cancelled by user (Ctrl+C)")
        return 1
    except Exception:
        logger.exception("Error during repository sync")
        if args.verbose:
            import traceback
            logger.exception(traceback.format_exc())
        return 1

if __name__ == "__main__":
    sys.exit(main())
