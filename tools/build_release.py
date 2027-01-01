#!/usr/bin/env python3
"""One-script reproducible local release packager (gitleaks + SHA256SUMS + .tgz).

Mock/local packaging only — does NOT deploy to any server.
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INCLUDE_TOP = ("app", "pyproject.toml", "requirements.txt", "VERSION", "README.md", "docs/MODULE_MAP.md")
EXCLUDE_NAMES = {"__pycache__", ".pytest_cache", ".env", ".git", ".venv"}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run_gitleaks(target: Path) -> None:
    gl = shutil.which("gitleaks") or ("/tmp/audit-tools/gitleaks" if Path("/tmp/audit-tools/gitleaks").exists() else None)
    if not gl:
        print("[build_release] gitleaks not installed; skipping scan")
        return
    r = subprocess.run(
        [gl, "detect", "--no-git", "--source", str(target), "--redact"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"gitleaks found potential secrets:\n{r.stdout}\n{r.stderr}")
    print("[build_release] gitleaks clean")


def build_package(out_dir: Path, version: str) -> Path:
    t0 = time.perf_counter()
    out_dir.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix="kp-pkg-stage-"))
    try:
        pkg_root = stage / f"keepplay-{version}"
        pkg_root.mkdir()
        for rel in INCLUDE_TOP:
            src = ROOT / rel
            if not src.exists():
                continue
            dst = pkg_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_dir():
                shutil.copytree(
                    src,
                    dst,
                    ignore=shutil.ignore_patterns(*EXCLUDE_NAMES, "*.pyc", "*.pyo", "*.db", "*.key"),
                )
            else:
                shutil.copy2(src, dst)

        run_gitleaks(pkg_root)

        # Write deterministic SHA256SUMS manifest
        manifest_lines = []
        for p in sorted(pkg_root.rglob("*")):
            if p.is_file():
                rel_s = p.relative_to(pkg_root).as_posix()
                manifest_lines.append(f"{sha256_file(p)}  {rel_s}")
        (pkg_root / "SHA256SUMS").write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")

        tgz = out_dir / f"keepplay-{version}.tgz"
        with tarfile.open(tgz, "w:gz") as tf:
            tf.add(pkg_root, arcname=pkg_root.name)
        tgz_sha = sha256_file(tgz)
        (out_dir / f"{tgz.name}.sha256").write_text(f"{tgz_sha}  {tgz.name}\n", encoding="utf-8")
        dt = time.perf_counter() - t0
        print(f"[build_release] built {tgz} ({len(manifest_lines)} files, sha256={tgz_sha[:12]}..., {dt:.2f}s)")
        return tgz
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="/tmp/keepplay-pkg")
    ap.add_argument("--version", default="v1.8.0-rc")
    args = ap.parse_args()
    build_package(Path(args.out), args.version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
