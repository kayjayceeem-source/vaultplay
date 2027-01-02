"""v1.7.3 hands-on regression checks (layout + phone viewer swipe).

Fails when, at 390x844, 960x540@DPR2, 1920x1080, 3840x2160@DPR1 or 1920x1080@DPR2:
- any visible text is below 12px,
- a button label is wrapped or clipped,
- a visible control is clipped by the viewport or a non-scrollable container,
- two visible buttons overlap,
- an open menu is clipped by its container or the viewport,
- visible text is painted under a control (e.g. viewer title under the info button).
Also checks the phone viewer changes item on a horizontal swipe, the Studio project
menu is fully visible, and large screens give the viewer and Studio preview more space.
Synthetic media only; isolated temp paths from the shared fixture.
"""
from __future__ import annotations

import pytest
from playwright.sync_api import sync_playwright

from tests.test_v173_layout_and_overlays_browser import live_server, _login_page, _open_studio_with_clip  # noqa: F401

AUDIT_JS = r'''window.__kpAudit = function () {
  const shown = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    if (r.bottom <= 0 || r.right <= 0 || r.top >= innerHeight || r.left >= innerWidth) return false;
    for (let p = el; p; p = p.parentElement) {
      if (p.hidden) return false;
      const pc = getComputedStyle(p);
      if (pc.display === 'none' || pc.visibility === 'hidden' || Number(pc.opacity) === 0) return false;
    }
    return true;
  };
  const desc = (el) => el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + (el.classList.length ? '.' + [...el.classList].slice(0, 2).join('.') : '');
  const out = { smallText: [], clippedLabels: [], wrappedLabels: [], clippedControls: [], overlappingButtons: [], clippedMenus: [], textUnderControl: [] };

  // 1. Visible text below 12px (including CSS transform scaling).
  const textEls = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (walker.nextNode()) {
    const n = walker.currentNode;
    if (n.nodeValue.trim() && n.parentElement) textEls.add(n.parentElement);
  }
  for (const el of textEls) {
    if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'TITLE'].includes(el.tagName) || !shown(el) || !paintedText(el)) continue;
    let scale = 1;
    for (let p = el; p && p !== document.documentElement; p = p.parentElement) {
      const t = getComputedStyle(p).transform;
      if (t && t !== 'none') { const m = new DOMMatrix(t); scale *= Math.hypot(m.a, m.b); }
    }
    const eff = parseFloat(getComputedStyle(el).fontSize) * scale;
    if (eff < 11.95) out.smallText.push(desc(el) + ' ' + eff.toFixed(1) + 'px "' + el.textContent.trim().slice(0, 20) + '"');
  }

  // Text counts as visible only when it is the topmost painted content at its center.
  function paintedText(el) {
    const r = el.getBoundingClientRect();
    const x = Math.min(innerWidth - 1, Math.max(0, r.left + Math.min(r.width / 2, 12)));
    const y = Math.min(innerHeight - 1, Math.max(0, r.top + r.height / 2));
    const hit = document.elementFromPoint(x, y);
    return !!hit && (hit === el || el.contains(hit) || hit.contains(el));
  }
  const painted = (el, x, y) => { const hit = document.elementFromPoint(x, y); return !!hit && (hit === el || el.contains(hit)); };
  const buttons = [...document.querySelectorAll('button, [role=button], summary')].filter(shown);
  for (const b of buttons) {
    const r = b.getBoundingClientRect();
    const label = b.textContent.trim();
    const cs = getComputedStyle(b);
    // 2a. Clipped label text.
    if (label && b.scrollWidth > b.clientWidth + 1 && cs.overflowX !== 'visible' && !b.querySelector('svg, img')) {
      out.clippedLabels.push(desc(b) + ' "' + label.slice(0, 20) + '"');
    }
    // 2b. Label wrapped onto two lines.
    const rects = [];
    const w = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
    while (w.nextNode()) {
      if (!w.currentNode.nodeValue.trim()) continue;
      const rg = document.createRange(); rg.selectNodeContents(w.currentNode);
      for (const q of rg.getClientRects()) if (q.width > 0) rects.push(q);
    }
    if (rects.length > 1) {
      const tops = rects.map(q => q.top);
      if (Math.max(...tops) - Math.min(...tops) > rects[0].height * 0.6) out.wrappedLabels.push(desc(b) + ' "' + label.slice(0, 24) + '"');
    }
    // 3a. Control clipped by the viewport or by a non-scrollable ancestor.
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    const onScreen = cx >= 0 && cy >= 0 && cx < innerWidth && cy < innerHeight;
    const reachable = onScreen && painted(b, cx, cy);
    if (!reachable) continue; // covered by an overlay or offscreen: not part of this screen's controls
    // v1.9.1: the phone Studio toolbar intentionally peeks at the next tool; it scrolls horizontally.
    const toolRow = innerWidth <= 768 ? b.closest('#stNleToolbar') : null;
    const scrollsHorizontally = !!toolRow && toolRow.scrollWidth > toolRow.clientWidth + 1 &&
      /(auto|scroll)/.test(getComputedStyle(toolRow).overflowX);
    const outsideX = !scrollsHorizontally && (r.right > innerWidth + 1 || r.left < -1);
    if (outsideX || r.bottom > innerHeight + 1 || r.top < -1) out.clippedControls.push(desc(b) + ' "' + label.slice(0, 16) + '" outside viewport');
    for (let p = b.parentElement; p && p !== document.body; p = p.parentElement) {
      const pc = getComputedStyle(p);
      const ox = pc.overflowX, oy = pc.overflowY;
      if (/(auto|scroll)/.test(ox) || /(auto|scroll)/.test(oy)) break;
      if (/(hidden|clip)/.test(ox) || /(hidden|clip)/.test(oy)) {
        const pr = p.getBoundingClientRect();
        if (r.right > pr.right + 3 || r.left < pr.left - 3 || r.bottom > pr.bottom + 3 || r.top < pr.top - 3) {
          out.clippedControls.push(desc(b) + ' "' + label.slice(0, 16) + '" clipped by ' + desc(p));
        }
        break;
      }
    }
  }
  // 3b. Overlapping buttons: both painted at the overlap.
  const live = buttons.filter(b => { const r = b.getBoundingClientRect(); return painted(b, r.left + r.width / 2, r.top + r.height / 2); });
  for (let i = 0; i < live.length; i++) for (let j = i + 1; j < live.length; j++) {
    const a = live[i], b = live[j];
    if (a.contains(b) || b.contains(a)) continue;
    const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
    const ix = Math.min(ra.right, rb.right) - Math.max(ra.left, rb.left);
    const iy = Math.min(ra.bottom, rb.bottom) - Math.max(ra.top, rb.top);
    if (ix > 2 && iy > 2) out.overlappingButtons.push(desc(a) + ' <-> ' + desc(b));
  }
  // 4. Open menus clipped by viewport or container, or covered.
  for (const m of document.querySelectorAll('[role=menu], .st-more-menu, .ql-overflow-menu')) {
    if (m.hidden || !shown(m)) continue;
    const r = m.getBoundingClientRect();
    if (r.right > innerWidth + 1 || r.left < -1 || r.bottom > innerHeight + 1 || r.top < -1) out.clippedMenus.push(desc(m) + ' outside viewport');
    for (let p = m.parentElement; p && p !== document.body && p !== document.documentElement; p = p.parentElement) {
      const pc = getComputedStyle(p);
      if (/(hidden|clip|auto|scroll)/.test(pc.overflowX) || /(hidden|clip|auto|scroll)/.test(pc.overflowY)) {
        const pr = p.getBoundingClientRect();
        if (r.right > pr.right + 1 || r.left < pr.left - 1 || r.bottom > pr.bottom + 1 || r.top < pr.top - 1) out.clippedMenus.push(desc(m) + ' clipped by ' + desc(p));
        break;
      }
    }
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    if (cx >= 0 && cy >= 0 && cx < innerWidth && cy < innerHeight && !painted(m, cx, cy)) out.clippedMenus.push(desc(m) + ' covered at center');
  }
  // 5. Visible text painted underneath a control (e.g. viewer title under the info button).
  for (const el of textEls) {
    if (!shown(el) || !paintedText(el) || el.closest('button, [role=button]')) continue;
    if (el.closest('.toast, .st-toast, [role=status], [role=alert]')) continue;
    const box = el.getBoundingClientRect();
    const rg = document.createRange(); rg.selectNodeContents(el);
    for (const raw of rg.getClientRects()) {
      const tr = {left: Math.max(raw.left, box.left), right: Math.min(raw.right, box.right), top: Math.max(raw.top, box.top), bottom: Math.min(raw.bottom, box.bottom)};
      tr.width = tr.right - tr.left; tr.height = tr.bottom - tr.top;
      if (tr.width < 2 || tr.height < 2) continue;
      for (const b of live) {
        if (b.contains(el)) continue;
        const br = b.getBoundingClientRect();
        const ix = Math.min(tr.right, br.right) - Math.max(tr.left, br.left);
        const iy = Math.min(tr.bottom, br.bottom) - Math.max(tr.top, br.top);
        if (ix > 3 && iy > 3) {
          const cx = Math.max(tr.left, br.left) + ix / 2, cy = Math.max(tr.top, br.top) + iy / 2;
          if (painted(b, cx, cy)) out.textUnderControl.push('"' + el.textContent.trim().slice(0, 16) + '" under ' + desc(b));
        }
      }
    }
  }
  return out;
};'''

