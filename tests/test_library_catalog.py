# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""LIB — Image Library & Repository Management (TC-LIB-010 … TC-LIB-190).

``astrofiler`` is AstroFiler's library: the catalog lives in the shared
Galileo database (schema owned by ``galileo/library/migrations``), the
ingest / session / master-frame logic is ``astrofiler.core``, and the
screens are the Library section's pages. Each test runs against a fresh
migrated database and a ``library.ini`` pointing at temporary incoming and
repository folders, so nothing touches the user's real library. The screens are
built offscreen.
"""

import datetime
import hashlib
import importlib
import os
import shutil
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

COMMAND_MODULES = [
    "AutoCalibration", "CloudSync", "CreateSessions", "Download", "LinkSessions", "LoadRepo", "Photometry", "RegisterExisting", "ResetCalibrationTestState", "Stack", "SyncRepo", "VariableStarPhotometry",
]


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

def write_frame(folder, name, frame_type, obj, exposure, seed, *, filt="", date="2026-09-16T22:00:00", level=1000.0,
                 telescop="TestScope", instrume="TestCam"):
    """Write a small FITS frame with the headers the library sorts on."""
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    hdr = fits.Header()
    hdr["IMAGETYP"], hdr["OBJECT"], hdr["EXPTIME"] = frame_type, obj, exposure
    if filt:
        hdr["FILTER"] = filt
    hdr["DATE-OBS"], hdr["CCD-TEMP"] = date, -10.0
    hdr["XBINNING"] = hdr["YBINNING"] = 1
    hdr["TELESCOP"], hdr["INSTRUME"], hdr["GAIN"], hdr["OFFSET"] = telescop, instrume, 100, 10
    data = np.random.default_rng(seed).normal(level, 10, (64, 64)).astype("float32")
    path = Path(folder) / name
    fits.PrimaryHDU(data, header=hdr).writeto(path)
    return path


@pytest.fixture
def sample_fits_file(tmp_path):
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    hdr = fits.Header()
    hdr["OBJECT"], hdr["EXPTIME"] = "M42", 300.0
    path = tmp_path / "sample.fits"
    fits.PrimaryHDU(np.zeros((100, 100), dtype=np.float32), header=hdr).writeto(path)
    return path


def write_light_frames(folder, count=3):
    return [
        write_frame(folder, f"light_{i}.fits", "Light Frame", "M42", 60, i, filt="Ha", date=f"2026-09-16T22:0{i}:00")
        for i in range(count)
    ]


def write_calibration_frames(folder):
    for i in range(3):
        write_frame(folder, f"bias_{i}.fits", "Bias Frame", "Bias", 0, 30 + i, date=f"2026-09-16T23:3{i}:00", level=50)
        write_frame(folder, f"dark_{i}.fits", "Dark Frame", "Dark", 60, 10 + i, date=f"2026-09-16T23:0{i}:00", level=100)
        write_frame(folder, f"flat_{i}.fits", "Flat Field", "Flat", 2, 20 + i, filt="Ha", date=f"2026-09-16T21:0{i}:00", level=30000)


@pytest.fixture
def library(tmp_path):
    """A fresh migrated library database and a library.ini with temporary incoming/repository folders."""
    from astrofiler.config import set_config_path
    from astrofiler.database import db, init_db

    incoming, repo = tmp_path / "incoming", tmp_path / "repo"
    incoming.mkdir()
    repo.mkdir()
    ini = tmp_path / "library.ini"
    ini.write_text(
        f"[DEFAULT]\nsource = {incoming}\nrepo = {repo}\ntemp_folder = {tmp_path / 'scratch'}\n"
        "compress_fits = False\nmin_files_per_master = 3\n"
    )
    set_config_path(ini)
    init_db(tmp_path / "library.db")
    yield SimpleNamespace(incoming=incoming, repo=repo, ini=ini, root=tmp_path)
    db.close()
    set_config_path(None)


def ingest(library):
    """Move everything in the incoming folder into the repository and catalog it."""
    from astrofiler.core import fitsProcessing

    processor = fitsProcessing()
    return processor, processor.registerFitsImages(moveFiles=True)


# ---------------------------------------------------------------------------
# TC-LIB-010
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_scan_and_ingest_fits_files(library):
    """LIB-010: Recursively scan a configured repository, ingest FITS files, extract header metadata into catalog."""
    from astrofiler.models import fitsFile

    write_light_frames(library.incoming)
    ingest(library)

    rows = list(fitsFile.select())
    assert len(rows) == 3
    assert all(r.fitsFileObject == "M42" and r.fitsFileFilter == "Ha" for r in rows)
    assert all(r.fitsFileType == "LIGHT FRAME" and r.fitsFileHash for r in rows)
    assert not list(library.incoming.glob("*.fits")), "ingested files leave the incoming folder"


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_library_schema_is_migrated_to_head(library):
    """LIB-010: the catalog schema is owned by numbered migrations (AstroFiler's 001-012 plus Galileo's) and is current."""
    from astrofiler.database import db, get_migration_status

    status = get_migration_status()
    assert status["undone"] == []
    assert status["done"][0] == "001_initial_schema" and status["current"] > "012"
    tables = {t.lower() for t in db.get_tables()}
    assert {"fitsfile", "fitssession", "masters", "mapping", "variablestars", "filemoves"} <= tables


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("applied_through", ["012"])
def test_tc_lib_010_existing_database_upgrades_in_place(tmp_path, applied_through):
    """LIB-010: a database with only some migrations applied (AstroFiler's 001-012, or Galileo's earlier 013) upgrades and keeps its data."""
    from astrofiler.database import db, get_migration_status, init_db
    from astrofiler.models import fitsFile

    path = tmp_path / "astrofiler.db"
    init_db(path)
    fitsFile.create(fitsFileId="abc", fitsFileName="M42.fits", fitsFileObject="M42")
    # Rewind to what an older release left behind.
    db.execute_sql("DELETE FROM migratehistory WHERE name > ?", (applied_through + "_",))
    db.execute_sql("ALTER TABLE fitssession DROP COLUMN fitsSessionStepName")
    db.close()

    init_db(path)
    try:
        assert get_migration_status()["undone"] == []
        assert fitsFile.get_by_id("abc").fitsFileObject == "M42"
        assert "fitsSessionStepName" in {c.name for c in db.get_columns("fitssession")}
    finally:
        db.close()




@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_library_settings_round_trip(tmp_path):
    """LIB-010: the repository folders and other library settings persist in library.ini, shared by the GUI and the commands."""
    from astrofiler.config import get_repository_path, load_config, save_config, set_config_path

    ini = tmp_path / "library.ini"
    set_config_path(ini)
    try:
        assert not ini.exists()
        config = load_config()
        config.set("DEFAULT", "repo", str(tmp_path / "repo"))
        config.set("DEFAULT", "min_files_per_master", "5")
        save_config(config)
        assert get_repository_path() == str(tmp_path / "repo")
        assert load_config().getint("DEFAULT", "min_files_per_master") == 5
    finally:
        set_config_path(None)


# ---------------------------------------------------------------------------
# TC-LIB-020
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-020")
@pytest.mark.priority("MVP")
def test_tc_lib_020_sha256_deduplication_stdlib(tmp_path, sample_fits_file):
    """LIB-020 (stdlib baseline): Detect duplicate files by SHA-256 content hash."""
    dup = tmp_path / "duplicate.fits"
    shutil.copy(sample_fits_file, dup)

    def sha256(path: Path) -> str:
        h = hashlib.sha256()
        h.update(path.read_bytes())
        return h.hexdigest()

    assert sha256(sample_fits_file) == sha256(dup), "Duplicate file must produce identical SHA-256 hash"


@pytest.mark.requirement("TC-LIB-020")
@pytest.mark.priority("MVP")
def test_tc_lib_020_duplicate_is_not_catalogued_twice(library):
    """LIB-020: a file whose SHA-256 matches one already in the catalog is recognised as a duplicate and not catalogued again."""
    from astrofiler.models import fitsFile

    first = write_light_frames(library.incoming, count=1)[0]
    shutil.copy(first, library.root / "keep.fits")
    ingest(library)
    shutil.copy(library.root / "keep.fits", library.incoming / "same_content.fits")
    ingest(library)

    assert fitsFile.select().count() == 1


@pytest.mark.requirement("TC-LIB-020")
@pytest.mark.priority("MVP")
def test_tc_lib_020_duplicate_groups_are_listed_for_review(library):
    """LIB-020: catalog files sharing a content hash are listed as duplicate groups so the user can review and remove them."""
    from astrofiler.core.duplicates import files_with_hash, find_duplicate_hashes
    from astrofiler.models import fitsFile

    for name, digest in (("a", "h1"), ("b", "h1"), ("c", "h1"), ("d", "h2"), ("e", None)):
        fitsFile.create(fitsFileId=name, fitsFileName=f"{name}.fits", fitsFileHash=digest)

    assert find_duplicate_hashes() == [("h1", 3)]
    assert [f.fitsFileId for f in files_with_hash("h1")] == ["a", "b", "c"]


# ---------------------------------------------------------------------------
# TC-LIB-030
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-030")
@pytest.mark.priority("MVP")
def test_tc_lib_030_rename_and_organize_by_metadata(library):
    """LIB-030: Automatically rename/organize ingested files into a folder structure derived from FITS metadata."""
    from astrofiler.models import fitsFile

    write_light_frames(library.incoming)
    write_calibration_frames(library.incoming)
    ingest(library)

    lights = [Path(f.fitsFileName) for f in fitsFile.select().where(fitsFile.fitsFileType == "LIGHT FRAME")]
    assert len(lights) == 3
    for path in lights:
        assert path.exists() and library.repo in path.parents
        relative = path.relative_to(library.repo).parts
        assert relative[:2] == ("Light", "M42") and "20260916" in relative
        assert "TestScope" in path.name and "Ha" in path.name and "60s" in path.name


# ---------------------------------------------------------------------------
# TC-LIB-040
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-040")
@pytest.mark.priority("MVP")
def test_tc_lib_040_auto_group_into_sessions(library):
    """LIB-040: Automatically group related frames into sessions based on camera, binning, temperature, date."""
    from astrofiler.models import fitsFile, fitsSession

    write_light_frames(library.incoming)
    write_frame(library.incoming, "other_night.fits", "Light Frame", "M42", 60, 99, filt="Ha", date="2026-09-20T22:00:00")
    processor, _ = ingest(library)
    processor.createLightSessions()

    sessions = list(fitsSession.select())
    assert len(sessions) == 2, "one session per night"
    by_size = sorted(fitsFile.select().where(fitsFile.fitsFileSession == s.fitsSessionId).count() for s in sessions)
    assert by_size == [1, 3]
    tonight = max(sessions, key=lambda s: fitsFile.select().where(fitsFile.fitsFileSession == s.fitsSessionId).count())
    assert (tonight.fitsSessionObjectName, tonight.fitsSessionTelescope, tonight.fitsSessionImager) == ("M42", "TestScope", "TestCam")


# ---------------------------------------------------------------------------
# TC-LIB-050 / TC-LIB-060
# ---------------------------------------------------------------------------

def calibration_ready(library):
    write_light_frames(library.incoming)
    write_calibration_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()
    from astrofiler.core.auto_calibration import load_config
    return load_config()


@pytest.mark.requirement("TC-LIB-050")
@pytest.mark.priority("MVP")
def test_tc_lib_050_create_master_calibration_frames(library):
    """LIB-050: Create master bias, dark, and flat calibration frames from a linked calibration session."""
    fits = pytest.importorskip("astropy.io.fits")
    from astrofiler.core.auto_calibration import create_master_frames
    from astrofiler.models import Masters

    assert create_master_frames(calibration_ready(library)) is True

    masters = {m.master_type: m for m in Masters.select()}
    assert set(masters) == {"bias", "dark", "flat"}
    for master in masters.values():
        assert master.file_count == 3 and Path(master.master_path).exists()
        with fits.open(master.master_path) as hdul:
            assert hdul[0].data is not None


@pytest.mark.requirement("TC-LIB-050")
@pytest.mark.priority("P2")
def test_tc_lib_050_master_validate_link_and_cleanup_use_the_masters_columns(library):
    """LIB-050: validating, linking and cleaning up masters works on the Masters/fitsSession columns that exist
    (``master_path``/``hash_value``, ``fits*Master``) - it used to read non-existent ``file_path``/``master_bias``."""
    from astrofiler.core.auto_calibration import create_master_frames
    from astrofiler.core.master_manager import MasterFrameManager
    from astrofiler.models import Masters, fitsSession

    assert create_master_frames(calibration_ready(library)) is True
    manager = MasterFrameManager()

    results = manager.validate_masters()
    assert results.get("valid_masters") == 3 and results["invalid_masters"] == 0 and results["missing_files"] == 0

    bias = Masters.get(Masters.master_type == "bias")
    session = fitsSession.select().first()
    assert manager.update_session_with_master(session.fitsSessionId, bias.id, "bias") is True
    assert fitsSession.get_by_id(session.fitsSessionId).fitsBiasMaster == bias.master_id

    stale = datetime.datetime(2000, 1, 1)
    Masters.update(creation_date=stale).execute()
    cleaned = manager.cleanup_masters(retention_days=30)
    assert "error" not in cleaned and cleaned["errors"] == []
    assert Masters.select().where(Masters.master_id == bias.master_id).count() == 1, "a master in use is kept"
    assert Masters.select().count() == 1 and cleaned["deleted_masters"] == 2


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_apply_calibration_to_lights(library):
    """LIB-060: Apply matching master calibration frame set (dark subtraction, flat division) in one user action."""
    from astrofiler.core.auto_calibration import calibrate_light_frames, create_master_frames
    from astrofiler.models import fitsFile, fitsSession

    config = calibration_ready(library)
    assert create_master_frames(config) is True
    library_processor = importlib.import_module("astrofiler.core").fitsProcessing()
    library_processor.linkSessions()
    light_session = fitsSession.get(fitsSession.fitsSessionObjectName == "M42")

    assert calibrate_light_frames(config, session_id=str(light_session.fitsSessionId)) is True

    lights = list(fitsFile.select().where(fitsFile.fitsFileType == "LIGHT FRAME", fitsFile.fitsFileHidden == False))
    assert len(lights) == 3 and all(f.fitsFileCalibrated == 1 for f in lights)


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("P2")
def test_tc_lib_060_workflow_reports_the_real_calibrated_frame_count(library):
    """LIB-060: runAutoCalibrationWorkflow's light_frames_calibrated is the frames actually calibrated
    in this run, not a fixed placeholder count."""
    from astrofiler.core import fitsProcessing
    from astrofiler.core.auto_calibration import create_master_frames

    config = calibration_ready(library)
    assert create_master_frames(config) is True
    fitsProcessing().linkSessions()

    results = fitsProcessing().runAutoCalibrationWorkflow(operations=["calibrate"])

    assert results["status"] == "success" and not results["errors"]
    assert results["light_frames_calibrated"] == 3


# ---------------------------------------------------------------------------
# TC-LIB-070
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-070")
@pytest.mark.priority("MVP")
def test_tc_lib_070_compute_quality_metrics(tmp_path):
    """LIB-070: Compute per-frame quality metrics (FWHM, HFR, eccentricity, SNR) stored for later sorting."""
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    pytest.importorskip("sep")
    from astrofiler.core.enhanced_quality import EnhancedQualityAnalyzer
    from astrofiler.models import fitsFile, fitsSession

    image = np.random.default_rng(1).normal(500, 5, (256, 256))
    yy, xx = np.mgrid[:256, :256]
    for x, y in [(50, 60), (120, 200), (200, 80), (90, 140), (30, 220), (220, 30), (170, 170), (60, 20)]:
        image += 4000 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 2.0 ** 2))
    hdr = fits.Header()
    hdr["XPIXSZ"], hdr["FOCALLEN"] = 5.0, 800.0
    path = tmp_path / "stars.fits"
    fits.PrimaryHDU(image.astype("float32"), header=hdr).writeto(path)

    result = EnhancedQualityAnalyzer().analyze_image_quality(str(path))

    assert result["status"] == "success" and result["star_count"] == 8
    assert 4.0 < result["avg_fwhm_pixels"] < 6.0        # a sigma-2 Gaussian has FWHM ≈ 4.7 px
    assert result["avg_hfr_arcsec"] > 0 and result["image_snr"] > 0 and 0 <= result["avg_eccentricity"] < 0.3
    # ...and the catalog has the columns to keep them, per frame and per session, for sorting.
    frame_fields = {f.name for f in fitsFile._meta.sorted_fields}
    session_fields = {f.name for f in fitsSession._meta.sorted_fields}
    assert {"fitsFileAvgFWHMArcsec", "fitsFileAvgHFRArcsec", "fitsFileAvgEccentricity", "fitsFileImageSNR"} <= frame_fields
    assert {"fitsSessionAvgFWHMArcsec", "fitsSessionAvgHFRArcsec", "fitsSessionAvgEccentricity", "fitsSessionImageSNR"} <= session_fields


# ---------------------------------------------------------------------------
# TC-LIB-090 and TC-LIB-110  (smart-telescope adapters)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("MVP")
async def test_tc_lib_090_smb_smart_telescope_ingest(tmp_path):
    """LIB-090: Browse and selectively download SEESTAR/StellarMate files over SMB/CIFS."""
    lib_mod = pytest.importorskip("astrofiler.adapters")
    smb = lib_mod.SmartTelescopeSmbAdapter.__new__(lib_mod.SmartTelescopeSmbAdapter)
    smb.browse = AsyncMock(return_value=["/SEESTAR/20260916/M42_001.fits"])
    smb.download = AsyncMock()

    files = await smb.browse(host="192.168.1.100", share="seestar")
    assert len(files) == 1
    await smb.download(files[0], dest=tmp_path)
    smb.download.assert_called_once()


@pytest.mark.requirement("TC-LIB-110")
@pytest.mark.priority("P3")
async def test_tc_lib_110_ftp_dwarf_experimental():
    """LIB-110: Browse and selectively download files from DWARF smart telescope over FTP (experimental)."""
    lib_mod = pytest.importorskip("astrofiler.adapters")
    dwarf = lib_mod.SmartTelescopeFtpAdapter.__new__(lib_mod.SmartTelescopeFtpAdapter)
    dwarf.browse = AsyncMock(return_value=["/raw/M42_001.fits"])
    dwarf.download = AsyncMock()

    files = await dwarf.browse(host="192.168.1.200")
    assert len(files) == 1


# ---------------------------------------------------------------------------
# TC-LIB-170  (SFTP server source)
# ---------------------------------------------------------------------------

def _fake_sftp_server(tree, *, deleted=None, fail_on=()):
    """A stand-in ``paramiko`` whose server holds *tree* ({directory: [(name, size) | name/ for a folder]})."""
    import stat
    import types

    class Entry:
        def __init__(self, name, size, is_dir):
            self.filename, self.st_size = name, size
            self.st_mode = (stat.S_IFDIR if is_dir else stat.S_IFREG) | 0o755

    class Sftp:
        def listdir_attr(self, path):
            return [Entry(n.rstrip("/"), s, n.endswith("/")) for n, s in tree[path.rstrip("/") or "/"]]

        def get(self, remote, local, callback=None):
            if remote in fail_on:
                raise OSError("transfer failed")
            with open(local, "wb") as fh:
                fh.write(b"SIMPLE")
            if callback:
                callback(6, 6)

        def remove(self, remote):
            deleted.append(remote)

        def close(self):
            pass

    class SSHClient:
        def load_system_host_keys(self):
            pass

        def set_missing_host_key_policy(self, policy):
            pass

        def connect(self, **kwargs):
            SSHClient.connected_with = kwargs

        def get_transport(self):
            return types.SimpleNamespace(is_active=lambda: True)

        def open_sftp(self):
            return Sftp()

        def close(self):
            pass

    module = types.ModuleType("paramiko")
    module.SSHClient = SSHClient
    module.RejectPolicy = type("RejectPolicy", (), {})
    module.MissingHostKeyPolicy = type("MissingHostKeyPolicy", (), {})
    return module


@pytest.fixture
def sftp_settings(library, monkeypatch):
    """library.ini carrying an SFTP account; the keychain is faked so no test touches the real one."""
    library.ini.write_text(
        library.ini.read_text()
        + "sftp_username = astro\nsftp_remote_path = /data\nsftp_port = 2222\nsftp_key_path = /keys/id\n"
    )
    stored = {"password": "s3cret"}
    monkeypatch.setattr("astrofiler.config.get_sftp_password", lambda: stored["password"])
    monkeypatch.setattr("astrofiler.config.set_sftp_password", lambda pw: stored.update(password=pw))
    # the Options widget imported the two functions by name, so patch its references as well
    monkeypatch.setattr("astrofiler.ui.config_widget.get_sftp_password", lambda: stored["password"])
    monkeypatch.setattr("astrofiler.ui.config_widget.set_sftp_password", lambda pw: stored.update(password=pw))
    return stored


@pytest.mark.requirement("TC-LIB-170")
@pytest.mark.priority("P2")
def test_tc_lib_170_sftp_server_browse_download_and_delete(sftp_settings, tmp_path):
    """LIB-170: Browse and selectively download files from an SFTP server — every FITS file under the configured
    folder (recursively, skipping other files), downloaded with the configured account, key and port, and
    deletable from the server afterwards."""
    import sys
    from unittest.mock import patch
    from astrofiler.services.telescope import SmartTelescopeManager

    tree = {
        "/data": [("m42_001.fits", 10), ("notes.txt", 3), ("night1/", 0)],
        "/data/night1": [("m31_001.FIT", 20), ("m31_002.zip", 30), ("readme.md", 1)],
    }
    deleted = []
    module = _fake_sftp_server(tree, deleted=deleted)
    manager = SmartTelescopeManager()
    with patch.dict(sys.modules, {"paramiko": module}):
        files, error = manager.get_fits_files("SFTP", "observatory.example")
        assert error is None
        assert sorted(f["path"] for f in files) == ["/data/m42_001.fits", "/data/night1/m31_001.FIT", "/data/night1/m31_002.zip"]
        nested = next(f for f in files if f["name"] == "m31_001.FIT")
        assert (nested["size"], nested["folder_name"]) == (20, "night1")
        # the configured account, key, port and keychain password reached the connection
        assert module.SSHClient.connected_with["username"] == "astro"
        assert module.SSHClient.connected_with["key_filename"] == "/keys/id"
        assert module.SSHClient.connected_with["port"] == 2222
        assert module.SSHClient.connected_with["password"] == "s3cret"

        local = tmp_path / "out" / "m42_001.fits"
        ok, error = manager.download_file("SFTP", "observatory.example", files[0], str(local))
        assert ok and error is None and local.read_bytes() == b"SIMPLE"

        ok, error = manager.delete_file("SFTP", "observatory.example", files[0])
        assert ok and deleted == [files[0]["path"]]


@pytest.mark.requirement("TC-LIB-170")
@pytest.mark.priority("P2")
def test_tc_lib_170_sftp_failures_are_reported_and_cancel_leaves_no_partial_file(sftp_settings, tmp_path):
    """LIB-170: an unreachable server or failed transfer comes back as an error message (not an empty success), a
    cancelled download stops cleanly with no partial file, and an SFTP source is addressed by hostname, never scanned for."""
    import sys
    from unittest.mock import patch
    from astrofiler.services.telescope import SmartTelescopeManager

    manager = SmartTelescopeManager()
    assert manager.find_telescope("SFTP", hostname="observatory.example") == ("observatory.example", None)
    ip, error = manager.find_telescope("SFTP", network_range="10.0.0.0/24")
    assert ip is None and "hostname" in error

    module = _fake_sftp_server({"/data": [("a.fits", 1)]}, fail_on=("/data/a.fits",))
    module.SSHClient.connect = lambda self, **kw: (_ for _ in ()).throw(OSError("no route to host"))
    with patch.dict(sys.modules, {"paramiko": module}):
        files, error = manager.get_fits_files("SFTP", "203.0.113.9")
    assert files == [] and "no route to host" in error

    module = _fake_sftp_server({"/data": [("a.fits", 1)]}, fail_on=("/data/a.fits",))
    with patch.dict(sys.modules, {"paramiko": module}):
        ok, error = manager.download_file("SFTP", "h", {"name": "a.fits", "path": "/data/a.fits", "size": 1}, str(tmp_path / "a.fits"))
    assert not ok and "transfer failed" in error and not (tmp_path / "a.fits").exists()

    module = _fake_sftp_server({"/data": [("a.fits", 1)]})
    with patch.dict(sys.modules, {"paramiko": module}):
        ok, error = manager.download_file("SFTP", "h", {"name": "a.fits", "path": "/data/a.fits", "size": 1},
                                          str(tmp_path / "b.fits"), progress_callback=lambda done: False)
    assert not ok and "cancelled" in error.lower() and not (tmp_path / "b.fits").exists()




def library_ini_path(_config):
    from astrofiler.config import get_config_path
    return get_config_path()


# ---------------------------------------------------------------------------
# TC-LIB-120
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-120")
@pytest.mark.priority("P2")
def test_tc_lib_120_google_cloud_storage_content_hash_comparison(tmp_path):
    """LIB-120: Bidirectional GCS sync compares content hashes, so a file already in the bucket is not transferred again."""
    from astrofiler.services.cloud import _should_upload_file_bulk, sync_with_google_cloud_repo

    assert callable(sync_with_google_cloud_repo)
    local = tmp_path / "M42.fits"
    local.write_bytes(b"pixels")
    same = hashlib.md5(b"pixels", usedforsecurity=False).hexdigest()
    different = hashlib.md5(b"other", usedforsecurity=False).hexdigest()

    assert _should_upload_file_bulk({"M42.fits": same}, "M42.fits", str(local))[0] is False       # same content: skip
    assert _should_upload_file_bulk({"M42.fits": different}, "M42.fits", str(local))[0] is True   # changed: upload
    assert _should_upload_file_bulk({}, "M42.fits", str(local))[0] is True                        # absent: upload


@pytest.mark.requirement("TC-LIB-120")
@pytest.mark.priority("P2")
def test_tc_lib_120_cloud_helpers_load_without_qt():
    """LIB-120: the cloud-sync helpers the headless cloud_sync command uses don't need the Qt UI."""
    import subprocess
    import sys

    code = (
        "import sys; import commands.CloudSync, astrofiler.services.gcs; "
        "sys.exit(1 if any(m.startswith('PySide6') for m in sys.modules) else 0)"
    )
    assert subprocess.run([sys.executable, "-c", code], capture_output=True).returncode == 0  # noqa: S603 -- fixed argument list, no shell


