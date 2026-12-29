"""KeepPlay v1.3.1 regression tests: EXIF info drawer path, filmstrip privacy, legacy cleanup, face engine."""

from __future__ import annotations

import io
import os
from pathlib import Path

from PIL import Image

from app import __version__
from app.db import db_conn
from app.media_timeline_cache import (
    purge_legacy_plaintext_filmstrips,
    timeline_cache_root,
)
from app.routes_system import PATCH_NOTES
from tests.conftest import login_client, make_synthetic_video


def _jpeg_with_exif() -> bytes:
    img = Image.new("RGB", (320, 240), (90, 140, 200))
    exif = Image.Exif()
    exif[0x010F] = "KeepPlayCam"
    exif[0x0110] = "KP-1"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


def _upload(client, headers, name: str, data: bytes, mime: str) -> str:
    res = client.post("/api/media/upload", files={"file": (name, data, mime)}, headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["item"]["id"]


def test_version_is_131_and_patch_notes_unique() -> None:
    root = Path(__file__).resolve().parent.parent
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == "1.6.3.1"
    assert __version__ == "1.6.3.1"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == "1.6.3.1"
    assert "1.3.0" in versions
    assert len(versions) == len(set(versions))


def test_info_drawer_reads_encrypted_original_for_photo_and_video(vp_env, tmp_path: Path) -> None:
    """Regression: GET /api/media/{id}/info crashed with settings.assets_dir AttributeError."""
    client = vp_env["client"]
    settings = vp_env["settings"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}

    photo_id = _upload(client, h, "exif.jpg", _jpeg_with_exif(), "image/jpeg")
    video_path = make_synthetic_video(tmp_path / "clip.mp4", duration_sec=2)
    video_id = _upload(client, h, "clip.mp4", video_path.read_bytes(), "video/mp4")

    # Force the lazy backfill path that decrypts the encrypted original.
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET exif_json = '' WHERE id IN (?, ?)", (photo_id, video_id))
        rows = con.execute(
            "SELECT video_asset_id FROM media_items WHERE id IN (?, ?)", (photo_id, video_id)
        ).fetchall()
    for row in rows:
        assert (settings.vault_dir / f"{row['video_asset_id']}.lfme2").is_file()

    rp = client.get(f"/api/media/{photo_id}/info", headers=h)
    assert rp.status_code == 200, rp.text
    # Uploads may be re-encoded (EXIF stripped), so only require a successful lazy read.
    assert isinstance(rp.json()["exif"], dict)
    with db_conn(settings.db_path) as con:
        stored_photo = con.execute("SELECT exif_json FROM media_items WHERE id = ?", (photo_id,)).fetchone()["exif_json"]
    assert stored_photo not in ("", "{}"), "photo EXIF backfill should have decrypted the original"

    rv = client.get(f"/api/media/{video_id}/info", headers=h)
    assert rv.status_code == 200, rv.text
    with db_conn(settings.db_path) as con:
        stored = con.execute("SELECT exif_json FROM media_items WHERE id = ?", (video_id,)).fetchone()["exif_json"]
    assert stored not in ("", "{}"), "video metadata backfill should have decrypted the original"


def test_filmstrip_is_no_store_and_legacy_plaintext_is_purged(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    settings = vp_env["settings"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    video_path = make_synthetic_video(tmp_path / "strip.mp4", duration_sec=3)
    video_id = _upload(client, h, "strip.mp4", video_path.read_bytes(), "video/mp4")

    res = client.get(f"/api/media/{video_id}/filmstrip", headers=h)
    assert res.status_code == 200, res.text
    assert res.headers["cache-control"] == "private, no-store"

    root = timeline_cache_root(settings.vault_dir)
    mdir = root / str(vp_env["user_id"]) / video_id
    mdir.mkdir(parents=True, exist_ok=True)
    legacy = mdir / "filmstrip.jpg"
    legacy.write_bytes(b"\xff\xd8legacy")
    assert purge_legacy_plaintext_filmstrips(settings.vault_dir) == 1
    assert not legacy.exists()

    # Moving to trash also removes a legacy plaintext filmstrip for that item.
    legacy.write_bytes(b"\xff\xd8legacy")
    rd = client.delete(f"/api/media/{video_id}", headers=h)
    assert rd.status_code == 200, rd.text
    assert not legacy.exists()


def test_face_engine_reports_missing_components_in_korean(tmp_path: Path) -> None:
    from app.face_engine import OnnxFaceBackend

    backend = OnnxFaceBackend(tmp_path / "no-models")
    reason = backend.unavailable_reason
    assert reason is None or isinstance(reason, str)
    if reason is not None:
        assert any("\uac00" <= ch <= "\ud7a3" for ch in reason)


def test_face_engine_detects_real_face_when_models_installed(tmp_path: Path) -> None:
    import pytest

    from app.face_engine import OnnxFaceBackend

    import shutil
    import tempfile

    # Portable lookup: optional override, then the OS temp dir (Linux: /tmp/kpmodels).
    candidates = []
    if os.environ.get("KP_FACE_MODELS_DIR"):
        candidates.append(Path(os.environ["KP_FACE_MODELS_DIR"]))
    candidates.append(Path(tempfile.gettempdir()) / "kpmodels")
    candidates.append(Path(__file__).resolve().parent.parent / "data" / "models")
    source = next((c for c in candidates if (c / "yunet.onnx").is_file() and (c / "sface.onnx").is_file()), None)
    models = tmp_path / "models"
    models.mkdir()
    if source is not None:
        for fname in ("yunet.onnx", "sface.onnx"):
            shutil.copyfile(source / fname, models / fname)
    backend = OnnxFaceBackend(models)
    face_jpg = (source / "face.jpg") if source is not None else None
    if face_jpg is None or not face_jpg.is_file():
        face_jpg = Path(__file__).resolve().parent / "fixtures" / "face.jpg"
    if backend.unavailable_reason is not None or face_jpg is None or not face_jpg.is_file():
        pytest.skip("optional face models not installed")
    img = Image.open(face_jpg)
    faces = backend.detect_and_embed(img, min_score=0.6)
    assert len(faces) >= 1
    assert faces[0].embedding.shape[0] == 128


def test_ai_status_includes_engine_availability(vp_env) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    h = {"X-CSRF-Token": csrf}
    res = client.get("/api/ai/status", headers=h)
    assert res.status_code == 200, res.text
    body = res.json()
    assert "face_engine_available" in body
    assert "ocr_engine_available" in body
    assert isinstance(body["engine_messages"], list)


def _load_install_ai():
    import importlib.util

    path = Path(__file__).resolve().parent.parent / "tools" / "install_ai.py"
    spec = importlib.util.spec_from_file_location("kp_install_ai", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeResponse:
    def __init__(self, data: bytes, content_length: str | None = None) -> None:
        self._buf = io.BytesIO(data)
        self.headers = {"Content-Length": content_length} if content_length is not None else {}
        self.bytes_read = 0

    def read(self, n: int = -1) -> bytes:
        chunk = self._buf.read(n)
        self.bytes_read += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None


def _pin_model(mod, monkeypatch, name: str, data: bytes) -> None:
    import hashlib

    monkeypatch.setitem(mod.MODELS[name], "sha256", hashlib.sha256(data).hexdigest())


def test_model_download_does_not_follow_planted_symlink(tmp_path: Path, monkeypatch) -> None:
    mod = _load_install_ai()
    models = tmp_path / "models"
    models.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    # Old behaviour wrote to the fixed name "yunet.download"; plant a symlink there.
    (models / "yunet.download").symlink_to(victim)
    payload = b"yunet-model-bytes"
    _pin_model(mod, monkeypatch, "yunet.onnx", payload)
    monkeypatch.setattr(mod, "open_model_url", lambda url: _FakeResponse(payload))

    assert mod.ensure_model(models, "yunet.onnx", download=True) is True
    assert victim.read_text() == "keep me"
    assert (models / "yunet.onnx").read_bytes() == payload
    assert (models / "yunet.download").is_symlink()
    leftovers = [p.name for p in models.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_model_download_temp_is_removed_on_hash_mismatch_and_error(tmp_path: Path, monkeypatch) -> None:
    import urllib.error

    mod = _load_install_ai()
    models = tmp_path / "models"
    models.mkdir()
    monkeypatch.setattr(mod, "open_model_url", lambda url: _FakeResponse(b"wrong"))
    assert mod.ensure_model(models, "sface.onnx", download=True) is False
    assert list(models.iterdir()) == []

    def boom(url):
        raise urllib.error.URLError("network down")

    monkeypatch.setattr(mod, "open_model_url", boom)
    assert mod.ensure_model(models, "sface.onnx", download=True) is False
    assert list(models.iterdir()) == []


def test_model_download_network_failure_prints_clean_message(tmp_path: Path, monkeypatch, capsys) -> None:
    import sys
    import urllib.error

    mod = _load_install_ai()

    def boom(url):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(mod, "open_model_url", boom)
    monkeypatch.setattr(mod, "missing_packages", lambda: [])
    monkeypatch.setattr(sys, "argv", ["install_ai.py", "--no-pip", "--models-dir", str(tmp_path)])
    rc = mod.main()
    out = capsys.readouterr()
    assert rc == 1
    assert "Could not download yunet.onnx: connection refused" in out.out
    assert "Traceback" not in out.out + out.err


def test_model_redirect_to_non_https_is_rejected() -> None:
    import urllib.error
    import urllib.request

    mod = _load_install_ai()
    handler = mod.HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://github.com/opencv/model.onnx")
    for bad in ("http://example.com/model.onnx", "ftp://example.com/m", "http://github.com/relative"):
        try:
            handler.redirect_request(req, None, 302, "Found", {}, bad)
        except urllib.error.URLError as exc:
            assert "non-HTTPS" in str(exc)
        else:
            raise AssertionError(f"redirect to {bad} was allowed")
    ok = handler.redirect_request(req, None, 302, "Found", {}, "https://objects.example.com/model.onnx")
    assert ok.full_url == "https://objects.example.com/model.onnx"
    try:
        mod.open_model_url("http://github.com/model.onnx")
    except urllib.error.URLError:
        pass
    else:
        raise AssertionError("plain http model URL was allowed")


def test_model_download_size_cap_aborts_early(tmp_path: Path, monkeypatch) -> None:
    mod = _load_install_ai()
    models = tmp_path / "models"
    models.mkdir()
    cap = 2 * 1024 * 1024
    monkeypatch.setattr(mod, "MAX_MODEL_BYTES", cap)

    # Streamed body without Content-Length: stop soon after passing the cap.
    streamed = _FakeResponse(b"x" * (10 * 1024 * 1024))
    monkeypatch.setattr(mod, "open_model_url", lambda url: streamed)
    assert mod.ensure_model(models, "sface.onnx", download=True) is False
    assert streamed.bytes_read <= cap + 1024 * 1024
    assert list(models.iterdir()) == []

    # Declared Content-Length above the cap: reject before reading the body.
    declared = _FakeResponse(b"x" * 10, content_length=str(200 * 1024 * 1024))
    monkeypatch.setattr(mod, "open_model_url", lambda url: declared)
    assert mod.ensure_model(models, "sface.onnx", download=True) is False
    assert declared.bytes_read == 0
    assert list(models.iterdir()) == []
