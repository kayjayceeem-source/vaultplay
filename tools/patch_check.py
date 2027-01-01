#!/usr/bin/env python3
"""Fast targeted test runner mapped to changed modules (log-freely style).

Usage:
    python tools/patch_check.py                  # auto-detect git diff files
    python tools/patch_check.py app/routes_media.py app/stores/media_store.py
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

MODULE_TEST_MAP: list[tuple[str, list[str]]] = [
    ("app/registries/", ["tests/test_feature_template.py", "tests/test_layer_boundaries.py"]),
    ("app/stores/", ["tests/test_feature_template.py", "tests/test_api_range.py"]),
    ("app/worker/", ["tests/test_feature_template.py", "tests/test_layer_boundaries.py"]),
    ("app/hardware.py", ["tests/test_feature_template.py"]),
    ("app/ram_cache.py", ["tests/test_feature_template.py"]),
    ("app/hooks.py", ["tests/test_layer_boundaries.py"]),
    ("app/db.py", ["tests/test_feature_template.py", "tests/test_auth.py", "tests/test_api_range.py"]),
    ("app/auth.py", ["tests/test_auth.py"]),
    ("app/crypto.py", ["tests/test_crypto.py"]),
    ("app/ffmpeg_bin.py", ["tests/test_ffmpeg_bin.py"]),
    ("app/ingest", ["tests/test_ingest.py"]),
    ("app/proxy.py", ["tests/test_idle.py"]),
    ("app/downloader", ["tests/test_download_retry_feedback.py"]),
    ("app/routes_media", ["tests/test_api_range.py"]),
    ("app/routes_people", ["tests/test_people_merge_aspect.py"]),
    ("app/studio", ["tests/test_studio_scrub_bounds.py"]),
    ("app/main.py", ["tests/test_layer_boundaries.py", "tests/test_auth.py"]),
]


def changed_files_from_git() -> list[str]:
    r = subprocess.run(
        ["git", "-C", str(ROOT), "diff", "--name-only", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    return [line.strip() for line in r.stdout.splitlines() if line.strip()]


def resolve_tests(files: list[str]) -> list[str]:
    selected: list[str] = ["tests/test_ratchets.py", "tests/test_layer_boundaries.py"]
    for f in files:
        for prefix, tests in MODULE_TEST_MAP:
            if f.startswith(prefix):
                for t in tests:
                    if t not in selected and (ROOT / t).exists():
                        selected.append(t)
    return selected


def main(argv: list[str]) -> int:
    files = argv[1:] if len(argv) > 1 else changed_files_from_git()
    tests = resolve_tests(files)
    t0 = time.perf_counter()
    print(f"[patch_check] files={files or ['(none)']} -> running {len(tests)} test files: {tests}")
    r = subprocess.run([sys.executable, "-m", "pytest", *tests, "-q"], cwd=str(ROOT))
    dt = time.perf_counter() - t0
    print(f"[patch_check] exit={r.returncode} elapsed={dt:.2f}s")
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
