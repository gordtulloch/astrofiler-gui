# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Update Library (LIB-370): bring a catalog made before hidden frames, IDs and the Archive folder into line.

Migrations only change the database. This does the file work, after backing the database up: it works out which
frames are hidden and why, records what each result was made from, writes IDs into the files, moves hidden frames to
``Archive`` and gives calibrated frames their plain names. A *dry run* reports the same changes and makes none.
Running it again does nothing further.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from astrofiler.core import archive, galuid, lineage
from astrofiler.core.file_processing import FileProcessor, file_md5
from astrofiler.core.reconcile import (
    Progress,
    hidden_reason,
    record_lineage_from_header,
)
from astrofiler.models.fits_file import HIDDEN_CALIBRATED, fitsFile
from astrofiler.models.masters import Masters
from astrofiler.models.source_file import (
    CALIBRATED_FROM,
    CALIBRATED_WITH,
    STACKED_FROM,
    sourceFiles,
)

logger = logging.getLogger(__name__)

_CAL_PREFIX = "cal_"


@dataclass
class UpdateReport:
    dry_run: bool
    backup: str | None = None
    hidden: list[str] = field(default_factory=list)          # frames newly counted as hidden
    links: int = 0                                           # source-to-result links added
    stamped: list[str] = field(default_factory=list)         # files given their ID
    moved: list[str] = field(default_factory=list)           # hidden files moved to Archive
    renamed: list[str] = field(default_factory=list)         # calibrated files given their plain name
    problems: list[str] = field(default_factory=list)
    cancelled: bool = False

    @property
    def changes(self) -> int:
        return len(self.hidden) + self.links + len(self.stamped) + len(self.moved) + len(self.renamed)

    def summary(self) -> str:
        will = "to be " if self.dry_run else ""
        lines = [f"Frames {will}hidden: {len(self.hidden)}",
                 f"Source links {will}added: {self.links}",
                 f"Files {will}given an ID: {len(self.stamped)}",
                 f"Hidden files {will}moved to Archive: {len(self.moved)}",
                 f"Calibrated files {will}renamed: {len(self.renamed)}"]
        if self.problems:
            lines.append(f"Problems: {len(self.problems)}")
        if self.backup:
            lines.append(f"\nThe database was backed up to {self.backup}")
        return "\n".join(lines)

    def details(self) -> str:
        groups = (("Hidden", self.hidden), ("Given an ID", self.stamped), ("Moved to Archive", self.moved),
                  ("Renamed", self.renamed), ("Problems", self.problems))
        return "\n\n".join(f"{name}:\n" + "\n".join(items) for name, items in groups if items)


def backup_database() -> str:
    """A consistent copy of the open database, beside it."""
    source_path = str(fitsFile._meta.database.database)
    target = f"{source_path}.before-update-{datetime.now().astimezone():%Y%m%d-%H%M%S}"
    source, copy = sqlite3.connect(source_path), sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()
    return target


def _local(record) -> bool:
    return bool((record.fitsFileLocation or "local") == "local" and record.fitsFileName
                and os.path.exists(record.fitsFileName))


def _link(result_id: str, source_id: str, relation: str, path: str | None) -> int:
    where = ((sourceFiles.resultId == result_id) & (sourceFiles.sourceId == source_id)
             & (sourceFiles.relation == relation))
    if result_id == source_id or sourceFiles.select().where(where).exists():
        return 0
    sourceFiles.create(resultId=result_id, sourceId=source_id, relation=relation,
                       sourceName=os.path.basename(path) if path else None)
    return 1