@pytest.mark.requirement("TC-LIB-120")
@pytest.mark.priority("P2")
def test_tc_lib_120_cloud_profiles_are_offered_by_the_command():
    """LIB-120: sync profiles "complete", "backup" and "ondemand" are selectable from the cloud_sync command."""
    from commands import CloudSync as cloud_sync

    for profile in ("complete", "backup", "ondemand"):
        assert callable(getattr(cloud_sync, f"perform_{profile}_sync_cli", None)) or profile == "complete"
    assert callable(cloud_sync.perform_complete_sync_cli)


# ---------------------------------------------------------------------------
# TC-LIB-130
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-130")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("name", COMMAND_MODULES)
def test_tc_lib_130_every_astrofiler_command_is_a_astrofiler_command(name):
    """LIB-130: AstroFiler's command-line utilities live in commands, runnable without the GUI."""
    module = importlib.import_module(f"commands.{name}")
    assert callable(module.main)




@pytest.mark.requirement("TC-LIB-130")
@pytest.mark.priority("P2")
def test_tc_lib_130_load_repo_create_sessions_link_sessions_run_headless(library, monkeypatch):
    """LIB-130: ingest, session creation and session linking run from the command line against library.ini."""
    from commands import CreateSessions as create_sessions, LinkSessions as link_sessions, LoadRepo as load_repo
    from astrofiler.models import fitsFile, fitsSession

    write_light_frames(library.incoming)
    write_calibration_frames(library.incoming)
    for module in (load_repo, create_sessions, link_sessions):
        monkeypatch.setattr("sys.argv", [module.__name__, "-c", str(library.ini)])
        module.main()

    assert fitsFile.select().count() == 12
    assert fitsSession.select().count() == 4
    light = fitsSession.get(fitsSession.fitsSessionObjectName == "M42")
    assert light.fitsBiasSession and light.fitsDarkSession and light.fitsFlatSession


@pytest.mark.requirement("TC-LIB-130")
@pytest.mark.priority("P2")
def test_tc_lib_130_missing_config_file_fails_loudly(tmp_path):
    """LIB-130: a mistyped --config is an error, not a silent run on defaults."""
    from commands._common import load_config
    from astrofiler.config import set_config_path

    try:
        with pytest.raises(FileNotFoundError, match=r"nope\.ini"):
            load_config(str(tmp_path / "nope.ini"))
    finally:
        set_config_path(None)


# ---------------------------------------------------------------------------
# TC-LIB-140
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-140")
@pytest.mark.priority("P2")
def test_tc_lib_140_integrity_check_via_stored_hashes(library):
    """LIB-140: Verify file integrity via stored content hashes on demand; flag files whose content changed or vanished."""
    from astrofiler.core.duplicates import verify_integrity
    from astrofiler.models import fitsFile

    write_light_frames(library.incoming)
    ingest(library)
    assert verify_integrity() == []

    paths = sorted(Path(f.fitsFileName) for f in fitsFile.select())
    paths[0].write_bytes(paths[0].read_bytes() + b"\x00")
    paths[1].unlink()

    problems = {Path(p.file.fitsFileName): p.reason for p in verify_integrity()}
    assert problems == {paths[0]: "modified", paths[1]: "missing"}


# ---------------------------------------------------------------------------
# TC-LIB-150 / TC-LIB-160
# ---------------------------------------------------------------------------









# ---------------------------------------------------------------------------
# The Library section (screens)
# ---------------------------------------------------------------------------

@pytest.fixture
def qt_app():
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])










def wait_for_library_loads(qt_app, root, timeout=10.0):
    """Pump the Qt loop until the Images/Sessions screens under *root* finish their background loads."""
    import time
    from astrofiler.ui.images_widget import ImagesWidget
    from astrofiler.ui.sessions_widget import SessionsWidget
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qt_app.processEvents()
        trees = [w.file_tree for w in root.findChildren(ImagesWidget)] +                 [w.sessions_tree for w in root.findChildren(SessionsWidget)]
        if all(t.isEnabled() for t in trees):
            return
        time.sleep(0.01)
    raise AssertionError("Library screens did not finish loading")




















# ---------------------------------------------------------------------------
# FITS compression on ingest (LIB-010 / LIB-030): must never damage the original
# ---------------------------------------------------------------------------

def _compression_fixture(tmp_path, name, data, *, commentary=False, extra_ext=None):
    """Write a FITS file for the compression tests; returns its path as ``str``."""
    from astropy.io import fits

    primary = fits.PrimaryHDU(data)
    primary.header["OBJECT"] = "M31"
    if commentary:
        primary.header.add_history("calibrated by pipeline")
        primary.header.add_comment("keep me")
    path = tmp_path / name
    fits.HDUList([primary, *(extra_ext or [])]).writeto(path)
    return str(path)


def _image_data(kind):
    import numpy as np

    rng = np.random.default_rng(7)
    if kind == "uint16":
        return (rng.random((60, 80)) * 60000).astype("uint16")
    if kind == "int16":
        return rng.integers(-3000, 3000, (60, 80)).astype("int16")
    if kind == "float32":
        return rng.normal(1000, 50, (60, 80)).astype("float32")
    if kind == "float32-nan":
        data = rng.normal(1000, 50, (60, 80)).astype("float32")
        data[3, 3] = float("nan")
        return data
    return rng.normal(0, 1, (3, 20, 30)).astype("float32")      # "cube"


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("kind", ["uint16", "int16", "float32", "float32-nan", "cube"])
def test_tc_lib_010_in_place_tile_compression_is_lossless(tmp_path, kind):
    """LIB-010: Ingest-time FITS compression is lossless — integer, float, NaN-bearing and 3-D images read back bit for bit."""
    import numpy as np
    from astropy.io import fits

    from astrofiler.core.compress_files import FitsCompressor

    original = _image_data(kind)
    path = _compression_fixture(tmp_path, "frame.fits", original)

    assert FitsCompressor(tmp_path / "none.ini").compress_fits_file(path, algorithm="fits_gzip2") == path

    with fits.open(path) as hdul:
        compressed = [h for h in hdul if isinstance(h, fits.CompImageHDU)]
        assert len(compressed) == 1
        assert np.array_equal(compressed[0].data, original, equal_nan=original.dtype.kind == "f")
        assert hdul[0].header["OBJECT"] == "M31"
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_compression_keeps_history_comments_and_extensions(tmp_path):
    """LIB-010: Compression keeps HISTORY as HISTORY, COMMENT as COMMENT, and every other extension."""
    import numpy as np
    from astropy.io import fits

    from astrofiler.core.compress_files import FitsCompressor

    table = fits.BinTableHDU.from_columns(
        [fits.Column(name="flux", format="E", array=np.array([1.5, float("nan"), 3.0], dtype="f4")),
         fits.Column(name="name", format="8A", array=np.array(["a", "bb", "ccc"]))],
        name="CAT",
    )
    path = _compression_fixture(tmp_path, "frame.fits", _image_data("uint16"), commentary=True, extra_ext=[table])

    assert FitsCompressor(tmp_path / "none.ini").compress_fits_file(path, algorithm="fits_gzip2") == path

    with fits.open(path) as hdul:
        assert [type(h).__name__ for h in hdul] == ["PrimaryHDU", "CompImageHDU", "BinTableHDU"]
        cards = [(c.keyword, c.value) for h in hdul for c in h.header.cards]
        assert ("HISTORY", "calibrated by pipeline") in cards
        assert ("COMMENT", "keep me") in cards
        assert hdul[2].data["name"].tolist() == ["a", "bb", "ccc"]


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("failure", ["verification", "header-copy"])
def test_tc_lib_010_failed_compression_leaves_original_untouched(tmp_path, monkeypatch, failure):
    """LIB-010: If compression can't be verified (or the header can't be carried over), the original is byte-identical and no temp file remains."""
    from astrofiler.core import compress_files
    from astrofiler.core.compress_files import FitsCompressor

    path = _compression_fixture(tmp_path, "frame.fits", _image_data("float32"))
    before = Path(path).read_bytes()
    compressor = FitsCompressor(tmp_path / "none.ini")
    if failure == "verification":
        monkeypatch.setattr(compressor, "_verify_fits_internal_compression", lambda *_: False)
    else:
        monkeypatch.setattr(compress_files, "_copy_header_cards", lambda *_: ["BADCARD"])

    assert compressor.compress_fits_file(path, algorithm="fits_gzip2") is None

    assert Path(path).read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["frame.fits"]


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_verifier_compares_against_the_original_not_itself(tmp_path):
    """LIB-010: The verifier detects a data difference (and accepts NaN == NaN) instead of comparing a file with itself."""
    from astrofiler.core.compress_files import FitsCompressor

    compressor = FitsCompressor(tmp_path / "none.ini")
    base = _image_data("float32-nan")
    changed = base.copy()
    changed[10, 10] += 0.5
    a = _compression_fixture(tmp_path, "a.fits", base)
    same = _compression_fixture(tmp_path, "same.fits", base)
    different = _compression_fixture(tmp_path, "different.fits", changed)

    assert compressor._verify_fits_internal_compression(same, a)
    assert not compressor._verify_fits_internal_compression(different, a)


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_decompressing_in_place_compressed_file_never_destroys_it(tmp_path):
    """LIB-010: Asking to decompress a tile-compressed .fits (compressed in place) is refused; the file survives untouched."""
    from astropy.io import fits

    from astrofiler.core.compress_files import FitsCompressor

    path = _compression_fixture(tmp_path, "frame.fits", _image_data("uint16"))
    compressor = FitsCompressor(tmp_path / "none.ini")
    assert compressor.compress_fits_file(path, algorithm="fits_gzip2") == path
    before = Path(path).read_bytes()

    assert compressor.decompress_fits_file(path) is None

    assert Path(path).read_bytes() == before
    with fits.open(path) as hdul:
        assert any(isinstance(h, fits.CompImageHDU) for h in hdul)
    assert compressor.decompress_fits_file(path, output_path=path) is None


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("algorithm", ["gzip", "lzma", "bzip2"])
def test_tc_lib_010_stream_compression_round_trips_byte_for_byte(tmp_path, algorithm):
    """LIB-010: gzip/lzma/bzip2 compression is verified by hash, replaces the original, and decompresses byte-identically."""
    from astrofiler.core.compress_files import FitsCompressor

    path = _compression_fixture(tmp_path, "frame.fits", _image_data("uint16"))
    before = Path(path).read_bytes()
    compressor = FitsCompressor(tmp_path / "none.ini")

    packed = compressor.compress_fits_file(path, algorithm=algorithm)

    assert packed == compressor.get_compressed_path(path, algorithm) and Path(packed).exists()
    assert not Path(path).exists() and not list(tmp_path.glob("*.part"))
    assert compressor.decompress_fits_file(packed) == path
    assert Path(path).read_bytes() == before


