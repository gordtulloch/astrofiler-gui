# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
import contextlib
import logging
import os

from astrofiler.ui import fonts
from astrofiler.ui.screen_fit import WrapLayout
from PySide6.QtCore import QItemSelectionModel, Qt, QTimer
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from astrofiler.config import load_config as load_library_config
from astrofiler.config import save_config as save_library_config
from astrofiler.core import archive, lineage
from astrofiler.models import fitsFile as FitsFileModel
from astrofiler.models import fitsSession as FitsSessionModel
from astrofiler.models.fits_file import HIDDEN_BY_USER
from astrofiler.models.source_file import CALIBRATED_FROM

from ._worker import run_in_worker
from .download_dialog import SmartTelescopeDownloadDialog

logger = logging.getLogger(__name__)


# How often the visible screen looks for frames added since it was last drawn (LIB-390)
REFRESH_INTERVAL_MS = 2000


def _hidden_among(filenames) -> list[str]:
    """Those of *filenames* whose frame is hidden."""
    return [r.fitsFileName for r in FitsFileModel.select(FitsFileModel.fitsFileName).where(
        FitsFileModel.fitsFileName.in_(list(filenames)) & (FitsFileModel.fitsFileHidden == True))]


def _hidden_original(record):
    """The hidden source of the calibrated frame *record*, or ``None``."""
    if record is None:
        return None
    for source_id in lineage.source_ids(record.fitsFileId, CALIBRATED_FROM):
        source = FitsFileModel.get_or_none((FitsFileModel.fitsFileId == source_id)
                                           & (FitsFileModel.fitsFileHidden == True))
        if source is not None:
            return source
    return None


