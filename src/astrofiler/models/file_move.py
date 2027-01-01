# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""File moves that have been started but not yet recorded in the catalog (LIB-350)."""

import peewee as pw

from astrofiler.models.base import BaseModel


class fileMoves(BaseModel):
    """One operation in progress. The row is written before any file moves and deleted in the same transaction
    that records the new paths, so a row found later means the catalog was never updated."""

    pid = pw.IntegerField()
    moves = pw.TextField()                  # JSON [[from, to], ...] in the order they are made
    outputs = pw.TextField(null=True)       # JSON [path, ...] of generated files to discard on rollback
    created = pw.DateTimeField()
    started = pw.IntegerField(null=True)    # how many of the moves have been started; NULL in rows of older versions

    class Meta:
        table_name = 'fileMoves'
