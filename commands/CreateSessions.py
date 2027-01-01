# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""
commands.create_sessions - Command line utility to create sessions for unassigned FITS files

This script creates both light sessions and calibration sessions for files that haven't been
assigned to sessions yet. It processes unassigned light frames and groups them by object,
then creates calibration sessions for bias, dark, and flat files.

Usage:
    python -m commands.create_sessions [options]

Options:
    -h, --help       Show this help message and exit
    -v, --verbose    Enable verbose logging
    -c, --config     Path to configuration file (default: astrofiler.ini in the AstroFiler config folder)
    -l, --lights     Only create light sessions
    -C, --calibs     Only create calibration sessions
    -r, --regenerate Clear all existing sessions first, then regenerate all session data
    -n, --new-only   Only create sessions for files without existing sessions
    -q, --update-quality Update quality metrics for all existing light sessions

Requirements:
    - astrofiler.ini configuration file (Options > Library)
    - Existing database with FITS files
    - Write permissions to database

Example:
    # Create both light and calibration sessions
    python -m commands.create_sessions

    # Create sessions with verbose output
    python -m commands.create_sessions -v

    # Only create light sessions
    python -m commands.create_sessions -l

    # Only create calibration sessions
    python -m commands.create_sessions -C

    # Regenerate all sessions (clear existing first)
    python -m commands.create_sessions -r

    # Only create sessions for unassigned files
    python -m commands.create_sessions -n

    # Update quality metrics for all existing sessions
    python -m commands.create_sessions -q
