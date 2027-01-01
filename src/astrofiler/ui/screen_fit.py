# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Keeps every AstroFiler window and dialog no larger than the screen it is on.

Qt never shrinks a window below its layout's minimum size, even when maximised,
so one wide screen (or a long device name) could push a window past the edge of
a small display.
"""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QEvent, QObject, QRect, QSize, Qt
from PySide6.QtWidgets import (
    QAbstractSpinBox, QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QLayout, QLayoutItem, QLineEdit,
    QMainWindow, QScrollArea, QSizePolicy, QSpacerItem, QStackedWidget, QStyle, QStyleOptionComboBox, QStylePainter,
    QWidget,
)


# Smallest the main window may be dragged to (less on a smaller screen).
_MAIN_MIN_WIDTH, _MAIN_MIN_HEIGHT = 640, 480

# Narrowest an input field is squeezed to when the window is short of room.
_FIELD_MIN_WIDTH = 60


def fit_to_screen(window: QWidget) -> None:
    """Shrink and move *window* so it, frame included, lies within its screen's available area."""
    screen = window.screen() or QApplication.primaryScreen()
    if screen is None:
        return
    available = screen.availableGeometry()
    frame = window.frameGeometry()
    max_width = available.width() - max(0, frame.width() - window.width())
    max_height = available.height() - max(0, frame.height() - window.height())

    # An explicit minimum size takes precedence over the layout's, which is what lets the window shrink.
    hint = window.minimumSizeHint()
    if isinstance(window, QMainWindow):
        window.setMinimumSize(min(_MAIN_MIN_WIDTH, max_width), min(_MAIN_MIN_HEIGHT, max_height))
    elif max(hint.width(), window.minimumWidth()) > max_width or max(hint.height(), window.minimumHeight()) > max_height:
        window.setMinimumSize(min(max(hint.width(), window.minimumWidth(), 1), max_width),
                              min(max(hint.height(), window.minimumHeight(), 1), max_height))

    if window.windowState() & (Qt.WindowState.WindowMaximized | Qt.WindowState.WindowFullScreen):
        return  # the window system sizes it
    if window.width() > max_width or window.height() > max_height:
        window.resize(min(window.width(), max_width), min(window.height(), max_height))
        frame = window.frameGeometry()
        window.move(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)),
                    max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))


def let_field_shrink(widget: QWidget) -> None:
    """Let an input field narrow with the window; it still takes its content's width when there is room.

    Left alone if the code gave it a width of its own, or if it is the text part of a spin or combo box.
    """
    if not isinstance(widget, (QComboBox, QAbstractSpinBox, QLineEdit)) or widget.minimumWidth() > 0:
        return
    if isinstance(widget, QLineEdit) and isinstance(widget.parentWidget(), (QComboBox, QAbstractSpinBox)):
        return
    widget.setMinimumWidth(min(_FIELD_MIN_WIDTH, widget.maximumWidth()))


class _ScreenFitFilter(QObject):
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Polish and isinstance(watched, QWidget):
            let_field_shrink(watched)
        elif (event.type() == QEvent.Type.Show and isinstance(watched, (QMainWindow, QDialog))
                and watched.isWindow()):
            fit_to_screen(watched)
        return False


def install_screen_fit(window: QMainWindow) -> None:
    """Apply :func:`fit_to_screen` to *window* and to every dialog shown afterwards."""
    app: Any = QApplication.instance()
    if app is None:
        return
    if getattr(app, "_galileo_screen_fit", None) is None:
        app._galileo_screen_fit = _ScreenFitFilter(app)
        app.installEventFilter(app._galileo_screen_fit)
    fit_to_screen(window)


class ElidedComboBox(QComboBox):
    """A combo box that can be narrower than its text, which is then cut short with "…".

    It takes its content's width when there is room; the tooltip and the drop-down list show names in full.
    """

    def __init__(self, parent: QWidget | None = None, *, minimum_width: int = 60) -> None:
        super().__init__(parent)
        self.setMinimumWidth(minimum_width)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.currentTextChanged.connect(self.setToolTip)

    def paintEvent(self, _event) -> None:
        painter = QStylePainter(self)
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ComboBox, option)
        field = self.style().subControlRect(QStyle.ComplexControl.CC_ComboBox, option,
                                            QStyle.SubControl.SC_ComboBoxEditField, self)
        option.currentText = option.fontMetrics.elidedText(  # type: ignore[attr-defined]  # missing from PySide stubs
            option.currentText, Qt.TextElideMode.ElideRight, max(0, field.width() - 4))  # type: ignore[attr-defined]
        painter.drawControl(QStyle.ControlElement.CE_ComboBoxLabel, option)

    def showPopup(self) -> None:
        self.view().setMinimumWidth(self.view().sizeHintForColumn(0) + 24)
        super().showPopup()


class PageStack(QStackedWidget):
    """A stack whose height does not depend on its width.

    Qt works that out from every page, hidden ones included, so one wrapped paragraph on a page
    that is not showing would make the one on screen scroll.
    """

    def hasHeightForWidth(self) -> bool:
        return False


def scroll_when_too_small(widget: QWidget) -> QScrollArea:
    """*widget* in a frameless scroll area: it fills the space, and scrolls only below its minimum size."""
    area = QScrollArea()
    area.setObjectName("BodyScroll")
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidgetResizable(True)
    area.setWidget(widget)
    return area


