# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""The Sessions screen's Set Stretch window (LIB-260): a stacked image beside the Imaging screen's
histogram controls."""

from __future__ import annotations

import threading
from dataclasses import replace

import numpy as np
from astrofiler import histogram_stretch as hs
from astrofiler.ui.help import tag_help_screen
from astrofiler.ui.histogram_window import HistogramWindow
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from astrofiler.core.master_stacking import read_stretch_source

_DISPLAY_PIXELS = 1600      # the longest side of the picture that is redrawn as the stretch changes


def load_stretch_source(parent: QWidget, path: str) -> hs.Source:
    """:func:`read_stretch_source` on its own thread: a large stack takes seconds to read."""
    outcome: list = []

    def run() -> None:
        try:
            outcome.append((True, read_stretch_source(path)))
        except Exception as e:
            outcome.append((False, e))

    thread = threading.Thread(target=run, daemon=True, name="stretch-load")
    parent.setEnabled(False)
    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
    try:
        thread.start()
        while thread.is_alive():
            QApplication.processEvents()
            thread.join(0.05)
    finally:
        QApplication.restoreOverrideCursor()
        parent.setEnabled(True)
    ok, value = outcome[0]
    if not ok:
        raise value
    return value


class _Stretch:
    """What the histogram controls need of an ``ImagingService``, for one still picture."""

    def __init__(self, source: hs.Source) -> None:
        self._source = source
        self.stretch_level = hs.DEFAULT_STRETCH_LEVEL
        self.stretch_linked = source.linked
        self.stretch_manual: list | None = None

    def stretch_source(self) -> hs.Source:
        return self._source

    def stretch_params(self, source: hs.Source | None = None) -> list:
        if self.stretch_manual is not None:
            return list(self.stretch_manual)
        return hs.autostretch(self._source.histograms, self.stretch_level, self.stretch_linked)

    def set_stretch(self, level: int, rebuild: bool = True) -> None:
        self.stretch_level = max(0, min(100, int(level)))
        self.stretch_manual = None

    def set_stretch_params(self, params: list, rebuild: bool = True) -> None:
        self.stretch_manual = list(params)[:len(self._source.histograms)]

    def set_stretch_linked(self, linked: bool, rebuild: bool = True) -> None:
        self.stretch_linked = bool(linked)
        self.stretch_manual = None


class _Picture(QWidget):
    """An image scaled to fit, keeping its shape."""

    def __init__(self) -> None:
        super().__init__()
        self.pixmap = QPixmap()
        self.setMinimumSize(320, 240)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def show_array(self, image: np.ndarray) -> None:
        data = np.ascontiguousarray(image)
        fmt = QImage.Format.Format_Grayscale8 if data.ndim == 2 else QImage.Format.Format_RGB888
        height, width = data.shape[:2]
        self.pixmap = QPixmap.fromImage(QImage(data.data, width, height, data.strides[0], fmt))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if not self.pixmap.isNull():
            size = self.pixmap.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawPixmap((self.width() - size.width()) // 2, (self.height() - size.height()) // 2,
                               size.width(), size.height(), self.pixmap)
        painter.end()


class StretchDialog(QDialog):
    """Accepted by Save; :meth:`params` is then the stretch chosen."""

    def __init__(self, source: hs.Source, name: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Set Stretch — {name}")
        tag_help_screen(self, "library.sessions")

        # The histogram is of every pixel; the picture on screen is every nth, so dragging stays quick.
        step = max(1, -(-max(source.levels.shape[:2]) // _DISPLAY_PIXELS))
        self._shown = replace(source, levels=source.levels[::step, ::step])
        self._stretch = _Stretch(source)

        layout = QVBoxLayout(self)
        body = QHBoxLayout()
        layout.addLayout(body, 1)
        self.picture = _Picture()
        body.addWidget(self.picture, 1)

        self.histogram = HistogramWindow(lambda: self._stretch, lambda _service: self._redraw(), self)
        self.histogram.setWindowFlags(Qt.WindowType.Widget)     # a panel here, not a window of its own
        self.histogram.close_button.hide()
        self.histogram.rejected.connect(self.reject)            # Escape pressed inside the panel
        tag_help_screen(self.histogram, "imaging.histogram")
        body.addWidget(self.histogram)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        for button in buttons.findChildren(QPushButton):
            button.setAutoDefault(False)        # Enter in a number box must not save
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self.resize(1200, 700)
        self._redraw()

    def params(self) -> list:
        return self._stretch.stretch_params()

    def _redraw(self) -> None:
        self.picture.show_array(hs.render(self._shown, self.params()))
