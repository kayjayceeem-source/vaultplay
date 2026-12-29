"""v1.6.1 D1 & D2: Same-resolution video compression and bloated edit copy auto-detection."""
from __future__ import annotations

import logging
import math
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from .config import Settings
from .crypto import decrypt_all, encrypt_file
from .ingest import asset_path
from datetime import datetime, timezone
from .db import db_conn, db_write_conn

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
def _probe_video_dims(path: Path) -> tuple[int, int, float]:
    import json as _json
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=width,height:stream_side_data=rotation:stream_tags=rotate:format=duration",
            "-of", "json", str(path),
        ],
        capture_output=True, text=True, timeout=15, check=False,
    )
    try:
        data = _json.loads(res.stdout or "{}")
        st = (data.get("streams") or [{}])[0]
        dur = float((data.get("format") or {}).get("duration") or 0.0)
        w = int(st.get("width") or 0)
        h = int(st.get("height") or 0)
        # Return display dimensions (what the viewer sees), like ingest does, so rotated phone videos compare correctly.
        rot = _stream_rotation(st)
        if abs(rot) % 180 == 90:
            w, h = h, w
        return w, h, dur
    except Exception:
        return 0, 0, 0.0


def _stream_rotation(stream: dict[str, Any]) -> int:
    for sd in stream.get("side_data_list") or []:
        if isinstance(sd, dict) and "rotation" in sd:
            try:
                return int(round(float(sd["rotation"])))
            except (TypeError, ValueError):
                pass
    tags = stream.get("tags") or {}
    if isinstance(tags, dict) and "rotate" in tags:
        try:
            return int(round(float(tags["rotate"])))
        except (TypeError, ValueError):
            pass
    return 0


logger = logging.getLogger("vaultplay.compress")

MIN_SAVINGS_PCT = 15.0

_NVENC_CACHE: dict[str, bool] = {}


def _has_encoder(name: str) -> bool:
    if name in _NVENC_CACHE:
        return _NVENC_CACHE[name]
    try:
        res = subprocess.run(
            ["ffmpeg", "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=8, check=False,
        )
        ok = name in (res.stdout or "")
    except Exception:
        ok = False
    _NVENC_CACHE[name] = ok
    return ok


def _reference_bitrate_bps(width: int, height: int, codec: str) -> int:
    """Target well-compressed bitrate for a given resolution."""
    pixels = max(1, int(width) * int(height))
    # Reference: 1080p (2,073,600 px) -> ~3.5 Mbps H.264, ~2.3 Mbps HEVC
    scale = (pixels / (1920 * 1080)) ** 0.78
    base_h264 = max(450_000, min(14_000_000, int(3_500_000 * scale)))
    if codec == "hevc":
        return max(320_000, int(base_h264 * 0.68))
    return base_h264


def estimate_compression_row(row: dict[str, Any], codec: str = "h264") -> dict[str, Any]:
    """Estimate post-compression size and savings % for a single media row."""
    codec_norm = "hevc" if str(codec).lower() in ("hevc", "h265", "x265") else "h264"
    plain_size = int(row.get("plain_size") or 0)
    duration = float(row.get("duration_sec") or 0.0)
    width = int(row.get("width") or 0)
    height = int(row.get("height") or 0)
    mime = str(row.get("mime_type") or "")

    if not mime.startswith("video/") or plain_size <= 0 or duration <= 0.1 or width <= 0 or height <= 0:
        return {
            "media_id": row["id"],
            "title": row.get("title") or "",
            "codec": codec_norm,
            "current_bytes": plain_size,
            "estimated_bytes": plain_size,
            "savings_bytes": 0,
            "savings_pct": 0.0,
            "skip": True,
            "reason": "이미 충분히 압축됨",
        }

    src_bps = (plain_size * 8.0) / duration
    ref_v_bps = _reference_bitrate_bps(width, height, codec_norm)
    audio_bps = 128_000
    target_total_bps = min(src_bps, ref_v_bps + audio_bps)
    # Conservative compression factor if source is already close to reference bitrate
    est_bytes = int(min(plain_size, (target_total_bps * duration) / 8.0))
    savings_bytes = max(0, plain_size - est_bytes)
    savings_pct = round((savings_bytes / plain_size) * 100.0, 1) if plain_size > 0 else 0.0
    skip = savings_pct < MIN_SAVINGS_PCT
    return {
        "media_id": row["id"],
        "title": row.get("title") or "",
        "codec": codec_norm,
        "current_bytes": plain_size,
        "estimated_bytes": est_bytes,
        "savings_bytes": savings_bytes,
        "savings_pct": savings_pct,
        "skip": skip,
        "reason": "이미 충분히 압축됨" if skip else "",
    }


def _reencode_same_resolution(
    src_file: Path,
    out_file: Path,
    *,
    width: int,
    height: int,
    codec: str,
    target_video_bps: int,
) -> tuple[bool, str]:
    """Re-encode video at the exact same resolution, preferring NVENC with libx264/libx265 fallback."""
    codec_norm = "hevc" if codec == "hevc" else "h264"
    nvenc_name = "hevc_nvenc" if codec_norm == "hevc" else "h264_nvenc"
    sw_name = "libx265" if codec_norm == "hevc" else "libx264"
    maxrate_k = max(250, int(target_video_bps / 1000))
    bufsize_k = max(500, maxrate_k * 2)

    candidates: list[list[str]] = []
    if _has_encoder(nvenc_name):
        candidates.append([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src_file),
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", nvenc_name, "-rc", "vbr", "-cq", "24" if codec_norm == "h264" else "27",
            "-b:v", f"{maxrate_k}k", "-maxrate", f"{int(maxrate_k * 1.25)}k", "-bufsize", f"{bufsize_k}k",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_file),
        ])
    sw_crf = "28" if codec_norm == "hevc" else "23"
    candidates.append([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(src_file),
        "-map", "0:v:0", "-map", "0:a?",
        "-c:v", sw_name, "-preset", "medium" if codec_norm == "h264" else "fast",
        "-crf", sw_crf,
        "-maxrate", f"{int(maxrate_k * 1.25)}k", "-bufsize", f"{bufsize_k}k",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(out_file),
    ])

    last_err = ""
    for cmd in candidates:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
        if res.returncode == 0 and out_file.exists() and out_file.stat().st_size > 0:
            return True, cmd[cmd.index("-c:v") + 1]
        last_err = (res.stderr or "")[-400:]
    return False, last_err


