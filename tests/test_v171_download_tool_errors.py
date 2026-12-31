"""A download tool that cannot run is reported separately from site errors."""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.auth import utc_now_iso
from app.db import db_conn, db_write_conn
from app.download_batches import expand_collection_url
from app.download_errors import DOWNLOAD_TOOL_ERROR, DownloadToolUnavailable
from app.download_probe import probe_download_url
from app.downloader import DownloadWorker

ROOT = Path(__file__).resolve().parents[1]


def _script(path: Path, lines: list[str]) -> Path:
    path.write_text(chr(10).join(["#!/bin/sh", *lines, ""]))
    path.chmod(0o755)
    return path


def _tool(tmp_path: Path, kind: str) -> Path:
    tool = tmp_path / "tool-python"
    if kind == "missing":
        return tool
    if kind == "permission":
        _script(tool, ["exit 0"])
        tool.chmod(0o644)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root can execute files without execute permission")
        return tool
    if kind == "exec":
        tool.write_bytes(b"not an executable format")
        tool.chmod(0o755)
        return tool
    if kind == "guard":
        # Run the real guard with a module replacement that raises during startup.
        return _script(tool, [
            f'exec "{sys.executable}" "{tmp_path / "broken-guard.py"}"',
        ])
    if kind == "site":
        return _script(tool, ['echo "ERROR: Video unavailable"', "exit 1"])
    raise AssertionError(kind)


@pytest.fixture()
def broken_guard(tmp_path):
    # Load the guard as a script and force its startup to fail.
    runner = tmp_path / "broken-guard.py"
    runner.write_text(chr(10).join([
        "import runpy",
        f"ns = runpy.run_path({str(ROOT / 'app' / 'ytdlp_guard.py')!r})",
        "g = ns['main'].__globals__",
        "def crash():",
        "    raise RuntimeError('synthetic guard failure')",
        "g['install_socket_ssrf_guard'] = crash",
        "ns['main']([])",
    ]))


@pytest.mark.parametrize("kind", ["missing", "permission", "exec", "guard", "site"])
def test_download_job_stores_distinct_tool_error(vp_env, tmp_path, monkeypatch, caplog, broken_guard, kind):
    monkeypatch.setenv("KEEPPLAY_MIN_FREE_DISK_BYTES", "0")
    settings = replace(vp_env["settings"], ytdlp_python=_tool(tmp_path, kind))
    worker = DownloadWorker(settings, vp_env["master_key"])
    now = utc_now_iso()
    with db_write_conn(settings.db_path) as con:
        con.execute(
            "INSERT INTO download_jobs (id, owner_id, url, preset, status, created_at, updated_at) "
            "VALUES ('tooljob', ?, 'https://example.com/v', 'best', 'queued', ?, ?)",
            (vp_env["user_id"], now, now),
        )
    with caplog.at_level(logging.WARNING):
        worker._run_job(
            "tooljob", vp_env["user_id"], "https://example.com/v", "best", {}, None,
            {"is_youtube": True},
        )
    with db_conn(settings.db_path) as con:
        row = con.execute("SELECT status, error_message FROM download_jobs WHERE id='tooljob'").fetchone()
    assert row["status"] == "failed"
    if kind == "site":
        assert row["error_message"] == "ERROR: Video unavailable"
        assert "reason=unavailable" in caplog.text
    else:
        assert row["error_message"] == DOWNLOAD_TOOL_ERROR
        assert "reason=download_tool_unavailable" in caplog.text
        assert str(tmp_path) not in row["error_message"]


@pytest.mark.parametrize("kind", ["missing", "exec", "guard"])
def test_batch_and_probe_report_tool_error(vp_env, tmp_path, broken_guard, kind):
    settings = replace(vp_env["settings"], ytdlp_python=_tool(tmp_path, kind))
    with pytest.raises(DownloadToolUnavailable, match="관리자 확인 필요"):
        expand_collection_url(settings, "https://example.com/list")

    with pytest.raises(HTTPException) as exc:
        probe_download_url(
            settings, vp_env["user_id"], "https://example.com/v",
            url_resolver=lambda *a, **k: [(2, 1, 6, "", ("93.184.216.34", 443))],
        )
    assert exc.value.status_code == 503
    assert exc.value.detail == DOWNLOAD_TOOL_ERROR


def test_guard_keeps_protocol_blocks_separate():
    proc = subprocess.run(
        [sys.executable, str(ROOT / "app" / "ytdlp_guard.py"), "--", "file:///tmp/example"],
        capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 2
    assert "KEEPPLAY_DOWNLOAD_TOOL_UNAVAILABLE" not in proc.stderr


def test_ui_displays_tool_error_text():
    node = shutil.which("node") or "/usr/local/bin/node"
    if not Path(node).exists():
        pytest.skip("node is not installed")
    js = (ROOT / "app" / "static" / "downloads.js").read_text()
    start = js.index("  function failureReason(job)")
    end = js.index("  function countdownText", start)
    code = js[start:end] + chr(10) + (
        "console.log(JSON.stringify(["
        "failureReason({error_message: " + json.dumps(DOWNLOAD_TOOL_ERROR) + "}),"
        "failureReason({error_message: 'unknown'})]));"
    )
    proc = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == [
        "다운로드 도구를 실행할 수 없어요 (관리자 확인 필요)",
        "다운로드하지 못했어요 — 다시 시도해 주세요",
    ]
