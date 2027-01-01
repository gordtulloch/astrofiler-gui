"""PROC: the processing service and its engines, and the processing results they must keep (LIB-050/LIB-060).

Frames are synthetic with known true values: a flat sky of ``SKY`` ADU with stars, seen through a vignetted optic, on top
of a ``BIAS`` pedestal and (for lights and darks) a ``DARK`` thermal signal. They go through the real Library ingest, so
matching, catalog records and file handling are tested along with the pixels.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from test_library_catalog import _TreeItem, ingest, library, qt_app  # noqa: F401  (library and qt_app are fixtures)

fits = pytest.importorskip("astropy.io.fits")

SIZE = 200
BIAS, DARK, FLAT_LEVEL, SKY = 500.0, 100.0, 20000.0, 1000.0
SHIFTS = [(0, 0), (3, -2), (-4, 5)]
GALILEO = Path(__file__).resolve().parents[1] / "src" / "astrofiler"


def vignette() -> np.ndarray:
    y, x = np.mgrid[0:SIZE, 0:SIZE]
    r2 = ((x - SIZE / 2) ** 2 + (y - SIZE / 2) ** 2) / (2 * (SIZE / 2) ** 2)
    return (1.0 - 0.3 * r2).astype(np.float64)


#: What a perfectly calibrated sky pixel reads. Galileo normalises the flat by its median, Siril by the mean of
#: its middle.
CALIBRATED_SKY = SKY * float(np.median(vignette()))
SIRIL_CALIBRATED_SKY = SKY * float(np.mean(vignette()[SIZE // 3:SIZE - SIZE // 3, SIZE // 3:SIZE - SIZE // 3]))


def calibrated_sky(engine_name: str) -> float:
    return SIRIL_CALIBRATED_SKY if engine_name == "Siril" else CALIBRATED_SKY


def star_field(dy: int = 0, dx: int = 0) -> np.ndarray:
    rng = np.random.default_rng(7)
    y, x = np.mgrid[0:SIZE, 0:SIZE]
    field = np.zeros((SIZE, SIZE))
    for sy, sx, peak in zip(rng.uniform(20, SIZE - 20, 30), rng.uniform(20, SIZE - 20, 30), rng.uniform(1500, 8000, 30),
                            strict=True):
        field += peak * np.exp(-((x - sx - dx) ** 2 + (y - sy - dy) ** 2) / (2 * 2.0 ** 2))
    return field


def _write(path: Path, data: np.ndarray, frame_type: str, obj: str, exposure: float, minute: int, *, filt: str = "",
           dtype: str = "uint16") -> Path:
    header = fits.Header()
    header["IMAGETYP"], header["OBJECT"], header["EXPTIME"] = frame_type, obj, exposure
    if filt:
        header["FILTER"] = filt
    header["DATE-OBS"], header["CCD-TEMP"] = f"2026-09-16T22:{minute:02d}:00", -10.0
    header["XBINNING"] = header["YBINNING"] = 1
    header["TELESCOP"], header["INSTRUME"], header["GAIN"], header["OFFSET"] = "TestScope", "TestCam", 100, 10
    fits.PrimaryHDU(np.asarray(data).round().astype(dtype), header=header).writeto(path)
    return path


def _noise(seed: int, sigma: float = 2.0) -> np.ndarray:
    return np.random.default_rng(seed).normal(0.0, sigma, (SIZE, SIZE))


def write_sky(folder: Path, *, bias: bool = True) -> None:
    """Three lights (dithered), and three each of bias, dark and flat frames."""
    vig = vignette()
    for i, (dy, dx) in enumerate(SHIFTS):
        light = BIAS + DARK + (SKY + star_field(dy, dx)) * vig + _noise(i)
        _write(folder / f"light_{i}.fits", light, "Light Frame", "M42", 60, i, filt="Ha")
    for i in range(3):
        if bias:
            _write(folder / f"bias_{i}.fits", BIAS + _noise(30 + i), "Bias Frame", "Bias", 0, 30 + i)
        _write(folder / f"dark_{i}.fits", BIAS + DARK + _noise(10 + i), "Dark Frame", "Dark", 60, 40 + i)
        _write(folder / f"flat_{i}.fits", BIAS + FLAT_LEVEL * vig + _noise(20 + i), "Flat Field", "Flat", 2, 50 + i,
               filt="Ha")


def build_library(library, *, bias: bool = True) -> SimpleNamespace:
    """Ingest the synthetic sky and build its masters; returns the light session and the config."""
    from astrofiler.core.auto_calibration import create_master_frames, load_config
    from astrofiler.models import fitsSession

    write_sky(library.incoming, bias=bias)
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()
    config = load_config()
    assert create_master_frames(config) is True
    return SimpleNamespace(config=config, session=fitsSession.get(fitsSession.fitsSessionObjectName == "M42"))


def master_data(kind: str) -> np.ndarray:
    from astrofiler.models import Masters

    return fits.getdata(Masters.get(Masters.master_type == kind).master_path).astype(np.float64)


def live_lights(session) -> list:
    from astrofiler.core.utils import session_light_frames

    return session_light_frames(session, calibrated_only=False)


def digest(folder: Path) -> dict[str, str]:
    """Hashes of the raw frames of a repository (not masters or anything processing wrote)."""
    skip = ("cal_", "stack_", "photometric_stack_", "Master-")
    return {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in folder.rglob("*.fits") if not p.name.startswith(skip)}


def calibrate(sky) -> None:
    from astrofiler.core.auto_calibration import calibrate_light_frames

    assert calibrate_light_frames(sky.config, session_id=str(sky.session.fitsSessionId)) is True


def stack(sky, *, photometric: bool = False) -> Path:
    from commands import Stack as command

    assert command.stack_session(str(sky.session.fitsSessionId), dry_run=False, logger=logging.getLogger("test"),
                                 photometric=photometric) is True
    pattern = "photometric_stack_*.fits" if photometric else "stack_*.fits"
    (path,) = Path(live_lights(sky.session)[0].fitsFileName).parent.glob(pattern)
    return path


def centre_and_corner(data: np.ndarray) -> tuple[float, float]:
    """Median sky at the middle and near a corner, clear of the dither border."""
    return float(np.median(data[80:120, 80:120])), float(np.median(data[8:40, 8:40]))


FAKE = str(Path(__file__).with_name("fake_siril_cli.py"))


def _service_on(engine: str, tmp_path: Path, monkeypatch):
    """Make the process-wide service one that does its masters and calibration with *engine*."""
    from astrofiler.processing import service as service_module
    from astrofiler.processing.settings import ProcessingSettings
    from astrofiler.processing.siril.process import find_siril_cli

    path = ""
    if engine == "fake":
        config = tmp_path / "fake.json"
        config.write_text("{}")
        monkeypatch.setenv("FAKE_SIRIL", str(config))
        path = FAKE
    elif engine == "siril" and not find_siril_cli():
        pytest.skip("Siril is not installed")
    settings = ProcessingSettings(engine="internal" if engine == "internal" else "auto", siril_path=path,
                                  work_folder=str(tmp_path / "siril work"))
    monkeypatch.setattr(service_module, "load_settings", lambda: settings)
    service = service_module.ProcessingService()
    service.load(background=False)
    monkeypatch.setattr(service_module, "_service", service)
    return service


ENGINES = ["internal", "fake", pytest.param("siril", marks=pytest.mark.integration)]


@pytest.fixture(params=ENGINES)
def engine(request, tmp_path, monkeypatch):
    """Each engine in turn: internal, Siril's code against the stand-in, and the installed Siril. Gives the name
    that the files it makes should record."""
    service = _service_on(request.param, tmp_path, monkeypatch)
    if request.param != "internal":
        assert service.status.state == "ready", service.status.reason
    yield "Internal" if request.param == "internal" else "Siril"
    service.shutdown()


@pytest.fixture(params=["internal", pytest.param("siril", marks=pytest.mark.integration)])
def real_engine(request, tmp_path, monkeypatch):
    """The engines that really register frames."""
    service = _service_on(request.param, tmp_path, monkeypatch)
    yield "Internal" if request.param == "internal" else "Siril"
    service.shutdown()


# ---------------------------------------------------------------------------
# Results that were right before the processing service and must not change
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-050")
@pytest.mark.priority("MVP")
def test_tc_lib_050_masters_hold_the_known_levels(library, engine):
    """LIB-050: bias and dark masters hold their ADU levels; the flat has the vignetting and no bias pedestal."""
    build_library(library)

    assert np.median(master_data("bias")) == pytest.approx(BIAS, abs=2)
    assert np.median(master_data("dark")) == pytest.approx(BIAS + DARK, abs=2)
    flat = master_data("flat")
    assert flat / np.median(flat) == pytest.approx(vignette() / np.median(vignette()), abs=0.01)


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("photometric", [False, True])
def test_tc_lib_060_stack_registers_dithered_frames(library, photometric, real_engine):
    """LIB-060: a stack lines the dithered stars up on the reference frame and keeps the frames' level."""
    from astrofiler.models import fitsFile, fitsSession

    write_sky(library.incoming)
    processor, _ = ingest(library)
    processor.createLightSessions()
    fitsFile.update(fitsFileCalibrated=1).where(fitsFile.fitsFileType == "LIGHT FRAME").execute()   # as delivered
    # The stars are checked where frame 0 has them, so make it the reference: without quality figures that is the
    # first frame ingested, and the order a folder is listed in differs from one filesystem to another.
    lights = fitsFile.fitsFileType == "LIGHT FRAME"
    fitsFile.update(fitsFileAvgHFRArcsec=2.0).where(lights).execute()
    first = fitsFile.fitsFileName.contains("-20260916220000-")
    assert fitsFile.update(fitsFileAvgHFRArcsec=1.0).where(lights & first).execute() == 1
    sky = SimpleNamespace(session=fitsSession.get(fitsSession.fitsSessionObjectName == "M42"))

    data = fits.getdata(stack(sky, photometric=photometric)).astype(np.float64)

    expected_sky = BIAS + DARK + SKY * vignette()
    assert np.median(data[80:120, 80:120]) == pytest.approx(np.median(expected_sky[80:120, 80:120]), rel=0.01)
    stars = star_field()
    ys, xs = np.where(stars > 3000)
    inside = (ys > 10) & (ys < SIZE - 10) & (xs > 10) & (xs < SIZE - 10)
    excess = data[ys[inside], xs[inside]] - expected_sky[ys[inside], xs[inside]]
    assert np.median(excess / (stars * vignette())[ys[inside], xs[inside]]) == pytest.approx(1.0, abs=0.08), \
        "registered stars stay sharp and bright"


