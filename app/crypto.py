"""LFMEv2 streaming AEAD (AES-256-GCM, 64 KiB chunks) for VaultPlay.

Domain-separated from log-freely via info prefix 'vaultplay-media-v{key_ver}:'.
Fail-closed on any header, size, tag, reorder, truncation, or context mismatch.
"""

from __future__ import annotations

import base64
import logging
import os
import stat
import struct
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

logger = logging.getLogger("vaultplay.crypto")

MAGIC = b"LFME"
HEADER_SIZE = 40
TAG_SIZE = 16
FMT_VER = 2
DEFAULT_KEY_VER = 1
DEFAULT_CHUNK_LOG2 = 16  # 64 KiB
MIN_CHUNK_LOG2 = 12      # 4 KiB
MAX_CHUNK_LOG2 = 20      # 1 MiB
MASTER_KEY_LEN = 32

_HEADER_STRUCT = struct.Struct(">4sBBBBQ16s7sB")
assert _HEADER_STRUCT.size == HEADER_SIZE


class VaultCryptoError(Exception):
    """Raised on any LFMEv2 format, key, or authentication failure."""


@dataclass(frozen=True)
class LFMEv2Header:
    """Parsed 40-byte LFMEv2 file header."""

    raw: bytes
    fmt_ver: int
    key_ver: int
    chunk_log2: int
    plain_size: int
    salt: bytes
    nonce_prefix: bytes

    @property
    def chunk_size(self) -> int:
        return 1 << self.chunk_log2

    @property
    def chunk_count(self) -> int:
        if self.plain_size == 0:
            return 1
        cs = self.chunk_size
        return (self.plain_size + cs - 1) // cs

    @property
    def expected_file_size(self) -> int:
        return HEADER_SIZE + self.plain_size + self.chunk_count * TAG_SIZE


def _context_info(key_ver: int, owner_id: int | str, asset_id: str) -> bytes:
    """Build domain-separated HKDF & AAD context info for VaultPlay."""
    return f"vaultplay-media-v{key_ver}:{owner_id}:{asset_id}".encode("utf-8")


def _derive_chunk_key(
    master_key: bytes,
    salt: bytes,
    info: bytes,
) -> bytes:
    if len(master_key) != MASTER_KEY_LEN:
        raise VaultCryptoError("Master key must be exactly 32 bytes")
    file_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=info,
    ).derive(master_key)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=b"lfme2-chunk",
    ).derive(file_key)


def _chunk_nonce(nonce_prefix: bytes, chunk_idx: int, is_last: bool) -> bytes:
    if chunk_idx < 0 or chunk_idx > 0xFFFFFFFF:
        raise VaultCryptoError("Chunk index out of range")
    last_flag = 1 if is_last else 0
    return nonce_prefix + struct.pack(">IB", chunk_idx, last_flag)


def parse_header(raw: bytes, actual_file_size: int | None = None) -> LFMEv2Header:
    """Validate and parse a 40-byte LFMEv2 header (fail-closed)."""
    if len(raw) != HEADER_SIZE:
        raise VaultCryptoError(f"Short LFMEv2 header: {len(raw)} bytes")
    (
        magic,
        ext_marker,
        fmt_ver,
        key_ver,
        chunk_log2,
        plain_size,
        salt,
        nonce_prefix,
        reserved,
    ) = _HEADER_STRUCT.unpack(raw)

    if magic != MAGIC:
        raise VaultCryptoError("Invalid LFME magic")
    if ext_marker != 0:
        raise VaultCryptoError("Unsupported LFME header marker")
    if fmt_ver != FMT_VER:
        raise VaultCryptoError(f"Unsupported LFME format version: {fmt_ver}")
    if key_ver < 1:
        raise VaultCryptoError(f"Invalid key version: {key_ver}")
    if chunk_log2 < MIN_CHUNK_LOG2 or chunk_log2 > MAX_CHUNK_LOG2:
        raise VaultCryptoError(f"chunk_log2 out of bounds: {chunk_log2}")
    if reserved != 0:
        raise VaultCryptoError(f"Non-zero reserved byte: {reserved}")

    hdr = LFMEv2Header(
        raw=raw,
        fmt_ver=fmt_ver,
        key_ver=key_ver,
        chunk_log2=chunk_log2,
        plain_size=plain_size,
        salt=salt,
        nonce_prefix=nonce_prefix,
    )
    if actual_file_size is not None and actual_file_size != hdr.expected_file_size:
        raise VaultCryptoError(
            f"Ciphertext length mismatch: got {actual_file_size}, "
            f"expected {hdr.expected_file_size}"
        )
    return hdr


