"""v1.7.2 Library virtual scrolling and account-scoped in-tab thumbnail cache."""
import io
import re
import uuid
from contextlib import contextmanager

from PIL import Image

from app.auth import create_user
from app.db import db_conn
from test_v161_d_behavior_extra import _Server, _launch
from test_v163_account_switch import _login_ui, _logout_ui


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (32, 18), (30, 100, 160)).save(buf, format="PNG")
    return buf.getvalue()


@contextmanager
def _library(tmp_path, hold=False):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as pw:
        db = srv.app.state.settings.db_path
        with db_conn(db) as con:
            a = con.execute("SELECT id FROM users WHERE username='tester'").fetchone()["id"]
        b = create_user(db, "userb", "PasswordB123!")
        with db_conn(db) as con:
            for uid, count in ((a, 1000), (b, 4)):
                for i in range(count):
                    portrait = i % 7 == 0
                    day = i // 20
                    ts = f"2026-{1 + day // 28:02d}-{1 + day % 28:02d}T12:00:{i % 60:02d}+00:00"
                    con.execute(
                        "INSERT INTO media_items (id, owner_id, title, mime_type, width, height, "
                        "duration_sec, plain_size, video_asset_id, thumb_asset_id, preview_asset_id, "
                        "created_at, ingested_at, taken_at) "
                        "VALUES (?, ?, ?, 'image/jpeg', ?, ?, 0, 1000, 'v', 't', '', ?, ?, ?)",
                        (uuid.uuid4().hex, uid, f"sample {uid}-{i}",
                         360 if portrait else 640, 640 if portrait else 360, ts, ts, ts),
                    )
        browser = _launch(pw)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors, requests = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            body = _png()

            def thumb(route):
                requests.append(route.request.url)
                route.fulfill(status=200, body=body, content_type="image/png",
                              headers={"Cache-Control": "private, max-age=86400"})

            page.route(re.compile("/api/media/[^/]+/thumb/account/"), thumb)
            page.add_init_script("""(() => {
              window.__revoked = [];
              const revoke = URL.revokeObjectURL.bind(URL);
              URL.revokeObjectURL = function(u) { window.__revoked.push(u); revoke(u); };
              const original = window.fetch;
              window.__heldThumbs = [];
              window.__holdThumbs = HOLD;
              window.fetch = async function(input, opts) {
                const url = String(typeof input === 'string' ? input : input.url || input);
                if (window.__holdThumbs && url.includes('/thumb/account/')) {
                  const response = await original.call(this, input, Object.assign({}, opts, {signal: undefined}));
                  // Ignore abort: the session guard itself must reject a late response.
                  return await new Promise(resolve => window.__heldThumbs.push(() => resolve(response)));
                }
                return original.call(this, input, opts);
              };
            })()""".replace("HOLD", "true" if hold else "false"))
            page.goto(srv.base)
            yield page, a, b, requests
            assert errors == [], errors
        finally:
            browser.close()


FRAMES = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"

CHECK = """() => {
 const grid = document.getElementById('mediaGrid');
 const cards = [...grid.querySelectorAll('.media-card[data-media-id]')];
 const visible = cards.filter(c => {
   const r = c.getBoundingClientRect();
   return r.bottom > 0 && r.top < innerHeight && r.width > 0;
 });
 let overlap = false;
 for (let i = 1; i < cards.length; i++) {
   const a = cards[i-1].getBoundingClientRect(), b = cards[i].getBoundingClientRect();
   if (Math.min(a.right,b.right)-Math.max(a.left,b.left)>1 &&
       Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1) overlap = true;
 }
 return {count: cards.length, visible: visible.length,
   indices: cards.map(c => +c.dataset.index),
   ids: cards.map(c => c.dataset.mediaId), overlap};
}"""


def _settle(page):
    page.evaluate(FRAMES)
    page.evaluate(FRAMES)


