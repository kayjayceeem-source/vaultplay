"""Real-click retry feedback tests with isolated synthetic downloads."""
from __future__ import annotations

import base64
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from app.auth import utc_now_iso
from app.db import db_conn, db_write_conn
from test_v161_d_behavior_extra import _Server, _launch

PRIVATE = "ERROR: Private video. Sign in if you've been granted access"
FORMAT = "ERROR: Requested format is not available"
RATE = "ERROR: HTTP Error 429: Too Many Requests"


def wait_db(page, db, predicate, timeout=15):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        with db_conn(db) as con:
            last = [dict(r) for r in con.execute("SELECT id, url, status, error_message FROM download_jobs")]
        if predicate(last):
            return last
        page.wait_for_timeout(50)
    raise AssertionError(f"database condition not reached: {last}")


class RetryEnv:
    def __init__(self, srv, tmp_path, monkeypatch, batch=False, count=6):
        self.srv = srv
        self.db = srv.app.state.settings.db_path
        self.worker = srv.app.state.download_worker
        self.retrying = False
        self.proceed = threading.Event()
        self.finish = threading.Event()
        self.calls = {}
        self.limit_triggered = False
        self.limit_first_retry = False
        self.lock = threading.Lock()
        self.rate_sleep_sec = 30.0
        self.base = tmp_path / "retry_base.mp4"
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=navy:s=160x90:d=0.5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(self.base)
        ], check=True)
        self.worker.set_runner(self.run)
        self.worker.set_url_resolver(lambda host, port, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
        ])
        self.worker.set_master_key(srv.app.state.master_key)
        monkeypatch.setattr("app.downloader.BULK_DISPATCH_JITTER_SEC", (0.0, 0.0))
        monkeypatch.setattr(self.worker, "_cooldown_schedule", (4.0, 4.0))
        monkeypatch.setattr(self.worker, "_sleep_delay_for", lambda attempts, retry_after=None: self.rate_sleep_sec)
        self.worker.start()

        with db_conn(self.db) as con:
            self.uid = con.execute("SELECT id FROM users WHERE username='tester'").fetchone()["id"]
        self.batch = batch
        self.count = count
        self.ids = []
        for i in range(count):
            job = self.worker.enqueue(
                owner_id=self.uid,
                url=f"https://www.youtube.com/watch?v=retrydemo{i:02d}",
                preset="1080p",
            )
            self.ids.append(job["id"])
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with db_conn(self.db) as con:
                failed = con.execute("SELECT COUNT(*) FROM download_jobs WHERE status='failed'").fetchone()[0]
            if failed == count:
                break
            time.sleep(.05)
        assert failed == count
        initial = [RATE, RATE, PRIVATE, FORMAT, PRIVATE, FORMAT]
        with db_write_conn(self.db) as con:
            if batch:
                now = utc_now_iso()
                con.execute(
                    "INSERT INTO download_batches(id,owner_id,title,source_url,status,total_expected,created_at,updated_at) "
                    "VALUES('retrybatch',?,'샘플 재생목록','https://www.youtube.com/playlist?list=demo','done',?,?,?)",
                    (self.uid, count, now, now),
                )
            for i, jid in enumerate(self.ids):
                con.execute(
                    "UPDATE download_jobs SET title=?, error_message=?, batch_id=? WHERE id=?",
                    (f"샘플 영상 {i+1}", initial[i % len(initial)], "retrybatch" if batch else None, jid),
                )
        self.retrying = True

    def run(self, *, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        idx = int(url[-2:])
        if not self.retrying:
            raise RuntimeError(PRIVATE)
        with self.lock:
            self.calls[idx] = self.calls.get(idx, 0) + 1
            call = self.calls[idx]
        # Let the test observe the waiting state on the server as well.
        self.proceed.wait(20)
        mapped = (5 - idx) if self.batch and self.count == 6 else idx
        if self.limit_first_retry:
            # Dispatch order varies. Use whichever retry runs first so both worker
            # slots cannot fill with jobs waiting for a limit that has not occurred.
            with self.lock:
                trigger_limit = not self.limit_triggered
                self.limit_triggered = True
        else:
            trigger_limit = mapped == 0 and call == 1
        if trigger_limit:
            raise RuntimeError(RATE)
        report_progress(42, title=f"샘플 영상 {idx+1}")
        # Report progress again because the first report verifies the canary.
        self.finish.wait(20)
        if mapped == 4:
            raise RuntimeError(PRIVATE)
        if mapped == 5:
            raise RuntimeError(FORMAT)
        dst = Path(out_dir) / f"sample_{idx}.mp4"
        shutil.copy2(self.base, dst)
        tag = f"retry{idx}".encode()
        with open(dst, "ab") as f:
            f.write((8 + len(tag)).to_bytes(4, "big") + b"free" + tag)

    def release(self):
        self.proceed.set()
        self.finish.set()


def login(page, base):
    response = page.request.post(base + "/api/auth/login", data={"username": "tester", "password": "Password123!"})
    assert response.ok
    page.goto(base)
    page.locator('[data-testid="nav-downloads"]').click()


def capture(page, name):
    folder = os.environ.get("KP_RETRY_SHOTS")
    if folder:
        page.screenshot(path=str(Path(folder) / name))


def install_toast_probe(page):
    page.evaluate("""() => {
      window.__retryProbe = {start: null, elapsed: null};
      document.addEventListener('click', () => {
        if (window.__retryProbe.start === null) window.__retryProbe.start = performance.now();
      }, true);
      new MutationObserver(() => {
        const p = window.__retryProbe;
        if (p.start === null || p.elapsed !== null) return;
        const hit = [...document.querySelectorAll('.toast')].some(t => /실패 \\d+개를 다시 시도해요/.test(t.textContent));
        if (hit) p.elapsed = performance.now() - p.start;
      }).observe(document.body, {subtree: true, childList: true, characterData: true});
    }""")


def contrast(page, selector):
    return page.locator(selector).first.evaluate("""el => {
      // Canvas converts modern CSS colors (including color(srgb ...)) to sRGB bytes.
      const ctx = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
      ctx.canvas.width = ctx.canvas.height = 1;
      function rgba(s) {
        ctx.clearRect(0, 0, 1, 1);
        ctx.fillStyle = s;
        ctx.fillRect(0, 0, 1, 1);
        const d = ctx.getImageData(0, 0, 1, 1).data;
        return [d[0], d[1], d[2], d[3] / 255];
      }
      let layers = [];
      for (let n = el; n; n = n.parentElement) {
        const c = rgba(getComputedStyle(n).backgroundColor);
        layers.push(c);
        if (c[3] === 1) break;
      }
      let bg = [255,255,255];
      for (const c of layers.reverse()) bg = c.slice(0,3).map((v,i) => v*c[3] + bg[i]*(1-c[3]));
      const f = rgba(getComputedStyle(el).color);
      const fg = f.slice(0,3).map((v,i) => v*f[3] + bg[i]*(1-f[3]));
      function lum(c) {
        const a = c.map(v => { v /= 255; return v <= .04045 ? v/12.92 : Math.pow((v+.055)/1.055, 2.4); });
        return .2126*a[0] + .7152*a[1] + .0722*a[2];
      }
      const a = lum(fg), b = lum(bg);
      return (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
    }""")


def settled_contrast(page, selector):
    """Measure after the theme/color transitions finish, not midway through them."""
    page.evaluate("""async () => {
      document.documentElement.getBoundingClientRect();
      const transitions = document.getAnimations().filter(a => a instanceof CSSTransition);
      await Promise.all(transitions.map(a => a.finished.catch(() => {})));
    }""")
    return contrast(page, selector)


class ScreenRecording:
    """Record with system ffmpeg when Playwright's optional video encoder is absent."""
    def __init__(self, page, folder):
        self.page = page
        self.folder = Path(folder)
        self.frames = self.folder / "video-tmp"
        self.frames.mkdir(parents=True, exist_ok=True)
        self.entries = []
        self.cdp = page.context.new_cdp_session(page)
        self.running = True

    def frame(self):
        if not self.running:
            return
        now = time.monotonic()
        if self.entries and now - self.entries[-1][1] < .25:
            return
        path = self.frames / f"{len(self.entries):04d}.jpg"
        data = self.cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 70})
        path.write_bytes(base64.b64decode(data["data"]))
        self.entries.append((path, now))

    def install(self):
        original = self.page.wait_for_function
        def wait_for_function(expression, *, arg=None, timeout=30000, **kwargs):
            deadline = time.monotonic() + timeout / 1000
            while True:
                remaining = max(1, (deadline - time.monotonic()) * 1000)
                try:
                    result = original(expression, arg=arg, timeout=min(300, remaining), **kwargs)
                    self.frame()
                    return result
                except PlaywrightTimeout:
                    self.frame()
                    if time.monotonic() >= deadline:
                        raise
        self.page.wait_for_function = wait_for_function

    def save(self):
        self.frame()
        self.running = False
        if not self.entries:
            return
        lines = []
        for i, (path, started) in enumerate(self.entries):
            end = self.entries[i+1][1] if i + 1 < len(self.entries) else started + 1
            lines += [f"file '{path}'", f"duration {max(.05, end-started):.3f}"]
        lines.append(f"file '{self.entries[-1][0]}'")
        listing = self.frames / "frames.txt"
        listing.write_text("\n".join(lines) + "\n")
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
            "-vf", "fps=10,format=yuv420p", "-c:v", "libx264", "-movflags", "+faststart",
            str(self.folder / "after-retry.mp4")
        ], check=True)
        shutil.rmtree(self.frames, ignore_errors=True)


