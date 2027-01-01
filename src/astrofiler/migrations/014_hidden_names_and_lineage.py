# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Peewee migrations -- 014_hidden_names_and_lineage.py.

"Soft delete" becomes "hidden" (``fitsFileHidden``, ``Masters.hidden``), and the catalog gains what it needs to
track files by identity (LIB-340): the ``sourceFiles`` table, ``Masters.galuid``, and the ``fitsFileOriginalHash``,
``fitsFileWCS`` and ``fitsFileCompressed`` columns. Existing links (calibrated frame to original, master to the frames
of its source session) are copied into ``sourceFiles``. Only the database is changed; no file is touched.
Guarded so it survives a fake replay.
"""

import os
import uuid

import peewee as pw
from peewee_migrate import Migrator

_RENAMES = (("fitsFile", "fitsFileSoftDelete", "fitsFileHidden"), ("Masters", "soft_delete", "hidden"))
_ADDED = (("fitsFile", "fitsFileOriginalHash", "TEXT"), ("fitsFile", "fitsFileWCS", "INTEGER"),
          ("fitsFile", "fitsFileCompressed", "INTEGER"), ("Masters", "galuid", "TEXT"))


def _link(database, result_id, source_id, relation, path) -> None:
    database.execute_sql(
        "INSERT OR IGNORE INTO sourceFiles (resultId, sourceId, relation, sourceName) VALUES (?, ?, ?, ?)",
        (result_id, source_id, relation, os.path.basename(path) if path else None))


def migrate(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    if fake:
        return

    def columns(table):
        return {c.name for c in database.get_columns(table)}

    for table, old, new in _RENAMES:
        present = columns(table)
        if old in present and new not in present:
            database.execute_sql(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")
    for table, name, kind in _ADDED:
        if name not in columns(table):
            database.execute_sql(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    database.execute_sql(
        "CREATE TABLE IF NOT EXISTS sourceFiles (id INTEGER PRIMARY KEY, resultId TEXT NOT NULL, "
        "sourceId TEXT NOT NULL, relation TEXT NOT NULL, sourceName TEXT)")
    database.execute_sql("CREATE INDEX IF NOT EXISTS sourcefiles_resultId ON sourceFiles (resultId)")
    database.execute_sql("CREATE INDEX IF NOT EXISTS sourcefiles_sourceId ON sourceFiles (sourceId)")
    database.execute_sql("CREATE UNIQUE INDEX IF NOT EXISTS sourcefiles_resultId_sourceId_relation "
                         "ON sourceFiles (resultId, sourceId, relation)")

    for (row,) in database.execute_sql("SELECT id FROM Masters WHERE galuid IS NULL").fetchall():
        database.execute_sql("UPDATE Masters SET galuid = ? WHERE id = ?", (str(uuid.uuid4()), row))

    for result, source, path in database.execute_sql(
            "SELECT c.fitsFileId, o.fitsFileId, o.fitsFileName FROM fitsFile c "
            "JOIN fitsFile o ON o.fitsFileName = c.fitsFileOriginalFile AND o.fitsFileId <> c.fitsFileId").fetchall():
        _link(database, result, source, "calibrated_from", path)

    # The frames a master was stacked from are those of its source session and type.
    for result, source, path in database.execute_sql(
            "SELECT m.galuid, f.fitsFileId, f.fitsFileName FROM Masters m "
            "JOIN fitsFile f ON f.fitsFileSession = m.source_session_id "
            "AND instr(upper(f.fitsFileObject), upper(m.master_type)) > 0 "
            "WHERE m.source_session_id IS NOT NULL").fetchall():
        _link(database, result, source, "stacked_from", path)


def rollback(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    pass
