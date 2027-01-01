"""Bring the catalog and settings of an earlier AstroFiler folder into this install.

Source installs up to 1.2.x kept ``astrofiler.db`` and ``astrofiler.ini`` in the ``astrofiler-gui`` folder.
The old folder is only read, so it stays usable if anything goes wrong.
"""

from __future__ import annotations

import configparser
import logging
import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from .paths import CONFIG_FILENAME, DATABASE_FILENAME, get_config_path, get_database_path

logger = logging.getLogger(__name__)

# 1.2.x used the first astrofiler.db found walking up from src/astrofiler/models.
_OLD_LOCATIONS = ("src/astrofiler/models", "src/astrofiler", "src", ".")
_PATH_COLUMNS = (("fitsFile", "fitsFileName"), ("Masters", "master_path"))
_SIDECARS = ("-wal", "-shm")


class MigrationError(Exception):
    """The chosen folder could not be imported; the message is shown to the user."""


def find_old_database(folder: Path) -> Path | None:
    for sub in _OLD_LOCATIONS:
        candidate = Path(folder) / sub / DATABASE_FILENAME
        if candidate.is_file():
            return candidate
    return None


class ImportedInstall:
    """What :func:`import_install` created, so it can be set aside if the upgrade fails."""

    def __init__(self, database: Path, config: Path | None):
        self.database = database
        self.config = config  # None when no settings file was copied

    def set_aside(self) -> Path:
        """Rename the imported database and drop the imported settings, so the next start asks again."""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        kept = self.database.with_name(f"{self.database.name}.failed-{stamp}")
        os.replace(self.database, kept)
        for suffix in _SIDECARS:
            sidecar = Path(f"{self.database}{suffix}")
            if sidecar.exists():
                os.replace(sidecar, f"{kept}{suffix}")
        if self.config is not None:
            self.config.unlink(missing_ok=True)
        return kept


def import_install(folder: Path) -> ImportedInstall:
    """Copy the database (and settings, if this install has none) from *folder*."""
    folder = Path(folder).resolve()
    source = find_old_database(folder)
    if source is None:
        raise MigrationError(f"There is no {DATABASE_FILENAME} in {folder}.")
    target = get_database_path()
    if target.exists():
        raise MigrationError(f"This install already has a database: {target}")

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(target.name + ".importing")
    staged = [staging, *(Path(f"{staging}{s}") for s in _SIDECARS)]
    try:
        for path in staged:
            path.unlink(missing_ok=True)
        shutil.copy2(source, staging)
        # Changes the old app had not yet merged into the database file
        wal = Path(f"{source}-wal")
        if wal.is_file():
            shutil.copy2(wal, f"{staging}-wal")
        _check_and_rebase(staging, folder)
        os.replace(staging, target)
    except (OSError, sqlite3.Error) as e:
        raise MigrationError(f"Could not copy the database from {source}:\n{e}") from e
    finally:
        for path in staged:
            path.unlink(missing_ok=True)

    config = _copy_config(folder)
    logger.info("Imported the catalog from %s", source)
    return ImportedInstall(target, config)


def _check_and_rebase(database: Path, old_folder: Path) -> None:
    """Verify the copy is a sound AstroFiler catalog and make relative file paths absolute."""
    connection = sqlite3.connect(database)
    try:
        if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise MigrationError("The old database is damaged.")
        tables = {row[0].lower() for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "fitsfile" not in tables:
            raise MigrationError("That database is not an AstroFiler catalog.")
        for table, column in _PATH_COLUMNS:
            if table.lower() not in tables:
                continue
            rows = connection.execute(f"SELECT rowid, {column} FROM {table} WHERE {column} <> ''").fetchall()
            connection.executemany(
                f"UPDATE {table} SET {column} = ? WHERE rowid = ?",
                [(_absolute(value, old_folder), rowid) for rowid, value in rows if not os.path.isabs(value)])
        connection.commit()
    finally:
        connection.close()


def _absolute(value: str, base: Path) -> str:
    return os.path.normpath(os.path.join(base, value)).replace("\\", "/")


def _copy_config(old_folder: Path) -> Path | None:
    source, target = old_folder / CONFIG_FILENAME, get_config_path()
    if not source.is_file() or target.exists():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(source, encoding="utf-8")
    except (configparser.Error, UnicodeError) as e:
        logger.warning("Settings in %s were not copied: %s", source, e)
        return None

    # 1.2.x resolved these against its own folder, and used that folder when they were unset.
    changed = False
    for key in ("repo", "source"):
        value = parser.defaults().get(key, "").strip()
        if not value or not os.path.isabs(os.path.expanduser(value)):
            parser.defaults()[key] = _absolute(value or ".", old_folder) + "/"
            changed = True
    if changed:
        with open(target, "w", encoding="utf-8") as handle:
            parser.write(handle)
    else:
        shutil.copy2(source, target)
    return target
