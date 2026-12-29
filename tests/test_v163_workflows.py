"""v1.6.3: End-to-end Playwright workflow tests W1-W8 (Kaycee 반자율주행 모드).

Each workflow verifies result == intent (ffprobe resolution/orientation/duration/audio,
frame content, SHA-256 original preservation, DB integrity, 0 console/page errors) and
records step count (clicks + key presses) and elapsed time in a summary table.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest

# Step counts and timings of the latest run, printed as a table at the end of the session.
WORKFLOW_ROWS: list[dict] = []

from app.auth import create_user
from app.crypto import decrypt_all
from app.db import db_conn
from app.ingest import asset_path
from test_v161_d_behavior_extra import _Server, _launch, _make_normal_video
from test_v161_d_features import _make_high_bitrate_video

WF_REPORT: list[dict] = []


class StepCounter:
    def __init__(self, page):
        self.page = page
        self.steps = 0

    def click(self, selector: str, *, timeout: int = 8000, force: bool = False) -> None:
        self.page.locator(selector).first.click(timeout=timeout, force=force)
        self.steps += 1

    def fill(self, selector: str, value: str) -> None:
        self.page.locator(selector).first.fill(value)
        self.steps += max(1, len(value))

    def press(self, key: str) -> None:
        self.page.keyboard.press(key)
        self.steps += 1


def _ffprobe(path: Path) -> dict:
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height,codec_name:format=duration,size",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, check=True, timeout=20,
    )
    data = json.loads(r.stdout)
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = data.get("format") or {}
    return {
        "width": int(v.get("width") or 0),
        "height": int(v.get("height") or 0),
        "duration": float(fmt.get("duration") or 0.0),
        "has_audio": a is not None,
        "size": int(fmt.get("size") or path.stat().st_size),
    }


def _decrypt_media(srv, owner_id: int, media_id: str, out: Path) -> Path:
    with db_conn(srv.app.state.settings.db_path) as con:
        row = con.execute("SELECT video_asset_id FROM media_items WHERE id = ?", (media_id,)).fetchone()
    assert row is not None, f"media {media_id} not in DB"
    aid = row["video_asset_id"]
    enc = asset_path(srv.app.state.settings.vault_dir, aid)
    out.write_bytes(decrypt_all(enc, srv.app.state.master_key, owner_id, aid))
    return out


def _asset_sha256(srv, media_id: str) -> str:
    with db_conn(srv.app.state.settings.db_path) as con:
        row = con.execute("SELECT video_asset_id FROM media_items WHERE id = ?", (media_id,)).fetchone()
    enc = asset_path(srv.app.state.settings.vault_dir, row["video_asset_id"])
    return hashlib.sha256(enc.read_bytes()).hexdigest()


def _make_color_video(path: Path, color: str, dur: float = 2.0, size: str = "640x360", freq: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s={size}:r=24:d={dur}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def _make_portrait(path: Path, color: str = "blue", dur: float = 2.0, freq: int = 440) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"testsrc2=size=360x640:rate=24:duration={dur}",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
        ],
        check=True,
    )


def _make_photo(path: Path, pattern: str = "testsrc2", size: str = "640x480") -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"{pattern}=size={size}:rate=1:duration=1", "-frames:v", "1", str(path)],
        check=True,
    )


def _make_audio(path: Path, dur: float = 6.0, freq: int = 523) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}", "-c:a", "libmp3lame", "-b:a", "128k", str(path)],
        check=True,
    )


def _login(page, sc: StepCounter, username: str = "tester", password: str = "Password123!") -> None:
    page.wait_for_selector("#loginUsername", state="visible", timeout=10000)
    sc.fill("#loginUsername", username)
    sc.fill("#loginPassword", password)
    sc.click('[data-testid="login-submit"]')
    page.wait_for_selector("#appShell", state="visible", timeout=10000)


def _attach_error_guards(page) -> tuple[list[str], list[str]]:
    errs: list[str] = []
    f5xx: list[str] = []
    def on_console(m):
        if m.type == "error" and "401" not in m.text:
            errs.append(f"console: {m.text}")
    page.on("console", on_console)
    page.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
    page.on("response", lambda r: f5xx.append(f"{r.status} {r.url}") if r.status >= 500 else None)
    return errs, f5xx


def _record(name: str, passed: bool, steps: int, elapsed: float, detail: str) -> None:
    WF_REPORT.append({"wf": name, "passed": passed, "steps": steps, "sec": round(elapsed, 2), "detail": detail})
    WORKFLOW_ROWS.append(WF_REPORT[-1])
    print(f"\n[WORKFLOW {name}] pass={passed} steps={steps} time={elapsed:.2f}s | {detail}")


def _frame_rgb(path: Path, t: float, out: Path):
    """Decode one frame at time t and return it as a PIL RGB image."""
    from PIL import Image
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1", str(out)],
        check=True,
    )
    return Image.open(out).convert("RGB")


def _patch_mean(img, fx: float, fy: float, r: float = 0.06) -> tuple[float, float, float]:
    """Mean RGB of a small patch centered at fractional position (fx, fy)."""
    w, h = img.size
    cx, cy = int(fx * w), int(fy * h)
    dx, dy = max(2, int(r * w)), max(2, int(r * h))
    px = list(img.crop((max(0, cx - dx), max(0, cy - dy), min(w, cx + dx), min(h, cy + dy))).getdata())
    n = max(1, len(px))
    return tuple(sum(p[i] for p in px) / n for i in range(3))


def _dominant(rgb: tuple[float, float, float]) -> str:
    r, g, b = rgb
    if r > 120 and g < 90 and b < 90:
        return "red"
    if g > 80 and r < 90 and b < 90:
        return "green"
    if b > 120 and r < 90 and g < 90:
        return "blue"
    return f"other{tuple(round(v) for v in rgb)}"


def _audio_peak_hz(path: Path, start: float, dur: float) -> float:
    """Strongest audio frequency (Hz) in [start, start+dur]."""
    import numpy as np
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(path),
         "-vn", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
        capture_output=True, check=True,
    ).stdout
    x = np.frombuffer(raw, dtype=np.float32)
    if len(x) < 64:
        return 0.0
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    freqs = np.fft.rfftfreq(len(x), 1 / 8000)
    return float(freqs[int(spec.argmax())])


def _audio_band_ratio(path: Path, start: float, dur: float, hz: float, tol: float = 15.0) -> float:
    """Share of spectral energy within +-tol Hz of hz (0..1)."""
    import numpy as np
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(path),
         "-vn", "-ac", "1", "-ar", "8000", "-f", "f32le", "-"],
        capture_output=True, check=True,
    ).stdout
    x = np.frombuffer(raw, dtype=np.float32)
    if len(x) < 64:
        return 0.0
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x)))) ** 2
    freqs = np.fft.rfftfreq(len(x), 1 / 8000)
    band = spec[(freqs >= hz - tol) & (freqs <= hz + tol)].sum()
    total = spec[freqs >= 50].sum()
    return float(band / total) if total > 0 else 0.0


def _studio_export_snapshot(srv) -> dict:
    with db_conn(srv.app.state.settings.db_path) as con:
        row = con.execute(
            "SELECT project_snapshot_json FROM studio_jobs WHERE status = 'done' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert row is not None, "no finished studio export job"
    return json.loads(row["project_snapshot_json"] or "{}")


def _photo_edit_reference(srv, page, media_id: str, out: Path) -> Path:
    """Server render of rotate 90 + centred 1:1 crop with NO blur, used as a sharpness baseline."""
    csrf = page.evaluate("fetch('/api/auth/me').then(r=>r.json()).then(j=>j.csrf_token)")
    r = page.request.post(
        srv.base + f"/api/media/{media_id}/edit-photo",
        headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
        data=json.dumps({"rotate": 90, "crop": {"x": 0.0, "y": 0.125, "w": 1.0, "h": 0.75}, "save_mode": "copy"}),
    )
    assert r.ok, f"reference photo edit failed: {r.status} {r.text()}"
    ref_id = r.json().get("id") or (r.json().get("item") or {}).get("id")
    with db_conn(srv.app.state.settings.db_path) as con:
        owner = con.execute("SELECT owner_id FROM media_items WHERE id = ?", (ref_id,)).fetchone()["owner_id"]
    return _decrypt_media(srv, owner, ref_id, out)


def _select_card(page, sc: StepCounter, grid: str, media_id: str) -> None:
    """Select a card with one normal click and verify the selection.

    Temporary toasts can cover a card. Playwright waits until the card receives
    pointer events; a forced click would hit the toast and select nothing.
    """
    card_sel = f'{grid} [data-media-id="{media_id}"]'
    card = page.locator(card_sel)
    card.wait_for(state="visible", timeout=8000)
    card.hover()
    sc.click(card_sel + " .card-select-btn")
    page.wait_for_function(
        """sel => {
            const c = document.querySelector(sel);
            const bar = document.getElementById('bulkBar');
            return !!c && c.classList.contains('selected') && !!bar && !bar.hidden;
        }""",
        arg=card_sel,
        timeout=8000,
    )


def _click_and_wait_response(page, sc: StepCounter, selector: str, method: str, suffix: str, *, count: int = 1) -> None:
    """Perform one click and wait until the matching server responses finish."""
    completed = []

    def matches(req):
        path = req.url.split("?", 1)[0]
        return req.method == method and path.endswith(suffix)

    def on_finished(req):
        if matches(req):
            completed.append(req)

    page.on("requestfinished", on_finished)
    try:
        with page.expect_response(lambda r: matches(r.request), timeout=8000) as info:
            sc.click(selector)
        assert info.value.ok, f"{method} {suffix}: HTTP {info.value.status}"
        if count == 1:
            info.value.finished()
        else:
            deadline = time.monotonic() + 8
            while len(completed) < count and time.monotonic() < deadline:
                # Process pending browser events without asserting on elapsed time.
                page.wait_for_timeout(20)
            assert len(completed) >= count, f"{method} {suffix}: got {len(completed)} of {count} responses"
        for req in completed:
            response = req.response()
            assert response is not None and response.ok
    finally:
        page.remove_listener("requestfinished", on_finished)


# ── W1: 업로드 → 검색 → 보기 → 즐겨찾기 → 컬렉션 ─────────────────────────────
def test_w1_upload_search_view_favorite_collection(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        v1 = tmp_path / "w1_unique_clip.mp4"
        _make_normal_video(v1, dur=2.0)
        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)

        # Upload via UI hidden file input
        page.locator("#uploadFileInput").set_input_files(str(v1))
        sc.steps += 1
        page.wait_for_selector('#mediaGrid [data-testid="media-card"]', state="visible", timeout=15000)

        # Search
        sc.fill("#searchInput", "w1_unique_clip")
        page.wait_for_timeout(500)
        page.wait_for_function(
            "() => Array.from(document.querySelectorAll('#mediaGrid [data-testid=media-card]')).filter(c => c.offsetParent !== null).length === 1",
            timeout=8000,
        )
        cards = page.locator('#mediaGrid [data-testid="media-card"]:visible')
        assert cards.count() == 1, f"expected 1 search result, got {cards.count()}"
        mid = cards.first.get_attribute("data-media-id")
        assert mid

        # Open viewer & toggle favorite
        sc.click(f'#mediaGrid [data-media-id="{mid}"]')
        page.wait_for_selector('[data-testid="ql-video-fav"]', state="visible", timeout=8000)
        sc.click('[data-testid="ql-video-fav"]')
        page.wait_for_timeout(300)
        with db_conn(srv.app.state.settings.db_path) as con:
            fav = con.execute("SELECT favorite FROM media_items WHERE id = ?", (mid,)).fetchone()["favorite"]
        assert fav == 1, "favorite did not persist"
        # v1.6.4: add to a new collection from the viewer.
        sc.click('[data-testid="ql-video-collection"]')
        page.wait_for_selector('[data-testid="ql-collection-new-input"]', state="visible", timeout=5000)
        sc.fill('[data-testid="ql-collection-new-input"]', "W1Col")
        sc.press("Enter")
        page.wait_for_timeout(400)

        with db_conn(srv.app.state.settings.db_path) as con:
            cnt = con.execute(
                "SELECT COUNT(*) AS c FROM collection_items ci JOIN collections c ON c.id = ci.collection_id "
                "WHERE c.name = 'W1Col' AND ci.media_id = ?",
                (mid,),
            ).fetchone()["c"]
        assert cnt == 1, "item not added to collection"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W1", True, sc.steps, time.monotonic() - t0, "upload->search(1)->view->fav(1)->collection(1)")


# ── W2: 링크 가져오기(mock) → 빠른 편집(자르기+회전+크롭) → 사본 → 용량 줄이기 → 원본 보존 ──
def test_w2_link_import_quick_edit_compress_preserve_original(tmp_path: Path, monkeypatch) -> None:
    from playwright.sync_api import sync_playwright
    import shutil
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        src_vid = tmp_path / "w2_source_hb.mp4"
        # High bitrate (compress must shrink it) + red top half / blue bottom half,
        # so a 90-degree rotation is visible in the exported pixels.
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=4",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                "-vf", "drawbox=x=0:y=0:w=640:h=180:color=red@0.6:t=fill,drawbox=x=0:y=180:w=640:h=180:color=blue@0.6:t=fill",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "4", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "256k", "-shortest", str(src_vid),
            ],
            check=True,
        )

        # Mock downloader runner to deliver src_vid into staging out_dir
        def fake_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
            dst = Path(out_dir) / "w2_imported.mp4"
            shutil.copy2(src_vid, dst)
            report_progress(100.0, title="w2_imported")

        srv.app.state.download_worker.set_runner(fake_runner)
        import socket
        srv.app.state.download_worker.set_url_resolver(lambda host, port, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
        srv.app.state.download_worker.set_master_key(srv.app.state.master_key)
        srv.app.state.download_worker.start()

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)

        # Link import via Downloads UI
        sc.click('[data-testid="nav-downloads"]')
        # v1.6.4: pasting the link starts the download (one paste action, no confirm click).
        page.context.grant_permissions(["clipboard-read", "clipboard-write"])
        page.locator("#dlTabUrl").click()
        sc.steps += 1
        page.evaluate("t => navigator.clipboard.writeText(t)", "https://www.youtube.com/watch?v=dQw4w9WgXw2mock1")
        page.keyboard.press("Control+V")
        sc.steps += 1
        page.locator('[data-testid="toast-undo"]').filter(has_text="화질 변경").wait_for(state="visible", timeout=8000)

        # Wait for downloaded item in DB
        orig_id = None
        for _ in range(60):
            with db_conn(srv.app.state.settings.db_path) as con:
                row = con.execute("SELECT id FROM media_items WHERE deleted_at IS NULL ORDER BY ingested_at DESC LIMIT 1").fetchone()
            if row:
                orig_id = row["id"]
                break
            page.wait_for_timeout(200)
        if not orig_id:
            with db_conn(srv.app.state.settings.db_path) as con:
                jobs = [dict(r) for r in con.execute("SELECT id, status, error_message, url FROM download_jobs").fetchall()]
            raise AssertionError(f"mock download did not ingest media; jobs={jobs}")
        orig_sha = _asset_sha256(srv, orig_id)

        # Open in Library -> Quick Edit (rotate 90 + 1:1 crop -> copy)
        sc.click('[data-testid="nav-library"]')
        page.wait_for_selector(f'#mediaGrid [data-media-id="{orig_id}"]', state="visible", timeout=10000)
        sc.click(f'#mediaGrid [data-media-id="{orig_id}"]')
        page.wait_for_selector('[data-testid="ql-video-edit"]', state="visible", timeout=8000)
        sc.click('[data-testid="ql-video-edit"]')
        page.wait_for_selector('[data-testid="video-tool-rotate"]', state="visible", timeout=8000)
        # Trim: start at 1.0s (source is 4.0s) -> expected copy length about 3.0s
        sc.click('[data-testid="video-tool-trim"]')
        trim_in = page.locator('[data-testid="video-edit-trim-start"]')
        trim_in.wait_for(state="visible", timeout=5000)
        trim_in.fill("0:01.0")
        sc.steps += 6
        trim_in.press("Enter")
        sc.steps += 1
        page.wait_for_timeout(200)
        sc.click('[data-testid="video-tool-rotate"]')
        sc.click('[data-testid="video-tool-crop"]')
        sc.click('[data-testid="btn-1-1-2"]')
        sc.click('[data-testid="video-edit-export"]')

        # Wait for edited copy in DB
        copy_id = None
        for _ in range(80):
            with db_conn(srv.app.state.settings.db_path) as con:
                row = con.execute("SELECT id FROM media_items WHERE parent_media_id = ? AND deleted_at IS NULL", (orig_id,)).fetchone()
            if row:
                copy_id = row["id"]
                break
            page.wait_for_timeout(250)
        assert copy_id, "quick edit copy not created"

        uid = srv.app.state.settings
        with db_conn(uid.db_path) as con:
            owner_id = con.execute("SELECT owner_id FROM media_items WHERE id = ?", (orig_id,)).fetchone()["owner_id"]
        copy_file = _decrypt_media(srv, owner_id, copy_id, tmp_path / "w2_copy.mp4")
        copy_meta = _ffprobe(copy_file)
        assert abs(copy_meta["width"] - copy_meta["height"]) <= 4, f"expected 1:1 square copy, got {copy_meta}"
        assert 2.6 <= copy_meta["duration"] <= 3.4, f"trim start 1.0s of 4.0s should leave ~3.0s, got {copy_meta['duration']:.2f}s"
        assert copy_meta["has_audio"], "edited copy lost its audio"
        # Rotation intent: source is red on top, blue on bottom. After a 90-degree turn the
        # halves sit side by side, so left and right centre patches must be different colours
        # and top and bottom centre patches must be the same colour.
        fr = _frame_rgb(copy_file, 1.0, tmp_path / "w2_copy_frame.png")
        left_c = _dominant(_patch_mean(fr, 0.15, 0.5))
        right_c = _dominant(_patch_mean(fr, 0.85, 0.5))
        top_c = _dominant(_patch_mean(fr, 0.5, 0.15))
        bot_c = _dominant(_patch_mean(fr, 0.5, 0.85))
        print(f"W2 copy patches L={left_c} R={right_c} T={top_c} B={bot_c}")
        assert {left_c, right_c} == {"red", "blue"}, f"rotation not applied: left={left_c} right={right_c}"
        # After rotation the vertical centre line is the seam between the two halves,
        # so the top and bottom centre patches are mixed colours, not pure red/blue.
        assert top_c.startswith("other") and bot_c.startswith("other"), (
            f"rotation not applied: top={top_c} bottom={bot_c}"
        )

        # Compress original (high-bitrate) via UI modal -> copy
        page.goto(srv.base)
        page.wait_for_selector(f'#mediaGrid [data-media-id="{orig_id}"]', state="visible", timeout=10000)
        sc.click(f'#mediaGrid [data-media-id="{orig_id}"]')
        page.wait_for_selector('[data-testid="ql-compress-btn"]', state="visible", timeout=8000)
        sc.click('[data-testid="ql-compress-btn"]')
        page.wait_for_function(
            "() => { const b = document.getElementById('compressRunBtn'); return b && !b.disabled; }",
            timeout=25000,
        )
        sc.click('[data-testid="compress-run-btn"]')

        comp_id = None
        for _ in range(80):
            with db_conn(srv.app.state.settings.db_path) as con:
                row = con.execute(
                    "SELECT id, plain_size FROM media_items WHERE parent_media_id = ? AND id != ? AND deleted_at IS NULL",
                    (orig_id, copy_id),
                ).fetchone()
            if row:
                comp_id = row["id"]
                comp_size = row["plain_size"]
                break
            page.wait_for_timeout(250)
        assert comp_id, "compressed copy not created"
        with db_conn(srv.app.state.settings.db_path) as con:
            orig_size = con.execute("SELECT plain_size FROM media_items WHERE id = ?", (orig_id,)).fetchone()["plain_size"]
        assert comp_size < orig_size, f"compressed size {comp_size} >= original {orig_size}"
        assert _asset_sha256(srv, orig_id) == orig_sha, "original bytes were modified!"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W2", True, sc.steps, time.monotonic() - t0, f"import->trim+rotate+crop({copy_meta['width']}x{copy_meta['height']}, {copy_meta['duration']:.1f}s)->compress({orig_size}->{comp_size})->orig_intact")


# ── W3: 편집실 영상 3개 + 오디오 1개 + 텍스트 + 전환 + 흐림 레이어 → 내보내기 (100% UI) ──
def test_w3_studio_3videos_audio_text_transition_blur_ui(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        v1 = tmp_path / "w3_red.mp4"
        v2 = tmp_path / "w3_green.mp4"
        v3 = tmp_path / "w3_blue.mp4"
        aud = tmp_path / "w3_bgm.mp3"
        # Detailed (testsrc2) clips tinted red/green/blue: colour identifies the clip in the
        # export, and the detail lets the blur region be measured as lost sharpness.
        for path_, tint_ in ((v1, "red"), (v2, "green"), (v3, "blue")):
            tint = {"red": "colorchannelmixer=rr=1:gg=0.25:bb=0.25",
                    "green": "colorchannelmixer=rr=0.25:gg=1:bb=0.25",
                    "blue": "colorchannelmixer=rr=0.25:gg=0.25:bb=1"}[tint_]
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=2",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-vf", tint,
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path_)],
                check=True,
            )
        _make_audio(aud, dur=6.0, freq=330)

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)

        # Upload 3 videos + 1 audio via UI file input
        page.locator("#uploadFileInput").set_input_files([str(v1), str(v2), str(v3), str(aud)])
        sc.steps += 1
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid .media-card, #mediaGrid [data-media-id]').length >= 4",
            timeout=20000,
        )

        # Bulk-select the 3 videos in Library and send to Studio via UI button
        with db_conn(srv.app.state.settings.db_path) as con:
            vids = [r["id"] for r in con.execute("SELECT id FROM media_items WHERE mime_type LIKE 'video/%' ORDER BY title").fetchall()]
            owner_id = con.execute("SELECT owner_id FROM media_items LIMIT 1").fetchone()["owner_id"]
        assert len(vids) == 3

        # v1.6.4: open Studio and add the videos through the media picker "모두 선택".
        sc.click('[data-testid="nav-studio"]')
        page.wait_for_selector("#stNewProjectBtn, #stVideoTrackEmpty, .st-proj-card", state="visible", timeout=10000)
        if page.locator("#stNewProjectBtn").is_visible():
            pass
        elif page.locator(".st-proj-card").count():
            page.locator(".st-proj-card").first.click()
            sc.steps += 1
        page.wait_for_selector("#stVideoTrackEmpty", state="visible", timeout=10000)
        sc.click("#stVideoTrackEmpty")
        page.locator(".stp-window").wait_for(state="visible", timeout=8000)
        video_kind = page.locator('[data-testid="studio-picker-kind-video"]')
        if video_kind.count() and video_kind.first.is_visible():
            sc.click('[data-testid="studio-picker-kind-video"]')
            page.wait_for_timeout(300)
        page.locator('.stp-window .media-card').first.wait_for(state="visible", timeout=8000)
        sc.click('[data-testid="studio-picker-select-all"]')
        sc.click('[data-testid="studio-picker-add"]')
        page.wait_for_selector("#stVideoTrackLane .st-nle-clip", state="visible", timeout=10000)
        page.wait_for_timeout(400)

        # Verify 3 video clips are on the Studio timeline
        vclips = page.locator("#stVideoTrackLane .st-nle-clip")
        assert vclips.count() == 3, f"expected 3 video clips on timeline, got {vclips.count()}"

        # Add 1 audio clip via the Studio audio track add button (must exist)
        audio_add = page.locator("#stAudioTrackLane .st-nle-audio-empty")
        assert audio_add.is_visible(), "audio track add button missing"
        sc.click("#stAudioTrackLane .st-nle-audio-empty")
        pick_item = page.locator('.stp-window .media-card:has-text("w3_bgm")')
        pick_item.first.wait_for(state="visible", timeout=5000)
        pick_item.first.dblclick()
        sc.steps += 2
        page.locator("#stAudioTrackLane .st-nle-audio-clip").first.wait_for(state="visible", timeout=5000)
        assert page.locator("#stAudioTrackLane .st-nle-audio-clip").count() == 1, "bgm clip not added to audio track"

        # Transition between clip 1 and clip 2: click the seam, choose crossfade
        seam = page.locator("#stVideoTrackLane .st-nle-seam").first
        seam.wait_for(state="visible", timeout=5000)
        seam.click()
        sc.steps += 1
        fade_opt = page.locator('.st-trans-opt:has-text("부드럽게 이어짐")').first
        fade_opt.wait_for(state="visible", timeout=5000)
        fade_opt.click()
        sc.steps += 1
        page.wait_for_timeout(150)
        assert "active" in (page.locator("#stVideoTrackLane .st-nle-seam").first.get_attribute("class") or ""), (
            "transition seam did not become active"
        )

        # Select clip 1 and add a timed blur region via UI
        vclips.first.click()
        sc.steps += 1
        page.wait_for_timeout(150)
        sc.click("#stTimedBlurBtn")
        page.wait_for_selector("#stAddTimedBlurBtn", state="visible", timeout=5000)
        sc.click("#stAddTimedBlurBtn")
        page.wait_for_timeout(200)
        sc.press("Escape")
        assert "블러 #1" in (page.locator("#stBlurTrackLane").inner_text() or ""), "timed blur not shown on blur track"

        # Add a text overlay via the text button and type the intended text
        sc.click("#stSubPopBtn")
        txt_in = page.locator("#stOverlayTextInput")
        txt_in.wait_for(state="visible", timeout=5000)
        txt_in.fill("KEEPPLAY W3")
        sc.steps += len("KEEPPLAY W3")
        page.wait_for_timeout(150)
        sc.press("Escape")
        assert "KEEPPLAY W3" in (page.locator("#stOverlayTrackLane").inner_text() or ""), "typed text not shown on overlay track"

        # Export via UI (#stExportSaveBtn)
        before_ids = set(vids)
        sc.click("#stExportSaveBtn")
        # Wait for exported video to appear in media_items
        exp_id = None
        for _ in range(180):
            with db_conn(srv.app.state.settings.db_path) as con:
                rows = con.execute("SELECT id FROM media_items WHERE mime_type LIKE 'video/%' AND deleted_at IS NULL").fetchall()
            new_ids = [r["id"] for r in rows if r["id"] not in before_ids]
            if new_ids:
                exp_id = new_ids[0]
                break
            page.wait_for_timeout(500)
        assert exp_id, "Studio export did not produce a saved video"

        exp_file = _decrypt_media(srv, owner_id, exp_id, tmp_path / "w3_export.mp4")
        meta = _ffprobe(exp_file)
        assert (meta["width"], meta["height"]) == (640, 360), f"expected 640x360 export, got {meta}"

        # The export snapshot is what the renderer received: it must carry every UI edit.
        snap = _studio_export_snapshot(srv)
        snap_clips = snap.get("clips", [])
        assert len(snap_clips) == 3, f"expected 3 clips in export snapshot, got {len(snap_clips)}"
        transitions = [c.get("transition") or "cut" for c in snap_clips[:-1]]
        assert "crossfade" in transitions, f"transition chosen in UI missing from export: {transitions}"
        blurs = [b for c in snap_clips for b in (c.get("timed_blurs") or [])]
        assert len(blurs) == 1, f"expected 1 timed blur in export, got {len(blurs)}"
        audio_titles = [a.get("title") for a in snap.get("audioClips", [])]
        assert audio_titles == ["w3_bgm"], f"bgm missing from export snapshot: {audio_titles}"
        overlay_texts = [o.get("text") for o in snap.get("overlays", []) if o.get("kind") == "text"]
        assert overlay_texts == ["KEEPPLAY W3"], f"typed overlay text missing from export: {overlay_texts}"

        # 3 x 2.0s clips minus one 0.6s crossfade overlap = about 5.4s
        assert 5.0 <= meta["duration"] <= 5.8, f"expected ~5.4s (6.0s minus 0.6s crossfade), got {meta['duration']:.2f}s"
        assert meta["has_audio"], f"expected audio stream in export: {meta}"

        # Content: clips appear in timeline order, each identified by its tint.
        order = []
        with db_conn(srv.app.state.settings.db_path) as con:
            title_by_id = {r["id"]: r["title"] for r in con.execute("SELECT id, title FROM media_items").fetchall()}
        order = [title_by_id.get(c.get("media_id"), c.get("title")) for c in snap_clips]
        colour_of = {"w3_red": "red", "w3_green": "green", "w3_blue": "blue"}
        expected_seq = [colour_of.get(str(t).rsplit(".", 1)[0], str(t)) for t in order]
        # sample away from the crossfade window (clip1 ends ~2.0, overlap ~0.6)
        f_first = _frame_rgb(exp_file, 0.6, tmp_path / "w3_f1.png")
        f_last = _frame_rgb(exp_file, meta["duration"] - 0.5, tmp_path / "w3_f3.png")
        seen = [_dominant(_patch_mean(f_first, 0.5, 0.9, 0.04)), _dominant(_patch_mean(f_last, 0.5, 0.9, 0.04))]
        print("W3 clip order", order, "expected colours", expected_seq, "seen first/last", seen)
        assert seen[0] == expected_seq[0], f"first clip colour {seen[0]} != {expected_seq[0]}"
        assert seen[1] == expected_seq[-1], f"last clip colour {seen[1]} != {expected_seq[-1]}"

        # Text: white overlay text sits near y=0.25; count near-white pixels in that band.
        band = f_first.crop((int(0.2 * 640), int(0.18 * 360), int(0.8 * 640), int(0.32 * 360)))
        white = sum(1 for px in band.getdata() if min(px) > 215)
        print("W3 near-white text pixels", white)
        assert white >= 40, f"overlay text not visible in export ({white} near-white pixels)"

        # Blur: the blurred rectangle (default x .25 y .25 w .4 h .35) on clip 1 must be less
        # sharp than the same rectangle in the source clip. Compare edge energy.
        from PIL import ImageFilter, ImageStat
        b = blurs[0]
        def _edge_energy(img):
            w_, h_ = img.size
            # Lower part of the blur rect only: the white overlay text sits near y=0.25
            # and its sharp edges would otherwise hide the blur.
            top = max(b["y"] + 0.1, 0.36)
            box = (int(b["x"] * w_), int(top * h_), int((b["x"] + b["w"]) * w_), int((b["y"] + b["h"]) * h_))
            g = img.crop(box).convert("L")
            return ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).stddev[0]
        src_first = {"red": v1, "green": v2, "blue": v3}[expected_seq[0]]
        e_src = _edge_energy(_frame_rgb(src_first, 0.6, tmp_path / "w3_src.png"))
        e_exp = _edge_energy(f_first)
        print(f"W3 blur edge energy source={e_src:.2f} export={e_exp:.2f}")
        assert e_exp < e_src * 0.85, f"blur region not blurred: export edge {e_exp:.2f} vs source {e_src:.2f}"

        # Audio: the 330 Hz bgm must be present in the export soundtrack.
        bgm_share = _audio_band_ratio(exp_file, 0.3, 4.5, 330)
        print(f"W3 bgm 330Hz energy share={bgm_share:.3f}")
        assert bgm_share > 0.05, f"bgm (330 Hz) not audible in export, share={bgm_share:.3f}"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W3", True, sc.steps, time.monotonic() - t0, f"studio_export({meta['width']}x{meta['height']}, {meta['duration']:.1f}s, audio={meta['has_audio']})")


# ── W4: 일괄 선택 → 컬렉션 → 휴지통 → 복원 → 비우기(확인창) → 재업로드 → 계정 전환 흔적 0 ──
def test_w4_bulk_collection_trash_restore_empty_reupload_account_switch(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        create_user(srv.app.state.settings.db_path, "userb", "PasswordB123!")
        v1 = tmp_path / "w4_a.mp4"
        v2 = tmp_path / "w4_b.mp4"
        _make_color_video(v1, "red", dur=1.8)
        _make_color_video(v2, "blue", dur=1.8)

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc, "tester", "Password123!")

        page.locator("#uploadFileInput").set_input_files([str(v1), str(v2)])
        sc.steps += 1
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid .media-card, #mediaGrid [data-media-id]').length >= 2",
            timeout=15000,
        )
        with db_conn(srv.app.state.settings.db_path) as con:
            ids = [r["id"] for r in con.execute("SELECT id FROM media_items ORDER BY title").fetchall()]
        assert len(ids) == 2

        # Create a collection, then bulk-select both and add them to it
        sc.click('[data-testid="nav-collections"]')
        sc.click('[data-testid="collection-new-btn"]')
        page.wait_for_selector('#modalLayer:not([hidden]) input', state="visible", timeout=5000)
        sc.fill('#modalLayer:not([hidden]) input', "W4Col")
        _click_and_wait_response(page, sc, '#modalLayer:not([hidden]) button.uk-btn-primary', "POST", "/api/collections")
        page.wait_for_selector('#modalLayer', state="hidden", timeout=8000)
        sc.click('[data-testid="nav-library"]')
        page.wait_for_function("() => !document.getElementById('mediaGrid').hasAttribute('aria-busy')", timeout=8000)
        page.wait_for_selector(f'#mediaGrid [data-media-id="{ids[0]}"]', state="visible", timeout=8000)
        for mid in ids:
            _select_card(page, sc, "#mediaGrid", mid)
        assert "2개 선택" in page.locator("#bulkBar").inner_text()
        sc.click('[data-testid="btn-bulkcollection"]')
        page.wait_for_selector('#modalLayer:not([hidden]) :text("W4Col")', state="visible", timeout=5000)
        _click_and_wait_response(page, sc, '#modalLayer:not([hidden]) :text("W4Col")', "POST", "/items", count=2)
        with db_conn(srv.app.state.settings.db_path) as con:
            in_col = con.execute(
                "SELECT COUNT(*) FROM collection_items ci JOIN collections c ON c.id = ci.collection_id WHERE c.name = 'W4Col'"
            ).fetchone()[0]
        assert in_col == 2, f"expected 2 items in W4Col, got {in_col}"

        # Bulk-select both -> trash. Adding to a collection keeps the selection,
        # so clear it first and select both cards fresh.
        if page.locator('[data-testid="bulk-clear"]').is_visible():
            sc.click('[data-testid="bulk-clear"]')
        for mid in ids:
            _select_card(page, sc, "#mediaGrid", mid)
        sel_text = (page.locator("#bulkBar").inner_text() or "")
        assert "2개 선택" in sel_text, f"expected 2 selected before bulk trash, bar says: {sel_text[:40]!r}"
        _click_and_wait_response(page, sc, '[data-testid="bulk-trash"]', "DELETE", "", count=2)
        with db_conn(srv.app.state.settings.db_path) as con:
            trashed = con.execute("SELECT COUNT(*) FROM media_items WHERE deleted_at IS NOT NULL").fetchone()[0]
        assert trashed == 2, f"bulk trash should move both items to trash, got {trashed}"

        # Go to Trash -> restore 1st item -> empty remaining via confirm dialog
        sc.click('[data-testid="nav-trash"]')
        page.wait_for_selector(f'#trashGrid [data-media-id="{ids[0]}"]', state="visible", timeout=8000)
        _select_card(page, sc, "#trashGrid", ids[0])
        page.wait_for_selector('[data-testid="bulk-restore"]', state="visible", timeout=8000)
        _click_and_wait_response(page, sc, '[data-testid="bulk-restore"]', "POST", "/restore")
        page.wait_for_selector(f'#trashGrid [data-media-id="{ids[0]}"]', state="detached", timeout=8000)
        with db_conn(srv.app.state.settings.db_path) as con:
            r0 = con.execute("SELECT deleted_at FROM media_items WHERE id = ?", (ids[0],)).fetchone()
            still_trashed = con.execute("SELECT COUNT(*) FROM media_items WHERE deleted_at IS NOT NULL").fetchone()[0]
        assert r0 is not None and r0["deleted_at"] is None, "selected trash item was not restored"
        assert still_trashed == 1, f"only the selected item should be restored, {still_trashed} still in trash"

        sc.click('[data-testid="trash-empty-btn"]')
        page.wait_for_selector('#modalLayer:not([hidden]) button.uk-btn-danger, #modalLayer:not([hidden]) button:has-text("비우기")', state="visible", timeout=5000)
        _click_and_wait_response(
            page, sc,
            '#modalLayer:not([hidden]) button.uk-btn-danger, #modalLayer:not([hidden]) button:has-text("비우기")',
            "POST", "/api/v1/trash/empty",
        )
        with db_conn(srv.app.state.settings.db_path) as con:
            gone = con.execute("SELECT COUNT(*) FROM media_items WHERE id = ?", (ids[1],)).fetchone()[0]
            kept = con.execute("SELECT deleted_at FROM media_items WHERE id = ?", (ids[0],)).fetchone()
        assert gone == 0, "empty trash did not permanently delete the remaining trashed item"
        assert kept is not None and kept["deleted_at"] is None, "empty trash removed the restored item"

        # Re-upload v2
        sc.click('[data-testid="nav-library"]')
        page.locator("#uploadFileInput").set_input_files(str(v2))
        sc.steps += 1
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid .media-card, #mediaGrid [data-media-id]').length >= 2",
            timeout=15000,
        )
        with db_conn(srv.app.state.settings.db_path) as con:
            live = con.execute("SELECT COUNT(*) FROM media_items WHERE deleted_at IS NULL").fetchone()[0]
            total = con.execute("SELECT COUNT(*) FROM media_items").fetchone()[0]
        assert live == 2 and total == 2, f"re-upload after empty trash should give 2 live items, live={live} total={total}"
        visible_cards = page.locator('#mediaGrid [data-testid="media-card"]:visible').count()
        assert visible_cards == 2, f"library should show 2 cards after re-upload, got {visible_cards}"

        # Logout -> login as userb -> assert 0 trace of tester's media
        thumb_reqs: list[str] = []
        sc.click('[data-testid="btn-logout"]')
        page.wait_for_selector("#loginUsername", state="visible", timeout=8000)
        page.on("response", lambda r: thumb_reqs.append(r.url) if "/thumb" in r.url else None)
        leftover = page.evaluate('() => document.querySelectorAll(\'[data-media-id], img[src*="/thumb"]\').length')
        assert leftover == 0, f"leftover media nodes after logout: {leftover}"
        _login(page, sc, "userb", "PasswordB123!")
        page.wait_for_timeout(500)
        assert page.locator('#mediaGrid [data-testid="media-card"]').count() == 0
        leaked_nodes = page.evaluate("""() => document.querySelectorAll('[data-media-id], img[src*="/thumb"], img[src^="blob:"]').length""")
        assert leaked_nodes == 0, f"previous account media nodes visible for userb: {leaked_nodes}"
        assert not [u for u in thumb_reqs if any(aid in u for aid in ids)]
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W4", True, sc.steps, time.monotonic() - t0, "bulk->trash->restore(1)->empty(confirm)->reupload->switch_acct(0_leak)")


# ── W5: 다운로드 30개 이상 → 429 시뮬레이션 휴식 → 재개 → 모두 완료, 중복·고아 0 ──
def test_w5_batch_30_downloads_429_pause_resume_complete(tmp_path: Path, monkeypatch) -> None:
    from playwright.sync_api import sync_playwright
    import shutil
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        # Prepare 30 unique tiny videos so SHA-256 dedup doesn't merge them
        samples: list[Path] = []
        base_vid = tmp_path / "w5_base.mp4"
        _make_color_video(base_vid, "navy", dur=1.0, size="320x180")
        base_bytes = base_vid.read_bytes()
        for i in range(30):
            f = tmp_path / f"w5_{i:02d}.mp4"
            # Append harmless MP4 free atom padding with unique index so every file has unique SHA-256
            tag = f"W5SAMPLE{i:04d}".encode()
            atom = (len(tag) + 8).to_bytes(4, "big") + b"free" + tag
            f.write_bytes(base_bytes + atom)
            samples.append(f)

        fired_429 = {"done": False}
        def fake_runner(*, job_id, url, preset, options, out_dir, is_canceled, report_progress):
            idx = int(url.rsplit("w5id", 1)[-1])
            if idx == 2 and not fired_429["done"]:
                fired_429["done"] = True
                raise RuntimeError("ERROR: HTTP Error 429: Too Many Requests")
            dst = Path(out_dir) / f"w5_{idx:02d}.mp4"
            shutil.copy2(samples[idx], dst)
            report_progress(100.0, title=f"w5_item_{idx:02d}")

        srv.app.state.download_worker.set_runner(fake_runner)
        import socket
        srv.app.state.download_worker.set_url_resolver(lambda host, port, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
        srv.app.state.download_worker.set_master_key(srv.app.state.master_key)
        srv.app.state.download_worker.start()
        # Keep the real 429 -> sleep -> canary recovery path, but shorten production delays.
        worker = srv.app.state.download_worker
        monkeypatch.setattr("app.downloader.SLEEP_TIME_SCALE", 0.03)
        monkeypatch.setattr(worker, "_cooldown_schedule", (1.0, 2.0, 3.0))
        monkeypatch.setattr("app.downloader.BULK_DISPATCH_JITTER_SEC", (0.0, 0.0))

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)

        sc.click('[data-testid="nav-downloads"]')
        for start_i in (0, 15):
            batch_urls = "\n".join(f"https://www.youtube.com/watch?v=w5id{i:02d}" for i in range(start_i, start_i + 15))
            page.locator("#dlTabUrl").fill(batch_urls)
            sc.steps += 1
            _click_and_wait_response(page, sc, '[data-testid="download-submit"]', "POST", "/api/downloads/batch")

        # Pause all -> Resume all via the UI buttons (both must be real, visible buttons)
        pause_btn = page.locator('[data-testid="dl-pause-all"]')
        pause_btn.wait_for(state="visible", timeout=8000)
        sc.click('[data-testid="dl-pause-all"]')
        resume_btn = page.locator('[data-testid="dl-all-paused-resume"]')
        resume_btn.wait_for(state="visible", timeout=8000)
        # The banner appears optimistically; wait until the server has actually paused the jobs.
        for _ in range(50):
            with db_conn(srv.app.state.settings.db_path) as con:
                if con.execute("SELECT COUNT(*) FROM download_jobs WHERE status = 'paused'").fetchone()[0] > 0:
                    break
            page.wait_for_timeout(100)
        with db_conn(srv.app.state.settings.db_path) as con:
            paused_now = con.execute("SELECT COUNT(*) FROM download_jobs WHERE status = 'paused'").fetchone()[0]
            done_at_pause = con.execute("SELECT COUNT(*) FROM download_jobs WHERE status = 'done'").fetchone()[0]
        print(f"W5 at pause: paused={paused_now} done={done_at_pause}")
        assert paused_now > 0, "pause-all did not pause any queued download"
        # The banner shows optimistically before the pause request finishes. Wait until the
        # server reports the user as paused, otherwise a fast resume can be overtaken by the pause.
        page.wait_for_function(
            "async () => { const r = await fetch('/api/downloads?status=active&limit=1'); const j = await r.json(); return j.all_paused === true; }",
            timeout=8000,
        )
        sc.click('[data-testid="dl-all-paused-resume"]')
        page.wait_for_function(
            "async () => { const r = await fetch('/api/downloads?status=active&limit=1'); const j = await r.json(); return j.all_paused === false; }",
            timeout=8000,
        )
        ui_retries = 0

        # Wait for completion. If the simulated 429 leaves a job paused or failed,
        # recover only through visible UI buttons (never by calling the API directly).
        for _ in range(250):
            with db_conn(srv.app.state.settings.db_path) as con:
                st = dict(con.execute("SELECT status, COUNT(*) FROM download_jobs GROUP BY status").fetchall())
            if st.get("done", 0) >= 30:
                break
            if st.get("paused", 0) > 0 and st.get("running", 0) == 0 and st.get("queued", 0) == 0:
                res_btn = page.locator('[data-testid="dl-all-paused-resume"]').first
                # The banner can lag the DB while jobs are still being ingested; wait for it.
                try:
                    res_btn.wait_for(state="visible", timeout=8000)
                except Exception:
                    raise AssertionError(f"downloads paused with no resume button: {st}")
                res_btn.click()
                sc.steps += 1
            if st.get("failed", 0) > 0 and st.get("queued", 0) == 0 and st.get("running", 0) == 0:
                retry_btn = page.locator('[data-testid="btn-dlretryfailed"]').first
                assert retry_btn.is_visible(), f"download failed with no retry button: {st}"
                retry_btn.click()
                sc.steps += 1
                ui_retries += 1
            page.wait_for_timeout(300)

        with db_conn(srv.app.state.settings.db_path) as con:
            done_jobs = con.execute("SELECT COUNT(*) AS c FROM download_jobs WHERE status = 'done'").fetchone()["c"]
            media_cnt = con.execute("SELECT COUNT(*) AS c FROM media_items WHERE deleted_at IS NULL").fetchone()["c"]
        assert done_jobs == 30, f"expected 30 done jobs, got {done_jobs}"
        assert media_cnt == 30, f"expected 30 media items (no duplicates), got {media_cnt}"
        assert fired_429["done"], "429 simulation did not trigger"
        with db_conn(srv.app.state.settings.db_path) as con:
            distinct_assets = con.execute(
                "SELECT COUNT(DISTINCT video_asset_id) FROM media_items WHERE deleted_at IS NULL"
            ).fetchone()[0]
        assert distinct_assets == 30, f"expected 30 distinct stored files, got {distinct_assets}"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W5", True, sc.steps, time.monotonic() - t0, f"30_downloads+429_sim+pause/resume(ui_retries={ui_retries})->30_done_0_dup")


# ── W6: 사진 편집(회전+크롭+흐림) → 사본 → 다른 사진 이동 상태 누출 0 → 덮어쓰기 확인창 ──
def test_w6_photo_edit_no_state_leak_and_overwrite_confirm(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        p1 = tmp_path / "w6_p1.png"
        p2 = tmp_path / "w6_p2.png"
        # Detailed photos, top half tinted red and bottom half tinted blue, so a 90-degree
        # rotation is visible in the saved pixels. PNG keeps the detail lossless.
        for path_, size_ in ((p1, "640x480"), (p2, "644x480")):
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size_}:rate=1:duration=1",
                 "-vf", "drawbox=x=0:y=0:w=iw:h=ih/2:color=red@0.6:t=fill,drawbox=x=0:y=ih/2:w=iw:h=ih/2:color=blue@0.6:t=fill",
                 "-frames:v", "1", str(path_)],
                check=True,
            )

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)
        page.locator("#uploadFileInput").set_input_files([str(p1), str(p2)])
        sc.steps += 1
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid .media-card, #mediaGrid [data-media-id]').length >= 2",
            timeout=15000,
        )
        with db_conn(srv.app.state.settings.db_path) as con:
            rows = con.execute("SELECT id, owner_id FROM media_items ORDER BY title").fetchall()
        id1, owner_id = rows[0]["id"], rows[0]["owner_id"]
        id2 = rows[1]["id"]
        orig_sha1 = _asset_sha256(srv, id1)

        # Open P1 -> edit -> rotate + 1:1 crop + blur -> save copy
        sc.click(f'#mediaGrid [data-media-id="{id1}"]')
        page.wait_for_selector('[data-testid="ql-photo-edit"]', state="visible", timeout=8000)
        sc.click('[data-testid="ql-photo-edit"]')
        page.wait_for_selector('[data-testid="photo-tool-rotate"]', state="visible", timeout=8000)
        sc.click('[data-testid="photo-tool-rotate"]')
        sc.click('[data-testid="photo-tool-crop"]')
        sc.click('[data-testid="btn-1-1"]')
        sc.click('[data-testid="photo-tool-blur"]')
        # Drag a blur brush stroke across the blur canvas (the canvas must be shown)
        canvas = page.locator("#photoBlurCanvas")
        canvas.wait_for(state="visible", timeout=5000)
        box = canvas.bounding_box()
        assert box and box["width"] > 20 and box["height"] > 20, f"blur canvas has no size: {box}"
        page.mouse.move(box["x"] + box["width"] * 0.3, box["y"] + box["height"] * 0.3)
        page.mouse.down()
        for k in range(1, 7):
            page.mouse.move(box["x"] + box["width"] * (0.3 + 0.05 * k), box["y"] + box["height"] * (0.3 + 0.05 * k))
        page.mouse.up()
        sc.steps += 1
        sc.click('[data-testid="photo-edit-save"]')
        page.wait_for_timeout(1200)

        with db_conn(srv.app.state.settings.db_path) as con:
            cp = con.execute("SELECT id, width, height FROM media_items WHERE parent_media_id = ?", (id1,)).fetchone()
        assert cp is not None, "photo edit copy not created"
        assert abs(cp["width"] - cp["height"]) <= 4, f"expected 1:1 square photo copy, got {dict(cp)}"
        assert _asset_sha256(srv, id1) == orig_sha1, "original P1 bytes changed!"
        from PIL import Image, ImageFilter, ImageStat
        copy_img_path = _decrypt_media(srv, owner_id, cp["id"], tmp_path / "w6_copy.img")
        cimg = Image.open(copy_img_path).convert("RGB")
        assert abs(cimg.size[0] - cimg.size[1]) <= 4, f"saved copy pixels not square: {cimg.size}"
        left_c = _dominant(_patch_mean(cimg, 0.12, 0.5, 0.05))
        right_c = _dominant(_patch_mean(cimg, 0.88, 0.5, 0.05))
        print(f"W6 copy {cimg.size} L={left_c} R={right_c}")
        assert {left_c, right_c} == {"red", "blue"}, f"photo rotation not applied: left={left_c} right={right_c}"

        # Blur intent: compare with the same edits saved WITHOUT blur (server-side reference
        # render of rotate 90 + centred 1:1 crop). The brushed centre must lose sharpness,
        # while a corner away from the stroke stays about as sharp.
        ref = _photo_edit_reference(srv, page, id1, tmp_path / "w6_ref.img")
        rimg = Image.open(ref).convert("RGB").resize(cimg.size)

        def _energy(img, fx, fy):
            w_, h_ = img.size
            b_ = (int((fx - 0.08) * w_), int((fy - 0.08) * h_), int((fx + 0.08) * w_), int((fy + 0.08) * h_))
            return ImageStat.Stat(img.crop(b_).convert("L").filter(ImageFilter.FIND_EDGES)).stddev[0]

        centre_ratio = _energy(cimg, 0.5, 0.5) / max(1e-6, _energy(rimg, 0.5, 0.5))
        corner_ratio = _energy(cimg, 0.9, 0.1) / max(1e-6, _energy(rimg, 0.9, 0.1))
        print(f"W6 sharpness ratio vs no-blur reference: centre={centre_ratio:.2f} corner={corner_ratio:.2f}")
        assert centre_ratio < 0.85, f"blur stroke not applied: centre sharpness ratio {centre_ratio:.2f}"
        assert corner_ratio > 0.85, f"area away from the blur stroke changed: corner ratio {corner_ratio:.2f}"

        # Open P2 -> enter edit -> verify clean state (copy mode active, no leaked state) -> test overwrite confirm
        page.goto(srv.base)
        page.wait_for_selector(f'#mediaGrid [data-media-id="{id2}"]', state="visible", timeout=8000)
        sc.click(f'#mediaGrid [data-media-id="{id2}"]')
        sc.click('[data-testid="ql-photo-edit"]')
        page.wait_for_selector('[data-testid="btn-photosavecopy"]', state="visible", timeout=8000)
        assert "active" in (page.locator('[data-testid="btn-photosavecopy"]').get_attribute("class") or ""), "save mode leaked!"
        sc.click('[data-testid="photo-tool-rotate"]')
        sc.click('[data-testid="btn-photosaveoverwrite"]')
        sc.click('[data-testid="photo-edit-save"]')
        # Confirm dialog must appear; cancel it so original P2 stays untouched
        cancel_btn = page.locator('#modalLayer:not([hidden]) button:has-text("취소")').first
        cancel_btn.wait_for(state="visible", timeout=5000)
        cancel_btn.click()
        sc.steps += 1
        page.wait_for_timeout(400)
        with db_conn(srv.app.state.settings.db_path) as con:
            p2_children = con.execute("SELECT COUNT(*) FROM media_items WHERE parent_media_id = ?", (id2,)).fetchone()[0]
            p2_dims = con.execute("SELECT width, height FROM media_items WHERE id = ?", (id2,)).fetchone()
        assert p2_children == 0, "cancelling overwrite still saved something for P2"
        assert (p2_dims["width"], p2_dims["height"]) == (644, 480), f"P2 changed after cancel: {dict(p2_dims)}"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W6", True, sc.steps, time.monotonic() - t0, f"photo_edit({cp['width']}x{cp['height']})->no_leak->overwrite_confirm")


# ── W7: 인물 묶음 → 이름 붙이기 → 검색 → 되돌리기 ─────────────────────────────
def test_w7_people_cluster_name_search_undo(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright
    import numpy as np
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        # Install deterministic mock face backend returning identical embedding for both photos
        from app.face_engine import DetectedFace
        class _MockFaceBackend:
            name = "mock-w7"
            def detect_and_embed(self, img_path, min_score: float = 0.5):
                emb = np.zeros(512, dtype=np.float32)
                emb[0] = 1.0
                return [DetectedFace(bbox_x=0.2, bbox_y=0.2, bbox_w=0.3, bbox_h=0.3, score=0.99, embedding=emb)]
            def unload(self):
                pass

        srv.app.state.ai_engine.set_face_backend(_MockFaceBackend())

        p1, p2, p3 = tmp_path / "w7_f1.jpg", tmp_path / "w7_f2.jpg", tmp_path / "w7_f3.jpg"
        _make_photo(p1, "testsrc2", "640x480")
        _make_photo(p2, "testsrc2", "644x480")
        _make_photo(p3, "testsrc2", "648x480")

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)
        page.locator("#uploadFileInput").set_input_files([str(p1), str(p2), str(p3)])
        sc.steps += 1
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid .media-card, #mediaGrid [data-media-id]').length >= 2",
            timeout=15000,
        )

        # Wait for both uploaded photos in DB, then trigger face scan & clustering
        rows = []
        for _ in range(40):
            with db_conn(srv.app.state.settings.db_path) as con:
                rows = con.execute("SELECT id, owner_id FROM media_items").fetchall()
            if len(rows) >= 3:
                break
            page.wait_for_timeout(150)
        assert len(rows) == 3, f"expected 3 uploaded photos, got {len(rows)}"
        owner_id = rows[0]["owner_id"]
        from app.db import db_write_conn
        with db_write_conn(srv.app.state.settings.db_path) as wcon:
            wcon.execute("UPDATE media_items SET face_scanned_at = NULL WHERE owner_id = ?", (owner_id,))
        for r in rows:
            srv.app.state.ai_engine.run_faces_for_media(owner_id, r["id"], auto_cluster=False)
        from app.face_engine import cluster_owner_faces
        cl_res = cluster_owner_faces(srv.app.state.settings.db_path, owner_id, min_faces=2)
        with db_conn(srv.app.state.settings.db_path) as con:
            assert con.execute("SELECT COUNT(*) FROM people").fetchone()[0] >= 1, f"clustering failed: {cl_res}"


        # Open People view -> expand unnamed cluster section -> click card -> name it "TestAlice"
        sc.click('[data-testid="nav-people"]')
        page.wait_for_selector("#peopleUnnamedSection", state="visible", timeout=8000)
        if not page.locator("#peopleUnnamedSection").evaluate("el => el.open"):
            sc.click('[data-testid="btn-kp-people-unnamed-summary"]')
        page.wait_for_selector(".kp-person-card", state="visible", timeout=8000)
        # v1.6.4: name the unnamed person inline on its card.
        inp = page.locator('[data-testid="people-inline-name"]').first
        inp.wait_for(state="visible", timeout=5000)
        sc.click('[data-testid="people-inline-name"]')
        inp.fill("TestAlice")
        sc.steps += 9
        sc.press("Enter")
        page.wait_for_timeout(400)

        # Search "TestAlice" in Library -> expect 2 items
        sc.click('[data-testid="nav-library"]')
        sc.fill("#searchInput", "TestAlice")
        page.wait_for_timeout(600)
        found = page.locator('#mediaGrid [data-testid="media-card"]:visible').count()
        assert found == 3, f"expected 3 photos for TestAlice, got {found}"
        with db_conn(srv.app.state.settings.db_path) as con:
            pid = con.execute("SELECT id FROM people WHERE name = 'TestAlice'").fetchone()["id"]

        # Undo the naming through the UI: clear the name and save, then the name search finds nothing
        sc.click('[data-testid="nav-people"]')
        # The named person's detail stays open when returning to the People view;
        # otherwise open it from its card.
        detail_name = page.locator(".kp-person-detail-name")
        if not (detail_name.count() and detail_name.first.is_visible() and "TestAlice" in (detail_name.first.inner_text() or "")):
            named_card = page.locator(".kp-person-card:visible")
            named_card.first.wait_for(state="visible", timeout=8000)
            named_card.first.click()
            sc.steps += 1
        page.wait_for_selector('[data-testid="btn-persondetailactions"]', state="visible", timeout=8000)
        page.wait_for_selector('[data-testid="btn-persondetailactions"]', state="visible", timeout=8000)
        sc.click('[data-testid="btn-persondetailactions"]')
        inp = page.locator(".kp-person-actions-popover input").first
        inp.wait_for(state="visible", timeout=5000)
        inp.fill("")
        sc.steps += 1
        sc.click('.kp-person-actions-popover button:has-text("저장")')
        page.wait_for_timeout(400)
        with db_conn(srv.app.state.settings.db_path) as con:
            nm = con.execute("SELECT name FROM people WHERE id = ?", (pid,)).fetchone()["name"]
        assert not nm, f"clearing the person name in the UI did not stick: {nm!r}"
        sc.click('[data-testid="nav-library"]')
        sc.fill("#searchInput", "TestAlice")
        page.wait_for_timeout(800)
        found_after = page.locator('#mediaGrid [data-testid="media-card"]:visible').count()
        assert found_after == 0, f"cleared person name still matches search: {found_after} visible cards"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W7", True, sc.steps, time.monotonic() - t0, "people_cluster(3)->name(TestAlice)->search(3)->undo")


# ── W8: 쇼츠 연속 보기 → 크롭 → 사본 → 용량 상한 ──────────────────────────────
def test_w8_shorts_continuous_browse_crop_copy_size_cap(tmp_path: Path) -> None:
    from playwright.sync_api import sync_playwright
    t0 = time.monotonic()
    with _Server(tmp_path) as srv, sync_playwright() as p:
        s1, s2, s3 = tmp_path / "w8_s1.mp4", tmp_path / "w8_s2.mp4", tmp_path / "w8_s3.mp4"
        _make_portrait(s1, dur=2.2, freq=440)
        _make_portrait(s2, dur=2.4, freq=523)
        _make_portrait(s3, dur=2.6, freq=659)

        browser = _launch(p)
        page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
        errs, f5xx = _attach_error_guards(page)
        sc = StepCounter(page)

        page.goto(srv.base)
        _login(page, sc)
        page.locator("#uploadFileInput").set_input_files([str(s1), str(s2), str(s3)])
        sc.steps += 1
        page.wait_for_function(
            "() => document.querySelectorAll('#mediaGrid .media-card, #mediaGrid [data-media-id]').length >= 3",
            timeout=20000,
        )

        # Open Shorts & browse continuously (next -> next -> prev) + test favorite fix
        sc.click('[data-testid="nav-shorts"]')
        page.wait_for_selector('[data-testid="shorts-next"]', state="visible", timeout=8000)
        t_first = page.locator("#shortsView video.shorts-video.active").get_attribute("data-media-id")
        sc.click('[data-testid="shorts-next"]')
        page.wait_for_function("(id) => document.querySelector('#shortsView video.shorts-video.active').dataset.mediaId !== id", arg=t_first)
        t_second = page.locator("#shortsView video.shorts-video.active").get_attribute("data-media-id")
        sc.click('[data-testid="shorts-next"]')
        page.wait_for_function("(ids) => !ids.includes(document.querySelector('#shortsView video.shorts-video.active').dataset.mediaId)", arg=[t_first, t_second])
        sc.click('[data-testid="shorts-prev"]')
        page.wait_for_function("(id) => document.querySelector('#shortsView video.shorts-video.active').dataset.mediaId === id", arg=t_second)
        assert t_first != t_second, f"Shorts did not advance: {t_first} == {t_second}"
        t_back = page.locator("#shortsView video.shorts-video.active").get_attribute("data-media-id")
        assert t_back == t_second, f"Shorts prev did not return to the second short: {t_back!r} != {t_second!r}"

        # Regression test for v1.6.3 Shorts favorite fix!
        sc.click('[data-testid="shorts-fav"]')
        page.wait_for_timeout(250)
        assert page.locator('[data-testid="shorts-fav"]').get_attribute("aria-pressed") == "true"

        # Inline Quick Edit in Shorts -> 1:1 crop -> save copy -> verify size cap
        page.wait_for_function("""() => document.getElementById('shortsView').getAnimations({subtree:true})
            .every(a => a instanceof CSSTransition)""")
        page.mouse.move(310, 820)
        page.mouse.move(320, 825)
        sc.click('[data-testid="shorts-edit"]')
        page.wait_for_selector('#shortsView [data-testid="video-tool-crop"]', state="visible", timeout=8000)
        sc.click('[data-testid="video-tool-crop"]')
        sc.click('[data-testid="btn-1-1-2"]')
        sc.click('[data-testid="video-edit-export"]')
        page.wait_for_selector("#quickLookOverlay", state="hidden", timeout=8000)
        assert page.locator("#shortsView").is_visible()
        assert page.locator("#shortsView video.shorts-video.active").get_attribute("data-media-id") == t_back

        copy_row = None
        for _ in range(80):
            with db_conn(srv.app.state.settings.db_path) as con:
                copy_row = con.execute(
                    "SELECT id, owner_id, parent_media_id, plain_size FROM media_items WHERE parent_media_id IS NOT NULL"
                ).fetchone()
            if copy_row:
                break
            page.wait_for_timeout(250)
        assert copy_row is not None, "Shorts crop copy not created"
        with db_conn(srv.app.state.settings.db_path) as con:
            orig_row = con.execute("SELECT plain_size FROM media_items WHERE id = ?", (copy_row["parent_media_id"],)).fetchone()
        copy_file = _decrypt_media(srv, copy_row["owner_id"], copy_row["id"], tmp_path / "w8_copy.mp4")
        meta = _ffprobe(copy_file)
        assert abs(meta["width"] - meta["height"]) <= 4, f"expected 1:1 square crop, got {meta}"
        # Size cap: cropped copy must not bloat beyond source * 1.3 (actually smaller since cropped)
        max_allowed = int(orig_row["plain_size"] * 1.3)
        assert copy_row["plain_size"] <= max_allowed, f"Shorts crop bloated: {copy_row['plain_size']} > {max_allowed}"
        assert errs == [] and f5xx == [], (errs, f5xx)
        browser.close()
    _record("W8", True, sc.steps, time.monotonic() - t0, f"shorts(3)->fav->crop({meta['width']}x{meta['height']}, {orig_row['plain_size']}->{copy_row['plain_size']}B)")


def pytest_terminal_summary(terminalreporter) -> None:
    """Print the workflow table (pass/fail, clicks + key presses, seconds)."""
    if not WORKFLOW_ROWS:
        return
    terminalreporter.write_sep("-", "KeepPlay workflow table")
    terminalreporter.write_line(f"{'W':<4}{'result':<8}{'steps':>6}{'sec':>8}  detail")
    for row in WORKFLOW_ROWS:
        result = "PASS" if row["passed"] else "FAIL"
        terminalreporter.write_line(
            f"{row['wf']:<4}{result:<8}{row['steps']:>6}{row['sec']:>8.2f}  {row['detail']}"
        )
