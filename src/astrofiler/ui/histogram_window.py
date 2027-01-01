# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""The Imaging screen's Histogram window (IMG-190, IMG-240), modelled on Siril's Histogram
Transformation. It changes only how the preview is shown."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from astrofiler import histogram_stretch as hs

_COLOURS = {1: [QColor(200, 200, 200)], 3: [QColor(255, 70, 70), QColor(70, 220, 70), QColor(80, 140, 255)]}
_HANDLE = 14            # height of the strip under the plot that holds the three handles
_MAX_ZOOM = 64.0
_GAP = 1e-4             # the least distance kept between the shadows and highlights points


class HistogramPlot(QWidget):
    """The histogram, the transfer curve and the shadows / midtones / highlights handles. The wheel
    zooms about the pointer and dragging the plot pans."""

    edited = Signal(str, float)     # (StretchParams field, new value)
    hovered = Signal(str)
    zoomed = Signal(float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setMinimumSize(560, 260)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self.setProperty("helpKey", "histogram plot")
        self.histograms: list[np.ndarray] = []      # one per channel, any number of bins
        self.colours: list[QColor] = []
        self.visible_channels: list[bool] = []
        self.params = hs.StretchParams()
        self.full_scale = float(hs.MAX_LEVEL)
        self.showing_output = False
        self.log_scale, self.grid, self.curve = True, True, True
        self.zoom, self.start = 1.0, 0.0            # the visible part of the 0..1 axis
        self._drag: str | None = None
        self._pan_from: tuple[float, float] = (0.0, 0.0)

    # --- view -----------------------------------------------------------------
    def set_zoom(self, zoom: float, anchor: float | None = None) -> None:
        """Zoom the horizontal axis, keeping *anchor* (0..1 across the widget) still. With none, the view
        centres on the midtones handle, which is where a deep-sky frame's pixels are."""
        zoom = min(max(zoom, 1.0), _MAX_ZOOM)
        if anchor is None:
            anchor, value = 0.5, self.handle_values()["midtones"]
        else:
            value = self.start + anchor / self.zoom
        self.zoom = zoom
        self.start = min(max(value - anchor / zoom, 0.0), 1.0 - 1.0 / zoom)
        self.zoomed.emit(zoom)
        self.update()

    def _plot_height(self) -> int:
        return self.height() - _HANDLE

    def _x(self, value: float) -> float:
        return (value - self.start) * self.zoom * self.width()

    def _value(self, x: float) -> float:
        return self.start + x / max(1, self.width()) / self.zoom

    def handle_values(self) -> dict[str, float]:
        p = self.params
        return {"shadows": p.shadows, "midtones": p.shadows + p.midtones * (p.highlights - p.shadows),
                "highlights": p.highlights}

    # --- painting ---------------------------------------------------------------
    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        width, height = self.width(), self._plot_height()
        painter.fillRect(self.rect(), QColor("#1a1a1a"))
        if self.grid:
            painter.setPen(QPen(QColor(255, 255, 255, 30), 1))
            for i in range(1, 10):
                painter.drawLine(i * width // 10, 0, i * width // 10, height)
                painter.drawLine(0, i * height // 10, width, i * height // 10)
        self._paint_histograms(painter, width, height)
        if self.curve and not self.showing_output:
            self._paint_curve(painter, width, height)
        if not self.showing_output:
            self._paint_handles(painter, height)
        painter.end()

    def _paint_histograms(self, painter: QPainter, width: int, height: int) -> None:
        shown = [(h, c) for h, c, on in zip(self.histograms, self.colours, self.visible_channels, strict=True) if on]
        if not shown or width < 2:
            return
        high = self.start + 1.0 / self.zoom
        columns = [hs.rebin(h, self.start, high, width) for h, _c in shown]
        if self.log_scale:
            columns = [np.log1p(c) for c in columns]
        peak = max(float(c.max()) for c in columns) or 1.0
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)   # overlaps add to white
        for counts, (_h, colour) in zip(columns, shown, strict=True):
            tops = height - counts / peak * (height - 2)
            path = QPainterPath(QPointF(0, height))
            for x, y in enumerate(tops):
                path.lineTo(x, y)
                path.lineTo(x + 1, y)
            path.lineTo(width, height)
            fill = QColor(colour)
            fill.setAlpha(90)
            painter.fillPath(path, fill)
            painter.setPen(QPen(colour, 1))
            painter.drawPolyline(QPolygonF([QPointF(x + 0.5, y) for x, y in enumerate(tops)]))
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

    def _paint_curve(self, painter: QPainter, width: int, height: int) -> None:
        p = self.params
        x = self.start + np.arange(width + 1) / width / self.zoom
        y = hs.mtf(p.midtones, (x - p.shadows) / max(p.highlights - p.shadows, _GAP))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(QPen(QColor(255, 200, 40), 1.5))
        painter.drawPolyline(QPolygonF([QPointF(i, height - v * (height - 2)) for i, v in enumerate(y)]))
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    def _paint_handles(self, painter: QPainter, height: int) -> None:
        fills = {"shadows": QColor("#000000"), "midtones": QColor("#808080"), "highlights": QColor("#ffffff")}
        for name, value in self.handle_values().items():
            x = self._x(value)
            painter.setPen(QPen(QColor(255, 255, 255, 90), 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(x, 0), QPointF(x, height))
            painter.setPen(QPen(QColor("#c0c0c0"), 1))
            painter.setBrush(fills[name])
            painter.drawPolygon(QPolygonF([QPointF(x, height), QPointF(x - 6, height + _HANDLE - 2),
                                           QPointF(x + 6, height + _HANDLE - 2)]))

    # --- mouse ------------------------------------------------------------------
    def _handle_at(self, position) -> str | None:
        if self.showing_output:
            return None
        near = 7 if position.y() >= self._plot_height() else 4
        # Midtones first: deep-sky data puts all three close together.
        distances = {name: abs(self._x(v) - position.x()) for name, v in self.handle_values().items()}
        name = min(("midtones", "highlights", "shadows"), key=distances.__getitem__)
        return name if distances[name] <= near else None

    def drag_handle(self, name: str, value: float) -> None:
        """Move handle *name* to *value* on the 0..1 axis."""
        p = self.params
        if name == "shadows":
            value = min(max(value, 0.0), p.highlights - _GAP)
        elif name == "highlights":
            value = max(min(value, 1.0), p.shadows + _GAP)
        else:
            value = min(max((value - p.shadows) / (p.highlights - p.shadows), 1e-4), 1.0 - 1e-4)
        self.edited.emit(name, float(value))

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag = self._handle_at(event.position()) or "pan"
            self._pan_from = (event.position().x(), self.start)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag = None

    def mouseMoveEvent(self, event) -> None:
        x = event.position().x()
        if self._drag == "pan":
            moved = (x - self._pan_from[0]) / max(1, self.width()) / self.zoom
            self.start = min(max(self._pan_from[1] - moved, 0.0), 1.0 - 1.0 / self.zoom)
            self.update()
        elif self._drag:
            self.drag_handle(self._drag, self._value(x))
        else:
            self.setCursor(Qt.CursorShape.SizeHorCursor if self._handle_at(event.position())
                           else Qt.CursorShape.ArrowCursor)
        self._report(x)

    def _report(self, x: float) -> None:
        value = min(max(self._value(x), 0.0), 1.0)
        if self.showing_output:
            text = f"Display value {int(value * 255)}"
        else:
            text = f"Value {value:.5f} ({value * self.full_scale:,.0f})"
        half = 0.5 / max(1, self.width()) / self.zoom       # the pixel column under the pointer
        counts = [f"{hs.rebin(h, max(value - half, 0), min(value + half, 1), 1)[0]:,.0f}" for h in self.histograms]
        if counts:
            text += " — pixels: " + " / ".join(counts)
        self.hovered.emit(text)

    def leaveEvent(self, _event) -> None:
        self.hovered.emit("")

    def wheelEvent(self, event) -> None:
        step = 1.25 if event.angleDelta().y() > 0 else 0.8
        self.set_zoom(self.zoom * step, event.position().x() / max(1, self.width()))
        event.accept()


class HistogramWindow(QDialog):
    """A tool window that floats over the Imaging screen. *get_service* returns the displayed Pier's
    ``ImagingService``; *request_render* redraws the preview from it. The Library's Set Stretch window
    embeds it over a stacked image, with a stand-in for the service."""

    shown_changed = Signal(bool)

    def __init__(self, get_service, request_render, parent=None) -> None:
        super().__init__(parent)
        self._get_service = get_service
        self._request_render = request_render
        self._source = None
        self.setObjectName("HistogramDialog")
        self.setWindowTitle("Histogram")
        self.setWindowFlag(Qt.WindowType.Tool, True)
        self.setModal(False)

        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.show_combo = QComboBox()
        self.show_combo.addItems(["Input", "Stretched"])
        self.show_combo.setProperty("helpKey", "show")
        top.addWidget(QLabel("Show"))
        top.addWidget(self.show_combo)
        self.channel_buttons: list[QPushButton] = []
        for letter in "RGB":
            button = QPushButton(letter)
            button.setCheckable(True)
            button.setChecked(True)
            button.setFixedWidth(32)
            button.setAutoDefault(False)
            button.setProperty("helpKey", "r g b")
            button.toggled.connect(lambda _on: self.refresh())
            self.channel_buttons.append(button)
            top.addWidget(button)
        self.log_check = QCheckBox("Log scale")
        self.grid_check = QCheckBox("Grid")
        self.curve_check = QCheckBox("Curve")
        for check in (self.log_check, self.grid_check, self.curve_check):
            check.setChecked(True)
            check.toggled.connect(lambda _on: self.refresh())
            top.addWidget(check)
        top.addStretch(1)
        layout.addLayout(top)

        self.plot = HistogramPlot()
        layout.addWidget(self.plot, 1)
        self.readout = QLabel(" ")
        self.readout.setProperty("helpKey", "readout")
        layout.addWidget(self.readout)

        zoom_row = QHBoxLayout()
        zoom_row.addWidget(QLabel("Zoom"))
        self.zoom_slider = QSlider(Qt.Orientation.Horizontal)
        self.zoom_slider.setRange(0, 600)           # log2 of the zoom, in hundredths
        self.zoom_slider.setProperty("helpKey", "zoom")
        zoom_row.addWidget(self.zoom_slider, 1)
        layout.addLayout(zoom_row)

        stretch_row = QHBoxLayout()
        stretch_row.addWidget(QLabel("Stretch"))
        self.stretch_slider = QSlider(Qt.Orientation.Horizontal)
        self.stretch_slider.setRange(0, 100)
        self.stretch_slider.setProperty("helpKey", "stretch")
        stretch_row.addWidget(self.stretch_slider, 1)
        self.stretch_value = QLabel()
        self.stretch_value.setMinimumWidth(60)
        self.stretch_value.setProperty("helpKey", "stretch")
        stretch_row.addWidget(self.stretch_value)
        layout.addLayout(stretch_row)

        values = QHBoxLayout()
        self.spins: dict[str, QDoubleSpinBox] = {}
        for field, title in (("shadows", "Shadows"), ("midtones", "Midtones"), ("highlights", "Highlights")):
            spin = QDoubleSpinBox()
            spin.setDecimals(5)
            spin.setRange(0.0, 1.0)
            spin.setSingleStep(0.0005)
            spin.setKeyboardTracking(False)
            form = QFormLayout()
            form.addRow(title, spin)
            values.addLayout(form)
            self.spins[field] = spin
            spin.valueChanged.connect(lambda value, f=field: self.plot.drag_handle(f, self._axis_value(f, value)))
        layout.addLayout(values)

        self.clip_label = QLabel()
        self.clip_label.setProperty("helpKey", "clipped")
        self.stats_label = QLabel()
        self.stats_label.setProperty("helpKey", "statistics")
        for label in (self.readout, self.clip_label, self.stats_label):
            label.setWordWrap(True)
        layout.addWidget(self.clip_label)
        layout.addWidget(self.stats_label)

        buttons = QHBoxLayout()
        self.linked_check = QCheckBox("Linked channels")
        buttons.addWidget(self.linked_check)
        buttons.addStretch(1)
        self.auto_button = QPushButton("Autostretch")
        self.linear_button = QPushButton("Linear")
        self.close_button = close_button = QPushButton("Close")
        for button in (self.auto_button, self.linear_button, close_button):
            button.setAutoDefault(False)        # Enter in a number box must not press a button
            buttons.addWidget(button)
        layout.addLayout(buttons)

        self.show_combo.currentIndexChanged.connect(lambda _i: self.refresh())
        self.plot.edited.connect(self._edit)
        self.plot.hovered.connect(lambda text: self.readout.setText(text or " "))
        self.plot.zoomed.connect(self._show_zoom)
        self.zoom_slider.valueChanged.connect(lambda v: self.plot.set_zoom(2.0 ** (v / 100.0)))
        self.stretch_slider.valueChanged.connect(self._stretch_moved)
        self.linked_check.toggled.connect(self._linked_toggled)
        self.auto_button.clicked.connect(lambda: self._stretch_moved(self._default_level()))
        self.linear_button.clicked.connect(self._linear)
        close_button.clicked.connect(self.close)
        self.refresh()

    # --- changes ----------------------------------------------------------------
    @staticmethod
    def _default_level() -> int:
        from astrofiler.ui.imaging import DEFAULT_STRETCH_LEVEL
        return DEFAULT_STRETCH_LEVEL

    def _apply(self) -> None:
        self.refresh()
        self._request_render(self._get_service())

    def _stretch_moved(self, level: int) -> None:
        self._get_service().set_stretch(level, rebuild=False)
        self._apply()

    def _linked_toggled(self, linked: bool) -> None:
        self._get_service().set_stretch_linked(linked, rebuild=False)
        self._apply()

    def _linear(self) -> None:
        self._get_service().set_stretch_params([hs.StretchParams()] * 3, rebuild=False)
        self._apply()

    def _selected_channels(self, count: int) -> list[int]:
        if count == 1:
            return [0]
        return [i for i in range(count) if self.channel_buttons[i].isChecked()] or list(range(count))

    def _axis_value(self, field: str, value: float) -> float:
        """A number box's value as a position on the plot's axis (midtones is relative to the other two)."""
        p = self.plot.params
        return p.shadows + value * (p.highlights - p.shadows) if field == "midtones" else value

    def _edit(self, field: str, value: float) -> None:
        """Set one point by hand, on every channel whose button is down."""
        service = self._get_service()
        params = list(service.stretch_params(self._source))
        for i in self._selected_channels(len(params)):
            changed = replace(params[i], **{field: value})
            if changed.highlights - changed.shadows >= _GAP / 2:
                params[i] = changed
        service.set_stretch_params(params, rebuild=False)
        self._apply()

    # --- display ----------------------------------------------------------------
    def _show_zoom(self, zoom: float) -> None:
        self.zoom_slider.blockSignals(True)
        self.zoom_slider.setValue(round(float(np.log2(zoom)) * 100))
        self.zoom_slider.blockSignals(False)

    def refresh(self) -> None:
        """Show the displayed frame and the Pier's current stretch."""
        service = self._get_service()
        self._source = source = service.stretch_source()
        params = service.stretch_params(source)
        count = len(source.histograms) if source is not None else 1
        selected = self._selected_channels(count)
        shown = params[selected[0]]
        output = self.show_combo.currentIndex() == 1

        for button in self.channel_buttons:
            button.setVisible(count == 3)
        plot = self.plot
        plot.colours = _COLOURS[count]
        plot.visible_channels = [i in selected for i in range(count)]
        if source is None:
            plot.histograms, plot.colours, plot.visible_channels = [], [], []
        elif output:
            plot.histograms = [hs.output_histogram(h, params[i]) for i, h in enumerate(source.histograms)]
        else:
            plot.histograms = list(source.histograms)
        plot.params, plot.showing_output = shown, output
        plot.full_scale = source.full_scale if source is not None else float(hs.MAX_LEVEL)
        plot.log_scale = self.log_check.isChecked()
        plot.grid, plot.curve = self.grid_check.isChecked(), self.curve_check.isChecked()
        plot.update()

        manual = service.stretch_manual is not None
        for widget, value in ((self.stretch_slider, service.stretch_level), (self.linked_check, service.stretch_linked)):
            widget.blockSignals(True)
            widget.setValue(value) if isinstance(widget, QSlider) else widget.setChecked(value)
            widget.blockSignals(False)
        self.stretch_value.setText("Manual" if manual else str(service.stretch_level))
        for field, spin in self.spins.items():
            spin.blockSignals(True)
            spin.setValue(getattr(shown, field))
            spin.blockSignals(False)

        if source is None:
            self.clip_label.setText("No frame yet — capture one to see its histogram.")
            self.stats_label.setText("")
            return
        names = ["Mono"] if count == 1 else ["R", "G", "B"]
        clips, stats = [], []
        for i in selected:
            black, white = hs.clipped_percent(source.histograms[i], params[i])
            clips.append(f"{names[i]} {black:.2f}% black, {white:.2f}% white")
            s = {k: v * source.full_scale for k, v in hs.statistics(source.histograms[i]).items()}
            digits = 5 if source.full_scale <= 1 else 0
            stats.append(f"{names[i]}: median {s['median']:,.{digits}f}, mean {s['mean']:,.{digits}f}, "
                         f"noise {s['noise']:,.{digits}f}, min {s['min']:,.{digits}f}, max {s['max']:,.{digits}f}")
        self.clip_label.setText("Clipped: " + "\n".join(clips))
        self.stats_label.setText("\n".join(stats))

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self.refresh()
        self.shown_changed.emit(True)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        if not event.spontaneous():         # minimising the main window is not closing this one
            self.shown_changed.emit(False)
