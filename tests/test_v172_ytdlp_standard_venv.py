"""The production venv links python -> python3 -> system Python; updates must accept it."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from app import downloader_engine
from app.config import Settings
from app.db import init_db
from app.downloader_engine import YtdlpEngineManager
from app.ytdlp_venv import venv_update_lock

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX symlink layout")


@pytest.fixture()
def standard_venv(tmp_path: Path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("VAULTPLAY_"):
            monkeypatch.delenv(key)
    data = tmp_path / "data"
    data.mkdir()
    venv = tmp_path / "install" / "ytdlp-venv"
    subprocess.run(
        ["/usr/bin/python3", "-m", "venv", "--without-pip", str(venv)],
        check=True, capture_output=True, text=True,
    )
    # Fix the internal link chain exercised by the safety tests.
    for name, target in (
        ("python", "python3"),
        ("python3", "/usr/bin/python3"),
        ("python3.12", "python3"),
    ):
        link = venv / "bin" / name
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(target)
    # The update installs both engines; provide the listing engine offline while
    # retaining the real interpreter and the real import verification.
    site = Path(subprocess.check_output(
        [str(venv / "bin" / "python"), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip())
    gallery = site / "gallery_dl"
    gallery.mkdir(parents=True)
    (gallery / "__init__.py").write_text("", encoding="utf-8")
    (gallery / "__main__.py").write_text("print('test-version')\n", encoding="utf-8")
    values = {
        "VAULTPLAY_DATA_DIR": str(data),
        "VAULTPLAY_DB": str(data / "test.db"),
        "VAULTPLAY_VAULT_DIR": str(data / "vault"),
        "VAULTPLAY_INBOX_DIR": str(data / "inbox"),
        "VAULTPLAY_TMP_DIR": str(data / "tmp"),
        "VAULTPLAY_YTDLP_PYTHON": str(venv / "bin" / "python"),
        "VAULTPLAY_ENABLE_WORKER": "0",
        "VAULTPLAY_YTDLP_AUTO_UPDATE_INTERVAL_SEC": "0",
        "VAULTPLAY_COOKIE_SECURE": "false",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    settings = Settings.from_env()
    init_db(settings.db_path)

    # Production mounts only the venv itself as writable under ProtectSystem=strict.
    real_access = os.access

    def access(path, mode, *args, **kwargs):
        if mode == os.W_OK and Path(os.fsdecode(path)) == venv.parent:
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", access)
    monkeypatch.setattr(downloader_engine, "select_base_python", lambda: "/usr/bin/python3")
    state = {"version": "2026.12.12", "calls": [], "fail": False}

    def smoke(path, timeout=15):
        return True, state["version"], ""

    monkeypatch.setattr(downloader_engine, "smoke_check_ytdlp", smoke)
    return settings, venv, state


def _pip(venv: Path, state: dict):
    def run(self, path, args, timeout=180):
        assert Path(path) == venv / "bin" / "python"
        state["calls"].append(list(args))
        if state["fail"]:
            return False, "합성 네트워크 오류"
        state["version"] = state.get("next_version", state["version"])
        return True, ""
    return run


@pytest.mark.parametrize("entry", ["python", "python3", "python3.12"])
def test_standard_venv_internal_links_can_update_in_place(standard_venv, monkeypatch, entry):
    from dataclasses import replace

    settings, venv, state = standard_venv
    selected = venv / "bin" / entry
    settings = replace(settings, ytdlp_python=selected)
    calls = []

    def pip(self, path, args, timeout=180):
        calls.append(Path(path))
        state["version"] = "2026.12.31"
        return True, ""

    monkeypatch.setattr(YtdlpEngineManager, "_run_pip", pip)
    result = YtdlpEngineManager(settings).update()
    assert result["ok"] is True, result
    assert result["updated"] is True
    assert result["current_version"] == "2026.12.31"
    assert calls == [selected]
    assert os.readlink(venv / "bin" / "python") == "python3"


@pytest.mark.parametrize("unsafe", [
    "/home/user/conda/bin/python",
    "/tmp/custom-python/bin/python3",
    "/dev/shm/python",
    "other-venv",
    "loop",
    "internal-copy",
    "config-home",
    "config-executable",
])
def test_internal_links_do_not_allow_unsafe_base_interpreters(standard_venv, monkeypatch, tmp_path, unsafe):
    settings, venv, state = standard_venv
    link = venv / "bin" / "python3"
    link.unlink()
    if unsafe == "other-venv":
        other = tmp_path / "other" / "bin"
        other.mkdir(parents=True)
        (other / "python").symlink_to("/usr/bin/python3")
        link.symlink_to(other / "python")
    elif unsafe == "loop":
        link.symlink_to("python")
    elif unsafe == "internal-copy":
        (venv / "bin" / "copied").write_text("copied interpreter")
        link.symlink_to("copied")
    elif unsafe == "config-home":
        link.symlink_to("/usr/bin/python3")
        (venv / "pyvenv.cfg").write_text("home = /home/user/conda/bin\n")
    elif unsafe == "config-executable":
        link.symlink_to("/usr/bin/python3")
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\nexecutable = /tmp/custom/python3\n")
    else:
        link.symlink_to(unsafe)

    monkeypatch.setattr(YtdlpEngineManager, "_run_pip", _pip(venv, state))
    result = YtdlpEngineManager(settings).update()
    assert result["ok"] is False
    if unsafe == "loop":
        # The production path guard also refuses cyclic links before any update.
        assert result["last_update_status"] in (
            "blocked: unsafe base interpreter", "blocked: production venv"
        )
    else:
        assert result["last_update_status"] == "blocked: unsafe base interpreter"
    assert state["calls"] == []


def test_standard_venv_update_rolls_back_when_listing_engine_is_missing(standard_venv, monkeypatch):
    settings, venv, state = standard_venv
    calls = []

    def pip(self, path, args, timeout=180):
        calls.append(list(args))
        if "--upgrade" in args:
            state["version"] = "2026.12.31"
            for module in venv.glob("lib/python*/site-packages/gallery_dl/__main__.py"):
                module.write_text("raise SystemExit(1)\n", encoding="utf-8")
        else:
            state["version"] = "2026.12.12"
        return True, ""

    monkeypatch.setattr(YtdlpEngineManager, "_run_pip", pip)
    result = YtdlpEngineManager(settings).update()
    assert result["ok"] is False, result
    assert result["rolled_back"] is True, result
    assert result["current_version"] == "2026.12.12"
    assert "목록 도구를 실행할 수 없습니다." in result["error"]


def test_venv_directory_alias_with_absolute_internal_link(standard_venv, monkeypatch, tmp_path):
    from dataclasses import replace

    settings, venv, state = standard_venv
    (venv / "bin" / "python").unlink()
    (venv / "bin" / "python").symlink_to(venv / "bin" / "python3")
    alias = tmp_path / "alias"
    alias.symlink_to(venv, target_is_directory=True)

    selected = alias / "bin" / "python"
    monkeypatch.setattr(
        YtdlpEngineManager, "_run_pip",
        lambda self, path, args, timeout=180: (True, ""),
    )
    monkeypatch.setattr(YtdlpEngineManager, "_update_via_staged_venv", lambda *args: None)
    result = YtdlpEngineManager(replace(settings, ytdlp_python=selected)).update()
    assert result["ok"] is True, result


def test_admin_button_updates_standard_venv_and_shows_conflicts_and_errors(standard_venv, monkeypatch, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    import uvicorn
    from playwright.sync_api import expect

    from app.auth import create_user
    from app.crypto import generate_master_key
    from app.main import create_app

    settings, venv, state = standard_venv
    create_user(settings.db_path, "mockadmin", "MockAdminPass123!", is_admin=True)
    monkeypatch.setattr(YtdlpEngineManager, "_run_pip", _pip(venv, state))
    app = create_app(settings=settings, master_key=generate_master_key())

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline
            time.sleep(0.05)

        with playwright.sync_playwright() as p:
            exe = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=exe)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(base)
                page.get_by_test_id("login-username").fill("mockadmin")
                page.get_by_test_id("login-password").fill("MockAdminPass123!")
                page.get_by_test_id("login-submit").click()
                page.get_by_test_id("nav-admin").click()
                button = page.get_by_test_id("btn-adminytdlpupdate")
                expect(button).to_be_visible()
                expect(page.locator("#adminYtdlpVersion")).to_have_text("2026.12.12")

                def click():
                    expect(button).to_be_enabled()
                    with page.expect_response(lambda r: r.url.endswith("/api/admin/ytdlp/update")) as response:
                        button.click()
                    expect(button).to_be_enabled()
                    return response.value

                state["next_version"] = "2026.12.31"
                response = click()
                assert response.status == 200
                assert response.json()["updated"] is True, response.json()
                expect(page.get_by_text("다운로드 엔진을 2026.12.31 버전으로 업데이트했습니다.").first).to_be_visible()
                expect(page.locator("#adminYtdlpVersion")).to_have_text("2026.12.31")

                response = click()
                assert response.json()["ok"] is True
                assert response.json()["updated"] is False
                expect(page.get_by_text("이미 최신 버전(2026.12.31)입니다.").first).to_be_visible()

                before = len(state["calls"])
                with venv_update_lock(venv / "bin" / "python"):
                    response = click()
                    assert response.status == 409
                    expect(page.get_by_text("이미 다운로드 엔진 업데이트가 진행 중입니다.").first).to_be_visible()
                assert len(state["calls"]) == before

                state["fail"] = True
                response = click()
                assert response.json()["ok"] is False
                expect(page.get_by_text("업데이트 설치 실패: 합성 네트워크 오류", exact=False).first).to_be_visible()
                expect(page.locator("#adminYtdlpVersion")).to_have_text("2026.12.31")

                state["fail"] = False
                (venv / "bin" / "python3").unlink()
                (venv / "bin" / "python3").symlink_to("/home/user/conda/bin/python")
                before = len(state["calls"])
                response = click()
                assert response.json()["last_update_status"] == "blocked: unsafe base interpreter"
                expect(page.locator("#adminYtdlpMeta")).to_contain_text("blocked: unsafe base interpreter")
                assert len(state["calls"]) == before
                assert errors == []
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        sock.close()
