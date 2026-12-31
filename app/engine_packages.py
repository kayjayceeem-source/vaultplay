"""Packages installed by the single download-engine update button."""
from __future__ import annotations

import subprocess
from pathlib import Path

# Keep "yt-dlp[default]" as its own entry so existing updater checks still find it.
ENGINE_PACKAGES = ("yt-dlp[default]", "gallery-dl")


def install_args() -> list[str]:
    return ["install", "--upgrade", "--quiet", *ENGINE_PACKAGES]


def gallery_dl_version(python_path: Path) -> str | None:
    """Installed gallery-dl version, or None when it is not installed."""
    try:
        proc = subprocess.run(
            [str(python_path), "-m", "pip", "show", "gallery-dl"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        if line.startswith("Version:"):
            return line.split(":", 1)[1].strip() or None
    return None


def gallery_dl_ok(python_path: Path) -> bool:
    try:
        proc = subprocess.run(
            [str(python_path), "-m", "gallery_dl", "--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def restore_gallery_dl(runner, python_path: Path, previous: str | None) -> None:
    """Put gallery-dl back to the version from before this update."""
    if previous:
        runner(python_path, ["install", "--force-reinstall", "--quiet", f"gallery-dl=={previous}"])
    else:
        runner(python_path, ["uninstall", "-y", "gallery-dl"])
