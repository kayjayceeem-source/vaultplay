"""Collection listing retries with cookies based on the actual tool error output."""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

from app.db import db_conn
from app.downloader_options import save_user_cookies

from test_v172_batch_cookies import env  # noqa: F401


def cookie_file(*domains: str) -> bytes:
    lines = ["# Netscape HTTP Cookie File"]
    for domain in domains:
        lines.append(chr(9).join(["." + domain, "TRUE", "/", "TRUE", "2147483647", "sessionid", domain + "-session"]))
    return (chr(10).join(lines) + chr(10)).encode()


SCRIPT = """
import json, sys
from pathlib import Path
log, error = sys.argv[1], sys.argv[2]
cookies = Path(sys.argv[3]).read_text() if len(sys.argv) > 3 else ''
with open(log, 'a') as f:
    f.write(json.dumps(cookies) + chr(10))
if not cookies:
    print(error, file=sys.stderr)
    sys.exit(1)
print(json.dumps({'title': 'Creator', 'entries': [
    {'id': '7300000000000000001',
     'url': 'https://www.tiktok.com/@creator_demo/video/7300000000000000001',
     'title': 'clip'}]}))
"""


@pytest.mark.parametrize(
    "error, expected_attempts, expected_status",
    [
        ("ERROR: Sign in to confirm you're not a bot", 2, "ready"),
        ("ERROR: network timeout", 1, "failed"),
    ],
)
def test_collection_process_error_controls_cookie_retry(
    env, monkeypatch, tmp_path, error, expected_attempts, expected_status
):
    import app.download_batches as dbatch
    from app.auth import utc_now_iso

    save_user_cookies(
        env["settings"], env["mk"], env["uid"],
        cookie_file("tiktok.com", "instagram.com"), env["tmp_path"],
    )
    log = tmp_path / "attempts.jsonl"
    script = tmp_path / "fake_collection.py"
    script.write_text(SCRIPT, encoding="utf-8")

    def command(settings, source_url, *, cap, cookie_path=None):
        cmd = [sys.executable, str(script), str(log), error]
        if cookie_path is not None:
            cmd.append(str(cookie_path))
        return cmd

    monkeypatch.setattr(dbatch, "build_expand_command", command)
    worker = env["app"].state.download_worker
    worker._url_resolver = lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port))]
    worker.pause_all(env["uid"])

    batch_id = uuid.uuid4().hex
    now = utc_now_iso()
    source = "https://www.tiktok.com/@creator_demo"
    with db_conn(env["db_path"]) as con:
        con.execute(
            "INSERT INTO download_batches "
            "(id, owner_id, title, source_url, status, error_message, total_expected, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'expanding', '', 0, ?, ?)",
            (batch_id, env["uid"], source, source, now, now),
        )
    worker._expand_batch_worker(
        batch_id, env["uid"], source, "best", {"allow_playlist": True}, None, None
    )

    attempts = [json.loads(line) for line in Path(log).read_text().splitlines()]
    assert len(attempts) == expected_attempts
    assert attempts[0] == ""
    if expected_attempts == 2:
        assert "tiktok.com-session" in attempts[1]
        assert "instagram.com-session" not in attempts[1]
    with db_conn(env["db_path"]) as con:
        row = con.execute(
            "SELECT status, error_message FROM download_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    assert row["status"] == expected_status, dict(row)


def test_no_matching_cookie_deletes_decrypted_file(tmp_path):
    from app.cookie_pick import write_matching_cookies

    path = tmp_path / "cookies.txt"
    raw = cookie_file("instagram.com")
    path.write_bytes(raw)
    assert write_matching_cookies(path, raw, "https://www.youtube.com/watch?v=abc") is None
    assert not path.exists()
