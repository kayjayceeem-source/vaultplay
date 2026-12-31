"""Download-tool paths stay within each instance and use a service-readable Python."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app import ytdlp_venv
from app.config import Settings
from app.db import init_db
from app.downloader_engine import YtdlpEngineManager

ROOT = Path(__file__).resolve().parents[1]


def _settings(tmp: Path, python: Path | None = None) -> Settings:
    s = Settings(
        db_path=tmp / "test.db",
        inbox_dir=tmp / "inbox",
        vault_dir=tmp / "vault",
        enable_worker=False,
        ytdlp_python=python,
        ytdlp_auto_update_interval_sec=0,
    )
    init_db(s.db_path)
    return s


def _system_python() -> str:
    try:
        return ytdlp_venv.select_base_python()
    except ytdlp_venv.UnsafeInterpreterError:
        pytest.skip("no system Python available")


def test_separate_instance_never_accesses_live_paths(tmp_path):
    install = tmp_path / "install"
    shutil.copytree(ROOT / "app", install / "app", ignore=shutil.ignore_patterns("__pycache__", "static"))
    data = tmp_path / "data"
    data.mkdir()
    script = r"""
import json, os, sys
from pathlib import Path
seen = []
def audit(event, args):
    for arg in args:
        if isinstance(arg, (str, bytes, os.PathLike)):
            value = os.fsdecode(arg)
            if value.startswith(("/opt/vaultplay", "/mnt/vault-nvme")):
                seen.append([event, value])
sys.addaudithook(audit)

from app.config import Settings
from app.db import init_db
from app.downloader import resolve_ytdlp_python
from app.downloader_engine import YtdlpEngineManager

s = Settings.from_env()
init_db(s.db_path)
fallback = resolve_ytdlp_python(s)
local = Path(sys.argv[1]) / "ytdlp-venv"
(local / "bin").mkdir(parents=True)
(local / "bin" / "python").write_text("local")
resolved = resolve_ytdlp_python(s)

# Fake updater operations: no package installation or network.
engine = YtdlpEngineManager(s)
calls = []
def pip(py, args):
    calls.append(str(py))
    return True, ""
