# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Acting on one master calibration frame: recreate it from its source session or delete it (LIB-240),
or correct what it says about itself (LIB-300)."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import logging
import lzma
import math
import os
import shutil
import tempfile
from collections.abc import Callable
from typing import Any

from astropy.io import fits

from astrofiler.core import galuid, lineage
from astrofiler.core.master_manager import MasterFrameManager
from astrofiler.models import Masters, fitsFile, fitsSession
from astrofiler.models.source_file import STACKED_FROM

logger = logging.getLogger(__name__)

#: The fewest source frames a master is stacked from.
MIN_SOURCE_FRAMES = 2

_SESSION_FIELDS = ("fitsBiasMaster", "fitsDarkMaster", "fitsFlatMaster")


class MasterActionError(Exception):
    """Why a master could not be recreated or deleted, worded for the user."""


def list_masters() -> list[Masters]:
    """Every master in the catalog, newest first."""
    return list(Masters.select().where(Masters.hidden == False)
                .order_by(Masters.creation_date.desc()))


def source_frames(master: Masters) -> tuple[list[str], int]:
    """``(paths still on disk, number catalogued)`` for the frames *master* was made from: those recorded in
    ``sourceFiles``, else (none recorded) those of its source session."""
    recorded = lineage.source_ids(master.galuid, STACKED_FROM)
    if recorded:
        rows = list(fitsFile.select().where(fitsFile.fitsFileId.in_(recorded) & fitsFile.not_user_hidden()))
        return [r.fitsFileName for r in rows if r.fitsFileName and os.path.exists(r.fitsFileName)], len(rows)
    if not master.source_session_id:
        return [], 0
    rows = list(fitsFile.select().where(
        fitsFile.fitsFileSession == master.source_session_id,
        fitsFile.fitsFileObject.contains(master.master_type.upper()),
        fitsFile.not_user_hidden()))
    return [r.fitsFileName for r in rows if r.fitsFileName and os.path.exists(r.fitsFileName)], len(rows)


def recreate_blocker(master: Masters) -> str | None:
    """Why *master* cannot be recreated, or ``None`` if it can."""
    if not master.source_session_id:
        return "This master was not built from a session in the Library (it was imported), so it cannot be recreated."
    if fitsSession.get_or_none(fitsSession.fitsSessionId == master.source_session_id) is None:
        return "The session this master was built from is no longer in the Library."
    present, catalogued = source_frames(master)
    if len(present) < MIN_SOURCE_FRAMES:
        return (f"Only {len(present)} of the {catalogued} source frames are still on disk; "
                f"at least {MIN_SOURCE_FRAMES} are needed.")
    return None


def _other_records_use(path: str, master: Masters) -> bool:
    return Masters.select().where((Masters.master_path == path) & (Masters.id != master.id)).exists()


#: The fields a user may correct, as :func:`update_master` names them.
EDITABLE_FIELDS = ("master_type", "telescope", "instrument", "filter_name", "exposure_time", "binning",
                   "ccd_temp", "gain", "offset", "file_count")

_TEXT_KEYWORDS = {"telescope": "TELESCOP", "instrument": "INSTRUME", "filter_name": "FILTER"}
_NUMBER_KEYWORDS = {"exposure_time": "EXPTIME", "ccd_temp": "CCD-TEMP", "gain": "GAIN", "offset": "OFFSET"}
_STREAM_COMPRESSION = {".gz": gzip, ".xz": lzma, ".bz2": bz2}


def _number(text: str, label: str) -> int | float:
    try:
        return int(text)
    except ValueError:
        pass
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        raise MasterActionError(f"{label} must be a number, not '{text}'.")
    return value


