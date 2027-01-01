"""Behavior tests for v1.8 extension registries, hardware sizing, RAM cache, and worker IPC.

Also serves as a copy-paste template when adding a new feature.
"""
from __future__ import annotations

from pathlib import Path

from app.db import db_conn, init_db
from app.hardware import choose_video_encoder, detect_hardware
from app.ram_cache import READ_CACHE
from app.registries import (
    apply_download_options_argv,
    get_library_filter_sql,
    get_overlay_spec,
    list_download_options,
    list_library_filters,
    list_overlay_types,
    normalize_registered_options,
    register_download_option,
    register_library_filter,
    register_overlay_type,
)
from app.registries.routes import ROUTE_MODULES
from app.worker.protocol import decode_msg, encode_msg


def test_library_filter_registry_builtin_and_custom():
    assert get_library_filter_sql("edited") is not None
    assert get_library_filter_sql("originals") is not None
    register_library_filter("test_custom_filter", "m.favorite = 1", description="temp")
    assert get_library_filter_sql("test_custom_filter") == "m.favorite = 1"
    assert any(f.name == "edited" for f in list_library_filters())


def test_studio_overlay_registry_builtin_and_custom():
    for kind in ("text", "subtitle", "image", "blur"):
        assert get_overlay_spec(kind) is not None
    register_overlay_type("test_badge", validate=lambda d: {"ok": True, **d})
    spec = get_overlay_spec("test_badge")
    assert spec is not None and spec.validate({"x": 1}) == {"ok": True, "x": 1}
    assert len(list_overlay_types()) >= 4


def test_download_option_registry_normalize_and_argv():
    opts = normalize_registered_options({"subtitles": True, "rate_limit": "5M"})
    assert opts["subtitles"] is True
    assert opts["rate_limit"] == "5M"
    argv = apply_download_options_argv(opts)
    assert "--write-subs" in argv
    assert "--limit-rate" in argv and "5M" in argv
    register_download_option("test_opt", default=0, normalize=int, to_argv=lambda v: ["--retries", str(v)] if v else [])
    assert any(o.name == "test_opt" for o in list_download_options())


def test_routes_registry_contains_core_routers():
    assert "app.routes_media" in ROUTE_MODULES
    assert "app.routes_downloads" in ROUTE_MODULES
    assert "app.routes_people" in ROUTE_MODULES
    assert "app.routes_events" in ROUTE_MODULES


def test_hardware_profile_and_encoder_selection():
    hw = detect_hardware()
    assert hw.cpu_cores >= 1
    assert hw.bg_worker_threads >= 1
    assert hw.io_buffer_bytes >= 65536
    assert choose_video_encoder(3.0, "libx264") == "libx264"
    # Short clips default to x264 even if NVENC exists
    assert choose_video_encoder(3.0, "auto") == "libx264"


def test_ram_cache_invalidates_on_db_commit(tmp_path: Path):
    db_path = tmp_path / "cache_test.db"
    init_db(db_path)
    READ_CACHE.put(db_path, "demo", "k1", {"v": 1})
    hit, val = READ_CACHE.get(db_path, "demo", "k1")
    assert hit and val == {"v": 1}
    # Any write commit on this DB must immediately invalidate cached entries
    with db_conn(db_path) as con:
        con.execute(
            "INSERT INTO users (username, password_hash, is_admin, is_active, created_at) "
            "VALUES ('cache_u', 'x', 0, 1, '2027-01-01T00:00:00Z')"
        )
    hit2, _ = READ_CACHE.get(db_path, "demo", "k1")
    assert not hit2


def test_worker_protocol_roundtrip():
    raw = encode_msg({"cmd": "ai_notify", "owner_id": 7})
    assert raw.endswith(b"\n")
    assert decode_msg(raw) == {"cmd": "ai_notify", "owner_id": 7}
    assert decode_msg(b"not-json") is None
