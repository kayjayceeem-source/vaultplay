"""KeepPlay v1.1.0.1 hotfix: yt-dlp rejected curl's "--proto" flag (exit code 2).

Covers:
  - build_ytdlp_command() never emits --proto and its full argv parses with the real
    yt-dlp option parser for every preset and option combination.
  - app/ytdlp_guard.py enforces the http/https-only protocol restriction that --proto
    was meant to provide, while keeping the socket SSRF guard.
  - smoke_check_ytdlp() parses the real hardened argv (not just --ignore-config --no-exec).
"""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from app import downloader
from app.downloader import build_ytdlp_command, smoke_check_ytdlp
from app.ytdlp_guard import check_cli_args, harden_child_argv, ProtocolBlockedError

REPO = Path(__file__).resolve().parents[1]
GUARD = REPO / "app" / "ytdlp_guard.py"
PRESETS = ("1080p", "720p", "best", "mp3", "audio_best")


def _python_with_ytdlp() -> str | None:
    """Find a Python interpreter that can import yt_dlp (test env, isolated venv, or env override)."""
    candidates = [
        sys.executable,
        os.environ.get("VAULTPLAY_YTDLP_PYTHON", ""),
        "/opt/vaultplay/ytdlp-venv/bin/python",
        "/opt/vaultplay/ytdlp-venv/Scripts/python.exe",
    ]
    for cand in candidates:
        if not cand or not Path(cand).exists():
            continue
        proc = subprocess.run([cand, "-c", "import yt_dlp"], capture_output=True, timeout=30)
        if proc.returncode == 0:
            return cand
    return None


YTDLP_PY = _python_with_ytdlp()
needs_ytdlp = pytest.mark.skipif(YTDLP_PY is None, reason="yt-dlp is not installed in this environment")


def _all_option_commands(tmp_path: Path) -> dict[str, list[str]]:
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    commands: dict[str, list[str]] = {}
    for preset in PRESETS:
        commands[f"{preset}-plain"] = build_ytdlp_command(Path(sys.executable), "https://example.com/v", tmp_path, preset, {})
        full_opts = {
            "allow_playlist": True,
            "max_items": 5,
            "embed_subs": True,
            "sub_langs": "ko,en",
            "sponsorblock": "sponsor",
            "embed_metadata": True,
        }
        commands[f"{preset}-full"] = build_ytdlp_command(
            Path(sys.executable),
            "https://example.com/playlist?list=PL1",
            tmp_path,
            preset,
            full_opts,
            cookies_path=cookies,
            smart_pacing_sleep=True,
            max_filesize_bytes=123456789,
        )
    return commands


def test_build_command_never_emits_proto_and_uses_guard(tmp_path: Path):
    for name, cmd in _all_option_commands(tmp_path).items():
        assert "ytdlp_guard.py" in cmd[1], name
        assert "--proto" not in cmd, name
        assert "-all,http,https" not in cmd, name
        assert "--enable-file-urls" not in cmd, name
        assert "--ignore-config" in cmd and "--no-exec" in cmd, name


