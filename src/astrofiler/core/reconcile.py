# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Bringing the catalog and the repository back into step without losing anything (LIB-360).

- :func:`reconcile` is what Regenerate does: it matches each file to its record by ID, content, then path. It never
  deletes a record and never reads ``Archive``.
- :func:`recover_catalog` is for a lost or new database: it also registers what is under ``Archive``, as hidden.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from astropy.io import fits

from astrofiler.core import archive, galuid, lineage
from astrofiler.core.file_processing import FileProcessor, file_md5
from astrofiler.core.utils import skip_archive
from astrofiler.models.fits_file import (
    HIDDEN_BY_USER,
    HIDDEN_CALIBRATED,
    HIDDEN_STACKED,
    fitsFile,
)
from astrofiler.models.masters import Masters
from astrofiler.models.missing_file import missingFiles
from astrofiler.models.source_file import (
    CALIBRATED_FROM,
    CALIBRATED_WITH,
    STACKED_FROM,
    sourceFiles,
)

logger = logging.getLogger(__name__)

#: ``progress(current, total, filename) -> bool``; returning False stops the scan.
Progress = Callable[[int, int, str], bool] | None


@dataclass
class ScanReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    moved: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    recovered: list[str] = field(default_factory=list)
    cancelled: bool = False
    scanned: int = 0

    def _groups(self) -> list[tuple[str, list[str]]]:
        groups = [("Added", self.added), ("Updated", self.updated), ("Moved", self.moved),
                  ("Missing", self.missing), ("Conflicting", self.conflicts)]
        if self.recovered:
            groups.append(("Recovered from Archive", self.recovered))
        return groups

    def summary(self) -> str:
        return "\n".join(f"{name}: {len(items)}" for name, items in self._groups())

    def details(self) -> str:
        return "\n\n".join(f"{name}:\n" + "\n".join(items) for name, items in self._groups() if items)


@dataclass
class _Found:
    path: str
    header: object
    digest: str | None = None

    @property
    def key(self) -> str:
        return _key(self.path)

    @property
    def galuid(self) -> str | None:
        return galuid.read(self.header)

    @property
    def is_master(self) -> bool:
        kind = str(self.header.get("IMAGETYP", "")).upper()
        return "MASTER" in kind and any(token in kind for token in ("DARK", "FLAT", "BIAS"))


