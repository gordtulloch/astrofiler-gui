# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Gord Tulloch

"""Finding ``siril-cli`` and talking to it in pipe mode (``-p -r <commands> -w <messages>``).

Siril answers each command with ``status: success <command>`` or ``status: error <command>``; the reason for an
error is in the ``log:`` lines before it. A process that exits, or says nothing for too long, has crashed.
"""

from __future__ import annotations

import contextlib
import itertools
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from astrofiler.processing.siril_output import PIPED, log_output
from astrofiler.processing.types import EngineError

logger = logging.getLogger(__name__)

STOPPED, STARTING, READY, BUSY, FAILED = "stopped", "starting", "ready", "busy", "failed"

START_TIMEOUT_S = 30.0
SILENCE_TIMEOUT_S = 600.0

_counter = itertools.count()
# Child processes are started from one thread that lives as long as AstroFiler: Linux ties the parent-death signal to
# the forking thread, not the process.
_spawner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="siril-spawn")
_windows_job: Any = None


class SirilError(EngineError):
    """Siril could not be started or used."""


class SirilNotFound(SirilError):
    """No Siril on this computer, and none was asked for by path."""


class SirilCrashed(SirilError):
    """The process died, or stopped answering."""


class SirilCommandError(SirilError):
    """Siril is healthy but a command failed; the message is Siril's reason."""


