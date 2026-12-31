"""Measure idle browser requests and server SQLite queries on an isolated mock."""
from __future__ import annotations

import collections
import json
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

SSE_PATH = "/api/v1/events"


class QueryCounter:
    """Trace every SQLite connection, including direct sqlite3.connect calls."""

    def __init__(self):
        self.active = False
        self.counts = collections.Counter()
        self.lock = threading.Lock()

    def trace(self, sql):
        if self.active:
            normalized = " ".join(sql.split())
            with self.lock:
                self.counts[normalized[:160]] += 1

    def install(self):
        original = sqlite3.connect
        counter = self

        class TracedConnection(sqlite3.Connection):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                super().set_trace_callback(counter.trace)

        def connect(*args, **kwargs):
            kwargs.setdefault("factory", TracedConnection)
            return original(*args, **kwargs)

        sqlite3.connect = connect

        def restore():
            sqlite3.connect = original
        return restore


def measure(tmp_path: Path, duration: float = 60.0, settle: float = 5.0, sleeping_job: bool = False) -> dict:
    from playwright.sync_api import sync_playwright
    from test_v161_d_behavior_extra import _Server, _launch

    counter = QueryCounter()
    restore = counter.install()
    # Separate event reads caused by committed writes from unsolicited timer reads.
    from app.routes_events import EventHub
    import app.routes_events as routes_events

    wake_state = {"pending": False, "unsolicited": 0, "reads": 0}
    original_wake = EventHub.wake
    original_read = routes_events.read_events

    def wake(self, close=False):
        wake_state["pending"] = True
        return original_wake(self, close)

    def tracked_read(*args, **kwargs):
        if counter.active:
            wake_state["reads"] += 1
            if not wake_state["pending"]:
                wake_state["unsolicited"] += 1
        wake_state["pending"] = False
        return original_read(*args, **kwargs)

    EventHub.wake = wake
    routes_events.read_events = tracked_read
    restore_counter = restore

    def restore():
        restore_counter()
        EventHub.wake = original_wake
        routes_events.read_events = original_read

    try:
        with _Server(tmp_path) as srv, sync_playwright() as p:
            if sleeping_job:
                con = sqlite3.connect(tmp_path / "vaultplay.db", timeout=30)
                try:
                    owner = con.execute("select id from users where username = 'tester'").fetchone()[0]
                    con.execute(
                        "insert into download_jobs (id, owner_id, url, status, title, created_at, updated_at) "
                        "values ('idle-sleeping', ?, 'https://example.invalid/v', 'sleeping', 'Idle sample', "
                        "datetime('now'), datetime('now'))",
                        (owner,),
                    )
                    con.commit()
                finally:
                    con.close()
            browser = _launch(p)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                login = page.request.post(
                    srv.base + "/api/auth/login",
                    data={"username": "tester", "password": "Password123!"},
                )
                assert login.ok, login.text()
                all_requests = []
                idle_requests = []
                recording = [False]

                def on_request(req):
                    path = urlparse(req.url).path
                    item = {"method": req.method, "path": path}
                    all_requests.append(item)
                    if recording[0]:
                        idle_requests.append(item)

                page.on("request", on_request)
                page.goto(srv.base + "/")
                page.wait_for_selector("#appShell:not([hidden])")
                page.wait_for_timeout(settle * 1000)
                with counter.lock:
                    counter.counts.clear()
                page.evaluate("""() => {
                  window.__idleDom = {count: 0, samples: []};
                  window.__idleDomObserver = new MutationObserver(records => {
                    for (const m of records) {
                      window.__idleDom.count++;
                      if (window.__idleDom.samples.length < 10) {
                        const t = m.target.nodeType === 1 ? m.target : m.target.parentElement;
                        window.__idleDom.samples.push(
                          m.type + ' ' + (m.attributeName || '') + ' ' +
                          (t ? t.tagName + '#' + t.id + '.' + String(t.className || '') : '')
                        );
                      }
                    }
                  });
                  window.__idleDomObserver.observe(document.documentElement, {
                    subtree: true, childList: true, attributes: true, characterData: true
                  });
                }""")
                start = time.monotonic()
                counter.active = True
                recording[0] = True
                page.wait_for_timeout(duration * 1000)
                counter.active = False
                recording[0] = False
                elapsed = time.monotonic() - start
                with counter.lock:
                    counts = dict(counter.counts)
                dom = page.evaluate("""() => {
                    window.__idleDom.count += window.__idleDomObserver.takeRecords().length;
                    window.__idleDomObserver.disconnect();
                    return {count: window.__idleDom.count, samples: window.__idleDom.samples};
                }""")
                return {
                    "dom_mutations": dom["count"],
                    "dom_mutation_samples": dom["samples"],
                    "event_queries": [[sql, n] for sql, n in counts.items() if "user_events" in sql],
                    "unsolicited_event_reads": wake_state["unsolicited"],
                    "seconds": round(elapsed, 2),
                    "idle_requests": idle_requests,
                    "idle_request_count": len(idle_requests),
                    "initial_sse_connections": sum(r["path"] == SSE_PATH for r in all_requests),
                    "db_queries": sum(counts.values()),
                    "db_queries_per_sec": round(sum(counts.values()) / elapsed, 3),
                    "top_queries": sorted(counts.items(), key=lambda kv: -kv[1])[:12],
                }
            finally:
                browser.close()
    finally:
        restore()
