"""v1.6.4 result verification: destructive actions ask first or offer undo.

Audit items: F002 F003 F004 F005 F006 F007 F009 F010 F011 K11 D01 D02 D03.
Each test checks the real outcome: a confirm dialog appears AND cancelling leaves
server state unchanged; an undo toast appears AND undo restores the records.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from app.auth import create_user
from verify119_helpers import (
    Api, _Server, _launch, _make_photo, answer_confirm, click_undo, confirm_visible,
    db_exec, db_rows, expect_confirm, login_ui, nav, owner_id, uid, undo_toast_visible,
    wait_until,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _seed_download(srv, owner: int, status: str, title: str) -> str:
    jid = uuid.uuid4().hex
    db_exec(
        srv,
        "INSERT INTO download_jobs (id, owner_id, url, preset, status, title, created_at, updated_at) "
        "VALUES (?, ?, ?, 'best', ?, ?, ?, ?)",
        (jid, owner, f"https://example.invalid/{title}", status, title, _now(), _now()),
    )
    return jid


def _dl_ids(srv, owner: int) -> set[str]:
    return {r["id"] for r in db_rows(srv, "SELECT id FROM download_jobs WHERE owner_id = ?", (owner,))}


def _open_downloads(page):
    nav(page, "nav-downloads")
    page.wait_for_selector('[data-testid="nav-downloads"].active, [data-testid="nav-downloads"][aria-current]', timeout=5000)


def _upload_photo(api: Api, tmp_path: Path, name: str) -> str:
    p = tmp_path / f"{name}.png"
    _make_photo(p)
    return api.upload(p, "image/png")


def _seed_person(srv, owner: int, media_id: str, name: str) -> tuple[str, str]:
    import numpy as np
    from app.face_engine import pack_embedding
    pid, fid = uuid.uuid4().hex, uuid.uuid4().hex
    vec = np.random.default_rng(abs(hash(name)) % (2**32)).normal(size=512)
    now = _now()
    db_exec(srv, "INSERT INTO people (id, owner_id, name, cover_face_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (pid, owner, name, fid, now, now))
    db_exec(srv,
            "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h, score, embedding, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 0.2, 0.2, 0.3, 0.3, 0.99, ?, ?, ?)",
            (fid, media_id, owner, pid, pack_embedding(vec), now, now))
    return pid, fid


# ── F002 / F003: people reset asks first ─────────────────────────────────────

def _people_state(srv, owner):
    return (
        db_rows(srv, "SELECT COUNT(*) c FROM people WHERE owner_id = ?", (owner,))[0]["c"],
        db_rows(srv, "SELECT COUNT(*) c FROM media_faces WHERE owner_id = ?", (owner,))[0]["c"],
    )


@pytest.mark.parametrize("nav_id,btn,item", [
    ("nav-people", "people-reset", "F002"),
    ("nav-ai-settings", "ai-reset-faces", "F003"),
])
def test_people_reset_asks_confirmation_first(tmp_path: Path, nav_id: str, btn: str, item: str) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        mid = _upload_photo(api, tmp_path, uid("reset"))
        _seed_person(srv, owner, mid, uid("person"))
        before = _people_state(srv, owner)
        assert before == (1, 1)

        nav(page, nav_id)
        page.locator(f'[data-testid="{btn}"]').click()
        expect_confirm(page)
        assert _people_state(srv, owner) == before, f"{item}: reset ran before confirmation"
        answer_confirm(page, ok=False)
        page.wait_for_load_state("networkidle")
        assert _people_state(srv, owner) == before, f"{item}: cancel still reset people"
        browser.close()


# ── F004 F005 F006 F011 / K11 D02: download record cleanup offers undo ───────

DOWNLOAD_CASES = [
    # item, statuses seeded, button selector, target status removed
    ("F004", ["done", "done", "failed"], '[data-testid="btn-dlcleardone"]', "done"),
    ("F005", ["failed", "canceled", "done"], '[data-testid="btn-dlclearfailed"]', "failed"),
]


@pytest.mark.ui_v164
@pytest.mark.parametrize("item,statuses,btn,removed", DOWNLOAD_CASES)
def test_download_clear_offers_undo(tmp_path: Path, item, statuses, btn, removed) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        owner = owner_id(srv)
        seeded = {s: [] for s in set(statuses)}
        for s in statuses:
            seeded[s].append(_seed_download(srv, owner, s, uid(s)))
        before = _dl_ids(srv, owner)
        _open_downloads(page)
        page.locator(btn).click()
        page.locator('[data-testid="toast-undo"]').last.wait_for(state="visible", timeout=5000)
        # Before the undo window ends nothing is deleted on the server.
        assert _dl_ids(srv, owner) == before, f"{item}: records deleted before undo window"
        click_undo(page)
        page.locator('[data-testid="toast-undo"]').wait_for(state="detached", timeout=5000)
        assert _dl_ids(srv, owner) == before, f"{item}: undo did not keep records"

        # Second run: let the undo window expire; only the targeted records go away.
        page.locator(btn).click()
        toast = page.locator('[data-testid="toast-undo"]').last
        toast.wait_for(state="visible", timeout=5000)
        gone = set(seeded.get(removed, []))
        if removed == "failed":
            gone |= set(seeded.get("canceled", []))
        wait_until(page, lambda: _dl_ids(srv, owner) == before - gone, timeout=12,
                   what=f"{item}: commit removes only {removed} records")
        browser.close()


def _row_action(page, title: str, label: str):
    row = page.locator(".dl-job-row").filter(has_text=title).first
    row.wait_for(state="visible", timeout=8000)
    row.hover()
    btn = row.locator(f'button[title="{label}"], button[aria-label="{label}"], button:has-text("{label}")').first
    btn.click()


@pytest.mark.ui_v164
@pytest.mark.parametrize("item,status,label", [
    ("F006", "done", "기록 삭제"),
    ("F011", "paused", "취소"),
])
def test_download_row_delete_or_cancel_offers_undo(tmp_path: Path, item, status, label) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        owner = owner_id(srv)
        target_title = uid("target")
        target = _seed_download(srv, owner, status, target_title)
        other = _seed_download(srv, owner, "done", uid("other"))
        _open_downloads(page)
        _row_action(page, target_title, label)
        page.locator('[data-testid="toast-undo"]').last.wait_for(state="visible", timeout=5000)
        click_undo(page)
        page.locator('[data-testid="toast-undo"]').wait_for(state="detached", timeout=5000)
        rows = {r["id"]: r["status"] for r in db_rows(srv, "SELECT id, status FROM download_jobs WHERE owner_id = ?", (owner,))}
        assert rows.get(target) == status, f"{item}: undo did not restore {status} record: {rows}"
        assert other in rows

        _row_action(page, target_title, label)
        page.locator('[data-testid="toast-undo"]').last.wait_for(state="visible", timeout=5000)

        def committed():
            r = db_rows(srv, "SELECT status FROM download_jobs WHERE id = ?", (target,))
            if item == "F006":
                return not r
            return bool(r) and r[0]["status"] == "canceled"
        wait_until(page, committed, timeout=12, what=f"{item}: action commits after undo window")
        assert db_rows(srv, "SELECT id FROM download_jobs WHERE id = ?", (other,)), "other record touched"
        browser.close()


# ── F007 / D01: collection delete asks first ─────────────────────────────────

def test_collection_delete_asks_confirmation(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        mid = _upload_photo(api, tmp_path, uid("col"))
        col = api.post("/api/collections", {"name": uid("collection")})
        cid = col.get("id") or col["collection"]["id"]
        api.post(f"/api/collections/{cid}/items", {"media_id": mid})

        def exists():
            return bool(db_rows(srv, "SELECT id FROM collections WHERE id = ?", (cid,)))

        nav(page, "nav-collections")
        card = page.locator(f'.col-card[data-collection-id="{cid}"]')
        card.wait_for(state="visible", timeout=8000)
        card.hover()
        card.locator(".col-del-btn").click()
        expect_confirm(page)
        answer_confirm(page, ok=False)
        assert exists(), "F007: cancel deleted the collection"

        card.hover()
        card.locator(".col-del-btn").click()
        expect_confirm(page)
        answer_confirm(page, ok=True)
        wait_until(page, lambda: not exists(), what="F007: confirmed delete removes collection")
        assert mid in api.media_ids(), "F007: collection delete removed the media itself"
        browser.close()


# ── F009 / D01: user deactivation asks first ─────────────────────────────────

def test_admin_deactivate_user_asks_confirmation(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        uname = uid("user").replace("_", "")
        create_user(srv.app.state.settings.db_path, uname, "Password123!", is_admin=False)

        def active():
            return db_rows(srv, "SELECT is_active FROM users WHERE username = ?", (uname,))[0]["is_active"]

        nav(page, "nav-admin")
        row = page.locator("tr, .admin-user-row, li").filter(has_text=uname).last
        row.wait_for(state="visible", timeout=8000)
        row.get_by_role("button", name="비활성화").click()
        expect_confirm(page)
        answer_confirm(page, ok=False)
        assert active() == 1, "F009: cancel deactivated the user"
        row.get_by_role("button", name="비활성화").click()
        expect_confirm(page)
        answer_confirm(page, ok=True)
        wait_until(page, lambda: active() == 0, what="F009: confirmed deactivation")
        browser.close()


# ── F010 / D01: person merge asks first ──────────────────────────────────────

def test_person_merge_asks_confirmation(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        m1 = _upload_photo(api, tmp_path, uid("pa"))
        m2 = _upload_photo(api, tmp_path, uid("pb"))
        a_name, b_name = uid("Alice"), uid("Bob")
        pa, _ = _seed_person(srv, owner, m1, a_name)
        pb, _ = _seed_person(srv, owner, m2, b_name)
        from test_v164_verify_people_search import ensure_visible
        ensure_visible(srv, owner, m1, pa)
        ensure_visible(srv, owner, m2, pb)

        def people_ids():
            return {r["id"] for r in db_rows(srv, "SELECT id FROM people WHERE owner_id = ?", (owner,))}

        nav(page, "nav-people")
        card = page.locator(f'.kp-person-card[data-person-id="{pa}"]').first
        card.wait_for(state="visible", timeout=8000)
        card.click()
        page.locator('[data-testid="btn-persondetailactions"]').click()
        page.locator(".kp-pop-merge-list .kp-pop-list-item").first.click()
        expect_confirm(page)
        answer_confirm(page, ok=False)
        assert people_ids() == {pa, pb}, "F010: cancel merged people"

        page.locator('[data-testid="btn-persondetailactions"]').click()
        page.locator(".kp-pop-merge-list .kp-pop-list-item").first.click()
        expect_confirm(page)
        answer_confirm(page, ok=True)
        wait_until(page, lambda: len(people_ids()) == 1, what="F010: confirmed merge")
        faces = db_rows(srv, "SELECT DISTINCT person_id FROM media_faces WHERE owner_id = ?", (owner,))
        assert len(faces) == 1 and faces[0]["person_id"] in people_ids(), "F010: faces not moved to merged person"
        browser.close()
