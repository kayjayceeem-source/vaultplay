"""Safe EXIF & video metadata extraction for KeepPlay QuickLook Info Drawer & Search Filters.

Security notes:
- Strips control characters and caps string lengths on all untrusted EXIF tags.
- GPS coordinates are returned strictly as plain numbers/text — NEVER calls any external map API.
- Lazy backfill decrypts to a private 0700 temp file and always cleans up in finally.
"""

from __future__ import annotations
from .ffmpeg_bin import ffprobe_bin

import json
import math
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image

from .config import Settings, make_private_tempdir
from .crypto import decrypt_all, decrypt_range, read_header
from .db import db_conn

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_EXIF_DT_RE = re.compile(r"^(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2}):(\d{2})")


def _clean_str(val: Any, max_len: int = 120) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        try:
            text = val.decode("utf-8", errors="replace")
        except Exception:
            return ""
    else:
        text = str(val)
    text = _CTRL_RE.sub(" ", text).strip()
    return text[:max_len]


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        if isinstance(val, tuple) and len(val) == 2:
            num, den = float(val[0]), float(val[1])
            if den == 0:
                return None
            out = num / den
        else:
            out = float(val)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    if not math.isfinite(out):
        return None
    return out


def _parse_exif_datetime(raw: Any) -> str | None:
    s = _clean_str(raw, 40)
    if not s:
        return None
    m = _EXIF_DT_RE.match(s)
    if not m:
        return None
    y, mo, d, h, mi, sec = m.groups()
    if y == "0000" or mo == "00" or d == "00":
        return None
    return f"{y}-{mo}-{d}T{h}:{mi}:{sec}Z"


def _dms_to_decimal(dms: Any, ref: str) -> float | None:
    if not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    deg = _to_float(dms[0])
    mins = _to_float(dms[1])
    secs = _to_float(dms[2])
    if deg is None or mins is None or secs is None:
        return None
    dec = deg + mins / 60.0 + secs / 3600.0
    if ref.upper() in ("S", "W"):
        dec = -abs(dec)
    if not math.isfinite(dec) or abs(dec) > 180.0:
        return None
    return round(dec, 6)


def format_camera_model(make: str, model: str) -> str:
    make = _clean_str(make, 60)
    model = _clean_str(model, 80)
    if not make and not model:
        return ""
    if not make:
        return model
    if not model:
        return make
    if model.lower().startswith(make.lower()):
        return model
    return f"{make} {model}"[:100]


def extract_photo_exif(src_path: Path) -> dict[str, Any]:
    """Extract sanitized EXIF metadata from an image file without decoding full pixels."""
    out: dict[str, Any] = {}
    try:
        with Image.open(src_path) as im:
            exif = im.getexif()
            if not exif:
                return out
            tag_names = ExifTags.TAGS
            base: dict[str, Any] = {}
            for k, v in exif.items():
                base[tag_names.get(k, str(k))] = v

            sub_exif: dict[str, Any] = {}
            try:
                ifd_exif = exif.get_ifd(ExifTags.IFD.Exif)
                for k, v in ifd_exif.items():
                    sub_exif[tag_names.get(k, str(k))] = v
            except Exception:
                pass

            gps_info: dict[str, Any] = {}
            try:
                ifd_gps = exif.get_ifd(ExifTags.IFD.GPSInfo)
                gps_names = ExifTags.GPSTAGS
                for k, v in ifd_gps.items():
                    gps_info[gps_names.get(k, str(k))] = v
            except Exception:
                pass

            make = _clean_str(base.get("Make"), 60)
            model = _clean_str(base.get("Model"), 80)
            lens = _clean_str(sub_exif.get("LensModel") or base.get("LensModel"), 100)
            if make:
                out["camera_make"] = make
            if model:
                out["camera_model"] = model
            if lens:
                out["lens"] = lens

            fl = _to_float(sub_exif.get("FocalLength") or base.get("FocalLength"))
            if fl is not None and fl > 0:
                out["focal_length"] = f"{fl:.1f}mm".replace(".0mm", "mm")

            fnum = _to_float(sub_exif.get("FNumber") or base.get("FNumber"))
            if fnum is not None and fnum > 0:
                out["aperture"] = f"f/{fnum:.1f}".replace(".0", "")

            exp = _to_float(sub_exif.get("ExposureTime") or base.get("ExposureTime"))
            if exp is not None and exp > 0:
                if exp < 1.0:
                    denom = max(1, round(1.0 / exp))
                    out["shutter_speed"] = f"1/{denom}s"
                else:
                    s = f"{exp:.2f}".rstrip("0").rstrip(".")
                    out["shutter_speed"] = f"{s}s"

            iso_raw = (
                sub_exif.get("ISOSpeedRatings")
                or sub_exif.get("PhotographicSensitivity")
                or base.get("ISOSpeedRatings")
            )
            if isinstance(iso_raw, (tuple, list)) and iso_raw:
                iso_raw = iso_raw[0]
            iso_val = _to_float(iso_raw)
            if iso_val is not None and 1 <= iso_val <= 10_000_000:
                out["iso"] = int(round(iso_val))

            taken_at = (
                _parse_exif_datetime(sub_exif.get("DateTimeOriginal"))
                or _parse_exif_datetime(sub_exif.get("DateTimeDigitized"))
                or _parse_exif_datetime(base.get("DateTimeOriginal"))
                or _parse_exif_datetime(base.get("DateTimeDigitized"))
                or _parse_exif_datetime(base.get("DateTime"))
            )
            if taken_at:
                out["taken_at"] = taken_at

            lat = _dms_to_decimal(gps_info.get("GPSLatitude"), _clean_str(gps_info.get("GPSLatitudeRef"), 4))
            lon = _dms_to_decimal(gps_info.get("GPSLongitude"), _clean_str(gps_info.get("GPSLongitudeRef"), 4))
            if lat is not None and lon is not None and abs(lat) <= 90.0:
                out["gps_lat"] = lat
                out["gps_lon"] = lon
                out["gps_text"] = f"{lat:.5f}, {lon:.5f}"
    except Exception:
        return out
    return out


