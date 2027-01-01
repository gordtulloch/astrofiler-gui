# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Peewee migrations -- 015_add_file_moves.py.

The journal of file moves in progress (LIB-350). It is this node's own working state and is not replicated.
"""

import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    if fake:
        return
    database.execute_sql(
        "CREATE TABLE IF NOT EXISTS fileMoves (id INTEGER PRIMARY KEY, pid INTEGER NOT NULL, moves TEXT NOT NULL, "
        "outputs TEXT, created DATETIME NOT NULL)")


def rollback(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    pass
