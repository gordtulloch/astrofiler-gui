"""PyInstaller entry point.

The install folder of a frozen app is read-only, so AstroFiler is pointed at a per-user data folder for its
database, astrofiler.ini and log (ASTROFILER_HOME), and started from there so the default REPOSITORY folders
land there too. Then the bundled astrofiler.py runs exactly as `python astrofiler.py` would.

`--selftest <report-file>` imports the heavy dependencies and checks the bundled data, then exits;
CI uses it to prove the frozen app is complete.
"""
import os
import runpy
import sys
from pathlib import Path

BUNDLE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def data_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "AstroFiler"


def prepare_workdir() -> Path:
    work = data_dir()
    work.mkdir(parents=True, exist_ok=True)
    os.chdir(work)
    # Keeps the folder 1.2.x installs used (on Linux the package's own default is ~/.config/astrofiler).
    # Must be set before astrofiler is imported.
    os.environ.setdefault("ASTROFILER_HOME", str(work))
    return work


def selftest(report: Path) -> int:
    lines, ok = [], True
    # A stray bundle/src would be put first on sys.path by astrofiler.py and shadow the frozen package.
    shadow = (BUNDLE / "src").exists()
    ok &= not shadow
    lines.append(f"{'FAIL ' if shadow else 'ok   '} no src/ shadow folder in bundle")
    for mod in ("astrofiler.exceptions", "astrofiler.types", "PySide6.QtWidgets", "astropy.io.fits", "peewee", "peewee_migrate", "numpy", "scipy",
                "matplotlib", "PIL", "lz4.frame", "smb.SMBConnection", "google.cloud.storage",
                "reproject", "sep", "astroalign", "keyring", "astrofiler.database",
                "astrofiler.ui.main_window", "paramiko", "defusedxml", "commands.AutoCalibration"):
        try:
            __import__(mod)
            lines.append(f"ok    {mod}")
        except Exception as exc:  # noqa: BLE001 - report every failure, not just the first
            ok = False
            lines.append(f"FAIL  {mod}: {exc!r}")
    # Import every astrofiler module, as the running app eventually does, so a missing one fails CI.
    import importlib
    import pkgutil

    import astrofiler
    bad = []
    for info in pkgutil.walk_packages(astrofiler.__path__, "astrofiler."):
        if ".file_formats.xisfFile.example" in info.name:
            continue
        try:
            importlib.import_module(info.name)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{info.name}: {exc!r}")
    ok &= not bad
    lines.extend(f"FAIL  {b}" for b in bad)
    lines.append(f"{'FAIL ' if bad else 'ok   '} all astrofiler submodules import")
    from astrofiler.database import MIGRATIONS_DIR as mig
    from astrofiler.paths import resource_path
    n = len(list(mig.glob("[0-9]*.py"))) if mig.is_dir() else 0
    if n == 0:
        ok = False
    lines.append(f"{'ok   ' if n else 'FAIL '} migrations: {n} files in {mig}")
    for path in (resource_path("css", "dark.css"), resource_path("css", "light.css"), resource_path("astrofiler.png"),
                 resource_path("images", "starseekers.png"), BUNDLE / "astrofiler.py"):
        present = path.exists()
        ok &= present
        lines.append(f"{'ok   ' if present else 'FAIL '} bundled {path.name}")
    lines.append("SELFTEST OK" if ok else "SELFTEST FAILED")
    report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if ok else 1


if __name__ == "__main__":
    prepare_workdir()
    if len(sys.argv) >= 3 and sys.argv[1] == "--selftest":
        sys.exit(selftest(Path(sys.argv[2])))
    script = BUNDLE / "astrofiler.py"
    sys.argv[0] = str(script)
    runpy.run_path(str(script), run_name="__main__")
