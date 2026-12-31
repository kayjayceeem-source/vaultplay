"""Create and relocate dedicated yt-dlp virtual environments.

A system service with ProtectHome=true or PrivateTmp=true cannot run an
interpreter stored under a user's home or a temporary directory.
"""
from __future__ import annotations

import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SYSTEM_PYTHON = "/usr/bin/python3"
# Only operating-system interpreters are readable by the hardened system service.
_SYSTEM_PYTHON_DIRS = (Path("/usr/bin"), Path("/usr/local/bin"))


class UnsafeInterpreterError(RuntimeError):
    """No interpreter that a system service can reliably execute is available."""


def _is_system_python_location(path: Path) -> bool:
    return path.parent in _SYSTEM_PYTHON_DIRS


def is_unsafe_interpreter(path: str | Path) -> bool:
    """Allow only system Python locations, checking the given path and its target."""
    raw = Path(path)
    if not raw.is_absolute():
        return True
    try:
        variants = [Path(os.path.abspath(raw)), raw.resolve()]
    except (OSError, RuntimeError):
        # An unreadable or looping interpreter cannot be trusted.
        return True
    return not all(_is_system_python_location(p) for p in variants)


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
            "시스템 Python이 아니어서 다운로드 엔진 환경을 만들 수 없습니다."
        )

    base = getattr(sys, "base_executable", None) or getattr(sys, "_base_executable", None)
    candidates = [SYSTEM_PYTHON, base]
    for candidate in candidates:
        if _usable(candidate):
            return str(candidate)
    raise UnsafeInterpreterError(
        "시스템 Python을 찾을 수 없어 다운로드 엔진 업데이트를 중단했습니다."
    )


# Production installation protected from updates by test and benchmark instances.
# An instance is production only when BOTH its running code and its database match.
# This requires no extra production setting: inherited or missing VAULTPLAY_INSTANCE
# cannot turn a test copy into production. Other deployments may register an additional
# pair with VAULTPLAY_PRODUCTION_DIR and VAULTPLAY_PRODUCTION_DB.
APP_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PRODUCTION_DIR = Path("/opt/vaultplay")
DEFAULT_PRODUCTION_DB = Path("/mnt/vault-nvme/vaultplay/db/vaultplay.db")


class ProtectedVenvError(RuntimeError):
    """A non-production instance attempted to change the production downloader."""


def _trace_symlinks(path: Path) -> list[Path]:
    """Return every path visited while resolving symlinks, including intermediate links.

    A venv's python normally links to /usr/bin/python3, so checking only the final
    target would miss a link chain that passes through the production venv.
    """
    p = Path(path)
    if not p.is_absolute():
        p = Path.cwd() / p
    pending = list(reversed(p.parts[1:]))
    current = Path(p.anchor)
    visited = [current]
    links = 0
    while pending:
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            current = current.parent
            continue
        candidate = current / part
        visited.append(candidate)
        if candidate.is_symlink():
            links += 1
            if links > 40:
                raise ProtectedVenvError(f"다운로드 엔진 경로의 심볼릭 링크가 너무 많거나 순환합니다: {path}")
            target = Path(os.readlink(candidate))
            if target.is_absolute():
                current = Path(target.anchor)
                target_parts = target.parts[1:]
            else:
                target_parts = target.parts
            pending.extend(reversed(target_parts))
        else:
            current = candidate
    return visited


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def ensure_update_allowed(settings: Any, python_path: Path) -> None:
    """Refuse updates to a production yt-dlp venv from any non-production instance.

    Does not open or modify the production files.
    """
    protected: list[tuple[Path, Path | None]] = [(DEFAULT_PRODUCTION_DIR, DEFAULT_PRODUCTION_DB)]
    custom = os.environ.get("VAULTPLAY_PRODUCTION_DIR", "").strip()
    if custom:
        db = os.environ.get("VAULTPLAY_PRODUCTION_DB", "").strip()
        protected.append((Path(os.path.abspath(custom)), Path(db) if db else None))

    try:
        traces = [
            _trace_symlinks(Path(python_path).parent.parent),
            _trace_symlinks(Path(python_path)),
        ]
    except (OSError, RuntimeError) as exc:
        raise ProtectedVenvError(f"다운로드 엔진 경로를 확인할 수 없어 업데이트를 중단했습니다: {python_path}") from exc

    app_root = Path(os.path.realpath(APP_ROOT))
    db_path = Path(os.path.realpath(settings.db_path))
    for install, production_db in protected:
        roots = {Path(os.path.abspath(install)), _resolve_root(install)}
        if not any(_within(p, root) for trace in traces for p in trace for root in roots):
            continue
        is_production = (
            production_db is not None
            and app_root in roots
            and db_path == _resolve_root(production_db)
        )
        if not is_production:
            raise ProtectedVenvError(
                f"운영 인스턴스가 아니므로 운영 다운로드 엔진 환경을 만들거나 업데이트할 수 없습니다: "
                f"{python_path} (보호된 설치 폴더: {install}). "
                "VAULTPLAY_YTDLP_PYTHON을 이 인스턴스 전용 경로로 지정하세요."
            )