def compress_media_item(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    *,
    codec: str = "h264",
    save_mode: str = "copy",
    verify_parity: bool = False,
) -> dict[str, Any]:
    """Compress a single video item at the same resolution.

    - Skips if estimated or actual savings < 15% ("이미 충분히 압축됨").
    - save_mode='copy' creates a new media item (default); 'overwrite' replaces the item's asset.
    - verify_parity=True requires exact resolution & orientation and duration within 3% before replacing.
    """
    codec_norm = "hevc" if str(codec).lower() in ("hevc", "h265", "x265") else "h264"
    mode_norm = "overwrite" if save_mode == "overwrite" else "copy"

    with db_conn(settings.db_path) as conn:
        row_obj = conn.execute(
            "SELECT * FROM media_items WHERE id = ? AND owner_id = ? AND deleted_at IS NULL",
            (media_id, owner_id),
        ).fetchone()
    if row_obj is None:
        return {"ok": False, "media_id": media_id, "error": "미디어를 찾을 수 없습니다."}
    row = dict(row_obj)
    est = estimate_compression_row(row, codec=codec_norm)
    if est["skip"] and not verify_parity:
        return {
            "ok": True,
            "skipped": True,
            "media_id": media_id,
            "reason": "이미 충분히 압축됨",
            "estimate": est,
        }

    src_size = int(row["plain_size"] or 0)
    src_w = int(row["width"] or 0)
    src_h = int(row["height"] or 0)
    src_dur = float(row["duration_sec"] or 0.0)
    target_v_bps = _reference_bitrate_bps(src_w, src_h, codec_norm)

    with tempfile.TemporaryDirectory(prefix="kp_comp_") as td:
        td_path = Path(td)
        src_tmp = td_path / "src.mp4"
        out_tmp = td_path / "out.mp4"
        src_enc = asset_path(settings.vault_dir, row["video_asset_id"])
        src_tmp.write_bytes(decrypt_all(src_enc, master_key, owner_id, row["video_asset_id"]))

        ok, used_enc = _reencode_same_resolution(
            src_tmp, out_tmp,
            width=src_w, height=src_h, codec=codec_norm, target_video_bps=target_v_bps,
        )
        if not ok:
            return {"ok": False, "media_id": media_id, "error": f"인코딩 실패: {used_enc}"}

        out_size = out_tmp.stat().st_size
        actual_savings_pct = round(((src_size - out_size) / src_size) * 100.0, 1) if src_size > 0 else 0.0
        if actual_savings_pct < MIN_SAVINGS_PCT:
            return {
                "ok": True,
                "skipped": True,
                "media_id": media_id,
                "reason": "이미 충분히 압축됨",
                "before_bytes": src_size,
                "after_bytes": out_size,
                "savings_pct": actual_savings_pct,
            }

        pw, ph, pdur = _probe_video_dims(out_tmp)
        out_w = int(pw or src_w)
        out_h = int(ph or src_h)
        out_dur = float(pdur or src_dur)
        if verify_parity:
            if out_w != src_w or out_h != src_h:
                return {
                    "ok": False,
                    "media_id": media_id,
                    "error": f"해상도 불일치 ({src_w}x{src_h} -> {out_w}x{out_h})",
                }
            if (out_w > out_h) != (src_w > src_h) or (out_w == out_h) != (src_w == src_h):
                return {
                    "ok": False,
                    "media_id": media_id,
                    "error": f"방향 불일치 ({src_w}x{src_h} -> {out_w}x{out_h})",
                }
            if abs(out_dur - src_dur) > max(0.5, src_dur * 0.03):
                return {
                    "ok": False,
                    "media_id": media_id,
                    "error": f"길이 불일치 ({src_dur:.2f}s -> {out_dur:.2f}s)",
                }

        new_asset_id = uuid.uuid4().hex
        new_enc = asset_path(settings.vault_dir, new_asset_id)
        encrypt_file(out_tmp, new_enc, master_key, owner_id, new_asset_id)
        now = utc_now_iso()
        out_codec = "hevc" if codec_norm == "hevc" else "h264"

        if mode_norm == "overwrite":
            old_asset_id = str(row["video_asset_id"])
            with db_write_conn(settings.db_path) as conn:
                conn.execute(
                    "UPDATE media_items SET video_asset_id = ?, plain_size = ?, codec = ?, "
                    "mime_type = 'video/mp4', width = ?, height = ?, duration_sec = ?, edited_at = ? "
                    "WHERE id = ? AND owner_id = ?",
                    (new_asset_id, out_size, out_codec, out_w, out_h, out_dur, now, media_id, owner_id),
                )
            try:
                asset_path(settings.vault_dir, old_asset_id).unlink(missing_ok=True)
            except Exception:
                pass
            result_id = media_id
        else:
            result_id = uuid.uuid4().hex
            base_title = str(row["title"] or "영상").strip()
            new_title = base_title if base_title.endswith("(압축)") else f"{base_title} (압축)"
            new_src_name = f"{Path(str(row.get('source_name') or 'video')).stem}_compressed.mp4"
            with db_write_conn(settings.db_path) as conn:
                conn.execute(
                    "INSERT INTO media_items "
                    "(id, owner_id, title, channel, description, duration_sec, width, height, "
                    " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                    " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
                    " deleted_at, favorite, created_at, ingested_at, preview_summary) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'video/mp4', ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 0, ?, ?, 0)",
                    (
                        result_id, owner_id, new_title[:240], str(row.get("channel") or ""),
                        str(row.get("description") or ""), out_dur, out_w, out_h,
                        float(row.get("fps") or 0.0), out_codec, out_size,
                        new_asset_id, str(row.get("thumb_asset_id") or ""),
                        str(row.get("preview_asset_id") or ""), new_src_name,
                        media_id, now, now, now,
                    ),
                )

    return {
        "ok": True,
        "skipped": False,
        "media_id": media_id,
        "result_media_id": result_id,
        "save_mode": mode_norm,
        "codec": out_codec,
        "encoder": used_enc,
        "before_bytes": src_size,
        "after_bytes": out_size,
        "savings_bytes": max(0, src_size - out_size),
        "savings_pct": actual_savings_pct,
        "width": out_w,
        "height": out_h,
        "duration_sec": out_dur,
    }