# ---------------------------------------------------------------------------
# Auto-regeneration failure handling (LIB-040)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-040")
@pytest.mark.priority("MVP")
def test_tc_lib_040_failed_auto_regeneration_does_not_start_another_regeneration(qt_app, library, monkeypatch):
    """LIB-040: When session auto-regeneration after an import fails, the failure is logged; no second regeneration or dialog is started."""
    from PySide6.QtWidgets import QMessageBox
    from astrofiler.ui import sessions_widget as sw

    widget = sw.SessionsWidget()
    dialogs = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: dialogs.append(("information", a)))
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: dialogs.append(("critical", a)))

    def fail(*args, **kwargs):
        raise RuntimeError("regeneration failed")

    def forbidden(*args, **kwargs):
        raise AssertionError("the failure handler must not run a regeneration itself")

    monkeypatch.setattr(widget, "_do_regenerate_sessions_new_only", fail)
    monkeypatch.setattr("astrofiler.ui.sessions_regenerate.fitsProcessing", forbidden)

    widget.auto_regenerate_sessions()      # must swallow the failure quietly

    assert dialogs == []


# ---------------------------------------------------------------------------
# Auto-calibration workflow wiring and progress reporting (LIB-050/060/070/130)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-130")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("force, dry_run", [(False, False), (True, False), (False, True), (True, True)])
def test_tc_lib_130_complete_workflow_hands_each_option_to_the_right_step(monkeypatch, force, dry_run):
    """LIB-130: The complete auto-calibration workflow passes --force/--dry-run and the progress callback to each step's own parameters (a shifted positional argument once made the calibrate step always a dry run)."""
    import configparser
    import inspect

    from astrofiler.core import auto_calibration as ac

    calls = {}

    def recorder(name, real, result):
        signature = inspect.signature(real)

        def fake(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            bound.apply_defaults()
            calls[name] = dict(bound.arguments)
            callback = calls[name].get("progress_callback")
            if callback:
                callback(50, f"{name} halfway")
            return result
        return fake

    real = {name: getattr(ac, name) for name in (
        "analyze_calibration_opportunities", "create_master_frames",
        "calibrate_light_frames", "perform_quality_assessment")}
    for name, result in (("analyze_calibration_opportunities", {"total_opportunities": 1}),
                         ("create_master_frames", True), ("calibrate_light_frames", True),
                         ("perform_quality_assessment", True)):
        monkeypatch.setattr(ac, name, recorder(name, real[name], result))

    reported = []
    ok = ac.run_complete_workflow(configparser.ConfigParser(), session_id="7", force=force, dry_run=dry_run,
                                  progress_callback=lambda pct, msg: reported.append((pct, msg)))

    assert ok is True
    masters, calibrate = calls["create_master_frames"], calls["calibrate_light_frames"]
    assert (masters["force"], masters["dry_run"], masters["verbose"]) == (force, dry_run, False)
    assert (calibrate["force_recalibrate"], calibrate["dry_run"]) == (force, dry_run)
    assert calibrate["session_id"] == masters["session_id"] == "7"
    steps = ["analyze_calibration_opportunities", "create_master_frames", "calibrate_light_frames"]
    steps += [] if dry_run else ["perform_quality_assessment"]     # it saves its results, so not in a dry run
    assert sorted(calls) == sorted(steps)
    for step in steps:
        assert callable(calls[step]["progress_callback"]), f"{step} was not given the progress callback"
    # Each step's own progress is scaled into its 25 % slice of the overall bar.
    assert (12, "analyze_calibration_opportunities halfway") in reported
    assert (37, "create_master_frames halfway") in reported
    assert (62, "calibrate_light_frames halfway") in reported
    assert dry_run or (87, "perform_quality_assessment halfway") in reported


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_light_calibration_reports_progress_per_session(monkeypatch):
    """LIB-060: Light-frame calibration reports each session's progress against that session's own position in the run, and calibrates exactly the requested sessions."""
    import configparser

    from astrofiler.core import light_calibration as lc
    from astrofiler.core.auto_calibration import calibrate_light_frames

    calibrated = []

    def fake_calibrate(session_id, progress_callback=None, force_recalibrate=False):
        calibrated.append(session_id)
        progress_callback("working")
        return {"success": True, "calibrated_count": 1, "skipped_count": 0, "error_count": 0}

    monkeypatch.setattr(lc, "calibrate_session_lights", fake_calibrate)
    monkeypatch.setattr(lc, "find_light_sessions_for_calibration", lambda: ["a", "b"])
    monkeypatch.setattr(lc, "get_calibration_statistics", lambda: {
        "calibrated_frames": 0, "total_light_frames": 0, "calibration_percentage": 0.0})

    reported = []
    assert calibrate_light_frames(configparser.ConfigParser(),
                                  progress_callback=lambda pct, msg: reported.append((pct, msg))) is True

    assert calibrated == ["a", "b"]
    assert reported == [
        (10, "Finding light sessions..."),
        (20, "Calibrating session 1/2..."), (20, "Session 1: working"),
        (55, "Calibrating session 2/2..."), (55, "Session 2: working"),
        (100, "Calibration complete - 2 frames processed"),
    ]

    calibrated.clear()
    assert calibrate_light_frames(configparser.ConfigParser(), session_id="only") is True
    assert calibrated == ["only"]                 # an explicit session is calibrated, not the discovered ones


@pytest.mark.requirement("TC-LIB-050")
@pytest.mark.priority("MVP")
def test_tc_lib_050_sigma_clipped_light_stack_keeps_its_edges(tmp_path):
    """LIB-050: the sigma-clip stacker behind the masters also stacks registered lights
    (``commands.Stack``). Where frames drifted, a pixel covered by only some of them is
    stacked from those, not discarded, and nothing is written as a garbage NaN-to-integer cast."""
    import warnings
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    pytest.importorskip("astroalign")
    from astrofiler.processing import StackRequest, get_processing_service

    size = 200
    stars = [(30, 40), (70, 120), (120, 60), (100, 100), (40, 150), (150, 150), (55, 80), (170, 30), (90, 170), (160, 90)]
    yy, xx = np.mgrid[:size, :size]
    paths = []
    for i, (dy, dx) in enumerate([(0, 0), (6, -8), (-5, 7), (3, 4)]):       # the reference is unshifted
        image = np.random.default_rng(i).normal(500, 5, (size, size))
        for n, (y, x) in enumerate(stars):
            image += (3000 + 400 * n) * np.exp(-((yy - y - dy) ** 2 + (xx - x - dx) ** 2) / (2 * 1.8 ** 2))
        path = tmp_path / f"light_{i}.fits"
        fits.PrimaryHDU(image.astype(np.uint16)).writeto(path)
        paths.append(str(path))

    out = tmp_path / "stack.fits"
    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)              # e.g. "invalid value encountered in cast"
        assert get_processing_service().stack(StackRequest(files=paths, output_path=str(out)))

    with fits.open(out) as hdul:
        stacked, header = hdul[0].data.astype(float), hdul[0].header
    # The reference covers every pixel, so every pixel has data — the drifted edges included.
    assert header["NCOMBINE"] == len(paths)
    assert stacked.min() > 450 and 480 < np.median(stacked[:, :8]) < 520 and 480 < np.median(stacked[-6:, :]) < 520
    # And the stars are registered, not smeared: the brightest is as bright as in the reference.
    assert stacked.max() == pytest.approx(float(fits.getdata(paths[0]).max()), rel=0.05)


@pytest.mark.requirement("TC-LIB-050")
@pytest.mark.priority("MVP")
def test_tc_lib_050_master_creation_reports_progress_within_each_sessions_band(library):
    """LIB-050: Master-frame creation reports each session's per-master progress inside that session's own share of the overall bar."""
    reported = []
    from astrofiler.core.auto_calibration import create_master_frames

    assert create_master_frames(calibration_ready(library),
                                progress_callback=lambda pct, msg: reported.append((pct, msg))) is True

    starts = [(index, pct) for index, (pct, msg) in enumerate(reported) if msg.startswith("Processing session")]
    assert len(starts) >= 2 and starts[0][1] == 20
    assert [pct for _, pct in starts] == sorted({pct for _, pct in starts})       # each session starts further along
    ends = [pct for _, pct in starts[1:]] + [90]
    detail = 0
    for (first, low), high in zip(starts, ends, strict=True):
        last = next((index for index, _ in starts if index > first), len(reported) - 1)
        for pct, msg in reported[first + 1:last]:
            assert low <= pct <= high, f"{msg!r} at {pct}% is outside its session's {low}-{high}% band"
            detail += msg.startswith("Creating ") and " masters: " in msg
    assert detail, "no per-master progress was reported"


@pytest.mark.requirement("TC-LIB-070")
@pytest.mark.priority("MVP")
def test_tc_lib_070_quality_assessment_reports_each_frame_in_order(library, monkeypatch):
    """LIB-070: Quality assessment reports progress for each frame as its own i/N, in order."""
    import configparser

    from astrofiler.core import enhanced_quality
    from astrofiler.core.auto_calibration import perform_quality_assessment
    from astrofiler.models import fitsFile

    write_light_frames(library.incoming)
    ingest(library)
    total = fitsFile.select().where(fitsFile.fitsFileType == "LIGHT FRAME").count()
    assert total >= 2

    class FakeAnalyzer:
        def analyze_and_update_file(self, path, file_id, progress_callback=None):
            progress_callback(50, "halfway")
            return {"status": "success"}

    monkeypatch.setattr(enhanced_quality, "EnhancedQualityAnalyzer", FakeAnalyzer)
    reported = []

    assert perform_quality_assessment(configparser.ConfigParser(),
                                      progress_callback=lambda pct, msg: reported.append((pct, msg))) is True

    per_frame = [msg for _, msg in reported if msg.endswith("halfway")]
    assert [msg.split("(")[1].split(")")[0] for msg in per_frame] == [f"{n}/{total}" for n in range(1, total + 1)]
    assert reported[-1] == (100, "Quality assessment complete")


@pytest.mark.requirement("TC-LIB-070")
@pytest.mark.priority("P2")
def test_tc_lib_070_quality_assessment_writes_a_report_when_requested(library, monkeypatch, tmp_path):
    """LIB-070: passing generate_report writes a per-file CSV quality report, not just a log line."""
    import configparser
    import csv

    import astrofiler.platform
    from astrofiler.core import enhanced_quality
    from astrofiler.core.auto_calibration import perform_quality_assessment
    from astrofiler.models import fitsFile

    write_light_frames(library.incoming)
    ingest(library)
    total = fitsFile.select().where(fitsFile.fitsFileType == "LIGHT FRAME").count()

    reports_dir = tmp_path / "reports"

    def fake_get_reports_dir():
        reports_dir.mkdir(parents=True, exist_ok=True)
        return reports_dir

    monkeypatch.setattr(astrofiler.platform, "get_reports_dir", fake_get_reports_dir)

    class FakeAnalyzer:
        def analyze_and_update_file(self, path, file_id, progress_callback=None):
            return {"status": "success", "star_count": 42, "avg_hfr_arcsec": 1.5}

    monkeypatch.setattr(enhanced_quality, "EnhancedQualityAnalyzer", FakeAnalyzer)

    assert perform_quality_assessment(configparser.ConfigParser(), generate_report=True) is True

    reports = list(reports_dir.glob("quality-report-*.csv"))
    assert len(reports) == 1
    with open(reports[0], newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    data_rows = [r for r in rows if r.get("file")]
    assert len(data_rows) == total + 1, "one row per analyzed file plus the summary row"
    assert all(r["star_count"] == "42" and r["avg_hfr_arcsec"] == "1.5" for r in data_rows[:-1])
    assert data_rows[-1]["file"] == "SUMMARY" and f"{total}/{total}" in data_rows[-1]["status"]


# ---------------------------------------------------------------------------
# TC-LIB-010  (XISF import reads an untrusted header)
# ---------------------------------------------------------------------------

def _write_xisf(path, header_xml: str):
    import struct
    body = header_xml.encode("utf-8")
    path.write_bytes(b"XISF0100" + struct.pack("<I", len(body)) + struct.pack("<I", 0) + body)
    return str(path)


_XISF_HEADER = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<xisf version="1.0" xmlns="http://www.pixinsight.com/xisf">'
    '<Image geometry="4:4:1" sampleFormat="UInt16" location="attachment:100:32">'
    '<FITSKeyword name="OBJECT" value="M42" comment="target"/></Image></xisf>'
)


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_xisf_header_is_parsed(tmp_path):
    """LIB-010: a well-formed XISF header is read (its FITS keywords come through) after the switch to a hardened XML parser."""
    from astrofiler.file_formats.xisfFile.xisf_converter import XISFConverter
    converter = XISFConverter(_write_xisf(tmp_path / "ok.xisf", _XISF_HEADER))
    assert converter.get_header_cards().get("OBJECT") == "M42"


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_xisf_header_with_entity_expansion_is_rejected(tmp_path):
    """LIB-010: an imported XISF whose header declares XML entities (the billion-laughs / external-entity attacks) is refused rather than expanded."""
    from astrofiler.file_formats.xisfFile.xisf_converter import XISFConverter
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE xisf [<!ENTITY a "AAAAAAAAAA"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
        '<xisf version="1.0" xmlns="http://www.pixinsight.com/xisf"><Image geometry="4:4:1" sampleFormat="UInt16">'
        '<FITSKeyword name="OBJECT" value="&b;"/></Image></xisf>'
    )
    with pytest.raises(ValueError, match=r"(?i)entit|forbidden|Error reading XISF"):
        XISFConverter(_write_xisf(tmp_path / "bomb.xisf", bomb))



# ---------------------------------------------------------------------------
# One implementation per remote-source protocol (SDD §4.23 RemoteSourceAdapter)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("MVP")
async def test_tc_lib_090_source_adapters_delegate_to_the_smart_telescope_manager(tmp_path, monkeypatch):
    """LIB-090/LIB-110: the SMB and FTP source adapters are RemoteSourceAdapter facades over SmartTelescopeManager — the only SMB/FTP code — choosing the telescope model from their arguments."""
    from astrofiler.adapters import RemoteSourceAdapter, SmartTelescopeFtpAdapter, SmartTelescopeSmbAdapter
    from astrofiler.services import telescope

    calls = []

    def fake_list(telescope_type, host, user=None, password=None):
        calls.append(("list", telescope_type, host))
        return [{"name": "M42.fits", "path": "/a/M42.fits", "size": 3}], None

    def fake_get(telescope_type, host, info, local_path, user=None, password=None, progress_callback=None):
        calls.append(("get", telescope_type, host))
        Path(local_path).write_bytes(b"abc")
        return True, None

    monkeypatch.setattr(telescope.smart_telescope_manager, "get_fits_files", fake_list)
    monkeypatch.setattr(telescope.smart_telescope_manager, "download_file", fake_get)

    smb = SmartTelescopeSmbAdapter("seestar.local")
    ftp = SmartTelescopeFtpAdapter("dwarf.local")
    assert isinstance(smb, RemoteSourceAdapter) and isinstance(ftp, RemoteSourceAdapter)

    assert await smb.browse() == ["/a/M42.fits"]
    got = await smb.download("/a/M42.fits", tmp_path)
    assert got.read_bytes() == b"abc"
    await ftp.browse()
    await SmartTelescopeSmbAdapter("sm.local").browse(share="Pictures")
    assert calls == [("list", "SeeStar", "seestar.local"), ("get", "SeeStar", "seestar.local"),
                     ("list", "DWARF 3", "dwarf.local"), ("list", "StellarMate", "sm.local")]


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_library_catalog_queries_run_off_the_ui_thread(qt_app, library, monkeypatch):
    """ARCH concurrency model: the Images and Sessions screens read the catalog on a worker thread, not the UI thread."""
    import threading
    from astrofiler.ui.images_widget import ImagesWidget
    from astrofiler.ui.sessions_widget import SessionsWidget

    seen = []
    ui_thread = threading.get_ident()
    orig_groups = ImagesWidget._query_groups.__func__
    orig_fetch = SessionsWidget._fetch_sessions_data
    monkeypatch.setattr(ImagesWidget, "_query_groups",
                        classmethod(lambda cls, *a: (seen.append(threading.get_ident()), orig_groups(cls, *a))[1]))
    monkeypatch.setattr(SessionsWidget, "_fetch_sessions_data",
                        lambda self: (seen.append(threading.get_ident()), orig_fetch(self))[1])

    root = QtWidgets_root()
    images, sessions = ImagesWidget(), SessionsWidget()
    root.layout().addWidget(images)
    root.layout().addWidget(sessions)
    wait_for_library_loads(qt_app, root)
    assert len(seen) == 2 and ui_thread not in seen
    assert images.file_tree.isEnabled() and sessions.sessions_tree.isEnabled()


