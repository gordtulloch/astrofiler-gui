# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Cataloged files a repository scan could not find on this machine (LIB-360)."""

import peewee as pw

from astrofiler.models.base import BaseModel


class missingFiles(BaseModel):
    """One cataloged frame or master whose file was not found, keyed by its ``GALUID``. It is this node's own
    observation, so it is not replicated: a drive unplugged here says nothing about another computer."""

    recordId = pw.TextField(primary_key=True)
    path = pw.TextField(null=True)
    noticed = pw.DateTimeField()

    class Meta:
        table_name = 'missingFiles'
