"""KeepPlay v1.1.0 — seamless auto-saved Studio projects + persisted export jobs (다시 편집)."""

from __future__ import annotations

import time

import pytest
from pathlib import Path

from app.auth import create_user
from app.db import db_conn
from app.main import create_app
from tests.conftest import login_client


@pytest.fixture()
def client(vp_env):
    return vp_env["client"]

from tests.test_v110_studio import _make_video


def _upload(client, csrf: str, path: Path) -> str:
    with path.open("rb") as f:
        r = client.post(
            "/api/media/upload",
            files={"file": (path.name, f, "video/mp4")},
            headers={"X-CSRF-Token": csrf},
        )
    assert r.status_code in (200, 201), r.text
    data = r.json()
    item = data.get("item", data)
    return item["id"]


def _put_draft(client, csrf: str, state: dict) -> None:
    r = client.put("/api/v1/studio/draft", json={"draft": state}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200, r.text


def _project(title: str, media_id: str | None = None, subtitle: str = "") -> dict:
    clips = []
    if media_id:
        clips.append({
            "uid": "vc_1",
            "media_id": media_id,
            "title": "clip",
            "in_sec": 0,
            "out_sec": 1.5,
            "subtitle": {"text": subtitle, "position": "bottom", "size": "medium"},
        })
    return {"title": title, "aspectRatio": "9:16", "fillMode": "blur", "bgmDucking": True,
            "clips": clips, "audioClips": []}


def _wait_done(client, job_id: str) -> dict:
    for _ in range(200):
        st = client.get(f"/api/v1/studio/jobs/{job_id}").json()
        if st["status"] in ("done", "failed"):
            return st
        time.sleep(0.1)
    raise AssertionError("studio job did not finish")


def test_projects_autosave_switch_new_delete_and_idor(client):
    csrf = login_client(client)
    db_path = client.app.state.settings.db_path

    # Legacy draft save creates the first (active) project transparently.
    _put_draft(client, csrf, _project("첫 편집", "m1"))
    first = client.get("/api/v1/studio/draft").json()
    assert first["draft"]["title"] == "첫 편집"
    first_id = first["project_id"]

    # + 새 편집 keeps the previous project saved.
    r = client.post("/api/v1/studio/projects", json={}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 201, r.text
    second_id = r.json()["id"]
    assert second_id != first_id
    assert r.json()["state"]["clips"] == []
    # Clicking + 새 편집 again on a blank project does not pile up empty rows.
    again = client.post("/api/v1/studio/projects", json={}, headers={"X-CSRF-Token": csrf})
    assert again.json()["id"] == second_id

    _put_draft(client, csrf, _project("둘째 편집", "m1"))
    items = client.get("/api/v1/studio/projects").json()["items"]
    assert [it["id"] for it in items if it["is_active"]] == [second_id]
    titles = {it["id"]: it["title"] for it in items}
    assert titles[first_id] == "첫 편집" and titles[second_id] == "둘째 편집"

    # Switch back to the first project: draft API follows the active project.
    opened = client.get(f"/api/v1/studio/projects/{first_id}")
    assert opened.status_code == 200
    assert opened.json()["state"]["title"] == "첫 편집"
    assert client.get("/api/v1/studio/draft").json()["draft"]["title"] == "첫 편집"

    # Other users cannot read, activate, or delete this project.
    create_user(db_path, "bob_proj", "BobPass1234!", is_admin=False)
    csrf_bob = login_client(client, username="bob_proj", password="BobPass1234!")
    assert client.get(f"/api/v1/studio/projects/{first_id}").status_code == 404
    assert client.delete(f"/api/v1/studio/projects/{first_id}", headers={"X-CSRF-Token": csrf_bob}).status_code == 404
    assert client.get("/api/v1/studio/projects").json()["items"] == []

    csrf = login_client(client)
    assert client.get("/api/v1/studio/draft").json()["draft"]["title"] == "첫 편집"
    r_del = client.delete(f"/api/v1/studio/projects/{second_id}", headers={"X-CSRF-Token": csrf})
    assert r_del.status_code == 200
    ids = [it["id"] for it in client.get("/api/v1/studio/projects").json()["items"]]
    assert second_id not in ids and first_id in ids


def test_projects_payload_cap_and_count_cap(client):
    csrf = login_client(client)
    big = {"title": "big", "clips": [], "audioClips": [], "blob": "x" * (201 * 1024)}
    r = client.put("/api/v1/studio/draft", json={"draft": big}, headers={"X-CSRF-Token": csrf})
    assert r.status_code == 413
    r2 = client.post("/api/v1/studio/projects/from-state", json={"state": big}, headers={"X-CSRF-Token": csrf})
    assert r2.status_code == 413
    r3 = client.post(
        "/api/v1/studio/projects/from-state",
        content=b'{"state": {"title": "nan", "originalVolume": NaN}}',
        headers={"X-CSRF-Token": csrf, "Content-Type": "application/json"},
    )
    assert r3.status_code == 422

    for i in range(35):
        _put_draft(client, csrf, _project(f"p{i}", media_id=None) | {"clips": [{"media_id": "m", "uid": str(i)}]})
        client.post("/api/v1/studio/projects", json={}, headers={"X-CSRF-Token": csrf})
    items = client.get("/api/v1/studio/projects").json()["items"]
    assert len(items) <= 30, len(items)
    assert sum(1 for it in items if it["is_active"]) == 1


def test_legacy_draft_migrates_into_projects(client):
    csrf = login_client(client)
    db_path = client.app.state.settings.db_path
    with db_conn(db_path) as con:
        uid = con.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()[0]
        con.execute(
            "INSERT INTO studio_drafts (owner_id, draft_json, updated_at) VALUES (?, ?, ?)",
            (uid, '{"title": "예전 임시저장", "clips": [], "audioClips": []}', "2026-12-01T00:00:00+00:00"),
        )
    items = client.get("/api/v1/studio/projects").json()["items"]
    assert len(items) == 1 and items[0]["title"] == "예전 임시저장" and items[0]["is_active"]
    assert client.get("/api/v1/studio/draft").json()["draft"]["title"] == "예전 임시저장"


def test_export_job_snapshot_persists_across_restart(client, tmp_path):
    csrf = login_client(client)
    mid = _upload(client, csrf, _make_video(tmp_path / "snap.mp4", duration=2.0))
    snap = _project("가족 영상", mid, subtitle="자막 테스트")
    r = client.post(
        "/api/v1/studio/render",
        json={
            "title": "가족 영상",
            "clips": [{"media_id": mid, "out_sec": 1.5}],
            "aspect_ratio": "9:16",
            "project_snapshot": snap,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    st = _wait_done(client, job_id)
    assert st["status"] == "done", st

    jobs = client.get("/api/v1/studio/jobs").json()["items"]
    mine = [j for j in jobs if j["job_id"] == job_id]
    assert len(mine) == 1
    assert mine[0]["has_snapshot"] is True
    assert mine[0]["status"] == "done"
    assert mine[0]["output_media_id"] == st["result_media"]["id"]

    got = client.get(f"/api/v1/studio/jobs/{job_id}/snapshot").json()
    assert got["snapshot"]["clips"][0]["subtitle"]["text"] == "자막 테스트"
    assert got["snapshot"]["aspectRatio"] == "9:16"
    assert got["skipped_count"] == 0

    # Fresh app instance (simulated server restart): history + snapshot still there,
    # and polling the job no longer 404s.
    settings = client.app.state.settings
    fresh = create_app(settings=settings, master_key=client.app.state.master_key)
    from fastapi.testclient import TestClient

    with TestClient(fresh) as c2:
        csrf2 = login_client(c2)
        jobs2 = c2.get("/api/v1/studio/jobs").json()["items"]
        assert any(j["job_id"] == job_id and j["has_snapshot"] for j in jobs2)
        snap2 = c2.get(f"/api/v1/studio/jobs/{job_id}/snapshot").json()
        assert snap2["snapshot"] == got["snapshot"]
        polled = c2.get(f"/api/v1/studio/jobs/{job_id}")
        assert polled.status_code == 200 and polled.json()["status"] == "done"

        create_user(settings.db_path, "bob_jobs", "BobPass1234!", is_admin=False)
        login_client(c2, username="bob_jobs", password="BobPass1234!")
        assert c2.get(f"/api/v1/studio/jobs/{job_id}/snapshot").status_code == 404
        assert c2.get(f"/api/v1/studio/jobs/{job_id}").status_code == 404
        assert c2.get("/api/v1/studio/jobs").json()["items"] == []
        assert csrf2

    # Trashed media is skipped on restore, and counted.
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET deleted_at = '2026-12-26T00:00:00+00:00' WHERE id = ?", (mid,))
    skipped = client.get(f"/api/v1/studio/jobs/{job_id}/snapshot").json()
    assert skipped["skipped_count"] == 1
    assert skipped["snapshot"]["clips"] == []


def test_reedit_snapshot_becomes_new_project_and_keeps_previous(client, tmp_path):
    csrf = login_client(client)
    mid = _upload(client, csrf, _make_video(tmp_path / "re.mp4", duration=2.0))
    _put_draft(client, csrf, _project("작업 중이던 편집", mid))
    before = client.get("/api/v1/studio/draft").json()["project_id"]

    restored = _project("내보내기 당시", mid, subtitle="그때 자막")
    r = client.post(
        "/api/v1/studio/projects/from-state",
        json={"state": restored},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 201, r.text
    new_id = r.json()["id"]
    assert new_id != before
    items = {it["id"]: it for it in client.get("/api/v1/studio/projects").json()["items"]}
    assert items[before]["title"] == "작업 중이던 편집"
    assert items[new_id]["is_active"] is True
    assert client.get("/api/v1/studio/draft").json()["draft"]["clips"][0]["subtitle"]["text"] == "그때 자막"


# ===== Cancel + 편집 완료 preview + saved baseline (2-tier latest rule) =====

def _media_count(db_path) -> int:
    with db_conn(db_path) as con:
        return int(con.execute("SELECT COUNT(*) FROM media_items WHERE channel = '편집실'").fetchone()[0])


def _wait_status(client, job_id: str, statuses) -> dict:
    for _ in range(300):
        st = client.get(f"/api/v1/studio/jobs/{job_id}").json()
        if st["status"] in statuses:
            return st
        time.sleep(0.05)
    raise AssertionError(f"job did not reach {statuses}")


def test_cancel_stops_render_and_leaves_no_temp_or_orphans(client, tmp_path, monkeypatch):
    import threading

    from app import studio as studio_mod
    from app.studio_render import StudioRenderCanceled

    csrf = login_client(client)
    settings = client.app.state.settings
    mid = _upload(client, csrf, _make_video(tmp_path / "cancel.mp4", duration=2.0))
    started = threading.Event()

    def slow_render(**kwargs):
        started.set()
        should_cancel = kwargs.get("should_cancel")
        for _ in range(600):
            if should_cancel and should_cancel():
                raise StudioRenderCanceled()
            time.sleep(0.02)
        raise AssertionError("render was never canceled")

    monkeypatch.setattr(studio_mod, "render_studio_project", slow_render)
    assets_before = set(settings.vault_dir.rglob("*.lfme2"))
    r = client.post(
        "/api/v1/studio/render",
        json={"title": "취소 테스트", "clips": [{"media_id": mid}], "mode": "preview"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    assert started.wait(10)

    create_user(settings.db_path, "bob_cancel", "BobPass1234!", is_admin=False)
    csrf_bob = login_client(client, username="bob_cancel", password="BobPass1234!")
    assert client.post(f"/api/v1/studio/jobs/{job_id}/cancel", headers={"X-CSRF-Token": csrf_bob}).status_code == 404

    csrf = login_client(client)
    rc = client.post(f"/api/v1/studio/jobs/{job_id}/cancel", headers={"X-CSRF-Token": csrf})
    assert rc.status_code == 200, rc.text
    st = _wait_status(client, job_id, ("canceled", "done", "failed"))
    assert st["status"] == "canceled", st
    time.sleep(0.3)
    assert client.get(f"/api/v1/studio/jobs/{job_id}").json()["status"] == "canceled"
    listed = [j for j in client.get("/api/v1/studio/jobs").json()["items"] if j["job_id"] == job_id]
    assert listed and listed[0]["status"] == "canceled"

    tmp_dir = settings.tmp_dir
    leftovers = [p.name for p in tmp_dir.glob("vp-studio-*")] + [p.name for p in tmp_dir.glob("vp-stdl-*")] if tmp_dir.exists() else []
    assert leftovers == [], leftovers
    # No new encrypted output was written by the canceled job.
    assert set(settings.vault_dir.rglob("*.lfme2")) == assets_before
    assert _media_count(settings.db_path) == 0
    assert client.get(f"/api/v1/studio/jobs/{job_id}/preview").status_code == 404


def test_preview_does_not_save_until_quickview_save_and_baseline_rule(client, tmp_path):
    csrf = login_client(client)
    settings = client.app.state.settings
    mid = _upload(client, csrf, _make_video(tmp_path / "prev.mp4", duration=2.0))

    first = _project("새 편집 프로젝트", mid, subtitle="처음 자막")
    first["clips"][0]["title"] = "첫 클립 제목"
    _put_draft(client, csrf, first)
    project_id = client.get("/api/v1/studio/draft").json()["project_id"]

    r = client.post(
        "/api/v1/studio/render",
        json={"title": "새 편집 프로젝트", "clips": [{"media_id": mid, "out_sec": 1.5}],
              "mode": "preview", "project_snapshot": first},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202, r.text
    job_id = r.json()["job_id"]
    st = _wait_done(client, job_id)
    assert st["status"] == "done", st
    assert st["preview_url"]
    # Auto filename: default project title -> first clip title.
    assert st["title"] == "첫 클립 제목 (편집)"
    pv = client.get(st["preview_url"])
    assert pv.status_code == 200 and pv.headers["content-type"].startswith("video/mp4")
    # Preview alone does not save to the Library and does not set a baseline.
    assert _media_count(settings.db_path) == 0
    with db_conn(settings.db_path) as con:
        row = con.execute("SELECT saved_snapshot_json FROM studio_projects WHERE id = ?", (project_id,)).fetchone()
    assert row["saved_snapshot_json"] is None

    rs = client.post(f"/api/v1/studio/jobs/{job_id}/save", headers={"X-CSRF-Token": csrf})
    assert rs.status_code == 200, rs.text
    assert rs.json()["status"] == "saved"
    assert rs.json()["result_media"]["title"] == "첫 클립 제목 (편집)"
    assert _media_count(settings.db_path) == 1
    # Saving twice does not duplicate.
    client.post(f"/api/v1/studio/jobs/{job_id}/save", headers={"X-CSRF-Token": csrf})
    assert _media_count(settings.db_path) == 1

    # Not edited since save -> baseline is latest.
    snap = client.get(f"/api/v1/studio/jobs/{job_id}/snapshot").json()
    assert snap["source"] == "baseline"
    assert snap["snapshot"]["clips"][0]["subtitle"]["text"] == "처음 자막"

    # Edited after save -> latest auto-save wins.
    edited = _project("새 편집 프로젝트", mid, subtitle="수정한 자막")
    _put_draft(client, csrf, edited)
    snap2 = client.get(f"/api/v1/studio/jobs/{job_id}/snapshot").json()
    assert snap2["source"] == "autosave"
    assert snap2["snapshot"]["clips"][0]["subtitle"]["text"] == "수정한 자막"

    # Undo back to the saved state -> baseline again.
    _put_draft(client, csrf, first)
    assert client.get(f"/api/v1/studio/jobs/{job_id}/snapshot").json()["source"] == "baseline"

    # Other user cannot preview or save.
    create_user(settings.db_path, "bob_prev", "BobPass1234!", is_admin=False)
    csrf_bob = login_client(client, username="bob_prev", password="BobPass1234!")
    assert client.get(f"/api/v1/studio/jobs/{job_id}/preview").status_code == 404
    assert client.post(f"/api/v1/studio/jobs/{job_id}/save", headers={"X-CSRF-Token": csrf_bob}).status_code == 404


def test_custom_title_wins_for_auto_filename(client, tmp_path):
    csrf = login_client(client)
    mid = _upload(client, csrf, _make_video(tmp_path / "title.mp4", duration=1.5))
    r = client.post(
        "/api/v1/studio/render",
        json={"title": "우리 가족 여행", "clips": [{"media_id": mid}], "mode": "download"},
        headers={"X-CSRF-Token": csrf},
    )
    assert r.status_code == 202
    st = _wait_done(client, r.json()["job_id"])
    assert st["status"] == "done" and st["title"] == "우리 가족 여행 (편집)"
