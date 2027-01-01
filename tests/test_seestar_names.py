"""Seestar telescope/instrument names and repository folders."""

import pytest

from astrofiler.models import fitsFile


@pytest.mark.parametrize("telescope, instrument, focal, expected", [
    ("S50_0a1b2c", "Seestar S50", 250, ("Seestar S50", "Seestar S50 Tele")),
    ("Seestar S30 Pro 99", "imx585 Wide", 0, ("Seestar S30 Pro", "Seestar S30 Pro Wide")),
    ("S30_1234", "", 30, ("Seestar S30", "Seestar S30 Wide")),
    ("RASA 11", "ASI2600", 620, ("RASA 11", "ASI2600")),
])
def test_seestar_names_are_standardised(telescope, instrument, focal, expected):
    assert fitsFile.normalize_seestar_metadata(telescope, instrument, focal) == expected
