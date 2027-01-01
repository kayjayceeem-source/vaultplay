"""Retry responses must not overwrite progress already delivered by SSE."""
import pytest

from app.db import db_conn
from test_download_retry_feedback import RetryEnv, login, wait_db
from test_v161_d_behavior_extra import _Server, _launch


@pytest.mark.parametrize("scope", ["individual", "batch"])
def test_retry_response_keeps_progress_pushed_before_response(tmp_path, monkeypatch, scope):
    from playwright.sync_api import sync_playwright

    batch = scope == "batch"
    with _Server(tmp_path) as srv, sync_playwright() as p:
        env = RetryEnv(srv, tmp_path, monkeypatch, batch=batch, count=1 if not batch else 3)
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        panel = page.locator('[data-testid="activity-popover"]')
        try:
            # Avoid the simulated rate limit; this test only exercises response ordering.
            for i in range(env.count):
                env.calls[i] = 1
            login(page, srv.base)
            endpoint = (
                "**/api/downloads/batches/retrybatch/retry-failed"
                if batch else "**/api/downloads/*/retry"
            )
            held = []

            def hold_response(route):
                response = route.fetch()
                held.append((route, response))

            page.route(endpoint, hold_response)
            page.evaluate("""() => {
              window.__earlyRetries = [];
              window.VP_EVENTS.subscribe(ev => {
                if (ev.type === 'download_changed' && ev.job) {
                  window.__earlyRetries.push({
                    url: ev.job.url, status: ev.job.status, progress: ev.job.progress_pct
                  });
                }
              });
            }""")
            env.proceed.set()
            target = "retrydemo01" if batch else "retrydemo00"
            if batch:
                card = page.locator('[data-batch-id="retrybatch"]')
                card.locator(".dl-batch-toggle").click()
                card.locator('[data-testid="dl-batch-retry"]').click()
            else:
                page.locator('[data-testid="activity-open"]').click()
                panel.locator('[data-testid="activity-retry"]').first.click()

            # YouTube runs only two downloads at a time, and worker threads race for those slots.
            # Any batch item that reports progress proves the early SSE update arrived.
            targets = ["retrydemo00", "retrydemo01", "retrydemo02"] if batch else [target]
            page.wait_for_function("""targets => window.__earlyRetries.some(
                ev => targets.some(t => ev.url.endsWith(t)) && ev.status === 'downloading' && ev.progress === 42
            )""", arg=targets, timeout=15000)
            assert len(held) == 1

            if not batch:
                active = panel.locator('[data-testid="activity-group-active"] .uk-activity-row')
                assert active.count() == 1, panel.inner_text()

            route, response = held[0]
            route.fulfill(response=response)
            page.unroute(endpoint)

            if not batch:
                page.wait_for_function("""() => {
                    const rows = [...document.querySelectorAll(
                        '[data-testid="activity-group-active"] .uk-activity-row')];
                    return rows.length === 1 && rows[0].textContent.includes('받는 중 · 42%')
                        && [...rows[0].querySelectorAll('[data-testid="activity-cancel"]')]
                            .some(b => !b.disabled);
                }""", timeout=10000)
                row = panel.locator('[data-testid="activity-group-active"] .uk-activity-row')
                jid = row.get_attribute("data-activity-key").split(":", 1)[1]
                with db_conn(env.db) as con:
                    db_status = con.execute("SELECT status FROM download_jobs WHERE id=?", (jid,)).fetchone()
                assert db_status["status"] == "downloading"
                row.locator('[data-testid="activity-cancel"]').click(timeout=5000)
                wait_db(page, env.db, lambda rows: any(
                    r["id"] == jid and r["status"] == "canceled" for r in rows
                ), timeout=15)
            else:
                page.wait_for_function("""() => [...document.querySelectorAll('.dl-job-row')]
                    .filter(r => r.dataset.downloadStatus === 'downloading'
                              && r.textContent.includes('받는 중 · 42%')).length > 0""",
                    timeout=10000)
                env.finish.set()
                page.wait_for_function("""() => {
                    const s = document.querySelector('[data-testid="dl-retry-summary"]');
                    return s && s.textContent.includes('다시 시도 결과');
                }""", timeout=15000)
                with db_conn(env.db) as con:
                    statuses = [r["status"] for r in con.execute("SELECT status FROM download_jobs")]
                assert statuses == ["done", "done", "done"], statuses
                assert "완료 3" in page.locator('[data-testid="dl-retry-summary"]').inner_text()
        finally:
            env.release()
            browser.close()
