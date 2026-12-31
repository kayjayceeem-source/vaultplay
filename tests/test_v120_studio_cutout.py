"""KeepPlay v1.2.0 tests: Studio middle cut-out (LosslessCut-style), validation 422, project restore."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from app.studio_render import (
    MAX_CUT_RANGES_PER_CLIP,
    compute_kept_segments,
    probe_media,
    render_audio_cutout,
    render_studio_project,
)
from tests.conftest import login_client


def _make_video(
    out_path: Path,
    *,
    width: int = 320,
    height: int = 180,
    duration: float = 6.0,
    with_audio: bool = True,
    color: str = "blue",
) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"color=c={color}:s={width}x{height}:r=24:d={duration}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={duration}"])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "96k", "-shortest"])
    else:
        cmd.append("-an")
    cmd.append(str(out_path))
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return out_path


def _make_audio(out_path: Path, *, duration: float = 6.0, freq: int = 520) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ext = out_path.suffix.lower()
    if ext == ".wav":
        codec = ["-c:a", "pcm_s16le"]
    elif ext == ".mp3":
        codec = ["-c:a", "libmp3lame", "-b:a", "128k"]
    else:
        codec = ["-c:a", "aac", "-b:a", "128k"]
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            *codec,
            str(out_path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return out_path


def _upload_video(client, csrf: str, tmp_path: Path, name: str = "clip.mp4", duration: float = 6.0) -> str:
    src = _make_video(tmp_path / name, duration=duration, with_audio=True)
    with src.open("rb") as fh:
        res = client.post("/api/media/upload", headers={"X-CSRF-Token": csrf}, files={"file": (name, fh, "video/mp4")})
    assert res.status_code in (200, 201), res.text
    data = res.json()
    return data.get("id") or (data.get("item") or {}).get("id") or data["items"][0]["id"]


def test_compute_kept_segments_merges_and_validates() -> None:
    # Overlapping cuts merged cleanly
    kept = compute_kept_segments(0.0, 10.0, [{"start": 2.0, "end": 4.0}, {"start": 3.5, "end": 6.0}])
    assert kept == [(0.0, 2.0), (6.0, 10.0)]

    # Cutting entire range fails
    with pytest.raises(ValueError):
        compute_kept_segments(0.0, 5.0, [{"start": 0.0, "end": 5.0}])

    # Out of bounds fails
    with pytest.raises(ValueError):
        compute_kept_segments(1.0, 5.0, [{"start": 0.5, "end": 2.0}])
    with pytest.raises(ValueError):
        compute_kept_segments(1.0, 5.0, [{"start": 2.0, "end": 5.5}])


def test_render_video_one_and_two_middle_cutouts(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "src_6s.mp4", duration=6.0, with_audio=True)

    # 1 middle cut-out: 6.0s - [2.0, 4.0] = 4.0s
    out1 = tmp_path / "out_1cut.mp4"
    ver1 = render_studio_project(
        clips=[{
            "path": str(src),
            "is_image": False,
            "in_sec": 0.0,
            "out_sec": 6.0,
            "speed": 1.0,
            "volume": 1.0,
            "muted": False,
            "transition": "cut",
            "transition_duration": 0.0,
            "cut_ranges": [{"start": 2.0, "end": 4.0}],
        }],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w1",
        out_path=out1,
    )
    assert out1.exists()
    p1 = probe_media(out1)
    assert p1.has_audio
    assert abs(p1.duration - 4.0) < 0.25
    assert abs(ver1.duration_sec - 4.0) < 0.25

    # 2 middle cut-outs: 6.0s - [1.0, 2.0] - [3.5, 5.0] = 3.5s
    out2 = tmp_path / "out_2cuts.mp4"
    ver2 = render_studio_project(
        clips=[{
            "path": str(src),
            "is_image": False,
            "in_sec": 0.0,
            "out_sec": 6.0,
            "speed": 1.0,
            "volume": 1.0,
            "muted": False,
            "transition": "cut",
            "transition_duration": 0.0,
            "cut_ranges": [{"start": 1.0, "end": 2.0}, {"start": 3.5, "end": 5.0}],
        }],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w2",
        out_path=out2,
    )
    assert out2.exists()
    p2 = probe_media(out2)
    assert abs(p2.duration - 3.5) < 0.25
    assert abs(ver2.duration_sec - 3.5) < 0.25


def test_render_video_only_no_audio_cutout(tmp_path: Path) -> None:
    src = _make_video(tmp_path / "silent_6s.mp4", duration=6.0, with_audio=False, color="green")
    assert not probe_media(src).has_audio

    out = tmp_path / "out_silent_cut.mp4"
    ver = render_studio_project(
        clips=[{
            "path": str(src),
            "is_image": False,
            "in_sec": 0.0,
            "out_sec": 6.0,
            "speed": 1.0,
            "volume": 1.0,
            "muted": False,
            "transition": "cut",
            "transition_duration": 0.0,
            "cut_ranges": [{"start": 1.5, "end": 4.0}],
        }],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="letterbox",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w_silent",
        out_path=out,
    )
    assert out.exists()
    p = probe_media(out)
    assert abs(p.duration - 3.5) < 0.25
    assert abs(ver.duration_sec - 3.5) < 0.25


def test_render_audio_only_mp3_and_wav_cutout(tmp_path: Path) -> None:
    wav_src = _make_audio(tmp_path / "tone.wav", duration=6.0)
    wav_out = tmp_path / "tone_cut.wav"
    ver_wav = render_audio_cutout(
        src_path=wav_src,
        out_path=wav_out,
        in_sec=0.0,
        out_sec=6.0,
        cut_ranges=[{"start": 2.0, "end": 4.5}],
    )
    assert wav_out.exists()
    assert abs(ver_wav.duration_sec - 3.5) < 0.2

    m4a_src = _make_audio(tmp_path / "tone.m4a", duration=6.0)
    m4a_out = tmp_path / "tone_cut.m4a"
    ver_m4a = render_audio_cutout(
        src_path=m4a_src,
        out_path=m4a_out,
        in_sec=0.0,
        out_sec=6.0,
        cut_ranges=[{"start": 1.0, "end": 2.0}, {"start": 3.5, "end": 4.5}],
    )
    assert m4a_out.exists()
    assert abs(ver_m4a.duration_sec - 4.0) < 0.25

    enc_out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=15).stdout
    if "libmp3lame" in enc_out:
        mp3_src = _make_audio(tmp_path / "tone.mp3", duration=6.0)
        mp3_out = tmp_path / "tone_cut.mp3"
        ver_mp3 = render_audio_cutout(
            src_path=mp3_src,
            out_path=mp3_out,
            in_sec=0.0,
            out_sec=6.0,
            cut_ranges=[{"start": 1.0, "end": 2.0}, {"start": 3.5, "end": 4.5}],
        )
        assert mp3_out.exists()
        assert abs(ver_mp3.duration_sec - 4.0) < 0.25


def test_studio_cut_ranges_validation_422(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    hdr = {"X-CSRF-Token": csrf}
    mid = _upload_video(client, csrf, tmp_path, "v6.mp4", duration=6.0)

    def post_raw(payload_str: str):
        return client.post(
            "/api/v1/studio/render",
            content=payload_str,
            headers={"Content-Type": "application/json", "X-CSRF-Token": csrf},
        )

    base = {
        "title": "cut-val",
        "clips": [{"media_id": mid, "in_sec": 0.0, "out_sec": 6.0, "cut_ranges": []}],
        "mode": "preview",
    }

    # 1. Inverted start >= end
    p_inv = json.loads(json.dumps(base))
    p_inv["clips"][0]["cut_ranges"] = [{"start": 3.0, "end": 3.0}]
    assert client.post("/api/v1/studio/render", headers=hdr, json=p_inv).status_code == 422

    # 2. Out of bounds (end > out_sec)
    p_oob = json.loads(json.dumps(base))
    p_oob["clips"][0]["cut_ranges"] = [{"start": 2.0, "end": 7.0}]
    assert client.post("/api/v1/studio/render", headers=hdr, json=p_oob).status_code == 422

    # 3. Cutting entire clip (0s left)
    p_empty = json.loads(json.dumps(base))
    p_empty["clips"][0]["cut_ranges"] = [{"start": 0.0, "end": 6.0}]
    r_empty = client.post("/api/v1/studio/render", headers=hdr, json=p_empty)
    assert r_empty.status_code == 422

    # 4. NaN / Inf rejected
    r_nan = post_raw(
        f'{{"title":"nan","clips":[{{"media_id":"{mid}","in_sec":0,"out_sec":6,"cut_ranges":[{{"start":NaN,"end":2}}]}}],"mode":"preview"}}'
    )
    assert r_nan.status_code == 422

    # 5. Excessive cut count (> 50)
    p_many = json.loads(json.dumps(base))
    p_many["clips"][0]["cut_ranges"] = [
        {"start": round(0.1 * i, 2), "end": round(0.1 * i + 0.05, 2)}
        for i in range(MAX_CUT_RANGES_PER_CLIP + 1)
    ]
    assert client.post("/api/v1/studio/render", headers=hdr, json=p_many).status_code == 422


def test_studio_project_and_snapshot_preserve_cut_ranges(vp_env, tmp_path: Path) -> None:
    client = vp_env["client"]
    csrf = login_client(client)
    hdr = {"X-CSRF-Token": csrf}
    mid = _upload_video(client, csrf, tmp_path, "proj6.mp4", duration=6.0)
    cuts = [{"start": 1.5, "end": 3.0}, {"start": 4.0, "end": 4.8}]
    draft_state = {
        "title": "중간컷 프로젝트",
        "clips": [{
            "uid": "vc_1",
            "media_id": mid,
            "title": "proj6",
            "is_photo": False,
            "duration_sec": 6.0,
            "in_sec": 0.0,
            "out_sec": 6.0,
            "cut_ranges": cuts,
        }],
        "audioClips": [],
    }

    # Auto-save draft -> reload via active project
    r_put = client.put("/api/v1/studio/draft", headers=hdr, json={"draft": draft_state})
    assert r_put.status_code == 200
    r_get = client.get("/api/v1/studio/draft")
    assert r_get.status_code == 200
    assert r_get.json()["draft"]["clips"][0]["cut_ranges"] == cuts

    # Create a project from snapshot (작업 -> 다시 편집 flow)
    r_from = client.post("/api/v1/studio/projects/from-state", headers=hdr, json={"state": draft_state})
    assert r_from.status_code == 201
    from_data = r_from.json()
    proj_id = from_data.get("id") or (from_data.get("project") or {}).get("id")
    r_open = client.get(f"/api/v1/studio/projects/{proj_id}")
    assert r_open.status_code == 200
    assert r_open.json()["state"]["clips"][0]["cut_ranges"] == cuts


def test_v120_version_and_patch_notes(vp_env) -> None:
    client = vp_env["client"]
    login_client(client)
    r = client.get("/api/system/info")
    assert r.status_code == 200
    assert r.json()["version"] == "1.7.2.1"
    rp = client.get("/api/system/patch-notes")
    assert rp.status_code == 200
    notes = rp.json().get("notes") or rp.json().get("patch_notes") or []
    assert notes and notes[0]["version"] == "1.7.2.1"


def test_v120_downloader_korean_and_dot_leading_filenames(tmp_path: Path) -> None:
    from app.downloader import (
        _collect_downloaded_files,
        _sanitize_source_name,
        build_ytdlp_command,
    )

    # (a) _collect_downloaded_files collects dot-leading media files in out_dir,
    # while skipping hidden subdirs (.temp/) and .part files.
    out_dir = tmp_path / "job_out"
    out_dir.mkdir()
    dot_vid = out_dir / ".example [abc].mp4"
    dot_vid.write_bytes(b"fake-mp4")
    kor_vid = out_dir / "한글 제목 영상 [xyz].mp4"
    kor_vid.write_bytes(b"fake-mp4")
    part_file = out_dir / "unfinished.mp4.part"
    part_file.write_bytes(b"partial")
    hidden_sub = out_dir / ".temp"
    hidden_sub.mkdir()
    (hidden_sub / "tmp.mp4").write_bytes(b"temp")

    collected = _collect_downloaded_files(out_dir)
    names = [p.name for p in collected]
    assert ".example [abc].mp4" in names
    assert "한글 제목 영상 [xyz].mp4" in names
    assert "unfinished.mp4.part" not in names
    assert "tmp.mp4" not in names

    # Sanitize dot-leading display/source names cleanly
    assert _sanitize_source_name(".example [abc].mp4") == "example [abc].mp4"
    assert _sanitize_source_name("... .mp4") == "download.mp4"
    assert _sanitize_source_name("한글 제목.mp4") == "한글 제목.mp4"

    # (b) build_ytdlp_command uses --windows-filenames (not --restrict-filenames)
    cmd = build_ytdlp_command(
        python_path=Path("/usr/bin/python3"),
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        out_dir=out_dir,
        preset="best",
        options={},
    )
    assert "--windows-filenames" in cmd
    assert "--restrict-filenames" not in cmd

    # Verify with real yt_dlp.parse_options when yt_dlp is installed
    try:
        import yt_dlp  # type: ignore[import-not-found]
    except ImportError:
        return
    # Strip [python, guard_script] prefix
    yt_args = cmd[2:]
    parsed = yt_dlp.parse_options(yt_args)
    assert parsed is not None

def test_studio_speed_02x_and_4x_render(tmp_path):
    """v1.2.0: speed range 0.2x..4.0x chains atempo filters and renders valid output."""
    from app.studio import StudioVideoClip

    assert StudioVideoClip(media_id="m1", speed=0.2).speed == 0.2
    assert StudioVideoClip(media_id="m1", speed=4.0).speed == 4.0

    src = tmp_path / "src.mp4"
    _make_video(src, duration=4.0)

    # 4.0x speed: 4s clip -> ~1.0s output
    out_fast = tmp_path / "fast.mp4"
    ver_fast = render_studio_project(
        clips=[{"path": str(src), "is_image": False, "in_sec": 0.0, "out_sec": 4.0, "speed": 4.0, "volume": 1.0, "muted": False, "transition": "cut", "transition_duration": 0.0}],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w_fast",
        out_path=out_fast,
    )
    assert 0.7 <= ver_fast.duration_sec <= 1.3

    # 0.2x speed: 1s clip -> ~5.0s output
    out_slow = tmp_path / "slow.mp4"
    ver_slow = render_studio_project(
        clips=[{"path": str(src), "is_image": False, "in_sec": 0.0, "out_sec": 1.0, "speed": 0.2, "volume": 1.0, "muted": False, "transition": "cut", "transition_duration": 0.0}],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w_slow",
        out_path=out_slow,
    )
    assert 4.5 <= ver_slow.duration_sec <= 5.5


def test_studio_warmup_auth_idor_and_wipe(vp_env, tmp_path):
    """v1.2.0: warmup enforces ownership (404 on IDOR/trashed), caches in private tmp_dir, DELETE wipes."""
    from app.auth import create_user

    client = vp_env["client"]
    cfg = vp_env["settings"]
    csrf_a = login_client(client)

    # Upload a sample video as alice
    src = _make_video(tmp_path / "warm_src.mp4", duration=3.0)
    with src.open("rb") as f:
        up = client.post(
            "/api/media/upload",
            files={"file": ("warm_src.mp4", f, "video/mp4")},
            headers={"X-CSRF-Token": csrf_a},
        )
    assert up.status_code in (200, 201), up.text
    up_j = up.json(); alice_mid = up_j.get("id") or (up_j.get("item") or {}).get("id") or (up_j.get("media") or {}).get("id")

    # Create bob and verify bob CANNOT warm alice's media_id (anti-IDOR 404)
    create_user(cfg.db_path, "bob", "BobPass1234!", is_admin=False)
    csrf_b = login_client(client, "bob", "BobPass1234!")
    r_idor = client.post(
        "/api/studio/warmup",
        json={"media_ids": [alice_mid]},
        headers={"X-CSRF-Token": csrf_b},
    )
    assert r_idor.status_code == 404

    # Log back in as alice, warm synchronously via cache and verify private 0700 subdir under cfg.tmp_dir
    csrf_a = login_client(client)
    r_ok = client.post(
        "/api/studio/warmup",
        json={"media_ids": [alice_mid]},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["ok"] is True
    assert alice_mid in body["scheduled"] or alice_mid in body["cached"]

    # Wait briefly for background warmup thread to finish
    import time
    warmup = client.app.state.studio_warmup
    entry = None
    for _ in range(50):
        entry = warmup.get(1, alice_mid)
        if entry is not None:
            break
        time.sleep(0.05)
    assert entry is not None
    assert entry.path.exists()
    assert str(entry.path).startswith(str(warmup.root_dir))
    assert entry.probe.has_video and entry.probe.duration > 2.5

    # DELETE /api/studio/warmup immediately wipes alice's warmed file
    r_del = client.delete("/api/studio/warmup", headers={"X-CSRF-Token": csrf_a})
    assert r_del.status_code == 200
    assert not entry.path.exists()
    assert warmup.get(1, alice_mid) is None


def test_studio_warmup_cache_hit_during_render_and_fast_cut(tmp_path):
    """v1.2.0: cached_probe reuse + fast-cut stream-copy produces valid output and preserves warmed file."""
    from app.studio_render import _can_fast_cut

    src = _make_video(tmp_path / "fc_src.mp4", width=640, height=360, duration=6.0)
    cached = probe_media(src)
    clips = [{
        "path": str(src),
        "cached_probe": cached,
        "is_image": False,
        "in_sec": 0.0,
        "out_sec": 6.0,
        "speed": 1.0,
        "volume": 1.0,
        "muted": False,
        "transition": "cut",
        "transition_duration": 0.0,
        "cut_ranges": [{"start": 2.0, "end": 4.0}],
    }]
    assert _can_fast_cut(clips, [cached], [], "16:9", False, 1.0) is True
    # Speed != 1.0 disqualifies fast-cut (falls back to re-encode)
    clips_slow = [dict(clips[0], speed=0.5)]
    assert _can_fast_cut(clips_slow, [cached], [], "16:9", False, 1.0) is False

    out_fc = tmp_path / "fc_out.mp4"
    ver = render_studio_project(
        clips=clips,
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w_fc",
        out_path=out_fc,
    )
    assert out_fc.exists() and ver.size_bytes > 0
    assert 3.0 <= ver.duration_sec <= 5.0
    # Warmed source file was NOT deleted by render
    assert src.exists()

def test_studio_prerender_segment_cache_and_fast_concat(vp_env, tmp_path):
    """v1.2.0: per-clip segment pre-render caches normalized MP4 and final render concats via -c copy."""
    from app.studio_warmup import compute_segment_key

    client = vp_env["client"]
    cfg = vp_env["settings"]
    csrf = login_client(client)

    src = _make_video(tmp_path / "pre_src.mp4", width=640, height=360, duration=4.0)
    with src.open("rb") as f:
        up = client.post(
            "/api/media/upload",
            files={"file": ("pre_src.mp4", f, "video/mp4")},
            headers={"X-CSRF-Token": csrf},
        )
    assert up.status_code in (200, 201), up.text
    up_j = up.json()
    mid = up_j.get("id") or (up_j.get("item") or {}).get("id") or (up_j.get("media") or {}).get("id")

    # Fetch DB row for sync pre-render of 2 segments (with speed=1.5 and overlay text)
    from app.db import db_conn
    with db_conn(cfg.db_path) as conn:
        row = dict(conn.execute("SELECT id, owner_id, source_name, mime_type, video_asset_id FROM media_items WHERE id = ?", (mid,)).fetchone())
    uid = int(row["owner_id"])
    warmup = client.app.state.studio_warmup

    spec1 = {"in_sec": 0.0, "out_sec": 2.0, "speed": 1.0, "muted": False, "volume": 1.0, "subtitle": {"text": "안녕", "position": "bottom", "size": "medium"}, "cut_ranges": [], "aspect_ratio": "16:9", "fill_mode": "blur", "quality": "standard"}
    spec2 = {"in_sec": 2.0, "out_sec": 4.0, "speed": 2.0, "muted": False, "volume": 1.0, "subtitle": None, "cut_ranges": [], "aspect_ratio": "16:9", "fill_mode": "blur", "quality": "standard"}

    p1 = warmup.prerender_sync(uid, row, spec1)
    p2 = warmup.prerender_sync(uid, row, spec2)
    assert p1 is not None and p1.exists()
    assert p2 is not None and p2.exists()

    # Endpoint returns cached=True on hit!
    r_hit = client.post(
        "/api/studio/prerender-segment",
        json={"media_id": mid, **spec1},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_hit.status_code == 200
    assert r_hit.json()["cached"] is True
    assert r_hit.json()["key"] == compute_segment_key(uid, mid, spec1)

    # Final render using both pre-rendered segments concats cleanly in sub-second!
    out_concat = tmp_path / "smart_concat.mp4"
    ver = render_studio_project(
        clips=[
            {"path": str(src), "prerendered_path": str(p1), "is_image": False, "in_sec": 0.0, "out_sec": 2.0, "speed": 1.0, "volume": 1.0, "muted": False, "transition": "cut", "transition_duration": 0.0, "subtitle": spec1["subtitle"]},
            {"path": str(src), "prerendered_path": str(p2), "is_image": False, "in_sec": 2.0, "out_sec": 4.0, "speed": 2.0, "volume": 1.0, "muted": False, "transition": "cut", "transition_duration": 0.0, "subtitle": None},
        ],
        audio_clips=[],
        aspect_ratio="16:9",
        fill_mode="blur",
        bgm_ducking=False,
        original_volume=1.0,
        bgm_volume=0.8,
        quality="standard",
        work_dir=tmp_path / "w_concat",
        out_path=out_concat,
    )
    assert out_concat.exists() and ver.size_bytes > 0
    # 2.0s @ 1x + 2.0s @ 2x = ~3.0s
    assert 2.5 <= ver.duration_sec <= 3.6

    # DELETE /api/studio/warmup wipes pre-rendered segment files too!
    r_del = client.delete("/api/studio/warmup", headers={"X-CSRF-Token": csrf})
    assert r_del.status_code == 200
    assert not p1.exists() and not p2.exists()


def test_m1_fast_cut_and_prerender_stitch_succeed_without_fallback(tmp_path):
    """M1: fast-cut and pre-render stitch return verified output instead of falling back."""
    from app.studio_render import _try_fast_cut_render, _try_prerender_concat

    # All-intra so stream-copy cuts that do not start on the first keyframe stay duration-accurate.
    src = tmp_path / "m1_src.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=4",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "1", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", "-shortest", str(src),
        ],
        check=True,
        capture_output=True,
    )
    probe = probe_media(src)

    one = [{
        "path": str(src), "is_image": False, "in_sec": 0.5, "out_sec": 3.5,
        "speed": 1.0, "volume": 1.0, "muted": False, "transition": "cut",
        "transition_duration": 0.0, "cut_ranges": [],
    }]
    out_one = tmp_path / "fast_one.mp4"
    ver_one = _try_fast_cut_render(
        clips=one, probes=[probe], work_dir=tmp_path / "w_one", out_path=out_one,
    )
    assert ver_one is not None, "single-segment fast-cut fell back"
    assert out_one.exists() and ver_one.size_bytes > 0

    two = [{
        "path": str(src), "is_image": False, "in_sec": 0.0, "out_sec": 4.0,
        "speed": 1.0, "volume": 1.0, "muted": False, "transition": "cut",
        "transition_duration": 0.0, "cut_ranges": [{"start": 1.5, "end": 2.5}],
    }]
    out_two = tmp_path / "fast_two.mp4"
    ver_two = _try_fast_cut_render(
        clips=two, probes=[probe], work_dir=tmp_path / "w_two", out_path=out_two,
    )
    assert ver_two is not None, "multi-segment fast-cut fell back"
    assert out_two.exists() and ver_two.size_bytes > 0

    seg_a = tmp_path / "seg_a.mp4"
    seg_b = tmp_path / "seg_b.mp4"
    for dst, start, end in ((seg_a, 0.0, 2.0), (seg_b, 2.0, 4.0)):
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", str(start), "-to", str(end),
             "-i", str(src), "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
             "-ar", "48000", "-ac", "2", str(dst)],
            check=True, capture_output=True,
        )
    out_st = tmp_path / "stitch.mp4"
    ver_st = _try_prerender_concat(
        clips=[
            {"prerendered_path": str(seg_a), "transition": "cut"},
            {"prerendered_path": str(seg_b), "transition": "cut"},
        ],
        audio_clips=[],
        bgm_ducking=False,
        original_volume=1.0,
        work_dir=tmp_path / "w_st",
        out_path=out_st,
    )
    assert ver_st is not None, "pre-render stitch fell back"
    assert out_st.exists() and ver_st.size_bytes > 0


def test_m2_clear_user_during_inflight_warmup_leaves_no_plaintext(vp_env, tmp_path):
    """M2: clear_user while warm-up waits on the semaphore must not resurrect plaintext."""
    import threading
    import time

    client = vp_env["client"]
    cfg = vp_env["settings"]
    csrf = login_client(client)
    mid = _upload_video(client, csrf, tmp_path, name="m2.mp4", duration=2.0)
    from app.db import db_conn
    with db_conn(cfg.db_path) as conn:
        row = dict(conn.execute(
            "SELECT id, owner_id, source_name, mime_type, video_asset_id FROM media_items WHERE id = ?",
            (mid,),
        ).fetchone())
    uid = int(row["owner_id"])
    warmup = client.app.state.studio_warmup

    held = []
    for _ in range(2):
        assert warmup._sem.acquire(timeout=2)
        held.append(True)

    done = threading.Event()

    def run():
        try:
            warmup.warm_sync(uid, row)
        finally:
            done.set()

    th = threading.Thread(target=run, daemon=True)
    th.start()
    time.sleep(0.15)
    warmup.clear_user(uid)
    for _ in held:
        warmup._sem.release()
    assert done.wait(8)
    th.join(timeout=2)

    assert warmup.get(uid, mid) is None
    udir = warmup._user_dir(uid)
    leftovers = [p for p in udir.rglob("*") if p.is_file()] if udir.exists() else []
    assert leftovers == [], leftovers
    assert uid not in warmup._entries or not warmup._entries.get(uid)
    assert uid not in warmup._segments or not warmup._segments.get(uid)


def test_m3_sweep_expires_segments_and_combined_byte_cap_evicts_lru(vp_env, tmp_path):
    """M3: sweep_expired unlinks expired segments; combined byte cap evicts LRU across both caches."""
    import time

    client = vp_env["client"]
    cfg = vp_env["settings"]
    csrf = login_client(client)
    mid = _upload_video(client, csrf, tmp_path, name="m3.mp4", duration=2.0)
    from app.db import db_conn
    with db_conn(cfg.db_path) as conn:
        row = dict(conn.execute(
            "SELECT id, owner_id, source_name, mime_type, video_asset_id FROM media_items WHERE id = ?",
            (mid,),
        ).fetchone())
    uid = int(row["owner_id"])
    warmup = client.app.state.studio_warmup
    spec = {
        "in_sec": 0.0, "out_sec": 2.0, "speed": 1.0, "muted": False, "volume": 1.0,
        "subtitle": None, "cut_ranges": [], "aspect_ratio": "16:9", "fill_mode": "blur",
        "quality": "standard",
    }
    seg = warmup.prerender_sync(uid, row, spec)
    assert seg is not None and seg.exists()
    with warmup._lock:
        smap = warmup._segments[uid]
        for key, (path, size, _ts) in list(smap.items()):
            smap[key] = (path, size, time.monotonic() - warmup._idle_ttl - 5)
    removed = warmup.sweep_expired()
    assert removed >= 1
    assert not seg.exists()

    entry = warmup.warm_sync(uid, row)
    assert entry is not None and entry.path.exists()
    seg2 = warmup.prerender_sync(uid, row, spec)
    assert seg2 is not None and seg2.exists()
    old_cap = warmup._max_bytes
    try:
        warmup._max_bytes = 1
        with warmup._lock:
            # Make the warmed source older than the segment so LRU drops the source first.
            emap = warmup._entries[uid]
            for key, e in list(emap.items()):
                e.last_used = time.monotonic() - 30
            warmup._evict_user_locked(uid)
        assert not entry.path.exists() or not seg2.exists()
        assert warmup._combined_bytes_locked(uid) <= 1 or (
            len(warmup._entries.get(uid, {})) + len(warmup._segments.get(uid, {})) == 0
        )
    finally:
        warmup._max_bytes = old_cap


def test_l1_prerender_segment_rejects_invalid_inputs(vp_env, tmp_path):
    """L1: invalid prerender-segment payloads return HTTP 422."""
    client = vp_env["client"]
    csrf = login_client(client)
    mid = _upload_video(client, csrf, tmp_path, name="l1.mp4", duration=2.0)
    base = {
        "media_id": mid,
        "in_sec": 0.0,
        "out_sec": 2.0,
        "speed": 1.0,
        "aspect_ratio": "16:9",
    }
    bad_payloads = [
        {**base, "subtitle": {"text": "x" * 50000, "position": "bottom", "size": "medium"}},
        {**base, "cut_ranges": [{"start": 1.5, "end": 0.5}]},
        {**base, "aspect_ratio": "999:1"},
    ]
    for payload in bad_payloads:
        res = client.post(
            "/api/studio/prerender-segment",
            json=payload,
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 422, (payload.get("aspect_ratio"), res.status_code, res.text[:300])

    for raw in (
        '{"media_id":"%s","in_sec":0,"out_sec":2,"speed":NaN,"aspect_ratio":"16:9"}' % mid,
        '{"media_id":"%s","in_sec":Infinity,"out_sec":2,"speed":1,"aspect_ratio":"16:9"}' % mid,
    ):
        res = client.post(
            "/api/studio/prerender-segment",
            content=raw,
            headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
        )
        assert res.status_code == 422, (raw, res.status_code, res.text[:300])

    ok = client.post(
        "/api/studio/prerender-segment",
        json={**base, "aspect_ratio": "source"},
        headers={"X-CSRF-Token": csrf},
    )
    assert ok.status_code == 200, ok.text


def test_l2_fast_paths_use_cancellable_runner():
    """L2: fast-cut and stitch invoke run_cancellable rather than subprocess.run."""
    import inspect
    from app import studio_render

    fast_src = inspect.getsource(studio_render._try_fast_cut_render)
    stitch_src = inspect.getsource(studio_render._try_prerender_concat)
    assert "subprocess.run(" not in fast_src
    assert "subprocess.run(" not in stitch_src
    assert fast_src.count("run_cancellable(") == 3
    assert stitch_src.count("run_cancellable(") == 1


def test_l3_leaving_studio_clears_warmup_uses_previous_view():
    """L3: navigation away from Studio compares the view before it is overwritten."""
    src = (Path(__file__).resolve().parents[1] / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert "var prevView = state.view;" in src
    assert 'prevView === "studio" && nextView !== "studio"' in src
    assert 'state.view === "studio" && nextView !== "studio"' not in src


def test_i1_warmup_uses_bounded_executor(vp_env):
    """I1: warm-up scheduling uses a bounded ThreadPoolExecutor."""
    import concurrent.futures

    warmup = vp_env["client"].app.state.studio_warmup
    assert isinstance(warmup._warmup_pool, concurrent.futures.ThreadPoolExecutor)
    from app.studio_warmup import MAX_CONCURRENT_WARMUPS
    assert warmup._warmup_pool._max_workers == MAX_CONCURRENT_WARMUPS


def test_ram_backed_shm_selection_and_cleanup(vp_env, monkeypatch, tmp_path):
    """Warm-up prefers /dev/shm when available, honors STUDIO_WARMUP_DIR, and removes the RAM dir."""
    import os
    from app.studio_warmup import StudioWarmupCache, select_warmup_root

    cfg = vp_env["settings"]
    monkeypatch.delenv("STUDIO_WARMUP_DIR", raising=False)
    chosen = select_warmup_root(cfg)
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK) and __import__("shutil").disk_usage(shm).free >= 512 * 1024 * 1024:
        assert str(chosen).startswith("/dev/shm/keepplay-ram-")
        assert chosen.parent.name.endswith(str(os.getpid()))
    else:
        assert chosen == cfg.tmp_dir / "studio-warmup"

    custom = tmp_path / "custom-warmup"
    monkeypatch.setenv("STUDIO_WARMUP_DIR", str(custom))
    assert select_warmup_root(cfg) == custom

    monkeypatch.delenv("STUDIO_WARMUP_DIR", raising=False)
    cache = StudioWarmupCache(cfg, vp_env["master_key"])
    root = cache.root_dir
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = root / "marker.bin"
    marker.write_bytes(b"x")
    cache.clear_all()
    assert not root.exists()
    cache.stop()


def test_ram_cache_cap_clamps_to_12g_and_honors_env(monkeypatch, tmp_path):
    """RAM cache cap is min(32 GiB, 50% of /dev/shm); disk fallback stays 2 GiB."""
    import shutil as _shutil
    from app import studio_warmup as sw

    monkeypatch.delenv("STUDIO_WARMUP_MAX_BYTES", raising=False)

    class Usage:
        def __init__(self, total, free=None):
            self.total = total
            self.free = total if free is None else free
            self.used = self.total - self.free

    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(128 * 1024**3))
    assert sw.compute_warmup_max_bytes(Path("/dev/shm/keepplay-warmup-1-1")) == 32 * 1024**3

    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(64 * 1024**3))
    assert sw.compute_warmup_max_bytes(Path("/dev/shm/keepplay-warmup-1-1")) == 32 * 1024**3

    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(1 * 1024**3))
    assert sw.compute_warmup_max_bytes(Path("/dev/shm/keepplay-warmup-1-1")) == 512 * 1024**2

    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(512 * 1024**2))
    assert sw.compute_warmup_max_bytes(Path("/dev/shm/keepplay-warmup-1-1")) == 256 * 1024**2

    assert sw.compute_warmup_max_bytes(tmp_path / "studio-warmup") == 2 * 1024**3

    monkeypatch.setenv("STUDIO_WARMUP_MAX_BYTES", str(3 * 1024**3))
    assert sw.compute_warmup_max_bytes(Path("/dev/shm/keepplay-warmup-1-1")) == 3 * 1024**3
    assert sw.compute_warmup_max_bytes(tmp_path / "studio-warmup") == 3 * 1024**3


def test_shm_free_space_guard_keeps_headroom(vp_env, monkeypatch):
    """Free-space guard refuses writes that would leave less than the shm headroom."""
    from app import studio_warmup as sw

    cache = vp_env["client"].app.state.studio_warmup
    cache._root_dir = Path("/dev/shm/keepplay-warmup-test-headroom")

    class Usage:
        def __init__(self, total, free):
            self.total = total
            self.free = free
            self.used = total - free

    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(1 * 1024**3, 600 * 1024**2))
    assert cache._has_free_disk(0) is True
    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(1 * 1024**3, 400 * 1024**2))
    assert cache._has_free_disk(0) is False

    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(32 * 1024**3, 1500 * 1024**2))
    assert cache._has_free_disk(0) is True
    monkeypatch.setattr(sw.shutil, "disk_usage", lambda _p: Usage(32 * 1024**3, 800 * 1024**2))
    assert cache._has_free_disk(0) is False
    cache.stop()
