import subprocess
import sys

import pytest
from fastapi import HTTPException

from app.downloader_engine import YtdlpEngineManager
from tests.test_v171_ytdlp_isolation import _settings

HOLDER = "import sys\nfrom pathlib import Path\nfrom app.ytdlp_venv import venv_update_lock\nwith venv_update_lock(Path(sys.argv[1])):\n    print('locked', flush=True)\n    sys.stdin.readline()"


def test_another_process_blocks_inplace_upgrade_until_it_exits(tmp_path, monkeypatch):
    venv = tmp_path / "install" / "ytdlp-venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("original")
    (venv / "pyvenv.cfg").write_text("home = /usr/bin" + chr(10))
    alias = tmp_path / "alias-venv"
    alias.symlink_to(venv, target_is_directory=True)

    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(alias / "bin" / "python")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    manager = YtdlpEngineManager(_settings(tmp_path, py))
    monkeypatch.setattr(manager, "_update_via_staged_venv", lambda *args: None)
    monkeypatch.setattr("app.downloader_engine.select_base_python", lambda: "/usr/bin/python3")
    calls = []

    def pip(path, args, timeout=180):
        calls.append(str(path))
        return True, ""

    monkeypatch.setattr(manager, "_run_pip", pip)
    try:
        assert holder.stdout.readline().strip() == "locked"
        with pytest.raises(HTTPException) as exc:
            manager.update(smoke_checker=lambda p: (True, "1", ""))
        assert exc.value.status_code == 409
        assert calls == []
    finally:
        holder.communicate("done" + chr(10), timeout=10)

    result = manager.update(smoke_checker=lambda p: (True, "1", ""))
    assert result["ok"] is True
    assert calls == [str(py)]