"""


import os
import argparse
import logging
import sys
from datetime import datetime

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # not first: astrofiler.py would shadow the package
import setup_path  # noqa: F401 - puts src/ on the import path
from astrofiler.core import fitsProcessing
from astrofiler.database import setup_database
from astrofiler.models import fitsFile as FitsFileModel
from astrofiler.models import fitsSession as FitsSessionModel

from commands._common import get_log_path, load_config


def setup_logging(verbose=False):
    """Setup logging configuration."""
    level = logging.DEBUG if verbose else logging.INFO
    format_str = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

    # Configure logging to both file and console - using central library.log
    logging.basicConfig(
        level=level,
        format=format_str,
        handlers=[
            logging.FileHandler(get_log_path(), mode='a', encoding='utf-8'),
            logging.StreamHandler(sys.stdout)
        ]
    )

    return logging.getLogger(__name__)

def create_light_sessions(processor, logger):
    """Create light sessions for unassigned files."""
    logger.info("Creating light sessions...")
    try:
        created_sessions = processor.createLightSessions(progress_callback=None)
        logger.info(f"Light sessions created: {len(created_sessions)}")
        # Quality metrics are automatically updated by createLightSessions
        return len(created_sessions)
    except Exception:
        logger.exception("Error creating light sessions")
        raise

def update_session_quality_metrics(processor, logger):
    """Update quality metrics for all existing light sessions."""
    logger.info("Updating quality metrics for all sessions...")
    try:
        # Get all light sessions (non-calibration)
        sessions = FitsSessionModel.select().where(
            (FitsSessionModel.is_auto_calibration == False) |
            (FitsSessionModel.is_auto_calibration.is_null())
        )

        session_ids = [str(s.fitsSessionId) for s in sessions]
        if not session_ids:
            logger.info("No light sessions found to update")
            return 0

        logger.info(f"Updating quality metrics for {len(session_ids)} sessions...")
        processor.session_processor.updateSessionQualityMetrics(session_ids)
        logger.info(f"Quality metrics updated for {len(session_ids)} sessions")
        return len(session_ids)
    except Exception:
        logger.exception("Error updating session quality metrics")
        raise

def create_calibration_sessions(processor, logger):
    """Create calibration sessions for unassigned files."""
    logger.info("Creating calibration sessions...")
    try:
        created_sessions = processor.createCalibrationSessions(progress_callback=None)
        logger.info(f"Calibration sessions created: {len(created_sessions)}")
        return len(created_sessions)
    except Exception:
        logger.exception("Error creating calibration sessions")
        raise

def clear_existing_sessions(logger):
    """Clear all existing sessions from the database."""
    logger.info("Clearing all existing sessions...")
    try:
        # Clear session references in files first to avoid foreign key constraints
        files_updated = FitsFileModel.update(fitsFileSession=None).execute()
        logger.info(f"Cleared session references from {files_updated} files")

        # Delete all sessions
        sessions_deleted = FitsSessionModel.delete().execute()
        logger.info(f"Deleted {sessions_deleted} existing sessions")

        return sessions_deleted
    except Exception:
        logger.exception("Error clearing existing sessions")
        raise

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Create sessions for unassigned FITS files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    python -m commands.create_sessions                # Create both types of sessions
    python -m commands.create_sessions -v            # Verbose output
    python -m commands.create_sessions -l            # Only light sessions
    python -m commands.create_sessions -C            # Only calibration sessions
    python -m commands.create_sessions -r            # Clear all sessions and regenerate
    python -m commands.create_sessions -n            # Only create sessions for unassigned files
    python -m commands.create_sessions -q            # Update quality metrics for existing sessions
        """
    )

    parser.add_argument('-v', '--verbose', action='store_true',
                        help='Enable verbose logging')
    parser.add_argument('-c', '--config', default=None,
                        help='Path to configuration file (default: astrofiler.ini in the AstroFiler config folder)')
    parser.add_argument('-l', '--lights', action='store_true',
                        help='Only create light sessions')
    parser.add_argument('-C', '--calibs', action='store_true',
                        help='Only create calibration sessions')
    parser.add_argument('-r', '--regenerate', action='store_true',
                        help='Clear all existing sessions first, then regenerate all session data')
    parser.add_argument('-n', '--new-only', action='store_true',
                        help='Only create sessions for files without existing sessions')
    parser.add_argument('-q', '--update-quality', action='store_true',
                        help='Update quality metrics for all existing light sessions')
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject option combinations that make no sense together (exits via ``parser.error``)."""
    if args.regenerate and (args.lights or args.calibs or args.new_only or args.update_quality):
        parser.error("--regenerate cannot be used with other options (regenerate always creates both types for all files)")
    if args.new_only and (args.lights or args.calibs):
        parser.error("--new-only cannot be used with --lights or --calibs (new-only always processes both types)")
    if args.update_quality and (args.lights or args.calibs or args.new_only or args.regenerate):
        parser.error("--update-quality must be used alone (only updates quality metrics for existing sessions)")


def _resolve_modes(args: argparse.Namespace, logger) -> tuple[bool, bool, bool]:
    """(create_lights, create_calibs, new_only_mode) for the chosen options."""
    if args.regenerate:  # overrides the other options
        logger.info("Regenerate mode: Will clear all existing sessions and recreate both light and calibration sessions")
        return True, True, False
    if args.new_only:
        logger.info("New-only mode: Will create sessions only for files without existing sessions")
        return True, True, True
    create_lights = not args.calibs  # Create lights unless only calibs requested
    create_calibs = not args.lights  # Create calibs unless only lights requested
    logger.info(f"Will create light sessions: {create_lights}")
    logger.info(f"Will create calibration sessions: {create_calibs}")
    return create_lights, create_calibs, False


def _count_unassigned_files(logger) -> int:
    """Number of live light + calibration files that have no session yet."""
    unassigned_light_count = FitsFileModel.select().where(
        FitsFileModel.fitsFileSession.is_null(),
        FitsFileModel.fitsFileType == 'LIGHT FRAME',
        FitsFileModel.fitsFileHidden == False
    ).count()

    unassigned_cal_count = FitsFileModel.select().where(
        FitsFileModel.fitsFileSession.is_null(),
        FitsFileModel.fitsFileType.in_(['BIAS FRAME', 'DARK FRAME', 'FLAT FIELD']),
        FitsFileModel.fitsFileHidden == False
    ).count()

    logger.info(f"Found {unassigned_light_count} unassigned light files and {unassigned_cal_count} unassigned calibration files")
    return unassigned_light_count + unassigned_cal_count


def _report_results(args: argparse.Namespace, logger, create_lights: bool, create_calibs: bool,
                    total_light_sessions: int, total_calib_sessions: int) -> int:
    """Log the outcome and return the process exit code (1 when nothing was created)."""
    logger.info("=== Session Creation Complete ===")
    if create_lights:
        logger.info(f"Light sessions created: {total_light_sessions}")
    if create_calibs:
        logger.info(f"Calibration sessions created: {total_calib_sessions}")

    total_sessions = total_light_sessions + total_calib_sessions

    if args.regenerate:
        logger.info("=== Session Regeneration Complete ===")
        logger.info("All existing sessions were cleared and recreated")
    elif args.new_only:
        logger.info("=== New-Only Session Creation Complete ===")
        logger.info("Sessions created only for files without existing sessions")

    if total_sessions == 0:
        if args.regenerate:
            logger.warning("No sessions were created after regeneration - no unassigned files found!")
        elif args.new_only:
            logger.info("No sessions were created - all files already have sessions assigned!")
        else:
            logger.warning("No sessions were created - all files may already be assigned!")
        return 1

    logger.info(f"Total sessions created: {total_sessions}")
    if args.regenerate:
        logger.info("Session regeneration completed successfully!")
    else:
        logger.info("Session creation completed successfully!")
    return 0


def _report_failure(e: Exception, verbose: bool, logger) -> int:
    """Show an unexpected error (database errors get a boxed message, no traceback) and return exit code 1."""
    from astrofiler.exceptions import DatabaseError

    if isinstance(e, DatabaseError):
        logger.error("Database error", exc_info=e)
        print(f"\n{'='*70}")
        print("DATABASE ERROR")
        print(f"{'='*70}")
        print(f"\n{e}\n")
        print(f"{'='*70}\n")
        return 1

    # For other exceptions, show traceback if verbose
    logger.error("Error during session creation", exc_info=e)
    if verbose:
        import traceback
        logger.error("".join(traceback.format_exception(e)), exc_info=e)
    else:
        print(f"\nError: {e}")
        print("Use -v/--verbose for detailed error information")
    return 1


def main():
    """Main function to create sessions from command line."""
    parser = _build_parser()
    args = parser.parse_args()
    _validate_args(parser, args)

    # Setup logging
    logger = setup_logging(args.verbose)

    try:
        logger.info("=== AstroFiler Session Creator Starting ===")
        logger.info(f"Started at: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M:%S')}")

        # Load configuration
        logger.info(f"Loading configuration from: {args.config or 'astrofiler.ini'}")
        load_config(args.config)

        # Setup database
        logger.info("Setting up database...")
        setup_database()

        # Create processor instance
        processor = fitsProcessing()

        # Handle update-quality flag
        if args.update_quality:
            logger.info("Update-quality mode: Will update quality metrics for all existing sessions")
            sessions_updated = update_session_quality_metrics(processor, logger)
            logger.info("=== Quality Metrics Update Complete ===")
            logger.info(f"Updated quality metrics for {sessions_updated} sessions")
            return 0

        create_lights, create_calibs, new_only_mode = _resolve_modes(args, logger)

        # Check for unassigned files in new-only mode
        if new_only_mode and _count_unassigned_files(logger) == 0:
            logger.info("No unassigned files found - all files already have sessions assigned")
            return 0

        # Clear existing sessions if regenerate flag is set
        if args.regenerate:
            clear_existing_sessions(logger)

        total_light_sessions = create_light_sessions(processor, logger) if create_lights else 0
        total_calib_sessions = create_calibration_sessions(processor, logger) if create_calibs else 0

        return _report_results(args, logger, create_lights, create_calibs, total_light_sessions, total_calib_sessions)

    except KeyboardInterrupt:
        logger.info("Operation cancelled by user (Ctrl+C)")
        return 1
    except Exception as e:
        return _report_failure(e, args.verbose, logger)


if __name__ == "__main__":
    sys.exit(main())