@pytest.mark.requirement("TC-LIB-050")
@pytest.mark.priority("MVP")
def test_tc_lib_050_new_masters_are_float_and_flats_normalised(library, engine):
    """LIB-050: bias and dark masters are float ADU; the flat is normalised to 1 and clipped, not just a median."""
    from astrofiler.models import Masters

    build_library(library)

    assert master_data("bias").std() < 2.5
    for kind in ("bias", "dark", "flat"):
        assert fits.getdata(Masters.get(Masters.master_type == kind).master_path).dtype.kind == "f", kind
    assert np.median(master_data("flat")) == pytest.approx(1.0, abs=0.01)
    assert float(fits.getheader(Masters.get(Masters.master_type == "flat").master_path)["REJECTED"].rstrip("%")) < 5


# ---------------------------------------------------------------------------
# Light calibration: one implementation, correct values
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("bias", [True, False])
def test_tc_lib_060_calibration_removes_dark_or_bias_but_not_both(library, bias, engine):
    """LIB-060: with a dark (which holds the bias) the bias is neither left in nor taken off twice."""
    from astrofiler.core import lineage
    from astrofiler.models import fitsFile

    sky = build_library(library, bias=bias)
    calibrate(sky)

    calibrated = list(live_lights(sky.session))
    assert len(calibrated) == 3 and all("Archive" not in Path(f.fitsFileName).parts for f in calibrated)
    for record in calibrated:
        data = fits.getdata(record.fitsFileName)
        assert data.dtype.kind == "f"
        assert centre_and_corner(data) == pytest.approx((calibrated_sky(engine),) * 2, rel=0.01)
        assert record.fitsFileCalibrated == 1 and lineage.calibration_source(record)
    sources = fitsFile.select().where(fitsFile.fitsFileHidden == True, fitsFile.fitsFileType == "LIGHT FRAME")
    assert sources.count() == 3


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_screen_and_command_calibrate_identically(library, qt_app, monkeypatch, engine):
    """LIB-060: the Sessions screen and the command line run the same calibration."""
    from astrofiler.ui import sessions_widget as sw

    sky = build_library(library)
    item = _TreeItem([None, None, "d"], user_role=sky.session.fitsSessionId, parent=_TreeItem(["M42"]))
    result = sw.SessionsWidget().calibrate_session(item, confirm=False, show_results=False)

    assert result == {"total": 3, "calibrated": 3, "skipped": 0, "errors": 0}
    for record in live_lights(sky.session):
        assert centre_and_corner(fits.getdata(record.fitsFileName)) == pytest.approx(
            (calibrated_sky(engine),) * 2, rel=0.01)


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_negative_values_are_kept(tmp_path, engine):
    """LIB-060: a pixel below zero after calibration stays below zero; nothing shifts the frame."""
    from astrofiler.processing import CalibrationRequest, get_processing_service

    def plain(name, value):
        path = tmp_path / name
        fits.PrimaryHDU(np.full((32, 32), value, dtype="float32")).writeto(path)
        return str(path)

    result = get_processing_service().calibrate_light(CalibrationRequest(
        light_path=plain("light.fits", 400.0), dark_master=plain("dark.fits", 1000.0),
        output_path=str(tmp_path / "cal.fits")))

    assert result["success"], result
    assert np.all(fits.getdata(result["output_path"]) == -600.0)


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_stack_uses_the_calibrated_frames(library, real_engine):
    """LIB-060: after command-line calibration the stack is made from the calibrated frames, not the originals."""
    sky = build_library(library)
    calibrate(sky)

    data = fits.getdata(stack(sky))

    assert centre_and_corner(data) == pytest.approx((calibrated_sky(real_engine),) * 2, rel=0.02)


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_falsely_flagged_originals_are_calibrated_again(library):
    """LIB-060: an original that an earlier version flagged calibrated, but never changed, is not taken as calibrated."""
    from datetime import datetime

    from astrofiler.core.utils import session_light_frames
    from astrofiler.models import fitsFile

    sky = build_library(library)
    fitsFile.update(fitsFileCalibrated=1, fitsFileCalibrationDate=datetime(2026, 9, 17)).where(
        fitsFile.fitsFileType == "LIGHT FRAME").execute()

    assert session_light_frames(sky.session, calibrated_only=True) == []
    calibrate(sky)
    assert len(session_light_frames(sky.session, calibrated_only=True)) == 3


@pytest.mark.requirement("TC-LIB-060")
@pytest.mark.priority("MVP")
def test_tc_lib_060_forced_recalibration_starts_from_the_original(library, engine):
    """LIB-060: --force redoes a calibrated frame from its original, never calibrating a calibrated frame."""
    from astrofiler.core.auto_calibration import calibrate_light_frames

    sky = build_library(library)
    calibrate(sky)
    first = {r.fitsFileName: fits.getdata(r.fitsFileName).copy() for r in live_lights(sky.session)}
    name = next(iter(first))
    fits.writeto(name, first[name] - 300.0, fits.getheader(name), overwrite=True)      # as a wrong old result

    assert calibrate_light_frames(sky.config, session_id=str(sky.session.fitsSessionId), force_recalibrate=True)

    assert {r.fitsFileName for r in live_lights(sky.session)} == set(first)
    for path, data in first.items():
        assert np.array_equal(fits.getdata(path), data)


def _plain(folder: Path, name: str, data, **cards) -> str:
    header = fits.Header()
    header.update(cards)
    fits.PrimaryHDU(np.asarray(data, dtype="float32"), header=header).writeto(folder / name)
    return str(folder / name)


@pytest.mark.requirement("TC-PROC-100")
@pytest.mark.priority("MVP")
def test_tc_proc_100_colour_frames_hot_pixels_and_headers(tmp_path, engine):
    """PROC-100: a colour (RGGB) frame is calibrated pixel by pixel, a hot pixel goes with the dark, and the file
    has the same type, orientation and header keys whichever engine did it."""
    from astrofiler.processing import CalibrationRequest, get_processing_service

    y, x = np.mgrid[0:64, 0:64]
    colour = np.where((y % 2 == 0) & (x % 2 == 0), 0.6, np.where((y % 2 == 1) & (x % 2 == 1), 0.8, 1.0))
    sky = (1000.0 + 3 * y + x) * colour                       # not symmetric, so a flip would show
    dark = np.full((64, 64), 600.0)
    dark[5, 9] = 40000.0                                      # hot
    flat = 20000.0 * colour * (1.0 - 0.002 * x)
    request = CalibrationRequest(
        light_path=_plain(tmp_path, "light.fits", sky * flat / np.median(flat) + dark, BAYERPAT="RGGB"),
        dark_master=_plain(tmp_path, "dark.fits", dark), flat_master=_plain(tmp_path, "flat.fits", flat,
                                                                           FLATCORR="BIAS"),
        output_path=str(tmp_path / "cal.fits"))

    result = get_processing_service().calibrate_light(request)

    assert result["success"], result
    with fits.open(result["output_path"]) as hdul:
        data, header = hdul[0].data, hdul[0].header
        assert data.dtype == np.dtype(">f4")
        level = 1.0
        if engine == "Siril":           # one overall factor, from normalising the flat by the mean of its middle
            level = float(np.median(data / sky))
            assert level == pytest.approx(np.mean(flat[21:43, 21:43]) / np.median(flat), rel=0.01)
        assert data == pytest.approx(sky * level, abs=0.05)
        assert header["BAYERPAT"] == "RGGB" and header["PROCENG"] == engine
        assert header["CALMETOD"] == ("Siril" if engine == "Siril" else "Numpy")
        assert {"CALIBRAT", "MDARK", "MFLAT", "CALSOFTW"} <= set(header) or header["CALIBRAT"]


@pytest.mark.requirement("TC-PROC-100")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("made_by, used_by", [
    ("internal", "fake"), ("fake", "internal"),
    pytest.param("internal", "siril", marks=pytest.mark.integration),
    pytest.param("siril", "internal", marks=pytest.mark.integration),
])
def test_tc_proc_100_a_master_from_either_engine_calibrates_in_the_other(library, tmp_path, monkeypatch, made_by,
                                                                        used_by):
    """PROC-100: masters made by one engine calibrate correctly with the other."""
    from astrofiler.models import Masters

    first = _service_on(made_by, tmp_path, monkeypatch)
    sky = build_library(library)
    first.shutdown()
    second = _service_on(used_by, tmp_path, monkeypatch)
    calibrate(sky)
    second.shutdown()

    names = {"internal": "Internal", "fake": "Siril", "siril": "Siril"}
    for master in Masters.select():
        assert fits.getheader(master.master_path)["PROCENG"] == names[made_by]
    for record in live_lights(sky.session):
        assert fits.getheader(record.fitsFileName)["PROCENG"] == names[used_by]
        assert centre_and_corner(fits.getdata(record.fitsFileName)) == pytest.approx(
            (calibrated_sky(names[used_by]),) * 2, rel=0.01)


