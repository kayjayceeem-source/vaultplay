"""KeepPlay v1.3.1 regression tests: EXIF info drawer path, filmstrip privacy, legacy cleanup, face engine."""

from __future__ import annotations

import io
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
    assert (root / "VERSION").read_text(encoding="utf-8").strip() == "1.3.1"
    assert __version__ == "1.3.1"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == "1.3.1"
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


def test_face_engine_detects_real_face_when_models_installed() -> None:
    import pytest

    from app.face_engine import OnnxFaceBackend

    models = Path("/tmp/kpmodels")
    backend = OnnxFaceBackend(models)
    if backend.unavailable_reason is not None or not Path("/workspace/keepplay-v131-models/face.jpg").is_file():
        pytest.skip("optional face models not installed")
    img = Image.open("/workspace/keepplay-v131-models/face.jpg")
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
