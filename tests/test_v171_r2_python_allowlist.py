import pytest

from app.ytdlp_venv import is_unsafe_interpreter


@pytest.mark.parametrize("path", ["/usr/bin/python3", "/usr/local/bin/python3.12"])
def test_system_python_locations_are_allowed(path, monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    assert not is_unsafe_interpreter(path)


@pytest.mark.parametrize("path", [
    "/dev/shm/python", "/srv/users/x/bin/python", "/mnt/tools/bin/python",
    "/home/user/bin/python", "/tmp/python", "/usr/bin/../local/../bin2/python",
    "python3",
])
def test_other_interpreter_locations_are_rejected(path):
    assert is_unsafe_interpreter(path)


def test_system_symlink_to_user_interpreter_is_rejected(monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Path("/opt/custom/bin/python3"))
    assert is_unsafe_interpreter("/usr/local/bin/python3")


def test_existing_venv_with_system_base_python_can_be_upgraded(tmp_path):
    from app.ytdlp_venv import UnsafeInterpreterError, check_existing_venv

    venv = tmp_path / "ytdlp-venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    cfg = venv / "pyvenv.cfg"
    cfg.write_text("home = /usr/bin\n")
    check_existing_venv(py)

    cfg.write_text("home = /dev/shm\n")
    with pytest.raises(UnsafeInterpreterError):
        check_existing_venv(py)
