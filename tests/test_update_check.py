"""The startup and Help-menu check for a newer GitHub release."""
import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from astrofiler.services import update_checker as uc


def _run(monkeypatch, latest, **kwargs):
    """Run the check and return the text of what was shown."""
    app = QApplication.instance() or QApplication([])
    shown = []
    release = uc.ReleaseInfo(latest, "https://example.invalid") if latest else None
    monkeypatch.setattr(uc, "_fetch_latest_release", lambda *a: release)
    monkeypatch.setattr(uc.QSettings, "value", lambda *a, **k: "")
    monkeypatch.setattr(QMessageBox, "exec", lambda box: shown.append(box.text()))
    for kind in ("information", "warning"):
        monkeypatch.setattr(QMessageBox, kind, lambda parent, title, text: shown.append(text))
    parent = QWidget()
    uc.schedule_update_prompt(parent, current_version="1.3.0", **kwargs)
    for _ in range(200):
        app.processEvents()
        if shown:
            break
        uc.threading.Event().wait(0.01)
    return shown


def test_a_newer_release_is_announced(monkeypatch):
    assert _run(monkeypatch, "v1.4.0") == ["AstroFiler 1.4.0 is available. You have 1.3.0."]


@pytest.mark.parametrize("latest, expected", [
    ("v1.3.0", "You are at the current version (1.3.0)"),
    (None, "Could not check for updates"),
])
def test_the_help_menu_check_always_answers(monkeypatch, latest, expected):
    assert _run(monkeypatch, latest, force=True, show_if_up_to_date=True, show_if_check_failed=True) == [expected]


def test_the_startup_check_is_quiet_when_there_is_nothing_new(monkeypatch):
    assert _run(monkeypatch, "v1.2.3") == []
