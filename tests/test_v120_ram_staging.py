"""Smart RAM staging selection, fallback, and cleanup."""

from __future__ import annotations

from pathlib import Path

from app import ram_staging
from app.ram_staging import (
    make_download_staging_dir,
    ram_headroom_ok,
    select_studio_root,
)


class _Usage:
    def __init__(self, total: int, free: int):
        self.total = total
        self.free = free
        self.used = total - free


def test_ram_staging_selects_shm_when_healthy(vp_env, monkeypatch):
    cfg = vp_env["settings"]
    monkeypatch.delenv("STUDIO_WARMUP_DIR", raising=False)
    monkeypatch.setattr(ram_staging, "shm_is_usable", lambda: True)
    monkeypatch.setattr(ram_staging, "ram_headroom_ok", lambda need_bytes=0: True)
    root = select_studio_root(cfg)
    assert str(root).startswith("/dev/shm/keepplay-ram-")
    assert root.name == "studio"
    staged = make_download_staging_dir(cfg)
    try:
        assert str(staged).startswith("/dev/shm/keepplay-ram-")
        assert (staged.stat().st_mode & 0o777) == 0o700
    finally:
        import shutil
        shutil.rmtree(staged, ignore_errors=True)
        ram_staging.cleanup_own_ram_root()


def test_ram_staging_falls_back_to_disk_when_memory_low(vp_env, monkeypatch):
    cfg = vp_env["settings"]
    monkeypatch.delenv("STUDIO_WARMUP_DIR", raising=False)
    monkeypatch.setattr(ram_staging, "ram_headroom_ok", lambda need_bytes=0: False)
    root = select_studio_root(cfg)
    assert root == cfg.tmp_dir / "studio-warmup"
    staged = make_download_staging_dir(cfg)
    try:
        assert str(staged).startswith(str(cfg.tmp_dir))
        assert not str(staged).startswith("/dev/shm/")
        assert (staged.stat().st_mode & 0o777) == 0o700
    finally:
        import shutil
        shutil.rmtree(staged, ignore_errors=True)


def test_ram_staging_falls_back_when_shm_unavailable(vp_env, monkeypatch):
    cfg = vp_env["settings"]
    monkeypatch.delenv("STUDIO_WARMUP_DIR", raising=False)
    monkeypatch.setattr(ram_staging, "shm_is_usable", lambda: False)
    assert ram_headroom_ok() is False
    assert select_studio_root(cfg) == cfg.tmp_dir / "studio-warmup"
    staged = make_download_staging_dir(cfg)
    try:
        assert str(staged).startswith(str(cfg.tmp_dir))
    finally:
        import shutil
        shutil.rmtree(staged, ignore_errors=True)


def test_ram_staging_cleanup_removes_job_and_root(vp_env, monkeypatch):
    cfg = vp_env["settings"]
    monkeypatch.setattr(ram_staging, "ram_headroom_ok", lambda need_bytes=0: True)
    staged = make_download_staging_dir(cfg)
    root = ram_staging.ram_root()
    assert staged.exists()
    import shutil
    shutil.rmtree(staged, ignore_errors=True)
    assert not staged.exists()
    root.mkdir(parents=True, exist_ok=True)
    (root / "leftover.bin").write_bytes(b"x")
    ram_staging.cleanup_own_ram_root()
    assert not root.exists()


def test_mem_headroom_scales_on_small_hosts():
    assert ram_staging.mem_headroom_bytes(128 * 1024**3) == 16 * 1024**3
    small = ram_staging.mem_headroom_bytes(16 * 1024**3)
    assert small == int(16 * 1024**3 * 0.20)
    tiny = ram_staging.mem_headroom_bytes(1 * 1024**3)
    assert tiny == 512 * 1024**2