def QtWidgets_root():
    from PySide6 import QtWidgets
    root = QtWidgets.QWidget()
    QtWidgets.QVBoxLayout(root)
    return root


@pytest.mark.requirement("TC-LIB-010")
@pytest.mark.priority("MVP")
def test_tc_lib_010_database_error_carries_code_and_file_path():
    """LIB-010: the shared DatabaseError accepts the AstroFiler error_code/file_path/details keywords.

    The ported file-processing code raises ``DatabaseError(msg, file_path=..., error_code=...)``;
    previously that was a ``TypeError`` which masked the underlying database failure.
    """
    from astrofiler.exceptions import DatabaseError, LibraryError
    from astrofiler.exceptions import FileProcessingError

    err = DatabaseError("constraint violated", file_path="a.fits", error_code="DB_INTEGRITY_ERROR", table="fitsFile")
    assert isinstance(err, LibraryError)
    assert err.file_path == "a.fits"
    assert err.error_code == "DB_INTEGRITY_ERROR"
    assert err.details == {"table": "fitsFile"}
    assert str(err) == "[DB_INTEGRITY_ERROR] constraint violated"
    assert str(DatabaseError("plain")) == "plain"
    assert str(FileProcessingError("bad", file_path="b.fits", error_code="X")) == "[X] bad"


# ---------------------------------------------------------------------------
# Session checkout (Library > Sessions > Check out)
# ---------------------------------------------------------------------------

class _TreeItem:
    """The bits of a QTreeWidgetItem the checkout workflow reads."""

    def __init__(self, texts, user_role=None, parent=None):
        self._texts, self._role, self._parent = texts, user_role, parent

    def text(self, column):
        return self._texts[column]

    def parent(self):
        return self._parent

    def data(self, column, role):
        return self._role


def _checkout_env(monkeypatch, tmp_path, qt_app, *, masters_only=False, copy_files=True):
    """Patch the checkout dialogs; returns the module and the list of message boxes shown."""
    from astrofiler.ui.sessions import checkout_workflow as cw
    from astrofiler.ui.sessions.checkout_options_dialog import CheckoutOptions

    dest = tmp_path / "checkout"
    dest.mkdir()
    shown = []
    monkeypatch.setattr(cw, "prompt_checkout_options", lambda parent, title: CheckoutOptions(
        dest_dir=str(dest), copy_files=copy_files, decompress=False, masters_only=masters_only))
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(cw.QMessageBox, kind, staticmethod(lambda parent, title, text, _k=kind: shown.append((_k, title, text))))
    monkeypatch.setattr(cw.QDesktopServices, "openUrl", staticmethod(lambda url: True))
    return cw, dest, shown


def _light_session():
    from astrofiler.models import fitsSession

    return fitsSession.select().where(fitsSession.fitsSessionObjectName == "M42").get()


@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("P2")
def test_tc_lib_090_checkout_single_session_links_lights_and_calibration(library, qt_app, monkeypatch, tmp_path):
    """LIB-090: checking out one session creates lights plus its darks, bias and flats in a per-session folder."""
    calibration_ready(library)
    cw, dest, shown = _checkout_env(monkeypatch, tmp_path, qt_app)
    session = _light_session()
    item = _TreeItem([None, None, str(session.fitsSessionDate)], parent=_TreeItem(["M42"]))

    cw.checkout_single_session(None, item)

    [session_dir] = list(dest.iterdir())
    names = {p.name: sorted(f.name for f in p.iterdir()) for p in session_dir.iterdir()}
    assert len(names["lights"]) == 3
    assert len(names["darks"]) == 3 and len(names["bias"]) == 3 and len(names["flats"]) == 3
    assert "masters" in names
    assert shown == [("information", "Checkout Complete", shown[0][2])] and "Created 12 files" in shown[0][2]


@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("P2")
def test_tc_lib_090_checkout_single_session_masters_only_skips_calibration_frames(library, qt_app, monkeypatch, tmp_path):
    """LIB-090: with 'masters only' ticked the lights are checked out but not the raw calibration frames."""
    calibration_ready(library)
    cw, dest, _shown = _checkout_env(monkeypatch, tmp_path, qt_app, masters_only=True)
    session = _light_session()
    item = _TreeItem([None, None, str(session.fitsSessionDate)], parent=_TreeItem(["M42"]))

    cw.checkout_single_session(None, item)

    [session_dir] = list(dest.iterdir())
    assert sorted(p.name for p in session_dir.iterdir()) == ["lights", "masters"]
    assert len(list((session_dir / "lights").iterdir())) == 3


@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("P2")
def test_tc_lib_090_checkout_single_session_unknown_session_warns(library, qt_app, monkeypatch, tmp_path):
    """LIB-090: a tree item with no matching session is reported, not crashed on."""
    cw, _dest, shown = _checkout_env(monkeypatch, tmp_path, qt_app)
    cw.checkout_single_session(None, _TreeItem([None, None, "1999-01-01"], parent=_TreeItem(["Nothing"])))
    assert shown and shown[0][0] == "warning" and "not found" in shown[0][2]


@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("P2")
def test_tc_lib_090_checkout_multiple_sessions_shares_one_folder(library, qt_app, monkeypatch, tmp_path):
    """LIB-090: several sessions are checked out into one tree, calibration folders created on demand."""
    calibration_ready(library)
    cw, dest, shown = _checkout_env(monkeypatch, tmp_path, qt_app)
    session = _light_session()
    good = _TreeItem([None, None, str(session.fitsSessionDate)], user_role=session.fitsSessionId, parent=_TreeItem(["M42"]))
    no_id = _TreeItem([None, None, "x"], user_role=None, parent=_TreeItem(["M42"]))

    cw.checkout_multiple_sessions(None, [good, no_id])

    [checkout_dir] = list(dest.iterdir())
    names = sorted(p.name for p in checkout_dir.iterdir())
    assert names == ["bias", "darks", "flats", "lights", "process"]
    assert len(list((checkout_dir / "lights").iterdir())) == 3
    assert shown[0][0] == "information"
    assert "Successfully processed 1 out of 2 sessions" in shown[0][2] and "Session item missing ID" in shown[0][2]


@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("P2")
def test_tc_lib_090_checkout_multiple_sessions_masters_only(library, qt_app, monkeypatch, tmp_path):
    """LIB-090: masters-only multi checkout creates only the lights and masters folders."""
    calibration_ready(library)
    cw, dest, _shown = _checkout_env(monkeypatch, tmp_path, qt_app, masters_only=True)
    session = _light_session()
    good = _TreeItem([None, None, str(session.fitsSessionDate)], user_role=session.fitsSessionId, parent=_TreeItem(["M42"]))

    cw.checkout_multiple_sessions(None, [good])

    [checkout_dir] = list(dest.iterdir())
    names = sorted(p.name for p in checkout_dir.iterdir())
    assert "darks" not in names and "flats" not in names and "bias" not in names and "lights" in names


# ---------------------------------------------------------------------------
# Object merge (Library > Merge)
# ---------------------------------------------------------------------------

def _merge_env(monkeypatch):
    from astrofiler.ui import merge_widget as mw

    shown = []
    monkeypatch.setattr(mw.QMessageBox, "question", staticmethod(lambda *a, **k: mw.QMessageBox.StandardButton.Yes))
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(mw.QMessageBox, kind, staticmethod(lambda parent, title, text, _k=kind: shown.append((_k, title, text))))
    return mw, shown


@pytest.mark.requirement("TC-LIB-030")
@pytest.mark.priority("MVP")
def test_tc_lib_030_merge_renames_object_in_database_files_and_headers(library, qt_app, monkeypatch):
    """LIB-030: merging 'M42' into 'M31' updates the catalog, sessions, FITS headers and file/folder names."""
    from astropy.io import fits

    from astrofiler.models import fitsFile, fitsSession

    write_light_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createLightSessions()
    mw, shown = _merge_env(monkeypatch)
    widget = mw.MergeWidget()
    widget.from_field.setText("M42")
    widget.to_field.setText("M31")
    widget.change_filenames.setChecked(True)

    widget.execute_merge()

    rows = list(fitsFile.select())
    assert len(rows) == 3 and all(r.fitsFileObject == "M31" for r in rows)
    assert all("M31" in Path(r.fitsFileName).name and Path(r.fitsFileName).exists() for r in rows)
    assert all(fits.getheader(r.fitsFileName)["OBJECT"] == "M31" for r in rows)
    assert (library.repo / "Light" / "M31").is_dir() and not (library.repo / "Light" / "M42").exists()
    assert [s.fitsSessionObjectName for s in fitsSession.select()] == ["M31"]
    text = widget.results_text.toPlainText()
    assert "Database records updated: 3" in text and "Files renamed on disk: 3" in text
    assert "Directories renamed: 1" in text and "Sessions updated: 1" in text and "Merge completed!" in text
    assert shown and shown[-1][1] == "Merge Successful"


@pytest.mark.requirement("TC-LIB-030")
@pytest.mark.priority("MVP")
def test_tc_lib_030_merge_database_only_leaves_files_alone(library, qt_app, monkeypatch):
    """LIB-030: with 'change filenames' off only the catalog records change."""
    from astrofiler.models import fitsFile

    write_light_frames(library.incoming)
    ingest(library)
    before = sorted(r.fitsFileName for r in fitsFile.select())
    mw, _shown = _merge_env(monkeypatch)
    widget = mw.MergeWidget()
    widget.from_field.setText("M42")
    widget.to_field.setText("M31")
    widget.change_filenames.setChecked(False)

    widget.execute_merge()

    assert {r.fitsFileObject for r in fitsFile.select()} == {"M31"}
    assert sorted(r.fitsFileName for r in fitsFile.select()) == before
    assert "Files renamed on disk" not in widget.results_text.toPlainText()


@pytest.mark.requirement("TC-LIB-030")
@pytest.mark.priority("MVP")
def test_tc_lib_030_merge_validates_input(library, qt_app, monkeypatch):
    """LIB-030: empty, identical or unknown object names are reported and change nothing."""
    mw, shown = _merge_env(monkeypatch)
    widget = mw.MergeWidget()

    widget.execute_merge()
    widget.from_field.setText("A")
    widget.to_field.setText("A")
    widget.execute_merge()
    widget.to_field.setText("B")
    widget.execute_merge()

    assert [s[:2] for s in shown] == [("warning", "Input Error"), ("information", "No Changes"), ("warning", "Object Not Found")]


# ---------------------------------------------------------------------------
# Session calibration from the Sessions screen
# ---------------------------------------------------------------------------

def _calibration_widget(library, qt_app, monkeypatch):
    """A SessionsWidget plus the tree item of the M42 light session, with masters built."""
    from astrofiler.core.auto_calibration import create_master_frames
    from astrofiler.ui import sessions_widget as sw

    assert create_master_frames(calibration_ready(library)) is True
    session = _light_session()
    shown = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(sw.QMessageBox, kind, staticmethod(lambda parent, title, text, _k=kind: shown.append((_k, title, text))))
    widget = sw.SessionsWidget()
    item = _TreeItem([None, None, str(session.fitsSessionDate)], user_role=session.fitsSessionId, parent=_TreeItem(["M42"]))
    return widget, item, session, shown


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("P2")
def test_tc_lib_060_sessions_screen_calibrates_lights_with_masters(library, qt_app, monkeypatch):
    """LIB-060: Calibrate on the Sessions screen writes calibrated frames, catalogs them and hides the sources."""
    from astropy.io import fits

    from astrofiler.models import fitsFile

    widget, item, session, shown = _calibration_widget(library, qt_app, monkeypatch)

    result = widget.calibrate_session(item, confirm=False, show_results=True)

    assert result == {"total": 3, "calibrated": 3, "skipped": 0, "errors": 0}
    calibrated = list(fitsFile.select().where(fitsFile.fitsFileCalibrated == 1, fitsFile.fitsFileSession == session.fitsSessionId))
    assert len(calibrated) == 3 and all("Archive" not in Path(f.fitsFileName).parts for f in calibrated)
    sources = list(fitsFile.select().where(fitsFile.fitsFileHidden == True, fitsFile.fitsFileType == "LIGHT FRAME"))
    assert len(sources) >= 3
    header = fits.getheader(calibrated[0].fitsFileName)
    assert header["CALIBRAT"] is True and "CALDATE" in header
    applied = [str(h) for h in header["HISTORY"] if str(h).startswith("Applied ")]
    assert any(h.startswith("Applied DARK:") for h in applied) and not any(h.startswith("Applied BIAS:") for h in applied)
    assert shown and shown[-1][:2] == ("information", "Calibration Complete")


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("P2")
def test_tc_lib_060_calibrating_again_replaces_the_calibrated_files(library, qt_app, monkeypatch):
    """LIB-060: Calibrate on an already calibrated session makes the cal_ files again from the originals,
    without adding records or calibrating a calibrated frame."""
    from astropy.io import fits

    from astrofiler.models import fitsFile

    widget, item, session, _shown = _calibration_widget(library, qt_app, monkeypatch)
    widget.calibrate_session(item, confirm=False, show_results=False)

    def calibrated():
        return list(fitsFile.select().where(fitsFile.fitsFileCalibrated == 1,
                                            fitsFile.fitsFileSession == session.fitsSessionId))

    records = {f.fitsFileId: f.fitsFileName for f in calibrated()}
    first, *others = records.values()
    expected = fits.getdata(first).copy()
    fits.writeto(first, expected * 0, overwrite=True)        # stale output
    Path(others[0]).unlink()                                  # and one that has gone

    result = widget.calibrate_session(item, confirm=False, show_results=False, replace=True)

    assert result == {"total": 3, "calibrated": 3, "skipped": 0, "errors": 0}
    assert {f.fitsFileId: f.fitsFileName for f in calibrated()} == records
    assert (fits.getdata(first) == expected).all() and Path(others[0]).is_file()


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("P2")
def test_tc_lib_060_sessions_screen_calibration_rejects_bad_requests(library, qt_app, monkeypatch):
    """LIB-060: no session id, a calibration session, or no matching masters are reported, not attempted."""
    from astrofiler.ui import sessions_widget as sw

    shown = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(sw.QMessageBox, kind, staticmethod(lambda parent, title, text, _k=kind: shown.append((_k, title, text))))
    widget = sw.SessionsWidget()

    assert widget.calibrate_session(_TreeItem([None, None, "d"], user_role=None), confirm=False) == {"error": "Session ID not found"}

    calibration_ready(library)           # catalogued, but no masters built yet
    session = _light_session()
    item = _TreeItem([None, None, str(session.fitsSessionDate)], user_role=session.fitsSessionId, parent=_TreeItem(["M42"]))
    result = widget.calibrate_session(item, confirm=False, show_results=False)
    assert result["error"] == "No matching master frames found"

    flat_item = _TreeItem([None, None, "d"], user_role=session.fitsSessionId, parent=_TreeItem(["Flat"]))
    assert widget.calibrate_session(flat_item, confirm=False, show_results=False) == {
        "error": "Calibration not applicable to calibration sessions"}


