"""The hands-on checker uses only temporary paths and refuses the production installation."""
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from app.downloader import resolve_ytdlp_python
from tools import hands_on_studio as checker


def test_checker_isolates_ytdlp_from_inherited_production_setting(tmp_path, monkeypatch):
    fake_production = tmp_path / "production"
    fake_production.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(checker, "PRODUCTION_ROOT", fake_production)
    monkeypatch.setenv("VAULTPLAY_YTDLP_PYTHON", str(fake_production / "ytdlp-venv/bin/python"))

    settings = checker.isolated_settings(work)
    python, isolated = resolve_ytdlp_python(settings)
    assert python == work / "ytdlp-venv/bin/python"
    assert isolated
    checker.check_isolated_settings(settings)

    unsafe = replace(settings, ytdlp_python=fake_production / "ytdlp-venv/bin/python")
    with pytest.raises(SystemExit, match="hands-on check refused"):
        checker.check_isolated_settings(unsafe)


@pytest.mark.parametrize("kind", ["output", "repo", "temp"])
def test_checker_refuses_symlinked_production_paths_before_starting(tmp_path, monkeypatch, kind):
    fake_production = tmp_path / "production"
    fake_production.mkdir()
    link = tmp_path / "link"
    link.symlink_to(fake_production, target_is_directory=True)
    monkeypatch.setattr(checker, "PRODUCTION_ROOT", fake_production)
    if kind == "output":
        monkeypatch.setattr(checker, "OUT_DIR", link / "shots")
    elif kind == "repo":
        monkeypatch.setattr(checker, "REPO", link)
    else:
        monkeypatch.setattr(checker.tempfile, "gettempdir", lambda: str(link))

    with pytest.raises(SystemExit, match="hands-on check refused"):
        checker.main()
    assert list(fake_production.iterdir()) == []


def test_checker_command_refuses_default_production_output_without_creating_it(tmp_path):
    script = Path(checker.__file__)
    target = Path("/opt/vaultplay/hands-on-test-output")
    env = dict(os.environ, KP_HANDSON_OUT=str(target), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode != 0
    assert "hands-on check refused" in result.stderr


def test_checker_main_passes_isolated_paths_to_app(tmp_path, monkeypatch):
    fake_production = tmp_path / "production"
    fake_production.mkdir()
    monkeypatch.setattr(checker, "PRODUCTION_ROOT", fake_production)
    monkeypatch.setattr(checker.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("VAULTPLAY_YTDLP_PYTHON", str(fake_production / "ytdlp-venv/bin/python"))
    monkeypatch.setenv("VAULTPLAY_TMP_DIR", str(fake_production / "tmp"))

    class StopBeforeStarting(Exception):
        pass

    seen = {}

    def capture(*, settings, **kwargs):
        seen["settings"] = settings
        seen["env"] = (os.environ["VAULTPLAY_YTDLP_PYTHON"], os.environ["VAULTPLAY_TMP_DIR"])
        raise StopBeforeStarting

    monkeypatch.setattr(checker, "init_db", lambda *args: None)
    monkeypatch.setattr(checker, "create_user", lambda *args, **kwargs: None)
    monkeypatch.setattr(checker, "create_app", capture)
    with pytest.raises(StopBeforeStarting):
        checker.main()

    settings = seen["settings"]
    for name in ("db_path", "vault_dir", "inbox_dir", "tmp_dir", "ytdlp_python"):
        value = getattr(settings, name)
        assert tmp_path in value.parents and fake_production not in value.parents
    assert seen["env"] == (str(settings.ytdlp_python), str(settings.tmp_dir))
    assert resolve_ytdlp_python(settings) == (settings.ytdlp_python, True)
    assert list(fake_production.iterdir()) == []
