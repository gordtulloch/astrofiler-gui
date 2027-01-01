# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""The Sessions screen's bulk actions: clear, link, auto-calibrate and regenerate sessions."""

from __future__ import annotations

import logging
import os
import re
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog

from astrofiler.core import fitsProcessing
from astrofiler.models import Masters
from astrofiler.models import fitsFile as FitsFileModel
from astrofiler.models import fitsSession as FitsSessionModel

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from PySide6.QtWidgets import (
        QWidget as _MixinBase,  # type checkers see a widget (it is mixed into one)
    )
else:
    _MixinBase = object




_MASTER_SESSION_NAMES = {'bias': 'Bias', 'dark': 'Dark', 'flat': 'Flat', 'flatdark': 'FlatDark'}


def _same(a, b) -> bool:
    """Whether two catalogued settings are the same, as numbers when both are (``"10.0"`` and ``10``)."""
    try:
        return abs(float(a) - float(b)) < 1e-6
    except (TypeError, ValueError):
        return str(a or "") == str(b or "")


def _frames_by_session() -> dict[str, set]:
    sessions: dict = {}
    for file_id, sid in FitsFileModel.select(FitsFileModel.fitsFileId, FitsFileModel.fitsFileSession).where(
            FitsFileModel.fitsFileSession.is_null(False)).tuples():
        sessions.setdefault(str(sid), set()).add(file_id)
    return sessions


def _session_for_master(master, sessions: list, frames: dict) -> str | None:
    """The one session *master* was evidently built from, judged by its settings and the date in its file name:
    for a master whose source session is already gone, with nothing left to say which frames it had."""
    dates = re.findall(r"-(\d{8})(?=[-_.])", os.path.basename(master.master_path or ""))
    if not dates:
        return None
    kind = str(master.master_type or "").lower()
    found = [
        str(s.fitsSessionId) for s in sessions
        if s.fitsSessionObjectName == _MASTER_SESSION_NAMES.get(kind)
        and str(s.fitsSessionDate or "").replace("-", "") == dates[-1]
        and _same(s.fitsSessionTelescope, master.telescope) and _same(s.fitsSessionImager, master.instrument)
        and _same(s.fitsSessionBinningX, master.binning_x) and _same(s.fitsSessionBinningY, master.binning_y)
        and (kind not in ('dark', 'flatdark') or _same(s.fitsSessionExposure, master.exposure_time))
        and (kind != 'flat' or _same(s.fitsSessionFilter, master.filter_name))
    ]
    if len(found) > 1:
        found = [sid for sid in found if len(frames.get(sid, ())) == master.file_count]
    return found[0] if len(found) == 1 else None


