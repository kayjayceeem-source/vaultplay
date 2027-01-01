
"""Separate process for background ingest.

Downloads and inbox imports run probing, thumbnail generation, encryption and
database registration outside the web process, with their own Python GIL.
Direct uploads remain interactive in the web process. ffmpeg and NVENC permits
are requested from the parent so the whole service still has one shared limit.
The worker starts on demand and blocks on its pipe while idle.
"""

from __future__ import annotations

import itertools
import logging
import os
import pickle
import signal
import struct
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from .ffmpeg_admission import ORIGINAL_POPEN as _ORIGINAL_POPEN

logger = logging.getLogger(__name__)
_HEADER = struct.Struct("!I")
_managers: dict[Path, "IngestProcess"] = {}
_managers_lock = threading.Lock()


def _key(settings: Any) -> Path:
    return Path(settings.db_path).resolve()


def _send(stream: Any, lock: threading.Lock, message: Any) -> None:
    # Private pipe between this service and the child it started; never a network input.
    data = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
    packet = memoryview(_HEADER.pack(len(data)) + data)
    with lock:
        while packet:
            written = stream.write(packet)
            if not written:
                raise BrokenPipeError("ingest process pipe closed")
            packet = packet[written:]


def _read_exact(stream: Any, size: int) -> bytes:
    chunks = bytearray()
    while len(chunks) < size:
        chunk = stream.read(size - len(chunks))
        if not chunk:
            raise EOFError("ingest process pipe closed")
        chunks.extend(chunk)
    return bytes(chunks)


def _receive(stream: Any) -> Any:
    size = _HEADER.unpack(_read_exact(stream, _HEADER.size))[0]
    return pickle.loads(_read_exact(stream, size))


