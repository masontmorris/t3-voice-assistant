"""Private on-disk artifacts for an explicitly enabled live debug run."""

import os
import re
import shutil
import stat
import tempfile
import time
from pathlib import Path

import numpy as np
import soundfile as sf

MAX_AGE_S = 7 * 24 * 60 * 60
RUN_MARKER = ".voice-evidence-run"


def run_directory(parent: Path, out: Path | None):
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cutoff = time.time() - MAX_AGE_S
    for path in parent.iterdir():
        if not re.fullmatch(r"run-[a-z0-9_]{8}", path.name):
            continue
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff and (path / RUN_MARKER).is_file():
                shutil.rmtree(path)
        except FileNotFoundError:
            continue
    if out is None:
        out = Path(tempfile.mkdtemp(prefix="run-", dir=parent))
        with open_private(out / RUN_MARKER, "xb"):
            pass
        return out
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = out.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name == "posix" and stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("--out must be a private directory (mode 0700 on Unix)")
    return out


def _open_private(path, flags):
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_private(path, mode, **kwargs):
    return open(path, mode, opener=_open_private, **kwargs)


def write_audio(path, pcm, rate):
    with open_private(path, "wb") as target:
        sf.write(target, np.frombuffer(pcm, dtype="<i2"), rate, format="WAV")