class SessionsRegenerateMixin(_MixinBase):
    """The Sessions screen's bulk actions: clear, link, auto-calibrate and regenerate sessions."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """Type checking only: the attributes this mixin uses are supplied by the class it is mixed into."""

    def clear_sessions(self):
        """Clear all Session records from the database and refresh the display."""
        try:
            logger.info("Clearing all sessions from database")

            # Clear session references in files first to avoid foreign key constraints
            FitsFileModel.update(fitsFileSession=None).execute()

            # Delete all sessions
            deleted_count = FitsSessionModel.delete().execute()

            logger.info(f"Cleared {deleted_count} sessions from database")

            # Refresh the display
            self.load_sessions_data()

            QMessageBox.information(self, "Sessions Cleared",
                                  f"Successfully cleared {deleted_count} sessions from the database.")

        except Exception as e:
            logger.exception("Error clearing sessions")
            QMessageBox.critical(self, "Error", f"Failed to clear sessions: {e}")

    def link_sessions(self):
        """Link calibration sessions to light sessions with progress dialog."""
        try:
            logger.info("Starting session linking")

            # Create progress dialog
            progress_dialog = QProgressDialog("Initializing...", "Cancel", 0, 100, self)
            progress_dialog.setWindowTitle("Linking Sessions")
            progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
            progress_dialog.setMinimumDuration(0)  # Show immediately
            progress_dialog.setValue(0)
            progress_dialog.show()
            QApplication.processEvents()

            # Create the processor
            processor = fitsProcessing()

            # Define progress callback
            def progress_callback(current, total, description):
                if progress_dialog.wasCanceled():
                    return False

                if total > 0:
                    progress = int((current / total) * 100)
                    progress_dialog.setValue(progress)
                    progress_dialog.setLabelText(f"Linking sessions {current}/{total}: {description}")
                else:
                    progress_dialog.setLabelText(f"Processing: {description}")

                QApplication.processEvents()
                return not progress_dialog.wasCanceled()

            # Run the session linking
            updated_sessions = processor.linkSessions(progress_callback)

            progress_dialog.close()

            if progress_dialog.wasCanceled():
                logger.info("Session linking cancelled by user")
                QMessageBox.information(self, "Cancelled", "Session linking was cancelled.")
                return

            # Refresh the display
            self.load_sessions_data()

            logger.info(f"Linked {len(updated_sessions)} sessions")
            QMessageBox.information(self, "Sessions Linked",
                                  f"Successfully linked {len(updated_sessions)} light sessions with calibration sessions.")

        except Exception as e:
            if 'progress_dialog' in locals():
                progress_dialog.close()
            logger.exception("Error linking sessions")
            QMessageBox.critical(self, "Error", f"Failed to link sessions: {e}")

    def run_auto_calibration(self):
        """Run the auto-calibration workflow with customizable operation selection"""
        try:
            from .auto_calibration_dialog import AutoCalibrationDialog

            # Create and show the workflow selection dialog
            dialog = AutoCalibrationDialog(self)
            dialog.exec()

            # Always refresh: the dialog never calls accept() (Close and the window X both end as
            # "rejected"), and masters may have been created even if the user cancelled part-way,
            # so keying the refresh on Accepted meant the Sessions view never showed new masters.
            self.load_sessions_data()

        except Exception as e:
            logger.exception("Error running auto-calibration workflow")
            QMessageBox.critical(self, "Error", f"Failed to run auto-calibration workflow:\n\n{e}")

    def regenerate_sessions(self):
        """Regenerate all sessions: Clear → Update Lights → Update Calibrations → Link Sessions"""
        try:
            # Ask user to choose regeneration mode
            msg_box = QMessageBox(self)
            msg_box.setWindowTitle("Regenerate Sessions")
            msg_box.setText("Choose session regeneration mode:")
            msg_box.setDetailedText(
                "All Sessions: Clear all existing sessions and recreate them from all FITS files.\n\n"
                "New Only: Only create sessions for FITS files that don't currently have a session assigned."
            )

            all_button = msg_box.addButton("All Sessions", QMessageBox.AcceptRole)
            new_only_button = msg_box.addButton("New Only", QMessageBox.AcceptRole)
            cancel_button = msg_box.addButton("Cancel", QMessageBox.RejectRole)

            msg_box.setDefaultButton(new_only_button)
            msg_box.exec()

            clicked_button = msg_box.clickedButton()

            if clicked_button == cancel_button:
                return
            elif clicked_button == all_button:
                # Confirm the destructive operation
                reply = QMessageBox.question(self, "Confirm Regenerate All",
                                           "This will clear ALL existing sessions and recreate them from FITS files.\n\n"
                                           "Are you sure you want to continue?",
                                           QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                           QMessageBox.StandardButton.No)

                if reply != QMessageBox.StandardButton.Yes:
                    return

                # Call the full regeneration method (existing behavior)
                self._do_regenerate_sessions()
            elif clicked_button == new_only_button:
                # Call the new-only regeneration method
                self._do_regenerate_sessions_new_only(show_user_messages=True)

        except Exception as e:
            logger.exception("Error in regenerate_sessions")
            QMessageBox.critical(self, "Error", f"Session regeneration failed: {e}")

    def _thumbnails_by_frames(self) -> dict[str, set]:
        """``{thumbnail file: ids of its session's frames}``. A thumbnail is named after its session's ID, and
        regenerating every session gives each a new one, so the frames are what identify it."""
        found = {}
        for session in FitsSessionModel.select():
            path = self._get_thumbnail_path(str(session.fitsSessionId))
            if path and os.path.exists(path):
                frames = FitsFileModel.select(FitsFileModel.fitsFileId).where(
                    FitsFileModel.fitsFileSession == session.fitsSessionId)
                found[path] = {f.fitsFileId for f in frames}
        return found

    def _restore_thumbnails(self, remembered: dict[str, set]) -> None:
        """LIB-290: give each thumbnail to the new session holding most of its old session's frames, which keeps
        a stretch set by hand. A light session still without one gets one from its stack, if it has a stack."""
        sessions: dict = {}
        for row in FitsFileModel.select(FitsFileModel.fitsFileId, FitsFileModel.fitsFileSession).where(
                FitsFileModel.fitsFileSession.is_null(False)).tuples():
            sessions.setdefault(str(row[1]), set()).add(row[0])

        matches = sorted(((len(old & new), path, sid) for path, old in remembered.items()
                          for sid, new in sessions.items() if old & new), reverse=True)
        moved: set = set()
        for _count, path, sid in matches:
            target = self._get_thumbnail_path(sid)
            if path in moved or os.path.exists(target) or not os.path.exists(path):
                continue
            os.replace(path, target)
            moved.add(path)

        from astrofiler.core.master_manager import get_master_manager
        for session in FitsSessionModel.select():
            sid, name = str(session.fitsSessionId), session.fitsSessionObjectName or "Unknown"
            target = self._get_thumbnail_path(sid)
            if name in ('Bias', 'Dark', 'Flat', 'FlatDark') or not target or os.path.exists(target):
                continue
            folder = self._get_session_stack_output_dir(session)
            stack = self._find_best_stack_for_session(session, name, folder) if folder else ""
            if stack:
                get_master_manager()._write_light_session_thumbnail(stack, sid)
                QApplication.processEvents()

    def _master_sources_by_frames(self) -> dict[int, set]:
        """``{master: ids of its source session's frames}``, to find the session again under its new ID."""
        frames = _frames_by_session()
        return {m.id: frames[str(m.source_session_id)]
                for m in Masters.select().where(Masters.source_session_id.is_null(False))
                if str(m.source_session_id) in frames}

    def _restore_master_sources(self, remembered: dict[int, set]) -> None:
        """LIB-280: point each master whose source session no longer exists at the one that replaced it, so that
        View Master and the calibration status still find it."""
        sessions = list(FitsSessionModel.select())
        ids = {str(s.fitsSessionId) for s in sessions}
        frames = _frames_by_session()
        for master in Masters.select().where(Masters.source_session_id.is_null(False)):
            if str(master.source_session_id) in ids:
                continue
            old = remembered.get(master.id)
            if old:
                best = max(frames, key=lambda sid: len(old & frames[sid]), default=None)
                source = best if best and old & frames[best] else None
            else:
                source = _session_for_master(master, sessions, frames)
            if source:
                master.source_session_id = source
                master.save()
            else:
                logger.warning("No session found for the source of master %s", master.master_path)

    def _do_regenerate_sessions(self):
        """Internal method that performs the actual session regeneration without confirmation dialog"""
        try:
            logger.info("Starting complete session regeneration")

            # Step 1: Clear all existing sessions
            logger.info("Step 1: Clearing existing sessions")
            try:
                thumbnails = self._thumbnails_by_frames()
                master_sources = self._master_sources_by_frames()

                # Clear session references in files first to avoid foreign key constraints
                FitsFileModel.update(fitsFileSession=None).execute()

                # Delete all sessions
                deleted_count = FitsSessionModel.delete().execute()
                logger.info(f"Cleared {deleted_count} existing sessions")

                # Refresh display immediately to show empty sessions
                self.load_sessions_data()
                QApplication.processEvents()

            except Exception as e:
                logger.exception("Error clearing sessions")
                QMessageBox.critical(self, "Error", f"Failed to clear existing sessions: {e}")
                return

            # Step 2: Create light sessions
            logger.info("Step 2: Creating light sessions")
            light_sessions = []
            try:
                progress_dialog = QProgressDialog("Creating light sessions...", "Cancel", 0, 100, self)
                progress_dialog.setWindowTitle("Regenerating Sessions - Step 2/4")
                progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
                progress_dialog.setMinimumDuration(0)
                progress_dialog.setValue(0)
                progress_dialog.show()
                QApplication.processEvents()

                processor = fitsProcessing()

                # Track if operation was cancelled
                was_cancelled = False

                def light_progress_callback(current, total, description):
                    nonlocal was_cancelled
                    if was_cancelled:
                        return False
                    if progress_dialog.wasCanceled():
                        was_cancelled = True
                        return False
                    if total > 0:
                        progress = int((current / total) * 100)
                        progress_dialog.setValue(progress)
                        # Extract filename from full path in description
                        filename = os.path.basename(description) if description else ""
                        progress_dialog.setLabelText(f"Light sessions {current}/{total}: {filename}")
                    QApplication.processEvents()
                    return True

                light_sessions = processor.createLightSessions(light_progress_callback)
                progress_dialog.close()

                try:        # before the cancel check: what has been recreated keeps its thumbnail
                    self._restore_thumbnails(thumbnails)
                except Exception:
                    logger.exception("Could not restore the session thumbnails")

                if was_cancelled:
                    logger.info("Session regeneration cancelled during light sessions creation")
                    QMessageBox.information(self, "Cancelled", "Session regeneration was cancelled.")
                    return

                logger.info(f"Created {len(light_sessions)} light sessions")

            except Exception as e:
                if 'progress_dialog' in locals():
                    progress_dialog.close()
                logger.exception("Error creating light sessions")
                QMessageBox.critical(self, "Error", f"Failed to create light sessions: {e}")
                return

            # Step 3: Create calibration sessions
            logger.info("Step 3: Creating calibration sessions")
            cal_sessions = []
            try:
                progress_dialog = QProgressDialog("Creating calibration sessions...", "Cancel", 0, 100, self)
                progress_dialog.setWindowTitle("Regenerating Sessions - Step 3/4")
                progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
                progress_dialog.setMinimumDuration(0)
                progress_dialog.setValue(0)
                progress_dialog.show()
                QApplication.processEvents()

                # Track if operation was cancelled
                was_cancelled = False

                def cal_progress_callback(current, total, description):
                    nonlocal was_cancelled
                    if was_cancelled:
                        return False
                    if progress_dialog.wasCanceled():
                        was_cancelled = True
                        return False
                    if total > 0:
                        progress = int((current / total) * 100)
                        progress_dialog.setValue(progress)
                        # Extract filename from description (format: "Type: /path/to/file")
                        if ": " in description:
                            file_type, file_path = description.split(": ", 1)
                            filename = os.path.basename(file_path)
                            display_text = f"{file_type}: {filename}"
                        else:
                            display_text = os.path.basename(description) if description else ""
                        progress_dialog.setLabelText(f"Calibration sessions {current}/{total}: {display_text}")
                    QApplication.processEvents()
                    return True

                cal_sessions = processor.createCalibrationSessions(cal_progress_callback)
                progress_dialog.close()

                try:
                    self._restore_master_sources(master_sources)
                except Exception:
                    logger.exception("Could not reconnect the masters to their sessions")

                if was_cancelled:
                    logger.info("Session regeneration cancelled during calibration sessions creation")
                    QMessageBox.information(self, "Cancelled", "Session regeneration was cancelled.")
                    return

                logger.info(f"Created {len(cal_sessions)} calibration sessions")

            except Exception as e:
                if 'progress_dialog' in locals():
                    progress_dialog.close()
                logger.exception("Error creating calibration sessions")
                QMessageBox.critical(self, "Error", f"Failed to create calibration sessions: {e}")
                return

            # Step 4: Link sessions
            logger.info("Step 4: Linking Master sessions")
            linked_sessions = []
            try:
                progress_dialog = QProgressDialog("Linking Master sessions...", "Cancel", 0, 100, self)
                progress_dialog.setWindowTitle("Regenerating Sessions - Step 4/4")
                progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
                progress_dialog.setMinimumDuration(0)
                progress_dialog.setValue(0)
                progress_dialog.show()
                QApplication.processEvents()

                # Track if operation was cancelled
                was_cancelled = False

                def link_progress_callback(current, total, description):
                    nonlocal was_cancelled
                    if was_cancelled:
                        return False
                    if progress_dialog.wasCanceled():
                        was_cancelled = True
                        return False
                    if total > 0:
                        progress = int((current / total) * 100)
                        progress_dialog.setValue(progress)
                        # For linking, description should be object names, but handle file paths just in case
                        display_text = os.path.basename(description) if description and os.path.sep in description else description
                        progress_dialog.setLabelText(f"Linking {current}/{total}: {display_text}")
                    QApplication.processEvents()
                    return True

                linked_sessions = processor.linkSessions(link_progress_callback)
                progress_dialog.close()

                if was_cancelled:
                    logger.info("Session regeneration cancelled during linking")
                    QMessageBox.information(self, "Cancelled", "Session regeneration was cancelled.")
                    return

                logger.info(f"Linked {len(linked_sessions)} sessions")

            except Exception as e:
                if 'progress_dialog' in locals():
                    progress_dialog.close()
                logger.exception("Error linking sessions")
                QMessageBox.critical(self, "Error", f"Failed to link sessions: {e}")
                return

            # Final step: Refresh the display
            self.load_sessions_data()

            # Show completion message
            total_light = len(light_sessions) if 'light_sessions' in locals() else 0
            total_cal = len(cal_sessions) if 'cal_sessions' in locals() else 0
            total_linked = len(linked_sessions) if 'linked_sessions' in locals() else 0

            logger.info(f"Session regeneration complete: {total_light} light, {total_cal} calibration, {total_linked} linked")

        except Exception as e:
            logger.exception("Unexpected error during session regeneration")
            QMessageBox.critical(self, "Error", f"Unexpected error during session regeneration: {e}")

    def _do_regenerate_sessions_new_only(self, show_user_messages: bool = True):
        """Regenerate sessions only for files without sessions assigned."""
        try:
            logger.info("Starting new-only session regeneration (files without sessions)")

            # Count unassigned files first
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

            total_unassigned = unassigned_light_count + unassigned_cal_count

            if total_unassigned == 0:
                if show_user_messages:
                    QMessageBox.information(
                        self,
                        "No Unassigned Files",
                        "All FITS files already have sessions assigned.\n\n"
                        "No new sessions need to be created.",
                    )
                return

            logger.info(f"Found {unassigned_light_count} unassigned light files and {unassigned_cal_count} unassigned calibration files")

            # Step 1: Create light sessions for unassigned files
            logger.info("Step 1: Creating light sessions for unassigned files")
            light_sessions = []
            try:
                progress_dialog = QProgressDialog("Creating light sessions for unassigned files...", "Cancel", 0, 100, self)
                progress_dialog.setWindowTitle("Creating Sessions - Step 1/3")
                progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
                progress_dialog.setMinimumDuration(0)
                progress_dialog.setValue(0)
                progress_dialog.show()
                QApplication.processEvents()

                processor = fitsProcessing()

                # Track if operation was cancelled
                was_cancelled = False

                def light_progress_callback(current, total, description):
                    nonlocal was_cancelled
                    if was_cancelled:
                        return False
                    if progress_dialog.wasCanceled():
                        was_cancelled = True
                        return False
                    if total > 0:
                        progress = int((current / total) * 100)
                        progress_dialog.setValue(progress)
                        filename = os.path.basename(description) if description else ""
                        progress_dialog.setLabelText(f"Light sessions {current}/{total}: {filename}")
                    QApplication.processEvents()
                    return True

                light_sessions = processor.createLightSessions(light_progress_callback)
                progress_dialog.close()

                if was_cancelled:
                    logger.info("New-only session regeneration cancelled during light sessions creation")
                    if show_user_messages:
                        QMessageBox.information(self, "Cancelled", "Session creation was cancelled.")
                    return

                logger.info(f"Created {len(light_sessions)} light sessions for unassigned files")

            except Exception as e:
                if 'progress_dialog' in locals():
                    progress_dialog.close()
                logger.exception("Error creating light sessions")
                if show_user_messages:
                    QMessageBox.critical(self, "Error", f"Failed to create light sessions: {e}")
                return

            # Step 2: Create calibration sessions for unassigned files
            logger.info("Step 2: Creating calibration sessions for unassigned files")
            cal_sessions = []
            try:
                progress_dialog = QProgressDialog("Creating calibration sessions for unassigned files...", "Cancel", 0, 100, self)
                progress_dialog.setWindowTitle("Creating Sessions - Step 2/3")
                progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
                progress_dialog.setMinimumDuration(0)
                progress_dialog.setValue(0)
                progress_dialog.show()
                QApplication.processEvents()

                was_cancelled = False

                def cal_progress_callback(current, total, description):
                    nonlocal was_cancelled
                    if was_cancelled:
                        return False
                    if progress_dialog.wasCanceled():
                        was_cancelled = True
                        return False
                    if total > 0:
                        progress = int((current / total) * 100)
                        progress_dialog.setValue(progress)
                        if ": " in description:
                            file_type, file_path = description.split(": ", 1)
                            filename = os.path.basename(file_path)
                            display_text = f"{file_type}: {filename}"
                        else:
                            display_text = os.path.basename(description) if description else ""
                        progress_dialog.setLabelText(f"Calibration sessions {current}/{total}: {display_text}")
                    QApplication.processEvents()
                    return True

                cal_sessions = processor.createCalibrationSessions(cal_progress_callback)
                progress_dialog.close()

                try:
                    self._restore_master_sources({})
                except Exception:
                    logger.exception("Could not reconnect the masters to their sessions")

                if was_cancelled:
                    logger.info("New-only session regeneration cancelled during calibration sessions creation")
                    if show_user_messages:
                        QMessageBox.information(self, "Cancelled", "Session creation was cancelled.")
                    return

                logger.info(f"Created {len(cal_sessions)} calibration sessions for unassigned files")

            except Exception as e:
                if 'progress_dialog' in locals():
                    progress_dialog.close()
                logger.exception("Error creating calibration sessions")
                if show_user_messages:
                    QMessageBox.critical(self, "Error", f"Failed to create calibration sessions: {e}")
                return

            # Step 3: Link sessions
            logger.info("Step 3: Linking calibration sessions to light sessions")
            linked_sessions = []
            try:
                progress_dialog = QProgressDialog("Linking calibration sessions...", "Cancel", 0, 100, self)
                progress_dialog.setWindowTitle("Creating Sessions - Step 3/3")
                progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
                progress_dialog.setMinimumDuration(0)
                progress_dialog.setValue(0)
                progress_dialog.show()
                QApplication.processEvents()

                was_cancelled = False

                def link_progress_callback(current, total, description):
                    nonlocal was_cancelled
                    if was_cancelled:
                        return False
                    if progress_dialog.wasCanceled():
                        was_cancelled = True
                        return False
                    if total > 0:
                        progress = int((current / total) * 100)
                        progress_dialog.setValue(progress)
                        progress_dialog.setLabelText(f"Linking sessions {current}/{total}")
                    QApplication.processEvents()
                    return True

                linked_sessions = processor.linkSessions(link_progress_callback)
                progress_dialog.close()

                if was_cancelled:
                    logger.info("New-only session regeneration cancelled during linking")
                    if show_user_messages:
                        QMessageBox.information(self, "Cancelled", "Session creation was cancelled.")
                    return

                logger.info(f"Linked {len(linked_sessions)} sessions")

            except Exception as e:
                if 'progress_dialog' in locals():
                    progress_dialog.close()
                logger.exception("Error linking sessions")
                if show_user_messages:
                    QMessageBox.critical(self, "Error", f"Failed to link sessions: {e}")
                return

            # Final step: Refresh the display
            self.load_sessions_data()

            # Show completion message
            total_light = len(light_sessions) if 'light_sessions' in locals() else 0
            total_cal = len(cal_sessions) if 'cal_sessions' in locals() else 0
            total_linked = len(linked_sessions) if 'linked_sessions' in locals() else 0

            completion_message = (f"Session creation completed successfully!\n\n"
                                f"Created {total_light} new light sessions\n"
                                f"Created {total_cal} new calibration sessions\n"
                                f"Linked {total_linked} light sessions with calibrations\n\n"
                                f"Only files without existing sessions were processed.")

            if show_user_messages:
                QMessageBox.information(self, "Session Creation Complete", completion_message)
            logger.info(f"New-only session creation complete: {total_light} light, {total_cal} calibration, {total_linked} linked")

        except Exception as e:
            logger.exception("Unexpected error during new-only session regeneration")
            if show_user_messages:
                QMessageBox.critical(self, "Error", f"Unexpected error during session creation: {e}")

    def auto_regenerate_sessions(self):
        """Auto-regenerate sessions without user confirmation (for use after file imports)"""
        try:
            logger.info("Auto-regenerating sessions after file import")

            # Create a progress dialog for auto-regeneration
            progress_dialog = QProgressDialog("Auto-regenerating sessions...", None, 0, 100, self)
            progress_dialog.setWindowTitle("Updating Sessions")
            progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
            progress_dialog.setMinimumDuration(0)
            progress_dialog.setValue(0)
            progress_dialog.show()
            QApplication.processEvents()

            # Only build sessions for newly imported (unassigned) files.
            self._do_regenerate_sessions_new_only(show_user_messages=False)

            # Close the progress dialog
            progress_dialog.close()

            logger.info("Auto-regeneration completed")

        except Exception:
            logger.exception("Error in auto_regenerate_sessions")
            if 'progress_dialog' in locals():
                progress_dialog.close()