@pytest.mark.requirement("TC-PROC-100")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("other", ["fake", pytest.param("siril", marks=pytest.mark.integration)])
def test_tc_proc_100_both_engines_write_the_same_master(tmp_path, monkeypatch, other):
    """PROC-100: the same frames give masters that agree within the noise and carry the same header cards, an
    outlier is rejected, and a flat has its correction master taken off."""
    from astrofiler.processing import MasterRequest

    rng = np.random.default_rng(3)
    correction = _plain(tmp_path, "bias.fits", np.full((48, 40), 500.0))
    frames = {"bias": [], "flat": []}
    for i in range(10):
        bias = 500.0 + rng.normal(0, 3, (48, 40))
        if i == 3:
            bias[7, 7] = 30000.0                              # a cosmic ray
        frames["bias"].append(_plain(tmp_path, f"b{i}.fits", bias))
        level = 15000.0 + 1000 * i                            # the flats differ in brightness, as at twilight
        flat = level * (1.0 - 0.004 * np.arange(40)) + rng.normal(0, 30, (48, 40))
        frames["flat"].append(_plain(tmp_path, f"f{i}.fits", flat + 500.0))

    made = {}
    for name in ("internal", other):
        service = _service_on(name, tmp_path, monkeypatch)
        for kind, files in frames.items():
            out = str(tmp_path / f"{name}-{kind}.fits")
            result = service.combine_master(MasterRequest(
                files=files, output_path=out, kind=kind, correction_path=correction if kind == "flat" else None))
            assert result.success and result.flat_corrected == (kind == "flat")
            made[name, kind] = (fits.getdata(out).astype(np.float64), fits.getheader(out))
        service.shutdown()

    for kind, tolerance in (("bias", 0.5), ("flat", 0.002)):
        (ours, our_header), (theirs, their_header) = made["internal", kind], made[other, kind]
        difference = np.abs(ours - theirs)
        difference[7, 7] = 0                                  # the stand-in takes a plain mean; see below
        assert difference.mean() < tolerance, kind
        assert set(our_header) == set(their_header), kind
    if other == "siril":
        assert made[other, "bias"][0][7, 7] == pytest.approx(500, abs=5)
    assert np.median(made[other, "flat"][0]) == pytest.approx(1.0, abs=0.01)


@pytest.mark.requirement("TC-PROC-050")
@pytest.mark.priority("MVP")
def test_tc_proc_050_the_sessions_screen_offers_the_internal_engine(library, qt_app, tmp_path, monkeypatch):
    """PROC-050: when Siril fails a session's frames its reason is shown, and accepting the offer calibrates them
    internally."""
    from astrofiler.ui import processing_page
    from astrofiler.ui import sessions_widget as sw

    service = _service_on("fake", tmp_path, monkeypatch)
    sky = build_library(library)
    (tmp_path / "fake.json").write_text(json.dumps({"error_on": "calibrate_single", "reason": "out of memory"}))
    service.shutdown()                                        # so the next command starts a process that fails
    asked: list[str] = []

    def accept(parent, reason):
        asked.append(reason)
        return True

    monkeypatch.setattr(processing_page, "offer_internal_engine", accept)
    monkeypatch.setattr(sw.QMessageBox, "information", lambda *a, **k: None)
    monkeypatch.setattr(sw.QMessageBox, "warning", lambda *a, **k: None)
    item = _TreeItem([None, None, "d"], user_role=sky.session.fitsSessionId, parent=_TreeItem(["M42"]))

    result = sw.SessionsWidget().calibrate_session(item, confirm=False, show_results=True)

    assert len(asked) == 1 and "out of memory" in asked[0]
    assert result["errors"] == 0
    for record in live_lights(sky.session):
        assert fits.getheader(record.fitsFileName)["PROCENG"] == "Internal"
    service.shutdown()


@pytest.mark.requirement("TC-PROC-050")
@pytest.mark.priority("MVP")
def test_tc_proc_050_the_calibration_screen_offers_to_run_internally(qt_app, monkeypatch):
    """PROC-050: when the command reports that Siril failed, the screen shows the reason and can run it internally."""
    from PySide6.QtCore import QProcess

    from astrofiler.processing.types import SIRIL_FAILED_MARKER
    from astrofiler.ui import processing_page
    from astrofiler.ui.calibration_widget import CalibrationWidget

    widget = CalibrationWidget()
    assert widget.command(internal=True)[1][-1] == "--internal" and "--internal" not in widget.command()[1]
    asked, again = [], []
    monkeypatch.setattr(processing_page, "offer_internal_engine", lambda parent, reason: asked.append(reason) or True)
    monkeypatch.setattr(widget, "run", lambda **kw: again.append(kw))
    widget._process = QProcess(widget)
    widget._run_output = [f"...\n{SIRIL_FAILED_MARKER}out of memory\nRun again with --internal\n"]
    monkeypatch.setattr(widget, "_read_output", lambda: None)

    widget._finished(0, QProcess.ExitStatus.NormalExit)

    assert asked == ["out of memory"] and again == [{"internal": True}]


@pytest.mark.requirement("TC-PROC-050")
@pytest.mark.priority("MVP")
def test_tc_proc_050_the_command_reports_a_siril_failure_and_takes_internal(library, tmp_path, monkeypatch, capsys):
    """PROC-050: the command says why Siril failed; with --internal Siril is not loaded and the work is done."""
    from commands import AutoCalibration as auto_calibration
    from astrofiler.processing.types import SIRIL_FAILED_MARKER

    write_sky(library.incoming)
    processor, _ = ingest(library)
    processor.createCalibrationSessions()
    service = _service_on("fake", tmp_path, monkeypatch)
    (tmp_path / "fake.json").write_text(json.dumps({"error_on": "stack", "reason": "out of memory"}))
    service.shutdown()
    monkeypatch.setattr(service, "load", lambda **kw: None)          # already loaded; its next process fails

    monkeypatch.setattr(sys, "argv", ["galileo-auto-calibration", "--operation", "masters"])
    auto_calibration.main()
    out = capsys.readouterr().out
    assert SIRIL_FAILED_MARKER in out and "out of memory" in out

    with service.internal_only():                                    # as a fresh --internal process is
        monkeypatch.setattr(sys, "argv", ["galileo-auto-calibration", "--operation", "masters", "--internal"])
        assert auto_calibration.main() == 0
    assert SIRIL_FAILED_MARKER not in capsys.readouterr().out
    assert master_data("bias").size
    service.shutdown()


# ---------------------------------------------------------------------------
# Stacks and the service
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("photometric", [False, True])
def test_tc_lib_250_stack_is_marked_and_never_ingested_as_a_light(library, photometric, real_engine):
    """LIB-250: a stack is IMAGETYP = STACK, so a repository scan does not catalog it as a light frame."""
    import shutil

    from astrofiler.models import fitsFile

    sky = build_library(library)
    calibrate(sky)
    path = stack(sky, photometric=photometric)
    assert fits.getheader(path)["IMAGETYP"] == "STACK"

    shutil.copy(path, library.incoming / "again.fits")
    before = fitsFile.select().count()
    ingest(library)
    assert fitsFile.select().count() == before


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
def test_tc_lib_250_photometric_stack_reads_compressed_frames(tmp_path, real_engine):
    """LIB-250: a frame whose image sits in a compressed extension stacks like any other."""
    from astrofiler.processing import StackRequest, get_processing_service

    paths = []
    for i, (dy, dx) in enumerate(SHIFTS):
        path = tmp_path / f"light_{i}.fits"
        data = (SKY + star_field(dy, dx) + _noise(i)).astype("float32")
        fits.HDUList([fits.PrimaryHDU(), fits.CompImageHDU(data, compression_type="GZIP_2", quantize_level=0)]).writeto(path)
        paths.append(str(path))

    out = tmp_path / "out.fits"
    assert get_processing_service().stack(StackRequest(files=paths, output_path=str(out), mode="photometric"))
    assert np.median(fits.getdata(out)) == pytest.approx(np.median(SKY + star_field()), rel=0.02)


@pytest.mark.requirement("TC-PROC-090")
@pytest.mark.priority("MVP")
def test_tc_proc_090_outputs_record_the_engine(library, caplog):
    """PROC-090: masters, calibrated frames and stacks record the engine and its version, and so does the log."""
    from astrofiler import __version__
    from astrofiler.models import Masters

    with caplog.at_level(logging.INFO, logger="astrofiler.processing"):
        sky = build_library(library)
        calibrate(sky)
        paths = [m.master_path for m in Masters.select()] + [r.fitsFileName for r in live_lights(sky.session)]
        paths.append(str(stack(sky)))

    for path in paths:
        header = fits.getheader(path)
        assert (header["PROCENG"], header["PROCVER"]) == ("Internal", __version__), path
    assert "Internal engine" in caplog.text


@pytest.mark.requirement("TC-PROC-110")
@pytest.mark.priority("MVP")
def test_tc_proc_110_originals_are_never_modified(library, engine):
    """PROC-110: masters, calibration and both stacks leave every original frame byte-identical."""
    write_sky(library.incoming)
    ingest(library)
    before = digest(library.repo)
    assert len(before) == 12

    from astrofiler.core.auto_calibration import create_master_frames, load_config
    from astrofiler.models import fitsSession
    from astrofiler.core import fitsProcessing

    processor = fitsProcessing()
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()
    sky = SimpleNamespace(config=load_config(),
                          session=fitsSession.get(fitsSession.fitsSessionObjectName == "M42"))
    assert create_master_frames(sky.config)
    calibrate(sky)
    stack(sky)
    stack(sky, photometric=True)

    assert set(before.values()) <= set(digest(library.repo).values())       # moved, perhaps, but unchanged


@pytest.mark.requirement("TC-PROC-110")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("mode", ["deep", "photometric"])
def test_tc_proc_110_cancel_leaves_no_partial_output(tmp_path, mode):
    """PROC-110: cancelling from the progress callback raises and leaves neither the output nor a part of it."""
    from astrofiler.processing import ProcessingCancelled, StackRequest, get_processing_service

    paths = []
    for i, (dy, dx) in enumerate(SHIFTS):
        path = tmp_path / f"light_{i}.fits"
        fits.PrimaryHDU((SKY + star_field(dy, dx) + _noise(i)).astype("float32")).writeto(path)
        paths.append(str(path))
    before = sorted(p.name for p in tmp_path.iterdir())

    def cancel(current, total, message):
        if current >= 40 or message.startswith("Stacking"):
            raise RuntimeError("Stack cancelled by user")

    with pytest.raises(ProcessingCancelled):
        get_processing_service().stack(
            StackRequest(files=paths, output_path=str(tmp_path / "out.fits"), mode=mode), cancel)

    assert sorted(p.name for p in tmp_path.iterdir()) == before


