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
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.7.2.1"
    assert __version__ == "1.7.2.1"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == "1.7.2.1"
    assert "1.4.0" in versions
    assert len(versions) == len(set(versions)), "Patch note versions must be unique"
    h = vp_env["client"].get("/healthz").json()
    assert h == {"ok": True, "version": "1.7.2.1"}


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
    assert ">v1.7.2.1<" in html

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
    # Desktop real-estate rule: the compare dialog fills ~88% of the viewport with 240px portraits.
    assert "width: min(88vw, 1520px);" in css
    assert "width: 240px; height: 240px;" in css
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'prevView === "people" && nextView !== "people"' in app_js
    notes = " ".join(next(p for p in PATCH_NOTES if p["version"] == "1.5.0")["items"])
    assert "기존·신규 누락 항목 이벤트 기반 자동 AI·인물 스캔 이어달리기" in notes


# ===== v1.5.0 review fixes: M1 QuickView idle fade, L1 stale OCR/face writes =====
from app.face_engine import DetectedFace
from app.ingest import asset_path
from app.smart_ocr import SmartOcrResult


def _face_crop_files(vault_dir):
    return sorted(p for p in Path(vault_dir).rglob("fc_*") if p.is_file())


def _change_media_midflight(db_path, media_id, change):
    with db_conn(db_path) as con:
        if change == "overwrite":
            con.execute("UPDATE media_items SET video_asset_id = ? WHERE id = ?", ("asset_after_overwrite", media_id))
        else:
            con.execute("UPDATE media_items SET deleted_at = ? WHERE id = ?", ("2026-12-28T00:00:00Z", media_id))


class _OneFaceBackend:
    """Returns one face; optionally simulates an overwrite/trash while detection runs."""

    def __init__(self, db_path=None, media_id=None, change=None):
        self.db_path, self.media_id, self.change = db_path, media_id, change

    def detect_and_embed(self, _im, *, min_score=0.7):
        if self.change:
            _change_media_midflight(self.db_path, self.media_id, self.change)
        import numpy as np
        emb = np.zeros(4, dtype="float32")
        emb[0] = 1.0
        return [DetectedFace(bbox_x=0.3, bbox_y=0.2, bbox_w=0.4, bbox_h=0.5, score=0.95, embedding=emb)]

    def unload(self):
        pass


def _count(db_path, sql, args=()):
    with db_conn(db_path) as con:
        return int(con.execute(sql, args).fetchone()[0])


def test_v150_l1_fresh_face_scan_still_stores_faces(vp_env, tmp_path):
    _, ids = _upload_photos(vp_env, tmp_path, 1)
    engine = vp_env["app"].state.ai_engine
    engine.set_face_backend(_OneFaceBackend())
    faces = engine.run_faces_for_media(vp_env["user_id"], ids[0], auto_cluster=False)
    assert len(faces) == 1
    assert _count(vp_env["settings"].db_path, "SELECT COUNT(*) FROM media_faces WHERE media_id = ?", (ids[0],)) == 1
    assert len(_face_crop_files(vp_env["settings"].vault_dir)) == 1


@pytest.mark.parametrize("change", ["overwrite", "trash"])
def test_v150_l1_stale_face_write_discarded_after_overwrite_or_trash(vp_env, tmp_path, change):
    _, ids = _upload_photos(vp_env, tmp_path, 1)
    db_path = vp_env["settings"].db_path
    engine = vp_env["app"].state.ai_engine
    engine.set_face_backend(_OneFaceBackend(db_path, ids[0], change))
    faces = engine.run_faces_for_media(vp_env["user_id"], ids[0], auto_cluster=False)
    assert faces == []
    assert _count(db_path, "SELECT COUNT(*) FROM media_faces WHERE media_id = ?", (ids[0],)) == 0
    assert _face_crop_files(vp_env["settings"].vault_dir) == [], "stale encrypted face crops must be deleted"


def _patch_ocr(monkeypatch, db_path, media_id, change):
    def fake_ocr(_img, _backend, **_kw):
        if change:
            _change_media_midflight(db_path, media_id, change)
        return SmartOcrResult(text="이전 원본의 비밀 글자", box_count=1, status="done")
    monkeypatch.setattr(ai_search, "run_smart_ocr_on_image_bytes", fake_ocr)


def test_v150_l1_fresh_ocr_still_stored(vp_env, tmp_path, monkeypatch):
    _, ids = _upload_photos(vp_env, tmp_path, 1)
    db_path = vp_env["settings"].db_path
    engine = vp_env["app"].state.ai_engine
    engine.set_ocr_backend(_EmptyOcrBackend())
    _patch_ocr(monkeypatch, db_path, ids[0], None)
    res = engine.run_ocr_for_media(vp_env["user_id"], ids[0], force=True)
    assert res["status"] == "done"
    assert _count(db_path, "SELECT COUNT(*) FROM media_ocr WHERE media_id = ?", (ids[0],)) == 1


