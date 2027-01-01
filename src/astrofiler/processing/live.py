# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""The live stack as the processing service hands it out: the same running mean, with the frames aligned by Siril
when it is in use and by :mod:`astrofiler.livestack` when it is not (IMG-160).

The engine is chosen at a stack's first frame and kept to its last. A crashed Siril is restarted and the frame tried
again, the stack being held here; one that will not restart ends the stack, and a new one starts internally.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import numpy as np
from astrofiler.livestack import LiveStacker

from astrofiler.processing.siril.process import SirilCommandError, SirilError

if TYPE_CHECKING:
    from astrofiler.processing.service import ProcessingService

logger = logging.getLogger(__name__)

SIRIL = "siril"
#: A reference no frame can be aligned to is given up after this many failures, if nothing has joined it.
BAD_REFERENCE_AFTER = 3


class ServiceLiveStacker(LiveStacker):
    def __init__(self, service: ProcessingService) -> None:
        super().__init__()
        self._service = service
        self._aligner: Any = None
        self._misses = 0

    def reset(self) -> None:
        self.close()
        self.__init__(self._service)

    def close(self) -> None:
        if self._aligner is not None:
            self._aligner.close()

    @property
    def engine_cards(self) -> dict[str, str]:
        if self._aligner is None:
            return super().engine_cards
        return {"processing_engine": "Siril", "processing_version": self._aligner.version}

    async def add_async(self, frame: np.ndarray | None, exposure_s: float = 0.0) -> bool:
        first = self.reference is None
        if first and frame is not None:
            self._aligner = self._service.live_aligner()
        if first or self._aligner is None:
            return await super().add_async(frame, exposure_s)
        handled = self._take_without_registering(frame, exposure_s)
        if handled is not None:
            return handled
        frame = np.asarray(frame, dtype=np.float32)
        for first_try in (True, False):
            try:
                registered, valid = await asyncio.to_thread(self._aligner.align, self.reference, frame)
            except SirilCommandError as e:
                return self._missed(frame, exposure_s, str(e))
            except SirilError as e:                 # crashed, or would not start
                logger.warning("Siril stopped during the live stack: %s", e)
                if first_try and await asyncio.to_thread(self._aligner.restart):
                    logger.info("Siril restarted; the live stack carries on")
                    continue
                return await self._go_internal(frame, exposure_s, str(e))
            self._misses = 0
            self._accumulate(registered, valid, SIRIL, exposure_s)
            return True
        return False  # pragma: no cover

    def _missed(self, frame: np.ndarray, exposure_s: float, reason: str) -> bool:
        self.rejected += 1
        self._misses += 1
        logger.warning("Live stack: a frame was not stacked. %s", reason)
        if self.frames == 1 and self._misses >= BAD_REFERENCE_AFTER:
            # The first frame is the likelier culprit (cloud, a bumped mount): start again from this one.
            rejected, skipped = self.rejected, self.skipped
            self._start_again(frame, exposure_s)
            self.rejected, self.skipped = rejected - 1, skipped
            self.note = "The stack was restarted, as nothing would align to its first frame"
            return True
        return False

    def _start_again(self, frame: np.ndarray, exposure_s: float) -> None:
        aligner = self._aligner
        LiveStacker.__init__(self)
        self._aligner, self._misses = aligner, 0
        self._take_without_registering(frame, exposure_s)

    async def _go_internal(self, frame: np.ndarray, exposure_s: float, reason: str) -> bool:
        self._service.live_failed(reason)
        self.close()
        skipped, rejected = self.skipped, self.rejected
        LiveStacker.__init__(self)
        self._aligner, self._misses = None, 0
        self.skipped, self.rejected = skipped, rejected
        self.note = "Siril stopped working, so the stack was restarted with the built-in engine"
        self._take_without_registering(frame, exposure_s)
        return True
