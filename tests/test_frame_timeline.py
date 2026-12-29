"""FrameTimeline shared rendering and quick-trim interactions on synthetic media."""
import pytest

from test_shorts_ui import shorts, shorts_browser  # noqa: F401


def seconds(text):
    value = 0.0
    raw = text.strip().split()[-1]
    for part in raw.split(":"):
        value = value * 60 + float(part)
    return value


def open_editor(s, viewer):
    page = s.page
    hint = s.loc("shorts-hint-dismiss")
    if hint.is_visible():
        hint.click()
    if viewer == "shorts":
        s.click("shorts-edit")
    else:
        s.click("shorts-back")
        page.locator('[data-testid="nav-library"]').click()
        page.locator("#mediaGrid .media-card").first.click()
        page.locator("#qlPlayControls").wait_for(state="visible")
        page.locator("#qlEnterEditBtn").click()
    page.locator("#qlEditDock").wait_for(state="visible")
    page.wait_for_function("() => document.getElementById('qlVideoEl').readyState >= 2")
    page.locator("#qlVideoEl").evaluate("v => { v.pause(); v.muted = true; }")
    assert page.locator('#edTimelineViewport[data-uk-component="FrameTimeline"]').count() == 1


def set_range(page, start, end):
    for selector, value in (("#edTrimStartInput", start), ("#edTrimEndInput", end)):
        field = page.locator(selector)
        field.fill(str(value))
        field.press("Enter")
        field.evaluate("el => el.blur()")


def position(page):
    return page.locator("#qlVideoEl").evaluate("v => v.currentTime")


@pytest.mark.parametrize("viewer", ["shorts", "quickview"])
def test_trim_handle_frame_and_second_steps(shorts, viewer):
    page = shorts.page
    open_editor(shorts, viewer)
    set_range(page, 2, 8)
    start = page.locator("#edTrimStartHandle")
    end = page.locator("#edTrimEndHandle")
    tip = page.locator('[data-testid="frame-timeline-time-tip"]')

    start.click()
    start.focus()
    assert tip.is_visible()
    assert seconds(tip.inner_text()) == pytest.approx(2, abs=0.001)

    # The fixture video is 24 fps: repeated steps must not accumulate drift.
    for i in range(1, 25):
        page.keyboard.press("ArrowRight")
        assert position(page) == pytest.approx(2 + i / 24, abs=0.00001), i
    page.keyboard.press("Shift+ArrowRight")
    assert position(page) == pytest.approx(4, abs=0.00001)
    page.keyboard.press("Shift+ArrowLeft")
    page.keyboard.press("ArrowLeft")
    assert position(page) == pytest.approx(3 - 1 / 24, abs=0.00001)
    assert seconds(tip.inner_text()) == pytest.approx(3 - 1 / 24, abs=0.001)

    end.focus()
    page.keyboard.press("ArrowLeft")
    assert position(page) == pytest.approx(8 - 1 / 24, abs=0.00001)
    page.keyboard.press("Shift+ArrowLeft")
    assert position(page) == pytest.approx(7 - 1 / 24, abs=0.00001)
    page.keyboard.press("Shift+ArrowRight")
    page.keyboard.press("ArrowRight")
    assert position(page) == pytest.approx(8, abs=0.00001)

    # Grabbing a handle also enables stepping while the pointer is held.
    box = end.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    try:
        end.evaluate("el => el.blur()")
        page.keyboard.press("ArrowLeft")
        assert position(page) == pytest.approx(8 - 1 / 24, abs=0.00001)
        assert tip.is_visible()
    finally:
        page.mouse.up()

    set_range(page, 0, 1)
    start.focus()
    page.keyboard.press("ArrowLeft")
    assert seconds(page.locator("#edTrimStartInput").input_value()) == 0
    for _ in range(24):
        page.keyboard.press("ArrowRight")
    assert position(page) == pytest.approx(1 - 1 / 24, abs=0.00001)

    end.focus()
    end.evaluate("el => el.blur()")
    assert tip.is_hidden()
    for control in ("#edToolTrim", "#edToolCrop", "#edToolRotate", "#edToolFlipH", "#edToolMute", "#qlSpeedBtn", "#edExportBtn", "#edOpenStudioBtn"):
        assert page.locator(control).is_visible(), control
    for control in ("#edToolColor", "#edToolCapture", "#edToolExtractAudio", "#edSaveOverwriteBtn", "#edAddSegmentBtn"):
        assert page.locator(control).is_hidden(), control


