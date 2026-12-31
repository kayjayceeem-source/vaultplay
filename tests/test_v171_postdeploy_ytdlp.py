"""Post-deploy yt-dlp check uses the service identity and fails loudly."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def checker():
    return load("test_check_ytdlp", "deploy/check_ytdlp.py")


def fake_systemd(checker, monkeypatch, tmp_path: Path, configured: Path | None = None):
    install = tmp_path / "install"
    (install / "ytdlp-venv" / "bin").mkdir(parents=True)
    default = install / "ytdlp-venv" / "bin" / "python"

    package = tmp_path / "package"
    (package / "yt_dlp").mkdir(parents=True)
    (package / "yt_dlp" / "__init__.py").write_text("")
    (package / "yt_dlp" / "__main__.py").write_text("print('2026.12.12')")

    wrapper = chr(10).join([
        "#!/bin/sh",
        f'export PYTHONPATH="{package}"',
        f'exec "{sys.executable}" "$@"',
        "",
    ])
    default.write_text(wrapper)
    default.chmod(0o755)

    environment = f"VAULTPLAY_DATA_DIR={tmp_path} VAULTPLAY_KEY_B64=synthetic-secret"
    if configured is not None:
        environment += f" VAULTPLAY_YTDLP_PYTHON={configured}"
    service = chr(10).join([
        "LoadState=loaded",
        "User=serviceuser",
        "Group=servicegroup",
        f"WorkingDirectory={install}",
        "Environment=" + environment,
        "ProtectHome=yes",
        "ProtectSystem=strict",
        "PrivateTmp=yes",
        "NoNewPrivileges=yes",
        f"ExecStart={{ path={install}/.venv/bin/uvicorn ; argv[]=uvicorn ; }}",
    ])
    calls = []
    real_run = subprocess.run

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if "systemctl" in cmd:
            return subprocess.CompletedProcess(cmd, 0, service, "")
        # Emulate systemd by executing the inner command in a clean environment.
        if "systemd-run" in cmd:
            index = cmd.index("--")
            inner = list(cmd[index + 1:])
            inner[0] = sys.executable
            env = {"PATH": "/usr/bin:/bin"}
            for arg in cmd[1:index]:
                if arg.startswith("--setenv="):
                    key, value = arg[len("--setenv="):].split("=", 1)
                    env[key] = value
            return real_run(inner, cwd=install, env=env, **kwargs)
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(checker.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(checker, "_privilege", lambda: ["sudo", "-n"])
    monkeypatch.setattr(checker.subprocess, "run", run)
    return default, calls, wrapper


def test_check_runs_default_interpreter_with_service_restrictions(checker, monkeypatch, tmp_path, capsys):
    default, calls, _ = fake_systemd(checker, monkeypatch, tmp_path)
    assert checker.main([]) == 0
    out = capsys.readouterr().out
    assert "PASS yt-dlp" in out and "2026.12.12" in out and str(default) in out
    cmd = calls[-1]
    assert cmd[:3] == ["sudo", "-n", "systemd-run"]
    assert "--uid=serviceuser" in cmd and "--gid=servicegroup" in cmd
    assert "ProtectHome=yes" in cmd and "ProtectSystem=strict" in cmd
    assert "synthetic-secret" not in " ".join(cmd)


@pytest.mark.parametrize("failure", ["missing", "broken"])
def test_check_fails_for_configured_broken_interpreter(checker, monkeypatch, tmp_path, capsys, failure):
    configured = tmp_path / "custom-python"
    default, _, wrapper = fake_systemd(checker, monkeypatch, tmp_path, configured=configured)
    if failure == "broken":
        configured.write_text(chr(10).join(["#!/bin/sh", "echo denied >&2", "exit 126", ""]))
        configured.chmod(0o755)
    # The working default must not hide a broken explicit configuration.
    assert default.exists()
    assert checker.main([]) == 1
    assert "FAIL yt-dlp" in capsys.readouterr().err


def test_check_uses_explicit_interpreter(checker, monkeypatch, tmp_path):
    configured = tmp_path / "custom-python"
    _, _, wrapper = fake_systemd(checker, monkeypatch, tmp_path, configured=configured)
    configured.write_text(wrapper)
    configured.chmod(0o755)
    assert str(configured) in checker.run_local()


def test_missing_service_fails(checker, monkeypatch, capsys):
    monkeypatch.setattr(checker.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(checker, "_privilege", lambda: [])
    monkeypatch.setattr(
        checker.subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "LoadState=not-found", ""),
    )
    assert checker.main([]) == 1
    assert "FAIL yt-dlp" in capsys.readouterr().err


def test_live_check_stops_and_records_tool_failure(monkeypatch, tmp_path):
    pytest.importorskip("playwright")
    live = load("test_live_check_ytdlp", "tests/live_check/run_live_check.py")
    module = live._load_ytdlp_checker()

    def fail(*args, **kwargs):
        raise module.CheckFailed("synthetic permission error")

    monkeypatch.setattr(module, "run_remote", fail)
    monkeypatch.setattr(live, "_load_ytdlp_checker", lambda: module)
    monkeypatch.setattr(
        live, "run_check",
        lambda *a, **k: pytest.fail("browser checks must not start after tool failure"),
    )
    monkeypatch.setenv("KP_LIVE_BASE", "https://example.invalid")
    monkeypatch.setenv("KEEPPLAY_TEST_PASSWORD", "synthetic-password")
    monkeypatch.setattr(sys, "argv", [
        "run_live_check.py", "--ssh-host", "example-host", "--out-dir", str(tmp_path),
    ])
    assert live.main() == 1
    report = json.loads((tmp_path / "report.json").read_text())
    assert report["all_passed"] is False
    assert report["steps"][0]["error"] == "synthetic permission error"
