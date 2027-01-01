"""The question asked when AstroFiler starts and finds no database."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QMessageBox

from ..migrate_install import ImportedInstall, MigrationError, import_install
from ..paths import get_database_path

INSTALL_NEW = "new"
MIGRATE = "migrate"


def _ask_choice() -> str | None:
    box = QMessageBox()
    box.setWindowTitle("AstroFiler")
    box.setIcon(QMessageBox.Question)
    box.setText("No AstroFiler database was found.")
    box.setInformativeText(
        "Install New starts with an empty catalog.\n\n"
        "Migrate from Existing copies the catalog and settings from an earlier AstroFiler folder "
        "(for a source install, your astrofiler-gui folder). Close the old AstroFiler first.\n\n"
        f"The database will be kept in {get_database_path().parent}")
    new = box.addButton("Install New", QMessageBox.AcceptRole)
    migrate = box.addButton("Migrate from Existing", QMessageBox.ActionRole)
    box.addButton("Quit", QMessageBox.RejectRole)
    box.exec()
    return {new: INSTALL_NEW, migrate: MIGRATE}.get(box.clickedButton())


def _ask_folder() -> str:
    return QFileDialog.getExistingDirectory(None, "Select the old AstroFiler folder", str(Path.home()))


def run_first_run() -> tuple[bool, ImportedInstall | None]:
    """Ask how to start. Returns ``(carry_on, what_was_imported)``."""
    while True:
        choice = _ask_choice()
        if choice is None:
            return False, None
        if choice == INSTALL_NEW:
            return True, None
        folder = _ask_folder()
        if not folder:
            continue
        try:
            return True, import_install(Path(folder))
        except MigrationError as e:
            QMessageBox.warning(None, "Migrate from Existing", str(e))
