"""Give user uploads priority over new background derivative jobs.

Immich separates thumbnail generation from later background analysis, and BullMQ
queues run higher-priority jobs first. Already running background jobs finish
normally. Once no upload is being processed, background workers resume at their
unchanged hardware concurrency. No thread or timer runs while idle.
"""
from __future__ import annotations

import functools
import threading
import time
from contextlib import contextmanager
from typing import Iterator

# Continuous uploads must not postpone background work forever.
MAX_YIELD_SEC = 30.0
STOP_CHECK_SEC = 0.5

_cond = threading.Condition()
_active = 0
_local = threading.local()


@contextmanager
def upload_processing() -> Iterator[None]:
    """Mark the current thread as processing a user's upload."""
    global _active
    previous = getattr(_local, "upload", False)
    with _cond:
        _active += 1
        _local.upload = True
    try:
        yield
    finally:
        with _cond:
            _active -= 1
            _local.upload = previous
            if _active == 0:
                _cond.notify_all()


def is_upload_processing() -> bool:
    return bool(getattr(_local, "upload", False))


def wait_for_uploads(stop: threading.Event | None = None) -> bool:
    """Wait before starting background work. Return False if the worker is stopping."""
    if getattr(_local, "upload", False):
        return not (stop is not None and stop.is_set())
    with _cond:
        if _active == 0:
            return not (stop is not None and stop.is_set())
        deadline = time.monotonic() + MAX_YIELD_SEC
        while _active > 0:
            if stop is not None and stop.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _cond.wait(min(remaining, STOP_CHECK_SEC) if stop is not None else remaining)
        return not (stop is not None and stop.is_set())


def prioritize_upload(fn):
    """Run an upload-processing function with priority over background work."""

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with upload_processing():
            return fn(*args, **kwargs)

    return wrapped