def read_header(path: Path) -> LFMEv2Header:
    """Read and cross-check an LFMEv2 file header against exact on-disk size."""
    try:
        st = os.stat(path)
    except OSError as exc:
        raise VaultCryptoError(f"Cannot stat encrypted asset: {exc}") from exc
    if st.st_size < HEADER_SIZE + TAG_SIZE:
        raise VaultCryptoError("Encrypted file too small")
    with open(path, "rb") as fh:
        raw = fh.read(HEADER_SIZE)
    return parse_header(raw, actual_file_size=st.st_size)


def verify_file(
    path: Path,
    master_key: bytes,
    owner_id: int | str,
    asset_id: str,
) -> LFMEv2Header:
    """Read back and authenticate every chunk of an LFMEv2 file."""
    hdr = read_header(path)
    info = _context_info(hdr.key_ver, owner_id, asset_id)
    aesgcm = AESGCM(_derive_chunk_key(master_key, hdr.salt, info))
    aad = hdr.raw + info
    cs = hdr.chunk_size
    n_chunks = hdr.chunk_count

    with open(path, "rb") as fh:
        fh.seek(HEADER_SIZE)
        total_plain = 0
        for idx in range(n_chunks):
            is_last = idx == n_chunks - 1
            if hdr.plain_size == 0:
                expected_ct_len = TAG_SIZE
            elif is_last:
                rem = hdr.plain_size % cs
                expected_ct_len = (rem if rem != 0 else cs) + TAG_SIZE
            else:
                expected_ct_len = cs + TAG_SIZE

            ct = fh.read(expected_ct_len)
            if len(ct) != expected_ct_len:
                raise VaultCryptoError(f"Truncated chunk {idx}")
            nonce = _chunk_nonce(hdr.nonce_prefix, idx, is_last)
            try:
                pt = aesgcm.decrypt(nonce, ct, aad)
            except InvalidTag as exc:
                raise VaultCryptoError(f"Authentication failed on chunk {idx}") from exc
            total_plain += len(pt)

        trailing = fh.read(1)
        if trailing:
            raise VaultCryptoError("Unexpected trailing bytes after final chunk")
        if total_plain != hdr.plain_size:
            raise VaultCryptoError("Decrypted size mismatch")
    return hdr