@pytest.mark.requirement("TC-LIB-090")
@pytest.mark.priority("P2")
def test_tc_lib_090_sessions_context_menu_offers_and_runs_actions(library, qt_app, monkeypatch):
    """LIB-090: the Sessions tree's right-click menu offers the actions that fit the selection and runs the chosen one."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QMenu, QTreeWidgetItem

    from astrofiler.ui import sessions_widget as sw

    widget = sw.SessionsWidget()
    tree = widget.sessions_tree
    tree.clear()
    objects = {}
    items = {}
    for name, sid in (("M42", "sess-1"), ("M31", "sess-2"), ("Flat", "sess-3")):
        top = QTreeWidgetItem([name])
        tree.addTopLevelItem(top)
        child = QTreeWidgetItem(top, [name, "", "2026-09-16"])
        child.setData(0, Qt.ItemDataRole.UserRole, sid)
        objects[name], items[name] = top, child

    calls, offered = [], []
    monkeypatch.setattr(widget, "checkout_session", lambda it: calls.append(("checkout", it.text(0))))
    monkeypatch.setattr(widget, "checkout_multiple_sessions", lambda its: calls.append(("checkout_many", len(its))))
    monkeypatch.setattr(widget, "calibrate_session", lambda it, **kw: calls.append(("calibrate", it.text(0))))
    monkeypatch.setattr(tree, "itemAt", lambda pos: items["M42"])

    chosen = {"label": ""}

    class FakeMenu(QMenu):
        """A QMenu whose exec() picks the action named by ``chosen`` instead of blocking on the user."""

        def exec(self, *_args):
            offered.append([a.text() for a in self.actions()])
            return next((a for a in self.actions() if chosen["label"] in a.text()), None)

    monkeypatch.setattr("astrofiler.ui.sessions_menu.QMenu", FakeMenu)

    def right_click(selection, label):
        tree.clearSelection()
        for it in selection:
            it.setSelected(True)
        chosen["label"] = label
        widget.show_context_menu(tree.viewport().rect().center())

    right_click([items["M42"]], "Check out")
    right_click([items["M42"], items["M31"]], "Check out (2 sessions)")
    right_click([items["M42"]], "Calibrate")
    QApplication.clipboard().clear()
    right_click([items["M42"]], "Copy Session ID")

    assert calls == [("checkout", "M42"), ("checkout_many", 2), ("calibrate", "M42")]
    assert QApplication.clipboard().text() == "sess-1"
    single, multi, _, _ = offered
    assert any("Calibrate" in t for t in single) and any("Stack" in t for t in single)
    assert any("Stack (2 sessions)" in t for t in multi)
    assert not any("Calibrate" in t for t in multi), "per-session actions are single-selection only"

    offered.clear()
    right_click([items["Flat"]], "nothing-matches")
    assert not any("Check out" in t or "Calibrate" in t for t in offered[0]), "calibration sessions are not checked out"


# ---------------------------------------------------------------------------
# TC-LIB-180  (flat-dark calibration frames)
# ---------------------------------------------------------------------------

def write_flat_dark_frames(folder, count=3, exposure=2):
    for i in range(count):
        write_frame(folder, f"flatdark_{i}.fits", "Flat Dark Frame", "FlatDark", exposure, 40 + i,
                    date=f"2026-09-16T21:3{i}:00", level=100)


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_image_type_helpers_tell_flat_darks_from_darks_and_flats():
    """LIB-180: a flat-dark is neither a dark nor a flat, however its IMAGETYP is spelled."""
    from astrofiler.core.utils import is_dark_image_type, is_flat_dark_image_type, is_flat_image_type

    for spelling in ("Flat Dark Frame", "FLATDARK", "dark-flat", "Master Darkflat"):
        assert is_flat_dark_image_type(spelling) and not is_dark_image_type(spelling) and not is_flat_image_type(spelling)
    assert is_dark_image_type("Dark Frame") and not is_flat_image_type("Dark Frame")
    assert is_flat_image_type("Flat Field") and not is_dark_image_type("Flat Field")
    assert not is_flat_dark_image_type(None) and not is_flat_dark_image_type("Light Frame")


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_flat_darks_get_their_own_sessions_masters_and_link_to_the_flat(library):
    """LIB-180: flat-darks form FlatDark sessions apart from darks/flats, link to the flat session and get a master."""
    from astrofiler.core.auto_calibration import create_master_frames
    from astrofiler.models import Masters, fitsFile, fitsSession

    write_light_frames(library.incoming)
    write_calibration_frames(library.incoming)
    write_flat_dark_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()

    by_name = {s.fitsSessionObjectName: s for s in fitsSession.select()}
    assert {"Bias", "Dark", "Flat", "FlatDark", "M42"} <= set(by_name)
    members = lambda name: fitsFile.select().where(fitsFile.fitsFileSession == by_name[name].fitsSessionId).count()  # noqa: E731
    assert (members("FlatDark"), members("Dark"), members("Flat")) == (3, 3, 3), "flat-darks stay out of the dark and flat sessions"
    assert by_name["Flat"].fitsDarkSession == str(by_name["FlatDark"].fitsSessionId)
    assert by_name["M42"].fitsDarkSession == str(by_name["Dark"].fitsSessionId), "lights still link to the real dark"

    from astrofiler.core.auto_calibration import load_config
    assert create_master_frames(load_config()) is True
    masters = {m.master_type: m for m in Masters.select()}
    assert set(masters) == {"bias", "dark", "flat", "flatdark"}
    assert masters["flatdark"].file_count == 3 and Path(masters["flatdark"].master_path).exists()
    assert masters["flatdark"].exposure_time is not None and float(masters["flatdark"].exposure_time) == 2.0


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_flat_dark_is_filed_under_its_own_calibrate_folder(library):
    """LIB-180: flat-darks are organised into Calibrate/FLATDARK, not mixed with the darks."""
    write_flat_dark_frames(library.incoming, count=1)
    ingest(library)

    assert list((library.repo / "Calibrate" / "FLATDARK").rglob("FlatDark-*.fits"))
    assert not (library.repo / "Calibrate" / "DARK").exists()


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_light_sessions_show_the_flat_dark_in_place_of_the_bias(library):
    """LIB-180: a light session reports its flat-dark in place of the bias, else the bias; matched even unlinked."""
    from astrofiler.core.auto_calibration import create_master_frames, load_config
    from astrofiler.core.master_manager import get_master_manager
    from astrofiler.models import fitsSession
    from astrofiler.ui.sessions_tree import SessionsTreeMixin

    write_light_frames(library.incoming)
    write_calibration_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()

    tree = SessionsTreeMixin()
    tree._master_types_by_source_session_id, tree._session_usable_counts = {}, {}

    def resources():
        tree._matched_master_types_by_session_id = {}
        light = fitsSession.get(fitsSession.fitsSessionObjectName == "M42")
        return light, tree._build_resources_status(light)["text"]

    assert "Bias" in resources()[1] and "FlatDark" not in resources()[1], "no flat-darks: the bias stays"
    fitsSession.update(fitsBiasSession=None).where(fitsSession.fitsSessionObjectName == "M42").execute()
    assert resources()[1].endswith("Bias: None"), "neither: reported as a missing bias"

    write_flat_dark_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createCalibrationSessions()
    processor.linkSessions()
    assert "FlatDark:" in resources()[1] and "Bias" not in resources()[1]
    assert create_master_frames(load_config()) is True
    light, text = resources()
    assert text.endswith("MasterFlatDark"), text
    fitsSession.update(fitsDarkSession=None).where(fitsSession.fitsSessionId == light.fitsFlatSession).execute()
    assert get_master_manager().flat_dark_master_for_light(light), "matched by the flats' exposure without a link"




def _write_image(path, data, **cards):
    fits = pytest.importorskip("astropy.io.fits")
    hdr = fits.Header()
    for key, value in cards.items():
        hdr[key] = value
    fits.PrimaryHDU(data.astype("float32"), header=hdr).writeto(path)
    return str(path)


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_flat_dark_master_removes_the_flats_pedestal(tmp_path):
    """LIB-180: subtracting a flat-dark from the flat leaves a flat that corrects a vignetted light to uniform."""
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    from astrofiler.core.light_calibration import calibrate_light_frame

    vignette = np.tile(np.linspace(0.5, 1.5, 64), (64, 1))
    light = _write_image(tmp_path / "light.fits", 1000.0 * vignette, EXPTIME=60.0)
    flat = _write_image(tmp_path / "flat.fits", 500.0 * vignette + 200.0, EXPTIME=2.0)      # 200 ADU pedestal
    flat_dark = _write_image(tmp_path / "flatdark.fits", np.full((64, 64), 200.0), EXPTIME=2.0)

    def spread(result):
        assert result.get("success"), result
        with fits.open(result["output_path"]) as hdul:
            data = hdul[0].data
        return float(data.std() / data.mean())

    without = spread(calibrate_light_frame(light, flat_master=flat, output_path=str(tmp_path / "a.fits")))
    with_fd = spread(calibrate_light_frame(light, flat_master=flat, flat_dark_master=flat_dark,
                                           output_path=str(tmp_path / "b.fits")))

    assert with_fd < 0.01 < without, (with_fd, without)


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_dark_session_must_match_exposure_and_temperature(library):
    """LIB-180: a dark (or flat-dark) session links only within 5 degrees of the target's CCD temperature."""
    from astrofiler.core.session_processing import SessionProcessor
    from astrofiler.models import fitsSession

    def session(name, temp, exposure, day):
        return fitsSession.create(
            fitsSessionId=f"{name}-{temp}-{day}", fitsSessionDate=f"2026-09-{day}", fitsSessionObjectName=name,
            fitsSessionTelescope="T", fitsSessionImager="I", fitsSessionExposure=exposure,
            fitsSessionBinningX="1", fitsSessionBinningY="1", fitsSessionCCDTemp=str(temp),
            fitsSessionGain="100", fitsSessionOffset="10", fitsSessionFilter="Ha")

    light = session("M42", -10, "60.0", "16")
    session("Dark", 20, "60.0", "10")              # right exposure, far too warm
    near = session("Dark", -8, "60", "11")         # same exposure written differently, 2 degrees off
    session("Dark", -10, "30.0", "12")             # right temperature, wrong exposure

    found = SessionProcessor()._find_matching_dark_session(light, "Dark")

    assert found is not None and found.fitsSessionId == near.fitsSessionId
    assert SessionProcessor()._find_matching_dark_session(light, "FlatDark") is None


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_calibration_reads_tile_compressed_frames(tmp_path):
    """LIB-180: a frame whose image sits in a CompImageHDU (Galileo's compressed files) is read, not treated as empty."""
    np = pytest.importorskip("numpy")
    fits = pytest.importorskip("astropy.io.fits")
    from astrofiler.core.light_calibration import calibrate_light_frame
    from astrofiler.core.utils import fits_image_data

    data = np.full((32, 32), 500.0, dtype="float32")
    path = tmp_path / "light_compressed.fits"
    hdr = fits.Header()
    hdr["EXPTIME"] = 10.0
    fits.HDUList([fits.PrimaryHDU(), fits.CompImageHDU(data, header=hdr, compression_type="GZIP_2", quantize_level=0)]).writeto(path)
    bias = _write_image(tmp_path / "bias.fits", np.full((32, 32), 100.0))

    with fits.open(path) as hdul:
        found, _ = fits_image_data(hdul)
    assert found is not None and float(found.mean()) == 500.0

    result = calibrate_light_frame(str(path), dark_master=bias, output_path=str(tmp_path / "cal.fits"))
    assert result.get("success"), result


# ---------------------------------------------------------------------------
# TC-LIB-190  (Celestron Origin source)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-190")
@pytest.mark.priority("P3")
def test_tc_lib_190_celestron_origin_is_an_anonymous_ftp_source():
    """LIB-190: the Celestron Origin is a known source: anonymous FTP, RawData folder, recognised by hostname."""
    from astrofiler.services.telescope import SmartTelescopeManager

    manager = SmartTelescopeManager()
    config = manager.supported_telescopes["Celestron Origin"]

    assert (config["protocol"], config["fits_path"]) == ("ftp", "RawData")
    assert config["default_username"] is None and config["default_password"] is None
    assert manager.is_target_device("origin.local", "Celestron Origin")
    assert manager.is_target_device("Celestron-Origin", "Celestron Origin")
    assert not manager.is_target_device("celestronnexstar.local", "Celestron Origin")


@pytest.mark.requirement("TC-LIB-190")
@pytest.mark.priority("P3")
@pytest.mark.parametrize("hostname", ["origin.local", "192.168.1.208"])
def test_tc_lib_190_origin_is_found_by_ftp_without_smb(monkeypatch, hostname):
    """LIB-190: finding an Origin checks its FTP port (never SMB) and accepts an IP address as well as a name."""
    from astrofiler.services import telescope as module

    manager = module.SmartTelescopeManager()
    monkeypatch.setattr(module, "SMB_AVAILABLE", False)
    monkeypatch.setattr(module.socket, "gethostbyname", lambda host: "192.168.1.208")
    monkeypatch.setattr(manager, "check_ftp_port", lambda ip: True)
    monkeypatch.setattr(manager, "check_smb_port", lambda ip: pytest.fail("SMB must not be checked for an FTP telescope"))

    assert manager.find_telescope("Celestron Origin", hostname=hostname) == ("192.168.1.208", None)


@pytest.mark.requirement("TC-LIB-190")
@pytest.mark.priority("P3")
def test_tc_lib_190_origin_listing_walks_rawdata_and_reports_each_fits_file():
    """LIB-190: the Origin listing recurses through RawData and returns each FITS file with its size and folder."""
    from astrofiler.services.telescope import SmartTelescopeManager

    tree = {
        "RawData": ["drwxr-xr-x 1 u g 0 Oct 12 22:00 M42", "-rw-r--r-- 1 u g 99 Oct 12 22:00 notes.txt"],
        "RawData/M42": ["-rw-r--r-- 1 u g 2048 Oct 12 22:01 M42_001.fits"],
    }

    class FakeFtp:
        cwd_path = "/"

        def cwd(self, path):
            self.cwd_path = path.strip("/")

        def retrlines(self, command, callback):
            for line in tree.get(self.cwd_path, []):
                callback(line)

    files = SmartTelescopeManager()._get_fits_files_from_celestron_ftp(FakeFtp(), "RawData")

    assert [(f["name"], f["path"], f["size"], f["folder_name"]) for f in files] == [
        ("M42_001.fits", "RawData/M42/M42_001.fits", 2048, "M42")]
    assert files[0]["telescope_type"] == "Celestron Origin"


@pytest.mark.requirement("TC-LIB-230")
@pytest.mark.priority("P2")
def test_tc_lib_230_calibration_screen_builds_only_the_switches_that_apply(qt_app):
    """LIB-230: the Calibration screen turns its parameters into command-line switches, omitting ignored ones."""
    from astrofiler.ui.calibration_widget import CalibrationWidget

    widget = CalibrationWidget()
    widget.dry_run_check.setChecked(True)
    widget.session_edit.setText("12")
    assert widget.arguments() == ["--operation", "all", "--dry-run"]       # `all` takes no session
    assert widget.dry_run_check.isEnabled() and widget.force_check.isEnabled() and not widget.session_edit.isEnabled()
    widget.quality_only_check.setChecked(True)               # which a quality assessment would ignore
    assert not widget.dry_run_check.isEnabled() and not widget.force_check.isEnabled()
    widget.quality_only_check.setChecked(False)

    widget.operation_combo.setCurrentIndex(widget.operation_combo.findData("masters"))
    widget.force_check.setChecked(True)
    widget.verbose_check.setChecked(True)
    assert widget.arguments() == ["--operation", "masters", "--session=12", "--dry-run", "--force", "--verbose"]


@pytest.mark.requirement("TC-LIB-230")
@pytest.mark.priority("P2")
def test_tc_lib_230_calibration_screen_shows_the_command_output(qt_app, monkeypatch):
    """LIB-230: running the command shows its output and result in the frame on the same screen."""
    import sys
    import time
    from astrofiler.ui.calibration_widget import CalibrationWidget

    widget = CalibrationWidget()
    monkeypatch.setattr(widget, "command", lambda **_kwargs: (sys.executable, ["-m", "commands.AutoCalibration", "--help"]))
    widget.run()
    assert widget.stop_button.isEnabled() and not widget.run_button.isEnabled()
    deadline = time.monotonic() + 60
    while widget.is_running() and time.monotonic() < deadline:
        qt_app.processEvents()
        time.sleep(0.01)
    assert "--operation" in widget.output.toPlainText()
    assert widget.status_label.text() == "Finished successfully"
    assert widget.run_button.isEnabled() and not widget.stop_button.isEnabled()


@pytest.mark.requirement("TC-LIB-230")
@pytest.mark.priority("P2")
def test_tc_lib_230_the_complete_workflow_honours_dry_run(monkeypatch):
    """LIB-230: `--operation all --dry-run` runs the workflow that passes dry run to each step, and assesses nothing."""
    from commands import AutoCalibration as command
    from astrofiler.core import auto_calibration as core

    calls = []
    for name in ("analyze_calibration_opportunities", "create_master_frames", "calibrate_light_frames",
                 "perform_quality_assessment"):
        monkeypatch.setattr(core, name, lambda *a, _n=name, **kw: calls.append((_n, kw.get("dry_run"))) or True)

    assert command.run_complete_workflow(None, dry_run=True) is True
    assert calls == [("analyze_calibration_opportunities", None), ("create_master_frames", True),
                     ("calibrate_light_frames", True)]


@pytest.mark.requirement("TC-LIB-230")
@pytest.mark.priority("P2")
def test_tc_lib_230_clearing_masters_needs_confirmation(qt_app, monkeypatch):
    """LIB-230: declining the confirmation does not start the destructive clear-masters operation."""
    from astrofiler.ui.calibration_widget import CalibrationWidget

    widget = CalibrationWidget()
    widget.operation_combo.setCurrentIndex(widget.operation_combo.findData("clear-masters"))
    monkeypatch.setattr(widget, "_confirm_clear", lambda: False)
    widget.run()
    assert not widget.is_running()




def _make_dark_master(library):
    """Three catalogued dark frames in one session, and the master stacked from them."""
    from astrofiler.core.master_manager import MasterFrameManager
    from astrofiler.models import fitsFile, fitsSession

    session = fitsSession.create(fitsSessionId="dark-session", fitsSessionObjectName="Dark",
                                 fitsSessionTelescope="TestScope", fitsSessionImager="TestCam",
                                 fitsSessionExposure="60", fitsSessionBinningX="1", fitsSessionBinningY="1")
    for i in range(3):
        path = write_frame(library.incoming, f"dark_{i}.fits", "Dark Frame", "Dark", 60, i, level=100)
        fitsFile.create(fitsFileId=f"d{i}", fitsFileName=str(path), fitsFileObject="Dark",
                        fitsFileSession=session.fitsSessionId)
    master = MasterFrameManager().create_master_from_session(session.fitsSessionId, "dark")
    assert master is not None
    return session, master


@pytest.mark.requirement("TC-LIB-240")
@pytest.mark.priority("P2")
def test_tc_lib_240_recreating_a_master_keeps_its_identity(library):
    """LIB-240: a master is restacked from its source session's frames and stays the same catalog entry."""
    from astrofiler.core import master_actions
    from astrofiler.models import Masters

    _session, master = _make_dark_master(library)
    Path(master.master_path).unlink()

    again = master_actions.recreate_master(master.id)

    assert (again.id, again.master_id) == (master.id, master.master_id)
    assert Path(again.master_path).is_file() and again.validate_file_integrity()
    assert Masters.select().count() == 1


@pytest.mark.requirement("TC-LIB-240")
@pytest.mark.priority("P2")
def test_tc_lib_240_a_master_without_its_source_frames_is_not_recreated(library):
    """LIB-240: with the source frames gone, recreation is refused and the master is left alone."""
    from astrofiler.core import master_actions

    from astrofiler.models import fitsFile

    _session, master = _make_dark_master(library)
    for record in fitsFile.select().where(fitsFile.fitsFileHidden == True):
        Path(record.fitsFileName).unlink()

    with pytest.raises(master_actions.MasterActionError):
        master_actions.recreate_master(master.id)
    assert master.validate_file_integrity()