VIEWPORTS = [
    (390, 844, 3, True),
    (960, 540, 2, False),
    (1920, 1080, 1, False),
    (3840, 2160, 1, False),
    (1920, 1080, 2, False),
]

# Known, intentional overlaps that are not layout defects:
# - timeline "add" rows are stacked lanes whose hit boxes touch at lane borders.
IGNORE_OVERLAP = ("st-nle-audio-empty", "st-nle-ov-empty")


def _audit(page):
    return page.evaluate(AUDIT_JS)


def _problems(result):
    problems = {}
    for key, items in result.items():
        kept = list(items)
        if key == "overlappingButtons":
            kept = [x for x in kept if not all(tok in x for tok in IGNORE_OVERLAP) and not all(p in x for p in ("st-nle-ov-empty", "st-nle-ov-empty"))]
        # Sidebar footer items scroll inside the sidebar; they are reachable by scrolling.
        if key == "clippedControls":
            kept = [x for x in kept if "footer-item" not in x]
        if kept:
            problems[key] = kept
    return problems


def _open_studio(page, mobile):
    if mobile:
        page.click('[data-testid="mobile-nav-more"]')
        page.wait_for_timeout(400)
        page.locator("#studioNavBtn").click()
        page.wait_for_timeout(600)
        if page.locator(".st-nle-stage").count() == 0:
            btn = page.locator("button:has-text('새 프로젝트'), [data-testid='studio-new-project']")
            if btn.count():
                btn.first.click()
                page.wait_for_selector(".st-nle-stage", timeout=10000)
        if page.locator(".st-stage-frame").count() == 0:
            if page.locator('[data-testid="studio-picker-backdrop"]').count() == 0:
                page.locator(".st-stage-empty button").first.click()
            cards = page.locator('[data-testid="studio-picker-backdrop"] .media-card, [data-testid="studio-picker-backdrop"] .stp-card')
            cards.first.click()
            add = page.locator('[data-testid="studio-picker-backdrop"] button.uk-btn-primary, [data-testid="studio-picker-backdrop"] button:has-text("추가")')
            if add.count():
                add.first.click()
            page.wait_for_selector(".st-stage-frame", timeout=10000)
    else:
        _open_studio_with_clip(page)
    page.wait_for_timeout(700)


