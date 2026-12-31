"""SSE limits replace a user's oldest stream and reject excess server connections."""
from app import routes_events
from test_v172_push_events import env  # noqa: F401


def test_sixth_stream_closes_oldest_and_keeps_four(env):
    hub = routes_events.hub_for(env["srv"].app)
    first = env["stream"](env["me"])
    oldest = next(iter(hub.subscribers))
    streams = [first]

    for _ in range(3):
        streams.append(env["stream"](env["me"]))
    other = env["stream"](env["login"]("other"))
    assert len(hub.subscribers) == 5

    streams.append(env["stream"](env["me"]))
    streams.append(env["stream"](env["me"]))

    own = [s for s in hub.subscribers if s.user_id == env["owner"]]
    assert len(own) == 4
    assert len(hub.subscribers) == 5
    assert oldest not in hub.subscribers
    first.wait("connection_replaced")
    streams[1].wait("connection_replaced")
    for stream in streams[:2]:
        stream.thread.join(timeout=5)
        assert not stream.thread.is_alive()
    assert all(s.thread.is_alive() for s in streams[2:])
    assert other.thread.is_alive()


def test_global_stream_limit_returns_429_and_releases_slots(env, monkeypatch):
    from app.db import db_conn

    hub = routes_events.hub_for(env["srv"].app)
    monkeypatch.setattr(routes_events, "MAX_STREAMS_TOTAL", 2)
    env["stream"](env["me"])
    other_client = env["login"]("other")
    other = env["stream"](other_client)

    response = env["me"].get("/api/v1/events")
    assert response.status_code == 429
    assert len(hub.subscribers) == 2

    with db_conn(env["srv"].app.state.settings.db_path) as con:
        con.execute("DELETE FROM sessions WHERE user_id = ?", (other_client.user["id"],))
    other.wait("session_expired")
    other.thread.join(timeout=5)

    import time
    deadline = time.monotonic() + 5
    while len(hub.subscribers) == 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(hub.subscribers) == 1
    env["stream"](env["me"])
    assert len(hub.subscribers) == 2
