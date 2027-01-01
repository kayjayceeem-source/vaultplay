"""Background worker process loop (face scan, AI indexing, proxy generation).

Runs at nice 15 + idle I/O priority outside the web process. Blocks on stdin
when idle (zero polling, zero DB queries, zero wakeups). Never opens an HTTP port.
"""
from __future__ import annotations

import base64
import logging
import os
import signal
import sys
from pathlib import Path

from ..config import Settings
from ..db import register_commit_listener
from .protocol import decode_msg, encode_msg

logger = logging.getLogger(__name__)


def _apply_low_priority() -> None:
    try:
        os.nice(15)
    except OSError:
        pass
    try:
        import subprocess
        subprocess.run(
            ["ionice", "-c", "3", "-p", str(os.getpid())],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except Exception:
        pass


def run_worker_main() -> int:
    _apply_low_priority()
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    # First line on stdin carries bootstrap config (paths + base64 key)
    raw_init = sys.stdin.buffer.readline()
    init_msg = decode_msg(raw_init)
    if not init_msg or init_msg.get("cmd") != "init":
        return 1

    cfg = Settings(
        db_path=Path(init_msg["db_path"]),
        vault_dir=Path(init_msg["vault_dir"]),
        inbox_dir=Path(init_msg["inbox_dir"]),
        tmp_dir=Path(init_msg["tmp_dir"]),
        cookie_secure=False,
        enable_worker=True,
        ffmpeg_encoder=str(init_msg.get("ffmpeg_encoder", "auto")),
    )
    master_key = base64.b64decode(init_msg["master_key_b64"])

    # Notify parent web process on any DB commit so SSE/RAM caches stay fresh
    def _forward(_db_path: Path) -> None:
        try:
            sys.stdout.buffer.write(encode_msg({"event": "db_commit"}))
            sys.stdout.buffer.flush()
        except Exception:
            pass

    register_commit_listener(_forward)

    from ..ai_search import AISearchEngine
    from ..proxy import ProxyWorker

    proxy_worker = ProxyWorker(cfg, master_key)
    ai_engine = AISearchEngine(cfg, master_key)
    proxy_worker.start()
    ai_engine.start()

    sys.stdout.buffer.write(encode_msg({"event": "ready"}))
    sys.stdout.buffer.flush()

    try:
        for raw_line in sys.stdin.buffer:
            msg = decode_msg(raw_line)
            if not msg:
                continue
            cmd = msg.get("cmd")
            if cmd == "stop":
                break
            elif cmd == "ai_notify":
                owner_id = msg.get("owner_id")
                if owner_id is not None:
                    ai_engine.notify_owner(int(owner_id))
            elif cmd == "ai_notify_all":
                ai_engine.notify_all_owners()
            elif cmd == "proxy_notify":
                proxy_worker.notify(msg.get("media_id"))
    finally:
        ai_engine.stop()
        proxy_worker.stop()
    return 0
