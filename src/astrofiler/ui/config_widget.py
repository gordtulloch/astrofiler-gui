# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
import logging
import os

from astrofiler import features
from astrofiler.ui import fonts
from astrofiler.ui._autosave import install_autosave
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from astrofiler.config import (
    get_sftp_password,
    set_sftp_password,
)
from astrofiler.config import (
    load_config as load_library_config,
)
from astrofiler.config import (
    save_config as save_library_config,
)

logger = logging.getLogger(__name__)

def _is_on(value) -> bool:
    """True for the usual ini spellings of "yes" (true / 1 / yes / on, any case)."""
    return str(value).strip().lower() in ('true', '1', 'yes', 'on')


class ConfigWidget(QWidget):
    def __init__(self):
        super().__init__()
        self._loading = True
        self._loaded_sftp_password = ""
        self.init_ui()
        self.load_settings()  # Load settings after UI is initialized

    def showEvent(self, event):
        """Handle show events to reload settings when widget becomes visible"""
        super().showEvent(event)
        logger.debug("Config widget shown - reloading settings from INI file")
        self.load_settings()

    def init_ui(self):
        layout = QVBoxLayout(self)

        # Create tab widget
        self.tab_widget = QTabWidget()

        # Create individual tabs
        self.create_general_tab()
        self.create_cloud_sync_tab()
        self.create_calibration_tab()
        self.create_processing_tab()
        self.create_smart_telescopes_tab()

        button_layout = QHBoxLayout()
        button_layout.addStretch(1)
        self.reset_button = QPushButton("Reset to Defaults")
        button_layout.addWidget(self.reset_button)

        layout.addWidget(self.tab_widget)
        layout.addLayout(button_layout)

        # Every change is saved as it is made. The first four signals are user-initiated ones, so
        # loading the settings into the form saves nothing.
        self.reset_button.clicked.connect(self.on_reset_clicked)
        self._autosave = install_autosave(self.tab_widget, self.save_settings)
        for spin in self.tab_widget.findChildren(QSpinBox):
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._spin_changed)

    def _spin_changed(self, _value):
        """An arrow click on a number box, which finishes no edit until focus leaves."""
        if not self._loading:
            self._autosave.trigger()

    def on_reset_clicked(self):
        """Put every setting back to its default and save, after confirming."""
        answer = QMessageBox.question(
            self, "Reset to Defaults",
            "Reset every Library setting to its default? The source and repository folders, cloud and "
            "telescope settings and the saved SFTP password will be cleared.")
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._loading = True
        try:
            self.reset_settings()
        finally:
            self._loading = False
        self._autosave.resync()
        self.save_settings()

    def create_general_tab(self):
        """Create the General tab with General Settings, External Tools, and Suppress Warnings."""
        general_tab = QWidget()
        layout = QVBoxLayout(general_tab)

        # General settings group
        general_group = QGroupBox("General Settings")
        general_layout = QFormLayout(general_group)

        # Source Path with directory picker
        source_path_layout = QHBoxLayout()
        self.source_path = QLineEdit()
        self.source_path_button = QPushButton("Browse...")
        self.source_path_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.source_path_button.clicked.connect(self.browse_source_path)
        source_path_layout.addWidget(self.source_path)
        source_path_layout.addWidget(self.source_path_button)

        # Repository Path with directory picker
        repo_path_layout = QHBoxLayout()
        self.repo_path = QLineEdit()
        self.repo_path_button = QPushButton("Browse...")
        self.repo_path_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.repo_path_button.clicked.connect(self.browse_repo_path)
        repo_path_layout.addWidget(self.repo_path)
        repo_path_layout.addWidget(self.repo_path_button)

        # Temporary Files Path with directory picker
        temp_path_layout = QHBoxLayout()
        self.temp_path = QLineEdit()
        self.temp_path.setPlaceholderText("Leave empty to use system default temp folder")
        self.temp_path_button = QPushButton("Browse...")
        self.temp_path_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.temp_path_button.clicked.connect(self.browse_temp_path)
        temp_path_layout.addWidget(self.temp_path)
        temp_path_layout.addWidget(self.temp_path_button)

        # Refresh on Startup (default checked)
        self.refresh_on_startup = QCheckBox()
        self.refresh_on_startup.setChecked(True)

        # Save modified headers (default unchecked)
        self.save_modified_headers = QCheckBox()
        self.save_modified_headers.setChecked(False)
        self.save_modified_headers.setToolTip("When enabled, AstroFiler will save any header modifications back to the FITS files")

        self.theme = QComboBox()
        self.theme.addItems(["Light", "Dark", "Auto"])
        self.theme.setCurrentText("Dark")
        self.theme.currentTextChanged.connect(self.on_theme_changed)

        general_layout.addRow("Theme:", self.theme)
        general_layout.addRow("Source Path:", source_path_layout)
        general_layout.addRow("Repository Path:", repo_path_layout)
        general_layout.addRow("Temporary Files Folder:", temp_path_layout)
        general_layout.addRow("Refresh on Startup:", self.refresh_on_startup)
        general_layout.addRow("Save Modified Headers:", self.save_modified_headers)

        # FITS Compression settings group
        compression_group = QGroupBox("FITS Compression")
        compression_layout = QFormLayout(compression_group)

        # Enable FITS compression (default unchecked)
        self.compress_fits = QCheckBox()
        self.compress_fits.setChecked(False)
        self.compress_fits.setToolTip("When enabled, new FITS files will be automatically compressed using lossless compression")

        # Compression algorithm selection
        self.compression_algorithm = QComboBox()
        self.compression_algorithm.addItems(["fits_gzip2"])
        self.compression_algorithm.setCurrentText("fits_gzip2")
        self.compression_algorithm.setToolTip(
            "Compression algorithms (FITS internal only - Siril compatible):\n"
            "• fits_gzip2 = FITS GZIP level 2 (best compression for float data)\n"
            "\n"
            "External compression removed (not supported by Siril/NINA workflows)"
        )

        # Compression level (1-9, default 6)
        self.compression_level = QSpinBox()
        self.compression_level.setMinimum(1)
        self.compression_level.setMaximum(9)
        self.compression_level.setValue(6)
        self.compression_level.setToolTip("Compression level: 1=fastest, 9=best compression, 6=balanced")

        # Verify compression integrity (default checked)
        self.verify_compression = QCheckBox()
        self.verify_compression.setChecked(True)
        self.verify_compression.setToolTip("When enabled, compressed files are verified to ensure perfect data integrity")

        # Minimum file size for compression (default 1024 bytes)
        self.min_compression_size = QSpinBox()
        self.min_compression_size.setMinimum(0)
        self.min_compression_size.setMaximum(1048576)  # 1MB max
        self.min_compression_size.setValue(1024)
        self.min_compression_size.setSuffix(" bytes")
        self.min_compression_size.setToolTip("Files smaller than this size will not be compressed")

        compression_layout.addRow("Enable Compression:", self.compress_fits)
        compression_layout.addRow("Algorithm:", self.compression_algorithm)
        compression_layout.addRow("Compression Level:", self.compression_level)
        compression_layout.addRow("Verify Compression:", self.verify_compression)
        compression_layout.addRow("Minimum File Size:", self.min_compression_size)

        # External Tools settings group
        tools_group = QGroupBox("External Tools")
        tools_layout = QFormLayout(tools_group)

        # FITS Viewer Path with file picker
        fits_viewer_layout = QHBoxLayout()
        self.fits_viewer_path = QLineEdit()
        self.fits_viewer_path.setPlaceholderText("Select external FITS file viewer...")
        self.fits_viewer_button = QPushButton("Browse...")
        self.fits_viewer_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.fits_viewer_button.clicked.connect(self.browse_fits_viewer)
        fits_viewer_layout.addWidget(self.fits_viewer_path)
        fits_viewer_layout.addWidget(self.fits_viewer_button)

        tools_layout.addRow("FITS Viewer:", fits_viewer_layout)


        # Suppress Warnings settings group
        warnings_group = QGroupBox("Suppress Warnings")
        warnings_layout = QFormLayout(warnings_group)

        # Suppress delete warnings checkbox
        self.suppress_delete_warnings = QCheckBox()
        self.suppress_delete_warnings.setChecked(False)
        self.suppress_delete_warnings.setToolTip("When enabled, file deletion confirmations will be suppressed")

        warnings_layout.addRow("Suppress Delete Warnings:", self.suppress_delete_warnings)

        # Add groups to tab layout
        layout.addWidget(general_group)
        layout.addWidget(compression_group)
        layout.addWidget(tools_group)
        layout.addWidget(warnings_group)
        layout.addStretch()

        self.tab_widget.addTab(general_tab, "General")

    def create_cloud_sync_tab(self):
        """Create the Cloud Sync tab."""
        cloud_tab = QWidget()
        layout = QVBoxLayout(cloud_tab)

        # Cloud Sync settings group
        cloud_sync_group = QGroupBox("Cloud Sync")
        cloud_sync_layout = QFormLayout(cloud_sync_group)

        # Cloud Vendor selection
        self.cloud_vendor = QComboBox()
        self.cloud_vendor.addItems(["Google Cloud Storage"])
        self.cloud_vendor.setCurrentText("Google Cloud Storage")

        # Bucket URL
        self.bucket_url = QLineEdit()
        self.bucket_url.setPlaceholderText("e.g., galileo-repository")
        self.bucket_url.setText("galileo-repository")
        self.bucket_url.setToolTip(
            "Google Cloud Storage bucket name.\n\n"
            "Create a bucket in Google Cloud Console:\n"
            "1. Go to Cloud Storage → Buckets\n"
            "2. Click 'Create Bucket'\n"
            "3. Choose a globally unique name\n"
            "4. Select location and storage class\n\n"
            "Bucket names must be globally unique across all of Google Cloud."
        )

        # Auth File Path with file picker
        auth_file_layout = QHBoxLayout()
        self.auth_file_path = QLineEdit()
        self.auth_file_path.setPlaceholderText("Select authentication file...")
        self.auth_file_path.setToolTip(
            "Path to Google Cloud Service Account JSON key file.\n\n"
            "To create an auth file:\n"
            "1. Go to Google Cloud Console\n"
            "2. Create a Service Account\n"
            "3. Grant 'Storage Object Admin' role\n"
            "4. Create and download JSON key\n\n"
            "See GCS_SETUP_GUIDE.md for detailed instructions."
        )
        self.auth_file_button = QPushButton("Browse...")
        self.auth_file_button.setStyleSheet(f"QPushButton {{ font-size: {fonts.px(10)}px; }}")
        self.auth_file_button.clicked.connect(self.browse_auth_file)
        auth_file_layout.addWidget(self.auth_file_path)
        auth_file_layout.addWidget(self.auth_file_button)

        # Sync Profile selection
        self.sync_profile = QComboBox()
        self.sync_profile.addItem("Complete Sync", "complete")
        self.sync_profile.addItem("Backup Only", "backup")
        self.sync_profile.addItem("On Demand", "ondemand")
        self.sync_profile.setCurrentIndex(0)  # Default to Complete Sync
        self.sync_profile.setToolTip(
            "Complete Sync: All files kept both local and in the Cloud\n"
            "Backup Only: All files updated to the Cloud but do not download if missing\n"
            "On Demand: Download files if required"
        )

        # Auto-cleanup checkbox
        self.auto_cleanup_backed_files = QCheckBox()
        self.auto_cleanup_backed_files.setChecked(False)
        self.auto_cleanup_backed_files.setToolTip(
            "When enabled, calibration files and uncalibrated light files will be automatically deleted from local storage after they are successfully backed up to the cloud.\n\n"
            "This helps save local disk space while ensuring files are safely stored in the cloud.\n\n"
            "Only applies to:\n"
            "• Calibration files (bias, dark, flat)\n"
            "• Uncalibrated light frames\n\n"
            "Master calibration frames and processed/stacked images are never deleted."
        )

        cloud_sync_layout.addRow("Cloud Vendor:", self.cloud_vendor)
        cloud_sync_layout.addRow("Bucket URL:", self.bucket_url)
        cloud_sync_layout.addRow("Auth File:", auth_file_layout)
        cloud_sync_layout.addRow("Sync Profile:", self.sync_profile)
        cloud_sync_layout.addRow("Auto-cleanup Backed Files:", self.auto_cleanup_backed_files)

        layout.addWidget(cloud_sync_group)
        layout.addStretch()

        if features.is_enabled("cloud_sync"):
            self.tab_widget.addTab(cloud_tab, "Cloud Sync")
        else:                              # PLUG-260: kept, unshown, so loading and saving still work
            cloud_tab.setParent(self)
            cloud_tab.hide()

    def create_calibration_tab(self):
        """Create the Calibration tab with Auto-Calibration settings."""
        calibration_tab = QWidget()
        layout = QVBoxLayout(calibration_tab)

        # Auto-Calibration settings group
        auto_cal_group = QGroupBox("Auto-Calibration")
        auto_cal_layout = QFormLayout(auto_cal_group)

        # Minimum files per master
        self.min_files_per_master = QSpinBox()
        self.min_files_per_master.setMinimum(2)
        self.min_files_per_master.setMaximum(100)
        self.min_files_per_master.setValue(3)
        self.min_files_per_master.setToolTip(
            "Minimum number of calibration files required to create a master frame.\n\n"
            "Higher numbers produce better quality masters but require more files.\n"
            "Recommended: 3-10 files per master."
        )

        # Auto-calibration progress
        self.auto_calibration_progress = QCheckBox()
        self.auto_calibration_progress.setChecked(True)
        self.auto_calibration_progress.setToolTip(
            "Show progress dialogs during automatic calibration operations.\n\n"
            "When enabled, progress windows will display master creation status.\n"
            "Disable for headless or automated processing environments."
        )

        auto_cal_layout.addRow("Min Files per Master:", self.min_files_per_master)
        auto_cal_layout.addRow("Show Progress Dialogs:", self.auto_calibration_progress)

        layout.addWidget(auto_cal_group)
        layout.addStretch()

        self.tab_widget.addTab(calibration_tab, "Calibration")

    def create_processing_tab(self):
        """Create the Processing tab: what else is made when images are processed."""
        processing_tab = QWidget()
        layout = QVBoxLayout(processing_tab)

        color_group = QGroupBox("Stacked Images")
        color_layout = QFormLayout(color_group)

        self.create_full_size_jpg = QCheckBox()
        self.create_full_size_jpg.setToolTip(
            "Also save each stack and color image as a full size JPG beside its FITS file.")
        color_layout.addRow("Create full size Image JPG:", self.create_full_size_jpg)

        layout.addWidget(color_group)
        layout.addStretch()

        self.tab_widget.addTab(processing_tab, "Processing")

    def create_smart_telescopes_tab(self):
        """Create the Smart Telescopes tab."""
        smart_telescopes_tab = QWidget()
        layout = QVBoxLayout(smart_telescopes_tab)

        # Celestron Origin settings group
        celestron_group = QGroupBox("Celestron Origin Configuration")
        celestron_layout = QFormLayout(celestron_group)
        self.celestron_hostname = QLineEdit()
        self.celestron_hostname.setPlaceholderText("Telescope IP address (e.g., 192.168.1.208)")
        self.celestron_hostname.setToolTip(
            "IP address or hostname of your Celestron Origin.\n\n"
            "Download uses it to connect over FTP and fetch the raw FITS files from the\n"
            "telescope's RawData folder. Leave blank to use the Origin's hotspot address (192.168.1.208)."
        )
        celestron_layout.addRow("Hostname/IP:", self.celestron_hostname)
        layout.addWidget(celestron_group)

        # SFTP server settings group (EXT-120, LIB-170) - the host is entered in the Download dialog
        sftp_group = QGroupBox("SFTP Server")
        sftp_layout = QFormLayout(sftp_group)

        self.sftp_username = QLineEdit()
        self.sftp_username.setToolTip("Account on the SFTP server (used by Library > Download > SFTP).")

        self.sftp_password = QLineEdit()
        self.sftp_password.setEchoMode(QLineEdit.Password)
        self.sftp_password.setToolTip(
            "Password for the account. Stored in the operating system's keychain, not in the settings database.\n"
            "Leave empty to use a key file or your SSH agent instead.")

        self.sftp_key_path = QLineEdit()
        self.sftp_key_path.setPlaceholderText("Optional private key file")
        browse_key = QPushButton("Browse...")
        browse_key.clicked.connect(self.browse_sftp_key)
        key_row = QHBoxLayout()
        key_row.addWidget(self.sftp_key_path)
        key_row.addWidget(browse_key)

        self.sftp_remote_path = QLineEdit("/")
        self.sftp_remote_path.setToolTip("Folder on the server to search (recursively) for FITS files.")

        self.sftp_port = QSpinBox()
        self.sftp_port.setRange(1, 65535)
        self.sftp_port.setValue(22)

        self.sftp_strict_host_keys = QCheckBox("Only connect to servers already in known_hosts")
        self.sftp_strict_host_keys.setToolTip(
            "When off, a server whose host key is not known yet is accepted and its fingerprint logged "
            "(fine on a home or observatory LAN).\nTurn this on for any server reached over the internet.")

        sftp_layout.addRow("Username:", self.sftp_username)
        sftp_layout.addRow("Password:", self.sftp_password)
        sftp_layout.addRow("Key file:", key_row)
        sftp_layout.addRow("Remote folder:", self.sftp_remote_path)
        sftp_layout.addRow("Port:", self.sftp_port)
        sftp_layout.addRow("", self.sftp_strict_host_keys)

        layout.addWidget(sftp_group)
        layout.addStretch()

        self.tab_widget.addTab(smart_telescopes_tab, "Smart Telescopes")

    def save_settings(self):
        """Save configuration settings to library settings file"""
        try:
            # Read the saved settings first to preserve any others
            config = load_library_config()

            # Ensure DEFAULT section exists
            if 'DEFAULT' not in config:
                config.add_section('DEFAULT')

            # Get paths and ensure they end with a slash
            source_path = self.source_path.text().strip()
            repo_path = self.repo_path.text().strip()
            temp_path = self.temp_path.text().strip()

            # Automatically append slash if not present for source and repo paths
            if source_path and not source_path.endswith('/') and not source_path.endswith('\\'):
                source_path += '/'
            if repo_path and not repo_path.endswith('/') and not repo_path.endswith('\\'):
                repo_path += '/'

            # Update individual settings instead of replacing the entire DEFAULT section
            config.set('DEFAULT', 'source', source_path)
            config.set('DEFAULT', 'theme', self.theme.currentText())
            # iTelescope downloading is gone; don't leave its settings behind
            config.remove_option('DEFAULT', 'itelescope_username')
            config.remove_option('DEFAULT', 'itelescope_password')
            config.set('DEFAULT', 'repo', repo_path)
            config.set('DEFAULT', 'temp_folder', temp_path)
            config.set('DEFAULT', 'refresh_on_startup', str(self.refresh_on_startup.isChecked()))
            config.set('DEFAULT', 'save_modified_headers', str(self.save_modified_headers.isChecked()))
            config.set('DEFAULT', 'fits_viewer_path', self.fits_viewer_path.text().strip())
            config.set('DEFAULT', 'suppress_delete_warnings', str(self.suppress_delete_warnings.isChecked()))
            config.set('DEFAULT', 'cloud_vendor', self.cloud_vendor.currentText())
            config.set('DEFAULT', 'bucket_url', self.bucket_url.text().strip())
            config.set('DEFAULT', 'auth_file_path', self.auth_file_path.text().strip())
            config.set('DEFAULT', 'sync_profile', self.sync_profile.currentData())
            config.set('DEFAULT', 'auto_cleanup_backed_files', str(self.auto_cleanup_backed_files.isChecked()))

            # Auto-calibration settings
            config.set('DEFAULT', 'min_files_per_master', str(self.min_files_per_master.value()))
            config.set('DEFAULT', 'auto_calibration_progress', str(self.auto_calibration_progress.isChecked()))

            # Processing settings
            config.set('DEFAULT', 'create_full_size_jpg', str(self.create_full_size_jpg.isChecked()))

            # Celestron Origin settings
            config.set('DEFAULT', 'celestron_hostname', self.celestron_hostname.text().strip())

            # SFTP server settings (EXT-120) - likewise, the password goes to the keychain
            config.set('DEFAULT', 'sftp_username', self.sftp_username.text().strip())
            config.set('DEFAULT', 'sftp_key_path', self.sftp_key_path.text().strip())
            config.set('DEFAULT', 'sftp_remote_path', self.sftp_remote_path.text().strip() or '/')
            config.set('DEFAULT', 'sftp_port', str(self.sftp_port.value()))
            config.set('DEFAULT', 'sftp_strict_host_keys', str(self.sftp_strict_host_keys.isChecked()))

            # FITS compression settings
            config.set('DEFAULT', 'compress_fits', str(self.compress_fits.isChecked()))
            config.set('DEFAULT', 'compression_algorithm', self.compression_algorithm.currentText())
            config.set('DEFAULT', 'compression_level', str(self.compression_level.value()))
            config.set('DEFAULT', 'verify_compression', str(self.verify_compression.isChecked()))
            config.set('DEFAULT', 'min_compression_size', str(self.min_compression_size.value()))

            # Write to the library settings file
            save_library_config(config)

            # Written after the file: without a keyring the password lives in it
            password = self.sftp_password.text().strip()
            if password != self._loaded_sftp_password:   # the keychain is not touched for other changes
                set_sftp_password(password)
                self._loaded_sftp_password = password

            # The shared compressor read its settings when first created
            from astrofiler.core.compress_files import reset_fits_compressor
            reset_fits_compressor()

            logger.info("Library settings saved")

        except Exception as e:
            logger.exception("Error saving settings")
            QMessageBox.warning(self, "Error", f"Failed to save settings: {e}")

    # (widget attribute, library.ini key) pairs loaded only when the key is present in the file.
    _TEXT_SETTINGS = (
        ("source_path", "source"), ("repo_path", "repo"), ("temp_path", "temp_folder"),
        ("fits_viewer_path", "fits_viewer_path"), ("bucket_url", "bucket_url"), ("auth_file_path", "auth_file_path"),
    )
    _FLAG_SETTINGS = (
        ("refresh_on_startup", "refresh_on_startup"), ("save_modified_headers", "save_modified_headers"),
        ("auto_cleanup_backed_files", "auto_cleanup_backed_files"), ("auto_calibration_progress", "auto_calibration_progress"),
        ("compress_fits", "compress_fits"), ("verify_compression", "verify_compression"),
        ("create_full_size_jpg", "create_full_size_jpg"),
    )
    _NUMBER_SETTINGS = (
        ("min_files_per_master", "min_files_per_master", 3), ("compression_level", "compression_level", 6),
        ("min_compression_size", "min_compression_size", 1024),
    )

    def load_settings(self):
        """Load configuration settings from library settings file"""
        self._loading = True
        try:
            config = load_library_config()

            self.theme.setCurrentText(config.get('DEFAULT', 'theme', fallback='Dark'))

            for attr, key in self._TEXT_SETTINGS:
                if config.has_option('DEFAULT', key):
                    getattr(self, attr).setText(config.get('DEFAULT', key))
            for attr, key in self._FLAG_SETTINGS:
                if config.has_option('DEFAULT', key):
                    getattr(self, attr).setChecked(_is_on(config.get('DEFAULT', key)))
            for attr, key, default in self._NUMBER_SETTINGS:
                if config.has_option('DEFAULT', key):
                    getattr(self, attr).setValue(config.getint('DEFAULT', key, fallback=default))

            self._load_suppress_delete_warnings(config)
            self._load_cloud_settings(config)
            self._load_telescope_settings(config)

            if config.has_option('DEFAULT', 'compression_algorithm'):
                compression_algorithm = config.get('DEFAULT', 'compression_algorithm', fallback='fits_gzip2')
                if compression_algorithm in ('auto', 'fits_gzip1', 'fits_rice'):
                    compression_algorithm = 'fits_gzip2'
                index = self.compression_algorithm.findText(compression_algorithm)
                if index >= 0:
                    self.compression_algorithm.setCurrentIndex(index)

            logger.debug("Library settings loaded")

        except Exception:
            logger.exception("Error loading settings")
            # Use default values if loading fails
            self.reset_settings()
        finally:
            self._loading = False
            self._autosave.resync()

    def _load_suppress_delete_warnings(self, config) -> None:
        if not hasattr(self, 'suppress_delete_warnings'):
            return
        if config.has_option('DEFAULT', 'suppress_delete_warnings'):
            raw = config.get('DEFAULT', 'suppress_delete_warnings')
            logger.debug(f"Raw suppress_delete_warnings value from INI: '{raw}'")
            self.suppress_delete_warnings.setChecked(_is_on(raw))
            logger.debug(f"Checkbox set to: {self.suppress_delete_warnings.isChecked()}")
        else:
            logger.debug("suppress_delete_warnings not found in INI file, setting to False")
            self.suppress_delete_warnings.setChecked(False)

    def _load_cloud_settings(self, config) -> None:
        if config.has_option('DEFAULT', 'cloud_vendor'):
            index = self.cloud_vendor.findText(config.get('DEFAULT', 'cloud_vendor'))
            if index >= 0:
                self.cloud_vendor.setCurrentIndex(index)

        if config.has_option('DEFAULT', 'sync_profile'):
            sync_profile = config.get('DEFAULT', 'sync_profile')
            # Find the index by data value
            for i in range(self.sync_profile.count()):
                if self.sync_profile.itemData(i) == sync_profile:
                    self.sync_profile.setCurrentIndex(i)
                    break

    def _load_telescope_settings(self, config) -> None:
        self.celestron_hostname.setText(config.get('DEFAULT', 'celestron_hostname', fallback=''))

        self.sftp_username.setText(config.get('DEFAULT', 'sftp_username', fallback=''))
        self.sftp_key_path.setText(config.get('DEFAULT', 'sftp_key_path', fallback=''))
        self.sftp_remote_path.setText(config.get('DEFAULT', 'sftp_remote_path', fallback='/'))
        port_text = config.get('DEFAULT', 'sftp_port', fallback='22').strip()
        self.sftp_port.setValue(int(port_text) if port_text.isdigit() else 22)
        self.sftp_strict_host_keys.setChecked(_is_on(config.get('DEFAULT', 'sftp_strict_host_keys', fallback='False')))
        self._loaded_sftp_password = get_sftp_password()
        self.sftp_password.setText(self._loaded_sftp_password)

    def on_theme_changed(self, theme_name):
        """Apply the chosen theme straight away"""
        from .main_window import detect_system_theme, get_dark_stylesheet, get_light_stylesheet
        dark = theme_name == "Dark" or (theme_name == "Auto" and detect_system_theme())
        QApplication.instance().setStyleSheet(get_dark_stylesheet() if dark else get_light_stylesheet())

    def reset_settings(self):
        self.theme.setCurrentText("Dark")
        # Reset to default values
        self.source_path.setText("")
        self.repo_path.setText("")
        self.temp_path.setText("")
        self.refresh_on_startup.setChecked(True)
        self.save_modified_headers.setChecked(False)
        self.fits_viewer_path.setText("")
        self.suppress_delete_warnings.setChecked(False)
        self.cloud_vendor.setCurrentIndex(0)
        self.bucket_url.setText("galileo-repository")
        self.auth_file_path.setText("")
        self.sync_profile.setCurrentIndex(0)  # Default to Complete Sync
        self.auto_cleanup_backed_files.setChecked(False)

        # Auto-calibration defaults
        self.min_files_per_master.setValue(3)
        self.auto_calibration_progress.setChecked(True)

        # Processing default
        self.create_full_size_jpg.setChecked(False)

        # Celestron Origin default
        self.celestron_hostname.setText("")

        # SFTP defaults
        self.sftp_username.setText("")
        self.sftp_password.setText("")
        self.sftp_key_path.setText("")
        self.sftp_remote_path.setText("/")
        self.sftp_port.setValue(22)
        self.sftp_strict_host_keys.setChecked(False)

        # FITS compression defaults
        self.compress_fits.setChecked(False)
        self.compression_algorithm.setCurrentIndex(0)  # Reset to 'fits_gzip2'
        self.compression_level.setValue(6)
        self.verify_compression.setChecked(True)
        self.min_compression_size.setValue(1024)

    def browse_sftp_key(self):
        """Pick the private key file used to log in to the SFTP server."""
        start = self.sftp_key_path.text().strip() or os.path.expanduser("~/.ssh")
        path, _ = QFileDialog.getOpenFileName(self, "Select SFTP Private Key", start)
        if path:
            self.sftp_key_path.setText(path)
            self._autosave.trigger()

    def browse_source_path(self):
        """Open directory dialog for source path"""
        directory = QFileDialog.getExistingDirectory(
            self,
            "Select Source Directory",
            self.source_path.text() or os.path.expanduser("~")
        )
        if directory:
            self.source_path.setText(directory)
            self._autosave.trigger()

    def browse_repo_path(self):
        """Open directory dialog for repository path"""
        directory = QFileDialog.getExistingDirectory(
            self,
            "Select Repository Directory",
            self.repo_path.text() or os.path.expanduser("~")
        )
        if directory:
            self.repo_path.setText(directory)
            self._autosave.trigger()

    def browse_temp_path(self):
        """Open directory dialog for temporary files folder"""
        directory = QFileDialog.getExistingDirectory(
            self,
            "Select Temporary Files Folder",
            self.temp_path.text() or os.path.expanduser("~")
        )
        if directory:
            self.temp_path.setText(directory)
            self._autosave.trigger()

    def browse_fits_viewer(self):
        """Open file dialog for FITS viewer executable"""
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select FITS Viewer (on macOS, the .app, e.g. Tenmon)",
            self.fits_viewer_path.text() or os.path.expanduser("~"),
            "Executable Files (*.exe);;All Files (*)" if os.name == 'nt' else "All Files (*)"
        )
        if file_path:
            self.fits_viewer_path.setText(file_path)
            self._autosave.trigger()


    def browse_auth_file(self):
        """Open file dialog for cloud authentication file"""
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Authentication File",
            self.auth_file_path.text() or os.path.expanduser("~"),
            "JSON Files (*.json);;All Files (*)"
        )
        if file_path:
            self.auth_file_path.setText(file_path)
            self._autosave.trigger()

    def get_cloud_config(self):
        """Get cloud configuration in format expected by the cloud sync services"""
        return {
            'vendor': self.cloud_vendor.currentText(),
            'bucket_url': self.bucket_url.text().strip(),
            'sync_profile': self.sync_profile.currentData(),
            'auth_info': {
                'auth_string': self.auth_file_path.text().strip()
            } if self.auth_file_path.text().strip() else {}
        }
