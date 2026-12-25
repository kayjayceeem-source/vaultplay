#!/usr/bin/env python3
"""VaultPlay isolated performance & stress benchmark (mock only).

Never touches live data: everything lives in a fresh temporary directory
(under /tmp by default) that is deleted at the end. The app runs in-process
through Starlette's TestClient, so no port is opened.

Sections:
  1. Seed 1,000 mock media items; latency p50/p95/p99 for list/search/frames/jobs
     and thumbnail cold vs ETag 304.
  2. Concurrency: 20 parallel Range stream reads + 50 parallel thumb/API calls;
     errors, 'database is locked', FD delta, RSS delta.
  3. Idle: RSS, open FDs, background DB queries while idle.
  4. Encode benchmark on a synthetic 1080p clip: 720p proxy, sm and hd summary
     moving thumbnails (NVENC when available, else libx264); temp leftovers and
     encryption-at-rest check.

Usage: python tools/bench_perf_stress.py [--items 1000] [--json out.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.auth import create_user  # noqa: E402
from app.config import Settings  # noqa: E402
from app.crypto import MAGIC, encrypt_file  # noqa: E402
from app.db import db_conn, init_db  # noqa: E402
from app.ingest import asset_path, encrypt_and_register_video  # noqa: E402
from app.main import create_app  # noqa: E402
from app.preview_hd import preview_cache_paths, wait_for_preview_jobs  # noqa: E402
from app.proxy import generate_proxy_for_media  # noqa: E402

USER, PW = "bench", "BenchPass123!"
MEDIA_EXT = {".mp4", ".jpg", ".jpeg", ".png", ".webm", ".mkv", ".mov", ".m4v"}


def rss_mb() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024, 1)
    return 0.0


def open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = min(len(ordered) - 1, max(0, int(round((p / 100) * (len(ordered) - 1)))))
    return round(ordered[k], 2)


def latency(client: TestClient, url: str, n: int = 60, headers: dict | None = None) -> dict:
    client.get(url, headers=headers)  # warm-up
    samples = []
    status = None
    for _ in range(n):
        t0 = time.perf_counter()
        r = client.get(url, headers=headers)
        samples.append((time.perf_counter() - t0) * 1000)
        status = r.status_code
    return {"status": status, "n": n, "p50_ms": pct(samples, 50), "p95_ms": pct(samples, 95),
            "p99_ms": pct(samples, 99), "mean_ms": round(statistics.fmean(samples), 2)}


def make_clip(path: Path, w: int, h: int, dur: int) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={w}x{h}:rate=30:duration={dur}",
         "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}", "-c:v", "libx264", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(path)],
        check=True, capture_output=True, timeout=600,
    )


def seed_bulk(settings: Settings, key: bytes, owner: int, count: int, clip: Path, work: Path) -> list[str]:
    """Register one real item, then clone its encrypted assets under new asset ids.

    Cloning re-encrypts so every row owns valid LFMEv2 blobs (AAD binds asset id).
    """
    first = encrypt_and_register_video(
        settings=settings, master_key=key, owner_id=owner, src_path=clip, source_name="bench_0000.mp4",
        file_size=clip.stat().st_size, sha256_hex=hashlib.sha256(clip.read_bytes()).hexdigest(),
    )
    ids = [first]
    with db_conn(settings.db_path) as con:
        base = dict(con.execute("SELECT * FROM media_items WHERE id = ?", (first,)).fetchone())
    from app.crypto import decrypt_all

    plains = {}
    for col in ("video_asset_id", "thumb_asset_id", "preview_asset_id"):
        aid = str(base[col])
        plains[col] = decrypt_all(asset_path(settings.vault_dir, aid), key, owner, aid) if aid else b""
    tmp = work / "seed.bin"
    for i in range(1, count):
        mid = uuid.uuid4().hex
        new_ids = {}
        for col, prefix in (("video_asset_id", "vid"), ("thumb_asset_id", "thb"), ("preview_asset_id", "prv")):
            if not plains[col]:
                new_ids[col] = ""
                continue
            aid = f"{prefix}_{uuid.uuid4().hex}"
            tmp.write_bytes(plains[col])
            encrypt_file(tmp, asset_path(settings.vault_dir, aid), key, owner, aid)
            new_ids[col] = aid
        with db_conn(settings.db_path) as con:
            con.execute(
                "INSERT INTO media_items (id, owner_id, title, channel, description, duration_sec, width, height,"
                " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, preview_asset_id, source_name,"
                " source_sha256, favorite, created_at, ingested_at, preview_summary)"
                " VALUES (?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?, ?)",
                (mid, owner, f"bench clip {i} {'alpha' if i % 3 == 0 else 'beta'}", "Bench",
                 base["duration_sec"], base["width"], base["height"], base["fps"], base["codec"],
                 base["mime_type"], base["plain_size"], new_ids["video_asset_id"], new_ids["thumb_asset_id"],
                 new_ids["preview_asset_id"], f"bench_{i:04d}.mp4", base["created_at"],
                 f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}", base.get("preview_summary", 1)),
            )
        ids.append(mid)
    tmp.unlink(missing_ok=True)
    return ids


def plaintext_media(root: Path) -> list[str]:
    bad = []
    for f in root.rglob("*"):
        if not f.is_file():
            continue
        head = f.read_bytes()[:12]
        media = f.suffix.lower() in MEDIA_EXT or head[4:8] == b"ftyp" or head.startswith(b"\xff\xd8\xff") \
            or head.startswith(b"\x89PNG")
        if media and not head.startswith(MAGIC):
            bad.append(str(f.relative_to(root)))
        if f.suffix == ".lfme2" and not head.startswith(MAGIC + b"\x00\x02"):
            bad.append(str(f.relative_to(root)))
    return bad


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--items", type=int, default=1000)
    ap.add_argument("--json", default="")
    ap.add_argument("--workdir", default="/tmp")
    args = ap.parse_args()
    report: dict = {"host": os.uname().nodename, "items": args.items}
    work = Path(tempfile.mkdtemp(prefix="vp-bench-", dir=args.workdir))
    try:
        key = os.urandom(32)
        settings = Settings(db_path=work / "vaultplay.db", inbox_dir=work / "inbox", vault_dir=work / "vault",
                            cookie_secure=False, enable_worker=False, poll_interval_sec=60)
        settings.inbox_dir.mkdir(parents=True, exist_ok=True)
        settings.vault_dir.mkdir(parents=True, exist_ok=True)
        init_db(settings.db_path)
        owner = create_user(settings.db_path, USER, PW, is_admin=True)

        clip = work / "seed_src.mp4"
        make_clip(clip, 1280, 720, 20)
        t0 = time.perf_counter()
        ids = seed_bulk(settings, key, owner, args.items, clip, work)
        report["seed_seconds"] = round(time.perf_counter() - t0, 2)
        clip.unlink()

        app = create_app(settings=settings, master_key=key)
        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": USER, "password": PW}).status_code == 200

            # ---- 1. latency ----
            lat = {
                "GET /api/media": latency(client, "/api/media"),
                "GET /api/media?q=alpha": latency(client, "/api/media?q=alpha"),
                "GET /api/frames": latency(client, "/api/frames"),
                "GET /api/jobs/edit": latency(client, "/api/jobs/edit"),
            }
            thumb_url = f"/api/media/{ids[0]}/thumb"
            lat["GET thumb (cold, no v)"] = latency(client, thumb_url, n=60)
            r = client.get(thumb_url)
            etag = r.headers.get("etag", "")
            lat["GET thumb (ETag 304)"] = latency(client, thumb_url, n=60, headers={"If-None-Match": etag})
            report["latency"] = lat

            # ---- 2. concurrency ----
            time.sleep(0.5)
            fd0, rss0 = open_fds(), rss_mb()
            errors: list[str] = []
            lock = threading.Lock()

            def stream_range(i: int) -> None:
                mid = ids[i % len(ids)]
                start = (i * 7919) % 50000
                r = client.get(f"/api/media/{mid}/stream?quality=original",
                               headers={"Range": f"bytes={start}-{start + 65535}"})
                if r.status_code not in (200, 206):
                    with lock:
                        errors.append(f"stream {r.status_code} {r.text[:80]}")

            def thumb_or_api(i: int) -> None:
                mid = ids[(i * 31) % len(ids)]
                url = [f"/api/media/{mid}/thumb", "/api/media", "/api/frames",
                       f"/api/media/{mid}/preview?quality=sm"][i % 4]
                r = client.get(url)
                if r.status_code != 200:
                    with lock:
                        errors.append(f"{url} {r.status_code} {r.text[:80]}")

            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=20) as pool:
                list(pool.map(stream_range, range(20 * 5)))
            stream_s = time.perf_counter() - t0
            t0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=50) as pool:
                list(pool.map(thumb_or_api, range(50 * 4)))
            mixed_s = time.perf_counter() - t0
            wait_for_preview_jobs()
            time.sleep(0.5)
            fd1, rss1 = open_fds(), rss_mb()
            report["concurrency"] = {
                "range_streams": {"parallel": 20, "requests": 100, "seconds": round(stream_s, 2)},
                "thumb_api": {"parallel": 50, "requests": 200, "seconds": round(mixed_s, 2)},
                "errors": len(errors),
                "database_locked": sum("locked" in e for e in errors),
                "error_samples": errors[:5],
                "fd_before": fd0, "fd_after": fd1, "fd_delta": fd1 - fd0,
                "rss_before_mb": rss0, "rss_after_mb": rss1, "rss_delta_mb": round(rss1 - rss0, 1),
            }

            # ---- 3. idle ----
            queries = {"n": 0}
            orig_connect = sqlite3.connect

            def counting_connect(*a, **k):
                con = orig_connect(*a, **k)
                con.set_trace_callback(lambda _sql: queries.__setitem__("n", queries["n"] + 1))
                return con

            sqlite3.connect = counting_connect  # type: ignore[assignment]
            try:
                time.sleep(1.0)
                queries["n"] = 0
                time.sleep(5.0)
                idle_queries = queries["n"]
            finally:
                sqlite3.connect = orig_connect  # type: ignore[assignment]
            report["idle"] = {"rss_mb": rss_mb(), "open_fds": open_fds(), "db_queries_in_5s": idle_queries,
                              "note": "enable_worker=False (no ingest/proxy workers), same as idle server"}

        # ---- 4. encode benchmark (1080p synthetic, 40s -> 4 summary segments) ----
        big = work / "bench1080.mp4"
        make_clip(big, 1920, 1080, 40)
        t0 = time.perf_counter()
        mid = encrypt_and_register_video(
            settings=settings, master_key=key, owner_id=owner, src_path=big, source_name=big.name,
            file_size=big.stat().st_size, sha256_hex=hashlib.sha256(big.read_bytes()).hexdigest(),
        )
        ingest_s = time.perf_counter() - t0  # includes sm summary generation
        big.unlink()
        from app.editor import resolve_video_encoder
        encoder = resolve_video_encoder(settings.ffmpeg_encoder)
        t0 = time.perf_counter()
        proxy_res = generate_proxy_for_media(settings, key, mid)
        proxy_s = time.perf_counter() - t0
        with TestClient(app) as client:
            client.post("/api/auth/login", json={"username": USER, "password": PW})
            t0 = time.perf_counter()
            served = None
            for _ in range(120):
                r = client.get(f"/api/media/{mid}/preview?quality=hd")
                served = r.headers.get("x-preview-quality")
                if served == "hd":
                    break
                time.sleep(0.1)
            hd_s = time.perf_counter() - t0
            wait_for_preview_jobs()
            sm = client.get(f"/api/media/{mid}/preview?quality=sm")
            hd = client.get(f"/api/media/{mid}/preview?quality=hd")
        with db_conn(settings.db_path) as con:
            row = con.execute("SELECT preview_asset_id, proxy_relpath FROM media_items WHERE id = ?", (mid,)).fetchone()
        hd_paths = [p for p in preview_cache_paths(settings.vault_dir, str(row["preview_asset_id"])) if p.exists()]
        tmp_left = sorted(p.name for p in settings.tmp_dir.iterdir()) if settings.tmp_dir and settings.tmp_dir.exists() else []
        bad = plaintext_media(work)
        report["encode"] = {
            "encoder_selected": encoder,
            "ingest_plus_sm_seconds": round(ingest_s, 2),
            "proxy_720p_seconds": round(proxy_s, 2), "proxy_result": proxy_res,
            "hd_first_request_to_ready_seconds": round(hd_s, 2), "hd_served": served,
            "sm_bytes": len(sm.content), "hd_bytes": len(hd.content),
            "hd_cache_files": [p.name.split("_")[0] for p in hd_paths],
            "tmp_leftovers": tmp_left,
            "plaintext_media_files": bad,
            "encrypted_only": not bad,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)
        report["workdir_removed"] = not work.exists()

    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=2, ensure_ascii=False))
    c = report.get("concurrency", {})
    ok = c.get("errors", 1) == 0 and report.get("encode", {}).get("encrypted_only", False)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