@pytest.mark.requirement("TC-PROC-130")
@pytest.mark.priority("MVP")
def test_tc_proc_130_one_job_runs_at_a_time(tmp_path):
    """PROC-130: a second job waits for the first, reporting that it is waiting."""
    import threading

    from astrofiler.processing import ProcessingService, StackRequest, StackResult

    release, started, order = threading.Event(), threading.Event(), []

    class Slow:
        name, version = "Slow", "1"

        def stack(self, request, progress):
            order.append(("start", request.output_path))
            started.set()
            release.wait(5)
            order.append(("end", request.output_path))
            return StackResult(False)

    service = ProcessingService(Slow())
    first, second = str(tmp_path / "a.fits"), str(tmp_path / "b.fits")
    waiting = []

    def note(current, total, message):
        waiting.append(message)
        release.set()

    thread = threading.Thread(target=lambda: service.stack(StackRequest([], first)))
    thread.start()
    assert started.wait(5)
    service.stack(StackRequest([], second), note)
    thread.join(5)

    assert [kind for kind, _ in order] == ["start", "end", "start", "end"]
    assert waiting and "Waiting" in waiting[0]


@pytest.mark.requirement("TC-PROC-010")
@pytest.mark.priority("MVP")
def test_tc_proc_010_only_the_processing_service_calls_the_processing_functions():
    """PROC-010: no module outside astrofiler.processing reaches a processing function or builds a live stacker itself."""
    #: name -> the module that defines it (which may use it)
    guarded = {
        "_create_master_sigma_clip": "library/core/master_stacking.py",
        "stack_internal": "processing/stacking.py",
        "_calibrated_flat_copies": "library/core/master_manager.py",
        "calibrate_light_frame": "library/core/light_calibration.py",
        "LiveStacker": "livestack.py",
        "MosaicStacker": "livestack.py",
    }
    offenders = []
    for path in GALILEO.rglob("*.py"):
        relative = path.relative_to(GALILEO).as_posix()
        if relative.startswith("processing/"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
            elif isinstance(node, ast.Attribute):
                name = node.attr
            else:
                continue
            # Naming a class in a type annotation is fine; building one, or touching a function, is not.
            if name in ("LiveStacker", "MosaicStacker") and not isinstance(node, ast.Call):
                continue
            if name in guarded and guarded[name] != relative:
                offenders.append(f"{relative}:{node.lineno} {name}")
    assert offenders == []


# ---------------------------------------------------------------------------
# Stacking (LIB-250)
# ---------------------------------------------------------------------------

FIELD = 400
_STARS = [(y, x, 4000.0 + 700 * n) for n, (y, x) in enumerate(
    (y, x) for y in (60, 130, 200, 270, 340) for x in (55 + 0.3, 125.6, 205, 275.4, 345))]


def _field(dy=0.0, dx=0.0, angle=0.0, *, scale=1.0) -> np.ndarray:
    """Stars at known fluxes, shifted and rotated about the middle. Positions are jittered off a grid so that star
    matching is not ambiguous."""
    jitter = np.random.default_rng(11).uniform(-18, 18, (len(_STARS), 2))
    y, x = np.mgrid[0:FIELD, 0:FIELD]
    out = np.zeros((FIELD, FIELD))
    cos, sin, mid = np.cos(angle), np.sin(angle), FIELD / 2
    for (sy, sx, peak), (jy, jx) in zip(_STARS, jitter, strict=True):
        v = sin * (sx + jx - mid) + cos * (sy + jy - mid) + mid + dy
        u = cos * (sx + jx - mid) - sin * (sy + jy - mid) + mid + dx
        out += scale * peak * np.exp(-((x - u) ** 2 + (y - v) ** 2) / (2 * 2.0 ** 2))
    return out


def _star_positions() -> list[tuple[float, float]]:
    jitter = np.random.default_rng(11).uniform(-18, 18, (len(_STARS), 2))
    return [(sx + jx, sy + jy) for (sy, sx, _), (jy, jx) in zip(_STARS, jitter, strict=True)]


DITHERS = [(0, 0, 0), (7.3, -4.6, 0.012), (-9.5, 6.2, -0.02), (3.1, 2.25, 0.005), (-4.4, -7.7, 0.0), (5.5, 8.5, 0.017),
           (-2.7, 3.4, -0.008), (8.2, 1.1, 0.01)]


def _night(folder: Path, count: int, *, name="light", sky=1000.0, exposure=60.0, noise=6.0, start=0) -> list[str]:
    """*count* dithered frames of the field; the signal scales with the exposure."""
    paths = []
    for i in range(count):
        dy, dx, angle = DITHERS[(start + i) % len(DITHERS)]
        data = sky + _field(dy, dx, angle, scale=exposure / 60.0) + np.random.default_rng(100 + start + i).normal(
            0, noise, (FIELD, FIELD))
        paths.append(_plain(folder, f"{name}_{i}.fits", data, EXPTIME=exposure,
                            **{"DATE-OBS": f"2026-09-{16 + start // 4:02d}T22:{i:02d}:00"}))
    return paths


def _fluxes(data: np.ndarray) -> np.ndarray:
    import sep

    image = np.ascontiguousarray(data, dtype=np.float64)
    positions = np.array(_star_positions())
    flux, _, _ = sep.sum_circle(image, positions[:, 0], positions[:, 1], 9.0, bkgann=(13.0, 19.0), subpix=10)
    return flux


def _stack(files, out, **options):
    from astrofiler.processing import StackRequest, get_processing_service

    result = get_processing_service().stack(StackRequest(files=files, output_path=str(out), **options))
    assert result, result
    return result, fits.getdata(out).astype(np.float64), fits.getheader(out)


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
def test_tc_lib_250_photometric_stack_keeps_star_fluxes_within_one_percent(tmp_path, real_engine):
    """LIB-250: the accuracy gate. Fluxes in a photometric stack of dithered, rotated frames are within 1 % of the
    truth in the reference frame's exposure."""
    _, data, header = _stack(_night(tmp_path, 8), tmp_path / "out.fits", mode="photometric")

    error = np.abs(_fluxes(data) / _fluxes(1000.0 + _field()) - 1.0)
    assert error.max() < 0.01, f"{real_engine}: worst {error.max():.4f}, mean {error.mean():.4f}"
    assert header["PROCENG"] == real_engine and header["IMAGETYP"] == "STACK"
    assert np.median(data) == pytest.approx(1000.0, abs=2)


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("frames, method", [(4, "Percentile"), (8, "Winsorized")])
def test_tc_lib_250_rejection_suits_the_number_of_frames(tmp_path, real_engine, frames, method):
    """LIB-250: percentile clipping below 6 frames and winsorized sigma from 6 remove a satellite trail."""
    files = _night(tmp_path, frames)
    with fits.open(files[2], mode="update") as hdul:
        hdul[0].data[30:33, :] += 20000.0

    result, data, header = _stack(files, tmp_path / "out.fits")

    assert result.used == frames and header["METHOD"].startswith(method)
    assert np.median(data[31, 100:300]) == pytest.approx(1000.0, abs=15), "the trail is gone"
    assert _fluxes(data) == pytest.approx(_fluxes(1000.0 + _field()), rel=0.02)


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("mode, tolerance", [("photometric", 0.01), ("deep", 0.02)])
def test_tc_lib_250_nights_of_different_exposures_and_skies_combine(tmp_path, real_engine, mode, tolerance):
    """LIB-250: frames from two nights, at 60 s and 120 s under different skies, stack to the reference's scale."""
    files = _night(tmp_path, 4) + _night(tmp_path, 4, name="later", sky=3000.0, exposure=120.0, start=4)

    result, data, header = _stack(files, tmp_path / "out.fits", mode=mode)

    assert result.used == 8 and header["EXPTIME"] == 60.0 and header["LIVETIME"] == 720.0
    assert np.median(data) == pytest.approx(1000.0, abs=3)
    assert _fluxes(data) == pytest.approx(_fluxes(1000.0 + _field()), rel=tolerance)


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("green_only", [False, True])
def test_tc_lib_250_colour_frames_are_debayered_before_registering(tmp_path, real_engine, green_only):
    """LIB-250: a colour mosaic stacks as three colour planes (or the green one, for photometry), not as a mosaic."""
    y, x = np.mgrid[0:FIELD, 0:FIELD]
    colour = np.where((y % 2 == 0) & (x % 2 == 0), 0.5, np.where((y % 2 == 1) & (x % 2 == 1), 0.8, 1.0))
    files = []
    for i, (dy, dx, angle) in enumerate(DITHERS[:4]):
        data = (1000.0 + _field(dy, dx, angle)) * colour + np.random.default_rng(i).normal(0, 4, colour.shape)
        files.append(_plain(tmp_path, f"c{i}.fits", data, BAYERPAT="RGGB", EXPTIME=60.0))

    _, data, header = _stack(files, tmp_path / "out.fits", mode="photometric", green_only=green_only)

    assert "BAYERPAT" not in header
    if green_only:
        assert data.shape == (FIELD, FIELD) and np.median(data) == pytest.approx(1000.0, abs=5)
    else:
        assert data.shape == (3, FIELD, FIELD)
        assert [float(np.median(plane)) for plane in data] == pytest.approx([500.0, 1000.0, 800.0], abs=6)


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
def test_tc_lib_250_a_frame_that_cannot_be_aligned_is_left_out_and_reported(tmp_path, real_engine):
    """LIB-250: a frame with no stars is not stacked unaligned; the result names it."""
    files = _night(tmp_path, 4)
    files.append(_plain(tmp_path, "cloud.fits", 1000.0 + np.random.default_rng(9).normal(0, 6, (FIELD, FIELD)),
                        EXPTIME=60.0))
    files.append(_plain(tmp_path, "small.fits", np.full((50, 50), 1000.0), EXPTIME=60.0))

    result, _, header = _stack(files, tmp_path / "out.fits")

    assert result.used == 4 and header["NCOMBINE"] == 4
    assert sorted(Path(p).name for p, _ in result.left_out) == ["cloud.fits", "small.fits"]


@pytest.mark.requirement("TC-PROC-130")
@pytest.mark.priority("MVP")
def test_tc_proc_130_a_stack_checks_disk_space_first(tmp_path, engine, monkeypatch):
    """PROC-130: a stack that would not fit on the disk is refused before anything is written."""
    import shutil

    from astrofiler.processing import ProcessingError, StackRequest, get_processing_service

    files = _night(tmp_path, 3)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(total=0, used=0, free=1000))

    with pytest.raises((ProcessingError, RuntimeError), match="free"):
        get_processing_service().stack(StackRequest(files=files, output_path=str(tmp_path / "out.fits")))

    assert not (tmp_path / "out.fits").exists() and not list(tmp_path.glob(".g-*"))