def size_to_current_page(stack: QStackedWidget) -> None:
    """Make *stack*'s minimum size that of the page on screen, not of its largest page."""
    def _apply(_index: int = 0) -> None:
        for i in range(stack.count()):
            page = stack.widget(i)
            policy = (QSizePolicy.Policy.Preferred if page is stack.currentWidget()
                      else QSizePolicy.Policy.Ignored)
            page.setSizePolicy(policy, policy)
        stack.updateGeometry()

    stack.currentChanged.connect(_apply)
    _apply()

def scroll_sidebar(sidebar: QWidget) -> QScrollArea:
    """*sidebar* at its own width, scrolling up and down when the window is too short for it."""
    area = scroll_when_too_small(sidebar)
    area.setObjectName("SidebarScroll")
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    area.verticalScrollBar().setStyleSheet("QScrollBar:vertical { width: 6px; }")
    width = sidebar.maximumWidth() if sidebar.maximumWidth() < 16777215 else sidebar.sizeHint().width()
    area.setFixedWidth(width)
    return area


# The width a stretching item (a status message) asks for before it is moved to a line of its own.
_STRETCH_BASIS = 200


class WrapLayout(QLayout):
    """A row of controls that carries on to further lines when the window is too narrow for one.

    Used like a ``QHBoxLayout``: ``addWidget`` (with a stretch), ``addStretch``, ``addSpacing`` and
    ``insertWidget`` behave as they do there, line by line. ``addGroup`` keeps a label with its field.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[tuple[QLayoutItem, int]] = []      # (item, stretch)

    # --- building ---------------------------------------------------------------------------------

    def addItem(self, item: QLayoutItem) -> None:
        self._items.append((item, 0))
        self.invalidate()

    def addWidget(self, widget: QWidget, stretch: int = 0) -> None:
        self.insertWidget(len(self._items), widget, stretch)

    def insertWidget(self, index: int, widget: QWidget, stretch: int = 0) -> None:
        self.addChildWidget(widget)
        super().addWidget(widget)                            # makes the item and appends it
        item, _ = self._items.pop()
        self._items.insert(index, (item, stretch))
        self.invalidate()

    def addSpacing(self, width: int) -> None:
        self.addItem(QSpacerItem(width, 0, QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Minimum))

    def addStretch(self, stretch: int = 1) -> None:
        self._items.append((QSpacerItem(0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum), stretch or 1))
        self.invalidate()

    def addGroup(self, *widgets: QWidget) -> None:
        """Add *widgets* as one unit, which is never split over two lines."""
        group = QWidget()
        row = QHBoxLayout(group)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(self._gap())
        for widget in widgets:
            row.addWidget(widget)
        self.addWidget(group)

    # --- QLayout -----------------------------------------------------------------------------------

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        return self._items[index][0] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):
        if not 0 <= index < len(self._items):
            return None
        self.invalidate()
        return self._items.pop(index)[0]

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation.Horizontal

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def minimumSize(self) -> QSize:
        size = QSize()
        for item, _ in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def sizeHint(self) -> QSize:
        """Everything on one line."""
        visible = [(item, stretch) for item, stretch in self._items if not self._hidden(item)]
        width = sum(self._basis(item, stretch) for item, stretch in visible) + self._gap() * max(0, len(visible) - 1)
        height = max((item.sizeHint().height() for item, _ in visible), default=0)
        margins = self.contentsMargins()
        return QSize(width + margins.left() + margins.right(), height + margins.top() + margins.bottom())

    # --- arranging ---------------------------------------------------------------------------------

    def _gap(self) -> int:
        spacing = self.spacing()
        return spacing if spacing >= 0 else 6

    @staticmethod
    def _hidden(item: QLayoutItem) -> bool:
        return item.widget() is not None and item.isEmpty()

    @staticmethod
    def _basis(item: QLayoutItem, stretch: int) -> int:
        hint = item.sizeHint().width()
        return max(item.minimumSize().width(), min(hint, _STRETCH_BASIS)) if stretch else hint

    def _arrange(self, rect: QRect, *, apply: bool) -> int:
        """Lay the items out in *rect* (only measuring unless *apply*); the height they need."""
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        gap = self._gap()
        lines: list[list[tuple[QLayoutItem, int, int]]] = [[]]
        used = 0
        for item, stretch in self._items:
            if self._hidden(item):
                continue
            width = min(self._basis(item, stretch), max(0, area.width()))
            if lines[-1] and used + gap + width > area.width():
                lines.append([])
                used = 0
            if item.spacerItem() is not None and not stretch and not lines[-1]:
                continue                                     # no indent at the start of a line
            used += (gap if lines[-1] else 0) + width
            lines[-1].append((item, stretch, width))

        y = area.y()
        for number, line in enumerate(lines):
            spare = max(0, area.width() - sum(w for _, _, w in line) - gap * max(0, len(line) - 1))
            total = sum(stretch for _, stretch, _ in line)
            placed = [(item, width + (spare * stretch // total if total else 0)) for item, stretch, width in line]
            height = max((item.heightForWidth(width) if item.hasHeightForWidth() else item.sizeHint().height()
                          for item, width in placed), default=0)
            y += gap if number else 0
            if apply:
                x = area.x()
                for item, width in placed:
                    own = min(height, item.heightForWidth(width) if item.hasHeightForWidth()
                              else item.sizeHint().height())
                    item.setGeometry(QRect(x, y + (height - own) // 2, width, own))
                    x += width + gap
            y += height
        return y - rect.y() + margins.bottom()
