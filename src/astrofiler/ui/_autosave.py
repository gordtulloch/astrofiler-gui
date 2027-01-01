"""Auto-save for the Equipment pages.

The Equipment pages used to end in a Save button. :func:`install_autosave`
replaces it: the page's existing save function is run whenever the user
finishes editing a field (leaves it or presses Enter), picks a different
combo-box entry, or ticks a check box. Saving is a single small database
write, so doing it per field is cheap; doing it on every keystroke would
store half-typed host names, which is why only *finished* edits count.

Programmatic changes (a Pier switch reloading the page) never save: the
signals used here are all user-initiated ones.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer, Slot
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QLineEdit, QWidget,
)

from astrofiler.ui.later import call_later

logger = logging.getLogger(__name__)

_WIRED = "_galileo_autosave_wired"


def _is_inner_editor(widget: QWidget) -> bool:
    """True for the QLineEdit a spin box or editable combo owns internally."""
    return isinstance(widget, QLineEdit) and isinstance(
        widget.parent(), (QAbstractSpinBox, QComboBox)
    )


def _input_widgets(root: QWidget) -> list[QWidget]:
    found: list[QWidget] = []
    for w in root.findChildren(QWidget):
        if isinstance(w, QComboBox | QAbstractSpinBox) or (isinstance(w, QLineEdit) and not _is_inner_editor(w)) or (isinstance(w, QAbstractButton) and w.isCheckable()):
            found.append(w)
    return found


def _value(w: QWidget):
    if isinstance(w, QAbstractButton):
        return w.isChecked()
    if isinstance(w, QComboBox):
        return w.currentText()
    return w.text()  # QLineEdit and spin boxes (text includes prefix/suffix)


class Autosave(QObject):
    """Runs *save* when a field of *page* is finished with and its value changed."""

    def __init__(self, page: QWidget, save: Callable[[], None]) -> None:
        super().__init__(page)
        self._page = page
        self._save = save
        self._last: tuple | None = None
        self._saving = False
        self.rewire()
        QApplication.instance().focusChanged.connect(self._focus_changed)

    # -- wiring ------------------------------------------------------------
    def rewire(self) -> None:
        """Hook up any input widget not yet connected (call after adding a panel)."""
        for w in _input_widgets(self._page):
            if w.property(_WIRED):
                continue
            w.setProperty(_WIRED, True)
            if isinstance(w, QAbstractButton):
                w.clicked.connect(self.trigger)
            elif isinstance(w, QComboBox):
                w.activated.connect(self.trigger)
                if w.isEditable() and w.lineEdit() is not None:
                    w.lineEdit().editingFinished.connect(self.trigger)
            else:  # QLineEdit, QAbstractSpinBox
                w.editingFinished.connect(self.trigger)

    def _snapshot(self) -> tuple:
        return tuple(_value(w) for w in _input_widgets(self._page))

    def resync(self) -> None:
        """Take what the page shows now as saved (after it was reloaded or cleared)."""
        self._last = self._snapshot()

    def _inside(self, widget: QWidget | None) -> bool:
        return widget is not None and (widget is self._page or self._page.isAncestorOf(widget))

    @Slot(QObject, QObject)
    def _focus_changed(self, old, new) -> None:
        if not self._inside(new):
            return
        self.rewire()  # a panel added since the last look
        if not self._inside(old):
            self._last = self._snapshot()  # entering the page: remember what's saved

    # -- saving --------------------------------------------------------------
    def trigger(self, *_args) -> None:
        """Save if anything changed since the last save (or since focus entered the page)."""
        if self._saving:
            return
        snap = self._snapshot()
        if snap == self._last:
            return
        self._last = snap
        self.save_now()

    def save_now(self) -> None:
        """Save unconditionally (for a change the page's input widgets don't show)."""
        if self._saving:
            return
        self._saving = True
        try:
            self._save()
        except Exception:
            logger.exception("Auto-save failed")
        finally:
            self._saving = False


class Debounce(QTimer):
    """Runs *action* once the changes reported to :meth:`poke` have paused.

    For settings whose effect is expensive (redrawing every screen, restarting a listener), where
    acting on each step of a spin box would be wrong."""

    def __init__(self, parent: QWidget, action: Callable[[], None], delay_ms: int = 800) -> None:
        super().__init__(parent)
        self.setSingleShot(True)
        self.setInterval(delay_ms)
        self.timeout.connect(action)

    def poke(self, *_args) -> None:
        self.start()


def install_autosave(page: QWidget, save: Callable[[], None]) -> Autosave:
    """Auto-save *page* by calling *save* whenever a field edit is finished."""
    autosave = Autosave(page, save)
    call_later(autosave, 0, autosave.rewire)  # once the page has finished building
    return autosave
