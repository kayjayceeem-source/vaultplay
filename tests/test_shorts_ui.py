"""Shorts UI: real pointer actions and resulting media state on an isolated mock."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from test_v161_d_behavior_extra import _Server, _launch, _login_upload

INDEX = Path(__file__).resolve().parent.parent / "app" / "static" / "index.html"
VIDEO = "document.querySelector('#shortsView video.shorts-video.active')"

SHORTS_CONTROLS = {
    "shorts-back", "shorts-overlay-play", "shorts-volume", "shorts-notes", "shorts-play", "shorts-resume",
    "shorts-seek", "shorts-fav", "shorts-edit", "shorts-info", "shorts-mute", "shorts-more",
    "shorts-prev", "shorts-next", "shorts-info-close", "shorts-open-full", "shorts-collection",
    "shorts-more-close", "shorts-video-a", "shorts-video-b",
}


def shorts_entrypoints(html: str | None = None) -> set[str]:
    text = INDEX.read_text(encoding="utf-8") if html is None else html
    section = re.search(r'<section id="shortsView".*?</section>', text, re.S)
    assert section, "Shorts view is missing"
    found = set()
    for tag in re.findall(r"<(?:button|input|a|video|summary)\b[^>]*>", section.group(0), re.S):
        tid = re.search(r'data-testid="([^"]+)"', tag)
        assert tid, f"Shorts control without data-testid: {tag}"
        found.add(tid.group(1))
    return found


def test_shorts_coverage_gate_lists_every_control():
    assert shorts_entrypoints() == SHORTS_CONTROLS


@pytest.fixture(scope="module")
def shorts_browser(tmp_path_factory):
    from playwright.sync_api import sync_playwright

    tmp = tmp_path_factory.mktemp("shorts-ui")
    paths = []
    for i, color in enumerate(("red", "green", "blue")):
        path = tmp / f"sample-{i}.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            f"color=c={color}:s=360x640:r=24:d=20",
            "-f", "lavfi", "-i", f"sine=frequency={440 + i * 80}:duration=20",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(path),
        ], check=True, timeout=60)
        paths.append(path)

    (tmp / "server").mkdir()
    with _Server(tmp / "server") as srv, sync_playwright() as p:
        browser = _launch(p)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, timezone_id="America/New_York")
        page = ctx.new_page()
        page.set_default_timeout(8000)
        csrf, ids = _login_upload(page, srv.base, [(x, "video/mp4") for x in paths])
        yield {"srv": srv, "page": page, "ctx": ctx, "ids": ids, "csrf": csrf}
        browser.close()


class Shorts:
    def __init__(self, env):
        self.env = env
        self.page = env["page"]
        self.clicked: set[str] = set()

    def loc(self, tid):
        return self.page.locator(f'[data-testid="{tid}"]')

    def wake(self):
        self.page.mouse.move(310, 820)
        self.page.mouse.move(320, 825)
        self.page.wait_for_function("() => !document.getElementById('shortsView').classList.contains('shorts-idle')")

    def click(self, tid):
        if self.page.locator("#shortsView").is_visible():
            self.wake()
        self.loc(tid).click()
        self.clicked.add(tid)

    def state(self):
        return self.page.evaluate("""() => {
            const v = document.querySelector('#shortsView video.shorts-video.active');
            return v ? {id:v.dataset.mediaId, paused:v.paused, muted:v.muted, time:v.currentTime, duration:v.duration} : null;
        }""")

    def wait_video(self, condition: str):
        self.page.wait_for_function(f"() => {{ const v={VIDEO}; return v && ({condition}); }}")

    def position(self, text):
        """Wait for the video shown when this point in the shuffled history was first reached."""
        index = int(text.split("/")[0]) - 1
        if index < len(self.history):
            self.page.wait_for_function(
                "(id) => { const v=document.querySelector('#shortsView video.active'); return v && v.dataset.mediaId === id; }",
                arg=self.history[index],
            )
        else:
            self.page.wait_for_function(
                "(ids) => { const v=document.querySelector('#shortsView video.active'); return v && v.dataset.mediaId && !ids.includes(v.dataset.mediaId); }",
                arg=self.history,
            )
            self.history.append(self.state()["id"])

    def item(self, mid=None):
        mid = mid or self.state()["id"]
        srv = self.env["srv"]
        data = self.page.request.get(f"{srv.base}/api/media/{mid}").json()
        return data.get("item") or data.get("media") or data

    def open(self):
        self.page.locator('[data-testid="nav-shorts"]').click()
        self.loc("shorts-next").wait_for(state="visible")
        self.wait_video("!v.paused && v.currentTime > 0")
        self.history = [self.state()["id"]]


@pytest.fixture()
def shorts(shorts_browser):
    page = shorts_browser["page"]
    page.goto(shorts_browser["srv"].base, wait_until="networkidle")
    page.wait_for_function("() => document.querySelectorAll('#mediaGrid [data-testid=\"media-card\"]').length >= 3")
    errors = []

    def console(msg):
        if msg.type == "error":
            errors.append(msg.text)

    page.on("console", console)
    def pageerror(e):
        errors.append(str(e))

    page.on("pageerror", pageerror)
    s = Shorts(shorts_browser)
    s.open()
    yield s
    page.remove_listener("console", console)
    page.remove_listener("pageerror", pageerror)
    assert errors == [], errors


def test_shorts_controls_help_removed_and_tooltips(shorts):
    s, page = shorts, shorts.page
    assert page.locator("#shortsHint, #shortsHelpBtn, #shortsReplayHintBtn").count() == 0
    assert "조작 안내" not in page.locator("#shortsView").inner_text()
    assert s.loc("shorts-date").inner_text().strip()
    s.position("1 / 3")
    assert page.locator("#shortsPosition, [data-testid='shorts-position']").count() == 0
    assert s.loc("shorts-prev").is_disabled()

    for tid, key in (
        ("shorts-fav", "F"), ("shorts-edit", "E"), ("shorts-info", "I"),
        ("shorts-mute", "M"), ("shorts-play", "Space"), ("shorts-next", "↓"),
    ):
        s.wake()
        s.loc(tid).hover()
        tip = s.loc(tid).evaluate("""el => {
            const c=getComputedStyle(el,'::after');
            return {text:el.getAttribute('data-uk-tip'), content:c.content};
        }""")
        assert key in tip["text"] and key in tip["content"]

    s.click("shorts-back")
    page.locator("#libraryView").wait_for(state="visible")
    assert page.evaluate("() => [...document.querySelectorAll('#shortsView video')].every(v => v.paused)")
    s.open()
    s.click("shorts-more")
    assert page.locator("#shortsMoreLayer").is_visible()
    s.click("shorts-more-close")
    assert page.locator("#shortsMoreLayer").is_hidden()


def test_shorts_navigation_playback_seek_favorite_and_mute(shorts):
    s, page = shorts, shorts.page
    first = s.state()["id"]
    s.click("shorts-next")
    s.position("2 / 3")
    second = s.state()["id"]
    assert second != first
    s.click("shorts-prev")
    s.position("1 / 3")
    assert s.state()["id"] == first

    page.keyboard.press("ArrowDown")
    s.position("2 / 3")
    page.keyboard.press("ArrowUp")
    s.position("1 / 3")

    s.click("shorts-play")
    s.wait_video("v.paused")
    assert s.loc("shorts-resume").is_visible()
    s.click("shorts-resume")
    s.wait_video("!v.paused")

    active = page.evaluate(f"() => {VIDEO}.dataset.testid")
    assert active
    s.click(active)
    s.wait_video("v.paused")
    other_ids = []
    s.click("shorts-next")
    s.position("2 / 3")
    s.wait_video("!v.paused")
    for tid in ("shorts-video-a", "shorts-video-b"):
        if tid != active:
            other_ids.append(tid)
    s.click(other_ids[0])
    s.wait_video("v.paused")

    # Chromium does not expose computed styles for slider pseudo-elements; inspect pixels.
    import io
    from PIL import Image

    s.wake()
    slider_box = s.loc("shorts-seek").bounding_box()
    pixels = Image.open(io.BytesIO(page.screenshot(clip=slider_box))).convert("RGB")
    colors = {color for _, color in pixels.getcolors(pixels.width * pixels.height)}
    background = pixels.getpixel((0, 0))
    distinct = [c for c in colors if sum(abs(c[i] - background[i]) for i in range(3)) > 100]
    assert distinct, "seek slider track is not visible"

    # Click the middle of the seek bar while paused and verify the actual media time.
    s.wake()
    box = s.loc("shorts-seek").bounding_box()
    page.mouse.click(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5)
    s.clicked.add("shorts-seek")
    s.wait_video("Math.abs(v.currentTime - 10) < 1.5")
    page.wait_for_function("() => document.getElementById('shortsElapsed').textContent === '0:10' || document.getElementById('shortsElapsed').textContent === '0:09'")
    s.wake()
    box = s.loc("shorts-seek").bounding_box()
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] * 0.5, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.25, y, steps=5)
    page.mouse.up()
    s.wait_video("Math.abs(v.currentTime - 5) < 1.5")

    # Move focus away from the slider so global shortcuts are used.
    page.evaluate("() => document.activeElement && document.activeElement.blur()")
    page.keyboard.press("ArrowRight")
    s.wait_video("Math.abs(v.currentTime - 10) < 1.5")
    page.keyboard.press("Space")
    s.wait_video("!v.paused")
    page.keyboard.press("Space")
    s.wait_video("v.paused")

    mid = s.state()["id"]
    initial = bool(s.item(mid)["favorite"])

    def favorite_action(action, expected):
        with page.expect_response(lambda r: r.request.method == "PATCH" and f"/api/media/{mid}" in r.url) as response:
            action()
        assert response.value.ok
        assert bool(s.item(mid)["favorite"]) is expected
        assert s.loc("shorts-fav").get_attribute("aria-pressed") == str(expected).lower()

    favorite_action(lambda: s.click("shorts-fav"), not initial)
    favorite_action(lambda: page.keyboard.press("f"), initial)

    muted = s.state()["muted"]
    s.click("shorts-mute")
    s.wait_video(f"v.muted === {str(not muted).lower()}")
    assert s.loc("shorts-mute").get_attribute("aria-pressed") == str(not muted).lower()
    page.keyboard.press("m")
    s.wait_video(f"v.muted === {str(muted).lower()}")

    # End of a shuffled cycle starts a new cycle with a different video.
    s.click("shorts-next")
    s.position("3 / 3")
    last = s.state()["id"]
    s.click("shorts-next")
    s.page.wait_for_function(
        "(id) => { const v=document.querySelector('#shortsView video.active'); return v && v.dataset.mediaId !== id; }",
        arg=last,
    )
    assert s.state()["id"] != last


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_shorts_dialogs_idle_and_theme_contrast(shorts, theme):
    s, page = shorts, shorts.page
    page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
    verify_contrast(page)

    item = s.item()
    s.click("shorts-info")
    info = s.loc("shorts-info-list")
    info.wait_for(state="visible")
    assert "360×640" in info.inner_text()
    assert "0:20" in info.inner_text()
    assert s.loc("shorts-title").inner_text() == item["title"]
    assert item["title"] not in info.inner_text()
    verify_contrast(page)
    s.click("shorts-info-close")
    assert page.locator("#shortsInfoLayer").is_hidden()

    s.click("shorts-info")
    page.mouse.click(275, 850)
    page.locator("#shortsInfoLayer").wait_for(state="hidden")
    s.click("shorts-more")
    page.mouse.click(275, 850)
    page.locator("#shortsMoreLayer").wait_for(state="hidden")
    for tid, layer in (("shorts-info", "shortsInfoLayer"), ("shorts-more", "shortsMoreLayer")):
        s.click(tid)
        page.keyboard.press("Escape")
        page.locator(f"#{layer}").wait_for(state="hidden")
        assert page.locator("#shortsView").is_visible()

    s.click("shorts-more")
    s.click("shorts-more-close")
    assert page.locator("#shortsMoreLayer").is_hidden()

    # Release any focus that could represent keyboard navigation.
    page.evaluate("() => document.activeElement && document.activeElement.blur()")
    s.wake()
    start = page.evaluate("() => performance.now()")
    page.wait_for_function("() => document.getElementById('shortsView').classList.contains('shorts-idle')", timeout=5000)
    elapsed = page.evaluate("() => performance.now()") - start
    assert 2000 <= elapsed <= 4500
    page.wait_for_function("""() => [...document.querySelectorAll('#shortsView .shorts-auto-fade')]
        .every(el => getComputedStyle(el).opacity === '0')""")
    s.wake()
    page.wait_for_function("""() => [...document.querySelectorAll('#shortsView .shorts-auto-fade')]
        .every(el => Number(getComputedStyle(el).opacity) >= 0.8)""")

    for tid in ("shorts-back", "shorts-fav", "shorts-next", "shorts-seek"):
        box = s.loc(tid).bounding_box()
        assert box and box["x"] >= 0 and box["y"] >= 0
        assert box["x"] + box["width"] <= 1440 and box["y"] + box["height"] <= 900

    # When paused, controls remain available to resume playback.
    s.click("shorts-play")
    page.wait_for_timeout(2700)
    assert not page.locator("#shortsView").evaluate("el => el.classList.contains('shorts-idle')")


def verify_contrast(page):
    # Theme changes animate colors; measure only the settled state.
    page.wait_for_function("""() => document.getAnimations().every(a =>
        !(a instanceof CSSTransition) || a.playState !== 'running')""")
    results = page.evaluate(r"""() => {
      const canvas=document.createElement('canvas'); canvas.width=canvas.height=1;
      const ctx=canvas.getContext('2d',{willReadFrequently:true});
      const parse = c => {
        ctx.clearRect(0,0,1,1); ctx.fillStyle=c; ctx.fillRect(0,0,1,1);
        const n=ctx.getImageData(0,0,1,1).data;
        return {r:n[0],g:n[1],b:n[2],a:n[3]/255};
      };
      const lum = c => {
        const f = x => { x/=255; return x<=0.04045 ? x/12.92 : Math.pow((x+0.055)/1.055,2.4); };
        return .2126*f(c.r)+.7152*f(c.g)+.0722*f(c.b);
      };
      const out=[];
      for (const el of document.querySelectorAll('#shortsView .uk-player-label, #shortsView .uk-player-title, #shortsView .shorts-date, #shortsView .shorts-heading, #shortsView .shorts-time, #shortsView .shorts-hint h2, #shortsView .shorts-hint dt, #shortsView .shorts-hint dd, #shortsView .shorts-hint-note, #shortsView .shorts-info-list dt, #shortsView .shorts-info-list dd')) {
        if (!el.getClientRects().length || el.closest(':disabled')) continue;
        const layers=[];
        for(let bgEl=el;bgEl;bgEl=bgEl.parentElement) {
          const c=parse(getComputedStyle(bgEl).backgroundColor);
          layers.push(c);
          if(c.a===1) break;
        }
        let bg=layers.length && layers[layers.length-1].a===1 ? layers.pop() : {r:255,g:255,b:255,a:1};
        for(const c of layers.reverse()) {
          bg={r:c.r*c.a+bg.r*(1-c.a),g:c.g*c.a+bg.g*(1-c.a),b:c.b*c.a+bg.b*(1-c.a),a:1};
        }
        const fg=parse(getComputedStyle(el).color);
        const a=lum(fg), b=lum(bg);
        out.push({text:el.textContent.trim(),ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)});
      }
      return out;
    }""")
    assert results
    assert [r for r in results if r["ratio"] < 4.5] == []


def test_shorts_edit_full_view_collection_and_logout(shorts):
    s, page = shorts, shorts.page
    mid = s.state()["id"]

    s.click("shorts-edit")
    page.locator('[data-testid="video-tool-crop"]').wait_for(state="visible")
    s.wait_video("v.paused")
    page.locator("#edMoreBtn").click()
    page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
    page.locator("#quickLookOverlay").wait_for(state="hidden")
    assert page.locator("#shortsView").is_visible()

    s.click("shorts-more")
    s.click("shorts-open-full")
    page.locator('[data-testid="ql-video-edit"]').wait_for(state="visible")
    assert page.locator("#shortsMoreLayer").is_hidden()
    assert page.locator('[data-testid="video-tool-crop"]').is_hidden()

    # The underlying Shorts player must not react to keys in the full viewer.
    before = s.state()["id"]
    page.keyboard.press("ArrowUp")
    assert s.state()["id"] == before
    page.keyboard.press("Escape")
    page.locator("#quickLookOverlay").wait_for(state="hidden")

    s.click("shorts-more")
    s.click("shorts-collection")
    page.locator("#modalLayer").wait_for(state="visible")
    rows = page.locator("#modalCard .col-pick-row")
    rows.first.wait_for(state="visible")
    collections_before = set(s.item(mid)["collection_ids"])
    # All uploaded samples may already belong to the default collection.
    # Toggling that collection verifies that the action targets this Short.
    rows.first.click()
    page.locator("#modalLayer").wait_for(state="hidden")
    deadline_changed = False
    for _ in range(40):
        if set(s.item(mid)["collection_ids"]) != collections_before:
            deadline_changed = True
            break
        page.wait_for_timeout(100)
    assert deadline_changed

    s.click("shorts-info")
    # The app exposes logout in the sidebar. Escape first would close only the dialog.
    # Send the same cross-tab signal used by another tab logging out.
    page.evaluate("""() => {
      const c = new BroadcastChannel('kp-session');
      c.postMessage({kind:'logout', userId:null});
      c.close();
    }""")
    page.locator('[data-testid="login-submit"]').wait_for(state="visible")
    assert page.locator("#shortsInfoList").text_content() == ""
    assert page.locator("#shortsDate").text_content() == ""



def test_shorts_inline_edit_crop_save_and_return(shorts):
    import os
    import time

    s, page = shorts, shorts.page
    s.click("shorts-next")
    s.position("2 / 3")
    page.wait_for_function("""() => document.getElementById('shortsView').getAnimations({subtree:true})
        .every(a => a instanceof CSSTransition)""")
    mid = s.state()["id"]
    original = s.item(mid)

    def snapshot():
        return page.evaluate("""() => {
          const v=document.querySelector('#shortsView video.active');
          return {id:v.dataset.mediaId,time:v.currentTime,paused:v.paused,
                  url:location.href,history:history.length,marker:window.__inlineMarker};
        }""")

    def returned(before, playing=True):
        page.locator("#quickLookOverlay").wait_for(state="hidden")
        assert page.locator("#shortsView").is_visible()
        assert page.locator("#shortsView #quickLookOverlay").count() == 0
        after = page.evaluate("""() => {
          const v=document.querySelector('#shortsView video.active');
          return {id:v.dataset.mediaId,time:v.currentTime,url:location.href,
                  history:history.length,marker:window.__inlineMarker};
        }""")
        assert after["id"] == mid
        assert abs(after["time"] - before["time"]) < 0.35, (before, after)
        assert (after["url"], after["history"], after["marker"]) == (
            before["url"], before["history"], before["marker"])
        s.wait_video("!v.paused" if playing else "v.paused")

    page.evaluate("""() => {
      window.__inlineMarker='same-page';
      document.querySelector('#shortsView video.active').currentTime=4;
    }""")
    page.wait_for_function("""() => {
      const v=document.querySelector('#shortsView video.active');
      return v.currentTime>=4 && !v.seeking;
    }""")

    # Cancel a dirty crop: discard confirmation returns directly to Shorts.
    s.click("shorts-edit")
    s.loc("video-tool-crop").wait_for(state="visible")
    paused = snapshot()
    assert paused["paused"]
    assert page.locator("#shortsView #quickLookOverlay").is_visible()
    s.loc("video-tool-crop").click()
    page.keyboard.press("ArrowDown")
    assert s.state()["id"] == mid
    s.loc("btn-1-1-2").click()
    page.locator("#edMoreBtn").click()
    page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
    discard = page.get_by_role("button", name="버리기", exact=True)
    discard.wait_for(state="visible")
    discard.click()
    returned(paused)

    # Escape closes an unchanged editor. A previously paused Short stays paused.
    s.click("shorts-play")
    s.wait_video("v.paused")
    s.click("shorts-edit")
    s.loc("video-tool-crop").wait_for(state="visible")
    paused2 = snapshot()
    page.keyboard.press("Escape")
    returned(paused2, playing=False)
    s.click("shorts-resume")
    s.wait_video("!v.paused")

    s.click("shorts-edit")
    s.loc("video-tool-crop").wait_for(state="visible")
    paused3 = snapshot()
    assert paused3["paused"]
    page.wait_for_function("""() => {
      const v=document.getElementById('qlVideoEl');
      return v.readyState>=2 && v.paused && Math.abs(v.currentTime-
        document.querySelector('#shortsView video.active').currentTime)<0.35;
    }""")
    s.loc("video-tool-crop").click()
    s.loc("btn-1-1-2").click()
    assert s.loc("video-edit-open-studio").is_visible()
    assert "편집실에서 열기" in s.loc("video-edit-open-studio").inner_text()
    if os.environ.get("KP_SHORTS_EDIT_SCREENSHOT"):
        page.mouse.move(310, 200)
        page.screenshot(path=os.environ["KP_SHORTS_EDIT_SCREENSHOT"], animations="disabled")
    s.loc("video-edit-export").click()
    returned(paused3)

    deadline = time.monotonic() + 20
    copies = []
    while time.monotonic() < deadline:
        response = page.request.get(s.env["srv"].base + "/api/media")
        assert response.ok, response.text()
        data = response.json()
        items = data if isinstance(data, list) else data.get("items", data.get("media", []))
        copies = [m for m in items if m.get("parent_media_id") == mid]
        if copies:
            break
        page.wait_for_timeout(250)
    assert len(copies) == 1, copies
    assert abs(copies[0]["width"] - copies[0]["height"]) <= 4
    assert s.item(mid)["width"] == original["width"]
    assert s.item(mid)["height"] == original["height"]
    assert page.locator("#shortsView").is_visible()
    assert s.state()["id"] == mid

    # The full Studio remains available through the explicit link.
    s.click("shorts-edit")
    s.loc("video-edit-open-studio").wait_for(state="visible")
    s.loc("video-edit-open-studio").click()
    page.locator("#studioView").wait_for(state="visible")
    assert page.locator("#quickLookOverlay").is_hidden()
    assert page.evaluate("() => [...document.querySelectorAll('#shortsView video')].every(v=>v.paused)")

def test_shorts_every_control_has_real_click_coverage():
    """Static extension of the coverage gate: every Shorts control is exercised above."""
    source = Path(__file__).read_text(encoding="utf-8")
    # Tests also loop over explicit pairs for the dialogs and video elements.
    indirect = {"shorts-video-a", "shorts-video-b"}
    used = set(re.findall(r'["\'](shorts-[a-z-]+)["\']', source.split('@pytest.fixture(scope="module")', 1)[1]))
    missing = shorts_entrypoints() - used - indirect
    assert not missing, f"Shorts controls without a behavior test: {sorted(missing)}"


START_SAMPLING = r"""() => {
  const frame=document.getElementById('shortsFrame');
  const initial=document.querySelector('#shortsView video.active');
  const firstId=initial.dataset.mediaId;
  const next=[...document.querySelectorAll('#shortsView video')].find(v=>!v.classList.contains('active'));
  window.__scrollTest={samples:[],done:false,reloads:0,shown:[],seekResets:[]};
  let switched=false;
  const onLoad=()=>{ if(!switched) window.__scrollTest.reloads++; };
  next.addEventListener('loadstart',onLoad);
  const observer=new MutationObserver(()=>{
    const v=document.querySelector('#shortsView video.active');
    const id=v && v.dataset.mediaId;
    const shown=window.__scrollTest.shown;
    if(id && shown[shown.length-1]!==id) {
      shown.push(id);
      const seek=document.getElementById('shortsSeek');
      window.__scrollTest.seekResets.push({
        id,
        value:Number(seek.value),
        progress:seek.style.getPropertyValue('--uk-player-progress-value'),
        elapsed:document.getElementById('shortsElapsed').textContent
      });
    }
  });
  observer.observe(frame,{subtree:true,attributes:true,attributeFilter:['class','data-media-id','hidden']});
  const start=performance.now();
  let settled=0;
  function layer(el) {
    const c=getComputedStyle(el);
    const m=c.transform==='none' ? null : new DOMMatrixReadOnly(c.transform);
    return {opacity:Number(c.opacity),y:m ? m.m42 : 0};
  }
  function controlState(el) {
    const r=el.getBoundingClientRect();
    const c=getComputedStyle(el);
    const m=c.transform==='none' ? null : new DOMMatrixReadOnly(c.transform);
    let opacity=1;
    for(let node=el;node;node=node.parentElement) {
      opacity*=Number(getComputedStyle(node).opacity);
    }
    return {
      opacity,
      x:m ? m.m41 : 0,
      y:m ? m.m42 : 0,
      rect:[r.x,r.y,r.width,r.height],
      visibility:c.visibility
    };
  }
  function sample() {
    const v=document.querySelector('#shortsView video.active');
    if(v && v.dataset.mediaId!==firstId && !switched) {
      switched=true;
      next.removeEventListener('loadstart',onLoad);
    }
    const r=frame.getBoundingClientRect();
    const animations=document.getElementById('shortsView').getAnimations({subtree:true})
      .filter(a=>!(a instanceof CSSTransition));
    window.__scrollTest.samples.push({
      ...layer(v),
      id:v.dataset.mediaId,
      preloaded:v===next,
      height:frame.offsetHeight,
      frame:[r.x,r.y,r.width,r.height].map(Math.round),
      controls:['#shortsBackBtn','.shorts-playback','#shortsSeek','.shorts-side-actions','.shorts-navigation']
        .map(sel=>controlState(document.querySelector('#shortsView '+sel))),
      animations:animations.map(a=>({
        video:a.effect.target.tagName==='VIDEO',
        duration:a.effect.getTiming().duration,
        easing:a.effect.getTiming().easing,
        start:a.startTime,
        properties:[...new Set(a.effect.getKeyframes().flatMap(k=>Object.keys(k)))]
          .filter(k=>!['offset','computedOffset','easing','composite'].includes(k)).sort()
      }))
    });
    if(switched && animations.length===0) settled++;
    if(settled>=2 || performance.now()-start>2500) {
      observer.disconnect();
      next.removeEventListener('loadstart',onLoad);
      window.__scrollTest.done=true;
    } else requestAnimationFrame(sample);
  }
  requestAnimationFrame(sample);
}"""


def settled(s):
    s.page.wait_for_function("""() => document.getElementById('shortsView')
        .getAnimations({subtree:true}).every(a => a instanceof CSSTransition || a.playState !== 'running' && a.playState !== 'pending')""")


def collect_transition(s, action):
    page = s.page
    settled(s)
    page.evaluate(START_SAMPLING)
    action()
    page.wait_for_function("() => window.__scrollTest.done")
    settled(s)
    return page.evaluate("window.__scrollTest")


def assert_scroll(result, first, direction):
    samples = result["samples"]
    outgoing = [x for x in samples if x["id"] == first]
    incoming = [x for x in samples if x["id"] != first]
    assert incoming, samples
    out_mid = [x for x in outgoing if 0.02 < x["opacity"] < 0.98]
    in_mid = [x for x in incoming if 0.02 < x["opacity"] < 0.98]
    assert out_mid and in_mid, samples
    for x in out_mid:
        assert x["y"] * direction < 0, x
    for x in in_mid:
        assert x["y"] * direction > 0, x
    for x in out_mid + in_mid:
        assert abs(x["y"]) <= x["height"] * 0.18, x
        expected = x["height"] * 0.15 * (1 - x["opacity"])
        assert abs(abs(x["y"]) - expected) < 2, x
    # Only the video moves or fades; every control keeps its position and opacity.
    for x in samples:
        for control, initial in zip(x["controls"], samples[0]["controls"], strict=True):
            # Glass controls may be translucent at rest, but transitions must not fade them.
            assert control["opacity"] >= 0.8, x
            assert abs(control["opacity"] - initial["opacity"]) < 0.01, x
            assert control["visibility"] == "visible", x
            assert abs(control["x"]) < 0.1 and abs(control["y"]) < 0.1, x
            assert all(abs(a - b) <= 0.5 for a, b in zip(control["rect"], initial["rect"], strict=True)), x
    assert result["seekResets"], result
    for reset in result["seekResets"]:
        assert reset["value"] == 0, reset
        assert reset["progress"] == "0.00%", reset
        assert reset["elapsed"] == "0:00", reset
    for x in samples:
        anims = x["animations"]
        if not anims:
            continue
        assert all(a["video"] for a in anims), x
        assert len({a["duration"] for a in anims}) == 1, x
        assert len({a["easing"] for a in anims}) == 1, x
        assert anims[0]["duration"] == (120 if x["id"] == first else 180), x
        assert all(a["properties"] == ["opacity", "transform"] for a in anims), x
        starts = [a["start"] for a in anims if a["start"] is not None]
        if starts:
            assert max(starts) - min(starts) < 1, x
        assert x["frame"] == samples[0]["frame"], x
    last = samples[-1]
    assert last["opacity"] == 1 and abs(last["y"]) < 0.1, last
    assert all(abs(c["opacity"] - initial["opacity"]) < 0.01 and abs(c["y"]) < 0.1
               for c, initial in zip(last["controls"], samples[0]["controls"], strict=True)), last


def test_shorts_scroll_transition_preserves_preload(shorts):
    s, page = shorts, shorts.page
    page.evaluate("() => document.activeElement && document.activeElement.blur()")
    page.wait_for_function("""() => {
        const v=[...document.querySelectorAll('#shortsView video')].find(v=>!v.classList.contains('active'));
        return v && v.readyState>=2;
    }""")
    first = s.state()["id"]
    result = collect_transition(s, lambda: page.keyboard.press("ArrowDown"))
    assert_scroll(result, first, 1)
    switched = [x for x in result["samples"] if x["id"] != first]
    assert switched[0]["preloaded"]
    assert result["reloads"] == 0
    second = s.state()["id"]

    def wheel_back():
        page.mouse.move(820, 400)
        page.mouse.wheel(0, -120)

    assert_scroll(collect_transition(s, wheel_back), second, -1)
    s.position("1 / 3")
    assert s.state()["id"] == first

    assert_scroll(collect_transition(s, lambda: s.click("shorts-next")), first, 1)
    s.position("2 / 3")
    assert_scroll(collect_transition(s, lambda: page.keyboard.press("ArrowUp")), second, -1)
    s.position("1 / 3")

    # Two quick navigation requests merge into one swap to the latest target.
    result = collect_transition(s, lambda: page.evaluate("""() => {
      for (let i=0;i<2;i++) document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));
    }"""))
    s.position("3 / 3")
    assert result["shown"] == [s.history[2]], result["shown"]

    s.click("shorts-prev")
    s.position("2 / 3")

    # Input during fade-in switches to the latest target without losing synchronization.
    settled(s)
    page.keyboard.press("ArrowUp")
    s.position("1 / 3")
    state = page.evaluate("""() => {
      const v=document.querySelector('#shortsView video.active');
      document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));
      const next=document.querySelector('#shortsView video.active');
      return {changed:next.dataset.mediaId !== v.dataset.mediaId, id:next.dataset.mediaId};
    }""")
    assert state["changed"]
    s.position("2 / 3")
    settled(s)
    assert page.evaluate(f"() => getComputedStyle({VIDEO}).opacity") == "1"

    s.click("shorts-next")
    s.position("3 / 3")

    # Leaving during the transition cancels the pending swap and clears all motion.
    page.evaluate("""() => {
      document.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowUp', bubbles:true}));
      document.getElementById('shortsBackBtn').click();
    }""")
    page.locator("#shortsView").wait_for(state="hidden")
    assert page.evaluate("""() => {
      return [...document.querySelectorAll('#shortsView video')].every(v=>v.paused) &&
        [...document.querySelectorAll('#shortsView video, #shortsView .shorts-auto-fade')]
          .every(el => getComputedStyle(el).transform === 'none');
    }""")

    page.emulate_media(reduced_motion="reduce")
    s.open()
    first = s.state()["id"]
    reduced = page.evaluate("""() => {
      document.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}));
      const v=document.querySelector('#shortsView video.active');
      const c=getComputedStyle(v);
      return {id:v.dataset.mediaId, opacity:c.opacity, transform:c.transform,
        animations:document.getElementById('shortsView').getAnimations({subtree:true})
          .filter(a=>!(a instanceof CSSTransition)).length};
    }""")
    assert reduced["id"] != first
    assert reduced["opacity"] == "1" and reduced["transform"] == "none"
    assert reduced["animations"] == 0
    page.emulate_media(reduced_motion="no-preference")


def test_shorts_title_truncates_and_clears_on_session_end(shorts):
    s, page = shorts, shorts.page
    originals = {mid: s.item(mid)["title"] for mid in s.env["ids"]}
    long_title = "아주 긴 쇼츠 영상 제목 & 그대로 표시 " + ("긴 제목 " * 12).strip()
    title = s.loc("shorts-title")
    assert title.inner_text() == originals[s.state()["id"]]
    assert title.get_attribute("data-uk-tip") == originals[s.state()["id"]]
    s.click("shorts-next")
    settled(s)
    page.wait_for_function("() => document.getElementById('shortsView').getAnimations({subtree:true})"
                           ".every(a => a instanceof CSSTransition)")
    assert title.inner_text() == originals[s.state()["id"]]

    def rename(values):
        for mid, value in values.items():
            response = page.request.patch(
                f"{s.env['srv'].base}/api/media/{mid}",
                headers={"X-CSRF-Token": s.env["csrf"]},
                data={"title": value},
            )
            assert response.ok, response.text()

    rename({mid: long_title for mid in originals})
    try:
        page.reload(wait_until="networkidle")
        s.open()
        text = title.locator(".uk-ellipsis")
        assert text.text_content() == long_title
        assert title.locator("b").count() == 0
        dims = text.evaluate("""el => ({
          scroll:el.scrollWidth, width:el.clientWidth,
          whiteSpace:getComputedStyle(el).whiteSpace,
          overflow:getComputedStyle(el).textOverflow,
          height:el.getBoundingClientRect().height
        })""")
        assert dims["width"] > 0, dims
        clamp = title.evaluate("el => getComputedStyle(el).webkitLineClamp")
        assert clamp == "2", clamp
        assert 30 < dims["height"] < 48, dims
        s.wake()
        title.hover()
        tip = title.evaluate("el => getComputedStyle(el, '::after').content")
        assert long_title in tip

        before = title.bounding_box()
        page.evaluate("() => document.activeElement && document.activeElement.blur()")
        page.keyboard.press("ArrowDown")
        page.wait_for_function("() => document.getElementById('shortsView').getAnimations({subtree:true})"
                               ".every(a => a instanceof CSSTransition)")
        assert title.bounding_box() == before

        page.evaluate("""() => {
          const c = new BroadcastChannel('kp-session');
          c.postMessage({kind:'logout', userId:null});
          c.close();
        }""")
        page.locator('[data-testid="login-submit"]').wait_for(state="visible")
        assert title.text_content() == ""
        assert title.get_attribute("data-uk-tip") is None
        assert title.get_attribute("title") is None
    finally:
        rename(originals)


def test_shorts_overlay_play_mute_and_volume(shorts):
    s, page = shorts, shorts.page
    s.wake()
    s.click("shorts-overlay-play")
    s.wait_video("v.paused")
    assert s.loc("shorts-overlay-play").get_attribute("aria-label") == "재생"
    s.click("shorts-overlay-play")
    s.wait_video("!v.paused")

    s.click("shorts-mute")
    s.wait_video("v.muted")
    s.click("shorts-next")
    s.position("2 / 3")
    s.wait_video("v.muted")
    s.click("shorts-mute")
    s.wait_video("!v.muted")

    s.wake()
    s.loc("shorts-mute").hover()
    page.wait_for_function("() => document.getElementById('shortsVolumeSlider').getBoundingClientRect().width > 40")
    slider = s.loc("shorts-volume")
    slider.focus()
    slider.fill("0.3")
    page.wait_for_function("() => { const v = document.querySelector('#shortsView video.shorts-video.active'); return Math.abs(v.volume - 0.3) < 0.01; }")
    s.click("shorts-next")
    page.wait_for_function("() => [...document.querySelectorAll('#shortsView video')].every(v => Math.abs(v.volume - 0.3) < 0.01)")
    slider.fill("1")


def _rect(page, selector):
    return page.locator(selector).bounding_box()


def _overlap(a, b):
    if not a or not b:
        return False
    return not (
        a["x"] + a["width"] <= b["x"] + 0.5
        or b["x"] + b["width"] <= a["x"] + 0.5
        or a["y"] + a["height"] <= b["y"] + 0.5
        or b["y"] + b["height"] <= a["y"] + 0.5
    )


@pytest.mark.parametrize("size", [(1024, 555), (1920, 1080)])
def test_shorts_caption_layout_and_video_height(shorts, size):
    s, page = shorts, shorts.page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    s.open()
    page.wait_for_function("() => document.getElementById('shortsFrame').offsetHeight > 0")
    s.wake()
    frame = _rect(page, "#shortsFrame")
    stage = _rect(page, "#shortsStage")
    caption = _rect(page, "#shortsCaption")
    playback = _rect(page, ".shorts-playback")
    side = _rect(page, ".shorts-side-actions")
    assert caption["y"] + caption["height"] <= playback["y"] + 1, (caption, playback)
    assert not _overlap(caption, playback)
    assert not _overlap(caption, side)
    view_h = page.evaluate("() => document.getElementById('shortsView').clientHeight")
    assert frame["height"] >= 0.9 * view_h, (frame, view_h)
    assert abs(frame["width"] / frame["height"] - 9 / 16) < 0.02
    assert stage


def _pill_metrics(page, pill_sel, label_sel):
    return page.evaluate(
        """([pillSel, labelSel]) => {
          const pill = document.querySelector(pillSel);
          const label = document.querySelector(labelSel);
          const pr = pill.getBoundingClientRect();
          const lr = label.getBoundingClientRect();
          const radius = Math.min(parseFloat(getComputedStyle(pill).borderTopRightRadius), pr.height / 2);
          return {right: pr.right - lr.right, radius, pillRight: pr.right, labelRight: lr.right};
        }""",
        [pill_sel, label_sel],
    )


@pytest.mark.parametrize("width", [1024, 1920])
def test_shorts_duration_stays_inside_pill_curve(shorts, width):
    s, page = shorts, shorts.page
    page.set_viewport_size({"width": width, "height": 900 if width == 1024 else 1080})
    s.open()
    s.wake()
    m = _pill_metrics(page, ".shorts-playback", "#shortsDuration")
    assert m["right"] + 0.5 >= m["radius"], m


def test_shorts_notes_drawer_real_click(shorts):
    s, page = shorts, shorts.page
    s.click("shorts-notes")
    page.locator("#qlNotesDrawer").wait_for(state="visible")
    assert page.evaluate("() => document.getElementById('qlNotesDrawer').parentElement.id") == "shortsStage"
    s.wait_video("v.paused")
    page.fill("#qlNoteInput", "shorts note")
    page.click("#qlNoteForm button[type=submit]")
    page.wait_for_function("() => document.querySelectorAll('#qlNotesList .note-item').length === 1")
    page.wait_for_function("() => document.getElementById('shortsNotesBadge').textContent === '1'")
    page.keyboard.press("Escape")
    page.locator("#qlNotesDrawer").wait_for(state="hidden")
    assert page.locator("#shortsView").is_visible()
    s.click("shorts-next")
    s.position("2 / 3")
    page.wait_for_function("() => document.getElementById('shortsNotesBadge').hidden")
    s.click("shorts-prev")
    page.wait_for_function("() => document.getElementById('shortsNotesBadge').textContent === '1'")
    s.click("shorts-notes")
    page.locator("#qlNotesDrawer").wait_for(state="visible")
    page.locator("#qlNotesList .note-item").first.locator("button[aria-label='메모 삭제']").click()
    page.wait_for_function("() => document.querySelectorAll('#qlNotesList .note-item').length === 0")
    page.keyboard.press("Escape")
    page.locator("#qlNotesDrawer").wait_for(state="hidden")