result = engine.update(pip_runner=pip, smoke_checker=lambda p: (True, "1", ""))
print(json.dumps({
    "fallback": str(fallback[0]),
    "resolved": str(resolved[0]),
    "isolated": resolved[1],
    "calls": calls,
    "ok": result["ok"],
    "seen": seen,
}))
"""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(install),
        "PYTHONDONTWRITEBYTECODE": "1",
        "VAULTPLAY_DATA_DIR": str(data),
        "TMPDIR": str(tmp_path),
    }
    proc = subprocess.run(
        [sys.executable, "-c", script, str(install)],
        cwd=install, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["seen"] == []
    assert out["fallback"] == sys.executable
    assert out["resolved"] == str(install / "ytdlp-venv" / "bin" / "python")
    assert out["isolated"] is True
    assert out["calls"] == [out["resolved"]]
    assert out["ok"] is True

    env["VAULTPLAY_YTDLP_PYTHON"] = str(data / "custom" / "bin" / "python")
    proc = subprocess.run(
        [sys.executable, "-c",
         "from app.config import Settings; from app.downloader import resolve_ytdlp_python; "
         "print(resolve_ytdlp_python(Settings.from_env())[0])"],
        cwd=install, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == env["VAULTPLAY_YTDLP_PYTHON"]


@pytest.mark.parametrize("unsafe", ["/home/user/conda/bin/python", "/tmp/custom-python/bin/python3"])
def test_updater_refuses_unsafe_interpreter(tmp_path, monkeypatch, unsafe):
    venv = tmp_path / "ytdlp-venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("original")
    manager = YtdlpEngineManager(_settings(tmp_path, py))

    with pytest.raises(ytdlp_venv.UnsafeInterpreterError):
        ytdlp_venv.select_base_python(unsafe)

    # Simulate a host whose only interpreters are under an unsafe location.
    monkeypatch.setattr(ytdlp_venv, "SYSTEM_PYTHON", unsafe)
    monkeypatch.setattr(sys, "base_executable", unsafe, raising=False)
    monkeypatch.setattr(sys, "_base_executable", unsafe, raising=False)
    # Make the unsafe candidate appear executable, so refusal is due to its location.
    original_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self: True if str(self) == unsafe else original_file(self))

    def no_process(*args, **kwargs):
        raise AssertionError("updater must not start a process")

    monkeypatch.setattr(subprocess, "run", no_process)
    result = manager.update(smoke_checker=lambda p: (True, "1", ""))
    assert result["ok"] is False
    assert result["last_update_status"] == "blocked: unsafe base interpreter"
    assert py.read_text() == "original"
    assert not list(tmp_path.glob("ytdlp-venv.staging-*"))


def test_system_python_is_preferred_over_user_python(monkeypatch):
    system = _system_python()
    monkeypatch.setattr(sys, "base_executable", "/home/user/conda/bin/python", raising=False)
    monkeypatch.setattr(ytdlp_venv, "SYSTEM_PYTHON", system)
    assert ytdlp_venv.select_base_python() == system

    monkeypatch.setattr(ytdlp_venv, "SYSTEM_PYTHON", "/nonexistent/python3")
    monkeypatch.setattr(sys, "base_executable", system, raising=False)
    assert ytdlp_venv.select_base_python() == system


def test_inplace_update_refuses_existing_unsafe_venv(tmp_path, monkeypatch):
    _system_python()
    venv = tmp_path / "ytdlp-venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("original")
    (venv / "pyvenv.cfg").write_text("home = /home/user/conda/bin" + chr(10))
    manager = YtdlpEngineManager(_settings(tmp_path, py))
    manager._update_via_staged_venv = lambda *args: None

    def no_pip(*args, **kwargs):
        raise AssertionError("unsafe venv must not be modified")

    monkeypatch.setattr(manager, "_run_pip", no_pip)
    result = manager.update(smoke_checker=lambda p: (True, "1", ""))
    assert result["last_update_status"] == "blocked: unsafe base interpreter"
    assert py.read_text() == "original"


def _old_venv(tmp_path: Path) -> tuple[Path, Path]:
    venv = tmp_path / "ytdlp-venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("original")
    return venv, py


@pytest.mark.parametrize("final_check_ok", [True, False])
def test_staged_update_uses_system_python_and_relocates_scripts(tmp_path, monkeypatch, final_check_ok):
    base = _system_python()
    venv, py = _old_venv(tmp_path)
    manager = YtdlpEngineManager(_settings(tmp_path, py))
    real_run = subprocess.run
    created = []

    def run(cmd, *args, **kwargs):
        if list(cmd[1:3]) == ["-m", "venv"]:
            created.append(list(cmd))
            cmd = [*cmd[:3], "--without-pip", *cmd[3:]]
        return real_run(cmd, *args, **kwargs)

    def install(staged_py, args, timeout=180):
        staging = staged_py.parent.parent
        script = staging / "bin" / "yt-dlp"
        script.write_text(chr(10).join([
            "#!" + str(staged_py),
            "print('synthetic-version')",
            "",
        ]))
        script.chmod(0o755)
        meta = next(staging.glob("lib/python*/site-packages")) / "synthetic-1.dist-info"
        meta.mkdir()
        (meta / "direct_url.json").write_text(json.dumps({"url": staging.as_uri()}))
        (staging / "linked").symlink_to(staging / "bin" / "yt-dlp")
        return True, ""

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(manager, "_run_pip", install)
    # The running application may use a user-owned interpreter; it must not be copied.
    monkeypatch.setattr(sys, "base_executable", "/home/user/conda/bin/python", raising=False)
    monkeypatch.setattr(ytdlp_venv, "SYSTEM_PYTHON", base)

    def check(path):
        if path == venv / "bin" / "python" and created and not final_check_ok:
            return False, "", "final check failed"
        return True, "2026.12.12", ""

    result = manager.update(smoke_checker=check)
    assert created and created[0][0] == base

    if not final_check_ok:
        assert result["ok"] is False
        assert result["rolled_back"] is True
        assert py.read_text() == "original"
    else:
        assert result["ok"] is True, result
        script = venv / "bin" / "yt-dlp"
        proc = real_run([str(script), "--version"], capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, proc.stderr
        assert "synthetic-version" in proc.stdout
        prefix = real_run(
            [str(venv / "bin" / "python"), "-c", "import sys; print(sys.prefix)"],
            capture_output=True, text=True, timeout=15,
        )
        assert Path(prefix.stdout.strip()) == venv
        assert os.readlink(venv / "linked") == str(script)
        assert (venv / "linked").exists()
        checked = [venv / "pyvenv.cfg", *list((venv / "bin").glob("activate*")), script]
        checked += list(venv.glob("lib/python*/site-packages/*.dist-info/direct_url.json"))
        for file in checked:
            if file.is_file():
                assert ".staging-" not in file.read_text(), file
    assert not list(tmp_path.glob("ytdlp-venv.staging-*"))
    assert not list(tmp_path.glob("ytdlp-venv.prev-*"))