def _back_to_library(page, url):
    page.goto(url, wait_until="domcontentloaded")
    page.wait_for_selector(".media-card", timeout=15000)


def test_layout_rules_across_viewports(live_server):
    failures = []
    metrics = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/usr/bin/google-chrome")
        for w, h, dpr, mobile in VIEWPORTS:
            tag = f"{w}x{h}@dpr{dpr}"
            ctx = browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=dpr, is_mobile=mobile, has_touch=mobile)
            page = ctx.new_page()
            _login_page(page, live_server["url"])

            def check(screen):
                page.wait_for_timeout(500)
                probs = _problems(_audit(page))
                if probs:
                    failures.append(f"{tag}/{screen}: {probs}")

            check("library")
            metrics[tag + "/rowH"] = page.evaluate("() => parseFloat(getComputedStyle(document.getElementById('mediaGrid')).getPropertyValue('--justified-row-h'))")
            page.locator(".media-card").first.click()
            page.wait_for_timeout(900)
            check("viewer")
            metrics[tag + "/viewer"] = page.evaluate("() => { const r = document.querySelector('.ql-sheet').getBoundingClientRect(); return [r.width, r.height]; }")

            _back_to_library(page, live_server["url"])
            _open_studio(page, mobile)
            check("studio")
            if mobile:
                unreachable = page.evaluate('''() => {
                  const bar = document.getElementById('stNleToolbar');
                  const previous = bar.scrollLeft;
                  const bad = [];
                  for (const button of bar.querySelectorAll('button')) {
                    if (button.hidden || !button.getClientRects().length) continue;
                    const before = button.getBoundingClientRect();
                    const row = bar.getBoundingClientRect();
                    bar.scrollTo({left: bar.scrollLeft + before.left - row.left - (row.width - before.width) / 2, behavior: 'instant'});
                    const r = button.getBoundingClientRect();
                    const br = bar.getBoundingClientRect();
                    if (r.left < br.left - 1 || r.right > br.right + 1 || r.top < br.top - 1 || r.bottom > br.bottom + 1) {
                      bad.push(button.textContent.trim());
                    }
                  }
                  bar.scrollTo({left: previous, behavior: 'instant'});
                  return bad;
                }''')
                if unreachable:
                    failures.append(f"{tag}/studio: toolbar tools unreachable by scrolling: {unreachable}")
            metrics[tag + "/studio"] = page.evaluate("""() => {
                const s = document.querySelector('.st-nle-stage').getBoundingClientRect();
                const t = document.querySelector('.st-nle-timeline').getBoundingClientRect();
                return {stageH: s.height, timelineH: t.height, vh: innerHeight};
            }""")
            more = page.locator("#stProjectMoreBtn")
            if more.count() and more.first.is_visible():
                more.first.click()
                page.wait_for_timeout(300)
                if not page.locator("#stProjectMoreMenu").is_visible():
                    failures.append(f"{tag}: project menu did not open")
                check("studio-more-menu")
                menu_box = page.evaluate("""() => {
                    const m = document.getElementById('stProjectMoreMenu');
                    const r = m.getBoundingClientRect();
                    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
                    return {w: r.width, h: r.height, inside: r.left >= 0 && r.top >= 0 && r.right <= innerWidth && r.bottom <= innerHeight, onTop: !!hit && m.contains(hit), parent: m.parentElement.tagName};
                }""")
                if not (menu_box["inside"] and menu_box["onTop"] and menu_box["h"] > 20):
                    failures.append(f"{tag}: project menu not fully visible {menu_box}")
            else:
                failures.append(f"{tag}: project ••• button not visible")
            ctx.close()
        browser.close()

    # Large screen uses its space: viewer sheet and library thumbnails grow past desktop size.
    if not metrics["3840x2160@dpr1/viewer"][0] > metrics["1920x1080@dpr1/viewer"][0] * 1.5:
        failures.append(f"4K viewer did not grow: {metrics['3840x2160@dpr1/viewer']} vs {metrics['1920x1080@dpr1/viewer']}")
    if not metrics["3840x2160@dpr1/rowH"] > metrics["1920x1080@dpr1/rowH"] * 1.3:
        failures.append("4K library thumbnails stayed desktop-sized")
    for tag in ("3840x2160@dpr1", "1920x1080@dpr2", "960x540@dpr2"):
        m = metrics[tag + "/studio"]
        if not m["stageH"] > m["timelineH"]:
            failures.append(f"{tag}: timeline larger than preview {m}")
        if not m["stageH"] >= m["vh"] * 0.4:
            failures.append(f"{tag}: preview too small {m}")
    assert not failures, "\n".join(failures)


