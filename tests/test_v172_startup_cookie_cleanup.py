from pathlib import Path

from app.main import create_app
from fastapi.testclient import TestClient


def test_startup_removes_stale_batch_cookie_directories(vp_env, tmp_path):
    settings = vp_env["settings"]
    app = create_app(settings=settings, master_key=vp_env["master_key"])
    root = Path(settings.tmp_dir)
    root.mkdir(parents=True, exist_ok=True)

    stale = root / "kp-bck-stale"
    stale.mkdir()
    (stale / "cookies.txt").write_text("synthetic cookie")
    legacy = root / "vp-stale"
    legacy.mkdir()
    unrelated = root / "keep-me"
    unrelated.mkdir()

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    link = root / "kp-bck-link"
    link.symlink_to(outside, target_is_directory=True)

    with TestClient(app):
        assert not stale.exists()
        assert not legacy.exists()
        assert unrelated.is_dir()
        assert link.is_symlink()
        assert (outside / "keep.txt").read_text() == "keep"
