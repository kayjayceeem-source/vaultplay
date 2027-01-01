"""LFMEv2 streaming AEAD security & correctness tests."""

from __future__ import annotations

import logging
import os
import struct
from pathlib import Path

import pytest

from app.crypto import (
    HEADER_SIZE,
    TAG_SIZE,
    VaultCryptoError,
    decrypt_all,
    decrypt_range,
    encrypt_file,
    generate_master_key,
    load_master_key,
    read_header,
    verify_file,
)


@pytest.mark.parametrize("size", [0, 1, 17, 65536, 65537, 200_000])
def test_roundtrip_and_range_boundaries(tmp_path: Path, size: int) -> None:
    key = generate_master_key()
    plain = os.urandom(size)
    src = tmp_path / f"src_{size}.bin"
    dst = tmp_path / f"dst_{size}.lfme2"
    src.write_bytes(plain)

    hdr = encrypt_file(src, dst, key, owner_id=1, asset_id="vid_test")
    assert hdr.plain_size == size
    assert dst.stat().st_size == hdr.expected_file_size
    assert decrypt_all(dst, key, owner_id=1, asset_id="vid_test") == plain

    if size > 0:
        # Test start, single-byte, cross-chunk boundary, and tail ranges.
        ranges = [
            (0, 0),
            (size - 1, size - 1),
            (0, min(100, size - 1)),
            (max(0, size - 128), size - 1),
        ]
        if size > 70_000:
            ranges.append((65500, 65600))
            ranges.append((65535, 65536))
        for start, end in ranges:
            got = b"".join(decrypt_range(dst, start, end, key, 1, "vid_test"))
            assert got == plain[start : end + 1]


def test_fail_closed_header_and_tamper_cases(tmp_path: Path) -> None:
    key = generate_master_key()
    other_key = generate_master_key()
    plain = os.urandom(150_000)  # 3 chunks at 64 KiB
    src = tmp_path / "plain.bin"
    dst = tmp_path / "enc.lfme2"
    src.write_bytes(plain)
    encrypt_file(src, dst, key, owner_id=1, asset_id="asset_a")
    good_bytes = dst.read_bytes()

    # Wrong master key / owner / asset
    with pytest.raises(VaultCryptoError):
        verify_file(dst, other_key, 1, "asset_a")
    with pytest.raises(VaultCryptoError):
        verify_file(dst, key, 2, "asset_a")
    with pytest.raises(VaultCryptoError):
        verify_file(dst, key, 1, "asset_b")

    # Wrong magic
    bad_magic = tmp_path / "bad_magic.lfme2"
    bad_magic.write_bytes(b"NOPE" + good_bytes[4:])
    with pytest.raises(VaultCryptoError):
        read_header(bad_magic)

    # Unknown format version
    bad_ver = tmp_path / "bad_ver.lfme2"
    b = bytearray(good_bytes)
    b[5] = 9
    bad_ver.write_bytes(bytes(b))
    with pytest.raises(VaultCryptoError):
        read_header(bad_ver)

    # Non-zero reserved byte
    bad_res = tmp_path / "bad_res.lfme2"
    b = bytearray(good_bytes)
    b[39] = 1
    bad_res.write_bytes(bytes(b))
    with pytest.raises(VaultCryptoError):
        read_header(bad_res)

    # chunk_log2 out of bounds (11 and 21)
    for bad_log2 in (11, 21):
        p = tmp_path / f"bad_log2_{bad_log2}.lfme2"
        b = bytearray(good_bytes)
        b[7] = bad_log2
        p.write_bytes(bytes(b))
        with pytest.raises(VaultCryptoError):
            read_header(p)

    # Truncated file
    trunc = tmp_path / "trunc.lfme2"
    trunc.write_bytes(good_bytes[:-5])
    with pytest.raises(VaultCryptoError):
        verify_file(trunc, key, 1, "asset_a")

    # Trailing extra byte
    extra = tmp_path / "extra.lfme2"
    extra.write_bytes(good_bytes + b"\x00")
    with pytest.raises(VaultCryptoError):
        verify_file(extra, key, 1, "asset_a")

    # Flipped ciphertext byte in chunk 1
    flipped = tmp_path / "flipped.lfme2"
    b = bytearray(good_bytes)
    b[HEADER_SIZE + 65536 + TAG_SIZE + 10] ^= 0xFF
    flipped.write_bytes(bytes(b))
    with pytest.raises(VaultCryptoError):
        verify_file(flipped, key, 1, "asset_a")

    # Reordered chunks (swap chunk 0 and chunk 1)
    swapped = tmp_path / "swapped.lfme2"
    stride = 65536 + TAG_SIZE
    c0 = good_bytes[HEADER_SIZE : HEADER_SIZE + stride]
    c1 = good_bytes[HEADER_SIZE + stride : HEADER_SIZE + 2 * stride]
    rest = good_bytes[HEADER_SIZE + 2 * stride :]
    swapped.write_bytes(good_bytes[:HEADER_SIZE] + c1 + c0 + rest)
    with pytest.raises(VaultCryptoError):
        verify_file(swapped, key, 1, "asset_a")

    # Truncating final chunk AND forging plain_size in header still fails (last_flag=0 vs 1 + AAD)
    forged = tmp_path / "forged.lfme2"
    b = bytearray(good_bytes[: HEADER_SIZE + stride])
    struct.pack_into(">Q", b, 8, 65536)
    forged.write_bytes(bytes(b))
    with pytest.raises(VaultCryptoError):
        verify_file(forged, key, 1, "asset_a")


def test_key_file_permission_refused(tmp_path: Path) -> None:
    key = generate_master_key()
    kf = tmp_path / "perm.key"
    kf.write_bytes(key)
    os.chmod(kf, 0o644)
    with pytest.raises(VaultCryptoError, match="overly permissive"):
        load_master_key(key_file=kf)
    os.chmod(kf, 0o600)
    assert load_master_key(key_file=kf) == key


def test_encrypt_file_post_write_error_keeps_error_and_removes_tmp(tmp_path: Path, monkeypatch) -> None:
    """M1: when read-back verify or the final replace fails, the original error
    propagates (no EBADF from closing tmp_fd twice) and no .vp-enc-*.tmp remains."""
    from app import crypto

    src = tmp_path / "plain.bin"
    src.write_bytes(b"synthetic-bytes" * 100)

    def boom(*_a, **_kw):
        raise crypto.VaultCryptoError("simulated failure")

    monkeypatch.setattr(crypto, "verify_file", boom)
    with pytest.raises(crypto.VaultCryptoError, match="simulated failure"):
        crypto.encrypt_file(src, tmp_path / "a.lfme2", b"K" * 32, 1, "a" * 32)
    assert list(tmp_path.glob(".vp-enc-*")) == []
    monkeypatch.undo()

    def boom_replace(*_a, **_kw):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(crypto.os, "replace", boom_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        crypto.encrypt_file(src, tmp_path / "b.lfme2", b"K" * 32, 1, "b" * 32)
    assert list(tmp_path.glob(".vp-enc-*")) == []
    monkeypatch.undo()

    # A rejected source fails before fdopen: the still-owned tmp fd is closed and removed.
    with pytest.raises(crypto.VaultCryptoError):
        crypto.encrypt_file(tmp_path / "missing.bin", tmp_path / "c.lfme2", b"K" * 32, 1, "c" * 32)
    assert list(tmp_path.glob(".vp-enc-*")) == []
