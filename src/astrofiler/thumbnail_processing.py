# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Thumbnail processors a plugin can offer, and the background queue that runs them (PLUG-270).

The library writes its plain thumbnail first, as always. If a processor is ready, a larger copy of the
picture is queued here; the processed result later replaces the PNG. Nothing here touches Qt: the status
bar polls :func:`status` and :func:`take_finished`.

A processor is any object with:

``label``
    what it is doing, shown while it works (e.g. "Denoising thumbnails");
``oversample``
    how many times the thumbnail size the picture it is given should be;
``ready()``
    whether it can work now (files downloaded, switched on);
``process(image, report)``
    takes a uint8 ``(h, w)`` or ``(h, w, 3)`` array, returns one of the same shape or ``None`` to leave the
    thumbnail alone. It calls ``report(fraction)`` as it goes, which raises :class:`Cancelled` if the user
    stopped the work.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


class Cancelled(Exception):
    """The user stopped the queue."""


@dataclass(frozen=True)
class Status:
    busy: bool = False
    label: str = ""
    name: str = ""           # what the current job is a picture of
    number: int = 0          # 1-based position of the current job in this batch
    total: int = 0
    fraction: float = 0.0    # progress through the current job
    error: str = ""          # why the last failed job failed, until the next batch starts


@dataclass
class _Job:
    path: str
    name: str
    image: Any
    size: tuple[int, int]
    processor: Any
    owner: str
    generation: int


_lock = threading.RLock()
_processors: dict[str, tuple[Any, Callable[[], bool] | None]] = {}
_queue: deque[_Job] = deque()
_generations: dict[str, int] = {}
_finished: list[str] = []
_worker: threading.Thread | None = None
_current: _Job | None = None
_cancel = threading.Event()
_done = 0
_fraction = 0.0
_error = ""


def register(processor: Any, *, owner: str = "", is_active: Callable[[], bool] | None = None) -> bool:
    """Offer *processor*. ``False`` (with a logged reason) if it is missing part of the interface."""
    missing = [n for n in ("label", "oversample", "ready", "process") if not hasattr(processor, n)]
    if missing:
        logger.error("Plugin %r: thumbnail processor rejected, it has no %s", owner or "unnamed", ", ".join(missing))
        return False
    with _lock:
        _processors[owner] = (processor, is_active)
    return True


def unregister_owner(owner: str) -> None:
    with _lock:
        found = _processors.pop(owner, None)
        if found is None:
            return
        for job in [j for j in _queue if j.owner == owner]:
            _queue.remove(job)
        if _current is not None and _current.owner == owner:
            _cancel.set()


def active() -> tuple[str, Any] | None:
    """``(owner, processor)`` of the first processor that is enabled and ready, or ``None``."""
    with _lock:
        offered = list(_processors.items())
    for owner, (processor, is_active) in offered:
        try:
            if (is_active is None or is_active()) and processor.ready():
                return owner, processor
        except Exception:
            logger.exception("Thumbnail processor of %r could not say whether it is ready", owner)
    return None


def _key(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def supersede(path: str) -> None:
    """*path* is about to be rewritten: any work pending or running on its old picture is dropped."""
    with _lock:
        key = _key(path)
        _generations[key] = _generations.get(key, 0) + 1
        for job in [j for j in _queue if _key(j.path) == key]:
            _queue.remove(job)


def submit(path: str, name: str, image: Any, size: tuple[int, int], owner: str, processor: Any) -> None:
    """Queue *image* to be processed and written over the PNG at *path*, shrunk to *size* ``(width, height)``."""
    global _worker, _done, _error
    with _lock:
        if _current is None and not _queue:
            _done, _error = 0, ""
            _cancel.clear()
        _queue.append(_Job(path, name, image, size, processor, owner, _generations.get(_key(path), 0)))
        if _worker is None:
            _worker = threading.Thread(target=_run, name="thumbnail-processing", daemon=True)
            _worker.start()


def cancel() -> None:
    """Stop the current job and drop the queued ones. Their plain thumbnails stay."""
    with _lock:
        _queue.clear()
        if _current is not None:
            _cancel.set()


def status() -> Status:
    with _lock:
        job = _current or (_queue[0] if _queue else None)
        if job is None:
            return Status(error=_error)
        return Status(busy=True, label=str(job.processor.label), name=job.name, number=_done + 1,
                      total=_done + len(_queue) + (1 if _current is not None else 0),
                      fraction=_fraction, error=_error)


def take_finished() -> list[str]:
    """The thumbnails replaced since the last call, for the UI to redraw."""
    with _lock:
        found = list(_finished)
        _finished.clear()
    return found


def _report(fraction: float) -> None:
    global _fraction
    if _cancel.is_set():
        raise Cancelled
    _fraction = min(1.0, max(0.0, float(fraction)))


def _run() -> None:
    global _worker, _current, _done, _fraction, _error
    while True:
        with _lock:
            if not _queue:
                _worker = None
                return
            job = _current = _queue.popleft()
            _fraction = 0.0
            _cancel.clear()
        try:
            _process(job)
        except Cancelled:
            logger.info("Thumbnail processing of %s cancelled", job.name)
        except Exception as e:
            logger.exception("Could not process the thumbnail of %s", job.name)
            with _lock:
                _error = f"{job.name}: {e}"
        finally:
            with _lock:
                _current = None
                _done += 1


def _process(job: _Job) -> None:
    from PIL import Image

    result = job.processor.process(job.image, _report)
    if result is None:
        return
    picture = Image.fromarray(result).resize(job.size, Image.Resampling.LANCZOS)
    part = f"{job.path}.part"
    picture.save(part, format="PNG")
    with _lock:
        if _cancel.is_set() or _generations.get(_key(job.path), 0) != job.generation:
            os.remove(part)         # rewritten (or stopped) while we worked: the newer picture wins
            return
        os.replace(part, job.path)
        _finished.append(job.path)
