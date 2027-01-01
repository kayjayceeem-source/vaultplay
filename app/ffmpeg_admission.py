"""Process-wide ffmpeg admission (v1.7.1 review H1).

Every ffmpeg child started by the app passes through one shared gate:
- at most CONTROLLER.ffmpeg_limit() ffmpeg processes run at once (default: the
  global concurrency cap, i.e. the CPU thread count);
- NVENC encodes also take one NVENC session permit and need free VRAM, otherwise
  the command is rewritten to the CPU encoder (libx264 / libx265);
- interactive work (upload thumbnails/previews, edits) gets freed permits first.

The gate is installed once by wrapping subprocess.Popen, so every call site
(subprocess.run, run_cancellable, killable runners) is covered without edits.
Permits are released when the process is reaped (wait/communicate/poll) and, as a
safety net, when the Popen object is garbage collected after the process ended.
"""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from .background_priority import is_background, lower_child_priority

NVENC_ENCODERS = {"h264_nvenc": "libx264", "hevc_nvenc": "libx265"}
# GeForce drivers allow 8 concurrent NVENC sessions per GPU (driver 550+).
DEFAULT_NVENC_SESSIONS_PER_GPU = 8
NVENC_MIN_FREE_VRAM = 512 * 1024 * 1024

_local = threading.local()


class PriorityPermits:
    """Counting permits with an interactive lane that is served first."""

    def __init__(self, limit_fn: Callable[[], int], interactive_reserve: int = 0) -> None:
        self._limit_fn = limit_fn
        self._interactive_reserve = max(0, int(interactive_reserve))
        self._in_use = 0
        self._interactive_waiting = 0
        self._cond = threading.Condition()
        self.peak = 0

    @property
    def in_use(self) -> int:
        return self._in_use

    def acquire(self, interactive: bool = False) -> None:
        with self._cond:
            if interactive:
                self._interactive_waiting += 1
            try:
                while self._in_use >= max(1, self._limit_fn()) + (
                    self._interactive_reserve if interactive else 0
                ) or (
                    not interactive and self._interactive_waiting > 0
                ):
                    self._cond.wait(timeout=0.25)
            finally:
                if interactive:
                    self._interactive_waiting -= 1
            self._in_use += 1
            self.peak = max(self.peak, self._in_use)

    def try_acquire(self) -> bool:
        with self._cond:
            if self._in_use >= max(0, self._limit_fn()) or self._interactive_waiting > 0:
                return False
            self._in_use += 1
            self.peak = max(self.peak, self._in_use)
            return True

    def release(self) -> None:
        with self._cond:
            self._in_use = max(0, self._in_use - 1)
            self._cond.notify_all()


def _ffmpeg_limit() -> int:
    from .hooks import call_hook

    return int(call_hook("ffmpeg_limit", default=2))


def nvenc_session_limit() -> int:
    raw = os.environ.get("VAULTPLAY_NVENC_SESSIONS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    gpus = 1
    try:
        import shutil
        import subprocess as sp

        if shutil.which("nvidia-smi"):
            out = sp.run(
                ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                capture_output=True, text=True, timeout=3, check=False,
            ).stdout
            gpus = max(1, len([line for line in out.splitlines() if line.strip()]))
    except Exception:
        gpus = 1
    return DEFAULT_NVENC_SESSIONS_PER_GPU * gpus


# Interactive ffmpeg (direct uploads, edits) has two extra permits. Background
# work still uses the whole limit, so throughput stays at the hardware ceiling.
FFMPEG_PERMITS = PriorityPermits(_ffmpeg_limit, interactive_reserve=2)
NVENC_PERMITS = PriorityPermits(nvenc_session_limit)


def mark_interactive(flag: bool) -> bool:
    """Mark the current thread's ffmpeg launches as interactive. Returns the previous value."""
    prev = bool(getattr(_local, "interactive", False))
    _local.interactive = bool(flag)
    return prev


def _argv(args: Any) -> list[str] | None:
    if isinstance(args, (str, bytes, os.PathLike)):
        return None  # shell strings are not used for ffmpeg in this app
    try:
        return [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a) for a in args]
    except TypeError:
        return None


def _is_ffmpeg(argv: list[str]) -> bool:
    # Skip wrappers such as "nice -n 10 ffmpeg ...".
    for part in argv[:4]:
        if Path(part).name in ("ffmpeg", "ffmpeg.exe"):
            return True
    return False


def _is_ffprobe(argv: list[str]) -> bool:
    return bool(argv) and Path(argv[0]).name in ("ffprobe", "ffprobe.exe")


