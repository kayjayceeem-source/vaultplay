
"""Give background ingest lower OS priority than UI requests and direct uploads.

Background work still uses every idle CPU and the full hardware concurrency.
When the user opens a page, the Linux scheduler runs normal-priority request
threads first. Only child media processes are changed; request threads and
pooled Python threads keep their original priority.
"""

from __future__ import annotations

import ctypes
import functools
import os
import platform
import sys
import threading
from typing import Any, Callable

BACKGROUND_NICE = 15
_local = threading.local()

# ioprio_set syscall numbers for the supported Linux architectures.
_IOPRIO_SET = {"x86_64": 251, "aarch64": 30, "i386": 289, "i686": 289}
_IOPRIO_WHO_PROCESS = 1
_IOPRIO_CLASS_BE = 2
_IOPRIO_CLASS_SHIFT = 13


_ingest_child = False


def mark_ingest_child() -> None:
    global _ingest_child
    _ingest_child = True


def is_background() -> bool:
    return bool(getattr(_local, "background", False))


def background_ingest(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run downloaded/inbox ingest in the background; direct uploads stay interactive."""

    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        from .upload_priority import is_upload_processing

        if not _ingest_child and not is_background() and not is_upload_processing():
            from .hooks import call_hook
            manager_for = call_hook("get_ingest_manager_for")

            settings = kwargs.get("settings")
            manager = manager_for(settings) if (manager_for is not None and settings is not None) else None
            if manager is not None:
                return manager.run(kwargs)
        previous = is_background()
        _local.background = not is_upload_processing()
        try:
            return fn(*args, **kwargs)
        finally:
            _local.background = previous

    return wrapped


_libc = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        _libc = None


def lower_child_priority(pid: int) -> None:
    """Lower CPU and disk I/O priority of a child process and its existing threads."""
    if not sys.platform.startswith("linux") or not isinstance(pid, int):
        return
    try:
        tids = [int(t) for t in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return
    syscall_no = _IOPRIO_SET.get(platform.machine().lower())
    for tid in tids:
        try:
            if os.getpriority(os.PRIO_PROCESS, tid) < BACKGROUND_NICE:
                os.setpriority(os.PRIO_PROCESS, tid, BACKGROUND_NICE)
        except OSError:
            continue
        if _libc is not None and syscall_no is not None:
            priority = (_IOPRIO_CLASS_BE << _IOPRIO_CLASS_SHIFT) | 7
            _libc.syscall(
                ctypes.c_long(syscall_no),
                ctypes.c_int(_IOPRIO_WHO_PROCESS),
                ctypes.c_int(tid),
                ctypes.c_int(priority),
            )
