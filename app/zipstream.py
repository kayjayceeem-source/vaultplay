"""Pure-Python streaming ZIP64 (ZIP_STORED) generator for VaultPlay.

Zero temporary ZIP files on disk, zero compression CPU, constant tiny RAM.
Streams decrypted 64 KiB chunks directly from LFMEv2 assets while computing
CRC-32 on the fly and emitting valid ZIP / ZIP64 data descriptors and central
directory records.
"""

from __future__ import annotations

import re
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

_LOCAL_HEADER_SIG = 0x04034B50
_DATA_DESC_SIG = 0x08074B50
_CENTRAL_DIR_SIG = 0x02014B50
_ZIP64_EOCD_SIG = 0x06064B50
_ZIP64_LOCATOR_SIG = 0x07064B50
_EOCD_SIG = 0x06054B50

_FLAG_DATA_DESC = 0x0008
_FLAG_UTF8 = 0x0800
_METHOD_STORE = 0
_ZIP64_LIMIT = 0xFFFFFFFF

_UNSAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


@dataclass(frozen=True)
class ZipEntry:
    """One streamable entry inside a streaming ZIP archive."""

    arcname: str
    open_chunks: Callable[[], Iterable[bytes]]
    mtime: float | None = None


def sanitize_zip_filename(raw_name: str, fallback_ext: str = ".mp4") -> str:
    """Produce a safe, single-component UTF-8 filename with no path traversal."""
    base = Path(raw_name or "").name
    cleaned = _UNSAFE_NAME_RE.sub("_", base).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        cleaned = f"video{fallback_ext}"
    if "." not in cleaned and fallback_ext:
        cleaned = f"{cleaned}{fallback_ext}"
    return cleaned[:180]


def deduplicate_arcnames(names: list[str]) -> list[str]:
    """Ensure every filename in the archive is unique (case-insensitive)."""
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        candidate = name
        low = candidate.lower()
        if low in seen:
            stem = Path(name).stem
            suffix = Path(name).suffix
            n = 2
            while True:
                candidate = f"{stem} ({n}){suffix}"
                if candidate.lower() not in seen:
                    break
                n += 1
        seen.add(candidate.lower())
        out.append(candidate)
    return out


def _dos_time_date(mtime: float | None) -> tuple[int, int]:
    tm = time.localtime(mtime if mtime is not None else time.time())
    year = max(1980, min(2107, tm.tm_year))
    dos_time = (tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec // 2)
    dos_date = ((year - 1980) << 9) | (tm.tm_mon << 5) | tm.tm_mday
    return dos_time, dos_date


def stream_zip_entries(entries: list[ZipEntry]) -> Iterator[bytes]:
    """Yield valid ZIP (ZIP64-capable, STORE method) bytes incrementally."""
    offset = 0
    central_records: list[bytes] = []
    flags = _FLAG_DATA_DESC | _FLAG_UTF8

    for entry in entries:
        name_bytes = entry.arcname.encode("utf-8")
        dos_time, dos_date = _dos_time_date(entry.mtime)
        local_offset = offset

        # Local File Header (version needed 45 = ZIP64, CRC/sizes 0 because data descriptor follows)
        local_hdr = struct.pack(
            "<IHHHHHIIIHH",
            _LOCAL_HEADER_SIG,
            45,
            flags,
            _METHOD_STORE,
            dos_time,
            dos_date,
            0,
            0,
            0,
            len(name_bytes),
            0,
        ) + name_bytes
        yield local_hdr
        offset += len(local_hdr)

        crc = 0
        size = 0
        for chunk in entry.open_chunks():
            if not chunk:
                continue
            crc = zlib.crc32(chunk, crc)
            size += len(chunk)
            offset += len(chunk)
            yield chunk
        crc &= 0xFFFFFFFF

        use_zip64_size = size >= _ZIP64_LIMIT
        if use_zip64_size:
            dd = struct.pack("<IIQQ", _DATA_DESC_SIG, crc, size, size)
        else:
            dd = struct.pack("<IIII", _DATA_DESC_SIG, crc, size, size)
        yield dd
        offset += len(dd)

        use_zip64_off = local_offset >= _ZIP64_LIMIT
        extra = b""
        cd_size = size
        cd_off = local_offset
        if use_zip64_size or use_zip64_off:
            vals: list[int] = []
            if use_zip64_size:
                cd_size = _ZIP64_LIMIT
                vals.extend([size, size])
            if use_zip64_off:
                cd_off = _ZIP64_LIMIT
                vals.append(local_offset)
            extra_body = struct.pack("<" + "Q" * len(vals), *vals)
            extra = struct.pack("<HH", 0x0001, len(extra_body)) + extra_body

        cd_rec = (
            struct.pack(
                "<IHHHHHHIIIHHHHHII",
                _CENTRAL_DIR_SIG,
                45,
                45,
                flags,
                _METHOD_STORE,
                dos_time,
                dos_date,
                crc,
                cd_size,
                cd_size,
                len(name_bytes),
                len(extra),
                0,
                0,
                0,
                0,
                cd_off,
            )
            + name_bytes
            + extra
        )
        central_records.append(cd_rec)

    cd_offset = offset
    cd_size_total = 0
    for rec in central_records:
        yield rec
        cd_size_total += len(rec)
    offset += cd_size_total

    count = len(central_records)
    needs_zip64_eocd = (
        count >= 0xFFFF
        or cd_size_total >= _ZIP64_LIMIT
        or cd_offset >= _ZIP64_LIMIT
    )
    if needs_zip64_eocd:
        zip64_eocd_offset = offset
        zip64_eocd = struct.pack(
            "<IQHHIIQQQQ",
            _ZIP64_EOCD_SIG,
            44,
            45,
            45,
            0,
            0,
            count,
            count,
            cd_size_total,
            cd_offset,
        )
        zip64_loc = struct.pack(
            "<IIQI",
            _ZIP64_LOCATOR_SIG,
            0,
            zip64_eocd_offset,
            1,
        )
        yield zip64_eocd
        yield zip64_loc

    eocd = struct.pack(
        "<IHHHHIIH",
        _EOCD_SIG,
        0,
        0,
        min(count, 0xFFFF),
        min(count, 0xFFFF),
        min(cd_size_total, _ZIP64_LIMIT),
        min(cd_offset, _ZIP64_LIMIT),
        0,
    )
    yield eocd
