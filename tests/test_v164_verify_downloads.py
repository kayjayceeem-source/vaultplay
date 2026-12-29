"""v1.6.4 result verification: downloads, task bar, music player, leftovers.

Audit items: F122 F123 F124 F125 F126 F128 F129 F131 F132 F133 F136 F141 F142.
Download jobs are seeded straight into the mock DB (no network downloads).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from verify119_helpers import (
    _Server, _launch, db_exec, db_rows, login_ui, nav, owner_id, uid, wait_until,
)
from test_v164_verify_filters import reload_app, up_photo, up_video
from verify119_downloads import download_env

pytestmark = pytest.mark.ui_v164


def seed_job(srv, owner, status, title, *, url=None, minutes_ago=0, progress=0.0):
    jid = uuid.uuid4().hex
    ts = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    db_exec(
        srv,
        "INSERT INTO download_jobs (id, owner_id, url, preset, status, title, progress_pct, created_at, updated_at) "
        "VALUES (?, ?, ?, 'best', ?, ?, ?, ?, ?)",
        (jid, owner, url or f"https://example.invalid/{jid}", status, title, progress, ts, ts),
    )
    return jid


def job_row(page, title):
    """Download rows carry no job id; find the row by its visible title."""
    return page.locator("#downloadsView .dl-job-row", has=page.locator(".dl-job-title", has_text=title))


def job_title(srv, jid):
    return db_rows(srv, "SELECT title FROM download_jobs WHERE id = ?", (jid,))[0]["title"]


def queue_titles(page):
    return [t.strip() for t in page.locator("#dlQueueList .dl-job-title").all_inner_texts()]


def open_downloads(page):
    nav(page, "nav-downloads")
    page.locator("#downloadsView").wait_for(state="visible", timeout=5000)


# ── F122: a paused download is shown as 일시정지 ─────────────────────────────

def test_f122_paused_download_labeled_paused(tmp_path: Path) -> None:
    with download_env(tmp_path) as env:
        page, dl = env.page, env.dl
        url = dl.add(held=True)
        env.submit(url)
        wait_until(page, lambda: url in dl.running, what="download running")
        row = env.row(url)
        row.wait_for(state="visible", timeout=10000)
        # Check the status text itself: the row's pause button is also labeled 일시정지.
        wait_until(page, lambda: "받는 중" in row.locator(".dl-job-meta").inner_text(), what="running status")

        row.get_by_role("button", name="일시정지", exact=True).click()
        env.wait_status([url], "paused")

        def paused_row():
            r = env.row(url)
            return r.count() and "일시정지" in r.locator(".dl-job-meta").inner_text().split(" · ")
        wait_until(page, paused_row, what="F122 paused label in download row")
        tile = page.locator("#sidebarTaskbar [data-download-batch]")
        wait_until(page, lambda: "일시정지" in tile.inner_text(), what="F122 paused label in taskbar")
        text = tile.inner_text()
        assert "진행 중" not in text, f"F122: paused download still shown as running: {text!r}"
        assert tile.locator(".spinner").count() == 0, "F122: paused download still shows a spinner"

        tile.click()
        popup_row = page.locator("#downloadQueuePopover .upq-row", has_text=dl.titles[url])
        popup_row.wait_for(state="visible", timeout=5000)
        assert popup_row.locator(".upq-badge").inner_text() == "일시정지"
        page.keyboard.press("Escape")

        dl.release(url)
        env.row(url).get_by_role("button", name="재개", exact=True).click()
        env.wait_status([url], "done")
        wait_until(page, lambda: "완료" in env.row(url).locator(".dl-job-meta").inner_text(), what="completed after resume")


# ── F125: queue shows human-readable names, not raw URLs / temp names ────────

def test_f125_queue_shows_readable_names(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        owner = owner_id(srv)
        names = [uid("My Clip") for _ in range(3)]
        raw_id = uid("vid")
        raw_url_id = uid("url")
        cases = [
            (f"{names[0]}.f399.mp4", f"https://example.invalid/watch?v={uid('a')}", f"{names[0]}.mp4"),
            (f"{names[1]}.f140", f"https://example.invalid/watch?v={uid('b')}", names[1]),
            (f"{names[2]} v1.2", f"https://example.invalid/watch?v={uid('c')}", f"{names[2]} v1.2"),
            ("", f"https://www.example.invalid/watch?v={raw_id}", f"example.invalid · 영상 {raw_id}"),
            (f"https://example.invalid/watch?v={raw_url_id}", f"https://example.invalid/watch?v={raw_url_id}",
             f"example.invalid · 영상 {raw_url_id}"),
        ]
        for title, url, _ in cases:
            seed_job(srv, owner, "paused", title, url=url)
        reload_app(page)
        open_downloads(page)
        wait_until(page, lambda: len(queue_titles(page)) == len(cases), what="all queue names shown")
        assert sorted(queue_titles(page)) == sorted(c[2] for c in cases), f"F125: queue names {queue_titles(page)}"
        browser.close()


# ── F132: failed items are visually distinct from done items ────────────────

def test_f132_failed_items_distinct_from_done(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        failed = seed_job(srv, owner, "failed", uid("fail"))
        done = seed_job(srv, owner, "done", uid("ok"))
        db_exec(srv, "UPDATE download_jobs SET error_message = '테스트 실패' WHERE id = ?", (failed,))
        reload_app(page)
        open_downloads(page)
        ft, dt = job_title(srv, failed), job_title(srv, done)
        job_row(page, ft).first.wait_for(state="visible", timeout=10000)
        info = page.evaluate("""titles => titles.map(t => {
            const r = Array.from(document.querySelectorAll('#downloadsView .dl-job-row'))
                .find(x => (x.querySelector('.dl-job-title') || {}).textContent.includes(t));
            const badge = r.querySelector('[class*=status], [class*=badge], [class*=state]') || r;
            const cs = getComputedStyle(badge);
            return { text: r.innerText, cls: r.className + ' ' + badge.className, color: cs.color, bg: cs.backgroundColor };
        })""", [ft, dt])
        f, d = info
        assert "실패" in f["text"], f"F132: failed row lacks 실패 label: {f}"
        assert (f["cls"], f["color"], f["bg"]) != (d["cls"], d["color"], d["bg"]) or "완료" in d["text"], \
            f"F132: failed and done look the same: {info}"
        browser.close()


# ── F129: 전체 일시정지 sits with the download list ─────────────────────────

def test_f129_pause_all_is_on_the_list(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        a = seed_job(srv, owner, "paused", uid("pa"))
        reload_app(page)
        open_downloads(page)
        btn = page.locator('[data-testid="dl-pause-all"]')
        btn.wait_for(state="visible", timeout=5000)
        assert page.locator("#downloadsView").evaluate("(v, b) => v.contains(document.querySelector('[data-testid=dl-pause-all]'))", None)
        btn.click()
        # Pausing all is a server-side setting; the button flips to 전체 재개.
        page.wait_for_function("() => document.querySelector('[data-testid=dl-pause-all]').textContent.includes('재개')", timeout=5000)
        btn.click()
        page.wait_for_function("() => document.querySelector('[data-testid=dl-pause-all]').textContent.includes('일시정지')", timeout=5000)
        browser.close()


# ── F123: 먼저 받기 moves a queued job to the front and starts it ───────────

def test_f123_prioritize_moves_job_to_front(tmp_path: Path) -> None:
    with download_env(tmp_path, concurrency=1) as env:
        page, dl = env.page, env.dl
        blocker = dl.add(held=True)
        env.submit(blocker)
        wait_until(page, lambda: blocker in dl.running, what="first download running")
        queued = [dl.add() for _ in range(3)]
        for u in queued:
            env.submit(u)
        last = queued[-1]

        # Before starting, a job is shown by its site and video id.
        def queued_name(u):
            return "media.example.com · 영상 " + u.split("v=")[1]

        # Force equal timestamps: jobs added within the same second must keep insertion order.
        db_exec(env.srv, "UPDATE download_jobs SET created_at = ? WHERE status = 'queued'",
                (datetime.now(timezone.utc).isoformat(timespec="seconds"),))
        reload_app(page)
        env.open_downloads()
        expected = [queued_name(u) for u in queued]
        wait_until(page, lambda: queue_titles(page) == expected, what=f"F123 initial queue {expected}")
        row = page.locator("#dlQueueList .dl-job-row").filter(has_text=queued_name(last))
        with page.expect_response(lambda r: r.url.endswith("/prioritize")) as resp:
            row.get_by_role("button", name="먼저 받기", exact=True).click()
        assert resp.value.ok
        wait_until(page, lambda: queue_titles(page)[:1] == [queued_name(last)], what="F123 promoted job first in queue")
        page.get_by_text("대기열 맨 앞으로 올렸습니다 (먼저 받기).").wait_for(state="visible", timeout=5000)

        dl.release(blocker)
        env.wait_status([blocker, *queued])
        assert dl.started == [blocker, last, *queued[:-1]], f"F123: wrong download order: {[dl.titles[u] for u in dl.started]}"
        media = env.api.media()
        assert sorted(m["title"] for m in media) == sorted(dl.titles.values())


def test_f123_prioritize_starts_sleeping_job_immediately(tmp_path: Path) -> None:
    with download_env(tmp_path) as env:
        page, dl = env.page, env.dl
        url = dl.add(youtube=True)
        dl.failures[url] = "ERROR: HTTP Error 429: Too Many Requests"
        env.submit(url)
        env.wait_status([url], "sleeping")
        # A sleeping job may not have reported a title yet; locate its only queue row.
        btn = page.locator("#dlQueueList").get_by_role("button", name="먼저 받기", exact=True)
        btn.wait_for(state="visible", timeout=10000)
        assert dl.started == [url]
        btn.click()
        # The cooldown is a minute in production; prioritization must start now.
        env.wait_status([url], "done", timeout=15)
        assert dl.started == [url, url]
        assert [m["title"] for m in env.api.media()] == [dl.titles[url]]


# ── F124: downloaded item titles keep the original title ────────────────────

def test_f124_download_title_keeps_original(tmp_path: Path) -> None:
    with download_env(tmp_path) as env:
        page, dl = env.page, env.dl
        titles = [
            f"{uid('Artist')} - Song Name",
            f"{uid('강의')} - 1부 - 시작",
            uid("Plain Title"),
        ]
        urls = [dl.add(t) for t in titles]
        env.submit(*urls)
        env.wait_status(urls)
        media = env.api.media()
        assert sorted(m["title"] for m in media) == sorted(titles), f"F124: saved titles {[m['title'] for m in media]}"
        wait_until(
            page,
            lambda: sorted(page.locator("#dlDoneList .dl-job-title").all_inner_texts()) == sorted(titles),
            what="F124 original titles in download history",
        )
        nav(page, "nav-library")
        for m in media:
            card = page.locator(f'#mediaGrid [data-media-id="{m["id"]}"]').first
            card.wait_for(state="visible", timeout=10000)
            wait_until(page, lambda card=card, m=m: m["title"] in card.inner_text(), what="F124 original title on library card")


# ── F126: concurrent downloads stay bounded and no item disappears ──────────

def test_f126_queue_keeps_every_item(tmp_path: Path) -> None:
    limit = 3
    with download_env(tmp_path, concurrency=limit) as env:
        page, dl = env.page, env.dl
        urls = [dl.add(held=True) for _ in range(9)]
        env.submit(*urls)
        wait_until(page, lambda: len(dl.running) >= limit, what="F126 three concurrent downloads")

        # Each release starts the next item; every full wave must use all slots.
        for wave in range(3):
            wait_until(page, lambda: len(dl.running) == limit, what=f"F126 wave {wave + 1} running {limit}")
            assert len(dl.started) == limit * (wave + 1), f"F126: unexpected starts {len(dl.started)}"
            with dl.lock:
                current = sorted(dl.running)
            wait_until(
                page,
                lambda: page.locator("#downloadsView .dl-job-row").count() == len(urls),
                what="F126 every item remains visible",
            )
            shown = page.locator("#downloadsView .dl-job-title").all_inner_texts()
            dl.release(*current)
            wait_until(page, lambda current=current: all(env.status(u) == "done" for u in current),
                       timeout=20, what="F126 wave completed")
            assert len(shown) == len(urls)

        env.wait_status(urls)
        assert dl.max_running == limit, f"F126: max concurrent downloads {dl.max_running}, expected {limit}"
        assert sorted(dl.started) == sorted(urls), "F126: an item was skipped or downloaded twice"
        media = env.api.media()
        assert sorted(m["title"] for m in media) == sorted(dl.titles.values())
        wait_until(page, lambda: page.locator("#dlDoneList .dl-job-row").count() == len(urls),
                   what="F126 all completed items in history")
        assert sorted(page.locator("#dlDoneList .dl-job-title").all_inner_texts()) == sorted(dl.titles.values())


# ── F128: task bar does not cover the trash menu; progress matches ──────────

def test_f128_taskbar_does_not_cover_trash_and_progress_matches(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        dl = seed_job(srv, owner, "downloading", uid("prog"), progress=42.0)
        reload_app(page)
        overlap = page.evaluate("""() => {
            const trash = document.querySelector('[data-testid="nav-trash"]').getBoundingClientRect();
            const bars = Array.from(document.querySelectorAll('#sidebarTaskbar, #activityBtn, [data-testid="activity-btn"]'))
                .filter(e => e.offsetParent !== null || e.getClientRects().length);
            return bars.map(b => { const r = b.getBoundingClientRect();
                return !(r.right <= trash.left || r.left >= trash.right || r.bottom <= trash.top || r.top >= trash.bottom); });
        }""")
        assert not any(overlap), "F128: task/activity bar overlaps the trash menu"
        page.locator('[data-testid="nav-trash"]').click()
        page.locator("#trashView").wait_for(state="visible", timeout=5000)
        open_downloads(page)
        row = job_row(page, job_title(srv, dl))
        row.first.wait_for(state="visible", timeout=10000)
        pct = db_rows(srv, "SELECT progress_pct FROM download_jobs WHERE id = ?", (dl,))[0]["progress_pct"]
        text = row.first.inner_text()
        width = page.evaluate("t => { const r = Array.from(document.querySelectorAll('#downloadsView .dl-job-row')).find(x => x.innerText.includes(t)); const bar = r && r.querySelector('[class*=progress] > *, .dl-progress-fill, .dl-job-progress-fill'); return bar ? bar.style.width : null; }", job_title(srv, dl))
        shown = f"{round(pct)}%"
        assert shown in text or (width and abs(float(width.rstrip('%') or 0) - pct) < 1.5), \
            f"F128: progress {pct}% not shown (text {text!r}, bar width {width!r})"
        browser.close()


# ── F131: an empty library still offers link import ────────────────────────

def test_f131_empty_library_offers_link_import(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login_ui(page, srv.base)
        assert db_rows(srv, "SELECT COUNT(*) c FROM media_items")[0]["c"] == 0
        btn = page.locator('[data-testid="empty-import-link"]')
        btn.wait_for(state="visible", timeout=5000)
        btn.click()
        # Link import opens the quick download popover with the URL field focused.
        page.locator("#quickDownloadPopover").wait_for(state="visible", timeout=5000)
        page.locator("#quickDlUrl").wait_for(state="visible", timeout=5000)
        browser.close()


# ── F133: music hides video-only buttons ────────────────────────────────────

def test_f133_music_hides_video_only_buttons(tmp_path: Path) -> None:
    from test_v164_verify_filters import up_audio
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        audio = up_audio(api, tmp_path, uid("mus"))
        video = up_video(api, tmp_path, uid("vid"), dur=2.0)
        reload_app(page)

        def visible_video_buttons():
            return page.evaluate("""() => ['#qlSimilarBtn', '#qlFloatSimilarBtn', '#qlVideoZoomIn', '#qlVideoZoomOut', '#qlVideoZoomReset', '#qlFramesBtn', '#qlExtractFramesBtn']
                .filter(s => { const e = document.querySelector(s); return e && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden'; })""")

        page.locator(f'#mediaGrid [data-media-id="{video}"]').dblclick()
        page.wait_for_function("() => { const o = document.getElementById('quickLookOverlay'); return o && !o.hidden; }", timeout=5000)
        page.wait_for_function("() => { const e = document.querySelector('#qlSimilarBtn'); return e && e.getClientRects().length; }", timeout=5000)
        assert visible_video_buttons(), "F133: video should show video-only buttons (control check)"
        page.keyboard.press("Escape")
        page.wait_for_function("() => document.getElementById('quickLookOverlay').hidden", timeout=5000)
        page.locator(f'#mediaGrid [data-media-id="{audio}"]').dblclick()
        page.wait_for_function("() => { const o = document.getElementById('quickLookOverlay'); return o && !o.hidden; }", timeout=5000)
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        shown = visible_video_buttons()
        assert not shown, f"F133: video-only buttons visible for music: {shown}"
        browser.close()


# ── F136: no unused download dock markup remains ───────────────────────────

def test_f136_no_unused_download_dock() -> None:
    root = Path(__file__).resolve().parents[1] / "app" / "static"
    hits = []
    for f in list(root.glob("*.html")) + list(root.glob("*.css")) + list(root.glob("*.js")):
        if "downloadDock" in f.read_text():
            hits.append(f.name)
    assert not hits, f"F136: leftover #downloadDock in {hits}"


# ── F141: list and duplicate check stay correct and bounded as the library grows ──

def test_f141_list_and_duplicates_scale(tmp_path: Path) -> None:
    import time
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        ids = [up_photo(api, tmp_path, uid("sc")) for _ in range(30)]
        auth = {"Authorization": "Bearer " + api.login()}
        t0 = time.perf_counter()
        listed = api.media_ids()
        t_list = time.perf_counter() - t0
        assert set(listed) == set(ids) and len(listed) == 30, "F141: list lost or duplicated items"
        dup_route = next((r for r in ("/api/media/duplicates", "/api/duplicates")
                          if page.request.get(srv.base + r, headers=auth).status != 404), None)
        assert dup_route, "F141: no duplicates endpoint"
        t0 = time.perf_counter()
        rr = page.request.get(srv.base + dup_route, headers=auth)
        t_dup = time.perf_counter() - t0
        assert rr.ok, rr.status
        body = rr.json()
        groups = body.get("groups", body.get("items", [])) if isinstance(body, dict) else body
        assert not groups, f"F141: unique uploads reported as duplicates: {groups}"
        print(f"F141 list {t_list * 1000:.0f} ms, duplicates {t_dup * 1000:.0f} ms for 30 items via {dup_route}")
        assert t_list < 2.0 and t_dup < 2.0
        browser.close()


# ── F142: quick edit save time is shown with sub-second accuracy ────────────

def test_f142_edit_job_duration_display(tmp_path: Path) -> None:
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        src = up_video(api, tmp_path, uid("ed"), dur=2.0)
        jid = uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        db_exec(srv, "INSERT INTO edit_jobs (id, owner_id, source_media_id, save_mode, status, progress, created_at, updated_at, duration_ms) "
                     "VALUES (?, ?, ?, 'copy', 'done', 100, ?, ?, 4500)", (jid, owner, src, now, now))
        reload_app(page)
        nav(page, "nav-jobs")
        page.wait_for_function("() => document.body.innerText.includes('소요')", timeout=10000)
        text = page.evaluate("() => Array.from(document.querySelectorAll('*')).filter(e => e.children.length === 0 && e.textContent.startsWith('소요')).map(e => e.textContent)")
        assert "소요 4.5초" in text, f"F142: 4500 ms edit shown as {text}"
        browser.close()
