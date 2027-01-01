# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Peewee migrations -- 013_add_hidden_reason.py.

Why a catalogued frame is hidden (LIB-320): ``user``, ``calibrated`` or ``stacked``. Frames hidden before this
migration keep NULL. Guarded so it survives a fake replay.
"""

import peewee as pw
from peewee_migrate import Migrator


def migrate(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    existing = set() if fake else {c.name for c in database.get_columns("fitsFile")}
    if "fitsFileHiddenReason" not in existing:
        migrator.sql("ALTER TABLE fitsFile ADD COLUMN fitsFileHiddenReason TEXT")


def rollback(migrator: Migrator, database: pw.Database, *, fake=False, **kwargs):
    pass
