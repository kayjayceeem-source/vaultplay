"""Fake download backend for isolated browser tests: real queue and ingestion, no network."""
from __future__ import annotations

import functools
import socket
import subprocess
import tempfile
import time
import threading
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import sync_playwright

from verify119_helpers import _Server, _launch, db_rows, login_ui, nav, uid, wait_until


@functools.lru_cache(maxsize=1)
def _base_video() -> bytes:
    with tempfile.TemporaryDirectory(prefix="kp-verify-") as d:
        p = Path(d) / "base.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12:duration=0.5",
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(p)],
            check=True, timeout=60,
        )
        return p.read_bytes()


def unique_video_bytes() -> bytes:
    """Unique content so SHA-256 deduplication never merges different samples."""
    tag = uid("sample").encode()
    return _base_video() + (len(tag) + 8).to_bytes(4, "big") + b"free" + tag


class FakeDownloads:
    """Each URL maps to a unique title. Tests can hold jobs open to observe running state."""

    def __init__(self, srv, concurrency: int = 4):
        self.srv = srv
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.titles: dict[str, str] = {}
        self.held: set[str] = set()
        self.failures: dict[str, str] = {}
        self.started: list[str] = []
        self.running: set[str] = set()
        self.reporters: dict[str, object] = {}
        self.max_running = 0
        self.closing = False
        self.worker = srv.app.state.download_worker
        self.worker.set_runner(self.run)
        self.worker.set_url_resolver(
            lambda host, port, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        )
        self.worker.set_master_key(srv.app.state.master_key)
        self.worker.update_concurrency(concurrency, concurrency)

    def add(self, title: str | None = None, *, held: bool = False, youtube: bool = False) -> str:
        key = uid("dl").replace("_", "")
        url = (f"https://www.youtube.com/watch?v={key[-11:]}" if youtube
               else f"https://media.example.com/watch?v={key}")
        with self.cond:
            self.titles[url] = title or uid("clip")
            if held:
                self.held.add(url)
        return url

    def release(self, *urls: str) -> None:
        with self.cond:
            if urls:
                self.held.difference_update(urls)
            else:
                self.held.clear()
            self.cond.notify_all()

    def run(self, *, job_id, url, preset, options, out_dir, is_canceled, report_progress):
        with self.cond:
            if url not in self.titles:
                raise RuntimeError("unexpected download URL in isolated test")
            self.started.append(url)
            if url in self.failures:
                raise RuntimeError(self.failures.pop(url))
            self.running.add(url)
            self.max_running = max(self.max_running, len(self.running))
            self.reporters[url] = report_progress
        title = self.titles[url]
        try:
            report_progress(20.0, title=title)
            with self.cond:
                while url in self.held and not self.closing:
                    job = db_rows(self.srv, "SELECT status FROM download_jobs WHERE id = ?", (job_id,))
                    if is_canceled() or not job or job[0]["status"] in ("paused", "canceled"):
                        return
                    # Poll so a UI pause/cancel stops the fake transfer like the real runner.
                    self.cond.wait(timeout=0.05)
                if self.closing:
                    return
            (Path(out_dir) / f"{title}.mp4").write_bytes(unique_video_bytes())
        finally:
            with self.cond:
                self.running.discard(url)

    def close(self) -> None:
        with self.cond:
            self.closing = True
            self.cond.notify_all()
        end = time.monotonic() + 10.0
        while self.running and time.monotonic() < end:
            with self.cond:
                self.cond.wait(timeout=0.05)


class Env:
    def __init__(self, srv, page, api, downloads):
        self.srv = srv
        self.page = page
        self.api = api
        self.dl = downloads

    def open_downloads(self):
        nav(self.page, "nav-downloads")
        self.page.locator("#downloadsView").wait_for(state="visible", timeout=5000)

    def submit(self, *urls: str):
        """Paste links into the Downloads page and click the download button."""
        self.open_downloads()
        self.page.locator("#dlTabUrl").fill("\n".join(urls))
        with self.page.expect_response(
            lambda r: r.request.method == "POST" and r.url.split("?")[0].endswith(("/api/downloads", "/api/downloads/batch")),
            timeout=10000,
        ) as resp:
            self.page.locator('[data-testid="download-submit"]').click()
        assert resp.value.ok, f"download submit failed: {resp.value.status} {resp.value.text()}"

    def jobs(self):
        return db_rows(self.srv, "SELECT id, url, status, title, progress_pct, error_message FROM download_jobs ORDER BY created_at, rowid")

    def status(self, url):
        rows = [j["status"] for j in self.jobs() if j["url"] == url]
        return rows[0] if rows else None

    def wait_status(self, urls, status="done", timeout=20):
        try:
            wait_until(self.page, lambda: all(self.status(u) == status for u in urls),
                       timeout=timeout, what=f"{len(urls)} downloads {status}")
        except AssertionError as exc:
            raise AssertionError(f"{exc}: {self.jobs()} started={self.dl.started}") from exc

    def row(self, url):
        title = self.dl.titles[url]
        return self.page.locator(
            "#downloadsView .dl-job-row",
            has=self.page.locator(".dl-job-title", has_text=title),
        ).first


@contextmanager
def download_env(tmp_path: Path, concurrency: int = 4):
    with _Server(tmp_path) as srv:
        downloads = FakeDownloads(srv, concurrency)
        try:
            with sync_playwright() as p:
                browser = _launch(p)
                try:
                    page = browser.new_page(viewport={"width": 1440, "height": 900})
                    errors = []
                    page.on("pageerror", lambda e: errors.append(str(e)))
                    api = login_ui(page, srv.base)
                    yield Env(srv, page, api, downloads)
                    assert errors == [], f"browser errors: {errors}"
                finally:
                    browser.close()
        finally:
            downloads.close()