def _build_links() -> None:
    """From what older versions recorded: the original file of a calibrated frame, a master's source session, and
    the masters and sources named in headers."""
    by_name = {r.fitsFileName: r for r in fitsFile.select()}
    for frame in list(by_name.values()):
        source = by_name.get(frame.fitsFileOriginalFile or "")
        if source is not None:
            _link(frame.fitsFileId, source.fitsFileId, CALIBRATED_FROM, source.fitsFileName)
    for master in Masters.select():
        if master.source_session_id and not lineage.source_ids(master.galuid, STACKED_FROM):
            kind = {"bias": "BIAS", "dark": "DARK", "flat": "FLAT", "flatdark": "FLAT"}.get(master.master_type, "")
            for frame in fitsFile.select().where(
                    (fitsFile.fitsFileSession == master.source_session_id)
                    & fitsFile.fitsFileType.contains(kind) & fitsFile.not_user_hidden()):
                _link(master.galuid, frame.fitsFileId, STACKED_FROM, frame.fitsFileName)
        if master.master_path and os.path.exists(master.master_path):
            record_lineage_from_header(master.master_path)
    for frame in fitsFile.select().where(fitsFile.fitsFileCalibrated == 1):
        if not _local(frame):
            continue
        record_lineage_from_header(frame.fitsFileName)
        for master_id, path in lineage.masters_named_in(_header(frame.fitsFileName)):
            _link(frame.fitsFileId, master_id, CALIBRATED_WITH, path)


def _header(path: str):
    from astropy.io import fits

    try:
        return fits.getheader(path, 0)
    except Exception:
        logger.debug("Could not read the header of %s", path, exc_info=True)
        return {}


def _hide_in_catalog(report: UpdateReport) -> None:
    # Raw frames still showing beside their calibrated copies are what made session counts double.
    for link in sourceFiles.select().where(sourceFiles.relation == CALIBRATED_FROM):
        raw = fitsFile.get_or_none((fitsFile.fitsFileId == link.sourceId) & fitsFile.visible())
        copy = fitsFile.get_or_none((fitsFile.fitsFileId == link.resultId) & fitsFile.visible())
        if (raw is None or copy is None or copy.fitsFileCalibrated != 1 or raw.fitsFileCalibrated == 1
                or not copy.fitsFileName or (_local(raw) and not _local(copy))):
            continue
        raw.fitsFileHidden, raw.fitsFileHiddenReason = True, HIDDEN_CALIBRATED
        raw.save()
        report.hidden.append(f"{raw.fitsFileName} (calibrated)")
    # Frames hidden before reasons were recorded.
    for record in fitsFile.select().where((fitsFile.fitsFileHidden == True)
                                          & fitsFile.fitsFileHiddenReason.is_null()):
        record.fitsFileHiddenReason = hidden_reason(record.fitsFileId)
        record.save()


def _plain_target(record) -> str | None:
    """The name a ``cal_`` record should have, if it is a calibrated copy whose source is recorded."""
    folder, name = os.path.split(record.fitsFileName or "")
    if (not name.startswith(_CAL_PREFIX) or record.fitsFileCalibrated != 1 or record.fitsFileHidden
            or not _local(record) or not lineage.source_ids(record.fitsFileId, CALIBRATED_FROM)):
        return None
    return os.path.join(folder, name[len(_CAL_PREFIX):])


def _sources_of(record_id: str) -> list[str] | None:
    return (lineage.source_ids(record_id, CALIBRATED_FROM) or lineage.source_ids(record_id, STACKED_FROM)) or None


def _needs_id(path: str, record_id: str) -> bool:
    return galuid.read(_header(path)) != record_id


def _planned_files(report: UpdateReport) -> None:
    """Fill *report* with the file work a real run would do (the dry run)."""
    for record in fitsFile.select():
        if not _local(record):
            continue
        if _needs_id(record.fitsFileName, record.fitsFileId):
            report.stamped.append(record.fitsFileName)
        if record.fitsFileHidden and not archive.is_archived(record.fitsFileName):
            report.moved.append(record.fitsFileName)
    leaving = {os.path.normcase(os.path.abspath(p)) for p in report.moved}
    for record in fitsFile.select():
        target = _plain_target(record)
        if target and (not os.path.exists(target) or os.path.normcase(os.path.abspath(target)) in leaving):
            report.renamed.append(record.fitsFileName)
    for master in Masters.select():
        if master.master_path and os.path.exists(master.master_path) and _needs_id(master.master_path, master.galuid):
            report.stamped.append(master.master_path)


