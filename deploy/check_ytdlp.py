#!/usr/bin/env python3
"""Post-deploy check: run the configured yt-dlp as the KeepPlay service would.

Standalone, standard library only, so it can also be sent over SSH.
Reads service metadata; never opens the database or credential files.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys


class CheckFailed(RuntimeError):
    pass


PROPERTIES = (
    "LoadState", "User", "Group", "WorkingDirectory", "Environment",
    "EnvironmentFiles", "ProtectHome", "ProtectSystem", "PrivateTmp",
    "NoNewPrivileges", "ExecStart",
)
FORWARD_ENV = (
    "PATH", "LANG", "LC_ALL", "VAULTPLAY_YTDLP_PYTHON", "VAULTPLAY_DATA_DIR",
    "PYTHONPATH", "PYTHONHOME", "TMPDIR",
)

# Runs inside the transient service, after systemd has loaded EnvironmentFiles.
INNER = r"""
import os, sys, subprocess
from pathlib import Path

configured = os.environ.get("VAULTPLAY_YTDLP_PYTHON", "").strip()
dedicated = Path.cwd() / "ytdlp-venv" / "bin" / "python"
if configured:
    python = configured
elif os.path.lexists(dedicated) or os.path.lexists(dedicated.parent.parent):
    python = str(dedicated)
else:
    python = sys.argv[1]

print("yt-dlp interpreter: " + python, flush=True)
try:
    result = subprocess.run([python, "-m", "yt_dlp", "--version"], timeout=15)
except Exception as exc:
    print("ERROR: cannot execute yt-dlp interpreter: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
    sys.exit(1)
sys.exit(result.returncode)
"""


def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckFailed(f"{cmd[0]} 실행 실패: {type(exc).__name__}") from exc


def _privilege() -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return []
    sudo = shutil.which("sudo")
    if not sudo:
        raise CheckFailed("서비스 사용자로 실행하려면 root 또는 sudo -n 권한이 필요합니다.")
    return [sudo, "-n"]


def parse_service(output: str) -> dict[str, str]:
    props: dict[str, str] = {}
    for line in output.splitlines():
        key, sep, value = line.partition("=")
        if not sep:
            continue
        if key == "EnvironmentFiles" and key in props and value:
            props[key] += chr(10) + value
        else:
            props[key] = value
    return props


def build_command(props: dict[str, str], privilege: list[str]) -> list[str]:
    import shlex

    if props.get("LoadState") != "loaded":
        raise CheckFailed("서비스 설정을 찾을 수 없습니다.")
    workdir = props.get("WorkingDirectory", "")
    if not workdir.startswith("/"):
        raise CheckFailed("서비스 WorkingDirectory가 절대 경로가 아닙니다.")
    try:
        pairs = shlex.split(props.get("Environment", ""))
    except ValueError as exc:
        raise CheckFailed("서비스 환경 변수 설정을 읽을 수 없습니다.") from exc
    env = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if sep:
            env[key] = value

    fallback = ""
    execute = props.get("ExecStart", "")
    if "path=" in execute:
        executable = execute.split("path=", 1)[1].split(" ;", 1)[0].strip()
        base = executable
        if "/" in base:
            directory, name = base.rsplit("/", 1)
            if name.startswith("python"):
                fallback = base
            else:
                fallback = directory + "/python"
    if not fallback:
        fallback = workdir + "/.venv/bin/python"

    cmd = [
        *privilege, "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
        "--uid=" + (props.get("User") or "root"),
    ]
    if props.get("Group"):
        cmd.append("--gid=" + props["Group"])
    cmd += ["-p", "WorkingDirectory=" + workdir, "-p", "RuntimeMaxSec=20"]

    defaults = {
        "ProtectHome": "yes",
        "ProtectSystem": "strict",
        "PrivateTmp": "yes",
        "NoNewPrivileges": "yes",
    }
    for name, default in defaults.items():
        cmd += ["-p", name + "=" + (props.get(name) or default)]

    for name in FORWARD_ENV:
        if name in env:
            cmd.append("--setenv=" + name + "=" + env[name])

    for entry in props.get("EnvironmentFiles", "").splitlines():
        entry = entry.strip()
        if not entry:
            continue
        path = entry
        optional = False
        if " (ignore_errors=" in entry:
            path, suffix = entry.rsplit(" (ignore_errors=", 1)
            optional = suffix.startswith("yes")
        # systemd reads the file itself; this check never opens it.
        cmd += ["-p", "EnvironmentFile=" + ("-" if optional else "") + path]

    cmd += ["--", "/usr/bin/python3", "-c", INNER, fallback]
    return cmd




def run_local(service: str = "vaultplay.service") -> str:
    if not shutil.which("systemctl") or not shutil.which("systemd-run"):
        raise CheckFailed(
            "systemd를 사용할 수 없습니다. docs/YTDLP_OPERATIONS.md의 수동 확인 절차를 따르세요."
        )
    privilege = _privilege()
    show = [*privilege, "systemctl", "show", service]
    for name in PROPERTIES:
        show += ["-p", name]
    info = _run(show)
    if info.returncode != 0:
        raise CheckFailed("서비스 설정을 읽지 못했습니다: " + info.stderr.strip()[-500:])
    result = _run(build_command(parse_service(info.stdout), privilege))
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-1000:]
        raise CheckFailed(f"다운로드 도구를 서비스 권한으로 실행할 수 없습니다 (exit={result.returncode}). {detail}")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) < 2 or not lines[0].startswith("yt-dlp interpreter: "):
        raise CheckFailed("yt-dlp 버전 출력이 없습니다.")
    return f"{lines[-1]} ({lines[0].split(': ', 1)[1]})"


def run_remote(ssh_host: str, service: str = "vaultplay.service") -> str:
    import shlex
    from pathlib import Path

    source = Path(__file__).read_text(encoding="utf-8")
    remote = "python3 - --service " + shlex.quote(service)
    try:
        proc = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "--", ssh_host, remote],
            input=source, capture_output=True, text=True, timeout=75, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckFailed(f"SSH 점검 실패: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise CheckFailed((proc.stderr or proc.stdout or "SSH 점검 실패").strip()[-1500:])
    return proc.stdout.strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="배포 후 서비스 사용자 권한으로 yt-dlp 실행 확인")
    parser.add_argument("--service", default="vaultplay.service")
    parser.add_argument("--ssh-host", default="")
    args = parser.parse_args(argv)
    try:
        detail = run_remote(args.ssh_host, args.service) if args.ssh_host else run_local(args.service)
    except CheckFailed as exc:
        print(f"FAIL yt-dlp: {exc}", file=sys.stderr)
        return 1
    print(detail if args.ssh_host else f"PASS yt-dlp: {detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