def open_regular_nofollow(path: Path) -> tuple[int, os.stat_result]:
    """Open path read-only without following a final-component symlink.

    Returns (fd, fstat result). The caller owns fd and must close it.
    Rejects symlinks (ELOOP) and non-regular files, closing the TOCTOU window
    where a checked inbox file is swapped for a symlink before re-open.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise VaultCryptoError(
            f"Cannot open source {path.name}: {exc.strerror or exc}"
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise VaultCryptoError(f"Source {path.name} is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def _fsync_dir(dir_path: Path) -> None:
    fd = os.open(str(dir_path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encrypt_file(
    src_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int | str,
    asset_id: str,
    *,
    key_ver: int = DEFAULT_KEY_VER,
    chunk_log2: int = DEFAULT_CHUNK_LOG2,
    hasher: object | None = None,
) -> LFMEv2Header:
    """Stream-encrypt src_path to dst_path atomically with read-back verify."""
    if chunk_log2 < MIN_CHUNK_LOG2 or chunk_log2 > MAX_CHUNK_LOG2:
        raise VaultCryptoError(f"chunk_log2 out of bounds: {chunk_log2}")
    if key_ver < 1:
        raise VaultCryptoError(f"Invalid key_ver: {key_ver}")

    src_fd = -1
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".vp-enc-",
        suffix=".tmp",
        dir=str(dst_path.parent),
    )
    tmp_path = Path(tmp_name)
    # Shared with _encrypt_file_step: [0] is False once fdopen owns tmp_fd. A list is
    # used because the step can raise after fdopen, when a return value is lost.
    tmp_owner = [True]

    try:
        # Open inside try so a rejected source still removes the temp output.
        _encrypt_file_step(asset_id, chunk_log2, hasher, key_ver, master_key, owner_id, src_fd, src_path, tmp_fd, tmp_owner)

        os.chmod(tmp_path, 0o600)
        # Mandatory full read-back ciphertext authentication before atomic commit.
        verified = verify_file(tmp_path, master_key, owner_id, asset_id)
        os.replace(tmp_path, dst_path)
        _fsync_dir(dst_path.parent)
        return verified
    except Exception:
        if src_fd >= 0:
            os.close(src_fd)
        if tmp_owner[0]:
            os.close(tmp_fd)
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def encrypt_file_with_sha256(
    src_path: Path,
    dst_path: Path,
    master_key: bytes,
    owner_id: int | str,
    asset_id: str,
    *,
    key_ver: int = DEFAULT_KEY_VER,
    chunk_log2: int = DEFAULT_CHUNK_LOG2,
) -> tuple[LFMEv2Header, str]:
    """Single-pass stream encryption + SHA-256 digest (eliminates double disk read)."""
    h = hashlib.sha256()
    hdr = encrypt_file(
        src_path,
        dst_path,
        master_key,
        owner_id,
        asset_id,
        key_ver=key_ver,
        chunk_log2=chunk_log2,
        hasher=h,
    )
    return hdr, h.hexdigest()


def decrypt_range(
    path: Path,
    start: int,
    end: int,
    master_key: bytes,
    owner_id: int | str,
    asset_id: str,
) -> Iterator[bytes]:
    """Yield verified plaintext bytes for inclusive byte range [start, end].

    Never buffers the whole file; holds only a single 64 KiB chunk at a time.
    """
    hdr = read_header(path)
    if hdr.plain_size == 0:
        # Authenticate the empty chunk even for 0-byte files.
        info = _context_info(hdr.key_ver, owner_id, asset_id)
        aesgcm = AESGCM(_derive_chunk_key(master_key, hdr.salt, info))
        aad = hdr.raw + info
        with open(path, "rb") as fh:
            fh.seek(HEADER_SIZE)
            ct = fh.read(TAG_SIZE)
        try:
            aesgcm.decrypt(_chunk_nonce(hdr.nonce_prefix, 0, True), ct, aad)
        except InvalidTag as exc:
            raise VaultCryptoError("Authentication failed on empty asset") from exc
        return

    if start < 0 or end < start or end >= hdr.plain_size:
        raise VaultCryptoError(
            f"Invalid byte range {start}-{end} for plain_size={hdr.plain_size}"
        )

    info = _context_info(hdr.key_ver, owner_id, asset_id)
    aesgcm = AESGCM(_derive_chunk_key(master_key, hdr.salt, info))
    aad = hdr.raw + info
    cs = hdr.chunk_size
    n_chunks = hdr.chunk_count
    first_chunk = start // cs
    last_chunk = end // cs
    stride = cs + TAG_SIZE

    with open(path, "rb") as fh:
        fh.seek(HEADER_SIZE + first_chunk * stride)
        for idx in range(first_chunk, last_chunk + 1):
            is_last = idx == n_chunks - 1
            if is_last:
                rem = hdr.plain_size % cs
                expected_ct_len = (rem if rem != 0 else cs) + TAG_SIZE
            else:
                expected_ct_len = stride

            ct = fh.read(expected_ct_len)
            if len(ct) != expected_ct_len:
                raise VaultCryptoError(f"Truncated chunk {idx}")
            nonce = _chunk_nonce(hdr.nonce_prefix, idx, is_last)
            try:
                pt = aesgcm.decrypt(nonce, ct, aad)
            except InvalidTag as exc:
                raise VaultCryptoError(f"Authentication failed on chunk {idx}") from exc

            chunk_start = idx * cs
            slice_lo = max(0, start - chunk_start)
            slice_hi = min(len(pt), end - chunk_start + 1)
            if slice_lo < slice_hi:
                yield pt[slice_lo:slice_hi]


def decrypt_all(
    path: Path,
    master_key: bytes,
    owner_id: int | str,
    asset_id: str,
) -> bytes:
    """Decrypt a small encrypted asset (such as a thumbnail) into memory."""
    hdr = read_header(path)
    if hdr.plain_size == 0:
        for _ in decrypt_range(path, 0, 0, master_key, owner_id, asset_id):
            pass
        return b""
    return b"".join(
        decrypt_range(path, 0, hdr.plain_size - 1, master_key, owner_id, asset_id)
    )


def generate_master_key() -> bytes:
    """Generate a cryptographically secure 32-byte master key."""
    return os.urandom(MASTER_KEY_LEN)


def decode_key_bytes(raw: bytes) -> bytes:
    """Accept either 32 raw bytes or a base64-encoded 32-byte key."""
    if len(raw) == MASTER_KEY_LEN:
        return raw
    stripped = raw.strip()
    if len(stripped) == MASTER_KEY_LEN:
        return stripped
    try:
        decoded = base64.b64decode(stripped, validate=True)
    except Exception as exc:
        raise VaultCryptoError("Master key is neither 32 raw bytes nor valid base64") from exc
    if len(decoded) != MASTER_KEY_LEN:
        raise VaultCryptoError(f"Decoded master key must be 32 bytes, got {len(decoded)}")
    return decoded


def _is_systemd_credential_file(key_file: Path, st: os.stat_result) -> bool:
    """Return True iff key_file is a root-owned systemd LoadCredential file (0440/0400/0600).

    systemd exposes LoadCredentialEncrypted files inside $CREDENTIALS_DIRECTORY
    owned by root (uid 0) with mode 0440 (plus a per-service ACL). Allow 0440
    strictly under that verified path with zero world bits and zero group-write.
    """
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not cred_dir:
        return False
    # I3: only an absolute $CREDENTIALS_DIRECTORY is trusted.
    if not Path(cred_dir).is_absolute():
        return False
    try:
        resolved_key = key_file.resolve(strict=True)
        resolved_dir = Path(cred_dir).resolve(strict=True)
        resolved_key.relative_to(resolved_dir)
    except (OSError, ValueError):
        return False
    perms = stat.S_IMODE(st.st_mode)
    return (
        st.st_uid == 0
        and (perms & 0o007) == 0
        and (perms & 0o020) == 0
        and perms in (0o440, 0o400, 0o600)
    )


def load_master_key(key_file: Path | None = None, key_b64: str | None = None) -> bytes:
    """Load the 32-byte master key from a systemd-creds/key file or base64 env."""
    if key_file is not None:
        try:
            st = os.stat(key_file)
        except OSError as exc:
            raise VaultCryptoError(f"Cannot read key file {key_file}: {exc}") from exc
        perms = stat.S_IMODE(st.st_mode)
        if perms & 0o077 and not _is_systemd_credential_file(key_file, st):
            # Refuse rather than warn: a group/world-readable key defeats encryption at rest.
            raise VaultCryptoError(
                f"Master key file {key_file.name} has overly permissive mode "
                f"{perms:04o}; expected 0600 or stricter (chmod 600)"
            )
        return decode_key_bytes(key_file.read_bytes())

    if key_b64:
        return decode_key_bytes(key_b64.encode("ascii"))

    raise VaultCryptoError(
        "No master key configured; set VAULTPLAY_KEY_FILE or VAULTPLAY_KEY_B64"
    )


def _derive_comment_key(master_key: bytes, owner_id: int | str) -> bytes:
    if len(master_key) != MASTER_KEY_LEN:
        raise VaultCryptoError("Master key must be exactly 32 bytes")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=f"vaultplay-comment-v1:{owner_id}".encode("utf-8"),
    ).derive(master_key)


def encrypt_text_field(
    plaintext: str,
    master_key: bytes,
    owner_id: int | str,
    media_id: str,
    record_id: str,
) -> tuple[bytes, bytes]:
    """Encrypt a UTF-8 text field (e.g. video comment) with AES-256-GCM + bound AAD."""
    key = _derive_comment_key(master_key, owner_id)
    nonce = os.urandom(12)
    aad = f"comment:{owner_id}:{media_id}:{record_id}".encode("utf-8")
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), aad)
    return ct, nonce


def decrypt_text_field(
    ciphertext: bytes,
    nonce: bytes,
    master_key: bytes,
    owner_id: int | str,
    media_id: str,
    record_id: str,
) -> str:
    """Decrypt an AES-256-GCM encrypted text field; fail closed on tamper or mismatch."""
    key = _derive_comment_key(master_key, owner_id)
    aad = f"comment:{owner_id}:{media_id}:{record_id}".encode("utf-8")
    try:
        pt = AESGCM(key).decrypt(nonce, ciphertext, aad)
    except InvalidTag as exc:
        raise VaultCryptoError("Comment authentication failed") from exc
    return pt.decode("utf-8")


# ---------------------------------------------------------------------------
# v1.0.0 Phase 2: OS-portable key management (file + passphrase envelope)
# ---------------------------------------------------------------------------

import argparse
import getpass
import hashlib
import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import Settings

KEY_MODES = ("auto", "file", "passphrase")
_WRAP_AAD = b"keepplay-master-key-v1"
_SCRYPT_N = 32768
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024


def _best_effort_chmod_0600(path: Path) -> None:
    """Apply 0600 permissions on POSIX; best-effort no-op on Windows."""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def write_key_file(path: Path, raw_bytes: bytes) -> None:
    """Atomically write key material to path with 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    fd, tmp_name = tempfile.mkstemp(prefix=".key-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        _best_effort_chmod_0600(tmp_path)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _best_effort_chmod_0600(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def wrap_master_key(master_key: bytes, passphrase: str) -> bytes:
    """Encrypt a 32-byte master key into a portable scrypt + AES-256-GCM JSON envelope."""
    if len(master_key) != MASTER_KEY_LEN:
        raise VaultCryptoError("Master key must be exactly 32 bytes")
    if not passphrase or len(passphrase) < 4:
        raise VaultCryptoError("Passphrase must be at least 4 characters")
    salt = os.urandom(16)
    nonce = os.urandom(12)
    kek = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )
    ct = AESGCM(kek).encrypt(nonce, master_key, _WRAP_AAD)
    envelope = {
        "v": 1,
        "kdf": "scrypt",
        "n": _SCRYPT_N,
        "r": _SCRYPT_R,
        "p": _SCRYPT_P,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ct).decode("ascii"),
    }
    return (json.dumps(envelope, separators=(",", ":")) + "\n").encode("utf-8")