def _write_ids(processor: FileProcessor, report: UpdateReport, tick) -> None:
    for record in list(fitsFile.select()):
        if not _local(record):
            continue
        if not tick(record.fitsFileName):
            return
        path = record.fitsFileName
        if _needs_id(path, record.fitsFileId):
            if galuid.stamp(path, record.fitsFileId, _sources_of(record.fitsFileId)):
                record.fitsFileOriginalHash = record.fitsFileOriginalHash or record.fitsFileHash
                record.fitsFileHash = lineage.file_sha256(path)
                record.save()
                report.stamped.append(path)
            else:
                report.problems.append(f"Could not write an ID into {path}")
        processor._fill_unrecorded(record, _header(path), path)
    for master in list(Masters.select()):
        path = master.master_path
        if not path or not os.path.exists(path) or not _needs_id(path, master.galuid):
            continue
        if not tick(path):
            return
        if galuid.stamp(path, master.galuid, _sources_of(master.galuid)):
            master.hash_value, master.file_size = file_md5(path), os.path.getsize(path)
            master.save()
            report.stamped.append(path)
        else:
            report.problems.append(f"Could not write an ID into {path}")


def _move_hidden(report: UpdateReport, tick) -> None:
    for record in list(fitsFile.select().where(fitsFile.fitsFileHidden == True)):
        if not _local(record) or archive.is_archived(record.fitsFileName):
            continue
        path = record.fitsFileName
        if not tick(path):
            return
        if archive.hide(record, record.fitsFileHiddenReason):
            report.moved.append(path)
        else:
            report.problems.append(f"Could not move {path} to Archive")


def _rename_calibrated(report: UpdateReport, tick) -> None:
    for record in list(fitsFile.select()):
        target = _plain_target(record)
        if target is None:
            continue
        path = record.fitsFileName
        if not tick(path):
            return
        if os.path.exists(target):
            report.problems.append(f"{path} keeps its name: {target} already exists")
            continue
        try:
            with archive.operation([(path, target)]) as move:
                move.run()
                record.fitsFileName = target.replace("\\", "/")
                record.fitsFileOriginalFile = None          # the source is recorded in sourceFiles
                move.commit(record.save)
        except (OSError, archive.ArchiveError) as exc:
            report.problems.append(f"Could not rename {path}: {exc}")
            continue
        report.renamed.append(path)


def update_library(*, dry_run: bool, progress: Progress = None, processor: FileProcessor | None = None) -> UpdateReport:
    """Update Library. With *dry_run*, report what would change and leave the database and files as they are."""
    processor = processor or FileProcessor()
    report = UpdateReport(dry_run=dry_run)
    if not dry_run:
        report.backup = backup_database()

    database = fitsFile._meta.database
    with database.atomic() as transaction:
        before = sourceFiles.select().count()
        _build_links()
        report.links = sourceFiles.select().count() - before
        _hide_in_catalog(report)
        if dry_run:
            _planned_files(report)
            transaction.rollback()
    if dry_run:
        return report

    total = fitsFile.select().count() + Masters.select().count()
    done = 0

    def tick(path: str) -> bool:
        nonlocal done
        done = min(done + 1, total)
        if progress and not progress(done, total, path):
            report.cancelled = True
        return not report.cancelled

    for step in (_write_ids, _move_hidden, _rename_calibrated):
        if report.cancelled:
            break
        done = 0
        if step is _write_ids:
            step(processor, report, tick)
        else:
            step(report, tick)
    logger.info("Update Library:\n%s\n%s", report.summary(), report.details())
    return report