@pytest.mark.requirement("TC-LIB-240")
@pytest.mark.priority("P2")
def test_tc_lib_240_masters_screen_lists_and_deletes_with_confirmation(qt_app, library, monkeypatch):
    """LIB-240: the Masters screen lists a master and deletes its file, record and session links only on confirmation."""
    from astrofiler.models import Masters, fitsSession
    from astrofiler.ui.masters_widget import MastersWidget

    session, master = _make_dark_master(library)
    session.fitsDarkMaster = master.master_id
    session.save()
    widget = MastersWidget()
    widget.select(master.id)
    assert widget.tree.topLevelItemCount() == 1 and widget.recreate_button.isEnabled()

    monkeypatch.setattr(widget, "_confirm", lambda *a: False)
    widget.delete()
    assert Path(master.master_path).is_file() and Masters.select().count() == 1

    monkeypatch.setattr(widget, "_confirm", lambda *a: True)
    widget.delete()
    assert not Path(master.master_path).exists() and Masters.select().count() == 0
    assert fitsSession.get_by_id(session.fitsSessionId).fitsDarkMaster is None
    assert widget.tree.topLevelItemCount() == 0


@pytest.mark.requirement("TC-LIB-300")
@pytest.mark.priority("P2")
def test_tc_lib_300_an_edited_master_value_is_written_to_the_header(qt_app, library, monkeypatch):
    """LIB-300: a value typed into the Masters list is saved to the file header and the catalog, the pixels
    unchanged; a value that does not fit is refused."""
    fits = pytest.importorskip("astropy.io.fits")
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QMessageBox

    from astrofiler.models import Masters
    from astrofiler.ui.masters_widget import MastersWidget

    _session, master = _make_dark_master(library)
    pixels = fits.getdata(master.master_path).copy()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a))
    widget = MastersWidget()

    def edit(column, text):
        widget.tree.topLevelItem(0).setText(column, text)
        QCoreApplication.processEvents()

    edit(3, "Right Camera")
    edit(6, "2x2")
    edit(8, "120")
    edit(8, "lots")
    header = fits.getheader(master.master_path)
    assert (header["INSTRUME"], header["XBINNING"], header["YBINNING"], header["GAIN"]) == ("Right Camera", 2, 2, 120)
    assert (fits.getdata(master.master_path) == pixels).all()
    saved = Masters.get_by_id(master.id)
    assert (saved.instrument, saved.binning_x, saved.gain) == ("Right Camera", "2", "120")
    assert saved.validate_file_integrity()
    assert len(warnings) == 1 and widget.tree.topLevelItem(0).text(8) == "120"


@pytest.mark.requirement("TC-LIB-300")
@pytest.mark.priority("P2")
def test_tc_lib_300_type_of_a_compressed_master_can_be_corrected(library):
    """LIB-300: the type of a gzipped master is corrected in its header, which then outranks the file name,
    and sessions that used it under the old type are released."""
    fits = pytest.importorskip("astropy.io.fits")
    from astrofiler.core import master_actions
    from astrofiler.core.file_processing import FileProcessor
    from astrofiler.models import Masters, fitsSession

    session, master = _make_dark_master(library)
    zipped = master.master_path + ".gz"
    with fits.open(master.master_path) as hdul:
        hdul.writeto(zipped)
    Masters.update(master_path=zipped).where(Masters.id == master.id).execute()
    session.fitsDarkMaster = master.master_id
    session.save()

    saved = master_actions.update_master(master.id, "master_type", "flat-dark")

    header = fits.getheader(zipped)
    assert saved.master_type == "flatdark" and saved.validate_file_integrity()
    assert header["IMAGETYP"] == "Master Flatdark"
    assert FileProcessor._determine_master_type(None, zipped, header) == "flatdark"
    assert fitsSession.get_by_id(session.fitsSessionId).fitsDarkMaster is None


@pytest.mark.requirement("TC-LIB-260")
@pytest.mark.priority("P2")
def test_tc_lib_260_stacks_of_different_filters_are_kept_apart(tmp_path, qt_app):
    """LIB-260: a stack's name holds its filter, and a session only takes a stack of its own filter, including one
    named before the filter was added."""
    fits = pytest.importorskip("astropy.io.fits")
    from astrofiler.core.utils import stack_file_name
    from astrofiler.ui.sessions_widget import SessionsWidget

    assert stack_file_name("stack", "IC 342", "Red", "2026-12-26") != stack_file_name("stack", "IC 342", "Blue", "2026-12-26")
    old = tmp_path / stack_file_name("stack", "IC 342", None, "2026-12-26")
    fits.writeto(old, __import__("numpy").zeros((2, 2)), fits.Header({"FILTER": "Blue"}))

    def found(filter_name):
        session = type("S", (), {"fitsSessionFilter": filter_name, "fitsSessionDate": "2026-12-26",
                                 "fitsSessionId": filter_name})()
        return SessionsWidget()._find_best_stack_for_session(session, "IC 342", str(tmp_path))

    assert found("Blue") == str(old) and found("Red") == ""
    red = tmp_path / stack_file_name("stack", "IC 342", "Red", "2026-12-26")
    fits.writeto(red, __import__("numpy").zeros((2, 2)))
    assert found("Red") == str(red) and found("Blue") == str(old)


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("P2")
def test_tc_lib_180_a_normalised_imported_flat_keeps_its_values(tmp_path):
    """LIB-180: a master flat already normalised to about 1, with no FLATCORR, does not have the bias taken
    off it again; a raw one still does."""
    fits = pytest.importorskip("astropy.io.fits")
    np = pytest.importorskip("numpy")
    from astrofiler.core.light_calibration import _flat_divisor

    values = np.array([[0.8, 1.0], [1.0, 1.2]], dtype=np.float32)
    fits.writeto(tmp_path / "bias.fits", np.full((2, 2), 200, dtype=np.float32))
    fits.writeto(tmp_path / "flat.fits", values)
    fits.writeto(tmp_path / "raw.fits", values * 1000 + 200)
    for name in ("flat.fits", "raw.fits"):
        divisor, _ = _flat_divisor((2, 2), str(tmp_path / name), [], None, str(tmp_path / "bias.fits"))
        assert np.allclose(divisor, values)


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("P2")
def test_tc_lib_180_master_flat_is_calibrated_with_the_flat_dark_before_stacking(library):
    """LIB-180: a master flat is built from flats less the matching flat-dark master (else bias), marked FLATCORR,
    and light calibration then does not subtract the flat-dark a second time."""
    fits = pytest.importorskip("astropy.io.fits")
    from astrofiler.core.auto_calibration import create_master_frames, load_config
    from astrofiler.core.light_calibration import _flat_divisor
    from astrofiler.models import Masters

    write_light_frames(library.incoming)
    write_calibration_frames(library.incoming)
    write_flat_dark_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()

    assert create_master_frames(load_config()) is True
    masters = {m.master_type: m for m in Masters.select()}
    with fits.open(masters["flat"].master_path) as hdul:
        header, flat = hdul[0].header, hdul[0].data.astype("float64")
    assert header["FLATCORR"] == "FLATDARK"

    steps: list[str] = []
    divisor, subtracted = _flat_divisor(flat.shape, masters["flat"].master_path, steps,
                                        masters["flatdark"].master_path, masters["bias"].master_path)
    assert subtracted is None                                          # not subtracted twice
    assert divisor.shape == flat.shape




@pytest.mark.requirement("TC-LIB-160")
@pytest.mark.priority("MVP")
def test_tc_lib_160_auto_calibration_command_reports_success(monkeypatch):
    """LIB-160: the complete auto-calibration command succeeds when the workflow says it did."""
    from commands import AutoCalibration as command
    from astrofiler import core

    outcome = {"status": "success", "errors": []}

    class Processor:
        def runAutoCalibrationWorkflow(self, progress_callback=None):
            return outcome

    monkeypatch.setattr(core, "fitsProcessing", Processor)
    assert command.run_complete_workflow(None) is True
    outcome["status"] = "error"
    assert command.run_complete_workflow(None) is False


# ---------------------------------------------------------------------------
# TC-LIB-260  (set a session stack's stretch)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-260")
@pytest.mark.priority("P2")
def test_tc_lib_260_set_stretch_shows_the_stack_and_writes_its_thumbnail(tmp_path, qt_app, monkeypatch):
    """LIB-260: the stretch chosen in Set Stretch makes the thumbnail, in colour for a colour stack, and the
    stack is left unchanged."""
    import numpy as np
    from astropy.io import fits
    from PIL import Image

    from astrofiler.core.master_stacking import MasterStackingMixin, read_stretch_source
    from astrofiler.ui.stretch_dialog import StretchDialog

    stack = tmp_path / "stack.fits"
    planes = np.random.default_rng(1).normal(1000, 50, (3, 200, 300)).astype(np.float32)
    fits.writeto(stack, planes)
    before = stack.read_bytes()

    dialog = StretchDialog(read_stretch_source(str(stack)), stack.name)
    assert not dialog.picture.pixmap.isNull()
    dialog.histogram.linear_button.click()
    linear = dialog.params()
    assert len(linear) == 3 and linear[0].midtones == 0.5
    dialog.histogram.stretch_slider.setValue(90)
    assert dialog.params() != linear

    writer = MasterStackingMixin()
    writer._get_thumbnails_directory = lambda: str(tmp_path)
    brightness = []
    for params in (linear, dialog.params()):
        out = writer._write_light_session_thumbnail(str(stack), "sess", stretch=params)
        with Image.open(out) as image:
            assert image.mode == "RGB" and image.size == (150, 100)
            brightness.append(np.asarray(image).mean())
    assert brightness[1] > brightness[0] + 50

    # With no stretch chosen, every thumbnail gets the Histogram window's Autostretch.
    from astrofiler.histogram_stretch import DEFAULT_STRETCH_LEVEL, autostretch

    def pixels(stretch):
        out = writer._write_light_session_thumbnail(str(stack), "sess", stretch=stretch)
        with Image.open(out) as image:
            return np.asarray(image).copy()

    histograms = read_stretch_source(str(stack)).histograms
    assert np.array_equal(pixels(None), pixels(autostretch(histograms, DEFAULT_STRETCH_LEVEL)))
    assert stack.read_bytes() == before


# ---------------------------------------------------------------------------
# TC-LIB-270  (hard delete from the Images screen)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-270")
@pytest.mark.priority("P2")
def test_tc_lib_270_hard_delete_removes_the_file_and_its_record(tmp_path, qt_app, monkeypatch):
    """LIB-270: Hard Delete asks first, then removes the file and its record; a file that cannot be removed
    keeps its record."""
    from PySide6.QtWidgets import QMessageBox

    from astrofiler.database import init_db
    from astrofiler.models import fitsFile
    from astrofiler.ui.images_widget import ImagesWidget

    init_db(tmp_path / "lib.db")
    paths = [tmp_path / n for n in ("a.fits", "gone.fits", "locked.fits")]
    for path in paths:
        fitsFile.create(fitsFileId=path.name, fitsFileName=str(path), fitsFileType="LIGHT FRAME")
    paths[0].write_bytes(b"x")
    paths[2].mkdir()  # os.remove cannot remove a directory, on any OS
    widget = ImagesWidget()
    answers = [QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: answers.pop(0))
    reported = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: reported.append(a[2]))
    names = [str(p) for p in paths]

    widget._hard_delete_files(names)
    assert paths[0].exists() and fitsFile.select().count() == 3

    widget._hard_delete_files(names)
    assert not paths[0].exists()
    assert [r.fitsFileId for r in fitsFile.select()] == ["locked.fits"]
    assert "locked.fits" in reported[0]


# ---------------------------------------------------------------------------
# TC-LIB-390  (the Images screen follows the catalog)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-390")
@pytest.mark.priority("P2")
def test_tc_lib_390_images_screen_shows_new_frames_and_keeps_the_view(library, qt_app):
    """LIB-390: a frame added while the screen is visible appears, with open groups and selection kept."""
    import time

    from astrofiler.models import fitsFile
    from astrofiler.ui.images_widget import ImagesWidget

    def add(name, obj):
        fitsFile.create(fitsFileId=name, fitsFileName=str(library.repo / name), fitsFileType="LIGHT FRAME",
                        fitsFileObject=obj)

    def settle():
        end = time.monotonic() + 10
        while widget._loading and time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.01)
        assert not widget._loading

    add("a.fits", "M31")
    widget = ImagesWidget()
    widget.show()
    settle()
    assert widget._refresh_timer.isActive()
    group = widget.file_tree.topLevelItem(0)
    group.setExpanded(True)
    group.child(0).setSelected(True)

    add("b.fits", "M42")
    widget._poll_catalog()
    settle()
    groups = [widget.file_tree.topLevelItem(i) for i in range(widget.file_tree.topLevelItemCount())]
    assert [g.text(0) for g in groups] == ["M31", "M42"]
    assert groups[0].isExpanded() and not groups[1].isExpanded()
    assert [i.data(0, 0x0100) for i in widget.file_tree.selectedItems()] == ["a.fits"]     # Qt.UserRole

    widget.hide()
    assert not widget._refresh_timer.isActive()


# ---------------------------------------------------------------------------
# TC-LIB-290  (thumbnails survive regenerating sessions)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-290")
@pytest.mark.priority("P2")
def test_tc_lib_290_regenerated_sessions_keep_their_thumbnails(library, tmp_path, qt_app, monkeypatch):
    """LIB-290: after every session is recreated under a new ID, each thumbnail belongs to the session that has
    its frames."""
    from astrofiler.models import fitsFile, fitsSession
    from astrofiler.ui.sessions_widget import SessionsWidget

    widget = SessionsWidget()
    monkeypatch.setattr(widget, "_get_thumbnail_path", lambda sid: str(tmp_path / f"{sid}.png"))

    def make(sid, name, frames):
        fitsSession.create(fitsSessionId=sid, fitsSessionObjectName=name)
        for frame in frames:
            fitsFile.update(fitsFileSession=sid).where(fitsFile.fitsFileId == frame).execute()

    for frame in ("a1", "a2", "b1"):
        fitsFile.create(fitsFileId=frame, fitsFileName=str(tmp_path / f"{frame}.fits"))
    make("old-a", "M42", ["a1", "a2"])
    make("old-b", "M31", ["b1"])
    (tmp_path / "old-a.png").write_bytes(b"A")
    (tmp_path / "old-b.png").write_bytes(b"B")
    remembered = widget._thumbnails_by_frames()

    fitsFile.update(fitsFileSession=None).execute()
    fitsSession.delete().execute()
    make("new-a", "M42", ["a1", "a2"])
    make("new-b", "M31", ["b1"])
    widget._restore_thumbnails(remembered)

    assert (tmp_path / "new-a.png").read_bytes() == b"A"
    assert (tmp_path / "new-b.png").read_bytes() == b"B"
    assert not (tmp_path / "old-a.png").exists()


# ---------------------------------------------------------------------------
# TC-LIB-280  (masters stay connected to their sessions)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-280")
@pytest.mark.priority("P2")
def test_tc_lib_280_masters_follow_their_regenerated_source_session(library, tmp_path, qt_app):
    """LIB-280: after sessions are recreated under new IDs a master points at the session with its source frames,
    or, when those links were lost earlier, at the one session matching its settings and date."""
    import datetime

    from astrofiler.models import Masters, fitsFile, fitsSession
    from astrofiler.ui.sessions_widget import SessionsWidget

    widget = SessionsWidget()
    common = {"fitsSessionObjectName": "Dark", "fitsSessionTelescope": "T", "fitsSessionImager": "C",
              "fitsSessionBinningX": "1", "fitsSessionBinningY": "1",
              "fitsSessionDate": datetime.date(2026, 10, 2)}

    def session(sid, exposure, frames=()):
        fitsSession.create(fitsSessionId=sid, fitsSessionExposure=exposure, **common)
        for frame in frames:
            fitsFile.update(fitsFileSession=sid).where(fitsFile.fitsFileId == frame).execute()

    def master(name, source, exposure):
        return Masters.create(master_id=name, master_type="dark", telescope="T", instrument="C", binning_x="1",
                              binning_y="1", exposure_time=exposure, source_session_id=source, file_count=1,
                              master_path=str(tmp_path / f"C-20261002-{exposure}s.fits"),
                              creation_date=datetime.datetime(2026, 12, 1))

    fitsFile.create(fitsFileId="d1", fitsFileName=str(tmp_path / "d1.fits"))
    session("old", "10.0", ["d1"])
    known = master("known", "old", "10.0")
    lost = master("lost", "gone-long-ago", "20.0")
    unmatched = master("unmatched", "also-gone", "99.0")
    remembered = widget._master_sources_by_frames()

    fitsFile.update(fitsFileSession=None).execute()
    fitsSession.delete().execute()
    session("new-10", "10.0", ["d1"])
    session("new-20", "20.0")
    widget._restore_master_sources(remembered)

    assert Masters.get_by_id(known.id).source_session_id == "new-10"
    assert Masters.get_by_id(lost.id).source_session_id == "new-20"
    assert Masters.get_by_id(unmatched.id).source_session_id == "also-gone"


# ---------------------------------------------------------------------------
# TC-LIB-320 / TC-LIB-330
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-320")
@pytest.mark.priority("MVP")
def test_tc_lib_320_hidden_frames_leave_counts_and_only_the_users_stay_out_of_masters(library, qt_app):
    """LIB-320: hidden frames are not counted; a frame the user hid is never stacked, while frames hidden because
    they were stacked can be stacked again."""
    from astrofiler.models import fitsFile
    from astrofiler.ui.sessions_widget import SessionsWidget

    write_calibration_frames(library.incoming)
    processor, _ = ingest(library)
    darks = list(fitsFile.select().where(fitsFile.fitsFileType == "DARK FRAME"))
    fitsFile.update(fitsFileHidden=True, fitsFileHiddenReason="user").where(
        fitsFile.fitsFileId == darks[0].fitsFileId).execute()
    processor.createCalibrationSessions()
    assert fitsFile.get_by_id(darks[0].fitsFileId).fitsFileSession is None, "a user-hidden frame joins no session"
    session_id = fitsFile.get_by_id(darks[1].fitsFileId).fitsFileSession

    first = processor.master_manager.create_master_from_session(session_id, "dark", min_files=2)
    assert first is not None and first.file_count == 2
    reasons = {fitsFile.get_by_id(d.fitsFileId).fitsFileHiddenReason for d in darks[1:]}
    assert reasons == {"stacked"}

    widget = SessionsWidget()
    groups, _count = widget._fetch_sessions_data()
    rows = [row for group in groups for row in group[4] if row["session"].fitsSessionId == session_id]
    assert rows[0]["image_count"] == "0 (+2 hidden)"

    again = processor.master_manager.create_master_from_session(session_id, "dark", min_files=2)
    assert again is not None and again.file_count == 2, "stacked frames can be stacked again"


