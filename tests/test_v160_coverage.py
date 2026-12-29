"""v1.6.0 coverage checks for audit findings that were still open before deploy."""
from pathlib import Path

from app.db import db_conn

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app" / "static"


def _login(env):
    r = env["client"].post("/api/auth/login", json={"username": env["username"], "password": env["password"]})
    assert r.status_code == 200
    return {"X-CSRF-Token": r.json()["csrf_token"]}


def _insert_media(con, uid, mid, title):
    con.execute(
        "INSERT INTO media_items (id, owner_id, title, source_name, mime_type, width, height, duration_sec, plain_size, "
        "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at) "
        "VALUES (?, ?, ?, 'a.mp4', 'video/mp4', 640, 360, 5.0, 1000, 'va', 'ta', 'pa', '2026-12-28T12:00:00Z', '2026-12-28T12:00:00Z')",
        (mid, uid, title),
    )


def test_tag_filter_matches_hash_search_case_insensitively(vp_env):
    """F089: '#Travel' search and the 'travel' tag filter return the same items."""
    _login(vp_env)
    client = vp_env["client"]
    uid = vp_env["user_id"]
    with db_conn(vp_env["settings"].db_path) as con:
        _insert_media(con, uid, "m_tag", "Tagged clip")
        con.execute("INSERT INTO tags (owner_id, name) VALUES (?, 'Travel')", (uid,))
        tag_id = con.execute("SELECT id FROM tags WHERE owner_id = ? AND name = 'Travel'", (uid,)).fetchone()[0]
        con.execute("INSERT INTO media_tags (media_id, tag_id) VALUES ('m_tag', ?)", (tag_id,))

    by_lower = client.get("/api/media", params={"tag": "travel"})
    by_hash = client.get("/api/media", params={"tag": "#Travel"})
    assert by_lower.status_code == 200 and by_hash.status_code == 200
    assert {i["id"] for i in by_lower.json()["items"]} == {"m_tag"}
    assert {i["id"] for i in by_hash.json()["items"]} == {"m_tag"}


def test_studio_project_rename_persists(vp_env):
    """F052: renaming a studio project from the list is saved."""
    csrf = _login(vp_env)
    client = vp_env["client"]
    created = client.post("/api/v1/studio/projects", json={"title": "Old name"}, headers=csrf)
    if created.status_code not in (200, 201):
        created = client.post("/api/v1/studio/projects/from-state", json={"state": {"clips": []}, "title": "Old name"}, headers=csrf)
    assert created.status_code in (200, 201), created.text
    body = created.json()
    pid = body.get("id") or (body.get("project") or {}).get("id")
    renamed = client.patch(f"/api/v1/studio/projects/{pid}", json={"title": "New name"}, headers=csrf)
    assert renamed.status_code == 200, renamed.text
    listed = client.get("/api/v1/studio/projects").json()["items"]
    assert any(p["id"] == pid and p["title"] == "New name" for p in listed)


def test_destructive_actions_ask_or_offer_undo():
    """F001-F011: permanent delete, trash empty, people reset/merge confirm; download cleanup undo."""
    app_js = (STATIC / "app.js").read_text(encoding="utf-8")
    people = (STATIC / "people.js").read_text(encoding="utf-8")
    ai = (STATIC / "ai-settings.js").read_text(encoding="utf-8")
    downloads = (STATIC / "downloads.js").read_text(encoding="utf-8")
    assert "onPermanentDelete" in app_js and "confirmDialog" in app_js
    assert "confirmEmptyTrash" in app_js
    assert "confirmDialog" in people and "인물 병합" in people
    assert "confirmDialog" in ai
    assert "scheduleUndoableDownloadAction" in downloads


def test_viewer_navigation_original_view_and_theme_hooks():
    """F030, F062, F134 and data-testid hooks used by the requested checks."""
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    ql = (STATIC / "quicklook.js").read_text(encoding="utf-8")
    css = (STATIC / "styles.css").read_text(encoding="utf-8")
    assert 'id="qlVideoNext"' in html and 'id="qlVideoPrev"' in html
    assert "stepLibraryMedia" in ql
    assert "photoEdBackBtn" in html
    assert 'html[data-theme="light"] .ql-viewport' in css
    assert 'data-testid="people-reset"' in html
    assert 'trash-permanent-delete' in (STATIC / "views.js").read_text(encoding="utf-8")
    assert "readableDownloadTitle" in (STATIC / "downloads.js").read_text(encoding="utf-8")
    assert "dlPauseAllBtn" in html
    pause_at = html.index('id="dlPauseAllBtn"')
    active_at = html.index('id="dlActiveSection"')
    # v1.6.1 B8: '전체 일시정지' lives in the always-visible global controls, outside the
    # active-downloads section which is hidden when nothing is downloading.
    controls_at = html.index('id="dlGlobalControls"')
    assert controls_at < pause_at < active_at
