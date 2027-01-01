"""v1.6.1 D1 & D2: Same-resolution video compression and bloated edit copy auto-detection."""
from __future__ import annotations
from .ingest import generate_thumb_and_preview
from .preview_hd import preview_cache_paths
from .media_timeline_cache import invalidate_media_timeline_cache
from .proxy import proxy_asset_id
from .ffmpeg_bin import ffmpeg_bin, ffprobe_bin, nvenc_gpu_args

import logging
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .config import Settings
from .crypto import encrypt_file
from .ingest import asset_path
from datetime import datetime, timezone
from .db import db_conn, db_write_conn

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
def _probe_video_dims(path: Path) -> tuple[int, int, float]:
    import json as _json
    res = subprocess.run(
        [
            ffprobe_bin(), "-v", "error", "-select_streams", "v:0",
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
# Upper bound of actual/estimated output size observed on mock samples (max 1.43).
ESTIMATE_HIGH_FACTOR = 1.45

_NVENC_CACHE: dict[str, bool] = {}


def _has_encoder(name: str) -> bool:
    if name in _NVENC_CACHE:
        return _NVENC_CACHE[name]
    try:
        res = subprocess.run(
            [ffmpeg_bin(), "-hide_banner", "-encoders"],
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
            "estimated_bytes_low": plain_size,
            "estimated_bytes_high": plain_size,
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
    # v1.6.3: the formula under-estimates real output (mock: actual/estimate 1.15-1.43).
    # Sample encoding would need to decrypt each source, which is not cheap for a
    # batch estimate, so report a range instead of a single optimistic number.
    est_low = est_bytes
    est_high = int(min(plain_size, round(est_bytes * ESTIMATE_HIGH_FACTOR)))
    return {
        "media_id": row["id"],
        "estimated_bytes_low": est_low,
        "estimated_bytes_high": est_high,
        "title": row.get("title") or "",
        "codec": codec_norm,
        "current_bytes": plain_size,
        "estimated_bytes": est_bytes,
        "savings_bytes": savings_bytes,
        "savings_pct": savings_pct,
        "skip": skip,
        "reason": "이미 충분히 압축됨" if skip else "",
        "method": "range",
    }


def estimate_single_compression_sample(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    row: dict[str, Any],
    codec: str = "h264",
) -> dict[str, Any]:
    """v1.6.3: for a single video, encode a short middle segment to estimate size accurately.

    Falls back to the fast formula range when the item is not a video, disk is low,
    another encode holds the slot, or ffmpeg fails. Work files live in settings.tmp_dir
    under a private vp-comp-* directory and are always removed in finally.
    """
    base = estimate_compression_row(row, codec=codec)
    codec_norm = base["codec"]
    plain_size = int(row.get("plain_size") or 0)
    duration = float(row.get("duration_sec") or 0.0)
    width = int(row.get("width") or 0)
    height = int(row.get("height") or 0)
    mime = str(row.get("mime_type") or "")
    video_asset_id = str(row.get("video_asset_id") or "")

    if not mime.startswith("video/") or plain_size <= 0 or duration <= 0.4 or width <= 0 or height <= 0 or not video_asset_id:
        return base
    if not _has_free_space(settings, plain_size * 2):
        return base
    if not COMPRESS_SLOTS.acquire(timeout=5):
        return base

    td_path: Path | None = None
    try:
        src_enc = asset_path(settings.vault_dir, video_asset_id)
        if not src_enc.exists():
            return base
        td_path = Path(make_private_tempdir(settings, prefix="vp-comp-"))
        src_tmp = td_path / "src.mp4"
        out_tmp = td_path / "sample.mp4"
        _decrypt_asset_private(src_enc, src_tmp, master_key, owner_id, video_asset_id)

        ok, sample_dur, start_sec = _estimate_single_compression_sample_step(codec_norm, duration, height, out_tmp, src_tmp, width)
        if not ok or not out_tmp.exists():
            return base

        sample_size = out_tmp.stat().st_size
        if sample_size <= 0:
            return base

        if start_sec is None:
            est_bytes = sample_size
        else:
            _, _, probed_dur = _probe_video_dims(out_tmp)
            denom = probed_dur if probed_dur >= 0.25 else (sample_dur or 1.0)
            est_bytes = int(round(sample_size * (duration / denom)))

        est_bytes = max(1, min(plain_size, est_bytes))
        savings_bytes = max(0, plain_size - est_bytes)
        savings_pct = round((savings_bytes / plain_size) * 100.0, 1) if plain_size > 0 else 0.0
        skip = savings_pct < MIN_SAVINGS_PCT
        return {
            **base,
            "estimated_bytes": est_bytes,
            "estimated_bytes_low": est_bytes,
            "estimated_bytes_high": est_bytes,
            "savings_bytes": savings_bytes,
            "savings_pct": savings_pct,
            "skip": skip,
            "reason": "이미 충분히 압축됨" if skip else "",
            "method": "sample",
        }
    except Exception:
        logger.debug("compress sample estimate fell back to range for %s", row.get("id"), exc_info=True)
        return base
    finally:
        if td_path is not None:
            import shutil as _shutil
            _shutil.rmtree(td_path, ignore_errors=True)
        COMPRESS_SLOTS.release()


def _reencode_same_resolution(
    src_file: Path,
    out_file: Path,
    *,
    width: int,
    height: int,
    codec: str,
    target_video_bps: int,
    start_sec: float | None = None,
    duration_sec: float | None = None,
    timeout: int = 600,
) -> tuple[bool, str]:
    """Re-encode video at the exact same resolution, preferring NVENC with libx264/libx265 fallback."""
    codec_norm = "hevc" if codec == "hevc" else "h264"
    nvenc_name = "hevc_nvenc" if codec_norm == "hevc" else "h264_nvenc"
    sw_name = "libx265" if codec_norm == "hevc" else "libx264"
    maxrate_k = max(250, int(target_video_bps / 1000))
    bufsize_k = max(500, maxrate_k * 2)

    pre_in: list[str] = []
    if start_sec is not None and start_sec > 0.01:
        pre_in = ["-ss", f"{start_sec:.3f}"]
    post_in: list[str] = []
    if duration_sec is not None and duration_sec > 0.05:
        post_in = ["-t", f"{duration_sec:.3f}"]

    candidates: list[list[str]] = []
    if _has_encoder(nvenc_name):
        candidates.append([
            ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
            *pre_in, "-i", str(src_file), *post_in,
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", nvenc_name, *nvenc_gpu_args(), "-rc", "vbr", "-cq", "24" if codec_norm == "h264" else "27",
            "-b:v", f"{maxrate_k}k", "-maxrate", f"{int(maxrate_k * 1.25)}k", "-bufsize", f"{bufsize_k}k",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_file),
        ])
    sw_crf = "28" if codec_norm == "hevc" else "23"
    candidates.append([
        ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
        *pre_in, "-i", str(src_file), *post_in,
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
        rc, _out, err_text = run_killable(cmd, timeout=timeout)
        res = subprocess.CompletedProcess(cmd, rc, _out, err_text)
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
    thumb_cache: Any = None,
    warmup_cache: Any = None,
) -> dict[str, Any]:
    """Compress a single video item at the same resolution.

    - Skips if estimated or actual savings < 15% ("이미 충분히 압축됨").
    - save_mode='copy' creates a new media item (default); 'overwrite' replaces the item's asset.
    - verify_parity=True requires exact resolution & orientation and duration within 3% before replacing.
    - Plaintext work files live in a private vp-comp-* dir; encodes share one global slot.
    """
    if not COMPRESS_SLOTS.acquire(timeout=900):
        return {"ok": False, "media_id": media_id, "error": "다른 압축 작업이 진행 중입니다. 잠시 후 다시 시도해 주세요."}
    try:
        return _compress_media_item_locked(
            settings, master_key, owner_id, media_id,
            codec=codec, save_mode=save_mode, verify_parity=verify_parity,
            thumb_cache=thumb_cache, warmup_cache=warmup_cache,
        )
    finally:
        COMPRESS_SLOTS.release()


def _settle_unchanged_asset(conn, owner_id: int, media_id: str, asset_id: str) -> None:
    """Record compression only if the source file did not change while encoding."""
    conn.execute(
        "UPDATE media_items SET compress_settled_asset_id = ? "
        "WHERE id = ? AND owner_id = ? AND video_asset_id = ?",
        (asset_id, media_id, owner_id, asset_id),
    )


def _compress_media_item_locked(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    media_id: str,
    *,
    codec: str,
    save_mode: str,
    verify_parity: bool,
    thumb_cache: Any,
    warmup_cache: Any,
) -> dict[str, Any]:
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
        with db_write_conn(settings.db_path) as conn:
            asset = str(row["video_asset_id"])
            _settle_unchanged_asset(conn, owner_id, media_id, asset)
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

    # Plaintext source + output + derived assets, checked before writing anything.
    if not _has_free_space(settings, src_size * 3):
        return {"ok": False, "media_id": media_id, "error": "디스크 여유 공간이 부족합니다."}

    td_path = Path(make_private_tempdir(settings, prefix="vp-comp-"))
    created_assets: list[str] = []
    try:
        src_tmp = td_path / "src.mp4"
        out_tmp = td_path / "out.mp4"
        src_enc = asset_path(settings.vault_dir, row["video_asset_id"])
        _decrypt_asset_private(src_enc, src_tmp, master_key, owner_id, row["video_asset_id"])

        ok, used_enc = _reencode_same_resolution(
            src_tmp, out_tmp,
            width=src_w, height=src_h, codec=codec_norm, target_video_bps=target_v_bps,
        )
        if not ok:
            # L2: the ffmpeg stderr can contain temp paths; keep it in the server log only.
            logger.warning("compress: encode failed for %s: %s", media_id, used_enc)
            return {"ok": False, "media_id": media_id, "error": "압축 인코딩에 실패했습니다."}

        out_size = out_tmp.stat().st_size
        actual_savings_pct = round(((src_size - out_size) / src_size) * 100.0, 1) if src_size > 0 else 0.0
        if actual_savings_pct < MIN_SAVINGS_PCT:
            with db_write_conn(settings.db_path) as conn:
                asset = str(row["video_asset_id"])
                _settle_unchanged_asset(conn, owner_id, media_id, asset)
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
                return {"ok": False, "media_id": media_id, "error": f"해상도 불일치 ({src_w}x{src_h} -> {out_w}x{out_h})"}
            if (out_w > out_h) != (src_w > src_h) or (out_w == out_h) != (src_w == src_h):
                return {"ok": False, "media_id": media_id, "error": f"방향 불일치 ({src_w}x{src_h} -> {out_w}x{out_h})"}
            if abs(out_dur - src_dur) > max(0.5, src_dur * 0.03):
                return {"ok": False, "media_id": media_id, "error": f"길이 불일치 ({src_dur:.2f}s -> {out_dur:.2f}s)"}

        new_asset_id = uuid.uuid4().hex
        encrypt_file(out_tmp, asset_path(settings.vault_dir, new_asset_id), master_key, owner_id, new_asset_id)
        created_assets.append(new_asset_id)
        # M1/M3: every compressed result owns its thumb/preview, so thumb_rev changes and
        # deleting one row never removes another row's derived files.
        new_thumb_id, new_preview_id, derived_ids = _make_derived_assets(
            settings, master_key, owner_id, out_tmp, td_path, out_dur, row,
        )
        created_assets.extend(derived_ids)
        now = utc_now_iso()
        out_codec = "hevc" if codec_norm == "hevc" else "h264"

        if mode_norm == "overwrite":
            old_asset_id = str(row["video_asset_id"])
            old_thumb_id = str(row.get("thumb_asset_id") or "")
            old_preview_id = str(row.get("preview_asset_id") or "")
            old_proxy_id = None
            with db_write_conn(settings.db_path) as conn:
                cur = conn.execute(
                    "UPDATE media_items SET video_asset_id = ?, compress_settled_asset_id = ?, plain_size = ?, codec = ?, "
                    "mime_type = 'video/mp4', width = ?, height = ?, duration_sec = ?, edited_at = ?, "
                    "thumb_asset_id = ?, preview_asset_id = ?, proxy_relpath = NULL, proxy_size_bytes = NULL "
                    "WHERE id = ? AND owner_id = ? AND video_asset_id = ? AND deleted_at IS NULL",
                    (
                        new_asset_id, new_asset_id, out_size, out_codec, out_w, out_h, out_dur, now,
                        new_thumb_id, new_preview_id, media_id, owner_id, old_asset_id,
                    ),
                )
                changed = cur.rowcount
            if changed != 1:
                # M3: the item was edited, replaced, or trashed while encoding. Drop the new files.
                _unlink_assets(settings, created_assets)
                created_assets = []
                return {"ok": False, "media_id": media_id, "error": "압축하는 동안 항목이 바뀌어 덮어쓰지 않았습니다."}

            old_proxy_id = proxy_asset_id(row.get("proxy_relpath"))
            stale = [old_asset_id]
            if old_thumb_id != new_thumb_id:
                stale.append(old_thumb_id)
            if old_preview_id != new_preview_id:
                stale.append(old_preview_id)
            if old_proxy_id:
                stale.append(str(old_proxy_id))
            with db_conn(settings.db_path) as conn:
                unlink_unreferenced_assets(conn, settings.vault_dir, stale)

            if old_preview_id and old_preview_id != new_preview_id:
                with db_conn(settings.db_path) as conn:
                    preview_still_used = conn.execute(
                        "SELECT 1 FROM media_items WHERE preview_asset_id = ? LIMIT 1", (old_preview_id,)
                    ).fetchone()
                if preview_still_used is None:
                    for cached in preview_cache_paths(settings.vault_dir, old_preview_id):
                        cached.unlink(missing_ok=True)
            invalidate_media_timeline_cache(settings.vault_dir, owner_id, media_id)
            if thumb_cache is not None and old_thumb_id and old_thumb_id != new_thumb_id:
                thumb_cache.evict_asset(owner_id, old_thumb_id)
            if warmup_cache is not None:
                warmup_cache.invalidate_media(media_id, owner_id)
            created_assets = []
            result_id = media_id
        else:
            result_id = uuid.uuid4().hex
            base_title = str(row["title"] or "영상").strip()
            new_title = base_title if base_title.endswith("(압축)") else f"{base_title} (압축)"
            new_src_name = f"{Path(str(row.get('source_name') or 'video')).stem}_compressed.mp4"
            derived_bytes = sum(
                asset_path(settings.vault_dir, aid).stat().st_size
                for aid in derived_ids
                if asset_path(settings.vault_dir, aid).exists()
            )
            try:
                # L4: quota check and insert are one serialized write, like uploads and edits.
                with serialized_quota_write(settings.db_path, owner_id, out_size + derived_bytes) as conn:
                    conn.execute(
                        "INSERT INTO media_items "
                        "(id, owner_id, title, channel, description, duration_sec, width, height, "
                        " fps, codec, mime_type, plain_size, video_asset_id, thumb_asset_id, "
                        " preview_asset_id, source_name, source_sha256, parent_media_id, edited_at, "
                        " deleted_at, favorite, created_at, ingested_at, preview_summary, compress_settled_asset_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'video/mp4', ?, ?, ?, ?, ?, NULL, ?, ?, NULL, 0, ?, ?, 0, ?)",
                        (
                            result_id, owner_id, new_title[:240], str(row.get("channel") or ""),
                            str(row.get("description") or ""), out_dur, out_w, out_h,
                            float(row.get("fps") or 0.0), out_codec, out_size,
                            new_asset_id, new_thumb_id, new_preview_id, new_src_name,
                            media_id, now, now, now, new_asset_id,
                        ),
                    )
                    # The default mode saves a separate compressed copy; the source has been handled too.
                    source_asset = str(row["video_asset_id"])
                    _settle_unchanged_asset(conn, owner_id, media_id, source_asset)
            except Exception:
                _unlink_assets(settings, created_assets)
                created_assets = []
                raise
            created_assets = []
    finally:
        shutil.rmtree(td_path, ignore_errors=True)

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
            "       p.height AS parent_h, p.duration_sec AS parent_dur, "
            "       c.video_asset_id, c.compress_settled_asset_id "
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
        # Already compressed once by this feature and unchanged since: do not offer it again,
        # even if it is still larger than its parent (the encoder cannot shrink it further).
        if r["compress_settled_asset_id"] and r["compress_settled_asset_id"] == r["video_asset_id"]:
            continue
        if c_size > expected_max and c_size > 100_000:
            est = estimate_compression_row(dict(r), codec="h264")
            # Copies compressed before v1.7.2 have no marker. If the file is already near the
            # encoder's target (estimated savings < 15%), compressing again cannot help.
            if est["skip"]:
                continue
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


# ---------------------------------------------------------------- resource limits (M4)
import os
import shutil
import signal
import threading

from .asset_refs import unlink_unreferenced_assets
from .config import make_private_tempdir
from .quotas import serialized_quota_write
from .staging import decrypt_asset_private as _decrypt_asset_private

# One global gate for all compression encodes (single, batch, bloated edits).
# Created at import; no thread or timer runs while idle.
COMPRESS_SLOTS_COUNT = 1
COMPRESS_SLOTS = threading.BoundedSemaphore(COMPRESS_SLOTS_COUNT)
MAX_BATCH_ITEMS = 20
MAX_BLOATED_ITEMS = 20
_DISK_MARGIN_BYTES = 64 * 1024 * 1024


class CompressionBusy(Exception):
    """Raised when no compression slot became free within the wait budget."""


def run_killable(cmd: list[str], timeout: float) -> tuple[int, str, str]:
    """Run cmd in its own session; on timeout kill the whole process group, children included."""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return (proc.returncode if proc.returncode not in (None, 0) else -9), out or "", err or ""
    return proc.returncode, out or "", err or ""


def _has_free_space(settings: Settings, needed_bytes: int) -> bool:
    root = Path(settings.tmp_dir) if settings.tmp_dir is not None else Path(settings.vault_dir)
    root.mkdir(parents=True, exist_ok=True)
    free_tmp = shutil.disk_usage(root).free
    free_vault = shutil.disk_usage(settings.vault_dir).free
    return min(free_tmp, free_vault) >= needed_bytes + _DISK_MARGIN_BYTES


def _make_derived_assets(
    settings: Settings,
    master_key: bytes,
    owner_id: int,
    plain_video: Path,
    work_dir: Path,
    duration_sec: float,
    fallback_row: dict[str, Any],
) -> tuple[str, str, list[str]]:
    """Create independent thumb/preview assets for a compressed video.

    Falls back to re-encrypting the source row's derived asset under a new id
    (encryption is bound to the asset id, so bytes cannot be copied as-is).
    Returns (thumb_id, preview_id, created_ids).
    """

    jpg = work_dir / "thumb.jpg"
    prev = work_dir / "preview.mp4"
    try:
        generate_thumb_and_preview(plain_video, jpg, prev, duration_sec)
    except Exception as exc:  # derived assets are best-effort; fall back below
        logger.warning("compress: derived asset generation failed: %s", exc)

    created: list[str] = []

    def store(plain: Path, fallback_id: str) -> str:
        new_id = uuid.uuid4().hex
        if plain.exists() and plain.stat().st_size > 0:
            encrypt_file(plain, asset_path(settings.vault_dir, new_id), master_key, owner_id, new_id)
            created.append(new_id)
            return new_id
        if fallback_id:
            src = asset_path(settings.vault_dir, fallback_id)
            if src.exists():
                tmp = work_dir / f"rekey-{new_id}"
                _decrypt_asset_private(src, tmp, master_key, owner_id, fallback_id)
                encrypt_file(tmp, asset_path(settings.vault_dir, new_id), master_key, owner_id, new_id)
                created.append(new_id)
                return new_id
        return fallback_id

    thumb_id = store(jpg, str(fallback_row.get("thumb_asset_id") or ""))
    preview_id = store(prev, str(fallback_row.get("preview_asset_id") or ""))
    return thumb_id, preview_id, created


def _unlink_assets(settings: Settings, asset_ids: list[str]) -> None:
    for aid in asset_ids:
        if aid:
            try:
                asset_path(settings.vault_dir, aid).unlink(missing_ok=True)
            except OSError:
                pass


def _estimate_single_compression_sample_step(codec_norm, duration, height, out_tmp, src_tmp, width):
    target_v_bps = _reference_bitrate_bps(width, height, codec_norm)
    if duration <= 4.0:
        start_sec = None
        sample_dur = None
    else:
        sample_dur = min(3.0, max(1.5, duration * 0.25))
        start_sec = max(0.0, (duration - sample_dur) / 2.0)

    ok, _enc = _reencode_same_resolution(
        src_tmp, out_tmp,
        width=width, height=height, codec=codec_norm, target_video_bps=target_v_bps,
        start_sec=start_sec, duration_sec=sample_dur, timeout=30,
    )
    if out_tmp.exists():
        out_tmp.chmod(0o600)  # ffmpeg creates the decrypted sample with the process umask
    return ok, sample_dur, start_sec

