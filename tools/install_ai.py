#!/usr/bin/env python3
"""Install and verify KeepPlay's optional AI features (face scan + Smart OCR).

Cross-platform (Linux / macOS / Windows). Uses the current Python interpreter.

    python tools/install_ai.py            # pip install requirements-ai.txt + download pinned models
    python tools/install_ai.py --check    # only verify packages and models (exit 1 if missing)
    python tools/install_ai.py --no-pip   # only download/verify models

Models are stored in <data dir>/models (VAULTPLAY_DATA_DIR, default ./data), matching
AiSearchEngine's models_dir (db_path.parent / "models"). Downloads are verified by SHA-256.
insightface is intentionally NOT required: it pulls heavy native builds on some platforms,
while YuNet + SFace run on onnxruntime/opencv wheels for all three desktop OSes.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import tempfile
import urllib.error
import subprocess
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urljoin, urlparse

ROOT = Path(__file__).resolve().parent.parent

MODELS = {
    "yunet.onnx": {
        "url": "https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
        "sha256": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    },
    "sface.onnx": {
        "url": "https://github.com/opencv/opencv_zoo/raw/main/models/face_recognition_sface/face_recognition_sface_2021dec.onnx",
        "sha256": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
    },
}

PACKAGES = {
    "onnxruntime": "onnxruntime",
    "cv2": "opencv-python-headless",
    "rapidocr_onnxruntime": "rapidocr-onnxruntime",
    "sklearn": "scikit-learn",
}



# Upper bound for one model download. YuNet is ~0.2 MB and SFace ~37 MB, so 64 MiB
# leaves headroom while stopping a runaway or hostile response before it fills the disk.
MAX_MODEL_BYTES = 64 * 1024 * 1024


class HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects only when the target is still https:// (blocks https -> http downgrades)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        target = urljoin(req.full_url, newurl)
        if urlparse(target).scheme.lower() != "https":
            raise urllib.error.URLError(f"refusing redirect to non-HTTPS URL: {target}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_model_url(url: str):
    """Open an https model URL with the HTTPS-only redirect policy."""
    if urlparse(url).scheme.lower() != "https":
        raise urllib.error.URLError(f"refusing non-HTTPS model URL: {url}")
    opener = urllib.request.build_opener(HttpsOnlyRedirectHandler())
    return opener.open(url, timeout=120)


def download_to_temp(url: str, target_dir: Path, name: str, max_bytes: int = MAX_MODEL_BYTES) -> Path:
    """Stream url into a fresh private temp file in target_dir and return its path.

    mkstemp creates the file with O_CREAT|O_EXCL under a random name, so a pre-planted
    symlink (the old fixed '<name>.download' path could be one) is never followed or
    overwritten. The temp file is removed if anything goes wrong.
    """
    fd, tmp_name = tempfile.mkstemp(dir=target_dir, prefix=f".{name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, open_model_url(url) as resp:
            declared = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
            if declared is not None and declared.isdigit() and int(declared) > max_bytes:
                raise ValueError(f"download is larger than the {max_bytes} byte limit")
            total = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"download exceeded the {max_bytes} byte limit")
                out.write(chunk)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def models_dir() -> Path:
    db_env = os.environ.get("VAULTPLAY_DB")
    if db_env:
        return Path(db_env).resolve().parent / "models"
    root = Path(os.environ.get("VAULTPLAY_DATA_DIR", str(ROOT / "data")))
    return root / "models"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def missing_packages() -> list[str]:
    return [pip_name for mod, pip_name in PACKAGES.items() if importlib.util.find_spec(mod) is None]


def install_packages() -> None:
    cmd = [sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements-ai.txt")]
    print("Installing optional AI packages...")
    subprocess.run(cmd, check=True)


def ensure_model(target_dir: Path, name: str, download: bool) -> bool:
    spec = MODELS[name]
    dest = target_dir / name
    if dest.is_file() and sha256_of(dest) == spec["sha256"]:
        print(f"OK model {name}")
        return True
    if not download:
        print(f"MISSING or invalid model {name}")
        return False
    target_dir.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {name}...")
    tmp: Path | None = None
    try:
        tmp = download_to_temp(spec["url"], target_dir, name, MAX_MODEL_BYTES)
        if sha256_of(tmp) != spec["sha256"]:
            print(f"SHA-256 mismatch for {name}; refusing to install")
            return False
        os.replace(tmp, dest)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        print(f"Could not download {name}: {reason}")
        return False
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    print(f"OK model {name}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="verify only, do not install or download")
    parser.add_argument("--no-pip", action="store_true", help="skip pip install")
    parser.add_argument("--models-dir", type=Path, default=None)
    args = parser.parse_args()

    if not args.check and not args.no_pip:
        install_packages()

    ok = True
    missing = missing_packages()
    if missing:
        ok = False
        print("Missing AI packages: " + ", ".join(missing))
    else:
        print("OK AI packages")

    target = args.models_dir or models_dir()
    for name in MODELS:
        if not ensure_model(target, name, download=not args.check):
            ok = False
    print("AI features ready" if ok else "AI features NOT ready")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
