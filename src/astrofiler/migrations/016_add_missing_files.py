# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Peewee migrations -- 016_add_missing_files.py.

The cataloged files a repository scan could not find (LIB-360). Node-local; not replicated.
"""

import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    if fake:
        return
    database.execute_sql(
        "CREATE TABLE IF NOT EXISTS missingFiles (recordId TEXT NOT NULL PRIMARY KEY, path TEXT, "
        "noticed DATETIME NOT NULL)")


def rollback(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    pass