@pytest.mark.parametrize("scope", ["global", "batch"])
def test_six_download_retries_show_immediate_progress_and_result(tmp_path, monkeypatch, scope):
    from playwright.sync_api import sync_playwright

    batch = scope == "batch"
    with _Server(tmp_path) as srv, sync_playwright() as p:
        env = RetryEnv(srv, tmp_path, monkeypatch, batch=batch)
        env.limit_first_retry = True
        browser = _launch(p)
        folder = os.environ.get("KP_RETRY_SHOTS")
        options = {"viewport": {"width": 1440, "height": 1100}}
        context = browser.new_context(**options)
        page = context.new_page()
        recording = None
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" and "401" not in m.text else None)
        try:
            login(page, srv.base)
            if folder and not batch:
                recording = ScreenRecording(page, folder)
                recording.install()
            if batch:
                card = page.locator('[data-batch-id="retrybatch"]')
                card.locator(".dl-batch-toggle").click()
                button = card.locator('[data-testid="dl-batch-retry"]')
                rows = card.locator(".dl-batch-items .dl-job-row")
                endpoint = "**/api/downloads/batches/retrybatch/retry-failed"
            else:
                button = page.locator('[data-testid="btn-dlretryfailed"]')
                rows = page.locator("#dlDoneList .dl-job-row")
                endpoint = "**/api/downloads/bulk/retry-failed"
            button.wait_for(state="visible")
            page.wait_for_function("() => document.querySelectorAll('.dl-job-row').length === 6")
            initial = rows.all_inner_texts()
            assert len(initial) == 6
            assert any("비공개 영상" in t for t in initial)
            assert any("형식 없음" in t for t in initial)
            assert not any("ERROR:" in t for t in initial)

            # Hold the POST to prove feedback happens before the server responds.
            held = []
            page.route(endpoint, lambda route: held.append(route))
            page.evaluate("() => { window.__sameDocument = true; }")
            install_toast_probe(page)
            button.click()
            page.wait_for_function("() => window.__retryProbe.elapsed !== null", timeout=3000)
            elapsed = page.evaluate("() => window.__retryProbe.elapsed")
            assert elapsed < 300, f"toast appeared after {elapsed:.1f} ms"
            assert page.locator(".toast", has_text="실패 6개를 다시 시도해요").is_visible()
            busy = page.locator('[data-testid="dl-batch-retry"]' if batch else "#dlRetryFailedBtn")
            assert busy.is_disabled()
            assert busy.get_attribute("aria-busy") == "true"
            page.wait_for_function("""() => [...document.querySelectorAll('.dl-job-row')]
                .filter(r => r.dataset.downloadStatus === 'queued').length === 6""")
            summary = page.locator('[data-testid="dl-retry-summary"]')
            assert "다시 시도 중 6 · 완료 0 · 실패 0" in summary.inner_text()
            if not batch:
                page.locator("#dlDoneSection").scroll_into_view_if_needed()
                capture(page, "after-pending.png")

            deadline = time.monotonic() + 5
            while not held and time.monotonic() < deadline:
                page.wait_for_timeout(20)
            assert len(held) == 1
            held[0].continue_()
            page.unroute(endpoint)

            status_polls = []
            page.evaluate("""() => {
              window.__pushedRetries = [];
              window.VP_EVENTS.subscribe(ev => {
                if (ev.type === 'download_changed' && ev.job) {
                  window.__pushedRetries.push({
                    id: String(ev.job.id), status: ev.job.status, progress: ev.job.progress_pct
                  });
                }
              });
            }""")
            page.on("request", lambda r: status_polls.append(r.url) if r.url.endswith("/api/downloads/retry-status") else None)
            env.proceed.set()
            page.wait_for_function("""() => [...document.querySelectorAll('.uk-dl-waiting')]
                .some(e => /YouTube가 잠시 막았어요, 약 (?:[0-9]+분 )?[0-9]+초 뒤 다시 시도/.test(e.textContent))""", timeout=10000)
            countdown = page.locator(".uk-dl-waiting").first.inner_text()
            page.wait_for_function("""old => {
                const e = document.querySelector('.uk-dl-waiting');
                return !e || e.textContent !== old;
            }""", arg=countdown, timeout=3000)
            # End the simulated cooldown now that the countdown has been observed.
            # Let the normal single probe verify that YouTube is available again.
            clock = env.worker._yt_clock
            clock.probe_at = clock._clock()
            assert env.worker.wake_due_canary() is not None
            page.wait_for_function("""() => [...document.querySelectorAll('.dl-job-row')]
                .some(r => r.dataset.downloadStatus === 'downloading' && r.textContent.includes('받는 중 · 42%'))""",
                timeout=15000)
            assert page.evaluate("""() => window.__pushedRetries.some(
              ev => ev.status === 'downloading' && ev.progress === 42
            )""")
            assert status_polls == [], status_polls
            if not batch:
                capture(page, "after-progress.png")
                page.evaluate("() => document.documentElement.setAttribute('data-theme','dark')")
                for sel in ["[data-testid='dl-retry-summary']", ".dl-job-row"]:
                    assert settled_contrast(page, sel) >= 4.5
                capture(page, "after-progress-dark.png")
                page.evaluate("() => document.documentElement.setAttribute('data-theme','light')")

            env.finish.set()
            page.wait_for_function("""() => document.querySelector('[data-testid="dl-retry-summary"]')
                .textContent.includes('다시 시도 결과')""", timeout=20000)
            final = summary.inner_text()
            assert "다시 시도 중 0 · 완료 4 · 실패 2" in final, final
            toast = page.locator(".toast", has_text="4개 완료, 2개 다시 실패")
            toast.wait_for(state="visible")
            assert "비공개 영상" in toast.inner_text()
            assert "형식 없음" in toast.inner_text()
            texts = rows.all_inner_texts()
            assert sum("다시 실패" in t for t in texts) == 2, texts
            assert sum("완료" in t and "다시 실패" not in t for t in texts) == 4, texts
            assert page.evaluate("() => window.__sameDocument === true")
            assert status_polls == [], status_polls
            pushed = page.evaluate("() => window.__pushedRetries")
            latest = {ev["id"]: ev["status"] for ev in pushed}
            with db_conn(env.db) as con:
                for jid, status in latest.items():
                    row = con.execute("SELECT status FROM download_jobs WHERE id=?", (jid,)).fetchone()
                    assert row and row["status"] == status, (jid, status)
            assert sum(status == "done" for status in latest.values()) == 4, latest
            assert sum(status == "failed" for status in latest.values()) == 2, latest
            if not batch:
                page.locator("#dlDoneSection").scroll_into_view_if_needed()
                capture(page, "after-final.png")
                for theme in ["light", "dark"]:
                    page.evaluate("(t) => document.documentElement.setAttribute('data-theme', t)", theme)
                    page.wait_for_timeout(200)
                    assert settled_contrast(page, ".uk-dl-error") >= 4.5
                    assert settled_contrast(page, "[data-testid='dl-retry-summary']") >= 4.5
                    if theme == "dark":
                        capture(page, "after-final-dark.png")

            # Closing the summary is available after completion.
            page.locator('[data-testid="dl-retry-close"]').click()
            assert page.locator('[data-testid="dl-retry-panel"]').is_hidden()
            assert errors == [], errors
        finally:
            env.release()
            try:
                if recording:
                    recording.save()
            finally:
                context.close()
                browser.close()