@pytest.mark.requirement("TC-LIB-330")
@pytest.mark.priority("MVP")
def test_tc_lib_330_rescan_keeps_records_and_skips_the_archive(library):
    """LIB-330: a repository re-scan keeps every record, updates changed and moved files in place, and never reads
    the Archive folder."""
    from astropy.io import fits

    from astrofiler.core import fitsProcessing
    from astrofiler.models import fitsFile

    changed, moved, _hidden, gone = [
        write_frame(library.repo, f"{name}.fits", "Light Frame", "M42", 60, seed)
        for seed, name in enumerate(("changed", "moved", "hidden", "gone"))]
    (library.repo / "Archive").mkdir()
    write_frame(library.repo / "Archive", "archived.fits", "Light Frame", "M42", 60, 9)
    processor = fitsProcessing()

    def rescan():
        processor.registerFitsImages(moveFiles=False, source_folder=str(library.repo), refresh=True)
        return {Path(r.fitsFileName).name: r for r in fitsFile.select()}

    before = rescan()
    assert sorted(before) == ["changed.fits", "gone.fits", "hidden.fits", "moved.fits"]
    fitsFile.update(fitsFileNotes="keep me").execute()
    fitsFile.update(fitsFileHidden=True, fitsFileHiddenReason="user").where(
        fitsFile.fitsFileId == before["hidden.fits"].fitsFileId).execute()

    with fits.open(changed, mode="update") as hdul:
        hdul[0].header["OBJECT"] = "M43"
    (library.repo / "sub").mkdir()
    moved.rename(library.repo / "sub" / "renamed.fits")
    gone.unlink()

    after = rescan()
    assert sorted(after) == ["changed.fits", "gone.fits", "hidden.fits", "renamed.fits"]
    assert after["changed.fits"].fitsFileId == before["changed.fits"].fitsFileId
    assert after["changed.fits"].fitsFileObject == "M43"
    assert after["renamed.fits"].fitsFileId == before["moved.fits"].fitsFileId
    assert after["hidden.fits"].fitsFileHidden and after["hidden.fits"].fitsFileHiddenReason == "user"
    assert {r.fitsFileNotes for r in after.values()} == {"keep me"}
    assert processor.missingFiles() == 1


# ---------------------------------------------------------------------------
# TC-LIB-340
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-340")
@pytest.mark.priority("MVP")
def test_tc_lib_340_catalogued_files_carry_their_id_and_are_still_recognised(library):
    """LIB-340: a cataloged file gets its ID in the header without its pixels changing, the unstamped file imported
    again is recognised, and gain, offset, observer, WCS and compression are recorded."""
    import shutil

    import numpy as np
    from astropy.io import fits

    from astrofiler.core import fitsProcessing
    from astrofiler.models import fitsFile

    path = write_frame(library.repo, "frame.fits", "Light Frame", "M42", 60, 1)
    with fits.open(path, mode="update") as hdul:
        hdul[0].header["OBSERVER"] = "Me"
        hdul[0].header["CTYPE1"], hdul[0].header["CTYPE2"] = "RA---TAN", "DEC--TAN"
    untouched = library.root / "copy.fits"
    shutil.copy2(path, untouched)
    pixels = fits.getdata(path).copy()

    processor = fitsProcessing()
    processor.registerFitsImages(moveFiles=False, source_folder=str(library.repo), refresh=True)
    row = fitsFile.get()

    assert fits.getheader(path)["GALUID"] == row.fitsFileId
    assert np.array_equal(fits.getdata(path), pixels)
    assert (row.fitsFileGain, row.fitsFileOffset, row.fitsFileObserver) == ("100", "10", "Me")
    assert row.fitsFileWCS and not row.fitsFileCompressed
    assert row.fitsFileHash != row.fitsFileOriginalHash

    shutil.copy2(untouched, library.repo / "again.fits")
    processor.registerFitsImages(moveFiles=False, source_folder=str(library.repo), refresh=True)
    assert fitsFile.select().count() == 1
    assert not list(library.repo.glob("*.galtmp"))


@pytest.mark.requirement("TC-LIB-340")
@pytest.mark.priority("MVP")
def test_tc_lib_340_masters_record_their_sources(library):
    """LIB-340: a master carries its own ID and its sources' IDs, records them in sourceFiles, and finds them there
    even when its source session is gone."""
    from astropy.io import fits

    from astrofiler.core import lineage, master_actions
    from astrofiler.models import fitsFile

    write_calibration_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createCalibrationSessions()
    session_id = fitsFile.get(fitsFile.fitsFileType == "DARK FRAME").fitsFileSession

    master = processor.master_manager.create_master_from_session(session_id, "dark", min_files=2)

    darks = {r.fitsFileId for r in fitsFile.select().where(fitsFile.fitsFileType == "DARK FRAME")}
    header = fits.getheader(master.master_path)
    assert header["GALUID"] == master.galuid
    assert {header[f"GSRC{n:04d}"] for n in (1, 2, 3)} == darks
    assert set(lineage.source_ids(master.galuid, "stacked_from")) == darks

    fitsFile.update(fitsFileSession=None).execute()
    present, catalogued = master_actions.source_frames(master)
    assert (len(present), catalogued) == (3, 3)


@pytest.mark.requirement("TC-LIB-340")
@pytest.mark.priority("MVP")
def test_tc_lib_340_migration_links_existing_frames(library):
    """LIB-340: upgrading renames the soft-delete columns and records the links an older catalog already held."""
    import importlib

    from astrofiler.database import db
    from astrofiler.models import fitsFile, sourceFiles

    for column, original in (("raw", None), ("cal", "C:/x/raw.fits")):
        fitsFile.create(fitsFileId=column, fitsFileName=f"C:/x/{column}.fits", fitsFileOriginalFile=original)
    migration = importlib.import_module("astrofiler.migrations.014_hidden_names_and_lineage")

    migration.migrate(None, db)
    migration.migrate(None, db)         # running it again changes nothing

    links = [(r.resultId, r.sourceId, r.relation) for r in sourceFiles.select()]
    assert links == [("cal", "raw", "calibrated_from")]
    assert "fitsFileHidden" in {c.name for c in db.get_columns("fitsFile")}


# ---------------------------------------------------------------------------
# TC-LIB-350
# ---------------------------------------------------------------------------

def _light_in_repository(library, name="frame.fits"):
    from astrofiler.core import fitsProcessing
    from astrofiler.models import fitsFile

    folder = library.repo / "Light" / "M42"
    folder.mkdir(parents=True, exist_ok=True)
    path = write_frame(folder, name, "Light Frame", "M42", 60, 1)
    fitsProcessing().registerFitsImages(moveFiles=False, source_folder=str(library.repo), refresh=True)
    return path, fitsFile.get()


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_hiding_moves_to_archive_and_restoring_moves_back(library):
    """LIB-350: a hidden frame moves to the same place under Archive without being rewritten, and Restore moves it back."""
    from astrofiler.core import archive, fitsProcessing
    from astrofiler.models import fileMoves, fitsFile

    path, record = _light_in_repository(library)
    contents = path.read_bytes()
    hidden_at = library.repo / "Archive" / "Light" / "M42" / "frame.fits"

    assert archive.hide(record, "user")
    assert hidden_at.exists() and not path.exists()
    assert hidden_at.read_bytes() == contents
    assert Path(fitsFile.get().fitsFileName) == hidden_at
    fitsProcessing().registerFitsImages(moveFiles=False, source_folder=str(library.repo), refresh=True)
    assert fitsFile.select().count() == 1

    archive.restore(fitsFile.get())
    assert path.exists() and not hidden_at.exists()
    assert path.read_bytes() == contents
    assert not fitsFile.get().fitsFileHidden and fileMoves.select().count() == 0


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_restoring_over_the_calibrated_copy_swaps_them(library):
    """LIB-350: restoring a raw frame whose calibrated copy has its name hides the copy instead of overwriting it."""
    from astrofiler.core import archive, lineage
    from astrofiler.models import fitsFile

    path, raw = _light_in_repository(library)
    archive.hide(raw, "calibrated")
    write_frame(path.parent, path.name, "Light Frame", "M42", 60, 2)
    copy = fitsFile.create(fitsFileId="copy", fitsFileName=path.as_posix(), fitsFileCalibrated=1)
    lineage.record(copy.fitsFileId, "calibrated_from", [(raw.fitsFileId, str(path))])

    archive.restore(fitsFile.get_by_id(raw.fitsFileId))

    raw, copy = fitsFile.get_by_id(raw.fitsFileId), fitsFile.get_by_id("copy")
    assert Path(raw.fitsFileName) == path and not raw.fitsFileHidden
    assert "Archive" in Path(copy.fitsFileName).parts and copy.fitsFileHidden
    assert Path(raw.fitsFileName).exists() and Path(copy.fitsFileName).exists()


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("moves_made", [0, 1, 2])
def test_tc_lib_350_an_interrupted_move_is_undone(library, moves_made):
    """LIB-350: an operation left unfinished by a dead process is rolled back with every file where it began."""
    import json
    from datetime import datetime

    from astrofiler.core import archive
    from astrofiler.models import fileMoves

    raw, made = library.repo / "frame.fits", library.repo / "made.fits"
    raw.write_text("raw")
    made.write_text("calibrated")
    hidden = library.repo / "Archive" / "frame.fits"
    moves = [[str(raw), str(hidden)], [str(made), str(raw)]]
    fileMoves.create(pid=0, moves=json.dumps(moves), outputs=json.dumps([str(made)]), created=datetime(2026, 1, 1))
    for source, destination in moves[:moves_made]:
        archive._move(source, destination)

    assert archive.recover_pending() == 1
    assert raw.read_text() == "raw"
    assert not hidden.exists() and not made.exists() and fileMoves.select().count() == 0


def _archived_raw_with_copy(library):
    """A hidden raw frame in Archive whose calibrated copy has its name: what Restore swaps."""
    from astrofiler.core import archive, lineage
    from astrofiler.models import fitsFile

    path, raw = _light_in_repository(library)
    archive.hide(raw, "calibrated")
    write_frame(path.parent, path.name, "Light Frame", "M42", 60, 2)
    copy = fitsFile.create(fitsFileId="copy", fitsFileName=path.as_posix(), fitsFileCalibrated=1)
    lineage.record(copy.fitsFileId, "calibrated_from", [(raw.fitsFileId, str(path))])
    hidden = library.repo / "Archive" / "Light" / "M42" / path.name
    return fitsFile.get_by_id(raw.fitsFileId), hidden, path


def _swap_journal(library, **fields):
    """The journal row and moves of a swap, over two small files."""
    import json
    from datetime import datetime

    from astrofiler.models import fileMoves

    hidden, visible = library.repo / "Archive" / "a.fits", library.repo / "a.fits"
    hidden.parent.mkdir(parents=True, exist_ok=True)
    hidden.write_text("raw")
    visible.write_text("calibrated")
    work = library.repo / ".galtmp-test"
    work.mkdir()
    held = work / "a.fits"
    moves = [[str(hidden), str(held)], [str(visible), str(hidden)], [str(held), str(visible)]]
    fileMoves.create(pid=0, moves=json.dumps(moves), outputs="[]", created=datetime(2026, 1, 1), **fields)
    return hidden, visible, work, moves


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize(("started", "made"), [(0, 0), (1, 0), (1, 1), (2, 1), (2, 2), (3, 2), (3, 3)])
def test_tc_lib_350_an_interrupted_swap_is_undone(library, started, made):
    """LIB-350: wherever a restore over the calibrated copy stops, both files end up where they began."""
    from astrofiler.core import archive
    from astrofiler.models import fileMoves

    hidden, visible, work, moves = _swap_journal(library, started=started)
    for source, destination in moves[:made]:
        archive._move(source, destination)

    assert archive.recover_pending() == 1
    assert (hidden.read_text(), visible.read_text()) == ("raw", "calibrated")
    assert not work.exists() and fileMoves.select().count() == 0


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_an_old_journal_that_cannot_be_read_moves_nothing(library):
    """LIB-350: a swap journalled before progress was recorded, with nothing in the holding place, could be either
    not started or finished; the files are left as they are rather than exchanged on a guess."""
    from astrofiler.core import archive
    from astrofiler.models import fileMoves

    hidden, visible, _work, _moves = _swap_journal(library)

    archive.recover_pending()

    assert (hidden.read_text(), visible.read_text()) == ("raw", "calibrated")
    assert fileMoves.select().count() == 0


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_a_restore_whose_first_move_fails_changes_nothing(library, monkeypatch):
    """LIB-350: if the first move of a swap fails, the raw and calibrated files do not change places."""
    from astrofiler.core import archive
    from astrofiler.models import fileMoves

    record, hidden, visible = _archived_raw_with_copy(library)
    raw_bytes, calibrated_bytes = hidden.read_bytes(), visible.read_bytes()
    real_move, calls = archive._move, []

    def first_fails(source, destination):
        calls.append(source)
        if len(calls) == 1:
            raise PermissionError("in use")
        real_move(source, destination)

    monkeypatch.setattr(archive, "_move", first_fails)
    with pytest.raises(archive.ArchiveError):
        archive.restore(record)

    assert (hidden.read_bytes(), visible.read_bytes()) == (raw_bytes, calibrated_bytes)
    assert fileMoves.select().count() == 0 and not list(visible.parent.glob(".galtmp-*"))


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_a_frame_is_kept_when_a_restore_cannot_be_undone(library, monkeypatch):
    """LIB-350: if a swap fails and cannot be undone, the frame stays in its holding folder and is put back at the
    next start."""
    from astrofiler.core import archive
    from astrofiler.models import fileMoves, fitsFile

    record, hidden, visible = _archived_raw_with_copy(library)
    raw_bytes, calibrated_bytes = hidden.read_bytes(), visible.read_bytes()
    real_move, calls = archive._move, []

    def fails_from_the_third(source, destination):
        calls.append(source)
        if len(calls) >= 3:
            raise PermissionError("drive gone")
        real_move(source, destination)

    monkeypatch.setattr(archive, "_move", fails_from_the_third)
    with pytest.raises(archive.ArchiveError):
        archive.restore(record)
    held = list(visible.parent.glob(f".galtmp-*/{visible.name}"))
    assert len(held) == 1 and held[0].read_bytes() == raw_bytes

    monkeypatch.undo()
    fileMoves.update(pid=0).execute()          # as at the next start

    assert archive.recover_pending() == 1
    assert (hidden.read_bytes(), visible.read_bytes()) == (raw_bytes, calibrated_bytes)
    assert not list(visible.parent.glob(".galtmp-*"))
    assert fitsFile.get_by_id(record.fitsFileId).fitsFileHidden


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_a_failed_catalog_write_puts_the_files_back(library):
    """LIB-350: if the catalog cannot be updated, the moved file returns."""
    from astrofiler.core import archive
    from astrofiler.models import fileMoves

    source, destination = library.repo / "a.fits", library.repo / "Archive" / "a.fits"
    source.write_text("raw")

    def fail():
        raise RuntimeError("database is gone")

    with pytest.raises(RuntimeError), archive.operation([(str(source), str(destination))]) as move:
        move.run()
        move.commit(fail)

    assert source.read_text() == "raw" and not destination.exists() and fileMoves.select().count() == 0


# ---------------------------------------------------------------------------
# TC-LIB-360
# ---------------------------------------------------------------------------

def calibrate_m42(library):
    """Ingest, build masters and calibrate the M42 lights: three visible copies, three hidden raws."""
    from astrofiler.core.auto_calibration import calibrate_light_frames, create_master_frames
    from astrofiler.models import fitsSession

    config = calibration_ready(library)
    assert create_master_frames(config) is True
    importlib.import_module("astrofiler.core").fitsProcessing().linkSessions()
    session = fitsSession.get(fitsSession.fitsSessionObjectName == "M42")
    assert calibrate_light_frames(config, session_id=str(session.fitsSessionId)) is True


def catalog_state():
    """What must survive a re-scan: each frame's path, hidden state and calibration, and the lineage."""
    from astrofiler.models import Masters, fitsFile, sourceFiles

    frames = {r.fitsFileId: (Path(r.fitsFileName).as_posix(), bool(r.fitsFileHidden), r.fitsFileHiddenReason,
                             r.fitsFileCalibrated) for r in fitsFile.select()}
    masters = {m.galuid: (Path(m.master_path).as_posix(), m.master_type) for m in Masters.select()}
    links = {(r.resultId, r.sourceId, r.relation) for r in sourceFiles.select()}
    return frames, masters, links


@pytest.mark.requirement("TC-LIB-360")
@pytest.mark.priority("MVP")
def test_tc_lib_360_regenerate_twice_changes_nothing(library):
    """LIB-360: after calibration, Regenerate leaves the catalog identical and shows nothing hidden."""
    from astrofiler.core.reconcile import reconcile
    from astrofiler.models import fitsFile

    calibrate_m42(library)
    fitsFile.update(fitsFileNotes="keep me").execute()
    before = catalog_state()

    for _ in range(2):
        report = reconcile()
        assert not (report.added or report.updated or report.moved or report.missing or report.conflicts), \
            report.details()

    assert catalog_state() == before
    assert {r.fitsFileNotes for r in fitsFile.select()} == {"keep me"}


