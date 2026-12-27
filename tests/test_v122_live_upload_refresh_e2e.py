"""Playwright E2E: each finished file in a multi-file upload appears in the grid right away (Immich-style live refresh)."""

from __future__ import annotations

import io
import time

from PIL import Image

from tests.test_v122_photo_edit_smart_paste import v122_page  # noqa: F401

FILES = 6
GAP_SEC = 0.05  # completions closer than the 150ms coalesce window


def _png(i: int) -> bytes:
    img = Image.new("RGB", (320, 200), (20 + i * 30, 90, 200 - i * 20))
    img.putpixel((i, 0), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _payload(prefix: str) -> list[dict]:
    return [{"name": f"{prefix}_{i}.png", "mimeType": "image/png", "buffer": _png(i)} for i in range(FILES)]


def _install_recorders(page) -> None:
    page.evaluate(
        """() => {
          window.__done = [];
          window.__gridLog = [];
          const origOpen = XMLHttpRequest.prototype.open;
          XMLHttpRequest.prototype.open = function (method, url, ...rest) {
            if (String(url).includes('/media/upload')) {
              this.addEventListener('load', () => window.__done.push(performance.now()));
            }
            return origOpen.call(this, method, url, ...rest);
          };
          const grid = document.getElementById('mediaGrid');
          window.__gridIds0 = new Set([...grid.querySelectorAll('.media-card')].map((c) => c.dataset.mediaId));
          // Existing cards must be reused, never rebuilt (no flicker).
          grid.querySelectorAll('.media-card').forEach((c) => { c.__kept = true; });
          window.__scroll0 = window.scrollY;
          new MutationObserver(() => {
            const ids = [...grid.querySelectorAll('.media-card')].map((c) => c.dataset.mediaId);
            const fresh = ids.filter((id) => !window.__gridIds0.has(id)).length;
            const last = window.__gridLog[window.__gridLog.length - 1];
            if (!last || last.fresh !== fresh) window.__gridLog.push({ t: performance.now(), fresh, done: window.__done.length });
          }).observe(grid, { childList: true });
        }"""
    )


def _stagger_uploads(page) -> None:
    state = {"n": 0}

    def handler(route):
        state["n"] += 1
        time.sleep(GAP_SEC)
        route.continue_()

    page.route("**/api/v1/media/upload**", handler)


def _wait_all_done(page) -> None:
    page.wait_for_function(f"() => window.__done.length >= {FILES}", timeout=60000)
    page.wait_for_timeout(600)


def _assert_live(page, label: str) -> None:
    log = page.evaluate("() => window.__gridLog")
    done = page.evaluate("() => window.__done.length")
    assert done == FILES, (label, done)
    # Some new card appeared while at least one upload of the batch was still running.
    mid_batch = [e for e in log if 0 < e["fresh"] < FILES and e["done"] < FILES]
    assert mid_batch, (label, log)
    # Each appearance happened shortly after its file finished, not only at the end.
    first = min(mid_batch, key=lambda e: e["t"])
    last_done = page.evaluate("() => Math.max(...window.__done)")
    assert first["t"] < last_done, (label, first, last_done)
    kept = page.evaluate(
        "() => [...document.querySelectorAll('#mediaGrid .media-card')].filter((c) => window.__gridIds0.has(c.dataset.mediaId)).every((c) => c.__kept === true)"
    )
    assert kept, (label, "existing cards were rebuilt")
    scroll = page.evaluate("() => [window.__scroll0, window.scrollY]")
    assert abs(scroll[0] - scroll[1]) <= 1, (label, scroll)
    final_fresh = page.evaluate(
        "() => [...document.querySelectorAll('#mediaGrid .media-card')].filter((c) => !window.__gridIds0.has(c.dataset.mediaId)).length"
    )
    assert final_fresh == FILES, (label, final_fresh, log)


def test_e2e_picker_multi_upload_shows_each_file_live(v122_page) -> None:
    page, errors, _ = v122_page
    page.reload(wait_until="networkidle")
    page.wait_for_selector("#mediaGrid .media-card", timeout=8000)
    _install_recorders(page)
    _stagger_uploads(page)
    page.set_input_files("#uploadFileInput", _payload("live_pick"))
    _wait_all_done(page)
    page.unroute("**/api/v1/media/upload**")
    _assert_live(page, "picker")
    assert not errors, errors