def _parse(field: str, text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(record values, header cards)`` for *text* typed into *field*. A card of ``None`` is removed."""
    text = text.strip()
    if not (text.isascii() and text.isprintable()):
        raise MasterActionError("A FITS header can only hold plain (ASCII) text.")

    if field == "master_type":
        kind = text.lower().replace("-", "").replace("_", "").replace(" ", "").removeprefix("master")
        if kind not in ("bias", "dark", "flat", "flatdark"):
            raise MasterActionError("The type must be Bias, Dark, Flat or Flat-dark.")
        return {field: kind}, {"IMAGETYP": f"Master {kind.title()}", "MSTTYPE": kind.upper()}

    if field in _TEXT_KEYWORDS:
        return {field: text or None}, {_TEXT_KEYWORDS[field]: text or None}

    if field == "binning":
        if not text:
            return {"binning_x": None, "binning_y": None}, {"XBINNING": None, "YBINNING": None}
        parts = text.lower().replace("\u00d7", "x").split("x")
        try:
            x, y = (int(p) for p in (parts * 2 if len(parts) == 1 else parts))
        except ValueError:
            x = y = 0
        if x < 1 or y < 1:
            raise MasterActionError(f"Binning must look like 1x1 or 2x2, not '{text}'.")
        return {"binning_x": str(x), "binning_y": str(y)}, {"XBINNING": x, "YBINNING": y}

    if field in _NUMBER_KEYWORDS:
        label = {"exposure_time": "Exposure", "ccd_temp": "Temperature", "gain": "Gain", "offset": "Offset"}[field]
        value = _number(text, label) if text else None
        if field == "exposure_time" and value is not None and value < 0:
            raise MasterActionError("Exposure cannot be negative.")
        return {field: None if value is None else str(value)}, {_NUMBER_KEYWORDS[field]: value}

    if field == "file_count":
        count = _number(text, "Frames") if text else 0
        if not isinstance(count, int) or count < 0:
            raise MasterActionError(f"Frames must be a whole number, not '{text}'.")
        return {field: count}, {"NCOMBINE": count or None, "NFILES": count or None}

    raise MasterActionError(f"{field} cannot be edited.")


def _apply_cards(path: str, cards: dict[str, Any]) -> None:
    """Set *cards* in the headers of the plain FITS file at *path*, leaving the pixels as they are."""
    with fits.open(path, mode="update", do_not_scale_image_data=True) as hdul:
        # A tile-compressed master keeps its metadata in the primary header and in the image's own.
        for index, hdu in enumerate(hdul):
            if index and not isinstance(hdu, (fits.ImageHDU, fits.CompImageHDU)):
                continue
            header = hdu.header
            for key, value in cards.items():
                if value is None:
                    header.remove(key, ignore_missing=True, remove_all=True)
                else:
                    header[key] = value
            if "EXPTIME" in cards and "EXPOSURE" in header:        # the other spelling must not disagree
                if cards["EXPTIME"] is None:
                    del header["EXPOSURE"]
                else:
                    header["EXPOSURE"] = cards["EXPTIME"]


def _write_header(path: str, cards: dict[str, Any]) -> None:
    """:func:`_apply_cards` on a working copy that then replaces *path*, so a failure leaves it intact."""
    stream = _STREAM_COMPRESSION.get(os.path.splitext(path)[1].lower())
    try:
        with tempfile.TemporaryDirectory(dir=os.path.dirname(os.path.abspath(path))) as work:
            plain = os.path.join(work, "master.fits")
            if stream is None:
                shutil.copy2(path, plain)
                _apply_cards(plain, cards)
                os.replace(plain, path)
            else:
                with stream.open(path, "rb") as source, open(plain, "wb") as target:
                    shutil.copyfileobj(source, target)
                _apply_cards(plain, cards)
                packed = os.path.join(work, "packed")
                with open(plain, "rb") as source, stream.open(packed, "wb") as target:
                    shutil.copyfileobj(source, target)
                os.replace(packed, path)
    except Exception as exc:
        raise MasterActionError(f"The file header could not be written, so nothing was changed:\n{exc}") from exc


def _file_stamp(path: str) -> tuple[str, int]:
    """``(hash_value, file_size)`` as the catalog stores them."""
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, lambda: hashlib.md5(usedforsecurity=False)).hexdigest(), \
            os.path.getsize(path)


def update_master(master_id: int, field: str, text: str) -> Masters:
    """Correct one of :data:`EDITABLE_FIELDS`: written to the file's header first, then to the catalog."""
    master = Masters.get_by_id(master_id)
    values, cards = _parse(field, text)
    if all(getattr(master, name) == value for name, value in values.items()):
        return master
    path = master.master_path
    if not path or not os.path.exists(path):
        raise MasterActionError("The master's file is missing, so its header cannot be changed.")

    retyped = field == "master_type"
    if retyped:          # exposure and filter are only catalogued for the types that are matched on them
        header = fits.getheader(path, 0)
        if values["master_type"] in ("dark", "flatdark") and not master.exposure_time:
            values["exposure_time"] = str(header.get("EXPTIME", header.get("EXPOSURE", ""))) or None
        elif values["master_type"] == "flat" and not master.filter_name:
            values["filter_name"] = str(header.get("FILTER", "")) or None

    _write_header(path, cards)

    for name, value in values.items():
        setattr(master, name, value)
    master.hash_value, master.file_size = _file_stamp(path)
    master.cloud_url = None          # the cloud copy, if any, has the old header
    refs = [r for r in (master.master_id, path) if r]
    with Masters._meta.database.atomic():
        master.save()
        if retyped:      # sessions linked it as what it no longer is
            for name in _SESSION_FIELDS:
                column = getattr(fitsSession, name)
                fitsSession.update({column: None}).where(column.in_(refs)).execute()
        Masters.update(hash_value=master.hash_value, file_size=master.file_size).where(
            (Masters.master_path == path) & (Masters.id != master.id)).execute()
    logger.info("Set %s of master %s to %r", field, master.master_id, text.strip())
    return master


def _reapply_corrections(master: Masters) -> None:
    """Write the catalog's description of *master* into its newly stacked file, so corrections survive."""
    cards: dict[str, Any] = {}
    for field in EDITABLE_FIELDS:
        if field == "file_count":
            continue
        if field == "binning":
            text = f"{master.binning_x}x{master.binning_y}" if master.binning_x and master.binning_y else ""
        else:
            text = str(getattr(master, field) or "")
        if not text:
            continue
        try:
            cards.update(_parse(field, text)[1])
        except MasterActionError:
            logger.debug("Leaving %s as stacked for master %s", field, master.master_id, exc_info=True)
    _write_header(master.master_path, cards)


def recreate_master(master_id: int, progress_callback: Callable | None = None) -> Masters:
    """Stack *master_id* again from its source session. The record keeps its identity, so sessions
    that refer to it still do; the old record and file are left alone if stacking fails."""
    master = Masters.get_by_id(master_id)
    blocker = recreate_blocker(master)
    if blocker:
        raise MasterActionError(blocker)
    present, _ = source_frames(master)

    new = MasterFrameManager().create_master_from_session(
        str(master.source_session_id), master.master_type, MIN_SOURCE_FRAMES, progress_callback,
        frame_ids=lineage.source_ids(master.galuid, STACKED_FROM))
    if new is None:
        raise MasterActionError("The master could not be stacked. See the log for the reason.")

    old_path = master.master_path
    master.master_path = new.master_path
    master.hash_value = new.hash_value
    master.file_size = new.file_size
    master.file_count = len(present)
    master.creation_date = new.creation_date
    master.cloud_url = None          # the cloud copy, if any, is of the old pixels
    master.quality_score = None
    # The record keeps its identity: the new file and its sources take this master's ID.
    if master.galuid and new.galuid:
        lineage.rename_result(new.galuid, master.galuid)
        if galuid.stamp(master.master_path, master.galuid):
            master.hash_value, master.file_size = _file_stamp(master.master_path)
    else:
        master.galuid = new.galuid
    master.is_validated = False
    master.validation_date = None
    try:
        _reapply_corrections(master)
        master.hash_value, master.file_size = _file_stamp(master.master_path)
    except MasterActionError:
        logger.warning("Could not rewrite the header of the recreated master %s", master.master_id, exc_info=True)
    with Masters._meta.database.atomic():
        new.delete_instance()
        master.save()
        for name in _SESSION_FIELDS:
            field = getattr(fitsSession, name)
            fitsSession.update({field: master.master_id}).where(field == old_path).execute()
        # Any other record of the same file now describes the new pixels too.
        Masters.update(hash_value=master.hash_value, file_size=master.file_size).where(
            (Masters.master_path == master.master_path) & (Masters.id != master.id)).execute()

    if (os.path.normcase(os.path.abspath(old_path)) != os.path.normcase(os.path.abspath(master.master_path))
            and os.path.exists(old_path) and not _other_records_use(old_path, master)):
        try:
            os.remove(old_path)
        except OSError:
            logger.warning("Could not remove the replaced master file %s", old_path, exc_info=True)
    logger.info("Recreated %s master %s from %d frames", master.master_type, master.master_id, len(present))
    return master


def delete_master(master_id: int) -> None:
    """Delete the master's file and catalog record, and clear the sessions' references to it. The
    source frames are not touched. A file another record also describes is kept."""
    master = Masters.get_by_id(master_id)
    path = master.master_path
    if path and os.path.exists(path) and not _other_records_use(path, master):
        try:
            os.remove(path)
        except OSError as exc:
            raise MasterActionError(f"The file could not be deleted, so nothing was changed:\n{exc}") from exc
    refs = [r for r in (master.master_id, path) if r]
    with Masters._meta.database.atomic():
        for name in _SESSION_FIELDS:
            field = getattr(fitsSession, name)
            fitsSession.update({field: None}).where(field.in_(refs)).execute()
        master.delete_instance()
    logger.info("Deleted master %s (%s)", master.master_id, path)
