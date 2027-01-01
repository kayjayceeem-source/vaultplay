"""Real browser clicks and visible UI changes driven by per-user push events."""
import io
import re
from urllib.parse import urlparse

import pytest
from PIL import Image

from app.auth import create_user
from app.db import db_conn
from test_v161_d_behavior_extra import _Server, _launch


@pytest.fixture
def ui(tmp_path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        db = tmp_path / "vaultplay.db"
        other = create_user(db, "other", "Password123!")
        blocked = {"sse": False}

        original = srv.app.middleware_stack

        async def disconnect_control(scope, receive, send):
            if blocked["sse"] and scope["type"] == "http" and scope["path"] == "/api/v1/events":
                from starlette.responses import Response
                await Response(status_code=503)(scope, receive, send)
                return
            await original(scope, receive, send)

        srv.app.middleware_stack = disconnect_control

        browser = _launch(p)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors, requests = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("request", lambda r: requests.append((r.method, urlparse(r.url).path, r.url)))
            login = page.request.post(srv.base + "/api/auth/login",
                                      data={"username": "tester", "password": "Password123!"})
            assert login.ok
            csrf = login.json()["csrf_token"]

            def upload():
                image = io.BytesIO()
                import uuid
                raw = uuid.uuid4().bytes
                Image.new("RGB", (32, 32), tuple(raw[:3])).save(image, format="PNG")
                response = page.request.post(
                    srv.base + "/api/media/upload",
                    headers={"X-CSRF-Token": csrf},
                    multipart={"file": {"name": uuid.uuid4().hex + ".png", "mimeType": "image/png",
                                        "buffer": image.getvalue()}},
                )
                assert response.ok, response.text()
                return response.json()["item"]["id"]

            def sql(query, args=()):
                with db_conn(db) as con:
                    return con.execute(query, args).fetchall()

            owner = sql("SELECT id FROM users WHERE username='tester'")[0][0]
            initial = upload()
            sql("UPDATE media_items SET title='Initial card' WHERE id=?", (initial,))
            page.goto(srv.base + "/")
            page.wait_for_function("() => window.VP_EVENTS && VP_EVENTS.isConnected()")
            page.locator(f'#mediaGrid [data-media-id="{initial}"]').wait_for()
            page.wait_for_function("() => !document.getElementById('mediaGrid').classList.contains('is-loading')")
            page.evaluate("""() => {
              window.__received = [];
              VP_EVENTS.subscribe(e => window.__received.push({type:e.type, user:e.user_id, id:e.entity_id}));
            }""")
            yield dict(page=page, srv=srv, sql=sql, owner=owner, other=other, initial=initial,
                       upload=upload, requests=requests, blocked=blocked, errors=errors)
            assert not errors, errors
        finally:
            browser.close()


def lists(ui):
    return [r for r in ui["requests"] if r[0] == "GET" and r[1] in ("/api/v1/media", "/api/media")]


def test_pushed_media_storage_and_collections_patch_existing_view(ui):
    from playwright.sync_api import expect

    page, sql = ui["page"], ui["sql"]
    initial = ui["initial"]
    card = page.locator(f'#mediaGrid [data-media-id="{initial}"]')
    card.evaluate("(el) => window.__untouched = el")
    before = len(lists(ui))

    added = ui["upload"]()
    added_card = page.locator(f'#mediaGrid [data-media-id="{added}"]')
    expect(added_card).to_be_visible()

    sql("UPDATE media_items SET title='Renamed by push' WHERE id=?", (added,))
    page.wait_for_function("""id => {
      const c=document.querySelector('#mediaGrid [data-media-id="'+id+'"]');
      return c && c.outerHTML.includes('Renamed by push');
    }""", arg=added)

    sql("INSERT OR REPLACE INTO user_quotas(user_id,quota_bytes,updated_at) VALUES (?,?,datetime('now'))",
        (ui["owner"], 2 * 1024 ** 3))
    expect(page.locator("#sidebarQuotaText")).to_contain_text("2")
    expect(page.locator("#sidebarQuotaText")).to_contain_text("/")

    page.click('.sidebar .nav-item[data-view="collections"]')
    collections = page.locator("#collectionsView")
    expect(collections).to_be_visible()
    sql("INSERT INTO collections(id,owner_id,name,created_at) VALUES ('collection-push',?,'Pushed collection',datetime('now'))",
        (ui["owner"],))
    expect(collections).to_contain_text("Pushed collection")
    sql("UPDATE collections SET name='Renamed collection' WHERE id='collection-push'")
    expect(collections).to_contain_text("Renamed collection")
    sql("DELETE FROM collections WHERE id='collection-push'")
    expect(collections).not_to_contain_text("Renamed collection")

    page.click('.sidebar .nav-item[data-view="library"]')
    expect(card).to_be_visible()
    expect(page.locator("#mediaGrid")).not_to_have_class(re.compile(r"\bis-loading\b"))
    card.evaluate("(el) => window.__untouched = el")
    before = len(lists(ui))

    sql("UPDATE media_items SET deleted_at=datetime('now') WHERE id=?", (added,))
    expect(added_card).to_have_count(0)
    sql("UPDATE media_items SET deleted_at=NULL WHERE id=?", (added,))
    expect(added_card).to_be_visible()

    assert card.evaluate("(el) => el === window.__untouched")
    assert len(lists(ui)) == before
    expect(page.locator("#mediaGrid")).not_to_have_class(re.compile(r"\bis-loading\b"))

    sql("UPDATE media_items SET deleted_at=datetime('now') WHERE id=?", (added,))
    expect(added_card).to_have_count(0)
    page.click('.sidebar .nav-item[data-view="trash"]')
    trash = page.locator(f'#trashGrid [data-media-id="{added}"]')
    expect(trash).to_have_count(1)
    sql("DELETE FROM media_items WHERE id=?", (added,))
    expect(trash).to_have_count(0)
    sql("UPDATE media_items SET deleted_at=datetime('now') WHERE id=?", (initial,))
    expect(page.locator(f'#trashGrid [data-media-id="{initial}"]')).to_have_count(1)
    sql("UPDATE media_items SET deleted_at=NULL WHERE id=?", (initial,))
    expect(page.locator(f'#trashGrid [data-media-id="{initial}"]')).to_have_count(0)

    page.click('.sidebar .nav-item[data-view="library"]')
    expect(card).to_be_visible()
    card.click()
    page.wait_for_function("() => [...document.querySelectorAll('img')].some(i => i.complete && i.naturalWidth > 0)")


def test_pushed_downloads_jobs_and_people(ui):
    from playwright.sync_api import expect

    page, sql, owner = ui["page"], ui["sql"], ui["owner"]
    page.click('.sidebar .nav-item[data-view="downloads"]')
    sql("""INSERT INTO download_jobs(id,owner_id,url,status,title,wake_at,created_at,updated_at)
           VALUES ('push-download',?,'https://example.invalid/v','sleeping','Pushed sleeping download',
                   datetime('now','+1 day'),datetime('now'),datetime('now'))""", (owner,))
    row = page.locator('#dlQueueList [data-download-id="push-download"]')
    expect(row).to_contain_text("Pushed sleeping download")
    sql("UPDATE download_jobs SET title='Updated sleeping download' WHERE id='push-download'")
    expect(row).to_contain_text("Updated sleeping download")
    sql("DELETE FROM download_jobs WHERE id='push-download'")
    expect(row).to_have_count(0)

    page.click('.sidebar .nav-item[data-view="people"]')
    sql("""INSERT INTO people(id,owner_id,name,created_at,updated_at)
           VALUES ('person-push',?,'Pushed person',datetime('now'),datetime('now'))""", (owner,))
    sql("""INSERT INTO media_faces(id,media_id,owner_id,person_id,bbox_x,bbox_y,bbox_w,bbox_h,created_at,updated_at)
           VALUES ('face-push',?,?,'person-push',0,0,1,1,datetime('now'),datetime('now'))""", (ui["initial"], owner))
    people = page.locator("#peopleNamedGrid")
    expect(people).to_contain_text("Pushed person")
    sql("UPDATE people SET name='Renamed person' WHERE id='person-push'")
    expect(people).to_contain_text("Renamed person")
    sql("DELETE FROM media_faces WHERE id='face-push'")
    sql("DELETE FROM people WHERE id='person-push'")
    page.wait_for_function("() => window.__received.some(e => e.type === 'people_changed')")
    expect(people).not_to_contain_text("Renamed person")

    page.click('.sidebar .nav-item[data-view="jobs"]')
    sql("""INSERT INTO edit_jobs(id,owner_id,source_media_id,save_mode,status,progress,created_at,updated_at)
           VALUES ('edit-push',?,?,'copy','running',25,datetime('now'),datetime('now'))""",
        (owner, ui["initial"]))
    jobs = page.locator("#jobsView")
    expect(jobs).to_contain_text("25")
    sql("UPDATE edit_jobs SET status='failed',error='Pushed edit failure' WHERE id='edit-push'")
    page.wait_for_function("() => window.__received.some(e => e.type === 'background_job_completed' && e.id === 'edit-push')")
    # The jobs list displays the status without the detailed error message.
    page.wait_for_function("() => document.getElementById('jobsView').innerText.includes('Initial card 실패') || Array.from(document.querySelectorAll('#jobsView *')).some(e => e.children.length < 8 && e.textContent.includes('Initial card') && e.textContent.includes('실패') && e.textContent.length < 150)")


def test_job_pushed_during_list_sync_is_not_overwritten_by_stale_list(ui):
    """A list request that started before a job was pushed must not erase that job."""
    from playwright.sync_api import expect

    page, sql, owner = ui["page"], ui["sql"], ui["owner"]
    held = []

    def hold_old_snapshot(route):
        if held:
            route.continue_()
            return
        response = route.fetch()  # snapshot taken before the job exists
        held.append((route, response))

    page.route("**/api/v1/jobs/edit", hold_old_snapshot)
    page.click('.sidebar .nav-item[data-view="jobs"]')
    for _ in range(100):
        if held:
            break
        page.wait_for_timeout(50)
    assert held, "jobs view did not request the edit job list"

    sql("""INSERT INTO edit_jobs(id,owner_id,source_media_id,save_mode,status,progress,created_at,updated_at)
           VALUES ('edit-race',?,?,'copy','running',37,datetime('now'),datetime('now'))""",
        (owner, ui["initial"]))
    jobs = page.locator("#jobsView")
    expect(jobs).to_contain_text("37")

    route, response = held[0]
    with page.expect_response("**/api/v1/jobs/edit"):
        route.fulfill(response=response)
    # Wait until the browser has processed the released list response.
    page.wait_for_load_state("networkidle")
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    expect(jobs).to_contain_text("37")
    assert "작업 내역이 없습니다" not in jobs.inner_text()


def test_disconnect_fallback_and_cursor_reconnect(ui):
    from playwright.sync_api import expect

    page, sql, srv = ui["page"], ui["sql"], ui["srv"]
    before = len(lists(ui))
    assert not any(r[1] == "/api/v1/events/since" for r in ui["requests"])

    ui["blocked"]["sse"] = True
    srv.app.state.event_hub.close_all()
    page.wait_for_function("() => !VP_EVENTS.isConnected()")
    sql("UPDATE media_items SET title='Changed while offline' WHERE id=?", (ui["initial"],))
    with page.expect_response(lambda r: urlparse(r.url).path == "/api/v1/events/since", timeout=15000):
        pass
    page.wait_for_function("""id => {
      const c=document.querySelector('#mediaGrid [data-media-id="'+id+'"]');
      return c && c.outerHTML.includes('Changed while offline');
    }""", arg=ui["initial"], timeout=15000)

    cursor = page.evaluate("() => VP_EVENTS.getCursor()")
    ui["blocked"]["sse"] = False
    with page.expect_request(lambda r: urlparse(r.url).path == "/api/v1/events", timeout=15000) as reconnect:
        pass
    assert f"since={cursor}" in reconnect.value.url
    page.wait_for_function("() => VP_EVENTS.isConnected()", timeout=15000)

    fallback_count = sum(r[1] == "/api/v1/events/since" for r in ui["requests"])
    added = ui["upload"]()
    expect(page.locator(f'#mediaGrid [data-media-id="{added}"]')).to_be_visible()
    page.wait_for_timeout(5500)
    assert sum(r[1] == "/api/v1/events/since" for r in ui["requests"]) == fallback_count
    assert len(lists(ui)) == before


def test_browser_account_switch_drops_previous_account_events(ui):
    from playwright.sync_api import expect

    page, sql = ui["page"], ui["sql"]
    private = ui["upload"]()
    expect(page.locator(f'#mediaGrid [data-media-id="{private}"]')).to_be_visible()
    page.click("#logoutBtn")
    page.locator("#loginUsername").wait_for(state="visible")
    page.wait_for_function("() => !VP_EVENTS.isEnabled()")

    sql("UPDATE media_items SET title='Previous account private title' WHERE id=?", (private,))
    page.fill("#loginUsername", "other")
    page.fill("#loginPassword", "Password123!")
    page.click("#loginSubmit")
    page.wait_for_function("() => VP_EVENTS.isConnected()")
    page.click('.sidebar .nav-item[data-view="downloads"]')
    sql("""INSERT INTO download_jobs(id,owner_id,url,status,title,wake_at,created_at,updated_at)
           VALUES ('private-download',?,'https://example.invalid/v','paused','Other private download',
                   NULL,datetime('now'),datetime('now'))""", (ui["owner"],))
    sql("""INSERT INTO download_jobs(id,owner_id,url,status,title,wake_at,created_at,updated_at)
           VALUES ('other-download',?,'https://example.invalid/v','paused','Second account download',
                   NULL,datetime('now'),datetime('now'))""", (ui["other"],))
    expect(page.locator('#dlQueueList [data-download-id="other-download"]')).to_contain_text("Second account download")
    expect(page.locator('[data-download-id="private-download"]')).to_have_count(0)

    page.click('.sidebar .nav-item[data-view="library"]')
    expect(page.locator(f'#mediaGrid [data-media-id="{private}"]')).to_have_count(0)
    expect(page.locator(f'#mediaGrid [data-media-id="{ui["initial"]}"]')).to_have_count(0)