class ImagesWidget(QWidget):
    """
    Images widget for viewing and managing FITS files with search.

    Features:
    - Text search functionality on object field
    - Sortable by Object (default) or Date
    - File loading and repository synchronization
    - Context menus and double-click actions
    """
    def __init__(self):
        super().__init__()
        self.search_term = ""
        self._loaded_signature = None
        self._load_generation = 0
        self._loading = False
        self._tree_sort = None      # the sort order of the rows now in the tree
        self._view = None           # what was open, selected and in view before a reload
        # Frames arrive from captures, Sessions, downloads and other computers, so watch the catalog itself
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self._poll_catalog)
        # Set by the Library page host so imports can trigger session creation.
        self.sessions_widget = None

        # Setup icons for local and cloud status
        self.setup_icons()

        self.init_ui()
        # Load all items on startup
        self.load_fits_data()

    def showEvent(self, event):
        """Reload when the catalog changed while this screen was hidden, then keep watching it."""
        super().showEvent(event)
        self._refresh_if_changed(quiet=False)
        self._refresh_timer.start()

    def hideEvent(self, event):
        self._refresh_timer.stop()
        super().hideEvent(event)

    def _poll_catalog(self):
        """Look for new frames, unless rebuilding the tree now would pull it from under the user."""
        if (QApplication.activeModalWidget() or QApplication.activePopupWidget()     # a dialog or menu is open
                or QApplication.mouseButtons() != Qt.MouseButton.NoButton):         # a drag is in progress
            return
        self._refresh_if_changed(quiet=True)

    def _refresh_if_changed(self, *, quiet):
        """Reload if the catalog changed; an unchanged one is left alone."""
        if self._loading:
            return
        try:
            changed = self._catalog_signature() != self._loaded_signature
        except Exception:
            logger.exception("Could not check the catalog for new images")
            return
        if changed:
            self.load_fits_data(quiet=quiet)

    @staticmethod
    def _catalog_signature():
        """A cheap fingerprint of the catalog: total and soft-deleted row counts."""
        total = FitsFileModel.select().count()
        deleted = FitsFileModel.select().where(FitsFileModel.fitsFileHidden == True).count()
        return total, deleted

    def setup_icons(self):
        """Setup icons for local and cloud file status"""
        # Get the application's style for standard icons
        style = self.style()

        # Hard disk icon for local files
        self.local_icon = style.standardIcon(style.StandardPixmap.SP_DriveHDIcon)

        # Cloud icon - using a network icon as substitute since there's no standard cloud icon
        self.cloud_icon = style.standardIcon(style.StandardPixmap.SP_DriveNetIcon)
        # The frame is held by the Master and has to be retrieved before its pixels can be used
        self.master_icon = style.standardIcon(style.StandardPixmap.SP_ComputerIcon)

    def init_ui(self):
        layout = QVBoxLayout(self)

        # Combined search and filter controls in single row
        controls_layout = WrapLayout()

        # Add regenerate button first
        self.regenerate_button = QPushButton("Regenerate")
        self.regenerate_button.setMaximumHeight(28)
        self.regenerate_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.regenerate_button.setToolTip("Regenerate repository database from existing files")
        self.regenerate_button.clicked.connect(self.sync_repo)

        self.update_library_button = QPushButton("Update Library")
        self.update_library_button.setMaximumHeight(28)
        self.update_library_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.update_library_button.setToolTip("Bring a library from an earlier version up to date")
        self.update_library_button.clicked.connect(self.update_library)

        self.recover_button = QPushButton("Recover Catalog")
        self.recover_button.setMaximumHeight(28)
        self.recover_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.recover_button.setToolTip("Rebuild a lost database from the files, including hidden ones")
        self.recover_button.clicked.connect(self.recover_catalog)

        # Add load new button after regenerate
        self.load_new_button = QPushButton("Load New")
        self.load_new_button.setMaximumHeight(28)
        self.load_new_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.load_new_button.setToolTip("Load new FITS and XISF files from incoming directory")
        self.load_new_button.clicked.connect(self.load_repo)

        # Add download button after load new
        self.show_repo_button = QPushButton("Show Repo")
        self.show_repo_button.setToolTip("Open the repository folder in the file browser")
        self.show_repo_button.clicked.connect(self.show_repo_folder)

        self.download_button = QPushButton("Download")
        self.download_button.setMaximumHeight(28)
        self.download_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.download_button.setToolTip("Download files from telescope")
        self.download_button.clicked.connect(self.show_download_dialog)

        # Search controls
        search_label = QLabel("Search:")
        search_label.setStyleSheet("font-weight: bold; margin-left: 15px; margin-right: 5px;")
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Search object names...")
        self.search_input.setMaximumWidth(250)
        self.search_button = QPushButton("Search")
        self.search_button.setMaximumHeight(28)
        self.search_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.clear_search_button = QPushButton("Clear")
        self.clear_search_button.setMaximumHeight(28)
        self.clear_search_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")

        # Add sort control
        sort_label = QLabel("Sort by:")
        sort_label.setStyleSheet("font-weight: bold; margin-left: 15px; margin-right: 5px;")
        self.sort_combo = QComboBox()
        self.sort_combo.addItems(["Object", "Date", "Filter"])
        self.sort_combo.setCurrentText("Object")
        self.sort_combo.setToolTip("Choose how to organize the file tree")

        # Add frame type filter control
        filter_label = QLabel("Show:")
        filter_label.setStyleSheet("font-weight: bold; margin-left: 15px; margin-right: 5px;")
        self.frame_filter_combo = QComboBox()
        self.frame_filter_combo.addItems(["Light Frames Only", "All Frames", "Calibration Frames Only"])
        self.frame_filter_combo.setCurrentText("Light Frames Only")

        # Add Show Hidden checkbox
        self.show_hidden_checkbox = QCheckBox("Show Hidden")
        self.show_hidden_checkbox.setToolTip("Include hidden frames in the list")
        self.show_hidden_checkbox.setChecked(False)

        controls_layout.addWidget(self.regenerate_button)
        controls_layout.addWidget(self.load_new_button)
        controls_layout.addWidget(self.update_library_button)
        controls_layout.addWidget(self.recover_button)
        controls_layout.addWidget(self.show_repo_button)
        controls_layout.addWidget(self.download_button)
        controls_layout.addGroup(search_label, self.search_input)
        controls_layout.addWidget(self.search_button)
        controls_layout.addWidget(self.clear_search_button)
        controls_layout.addGroup(sort_label, self.sort_combo)
        controls_layout.addGroup(filter_label, self.frame_filter_combo)
        controls_layout.addWidget(self.show_hidden_checkbox)
        controls_layout.addStretch()

        # File list
        self.file_tree = QTreeWidget()
        self.file_tree.setHeaderLabels(["Object", "Type", "Date", "Exposure", "Filter", "Telescope", "Instrument", "Temperature", "Local", "Cloud", "Filename"])

        # Set column widths for better display
        self.file_tree.setColumnWidth(0, 120)  # Object
        self.file_tree.setColumnWidth(1, 80)   # Type
        self.file_tree.setColumnWidth(2, 150)  # Date
        self.file_tree.setColumnWidth(3, 80)   # Exposure
        self.file_tree.setColumnWidth(4, 80)   # Filter
        self.file_tree.setColumnWidth(5, 120)  # Telescope
        self.file_tree.setColumnWidth(6, 120)  # Instrument
        self.file_tree.setColumnWidth(7, 100)  # Temperature
        self.file_tree.setColumnWidth(8, 40)   # Local icon
        self.file_tree.setColumnWidth(9, 40)   # Cloud icon
        self.file_tree.setColumnWidth(10, 200) # Filename

        # Shift selects a range, Ctrl toggles individual rows
        self.file_tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)

        # Enable context menu
        self.file_tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.file_tree.customContextMenuRequested.connect(self.show_file_context_menu)

        # Add all layouts to main layout
        layout.addLayout(controls_layout)
        layout.addWidget(self.file_tree)

        # Connect signals
        self.search_input.returnPressed.connect(self.perform_search)
        self.search_button.clicked.connect(self.perform_search)
        self.clear_search_button.clicked.connect(self.clear_search)
        self.sort_combo.currentTextChanged.connect(self.load_fits_data)
        self.frame_filter_combo.currentTextChanged.connect(self.load_fits_data)
        self.show_hidden_checkbox.stateChanged.connect(self.load_fits_data)
        self.file_tree.itemDoubleClicked.connect(self.on_item_double_clicked)

    # ...existing code for other methods...

    def load_fits_data(self, *_, quiet=False):
        """Reload the tree. The query runs on a worker thread; the tree is rebuilt on the UI thread.

        With *quiet* the current rows stay usable until the new ones are ready. Positional arguments
        are what the connected control signals send, and are ignored."""
        sort_method = self.sort_combo.currentText()
        if sort_method not in ("Object", "Date", "Filter"):
            sort_method = "Object"
        # The Filter column is the group heading when sorting by filter
        self.file_tree.setColumnHidden(4, sort_method == "Filter")

        # Read the controls here, on the UI thread; the worker only sees plain values.
        show_hidden = self.show_hidden_checkbox.isChecked()
        frame_filter = self.frame_filter_combo.currentText()
        search_term = self.search_term

        self._load_generation += 1
        generation = self._load_generation
        self._loading = True
        if not quiet:
            self._remember_view()
            self.file_tree.clear()
            self.file_tree.setEnabled(False)

        def query():
            signature = self._safe_signature()
            return signature, self._query_groups(sort_method, show_hidden, frame_filter, search_term)

        def done(result):
            if generation != self._load_generation:
                return      # superseded by a newer load
            self._loading = False
            self.file_tree.setEnabled(True)
            self._loaded_signature, groups = result
            self._remember_view()
            self.file_tree.clear()
            self._populate_tree(sort_method, groups)
            self._tree_sort = sort_method
            self._restore_view()
            logger.debug("Loaded FITS data with %s sorting", sort_method)

        def failed(exc):
            if generation != self._load_generation:
                return
            self._loading = False
            self.file_tree.setEnabled(True)
            self._loaded_signature = self._safe_signature()     # do not retry until the catalog changes again
            if not quiet:
                QMessageBox.warning(self, "Error", f"Failed to load FITS data: {exc}")

        run_in_worker(self, query, done, failed)

    @staticmethod
    def _item_key(item):
        """Identifies a row across reloads: a frame by its ID, a group by its heading."""
        if item.parent() is None:
            return "group", item.text(0)
        return "frame", item.data(0, Qt.ItemDataRole.UserRole)

    def _tree_items(self):
        for i in range(self.file_tree.topLevelItemCount()):
            group = self.file_tree.topLevelItem(i)
            yield group
            for j in range(group.childCount()):
                yield group.child(j)

    def _remember_view(self):
        """Note the open groups, the selection and the scroll position before the rows are replaced."""
        tree = self.file_tree
        if not tree.topLevelItemCount():
            return
        current, top = tree.currentItem(), tree.itemAt(0, 0)
        self._view = {
            "sort": self._tree_sort,
            "expanded": {item.text(0) for item in self._tree_items() if item.isExpanded()},
            "selected": {self._item_key(item) for item in tree.selectedItems()},
            "current": self._item_key(current) if current else None,
            # At the very top, stay there so that new rows come into view
            "top": self._item_key(top) if top and tree.verticalScrollBar().value() else None,
            "across": tree.horizontalScrollBar().value(),
        }

    def _restore_view(self):
        """Put back what :meth:`_remember_view` noted, unless the tree is now sorted differently."""
        tree, view = self.file_tree, self._view
        if not view or view["sort"] != self._tree_sort or not tree.topLevelItemCount():
            return
        items = {self._item_key(item): item for item in self._tree_items()}
        for heading in view["expanded"]:
            if ("group", heading) in items:
                items["group", heading].setExpanded(True)
        if view["current"] in items:
            tree.setCurrentItem(items[view["current"]], 0, QItemSelectionModel.SelectionFlag.NoUpdate)
        for key in view["selected"]:
            if key in items:
                items[key].setSelected(True)
        tree.doItemsLayout()        # the scroll bars need the new rows laid out
        if view["top"] in items:
            tree.scrollToItem(items[view["top"]], QAbstractItemView.ScrollHint.PositionAtTop)
        else:
            tree.verticalScrollBar().setValue(0)
        tree.horizontalScrollBar().setValue(view["across"])

    @classmethod
    def _safe_signature(cls):
        try:
            return cls._catalog_signature()
        except Exception:
            return None

    @staticmethod
    def _files_query(show_hidden, frame_filter, search_term):
        """The catalog query for the given filter settings (pure; safe on any thread)."""
        query = FitsFileModel.select()
        if not show_hidden:
            query = query.where((FitsFileModel.fitsFileHidden == False) | (FitsFileModel.fitsFileHidden.is_null()))
        if frame_filter == "Light Frames Only":
            query = query.where(FitsFileModel.fitsFileType.contains('Light'))
        elif frame_filter == "Calibration Frames Only":
            query = query.where(
                (FitsFileModel.fitsFileType.contains('Dark')) |
                (FitsFileModel.fitsFileType.contains('Bias')) |
                (FitsFileModel.fitsFileType.contains('Flat'))
            )
        if search_term:
            query = query.where(FitsFileModel.fitsFileObject.contains(search_term))
        return query

    def _get_fits_files_query(self, include_search=True):
        """The query for the current frame filter, deleted toggle and (optionally) search term."""
        return self._files_query(self.show_hidden_checkbox.isChecked(),
                                 self.frame_filter_combo.currentText(),
                                 self.search_term if include_search else "")

    @classmethod
    def _query_groups(cls, sort_method, show_hidden, frame_filter, search_term):
        """One query, grouped in Python: ``[(heading, [row, ...]), ...]`` in display order.

        A row is a plain tuple ``(object, type, date, exptime, filter, telescope, instrument,
        ccdtemp, filename, cloud_url, frame_id, location)``. (The earlier code ran one query per group.)"""
        from peewee import fn
        M = FitsFileModel
        query = cls._files_query(show_hidden, frame_filter, search_term)
        cols = (M.fitsFileObject, M.fitsFileType, M.fitsFileDate, M.fitsFileExpTime, M.fitsFileFilter,
                M.fitsFileTelescop, M.fitsFileInstrument, M.fitsFileCCDTemp, M.fitsFileName, M.fitsFileCloudURL,
                M.fitsFileId, M.fitsFileLocation)
        if sort_method == "Date":
            day = fn.DATE(M.fitsFileDate)
            raw = query.select(*cols, day).order_by(day.desc(), M.fitsFileObject).tuples()
            rows = [(r[:-1], r[-1]) for r in raw if r[-1]]      # files with no date are not listed
        elif sort_method == "Filter":
            raw = query.select(*cols).order_by(M.fitsFileFilter, M.fitsFileDate.desc()).tuples()
            rows = [(r, r[4] or "No Filter") for r in raw]
        else:
            raw = query.select(*cols).order_by(M.fitsFileObject, M.fitsFileDate.desc()).tuples()
            rows = [(r, r[0] or "Unknown") for r in raw]
        groups: list[tuple[str, list]] = []
        for row, heading in rows:
            heading = str(heading)
            if not groups or groups[-1][0] != heading:
                groups.append((heading, []))
            groups[-1][1].append(row)
        return groups

    def _populate_tree(self, sort_method, groups):
        """Build the tree items from ``_query_groups`` output (UI thread)."""
        from astrofiler.core.reconcile import missing_ids

        missing = missing_ids()
        self.file_tree.setUpdatesEnabled(False)
        try:
            for heading, rows in groups:
                parent_item = QTreeWidgetItem()
                parent_item.setText(0, heading)
                parent_item.setText(10 if sort_method == "Object" else 1, f"({len(rows)} files)")
                font = parent_item.font(0)
                font.setBold(True)
                parent_item.setFont(0, font)

                for obj, ftype, date, exp, filt, scope, instr, temp, filename, cloud, frame_id, location in rows:
                    child = QTreeWidgetItem()
                    child.setText(0, "" if sort_method == "Object" else (obj or ""))
                    child.setText(1, ftype or "")
                    child.setText(2, "" if sort_method == "Date" else (str(date) if date else ""))
                    child.setText(3, str(exp) if exp else "")
                    child.setText(4, "" if sort_method == "Filter" else (filt or ""))
                    child.setText(5, scope or "")
                    child.setText(6, instr or "")
                    child.setText(7, str(temp) if temp else "")
                    child.setData(0, Qt.ItemDataRole.UserRole, frame_id)
                    child.setData(8, Qt.ItemDataRole.UserRole, location or "local")
                    if filename and location == "on_master":              # LIB-220: only the catalog row is here
                        child.setIcon(8, self.master_icon)
                        child.setToolTip(8, f"On the Master: {os.path.basename(filename)} (right-click to Retrieve)")
                        child.setText(10, filename)
                    elif filename and frame_id in missing:                # LIB-360: not found by the last scan
                        child.setText(8, "Missing")
                        child.setToolTip(8, f"Not found by the last scan: {filename}")
                        child.setText(10, filename)
                    elif filename:
                        child.setIcon(8, self.local_icon)
                        child.setToolTip(8, f"Local file: {os.path.basename(filename)}")
                        child.setText(10, filename)
                    if cloud:
                        child.setIcon(9, self.cloud_icon)
                        child.setToolTip(9, f"Cloud file: {cloud}")
                    parent_item.addChild(child)

                self.file_tree.addTopLevelItem(parent_item)
                parent_item.setExpanded(False)
        finally:
            self.file_tree.setUpdatesEnabled(True)


    def _show_multi_file_menu(self, selected, position) -> None:
        """The context menu for several selected rows."""
        files = [
            it.text(10) for it in selected
            if it.parent() is not None and it.text(10) and it.data(8, Qt.ItemDataRole.UserRole) != "on_master"
        ]
        if not files:
            return
        multi_menu = QMenu(self)
        multi_delete = multi_menu.addAction(f"Delete ({len(files)} files)")
        multi_delete.setToolTip("Delete the selected files")
        multi_hard = multi_menu.addAction(f"Hard Delete ({len(files)} files)")
        multi_hard.setToolTip("Permanently delete the selected files from disk")
        multi_restore = None
        hidden = _hidden_among(files)
        if hidden:
            multi_restore = multi_menu.addAction(f"Restore ({len(hidden)} files)")
            multi_restore.setToolTip("Show these hidden frames again and move them back out of Archive")
        chosen = multi_menu.exec(self.file_tree.mapToGlobal(position))
        if chosen == multi_delete:
            self._delete_files(files)
        elif chosen == multi_hard:
            self._hard_delete_files(files)
        elif multi_restore and chosen == multi_restore:
            self._restore_files(hidden)

    def show_file_context_menu(self, position):
        """Show context menu for file items"""
        item = self.file_tree.itemAt(position)
        if not item:
            return

        # Several rows selected: only Delete and Hard Delete are offered (applying to every selected file row).
        selected = self.file_tree.selectedItems()
        if len(selected) > 1 and item in selected:
            self._show_multi_file_menu(selected, position)
            return

        sort_mode = (self.sort_combo.currentText() or "").strip()

        # Determine object name (target) for this context.
        # - Object sort: parent items represent targets
        # - Date/Filter sorts: child items carry the object name in column 0
        object_name = ""
        if sort_mode == "Object":
            if item.parent() is None:
                object_name = (item.text(0) or "").strip()
            else:
                object_name = (item.parent().text(0) or "").strip()
        else:
            if item.parent() is not None:
                object_name = (item.text(0) or "").strip()

        # Determine filename if this is a file item
        filename = ""
        if item.parent() is not None:
            filename = item.text(10)  # Filename is in column 10

        # Create context menu
        context_menu = QMenu(self)

        # Add Variable Star action when we have a real target name.
        add_var_action = None
        if object_name and object_name.lower() not in ["unknown", "bias", "dark", "flat"]:
            add_var_action = context_menu.addAction("Add Variable Star")
            add_var_action.setToolTip(f"Mark '{object_name}' as a variable-star photometry target")

        # File-specific actions (only for child items)
        view_action = None
        delete_action = None
        hard_delete_action = None
        restore_action = None
        retrieve_action = None
        frame_id = item.data(0, Qt.ItemDataRole.UserRole) if item.parent() is not None else None
        on_master = item.parent() is not None and item.data(8, Qt.ItemDataRole.UserRole) == "on_master"
        if on_master and frame_id:
            retrieve_action = context_menu.addAction("Retrieve")
            retrieve_action.setToolTip("Fetch this frame back from the Master and keep it on this computer")
        if filename and not on_master:
            # Add View action
            view_action = context_menu.addAction("View")
            view_action.setToolTip("Open file with external viewer")

            # Add Delete action
            delete_action = context_menu.addAction("Delete")
            delete_action.setToolTip("Hide this frame; the file moves to the Archive folder")
            if _hidden_among([filename]):
                restore_action = context_menu.addAction("Restore")
                restore_action.setToolTip("Show this hidden frame again and move it back out of Archive")

            hard_delete_action = context_menu.addAction("Hard Delete")
            hard_delete_action.setToolTip("Permanently delete the file from disk")

        if context_menu.isEmpty():
            return

        # Show the context menu
        action = context_menu.exec(self.file_tree.mapToGlobal(position))
        if not action:
            return

        if add_var_action and action == add_var_action:
            self._add_variable_star(object_name)
            return

        if retrieve_action and action == retrieve_action:
            self._retrieve_frame(str(frame_id))
            return

        if view_action and action == view_action:
            self._view_file(filename)
            return

        if restore_action and action == restore_action:
            self._restore_files([filename])
        if delete_action and action == delete_action:
            self._delete_file(filename)
            return

        if hard_delete_action and action == hard_delete_action:
            self._hard_delete_files([filename])
            return

    def _retrieve_frame(self, frame_id: str, view_after: str = "") -> None:
        """Fetch an On Master frame back (LIB-210) on a worker thread, then refresh the list."""
        from astrofiler.core.location import LocationError, ensure_local_sync

        def fetch():
            return str(ensure_local_sync(frame_id))

        def done(path):
            self.load_fits_data()
            if view_after:
                self._view_file(view_after)
            else:
                QMessageBox.information(self, "Retrieve", f"The frame is back on this computer:\n{path}")

        def failed(exc):
            text = str(exc) if isinstance(exc, LocationError) else f"The frame could not be retrieved: {exc}"
            QMessageBox.warning(self, "Retrieve", text)

        run_in_worker(self, fetch, done, failed)

    def _add_variable_star(self, object_name: str) -> None:
        """Add a target name to the VariableStars table."""
        try:
            from astrofiler.models import VariableStars

            target = (object_name or "").strip()
            if not target or target.lower() in ["unknown", "bias", "dark", "flat"]:
                QMessageBox.information(self, "Variable Star", "Select a valid target name.")
                return

            _record, created = VariableStars.get_or_create(target_name=target)
            if created:
                QMessageBox.information(self, "Variable Star", f"Added variable star target: {target}")
            else:
                QMessageBox.information(self, "Variable Star", f"Already marked as variable star: {target}")

        except Exception as e:
            logger.exception(f"Error adding variable star target '{object_name}'")
            QMessageBox.critical(self, "Error", f"Failed to add variable star target:\n{e!s}")

    def _view_file(self, filename):
        """View file with configured external viewer"""
        try:
            # Check if file exists
            if not os.path.exists(filename):
                QMessageBox.warning(self, "File Not Found", f"File not found: {filename}")
                return

            # Read configuration to get FITS viewer path
            config = load_library_config()
            fits_viewer_path = config.get('DEFAULT', 'fits_viewer_path', fallback=None)

            from .viewer import open_fits_file
            open_fits_file(filename, fits_viewer_path)

        except Exception as e:
            logger.exception(f"Error viewing file {filename}")
            QMessageBox.critical(self, "Error", f"Failed to open file:\n{e!s}")

    def _delete_files(self, filenames):
        """Soft-delete several files after a single confirmation (same semantics as :meth:`_delete_file`)."""
        try:
            config = load_library_config()
            if not config.getboolean('DEFAULT', 'suppress_delete_warnings', fallback=False):
                reply, dont_ask_again = self._show_delete_confirmation_with_checkbox(
                    filenames[0], count=len(filenames))
                if dont_ask_again:
                    config.set('DEFAULT', 'suppress_delete_warnings', 'True')
                    save_library_config(config)
                if not reply:
                    return

            updated = archive.hide_paths(filenames, HIDDEN_BY_USER)
            logger.info("Hid %d of %d selected files", updated, len(filenames))
            self.load_fits_data()
            if updated < len(filenames):
                QMessageBox.warning(self, "Delete",
                                    f"{len(filenames) - updated} of {len(filenames)} files were not found in the database.")
        except Exception as e:
            logger.exception("Error deleting selected files")
            QMessageBox.critical(self, "Error", f"Failed to delete files:\n{e!s}")

    def _hard_delete_files(self, filenames):
        """Delete files from disk and drop their catalog records (LIB-270).

        Always asks first: it cannot be undone, so ``suppress_delete_warnings`` does not apply.
        """
        count = len(filenames)
        subject = os.path.basename(filenames[0]) if count == 1 else f"{count} selected files"
        reply = QMessageBox.warning(
            self, "Hard Delete",
            f"Permanently delete {subject}?\n\nThe file{'' if count == 1 else 's'} will be removed from "
            "disk and from the Library. This cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if reply != QMessageBox.StandardButton.Yes:
            return

        failed = []
        originals = []
        for filename in filenames:
            record = FitsFileModel.get_or_none(FitsFileModel.fitsFileName == filename)
            originals += [r for r in [_hidden_original(record)] if r is not None]
            try:
                # A file already gone from disk still has its record removed.
                with contextlib.suppress(FileNotFoundError):
                    os.remove(filename)
                FitsFileModel.delete().where(FitsFileModel.fitsFileName == filename).execute()
                logger.info("Hard-deleted %s", filename)
            except Exception as e:
                logger.exception("Error hard-deleting %s", filename)
                failed.append(f"{os.path.basename(filename)}: {e}")
        originals = [r for r in originals if archive.calibrated_copy(r) is None]
        if originals and QMessageBox.question(
                self, "Hard Delete",
                f"Show the uncalibrated original{'' if len(originals) == 1 else 's'} of the deleted calibrated "
                f"frame{'' if len(originals) == 1 else 's'} again?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes) == QMessageBox.StandardButton.Yes:
            self._restore_files([r.fitsFileName for r in originals], reload=False)
        self.load_fits_data()
        if failed:
            QMessageBox.critical(self, "Hard Delete",
                                 "These files could not be deleted:\n\n" + "\n".join(failed[:10]))

    def _restore_files(self, filenames, reload: bool = True):
        """Make hidden frames visible again, moving them back out of Archive (LIB-350)."""
        failed = []
        for filename in filenames:
            record = FitsFileModel.get_or_none(FitsFileModel.fitsFileName == filename)
            if record is None or not record.fitsFileHidden:
                continue
            try:
                archive.restore(record)
            except archive.ArchiveError as e:
                logger.exception("Error restoring %s", filename)
                failed.append(str(e))
        if reload:
            self.load_fits_data()
        if failed:
            QMessageBox.critical(self, "Restore", "\n".join(failed[:10]))

    def _delete_file(self, filename):
        """Delete file from disk"""
        try:
            # Check if file exists
            if not os.path.exists(filename):
                QMessageBox.warning(self, "File Not Found", f"File not found: {filename}")
                return

            # Read configuration to check suppress_delete_warnings
            config = load_library_config()
            suppress_warnings = config.getboolean('DEFAULT', 'suppress_delete_warnings', fallback=False)

            # Show confirmation dialog only if warnings are not suppressed
            if not suppress_warnings:
                # Create custom dialog with checkbox
                reply, dont_ask_again = self._show_delete_confirmation_with_checkbox(filename)

                # If user checked "Don't ask again", update config file
                if dont_ask_again:
                    config.set('DEFAULT', 'suppress_delete_warnings', 'True')
                    save_library_config(config)

                if not reply:
                    return
            # If warnings are suppressed, proceed directly without confirmation

            # Hide the frame: its file moves to Archive (LIB-350)
            try:
                # Update the database record to mark as soft-deleted
                update_count = archive.hide_paths([filename], HIDDEN_BY_USER)

                if update_count > 0:
                    logger.info(f"Soft-deleted file in database: {filename}")

                    # Refresh the display
                    self.load_fits_data()

                    # The "File Soft-Deleted" notice is a delete warning too, so honour the setting.
                    if not config.getboolean('DEFAULT', 'suppress_delete_warnings', fallback=False):
                        QMessageBox.information(self, "File Soft-Deleted",
                                              f"File marked as deleted:\n{os.path.basename(filename)}\n\n"
                                              f"The file is hidden and has moved to the Archive folder.\n"
                                              f"Check 'Show Hidden' to see it again.")
                    logger.info(f"Successfully soft-deleted file: {filename}")
                else:
                    logger.warning(f"File not found in database: {filename}")
                    QMessageBox.warning(self, "File Not Found", f"File not found in database: {filename}")

            except Exception as db_error:
                logger.exception("Error soft-deleting file from database")
                QMessageBox.warning(self, "Database Error", f"Could not mark file as deleted:\n{db_error!s}")

        except PermissionError:
            QMessageBox.critical(self, "Permission Error", f"Permission denied. Cannot delete file:\n{os.path.basename(filename)}")
            logger.exception(f"Permission denied deleting file: {filename}")
        except FileNotFoundError:
            QMessageBox.warning(self, "File Not Found", f"File not found:\n{os.path.basename(filename)}")
            logger.warning(f"File not found for deletion: {filename}")
        except Exception as e:
            logger.exception(f"Error deleting file {filename}")
            QMessageBox.critical(self, "Error", f"Failed to delete file:\n{e!s}")

    def _show_delete_confirmation_with_checkbox(self, filename, count=1):
        """Show delete confirmation dialog with 'Do not ask again' checkbox"""
        dialog = QDialog(self)
        dialog.setWindowTitle("Delete File" if count == 1 else "Delete Files")
        dialog.setModal(True)

        layout = QVBoxLayout(dialog)

        # Message label
        subject = ("this file" if count == 1 else f"these {count} files")
        shown = os.path.basename(filename) if count == 1 else f"{count} selected files"
        message = QLabel(f"Are you sure you want to delete {subject}?\n\n{shown}\n\nThe file will be hidden and moved to the repository's Archive folder, not removed.\nYou can view deleted files using the 'Show Hidden' checkbox.")
        message.setWordWrap(True)
        layout.addWidget(message)

        # Checkbox
        checkbox = QCheckBox("Do not ask again")
        layout.addWidget(checkbox)

        # Buttons
        button_box = QDialogButtonBox(QDialogButtonBox.Yes | QDialogButtonBox.No, dialog)
        button_box.accepted.connect(dialog.accept)
        button_box.rejected.connect(dialog.reject)
        layout.addWidget(button_box)

        # Show dialog and get result
        result = dialog.exec()
        confirmed = (result == QDialog.DialogCode.Accepted)
        dont_ask_again = checkbox.isChecked()

        return confirmed, dont_ask_again

    def on_item_double_clicked(self, item, column):
        """Handle double-click on tree widget items"""
        # Only handle double-clicks on child items (actual files), not parent items
        if item.parent() is None:
            return

        # Get the filename from column 10
        filename = item.text(10)  # Filename is in column 10
        if item.data(8, Qt.ItemDataRole.UserRole) == "on_master" and item.data(0, Qt.ItemDataRole.UserRole):
            self._retrieve_frame(str(item.data(0, Qt.ItemDataRole.UserRole)), view_after=filename)   # LIB-210
        elif filename:
            self._view_file(filename)

    def perform_search(self):
        """Perform search."""
        self.search_term = self.search_input.text().strip()
        self.load_fits_data()

    def clear_search(self):
        """Clear search."""
        self.search_input.clear()
        self.search_term = ""
        self.load_fits_data()

    def _regenerate_sessions(self, trigger):
        """Create sessions for newly imported files, if the Sessions page has been wired in."""
        sessions_widget = self.sessions_widget
        if sessions_widget is None:
            logger.warning("No sessions widget attached; skipping auto-regeneration after %s", trigger)
            return
        try:
            logger.info("Auto-regenerating sessions after %s...", trigger)
            sessions_widget.auto_regenerate_sessions()
        except Exception:
            logger.exception(f"Error auto-regenerating sessions after {trigger}")

    def show_download_dialog(self):
        """Show the download dialog for smart telescopes."""
        try:
            dialog = SmartTelescopeDownloadDialog(self)
            result = dialog.exec()

            # If the download flow completed successfully, refresh Images and
            # create sessions for newly imported (unassigned) files.
            if result == QDialog.DialogCode.Accepted:
                self.load_fits_data()

                self._regenerate_sessions("Download")
        except Exception as e:
            logger.exception("Error opening download dialog")
            QMessageBox.critical(self, "Error", f"Error opening download dialog: {e}")

    def load_repo(self):
        """Load the repository by running registerFitsImages with progress dialog."""
        try:
            from astrofiler.core import fitsProcessing

            # Show warning dialog first
            warning_msg = ("This function creates folders, renames files, and moves them into the folder structure.\n\n"
                          "This operation will:\n"
                          "• Scan your source directory for FITS and XISF files\n"
                          "• Convert XISF files to FITS format automatically\n"
                          "• Create an organized folder structure\n"
                          "• Move and rename files according to their metadata\n\n"
                          "Do you want to continue?")

            reply = QMessageBox.question(
                self,
                "Load Repository Warning",
                warning_msg,
                QMessageBox.Ok | QMessageBox.Cancel,
                QMessageBox.Cancel
            )

            if reply != QMessageBox.Ok:
                return

            progress_dialog = None
            was_cancelled = False

            # Create progress dialog
            progress_dialog = QProgressDialog("Scanning for FITS and XISF files...", "Cancel", 0, 100, self)
            progress_dialog.setWindowTitle("Loading Repository")
            progress_dialog.setWindowModality(Qt.WindowModality.WindowModal)
            progress_dialog.setMinimumDuration(0)  # Show immediately
            progress_dialog.setValue(0)  # Set initial value
            progress_dialog.show()
            QApplication.processEvents()  # Process events to show dialog

            # Small delay to ensure dialog is visible
            import time
            time.sleep(0.1)

            def update_progress(current, total, filename):
                """Progress callback function"""
                nonlocal was_cancelled
                try:
                    logger.debug(f"Progress callback called: {current}/{total} - {filename}")

                    # Don't check cancellation if already cancelled
                    if was_cancelled:
                        logger.debug("Already cancelled, returning False")
                        return False

                    # Check if dialog was cancelled before updating
                    if progress_dialog and progress_dialog.wasCanceled():
                        logger.debug("User cancelled the operation")
                        was_cancelled = True
                        return False  # Signal to stop processing

                    if progress_dialog:
                        progress = int((current / total) * 100) if total > 0 else 0
                        progress_dialog.setValue(progress)
                        progress_dialog.setLabelText(f"Processing {current}/{total}: {os.path.basename(filename)}")
                        QApplication.processEvents()  # Keep UI responsive

                        # Check again after processing events
                        if progress_dialog.wasCanceled():
                            logger.debug("User cancelled the operation during update")
                            was_cancelled = True
                            return False

                    logger.debug(f"Progress callback returning True for {filename}")
                    return True  # Continue processing
                except Exception:
                    logger.exception("Error in progress callback")
                    return True  # Continue on callback errors

            # Create and run the FITS processing
            fits_processor = fitsProcessing()

            master_ids = []

            # Register any existing master calibration frames in the source folder (silent)
            try:
                # Keep the UI responsive during master scan/move
                if progress_dialog:
                    progress_dialog.setLabelText("Scanning for Masters...")
                    # Indeterminate range; we don't pre-count (faster, avoids UI freeze)
                    progress_dialog.setRange(0, 0)
                    progress_dialog.setValue(0)
                    QApplication.processEvents()

                def update_master_progress(_current, _total, _filename):
                    nonlocal was_cancelled
                    try:
                        if was_cancelled:
                            return False
                        if progress_dialog and progress_dialog.wasCanceled():
                            was_cancelled = True
                            return False
                        if progress_dialog:
                            # No filenames here; just keep the UI (and Cancel) responsive.
                            QApplication.processEvents()
                            if progress_dialog.wasCanceled():
                                was_cancelled = True
                                return False
                        return True
                    except Exception:
                        return True

                master_ids = fits_processor.registerMasters(
                    progress_callback=update_master_progress,
                    source_folder=fits_processor.sourceFolder,
                    moveFiles=True,
                    precount=False,
                )

                if was_cancelled:
                    if progress_dialog:
                        progress_dialog.close()
                    QMessageBox.information(self, "Cancelled", "Repository loading was cancelled by user.")
                    logger.debug("Operation was cancelled by user during master import")
                    return

                if progress_dialog:
                    progress_dialog.setRange(0, 100)
                    progress_dialog.setValue(0)
                    progress_dialog.setLabelText("Scanning for FITS and XISF files...")
                    QApplication.processEvents()
            except Exception as e:
                logger.debug(f"registerMasters (Load New) failed or skipped: {e}")

            logger.debug("Starting registerFitsImages with progress callback")
            result = fits_processor.registerFitsImages(moveFiles=True, progress_callback=update_progress)

            # Handle the new tuple return format (registered_files, duplicate_count)
            if isinstance(result, tuple):
                registered_files, duplicate_count = result
            else:
                # Backward compatibility for old return format
                registered_files = result
                duplicate_count = 0

            logger.debug(f"registerFitsImages completed, registered {len(registered_files)} files, duplicates {duplicate_count}")

            # Close progress dialog
            if progress_dialog:
                progress_dialog.close()

            # Check if operation was cancelled or completed normally
            if was_cancelled:
                QMessageBox.information(self, "Cancelled", "Repository loading was cancelled by user.")
                logger.debug("Operation was cancelled by user")
            elif len(registered_files) == 0:
                if duplicate_count > 0:
                    QMessageBox.information(self, "No New Files", f"No new FITS files were processed. {duplicate_count} duplicate files were skipped.")
                else:
                    if master_ids:
                        QMessageBox.information(
                            self,
                            "No FITS Images",
                            f"No FITS images found to process in the source directory. Registered/updated {len(master_ids)} master files."
                        )
                    else:
                        QMessageBox.information(self, "No Files", "No FITS files found to process in the source directory.")
                logger.info("No FITS files found to process")
            else:
                if duplicate_count > 0:
                    QMessageBox.information(self, "Success", f"Repository loading completed successfully! Processed {len(registered_files)} files, skipped {duplicate_count} duplicates.")
                else:
                    QMessageBox.information(self, "Success", f"Repository loading completed successfully! Processed {len(registered_files)} files.")
                self.load_fits_data()  # Refresh the display

                # Auto-regenerate sessions after new files are loaded
                self._regenerate_sessions("Load New")

                logger.info("Operation completed successfully")

        except ImportError:
            QMessageBox.warning(self, "Error", "Could not import core module. Please check your installation.")
        except Exception as e:
            if progress_dialog:
                progress_dialog.close()
            logger.exception("Error in load_repo")
            QMessageBox.critical(self, "Error", f"An error occurred while loading the repository:\n{e!s}")

    def sync_repo(self):
        """Regenerate: match every file in the repository to its record, without removing any (LIB-360)."""
        if not self._confirm("Regenerate",
                             "This brings the Library up to date with the files in your repository.\n\n"
                             "• Every folder except Archive is scanned\n"
                             "• New files are added; changed and moved files are updated\n"
                             "• No record is removed, so hidden frames, notes and sessions are kept\n"
                             "• A recorded file that cannot be found is marked Missing\n"
                             "• No file is moved or renamed\n\n"
                             "Do you want to continue?"):
            return
        from astrofiler.core.reconcile import reconcile

        report = self._run_with_progress("Regenerate", "Scanning", lambda progress: reconcile(progress=progress))
        if report is not None:
            self._show_report("Regenerate", report)
            self.load_fits_data()

    def recover_catalog(self):
        """Rebuild a lost database from the files, including the hidden ones under Archive (LIB-360)."""
        if not self._confirm("Recover Catalog",
                             "Use this when the Library database has been lost or replaced.\n\n"
                             "It does what Regenerate does, and also adds every file under Archive as a hidden "
                             "frame. Calibration state, the links between frames and hidden state are read back "
                             "from the files. Notes, quality measurements and cloud addresses cannot be recovered."
                             "\n\nNo file is moved or renamed. Do you want to continue?"):
            return
        from astrofiler.core.reconcile import recover_catalog

        report = self._run_with_progress("Recover Catalog", "Recovering",
                                         lambda progress: recover_catalog(progress=progress))
        if report is not None:
            self._show_report("Recover Catalog", report)
            self.load_fits_data()

    def update_library(self):
        """Bring a catalog from an earlier version into line: show what would change, then do it (LIB-370)."""
        from astrofiler.core.update_library import update_library

        plan = self._run_with_progress("Update Library", "Checking",
                                       lambda progress: update_library(dry_run=True, progress=progress))
        if plan is None:
            return
        if not plan.changes:
            QMessageBox.information(self, "Update Library", "The Library is up to date. Nothing needs to change.")
            return
        box = QMessageBox(QMessageBox.Question, "Update Library",
                          f"{plan.summary()}\n\nThe database is backed up first. Files are moved and renamed, "
                          "never deleted. Do you want to continue?", QMessageBox.Ok | QMessageBox.Cancel, self)
        box.setDefaultButton(QMessageBox.Cancel)
        box.setDetailedText(plan.details())
        if box.exec() != QMessageBox.Ok:
            return
        report = self._run_with_progress("Update Library", "Updating",
                                         lambda progress: update_library(dry_run=False, progress=progress))
        if report is not None:
            self._show_report("Update Library", report)
            self.load_fits_data()

    def _confirm(self, title, text) -> bool:
        return QMessageBox.question(self, title, text, QMessageBox.Ok | QMessageBox.Cancel,
                                    QMessageBox.Cancel) == QMessageBox.Ok

    def _run_with_progress(self, title, verb, work):
        """Run *work(progress)* behind a cancellable progress dialog; its report, or None if it failed."""
        dialog = QProgressDialog(f"{verb}...", "Cancel", 0, 100, self)
        dialog.setWindowTitle(title)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.show()

        def progress(current, total, filename):
            if dialog.wasCanceled():
                return False
            dialog.setValue(int(current / total * 100) if total else 0)
            dialog.setLabelText(f"{verb} {current}/{total}: {os.path.basename(filename)}")
            QApplication.processEvents()
            return not dialog.wasCanceled()

        try:
            return work(progress)
        except Exception as e:
            logger.exception("Error in %s", title)
            QMessageBox.critical(self, "Error", f"{title} failed:\n{e!s}")
            return None
        finally:
            dialog.close()

    def _show_report(self, title, report):
        heading = f"{title} was cancelled before it finished." if report.cancelled else f"{title} has finished."
        box = QMessageBox(QMessageBox.Information, title, f"{heading}\n\n{report.summary()}", QMessageBox.Ok, self)
        if report.details():
            box.setDetailedText(report.details())
        box.exec()

    def clear_files(self):
        """Clear the file tree and delete all records from the database."""
        reply = QMessageBox.question(self, "Clear Repository",
                                    "Are you sure you want to clear all files from the repository?\n\nThis will remove all database records but not delete physical files.",
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            try:
                # Clear the tree widget
                self.file_tree.clear()

                # Delete all fitsSession records from the database
                deleted_sessions = FitsSessionModel.delete().execute()

                # Delete all fitsFile records from the database
                deleted_files = FitsFileModel.delete().execute()

                QMessageBox.information(self, "Repository Cleared",
                                      f"Repository has been cleared.\n\nDeleted {deleted_sessions} sessions and {deleted_files} files from database.")
                logger.info(f"Clear repository completed: {deleted_sessions} sessions, {deleted_files} files")

            except Exception as e:
                logger.exception("Error clearing repository")
                QMessageBox.critical(self, "Error", f"Failed to clear repository:\n{e!s}")

    def show_repo_folder(self):
        """Open the repository folder in the OS file browser."""
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        from astrofiler.config import get_repository_path

        folder = os.path.abspath(get_repository_path())
        if not os.path.isdir(folder):
            QMessageBox.warning(self, "Show Repo", f"Repository folder not found:\n{folder}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def load_log_content(self):
        """Load the current log file content into the text area"""
        try:
            if os.path.exists(self.log_file_path):
                with open(self.log_file_path, encoding='utf-8') as file:
                    content = file.read()
                    self.log_text.setPlainText(content)
                    # Scroll to the bottom to show latest entries
                    cursor = self.log_text.textCursor()
                    cursor.movePosition(QTextCursor.MoveOperation.End)
                    self.log_text.setTextCursor(cursor)
                    logger.debug("Log content loaded successfully")
            else:
                self.log_text.setPlainText("Log file not found.")
                logger.warning(f"Log file not found: {self.log_file_path}")
        except Exception as e:
            self.log_text.setPlainText(f"Error loading log file: {e!s}")
            logger.exception("Error loading log file")
