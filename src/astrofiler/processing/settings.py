# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The processing settings (Options > Processing), kept in the settings store."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from astrofiler import settings_store
from astrofiler.platform import get_cache_dir

NAMESPACE = "processing"
AUTOMATIC = "auto"
INTERNAL_ONLY = "internal"


@dataclass
class ProcessingSettings:
    engine: str = AUTOMATIC          # AUTOMATIC (Siril when it loads) or INTERNAL_ONLY
    siril_path: str = ""             # "" = find siril-cli
    work_folder: str = ""            # "" = the cache folder
    threads: int = 0                 # 0 = as Siril chooses
    auto_stack: bool = False         # stack recent sessions once every Pier has been idle (PROC-150)
    auto_stack_minutes: int = 30
    auto_stack_recipe: str = ""      # "" = no finishing

    def work_path(self) -> Path:
        return Path(self.work_folder) if self.work_folder else get_cache_dir() / "processing"


def load_settings() -> ProcessingSettings:
    stored = settings_store.get_namespace(NAMESPACE)
    defaults = ProcessingSettings()
    engine = stored.get("engine", defaults.engine)
    try:
        threads = max(int(stored.get("threads", 0)), 0)
    except (TypeError, ValueError):
        threads = 0
    return ProcessingSettings(
        engine=engine if engine in (AUTOMATIC, INTERNAL_ONLY) else AUTOMATIC,
        siril_path=str(stored.get("siril_path", "") or ""), work_folder=str(stored.get("work_folder", "") or ""),
        threads=threads, auto_stack=bool(stored.get("auto_stack", False)),
        auto_stack_minutes=max(int(stored.get("auto_stack_minutes") or defaults.auto_stack_minutes), 1),
        auto_stack_recipe=str(stored.get("auto_stack_recipe", "") or ""))


def save_settings(settings: ProcessingSettings) -> None:
    settings_store.set_namespace(NAMESPACE, {
        "engine": settings.engine, "siril_path": settings.siril_path, "work_folder": settings.work_folder,
        "threads": settings.threads, "auto_stack": settings.auto_stack,
        "auto_stack_minutes": settings.auto_stack_minutes, "auto_stack_recipe": settings.auto_stack_recipe})


def selftest_passed(key: str) -> bool:
    return settings_store.get_setting(NAMESPACE, "selftest_passed") == key


def remember_selftest(key: str) -> None:
    settings_store.set_setting(NAMESPACE, "selftest_passed", key)
