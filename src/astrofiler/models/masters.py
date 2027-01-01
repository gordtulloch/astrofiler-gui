# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch
"""
Masters model for AstroFiler.

This model handles master calibration frames separately from fitsFile and fitsSession models.
"""

import datetime
import hashlib
import logging
import os
import time
import uuid

import peewee as pw

from astrofiler.models.base import BaseModel

logger = logging.getLogger(__name__)

class Masters(BaseModel):
    """Model for storing master calibration frames separately from fitsFile and fitsSession."""

    id = pw.AutoField()
    master_id = pw.TextField(unique=True)
    galuid = pw.TextField(null=True)  # permanent ID, also in the file's GALUID card
    master_type = pw.TextField()  # 'bias', 'dark', 'flat', 'flatdark'
    master_path = pw.TextField()  # Full path to master file
    creation_date = pw.DateTimeField()
    telescope = pw.TextField(null=True)
    instrument = pw.TextField(null=True)
    exposure_time = pw.TextField(null=True)  # For darks
    binning_x = pw.TextField(null=True)
    binning_y = pw.TextField(null=True)
    ccd_temp = pw.TextField(null=True)
    gain = pw.TextField(null=True)
    offset = pw.TextField(null=True)
    filter_name = pw.TextField(null=True)  # For flats
    source_session_id = pw.TextField(null=True)  # Original session that created this master
    file_count = pw.IntegerField(default=0)  # Number of files stacked
    quality_score = pw.FloatField(null=True)  # Quality assessment score
    file_size = pw.IntegerField(null=True)  # File size in bytes
    hash_value = pw.TextField(null=True)  # File hash for integrity
    cloud_url = pw.TextField(null=True)  # Cloud storage URL
    is_validated = pw.BooleanField(default=False)  # Validation status
    validation_date = pw.DateTimeField(null=True)
    notes = pw.TextField(null=True)  # Additional notes
    hidden = pw.BooleanField(default=False)  # Hidden flag

    class Meta:
        table_name = 'Masters'

    @classmethod
    def find_matching_master(cls, telescope, instrument, master_type, **criteria):
        """
        Find a matching master frame based on equipment and criteria.

        Args:
            telescope (str): Telescope name
            instrument (str): Instrument name
            master_type (str): Type of master ('bias', 'dark', 'flat')
            **criteria: Additional matching criteria (exposure_time, filter_name, binning_x, binning_y)

        Returns:
            Masters: Matching master frame or None
        """
        query = cls.select().where(
            cls.telescope == telescope,
            cls.instrument == instrument,
            cls.master_type == master_type,
            cls.hidden == False
        )

        # Add type-specific criteria
        if master_type in ('dark', 'flatdark') and 'exposure_time' in criteria:
            query = query.where(cls.exposure_time == criteria['exposure_time'])
        elif master_type == 'flat' and 'filter_name' in criteria:
            query = query.where(cls.filter_name == criteria['filter_name'])

        # Add binning criteria only (removed ccd_temp, gain, offset for more flexible matching)
        for field in ['binning_x', 'binning_y']:
            if field in criteria and criteria[field] is not None:
                query = query.where(getattr(cls, field) == criteria[field])

        return query.first()

    @classmethod
    def _retry_database_operation(cls, operation, max_retries=5, delay=1.0):
        """
        Retry database operation to handle SQLite database locks.

        Args:
            operation: Function to execute
            max_retries: Maximum number of retry attempts
            delay: Initial delay between retries (exponential backoff)

        Returns:
            Result of the operation
        """
        for attempt in range(max_retries):
            try:
                return operation()
            except pw.OperationalError as e:
                if "database is locked" in str(e).lower() and attempt < max_retries - 1:
                    wait_time = delay * (2 ** attempt)  # Exponential backoff
                    logger.warning(f"Database locked, retrying in {wait_time:.1f}s (attempt {attempt + 1}/{max_retries})")
                    time.sleep(wait_time)
                    continue
                else:
                    logger.exception(f"Database operation failed after {attempt + 1} attempts")
                    raise

    @classmethod
    def create_master_record(cls, master_path, session_data, cal_type, file_count=0, galuid=None):
        """
        Create a new master calibration frame record.

        Args:
            master_path (str): Path to the master file
            session_data (dict): Session data with equipment and settings
            cal_type (str): Type of calibration ('bias', 'dark', 'flat')
            file_count (int): Number of files used to create master

        Returns:
            Masters: Created master record
        """
        # Generate unique master ID
        timestamp = datetime.datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')
        telescope_safe = (session_data.get('telescope') or 'unknown').replace(' ', '_')
        master_id = base_id = f"{cal_type}_{telescope_safe}_{timestamp}"
        # Two masters of one type and telescope can be made within the same second.
        suffix = 1
        while cls.select().where(cls.master_id == master_id).exists():
            suffix += 1
            master_id = f"{base_id}_{suffix}"

        # Calculate file hash if file exists
        file_hash = None
        file_size = None
        if os.path.exists(master_path):
            file_size = os.path.getsize(master_path)
            with open(master_path, 'rb') as f:
                file_hash = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()

        def create_operation():
            return cls.create(
                master_id=master_id,
                galuid=galuid or str(uuid.uuid4()),
                master_type=cal_type,
                master_path=master_path,
                creation_date=datetime.datetime.now(datetime.UTC).replace(tzinfo=None),
                telescope=session_data.get('telescope'),
                instrument=session_data.get('instrument'),
                exposure_time=session_data.get('exposure_time')
                if cal_type in ('dark', 'flatdark')
                else None,
                binning_x=session_data.get('binning_x'),
                binning_y=session_data.get('binning_y'),
                ccd_temp=session_data.get('ccd_temp'),
                gain=session_data.get('gain'),
                offset=session_data.get('offset'),
                filter_name=session_data.get('filter_name') if cal_type == 'flat' else None,
                source_session_id=session_data.get('session_id'),
                file_count=file_count,
                file_size=file_size,
                hash_value=file_hash
            )

        return cls._retry_database_operation(create_operation)

    def validate_file_integrity(self):
        """
        Validate that the master file exists and matches the stored hash.

        Returns:
            bool: True if file is valid, False otherwise
        """
        if not os.path.exists(self.master_path):
            return False

        if self.hash_value:
            with open(self.master_path, 'rb') as f:
                current_hash = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()
                return current_hash == self.hash_value

        return True

    def get_matching_criteria(self):
        """
        Get the criteria dictionary for matching this master to sessions.

        Returns:
            dict: Matching criteria
        """
        criteria = {
            'telescope': self.telescope,
            'instrument': self.instrument,
            'master_type': self.master_type
        }

        if self.master_type in ('dark', 'flatdark') and self.exposure_time:
            criteria['exposure_time'] = self.exposure_time
        elif self.master_type == 'flat' and self.filter_name:
            criteria['filter_name'] = self.filter_name

        # Add optional matching criteria
        for field in ['binning_x', 'binning_y', 'ccd_temp', 'gain', 'offset']:
            value = getattr(self, field)
            if value is not None:
                criteria[field] = value

        return criteria

    def update_quality_score(self, score):
        """
        Update the quality score for this master.

        Args:
            score (float): Quality score (0.0 to 1.0)
        """
        self.quality_score = max(0.0, min(1.0, float(score)))
        self.save()

    def validate_and_mark(self):
        """
        Validate the master file and mark as validated if successful.

        Returns:
            bool: True if validation successful
        """
        if self.validate_file_integrity():
            self.is_validated = True
            self.validation_date = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
            self.save()
            return True
        return False

    def hide_master(self):
        """
        Mark this master as hidden.
        """
        self.hidden = True
        self.save()

    @classmethod
    def cleanup_invalid_masters(cls):
        """
        Clean up masters whose files no longer exist.

        Returns:
            list: List of master IDs that were cleaned up
        """
        cleaned_up = []
        for master in cls.select().where(cls.hidden == False):
            if not os.path.exists(master.master_path):
                logger.warning(f"Master file not found: {master.master_path}")
                master.hide_master()
                cleaned_up.append(master.master_id)
        return cleaned_up

    @classmethod
    def get_masters_by_type(cls, master_type, include_deleted=False):
        """
        Get all masters of a specific type.

        Args:
            master_type (str): Type of master ('bias', 'dark', 'flat')
            include_deleted (bool): Whether to include hidden masters

        Returns:
            list: List of Masters objects
        """
        query = cls.select().where(cls.master_type == master_type)
        if not include_deleted:
            query = query.where(cls.hidden == False)
        return list(query.order_by(cls.creation_date.desc()))

    @classmethod
    def get_masters_for_equipment(cls, telescope, instrument):
        """
        Get all masters for specific equipment.

        Args:
            telescope (str): Telescope name
            instrument (str): Instrument name

        Returns:
            list: List of Masters objects
        """
        return list(cls.select().where(
            cls.telescope == telescope,
            cls.instrument == instrument,
            cls.hidden == False
        ).order_by(cls.creation_date.desc()))

    @classmethod
    def get_storage_usage(cls):
        """
        Get total storage usage of all masters.

        Returns:
            dict: Dictionary with storage statistics
        """
        total_size = 0
        total_count = 0
        by_type = {'bias': 0, 'dark': 0, 'flat': 0, 'flatdark': 0}

        for master in cls.select().where(cls.hidden == False):
            if master.file_size:
                total_size += master.file_size
                total_count += 1
                if master.master_type in by_type:
                    by_type[master.master_type] += master.file_size

        return {
            'total_size_bytes': total_size,
            'total_count': total_count,
            'by_type_bytes': by_type,
            'total_size_gb': total_size / (1024**3) if total_size > 0 else 0
        }

    def __str__(self):
        return f"{self.master_type} master for {self.telescope}/{self.instrument} ({self.master_id})"
