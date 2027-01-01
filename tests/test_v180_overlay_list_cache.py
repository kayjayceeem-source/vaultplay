"""I3: the overlay list reads each stored overlay once and reuses its metadata until the file changes."""
import io
import os

from PIL import Image

from app import studio_overlay_assets as soa


def _png(w, h, color):
    buf = io.BytesIO()
    Image.new("RGBA", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _count_reads(monkeypatch):
    calls = []
    real = soa.read_user_overlay_png_bytes

    def counting(*a, **kw):
        calls.append(a[2])
        return real(*a, **kw)

    monkeypatch.setattr(soa, "read_user_overlay_png_bytes", counting)
    return calls


def test_second_list_does_not_decrypt_again_and_matches_first(tmp_path, monkeypatch):
    key = b"K" * 32
    vault = tmp_path / "vault"
    saved = [soa.save_user_overlay_png(vault, 1, _png(30 + i, 20, (i, 0, 0, 255)), master_key=key) for i in range(3)]
    calls = _count_reads(monkeypatch)
    first = soa.list_user_overlay_pngs(vault, 1, master_key=key)
    assert len(calls) == 3
    second = soa.list_user_overlay_pngs(vault, 1, master_key=key)
    assert len(calls) == 3, "unchanged overlays must not be decrypted again"
    assert second == first
    assert {(x["asset_id"], x["width"], x["height"]) for x in first} == {
        (s["asset_id"], s["width"], s["height"]) for s in saved}


def test_replaced_overlay_file_is_read_again(tmp_path, monkeypatch):
    key = b"K" * 32
    vault = tmp_path / "vault"
    a = soa.save_user_overlay_png(vault, 1, _png(30, 20, (1, 2, 3, 255)), master_key=key)
    soa.list_user_overlay_pngs(vault, 1, master_key=key)
    stored = vault / "studio_overlays" / "u1" / f"{a['asset_id']}.lfme2"
    replacement = tmp_path / "replacement.png"
    replacement.write_bytes(_png(64, 48, (9, 9, 9, 255)))
    from app.crypto import encrypt_file
    encrypt_file(replacement, tmp_path / "replacement.lfme2", key, 1, f"ov_{a['asset_id']}")
    os.replace(tmp_path / "replacement.lfme2", stored)
    calls = _count_reads(monkeypatch)
    items = soa.list_user_overlay_pngs(vault, 1, master_key=key)
    assert len(calls) == 1
    assert (items[0]["width"], items[0]["height"]) == (64, 48)


def test_deleted_overlay_disappears_from_list(tmp_path):
    key = b"K" * 32
    vault = tmp_path / "vault"
    a = soa.save_user_overlay_png(vault, 1, _png(30, 20, (1, 2, 3, 255)), master_key=key)
    assert len(soa.list_user_overlay_pngs(vault, 1, master_key=key)) == 1
    soa.delete_user_overlay_png(vault, 1, a["asset_id"])
    assert soa.list_user_overlay_pngs(vault, 1, master_key=key) == []


def test_other_user_does_not_see_cached_overlays(tmp_path):
    key = b"K" * 32
    vault = tmp_path / "vault"
    soa.save_user_overlay_png(vault, 1, _png(30, 20, (1, 2, 3, 255)), master_key=key)
    soa.list_user_overlay_pngs(vault, 1, master_key=key)
    assert soa.list_user_overlay_pngs(vault, 2, master_key=key) == []
