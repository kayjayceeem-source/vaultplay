"""An idle logged-in tab keeps one push connection and sends no other requests."""
import json

from idle_cost import measure


def test_idle_tab_only_keeps_push_connection(tmp_path, record_property):
    result = measure(tmp_path, duration=60.0)
    print(json.dumps(result, ensure_ascii=False))
    record_property("idle_db_queries_per_sec", result["db_queries_per_sec"])
    assert result["initial_sse_connections"] == 1, result
    assert result["idle_requests"] == [], result
    # Idle push delivery must not poll the event log.
    assert not any("user_events" in sql for sql, _ in result["top_queries"]), result
