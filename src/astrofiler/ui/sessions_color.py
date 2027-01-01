# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The Sessions screen's color images (LIB-310): made from one object's sessions, and shown as one thumbnail across
their rows."""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtGui import QIcon, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QMessageBox,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

from astrofiler.core import color_image
from astrofiler.models import fitsSession as FitsSessionModel
from astrofiler.processing import (
    DEEP,
    ProcessingCancelled,
    StackRequest,
    get_processing_service,
)

logger = logging.getLogger(__name__)

THUMBNAIL_COLUMN = 1
#: Set on the thumbnail cell of each component row: (thumbnail path, FITS path, row number, number of rows).
COLOR_ROLE = Qt.ItemDataRole.UserRole + 1
ROW_HEIGHT = 100                     # a session thumbnail's height
MAX_WIDTH = 450
CALIBRATION_OBJECTS = ("Bias", "Dark", "Flat", "FlatDark")


class PaddedDelegate(QStyledItemDelegate):
    """A column whose contents start a little further in: the gap between the thumbnails and the dates."""

    PADDING = 5

    def sizeHint(self, option, index) -> QSize:
        return super().sizeHint(option, index) + QSize(self.PADDING, 0)

    def paint(self, painter, option, index) -> None:
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        style = background.widget.style() if background.widget else QApplication.style()
        style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, background, painter, background.widget)
        inset = QStyleOptionViewItem(option)
        inset.rect = option.rect.adjusted(self.PADDING, 0, 0, 0)
        super().paint(painter, inset, index)


class ColorThumbnailDelegate(QStyledItemDelegate):
    """Paints each component row's share of the object's color thumbnail, so the rows show one image."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pictures: dict[str, QPixmap] = {}

    def forget(self) -> None:
        self._pictures.clear()

    def sizeHint(self, option, index) -> QSize:
        if index.data(COLOR_ROLE):
            return QSize(MAX_WIDTH, ROW_HEIGHT)
        return super().sizeHint(option, index)

    def paint(self, painter, option, index) -> None:
        cell = index.data(COLOR_ROLE)
        if not cell:
            super().paint(painter, option, index)
            return
        path, _fits, row, rows = cell
        background = QStyleOptionViewItem(option)
        self.initStyleOption(background, index)
        style = background.widget.style() if background.widget else QApplication.style()
        style.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, background, painter, background.widget)
        if path not in self._pictures:
            self._pictures[path] = QPixmap(path)
        picture = self._pictures[path]
        if picture.isNull():
            return
        rect = option.rect
        box = QSize(rect.width(), rect.height() * rows)
        size = picture.size().scaled(box, Qt.AspectRatioMode.KeepAspectRatio)
        target = QRect(rect.x() + (box.width() - size.width()) // 2,
                       rect.y() - row * rect.height() + (box.height() - size.height()) // 2,
                       size.width(), size.height())
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(painter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(target, picture)
        painter.restore()


if TYPE_CHECKING:
    from PySide6.QtWidgets import (
        QWidget as _MixinBase,  # type checkers see a widget (it is mixed into one)
    )
else:
    _MixinBase = object


class SessionsColorMixin(_MixinBase):
    """Makes and shows an object's LRGB or SHO image."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """Type checking only: the attributes this mixin uses are supplied by the class it is mixed into."""

    def _add_color_actions(self, context_menu, selected_items) -> dict:
        """Menu entries for one selected object row."""
        if len(selected_items) != 1 or selected_items[0].parent() or selected_items[0].text(0) in CALIBRATION_OBJECTS:
            return {}
        item = selected_items[0]
        able, why = get_processing_service().availability("finish", has_internal=False)
        actions = {}
        for kind in color_image.KINDS:
            action = context_menu.addAction(f"🎨 {kind} Color Image")
            action.setEnabled(able)
            action.setToolTip(f"Stack this object's subs and combine them into an {kind} color image." if able else why)
            actions[action] = (item, kind)
        if color_image.recall(item.text(0)):
            actions[context_menu.addAction("Show Filter Thumbnails")] = (item, None)
        context_menu.setToolTipsVisible(True)
        return actions

    def _run_color_action(self, item, kind: str | None) -> None:
        if kind is None:
            color_image.forget(item.text(0))
            self.load_sessions_data()
        else:
            self.make_color_image(item, kind)

    def make_color_image(self, item, kind: str) -> None:
        """LIB-310: stack each filter of the object from its subs, and have Siril combine the stacks."""
        object_name = item.text(0)
        try:
            channels: dict[str, list] = {}
            for index in range(item.childCount()):
                child = item.child(index)
                session = FitsSessionModel.get_by_id(child.data(0, Qt.ItemDataRole.UserRole))
                channel = color_image.channel_of(session.fitsSessionFilter, kind)
                if channel:
                    channels.setdefault(channel, []).append((child, session))
            missing = [color_image.CHANNEL_NAMES[c] for c in color_image.KINDS[kind] if c not in channels]
            if missing:
                QMessageBox.information(
                    self, f"{kind} Color Image",
                    f"{object_name} has no session through these filters: {', '.join(missing)}.")
                return

            stacks = {}
            for channel in color_image.KINDS[kind]:
                stack = self._stack_channel(object_name, channels[channel])
                if not stack:
                    return
                stacks[channel] = stack

            from astrofiler.core.utils import stack_file_name

            dates = sorted(str(s.fitsSessionDate or "unknown_date") for rows in channels.values() for _, s in rows)
            date_str = dates[0] if dates[0] == dates[-1] else f"{dates[0]}_to_{dates[-1]}"
            output = os.path.join(os.path.dirname(stacks["R" if kind == "LRGB" else "H"]),
                                  stack_file_name("color", object_name, kind, date_str))
            service = get_processing_service()
            picture = color_image.thumbnail_id(object_name)

            def combine(report):
                notes = service.color_image(stacks, kind, output, report)
                from astrofiler.core.master_manager import get_master_manager

                if not get_master_manager()._write_light_session_thumbnail(output, picture, width_px=MAX_WIDTH):
                    notes.append("The thumbnail could not be made.")
                return notes

            notes = self._in_background(f"Combining the {kind} color image...", combine)
            color_image.remember(object_name, kind, output)
            if notes:
                QMessageBox.information(self, f"{kind} Color Image", "\n\n".join(notes))
            self._open_path_in_external_viewer(output)
            self._expand_after_load = object_name
            self.load_sessions_data()

        except ProcessingCancelled as e:
            logger.info("Color image cancelled: %s", e)
        except Exception as e:
            logger.exception("Error creating the color image")
            QMessageBox.critical(self, "Error", f"Failed to create the color image:\n{e!s}")

    def _stack_channel(self, object_name: str, rows: list) -> str | None:
        """One filter's stack, from every session of it; ``None`` (the user having been told) if it cannot be made."""
        from astrofiler.core.utils import best_hfr_reference_path, stack_file_name

        frames: list = []
        for item, session in rows:
            candidates = self._stack_candidates(item, session)
            if candidates is None:
                return None
            frames += candidates
        files = [f.fitsFileName for f in frames if f.fitsFileName and os.path.exists(f.fitsFileName)]
        first = min((s for _, s in rows), key=lambda s: str(s.fitsSessionDate or ""))
        if len(files) < 2:
            QMessageBox.information(self, "Not Enough Frames",
                                    f"The {first.fitsSessionFilter} filter has fewer than 2 frames to stack.")
            return None
        dates = sorted(str(s.fitsSessionDate or "unknown_date") for _, s in rows)
        date_str = dates[0] if dates[0] == dates[-1] else f"{dates[0]}_to_{dates[-1]}"
        output = os.path.join(os.path.dirname(files[0]),
                              stack_file_name("stack", object_name, first.fitsSessionFilter, date_str))
        result = self._run_stack(StackRequest(files=files, output_path=output, mode=DEEP,
                                              reference_path=best_hfr_reference_path(frames),
                                              thumbnail_id=str(first.fitsSessionId), jpg=False))
        if result is None:
            return None
        if not result or not os.path.exists(output):
            QMessageBox.warning(self, "Stack Failed", f"Failed to stack the {first.fitsSessionFilter} frames.")
            return None
        return output

    def _show_color_thumbnail(self, parent_item, object_name: str, rows: list) -> list:
        """*rows* (``(row, tree item)``) with the color image's components first and marked to show its thumbnail."""
        found = color_image.recall(object_name)
        if not found:
            return rows
        path = self._get_thumbnail_path(color_image.thumbnail_id(object_name))
        parts, others = [], []
        for pair in rows:
            part = color_image.channel_of(pair[0]["session"].fitsSessionFilter, found["kind"])
            (parts if part else others).append(pair)
        if not path or not os.path.exists(path) or not parts:
            return rows
        for number, (_row, child) in enumerate(parts):
            child.setIcon(THUMBNAIL_COLUMN, QIcon())
            child.setData(THUMBNAIL_COLUMN, COLOR_ROLE, (path, found["fits"], number, len(parts)))
            child.setToolTip(THUMBNAIL_COLUMN, f"{found['kind']} color image: {found['fits']}")
        width = min(MAX_WIDTH, int(len(parts) * ROW_HEIGHT * 1.5))
        if self.sessions_tree.columnWidth(THUMBNAIL_COLUMN) < width:
            self.sessions_tree.setColumnWidth(THUMBNAIL_COLUMN, width)
        return parts + others