@pytest.mark.requirement("TC-LIB-250")
@pytest.mark.priority("P2")
def test_tc_lib_250_one_stack_action_takes_several_nights(library, qt_app, monkeypatch):
    """LIB-250: the Sessions screen stacks two nights' sessions together, calibrating each first."""
    from astrofiler.models import fitsSession
    from astrofiler.ui import sessions_widget as sw

    write_sky(library.incoming)
    for i, (dy, dx) in enumerate(SHIFTS):
        _write(library.incoming / f"night2_{i}.fits",
               BIAS + DARK + (SKY + star_field(dy, dx)) * vignette() + _noise(60 + i), "Light Frame", "M42", 60, 50 + i,
               filt="Ha")
        with fits.open(library.incoming / f"night2_{i}.fits", mode="update") as hdul:
            hdul[0].header["DATE-OBS"] = f"2026-09-20T22:0{i}:00"
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()
    from astrofiler.core.auto_calibration import create_master_frames, load_config

    assert create_master_frames(load_config())
    sessions = list(fitsSession.select().where(fitsSession.fitsSessionObjectName == "M42"))
    assert len(sessions) == 2
    items = [_TreeItem([None, None, str(s.fitsSessionDate)], user_role=s.fitsSessionId, parent=_TreeItem(["M42"]))
             for s in sessions]
    opened: list[str] = []
    widget = sw.SessionsWidget()
    monkeypatch.setattr(widget, "_open_path_in_external_viewer", opened.append)

    widget.stack_sessions(items, mode="deep")

    assert len(opened) == 1 and "_to_" in Path(opened[0]).name
    header = fits.getheader(opened[0])
    assert header["NCOMBINE"] == 6
    assert centre_and_corner(fits.getdata(opened[0])) == pytest.approx((CALIBRATED_SKY, CALIBRATED_SKY), rel=0.02)


# ---------------------------------------------------------------------------
# The Siril engine and the fallback rules, against a fake siril-cli (tests/fake_siril_cli.py)
# ---------------------------------------------------------------------------

@pytest.fixture
def siril(tmp_path, monkeypatch):
    """A fake siril-cli and a way to load a service with it. ``siril.fake(crash_on=...)`` sets its faults."""
    from astrofiler.processing import service as service_module
    from astrofiler.processing.settings import ProcessingSettings

    config, record = tmp_path / "fake.json", tmp_path / "commands.txt"
    monkeypatch.setenv("FAKE_SIRIL", str(config))
    settings = ProcessingSettings(siril_path=FAKE, work_folder=str(tmp_path / "work"))
    monkeypatch.setattr(service_module, "load_settings", lambda: settings)
    notices: list[str] = []
    monkeypatch.setattr(service_module, "post_notice", lambda kind, title, message, *a, **k: notices.append(message))
    services = []

    def fake(**behaviour):
        config.write_text(json.dumps({"record": str(record), **behaviour}))

    def make(engine_class=None):
        service = service_module.ProcessingService(siril_factory=engine_class or working_engine())
        services.append(service)
        service.load(background=False)
        return service

    def commands() -> list[str]:
        return record.read_text().splitlines() if record.exists() else []

    fake()
    yield SimpleNamespace(fake=fake, service=make, commands=commands, settings=settings, notices=notices,
                          output=tmp_path / "out.fits")
    for service in services:
        service.shutdown()


def working_engine():
    """A SirilEngine that does stack jobs: it runs one command in the fake, then writes the output."""
    from astrofiler.processing.siril.engine import SirilEngine

    class Working(SirilEngine):
        JOBS = frozenset({"stack"})

        def stack(self, request, progress):
            from astrofiler.processing import StackResult

            on_line = (lambda line: progress(50, 100, line)) if progress else None
            self.run(["probe"], on_line)
            fits.PrimaryHDU(np.zeros((4, 4), dtype="float32")).writeto(request.output_path)
            return StackResult(True, len(request.files))

    return Working


def lights(folder: Path):
    from astrofiler.processing import StackRequest

    paths = []
    for i, (dy, dx) in enumerate(SHIFTS):
        path = folder / f"light_{i}.fits"
        fits.PrimaryHDU((SKY + star_field(dy, dx) + _noise(i)).astype("float32")).writeto(path)
        paths.append(str(path))
    return StackRequest(files=paths, output_path=str(folder / "out.fits"), mode="photometric")


def engine_of(path) -> str:
    return fits.getheader(path)["PROCENG"]


@pytest.mark.requirement("TC-PROC-020")
@pytest.mark.priority("MVP")
def test_tc_proc_020_siril_loads_after_version_handshake_and_self_test(siril):
    """PROC-020: a siril-cli that is new enough, answers and passes the self-test is loaded."""
    service = siril.service()

    assert (service.status.state, service.status.siril_version) == ("ready", "1.4.6")
    names = [c.split()[0] for c in siril.commands()]
    assert names[1] == "requires" and "stack" in names and "calibrate_single" in names
    assert service.describe().startswith("Processing engine: Siril 1.4.6")


@pytest.mark.requirement("TC-PROC-020")
@pytest.mark.priority("MVP")
def test_tc_proc_020_siril_output_goes_to_the_log(siril, caplog):
    """PROC-020: what siril-cli prints is logged with a SIRIL: prefix."""
    caplog.set_level(logging.INFO, logger="astrofiler.processing.siril_output")
    siril.service()

    deadline = time.monotonic() + 5
    while "SIRIL: fake siril on stdout" not in caplog.messages and time.monotonic() < deadline:
        time.sleep(0.02)
    assert "SIRIL: fake siril on stdout" in caplog.messages


@pytest.mark.requirement("TC-PROC-020")
@pytest.mark.priority("MVP")
def test_tc_proc_020_self_test_pass_is_cached_for_the_path_and_version(siril, library):
    """PROC-020: the self-test runs once for a path and version, and again when the version changes."""
    def self_tests():
        return sum(c.startswith("stack ") for c in siril.commands())

    siril.service().shutdown()
    siril.service().shutdown()
    assert self_tests() == 1
    siril.fake(version="1.4.7")
    siril.service()
    assert self_tests() == 2


@pytest.mark.requirement("TC-PROC-030")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("behaviour, reason", [
    ({"version": "1.0.6"}, "too old"),
    ({"version": "?"}, "did not report"),
    ({"die_on_start": True}, "did not start"),
    ({"wrong_result": True}, "self-test"),
    ({"error_on": "stack", "reason": "no memory"}, "no memory"),
    (None, "not found"),
])
def test_tc_proc_030_siril_that_cannot_be_used_leaves_the_internal_engine(siril, tmp_path, behaviour, reason):
    """PROC-030: missing, too old, failing to start or failing the self-test: jobs run internally, and say why."""
    if behaviour is None:
        siril.settings.siril_path = str(tmp_path / "nowhere")
    else:
        siril.fake(**behaviour)
    service = siril.service()

    assert service.status.state == "unavailable" and reason in service.status.reason
    assert reason in service.describe()
    request = lights(tmp_path)
    assert service.stack(request) and engine_of(request.output_path) == "Internal"


@pytest.mark.requirement("TC-PROC-040")
@pytest.mark.priority("MVP")
def test_tc_proc_040_a_crash_restarts_siril_and_runs_the_job_again(siril, tmp_path):
    """PROC-040: Siril dying mid-job is restarted once and the job run again from its inputs, still on Siril."""
    siril.fake(crash_on="probe", crashes=1)
    service = siril.service()
    request = lights(tmp_path)

    assert service.stack(request)
    assert engine_of(request.output_path) == "Siril"
    assert sum(c == "probe" for c in siril.commands()) == 2
    assert service.status.state == "ready" and not siril.notices


@pytest.mark.requirement("TC-PROC-040")
@pytest.mark.priority("MVP")
@pytest.mark.parametrize("behaviour, attempts", [({"no_restart": True}, 1), ({}, 2)])
def test_tc_proc_040_siril_that_stays_down_hands_the_whole_job_to_the_internal_engine(siril, tmp_path, behaviour,
                                                                                     attempts):
    """PROC-040: if Siril will not restart, or crashes again, it is unloaded and the whole job runs internally."""
    siril.fake(crash_on="probe", **behaviour)
    service = siril.service()
    request = lights(tmp_path)

    assert service.stack(request)
    assert engine_of(request.output_path) == "Internal"
    assert np.median(fits.getdata(request.output_path)) > 500, "not the fake's zeros: nothing was mixed"
    assert sum(c == "probe" for c in siril.commands()) == attempts
    assert service.status.state == "unavailable" and "stopped working" in service.status.reason
    assert len(siril.notices) == 1
    assert service.stack(request) and len(siril.notices) == 1, "the user is told once a run"


@pytest.mark.requirement("TC-PROC-040")
@pytest.mark.priority("MVP")
def test_tc_proc_040_siril_killed_from_outside_mid_job(siril, tmp_path):
    """PROC-040: killing the process during a job is a crash like any other."""
    import threading

    siril.fake(hang_on="probe")
    service = siril.service()
    request = lights(tmp_path)

    def kill_when_busy():
        while sum(c == "probe" for c in siril.commands()) < 1:
            time.sleep(0.05)
        siril.fake(die_on_start=True)
        os.kill(service._siril.pid, signal.SIGTERM)

    killer = threading.Thread(target=kill_when_busy)
    killer.start()
    assert service.stack(request)
    killer.join(10)

    assert engine_of(request.output_path) == "Internal" and service.status.state == "unavailable"