def _nvenc_index(argv: list[str]) -> int | None:
    for i, part in enumerate(argv):
        if part in NVENC_ENCODERS:
            return i
    return None


def nvenc_to_cpu(argv: list[str]) -> list[str]:
    """Rewrite an NVENC command to the equivalent CPU encoder."""
    out: list[str] = []
    i = 0
    while i < len(argv):
        part = argv[i]
        if part in NVENC_ENCODERS:
            out.extend([NVENC_ENCODERS[part], "-preset", "veryfast"])
            i += 1
            continue
        if part == "-gpu":
            i += 2
            continue
        if part == "-cq":
            out.append("-crf")
            i += 1
            continue
        if part == "-rc":
            i += 2
            continue
        if part == "-b:v" and i + 1 < len(argv) and argv[i + 1] == "0":
            i += 2
            continue
        if part == "-preset" and i + 1 < len(argv) and argv[i + 1].startswith("p") and argv[i + 1][1:].isdigit():
            i += 2  # NVENC preset; the CPU preset is added with the encoder
            continue
        out.append(part)
        i += 1
    return out


def _vram_low() -> bool:
    from .hooks import call_hook
    v = call_hook("vram_low", default=None)
    if v is not None:
        return bool(v)
    return False
def _vram_low_unused() -> bool:
    VRAM_MIN_FREE_RATIO = 0.15
    read_vram_free_bytes = lambda: None
    read_vram_free_ratio = lambda: None

    ratio = read_vram_free_ratio()
    if ratio is not None and ratio < VRAM_MIN_FREE_RATIO:
        return True
    free = read_vram_free_bytes()
    return free is not None and free < NVENC_MIN_FREE_VRAM


class _Ticket:
    """Permits held by one running ffmpeg process."""

    def __init__(self, nvenc: bool) -> None:
        self.nvenc = nvenc
        self.released = False
        self._lock = threading.Lock()

    def release(self) -> None:
        with self._lock:
            if self.released:
                return
            self.released = True
        FFMPEG_PERMITS.release()
        if self.nvenc:
            NVENC_PERMITS.release()


_ORIGINAL_POPEN = subprocess.Popen


class AdmittedPopen(_ORIGINAL_POPEN):  # type: ignore[misc, valid-type]
    """subprocess.Popen that holds ffmpeg admission permits while the child runs."""

    _keepplay_ffmpeg_admission = True

    def __init__(self, args: Any, *pargs: Any, **kwargs: Any) -> None:
        self._kp_ticket: _Ticket | None = None
        argv = _argv(args)
        background = is_background()
        lower = background and argv is not None and (
            _is_ffmpeg(argv) or _is_ffprobe(argv)
        )
        if argv is not None and _is_ffmpeg(argv):
            interactive = bool(getattr(_local, "interactive", False)) and not background
            nv_idx = _nvenc_index(argv)
            nvenc = False
            if nv_idx is not None:
                if not _vram_low() and NVENC_PERMITS.try_acquire():
                    nvenc = True
                else:
                    argv = nvenc_to_cpu(argv)
                    args = argv
            FFMPEG_PERMITS.acquire(interactive=interactive)
            self._kp_ticket = _Ticket(nvenc)
        try:
            super().__init__(args, *pargs, **kwargs)
        except BaseException:
            self._release_ticket()
            raise
        if lower:
            lower_child_priority(self.pid)

    def _release_ticket(self) -> None:
        ticket = getattr(self, "_kp_ticket", None)
        if ticket is not None:
            ticket.release()

    def _release_if_done(self) -> None:
        if getattr(self, "_kp_ticket", None) is not None and self.returncode is not None:
            self._release_ticket()

    def wait(self, *a: Any, **kw: Any) -> Any:
        try:
            return super().wait(*a, **kw)
        finally:
            self._release_if_done()

    def communicate(self, *a: Any, **kw: Any) -> Any:
        try:
            return super().communicate(*a, **kw)
        finally:
            self._release_if_done()

    def poll(self) -> Any:
        rc = super().poll()
        self._release_if_done()
        return rc

    def __del__(self) -> None:
        try:
            if getattr(self, "_kp_ticket", None) is not None and not self._kp_ticket.released:
                if super().poll() is not None:
                    self._release_ticket()
        except Exception:
            pass
        try:
            super().__del__()
        except Exception:
            pass


def install_ffmpeg_admission() -> None:
    if getattr(subprocess.Popen, "_keepplay_ffmpeg_admission", False):
        return
    subprocess.Popen = AdmittedPopen  # type: ignore[misc]


# Public aliases for cross-module use
ORIGINAL_POPEN = _ORIGINAL_POPEN
