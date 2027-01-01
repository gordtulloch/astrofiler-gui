# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Options > Processing, and the line on the Library screens saying which processing engine is in use (PROC-080)."""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from astrofiler import features
from astrofiler.processing import get_processing_service
from astrofiler.processing.recipes import Recipe, find_recipe, load_recipes, save_recipes
from astrofiler.processing.settings import AUTOMATIC, INTERNAL_ONLY, load_settings, save_settings

_REFRESH_MS = 500


def offer_internal_engine(parent, reason: str) -> bool:
    """Siril could not do a job: show its reason and ask whether to do it with the internal engine (PROC-050)."""
    box = QMessageBox(QMessageBox.Icon.Warning, "Siril could not do this", reason, parent=parent)
    retry = box.addButton("Try with the internal engine", QMessageBox.ButtonRole.AcceptRole)
    box.addButton(QMessageBox.StandardButton.Cancel)
    box.exec()
    return box.clickedButton() is retry


class EngineStatusLabel(QLabel):
    """The active engine and why, kept up to date while Siril loads in the background."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("StatusHint")
        self.setWordWrap(True)
        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_MS)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self.refresh()

    def refresh(self) -> None:
        text = get_processing_service().describe()
        if text != self.text():
            self.setText(text)


def _with_browse(edit: QLineEdit, button: QPushButton) -> QWidget:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.addWidget(edit, 1)
    layout.addWidget(button)
    return row


class ProcessingSettingsPage(QWidget):
    """Every change is saved as it is made; those that change which Siril is used reload it."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        settings = load_settings()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(8)
        heading = QLabel("Processing settings")
        heading.setObjectName("PageTitle")
        layout.addWidget(heading)
        form = QFormLayout()
        form.setSpacing(8)
        layout.addLayout(form)

        self.engine_combo = QComboBox()
        self.engine_combo.addItem("Automatic (Siril when it can be used)", AUTOMATIC)
        self.engine_combo.addItem("Internal only", INTERNAL_ONLY)
        self.engine_combo.setCurrentIndex(self.engine_combo.findData(settings.engine))
        self.engine_combo.setToolTip("Internal only never starts Siril.")
        form.addRow("Engine", self.engine_combo)

        self.path_edit = QLineEdit(settings.siril_path)
        self.path_edit.setPlaceholderText("Found automatically")
        self.path_edit.setToolTip("The siril-cli program. Leave empty to have it found.")
        browse_path = QPushButton("Browse…")
        browse_path.clicked.connect(self._browse_path)
        form.addRow("Siril path", _with_browse(self.path_edit, browse_path))

        self.work_edit = QLineEdit(settings.work_folder)
        self.work_edit.setPlaceholderText(str(settings.work_path()) if not settings.work_folder else "")
        self.work_edit.setToolTip("Where Siril's working files go. Leave empty for the cache folder.")
        browse_work = QPushButton("Browse…")
        browse_work.clicked.connect(self._browse_work)
        form.addRow("Work folder", _with_browse(self.work_edit, browse_work))

        self.threads_spin = QSpinBox()
        self.threads_spin.setRange(0, 128)
        self.threads_spin.setSpecialValueText("Automatic")
        self.threads_spin.setValue(settings.threads)
        self.threads_spin.setToolTip("How many processor threads Siril may use.")
        form.addRow("Processor threads", self.threads_spin)

        self.status_label = EngineStatusLabel()
        form.addRow("Status", self.status_label)
        self.retry_button = QPushButton("Retry")
        self.retry_button.setToolTip("Load Siril again, after installing it or changing a setting.")
        self.retry_button.clicked.connect(self._reload)
        form.addRow("", self.retry_button)
        self._build_auto_stack(form, settings)
        self._build_recipes(layout)
        layout.addStretch(1)

        self.engine_combo.currentIndexChanged.connect(self._engine_changed)
        self.path_edit.editingFinished.connect(self._save_and_reload)
        self.work_edit.editingFinished.connect(self._save_and_reload)
        self.threads_spin.editingFinished.connect(self._save_and_reload)
        self._saved = settings

    # -- automatic stacking (PROC-150) ----------------------------------------------------------

    def _build_auto_stack(self, form: QFormLayout, settings) -> None:
        self.auto_check = QCheckBox("Stack automatically when idle")
        self.auto_check.setChecked(settings.auto_stack)
        self.auto_check.setToolTip("Once every Pier has been idle for the time below, stack the last two days' light "
                                   "sessions that have not been stacked, calibrating them first.")
        form.addRow("", self.auto_check)
        self.auto_minutes = QSpinBox()
        self.auto_minutes.setRange(1, 720)
        self.auto_minutes.setSuffix(" min")
        self.auto_minutes.setValue(settings.auto_stack_minutes)
        self.auto_minutes.setToolTip("How long nothing must have been captured before stacking starts.")
        form.addRow("Idle time", self.auto_minutes)
        self.auto_recipe = QComboBox()
        self.auto_recipe.setToolTip("Finishing steps for the automatic stacks. Needs Siril.")
        self._fill_auto_recipes(settings.auto_stack_recipe)
        form.addRow("Recipe for automatic stacks", self.auto_recipe)
        # Held back (PLUG-260): the widgets are built and saved as before, but not shown.
        stacking = features.is_enabled("auto_stack")
        for widget in (self.auto_check, self.auto_minutes):
            form.setRowVisible(widget, stacking)
        form.setRowVisible(self.auto_recipe, stacking and features.is_enabled("finishing"))
        self.auto_check.toggled.connect(self._save_auto_stack)
        self.auto_minutes.editingFinished.connect(self._save_auto_stack)
        self.auto_recipe.activated.connect(self._save_auto_stack)

    def _fill_auto_recipes(self, chosen: str) -> None:
        self.auto_recipe.clear()
        self.auto_recipe.addItem("None (linear stack only)", "")
        for recipe in load_recipes():
            self.auto_recipe.addItem(recipe.name, recipe.name)
        self.auto_recipe.setCurrentIndex(max(self.auto_recipe.findData(chosen), 0))

    def _save_auto_stack(self, *_args) -> None:
        settings = load_settings()
        settings.auto_stack = self.auto_check.isChecked()
        settings.auto_stack_minutes = self.auto_minutes.value()
        settings.auto_stack_recipe = self.auto_recipe.currentData()
        save_settings(settings)
        self._saved = settings

    # -- finishing recipes (PROC-140) -----------------------------------------------------------

    def _build_recipes(self, layout: QVBoxLayout) -> None:
        section = QWidget()
        section_layout = QVBoxLayout(section)
        section_layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(section)
        section.setVisible(features.is_enabled("finishing"))
        heading = QLabel("Finishing recipes (Siril only)")
        heading.setObjectName("StatusHint")
        section_layout.addWidget(heading)
        form = QFormLayout()
        section_layout.addLayout(form)
        self.recipe_combo = QComboBox()
        self.recipe_combo.setEditable(True)
        self.recipe_combo.setToolTip("Pick a recipe to change it, or type a new name and save.")
        form.addRow("Recipe", self.recipe_combo)
        self.combine_combo = QComboBox()
        for label, value in (("One stack as it is", ""), ("RGB from R, G and B stacks", "rgb"),
                             ("SHO from SII, Ha and OIII stacks", "sho"), ("HOO from Ha and OIII stacks", "hoo")):
            self.combine_combo.addItem(label, value)
        self.combine_combo.setToolTip("Make one colour image from stacks through separate filters.")
        form.addRow("Combine filters", self.combine_combo)
        self.step_checks = {}
        for key, label, tip in (
                ("background", "Remove background", "Take off a sky gradient."),
                ("colour", "Calibrate colour", "Plate solve with your solver, then match star colours to a catalogue "
                                               "installed for Siril, or online."),
                ("denoise", "Denoise", "Siril's noise reduction. Slow on large images."),
                ("preview", "Stretched preview", "Also write a JPEG with a stretch applied.")):
            check = QCheckBox(label)
            check.setToolTip(tip)
            self.step_checks[key] = check
            form.addRow("", check)
        row = QHBoxLayout()
        self.save_recipe_button = QPushButton("Save recipe")
        self.delete_recipe_button = QPushButton("Delete recipe")
        row.addWidget(self.save_recipe_button)
        row.addWidget(self.delete_recipe_button)
        row.addStretch(1)
        form.addRow("", row)
        self._fill_recipes()
        self.recipe_combo.activated.connect(lambda _index: self._show_recipe())
        self.save_recipe_button.clicked.connect(self._save_recipe)
        self.delete_recipe_button.clicked.connect(self._delete_recipe)

    def _fill_recipes(self, chosen: str = "") -> None:
        self.recipe_combo.clear()
        self.recipe_combo.addItems([recipe.name for recipe in load_recipes()])
        if chosen:
            self.recipe_combo.setCurrentText(chosen)
        self._show_recipe()

    def _show_recipe(self) -> None:
        recipe = find_recipe(self.recipe_combo.currentText().strip())
        if recipe is None:
            return
        self.combine_combo.setCurrentIndex(max(self.combine_combo.findData(recipe.combine), 0))
        for key, check in self.step_checks.items():
            check.setChecked(getattr(recipe, key))

    def _save_recipe(self) -> None:
        name = self.recipe_combo.currentText().strip()
        if not name:
            return
        recipe = Recipe(name, self.combine_combo.currentData(),
                        **{key: check.isChecked() for key, check in self.step_checks.items()})
        recipes = load_recipes()
        names = [r.name for r in recipes]
        if name in names:
            recipes[names.index(name)] = recipe
        else:
            recipes.append(recipe)
        save_recipes(recipes)
        self._fill_recipes(name)
        self._fill_auto_recipes(load_settings().auto_stack_recipe)

    def _delete_recipe(self) -> None:
        name = self.recipe_combo.currentText().strip()
        save_recipes([r for r in load_recipes() if r.name != name])
        self._fill_recipes()
        self._fill_auto_recipes(load_settings().auto_stack_recipe)

    def _engine_changed(self, _index: int) -> None:
        self._save_and_reload()

    def _browse_path(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(self, "Siril path", self.path_edit.text().strip())
        if chosen:
            self.path_edit.setText(chosen)
            self._save_and_reload()

    def _browse_work(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "Work folder", self.work_edit.text().strip())
        if chosen:
            self.work_edit.setText(chosen)
            self._save_and_reload()

    def _save_and_reload(self) -> None:
        settings = load_settings()
        settings.engine = self.engine_combo.currentData()
        settings.siril_path = self.path_edit.text().strip()
        settings.work_folder = self.work_edit.text().strip()
        settings.threads = self.threads_spin.value()
        if settings == self._saved:          # leaving a field unchanged does not restart Siril
            return
        save_settings(settings)
        self._saved = settings
        self._reload()

    def _reload(self) -> None:
        get_processing_service().load()
        self.status_label.refresh()
