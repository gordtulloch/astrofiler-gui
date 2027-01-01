import logging
import os
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QMainWindow,
    QMessageBox,
    QStackedWidget,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..paths import resource_path

logger = logging.getLogger(__name__)

# Global version variable
VERSION = __version__

def load_stylesheet(filename):
    """Load stylesheet from a file"""
    try:
        with open(filename, 'r', encoding='utf-8') as file:
            logger.debug(f"Successfully loaded stylesheet: {filename}")
            return file.read()
    except FileNotFoundError:
        logger.warning(f"Stylesheet file '{filename}' not found. Using fallback styles.")
        return ""
    except Exception as e:
        logger.error(f"Error loading stylesheet '{filename}': {e}")
        return ""

def get_dark_stylesheet():
    """Return a dark theme stylesheet for the application"""
    return load_stylesheet(str(resource_path("css", "dark.css")))

def get_light_stylesheet():
    """Return a light theme stylesheet for the application"""
    return load_stylesheet(str(resource_path("css", "light.css")))

def detect_system_theme():
    """Detect if the system is using dark theme"""
    try:
        if os.name == 'nt':  # Windows
            import winreg  # Import only when on Windows
            registry = winreg.ConnectRegistry(None, winreg.HKEY_CURRENT_USER)
            key = winreg.OpenKey(registry, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return value == 0  # 0 means dark theme, 1 means light theme
        else:
            # For other systems, default to light theme
            return False
    except:
        return False

class AstroFilerGUI(QMainWindow):
    """Main GUI class that encapsulates the entire AstroFiler application interface"""
    
    def __init__(self, status_callback: Callable[[str], None] | None = None):
        super().__init__()
        self._status_callback = status_callback
        self.current_theme = "Dark"
        self.init_ui()
        self.apply_initial_theme()
        self._schedule_registration_ping()
        self._schedule_update_check()

    def _status(self, message: str) -> None:
        if callable(self._status_callback):
            try:
                self._status_callback(message)
            except Exception:
                # Status updates must never break startup
                pass

    def _schedule_registration_ping(self) -> None:
        """Ping the registration server on startup (non-blocking)."""
        try:
            from astrofiler.services.registration import start_startup_ping

            # Defer until the event loop is spinning.
            QTimer.singleShot(0, lambda: start_startup_ping(status_callback=self._status))
        except Exception:
            # Never break startup
            pass

    def _schedule_update_check(self) -> None:
        """Check GitHub Releases for a newer version (non-blocking)."""
        try:
            from astrofiler.services.update_checker import schedule_update_prompt

            QTimer.singleShot(0, lambda: schedule_update_prompt(self, current_version=VERSION))
        except Exception:
            # Never break startup
            pass
    
    def init_ui(self):
        """Initialize the user interface"""
        # Set window properties
        self.setWindowTitle("AstroFiler - Astronomy File Management Tool " + VERSION)
        self.resize(1200, 800)
        
        # Center the window on the screen
        self.center_on_screen()
        
        # Create central widget with stacked layout
        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        
        # Create main layout
        main_layout = QVBoxLayout(central_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        
        # Create stacked widget to hold the different views
        self.stacked_widget = QStackedWidget()
        main_layout.addWidget(self.stacked_widget)
        
        # Create the different view widgets
        self._status("Loading Images view...")
        from .images_widget import ImagesWidget
        self.images_widget = ImagesWidget()

        self._status("Loading Sessions view...")
        from .sessions_widget import SessionsWidget
        self.sessions_widget = SessionsWidget()

        self._status("Loading Merge view...")
        from .merge_widget import MergeWidget
        self.merge_widget = MergeWidget()

        self._status("Loading Statistics view...")
        from .stats_widget import StatsWidget
        self.stats_widget = StatsWidget()

        self._status("Loading Configuration view...")
        from .config_widget import ConfigWidget
        self.config_widget = ConfigWidget()

        self._status("Loading Duplicates view...")
        from .duplicates_widget import DuplicatesWidget
        self.duplicates_widget = DuplicatesWidget()

        self._status("Loading Log view...")
        from .log_widget import LogWidget
        self.log_widget = LogWidget()

        self._status("Loading About view...")
        from .about_widget import AboutWidget
        self.about_widget = AboutWidget(version=VERSION)
        
        self._status("Loading Calibration view...")
        from .calibration_widget import CalibrationWidget
        self.calibration_widget = CalibrationWidget()

        self._status("Loading Masters view...")
        from .masters_widget import MastersWidget
        self.masters_widget = MastersWidget()

        self._status("Loading Mappings view...")
        from .mappings_dialog import MappingsWidget
        self.mappings_widget = MappingsWidget()

        self._status("Loading Cloud Sync view...")
        from .cloud_sync_dialog import CloudSyncWidget
        self.cloud_widget = CloudSyncWidget()

        self._status("Loading Processing view...")
        from .processing_page import ProcessingSettingsPage
        self.processing_widget = ProcessingSettingsPage()

        # Set up widget connections for refreshing
        self.images_widget.sessions_widget = self.sessions_widget
        self.masters_widget.masters_changed.connect(self.sessions_widget.load_sessions_data)
        self.mappings_widget.mappings_applied.connect(self.images_widget.load_fits_data)
        self.cloud_widget.configure_requested.connect(lambda: self.switch_view(self.config_widget))
        # Allow merge widget to refresh images view after operations
        if hasattr(self.merge_widget, 'set_images_widget'):
            self.merge_widget.set_images_widget(self.images_widget)
        
        # Add views to stacked widget
        self.stacked_widget.addWidget(self.images_widget)      # Index 0 - Default view
        self.stacked_widget.addWidget(self.sessions_widget)    # Index 1
        self.stacked_widget.addWidget(self.merge_widget)       # Index 2
        self.stacked_widget.addWidget(self.stats_widget)       # Index 3
        self.stacked_widget.addWidget(self.duplicates_widget)  # Index 4
        self.stacked_widget.addWidget(self.log_widget)         # Index 5
        self.stacked_widget.addWidget(self.config_widget)      # Index 6
        self.stacked_widget.addWidget(self.about_widget)       # Index 7
        for page in (self.calibration_widget, self.masters_widget, self.mappings_widget,
                     self.cloud_widget, self.processing_widget):
            self.stacked_widget.addWidget(page)
        
        # Set default view to Images
        self.stacked_widget.setCurrentIndex(0)
        
        # Create menu bar
        self.create_menu_bar()
        
        # Create status bar
        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.status_bar.showMessage("Ready - Images View")

    def create_menu_bar(self):
        """Create the menu bar with pulldown menus"""
        menubar = self.menuBar()
        
        # File Menu
        file_menu = menubar.addMenu('&File')
        file_menu.addAction('E&xit', self.close, 'Ctrl+Q')
        
        # View Menu (main navigation)
        view_menu = menubar.addMenu('&View')
        
        # Images view (default)
        images_action = view_menu.addAction('&Images')
        images_action.setShortcut('Ctrl+1')
        images_action.triggered.connect(lambda: self.switch_view(0))
        
        # Sessions view
        sessions_action = view_menu.addAction('&Sessions')
        sessions_action.setShortcut('Ctrl+2')
        sessions_action.triggered.connect(lambda: self.switch_view(1))
        
        calibration_action = view_menu.addAction('Cali&bration')
        calibration_action.setShortcut('Ctrl+7')
        calibration_action.triggered.connect(lambda: self.switch_view(self.calibration_widget))

        masters_action = view_menu.addAction('M&asters')
        masters_action.setShortcut('Ctrl+8')
        masters_action.triggered.connect(lambda: self.switch_view(self.masters_widget))

        # Statistics view
        stats_action = view_menu.addAction('&Statistics')
        stats_action.setShortcut('Ctrl+4')
        stats_action.triggered.connect(lambda: self.switch_view(3))
        
        # Log view
        log_action = view_menu.addAction('&Log')
        log_action.setShortcut('Ctrl+6')
        log_action.triggered.connect(lambda: self.switch_view(5))
        
        view_menu.addSeparator()
        
        # Refresh action
        refresh_action = view_menu.addAction('&Refresh Current View')
        refresh_action.setShortcut('F5')
        refresh_action.setShortcutContext(Qt.ApplicationShortcut)
        refresh_action.triggered.connect(self.refresh_current_view)
        
        # Tools Menu
        tools_menu = menubar.addMenu('&Tools')
        
        # Field Mappings
        mappings_action = tools_menu.addAction('Field &Mappings...')
        mappings_action.setShortcut('Ctrl+M')
        mappings_action.triggered.connect(self.open_mappings_dialog)
        
        tools_menu.addSeparator()
        
        # Cloud Sync
        cloud_sync_action = tools_menu.addAction('&Cloud Sync...')
        cloud_sync_action.triggered.connect(self.open_cloud_sync_dialog)
        
        tools_menu.addSeparator()
        
        # Merge view
        merge_action = tools_menu.addAction('&Merge Objects...')
        merge_action.setShortcut('Ctrl+3')
        merge_action.triggered.connect(lambda: self.switch_view(2))
        
        # Duplicates view
        duplicates_action = tools_menu.addAction('&Duplicates...')
        duplicates_action.setShortcut('Ctrl+5')
        duplicates_action.triggered.connect(lambda: self.switch_view(4))
        
        tools_menu.addSeparator()
        
        # Configuration
        config_action = tools_menu.addAction('&Configuration...')
        config_action.setShortcut('Ctrl+,')
        config_action.triggered.connect(lambda: self.switch_view(6))

        processing_action = tools_menu.addAction('&Processing Settings...')
        processing_action.triggered.connect(lambda: self.switch_view(self.processing_widget))
        
        # Help Menu
        help_menu = menubar.addMenu('&Help')

        # Check for updates
        check_updates_action = help_menu.addAction('Check for &Updates...')
        check_updates_action.triggered.connect(self.check_for_updates)
        help_menu.addSeparator()
        
        # Wiki action
        wiki_action = help_menu.addAction('&Wiki (Online Help)')
        wiki_action.triggered.connect(self.open_wiki)
        
        help_menu.addSeparator()
        
        about_action = help_menu.addAction('&About AstroFiler')
        about_action.triggered.connect(lambda: self.switch_view(7))

    _PAYPAL_URL = ("https://www.paypal.com/donate/?business=gord.tulloch%40gmail.com"
                   "&amp;no_recurring=0&amp;item_name=Support+Starseekers.ca&amp;currency_code=USD")

    def closeEvent(self, event):
        """Show the "Support Us" dialog on exit (once per version unless dismissed)."""
        try:
            self._show_support_dialog()
        except Exception:
            logger.exception("Support Us dialog failed")   # never block quitting
        super().closeEvent(event)

    def _show_support_dialog(self) -> None:
        """Farewell dialog with a "Do not show this again" box under the logo.

        The choice is remembered for the running version only, so a new release
        shows the dialog again.
        """
        from pathlib import Path
        from PySide6.QtCore import QSettings
        from PySide6.QtGui import QColor, QPalette, QPixmap
        from PySide6.QtWidgets import QCheckBox, QGridLayout, QLabel, QSpacerItem

        settings = QSettings()
        if str(settings.value("ui/hide_support_dialog_version", "")) == VERSION:
            return
        if getattr(self, "_support_dialog_shown", False):
            return
        self._support_dialog_shown = True

        accent = "#4a9eff"
        box = QMessageBox(self)
        pal = box.palette()
        pal.setColor(QPalette.Link, QColor(accent))
        pal.setColor(QPalette.LinkVisited, QColor(accent))
        box.setPalette(pal)
        box.setWindowTitle("Support Us")
        box.setTextFormat(Qt.RichText)
        size = (box.font().pointSizeF() if box.font().pointSizeF() > 0 else 10.0) + 4
        box.setText(
            f"<div style='font-size:{size:g}pt'>"
            f"<p>This is a <a href='https://starseekers.ca' style='color:{accent}'>Starseekers.ca</a> "
            "project, providing free open-source software to the amateur astronomer.</p>"
            "<p>We hope you have enjoyed using this software. If you have found it useful, "
            "please consider supporting us through our Patreon page at "
            f"<a href='https://www.patreon.com/starseekersca' style='color:{accent}'>"
            "https://www.patreon.com/starseekersca</a>.</p>"
            "<p>One-time contributions can also be made via "
            f"<a href='{self._PAYPAL_URL}' style='color:{accent}'>Paypal</a>.</p>"
            "<p>This application is a labour of love but it costs real money to maintain the "
            "website, developer licenses, and test equipment. Please support us so we can "
            "continue developing new software!</p></div>"
        )
        logo = Path(__file__).resolve().parents[3] / "images" / "starseekers.png"
        pixmap = QPixmap(str(logo))
        if not pixmap.isNull():
            box.setIconPixmap(pixmap.scaledToWidth(320, Qt.SmoothTransformation))

        dont_show = QCheckBox("Do not show this again")
        box.setCheckBox(dont_show)
        grid = box.layout()
        if isinstance(grid, QGridLayout):
            grid.removeWidget(dont_show)                      # under the logo, not the text
            grid.addWidget(dont_show, 2, 0, Qt.AlignHCenter)
            grid.setHorizontalSpacing(60)                     # wide gutter between logo and text
            text = box.findChild(QLabel, "qt_msgbox_label")
            if text is not None:                              # centre vertically against the logo
                grid.removeWidget(text)
                grid.addWidget(text, 0, 1, 2, 1, Qt.AlignVCenter | Qt.AlignLeft)
            grid.addItem(QSpacerItem(int(box.sizeHint().width() * 0.9375), 0),
                         grid.rowCount(), 0, 1, grid.columnCount())
        box.exec()
        if dont_show.isChecked():
            settings.setValue("ui/hide_support_dialog_version", VERSION)

    def check_for_updates(self):
        """Manually trigger a GitHub update check."""
        try:
            from astrofiler.services.update_checker import schedule_update_prompt

            schedule_update_prompt(
                self,
                current_version=VERSION,
                force=True,
                show_if_up_to_date=True,
                show_if_check_failed=True,
            )
        except Exception:
            pass

    def switch_view(self, view):
        """Switch to a view, given by its index in the stack or its widget"""
        if isinstance(view, int):
            view = self.stacked_widget.widget(view)
        self.stacked_widget.setCurrentWidget(view)
        name = {
            self.images_widget: 'Images', self.sessions_widget: 'Sessions', self.merge_widget: 'Merge',
            self.stats_widget: 'Statistics', self.duplicates_widget: 'Duplicates', self.log_widget: 'Log',
            self.config_widget: 'Configuration', self.about_widget: 'About', self.calibration_widget: 'Calibration',
            self.masters_widget: 'Masters', self.mappings_widget: 'Mappings', self.cloud_widget: 'Cloud Sync',
            self.processing_widget: 'Processing Settings',
        }[view]
        self.status_bar.showMessage(f"Current View: {name}")
        self.setWindowTitle(f"AstroFiler - {name}")

    def refresh_current_view(self):
        """Refresh the currently active view"""
        current = self.stacked_widget.currentWidget()
        for method in ('load_fits_data', 'load_sessions_data', 'load_stats_data', 'refresh_duplicates',
                       'load_log_content', 'refresh'):
            if hasattr(current, method):
                getattr(current, method)()
                return

    def refresh_stats(self):
        """Refresh statistics by forcing a cache refresh"""
        if hasattr(self.stats_widget, 'force_refresh_stats'):
            self.stats_widget.force_refresh_stats()

    def open_download_dialog(self):
        """Open the telescope download dialog"""
        try:
            from .download_dialog import SmartTelescopeDownloadDialog
            dialog = SmartTelescopeDownloadDialog(self)
            result = dialog.exec()
            
            # If dialog was accepted (files were downloaded), refresh the UI
            if result == QDialog.Accepted:
                logger.info("Download completed, refreshing UI components...")
                
                # Refresh the images widget if it has a refresh method
                if hasattr(self.images_widget, 'load_fits_data'):
                    self.images_widget.load_fits_data()
                
                # Auto-regenerate sessions after new files are imported
                if hasattr(self, 'sessions_widget') and hasattr(self.sessions_widget, 'auto_regenerate_sessions'):
                    logger.info("Auto-regenerating sessions after download...")
                    self.sessions_widget.auto_regenerate_sessions()
                elif hasattr(self, 'sessions_widget') and hasattr(self.sessions_widget, 'load_sessions_data'):
                    self.sessions_widget.load_sessions_data()
                
                # Refresh the stats widget if it exists
                if hasattr(self, 'stats_widget') and hasattr(self.stats_widget, 'force_refresh_stats'):
                    self.stats_widget.force_refresh_stats()
                
                logger.info("UI refresh completed after download")
                
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Could not open download dialog: {e}")

    def open_mappings_dialog(self):
        """Show the field mappings view"""
        self.switch_view(self.mappings_widget)

    def open_cloud_sync_dialog(self):
        """Show the Cloud Sync view"""
        self.switch_view(self.cloud_widget)

    def open_wiki(self):
        """Open the AstroFiler Wiki in the default web browser"""
        try:
            wiki_url = "https://github.com/gordtulloch/astrofiler-gui/wiki"
            logger.info(f"Opening AstroFiler Wiki: {wiki_url}")
            
            if not QDesktopServices.openUrl(QUrl(wiki_url)):
                QMessageBox.warning(self, "Error", 
                                    "Could not open the wiki in your default browser. "
                                    f"Please manually navigate to: {wiki_url}")
            else:
                logger.info("Successfully opened wiki in browser")
        except Exception as e:
            logger.error(f"Error opening wiki: {e}")
            QMessageBox.warning(self, "Error", f"Could not open wiki: {e}")

    def load_repo(self):
        """Load repository via Images widget"""
        try:
            if hasattr(self.images_widget, 'load_repo'):
                self.images_widget.load_repo()
            else:
                QMessageBox.information(self, "Info", "Load repository function will be implemented in the images widget.")
        except Exception as e:
            logger.error(f"Error in load_repo: {e}")
            QMessageBox.warning(self, "Error", f"Could not load repository: {e}")

    def sync_repo(self):
        """Sync repository via Images widget"""
        try:
            if hasattr(self.images_widget, 'sync_repo'):
                self.images_widget.sync_repo()
            else:
                QMessageBox.information(self, "Info", "Sync repository function will be implemented in the images widget.")
        except Exception as e:
            logger.error(f"Error in sync_repo: {e}")
            QMessageBox.warning(self, "Error", f"Could not sync repository: {e}")

    def download_repo(self):
        """Download repository via Images widget - REMOVED"""
        # Method kept for compatibility but functionality removed

    def clear_repo(self):
        """Clear repository via Images widget"""
        try:
            if hasattr(self.images_widget, 'clear_files'):
                self.images_widget.clear_files()
            else:
                QMessageBox.information(self, "Info", "Clear repository function will be implemented in the images widget.")
        except Exception as e:
            logger.error(f"Error in clear_repo: {e}")
            QMessageBox.warning(self, "Error", f"Could not clear repository: {e}")

    def invalidate_stats_cache(self):
        """Helper method to invalidate stats cache from any widget"""
        if hasattr(self, 'stats_widget'):
            self.stats_widget.invalidate_stats_cache()
    
    def center_on_screen(self):
        """Center the main window on the screen"""
        screen = QApplication.primaryScreen().geometry()
        window_geometry = self.frameGeometry()
        center_point = screen.center()
        window_geometry.moveCenter(center_point)
        self.move(window_geometry.topLeft())
    
    def apply_initial_theme(self):
        """Apply the saved theme (dark unless chosen otherwise)"""
        self.current_theme = self.config_widget.theme.currentText()
        self.config_widget.on_theme_changed(self.current_theme)

    def showEvent(self, event):
        """Handle show events"""
        super().showEvent(event)
