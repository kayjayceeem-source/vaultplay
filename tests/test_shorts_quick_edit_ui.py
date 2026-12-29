"""Shared Quick Edit uses the player's controls and Studio's clip timeline."""
import pytest

from test_shorts_ui import shorts, shorts_browser  # noqa: F401


def _box(page, selector):
    box = page.locator(selector).bounding_box()
    assert box, f"{selector} is not visible"
    return box


def _drag(page, selector, fraction):
    track = _box(page, "#edTrimTrack")
    handle = _box(page, selector)
    page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
    page.mouse.down()
    page.mouse.move(track["x"] + track["width"] * fraction, handle["y"] + handle["height"] / 2, steps=6)
    page.mouse.up()


CONTRAST = r"""() => {
  const canvas=document.createElement('canvas'); canvas.width=canvas.height=1;
  const ctx=canvas.getContext('2d',{willReadFrequently:true});
  function rgba(c) {
    ctx.clearRect(0,0,1,1); ctx.fillStyle=c; ctx.fillRect(0,0,1,1);
    return Array.from(ctx.getImageData(0,0,1,1).data);
  }
  function background(el) {
    const layers=[];
    for(let n=el;n;n=n.parentElement) {
      const c=rgba(getComputedStyle(n).backgroundColor);
      layers.push(c);
      if(c[3]===255) break;
    }
    let out=[255,255,255];
    for(const c of layers.reverse()) {
      const a=c[3]/255;
      out=out.map((v,i)=>c[i]*a+v*(1-a));
    }
    return out;
  }
  function lum(c) {
    const v=c.slice(0,3).map(x=>{x/=255;return x<=.04045?x/12.92:Math.pow((x+.055)/1.055,2.4)});
    return .2126*v[0]+.7152*v[1]+.0722*v[2];
  }
  const out=[];
  for(const el of document.querySelectorAll('#edContextRow button, #edContextRow input')) {
    if(!el.getClientRects().length || el.disabled) continue;
    const text=(el.value||el.textContent||'').trim();
    if(!text) continue;
    const a=lum(rgba(getComputedStyle(el).color)), b=lum(background(el));
    out.push({text,ratio:(Math.max(a,b)+.05)/(Math.min(a,b)+.05)});
  }
  return out;
}"""


