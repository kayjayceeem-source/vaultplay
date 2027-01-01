"""Registry for download options and engine CLI flag hooks.

To add a new download option, call `register_download_option(...)`.
Normalization and engine argument generation run through this registry.
"""
from __future__ import annotations

import re

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class DownloadOptionSpec:
    name: str
    default: Any
    normalize: Callable[[Any], Any]
    to_argv: Callable[[Any], list[str]] | None = None
    description: str = ""


_OPTIONS: dict[str, DownloadOptionSpec] = {}


def register_download_option(
    name: str,
    *,
    default: Any,
    normalize: Callable[[Any], Any],
    to_argv: Callable[[Any], list[str]] | None = None,
    description: str = "",
) -> DownloadOptionSpec:
    key = name.strip().lower()
    spec = DownloadOptionSpec(
        name=key,
        default=default,
        normalize=normalize,
        to_argv=to_argv,
        description=description,
    )
    _OPTIONS[key] = spec
    return spec


def list_download_options() -> list[DownloadOptionSpec]:
    return list(_OPTIONS.values())


def normalize_registered_options(raw: dict[str, Any] | None) -> dict[str, Any]:
    src = raw or {}
    out: dict[str, Any] = {}
    for key, spec in _OPTIONS.items():
        val = src.get(key, spec.default)
        out[key] = spec.normalize(val)
    return out


def apply_download_options_argv(options: dict[str, Any]) -> list[str]:
    argv: list[str] = []
    for key, spec in _OPTIONS.items():
        if spec.to_argv is not None and key in options:
            argv.extend(spec.to_argv(options[key]))
    return argv


# Built-in download options
register_download_option(
    "audio_only",
    default=False,
    normalize=bool,
    description="Extract audio only",
)
register_download_option(
    "subtitles",
    default=False,
    normalize=bool,
    to_argv=lambda v: ["--write-subs", "--sub-langs", "ko,en"] if v else [],
    description="Download Korean/English subtitles when available",
)
# Same rule as app/downloader_options.py --limit-rate: digits, optional decimal, optional K/M/G.
_RATE_LIMIT_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?[KMGkmg]?$")


def normalize_rate_limit(value: Any) -> str | None:
    """Return a safe yt-dlp --limit-rate value, or raise ValueError (L5: no argument injection)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _RATE_LIMIT_RE.fullmatch(text):
        raise ValueError(f"invalid rate_limit: {text!r} (expected e.g. 500K, 5M, 1.5G)")
    return text


register_download_option(
    "rate_limit",
    default=None,
    normalize=normalize_rate_limit,
    to_argv=lambda v: ["--limit-rate", str(v)] if v else [],
    description="Optional yt-dlp bandwidth cap (e.g. 5M)",
)
