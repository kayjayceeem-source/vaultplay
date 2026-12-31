"""Playwright E2E for v1.2.2 review fixes: H1 blur placement under rotate/flip/tilt, M1 infinite scroll after partial refresh."""

from __future__ import annotations

import base64
import io
import time

from PIL import Image
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from tests.test_v122_photo_edit_smart_paste import v122_page  # noqa: F401
from tests.test_v122_review_fixes import _marker_photo, _red_pixels

# Maps a source-normalized point to client coordinates using the <img> CSS transform
# (forward), independent of editor-photo.js internals.
SCREEN_OF_SOURCE = """
([nx, ny]) => {
  const img = document.getElementById('qlPhotoImg');
  const vp = document.getElementById('qlPhotoViewport');
  const lw = img.offsetWidth, lh = img.offsetHeight;
  let left = 0, top = 0, cur = img;
  while (cur && cur !== vp) { left += cur.offsetLeft; top += cur.offsetTop; cur = cur.offsetParent; }
  const tf = getComputedStyle(img).transform;
  const m = tf === 'none' ? new DOMMatrix() : new DOMMatrix(tf);
  const ox = lw / 2, oy = lh / 2;
  const pt = m.transformPoint(new DOMPoint(nx * lw - ox, ny * lh - oy, 0, 1));
  const r = vp.getBoundingClientRect();
  return [r.left + pt.x / (pt.w || 1) + ox + left, r.top + pt.y / (pt.w || 1) + oy + top];
}
"""


def _upload_marker(page) -> str:
    raw, _ = _marker_photo()
    b64 = base64.b64encode(raw).decode("ascii")
    return page.evaluate(
        """async (b64) => {
          const bin = atob(b64);
          const arr = new Uint8Array(bin.length);
          for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
          const f = new File([arr], "h1_marker.png", { type: "image/png" });
          const res = await window.VP_API.uploadMedia(f, () => {}).promise;
          return (res.item || res).id;
        }""",
        b64,
    )


def _open_editor_for(page, media_id: str) -> None:
    page.reload(wait_until="networkidle")
    card = page.locator(f'#mediaGrid .media-card[data-media-id="{media_id}"]')
    card.locator(".media-thumb-wrap").click()
    page.wait_for_selector("#qlPhotoStage:not([hidden])", timeout=5000)
    page.click("#qlPhotoEditBtn")
    page.wait_for_selector("#photoToolBlur", timeout=5000)
    page.wait_for_function("() => { const i = document.getElementById('qlPhotoImg'); return i.complete && i.naturalWidth > 0; }")
    page.wait_for_timeout(200)


def _set_tilt(page, axis: str, value: str) -> None:
    page.click("#photoToolTilt")
    page.wait_for_selector("#photoTiltPanel:not([hidden])", timeout=5000)
    page.click(f'#photoTiltPanel [data-tilt-axis="{axis}"]')
    page.locator("#photoTiltRange").fill(value)
    page.locator("#photoTiltRange").dispatch_event("input")
    page.click("#photoToolTilt")


def _draw_blur_over_marker(page, box) -> None:
    x0, y0, x1, y1 = box
    pad = 0.035
    corners = [(x0 - pad, y0 - pad), (x1 + pad, y0 - pad), (x1 + pad, y1 + pad), (x0 - pad, y1 + pad)]
    page.click("#photoToolBlur")
    page.wait_for_selector("#photoBlurPopup:not([hidden])", timeout=5000)
    page.click('#photoBlurPopup [data-blur-mode="rect"]')
    # Measure after opening the panel, which resizes the photo area.
    pts = [page.evaluate(SCREEN_OF_SOURCE, [cx, cy]) for cx, cy in corners]
    sx0 = min(p[0] for p in pts)
    sx1 = max(p[0] for p in pts)
    sy0 = min(p[1] for p in pts)
    sy1 = max(p[1] for p in pts)
    on_canvas = page.evaluate(
        """([pts]) => pts.every(([x, y]) => { const e = document.elementFromPoint(x, y); return !!e && e.id === 'photoBlurCanvas'; })""",
        [[[sx0, sy0], [sx1, sy1]]],
    )
    if on_canvas:
        page.mouse.move(sx0, sy0)
        page.mouse.down()
        page.mouse.move(sx1, sy1, steps=8)
        page.mouse.up()
    else:
        # After the B1 order fix the marker can sit where a screen-AABB corner is
        # off the photo; dispatch the same pointer gesture directly on the canvas.
        page.evaluate(
            """([x0, y0, x1, y1]) => {
              const c = document.getElementById('photoBlurCanvas');
              const mk = (type, x, y) => new PointerEvent(type, { bubbles: true, cancelable: true, clientX: x, clientY: y, pointerId: 1, isPrimary: true, button: 0, buttons: type === 'pointerup' ? 0 : 1 });
              c.dispatchEvent(mk('pointerdown', x0, y0));
              for (let i = 1; i <= 8; i++) c.dispatchEvent(mk('pointermove', x0 + (x1 - x0) * i / 8, y0 + (y1 - y0) * i / 8));
              c.dispatchEvent(mk('pointerup', x1, y1));
            }""",
            [sx0, sy0, sx1, sy1],
        )
    assert page.locator("#photoBlurRectsLayer .photo-blur-rect").count() == 1


def _save_copy(page) -> Image.Image:
    with page.expect_response(lambda r: "/edit-photo" in r.url and r.request.method == "POST", timeout=20000) as info:
        page.click("#photoSaveBtn")
    resp = info.value
    assert resp.status == 200, resp.text()
    new_id = resp.json()["id"]
    dl = page.request.get(page.evaluate("() => location.origin") + f"/api/media/{new_id}/download")
    assert dl.status == 200
    return Image.open(io.BytesIO(dl.body()))


