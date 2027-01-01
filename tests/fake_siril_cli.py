"""A stand-in for ``siril-cli`` that speaks its pipe protocol, with faults on demand (used by test_proc.py).

Behaviour comes from the JSON file named by ``FAKE_SIRIL``:

``version``            what ``--version`` reports
``die_on_start``       exit before saying ``ready``
``start_delay``        seconds to wait before saying ``ready``
``crash_on``           a command name; the process exits when given it
``crashes``            how many times ``crash_on`` happens (default: always)
``no_restart``         after a crash, every later start dies
``error_on``           a command name; it answers ``status: error`` with ``reason`` in the log
``hang_on``            a command name; it never answers
``wrong_result``       stacking gives wrong numbers
``unaligned``          frame numbers that registration leaves out
``record``             a file every received command (and ``start <pid>``) is appended to
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

CONFIG = json.loads(Path(os.environ["FAKE_SIRIL"]).read_text())


def record(line: str) -> None:
    if CONFIG.get("record"):
        with open(CONFIG["record"], "a", encoding="utf-8") as f:
            f.write(line + "\n")


def crashes_so_far() -> int:
    marker = Path(os.environ["FAKE_SIRIL"] + ".crashes")
    return int(marker.read_text()) if marker.exists() else 0


def open_pipes(commands: str, messages: str):
    if sys.platform != "win32":
        return open(commands, "rb", buffering=0), open(messages, "wb", buffering=0)
    import _winapi
    import msvcrt

    handles = [_winapi.CreateNamedPipe(name, access, 0, 1, 65536, 65536, 0, 0)
               for name, access in ((commands, 1), (messages, 2))]          # inbound, outbound
    for handle in handles:
        try:
            _winapi.ConnectNamedPipe(handle)
        except OSError as e:
            if e.winerror != 535:                                           # already connected
                raise
    return (os.fdopen(msvcrt.open_osfhandle(handles[0], os.O_RDONLY), "rb", buffering=0),
            os.fdopen(msvcrt.open_osfhandle(handles[1], 0), "wb", buffering=0))


def run(command: str, folder: list[str], loaded: list) -> None:
    """The commands the engine uses, doing real arithmetic. Like Siril, a stack or a quotient is clipped to 1."""
    import numpy as np
    from astropy.io import fits

    name, _, rest = command.partition(" ")
    here = Path(folder[0])

    def read(stem: str):
        return fits.getdata(here / f"{stem}.fit").astype(np.float64)

    def write(stem: str, data) -> None:
        if CONFIG.get("wrong_result"):
            data = data * 0.5
        fits.PrimaryHDU(data.astype(np.float32)).writeto(here / f"{stem}.fit", overwrite=True)

    if name == "cd":
        folder[0] = rest.strip('"')
    elif name == "load":
        loaded[:] = [read(rest)]
    elif name == "isub":
        loaded[0] = loaded[0] - read(rest)
    elif name == "idiv":
        loaded[0] = np.minimum(loaded[0] / read(rest), 1.0)
    elif name == "save":
        write(rest, loaded[0])
    elif name == "calibrate_single":                       # the flat is normalised by the mean of its middle
        words = rest.split()
        options = dict(word[1:].split("=", 1) for word in words[1:])
        data = read(words[0])
        for kind in ("bias", "dark"):
            if kind in options:
                data = data - read(options[kind])
        if "flat" in options:
            flat = read(options["flat"])
            middle = tuple(slice(n // 3, n - n // 3) for n in flat.shape[-2:])
            divisor = flat / flat[(..., *middle)].mean()
            data = np.where(divisor != 0, data / np.where(divisor != 0, divisor, 1.0), 0.0)
        write(options["prefix"] + words[0], np.minimum(data, 1.0))
    elif name == "register":                               # copies: the stand-in does not align anything
        for path in sorted(here.glob(f"{rest.split()[0]}_*.fit")):
            if int(path.stem.rsplit("_", 1)[1]) not in CONFIG.get("unaligned", []):
                write(f"r_{path.stem}", read(path.stem))
    elif name == "subsky":
        pass
    elif name == "rgbcomp" and rest.startswith("-lum="):     # the luminance is added in: enough to tell it was used
        lum, rgb, out = rest.split()
        write(out[5:], np.minimum(read(rgb) + read(lum[5:]) / 10, 1.0))
    elif name == "rgbcomp":
        out = next(word[5:] for word in rest.split() if word.startswith("-out="))
        write(out, np.stack([read(stem) for stem in rest.split()[:3]]))
    elif name == "extract_HaOIII":                          # the red pixels, and the mean of the rest
        cfa = loaded[0]
        write("Ha_cfa", cfa[0::2, 0::2])
        write("OIII_cfa", (cfa[0::2, 1::2] + cfa[1::2, 0::2] + cfa[1::2, 1::2]) / 3.0)
    elif name == "savejpg":
        (here / f"{rest.split()[0]}.jpg").write_bytes(b"\xff\xd8 not really")
    elif name == "stack":
        sequence = rest.split()[0]
        frames = np.stack([read(p.stem) for p in sorted(here.glob(f"{sequence}_*.fit"))])
        covered = np.sum(frames != 0, axis=0)              # like Siril, zero is "no data"
        write("result", np.clip(frames.sum(axis=0) / np.maximum(covered, 1), 0.0, 1.0))


def main() -> int:
    arguments = sys.argv[1:]
    if "--version" in arguments:
        print(f"siril {CONFIG.get('version', '1.4.6')}")
        return 0
    option = {flag: arguments[arguments.index(flag) + 1] for flag in ("-i", "-d", "-r", "-w")}
    record(f"start {os.getpid()}")
    print("fake siril on stdout", flush=True)
    if CONFIG.get("die_on_start") or (CONFIG.get("no_restart") and crashes_so_far()):
        return 1
    commands, messages = open_pipes(option["-r"], option["-w"])

    def say(line: str) -> None:
        messages.write((line + "\n").encode())

    time.sleep(CONFIG.get("start_delay", 0))
    say("ready")
    folder = [option["-d"]]
    loaded: list = []
    pending = b""
    while True:
        chunk = commands.read(4096)
        if not chunk:
            return 0
        pending += chunk
        while b"\n" in pending:
            raw, pending = pending.split(b"\n", 1)
            command = raw.decode().strip()
            name = command.split()[0]
            record(command)
            if name == "exit":
                return 0
            say(f"log: Running command: {name}")
            if name == CONFIG.get("crash_on") and crashes_so_far() < CONFIG.get("crashes", 10**6):
                Path(os.environ["FAKE_SIRIL"] + ".crashes").write_text(str(crashes_so_far() + 1))
                os._exit(3)
            if name == CONFIG.get("hang_on"):
                time.sleep(60)
            if name == CONFIG.get("error_on"):
                say(f"log: {CONFIG.get('reason', 'it failed')}")
                say(f"status: error {name}")
                continue
            run(command, folder, loaded)
            say("progress: 100%")
            say(f"status: success {name}")


if __name__ == "__main__":
    raise SystemExit(main())