@pytest.mark.parametrize("viewer", ["shorts", "quickview"])
def test_quick_edit_shares_player_controls_and_filmstrip(shorts, viewer):
    s, page = shorts, shorts.page
    held = []

    released = False

    def hold(route):
        if released:
            route.continue_()
        else:
            held.append(route)

    page.route("**/api/media/*/filmstrip*", hold)
    try:
        page.reload(wait_until="networkidle")
        if viewer == "shorts":
            s.open()
            hint = s.loc("shorts-hint-dismiss")
            if hint.is_visible():
                hint.click()
            s.click("shorts-edit")
        else:
            page.locator('[data-testid="nav-library"]').click()
            page.locator("#mediaGrid .media-card").first.click()
            page.locator("#qlPlayControls").wait_for(state="visible")
            assert page.locator("#edTimelineViewport").is_hidden()
            page.locator("#qlEnterEditBtn").click()

        page.locator("#qlEditDock").wait_for(state="visible")
        strip = page.locator("#edTrimFilmstrip")
        page.wait_for_function("() => document.getElementById('edTrimFilmstrip').dataset.state === 'loading'")
        assert strip.locator(".uk-clip-frame").count() == 0
        assert strip.evaluate("el => getComputedStyle(el).backgroundColor") != "rgba(0, 0, 0, 0)"

        # Release current requests and let subsequent requests through.
        released = True
        while held:
            route = held.pop(0)
            route.continue_()

        page.wait_for_function("() => document.getElementById('edTrimFilmstrip').dataset.state === 'ready'")
        frames = page.evaluate("""() => {
          const strip=document.getElementById('edTrimFilmstrip').getBoundingClientRect();
          const cells=[...document.querySelectorAll('#edTrimFilmstrip .uk-clip-frame')];
          return {
            count:cells.length,
            height:strip.height,
            covered:cells.reduce((sum,c)=>sum+c.getBoundingClientRect().width,0),
            width:strip.width,
            urls:[...new Set(cells.map(c=>c.style.backgroundImage))],
            indices:cells.map(c=>Number(c.dataset.frameIdx)),
            ratios:cells.map(c=>{
              const [w,h]=c.style.backgroundSize.split(' ').map(parseFloat);
              return (w/12)/h;
            })
          };
        }""")
        assert frames["count"] >= 2, frames
        assert frames["height"] >= 40, frames
        assert abs(frames["covered"] - frames["width"]) <= 1, frames
        assert len(frames["urls"]) == 1 and "/filmstrip" in frames["urls"][0], frames
        assert frames["indices"][0] == 0 and frames["indices"][-1] == 11, frames
        assert all(abs(r - 160 / 90) < 0.01 for r in frames["ratios"]), frames

        assert page.locator("#edDockShell #qlPlayControls #qlSeekTrack #edTimelineViewport").is_visible()
        assert page.locator("#qlPlayPauseBtn").is_visible()
        assert page.locator("#edPlayBtn").count() == 0
        assert page.locator("#edTimelineRuler .st-ruler-lbl").count() >= 2
        assert page.locator("#edPlayheadTime").is_visible()

        video = _box(page, "#qlVideoViewport")
        dock = _box(page, "#edDockShell")
        stage = _box(page, "#qlVideoStage")
        assert video["y"] + video["height"] <= dock["y"] + 1
        assert dock["y"] + dock["height"] <= stage["y"] + stage["height"] + 1
        assert dock["x"] >= stage["x"] and dock["x"] + dock["width"] <= stage["x"] + stage["width"] + 1

        for control in ("#edBackToPlayerBtn", "#qlVideoTitle", "#edSaveCopyBtn", "#edExportBtn"):
            assert page.locator(f".uk-edit-header {control}").is_visible(), control
        groups = page.locator("#edToolsBar > [role=group]")
        assert groups.count() == 3

        for theme in ("dark", "light"):
            page.evaluate("t => document.documentElement.setAttribute('data-theme', t)", theme)
            page.mouse.move(700, 200)
            for tool in ("crop", "trim"):
                page.locator(f'[data-testid="video-tool-{tool}"]').click()
                if tool == "crop":
                    assert page.locator("#edContextRow #edCropAspectBar").is_visible()
                    assert page.locator("#edSegmentsBar").is_hidden()
                else:
                    assert page.locator("#edCropAspectBar").is_hidden()
                    assert page.locator("#edContextRow .uk-player-trim-inputs").is_visible()
                assert page.locator("#edContextRow #qlSpeedBtn").is_visible()
                active = page.locator(f'[data-testid="video-tool-{tool}"]')
                # A crop started by opening the tool remains highlighted.
                assert "active" in (active.get_attribute("class") or "")
                page.wait_for_function("""() => document.getAnimations().every(a =>
                    !(a instanceof CSSTransition) || a.playState !== 'running')""")
                ratios = page.evaluate(CONTRAST)
                assert ratios and [r for r in ratios if r["ratio"] < 4.5] == [], (theme, tool, ratios)
                if tool == "crop":
                    # Reset the untouched crop proposal so leaving the editor needs no discard dialog.
                    page.locator("#edToolReset").click()

        page.locator("#qlVideoEl").evaluate("v => v.pause()")
        page.locator("#qlPlayPauseBtn").click()
        page.wait_for_function("() => !document.getElementById('qlVideoEl').paused")
        page.locator("#qlPlayPauseBtn").click()
        page.wait_for_function("() => document.getElementById('qlVideoEl').paused")

        _drag(page, "#edTrimStartHandle", 0.25)
        _drag(page, "#edTrimEndHandle", 0.75)
        values = page.evaluate("""() => {
          const t=document.getElementById('edTrimTrack').getBoundingClientRect();
          const r=document.getElementById('edTrimRange').getBoundingClientRect();
          return {
            start:document.getElementById('edTrimStartInput').value,
            end:document.getElementById('edTrimEndInput').value,
            left:(r.left-t.left)/t.width,
            right:(r.right-t.left)/t.width
          };
        }""")

        def seconds(text):
            out = 0.0
            for part in text.split(":"):
                out = out * 60 + float(part)
            return out

        assert abs(seconds(values["start"]) - 5) <= 1, values
        assert abs(seconds(values["end"]) - 15) <= 1, values
        assert abs(values["left"] - 0.25) < 0.06, values
        assert abs(values["right"] - 0.75) < 0.06, values

        # Reset removes dirty edits; the crop click itself may still leave a crop.
        page.locator("#edToolReset").click()
    finally:
        page.unroute("**/api/media/*/filmstrip*", hold)
        if page.locator("#quickLookOverlay").is_visible() and page.locator("#edMoreBtn").is_visible():
            page.locator("#edMoreBtn").click()
            page.locator("#qlOverflowMenu button", has_text="취소").filter(has_not_text="버리기").first.click()
            discard = page.get_by_role("button", name="버리기", exact=True)
            try:
                discard.wait_for(state="visible", timeout=300)
                discard.click()
            except Exception:
                pass

    if viewer == "shorts":
        page.locator("#quickLookOverlay").wait_for(state="hidden")
        # Returning to the library player restores the original seek bar and speed control.
        page.locator('[data-testid="nav-library"]').click()
        page.locator("#mediaGrid .media-card").first.click()
    else:
        # In QuickView, cancelling returns directly to the same player.
        page.locator("#quickLookOverlay.editing-mode").wait_for(state="hidden")
    page.locator("#qlPlayControls").wait_for(state="visible")
    assert page.locator(".ql-bottom-center > #qlPlayControls #qlSpeedBtn").count() == 1
    assert page.locator("#qlSeekTrack").get_attribute("role") == "slider"
    assert page.locator("#edTimelineViewport").is_hidden()
    assert page.locator("#edTrimFilmstrip .uk-clip-frame").count() == 0