@needs_ytdlp
def test_every_preset_argv_parses_with_real_ytdlp(tmp_path: Path):
    commands = _all_option_commands(tmp_path)
    # Strip the python + guard prefix and the trailing URL; parse only yt-dlp options.
    payloads = {name: cmd[2:] for name, cmd in commands.items()}
    script = """
import json, sys, yt_dlp
parse = getattr(yt_dlp, "parse_options", None) or yt_dlp.parseOpts
out = {}
for name, argv in json.loads(sys.stdin.read()).items():
    try:
        parse(argv)
        out[name] = "ok"
    except BaseException as exc:  # optparse raises SystemExit/OptParseError on bad flags
        out[name] = f"{type(exc).__name__}: {exc}"
print(json.dumps(out))
"""
    proc = subprocess.run(
        [YTDLP_PY, "-c", script], input=json.dumps(payloads), capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, proc.stderr
    results = json.loads(proc.stdout)
    assert len(results) == 2 * len(PRESETS)
    bad = {k: v for k, v in results.items() if v != "ok"}
    assert not bad, bad

    # Sanity: the parser really rejects the old curl flag, so this test would have caught the bug.
    probe = subprocess.run(
        [YTDLP_PY, "-c", script],
        input=json.dumps({"proto": ["--ignore-config", "--proto", "-all,http,https", "--", "https://example.com/v"]}),
        capture_output=True, text=True, timeout=60,
    )
    assert json.loads(probe.stdout)["proto"] != "ok"


@needs_ytdlp
def test_guard_cli_rejects_non_http_urls_before_ytdlp_starts():
    for url in ("file:///etc/passwd", "ftp://example.com/a.mp4", "gopher://example.com/1"):
        proc = subprocess.run(
            [YTDLP_PY, str(GUARD), "--ignore-config", "--simulate", "--", url],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 2, (url, proc.stdout, proc.stderr)
        assert "Protocol blocked" in proc.stderr
    proc = subprocess.run(
        [YTDLP_PY, str(GUARD), "--ignore-config", "--enable-file-urls", "--", "https://example.com/v"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 2
    assert "--enable-file-urls" in proc.stderr


def test_check_cli_args_allows_http_https_and_windows_paths():
    check_cli_args(["--ignore-config", "-o", "C:\\out\\%(title)s.%(ext)s", "--", "https://example.com/v"])
    check_cli_args(["--", "http://example.com/v"])
    with pytest.raises(ProtocolBlockedError):
        check_cli_args(["--", "FILE://localhost/etc/passwd"])


def test_child_process_argv_hardening():
    # ffmpeg network input gets a protocol whitelist that excludes file/ftp/data.
    hardened = harden_child_argv(["ffmpeg", "-y", "-i", "https://cdn.example.com/live.m3u8", "out.ts"])
    i = hardened.index("-i")
    assert hardened[i - 2:i] == ["-protocol_whitelist", "http,https,tcp,tls,crypto"]
    # Local-file ffmpeg runs (merge/metadata) are untouched.
    local = ["ffmpeg", "-i", "/tmp/a.mp4", "-i", "C:\\b.m4a", "out.mp4"]
    assert harden_child_argv(local) is local
    # Non-http inputs to any child program are refused.
    for bad in ("ftp://example.com/a", "file:///etc/passwd", "gopher://example.com/"):
        with pytest.raises(ProtocolBlockedError):
            harden_child_argv(["ffmpeg", "-i", bad, "out.ts"])
        with pytest.raises(ProtocolBlockedError):
            harden_child_argv(["curl", bad])


@needs_ytdlp
def test_guard_blocks_ftp_requests_and_ftp_redirects_inside_ytdlp():
    """Run the installed guards in a child process and probe yt-dlp's networking + redirect handler."""
    hits = {"count": 0}

    class _RedirectToFtp(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits["count"] += 1
            self.send_response(302)
            self.send_header("Location", "ftp://127.0.0.1:9/secret")
            self.end_headers()

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectToFtp)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    probe = f"""
import sys
sys.path.insert(0, {str(REPO)!r})
from app import ytdlp_guard as g
g.install_ytdlp_protocol_guard()
from yt_dlp.networking import Request
from yt_dlp.networking._urllib import UrllibRH
from yt_dlp.networking.exceptions import UnsupportedRequest

rh = UrllibRH(logger=None)
for bad in ("ftp://example.com/a", "data:text/plain,abc", "file:///etc/passwd"):
    try:
        rh.validate(Request(bad))
        raise SystemExit("NOT BLOCKED: " + bad)
    except UnsupportedRequest:
        pass
rh.validate(Request("https://example.com/"))

# Public-IP SSRF guard is not installed here, so the loopback redirect server is reachable;
# the redirect itself points at ftp:// and must be refused by the protocol guard.
import urllib.request
try:
    rh.send(Request("http://127.0.0.1:{port}/redir"))
    raise SystemExit("REDIRECT NOT BLOCKED")
except Exception as exc:
    # yt-dlp wraps the redirect error, so walk the cause chain for the guard's message.
    parts, cur = [], exc
    while cur is not None:
        parts.append(str(cur) + repr(getattr(cur, "cause", "")))
        cur = cur.__cause__ or cur.__context__
    text = " ".join(parts)
    assert "ftp" in text.lower() or "protocol" in text.lower(), text
print("PROTOCOL_GUARD_OK")
"""
    try:
        proc = subprocess.run([YTDLP_PY, "-c", probe], capture_output=True, text=True, timeout=30)
    finally:
        srv.shutdown()
        srv.server_close()
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PROTOCOL_GUARD_OK" in proc.stdout
    assert hits["count"] == 1


@needs_ytdlp
def test_guard_keeps_socket_ssrf_block_for_loopback():
    probe = f"""
import sys, urllib.request
sys.path.insert(0, {str(REPO)!r})
from app.ytdlp_guard import install_socket_ssrf_guard
install_socket_ssrf_guard()
try:
    urllib.request.urlopen("http://127.0.0.1:9/", timeout=2)
    raise SystemExit("NOT BLOCKED")
except OSError as exc:
    assert "SSRF blocked" in str(exc), exc
print("SSRF_OK")
"""
    proc = subprocess.run([YTDLP_PY, "-c", probe], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SSRF_OK" in proc.stdout


def test_smoke_check_parses_real_hardened_argv(monkeypatch, tmp_path: Path):
    fake_py = tmp_path / "python"
    fake_py.write_text("", encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen.append(list(cmd))
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "2026.12.12\n", "")
        return subprocess.CompletedProcess(cmd, 0, "help", "")

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    ok, version, err = smoke_check_ytdlp(fake_py)
    assert ok and version == "2026.12.12" and err == ""
    flag_checks = [c for c in seen if "--help" in c]
    assert len(flag_checks) >= 2
    for cmd in flag_checks:
        assert "ytdlp_guard.py" in cmd[1]
        assert "--proto" not in cmd
        assert "--max-filesize" in cmd
    assert any("--sleep-interval" in c and "--yes-playlist" in c for c in flag_checks)
    assert any("-x" in c for c in flag_checks)


def test_smoke_check_fails_when_hardened_flag_is_rejected(monkeypatch, tmp_path: Path):
    fake_py = tmp_path / "python"
    fake_py.write_text("", encoding="utf-8")

    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "2026.12.12\n", "")
        return subprocess.CompletedProcess(cmd, 2, "", "error: no such option: --proto")

    monkeypatch.setattr(downloader.subprocess, "run", fake_run)
    ok, _version, err = smoke_check_ytdlp(fake_py)
    assert ok is False
    assert "no such option" in err


@needs_ytdlp
def test_smoke_check_passes_with_real_ytdlp():
    ok, version, err = smoke_check_ytdlp(Path(YTDLP_PY))
    assert ok, err
    assert version
