"""Real-click tests for the top-bar activity center."""
from __future__ import annotations

import os
import time
from pathlib import Path

from app.db import db_conn, db_write_conn
from test_download_retry_feedback import RetryEnv, contrast, login, wait_db
from test_v161_d_behavior_extra import _Server, _launch


def sidebar_geometry(page):
    return page.evaluate("""() => [...document.querySelectorAll('#sidebar nav button, #sidebar .sidebar-footer button')]
      .filter(e => e.getBoundingClientRect().width > 0)
      .map(e => {
        const r = e.getBoundingClientRect();
        return {id: e.dataset.testid || e.id, x: Math.round(r.x), y: Math.round(r.y),
                w: Math.round(r.width), h: Math.round(r.height)};
      })""")


def test_activity_center_groups_actions_dismissal_and_idle(tmp_path: Path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        env = RetryEnv(srv, tmp_path, monkeypatch)
        # The individual first attempt below uses item 3, which succeeds without a rate limit.
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "401" not in m.text else None)
        folder = os.environ.get("KP_RETRY_SHOTS")
        button = page.locator('[data-testid="activity-open"]')
        panel = page.locator('[data-testid="activity-popover"]')

        def open_panel():
            if panel.is_hidden():
                button.click()
            panel.wait_for(state="visible")

        def shots(label):
            if not folder:
                return
            for width, height in [(1024, 640), (1440, 900)]:
                page.set_viewport_size({"width": width, "height": height})
                for theme in ["light", "dark"]:
                    page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
                    page.wait_for_timeout(250)
                    page.screenshot(path=str(Path(folder) / f"after-activity-{label}-{width}x{height}-{theme}.png"))
                    box = panel.bounding_box()
                    assert box
                    assert abs(box["width"] - 360) <= 1, box
                    assert box["height"] <= height * .6 + 1, box
                    assert box["x"] >= 0 and box["x"] + box["width"] <= width + 1, box
                    for selector in [".uk-activity-row-title", ".uk-activity-detail", ".uk-activity-group-title"]:
                        assert contrast(page, "#activityPopover " + selector) >= 4.5, (selector, theme)
            page.set_viewport_size({"width": 1440, "height": 900})
            page.evaluate("() => document.documentElement.setAttribute('data-theme', 'light')")

        try:
            login(page, srv.base)
            page.locator('[data-testid="nav-library"]').click()
            assert page.locator("#sidebar #sidebarTaskbar").count() == 0
            assert page.locator(".topbar-actions #activityBtn").count() == 1
            page.wait_for_function("() => !document.getElementById('activityFailureDot').hidden")
            assert page.locator("#activityCount").inner_text() == "6"

            order = page.evaluate("""() => [...document.querySelector('.topbar-actions').children]
                .map(e => e.id).filter(Boolean)""")
            assert order.index("quickDownloadBtn") < order.index("activityBtn") < order.index("uploadBtn")

            before = sidebar_geometry(page)
            open_panel()
            page.locator('[data-testid="activity-group-failed"] .uk-activity-row').first.wait_for(state="visible")
            assert panel.locator('[data-testid="activity-group-failed"] .uk-activity-row').count() == 6
            assert "비공개 영상" in panel.inner_text()
            shots("failed")

            page.keyboard.press("Escape")
            assert panel.is_hidden()
            assert sidebar_geometry(page) == before

            # Individual retry, then complete it to produce a recent completed item.
            open_panel()
            third = panel.locator(".uk-activity-row").filter(has_text="샘플 영상 3")
            third.locator('[data-testid="activity-retry"]').click()
            page.locator(".toast", has_text="실패 1개를 다시 시도해요").wait_for(state="visible")
            page.wait_for_function("""() => document.querySelector('[data-testid="activity-group-active"]')
                .textContent.includes('샘플 영상 3')""")
            env.release()
            page.wait_for_function("""() => {
                const e = document.querySelector('[data-testid="activity-group-done"]');
                return e && !e.hidden && e.textContent.includes('완료');
            }""", timeout=15000)
            page.wait_for_function("() => !document.querySelector('[data-testid=\"activity-group-active\"] .uk-activity-row')")

            # Hold subsequent attempts to observe a mixed running/failed/completed panel.
            env.proceed.clear()
            env.finish.clear()
            # Rate-limit countdowns are tested separately; keep this activity test to inline actions.
            env.calls[0] = 1
            panel.locator('[data-testid="activity-retry-all"]').click()
            page.locator(".toast", has_text="실패 5개를 다시 시도해요").wait_for(state="visible")
            # Countdown behavior is covered by the dedicated retry tests.
            env.proceed.set()
            page.wait_for_function("""() => [...document.querySelectorAll('#activityPopover .uk-activity-row')]
                .some(e => e.textContent.includes('받는 중 · 42%'))""", timeout=15000)
            assert page.locator("#activityBtn").evaluate("e => e.classList.contains('is-running')")
            shots("running")

            # Cancel one running download inline (existing undo flow).
            running = panel.locator('[data-testid="activity-group-active"] .uk-activity-row').filter(
                has_text="받는 중"
            ).first
            running_key = running.get_attribute("data-activity-key").split(":", 1)[1]
            running.locator('[data-testid="activity-cancel"]').click()
            wait_db(page, env.db, lambda rows: any(r["id"] == running_key and r["status"] == "canceled" for r in rows), timeout=15)

            # Wake any rate-limited mock jobs after allowing the controller to observe them.
            with db_write_conn(env.db) as con:
                con.execute("UPDATE download_jobs SET wake_at='2000-01-01T00:00:00+00:00' WHERE status='sleeping'")
            env.worker._clear_youtube_rate_limit()
            env.worker.wake_due_canary()

            # Cancel was shown as removed from the active list.
            assert panel.is_visible()
            env.finish.set()
            env.rate_sleep_sec = .2
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                with db_write_conn(env.db) as con:
                    sleeping = con.execute("SELECT COUNT(*) FROM download_jobs WHERE status='sleeping'").fetchone()[0]
                    if sleeping:
                        con.execute("UPDATE download_jobs SET wake_at='2000-01-01T00:00:00+00:00' WHERE status='sleeping'")
                if sleeping:
                    env.worker._clear_youtube_rate_limit()
                    env.worker.wake_due_canary()
                with db_conn(env.db) as con:
                    active = con.execute(
                        "SELECT COUNT(*) FROM download_jobs WHERE status IN ('queued','downloading','sleeping','ingesting')"
                    ).fetchone()[0]
                if not active:
                    break
                page.wait_for_timeout(200)
            assert active == 0

            page.wait_for_function("""() => {
                const e = document.querySelector('[data-testid="activity-group-failed"]');
                return e && !e.hidden && e.textContent.includes('다시 실패');
            }""", timeout=10000)

            view = panel.locator('[data-testid="activity-view"]').first
            view.click()
            assert panel.is_hidden()
            page.wait_for_function("""() => {
                const q = document.getElementById('qlVideoEl');
                return q && (q.getAttribute('src') || q.querySelector('source')) ;
            }""", timeout=8000)
            page.keyboard.press("Escape")
            page.locator("#qlVideoStage").wait_for(state="hidden")
            assert page.locator("#downloadsView").is_hidden()
            page.locator('[data-testid="nav-library"]').click()

            open_panel()
            page.locator("#viewTitle").click()
            page.wait_for_function("() => document.getElementById('activityPopover').hidden")

            open_panel()
            panel.locator('[data-testid="activity-open-jobs"]').click()
            page.locator("#jobsView").wait_for(state="visible")
            assert panel.is_hidden()

            open_panel()
            panel.locator('[data-testid="activity-open-downloads"]').click()
            page.locator("#downloadsView").wait_for(state="visible")
            assert panel.is_hidden()

            open_panel()
            panel.locator('[data-testid="activity-pause-all"]').wait_for(state="hidden")
            clear = panel.locator('[data-testid="activity-clear-done"]')
            clear.wait_for(state="visible")
            with page.expect_response(lambda r: r.url.endswith("/api/downloads/bulk/clear-done")) as cleared:
                clear.click()
            assert cleared.value.ok
            page.keyboard.press("Escape")

            # With the panel closed and no active jobs, download and job polling stops.
            page.wait_for_timeout(1200)
            requests = []
            page.on("request", lambda r: requests.append(r.url) if (
                "/api/downloads" in r.url or "/api/jobs" in r.url or "/api/v1/jobs" in r.url
            ) else None)
            page.wait_for_timeout(2200)
            assert requests == [], requests
            assert errors == [], errors
        finally:
            env.release()
            browser.close()


def test_activity_center_pause_and_resume(tmp_path: Path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        env = RetryEnv(srv, tmp_path, monkeypatch, count=2)
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1024, "height": 640})
        try:
            login(page, srv.base)
            page.locator('[data-testid="activity-open"]').click()
            page.locator('[data-testid="activity-retry-all"]').click()
            pause = page.locator('[data-testid="activity-pause-all"]')
            pause.wait_for(state="visible")
            wait_db(page, env.db, lambda rows: len(rows) == 4)
            with page.expect_response(lambda r: r.request.method == "POST" and "pause" in r.url) as paused:
                pause.click()
            assert paused.value.ok
            page.wait_for_function("() => document.getElementById('activityPauseBtn').textContent === '전체 재개'")
            with db_conn(env.db) as con:
                owner = env.uid
            assert env.worker.is_all_paused(owner)
            page.wait_for_function("() => !document.getElementById('activityPauseBtn').disabled")
            with page.expect_response(lambda r: r.request.method == "POST" and "resume" in r.url) as resumed:
                pause.click()
            assert resumed.value.ok
            assert not env.worker.is_all_paused(owner)
        finally:
            env.release()
            browser.close()
