# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""The Library section's pages: Images, Sessions, Calibration, Masters, Mappings, Dedup, Merge and Cloud.

The screens share state (Images refreshes after a Merge or a Mappings
change, and asks Sessions to regenerate after an import), so they are built
together, once, the first time any of them is shown — opening AstroFiler on
another section doesn't pay for reading the whole catalog.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from astrofiler.ui.qt_helpers import need
from PySide6.QtWidgets import QVBoxLayout, QWidget

if TYPE_CHECKING:
    from astrofiler.ui.calibration_widget import CalibrationWidget
    from astrofiler.ui.cloud_sync_dialog import CloudSyncWidget
    from astrofiler.ui.duplicates_widget import DuplicatesWidget
    from astrofiler.ui.images_widget import ImagesWidget
    from astrofiler.ui.mappings_dialog import MappingsWidget
    from astrofiler.ui.masters_widget import MastersWidget
    from astrofiler.ui.merge_widget import MergeWidget
    from astrofiler.ui.sessions_widget import SessionsWidget

logger = logging.getLogger(__name__)


class LibraryScreens:
    """Builds the Library screens together on first use and hands out a page per menu item."""

    def __init__(self, on_configure: Callable[[], None] | None = None) -> None:
        """*on_configure* opens Options > Library (the Cloud page's "Configure..." button)."""
        self._on_configure = on_configure
        self._pages: dict[str, QWidget] | None = None
        # Built together on first use (see _build); typed non-Optional because nothing reads them before then.
        self.images: ImagesWidget = None  # type: ignore[assignment]
        self.sessions: SessionsWidget = None  # type: ignore[assignment]
        self.calibration: CalibrationWidget = None  # type: ignore[assignment]
        self.masters: MastersWidget = None  # type: ignore[assignment]
        self.mappings: MappingsWidget = None  # type: ignore[assignment]
        self.duplicates: DuplicatesWidget = None  # type: ignore[assignment]
        self.merge: MergeWidget = None  # type: ignore[assignment]
        self.cloud: CloudSyncWidget = None  # type: ignore[assignment]

    def page(self, item_id: str) -> QWidget:
        """A placeholder for *item_id* that fills in with the real screen when first shown."""
        return _LazyPage(self, item_id)

    def widget(self, item_id: str) -> QWidget:
        """The real screen for *item_id*, building all of them if this is the first call."""
        self._build()
        assert self._pages is not None
        return self._pages[item_id]

    def _build(self) -> None:
        if self._pages is not None:
            return
        from astrofiler.ui.calibration_widget import CalibrationWidget
        from astrofiler.ui.cloud_sync_dialog import CloudSyncWidget
        from astrofiler.ui.duplicates_widget import DuplicatesWidget
        from astrofiler.ui.images_widget import ImagesWidget
        from astrofiler.ui.mappings_dialog import MappingsWidget
        from astrofiler.ui.masters_widget import MastersWidget
        from astrofiler.ui.merge_widget import MergeWidget
        from astrofiler.ui.sessions_widget import SessionsWidget

        self.images = ImagesWidget()
        self.sessions = SessionsWidget()
        self.calibration = CalibrationWidget()
        self.masters = MastersWidget()
        self.mappings = MappingsWidget()
        self.duplicates = DuplicatesWidget()
        self.merge = MergeWidget()
        self.cloud = CloudSyncWidget()

        self.images.sessions_widget = self.sessions
        self.merge.set_images_widget(self.images)
        self.masters.masters_changed.connect(self.sessions.load_sessions_data)
        self.mappings.mappings_applied.connect(self.images.load_fits_data)
        if self._on_configure is not None:
            self.cloud.configure_requested.connect(self._on_configure)

        self._pages = {
            "images": self.images,
            "sessions": self.sessions,
            "calibration": self.calibration,
            "masters": self.masters,
            "mappings": self.mappings,
            "dedup": self.duplicates,
            "merge": self.merge,
            "cloud": self.cloud,
        }
        logger.debug("Library screens built")


def _restyle(screen: QWidget) -> None:
    """Apply the application stylesheet to *screen* again, now that it is inside the main window.

    The screens are built parentless, so Qt styles them with the solid theme background and keeps it
    after they are adopted, hiding the background picture (theme.py's transparency rules only match
    inside the content area).
    """
    for widget in (screen, *screen.findChildren(QWidget)):
        widget.style().unpolish(widget)
        widget.style().polish(widget)


class _LazyPage(QWidget):
    """An empty page that adopts its real screen the first time it is shown."""

    def __init__(self, screens: LibraryScreens, item_id: str) -> None:
        super().__init__()
        self._screens = screens
        self._item_id = item_id
        self._filled = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

    def fill(self) -> None:
        """Adopt the real screen now (also what the first show does)."""
        if not self._filled:
            self._filled = True
            screen = self._screens.widget(self._item_id)
            need(self.layout()).addWidget(screen)
            _restyle(screen)
            from astrofiler.ui.help import add_title_buttons
            add_title_buttons(self)  # the screen did not exist yet when this page was tagged

    def showEvent(self, event) -> None:
        self.fill()
        super().showEvent(event)
