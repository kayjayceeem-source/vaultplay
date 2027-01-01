"""Web-side supervisor for the dedicated background worker subprocess."""
from __future__ import annotations

import base64
import logging
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from ..db import notify_events as _notify_events
from .protocol import decode_msg, encode_msg

logger = logging.getLogger(__name__)


class BackgroundWorkerProcess:
    """Supervises `python -m app.worker` and forwards wakeup events over stdin pipe."""

    def __init__(self, settings: Any, master_key: bytes | None) -> None:
        self.settings = settings
        self.master_key = master_key
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._running = False

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self) -> bool:
        if self.master_key is None:
            return False
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            root = Path(__file__).resolve().parent.parent.parent
            proc = subprocess.Popen(
                [sys.executable, "-m", "app.worker"],
                cwd=str(root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            assert proc.stdin is not None and proc.stdout is not None
            init_payload = {
                "cmd": "init",
                "db_path": str(self.settings.db_path),
                "vault_dir": str(self.settings.vault_dir),
                "inbox_dir": str(self.settings.inbox_dir),
                "tmp_dir": str(self.settings.tmp_dir),
                "ffmpeg_encoder": getattr(self.settings, "ffmpeg_encoder", "auto"),
                "master_key_b64": base64.b64encode(self.master_key).decode("ascii"),
            }
            proc.stdin.write(encode_msg(init_payload))
            proc.stdin.flush()
            self._proc = proc
            self._running = True
            self._reader = threading.Thread(
                target=self._read_events,
                args=(proc,),
                name="kp-worker-events",
                daemon=True,
            )
            self._reader.start()
            return True

    def _read_events(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                msg = decode_msg(line)
                if msg and msg.get("event") == "db_commit":
                    _notify_events(self.settings.db_path)
        except Exception:
            pass

    def _send(self, msg: dict[str, Any]) -> bool:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(encode_msg(msg))
                proc.stdin.flush()
                return True
            except OSError:
                return False

    def notify_ai(self, owner_id: int) -> bool:
        return self._send({"cmd": "ai_notify", "owner_id": int(owner_id)})

    def notify_ai_all(self) -> bool:
        return self._send({"cmd": "ai_notify_all"})

    def notify_proxy(self, media_id: str | None = None) -> bool:
        return self._send({"cmd": "proxy_notify", "media_id": media_id})

    def stop(self) -> None:
        with self._lock:
            self._running = False
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write(encode_msg({"cmd": "stop"}))
                proc.stdin.flush()
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
