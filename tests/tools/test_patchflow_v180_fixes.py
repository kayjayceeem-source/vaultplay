"""v1.8.0 review fixes in scripts/make_patch.py and tools/affected_tests.py (L1, L4, N4, M2)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from test_patchflow import MAKE_PATCH, REPO, git, mock_repo, run_patch, write  # noqa: F401

PY = sys.executable


def load_make_patch():
    spec = importlib.util.spec_from_file_location("kp_make_patch", MAKE_PATCH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def raw_patch(root: Path, out: Path, *args: str, env: dict | None = None):
    return subprocess.run([PY, str(MAKE_PATCH), "--root", str(root), "--out", str(out), *args],
                          capture_output=True, text=True, env=env)


def test_skip_flags_fail_closed_without_confirmation(mock_repo: Path, tmp_path: Path):
    for flag in ("--skip-gate", "--skip-tests"):
        r = raw_patch(mock_repo, tmp_path / "o", flag)
        assert r.returncode != 0
        assert "refused without --confirm-skip-checks" in r.stdout
        assert not (tmp_path / "o").exists()


def test_confirmed_skip_is_recorded_in_deploy_config(mock_repo: Path, tmp_path: Path):
    out = tmp_path / "o"
    r = run_patch(mock_repo, out, "--skip-tests")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: checks skipped" in r.stdout
    cfg = json.loads((out / "kp173-deploy.json").read_text())
    assert cfg["checks_skipped"] == ["gate", "tests"]


def test_ignore_entry_without_reason_is_rejected(tmp_path: Path):
    mp = load_make_patch()
    p = tmp_path / "pip-audit-ignore.txt"
    p.write_text("# header\nCVE-2026-137940\n")
    with pytest.raises(mp.StepError, match="no reason comment"):
        mp.validate_ignore_list(p)
    p.write_text("CVE-2026-137940  #\n")
    with pytest.raises(mp.StepError, match="no reason comment"):
        mp.validate_ignore_list(p)
    p.write_text("CVE-2026-137940  # still unfixed upstream\n")
    assert mp.validate_ignore_list(p) == ["CVE-2026-137940"]


def test_gitleaks_is_not_taken_from_tmp_fallback(monkeypatch, tmp_path: Path):
    mp = load_make_patch()
    empty = tmp_path / "nobin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.delenv("GITLEAKS", raising=False)
    assert mp.find_gitleaks() is None
    monkeypatch.setenv("GITLEAKS", "/opt/tools/gitleaks")
    assert mp.find_gitleaks() == "/opt/tools/gitleaks"


def _fake_tool(path: Path, log: Path) -> None:
    path.write_text(f'#!/bin/sh\necho "$@" >> "{log}"\nexit 0\n')
    path.chmod(0o755)


def test_gates_scan_git_history_and_audit_ai_requirements(mock_repo: Path, tmp_path: Path):
    write(mock_repo, {"requirements-ai.txt": "# ai extras\n"})
    git(mock_repo, "add", "-A")
    git(mock_repo, "commit", "-q", "-m", "ai reqs")
    log = tmp_path / "calls.log"
    gl = tmp_path / "gitleaks"
    pa = tmp_path / "pip-audit"
    _fake_tool(gl, log)
    _fake_tool(pa, log)
    env = dict(os.environ, GITLEAKS=str(gl), PIP_AUDIT=str(pa))
    base = git(mock_repo, "rev-parse", "HEAD").strip()
    r = raw_patch(mock_repo, tmp_path / "o", "--skip-tests", "--confirm-skip-checks", "--base", base, env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    history = [c for c in calls if c.startswith("detect") and "--no-git" not in c]
    assert history and f"--log-opts={base}..HEAD" in history[0], calls
    audited = [c for c in calls if "-r" in c.split()]
    assert any(c.split()[c.split().index("-r") + 1].endswith("requirements.txt") for c in audited)
    assert any(c.split()[c.split().index("-r") + 1].endswith("requirements-ai.txt") for c in audited)


def test_previous_manifest_is_copied_next_to_config(mock_repo: Path, tmp_path: Path):
    prev = tmp_path / "elsewhere" / "kp-prev-installed.sha"
    prev.parent.mkdir()
    prev.write_text("0" * 64 + "  VERSION\n")
    out = tmp_path / "out"
    assert run_patch(mock_repo, out, "--previous-manifest", str(prev)).returncode == 0
    cfg = json.loads((out / "kp173-deploy.json").read_text())
    assert (out / cfg["previous_manifest"]).read_bytes() == prev.read_bytes()
