# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""The Sessions screen's calibrate and stack actions (sample stack, photometric stack)."""

from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, Any

from astrofiler import features
from astrofiler.ui import processing_page
from astrofiler.ui.help import tag_help_screen
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QProgressDialog,
    QVBoxLayout,
)

from astrofiler.core.light_calibration import (
    calibrate_catalogued_light,
    get_session_master_frames,
)
from astrofiler.core.lineage import calibration_source
from astrofiler.core.utils import (
    is_calibrated,
    normalize_file_path,
    session_light_frames,
)
from astrofiler.models import fitsFile as FitsFileModel
from astrofiler.models import fitsSession as FitsSessionModel
from astrofiler.processing import (
    DEEP,
    PHOTOMETRIC,
    ProcessingCancelled,
    ProcessingJobFailed,
    StackRequest,
    get_processing_service,
)
from astrofiler.processing.batch import (
    StackJob,
    finish_stacks,
    run_stack_job,
    stack_dual_band,
)
from astrofiler.processing.recipes import find_recipe, load_recipes

logger = logging.getLogger(__name__)

DUAL_BAND = "dualband"            # a Stack method: two deep stacks, Ha and OIII


if TYPE_CHECKING:
    from PySide6.QtWidgets import (
        QWidget as _MixinBase,  # type checkers see a widget (it is mixed into one)
    )
else:
    _MixinBase = object