def find_siril_cli(configured: str = "") -> str | None:
    """The ``siril-cli`` to use: the configured path, else one on PATH, else the usual install places."""
    if configured:
        return configured if os.path.isfile(configured) else None
    found = shutil.which("siril-cli")
    if found:
        return found
    if sys.platform == "win32":
        places = [os.path.join(os.environ.get(var, ""), "Siril", "bin", "siril-cli.exe")
                  for var in ("ProgramFiles", "LOCALAPPDATA")]
        places.append(os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Siril", "bin", "siril-cli.exe"))
    elif sys.platform == "darwin":
        places = ["/Applications/Siril.app/Contents/MacOS/siril-cli"]
    else:
        places = ["/usr/bin/siril-cli", "/usr/local/bin/siril-cli"]
    return next((place for place in places if os.path.isfile(place)), None)


def command_line(executable: str) -> list[str]:
    # A .py stands in for siril-cli in tests.
    return [sys.executable, executable] if executable.endswith(".py") else [executable]


def read_version_output(executable: str) -> str:
    try:
        done = subprocess.run(
            [*command_line(executable), "--version"], capture_output=True, stdin=subprocess.DEVNULL, encoding="utf-8",
            errors="replace", timeout=30, **_quiet_window())
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SirilError(f"{executable} could not be run: {e}") from e
    return (done.stdout or "") + (done.stderr or "")


def _quiet_window() -> dict[str, Any]:
    if sys.platform != "win32":
        return {}
    return {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS}


def _child_setup() -> None:  # pragma: no cover -- runs in the child, on POSIX only
    if sys.platform == "win32":
        return
    os.nice(10)
    if sys.platform.startswith("linux"):
        import ctypes
        import signal

        ctypes.CDLL(None).prctl(1, signal.SIGKILL)      # PR_SET_PDEATHSIG


def _popen(arguments: list[str], options: dict[str, Any]) -> subprocess.Popen:
    process = subprocess.Popen(arguments, stdin=subprocess.DEVNULL, **PIPED, **options)
    log_output(process)
    return process


def _end_with_parent(process: subprocess.Popen) -> None:
    """On Windows, put the child in a job that kills it when AstroFiler's process goes, however it goes."""
    global _windows_job
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    if _windows_job is None:
        job = kernel32.CreateJobObjectW(None, None)
        limits = Extended()
        limits.BasicLimitInformation.LimitFlags = 0x2000     # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not job or not kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            logger.warning("Could not create a job object; Siril may outlive a killed AstroFiler")
            return
        _windows_job = job                                   # held open for the life of the process
    if not kernel32.AssignProcessToJobObject(_windows_job, int(process._handle)):  # type: ignore[attr-defined]
        logger.warning("Could not add siril-cli to the job object (error %s)", ctypes.get_last_error())


class SirilProcess:
    """One ``siril-cli`` in pipe mode. Not thread-safe: the processing service runs one job at a time."""

    def __init__(self, executable: str, work_dir: Path) -> None:
        self.executable = executable
        self.work_dir = Path(work_dir)
        self.state = STOPPED
        self._process: subprocess.Popen | None = None
        self._commands: Any = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._log: deque[str] = deque(maxlen=40)
        self._closing = threading.Event()

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process else None

    def alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def start(self) -> None:
        self.kill()
        self.state = STARTING
        self.work_dir.mkdir(parents=True, exist_ok=True)
        tag = f"galileo-siril-{os.getpid()}-{next(_counter)}"
        if sys.platform == "win32":
            to_siril, from_siril = rf"\\.\pipe\{tag}.in", rf"\\.\pipe\{tag}.out"
        else:
            to_siril, from_siril = str(self.work_dir / f"{tag}.in"), str(self.work_dir / f"{tag}.out")
            os.mkfifo(to_siril)
            os.mkfifo(from_siril)
        self._fifos = [] if sys.platform == "win32" else [to_siril, from_siril]
        preferences = self.work_dir / "siril.ini"            # -i must exist; our own, never the user's
        preferences.touch()
        arguments = [*command_line(self.executable), "-i", str(preferences), "-d", str(self.work_dir),
                     "-p", "-r", to_siril, "-w", from_siril]
        options = _quiet_window() if sys.platform == "win32" else {"preexec_fn": _child_setup}
        try:
            self._process = _spawner.submit(_popen, arguments, options).result()
            _end_with_parent(self._process)
            self._lines, self._closing = queue.Queue(), threading.Event()
            self._log.clear()
            self._open_pipes(to_siril, from_siril)
            self._wait_for(lambda line: line == "ready", START_TIMEOUT_S)
        except (OSError, SirilError) as e:
            self.kill()
            self.state = FAILED
            raise SirilCrashed(f"siril-cli did not start: {e}") from e
        self.state = READY

    def _open_pipes(self, to_siril: str, from_siril: str) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S

        def retry(open_it: Callable[[], Any]) -> Any:
            while True:
                try:
                    return open_it()
                except OSError:
                    if not self.alive() or time.monotonic() > deadline:
                        raise
                    time.sleep(0.02)

        if sys.platform == "win32":
            self._commands = retry(lambda: open(to_siril, "wb", buffering=0))  # noqa: SIM115 -- closed in kill()
            messages = retry(lambda: open(from_siril, "rb", buffering=0))  # noqa: SIM115 -- closed by the reader
            read = messages.read
        else:
            # Non-blocking opens, so a Siril that dies before opening its end cannot hang AstroFiler.
            fd_in = os.open(from_siril, os.O_RDONLY | os.O_NONBLOCK)
            fd_out = retry(lambda: os.open(to_siril, os.O_WRONLY | os.O_NONBLOCK))
            os.set_blocking(fd_out, True)
            self._commands = os.fdopen(fd_out, "wb", buffering=0)
            messages = os.fdopen(fd_in, "rb", buffering=0)
            read = messages.read
        threading.Thread(target=self._read, args=(messages, read, self._process, self._lines, self._closing),
                         daemon=True, name="siril-read").start()

    @staticmethod
    def _read(stream: Any, read: Callable, process: subprocess.Popen, lines: queue.Queue,
              closing: threading.Event) -> None:
        buffer = b""
        try:
            while not closing.is_set():
                chunk = read(4096)
                if not chunk:
                    if sys.platform != "win32" and process.poll() is None:
                        time.sleep(0.02)      # a FIFO with no writer yet, or nothing to read
                        continue
                    break
                buffer += chunk
                *complete, buffer = buffer.replace(b"\r", b"\n").split(b"\n")
                for line in complete:
                    if line:
                        lines.put(line.decode("utf-8", errors="replace").rstrip())
        except (OSError, ValueError):
            logger.debug("The Siril message pipe closed", exc_info=True)
        finally:
            lines.put(None)
            with contextlib.suppress(OSError):
                stream.close()

    def _wait_for(self, done: Callable[[str], bool], timeout: float, on_line: Callable[[str], None] | None = None) -> str:
        quiet_until = time.monotonic() + timeout
        while True:
            try:
                line = self._lines.get(timeout=0.1)
            except queue.Empty:
                if time.monotonic() > quiet_until:
                    raise SirilCrashed("siril-cli stopped answering") from None
                if not self.alive() and self._lines.empty():
                    raise SirilCrashed("siril-cli exited") from None
                continue
            if line is None:
                raise SirilCrashed("siril-cli exited")
            quiet_until = time.monotonic() + timeout
            if line.startswith("log:"):
                self._log.append(line[4:].strip())
            if on_line:
                on_line(line)
            if done(line):
                return line

    def command(self, text: str, on_line: Callable[[str], None] | None = None) -> None:
        """Run one command and wait for its status. ``on_line`` sees every message; raising from it kills Siril."""
        if not self.alive():
            self.state = FAILED
            raise SirilCrashed("siril-cli is not running")
        name = text.split()[0]
        self.state = BUSY
        self._log.clear()
        try:
            self._commands.write((text + "\n").encode("utf-8"))
            status = self._wait_for(
                lambda line: line.startswith((f"status: success {name}", f"status: error {name}")),
                SILENCE_TIMEOUT_S, on_line)
        except (OSError, ValueError, SirilCrashed) as e:
            self.kill()
            self.state = FAILED
            raise SirilCrashed(str(e)) from e
        except BaseException:
            self.kill()                      # cancelled part way: Siril has no way to abandon one command
            raise
        self.state = READY
        if status.startswith("status: error"):
            reason = " ".join(list(self._log)[-3:]) or status
            raise SirilCommandError(f"Siril could not run '{name}': {reason}")

    def close(self) -> None:
        """Ask Siril to exit, and kill it if it does not."""
        if self.alive():
            try:
                self._commands.write(b"exit\n")
                assert self._process is not None
                self._process.wait(5)
            except (OSError, ValueError, subprocess.TimeoutExpired):
                logger.debug("siril-cli did not exit when asked", exc_info=True)
        self.kill()

    def kill(self) -> None:
        self._closing.set()
        if self._process is not None and self._process.poll() is None:
            self._process.kill()
            try:
                self._process.wait(5)
            except subprocess.TimeoutExpired:
                logger.warning("siril-cli (pid %s) did not end", self._process.pid)
        if self._commands is not None:
            with contextlib.suppress(OSError):
                self._commands.close()
        for fifo in getattr(self, "_fifos", []):
            Path(fifo).unlink(missing_ok=True)
        self._process, self._commands = None, None
        self.state = STOPPED