@pytest.mark.requirement("TC-PROC-050")
@pytest.mark.priority("MVP")
def test_tc_proc_050_a_failed_job_reports_siril_reason_and_offers_the_internal_engine(siril, tmp_path):
    """PROC-050: a job failing on a healthy Siril raises Siril's reason; only asking runs it internally."""
    from astrofiler.processing import ProcessingJobFailed

    siril.fake(error_on="probe", reason="not enough stars")
    service = siril.service()
    request = lights(tmp_path)

    with pytest.raises(ProcessingJobFailed, match="not enough stars"):
        service.stack(request)
    assert not Path(request.output_path).exists() and service.status.state == "ready"

    assert service.stack(request, use_internal=True) and engine_of(request.output_path) == "Internal"


@pytest.mark.requirement("TC-PROC-060")
@pytest.mark.priority("MVP")
def test_tc_proc_060_a_missing_feature_is_internal_or_disabled_with_the_reason(siril, tmp_path):
    """PROC-060: a job Siril does not do runs internally; one with no internal version is disabled and says why."""
    from astrofiler.processing.siril.engine import SirilEngine


    class NoJobs(SirilEngine):                                # as for a version that lacks them
        JOBS = frozenset()

    service = siril.service(NoJobs)
    request = lights(tmp_path)
    assert service.stack(request) and engine_of(request.output_path) == "Internal"
    assert service.availability("stack") == (True, "")
    assert service.availability("finishing", has_internal=False) == (False, "Siril 1.4.6 cannot do this")

    siril.fake(version="1.0.0")
    service = siril.service(SirilEngine)                      # refused before any job
    enabled, why = service.availability("finishing", has_internal=False)
    assert not enabled and "needs Siril" in why and "too old" in why
    assert len(siril.notices) == 1, "the user is told once that the fallback is in use"


@pytest.mark.requirement("TC-PROC-070")
@pytest.mark.priority("MVP")
def test_tc_proc_070_internal_only_never_starts_siril(siril, tmp_path):
    """PROC-070: with Internal only selected, siril-cli is not run at all."""
    siril.settings.engine = "internal"
    service = siril.service()
    request = lights(tmp_path)

    assert service.status.state == "disabled" and not siril.commands()
    assert service.stack(request) and engine_of(request.output_path) == "Internal"
    assert not siril.notices


@pytest.mark.requirement("TC-PROC-080")
@pytest.mark.priority("MVP")
def test_tc_proc_080_loading_does_not_wait_and_jobs_meanwhile_run_internally(siril, tmp_path):
    """PROC-080: loading is in the background; a job asked for while it loads does not wait for Siril."""
    from astrofiler.processing import ProcessingService

    siril.fake(start_delay=3)
    service = ProcessingService(siril_factory=working_engine())
    started = time.monotonic()
    loading = service.load()
    assert time.monotonic() - started < 1 and service.status.state == "loading"

    request = lights(tmp_path)
    assert service.stack(request) and engine_of(request.output_path) == "Internal"
    loading.join(30)
    assert service.status.state == "ready"
    service.shutdown()


@pytest.mark.requirement("TC-PROC-110")
@pytest.mark.priority("MVP")
def test_tc_proc_110_cancelling_a_siril_job_stops_siril_and_leaves_nothing(siril, tmp_path):
    """PROC-110: cancel kills the running command; no part of the output stays, and the next job works."""
    from astrofiler.processing import ProcessingCancelled

    service = siril.service()
    request = lights(tmp_path)
    before = sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".fits")

    def cancel(*_args):
        raise RuntimeError("cancelled")

    with pytest.raises(ProcessingCancelled):
        service.stack(request, cancel)

    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".fits") == before
    assert not list(tmp_path.glob(".g-*"))
    assert service.stack(request) and engine_of(request.output_path) == "Siril"


@pytest.mark.requirement("TC-PROC-120")
@pytest.mark.priority("MVP")
def test_tc_proc_120_siril_is_shut_down_when_idle_and_started_again(siril, tmp_path, monkeypatch):
    """PROC-120: an idle process is shut down, and the next job starts another."""
    from astrofiler.processing.siril import engine

    monkeypatch.setattr(engine, "IDLE_SHUTDOWN_S", 0.3)
    service = siril.service()
    for _ in range(100):
        if service._siril.pid is None:
            break
        time.sleep(0.1)
    assert service._siril.pid is None

    request = lights(tmp_path)
    assert service.stack(request) and engine_of(request.output_path) == "Siril"


def _running(pid: int) -> bool:
    if sys.platform == "win32":
        done = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,  # noqa: S603, S607
                              stdin=subprocess.DEVNULL)
        return str(pid) in done.stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@pytest.mark.requirement("TC-PROC-120")
@pytest.mark.priority("MVP")
@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has no parent-death signal; only a normal exit is covered")
def test_tc_proc_120_no_orphan_when_galileo_is_killed(siril, tmp_path):
    """PROC-120: a Galileo that dies without shutting anything down takes its Siril with it."""
    code = (
        "import os, sys\n"
        "from astrofiler.processing.settings import ProcessingSettings\n"
        "from astrofiler.processing.siril.engine import SirilEngine\n"
        "engine = SirilEngine(ProcessingSettings(siril_path=sys.argv[1], work_folder=sys.argv[2]))\n"
        "engine.load()\n"
        "print(engine.pid, flush=True)\n"
        "os._exit(1)\n")
    done = subprocess.run([sys.executable, "-c", code, FAKE, str(tmp_path / "work")], capture_output=True, text=True,  # noqa: S603
                          timeout=60, cwd=str(GALILEO.parent), stdin=subprocess.DEVNULL)
    pid = int(done.stdout.split()[-1])

    for _ in range(50):
        if not _running(pid):
            break
        time.sleep(0.1)
    assert not _running(pid)


@pytest.mark.requirement("TC-PROC-080")
@pytest.mark.priority("MVP")
def test_tc_proc_080_options_page_shows_the_engine_and_saves_changes(library, qt_app, monkeypatch):
    """PROC-080: Options > Processing saves each change, shows the engine and why, and Retry reloads."""
    from astrofiler.processing import get_processing_service
    from astrofiler.processing.settings import load_settings
    from astrofiler.ui.processing_page import ProcessingSettingsPage

    service = get_processing_service()
    loads = []
    monkeypatch.setattr(service, "load", lambda **kw: loads.append(load_settings()))
    page = ProcessingSettingsPage()

    page.threads_spin.setValue(3)
    page.threads_spin.editingFinished.emit()
    page.threads_spin.editingFinished.emit()
    page.engine_combo.setCurrentIndex(page.engine_combo.findData("internal"))
    page.retry_button.click()

    saved = load_settings()
    assert (saved.engine, saved.threads) == ("internal", 3)
    assert len(loads) == 3, "one per change and one for Retry; an unchanged field does not reload"
    assert page.status_label.text() == service.describe()


@pytest.mark.integration
@pytest.mark.requirement("TC-EXT-160")
@pytest.mark.priority("MVP")
def test_tc_ext_160_the_installed_siril_loads(tmp_path):
    """EXT-160: a real Siril 1.2.0 or later answers on its command pipe and passes the self-test."""
    from astrofiler.processing.settings import ProcessingSettings
    from astrofiler.processing.siril.engine import SirilEngine
    from astrofiler.processing.siril.process import find_siril_cli

    if not find_siril_cli():
        pytest.skip("Siril is not installed")
    engine = SirilEngine(ProcessingSettings(work_folder=str(tmp_path / "work é")))
    engine.load()
    pid = engine.pid
    engine.shutdown()
    assert engine.version and pid and not _running(pid)


# ---------------------------------------------------------------------------
# Live stacking (IMG-160, PROC-040, PROC-110)
# ---------------------------------------------------------------------------


class _SkyCamera:
    """A camera that returns the synthetic star field, dithered a little differently every time."""

    device_type, name, backend, is_connected = "Camera", "SkyCamera", "indi", True

    def __init__(self, *, dither=True, bayer=None, frames=None):
        self.rng = np.random.default_rng(5)
        self.dither, self.bayer, self.frames = dither, bayer, frames
        self.count = 0

    async def set_binning(self, x, y): ...
    async def start_exposure(self, duration, **kwargs): ...
    async def abort_exposure(self): ...

    async def get_image_array(self):
        dy, dx, _angle = DITHERS[self.count % len(DITHERS)] if self.dither else (0, 0, 0)
        self.count += 1
        if self.frames is not None:
            return self.frames(self.count)
        return (1000 + _field(dy, dx) + self.rng.normal(0, 6, (FIELD, FIELD))).astype(np.float32)

    async def get_bayer_pattern(self):
        return self.bayer




def _star_flux(image) -> float:
    """The light of all the stars above the sky: what a stack must neither add to nor lose."""
    plane = np.asarray(image, dtype=float)
    inner = plane[25:-25, 25:-25]
    return float(np.sum(inner - np.median(plane)))
















@pytest.mark.requirement("TC-PROC-110")
@pytest.mark.priority("MVP")
def test_tc_proc_110_the_temporary_output_never_has_a_longer_path(tmp_path):
    """PROC-110: writing under a temporary name must not push a long Library file name past Windows' path limit."""
    from astrofiler.processing import service as service_module

    output = tmp_path / "cal_M31-Seestar_S30_Pro_Telephoto-Seestar_S30_Pro_Telephoto_Camera-LP-20261025014431-60.0s.fits"
    written = []

    def job(part, progress):
        written.append(part)
        fits.PrimaryHDU(np.zeros((4, 4), np.float32)).writeto(part)
        return True

    service = service_module.ProcessingService()
    assert service._produce(service._internal, "test file", str(output), None, job)
    assert len(written[0]) < len(str(output)) and written[0] != str(output)
    assert output.exists() and list(tmp_path.glob("*.fits")) == [output]


# -- finishing, stacking on its own, Open in Siril (PROC-140 to PROC-170) ---------------------------------

def _linear(path: Path, data: np.ndarray, **cards) -> str:
    header = fits.Header()
    for key, value in cards.items():
        header[key] = value
    fits.PrimaryHDU(data.astype(np.float32), header).writeto(path)
    return str(path)


