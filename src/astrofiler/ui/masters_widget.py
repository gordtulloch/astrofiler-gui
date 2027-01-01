# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Library > Masters: view, recreate or delete the master calibration frames (LIB-240) and correct them (LIB-300)."""

from __future__ import annotations

import contextlib
import logging
import os

from astrofiler.ui import fonts, processing_page
from astrofiler.ui.processing_page import EngineStatusLabel
from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from astrofiler.config import load_config as load_library_config
from astrofiler.core import master_actions
from astrofiler.models import Masters
from astrofiler.processing import get_processing_service
from astrofiler.ui._worker import run_in_worker

logger = logging.getLogger(__name__)

TYPE_LABELS = {"bias": "Bias", "dark": "Dark", "flat": "Flat", "flatdark": "Flat-dark"}
COLUMNS = ["Type", "Created", "Telescope", "Camera", "Filter", "Exposure (s)", "Binning", "Temp (°C)",
           "Gain", "Offset", "Frames", "File"]
#: Column number -> the field a click on it edits; "Created" and "File" are not header values to correct.
EDITABLE_COLUMNS = {0: "master_type", 2: "telescope", 3: "instrument", 4: "filter_name", 5: "exposure_time",
                    6: "binning", 7: "ccd_temp", 8: "gain", 9: "offset", 10: "file_count"}


def _values(master: Masters) -> list[str]:
    binning = f"{master.binning_x}x{master.binning_y}" if master.binning_x and master.binning_y else ""
    created = master.creation_date.strftime("%Y-%m-%d %H:%M") if master.creation_date else ""
    name = os.path.basename(master.master_path)
    if not os.path.exists(master.master_path):
        name += " (missing)"
    cells = [TYPE_LABELS.get(master.master_type, master.master_type), created, master.telescope,
             master.instrument, master.filter_name, master.exposure_time, binning, master.ccd_temp,
             master.gain, master.offset, master.file_count or None, name]
    return ["" if c is None else str(c) for c in cells]


