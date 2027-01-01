"""v1.6.4 result verification: downloads, task bar, music player, leftovers.

Audit items: F122 F123 F124 F125 F126 F128 F129 F131 F132 F133 F136 F141 F142.
Downloads use a fake backend (no network); static display checks seed the mock DB.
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
        page.locator("#activityBtn").click()
        tile = page.locator('#activityPopover [data-activity-key^="download:"]', has_text=dl.titles[url])
        tile.wait_for(state="visible", timeout=10000)
        detail = tile.locator(".uk-activity-detail")
        wait_until(page, lambda: detail.inner_text() == "일시정지", what="F122 paused label in activity panel")
        text = tile.inner_text()
        assert "진행 중" not in text and "받는 중" not in text, f"F122: paused download still shown as running: {text!r}"
        assert tile.locator(".spinner").count() == 0, "F122: paused download still shows a spinner"
        assert not page.locator("#activityBtn").evaluate("e => e.classList.contains('is-running')")
        page.keyboard.press("Escape")
        page.locator("#activityPopover").wait_for(state="hidden", timeout=5000)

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
    with download_env(tmp_path) as env:
        page, dl = env.page, env.dl
        failed, done = dl.add(), dl.add()
        reason = "테스트용 다운로드 오류"
        dl.failures[failed] = reason
        env.submit(failed, done)
        env.wait_status([done], "done")
        env.wait_status([failed], "failed")

        f = page.locator("#dlDoneList .dl-job-row", has=page.locator(".dl-job-err"))
        f.wait_for(state="visible", timeout=10000)
        d = env.row(done)
        d.wait_for(state="visible", timeout=10000)
        wait_until(
            page,
            lambda: "완료" in env.row(done).locator(".dl-job-meta").inner_text().split(" · "),
            what="F132 completed status rendered",
        )
        fmeta = f.locator(".dl-job-meta").inner_text().split(" · ")
        dmeta = d.locator(".dl-job-meta").inner_text().split(" · ")
        assert "실패" in fmeta and "완료" not in fmeta, f"F132: failed row status {fmeta}"
        assert "완료" in dmeta and "실패" not in dmeta, f"F132: done row status {dmeta}"
        assert f.locator(".dl-job-err").is_visible()
        assert d.locator(".dl-job-err").count() == 0
        assert f.get_by_role("button", name="재시도", exact=True).is_visible()
        assert d.get_by_role("button", name="재시도", exact=True).count() == 0
        assert d.get_by_role("button", name="열기", exact=True).is_visible()
        assert f.get_by_role("button", name="열기", exact=True).count() == 0

        colors = [f.locator(".dl-job-err").evaluate("e => getComputedStyle(e).color"),
                  d.locator(".dl-job-meta").evaluate("e => getComputedStyle(e).color")]
        assert colors[0] != colors[1], f"F132: failure message looks like normal text: {colors}"

        # Retrying the failed item turns it into a completed one without duplicating the other.
        f.get_by_role("button", name="재시도", exact=True).click()
        wait_until(page, lambda: len(env.api.media()) == 2, timeout=20, what="F132 retry saved media")
        assert sorted(m["title"] for m in env.api.media()) == sorted(dl.titles.values())


# ── F129: 전체 일시정지 sits with the download list ─────────────────────────

def test_f129_pause_all_is_on_the_list(tmp_path: Path) -> None:
    with download_env(tmp_path, concurrency=1) as env:
        page, dl = env.page, env.dl
        urls = [dl.add(held=True) for _ in range(3)]
        env.submit(*urls)
        wait_until(page, lambda: len(dl.running) == 1, what="first download running")
        env.row(urls[0]).wait_for(state="visible", timeout=10000)
        btn = page.locator('[data-testid="dl-pause-all"]')
        btn.wait_for(state="visible", timeout=5000)
        assert env.api.get("/api/downloads?status=active&limit=1")["all_paused"] is False

        pos = page.evaluate("""() => {
            const b = document.querySelector('#downloadsView [data-testid="dl-pause-all"]');
            if (!b) return null;
            const br = b.getBoundingClientRect();
            const form = document.querySelector('#downloadsView .dl-composer').getBoundingClientRect();
            const list = document.querySelector('#dlActiveSection').getBoundingClientRect();
            return {inForm: !!b.closest('.dl-composer'), top: br.top, bottom: br.bottom,
                    formBottom: form.bottom, listTop: list.top};
        }""")
        assert pos and not pos["inForm"], f"F129: pause-all is inside the add form: {pos}"
        assert pos["top"] >= pos["formBottom"] - 1, f"F129: pause-all is not after the add form: {pos}"
        assert pos["bottom"] <= pos["listTop"] + 1, f"F129: pause-all is not above the list: {pos}"
        assert pos["listTop"] - pos["bottom"] < 80, f"F129: pause-all is far from the list: {pos}"

        btn.click()
        env.wait_status(urls, "paused")
        wait_until(page, lambda: page.locator('#dlQueueList .dl-job-row.is-paused').count() == 3,
                   what="F129 all three rows paused")
        wait_until(page, lambda: "재개" in btn.inner_text(), what="resume label")

        dl.release()
        btn.click()
        env.wait_status(urls, "done")
        assert len(env.api.media()) == 3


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


def test_f123_prioritize_sleeping_job_waits_for_youtube_cooldown(tmp_path: Path) -> None:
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
        with page.expect_response(lambda r: r.url.endswith("/prioritize")) as resp:
            btn.click()
        assert resp.value.ok
        page.get_by_text("대기열 맨 앞으로 올렸습니다 (먼저 받기).").wait_for(state="visible", timeout=5000)
        worker = env.srv.app.state.download_worker
        # Prioritizing must not send another request while YouTube is limiting downloads.
        env.wait_status([url], "sleeping")
        assert dl.started == [url]
        assert worker.wake_due_canary() is None
        rows = db_rows(env.srv, "SELECT queue_priority, status, pause_reason FROM download_jobs WHERE url = ?", (url,))
        assert rows[0]["queue_priority"] > 0
        assert rows[0]["pause_reason"] == "auto_rate_limit"

        # Once the global cooldown ends, the promoted job downloads normally.
        clock = worker._yt_clock
        clock.probe_at = clock._clock()
        assert worker.wake_due_canary() is not None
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
            dl.release(*current)
            wait_until(page, lambda current=current: all(env.status(u) == "done" for u in current),
                       timeout=20, what="F126 wave completed")

        env.wait_status(urls)
        assert dl.max_running == limit, f"F126: max concurrent downloads {dl.max_running}, expected {limit}"
        assert sorted(dl.started) == sorted(urls), "F126: an item was skipped or downloaded twice"
        media = env.api.media()
        assert sorted(m["title"] for m in media) == sorted(dl.titles.values())
        wait_until(page, lambda: page.locator("#dlDoneList .dl-job-row").count() == len(urls),
                   what="F126 all completed items in history")
        assert sorted(page.locator("#dlDoneList .dl-job-title").all_inner_texts()) == sorted(dl.titles.values())


# ── F128: task bar does not cover the trash menu; progress matches ──────────

@pytest.mark.parametrize("viewport", [(1440, 900), (1280, 640)], ids=["desktop", "short-desktop"])
def test_f128_taskbar_does_not_cover_trash_and_progress_matches(tmp_path: Path, viewport) -> None:
    with download_env(tmp_path, concurrency=2) as env:
        page, dl = env.page, env.dl
        page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
        first, second = dl.add(held=True), dl.add(held=True)
        env.submit(first, second)
        wait_until(page, lambda: len(dl.running) == 2, what="two running downloads")
        nav(page, "nav-library")

        panel = page.locator("#activityPopover")

        def activity_row(url):
            return panel.locator('[data-activity-key^="download:"]', has_text=dl.titles[url])

        trash = page.locator('[data-testid="nav-trash"]')

        def assert_trash_uncovered():
            state = page.evaluate("""() => {
                const t = document.querySelector('[data-testid="nav-trash"]');
                const tr = t.getBoundingClientRect();
                const bars = [document.getElementById('activityBtn'), document.getElementById('activityPopover')]
                    .filter(b => b && !b.hidden);
                const overlap = bars.some(b => {
                    const br = b.getBoundingClientRect();
                    return !(br.right <= tr.left || br.left >= tr.right ||
                             br.bottom <= tr.top || br.top >= tr.bottom);
                });
                const hit = document.elementFromPoint(tr.left + tr.width / 2, tr.top + tr.height / 2);
                return {overlap, clickable: !!hit && t.contains(hit)};
            }""")
            assert not state["overlap"] and state["clickable"], f"F128: activity panel covers trash menu: {state}"

        page.locator("#activityBtn").click()
        panel.wait_for(state="visible", timeout=5000)

        for p1, p2 in [(30, 60), (80, 90)]:
            dl.reporters[first](p1)
            dl.reporters[second](p2)
            for url, progress in [(first, p1), (second, p2)]:
                row = activity_row(url)
                row.wait_for(state="visible", timeout=10000)
                wait_until(
                    page,
                    lambda row=row, progress=progress: row.count() == 1
                        and row.locator(".uk-activity-detail").inner_text() == f"받는 중 · {progress}%"
                        and row.locator("progress").evaluate("e => e.value / e.max") == progress / 100,
                    what=f"F128 activity progress {progress}%",
                )
                assert row.locator("progress").is_visible()
            assert_trash_uncovered()

        page.keyboard.press("Escape")
        panel.wait_for(state="hidden", timeout=5000)
        assert_trash_uncovered()

        trash.click()
        page.locator("#trashView").wait_for(state="visible", timeout=5000)
        assert_trash_uncovered()
        dl.release()
        env.wait_status([first, second])


# ── F131: an empty library still offers link import ────────────────────────

def test_f131_empty_library_offers_link_import(tmp_path: Path) -> None:
    with download_env(tmp_path) as env:
        page, dl = env.page, env.dl
        assert db_rows(env.srv, "SELECT COUNT(*) c FROM media_items")[0]["c"] == 0
        url = dl.add()
        btn = page.locator('[data-testid="empty-import-link"]')
        btn.wait_for(state="visible", timeout=5000)
        btn.click()
        page.locator("#quickDownloadPopover").wait_for(state="visible", timeout=5000)
        field = page.locator("#quickDlUrl")
        field.wait_for(state="visible", timeout=5000)
        field.fill(url)
        page.locator("#quickDlStartBtn").click()

        env.wait_status([url])
        media = env.api.media()
        assert [m["title"] for m in media] == [dl.titles[url]]
        card = page.locator(f'#mediaGrid [data-media-id="{media[0]["id"]}"]').first
        card.wait_for(state="visible", timeout=15000)
        assert dl.titles[url] in card.inner_text()
        btn.wait_for(state="hidden", timeout=5000)


# ── F133: music hides video-only buttons ────────────────────────────────────

def test_f133_music_hides_video_only_buttons(tmp_path: Path) -> None:
    from test_v164_verify_filters import up_audio
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        audio = up_audio(api, tmp_path, uid("mus"), dur=10.0)
        video = up_video(api, tmp_path, uid("vid"), dur=2.0)
        reload_app(page)

        def visible_video_buttons():
            return page.evaluate("""() => Array.from(document.querySelectorAll('#quickLookOverlay button'))
                .filter(e => {
                    if (!e.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) return false;
                    const label = [e.getAttribute('aria-label'), e.getAttribute('title'),
                                   e.getAttribute('data-tip'), e.innerText].filter(Boolean).join(' ');
                    const ids = ['qlSimilarBtn', 'qlFloatSimilarBtn', 'qlVideoZoomIn', 'qlVideoZoomOut',
                                 'qlVideoZoomReset', 'qlFramesBtn', 'qlExtractFramesBtn', 'qlCaptureBtn',
                                 'qlQualityBtn'];
                    return ids.includes(e.id) || /유사 영상|추출한 프레임|현재 프레임 캡처|영상 편집|화질 전환/.test(label);
                })
                .map(e => e.id || e.getAttribute('aria-label'))""")

        def open_item(mid):
            page.locator(f'#mediaGrid [data-media-id="{mid}"]').first.dblclick()
            page.locator("#quickLookOverlay").wait_for(state="visible", timeout=5000)

        def settle():
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")

        def close():
            page.keyboard.press("Escape")
            page.locator("#quickLookOverlay").wait_for(state="hidden", timeout=5000)

        open_item(video)
        page.locator("#qlSimilarBtn").wait_for(state="visible", timeout=5000)
        control = visible_video_buttons()
        assert {"qlSimilarBtn", "qlFramesBtn"} <= set(control), f"F133: video controls missing: {control}"
        close()

        open_item(audio)
        page.locator("#quickLookOverlay.audio-mode").wait_for(state="visible", timeout=5000)
        page.locator("#qlAudioCover").wait_for(state="visible", timeout=5000)
        settle()
        shown = visible_video_buttons()
        assert not shown, f"F133: video-only buttons visible for music: {shown}"
        assert page.locator("#qlEnterEditBtn").get_attribute("aria-label") == "오디오 편집"
        # Mini-player-only controls must not leak into the full-size player.
        assert page.locator("#qlFloatEditBtn").is_hidden()
        assert page.locator("#qlPlayPauseBtn").is_visible(), "F133: music lost its play button"

        page.locator("#qlFloatBtn").click()
        page.locator("#qlFloatChrome").wait_for(state="visible", timeout=5000)
        settle()
        shown = visible_video_buttons()
        assert not shown, f"F133: video-only buttons visible in floating music player: {shown}"
        assert page.locator("#qlFloatEditBtn").is_visible(), "F133: mini-player lost its edit button"

        page.locator("#qlFloatExpandBtn").click()
        page.locator("#qlFloatChrome").wait_for(state="hidden", timeout=5000)
        settle()
        assert not visible_video_buttons(), "F133: restoring music player revealed video-only buttons"
        close()

        # Switching back to video restores its controls.
        open_item(video)
        page.locator("#qlSimilarBtn").wait_for(state="visible", timeout=5000)
        close()
        browser.close()


# ── F136: no unused download dock markup remains ───────────────────────────

def test_f136_no_unused_download_dock(tmp_path: Path) -> None:
    with download_env(tmp_path) as env:
        page, dl = env.page, env.dl
        url = dl.add()
        env.submit(url)
        env.wait_status([url])
        env.row(url).wait_for(state="visible", timeout=10000)

        leftovers = page.evaluate("""() => {
            const seen = new Set(), dup = new Set();
            for (const e of document.querySelectorAll('#appShell [id]')) {
                if (seen.has(e.id)) dup.add(e.id);
                seen.add(e.id);
            }
            return {
                docks: document.querySelectorAll(
                    '#downloadDock, [id*="download-dock" i], [class*="download-dock" i], [id*="downloadDock" i]'
                ).length,
                views: document.querySelectorAll('#downloadsView').length,
                duplicateIds: Array.from(dup)
            };
        }""")
        assert leftovers["docks"] == 0, f"F136: old download dock remains: {leftovers}"
        assert leftovers["views"] == 1
        assert not leftovers["duplicateIds"], f"F136: duplicate element ids: {leftovers['duplicateIds']}"

        root = Path(__file__).resolve().parents[1] / "app" / "static"
        hits = [
            str(f.relative_to(root))
            for ext in ("*.html", "*.css", "*.js")
            for f in root.rglob(ext)
            if "downloadDock" in f.read_text()
        ]
        assert not hits, f"F136: leftover #downloadDock in {hits}"

        page.locator("#activityBtn").click()
        tile = page.locator('#activityPopover [data-activity-key^="download:"]', has_text=dl.titles[url])
        tile.wait_for(state="visible", timeout=10000)
        wait_until(page, lambda: tile.count() == 1 and tile.locator(".uk-activity-detail").inner_text() == "완료", what="F136 completed download in activity panel")


# ── F141: list and duplicate check stay correct and bounded as the library grows ──

def test_f141_list_and_duplicates_scale(tmp_path: Path) -> None:
    import time
    from app.auth import create_user
    from app.db import db_conn, db_write_conn
    from app.duplicates import get_owner_library_video_ids

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        owner = owner_id(srv)
        db_path = srv.app.state.settings.db_path
        base = up_photo(api, tmp_path, uid("sc"), size="64x64")
        original = db_rows(srv, "SELECT * FROM media_items WHERE id = ?", (base,))[0]
        other = create_user(db_path, uid("other"), "Password123!", is_admin=False)
        prefix = uid("bulk")
        rows = []

        def clone(title, **changes):
            row = dict(original)
            vid = uuid.uuid4().hex[:11]
            row.update(
                id=uuid.uuid4().hex, title=title, source_name=f"{title} [{vid}].mp4",
                source_sha256=uuid.uuid4().hex, source_video_id=vid,
            )
            row.update(changes)
            rows.append(row)
            return row

        unique = [clone(f"{prefix}_item_{i:04d}") for i in range(1000)]
        first = unique[0]
        same_video = {"source_name": first["source_name"], "source_video_id": first["source_video_id"]}
        dup = clone(f"{prefix}_duplicate", **same_video)
        clone(f"{prefix}_trashed", **same_video, deleted_at=original["created_at"])
        foreign_id = uuid.uuid4().hex[:11]
        clone(f"{prefix}_foreign", owner_id=other, source_video_id=foreign_id,
              source_name=f"{prefix}_foreign [{foreign_id}].mp4")
        clone(f"{prefix}_foreign_dup", owner_id=other, **same_video)

        cols = list(original)
        with db_write_conn(db_path) as con:
            con.executemany(
                f"INSERT INTO media_items ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [[r[c] for c in cols] for r in rows],
            )

        expected = {base, dup["id"], *(r["id"] for r in unique)}
        t0 = time.perf_counter()
        listed = api.media_ids()
        t_list = time.perf_counter() - t0
        assert len(listed) == len(expected) and set(listed) == expected, \
            f"F141: list returned {len(listed)} items, expected {len(expected)}"

        t0 = time.perf_counter()
        dups = api.get("/api/media/duplicates")
        t_dup = time.perf_counter() - t0
        groups = [sorted(it["id"] for it in g["items"]) for g in dups["groups"]]
        assert groups == [sorted([first["id"], dup["id"]])], f"F141: wrong duplicate groups: {groups}"

        queries = []
        with db_conn(db_path) as con:
            con.set_trace_callback(queries.append)
            try:
                video_ids = get_owner_library_video_ids(con, owner)
            finally:
                con.set_trace_callback(None)
            assert video_ids == {r["source_video_id"] for r in unique}
            indexed = [q for q in queries if "source_video_id != ''" in q]
            assert indexed, f"F141: duplicate lookup did not use stored video ids: {queries}"
            plan = " ".join(str(dict(r)["detail"]) for r in con.execute("EXPLAIN QUERY PLAN " + indexed[0]))
            assert "idx_media_owner" in plan, f"F141: video id lookup scans the table: {plan}"

        reload_app(page)
        button = page.locator('[data-testid="btn-duplicates"]')
        button.wait_for(state="visible", timeout=10000)
        with page.expect_response(lambda r: "/api/media/duplicates" in r.url) as resp:
            button.click()
        assert resp.value.ok
        dialog = page.locator(".kp-dup-dialog")
        wait_until(page, lambda: f"{prefix}_duplicate" in dialog.inner_text(), what="F141 duplicate shown in dialog")
        text = dialog.inner_text()
        assert first["title"] in text
        assert f"{prefix}_trashed" not in text and f"{prefix}_foreign" not in text
        assert f"{prefix}_item_0001" not in text
        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden", timeout=5000)

        print(f"F141 list {t_list * 1000:.0f} ms, duplicates {t_dup * 1000:.0f} ms for {len(expected)} items")
        assert t_list < 3.0 and t_dup < 3.0, f"F141: list {t_list:.2f}s, duplicates {t_dup:.2f}s"
        browser.close()


# ── F142: quick edit save time is shown with sub-second accuracy ────────────

def test_f142_edit_job_duration_display(tmp_path: Path, monkeypatch) -> None:
    import re
    import time
    from types import SimpleNamespace

    import app.editor as editor
    from test_v164_verify_video_edit import export_copy, open_video_edit, set_trim
    from verify119_downloads import unique_video_bytes

    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        api = login_ui(page, srv.base)
        src = tmp_path / f"{uid('ed')}.mp4"
        src.write_bytes(unique_video_bytes())
        mid = api.upload(src, "video/mp4")

        # Add 3.5 s to the editor's monotonic clock only, without a real wait.
        clock = {"offset": 0.0}
        editor_time = SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("__")})
        editor_time.perf_counter = lambda: time.perf_counter() + clock["offset"]
        monkeypatch.setattr(editor, "time", editor_time)
        real_probe = editor.probe_video

        def probe_with_elapsed(*args, **kwargs):
            if clock["offset"] == 0.0:
                clock["offset"] = 3.5
            return real_probe(*args, **kwargs)

        monkeypatch.setattr(editor, "probe_video", probe_with_elapsed)
        reload_app(page)
        open_video_edit(page, mid)
        set_trim(page, "0:00.0", "0:00.3")
        started = time.perf_counter()
        copy_id, _ = export_copy(page, srv, mid, tmp_path / "f142_copy.mp4")
        wall = time.perf_counter() - started

        jobs = wait_until(
            page,
            lambda: db_rows(srv, "SELECT * FROM edit_jobs WHERE source_media_id = ? AND status = 'done'", (mid,)),
            what="F142 edit job done",
        )
        job = jobs[0]
        assert job["result_media_id"] == copy_id
        assert job["duration_ms"] is not None, "F142: actual edit did not record duration_ms"
        recorded = job["duration_ms"] / 1000
        assert 3.5 <= recorded <= wall + 3.5 + 0.2, \
            f"F142: recorded {recorded:.3f}s, expected about 3.5s plus up to {wall:.3f}s"

        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        nav(page, "nav-jobs")
        shown = page.get_by_text(re.compile(r"^소요 "))
        shown.first.wait_for(state="visible", timeout=10000)
        assert shown.count() == 1
        text = shown.first.inner_text().strip()
        match = re.fullmatch(r"소요 (\d+\.\d)초", text)
        assert match, f"F142: duration not shown with sub-second precision: {text!r}"
        assert abs(float(match.group(1)) - recorded) <= 0.051, f"F142: UI {text!r}, recorded {recorded:.3f}s"
        browser.close()
