# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Peewee migrations -- 017_add_file_move_progress.py.

How many of a journalled operation's moves have been started (LIB-350), so that undoing it never guesses about
the others. Rows written before this migration keep NULL. Guarded so it survives a fake replay.
"""

import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    existing = set() if fake else {c.name for c in database.get_columns("fileMoves")}
    if "started" not in existing:
        migrator.sql("ALTER TABLE fileMoves ADD COLUMN started INTEGER")


def rollback(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    pass
