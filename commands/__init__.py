# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""commands package."""

import os as _os
import sys as _sys

# Run from a checkout with `python -m commands.X`, the repository root comes first on the path and
# its astrofiler.py launcher would be imported instead of the package in src/.
_src = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "src")
if _os.path.isdir(_src) and _sys.path[:1] != [_src]:
    _sys.path.insert(0, _src)
