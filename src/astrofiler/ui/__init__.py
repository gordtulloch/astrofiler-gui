"""
UI package for AstroFiler application.

This package contains all user interface components organized as separate modules
for better maintainability and modularity.
"""

# Import main GUI class for easy access
# Import dialog classes that might be used by other modules
from .download_dialog import SmartTelescopeDownloadDialog
from .main_window import AstroFilerGUI
from .mappings_dialog import MappingsDialog

__all__ = [
    'AstroFilerGUI',
    'MappingsDialog',
    'SmartTelescopeDownloadDialog'
]
