"""KeepPlay v1.5.0 UI Kit static audit, adaptive RAM cache, staging safety, codec & modularization tests."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app import __version__
from app.routes_system import PATCH_NOTES

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"


def test_v150_version_and_unique_patch_notes(vp_env):
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.5.0"
    assert __version__ == "1.5.0"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == "1.5.0"
    assert "1.4.0" in versions
    assert len(versions) == len(set(versions)), "Patch note versions must be unique"
    h = vp_env["client"].get("/healthz").json()
    assert h == {"ok": True, "version": "1.5.0"}


def test_v150_ui_kit_single_source_of_truth_and_zero_legacy_buttons():
    # Standalone UI Kit files exist and obsolete files are removed
    for name in ("tokens.css", "components.css", "ui-kit.js", "README.md"):
        assert (STATIC / "ui-kit" / name).is_file(), f"Missing ui-kit/{name}"
    assert not (STATIC / "kp-components.css").exists(), "Obsolete kp-components.css must be removed"
    assert not (STATIC / "ui-shared.js").exists(), "Obsolete ui-shared.js must be folded into ui-kit.js"

    # index.html loads ui-kit assets cleanly
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "/static/ui-kit/tokens.css" in html
    assert "/static/ui-kit/components.css" in html
    assert "/static/ui-kit/ui-kit.js" in html
    assert "kp-components.css" not in html
    assert ">v1.5.0<" in html

    # Zero legacy bespoke button classes in HTML, CSS, or first-party JS
    legacy_re = re.compile(
        r"(?<![a-zA-Z0-9_-])(btn-accent|btn-ghost|btn-danger-ghost|pill-btn|icon-btn|ql-ico|kp-btn(?:-primary|-danger|-ghost|-sm|-xs)?)(?![a-zA-Z0-9_-])"
    )
    audit_files = [
        STATIC / "index.html",
        STATIC / "styles.css",
        STATIC / "studio.css",
        STATIC / "editor.css",
        STATIC / "app.js",
        STATIC / "quicklook.js",
        STATIC / "jobs.js",
        STATIC / "people.js",
        STATIC / "downloads.js",
        STATIC / "taskbar.js",
        STATIC / "admin.js",
    ]
    for path in audit_files:
        text = path.read_text(encoding="utf-8")
        hits = legacy_re.findall(text)
        assert not hits, f"Legacy button classes still present in {path.name}: {hits[:8]}"

    # Performance invariant: never animate backdrop-filter blur radius
    for css_path in (STATIC / "ui-kit" / "components.css", STATIC / "styles.css", STATIC / "studio.css"):
        css_text = css_path.read_text(encoding="utf-8")
        assert not re.search(r"transition\s*:[^;]*backdrop-filter", css_text), (
            f"{css_path.name} must never animate backdrop-filter"
        )


def test_v150_media_cache_adaptive_ram_ceiling():
    src = (STATIC / "media_cache.js").read_text(encoding="utf-8")
    assert "512 * 1024 * 1024" in src
    assert "256 * 1024 * 1024" in src
    assert "computeBudgetBytes" in src
    assert "navigator.deviceMemory" in src


def test_v150_staging_releases_ram_reservation_on_mkdtemp_failure(monkeypatch, tmp_path):
    from app import staging

    before = staging.reserved_work_ram_bytes()
    monkeypatch.setattr(staging, "choose_staging_base", lambda fb, need, current_ram_bytes=0: (tmp_path, True))

    def boom(*args, **kwargs):
        raise OSError("simulated mkdtemp failure")

    monkeypatch.setattr(staging.tempfile, "mkdtemp", boom)
    with pytest.raises(OSError, match="simulated mkdtemp failure"):
        staging.prepare_staging_workdir(tmp_path, 4 * 1024 * 1024, "kp_fail_")

    assert staging.reserved_work_ram_bytes() == before


def test_v150_h264_yuv420p_hw_friendly_codec_preserved():
    proxy_src = (ROOT / "app" / "proxy.py").read_text(encoding="utf-8")
    editor_src = (ROOT / "app" / "editor_ffmpeg.py").read_text(encoding="utf-8")
    assert "yuv420p" in proxy_src
    assert "libx264" in proxy_src
    assert "yuv420p" in editor_src
    ui_kit_js = (STATIC / "ui-kit" / "ui-kit.js").read_text(encoding="utf-8")
    assert "probeVideoHwDecode" in ui_kit_js
    assert "mediaCapabilities" in ui_kit_js


def test_v150_backend_modularization_preserves_public_symbols():
    from app import downloader, downloader_engine, editor, editor_ffmpeg, routes_media, routes_media_helpers, studio_render, studio_render_filters, studio_render_overlays

    assert downloader.build_ytdlp_command is downloader_engine.build_ytdlp_command
    assert downloader.validate_download_url is downloader_engine.validate_download_url
    assert editor.validate_edit_params is editor_ffmpeg.validate_edit_params
    assert editor._build_ffmpeg_command is editor_ffmpeg._build_ffmpeg_command
    assert routes_media._parse_range is routes_media_helpers._parse_range
    assert routes_media._serialize_media is routes_media_helpers._serialize_media
    assert studio_render.resolve_canvas is studio_render_filters.resolve_canvas
    assert studio_render.render_subtitle_png is studio_render_overlays.render_subtitle_png


# ===== v1.5.0: event-driven AI/face auto-drain backfill =====
import io
import threading
import time

from PIL import Image

from app import ai_search
from app.db import db_conn


class _NoFaceBackend:
    """Detects no faces, so scanned photos never get a media_faces row."""

    def __init__(self):
        self.calls = 0

    def detect_and_embed(self, _im, *, min_score=0.7):
        self.calls += 1
        return []

    def unload(self):
        pass


class _EmptyOcrBackend:
    def detect_boxes(self, _im):
        return []

    def recognize_boxes(self, _im, _boxes):
        return []

    def unload(self):
        pass


def _login(client):
    r = client.post("/api/auth/login", json={"username": "kayjaycee", "password": "VaultPass123!"})
    assert r.status_code == 200, r.text
    return r.json()["csrf_token"]


def _upload_photos(vp_env, tmp_path, count):
    client = vp_env["client"]
    csrf = _login(client)
    ids = []
    for i in range(count):
        buf = io.BytesIO()
        Image.new("RGB", (320, 240), (20 + i * 7, 80, 160)).save(buf, "JPEG")
        r = client.post(
            "/api/media/upload",
            files={"file": (f"p{i}.jpg", buf.getvalue(), "image/jpeg")},
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code in (200, 201), r.text
        body = r.json()
        ids.append((body.get("item") or body.get("media") or body)["id"])
    return csrf, ids


def _ocr_rows(db_path):
    with db_conn(db_path) as con:
        return int(con.execute("SELECT COUNT(*) AS c FROM media_ocr").fetchone()["c"])


def _wait_until(pred, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return pred()


def test_v150_auto_drain_multi_batch_stops_with_unprocessable_faces(vp_env, tmp_path, monkeypatch):
    _, ids = _upload_photos(vp_env, tmp_path, 23)
    assert len(set(ids)) == 23
    engine = vp_env["app"].state.ai_engine
    face = _NoFaceBackend()
    engine.set_face_backend(face)
    engine.set_ocr_backend(_EmptyOcrBackend())
    monkeypatch.setattr(ai_search, "DRAIN_PAUSE_SEC", 0.02)
    db_path = vp_env["settings"].db_path

    engine.notify_owner(vp_env["user_id"])
    engine.start()
    try:
        assert _wait_until(lambda: _ocr_rows(db_path) == 23 and face.calls >= 23)
        # Give the loop time to run extra batches; no-face photos must not be rescanned forever.
        time.sleep(0.6)
        calls_after = face.calls
        time.sleep(0.6)
        assert face.calls == calls_after, "drain kept rescanning items with no faces"
        assert face.calls == 23
        with engine._lock:
            assert not engine._pending_owners
    finally:
        engine.stop()


def test_v150_auto_drain_stops_when_engines_unavailable(vp_env, tmp_path, monkeypatch):
    _upload_photos(vp_env, tmp_path, 12)
    engine = vp_env["app"].state.ai_engine

    class _NoOcr(_EmptyOcrBackend):
        available = False

    class _NoFace(_NoFaceBackend):
        unavailable_reason = "모델 없음"

    engine.set_ocr_backend(_NoOcr())
    engine.set_face_backend(_NoFace())
    res = engine.scan_missing_for_owner(vp_env["user_id"], max_items=10)
    assert res["attempted"] == 0

    monkeypatch.setattr(ai_search, "DRAIN_PAUSE_SEC", 0.02)
    engine.notify_owner(vp_env["user_id"])
    engine.start()
    try:
        time.sleep(0.4)
        with engine._lock:
            assert not engine._pending_owners
    finally:
        engine.stop()


def test_v150_unlock_set_master_key_queues_all_existing_owners(vp_env):
    engine = vp_env["app"].state.ai_engine
    key = engine.master_key
    with engine._lock:
        engine._pending_owners.clear()
    engine.set_master_key(key)
    with engine._lock:
        assert vp_env["user_id"] in engine._pending_owners


def test_v150_ai_settings_save_notifies_owner(vp_env):
    client = vp_env["client"]
    csrf = _login(client)
    engine = vp_env["app"].state.ai_engine
    with engine._lock:
        engine._pending_owners.clear()
    r = client.put("/api/ai/settings", json={"ocr_mode": "smart"}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text
    with engine._lock:
        assert vp_env["user_id"] in engine._pending_owners


def test_v150_upload_notifies_ai_drain(vp_env, tmp_path):
    engine = vp_env["app"].state.ai_engine
    with engine._lock:
        engine._pending_owners.clear()
    _upload_photos(vp_env, tmp_path, 1)
    with engine._lock:
        assert vp_env["user_id"] in engine._pending_owners


# ===== v1.5.0: People merge suggestion larger faces + side-by-side compare =====
def test_v150_people_merge_compare_dialog_markup():
    js = (STATIC / "people.js").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert "openCompareDialog" in js
    assert "같은 사람 (병합)" in js
    assert "다른 사람" in js
    assert "api.getPersonDetail(personId)" in js
    assert ".kp-compare-dialog" in css
    assert "width: 112px; height: 112px;" in css
    # Stored face crops are 192x192; the large portrait must not upscale past that.
    assert "width: 192px; height: 192px;" in css
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'prevView === "people" && nextView !== "people"' in app_js
    notes = " ".join(PATCH_NOTES[0]["items"])
    assert "기존·신규 누락 항목 이벤트 기반 자동 AI·인물 스캔 이어달리기" in notes
