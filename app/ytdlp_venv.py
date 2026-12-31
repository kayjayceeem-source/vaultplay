"""Create and relocate dedicated yt-dlp virtual environments.

A system service with ProtectHome=true or PrivateTmp=true cannot run an
interpreter stored under a user's home or a temporary directory.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

SYSTEM_PYTHON = "/usr/bin/python3"
_PROTECTED_ROOTS = (
    "/home", "/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp",
    "/root", "/run/user", "/Users",
)


class UnsafeInterpreterError(RuntimeError):
    """No interpreter that a system service can reliably execute is available."""


def _under(path: Path, root: str) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def is_unsafe_interpreter(path: str | Path) -> bool:
    """Check both the given path and its symlink target."""
    raw = Path(path)
    variants = [Path(os.path.abspath(raw))]
    try:
        variants.append(raw.resolve())
    except (OSError, RuntimeError):
        # An unreadable or looping interpreter cannot be trusted.
        return True
    roots = list(_PROTECTED_ROOTS)
    home = os.environ.get("HOME")
    if home and home != "/" and os.name != "nt":
        roots.append(home)
    return any(_under(p, root) for p in variants for root in roots)


def _usable(path: str | Path | None) -> bool:
    if not path:
        return False
    p = Path(path)
    return (
        p.is_absolute()
        and not is_unsafe_interpreter(p)
        and p.is_file()
        and os.access(p, os.X_OK)
    )


def select_base_python(requested: str | Path | None = None) -> str:
    """Prefer the system Python; otherwise use a safe base interpreter."""
    if requested is not None:
        if _usable(requested):
            return str(requested)
        raise UnsafeInterpreterError(
            "시스템 Python이 아니어서 yt-dlp 가상환경을 만들 수 없습니다."
        )

    base = getattr(sys, "base_executable", None) or getattr(sys, "_base_executable", None)
    candidates = [SYSTEM_PYTHON, base]
    for candidate in candidates:
        if _usable(candidate):
            return str(candidate)
    raise UnsafeInterpreterError(
        "시스템 Python을 찾을 수 없어 yt-dlp 업데이트를 중단했습니다."
    )


def check_existing_venv(python_path: Path) -> None:
    """Refuse in-place changes to a venv that depends on a home or temp Python.

    Only the base interpreter matters: an isolated venv itself may live in /tmp.
    """
    dependencies: list[str] = []
    cfg = python_path.parent.parent / "pyvenv.cfg"
    try:
        lines = cfg.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() in ("home", "executable") and value.strip():
            dependencies.append(value.strip())

    current = python_path
    for _ in range(40):
        if not current.is_symlink():
            break
        target = Path(os.readlink(current))
        current = target if target.is_absolute() else current.parent / target
        dependencies.append(str(current))

    if any(is_unsafe_interpreter(p) for p in dependencies):
        raise UnsafeInterpreterError(
            "기존 yt-dlp 가상환경이 홈 또는 임시 폴더의 Python을 사용합니다."
        )


def relocate_venv(staging_dir: Path, final_dir: Path) -> None:
    """Rewrite staging paths before moving the venv to its final directory.

    Python venvs store absolute paths in entry-point scripts and activation
    files (https://docs.python.org/3/library/venv.html#creating-virtual-environments).
    """
    pairs: dict[str, str] = {}
    for old, new in (
        (staging_dir.absolute(), final_dir.absolute()),
        (staging_dir.resolve(), final_dir.resolve()),
        (staging_dir, final_dir),
    ):
        pairs[str(old)] = str(new)
    replacements = sorted(
        ((old.encode(), new.encode()) for old, new in pairs.items() if old != new),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
    if not replacements:
        return

    def replaced(data: bytes) -> bytes:
        # Replace all variants in one pass so a replacement is never replaced again.
        mapping = dict(replacements)
        pattern = b"|".join(re.escape(old) for old, _ in replacements)
        return re.sub(pattern, lambda m: mapping[m.group(0)], data)

    files: list[Path] = [staging_dir / "pyvenv.cfg"]
    bin_dir = staging_dir / "bin"
    if bin_dir.is_dir():
        files.extend(p for p in bin_dir.iterdir() if p.is_file() and not p.is_symlink())

    for current, dirs, names in os.walk(staging_dir, followlinks=False):
        here = Path(current)
        for name in [*dirs, *names]:
            p = here / name
            if p.is_symlink():
                target = os.readlink(p)
                changed = replaced(os.fsencode(target))
                if changed != os.fsencode(target):
                    p.unlink()
                    p.symlink_to(os.fsdecode(changed))
        if here.name.endswith((".dist-info", ".egg-info")):
            for name in names:
                if name in ("RECORD", "direct_url.json"):
                    p = here / name
                    if p.is_file() and not p.is_symlink():
                        files.append(p)

    for p in files:
        if not p.is_file() or p.is_symlink():
            continue
        data = p.read_bytes()
        if bytes([0]) in data:
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        changed = replaced(data)
        # Activation prompts store only the directory name, not the full path.
        if p.parent == bin_dir and p.name.startswith("activate"):
            old_name = staging_dir.name.encode()
            new_name = final_dir.name.encode()
            changed = b"".join(
                line.replace(old_name, new_name)
                if b"VIRTUAL_ENV_PROMPT" in line or b"PS1=" in line
                or b"set prompt" in line or b"printf" in line or b"__VIRTUAL_PROMPT" in line
                else line
                for line in changed.splitlines(keepends=True)
            )
        if changed != data:
            p.write_bytes(changed)