def _fmt_gb(num_bytes: int) -> str:
    gb = num_bytes / (1024 ** 3)
    if gb >= 0.1:
        return f"{gb:.2f} GB"
    mb = num_bytes / (1024 ** 2)
    return f"{mb:.1f} MB"


def scan_bloated_edits(db_path: Path, owner_id: int) -> dict[str, Any]:
    """D2: Detect quick-edit copies bloated relative to parent_size * pixel_ratio."""
    with db_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT c.id, c.title, c.plain_size, c.width, c.height, c.duration_sec, c.mime_type, "
            "       c.parent_media_id, p.plain_size AS parent_size, p.width AS parent_w, "
            "       p.height AS parent_h, p.duration_sec AS parent_dur "
            "FROM media_items c "
            "JOIN media_items p ON p.id = c.parent_media_id AND p.owner_id = c.owner_id "
            "WHERE c.owner_id = ? AND c.deleted_at IS NULL AND p.deleted_at IS NULL "
            "  AND c.mime_type LIKE 'video/%' AND p.plain_size > 0",
            (owner_id,),
        ).fetchall()

    bloated: list[dict[str, Any]] = []
    total_savings = 0
    for r in rows:
        c_size = int(r["plain_size"] or 0)
        p_size = int(r["parent_size"] or 0)
        c_px = max(1, int(r["width"] or 1) * int(r["height"] or 1))
        p_px = max(1, int(r["parent_w"] or 1) * int(r["parent_h"] or 1))
        c_dur = max(0.1, float(r["duration_sec"] or 1.0))
        p_dur = max(0.1, float(r["parent_dur"] or c_dur))
        px_ratio = min(2.0, c_px / p_px)
        dur_ratio = min(1.5, c_dur / p_dur)
        expected_max = int(p_size * px_ratio * dur_ratio * 1.4)
        if c_size > expected_max and c_size > 100_000:
            est = estimate_compression_row(dict(r), codec="h264")
            est_save = max(est["savings_bytes"], max(0, c_size - int(p_size * px_ratio * dur_ratio)))
            total_savings += est_save
            bloated.append({
                "id": r["id"],
                "title": r["title"],
                "parent_media_id": r["parent_media_id"],
                "current_bytes": c_size,
                "parent_bytes": p_size,
                "expected_max_bytes": expected_max,
                "estimated_savings_bytes": est_save,
            })

    count = len(bloated)
    summary = f"편집본 {count}개, 약 {_fmt_gb(total_savings)} 절약" if count > 0 else "부푼 편집본 없음"
    return {
        "count": count,
        "total_savings_bytes": total_savings,
        "summary": summary,
        "items": bloated,
    }