def test_virtual_library_scroll_scrub_resize_selection_and_open(tmp_path):
    with _library(tmp_path) as (page, a, b, requests):
        _login_ui(page, "tester", "Password123!")
        page.wait_for_selector("#mediaGrid.kp-virtual .media-card")
        page.wait_for_function(
            "() => performance.getEntriesByType('resource').filter(e => "
            "e.name.includes('/api/v1/media?') && e.name.includes('cursor=')).length >= 8",
            timeout=20000,
        )
        full = page.evaluate("""async () => {
          const ids = [];
          let cursor = null;
          do {
            const q = new URLSearchParams({paged:'1', sort:'newest', filter:'all'});
            if (cursor) q.set('cursor', cursor);
            const d = await fetch('/api/v1/media?' + q).then(r => r.json());
            ids.push(...d.items.map(i => String(i.id)));
            cursor = d.next_cursor;
          } while (cursor);
          return ids;
        }""")
        assert len(full) == 1000
        page.wait_for_function("() => document.documentElement.scrollHeight > 60000")

        def check():
            _settle(page)
            state = page.evaluate(CHECK)
            assert 0 < state["count"] < 100, state["count"]
            assert state["visible"] > 0, state
            assert not state["overlap"], state
            assert state["indices"] == list(range(state["indices"][0], state["indices"][-1] + 1))
            if len(full) == 1000:
                assert state["ids"] == full[state["indices"][0]:state["indices"][-1] + 1]
            return state

        check()
        page.mouse.move(700, 500)
        page.mouse.wheel(0, 1800)
        page.wait_for_function("() => scrollY > 500")
        check()

        page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight)")
        page.wait_for_function("() => !!document.querySelector('#mediaGrid .media-card[data-index=\"999\"]')")
        check()

        ticks = page.locator("#timelineScrubber .timeline-scrubber-tick")
        assert ticks.count() == 24
        target = ticks.nth(12)
        key = target.get_attribute("data-date-key")
        # The timeline track overlaps small ticks; dispatch the tick's own click action.
        target.dispatch_event("click")
        page.wait_for_function(
            """key => {
              const h=[...document.querySelectorAll('#mediaGrid .media-date-header')]
                .find(e=>e.dataset.dateKey===key);
              return h && Math.abs(h.getBoundingClientRect().top)<100;
            }""", arg=key)

        page.set_viewport_size({"width": 1000, "height": 800})
        check()
        page.evaluate("() => VP_GALLERY_ZOOM.setCols(6)")
        check()

        page.evaluate("() => { VP_GALLERY_ZOOM.setCols(5); window.scrollTo(0,0); }")
        page.wait_for_function("() => !!document.querySelector('#mediaGrid .media-card[data-index=\"1\"]')")
        _settle(page)
        first = page.locator('#mediaGrid .media-card[data-index="1"]')
        first.hover()
        first.locator(".card-select-btn").click()
        assert "selected" in first.get_attribute("class")
        page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight/2)")
        page.wait_for_function("() => !document.querySelector('#mediaGrid .media-card[data-index=\"1\"]')")
        page.evaluate("() => window.scrollTo(0,0)")
        page.wait_for_selector('#mediaGrid .media-card[data-index="1"].selected')
        page.keyboard.press("Escape")

        page.evaluate("() => window.scrollTo(0, document.documentElement.scrollHeight/2)")
        page.wait_for_function("() => !document.querySelector('#mediaGrid .media-card[data-index=\"0\"]')")
        _settle(page)
        page.evaluate("""() => {
          const cards=[...document.querySelectorAll('#mediaGrid .media-card')];
          const c=cards.find(c=>{const r=c.getBoundingClientRect();return r.top>120&&r.bottom<innerHeight;});
          c.setAttribute('data-test-open','1');
        }""")
        page.locator('[data-test-open="1"] .media-thumb-wrap').click()
        page.wait_for_selector("#quickLookOverlay", state="visible")


def test_thumbnail_memory_reuses_images_and_clears_between_accounts(tmp_path):
    with _library(tmp_path) as (page, a, b, requests):
        _login_ui(page, "tester", "Password123!")
        page.wait_for_function(
            "() => document.querySelector('#mediaGrid img.media-thumb-img')?.src.startsWith('blob:')"
        )
        page.wait_for_function("() => VP_THUMB_MEMORY.stats().pending === 0")
        before = page.evaluate("""() => {
          const img=document.querySelector('#mediaGrid img.media-thumb-img');
          return {src:img.src, original:img.dataset.thumbSrc, stats:VP_THUMB_MEMORY.stats()};
        }""")
        result = page.evaluate("""() => {
          const old=document.querySelector('#mediaGrid img.media-thumb-img');
          const img=document.createElement('img');
          img.className='media-thumb-img';
          VP_THUMB_MEMORY.attach(img, old.dataset.thumbSrc, true);
          return {src:img.src, hits:VP_THUMB_MEMORY.stats().hits};
        }""")
        assert result["src"] == before["src"]
        assert result["hits"] > before["stats"]["hits"]

        page.locator('[data-testid="nav-collections"]').click()
        count = len(requests)
        page.locator('[data-testid="nav-library"]').click()
        page.wait_for_function(
            "() => document.querySelector('#mediaGrid img.media-thumb-img')?.src.startsWith('blob:')"
        )
        _settle(page)
        assert not any(u.endswith(before["original"]) for u in requests[count:])

        _logout_ui(page)
        assert page.evaluate("() => VP_THUMB_MEMORY.stats().count") == 0
        assert before["src"] in page.evaluate("() => window.__revoked")
        assert not page.evaluate("() => VP_LIBRARY_VIRTUAL.has(document.getElementById('mediaGrid'))")

        _login_ui(page, "userb", "PasswordB123!")
        page.wait_for_function(
            "() => [...document.querySelectorAll('#mediaGrid img.media-thumb-img')].some(i=>i.naturalWidth>0)"
        )
        urls = page.locator("#mediaGrid img.media-thumb-img").evaluate_all(
            "els => els.map(e => e.dataset.thumbSrc || e.getAttribute('src'))"
        )
        assert urls and all(f"/account/{b}/" in u for u in urls), urls
        assert page.evaluate("""url => VP_THUMB_MEMORY.attach(document.createElement('img'),url,true)""",
                             before["original"]) is False


def test_late_thumbnail_response_is_dropped_after_logout(tmp_path):
    with _library(tmp_path, hold=True) as (page, a, b, requests):
        _login_ui(page, "tester", "Password123!")
        page.wait_for_function("() => window.__heldThumbs.length > 0")
        page.evaluate("""() => {
          window.__oldImage=document.querySelector('#mediaGrid img.media-thumb-img');
        }""")
        _logout_ui(page)
        page.evaluate("""() => {
          window.__holdThumbs=false;
          window.__heldThumbs.splice(0).forEach(release=>release());
        }""")
        _login_ui(page, "userb", "PasswordB123!")
        page.wait_for_function(
            "() => [...document.querySelectorAll('#mediaGrid img.media-thumb-img')].some(i=>i.naturalWidth>0)"
        )
        _settle(page)
        assert page.evaluate("() => window.__oldImage.getAttribute('src')") is None
        assert page.evaluate("() => VP_THUMB_MEMORY.stats().count") <= 4