@pytest.mark.parametrize("viewer,rate", [("shorts", 1), ("quickview", 2)])
def test_trim_preview_loops_only_selected_range(shorts, viewer, rate):
    page = shorts.page
    open_editor(shorts, viewer)
    set_range(page, 2, 3)
    page.evaluate("""rate => {
      const v = document.getElementById('qlVideoEl');
      v.pause();
      v.currentTime = 0.5;
      v.playbackRate = rate;
      const log = window.trimSamples = {samples: [], loops: 0};
      let previous = null;
      function record() {
        if (v.paused) return;
        const t = v.currentTime;
        log.samples.push(t);
        if (previous !== null && t < previous - 0.2) log.loops++;
        previous = t;
      }
      log.record = record;
      v.addEventListener('timeupdate', record);
      v.addEventListener('seeking', record);
      function frame() { record(); if (!log.done) requestAnimationFrame(frame); }
      requestAnimationFrame(frame);
    }""", rate)

    page.locator("#qlPlayPauseBtn").click()
    page.wait_for_function("() => window.trimSamples.loops >= 3", timeout=10000)
    log = page.evaluate("""() => {
      const log = window.trimSamples;
      log.done = true;
      const v = document.getElementById('qlVideoEl');
      v.removeEventListener('timeupdate', log.record);
      v.removeEventListener('seeking', log.record);
      v.pause();
      return {samples:log.samples, loops:log.loops};
    }""")
    assert len(log["samples"]) > 3
    # The media clock can advance between rendered frames; half a second would be a real leak.
    assert min(log["samples"]) >= 2 - 0.001, log
    assert max(log["samples"]) <= 3 + 0.12, log

    # Starting beyond the end also returns to the selected beginning.
    page.locator("#qlVideoEl").evaluate("v => { v.currentTime = 6; }")
    page.locator("#qlPlayPauseBtn").click()
    page.wait_for_function("() => { const v=document.getElementById('qlVideoEl'); return !v.paused && v.currentTime >= 2 && v.currentTime < 3; }")
    page.locator("#qlPlayPauseBtn").click()
    page.wait_for_function("() => document.getElementById('qlVideoEl').paused")


def test_trim_loop_restarts_at_end_of_video_and_stops_after_exit(shorts):
    page = shorts.page
    open_editor(shorts, "quickview")
    set_range(page, 19, 20)
    page.locator("#qlVideoEl").evaluate("v => { v.currentTime = 19.6; }")
    page.locator("#qlPlayPauseBtn").click()
    page.wait_for_function("""() => {
      const v = document.getElementById('qlVideoEl');
      if (v.currentTime > 19.9) window.reachedEnd = true;
      return window.reachedEnd && !v.paused && v.currentTime >= 19 && v.currentTime < 19.8;
    }""", timeout=10000)

    page.locator("#qlVideoEl").evaluate("v => v.pause()")
    page.locator("#edMoreBtn").click()
    page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
    discard = page.get_by_role("button", name="버리기", exact=True)
    try:
        discard.wait_for(state="visible", timeout=500)
        discard.click()
    except Exception:
        pass
    page.locator("#quickLookOverlay.editing-mode").wait_for(state="hidden")
    page.locator("#qlVideoEl").evaluate("v => { v.currentTime = 2; }")
    page.locator("#qlPlayPauseBtn").click()
    page.wait_for_function("() => { const v=document.getElementById('qlVideoEl'); return !v.paused && v.currentTime > 2.1; }")
    page.locator("#qlVideoEl").evaluate("v => v.pause()")