def extract_video_metadata(src_path: Path) -> dict[str, Any]:
    """Extract safe container/stream metadata from a video/audio file using ffprobe."""
    out: dict[str, Any] = {}
    try:
        proc = subprocess.run(
            [
                ffprobe_bin(),
                "-v", "error",
                "-print_format", "json",
                "-show_format",
                "-show_streams",
                str(src_path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return out
        payload = json.loads(proc.stdout or "{}")
    except Exception:
        return out

    fmt = payload.get("format") or {}
    br = _to_float(fmt.get("bit_rate"))
    if br is not None and br > 0:
        out["bitrate"] = int(round(br))

    tags = fmt.get("tags") or {}
    lower_tags = {str(k).lower(): v for k, v in tags.items()}
    ct = _clean_str(lower_tags.get("creation_time"), 40)
    if ct:
        parsed_dt = _parse_exif_datetime(ct)
        if parsed_dt:
            out["taken_at"] = parsed_dt

    make = _clean_str(lower_tags.get("com.apple.quicktime.make") or lower_tags.get("make"), 60)
    model = _clean_str(lower_tags.get("com.apple.quicktime.model") or lower_tags.get("model"), 80)
    if make:
        out["camera_make"] = make
    if model:
        out["camera_model"] = model

    for st in payload.get("streams") or []:
        if st.get("codec_type") == "audio":
            ac = _clean_str(st.get("codec_name"), 30)
            if ac:
                out["audio_codec"] = ac
                break
    return out


def parse_exif_json(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw))
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def ensure_media_exif(
    settings: Settings,
    master_key: bytes | None,
    row: Any,
) -> tuple[dict[str, Any], str | None, str]:
    """Return (exif_dict, taken_at, camera_model), lazily extracting & caching once if missing."""
    keys = set(row.keys()) if hasattr(row, "keys") else set()
    existing_raw = row["exif_json"] if "exif_json" in keys else ""
    existing_taken = row["taken_at"] if "taken_at" in keys else None
    existing_cam = row["camera_model"] if "camera_model" in keys else ""

    if existing_raw == '{"_probed":true}':
        return {}, existing_taken, str(existing_cam or "")
    if existing_raw and existing_raw not in ("", "{}"):
        parsed = parse_exif_json(existing_raw)
        parsed.pop("_probed", None)
        return parsed, existing_taken, str(existing_cam or "")

    if master_key is None:
        return {}, existing_taken, str(existing_cam or "")

    asset_id = str(row["video_asset_id"] or "")
    if not asset_id:
        return {}, existing_taken, str(existing_cam or "")
    # Encrypted originals live in the vault as <asset_id>.lfme2 (see ingest.asset_path).
    enc_path = settings.vault_dir / f"{asset_id}.lfme2"  # same layout as ingest.asset_path
    if not enc_path.is_file():
        return {}, existing_taken, str(existing_cam or "")

    mime = str(row["mime_type"] or "")
    is_photo = mime.startswith("image/")
    tmpdir = make_private_tempdir(settings, prefix="vp-exif-")
    try:
        ext = Path(str(row["source_name"] or "")).suffix[:10] or (".jpg" if is_photo else ".mp4")
        plain_path = tmpdir / f"src{ext}"
        owner_id = int(row["owner_id"])
        hdr = read_header(enc_path)
        if hdr.plain_size <= 50 * 1024 * 1024:
            plain_path.write_bytes(decrypt_all(enc_path, master_key, owner_id, asset_id))
        else:
            # Stream encrypted asset to private temp file in 4 MiB chunks
            with open(plain_path, "wb") as out_f:
                pos = 0
                step = 4 * 1024 * 1024
                while pos < hdr.plain_size:
                    end = min(hdr.plain_size - 1, pos + step - 1)
                    for chunk in decrypt_range(enc_path, pos, end, master_key, owner_id, asset_id):
                        out_f.write(chunk)
                    pos = end + 1
        extracted = extract_photo_exif(plain_path) if is_photo else extract_video_metadata(plain_path)
    except Exception:
        extracted = {}
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    taken_at = extracted.get("taken_at") or existing_taken
    cam = format_camera_model(extracted.get("camera_make", ""), extracted.get("camera_model", "")) or str(existing_cam or "")
    store_obj = dict(extracted) if extracted else {"_probed": True}
    store_json = json.dumps(store_obj, ensure_ascii=False, separators=(",", ":"))

    try:
        with db_conn(settings.db_path) as con:
            con.execute(
                "UPDATE media_items SET exif_json = ?, taken_at = COALESCE(taken_at, ?), camera_model = ? WHERE id = ?",
                (store_json, taken_at, cam, str(row["id"])),
            )
    except Exception:
        pass

    return extracted, taken_at, cam
