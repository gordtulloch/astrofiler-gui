# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""Hidden frames live under the repository's ``Archive`` folder, which scans never enter (LIB-350).

Hidden state is held in the database and shown by where the file is; hiding and restoring never rewrite a file.

Every move is journalled in the database first, and the journal records each one as it starts. If the catalog is
not updated (an error, or the program ending part-way), the moves that were started are put back. No move ever
overwrites a file, and a folder that still holds a file is never removed.
"""

from __future__ import annotations

import filecmp
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime

from astrofiler.platform import process_alive

from astrofiler.models.file_move import fileMoves
from astrofiler.models.fits_file import HIDDEN_CALIBRATED, fitsFile
from astrofiler.models.source_file import CALIBRATED_FROM

logger = logging.getLogger(__name__)

ARCHIVE = "Archive"
_OUTSIDE = "Outside"              # under Archive: frames that were catalogued outside the repository
WORK_PREFIX = ".galtmp-"          # temporary folders beside a file; scans skip them


class ArchiveError(Exception):
    """A file could not be moved. Nothing was changed."""


def _repository() -> str | None:
    from astrofiler.config import get_repository_path

    folder = get_repository_path()
    return os.path.abspath(folder) if folder and folder != "." else None


def _normal(path: str) -> str:
    return path.replace("\\", "/")


def _relative(path: str, base: str) -> str | None:
    """*path* relative to *base*, or ``None`` if it is not inside it."""
    try:
        relative = os.path.relpath(os.path.abspath(path), base)
    except ValueError:                        # another drive
        return None
    return None if relative == ".." or relative.startswith(".." + os.sep) else relative


def is_archived(path: str | None) -> bool:
    if not path:
        return False
    repository = _repository()
    if repository is None:
        return os.path.basename(os.path.dirname(os.path.abspath(path))) == ARCHIVE
    relative = _relative(path, repository)
    return relative is not None and relative.split(os.sep)[0] == ARCHIVE


def archive_path(path: str) -> str:
    """Where the file at *path* goes when hidden: the same relative path under ``Archive``."""
    repository = _repository()
    if repository is None:
        return os.path.join(os.path.dirname(os.path.abspath(path)), ARCHIVE, os.path.basename(path))
    relative = _relative(path, repository)
    if relative is None:
        parts = os.path.abspath(path).replace("\\", "/").split("/")[-3:]
        relative = os.path.join(_OUTSIDE, *parts)
    return os.path.join(repository, ARCHIVE, relative)


def visible_path(path: str) -> str:
    """The reverse of :func:`archive_path`, for a file under the repository."""
    repository = _repository()
    if repository is None:
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(path))), os.path.basename(path))
    relative = _relative(path, os.path.join(repository, ARCHIVE))
    return os.path.abspath(path) if relative is None else os.path.join(repository, relative)


def unused_path(path: str) -> str:
    """*path*, or the first ``name (n)`` beside it that no file has."""
    if not os.path.exists(path):
        return path
    stem, extension = os.path.splitext(path)
    number = 2
    while os.path.exists(f"{stem} ({number}){extension}"):
        number += 1
    return f"{stem} ({number}){extension}"


def _move(source: str, destination: str) -> None:
    if os.path.exists(destination):
        raise ArchiveError(f"{destination} already exists")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    try:
        os.rename(source, destination)
        return
    except OSError:
        if not os.path.exists(source):
            raise
    # Another drive: copy beside the destination, check it, then remove the source.
    part = destination + ".part"
    try:
        shutil.copy2(source, part)
        if not filecmp.cmp(source, part, shallow=False):
            raise ArchiveError(f"The copy of {source} does not match it")
        os.replace(part, destination)
        os.remove(source)
    finally:
        if os.path.exists(part):
            os.remove(part)


def _reverse(source: str, destination: str) -> None:
    """Undo one started move, which may or may not have happened. Its destination was free before it, so a file
    there with nothing at the source is the moved file."""
    if not os.path.exists(destination):
        return
    if not os.path.exists(source):
        _move(destination, source)
    elif filecmp.cmp(source, destination, shallow=False):
        os.remove(destination)                # a copy between drives that was not finished


def _assumed_started(moves: list) -> int:
    """For a row written before progress was recorded: how many of *moves* to treat as started."""
    if len(moves) == 3 and moves[0][1] == moves[2][0]:                        # a swap, through a holding place
        (first, held), (second, _), _ = moves
        if not os.path.exists(held) and os.path.exists(first) and os.path.exists(second):
            logger.error("An unfinished exchange of %s and %s cannot be read back: it either never began or had "
                         "finished. Both files are left where they are; check which is which.", first, second)
            return 0
    return len(moves)


def _undo(entry: fileMoves) -> None:
    """Put back the started moves of *entry*, newest first, and discard its generated outputs."""
    moves = json.loads(entry.moves)
    started = _assumed_started(moves) if entry.started is None else entry.started
    while started > 0:
        _reverse(*moves[started - 1])
        started -= 1
        if started:
            # Recorded before the next one is touched; if it cannot be, stop here and finish at the next start.
            entry.started = started
            entry.save()
    for path in json.loads(entry.outputs or "[]"):
        if os.path.exists(path):
            os.remove(path)


def _remove_if_empty(folder: str) -> None:
    """Remove a work folder, unless a file is still in it."""
    if os.path.basename(folder).startswith(WORK_PREFIX):
        with suppress(OSError):
            os.rmdir(folder)


class _Operation:
    def __init__(self, entry: fileMoves, moves: list) -> None:
        self._entry, self._moves = entry, moves

    def run(self) -> None:
        for number, (source, destination) in enumerate(self._moves, 1):
            self._entry.started = number
            self._entry.save()
            _move(source, destination)

    def commit(self, write) -> None:
        """Record the result: *write* updates the catalog in the transaction that closes the journal entry."""
        with fitsFile._meta.database.atomic():
            write()
            self._entry.delete_instance()


@contextmanager
def operation(moves: list[tuple[str, str]], outputs: list[str] | None = None) -> Iterator[_Operation]:
    """Journal *moves*, hand them to the caller to ``run()`` and ``commit()``; put them back on any failure."""
    planned = [[os.path.abspath(a), os.path.abspath(b)] for a, b in moves]
    entry = fileMoves.create(pid=os.getpid(), moves=json.dumps(planned), outputs=json.dumps(outputs or []),
                             started=0, created=datetime.now(UTC).replace(tzinfo=None))
    try:
        yield _Operation(entry, planned)
    except BaseException:
        try:
            _undo(entry)
        except Exception:
            logger.exception("Could not put back the files of %s; this is tried again when AstroFiler next starts",
                             entry.moves)
            raise
        entry.delete_instance()
        raise


def recover_pending() -> int:
    """Roll back operations left unfinished by a program that is no longer running. Returns how many."""
    recovered = 0
    for entry in list(fileMoves.select()):
        if entry.pid == os.getpid() or process_alive(entry.pid):
            continue
        try:
            _undo(entry)
        except Exception:
            logger.exception("Could not undo the unfinished file move %s; it is kept for next time", entry.moves)
            continue
        logger.warning("Dealt with an unfinished file move: %s", entry.moves)
        for move in json.loads(entry.moves):
            for path in move:
                _remove_if_empty(os.path.dirname(path))
        entry.delete_instance()
        recovered += 1
    return recovered


def _movable(record) -> bool:
    return bool(record.fitsFileName and os.path.exists(record.fitsFileName)
                and (record.fitsFileLocation or "local") == "local")


def hide(record, reason: str) -> bool:
    """Hide the cataloged frame *record* for *reason* and move its file into ``Archive``.

    Returns False if the file could not be moved; the frame is hidden all the same and stays where it was.
    A frame whose file is not on this node is only marked."""
    moved = True
    record.fitsFileHidden, record.fitsFileHiddenReason = True, reason
    if not _movable(record):
        record.save()
        return moved
    record.save()
    if is_archived(record.fitsFileName):
        return moved
    destination = unused_path(archive_path(record.fitsFileName))
    try:
        with operation([(record.fitsFileName, destination)]) as move:
            move.run()
            record.fitsFileName = _normal(destination)
            move.commit(record.save)
    except (OSError, ArchiveError):
        logger.warning("Could not move %s to Archive; it is hidden where it is", record.fitsFileName, exc_info=True)
        record.fitsFileName = _normal(os.path.abspath(record.fitsFileName))
        moved = False
    return moved


def hide_paths(paths, reason: str) -> int:
    """Hide every cataloged frame at one of *paths*; returns how many were found."""
    records = list(fitsFile.select().where(fitsFile.fitsFileName.in_(list(paths))))
    for record in records:
        hide(record, reason)
    return len(records)


def calibrated_copy(record):
    """The visible calibrated frame made from *record*, or ``None``."""
    from astrofiler.models.source_file import sourceFiles

    ids = [r.resultId for r in sourceFiles.select().where(
        (sourceFiles.sourceId == record.fitsFileId) & (sourceFiles.relation == CALIBRATED_FROM))]
    return fitsFile.select().where(fitsFile.fitsFileId.in_(ids) & fitsFile.visible()).first() if ids else None


def restore(record) -> str:
    """Make a hidden frame visible again, moving its file back out of ``Archive``. Returns its new path.

    If its calibrated copy has its name, the two change places: the copy is hidden."""
    path = record.fitsFileName
    if not path or not is_archived(path) or not _movable(record):
        record.fitsFileHidden, record.fitsFileHiddenReason = False, None
        record.save()
        return path or ""

    target = visible_path(record.fitsFileName)
    copy = calibrated_copy(record)
    swap = (copy is not None and copy.fitsFileName
            and os.path.normcase(os.path.abspath(copy.fitsFileName)) == os.path.normcase(target))
    source = record.fitsFileName
    try:
        if swap:
            # Not a TemporaryDirectory: that deletes its contents, and after a failure it may hold the raw frame.
            work = tempfile.mkdtemp(prefix=WORK_PREFIX, dir=os.path.dirname(target))
            try:
                held = os.path.join(work, os.path.basename(target))
                spot = os.path.abspath(source)
                with operation([(source, held), (target, spot), (held, target)]) as move:
                    move.run()

                    def write() -> None:
                        copy.fitsFileName = _normal(spot)
                        copy.fitsFileHidden, copy.fitsFileHiddenReason = True, HIDDEN_CALIBRATED
                        copy.save()
                        record.fitsFileName = _normal(target)
                        record.fitsFileHidden, record.fitsFileHiddenReason = False, None
                        record.save()

                    move.commit(write)
            finally:
                _remove_if_empty(work)
        else:
            target = unused_path(target)
            with operation([(source, target)]) as move:
                move.run()
                record.fitsFileName = _normal(target)
                record.fitsFileHidden, record.fitsFileHiddenReason = False, None
                move.commit(record.save)
    except (OSError, ArchiveError) as exc:
        raise ArchiveError(f"Could not restore {os.path.basename(source)}: {exc}") from exc
    return target
