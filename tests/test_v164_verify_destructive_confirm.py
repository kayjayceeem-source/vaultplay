"""v1.6.4 result verification: permanent deletion and project deletion ask first.

Audit items: K11 (permanent delete, empty trash), D01 (project delete).
Only synthetic media in an isolated mock server is deleted.
"""
from __future__ import annotations

from pathlib import Path

from playwright.sync_api import sync_playwright

from test_v164_verify_filters import reload_app, up_photo
from verify119_helpers import (
    _Server, _launch, answer_confirm, db_rows, expect_confirm, login_ui, nav, uid, wait_cards, wait_until,
)


def media_state(srv):
    return {
        r["id"]: ("trash" if r["deleted_at"] else "live")
        for r in db_rows(srv, "SELECT id, deleted_at FROM media_items")
    }


def test_k11_permanent_delete_and_empty_trash_ask_first(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        kept, first, second = [up_photo(api, tmp_path, uid("del"), size="64x64") for _ in range(3)]
        for mid in (first, second):
            api.delete(f"/api/media/{mid}")
        initial = {kept: "live", first: "trash", second: "trash"}
        reload_app(page)
        nav(page, "nav-trash")
        wait_cards(page, [first, second], grid="#trashGrid")

        def open_permanent_delete(mid):
            page.locator(f'#trashGrid [data-media-id="{mid}"]').click(button="right")
            page.locator('[data-testid="trash-card-menu"]').get_by_text("영구 삭제", exact=True).click()
            expect_confirm(page)

        open_permanent_delete(first)
        answer_confirm(page, False)
        assert media_state(srv) == initial, "K11: canceling permanent delete changed media"

        open_permanent_delete(first)
        answer_confirm(page, True)
        wait_until(page, lambda: first not in media_state(srv), what="K11 confirmed permanent delete")
        assert media_state(srv) == {kept: "live", second: "trash"}
        wait_cards(page, [second], grid="#trashGrid")

        empty = page.locator('[data-testid="trash-empty-btn"]')
        empty.click()
        expect_confirm(page)
        answer_confirm(page, False)
        assert media_state(srv) == {kept: "live", second: "trash"}, "K11: canceling empty trash changed media"

        empty.click()
        expect_confirm(page)
        answer_confirm(page, True)
        wait_until(page, lambda: media_state(srv) == {kept: "live"}, what="K11 confirmed empty trash")
        wait_cards(page, [], grid="#trashGrid")
        assert api.media_ids() == [kept], "K11: emptying trash removed a library item"
        browser.close()


def test_d01_project_delete_asks_first(tmp_path: Path) -> None:
    from test_v164_verify_studio import open_studio_with, upload_photo

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        photo = upload_photo(api, tmp_path, uid("proj"))
        reload_app(page)
        open_studio_with(page, [photo])
        wait_until(page, lambda: db_rows(srv, "SELECT id FROM studio_projects"), what="project saved")
        nav(page, "nav-library")
        nav(page, "nav-studio")
        page.locator("#stBackToProjectsBtn").click()
        card = page.locator(".st-proj-card, .st-proj-row").first
        card.wait_for(state="visible", timeout=10000)
        projects = db_rows(srv, "SELECT id FROM studio_projects")
        delete = card.get_by_role("button", name="삭제", exact=True)

        delete.click()
        expect_confirm(page)
        answer_confirm(page, False)
        assert db_rows(srv, "SELECT id FROM studio_projects") == projects, "D01: cancel deleted the project"
        assert card.is_visible()

        delete.click()
        expect_confirm(page)
        answer_confirm(page, True)
        wait_until(page, lambda: not db_rows(srv, "SELECT id FROM studio_projects"),
                   what="D01 confirmed project deletion")
        card.wait_for(state="hidden", timeout=10000)
        assert api.media_ids() == [photo], "D01: deleting a project removed its source media"
        browser.close()
