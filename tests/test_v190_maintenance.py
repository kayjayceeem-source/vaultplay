"""Tests for v1.8.1 maintenance items folded into v1.9.0:
- R5: overlay list cache omits plaintext size_bytes and evicts on delete
- Read-only /api/admin/counts endpoint (admin-only, no service stop needed)
- Self-contained deploy.py (works when copied alone without make_patch.py)
- Phone card-badges CSS prevents leftmost '편집' pill clipping
"""
from __future__ import annotations

import io
import shutil
import subprocess
import sys
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from app import studio_overlay_assets as soa
from tests.conftest import login_client


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (16, 12), (255, 0, 0, 128)).save(buf, format="PNG")
    return buf.getvalue()


def test_r5_overlay_cache_omits_size_bytes_and_evicts_on_delete(tmp_path: Path):
    vault = tmp_path / "vault"
    soa._LIST_META_CACHE.clear()
    saved = soa.save_user_overlay_png(vault, 1, _tiny_png_bytes(), "mark.png", master_key=None)
    aid = saved["asset_id"]
    listed = soa.list_user_overlay_pngs(vault, 1, master_key=None)
    assert len(listed) == 1
    assert listed[0]["asset_id"] == aid
    assert listed[0]["width"] == 16 and listed[0]["height"] == 12
    assert "size_bytes" not in listed[0]
    for _k, (_ident, meta) in soa._LIST_META_CACHE.items():
        assert len(meta) == 2
    soa.delete_user_overlay_png(vault, 1, aid)
    assert not any(aid in k for k in soa._LIST_META_CACHE)


def test_admin_counts_endpoint_readonly_and_auth(vp_env):
    with TestClient(vp_env["app"]) as client:
        r_unauth = client.get("/api/admin/counts")
        assert r_unauth.status_code in (401, 403)
        login_client(client)
        r_ok = client.get("/api/admin/counts")
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["read_only"] is True
        counts = body["counts"]
        for key in ("users", "media_items", "people", "downloads", "collections", "studio_projects"):
            assert key in counts and isinstance(counts[key], int) and counts[key] >= 0


def test_deploy_py_is_self_contained_without_make_patch(tmp_path: Path):
    repo = Path(__file__).resolve().parent.parent
    standalone_dir = tmp_path / "standalone"
    standalone_dir.mkdir()
    dst = standalone_dir / "deploy.py"
    shutil.copy2(repo / "scripts" / "deploy.py", dst)
    assert not (standalone_dir / "make_patch.py").exists()
    res = subprocess.run([sys.executable, str(dst), "--help"], capture_output=True, text=True, check=False)
    assert res.returncode == 0
    assert "--config" in res.stdout


def test_mobile_card_badges_safe_alignment_css():
    repo = Path(__file__).resolve().parent.parent
    styles = (repo / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    mobile = (repo / "app" / "static" / "mobile.css").read_text(encoding="utf-8")
    assert "justify-content: safe flex-end;" in styles
    assert ".media-grid .card-badge.proxy-pill" in mobile