def _filter_night(library) -> None:
    """One night of calibrated-ready frames through R, G, B and L."""
    vig = vignette()
    for n, filt in enumerate(("Red", "Green", "Blue", "Luminance")):
        for i, (dy, dx) in enumerate(SHIFTS):
            _write(library.incoming / f"light_{filt}_{i}.fits",
                   BIAS + DARK + (SKY + star_field(dy, dx)) * vig + _noise(100 + 10 * n + i), "Light Frame", "M42", 60,
                   4 * n + i, filt=filt)
            _write(library.incoming / f"flat_{filt}_{i}.fits", BIAS + FLAT_LEVEL * vig + _noise(200 + 10 * n + i),
                   "Flat Field", "Flat", 2, 30 + 4 * n + i, filt=filt)
    for i in range(3):
        _write(library.incoming / f"bias_{i}.fits", BIAS + _noise(30 + i), "Bias Frame", "Bias", 0, 50 + i)
        _write(library.incoming / f"dark_{i}.fits", BIAS + DARK + _noise(10 + i), "Dark Frame", "Dark", 60, 54 + i)


@pytest.mark.requirement("TC-LIB-310")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("which", ["fake", pytest.param("siril", marks=pytest.mark.integration)])
def test_tc_lib_310_lrgb_color_image_spans_its_component_rows(library, qt_app, tmp_path, monkeypatch, which):
    """LIB-310: the object's LRGB image is stacked from its subs by Siril, and its thumbnail spans the rows of the
    sessions it was made from."""
    from PySide6.QtCore import Qt

    from astrofiler.core.auto_calibration import create_master_frames, load_config
    from astrofiler.core import color_image
    from astrofiler.ui import sessions_widget as sw
    from astrofiler.ui.sessions_color import COLOR_ROLE

    service = _service_on(which, tmp_path, monkeypatch)
    monkeypatch.setattr(service, "_plate_solution", lambda *a: ({}, "no solver in this test"))
    _filter_night(library)
    processor, _ = ingest(library)
    processor.createLightSessions()
    processor.createCalibrationSessions()
    processor.linkSessions()
    assert create_master_frames(load_config())
    said = []
    for kind in ("information", "warning", "critical"):
        monkeypatch.setattr(sw.QMessageBox, kind, staticmethod(lambda _p, title, text, *a: said.append(text)))
    widget = sw.SessionsWidget()
    opened: list[str] = []
    monkeypatch.setattr(widget, "_open_path_in_external_viewer", opened.append)
    monkeypatch.setattr(widget, "load_sessions_data", lambda: None)
    widget._populate_sessions_tree(*widget._fetch_sessions_data())

    def m42():
        return widget.sessions_tree.findItems("M42", Qt.MatchFlag.MatchExactly)[0]

    widget.make_color_image(m42(), "LRGB")

    assert opened, said
    header = fits.getheader(opened[-1])
    assert (header["NAXIS3"], header["FILTER"], header["IMAGETYP"]) == (3, "LRGB", "STACK")
    assert color_image.recall("M42") == {"kind": "LRGB", "fits": opened[-1]}
    widget.sessions_tree.clear()
    widget._populate_sessions_tree(*widget._fetch_sessions_data())
    cells = [m42().child(i).data(1, COLOR_ROLE) for i in range(4)]
    assert [(cell[2], cell[3]) for cell in cells] == [(0, 4), (1, 4), (2, 4), (3, 4)]
    widget.sessions_tree.expandAll()
    widget.sessions_tree.grab()                              # paints the spanning thumbnail
    service.shutdown()


@pytest.mark.requirement("TC-LIB-310")
@pytest.mark.priority("P2")
def test_tc_lib_310_filters_are_recognised_by_their_usual_names():
    """LIB-310: each channel takes the filter names in common use, with or without a bandwidth."""
    from astrofiler.core.color_image import channel_of

    assert [channel_of(f, "LRGB") for f in ("Red", "g", "BLUE", "Luminance", "L", "Ha")] == ["R", "G", "B", "L", "L", None]
    assert [channel_of(f, "SHO") for f in ("SII", "H-alpha", "Ha 3nm", "OIII", "Red")] == ["S", "H", "H", "O", None]


def _colour_stack(folder: Path, name: str = "stack_M42.fits") -> str:
    noise = np.random.default_rng(3).normal(0, 5.0, (3, FIELD, FIELD))
    return _linear(folder / name, 1000.0 + _field() + noise, IMAGETYP="STACK", OBJECT="M42", PROCENG="Siril")


class _Solver:
    def is_available(self):
        return True

    async def solve(self, path):

        return SimpleNamespace(success=True, ra_deg=10.0, dec_deg=41.0, cd=(-0.001, 0.0, 0.0, 0.001))


@pytest.mark.requirement("TC-PROC-140")
@pytest.mark.priority("P2")
def test_tc_proc_140_recipes_are_kept_in_the_settings_store(library):
    """PROC-140: recipes are named, editable and kept in the database."""
    from astrofiler.processing.recipes import Recipe, find_recipe, load_recipes, save_recipes

    assert [r.name for r in load_recipes()] == ["Colour camera", "Mono or narrowband", "Hubble palette (SHO)"]
    save_recipes([Recipe("Mine", combine="rgb", denoise=True)])
    assert find_recipe("Mine") == Recipe("Mine", combine="rgb", denoise=True) and find_recipe("Other") is None


@pytest.mark.requirement("TC-PROC-140")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("which", ["fake", pytest.param("siril", marks=pytest.mark.integration)])
def test_tc_proc_140_a_recipe_writes_a_finished_copy_and_keeps_the_linear_stack(which, tmp_path, monkeypatch):
    """PROC-140: background, denoise and preview; the linear stack is untouched and the result is still linear."""
    from astrofiler.processing.recipes import Recipe

    service = _service_on(which, tmp_path, monkeypatch)
    try:
        source = _colour_stack(tmp_path)
        before = hashlib.sha256(Path(source).read_bytes()).hexdigest()

        output, notes = service.finish([source], Recipe("All but colour", denoise=True))

        assert notes == [] and output == str(tmp_path / "stack_M42_finished.fits")
        assert hashlib.sha256(Path(source).read_bytes()).hexdigest() == before
        data, header = fits.getdata(output), fits.getheader(output)
        assert data.shape == (3, FIELD, FIELD) and header["IMAGETYP"] == "STACK"
        assert "All but colour" in str(header["HISTORY"])
        star = _star_positions()[12]
        x, y = round(star[0]), round(star[1])
        assert float(data[0, y, x]) - float(np.median(data[0])) > 1000          # still in the input's units
        assert (tmp_path / "stack_M42_preview.jpg").stat().st_size > 0
        assert not list(tmp_path.glob(".g-*"))
    finally:
        service.shutdown()


@pytest.mark.requirement("TC-PROC-140")
@pytest.mark.priority("P2")
def test_tc_proc_140_colour_calibration_uses_the_solver_and_says_when_it_cannot(tmp_path, monkeypatch):
    """PROC-140: the stack is solved with the chosen solver before colour calibration; without a catalogue or a
    solution the step is left out with a reason, and the rest is still done."""
    from astrofiler.processing.recipes import Recipe

    service = _service_on("fake", tmp_path, monkeypatch)
    record = tmp_path / "commands.txt"
    config = tmp_path / "fake.json"
    recipe = Recipe("Colour", colour=True)
    try:
        source = _colour_stack(tmp_path)
        service._solver_factory = _Solver
        config.write_text(json.dumps({"record": str(record)}))
        service.load(background=False)
        output, notes = service.finish([source], recipe)
        assert notes == [] and {"spcc", "pcc"} & set(record.read_text().split())
        assert fits.getheader(output)["CRVAL1"] == 10.0 and "autostretch -linked" in record.read_text()

        config.write_text(json.dumps({"error_on": "pcc", "reason": "no catalogue"}))
        service.load(background=False)
        monkeypatch.setattr(service._siril, "features", frozenset())            # no SPCC either
        output, notes = service.finish([source], recipe)
        assert len(notes) == 1 and "star catalogue" in notes[0] and "no catalogue" in notes[0]
        assert Path(output).exists()

        service._solver_factory = lambda: SimpleNamespace(is_available=lambda: False, missing_message=lambda: "none")
        _, notes = service.finish([source], recipe)
        assert "could not be plate solved: none" in notes[0] and "left out" in notes[1]
    finally:
        service.shutdown()


@pytest.mark.requirement("TC-PROC-140")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("which", ["fake", pytest.param("siril", marks=pytest.mark.integration)])
def test_tc_proc_140_three_filter_stacks_are_combined_into_colour(which, library, tmp_path, monkeypatch):
    """PROC-140: an SHO recipe puts SII, Ha and OIII in red, green and blue."""
    from astrofiler.processing import batch
    from astrofiler.processing.recipes import Recipe, save_recipes

    service = _service_on(which, tmp_path, monkeypatch)
    save_recipes([Recipe("SHO", combine="sho", background=False, preview=False)])
    stacks = [_linear(tmp_path / f"stack_M42_{name}.fits", level + _field(), FILTER=name, IMAGETYP="STACK")
              for name, level in (("Ha", 2000.0), ("OIII", 3000.0), ("SII", 1000.0))]
    try:
        done = batch.finish_stacks(service, stacks, "SHO")

        assert done.notes == [] and len(done.outputs) == 1
        data = fits.getdata(done.outputs[0])
        assert data.shape == (3, FIELD, FIELD) and fits.getheader(done.outputs[0])["FILTER"] == "SHO"
        assert [round(float(np.median(plane)), -3) for plane in data] == [1000.0, 2000.0, 3000.0]

        missing = batch.finish_stacks(service, stacks[:2], "SHO")
        assert missing.outputs == [] and "'S'" in missing.notes[0]
    finally:
        service.shutdown()