class SessionsStackingMixin(_MixinBase):
    """The Sessions screen's calibrate and stack actions (sample stack, photometric stack)."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """Type checking only: the attributes this mixin uses are supplied by the class it is mixed into."""

    def calibrate_session(self, item, *, confirm: bool = True, show_results: bool = True,
                          replace: bool = False, done: set[str] | None = None):
        """Calibrate light frames in a session using available master frames.

        Already calibrated frames are skipped, unless *replace*: then their ``cal_`` files are made again from
        the originals. *done* holds the files made so far, which a retry of the failed frames leaves alone.
        """
        done = set() if done is None else done
        try:
            # Get session ID from tree item
            session_id = item.data(0, Qt.ItemDataRole.UserRole)
            if not session_id:
                if show_results:
                    QMessageBox.warning(self, "Error", "Session ID not found")
                return {"error": "Session ID not found"}

            # Get the session from database
            session = FitsSessionModel.get_by_id(session_id)
            if not session:
                if show_results:
                    QMessageBox.warning(self, "Error", "Session not found in database")
                return {"error": "Session not found in database"}

            parent_item = item.parent()
            object_name = parent_item.text(0) if parent_item else session.fitsSessionObjectName
            session_date = session.fitsSessionDate

            logger.info(f"Starting calibration for session: {object_name} on {session_date}")

            # Check if this is a calibration session
            if object_name in ['Bias', 'Dark', 'Flat', 'FlatDark']:
                if show_results:
                    QMessageBox.information(
                        self,
                        "Not Applicable",
                        "Calibration is only applicable to light frame sessions.",
                    )
                return {"error": "Calibration not applicable to calibration sessions"}

            # Find matching master frames
            masters = get_session_master_frames(session.fitsSessionId)
            labels = {"bias": "Bias", "dark": "Dark", "flat": "Flat", "flat_dark": "FlatDark"}
            available_masters = [f"{labels[kind]}: {os.path.basename(path)}" for kind, path in masters.items() if path]

            if not available_masters:
                details = (
                    f"No matching master frames found for this session.\n\n"
                    f"Telescope: {session.fitsSessionTelescope}\n"
                    f"Instrument: {session.fitsSessionImager}\n"
                    f"Filter: {session.fitsSessionFilter}\n"
                    f"Binning: {session.fitsSessionBinningX}x{session.fitsSessionBinningY}\n\n"
                    f"Please create master frames first using Auto-Calibration."
                )
                if show_results:
                    QMessageBox.warning(self, "No Master Frames", details)
                return {"error": "No matching master frames found", "details": details}

            # Get light frames from session
            light_files = list(FitsFileModel.select().where(
                (FitsFileModel.fitsFileSession == session.fitsSessionId) &
                (FitsFileModel.fitsFileHidden == False) &
                (FitsFileModel.fitsFileType.in_(['LIGHT', 'LIGHT FRAME']))
            ))

            if confirm:
                # Confirm calibration
                existing = sum(1 for f in light_files if calibration_source(f) and is_calibrated(f)) if replace else 0
                warning = (f"\n\n{existing} calibrated file(s) already exist for this session. They will be deleted "
                           "and replaced with new ones made from the original frames." if existing else "")
                reply = QMessageBox.question(self, "Calibrate Session",
                    f"Calibrate light frames in session {object_name} ({session_date})?\n\n"
                    f"Available master frames:\n" + "\n".join(available_masters) + "\n\n"
                    "Calibrated frames keep their names.\n"
                    "The uncalibrated originals are moved to the repository's Archive folder." + warning,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)

                if reply != QMessageBox.StandardButton.Yes:
                    return {"cancelled": True}

            if not light_files:
                if show_results:
                    QMessageBox.information(self, "No Files", "No light frames found in this session.")
                return {"total": 0, "calibrated": 0, "skipped": 0, "errors": 0}

            # Progress dialog
            progress = QProgressDialog("Calibrating light frames...", "Cancel", 0, len(light_files), self)
            progress.setWindowModality(Qt.WindowModality.WindowModal)
            progress.setWindowTitle("Calibrating Session")
            progress.setMinimumDuration(0)
            progress.setValue(0)
            progress.show()
            QApplication.processEvents()

            # Calibrate each light frame
            calibrated_count = 0
            skipped_count = 0
            error_count = 0

            for i, light_file in enumerate(light_files):
                if progress.wasCanceled():
                    break

                try:
                    progress.setLabelText(f"Calibrating {i+1}/{len(light_files)}: {os.path.basename(light_file.fitsFileName)}")
                    progress.setValue(i)
                    QApplication.processEvents()

                    outcome = self._calibrate_frame(light_file, masters, replace=replace, done=done,
                                                    cancelled=progress.wasCanceled)
                    calibrated_count += outcome == "calibrated"
                    skipped_count += outcome == "skipped"
                    error_count += outcome == "error"

                except Exception:
                    logger.exception(f"Error calibrating {light_file.fitsFileName}")
                    error_count += 1

            progress.setValue(len(light_files))
            progress.close()

            # Siril could not do some of the frames: say why, and offer to do those internally.
            service = get_processing_service()
            reason = service.take_failure()
            if reason and show_results and processing_page.offer_internal_engine(self, reason):
                with service.internal_only():
                    again = self.calibrate_session(item, confirm=False, show_results=show_results,
                                                   replace=replace, done=done)
                if "calibrated" in again:
                    again["calibrated"] += calibrated_count
                    again["skipped"] -= calibrated_count
                return again

            # Show results
            message = "Calibration complete!\n\n"
            message += f"Processed: {len(light_files)} files\n"
            message += f"Calibrated: {calibrated_count}\n"
            message += f"Skipped: {skipped_count}\n"
            message += f"Errors: {error_count}\n\n"
            message += "The uncalibrated originals are in the Archive folder.\n"
            message += "Source frames marked as soft-deleted."

            if show_results:
                if calibrated_count > 0:
                    QMessageBox.information(self, "Calibration Complete", message)
                else:
                    QMessageBox.warning(self, "Calibration Complete", message)

            logger.info(f"Session calibration complete: {calibrated_count} calibrated, {skipped_count} skipped, {error_count} errors")

            # Refresh sessions tree so new calibrated records appear. Not when stacking calls this: reloading
            # deletes the rows it is still working through, and it reloads when it has finished.
            try:
                if show_results:
                    self.load_sessions_data()
            except Exception as e:
                logger.warning(f"Failed to refresh sessions view after calibration: {e}")

            return {
                "total": len(light_files),
                "calibrated": calibrated_count,
                "skipped": skipped_count,
                "errors": error_count,
            }

        except Exception as e:
            if show_results:
                QMessageBox.critical(self, "Error", f"Failed to calibrate session: {e!s}")
            logger.exception("Error in calibrate_session")
            return {"error": str(e)}

    def _calibrate_frame(self, light_file, masters, *, replace: bool, done: set[str], cancelled=None) -> str:
        """Calibrate one light frame: ``"calibrated"``, ``"skipped"``, ``"cancelled"`` or ``"error"``."""
        # A frame that arrived precalibrated names no original, so there is nothing to redo it from.
        redo = replace and calibration_source(light_file) and light_file.fitsFileName not in done
        if is_calibrated(light_file) and not redo:
            logger.debug(f"File already calibrated, skipping: {os.path.basename(light_file.fitsFileName)}")
            return "skipped"

        # A redone frame is read from its original, so a missing cal_ file is simply made again.
        if not redo and not os.path.exists(light_file.fitsFileName):
            logger.warning(f"File not found: {light_file.fitsFileName}")
            return "error"

        # The callback keeps the window alive if the frame has to wait for another processing job.
        result = calibrate_catalogued_light(light_file, masters, lambda _message: QApplication.processEvents(),
                                            redo=replace and light_file.fitsFileName not in done, cancelled=cancelled)
        if result.get("skipped"):
            return "skipped"
        if result.get("cancelled"):
            return "cancelled"
        if not result.get("success"):
            logger.error(f"Error calibrating {light_file.fitsFileName}: {result.get('error')}")
            return "error"
        done.add(normalize_file_path(result["output_path"]))
        return "calibrated"

    def stack_sessions(self, items, mode: str | None = None):
        """Stack the light frames of one or more sessions of one object and filter into one image (LIB-250)."""
        try:
            from astrofiler.core.utils import best_hfr_reference_path, stack_file_name

            chosen = []
            for item in items:
                session = FitsSessionModel.get_by_id(item.data(0, Qt.ItemDataRole.UserRole))
                parent = item.parent()
                name = parent.text(0) if parent else (session.fitsSessionObjectName or "Unknown")
                if name in ['Bias', 'Dark', 'Flat', 'FlatDark']:
                    QMessageBox.information(self, "Not Applicable", "Stack is only available for light sessions.")
                    return
                chosen.append((item, session, name))
            several_filters = len({s.fitsSessionFilter or "" for _, s, _ in chosen}) > 1
            if len({name for _, _, name in chosen}) > 1:
                QMessageBox.information(self, "Cannot Stack", "Select sessions of one object to stack them.")
                return
            chosen.sort(key=lambda entry: str(entry[1].fitsSessionDate or ""))

            recipe = ""
            if mode is None:
                choice = self._ask_stack_mode(len(chosen))
                if choice is None:
                    return
                mode, recipe = choice
            dual = mode == DUAL_BAND
            mode = DEEP if dual else mode
            if several_filters:
                combining = find_recipe(recipe) if recipe else None
                if combining is None or not combining.combine or dual:
                    QMessageBox.information(
                        self, "Cannot Stack",
                        "Sessions through different filters can only be stacked together with a finishing recipe that "
                        "combines filters. Otherwise select one filter."
                        if features.is_enabled("finishing") else "Select sessions of one filter to stack them.")
                    return
                self._stack_and_combine([str(s.fitsSessionId) for _, s, _ in chosen], mode, recipe)
                return

            frames = []
            for item, session, _ in chosen:
                candidates = self._stack_candidates(item, session)
                if candidates is None:          # calibration was cancelled or failed (the user has been told)
                    return
                frames += candidates
            file_paths = [f.fitsFileName for f in frames if f.fitsFileName and os.path.exists(f.fitsFileName)]
            if len(file_paths) < 2:
                QMessageBox.information(self, "Not Enough Frames", "Need at least 2 frames to create a stack.")
                return

            first, last = chosen[0][1], chosen[-1][1]
            date_str = str(first.fitsSessionDate) if first.fitsSessionDate else "unknown_date"
            if len(chosen) > 1 and str(last.fitsSessionDate) != str(first.fitsSessionDate):
                date_str += f"_to_{last.fitsSessionDate}"
            prefix = "photometric_stack" if mode == PHOTOMETRIC else "stack"
            output_path = os.path.join(os.path.dirname(file_paths[0]), stack_file_name(
                prefix, chosen[0][2], first.fitsSessionFilter, date_str))

            if dual:
                done = self._in_background("Stacking Ha and OIII...", lambda report: stack_dual_band(
                    get_processing_service(), file_paths, output_path, mode, report))
                outputs, result = done
                output_path = outputs[0] if outputs else output_path
            else:
                result = self._run_stack(StackRequest(
                    files=file_paths, output_path=output_path, mode=mode,
                    reference_path=best_hfr_reference_path(frames),      # the sharpest frame, if quality is known
                    thumbnail_id=str(first.fitsSessionId)))
                outputs = [output_path]
            if result is None:
                return
            if not result or not os.path.exists(output_path):
                QMessageBox.warning(self, "Stack Failed", "Failed to create stack.")
                return

            logger.info(f"Stack created: {', '.join(outputs)}")
            output_path = self._finish_and_report(result, outputs, output_path, recipe)
            self._open_path_in_external_viewer(output_path)
            self.load_sessions_data()

        except ProcessingCancelled as e:
            logger.info(f"Stack cancelled: {e}")
        except Exception as e:
            logger.exception("Error creating stack")
            QMessageBox.critical(self, "Error", f"Failed to create stack:\n{e!s}")

    def _finish_and_report(self, result, outputs: list, output_path: str, recipe: str) -> str:
        """Run the finishing recipe, tell the user what was left out, and return the image to open."""
        if recipe:
            finished = self._in_background("Finishing...", lambda report: finish_stacks(
                get_processing_service(), outputs, recipe, report))
            if finished.notes:
                QMessageBox.information(self, "Finishing", "\n\n".join(finished.notes))
            if finished.outputs:
                output_path = finished.outputs[-1]
        if result.notes:
            QMessageBox.information(self, "Stack", "\n\n".join(result.notes))
        if result.left_out:
            listed = "\n".join(f"{os.path.basename(path)}: {why}" for path, why in result.left_out[:15])
            more = f"\n... and {len(result.left_out) - 15} more (see the log)" if len(result.left_out) > 15 else ""
            QMessageBox.information(self, "Frames Left Out",
                                    f"Stacked {result.used} frames. {len(result.left_out)} were left out:\n\n"
                                    f"{listed}{more}")
        return output_path

    def _stack_and_combine(self, session_ids: list[str], mode: str, recipe: str) -> None:
        """Stack each filter of one object, then combine them as the recipe says (PROC-140)."""
        done = self._in_background("Stacking and combining...", lambda report: run_stack_job(
            StackJob(session_ids=tuple(session_ids), mode=mode, recipe=recipe), get_processing_service(), report))
        if done.notes:
            QMessageBox.information(self, "Stack", "\n\n".join(done.notes))
        if done.outputs:
            self._open_path_in_external_viewer(done.outputs[-1])
        self.load_sessions_data()

    def _in_background(self, title: str, work):
        """``work(report)`` on its own thread behind a cancellable progress dialog, the screen staying alive."""
        progress = QProgressDialog(title, "Cancel", 0, 100, self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setWindowTitle("Stack")
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.show()
        latest = [0, title]
        cancelled = threading.Event()

        def report(current, total, message):
            if cancelled.is_set():
                raise RuntimeError("Cancelled by user")
            latest[:] = [int(100 * current / total) if total else 0, str(message or latest[1])]

        outcome: list = []

        def run() -> None:
            try:
                outcome.append((True, work(report)))
            except Exception as e:
                outcome.append((False, e))

        thread = threading.Thread(target=run, daemon=True, name="stack-screen")
        thread.start()
        try:
            while thread.is_alive():
                if progress.wasCanceled():
                    cancelled.set()
                else:
                    progress.setValue(max(0, min(99, latest[0])))
                    progress.setLabelText(latest[1])
                QApplication.processEvents()
                thread.join(0.05)
        finally:
            progress.close()
        ok, value = outcome[0]
        if not ok:
            raise ProcessingCancelled(str(value)) if cancelled.is_set() else value
        return value

    def _ask_stack_mode(self, sessions: int) -> tuple[str, str] | None:
        """The stacking method and finishing recipe the user chooses, or ``None`` if they cancel."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Stack")
        tag_help_screen(dialog, "library.sessions")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f"Stack the light frames of {sessions} session{'s' if sessions > 1 else ''}."))
        form = QFormLayout()
        method = QComboBox()
        method.addItem("Deep (rejects outliers)", DEEP)
        method.addItem("Photometric (plain mean)", PHOTOMETRIC)
        if features.is_enabled("dual_band"):
            method.addItem("Dual-band (Ha and OIII, colour camera)", DUAL_BAND)
        form.addRow("Method", method)
        recipe = QComboBox()
        recipe.addItem("None (linear stack only)", "")
        for stored in load_recipes():
            recipe.addItem(stored.name, stored.name)
        form.addRow("Finishing recipe", recipe)
        form.setRowVisible(recipe, features.is_enabled("finishing"))
        service = get_processing_service()
        for job, box, index, tip in (("dualband", method, 2, "Splits each frame taken through a dual-band filter."),
                                     ("finish", recipe, None, "Finishing steps, on a copy of the stack.")):
            if index is not None and index >= method.count():     # dual-band is held back
                continue
            able, why = service.availability(job, has_internal=False)
            box.setToolTip(tip if able else why)
            if not able and index is None:
                box.setEnabled(False)
            elif not able:
                box.model().item(index).setEnabled(False)
        layout.addLayout(form)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return method.currentData(), recipe.currentData()

    def _stack_candidates(self, item, session) -> list | None:
        """The session's frames to stack, calibrating it with its own masters first if none are calibrated.

        Returns None when that calibration was cancelled or failed.
        """
        precalibrated = 'itelescope' in (session.fitsSessionTelescope or "").lower()
        candidates = session_light_frames(session, calibrated_only=not precalibrated)
        if candidates or precalibrated:
            return candidates

        logger.info(f"No calibrated frames found for session {session.fitsSessionId}; running calibration")
        service = get_processing_service()
        result = self.calibrate_session(item, confirm=False, show_results=False)
        reason = service.take_failure()
        if reason and processing_page.offer_internal_engine(self, reason):
            with service.internal_only():
                result = self.calibrate_session(item, confirm=False, show_results=False)
        if isinstance(result, dict) and result.get("cancelled"):
            return None
        if isinstance(result, dict) and result.get("error"):
            message = result.get("error")
            if result.get("details"):
                message = f"{message}\n\n{result['details']}"
            QMessageBox.warning(self, "Calibration Failed", f"Calibration failed:\n{message}")
            return None
        return session_light_frames(session, calibrated_only=True)

    def _run_stack(self, request):
        """Stack behind a cancellable progress dialog; ``None`` if Siril failed and the user did not retry."""
        progress = QProgressDialog("Stacking...", "Cancel", 0, 100, self)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setWindowTitle("Stack")
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.show()
        QApplication.processEvents()

        def report(current, total, message):
            if progress.wasCanceled():
                raise RuntimeError("Stack cancelled by user")
            progress.setValue(max(0, min(100, int(100 * current / total) if total else 0)))
            if message:
                progress.setLabelText(str(message))
            QApplication.processEvents()

        service = get_processing_service()
        try:
            return service.stack(request, report)
        except ProcessingJobFailed:
            progress.close()
            if not processing_page.offer_internal_engine(self, service.take_failure()):
                return None
            with service.internal_only():
                return self._run_stack(request)
        finally:
            progress.close()

