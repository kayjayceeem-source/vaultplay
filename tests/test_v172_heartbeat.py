"""SSE heartbeats neither read the event log nor prevent later delivery or expiry."""
import sqlite3

from app import routes_events
from test_v172_push_events import env, add_download  # noqa: F401


def test_heartbeats_do_not_read_events_and_preserve_delivery(env, monkeypatch):
    calls = []
    original = routes_events.read_events

    def tracked(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(routes_events, "read_events", tracked)
    monkeypatch.setattr(routes_events, "HEARTBEAT_SEC", 0.05)
    stream = env["stream"](env["me"])
    stream.wait("heartbeat")
    before = len(calls)
    stream.wait("heartbeat")
    stream.wait("heartbeat")
    assert len(calls) == before

    add_download(env)
    stream.wait("download_changed")


def test_heartbeat_closes_stream_when_session_expires(env, monkeypatch):
    monkeypatch.setattr(routes_events, "HEARTBEAT_SEC", 0.05)
    stream = env["stream"](env["me"])
    stream.wait("heartbeat")

    # Change only the stored expiry, representing the passage of time.
    db = env["srv"].app.state.settings.db_path
    con = sqlite3.connect(db)
    try:
        con.execute("UPDATE sessions SET expires_at = '2000-01-01T00:00:00+00:00'")
        con.commit()
    finally:
        con.close()
    monkeypatch.setattr(routes_events, "utc_now_iso", lambda: "2999-01-01T00:00:00+00:00")
    stream.wait("session_expired")
