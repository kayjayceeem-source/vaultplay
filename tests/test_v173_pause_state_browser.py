"""The pause-all controls must follow the server even when an old update arrives late."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from app.db import db_conn
from test_v161_d_behavior_extra import _Server, _launch
from test_v163_workflows import StepCounter, _login


INIT = """(() => {
  const Original = window.EventSource;
  window.EventSource = class extends Original {
    constructor(...args) {
      super(...args);
      window.__downloadTestStream = this;
      this.addEventListener("delta", event => {
        try { window.__downloadTestLastEvent = JSON.parse(event.data); } catch (_) {}
      });
    }
  };
})();"""


def test_pause_controls_ignore_stale_events_and_follow_other_tabs(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        with db_conn(srv.app.state.settings.db_path) as con:
            uid = con.execute("SELECT id FROM users WHERE username = 'tester'").fetchone()[0]

        worker = srv.app.state.download_worker
        browser = _launch(p)
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            context.add_init_script(INIT)
            page = context.new_page()
            page.goto(srv.base)
            sc = StepCounter(page)
            _login(page, sc)
            sc.click('[data-testid="nav-downloads"]')
            page.wait_for_function("() => window.VP_EVENTS && VP_EVENTS.isConnected()")

            pause = page.locator('[data-testid="dl-pause-all"]')
            resume = page.locator('[data-testid="dl-all-paused-resume"]')
            pause.click()
            expect(resume).to_be_visible()
            expect(pause).to_be_enabled()
            page.wait_for_function(
                "async () => (await (await fetch('/api/downloads?status=active&limit=1')).json()).all_paused === true"
            )

            def deliver(paused: bool) -> None:
                page.evaluate(
                    """([uid, paused]) => {
                      const cursor = window.VP_EVENTS.getCursor() || 0;
                      window.__downloadTestStream.dispatchEvent(new MessageEvent("delta", {
                        data: JSON.stringify({
                          id: cursor + 100000,
                          user_id: uid,
                          type: "download_changed",
                          entity_id: "stale-test-job",
                          job: null,
                          all_paused: paused
                        })
                      }));
                    }""",
                    [uid, paused],
                )

            # An event captured before pause-all arrives after the pause has completed.
            deliver(False)
            page.wait_for_timeout(300)
            expect(resume).to_be_visible()
            expect(pause).to_have_attribute("aria-pressed", "true")

            # A real change made in another tab must still update this page.
            worker.resume_all(uid)
            deliver(False)
            expect(resume).to_be_hidden()
            expect(pause).to_have_attribute("aria-pressed", "false")

            worker.pause_all(uid)
            deliver(True)
            expect(resume).to_be_visible()
            expect(pause).to_have_attribute("aria-pressed", "true")
        finally:
            browser.close()
