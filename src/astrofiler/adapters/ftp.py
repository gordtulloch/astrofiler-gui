# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""FTP smart telescope adapter (DWARF) (LIB-110)."""

from __future__ import annotations

import asyncio

from astrofiler.adapters.base import ManagerSourceAdapter


class SmartTelescopeFtpAdapter(ManagerSourceAdapter):
    """Browse and download FITS files from a DWARF over FTP."""

    telescope_type = "DWARF 3"

    def __init__(self, host: str = "", user: str = "", password: str = "") -> None:  # nosec B107 -- empty means 'ask/none', not a credential
        super().__init__(host, user or None, password or None)

    async def browse(self, host: str = "", path: str = "/") -> list[str]:
        """Return the remote FITS file paths (*path* is the manager's per-model start folder now)."""
        return await asyncio.to_thread(self._browse_sync, self.telescope_type, host or self.host)
