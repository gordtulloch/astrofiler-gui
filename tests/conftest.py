"""Shared test fixtures."""

import sys

import pytest


@pytest.fixture(autouse=True)
def _dispose_qt_windows():
    """Delete every top-level Qt window a test leaves behind, with its timers.

    Left alive they keep firing into later tests, which eventually crashes Qt. Only acts if
    a test imported Qt.
    """
    yield
    widgets = sys.modules.get("PySide6.QtWidgets")
    app = widgets.QApplication.instance() if widgets is not None else None
    if app is None:
        return
    from PySide6.QtCore import QEvent

    for window in app.topLevelWidgets():
        window.close()
        window.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture(autouse=True)
def _private_settings(request, tmp_path_factory):
    """Give each Library test its own astrofiler.ini, so stored settings never leak from one to the next."""
    if not request.module.__name__.rpartition(".")[2].startswith("test_library_"):
        yield  # the others choose their own with ASTROFILER_HOME or the working folder
        return
    from astrofiler.config import set_config_path

    ini = tmp_path_factory.mktemp("settings") / "astrofiler.ini"
    ini.touch()
    set_config_path(ini)
    yield
    set_config_path(None)