def unwrap_master_key(envelope_bytes: bytes, passphrase: str) -> bytes:
    """Decrypt a passphrase-wrapped master key envelope; fail closed on any error."""
    if not passphrase:
        raise VaultCryptoError("Passphrase is required to unlock vault")
    try:
        data = json.loads(envelope_bytes.decode("utf-8"))
        if not isinstance(data, dict) or data.get("v") != 1 or data.get("kdf") != "scrypt":
            raise VaultCryptoError("Unsupported master key envelope format")
        n = int(data["n"])
        r = int(data["r"])
        p = int(data["p"])
        if n < 16384 or n > 131072 or r < 1 or r > 32 or p < 1 or p > 16:
            raise VaultCryptoError("Invalid KDF parameters in master key envelope")
        salt = base64.b64decode(data["salt"])
        nonce = base64.b64decode(data["nonce"])
        ct = base64.b64decode(data["ct"])
        if len(salt) != 16 or len(nonce) != 12 or len(ct) < 16:
            raise VaultCryptoError("Corrupted master key envelope")
    except VaultCryptoError:
        raise
    except Exception as exc:
        raise VaultCryptoError("Corrupted master key envelope") from exc

    kek = hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=_SCRYPT_MAXMEM,
        dklen=32,
    )
    try:
        key = AESGCM(kek).decrypt(nonce, ct, _WRAP_AAD)
    except InvalidTag as exc:
        raise VaultCryptoError("Incorrect vault passphrase") from exc
    if len(key) != MASTER_KEY_LEN:
        raise VaultCryptoError("Unwrapped master key has invalid length")
    return key