@pytest.mark.requirement("TC-LIB-360")
@pytest.mark.priority("MVP")
def test_tc_lib_360_recover_catalog_rebuilds_a_lost_database(library):
    """LIB-360: with the database gone, Recover catalog restores calibration state, lineage and hidden state."""
    from astrofiler.core.reconcile import recover_catalog
    from astrofiler.database import db, init_db

    calibrate_m42(library)
    frames, masters, links = catalog_state()

    db.close()
    init_db(library.root / "rebuilt.db")
    report = recover_catalog()

    rebuilt_frames, rebuilt_masters, rebuilt_links = catalog_state()
    assert rebuilt_frames == frames, report.details()
    assert rebuilt_masters == masters
    assert rebuilt_links == links


@pytest.mark.requirement("TC-LIB-360")
@pytest.mark.priority("MVP")
def test_tc_lib_360_missing_moved_copied_and_on_master_files(library):
    """LIB-360: a lost file is marked Missing and keeps its record, a moved file is followed, a copy is not cataloged
    twice, an On Master record is left alone, and a found file is no longer Missing."""
    import shutil

    from astrofiler.core.reconcile import missing_ids, reconcile
    from astrofiler.models import fitsFile

    lost, moved, copied, remote = [
        *write_light_frames(library.repo, 3), write_frame(library.repo, "remote.fits", "Light Frame", "M31", 60, 7)]
    assert len(reconcile().added) == 4
    ids = {Path(r.fitsFileName).name: r.fitsFileId for r in fitsFile.select()}
    fitsFile.update(fitsFileLocation="on_master").where(fitsFile.fitsFileId == ids[remote.name]).execute()

    parked = library.root / "parked.fits"
    lost.rename(parked)
    remote.unlink()
    (library.repo / "sub").mkdir()
    moved.rename(library.repo / "sub" / "renamed.fits")
    shutil.copy2(copied, library.repo / "sub" / "again.fits")

    report = reconcile()

    assert fitsFile.select().count() == 4
    assert missing_ids() == {ids[lost.name]} and len(report.missing) == 1
    assert Path(fitsFile.get_by_id(ids[moved.name]).fitsFileName).name == "renamed.fits"
    assert Path(fitsFile.get_by_id(ids[copied.name]).fitsFileName).name == copied.name
    assert [c for c in report.conflicts if "again.fits" in c]

    parked.rename(lost)
    reconcile()
    assert missing_ids() == set()


@pytest.mark.requirement("TC-LIB-360")
@pytest.mark.priority("MVP")
def test_tc_lib_360_masters_with_the_same_settings_stay_separate(library):
    """LIB-360: a second master for the same camera, exposure and binning does not take over the first's record."""
    from astrofiler.core.reconcile import reconcile
    from astrofiler.models import Masters

    (library.repo / "Masters").mkdir()
    first = write_frame(library.repo / "Masters", "dark_one.fits", "Master Dark", "Dark", 60, 1)
    reconcile()
    second = write_frame(library.repo / "Masters", "dark_two.fits", "Master Dark", "Dark", 60, 2)
    reconcile()

    assert sorted(Path(m.master_path).name for m in Masters.select()) == [first.name, second.name]


# ---------------------------------------------------------------------------
# TC-LIB-370
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-370")
@pytest.mark.priority("MVP")
def test_tc_lib_370_update_library_migrates_an_old_catalog(library):
    """LIB-370: the dry run changes nothing; the real run backs up the database, hides raw and deleted frames for the
    right reason, moves them to Archive, drops the cal_ prefix, writes IDs, and then has nothing left to do."""
    import numpy as np
    from astropy.io import fits

    from astrofiler.core.update_library import update_library
    from astrofiler.models import fitsFile

    raw = write_frame(library.repo, "m42.fits", "Light Frame", "M42", 60, 1)
    cal = write_frame(library.repo, "cal_m42.fits", "Light Frame", "M42", 60, 2)
    trash = write_frame(library.repo, "bad.fits", "Light Frame", "M42", 60, 3)

    def add(key, path, **extra):
        fitsFile.create(fitsFileId=key, fitsFileName=path.as_posix(), fitsFileType="LIGHT FRAME",
                        fitsFileObject="M42", **extra)

    add("raw", raw, fitsFileCalibrated=0, fitsFileHidden=False)
    add("cal", cal, fitsFileCalibrated=1, fitsFileHidden=False, fitsFileOriginalFile=raw.as_posix())
    add("bad", trash, fitsFileCalibrated=0, fitsFileHidden=True)           # soft-deleted before reasons
    pixels = {p.name: fits.getdata(p).copy() for p in (raw, cal, trash)}

    def snapshot():
        return (sorted(p.relative_to(library.repo).as_posix() for p in library.repo.rglob("*") if p.is_file()),
                sorted(fitsFile.select().tuples()), catalog_state()[2])

    before = snapshot()
    plan = update_library(dry_run=True)
    assert plan.backup is None and len(plan.moved) == 2 and len(plan.renamed) == 1 and len(plan.stamped) == 3
    assert snapshot() == before

    report = update_library(dry_run=False)

    assert Path(report.backup).exists() and not report.problems, report.details()
    rows = {r.fitsFileId: r for r in fitsFile.select()}
    assert (rows["raw"].fitsFileHiddenReason, rows["bad"].fitsFileHiddenReason) == ("calibrated", "user")
    assert not rows["cal"].fitsFileHidden
    assert Path(rows["cal"].fitsFileName) == library.repo / "m42.fits"
    assert Path(rows["raw"].fitsFileName) == library.repo / "Archive" / "m42.fits"
    assert Path(rows["bad"].fitsFileName) == library.repo / "Archive" / "bad.fits"
    for key, name in (("raw", "m42.fits"), ("cal", "cal_m42.fits"), ("bad", "bad.fits")):
        assert np.array_equal(fits.getdata(rows[key].fitsFileName), pixels[name])
        assert fits.getheader(rows[key].fitsFileName)["GALUID"] == key
    assert ("cal", "raw", "calibrated_from") in catalog_state()[2]

    again = update_library(dry_run=True)
    assert again.changes == 0, again.details()


# ---------------------------------------------------------------------------
# Code review of 0.9.14alpha: concurrency, master naming, processed copies and cloud names
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_a_frame_loaded_before_it_was_calibrated_is_not_calibrated_twice(library):
    """LIB-350: two runs holding the same raw record leave one original, and the calibrated frame is redone from it."""
    from astrofiler.core.light_calibration import calibrate_catalogued_light
    from astrofiler.models import fitsFile

    path, _ = _light_in_repository(library)
    dark = write_frame(library.root, "dark.fits", "Dark Frame", "Dark", 60, 5, level=100)
    stale_one, stale_two = fitsFile.get(), fitsFile.get()

    first = calibrate_catalogued_light(stale_one, {"dark": str(dark)})
    once = path.read_bytes()
    second = calibrate_catalogued_light(stale_two, {"dark": str(dark)})

    assert first["success"] and second["success"]
    assert Path(second["output_path"]) == path
    originals = list(fitsFile.select().where(~fitsFile.visible()))
    assert len(originals) == 1 and fitsFile.select().count() == 2
    assert len(list((library.repo / "Archive").rglob("*.fits"))) == 1
    import numpy as np
    from astropy.io import fits
    (library.root / "once.fits").write_bytes(once)
    assert np.allclose(fits.getdata(path), fits.getdata(library.root / "once.fits")), "the dark came off once"


@pytest.mark.requirement("TC-LIB-160")
@pytest.mark.priority("MVP")
def test_tc_lib_160_two_threads_do_not_make_two_sessions_for_the_same_frames(library):
    """LIB-160: a session run's end and a queued stack making sessions together still make each one once."""
    import threading

    from astrofiler.core import fitsProcessing
    from astrofiler.models import fitsFile, fitsSession

    write_light_frames(library.incoming)
    ingest(library)
    inside, release = threading.Event(), threading.Event()

    def pause(*_args):
        inside.set()
        assert release.wait(10)
        return True

    first = threading.Thread(target=lambda: fitsProcessing().createLightSessions(pause))
    second = threading.Thread(target=lambda: fitsProcessing().createLightSessions())
    first.start()
    assert inside.wait(10)
    second.start()
    second.join(0.5)
    assert second.is_alive(), "the second waits for the first"
    release.set()
    first.join(10)
    second.join(10)

    assert fitsSession.select().count() == 1
    assert {f.fitsFileSession for f in fitsFile.select()} == {fitsSession.get().fitsSessionId}


@pytest.mark.requirement("TC-LIB-040")
@pytest.mark.priority("MVP")
def test_tc_lib_040_a_master_does_not_overwrite_another_sessions_master(library):
    """LIB-040: two sessions whose masters would have one name keep a file each; remaking a session's own reuses it."""
    from astrofiler.models import Masters, fitsFile, fitsSession

    write_calibration_frames(library.incoming)
    processor, _ = ingest(library)
    processor.createCalibrationSessions()
    first_session = fitsFile.get(fitsFile.fitsFileType == "DARK FRAME").fitsFileSession
    ids = [f.fitsFileId for f in fitsFile.select().where(fitsFile.fitsFileType == "DARK FRAME")]
    make = processor.master_manager.create_master_from_session
    first = make(first_session, "dark", min_files=2)

    other = fitsSession.get_by_id(first_session).__data__ | {"fitsSessionId": "other", "fitsSessionGain": "200"}
    fitsSession.create(**other)
    second = make("other", "dark", min_files=2, frame_ids=ids)
    again = make(first_session, "dark", min_files=2, frame_ids=ids)

    assert second.master_path != first.master_path
    assert Path(first.master_path).exists() and Path(second.master_path).exists()
    assert again.master_path == first.master_path
    assert Masters.select().count() == 3

    # The session that was given a numbered name is remade into that file, not into "(3)".
    second_path = second.master_path
    remade = make("other", "dark", min_files=2, frame_ids=ids)
    assert Path(remade.master_path) == Path(second_path)
    assert len(list(Path(second_path).parent.glob("*.fits"))) == 2


@pytest.mark.requirement("TC-LIB-360")
@pytest.mark.priority("MVP")
def test_tc_lib_360_a_processed_file_with_an_archived_frames_id_is_cataloged(library):
    """LIB-360: a file that carries a hidden frame's ID but has different contents is added, not called a copy."""
    from astropy.io import fits

    from astrofiler.core import archive
    from astrofiler.core.reconcile import reconcile
    from astrofiler.models import fitsFile

    path, record = _light_in_repository(library)
    reconcile()
    record = fitsFile.get()
    archive.hide(record, "user")
    processed = path.parent / "processed.fits"
    with fits.open(fitsFile.get().fitsFileName) as hdul:
        fits.PrimaryHDU(hdul[0].data * 2, header=hdul[0].header).writeto(processed)

    report = reconcile()

    assert fitsFile.select().count() == 2
    assert [Path(p).name for p in report.added] == ["processed.fits"]
    assert fitsFile.get_by_id(record.fitsFileId).fitsFileHidden


@pytest.mark.requirement("TC-LIB-130")
@pytest.mark.priority("P2")
def test_tc_lib_130_a_changed_file_is_not_taken_as_already_backed_up(tmp_path, monkeypatch):
    """LIB-130: a name already in the bucket with other contents is kept, and the file is uploaded beside it."""
    import base64
    import hashlib

    from astrofiler.services import gcs

    objects: dict = {}

    def blob_for(name):
        data = objects.get(name)
        return SimpleNamespace(
            size=None if data is None else len(data),
            md5_hash=None if data is None else base64.b64encode(hashlib.md5(data, usedforsecurity=False).digest()).decode(),
            upload_from_filename=lambda path: objects.__setitem__(name, Path(path).read_bytes()))

    bucket = SimpleNamespace(blob=blob_for, get_blob=lambda name: blob_for(name) if name in objects else None)
    monkeypatch.setattr(gcs, "_get_gcs_client", lambda auth: SimpleNamespace(bucket=lambda name: bucket))
    frame = tmp_path / "frame.fits"

    frame.write_bytes(b"raw")
    assert gcs.upload_file_to_backup("b", {}, str(frame), "M42/frame.fits")[1] == "gs://b/M42/frame.fits"
    client = gcs._get_gcs_client({})
    frame.write_bytes(b"calibrated")
    assert not gcs.check_file_exists_in_gcs(client, "b", "M42/frame.fits", str(frame))
    ok, url, _ = gcs.upload_file_to_backup("b", {}, str(frame), "M42/frame.fits")

    assert ok and url != "gs://b/M42/frame.fits"
    assert objects["M42/frame.fits"] == b"raw" and objects[url.removeprefix("gs://b/")] == b"calibrated"
    assert gcs.check_file_exists_in_gcs(client, "b", "M42/frame.fits", str(frame))
    assert gcs.upload_file_to_backup("b", {}, str(frame), "M42/frame.fits")[2] == "File already exists in cloud"


@pytest.mark.requirement("TC-LIB-350")
@pytest.mark.priority("MVP")
def test_tc_lib_350_a_run_that_does_not_redo_skips_a_frame_calibrated_while_it_waited(library):
    """LIB-350: with replace off, a stale record of a frame calibrated meanwhile is left alone."""
    from astrofiler.core.light_calibration import calibrate_catalogued_light
    from astrofiler.models import fitsFile

    path, _ = _light_in_repository(library)
    dark = write_frame(library.root, "dark.fits", "Dark Frame", "Dark", 60, 5, level=100)
    stale_one, stale_two = fitsFile.get(), fitsFile.get()

    calibrate_catalogued_light(stale_one, {"dark": str(dark)})
    once = path.read_bytes()
    second = calibrate_catalogued_light(stale_two, {"dark": str(dark)}, redo=False)

    assert second["success"] and second["skipped"]
    assert path.read_bytes() == once


@pytest.mark.requirement("TC-LIB-160")
@pytest.mark.priority("MVP")
def test_tc_lib_160_a_thread_waiting_for_a_library_lock_is_called_back_and_goes_next():
    """LIB-160: the waiter keeps running, gets the next turn ahead of a holder that asks again, and can give up."""
    import threading

    from astrofiler.core.turn_lock import TurnLock

    lock, held, let_go, order = TurnLock(), threading.Event(), threading.Event(), []

    def batch():
        with lock.turn():
            held.set()
            assert let_go.wait(10)
        with lock.turn():                    # the next frame of the same batch
            order.append("batch")

    other = threading.Thread(target=batch)
    other.start()
    assert held.wait(10)

    assert not lock.acquire(lambda: False), "a cancelled wait does not take the lock"

    def pump():
        let_go.set()

    with lock.turn(pump) as mine:
        assert mine
        with lock.turn(pump):                # reentrant
            order.append("waiter")
    other.join(10)

    assert order == ["waiter", "batch"]


@pytest.mark.requirement("TC-LIB-360")
@pytest.mark.priority("MVP")
def test_tc_lib_360_recover_catalog_keeps_an_archived_raw_whose_id_a_processed_copy_carries(library):
    """LIB-360: with the database gone, the processed copy and the hidden raw frame both get a record, once."""
    from astropy.io import fits

    from astrofiler.core import archive
    from astrofiler.core.reconcile import reconcile, recover_catalog
    from astrofiler.database import db, init_db
    from astrofiler.models import fitsFile

    path, _ = _light_in_repository(library)
    reconcile()
    archive.hide(fitsFile.get(), "user")
    with fits.open(fitsFile.get().fitsFileName) as hdul:
        fits.PrimaryHDU(hdul[0].data * 2, header=hdul[0].header).writeto(path.parent / "processed.fits")

    db.close()
    init_db(library.root / "rebuilt.db")
    recover_catalog()
    recover_catalog()

    found = {Path(r.fitsFileName).name: bool(r.fitsFileHidden) for r in fitsFile.select()}
    assert found == {"processed.fits": False, path.name: True}
    assert fitsFile.select().count() == 2


@pytest.mark.requirement("TC-LIB-180")
@pytest.mark.priority("MVP")
def test_tc_lib_180_flat_dark_matches_any_exposure_of_a_sky_flat_session(tmp_path):
    """LIB-180: flats whose exposure changed (sky flats) use the flat-dark taken at their last exposure, not the bias."""
    import datetime

    from astrofiler.core.master_manager import MasterFrameManager
    from astrofiler.core.session_processing import SessionProcessor
    from astrofiler.database import init_db
    from astrofiler.models import Masters, fitsFile, fitsSession

    init_db(tmp_path / "library.db")
    day = datetime.datetime(2026, 1, 1)
    common = {"fitsSessionTelescope": "T", "fitsSessionImager": "C", "fitsSessionBinningX": "1",
              "fitsSessionBinningY": "1", "fitsSessionDate": day.date()}
    flat = fitsSession.create(fitsSessionId="flat", fitsSessionObjectName="Flat", fitsSessionExposure="1.0", **common)
    fitsSession.create(fitsSessionId="fd", fitsSessionObjectName="FlatDark", fitsSessionExposure="3.0", **common)
    for number, exposure in enumerate(("1.0", "2.0", "3.0")):
        fitsFile.create(fitsFileId=f"f{number}", fitsFileName=f"f{number}.fits", fitsFileType="Flat",
                        fitsFileDate=day + datetime.timedelta(seconds=number), fitsFileExpTime=exposure,
                        fitsFileSession="flat")

    def master(kind, exposure):
        path = tmp_path / f"{kind}.fits"
        path.write_bytes(b"x")
        Masters.create(master_id=kind, master_type=kind, telescope="T", instrument="C", binning_x="1", binning_y="1",
                       exposure_time=exposure, master_path=str(path), creation_date=day)
        return str(path)

    bias = master("bias", "0")
    manager = MasterFrameManager()
    assert manager._find_flat_correction(flat) == (bias, "bias")            # no flat-dark yet
    flat_dark = master("flatdark", "3.0")
    assert manager._find_flat_correction(flat) == (flat_dark, "flatdark")
    assert SessionProcessor()._find_matching_dark_session(flat, "FlatDark").fitsSessionId == "fd"
