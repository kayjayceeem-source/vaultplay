"""Every download batch remains expandable, including across pushed updates."""
from urllib.parse import urlparse

import pytest

from app.db import db_conn
from test_v161_d_behavior_extra import _Server, _launch


@pytest.fixture
def downloads(tmp_path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        db = tmp_path / "vaultplay.db"
        groups = {
            "done": ("done", ["done", "done"]),
            "failed": ("done", ["failed"]),
            "empty": ("failed", []),
            "sleeping": ("ready", ["sleeping"]),
            "late": ("expanding", []),
            "active": ("ready", ["paused", "done", "failed"]),
        }
        with db_conn(db) as con:
            owner = con.execute("SELECT id FROM users WHERE username='tester'").fetchone()[0]
            for bid, (status, children) in groups.items():
                con.execute(
                    "INSERT INTO download_batches(id,owner_id,title,source_url,status,created_at,updated_at) "
                    "VALUES (?,?,?,'https://example.invalid/list',?,datetime('now'),datetime('now'))",
                    (bid, owner, "Group " + bid, status),
                )
                for i, child in enumerate(children):
                    con.execute(
                        "INSERT INTO download_jobs(id,owner_id,url,status,title,batch_id,wake_at,created_at,updated_at) "
                        "VALUES (?,?,'https://example.invalid/v',?,?,?,datetime('now','+1 day'),datetime('now'),datetime('now'))",
                        (f"{bid}-{i}", owner, child, f"Child {bid} {i}", bid),
                    )
        browser = _launch(p)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 1100})
            errors, child_requests = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))

            def record(req):
                path = urlparse(req.url).path
                if path.startswith("/api/downloads/batches/") and path.endswith("/jobs"):
                    child_requests.append(path.split("/")[4])

            page.on("request", record)
            page.goto(srv.base + "/")
            page.fill("#loginUsername", "tester")
            page.fill("#loginPassword", "Password123!")
            page.click("#loginSubmit")
            page.wait_for_selector("#appShell:not([hidden])")
            page.wait_for_function("() => window.VP_EVENTS && VP_EVENTS.isConnected()")
            page.click('.sidebar .nav-item[data-view="downloads"]')
            page.locator('#dlBatchList [data-batch-id]').nth(len(groups) - 1).wait_for()
            yield page, db, owner, groups, child_requests
            assert not errors, errors
        finally:
            browser.close()


def group(page, bid):
    return page.locator(f'#dlBatchList [data-batch-id="{bid}"]')


def expect_text(locator, text):
    from playwright.sync_api import expect
    expect(locator).to_contain_text(text, timeout=10000)


def expand_all(page, groups, cached=False, renamed=False):
    from playwright.sync_api import expect

    for bid, (status, children) in groups.items():
        card = group(page, bid)
        toggle = card.locator(".dl-batch-toggle")
        expect(toggle).to_have_count(1)
        expect(toggle).to_be_enabled()
        assert toggle.evaluate("(el) => el.tagName") == "BUTTON"
        if toggle.get_attribute("aria-expanded") == "true":
            toggle.click()
            expect(toggle).to_have_attribute("aria-expanded", "false")
        expect_text(toggle, f"펼치기 ({len(children)}개)")
        if cached:
            toggle.click()
        else:
            with page.expect_response(lambda r: urlparse(r.url).path == f"/api/downloads/batches/{bid}/jobs"):
                toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        body = card.locator(".dl-batch-body")
        expect(body).to_have_attribute("aria-busy", "false")
        if children:
            for i in range(len(children)):
                expected = "Second update" if (cached or renamed) and bid == "active" and i == 0 else f"Child {bid} {i}"
                expect_text(body, expected)
        else:
            expect_text(body, "하위 영상 목록을 준비하는 중입니다." if status == "expanding" else "해당 상태의 항목이 없습니다.")


