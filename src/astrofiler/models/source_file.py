# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Which files a calibrated frame or master was made from (LIB-340)."""

import peewee as pw

from astrofiler.models.base import BaseModel

CALIBRATED_FROM = "calibrated_from"      # a calibrated light <- its raw frame
CALIBRATED_WITH = "calibrated_with"      # a calibrated light <- a master applied to it
STACKED_FROM = "stacked_from"            # a master <- a frame stacked into it


class sourceFiles(BaseModel):
    """One source of one result. Both sides are GALUIDs, so renaming or moving a file does not break the link, and
    nothing is cascade-deleted: a row whose source has been deleted still says which file it was."""

    resultId = pw.TextField(index=True)
    sourceId = pw.TextField(index=True)
    relation = pw.TextField()
    sourceName = pw.TextField(null=True)     # file name at the time, for messages once the source is gone

    class Meta:
        table_name = 'sourceFiles'
        indexes = ((('resultId', 'sourceId', 'relation'), True),)
