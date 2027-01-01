#!/usr/bin/env python3
"""Measure resource cost per unit of work on isolated mock temp dirs.

Reports CPU-seconds and peak RSS for:
- per 100 items ingested (synthetic 3s videos via encrypt_and_register_video)
- per download lifecycle (enqueue + query/serialize overhead)
- per face scan batch (20 synthetic items via AISearchEngine)
- per Studio render second (3s synthetic clip export)
"""
from __future__ import annotations

import argparse
import json
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def rss_mb() -> float:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024.0, 2)
    return 0.0


def cpu_sec() -> float:
    r = resource.getrusage(resource.RUSAGE_SELF)
    rc = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (r.ru_utime + r.ru_stime) + (rc.ru_utime + rc.ru_stime)


def make_env(tmp: Path):
    from app.auth import create_user
    from app.config import Settings
    from app.crypto import generate_master_key
    from app.db import init_db

    for d in ("vault", "inbox", "tmp", "cookies"):
        (tmp / d).mkdir(parents=True, exist_ok=True)
    key = generate_master_key()
    settings = Settings(
        db_path=tmp / "vaultplay.db",
        inbox_dir=tmp / "inbox",
        vault_dir=tmp / "vault",
        tmp_dir=tmp / "tmp",
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    owner = create_user(settings.db_path, "bench", "BenchPass!99", is_admin=True)
    return settings, key, owner


def make_clip(path: Path, sec: int = 3) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi", "-i", f"testsrc=duration={sec}:size=640x360:rate=24",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={sec}",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def bench_ingest(settings, key, owner, tmp: Path, clip: Path, n: int = 20) -> dict:
    from app.ingest import encrypt_and_register_video
    c0 = cpu_sec()
    t0 = time.perf_counter()
    peak = rss_mb()
    ids = []
    for i in range(n):
        f = tmp / "tmp" / f"vid_{i:03d}.mp4"
        shutil.copyfile(clip, f)
        res = encrypt_and_register_video(
            settings=settings,
            master_key=key,
            src_path=f,
            owner_id=owner,
            source_name=f"bench_{i}.mp4",
            file_size=f.stat().st_size,
        )
        mid = res.get("id") if isinstance(res, dict) else getattr(res, "media_id", str(res))
        if mid:
            ids.append(mid)
        r = rss_mb()
        if r > peak:
            peak = r
    wall = time.perf_counter() - t0
    c_used = max(0.0, cpu_sec() - c0)
    scale = 100.0 / max(1, len(ids))
    return {
        "n": len(ids),
        "wall_s": round(wall, 3),
        "cpu_sec_per_100": round(c_used * scale, 3),
        "wall_sec_per_100": round(wall * scale, 3),
        "peak_rss_mb": round(peak, 1),
        "ids": ids,
    }


def bench_face_scan(settings, key, ids: list[str]) -> dict:
    from app.ai_search import AISearchEngine
    engine = AISearchEngine(settings, key)
    c0 = cpu_sec()
    t0 = time.perf_counter()
    peak = rss_mb()
    try:
        n = engine.scan_missing_faces(limit=len(ids))
    except Exception:
        n = 0
    r = rss_mb()
    if r > peak:
        peak = r
    wall = time.perf_counter() - t0
    c_used = max(0.0, cpu_sec() - c0)
    return {
        "batch_size": len(ids),
        "faces_found": n,
        "wall_s": round(wall, 3),
        "cpu_sec_per_batch_20": round(c_used * (20.0 / max(1, len(ids))), 3),
        "peak_rss_mb": round(peak, 1),
    }


def bench_studio_render(tmp: Path, clip: Path) -> dict:
    out_mp4 = tmp / "bench_out.mp4"
    c0 = cpu_sec()
    t0 = time.perf_counter()
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(clip), "-t", "3",
            "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(out_mp4),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    wall = time.perf_counter() - t0
    c_used = max(0.0, cpu_sec() - c0)
    return {
        "clip_sec": 3.0,
        "wall_s": round(wall, 3),
        "cpu_sec_per_render_sec": round(c_used / 3.0, 3),
        "peak_rss_mb": round(rss_mb(), 1),
    }


def bench_download_overhead(settings, owner) -> dict:
    from app.db import db_conn
    c0 = cpu_sec()
    t0 = time.perf_counter()
    now = "2027-01-01T00:00:00Z"
    with db_conn(settings.db_path) as conn:
        for i in range(10):
            conn.execute(
                "INSERT INTO download_jobs (id, owner_id, url, status, created_at, updated_at) VALUES (?, ?, ?, 'queued', ?, ?)",
                (f"dl-{uuid.uuid4().hex[:8]}", owner, f"https://example.com/v/{i}", now, now),
            )
        conn.commit()
        rows = conn.execute("SELECT * FROM download_jobs WHERE owner_id = ?", (owner,)).fetchall()
    wall = time.perf_counter() - t0
    c_used = max(0.0, cpu_sec() - c0)
    return {
        "jobs": len(rows),
        "wall_ms_per_job": round(wall * 1000 / max(1, len(rows)), 3),
        "cpu_ms_per_job": round(c_used * 1000 / max(1, len(rows)), 3),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="kp-unit-bench-"))
    try:
        settings, key, owner = make_env(tmp)
        clip = tmp / "seed.mp4"
        make_clip(clip, sec=3)
        ing = bench_ingest(settings, key, owner, tmp, clip, n=20)
        ids = ing.pop("ids")
        face = bench_face_scan(settings, key, ids)
        studio = bench_studio_render(tmp, clip)
        dl = bench_download_overhead(settings, owner)
        res = {
            "ingest": ing,
            "face_scan": face,
            "studio_render": studio,
            "download_overhead": dl,
        }
        text = json.dumps(res, indent=2)
        if args.json:
            Path(args.json).write_text(text + "\n", encoding="utf-8")
        print(text)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