@pytest.mark.parametrize("change", ["overwrite", "trash"])
def test_v150_l1_stale_ocr_write_discarded_after_overwrite_or_trash(vp_env, tmp_path, monkeypatch, change):
    _, ids = _upload_photos(vp_env, tmp_path, 1)
    db_path = vp_env["settings"].db_path
    engine = vp_env["app"].state.ai_engine
    engine.set_ocr_backend(_EmptyOcrBackend())
    _patch_ocr(monkeypatch, db_path, ids[0], change)
    res = engine.run_ocr_for_media(vp_env["user_id"], ids[0], force=True)
    assert res["status"] == "stale" and res["text"] == ""
    assert _count(db_path, "SELECT COUNT(*) FROM media_ocr WHERE media_id = ?", (ids[0],)) == 0
    assert _count(db_path, "SELECT COUNT(*) FROM media_ocr_fts WHERE media_id = ?", (ids[0],)) == 0


def test_v150_i3_no_duplicate_uk_button_class():
    for path in STATIC.rglob("*"):
        if path.is_file() and path.suffix in (".js", ".html", ".css"):
            assert "uk-uk-btn" not in path.read_text(encoding="utf-8"), path


def test_v150_m1_quickview_idle_hide_fades_controls_in_place(tmp_path):
    """Computed opacity: idle hides all QuickView bars (0); bottom reveal shows only the bottom bar (1)."""
    import socket
    import threading

    import uvicorn
    from playwright.sync_api import sync_playwright

    from app.auth import create_user
    from app.config import Settings
    from app.crypto import generate_master_key
    from app.db import init_db
    from app.main import create_app
    from tests.test_v140_workflow_ux import _make_video

    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    app = create_app(settings=settings, master_key=generate_master_key())
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    try:
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        video = _make_video(tmp_path / "idle.mp4", duration=3.0, fps=24, gop=24)
        with sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=str(chrome) if chrome.exists() else None)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(f"http://127.0.0.1:{port}", wait_until="domcontentloaded")
            page.fill("#loginUsername", "kayjaycee")
            page.fill("#loginPassword", "VaultPass123!")
            page.click("#loginForm button[type='submit']")
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)
            page.set_input_files("#uploadFileInput", str(video))
            page.wait_for_selector("#mediaGrid .media-card", timeout=20000)
            page.locator("#mediaGrid .media-card").first.click()
            page.wait_for_selector("#qlVideoStage:not([hidden])", timeout=10000)
            # Let playback start first: the play event calls setIdleAutoFade(), which clears ql-idle-hide.
            page.evaluate("() => { const v = document.getElementById('qlVideoEl'); v.muted = true; return v.play().catch(() => {}); }")
            page.wait_for_function("() => !document.getElementById('qlVideoEl').paused", timeout=10000)
            page.wait_for_timeout(300)

            def opacities(reveal=None):
                # Transitions take 0.35s; wait for them to settle before reading.
                # The playback idle timer (2s) may clear reveal classes meanwhile; re-assert the state under test,
                # then read the settled opacity with transitions disabled so a re-assert never catches a mid-fade.
                page.wait_for_timeout(600)
                page.evaluate("""(reveal) => {
                    const st = document.getElementById('qlVideoStage');
                    st.classList.add('ql-idle-hide');
                    st.classList.toggle('ql-bottom-reveal', reveal === 'bottom');
                    st.classList.toggle('ql-top-reveal', reveal === 'top');
                    document.querySelectorAll('.ql-auto-fade').forEach((el) => { el.style.transition = 'none'; });
                }""", reveal)
                return page.evaluate("""() => {
                    const o = (sel) => getComputedStyle(document.querySelector(sel)).opacity;
                    const stage = document.getElementById('qlVideoStage');
                    return {
                        bottom: o('.ql-bottom-center.ql-auto-fade'),
                        topLeft: o('.ql-top-left.ql-auto-fade'),
                        topRight: o('.ql-top-right.ql-auto-fade'),
                        transform: getComputedStyle(document.querySelector('.ql-bottom-center.ql-auto-fade')).transform,
                        idle: stage.classList.contains('ql-idle-hide'),
                    };
                }""")

            page.evaluate("""() => {
                const st = document.getElementById('qlVideoStage');
                st.classList.add('ql-idle-hide');
                st.classList.remove('ql-bottom-reveal', 'ql-top-reveal');
            }""")
            idle = opacities()
            assert idle["bottom"] == "0" and idle["topLeft"] == "0" and idle["topRight"] == "0", idle

            page.evaluate("() => document.getElementById('qlVideoStage').classList.add('ql-bottom-reveal')")
            bottom = opacities("bottom")
            assert bottom["bottom"] == "1", bottom
            assert bottom["topLeft"] == "0" and bottom["topRight"] == "0", bottom
            assert bottom["transform"] == idle["transform"], "controls must fade in place, never slide"

            page.evaluate("""() => {
                const st = document.getElementById('qlVideoStage');
                st.classList.remove('ql-bottom-reveal');
                st.classList.add('ql-top-reveal');
            }""")
            top = opacities("top")
            assert top["topLeft"] == "1" and top["topRight"] == "1", top
            assert top["bottom"] == "0", top

            browser.close()
    finally:
        server.should_exit = True
