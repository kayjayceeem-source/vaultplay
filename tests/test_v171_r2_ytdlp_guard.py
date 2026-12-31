"""Only the production instance may update the production downloader."""
import logging
import subprocess
from pathlib import Path

import pytest

from app import downloader, ytdlp_venv
from app.downloader_engine import YtdlpEngineManager
from tests.test_v171_ytdlp_isolation import _settings


@pytest.fixture()
def layout(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live_venv = live / "ytdlp-venv"
    (live_venv / "bin").mkdir(parents=True)
    system = tmp_path / "system-python"
    system.write_text("base")
    (live_venv / "bin" / "python").symlink_to(system)
    live_db = live / "live.db"
    live_db.write_text("placeholder")

    test = tmp_path / "test"
    test.mkdir()
    monkeypatch.setattr(ytdlp_venv, "DEFAULT_PRODUCTION_DIR", live)
    monkeypatch.setattr(ytdlp_venv, "DEFAULT_PRODUCTION_DB", live_db)
    monkeypatch.setattr(ytdlp_venv, "APP_ROOT", test)
    monkeypatch.delenv("VAULTPLAY_PRODUCTION_DIR", raising=False)
    monkeypatch.delenv("VAULTPLAY_PRODUCTION_DB", raising=False)
    return live, live_venv, test


def _update(settings):
    calls = []

    def pip(py, args):
        calls.append(("pip", str(py)))
        return True, ""

    def check(py):
        calls.append(("check", str(py)))
        return True, "1", ""

    result = YtdlpEngineManager(settings).update(pip_runner=pip, smoke_checker=check)
    return result, calls


@pytest.mark.parametrize("kind", [
    "env", "venv_symlink", "bin_symlink", "python_symlink",
    "live_code_with_test_db", "missing_live_venv",
])
def test_nonproduction_cannot_update_production_venv(layout, monkeypatch, caplog, kind):
    live, live_venv, test = layout
    live_py = live_venv / "bin" / "python"
    explicit = None

    if kind in ("env", "live_code_with_test_db", "missing_live_venv"):
        explicit = live_py
    local = test / "ytdlp-venv"
    if kind == "venv_symlink":
        local.symlink_to(live_venv, target_is_directory=True)
    elif kind == "bin_symlink":
        local.mkdir()
        (local / "bin").symlink_to(live_venv / "bin", target_is_directory=True)
    elif kind == "python_symlink":
        (local / "bin").mkdir(parents=True)
        (local / "bin" / "python").symlink_to(live_py)
    if kind == "live_code_with_test_db":
        monkeypatch.setattr(ytdlp_venv, "APP_ROOT", live)
        explicit = None
    if kind == "missing_live_venv":
        live_venv.rename(live / "saved-venv")

    monkeypatch.setattr(downloader, "DEFAULT_ISOLATED_YTDLP_PYTHON",
                        (ytdlp_venv.APP_ROOT / "ytdlp-venv" / "bin" / "python"))
    settings = _settings(test, explicit)
    before = sorted(str(p) for p in live.rglob("*"))

    with caplog.at_level(logging.ERROR):
        result, calls = _update(settings)

    assert result["ok"] is False
    assert result["last_update_status"] == "blocked: production venv"
    assert calls == []
    assert any(r.levelno >= logging.ERROR and "yt-dlp" in r.getMessage() for r in caplog.records)

    def no_process(*args, **kwargs):
        raise AssertionError("blocked update must not start a process")

    monkeypatch.setattr(subprocess, "run", no_process)
    result = YtdlpEngineManager(settings).update()
    assert result["last_update_status"] == "blocked: production venv"
    assert sorted(str(p) for p in live.rglob("*")) == before


def test_production_instance_can_update_its_own_venv(layout, monkeypatch):
    live, live_venv, test = layout
    monkeypatch.setattr(ytdlp_venv, "APP_ROOT", live)
    settings = _settings(test, live_venv / "bin" / "python")
    # Give the synthetic database the identity of the production database.
    monkeypatch.setattr(ytdlp_venv, "DEFAULT_PRODUCTION_DB", settings.db_path)

    result, calls = _update(settings)
    assert result["ok"] is True
    assert ("pip", str(live_venv / "bin" / "python")) in calls


def test_test_copy_using_production_db_still_cannot_update(layout, monkeypatch):
    live, live_venv, test = layout
    settings = _settings(test, live_venv / "bin" / "python")
    monkeypatch.setattr(ytdlp_venv, "DEFAULT_PRODUCTION_DB", settings.db_path)
    result, calls = _update(settings)
    assert result["last_update_status"] == "blocked: production venv"
    assert calls == []


def test_isolated_and_similarly_named_venvs_remain_updatable(layout):
    live, live_venv, test = layout
    for venv in (test / "ytdlp-venv", Path(str(live) + "-copy") / "ytdlp-venv"):
        (venv / "bin").mkdir(parents=True)
        py = venv / "bin" / "python"
        py.write_text("local")
        result, calls = _update(_settings(test, py))
        assert result["ok"] is True
        assert ("pip", str(py)) in calls


def test_configured_production_directory_is_also_protected(layout, monkeypatch):
    live, live_venv, test = layout
    custom = test.parent / "custom-production"
    py = custom / "ytdlp-venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("original")
    settings = _settings(test, py)
    monkeypatch.setenv("VAULTPLAY_PRODUCTION_DIR", str(custom))
    monkeypatch.setenv("VAULTPLAY_PRODUCTION_DB", str(custom / "prod.db"))

    result, calls = _update(settings)
    assert result["last_update_status"] == "blocked: production venv"
    assert calls == []