def _swipe(page, x0, y0, x1, y1, steps=8):
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x0, "y": y0}]})
    for i in range(1, steps + 1):
        cdp.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": x0 + (x1 - x0) * i / steps, "y": y0 + (y1 - y0) * i / steps}]})
        page.wait_for_timeout(16)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.wait_for_timeout(700)


def test_phone_viewer_horizontal_swipe_changes_item(live_server):
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/usr/bin/google-chrome")
        ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=3, is_mobile=True, has_touch=True)
        page = ctx.new_page()
        _login_page(page, live_server["url"])
        page.locator(".media-card").first.click()
        page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=10000)
        page.wait_for_timeout(800)

        def current():
            return page.evaluate("""() => {
                const t = document.querySelector('#qlVideoTitle, #qlPhotoTitle');
                const titles = [...document.querySelectorAll('.ql-title')].filter(e => e.offsetParent !== null).map(e => e.textContent.trim());
                const v = document.querySelector('.st-preview-video, #qlVideo');
                return titles.join('|') + '|' + (v ? (v.currentSrc || v.src || '') : '');
            }""")

        before = current()
        _swipe(page, 320, 420, 70, 425)
        after_left = current()
        assert after_left != before, f"swipe left did not change item: {before!r}"
        _swipe(page, 70, 420, 320, 425)
        after_right = current()
        assert after_right != after_left, f"swipe right did not change item: {after_left!r}"
        scale = page.evaluate("() => window.visualViewport ? window.visualViewport.scale : 1")
        assert abs(scale - 1) < 0.01, f"app shell zoomed: {scale}"
        ctx.close()
        browser.close()