def _key(path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _normal(path: str) -> str:
    return path.replace("\\", "/")


def _header(path: str):
    try:
        return fits.getheader(path, 0)
    except Exception:
        logger.debug("Could not read the header of %s", path, exc_info=True)
        return {}


def _fits_files(processor: FileProcessor, folder: str, *, with_archive_skipped: bool = True) -> list[str]:
    found = []
    for root, dirs, files in os.walk(folder):
        if with_archive_skipped:
            skip_archive(root, dirs, processor.repoFolder)
        else:
            dirs[:] = [d for d in dirs if not d.startswith(archive.WORK_PREFIX)]
        for name in files:
            path = os.path.join(root, name)
            if processor.compressor.is_fits_file(path) or name.lower().endswith(".xisf"):
                found.append(path)
    return found


def _require_folder(folder: str) -> str:
    if not folder or folder == "." or not os.path.isdir(folder):
        raise FileNotFoundError(f"The repository folder was not found: {folder}")
    return folder


# -- light and calibration frames -----------------------------------------------------------------

def _same_content(record: fitsFile, found: _Found) -> bool:
    if found.digest and found.digest in (record.fitsFileHash, record.fitsFileOriginalHash):
        return True
    return len(record.fitsFileHash or "") == 32 and file_md5(found.path) == record.fitsFileHash   # an older MD5


class _Frames:
    """Matches the files of one scan to ``fitsFile`` records."""

    def __init__(self, processor: FileProcessor, report: ScanReport) -> None:
        self.processor, self.report = processor, report
        self.records = list(fitsFile.select())
        self.by_id = {r.fitsFileId: r for r in self.records}
        self.by_hash: dict[str, fitsFile] = {}
        self.by_path: dict[str, fitsFile] = {}
        for r in self.records:
            for digest in (r.fitsFileHash, r.fitsFileOriginalHash):
                if digest:
                    self.by_hash.setdefault(digest, r)
            if r.fitsFileName:
                self.by_path.setdefault(_key(r.fitsFileName), r)
        self.claimed: dict[str, _Found] = {}
        self.added_paths: list[str] = []

    def take(self, found: _Found) -> None:
        candidates = [r for r in (self.by_id.get(found.galuid or ""), self.by_hash.get(found.digest or ""),
                                  self.by_path.get(found.key)) if r is not None]
        record = next((r for r in candidates if r.fitsFileId not in self.claimed), None)
        if record is None:
            if candidates:
                other = self.claimed[candidates[0].fitsFileId]
                if other.digest == found.digest:
                    self.report.conflicts.append(f"{found.path} is a copy of {other.path}; not cataloged twice")
                    return
                self.report.conflicts.append(
                    f"{found.path} carries the ID of {other.path} but differs from it; cataloged separately")
            self._add(found)
            return
        self._match(record, found)

    def _match(self, record: fitsFile, found: _Found) -> None:
        recorded = record.fitsFileName
        elsewhere = not recorded or _key(recorded) != found.key
        if (record.fitsFileLocation or "local") != "local":
            self.claimed[record.fitsFileId] = found
            return
        if elsewhere and recorded and os.path.exists(recorded):
            if not _same_content(record, found):
                self.report.conflicts.append(
                    f"{found.path} carries the ID of {recorded} but differs from it; cataloged separately")
                self._add(found)
                return
            if record.fitsFileHidden and archive.is_archived(recorded):
                self.report.conflicts.append(
                    f"{found.path} is a copy of a hidden frame held in Archive; it stays hidden")
            else:
                self.report.conflicts.append(f"{found.path} is a copy of {recorded}; not cataloged twice")
            return
        self.claimed[record.fitsFileId] = found
        if record.fitsFileHidden:
            self.report.conflicts.append(f"{found.path} is hidden but outside Archive; it stays hidden")
        if elsewhere:
            self.report.moved.append(f"{recorded} -> {found.path}")
            record.fitsFileName = _normal(found.path)
            record.save()
        self._refresh(record, found)

    def _refresh(self, record: fitsFile, found: _Found) -> None:
        """Bring the header-derived columns up to date. Notes, hidden state, lineage, session and cloud address
        are never touched."""
        if found.digest == record.fitsFileHash:
            self.processor._fill_unrecorded(record, found.header, found.path)
            return
        if len(record.fitsFileHash or "") == 32 and file_md5(found.path) == record.fitsFileHash:
            record.fitsFileHash = found.digest                   # an earlier version stored a calibrated copy's MD5
            record.save()
            return
        if found.digest == record.fitsFileOriginalHash:          # put back as it was before its ID was written
            record.fitsFileHash = found.digest
            record.save()
            lineage.stamp_frame(record)
            return
        try:
            header, *_ = self.processor._validate_and_normalise_header(
                found.header, os.path.dirname(found.path), os.path.basename(found.path))
        except Exception as exc:
            self.report.conflicts.append(f"{found.path} changed but its header cannot be read: {exc}")
            return
        described, calibrated = self.processor.describe(header, found.path, found.digest)
        for name, value in described.items():
            setattr(record, name, value)
        if calibrated:
            record.fitsFileCalibrated = 1
        record.save()
        lineage.stamp_frame(record)
        self.report.updated.append(found.path)

    def _add(self, found: _Found) -> None:
        file_id = self.processor.registerFitsImage(
            os.path.dirname(found.path), os.path.basename(found.path), False, refresh=True)
        if not file_id:
            self.report.conflicts.append(f"{found.path} could not be cataloged (see the log)")
            return
        record = fitsFile.get_or_none(fitsFile.fitsFileId == file_id)
        if record is None or file_id in self.by_id:
            return
        self.by_id[file_id] = record
        self.claimed[file_id] = found
        self.report.added.append(found.path)
        self.added_paths.append(record.fitsFileName)


# -- masters --------------------------------------------------------------------------------------

def _take_master(processor: FileProcessor, report: ScanReport, found: _Found, seen: dict[int, str]) -> str | None:
    """Match or register the master file *found*. Returns its path if it was added."""
    master = processor._known_master(found.path, found.header)
    if master is None:
        try:
            master_id = processor._register_master_file(found.path)
        except Exception as exc:
            report.conflicts.append(f"{found.path} could not be registered as a master: {exc}")
            return None
        master = Masters.get_or_none(Masters.master_id == master_id)
        if master is not None:
            seen[master.id] = found.path
            report.added.append(found.path)
        return found.path

    elsewhere = _key(master.master_path) != found.key
    if master.id in seen or (elsewhere and os.path.exists(master.master_path)):
        report.conflicts.append(f"{found.path} is a copy of {master.master_path}; not cataloged twice")
        return None
    seen[master.id] = found.path
    if elsewhere:
        report.moved.append(f"{master.master_path} -> {found.path}")
        master.master_path = found.path
        master.save()
    digest = file_md5(found.path)
    if digest != master.hash_value:
        master.hash_value, master.file_size = digest, os.path.getsize(found.path)
        master.save()
        report.updated.append(found.path)
    return None


# -- lineage and missing files --------------------------------------------------------------------

def record_lineage_from_header(path: str) -> None:
    """Record what the header of the cataloged file at *path* says it was made from. A link the catalog already
    holds is left as it is."""
    header = _header(path)
    uid = galuid.read(header)
    if not uid:
        return
    sources = galuid.read_sources(header)
    links = [(source, _path_of(source)) for source in sources]
    if Masters.select().where(Masters.galuid == uid).exists():
        if links and not lineage.source_ids(uid, STACKED_FROM):
            lineage.record(uid, STACKED_FROM, links)
        return
    frame = fitsFile.get_or_none(fitsFile.fitsFileId == uid)
    if frame is None or frame.fitsFileCalibrated != 1:
        return
    if links and not lineage.source_ids(uid, CALIBRATED_FROM):
        lineage.record(uid, CALIBRATED_FROM, links)
    if not lineage.source_ids(uid, CALIBRATED_WITH):
        masters = lineage.masters_named_in(header)
        if masters:
            lineage.record(uid, CALIBRATED_WITH, masters)


def _path_of(source_id: str) -> str | None:
    record = fitsFile.get_or_none(fitsFile.fitsFileId == source_id)
    return record.fitsFileName if record else None


def _mark_missing(report: ScanReport) -> None:
    """Mark every record held on this node whose file is not there, and clear the mark from those found again."""
    absent: dict[str, str] = {}
    for r in fitsFile.select(fitsFile.fitsFileId, fitsFile.fitsFileName, fitsFile.fitsFileLocation):
        if (r.fitsFileLocation or "local") == "local" and r.fitsFileName and not os.path.exists(r.fitsFileName):
            absent[r.fitsFileId] = r.fitsFileName
    for m in Masters.select(Masters.galuid, Masters.master_path):
        if m.galuid and m.master_path and not os.path.exists(m.master_path):
            absent[m.galuid] = m.master_path
    noticed = {r.recordId: r.noticed for r in missingFiles.select()}
    now = datetime.now(UTC).replace(tzinfo=None)
    with fitsFile._meta.database.atomic():
        missingFiles.delete().execute()
        for record_id, path in absent.items():
            missingFiles.create(recordId=record_id, path=path, noticed=noticed.get(record_id, now))
    report.missing.extend(sorted(absent.values()))


def missing_ids() -> set[str]:
    """IDs of the frames and masters the last scan could not find."""
    return {r.recordId for r in missingFiles.select(missingFiles.recordId)}


# -- the two scans --------------------------------------------------------------------------------

def reconcile(processor: FileProcessor | None = None, progress: Progress = None) -> ScanReport:
    """Regenerate: match every file under the repository (except ``Archive``) to its record."""
    processor = processor or FileProcessor()
    folder = _require_folder(processor.repoFolder)
    report = ScanReport()
    paths = _fits_files(processor, folder)
    total = report.scanned = len(paths)

    def step(number: int, path: str) -> bool:
        if progress and not progress(number, total, path):
            report.cancelled = True
        return not report.cancelled

    frames = _Frames(processor, report)
    masters: list[_Found] = []
    others: list[_Found] = []
    for number, path in enumerate(paths, 1):
        if not step(number, path):
            return report
        if path.lower().endswith(".xisf"):
            others.append(_Found(path, {}))
            continue
        found = _Found(path, _header(path), processor.calculateFileHash(path))
        if str(found.header.get("IMAGETYP", "")).strip().upper() == "STACK":
            continue                                  # a stack is not one of the frames (LIB-250)
        (masters if found.is_master else others).append(found)

    added_masters: list[str] = []
    seen: dict[int, str] = {}
    for found in sorted(masters, key=lambda f: f.key):
        added = _take_master(processor, report, found, seen)
        if added:
            added_masters.append(added)

    # Files still where the catalog has them claim their records first, so a copy never takes one over.
    total = len(others)
    for number, found in enumerate(sorted(others, key=lambda f: (f.key not in frames.by_path, f.key)), 1):
        if not step(number, found.path):
            return report
        try:
            frames.take(found)
        except Exception as exc:
            logger.exception("Error scanning %s", found.path)
            report.conflicts.append(f"{found.path}: {exc}")

    for path in [*added_masters, *frames.added_paths]:
        record_lineage_from_header(path)
    _mark_missing(report)
    logger.info("Repository scan complete:\n%s\n%s", report.summary(), report.details())
    return report


def recover_catalog(processor: FileProcessor | None = None, progress: Progress = None) -> ScanReport:
    """Rebuild a lost database: a repository scan that also registers everything under ``Archive`` as hidden."""
    processor = processor or FileProcessor()
    report = reconcile(processor, progress)
    if report.cancelled:
        return report
    folder = os.path.join(processor.repoFolder, archive.ARCHIVE)
    paths = _fits_files(processor, folder, with_archive_skipped=False) if os.path.isdir(folder) else []
    hidden: list[str] = []
    for number, path in enumerate(paths, 1):
        if progress and not progress(number, len(paths), path):
            report.cancelled = True
            break
        try:
            file_id = _recover_file(processor, path)
        except Exception as exc:
            logger.exception("Could not recover %s", path)
            report.conflicts.append(f"{path}: {exc}")
            continue
        if file_id:
            hidden.append(file_id)
            report.recovered.append(path)

    for path in [r.fitsFileName for r in fitsFile.select(fitsFile.fitsFileName)]:
        record_lineage_from_header(path)
    for m in Masters.select(Masters.master_path):
        record_lineage_from_header(m.master_path)
    for file_id in hidden:
        fitsFile.update(fitsFileHiddenReason=hidden_reason(file_id)).where(fitsFile.fitsFileId == file_id).execute()
    _mark_missing(report)
    return report


def hidden_reason(file_id: str) -> str:
    """Why the hidden frame *file_id* is hidden, going by what was made from it."""
    relations = {r.relation for r in sourceFiles.select().where(sourceFiles.sourceId == file_id)}
    if CALIBRATED_FROM in relations:
        return HIDDEN_CALIBRATED
    return HIDDEN_STACKED if STACKED_FROM in relations else HIDDEN_BY_USER


def _recover_file(processor: FileProcessor, path: str) -> str | None:
    """Catalog the archived file at *path* as hidden. Returns its ID, or ``None`` if nothing was to be done."""
    header = _header(path)
    digest = processor.calculateFileHash(path)
    uid = galuid.read(header)
    known = fitsFile.get_or_none(
        (fitsFile.fitsFileHash == digest) | (fitsFile.fitsFileOriginalHash == digest))
    if known is None and uid:
        known = fitsFile.get_or_none(fitsFile.fitsFileId == uid)
        # A processed copy keeps its source's ID. With both on disk and different, they are two files.
        if (known is not None and known.fitsFileName and os.path.exists(known.fitsFileName)
                and not _same_content(known, _Found(path, header, digest))):
            known = None
    if known is not None:
        if known.fitsFileName and os.path.exists(known.fitsFileName):
            return None
        known.fitsFileName, known.fitsFileHidden = _normal(path), True
        known.save()
        return known.fitsFileId if known.fitsFileHiddenReason is None else None

    found = _Found(path, header, digest)
    if found.is_master:
        master = Masters.get_or_none(Masters.master_id == processor._register_master_file(path))
        if master is not None:
            master.hidden = True
            master.save()
        return None
    header, *_ = processor._validate_and_normalise_header(header, os.path.dirname(path), os.path.basename(path))
    file_id = processor.submitFileToDB(path, header, digest)
    if not file_id:
        return None
    fitsFile.update(fitsFileHidden=True, fitsFileHiddenReason=None).where(fitsFile.fitsFileId == file_id).execute()
    return file_id