def _resolve_root(path: Path) -> Path:
    try:
        return Path(os.path.realpath(path))
    except (OSError, RuntimeError) as exc:
        raise ProtectedVenvError(f"운영 경로를 확인할 수 없습니다: {path}") from exc


class UpdateInProgressError(RuntimeError):
    """Another process is updating an environment in the same installation."""


@contextmanager
def venv_update_lock(python_path: Path):
    """Serialize yt-dlp updates across processes.

    Lock the parent directory of the canonical venv. The lock survives replacing
    the venv during a staged update, needs no writable lock file, and is released
    by the OS if the process exits. Fcntl locks apply to Linux and macOS.
    """
    python_path = Path(python_path)
    venv = python_path.parent.parent if python_path.parent.name == "bin" else python_path.parent
    directory = Path(os.path.realpath(venv)).parent
    while not directory.exists() and directory != directory.parent:
        directory = directory.parent

    try:
        import fcntl
    except ImportError:
        # Windows: use a byte-range lock on a sidecar file.
        import msvcrt
        lock_path = Path(os.path.realpath(venv)).parent / (Path(os.path.realpath(venv)).name + ".update.lock")
        with open(lock_path, "a+b") as handle:
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise UpdateInProgressError("이미 다운로드 엔진 업데이트가 진행 중입니다.") from exc
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return

    fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateInProgressError("이미 다운로드 엔진 업데이트가 진행 중입니다.") from exc
        yield
    finally:
        os.close(fd)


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
        if sep and key.strip() == "home" and value.strip():
            # pyvenv.cfg records the directory containing the base interpreter.
            dependencies.append(str(Path(value.strip()) / "python3"))
        elif sep and key.strip() == "executable" and value.strip():
            dependencies.append(value.strip())

    current = python_path
    venv_bin = python_path.parent
    inside_venv = True
    incomplete = False
    for _ in range(40):
        if not current.is_symlink():
            break
        target = Path(os.readlink(current))
        current = target if target.is_absolute() else current.parent / target

        # Python's default venv layout is bin/python -> bin/python3 -> /usr/bin/python3.
        # Follow only aliases within this same venv; the remaining chain and its
        # final target must still satisfy the system Python allow-list.
        same_bin = current.parent == venv_bin or (
            target.is_absolute()
            and current.parent == Path(os.path.realpath(venv_bin))
        )
        if (
            inside_venv
            and same_bin
            and current.is_absolute()
            and ".." not in current.parts
            and current.is_symlink()
        ):
            continue
        inside_venv = False
        dependencies.append(str(current))
    else:
        incomplete = current.is_symlink()

    if incomplete or any(is_unsafe_interpreter(p) for p in dependencies):
        raise UnsafeInterpreterError(
            "기존 다운로드 엔진 환경이 홈 또는 임시 폴더의 Python을 사용합니다."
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
        if b"\x00" in data:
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
