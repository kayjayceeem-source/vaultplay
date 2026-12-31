"""Review L1/L2/I3/I4: backup cleanup, rescan failure retry, configured ffmpeg only, private pieces."""

from __future__ import annotations

import stat
import subprocess
from pathlib import Path

from app import audio_extract
from app.db import db_conn
from app.editor_ffmpeg import EditParams
from app.ffmpeg_bin import ffmpeg_bin
from app.smart_cut import try_smart_cut
from app.video_face_backup import backup_video_faces, prune_old_backups
from test_v171_video_face_backup import _face, _media, _person, _unit


def _count(db, sql, args=()):
    with db_conn(db) as con:
        return int(con.execute(sql, args).fetchone()[0])


def _backed_up_video(db, owner):
    with db_conn(db) as con:
        mid = _media(con, owner)
        pid = _person(con, owner, "Ann")
        _face(con, owner, mid, pid, _unit(1))
    assert backup_video_faces(db, owner, mid) == 1
    return mid


def test_purge_media_removes_face_backup_rows(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    mid = _backed_up_video(db, owner)
    vp_env["app"].state.ai_engine.purge_media(owner, mid)
    assert _count(db, "SELECT COUNT(*) FROM media_faces_backup_v171 WHERE media_id = ?", (mid,)) == 0


def test_reset_and_purge_owner_remove_backup_and_suggestion_state(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    engine = vp_env["app"].state.ai_engine
    _backed_up_video(db, owner)
    with db_conn(db) as con:
        con.execute("INSERT INTO people_suggestion_state(owner_id) VALUES (?) ON CONFLICT(owner_id) DO NOTHING", (owner,))
    engine.reset_owner_faces(owner)
    assert _count(db, "SELECT COUNT(*) FROM media_faces_backup_v171 WHERE owner_id = ?", (owner,)) == 0
    assert _count(db, "SELECT COUNT(*) FROM people_suggestion_state WHERE owner_id = ?", (owner,)) == 0

    _backed_up_video(db, owner)
    with db_conn(db) as con:
        con.execute("INSERT INTO people_suggestion_state(owner_id) VALUES (?) ON CONFLICT(owner_id) DO NOTHING", (owner,))
    engine.purge_owner(owner)
    assert _count(db, "SELECT COUNT(*) FROM media_faces_backup_v171 WHERE owner_id = ?", (owner,)) == 0
    assert _count(db, "SELECT COUNT(*) FROM people_suggestion_state WHERE owner_id = ?", (owner,)) == 0


def test_old_backups_are_pruned(vp_env):
    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    old = _backed_up_video(db, owner)
    fresh = _backed_up_video(db, owner)
    with db_conn(db) as con:
        con.execute("UPDATE media_faces_backup_v171 SET backed_up_at = datetime('now', '-30 days') WHERE media_id = ?", (old,))
    assert prune_old_backups(db) == 1
    assert _count(db, "SELECT COUNT(*) FROM media_faces_backup_v171 WHERE media_id = ?", (fresh,)) == 1


def test_failed_rescan_keeps_rule_and_stops_after_cap(vp_env, monkeypatch):
    from test_v150_ui_kit_and_refactor import _upload_photos

    db, owner = vp_env["settings"].db_path, vp_env["user_id"]
    _, ids = _upload_photos(vp_env, Path(db).parent, 1)
    mid = ids[0]
    with db_conn(db) as con:
        con.execute(
            "UPDATE media_items SET mime_type = 'video/mp4', face_scanned_at = '2026-01-01', video_face_rule = 0 WHERE id = ?",
            (mid,),
        )
    engine = vp_env["app"].state.ai_engine

    def boom(owner_id, media_id):
        raise RuntimeError("temporary failure")

    monkeypatch.setattr(engine, "_rescan_video_preserving_manual", boom)
    engine.backfill_video_faces(owner)
    with db_conn(db) as con:
        row = con.execute("SELECT video_face_rule, video_face_failures FROM media_items WHERE id = ?", (mid,)).fetchone()
    assert int(row["video_face_rule"]) == 0
    assert int(row["video_face_failures"]) == 1
    engine.backfill_video_faces(owner)
    engine.backfill_video_faces(owner)
    with db_conn(db) as con:
        row = con.execute("SELECT video_face_rule, video_face_failures FROM media_items WHERE id = ?", (mid,)).fetchone()
    assert int(row["video_face_failures"]) == 3
    assert int(row["video_face_rule"]) == 1


def test_mp3_ffmpeg_uses_only_configured_binary(monkeypatch, tmp_path):
    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    fake = fake_dir / "ffmpeg"
    fake.write_text("#!/bin/sh\ntouch " + str(tmp_path / "ran") + "\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_dir))
    monkeypatch.setenv("VAULTPLAY_FFMPEG_BIN", "/usr/bin/ffmpeg")
    monkeypatch.setattr(audio_extract, "_MP3_FFMPEG_BIN", None)
    assert audio_extract.resolve_mp3_ffmpeg() == "/usr/bin/ffmpeg"
    assert not (tmp_path / "ran").exists()


def test_smart_cut_pieces_are_private(tmp_path, monkeypatch):
    src = tmp_path / "src.mp4"
    subprocess.run(
        [ffmpeg_bin(), "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=30",
         "-t", "8", "-c:v", "libx264", "-preset", "veryfast", "-g", "30", "-pix_fmt", "yuv420p", str(src)],
        check=True,
    )
    from app import smart_cut

    modes = []
    real = smart_cut.restrict_piece_permissions

    def spy(work: Path) -> None:
        real(work)
        for piece in work.iterdir():
            modes.append(stat.S_IMODE(piece.stat().st_mode))

    monkeypatch.setattr(smart_cut, "restrict_piece_permissions", spy)
    params = EditParams(trim_start=1.5, trim_end=6.5, trim_mode="accurate")
    assert try_smart_cut(src, tmp_path / "out.mp4", params, ffmpeg_threads=2, timeout=120)
    assert modes and all(m == 0o600 for m in modes), modes