def resolve_master_key(settings: "Settings") -> tuple[bytes | None, str, Path | None]:
    """Resolve the master key across OS-portable modes (auto | file | passphrase).

    Returns (master_key_or_None_if_locked, resolved_mode, key_path_or_None).
    """
    mode = (getattr(settings, "key_mode", "auto") or "auto").strip().lower()
    if mode not in KEY_MODES:
        raise VaultCryptoError(f"Invalid VAULTPLAY_KEY_MODE: {mode!r}")

    passphrase = getattr(settings, "master_passphrase", None)
    auto_gen = bool(getattr(settings, "auto_generate_key", True))

    if settings.key_b64:
        return decode_key_bytes(settings.key_b64.encode("ascii")), "env", None

    if settings.key_file is not None:
        kf = Path(settings.key_file)
        if mode == "passphrase" or kf.suffix == ".enc":
            if not kf.exists():
                raise VaultCryptoError(f"Encrypted master key file not found: {kf}")
            if passphrase:
                return unwrap_master_key(kf.read_bytes(), passphrase), "passphrase", kf
            return None, "passphrase", kf
        if kf.exists():
            return load_master_key(key_file=kf), "file", kf
        if auto_gen:
            new_key = os.urandom(MASTER_KEY_LEN)
            write_key_file(kf, base64.b64encode(new_key) + b"\n")
            return new_key, "file", kf
        raise VaultCryptoError(f"Master key file not found: {kf}")

    # No explicit key_file / key_b64: inspect vault_dir for master.key.enc / master.key
    enc_path = settings.vault_dir / "master.key.enc"
    plain_path = settings.vault_dir / "master.key"

    if mode == "passphrase" or (mode == "auto" and enc_path.exists() and not plain_path.exists()):
        if not enc_path.exists():
            raise VaultCryptoError(f"Encrypted master key file not found: {enc_path}")
        if passphrase:
            return unwrap_master_key(enc_path.read_bytes(), passphrase), "passphrase", enc_path
        return None, "passphrase", enc_path

    if plain_path.exists():
        return load_master_key(key_file=plain_path), "file", plain_path

    if auto_gen:
        new_key = os.urandom(MASTER_KEY_LEN)
        write_key_file(plain_path, base64.b64encode(new_key) + b"\n")
        return new_key, "file", plain_path

    raise VaultCryptoError(
        "No master key configured; set VAULTPLAY_KEY_FILE, VAULTPLAY_KEY_B64, or enable auto_generate_key"
    )


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.crypto", description="KeepPlay OS-portable master key utility")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-key", help="Generate a new 32-byte 0600 master.key file")
    p_init.add_argument("output", type=Path, help="Destination key file path")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing file")

    p_wrap = sub.add_parser("wrap-key", help="Wrap a plaintext master key into a passphrase-encrypted master.key.enc")
    p_wrap.add_argument("input", type=Path, help="Existing plaintext key file")
    p_wrap.add_argument("output", type=Path, help="Output .enc envelope path")
    p_wrap.add_argument("--passphrase-env", default="", help="Read passphrase from named env var instead of prompt")

    p_unwrap = sub.add_parser("unwrap-key", help="Unwrap master.key.enc into a 0600 plaintext key file")
    p_unwrap.add_argument("input", type=Path, help="Existing .enc envelope path")
    p_unwrap.add_argument("output", type=Path, help="Output plaintext key file path")
    p_unwrap.add_argument("--passphrase-env", default="", help="Read passphrase from named env var instead of prompt")

    args = parser.parse_args(argv)
    if args.cmd == "init-key":
        if args.output.exists() and not args.force:
            print(f"Refusing to overwrite existing key file: {args.output}")
            return 1
        write_key_file(args.output, base64.b64encode(os.urandom(MASTER_KEY_LEN)) + b"\n")
        print(f"Initialized 0600 master key at {args.output}")
        return 0

    if args.cmd == "wrap-key":
        raw_key = load_master_key(key_file=args.input)
        pw = os.environ.get(args.passphrase_env, "") if args.passphrase_env else getpass.getpass("Vault passphrase: ")
        env_bytes = wrap_master_key(raw_key, pw)
        write_key_file(args.output, env_bytes)
        print(f"Wrapped master key to {args.output}")
        return 0

    if args.cmd == "unwrap-key":
        pw = os.environ.get(args.passphrase_env, "") if args.passphrase_env else getpass.getpass("Vault passphrase: ")
        raw_key = unwrap_master_key(args.input.read_bytes(), pw)
        write_key_file(args.output, base64.b64encode(raw_key) + b"\n")
        print(f"Unwrapped master key to {args.output}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli_main())


def _encrypt_file_step(asset_id, chunk_log2, hasher, key_ver, master_key, owner_id, src_fd, src_path, tmp_fd, tmp_owner):
    src_fd, src_st = open_regular_nofollow(src_path)
    plain_size = src_st.st_size
    salt = os.urandom(16)
    nonce_prefix = os.urandom(7)
    raw_header = _HEADER_STRUCT.pack(
        MAGIC,
        0,
        FMT_VER,
        key_ver,
        chunk_log2,
        plain_size,
        salt,
        nonce_prefix,
        0,
    )
    hdr = parse_header(raw_header)
    info = _context_info(key_ver, owner_id, asset_id)
    aesgcm = AESGCM(_derive_chunk_key(master_key, salt, info))
    aad = raw_header + info
    cs = hdr.chunk_size
    n_chunks = hdr.chunk_count
    
    out_fh = os.fdopen(tmp_fd, "wb")
    tmp_owner[0] = False  # out_fh now closes tmp_fd even if the source fdopen fails
    with out_fh, os.fdopen(src_fd, "rb") as in_fh:
        src_fd = -1  # ownership moved to in_fh
        out_fh.write(raw_header)
        if plain_size == 0:
            nonce = _chunk_nonce(nonce_prefix, 0, True)
            out_fh.write(aesgcm.encrypt(nonce, b"", aad))
        else:
            written = 0
            for idx in range(n_chunks):
                chunk = in_fh.read(cs)
                if not chunk:
                    raise VaultCryptoError("Source file shrank during encryption")
                if hasher is not None:
                    hasher.update(chunk)  # type: ignore[attr-defined]
                written += len(chunk)
                is_last = idx == n_chunks - 1
                nonce = _chunk_nonce(nonce_prefix, idx, is_last)
                out_fh.write(aesgcm.encrypt(nonce, chunk, aad))
            if written != plain_size or in_fh.read(1):
                raise VaultCryptoError("Source file changed size during encryption")
        out_fh.flush()
        os.fsync(out_fh.fileno())