def test_single_retry_rolls_back_on_request_error_and_can_be_retried(tmp_path, monkeypatch):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        env = RetryEnv(srv, tmp_path, monkeypatch, count=2)
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        try:
            login(page, srv.base)
            row = page.locator("#dlDoneList .dl-job-row").filter(has_text="샘플 영상 2")
            row.wait_for(state="visible")
            pattern = "**/api/downloads/*/retry"
            page.route(pattern, lambda route: route.fulfill(
                status=409, content_type="application/json", body='{"detail":"이미 진행 중인 다운로드입니다."}'
            ))
            row.locator('[data-testid="dl-job-retry"]').click()
            page.locator(".toast", has_text="다시 시도하지 못했어요").wait_for(state="visible")
            assert row.get_attribute("data-download-status") == "failed"
            assert row.locator('[data-testid="dl-job-retry"]').is_enabled()

            page.unroute(pattern)
            held = []
            page.route(pattern, lambda route: held.append(route))
            row.locator('[data-testid="dl-job-retry"]').click()
            assert "대기 중" in row.inner_text()
            assert page.locator(".toast", has_text="실패 1개를 다시 시도해요").is_visible()
            deadline = time.monotonic() + 5
            while not held and time.monotonic() < deadline:
                page.wait_for_timeout(20)
            assert held
            held[0].continue_()
            env.release()
            page.wait_for_function("""() => {
                const s = document.querySelector('[data-testid="dl-retry-summary"]');
                return s && s.textContent.includes('완료 1 · 실패 0');
            }""", timeout=15000)
            completed = page.locator('#dlDoneList .dl-job-row[data-download-status="done"]')
            completed.wait_for(state="visible", timeout=8000)
            assert "완료" in completed.inner_text()
            assert errors == []
        finally:
            env.release()
            browser.close()