class _Channel:
    """One running child process and the requests waiting on it."""

    def __init__(self, temp_dir: str | None, on_commit=None) -> None:
        self.on_commit = on_commit
        root = str(Path(__file__).resolve().parent.parent)
        env = os.environ.copy()
        env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        self.proc = _ORIGINAL_POPEN(
            [sys.executable, "-m", "app.ingest_process"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            bufsize=0,
            env=env,
            start_new_session=(os.name == "posix"),
        )
        self.write_lock = threading.Lock()
        self.lock = threading.Lock()
        self.ids = itertools.count(1)
        self.pending: dict[int, Future] = {}
        self.held = {"ffmpeg": 0, "nvenc": 0}
        self.dead = False
        self.reader = threading.Thread(target=self._read_loop, name="kp-ingest-ipc", daemon=True)
        self.reader.start()
        try:
            self.send({
                "type": "init",
                "temp_dir": temp_dir if temp_dir is not None else tempfile.gettempdir(),
                "forward_commits": on_commit is not None,
            })
        except BaseException:
            self.close()
            raise

    def alive(self) -> bool:
        with self.lock:
            return not self.dead and self.proc.poll() is None

    def send(self, message: Any) -> None:
        _send(self.proc.stdin, self.write_lock, message)

    def run(self, kwargs: dict[str, Any]) -> str:
        from .adaptive_controller import CONTROLLER

        future: Future = Future()
        with self.lock:
            if self.dead:
                raise RuntimeError("ingest worker process stopped")
            job = next(self.ids)
            self.pending[job] = future
        limits = {
            name: CONTROLLER.gates[name].limit
            for name in ("thumbnail", "preview", "ingest")
        }
        try:
            self.send({"type": "job", "id": job, "kwargs": kwargs, "limits": limits})
        except Exception as exc:
            with self.lock:
                self.pending.pop(job, None)
            raise RuntimeError("could not send media to ingest worker process") from exc
        return future.result()

    @staticmethod
    def _gate(name: str) -> Any:
        from . import ffmpeg_admission as fa

        return fa.FFMPEG_PERMITS if name == "ffmpeg" else fa.NVENC_PERMITS

    def _acquire(self, request: int, name: str) -> None:
        gate = self._gate(name)
        if name == "nvenc":
            granted = gate.try_acquire()
        else:
            gate.acquire(interactive=False)
            granted = True
        with self.lock:
            if self.dead:
                if granted:
                    gate.release()
                return
            if granted:
                self.held[name] += 1
        try:
            self.send({"type": "permit", "id": request, "granted": granted})
        except Exception:
            # The reader releases permits when the child disappears.
            pass

    def _release(self, name: str) -> None:
        with self.lock:
            if self.held[name] > 0:
                self.held[name] -= 1
                self._gate(name).release()

    def _read_loop(self) -> None:
        try:
            while True:
                msg = _receive(self.proc.stdout)
                kind = msg["type"]
                if kind == "result":
                    with self.lock:
                        future = self.pending.pop(msg["id"], None)
                    if future is not None:
                        if msg.get("ok"):
                            future.set_result(msg["value"])
                        else:
                            future.set_exception(msg["error"])
                elif kind == "acquire":
                    threading.Thread(
                        target=self._acquire,
                        args=(msg["id"], msg["gate"]),
                        name="kp-ingest-permit",
                        daemon=True,
                    ).start()
                elif kind == "release":
                    self._release(msg["gate"])
                elif kind == "commit":
                    if self.on_commit is not None:
                        self.on_commit()
        except (EOFError, OSError, ValueError):
            pass
        except Exception:
            logger.exception("ingest worker communication failed")
        finally:
            self._fail_all()

    def _fail_all(self) -> None:
        with self.lock:
            self.dead = True
            pending = list(self.pending.values())
            self.pending.clear()
            for name, count in self.held.items():
                for _ in range(count):
                    self._gate(name).release()
                self.held[name] = 0
        for future in pending:
            if not future.done():
                future.set_exception(RuntimeError("ingest worker process stopped"))

    def close(self) -> None:
        # Kill the private process group, including unfinished ffmpeg children.
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        if os.name == "posix":
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        if threading.current_thread() is not self.reader:
            self.reader.join(timeout=2)
        self._fail_all()
        try:
            if self.proc.stdout is not None:
                self.proc.stdout.close()
        except OSError:
            pass


class IngestProcess:
    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.key = _key(settings)
        self.lock = threading.Lock()
        self.channel: _Channel | None = None
        self.enabled = False

    def start(self) -> None:
        with self.lock:
            self.enabled = True
        with _managers_lock:
            _managers[self.key] = self

    def run(self, kwargs: dict[str, Any]) -> str:
        with self.lock:
            if not self.enabled:
                raise RuntimeError("ingest worker process is shutting down")
            if self.channel is None or not self.channel.alive():
                if self.channel is not None:
                    self.channel.close()
                tmp = self.settings.tmp_dir
                from functools import partial
                from .db import notify_events as notify_commit
                self.channel = _Channel(
                    str(tmp) if tmp is not None else None,
                    on_commit=partial(notify_commit, self.settings.db_path),
                )
            channel = self.channel
        try:
            media_id = channel.run(kwargs)
        finally:
            # Child-process commits do not wake the web process by themselves.
            from .db import notify_events as notify_commit
            notify_commit(self.settings.db_path)
        from .hooks import emit

        emit("proxy_notify", media_id)
        emit("ai_media_changed", kwargs["owner_id"])
        return media_id

    def stop(self) -> None:
        with self.lock:
            self.enabled = False
            channel, self.channel = self.channel, None
            if channel is not None:
                channel.close()
        with _managers_lock:
            if _managers.get(self.key) is self:
                del _managers[self.key]


def manager_for(settings: Any) -> IngestProcess | None:
    with _managers_lock:
        if not _managers:
            return None
        return _managers.get(_key(settings))


def child_main() -> None:
    proto_in = os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0)
    proto_out = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
    # Media subprocesses must not read or corrupt the control protocol.
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, sys.stdin.fileno())
    os.close(devnull)
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    sys.stdin = os.fdopen(os.dup(sys.stdin.fileno()), "r")

    if sys.platform.startswith("linux"):
        os.setpriority(os.PRIO_PROCESS, 0, 15)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    from . import ffmpeg_admission as fa
    from .adaptive_controller import CONTROLLER
    from .background_priority import mark_ingest_child
    from .ingest import encrypt_and_register_video

    mark_ingest_child()
    init = _receive(proto_in)
    tempfile.tempdir = init["temp_dir"]

    write_lock = threading.Lock()
    state_lock = threading.Lock()
    ids = itertools.count(1)
    permits: dict[int, Future] = {}

    def send(message: Any) -> None:
        _send(proto_out, write_lock, message)

    def request_permit(gate: str) -> bool:
        future: Future = Future()
        with state_lock:
            request = next(ids)
            permits[request] = future
        send({"type": "acquire", "id": request, "gate": gate})
        return bool(future.result())

    class RemoteFFmpeg:
        def acquire(self, interactive: bool = False) -> None:
            request_permit("ffmpeg")

        def release(self) -> None:
            send({"type": "release", "gate": "ffmpeg"})

    class RemoteNVENC:
        def try_acquire(self) -> bool:
            return request_permit("nvenc")

        def release(self) -> None:
            send({"type": "release", "gate": "nvenc"})

    fa.FFMPEG_PERMITS = RemoteFFmpeg()  # type: ignore[assignment]
    fa.NVENC_PERMITS = RemoteNVENC()  # type: ignore[assignment]

    def run(msg: dict[str, Any]) -> None:
        try:
            value = encrypt_and_register_video(**msg["kwargs"])
            send({"type": "result", "id": msg["id"], "ok": True, "value": value})
        except Exception as exc:
            try:
                pickle.dumps(exc)
                error = exc
            except Exception:
                error = RuntimeError(str(exc))
            send({"type": "result", "id": msg["id"], "ok": False, "error": error})

    if init.get("forward_commits"):
        from . import db

        def forward_commit() -> None:
            try:
                send({"type": "commit"})
            except (OSError, ValueError):
                pass  # The parent has exited.

        db.set_forward_commit(forward_commit)

    try:
        while True:
            msg = _receive(proto_in)
            if msg["type"] == "permit":
                with state_lock:
                    future = permits.pop(msg["id"], None)
                if future is not None:
                    future.set_result(msg["granted"])
            elif msg["type"] == "job":
                for name, limit in msg["limits"].items():
                    gate = CONTROLLER.gates[name]
                    if gate.limit != limit:
                        gate.set_limit(limit)
                threading.Thread(target=run, args=(msg,), name="kp-ingest-process", daemon=True).start()
    except (EOFError, OSError):
        pass
    finally:
        # Parent exited or stopped: do not leave media encoders behind.
        if os.name == "posix" and os.getpgrp() == os.getpid():
            os.killpg(os.getpid(), signal.SIGKILL)
        os._exit(0)


from .hooks import register_hook as _register_hook
_register_hook("get_ingest_manager_for", lambda: manager_for)


if __name__ == "__main__":
    child_main()

