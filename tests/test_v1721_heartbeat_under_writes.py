"""Heartbeats keep their schedule even while another user continuously writes."""
import threading
import time
from urllib.parse import urlparse

from test_v172_push_events import add_download
from test_v172_push_browser import ui  # noqa: F401


def test_other_users_continuous_writes_do_not_delay_heartbeat(ui):
    page = ui["page"]
    connections = []
    page.on(
        "request",
        lambda r: connections.append(r.url)
        if urlparse(r.url).path == "/api/v1/events" else None,
    )
    # Record arrival times on a stream, and monitor the application's own stream.
    page.evaluate("""() => {
      const t0 = performance.now();
      const state = { started: t0, events: [], connections: [] };
      window.__heartbeatTest = state;
      const es = new EventSource('/api/v1/events');
      state.source = es;
      for (const kind of ['open', 'ready', 'heartbeat', 'delta', 'error', 'connection_replaced']) {
        es.addEventListener(kind, () => {
          state.events.push({kind, seconds: (performance.now() - t0) / 1000});
        });
      }
      VP_EVENTS.onConnection(connected => state.connections.push(connected));
    }""")
    page.wait_for_function("() => window.__heartbeatTest.events.some(e => e.kind === 'ready')")

    job = add_download({"sql": ui["sql"], "owner": ui["owner"]}, owner=ui["other"])
    stop = threading.Event()
    writes = []
    errors = []

    def write_continuously():
        try:
            while not stop.is_set():
                ui["sql"](
                    "UPDATE download_jobs SET status = ?, updated_at = datetime('now') WHERE id = ?",
                    ("paused" if len(writes) % 2 else "sleeping", job),
                )
                writes.append(time.monotonic())
                stop.wait(1.0)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=write_continuously, daemon=True)
    worker.start()
    try:
        page.wait_for_function(
            "() => performance.now() - window.__heartbeatTest.started >= 70000",
            timeout=85000,
            polling=1000,
        )
        state = page.evaluate("""() => ({
          elapsed: (performance.now() - window.__heartbeatTest.started) / 1000,
          events: window.__heartbeatTest.events,
          connections: window.__heartbeatTest.connections,
          connected: VP_EVENTS.isConnected(),
          readyState: window.__heartbeatTest.source.readyState
        })""")
    finally:
        stop.set()
        worker.join(timeout=10)
        page.evaluate("() => window.__heartbeatTest.source.close()")

    assert not errors, errors
    assert len(writes) >= 30
    events = state["events"]
    heartbeats = [e["seconds"] for e in events if e["kind"] == "heartbeat"]
    print("heartbeat seconds:", [round(t, 2) for t in heartbeats], "writes:", len(writes))
    assert len(heartbeats) >= 2, events
    timeline = [0.0] + heartbeats + [state["elapsed"]]
    assert all(b - a <= 30 for a, b in zip(timeline, timeline[1:])), events
    assert not [e for e in events if e["kind"] in ("delta", "error", "connection_replaced")], events
    assert len([e for e in events if e["kind"] == "ready"]) == 1, events
    assert state["connected"] and state["readyState"] == 1
    assert False not in state["connections"], state
    assert len(connections) == 1, connections