def test_retry_status_is_scoped_to_owner(vp_env):
    from app.auth import create_user
    from tests.conftest import login_client

    app = vp_env["app"]
    other = create_user(vp_env["settings"].db_path, "other", "Password123!", is_admin=False)
    worker = app.state.download_worker
    worker.set_url_resolver(lambda host, port, **kw: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))
    ])
    own = worker.enqueue(owner_id=vp_env["user_id"], url="https://example.com/own.mp4")
    foreign = worker.enqueue(owner_id=other, url="https://example.com/foreign.mp4")
    csrf = login_client(vp_env["client"])
    response = vp_env["client"].post(
        "/api/downloads/retry-status",
        json={"ids": [own["id"], foreign["id"]]},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200, response.text
    assert [j["id"] for j in response.json()["jobs"]] == [own["id"]]


def test_retry_status_rejects_overlong_id(vp_env):
    from tests.conftest import login_client

    csrf = login_client(vp_env["client"])
    ok = vp_env["client"].post(
        "/api/downloads/retry-status",
        json={"ids": ["a" * 64]},
        headers={"X-CSRF-Token": csrf},
    )
    assert ok.status_code == 200, ok.text
    too_long = vp_env["client"].post(
        "/api/downloads/retry-status",
        json={"ids": ["b" * 65]},
        headers={"X-CSRF-Token": csrf},
    )
    assert too_long.status_code == 422, too_long.text