def test_every_batch_expands_after_push_and_reload(downloads):
    from playwright.sync_api import expect

    page, db, owner, groups, requests = downloads
    assert requests == []
    expand_all(page, groups)

    active = group(page, "active")
    toggle = active.locator(".dl-batch-toggle")
    toggle.evaluate("(el) => { window.__savedToggle = el; }")
    unchanged = active.locator('.dl-batch-body [data-download-id="active-1"]')
    unchanged.evaluate("(el) => { window.__savedChild = el; }")
    before = len(requests)

    with db_conn(db) as con:
        con.execute("UPDATE download_jobs SET title='Updated child', progress_pct=40 WHERE id='active-0'")
    expect_text(active.locator(".dl-batch-body"), "Updated child")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    assert toggle.evaluate("(el) => el === window.__savedToggle")
    assert unchanged.evaluate("(el) => el === window.__savedChild")

    # The pointer may go down before a push and come up after it.
    toggle.hover()
    page.mouse.down()
    with db_conn(db) as con:
        con.execute("UPDATE download_jobs SET title='Second update', status='done' WHERE id='active-0'")
    expect_text(active.locator(".dl-batch-body"), "Second update")
    page.mouse.up()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    assert len(requests) == before

    # Previously expanded groups reuse children kept current by push events.
    expand_all(page, groups, cached=True)
    assert len(requests) == before

    page.reload()
    page.wait_for_selector("#appShell:not([hidden])")
    page.click('.sidebar .nav-item[data-view="downloads"]')
    page.locator('#dlBatchList [data-batch-id]').nth(len(groups) - 1).wait_for()
    expand_all(page, groups, renamed=True)


def test_late_children_loading_empty_and_retry(downloads):
    from playwright.sync_api import expect

    page, db, owner, groups, requests = downloads
    held = []
    late = group(page, "late")
    page.route("**/api/downloads/batches/late/jobs*", lambda route: held.append(route))
    late.locator(".dl-batch-toggle").click()
    expect_text(late.locator(".dl-batch-body"), "하위 영상 목록 불러오는 중...")

    # Children are created after the user opened the group, while its first
    # response is still pending.
    response = page.request.get(page.url.split("#")[0].rstrip("/") + "/api/downloads/batches/late/jobs")
    assert response.ok, response.text()
    with db_conn(db) as con:
        con.execute(
            "INSERT INTO download_jobs(id,owner_id,url,status,title,batch_id,created_at,updated_at) "
            "VALUES ('late-0',?,'https://example.invalid/v','paused','Late child','late',datetime('now'),datetime('now'))",
            (owner,),
        )
        con.execute("UPDATE download_batches SET status='ready' WHERE id='late'")
    expect_text(late.locator(".dl-batch-toggle"), "접기 (1개)")
    assert held
    held.pop(0).fulfill(response=response)
    expect_text(late.locator(".dl-batch-body"), "Late child")
    expect(late.locator(".dl-batch-body")).to_have_attribute("aria-busy", "false")

    with db_conn(db) as con:
        con.execute(
            "INSERT INTO download_jobs(id,owner_id,url,status,title,batch_id,created_at,updated_at) "
            "VALUES ('late-1',?,'https://example.invalid/v','done','Another late child','late',datetime('now'),datetime('now'))",
            (owner,),
        )
    expect_text(late.locator(".dl-batch-body"), "Another late child")
    expect(late.locator(".dl-batch-toggle")).to_have_attribute("aria-expanded", "true")

    empty = group(page, "empty")
    page.route("**/api/downloads/batches/empty/jobs*",
               lambda route: route.fulfill(status=500, json={"detail": "synthetic failure"}))
    empty.locator(".dl-batch-toggle").click()
    expect_text(empty.get_by_role("alert"), "하위 영상 목록을 불러오지 못했습니다.")
    expect(empty.locator(".dl-batch-body")).to_have_attribute("aria-busy", "false")
    page.unroute("**/api/downloads/batches/empty/jobs*")
    empty.get_by_test_id("dl-batch-load-retry").click()
    expect_text(empty.locator(".dl-batch-body"), "해당 상태의 항목이 없습니다.")
    expect(empty.get_by_role("alert")).to_have_count(0)
    expect(empty.locator(".dl-batch-body")).to_have_attribute("aria-busy", "false")
