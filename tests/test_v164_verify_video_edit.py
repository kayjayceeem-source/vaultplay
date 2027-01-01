"""v1.6.4 result verification: video quick edit.

Audit items: F039 F040 F041 F042 F043 F044 F045 F046 D04.
Outcomes: exported copy probed with ffprobe (duration, streams, display size),
trim inputs, and library ordering from the API.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _decrypt_media, _ffprobe, db_rows, login_ui, make_video, uid, wait_until,
    _launch,
)


def upload_video(api, tmp_path, name, **kw) -> str:
    p = tmp_path / f"{name}.mp4"
    make_video(p, **kw)
    return api.upload(p, "video/mp4")


def open_video_edit(page, mid):
    card = page.locator(f'#mediaGrid [data-media-id="{mid}"]').first
    card.wait_for(state="visible", timeout=10000)
    card.click()
    page.wait_for_selector("#quickLookOverlay", state="visible", timeout=8000)
    page.locator('[data-testid="ql-video-edit"]').click()
    page.wait_for_selector("#qlEditDock", state="visible", timeout=10000)


def trim_values(page) -> tuple[str, str]:
    return (page.locator("#edTrimStartInput").input_value(), page.locator("#edTrimEndInput").input_value())


def set_trim(page, start: str | None, end: str | None):
    if not page.locator("#edTrimStartInput").is_visible():
        page.locator('[data-testid="video-tool-trim"]').click()
    page.locator("#edTrimStartInput").wait_for(state="visible", timeout=5000)
    for sel, val in (("#edTrimStartInput", start), ("#edTrimEndInput", end)):
        if val is None:
            continue
        page.locator(sel).fill(val)
        page.locator(sel).press("Enter")
        page.locator(sel).blur()


def export_copy(page, srv, parent_id: str, out: Path) -> tuple[str, Path]:
    page.locator('[data-testid="video-edit-export"]').click()
    rows = wait_until(
        page,
        lambda: db_rows(srv, "SELECT id, owner_id FROM media_items WHERE parent_media_id = ? AND deleted_at IS NULL", (parent_id,)),
        timeout=60, interval_ms=200, what="edited copy created",
    )
    return rows[0]["id"], _decrypt_media(srv, rows[0]["owner_id"], rows[0]["id"], out)


def parse_t(s: str) -> float:
    s = s.strip()
    parts = s.split(":")
    total = 0.0
    for part in parts:
        total = total * 60 + float(part or 0)
    return total


def test_f039_video_undo_redo_trim_flip_mute(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f039"), dur=6.0)
        page.reload()
        open_video_edit(page, mid)
        initial = trim_values(page)
        set_trim(page, "0:01.0", "0:05.0")
        wait_until(page, lambda: parse_t(trim_values(page)[0]) == pytest.approx(1.0, abs=0.05), what="trim start set")
        trimmed = trim_values(page)
        page.locator('[data-testid="btn-edtoolfliph"]').click()
        page.locator('#edToolMute').click()
        flip_on = page.locator('[data-testid="btn-edtoolfliph"]').get_attribute("class")
        mute_on = page.locator('#edToolMute').get_attribute("class")

        def undo():
            page.keyboard.press("Control+z")

        undo()
        wait_until(page, lambda: page.locator('#edToolMute').get_attribute("class") != mute_on, what="F039: undo mute")
        assert page.locator('[data-testid="btn-edtoolfliph"]').get_attribute("class") == flip_on, "F039: undo mute also reverted flip"
        undo()
        wait_until(page, lambda: page.locator('[data-testid="btn-edtoolfliph"]').get_attribute("class") != flip_on, what="F039: undo flip")
        assert trim_values(page) == trimmed, f"F039: undo flip changed trim {trimmed} -> {trim_values(page)}"
        same = lambda a, b: all(abs(parse_t(x) - parse_t(y)) < 0.05 for x, y in zip(a, b))
        for _ in range(6):
            if same(trim_values(page), initial):
                break
            undo()
            page.wait_for_timeout(150)
        assert same(trim_values(page), initial), f"F039: undo trim restores {initial}, got {trim_values(page)}"
        # Each trim field commit is its own undo step, so redo may take several presses.
        for _ in range(6):
            if same(trim_values(page), trimmed):
                break
            page.keyboard.press("Control+Shift+z")
            page.wait_for_timeout(150)
        assert same(trim_values(page), trimmed), f"F039: redo trim restores {trimmed}, got {trim_values(page)}"

        # Export after redo: muted state was undone, so the copy keeps audio; trim 1..5 -> ~4 s.
        _, out = export_copy(page, srv, mid, tmp_path / "f039_copy.mp4")
        meta = _ffprobe(out)
        assert 3.6 <= meta["duration"] <= 4.4, f"F039: exported duration {meta['duration']}"
        assert meta["has_audio"], "F039: mute undo did not restore audio in export"
        browser.close()


def click_advanced(page, label):
    page.locator("#edMoreBtn").click()
    page.locator("#qlOverflowMenu").get_by_role("button", name=label, exact=False).click()


def test_f040_keyframe_snap_and_lossless_keep_selection(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f040"), dur=8.0)
        page.reload()
        open_video_edit(page, mid)
        set_trim(page, "0:01.5", "0:06.2")
        wait_until(page, lambda: abs(parse_t(trim_values(page)[0]) - 1.5) < 0.05, what="trim set")
        chosen = trim_values(page)
        click_advanced(page, "키프레임 스냅: 꺼짐")
        click_advanced(page, "무손실 컷: 꺼짐")
        page.wait_for_function("() => true")
        assert page.locator("#edKeyframeSnapBtn").get_attribute("aria-pressed") == "true"
        assert page.locator("#edLosslessModeBtn").get_attribute("aria-pressed") == "true"
        assert trim_values(page) == chosen, f"F040: enabling snap/lossless changed selection {chosen} -> {trim_values(page)}"
        _, out = export_copy(page, srv, mid, tmp_path / "f040_copy.mp4")
        meta = _ffprobe(out)
        # Lossless stream copy can only cut on keyframes, so the copy may be longer than
        # the 4.7 s selection, but it must contain it and must not collapse (the old bug
        # produced a 0-0.2 s clip).
        assert meta["duration"] >= 4.7 - 0.15, f"F040: export {meta['duration']:.2f}s shorter than the 4.7s selection"
        assert meta["duration"] <= 8.0 + 0.2, meta
        browser.close()


def test_f041_reset_clears_extra_segments(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f041"), dur=8.0)
        page.reload()
        open_video_edit(page, mid)
        set_trim(page, "0:00.0", "0:02.0")
        click_advanced(page, "현재 구간을 유지 목록에 추가")
        chips = lambda: page.locator("#edSegmentsList .ed-seg-chip").count()
        wait_until(page, lambda: chips() == 1, what="segment added")
        assert page.locator("#edSegmentsList .ed-seg-chip").first.is_visible()
        before = chips()
        page.locator('[data-testid="btn-edtoolreset"]').click()
        if page.locator('#modalLayer [data-testid="confirm-ok"]').is_visible():
            page.locator('#modalLayer [data-testid="confirm-ok"]').click()
        assert before == 1, f"segment not added: {chips()}"
        wait_until(page, lambda: chips() == 0, what=f"F041: reset clears extra segments (before {before})")
        # Exporting the reset (unedited) video is rejected as a no-op; instead add a small
        # trim and export: the result must be the trim only, with no leftover segment.
        set_trim(page, "0:01.0", None)
        _, out = export_copy(page, srv, mid, tmp_path / "f041_copy.mp4")
        meta = _ffprobe(out)
        assert abs(meta["duration"] - 7.0) <= 0.4, f"F041: after reset export is {meta['duration']:.2f}s, expected ~7s"
        browser.close()


def test_f042_all_video_crop_handles_can_be_grabbed(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f042"), dur=4.0)
        page.reload()
        open_video_edit(page, mid)
        page.locator('#edToolCrop').click()
        page.wait_for_selector("#edCropOverlay .ed-crop-box", state="visible", timeout=8000)
        handles = page.evaluate(
            """() => Array.from(document.querySelectorAll('#edCropOverlay .crop-h')).map(e => {
                 const r = e.getBoundingClientRect();
                 const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
                 return {cls: e.className, w: r.width, h: r.height, hit: !!top && (top === e || e.contains(top) || top.contains(e))};
               })"""
        )
        assert len(handles) >= 4, f"F042: expected crop handles, got {handles}"
        bad = [h for h in handles if not h["hit"] or h["w"] < 6 or h["h"] < 6]
        assert not bad, f"F042: crop handles covered or too small: {bad}"
        browser.close()


def test_f043_i_o_keys_set_trim_points(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f043"), dur=8.0)
        page.reload()
        open_video_edit(page, mid)
        video = page.locator("#quickLookOverlay video").first
        page.wait_for_function("() => { const v = document.querySelector('#quickLookOverlay video'); return v && v.readyState >= 1; }", timeout=10000)
        video.evaluate("v => { v.pause(); v.currentTime = 2.0; }")
        page.wait_for_function("() => Math.abs(document.querySelector('#quickLookOverlay video').currentTime - 2.0) < 0.1", timeout=5000)
        page.keyboard.press("i")
        video.evaluate("v => { v.currentTime = 5.0; }")
        page.wait_for_function("() => Math.abs(document.querySelector('#quickLookOverlay video').currentTime - 5.0) < 0.1", timeout=5000)
        page.keyboard.press("o")
        wait_until(page, lambda: abs(parse_t(trim_values(page)[0]) - 2.0) < 0.15 and abs(parse_t(trim_values(page)[1]) - 5.0) < 0.15,
                   what=f"F043: I/O set 2s..5s, got {trim_values(page)}")
        _, out = export_copy(page, srv, mid, tmp_path / "f043_copy.mp4")
        meta = _ffprobe(out)
        assert abs(meta["duration"] - 3.0) <= 0.35, f"F043: export {meta['duration']:.2f}s, expected ~3s"
        browser.close()


def test_f044_two_second_copy_shows_002_in_library(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f044"), dur=6.0)
        page.reload()
        open_video_edit(page, mid)
        set_trim(page, "0:01.0", "0:03.0")
        copy_id, out = export_copy(page, srv, mid, tmp_path / "f044_copy.mp4")
        meta = _ffprobe(out)
        assert abs(meta["duration"] - 2.0) <= 0.2, meta
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        nav_lib = page.locator('[data-testid="nav-library"]')
        nav_lib.click()
        card = page.locator(f'#mediaGrid [data-media-id="{copy_id}"]')
        card.wait_for(state="attached", timeout=10000)
        text = card.inner_text()
        info = api.get(f"/api/media/{copy_id}/info")
        assert "0:02" in text, f"F044: library card shows {text!r}, expected 0:02 (server duration {info.get('duration_sec')})"
        browser.close()


def _bitrate(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=bit_rate", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, check=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return path.stat().st_size * 8 / max(0.1, _ffprobe(path)["duration"])


def test_f045_trim_43_crop_rotate_is_portrait_and_keeps_quality(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        src = tmp_path / f"{uid('f045')}.mp4"
        make_video(src, dur=6.0, size="1280x720")
        mid = api.upload(src, "video/mp4")
        page.reload()
        open_video_edit(page, mid)
        set_trim(page, "0:01.0", "0:04.0")
        page.locator('#edToolCrop').click()
        page.locator('[data-testid="btn-4-3-2"]').click()
        page.locator('#edToolRotate').click()
        _, out = export_copy(page, srv, mid, tmp_path / "f045_copy.mp4")
        meta = _ffprobe(out)
        assert meta["height"] > meta["width"], f"F045: expected portrait result, got {meta['width']}x{meta['height']}"
        ratio = meta["width"] / meta["height"]
        assert abs(ratio - 3 / 4) < 0.03, f"F045: expected 3:4 portrait after 4:3 crop + 90 rotate, got {meta['width']}x{meta['height']}"
        assert abs(meta["duration"] - 3.0) <= 0.35, f"F045: duration {meta['duration']}"
        # The 4:3 crop box starts at 82% of the largest 4:3 area (960x720 -> ~787x590);
        # after rotation ~590x787. Allow that inset but no further downscale.
        assert meta["height"] >= 770 and meta["width"] >= 575, f"F045: resolution lost: {meta['width']}x{meta['height']}"
        src_br, out_br = _bitrate(src), _bitrate(out)
        pixel_ratio = (meta["width"] * meta["height"]) / (1280 * 720)
        assert out_br <= src_br * pixel_ratio * 1.3 + 1, f"F045: output bitrate {out_br:.0f} exceeds cap"
        assert out_br >= src_br * pixel_ratio * 0.35, f"F045: output bitrate {out_br:.0f} far below source {src_br:.0f} (quality loss)"
        browser.close()


def test_f046_quick_edit_has_no_video_blur_and_links_to_studio(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = upload_video(api, tmp_path, uid("f046"), dur=4.0)
        page.reload()
        open_video_edit(page, mid)
        blur_buttons = page.evaluate(
            """() => Array.from(document.querySelectorAll('#qlEditDock button')).filter(b => b.offsetParent !== null && /블러|blur/i.test((b.textContent || '') + (b.getAttribute('data-tip') || '') + (b.getAttribute('aria-label') || ''))).length"""
        )
        assert blur_buttons == 0, "F046: quick edit shows a video blur tool"
        page.locator('[data-testid="video-edit-open-studio"]').click()
        wait_until(page, lambda: page.evaluate("() => { const s = document.getElementById('studioView'); return !!s && !s.hidden; }"), what="F046: studio opens")
        wait_until(page, lambda: page.evaluate("mid => document.getElementById('studioView').innerHTML.length > 0", mid), what="studio rendered")
        browser.close()


def test_d04_video_prev_next_follows_library_order(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = []
        for i, color in enumerate(["red", "green", "blue", "yellow"]):
            ids.append(upload_video(api, tmp_path, uid(f"d04_{i}"), dur=2.0, color=color))
        page.reload()
        page.wait_for_selector('#mediaGrid [data-media-id]', timeout=10000)
        order = api.media_ids(sort="newest")
        videos = [m for m in order if m in ids]
        assert len(videos) == 4
        start = videos[1]
        page.locator(f'#mediaGrid [data-media-id="{start}"]').click()
        page.wait_for_selector("#quickLookOverlay", state="visible", timeout=8000)


        def current_src_id():
            return page.evaluate(
                r"""ids => {
                     const v = document.querySelector('#quickLookOverlay video');
                     const s = (v && (v.currentSrc || v.src)) || '';
                     const m = s.match(/media\/([A-Za-z0-9_-]+)\//);
                     if (m) return m[1];
                     // A previously viewed video can play from the in-memory proxy cache.
                     if (s.startsWith('blob:') && window.VP_MEDIA_CACHE) {
                       return ids.find(id => window.VP_MEDIA_CACHE.getUrl(id) === s) || s;
                     }
                     return s;
                   }""",
                videos,
            )

        seen = [current_src_id()]
        page.keyboard.press("ArrowRight")
        wait_until(page, lambda: current_src_id() != seen[-1], what="next changes video")
        seen.append(current_src_id())
        page.locator('[data-testid="ql-video-next"]').click(force=True)
        wait_until(page, lambda: current_src_id() != seen[-1], what="next button changes video")
        seen.append(current_src_id())
        page.keyboard.press("ArrowLeft")
        wait_until(page, lambda: current_src_id() != seen[-1], what="prev changes video")
        seen.append(current_src_id())
        idx = videos.index(start)
        expected = [videos[idx], videos[idx + 1], videos[idx + 2], videos[idx + 1]]
        assert seen == expected, f"D04: navigation {seen} != library order {expected} (order {videos})"
        browser.close()
