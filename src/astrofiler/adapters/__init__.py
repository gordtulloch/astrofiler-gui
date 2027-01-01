# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""astrofiler.adapters package."""

from astrofiler.adapters.base import ManagerSourceAdapter, RemoteSourceAdapter
from astrofiler.adapters.ftp import SmartTelescopeFtpAdapter
from astrofiler.adapters.sftp import SftpImageRetriever, SftpSession
from astrofiler.adapters.smb import SmartTelescopeSmbAdapter

__all__ = ["ManagerSourceAdapter", "RemoteSourceAdapter", "SftpImageRetriever", "SftpSession", "SmartTelescopeFtpAdapter", "SmartTelescopeSmbAdapter"]