def _close(page) -> None:
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    if not page.locator("#quickLookOverlay").is_hidden():
        page.keyboard.press("Escape")
    page.wait_for_selector("#quickLookOverlay", state="hidden", timeout=5000)


def test_e2e_h1_blur_covers_marker_under_rotate_flip_tilt(v122_page) -> None:
    page, errors, _ = v122_page
    _, box = _marker_photo()
    cases = {
        "rotate90": lambda: page.click("#photoToolRotate"),
        "flipH": lambda: page.click("#photoToolFlipH"),
        "flipV": lambda: page.click("#photoToolFlipV"),
        "tilt20": lambda: _set_tilt(page, "straighten", "20"),
        "rot90_flipH_tilt": lambda: (page.click("#photoToolRotate"), page.click("#photoToolFlipH"), _set_tilt(page, "straighten", "20")),
    }
    for name, setup in cases.items():
        media_id = _upload_marker(page)
        # Control without blur: marker stays crisp.
        _open_editor_for(page, media_id)
        setup()
        page.wait_for_timeout(200)
        control = _save_copy(page)
        ctrl_red = _red_pixels(control)
        _close(page)

        _open_editor_for(page, media_id)
        setup()
        page.wait_for_timeout(200)
        _draw_blur_over_marker(page, box)
        saved = _save_copy(page)
        saved_red = _red_pixels(saved)
        _close(page)
        assert ctrl_red > 1000, (name, ctrl_red)
        assert saved_red < ctrl_red * 0.10, (name, saved_red, ctrl_red)
    assert not errors, errors


def test_e2e_m1_infinite_scroll_after_smart_paste_partial_refresh(v122_page) -> None:
    page, errors, _ = v122_page
    page.evaluate(
        """async () => {
          const mk = async (i) => {
            const c = document.createElement('canvas');
            c.width = 64; c.height = 48;
            const g = c.getContext('2d');
            g.fillStyle = 'rgb(' + ((i * 37) % 255) + ', ' + ((i * 91) % 255) + ', ' + ((i * 53) % 255) + ')';
            g.fillRect(0, 0, 64, 48);
            g.fillStyle = '#fff';
            g.fillText(String(i), 4, 24);
            const blob = await new Promise((res) => c.toBlob(res, 'image/png'));
            const f = new File([blob], 'seed_' + i + '.png', { type: 'image/png' });
            await window.VP_API.uploadMedia(f, () => {}).promise;
          };
          const list = await fetch('/api/media?limit=500', { credentials: 'same-origin' }).then((r) => r.json());
          const have = (list.items || list.media || []).length;
          for (let i = have; i < 150; i++) await mk(i);
        }"""
    )
    page.reload(wait_until="networkidle")
    page.wait_for_selector("#mediaGrid .media-card", timeout=8000)
    total_before = page.evaluate("() => document.querySelectorAll('#mediaGrid .media-card').length")
    assert total_before < 150, total_before  # initial batch only

    # Smart paste one image without scrolling -> partial grid refresh.
    page.evaluate("() => document.activeElement && document.activeElement.blur()")
    page.evaluate(
        """async () => {
          const c = document.createElement('canvas');
          c.width = 80; c.height = 60;
          const g = c.getContext('2d');
          g.fillStyle = '#0af'; g.fillRect(0, 0, 80, 60);
          const blob = await new Promise((res) => c.toBlob(res, 'image/png'));
          const dt = new DataTransfer();
          dt.items.add(new File([blob], 'pasted.png', { type: 'image/png' }));
          window.dispatchEvent(new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true }));
        }"""
    )
    page.wait_for_function("""() => {
        const first = document.querySelector('#mediaGrid .media-card');
        return first && first.textContent.includes('pasted');
    }""", timeout=15000)
    assert page.locator("#mediaGrid.kp-virtual").count() == 1
    ids_js = """() => [...document.querySelectorAll('#mediaGrid .media-card')]
        .map(e => e.getAttribute('data-media-id'))"""
    media = page.evaluate("""async () => {
        const out = [];
        let cursor = null;
        do {
            const q = new URLSearchParams({limit: '500'});
            if (cursor) q.set('cursor', cursor);
            const r = await fetch('/api/media?' + q, {credentials: 'same-origin'});
            const data = await r.json();
            out.push(...(data.items || data.media || []));
            cursor = data.next_cursor || null;
        } while (cursor);
        return out.map(m => String(m.id));
    }""")
    expected = set(media)
    assert len(expected) >= 151, len(expected)

    seen = set(page.evaluate(ids_js))
    initial = set(seen)
    assert len(initial) < len(expected)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not expected.issubset(seen):
        before = page.evaluate("() => [window.scrollY, [...document.querySelectorAll('#mediaGrid .media-card')].map(e => e.getAttribute('data-media-id')).join(',')]")
        page.mouse.move(800, 600)
        page.mouse.wheel(0, 700)
        try:
            page.wait_for_function("""old => window.scrollY !== old[0] ||
                [...document.querySelectorAll('#mediaGrid .media-card')]
                  .map(e => e.getAttribute('data-media-id')).join(',') !== old[1]
            """, arg=before, timeout=1500)
        except PlaywrightTimeout:
            pass
        # Wait for the virtual renderer to process the scroll event.
        page.evaluate("""() => new Promise(resolve =>
            requestAnimationFrame(() => requestAnimationFrame(resolve)))""")
        visible = page.evaluate(ids_js)
        assert len(visible) == len(set(visible)), visible
        assert len(visible) < len(expected), "virtual list should keep only a window of cards"
        seen.update(visible)

    assert seen == expected, {"missing": sorted(expected - seen), "unexpected": sorted(seen - expected)}
    assert not errors, errors
