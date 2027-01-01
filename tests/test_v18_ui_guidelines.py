"""Browser tests for v1.8 Web Interface Guidelines fixes, spacing token alignment, and lazy JS load."""

from __future__ import annotations

from pathlib import Path

from tests.test_download_retry_feedback import _Server, _launch, login


def test_v18_ui_guidelines_focus_cls_tokens_and_destructive_confirm(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            # 1. Measure CLS on initial load via PerformanceObserver injected before load
            page.add_init_script("""
                window.__kpCls = 0;
                try {
                  new PerformanceObserver((list) => {
                    for (const entry of list.getEntries()) {
                      if (!entry.hadRecentInput) window.__kpCls += entry.value;
                    }
                  }).observe({ type: 'layout-shift', buffered: true });
                } catch (_e) {}
            """)
            login(page, srv.base)
            page.wait_for_timeout(400)

            # 1a. Verify CLS < 0.05 (no layout shift on load)
            cls_val = page.evaluate("() => window.__kpCls || 0")
            assert cls_val < 0.05, f"CLS too high on initial load: {cls_val}"

            # 2. Verify ui-kit 0.4.0 spacing token alignment (--uk-space-5 = 24px, --uk-space-6 = 32px, tablet margin = 24px)
            tokens = page.evaluate("""() => {
                const cs = getComputedStyle(document.documentElement);
                return {
                    s5: cs.getPropertyValue('--uk-space-5').trim(),
                    s6: cs.getPropertyValue('--uk-space-6').trim(),
                    s20: cs.getPropertyValue('--uk-space-20px').trim(),
                    tabletMargin: cs.getPropertyValue('--uk-grid-margin-tablet').trim(),
                };
            }""")
            assert tokens["s5"] == "24px", tokens
            assert tokens["s6"] == "32px", tokens
            assert tokens["s20"] == "20px", tokens
            assert tokens["tabletMargin"] == "24px", tokens

            # 3. Verify visible keyboard focus ring when Tabbing through interactive controls
            page.keyboard.press("Tab")
            page.keyboard.press("Tab")
            focus_info = page.evaluate("""() => {
                const el = document.activeElement;
                if (!el || el === document.body) return null;
                const cs = getComputedStyle(el);
                return {
                    tag: el.tagName,
                    outlineStyle: cs.outlineStyle,
                    outlineWidth: parseFloat(cs.outlineWidth) || 0,
                    boxShadow: cs.boxShadow,
                };
            }""")
            assert focus_info is not None
            has_ring = (focus_info["outlineStyle"] != "none" and focus_info["outlineWidth"] >= 1.0) or (
                focus_info["boxShadow"] not in ("", "none")
            )
            assert has_ring, f"Focused element lacks visible keyboard focus ring: {focus_info}"

            # 4. Verify destructive 'cancel-active' requires confirmation before calling API (also exercises lazy-loaded downloads.js)
            cancel_calls: list[str] = []
            page.route(
                "**/api/downloads/bulk/cancel-active",
                lambda r: (cancel_calls.append(r.url), r.fulfill(status=200, body='{"ok":true}')),
            )
            page.wait_for_function("() => window.VP_DOWNLOADS && !window.VP_DOWNLOADS.__isLazyShim", timeout=8000)
            page.evaluate("""() => {
                const btn = document.getElementById('dlCancelActiveBtn');
                if (btn) { btn.hidden = false; btn.disabled = false; btn.click(); }
            }""")
            page.locator("text=진행 중인 다운로드 모두 취소").wait_for(state="visible", timeout=4000)
            assert cancel_calls == [], "Destructive cancel-active fired BEFORE confirmation!"
            assert errors == [], f"Unexpected page errors: {errors}"
        finally:
            browser.close()
