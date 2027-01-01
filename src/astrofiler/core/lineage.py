# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Reading and writing the source-to-result links in ``sourceFiles`` (LIB-340)."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Iterable

from astrofiler.core import galuid
from astrofiler.models.source_file import CALIBRATED_FROM, sourceFiles

logger = logging.getLogger(__name__)


def record(result_id: str, relation: str, sources: Iterable[tuple[str, str | None]]) -> None:
    """Replace the *relation* links of *result_id* with *sources*, given as ``(id, file path)`` pairs."""
    sourceFiles.delete().where((sourceFiles.resultId == result_id) & (sourceFiles.relation == relation)).execute()
    for source_id, path in dict(sources).items():
        sourceFiles.create(resultId=result_id, sourceId=source_id, relation=relation,
                           sourceName=os.path.basename(path) if path else None)


def source_ids(result_id: str | None, relation: str) -> list[str]:
    if not result_id:
        return []
    return [r.sourceId for r in sourceFiles.select().where(
        (sourceFiles.resultId == result_id) & (sourceFiles.relation == relation)).order_by(sourceFiles.id)]


def calibration_source(frame) -> str | None:
    """The file a calibrated *frame* was made from: the recorded source's current path, else what an older
    catalog stored on the frame itself. ``None`` for a frame that is not a calibrated copy."""
    from astrofiler.models.fits_file import fitsFile

    for source_id in source_ids(getattr(frame, "fitsFileId", None), CALIBRATED_FROM):
        source = fitsFile.get_or_none(fitsFile.fitsFileId == source_id)
        if source is not None and source.fitsFileName:
            return source.fitsFileName
    return frame.fitsFileOriginalFile or None


def masters_named_in(header) -> list[tuple[str, str]]:
    """``(ID, path)`` of the cataloged masters a calibrated frame's header says were applied to it. The header is
    what a lost database is rebuilt from, so it is also what the catalog records."""
    from astrofiler.models.masters import Masters

    names = {os.path.basename(str(header[card]).replace("\\", "/"))
             for card in ("BIASREF", "DARKREF", "FLATREF", "FDARKREF") if header.get(card)}
    if not names:
        return []
    return [(m.galuid, m.master_path) for m in Masters.select()
            if m.galuid and m.master_path and os.path.basename(m.master_path.replace("\\", "/")) in names]


def rename_result(old_id: str, new_id: str) -> None:
    """Give the links of *old_id* to *new_id*, replacing any it had (a recreated master keeps its identity)."""
    relations = [r.relation for r in sourceFiles.select(sourceFiles.relation).where(
        sourceFiles.resultId == old_id).distinct()]
    for relation in relations:
        sourceFiles.delete().where((sourceFiles.resultId == new_id) & (sourceFiles.relation == relation)).execute()
    sourceFiles.update(resultId=new_id).where(sourceFiles.resultId == old_id).execute()


def stamp_frame(frame) -> None:
    """Make sure the file of the cataloged *frame* carries its ID, and keep the recorded hash in step."""
    from astropy.io import fits

    path = frame.fitsFileName
    if not path or not os.path.exists(path):
        return
    try:
        if galuid.read(fits.getheader(path, 0)) == frame.fitsFileId:
            return
    except Exception:
        logger.warning("Could not read the header of %s", path, exc_info=True)
        return
    if galuid.stamp(path, frame.fitsFileId):
        new_hash = file_sha256(path)
        frame.fitsFileOriginalHash = frame.fitsFileOriginalHash or frame.fitsFileHash
        frame.fitsFileHash = new_hash
        frame.save()


def file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()
