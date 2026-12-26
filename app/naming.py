"""Cross-OS safe display naming and export filename sanitization for KeepPlay.

Enforces a 255-character ceiling and rejects characters or device names that
break Windows, macOS, or Linux filesystems or spoof visual directionality.
"""

from __future__ import annotations

import re
from urllib.parse import quote

MAX_NAME_LEN = 255

# Characters forbidden across Windows / macOS / Linux filesystems.
FORBIDDEN_OS_CHARS = frozenset('/\\:*?"<>|')

# BiDi override / isolate / directional marks and zero-width characters.
_BIDI_AND_ZW_CHARS = frozenset(
    {
        "\u200b", "\u200c", "\u200d", "\ufeff",
        "\u200e", "\u200f",
        "\u202a", "\u202b", "\u202c", "\u202d", "\u202e",
        "\u2066", "\u2067", "\u2068", "\u2069",
    }
)

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

_WHITESPACE_RUN_RE = re.compile(r"\s+")


def _is_forbidden_char(ch: str) -> bool:
    code = ord(ch)
    if code <= 0x1F or code == 0x7F:
        return True
    if ch in FORBIDDEN_OS_CHARS or ch in _BIDI_AND_ZW_CHARS:
        return True
    return False


def is_windows_reserved_name(name: str) -> bool:
    """Return True if the bare name or segment before the first dot is a Windows device name."""
    stem = name.split(".", 1)[0].strip().upper()
    return stem in WINDOWS_RESERVED_NAMES


def validate_display_name(name: str, *, field_label: str = "이름") -> str:
    """Validate a user-supplied display name (media title, collection, filename prefix).

    Raises ValueError with a clear Korean message on any cross-OS violation.
    """
    if not isinstance(name, str):
        raise ValueError(f"{field_label}은(는) 문자열이어야 합니다.")
    if not name or not name.strip():
        raise ValueError(f"{field_label}을(를) 입력해 주세요.")
    if name.endswith(" ") or name.endswith("."):
        raise ValueError(f"{field_label} 끝에는 공백이나 마침표(.)를 사용할 수 없습니다.")

    cleaned = name.lstrip()
    if not cleaned:
        raise ValueError(f"{field_label}을(를) 입력해 주세요.")
    if len(cleaned) > MAX_NAME_LEN:
        raise ValueError(f"{field_label}은(는) 최대 {MAX_NAME_LEN}자까지 입력할 수 있습니다.")

    for ch in cleaned:
        if _is_forbidden_char(ch):
            raise ValueError(
                f'{field_label}에 운영체제에서 금지된 문자(/ \\ : * ? " < > | 또는 제어·숨김 문자)가 포함되어 있습니다.'
            )

    if is_windows_reserved_name(cleaned):
        raise ValueError(f"{field_label}에 Windows 예약 이름({cleaned.split('.', 1)[0].upper()})은 사용할 수 없습니다.")

    return cleaned


def sanitize_export_filename(name: str, ext: str = "") -> str:
    """Return a cross-OS safe filename (<= 255 chars) for downloads and ZIP entries."""
    ext_clean = ""
    if ext:
        raw_ext = ext if ext.startswith(".") else f".{ext}"
        ext_clean = "".join(ch for ch in raw_ext if not _is_forbidden_char(ch)).rstrip(". ")
        if ext_clean == ".":
            ext_clean = ""

    raw = (name or "").strip()
    out_chars = ["_" if _is_forbidden_char(ch) else ch for ch in raw]
    stem = _WHITESPACE_RUN_RE.sub(" ", "".join(out_chars)).strip().rstrip(". ")
    if not stem:
        stem = "file"
    if is_windows_reserved_name(stem):
        stem = f"_{stem}"

    # Enforce both <= MAX_NAME_LEN chars and <= MAX_NAME_LEN UTF-8 bytes
    # (Linux ext4/XFS and macOS APFS limit filenames to 255 UTF-8 bytes).
    ext_bytes = len(ext_clean.encode("utf-8"))
    max_stem_bytes = max(1, MAX_NAME_LEN - ext_bytes)
    max_stem_chars = max(1, MAX_NAME_LEN - len(ext_clean))
    if len(stem) > max_stem_chars or len(stem.encode("utf-8")) > max_stem_bytes:
        kept: list[str] = []
        used_bytes = 0
        for ch in stem:
            if len(kept) >= max_stem_chars:
                break
            ch_b = len(ch.encode("utf-8"))
            if used_bytes + ch_b > max_stem_bytes:
                break
            kept.append(ch)
            used_bytes += ch_b
        stem = "".join(kept).rstrip(". ") or "file"

    return f"{stem}{ext_clean}"


def build_content_disposition(filename: str) -> str:
    """Build an RFC 5987 Content-Disposition header with ASCII fallback and UTF-8 filename*."""
    safe = sanitize_export_filename(filename)
    ascii_fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in safe)
    if not ascii_fallback.strip("_"):
        ascii_fallback = "download"
    encoded = quote(safe, safe="")
    return f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'