class MastersWidget(QWidget):
    """A table of masters, editable in place, with View, Recreate and Delete for the selected one."""

    masters_changed = Signal()
    _progress = Signal(int, str)       # emitted from the stacking thread, delivered on the UI thread

    def __init__(self) -> None:
        super().__init__()
        self._busy = False
        self._build_ui()
        self._progress.connect(self._show_progress)
        self.refresh()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)

        title = QLabel("Master Frames")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setStyleSheet(f"font-size: {fonts.px(16)}px; font-weight: bold; margin: 10px;")
        layout.addWidget(title)
        layout.addWidget(EngineStatusLabel())

        top = QHBoxLayout()
        top.addWidget(QLabel("Type"))
        self.type_combo = QComboBox()
        self.type_combo.addItem("All types", None)
        for value, label in TYPE_LABELS.items():
            self.type_combo.addItem(label, value)
        self.type_combo.currentIndexChanged.connect(self.refresh)
        top.addWidget(self.type_combo)
        top.addStretch(1)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.clicked.connect(self.refresh)
        top.addWidget(self.refresh_button)
        layout.addLayout(top)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(1, Qt.SortOrder.DescendingOrder)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tree.itemSelectionChanged.connect(self._selection_changed)
        self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)     # editing starts in _clicked
        self.tree.itemClicked.connect(self._clicked)
        self.tree.itemDoubleClicked.connect(self._double_clicked)
        self.tree.itemChanged.connect(self._edited)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._context_menu)
        layout.addWidget(self.tree, 1)

        self.details_label = QLabel()
        self.details_label.setWordWrap(True)
        self.details_label.setTextFormat(Qt.TextFormat.PlainText)
        self.details_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.details_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        buttons = QHBoxLayout()
        self.status_label = QLabel()
        self.view_button = QPushButton("View")
        self.view_button.clicked.connect(self.view)
        self.recreate_button = QPushButton("Recreate")
        self.recreate_button.clicked.connect(self.recreate)
        self.delete_button = QPushButton("Delete")
        self.delete_button.clicked.connect(self.delete)
        buttons.addWidget(self.status_label, 1)
        buttons.addWidget(self.view_button)
        buttons.addWidget(self.recreate_button)
        buttons.addWidget(self.delete_button)
        layout.addLayout(buttons)

    def showEvent(self, event) -> None:
        if not self._busy:
            self.refresh()       # the Calibration and Sessions screens also make masters
        super().showEvent(event)

    def refresh(self, *_) -> None:
        selected = self.selected_id()
        wanted = self.type_combo.currentData()
        try:
            masters = [m for m in master_actions.list_masters() if wanted is None or m.master_type == wanted]
        except Exception:
            logger.exception("Could not read the masters")
            self.status_label.setText("Could not read the masters; see the log.")
            return
        self.tree.setSortingEnabled(False)
        self.tree.blockSignals(True)          # filling the table is not the user editing it
        self.tree.clear()
        for master in masters:
            item = QTreeWidgetItem(_values(master))
            item.setData(0, Qt.ItemDataRole.UserRole, master.id)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
            self.tree.addTopLevelItem(item)
        self.tree.blockSignals(False)
        self.tree.setSortingEnabled(True)
        for column in range(len(COLUMNS) - 1):
            self.tree.resizeColumnToContents(column)
        if selected is not None:
            self.select(selected)
        if not self._busy:
            self.status_label.setText(f"{len(masters)} master(s)")
        self._selection_changed()

    def select(self, master_id: int) -> None:
        for row in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(row)
            if item is not None and item.data(0, Qt.ItemDataRole.UserRole) == master_id:
                self.tree.setCurrentItem(item)
                return

    def selected_id(self) -> int | None:
        items = self.tree.selectedItems()
        return items[0].data(0, Qt.ItemDataRole.UserRole) if items else None

    def _selected(self) -> Masters | None:
        master_id = self.selected_id()
        return None if master_id is None else Masters.get_or_none(Masters.id == master_id)

    def _selection_changed(self) -> None:
        master = self._selected()
        blocker = None
        if master is None:
            self.details_label.setText("Select a master to see its details.")
        else:
            blocker = master_actions.recreate_blocker(master)
            lines = [f"File: {master.master_path}",
                     f"Source session: {master.source_session_id or 'none (imported)'}"]
            if master.source_session_id:
                present, catalogued = master_actions.source_frames(master)
                lines.append(f"Source frames on disk: {len(present)} of {catalogued}")
            if blocker:
                lines.append(blocker)
            self.details_label.setText("\n".join(lines))
        idle = master is not None and not self._busy
        self.view_button.setEnabled(master is not None and os.path.exists(master.master_path))
        self.recreate_button.setEnabled(idle and blocker is None)
        self.delete_button.setEnabled(idle)

    def _context_menu(self, position: QPoint) -> None:
        item = self.tree.itemAt(position)
        if item is None or self._busy:
            return
        self.tree.setCurrentItem(item)
        menu = QMenu(self)
        action = menu.addAction("View")
        action.setEnabled(self.view_button.isEnabled())          # greyed out when the file is missing
        if menu.exec(self.tree.viewport().mapToGlobal(position)) == action:
            self.view()

    def _clicked(self, item: QTreeWidgetItem, column: int) -> None:
        if column in EDITABLE_COLUMNS and not self._busy:
            self.tree.editItem(item, column)

    def _double_clicked(self, _item: QTreeWidgetItem, column: int) -> None:
        if column not in EDITABLE_COLUMNS:
            self.view()

    def _edited(self, item: QTreeWidgetItem, column: int) -> None:
        """Save a typed value to the file's header and the Library, or put the old one back."""
        field = EDITABLE_COLUMNS.get(column)
        master_id = item.data(0, Qt.ItemDataRole.UserRole)
        master = None if master_id is None else Masters.get_or_none(Masters.id == master_id)
        if master is None or self._busy:
            return
        text = item.text(column)
        if field is None or text == _values(master)[column]:
            return
        error = None
        try:
            master_actions.update_master(master_id, field, text)
        except Exception as exc:
            logger.warning("Could not edit the master", exc_info=True)
            error = str(exc)
        # Rebuilding the table here would delete the item Qt is still committing.
        QTimer.singleShot(0, self, lambda: self._after_edit(error))

    def _after_edit(self, error: str | None) -> None:
        self.refresh()
        if error:
            self.status_label.setText("Not saved")
            QMessageBox.warning(self, "Edit master", error)
        else:
            self.status_label.setText("Saved to the file header")
            self.masters_changed.emit()

    def view(self) -> None:
        """Open the selected master in the external FITS viewer."""
        master = self._selected()
        if master is None:
            return
        if not os.path.exists(master.master_path):
            QMessageBox.warning(self, "File Not Found", f"Master file not found:\n{master.master_path}")
            return
        try:
            from astrofiler.ui.viewer import open_fits_file
            open_fits_file(master.master_path,
                           load_library_config().get("DEFAULT", "fits_viewer_path", fallback=None))
        except Exception as exc:
            logger.exception("Could not open the master")
            QMessageBox.critical(self, "Error", f"Failed to open the master:\n{exc}")

    def _confirm(self, title: str, text: str) -> bool:
        return QMessageBox.question(
            self, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def recreate(self) -> None:
        master = self._selected()
        if master is None or self._busy:
            return
        present, catalogued = master_actions.source_frames(master)
        text = (f"Stack this {TYPE_LABELS.get(master.master_type, master.master_type)} master again from "
                f"{len(present)} source frames? The current file is replaced.")
        if len(present) < catalogued:
            text += f"\n\n{catalogued - len(present)} of the catalogued frames are no longer on disk."
        if not self._confirm("Recreate master", text):
            return
        self._start_recreate(master.id)

    def _start_recreate(self, master_id: int, *, internal: bool = False) -> None:
        self._set_busy(True)
        self.status_label.setText("Recreating...")

        def progress(value, total, message) -> None:
            self._progress.emit(int(value * 100 / total) if total else 0, message)

        def job():
            with get_processing_service().internal_only() if internal else contextlib.nullcontext():
                return master_actions.recreate_master(master_id, progress)

        run_in_worker(self, job, lambda _result: self._recreated(master_id),
                      lambda error: self._recreate_failed(error, master_id))

    def _show_progress(self, percent: int, message: str) -> None:
        if self._busy:
            self.progress_bar.setValue(percent)
            self.status_label.setText(message)

    def _recreated(self, master_id: int) -> None:
        self._set_busy(False)
        self.refresh()
        self.select(master_id)
        self.status_label.setText("Master recreated")
        self.masters_changed.emit()

    def _recreate_failed(self, error: Exception, master_id: int) -> None:
        self._set_busy(False)
        self.refresh()
        self.status_label.setText("Recreation failed")
        reason = get_processing_service().take_failure()
        if not reason:
            QMessageBox.warning(self, "Recreate master", str(error))
        elif processing_page.offer_internal_engine(self, reason):
            self._start_recreate(master_id, internal=True)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(busy)
        self.tree.setEnabled(not busy)
        self.type_combo.setEnabled(not busy)
        self.refresh_button.setEnabled(not busy)
        self._selection_changed()

    def delete(self) -> None:
        master = self._selected()
        if master is None or self._busy:
            return
        if not self._confirm("Delete master",
                             f"Permanently delete this master and its file?\n\n{master.master_path}\n\n"
                             "The frames it was built from are not changed."):
            return
        try:
            master_actions.delete_master(master.id)
        except Exception as exc:
            logger.exception("Could not delete the master")
            QMessageBox.warning(self, "Delete master", str(exc))
            return
        self.refresh()
        self.status_label.setText("Master deleted")
        self.masters_changed.emit()