@pytest.mark.requirement("TC-PROC-140")
@pytest.mark.priority("P2")
@pytest.mark.parametrize("which", ["fake", pytest.param("siril", marks=pytest.mark.integration)])
def test_tc_proc_140_dual_band_frames_give_a_ha_and_an_oiii_stack(which, tmp_path, monkeypatch):
    """PROC-140: colour frames through a dual-band filter are split and stacked separately."""
    from astrofiler.processing import batch

    service = _service_on(which, tmp_path, monkeypatch)
    files = []
    for i in range(4):
        dy, dx, angle = DITHERS[i] if which == "siril" else (0, 0, 0)
        stars = _field(dy, dx, angle)
        cfa = 1000.0 + stars + np.random.default_rng(i).normal(0, 5.0, stars.shape)
        cfa[0::2, 0::2] += 500.0                                                # more Ha than OIII
        files.append(_linear(tmp_path / f"cal_{i}.fits", cfa, BAYERPAT="RGGB", IMAGETYP="LIGHT", EXPTIME=60.0))
    try:
        outputs, result = batch.stack_dual_band(service, files, str(tmp_path / "stack_M42.fits"))

        assert result and [Path(p).name for p in outputs] == ["stack_M42_Ha.fits", "stack_M42_OIII.fits"]
        ha, oiii = (fits.getdata(p) for p in outputs)
        assert ha.shape == oiii.shape and fits.getheader(outputs[0])["FILTER"] == "Ha"
        assert np.median(ha) - np.median(oiii) == pytest.approx(500.0, abs=20.0)
        assert not list(tmp_path.glob(".g-*"))
    finally:
        service.shutdown()


@pytest.mark.requirement("TC-PROC-140")
@pytest.mark.priority("P2")
def test_tc_proc_140_finishing_needs_siril(tmp_path, monkeypatch):
    """PROC-140: Siril only, and it says so."""
    from astrofiler.processing import ProcessingError
    from astrofiler.processing.recipes import Recipe

    service = _service_on("internal", tmp_path, monkeypatch)
    source = _colour_stack(tmp_path)
    assert not service.availability("finish", has_internal=False)[0]
    with pytest.raises(ProcessingError, match=r"Siril|Internal"):
        service.finish([source], Recipe("x"))






@pytest.mark.requirement("TC-PROC-160")
@pytest.mark.priority("P2")
def test_tc_proc_160_the_queue_stacks_captured_frames(library, tmp_path, monkeypatch):
    """PROC-160: queued frames are put in their session, calibrated and stacked, off the caller's thread."""
    from astrofiler.models import fitsFile
    from astrofiler.processing import batch

    _service_on("internal", tmp_path, monkeypatch)
    sky = build_library(library)
    before = digest(library.repo)
    ids = tuple(str(f.fitsFileId) for f in live_lights(sky.session))
    notices: list = []
    monkeypatch.setattr("astrofiler.notices.post_notice", lambda kind, *a, **k: notices.append((kind, a)))
    jobs = batch.StackQueue()
    jobs.submit(batch.StackJob(file_ids=ids))
    jobs.join()

    assert notices and notices[0][0] == "processing.stack_done", notices
    (made,) = Path(library.repo).rglob("stack_M42_Ha_*.fits")
    assert fits.getheader(made)["IMAGETYP"] == "STACK" and fitsFile.select().count() > 0
    assert set(before.values()) <= set(digest(library.repo).values())


@pytest.mark.requirement("TC-PROC-170")
@pytest.mark.priority("P2")
def test_tc_proc_170_a_stack_opens_in_siril(tmp_path, monkeypatch):
    """PROC-170: the window program beside siril-cli is started with the file."""
    from astrofiler.processing import capabilities

    cli, gui = tmp_path / "siril-cli.exe", tmp_path / "siril.exe"
    cli.write_text("")
    assert "not found" in capabilities.open_in_siril(str(cli), "x.fits")
    gui.write_text("")
    started: list = []
    monkeypatch.setattr(capabilities.subprocess, "Popen", lambda args, **k: started.append(args))
    assert capabilities.open_in_siril(str(cli), str(tmp_path / "x.fits")) == ""
    assert started == [[str(gui), str(tmp_path / "x.fits")]]


@pytest.mark.requirement("TC-PROC-080")
@pytest.mark.priority("MVP")
def test_tc_proc_080_that_siril_is_not_installed_is_said_only_once(library, monkeypatch):
    """PROC-080: a missing Siril is announced once ever, with the advice to install it; a broken one every run."""
    from astrofiler.processing import service as service_module
    from astrofiler.processing.settings import ProcessingSettings
    from astrofiler.processing.siril import engine as engine_module

    told: list = []
    monkeypatch.setattr(service_module, "post_notice", lambda kind, title, message, *a, **k: told.append(message))
    settings = ProcessingSettings()
    monkeypatch.setattr(service_module, "load_settings", lambda: settings)
    monkeypatch.setattr(engine_module, "find_siril_cli", lambda path="": None)
    for _run in range(3):                                       # each a new run of Galileo
        service_module.ProcessingService().load(background=False)
    assert len(told) == 1 and "siril.org" in told[0]

    settings.siril_path = "/nowhere/siril-cli"                  # asked for, and missing: worth saying each run
    for _run in range(2):
        service_module.ProcessingService().load(background=False)
    assert len(told) == 3




# ---------------------------------------------------------------------------
# TC-PROC-180  (Siril colour stacks are colour calibrated)
# ---------------------------------------------------------------------------

@pytest.mark.requirement("TC-PROC-180")
@pytest.mark.priority("P2")
def test_tc_proc_180_colour_stack_is_photometrically_colour_calibrated(tmp_path, monkeypatch):
    """PROC-180: a colour stack Siril makes is plate solved and colour calibrated in place; if either cannot be
    done the stack is kept as it was and the reason returned. Mono stacks are left alone."""
    import numpy as np
    from astropy.io import fits

    from astrofiler.core.master_stacking import read_stretch_source
    from astrofiler.processing.service import ProcessingService
    from astrofiler.processing.siril.process import SirilCommandError

    class Engine:
        fail = False

        def calibrate_colour(self, image, wcs):
            if self.fail:
                raise SirilCommandError("no catalogue")
            return image * np.array([2.0, 1.0, 1.5], dtype=np.float32)[:, None, None]

    data = np.full((3, 8, 8), 100.0, dtype=np.float32)
    data[:, 0, 0] = 0.0                                  # no frame reached this pixel
    stack = str(tmp_path / "stack.fits")
    fits.writeto(stack, data)
    service, engine = ProcessingService(), Engine()

    monkeypatch.setattr(service, "_plate_solution", lambda path, shape: ({}, "no stars"))
    assert "plate solved" in service._calibrate_colour(engine, stack, None, None)
    monkeypatch.setattr(service, "_plate_solution", lambda path, shape: ({"CRVAL1": 10.0}, ""))
    engine.fail = True
    assert "left out" in service._calibrate_colour(engine, stack, None, None)
    assert np.array_equal(fits.getdata(stack), data) and not read_stretch_source(stack).linked

    engine.fail = False
    assert service._calibrate_colour(engine, stack, None, None) == ""
    made = fits.getdata(stack)
    assert made[:, 4, 4].tolist() == [200.0, 100.0, 150.0] and made[:, 0, 0].tolist() == [0.0, 0.0, 0.0]
    assert fits.getheader(stack)["COLORCAL"] == "Photometric"
    assert read_stretch_source(stack).linked             # linked channels keep the calibrated colours

    mono = str(tmp_path / "mono.fits")
    fits.writeto(mono, data[0])
    assert service._calibrate_colour(engine, mono, None, None) == ""
    assert "COLORCAL" not in fits.getheader(mono)


@pytest.mark.requirement("TC-LIB-380")
@pytest.mark.priority("P2")
def test_tc_lib_380_full_size_jpg_of_color_image(tmp_path, monkeypatch):
    """LIB-380: with the option on, a color image is also saved as a JPG of its full size; with it off, it is not."""
    from astropy.io import fits
    from PIL import Image

    from astrofiler import config
    from astrofiler.processing.service import ProcessingService

    path = tmp_path / "color.fits"
    data = np.random.default_rng(1).normal(1000.0, 30.0, (3, 40, 60)).astype(np.float32)
    fits.PrimaryHDU(data).writeto(path)

    for value, made in (("False", False), ("True", True)):
        monkeypatch.setattr(config, "get_setting", lambda key, fallback="", v=value: v)
        notes: list[str] = []
        ProcessingService._full_size_jpg(str(path), notes)
        assert (tmp_path / "color.jpg").exists() is made and not notes
    with Image.open(tmp_path / "color.jpg") as picture:
        assert picture.size == (60, 40) and picture.mode == "RGB"


@pytest.mark.requirement("TC-LIB-380")
@pytest.mark.priority("P2")
def test_tc_lib_380_stack_makes_jpg_unless_a_working_stack(tmp_path, monkeypatch):
    """LIB-380: an ordinary stack gets a JPG when the option is on; a working stack (``jpg=False``) does not."""
    from astropy.io import fits

    from astrofiler import config
    from astrofiler.processing.service import ProcessingService
    from astrofiler.processing.types import StackRequest, StackResult

    class Engine:
        name, version, JOBS = "fake", "1", ()

        def stack(self, request, progress=None):
            data = np.random.default_rng(1).normal(1000.0, 30.0, (40, 60)).astype(np.float32)
            fits.PrimaryHDU(data).writeto(request.output_path)
            return StackResult(True)

    monkeypatch.setattr(config, "get_setting", lambda key, fallback="": "True")
    service = ProcessingService(engine=Engine())
    assert service.stack(StackRequest(files=["a", "b"], output_path=str(tmp_path / "work.fits"), jpg=False))
    assert not (tmp_path / "work.jpg").exists()
    assert service.stack(StackRequest(files=["a", "b"], output_path=str(tmp_path / "stack.fits")))
    assert (tmp_path / "stack.jpg").exists()


@pytest.mark.requirement("TC-LIB-380")
@pytest.mark.priority("P2")
def test_tc_lib_380_view_full_size_offered_only_when_the_jpg_exists(tmp_path):
    """LIB-380: a row showing a color image has a JPG to view only when that file is there."""
    from astrofiler.ui.sessions_menu import SessionsMenuMixin

    fits_path = str(tmp_path / "color.fits")
    item = SimpleNamespace(parent=lambda: object(), data=lambda column, role: ("thumb.png", fits_path, 0, 3))
    assert SessionsMenuMixin()._full_size_jpg_for(item) == ""
    (tmp_path / "color.jpg").write_bytes(b"jpg")
    assert SessionsMenuMixin()._full_size_jpg_for(item) == str(tmp_path / "color.jpg")
