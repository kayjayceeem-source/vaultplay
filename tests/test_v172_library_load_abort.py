"""Library content must finish loading even when the download poll sees a job fail.

Bug (live v1.7.1): the download poll treated any drop in the active download count
as "new media" and refreshed the Library. That refresh aborted the Library list
request that was still loading, so the grid stayed empty, or stayed dimmed
(is-loading, opacity 0.55) after the cards were already shown.
"""
from __future__ import annotations

import asyncio
import sqlite3
import uuid
from pathlib import Path

from test_v161_d_behavior_extra import _Server, _launch


def _insert_paused_job(db: Path) -> str:
    con = sqlite3.connect(db, timeout=30)
    owner = con.execute("select id from users where username = 'tester'").fetchone()[0]
    job_id = uuid.uuid4().hex
    con.execute(
        "insert into download_jobs (id, owner_id, url, status, created_at, updated_at) "
        "values (?, ?, 'https://example.invalid/v', 'paused', datetime('now'), datetime('now'))",
        (job_id, owner),
    )
    con.commit()
    con.close()
    return job_id


def _set_status(db: Path, job_id: str, status: str) -> None:
    con = sqlite3.connect(db, timeout=30)
    con.execute("update download_jobs set status = ? where id = ?", (status, job_id))
    con.commit()
    con.close()


GRID = """() => ({
  cards: document.querySelectorAll('#mediaGrid .media-card').length,
  loading: document.getElementById('mediaGrid').classList.contains('is-loading'),
})"""


async def _login(page, base: str) -> None:
    await page.goto(base + "/")
    await page.wait_for_timeout(800)
    await page.fill("#loginUsername", "tester")
    await page.fill("#loginPassword", "Password123!")
    await page.click("#loginSubmit")
    await page.wait_for_selector("#appShell:not([hidden])")


def test_failed_download_does_not_abort_library_load(tmp_path: Path):
    from playwright.async_api import async_playwright

    db = tmp_path / "vaultplay.db"

    async def run():
        with _Server(tmp_path) as srv:
            job = _insert_paused_job(db)
            async with async_playwright() as p:
                browser = await _launch(p)
                ctx = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await ctx.new_page()
                await _login(page, srv.base)
                state = await ctx.storage_state()
                await ctx.close()

                # Cold load with a slow list response, while a paused download turns failed.
                ctx = await browser.new_context(viewport={"width": 1440, "height": 900}, storage_state=state)
                page = await ctx.new_page()
                results: list[str] = []
                page.on("requestfailed", lambda r: results.append("failed") if "/api/v1/media" in r.url else None)

                async def slow(route):
                    await asyncio.sleep(12)
                    try:
                        await route.continue_()
                    except Exception:
                        pass

                await page.route("**/api/v1/media?*", slow)
                await page.goto(srv.base + "/")
                await page.wait_for_timeout(2500)
                _set_status(db, job, "failed")
                # Fixed window: long enough for the poll (8 s) plus the list delay (12 s).
                await page.wait_for_timeout(22000)
                cold = await page.evaluate(GRID)
                assert "failed" not in results, "download poll aborted the Library list request"
                assert cold["loading"] is False

                # Cards already shown, stale cache refetch: grid must not stay dimmed.
                _set_status(db, job, "paused")
                await page.wait_for_timeout(9000)
                await page.click('[data-testid="nav-collections"]')
                await page.wait_for_timeout(400)
                await page.click('[data-testid="nav-library"]')
                await page.wait_for_timeout(1200)
                during = await page.evaluate(GRID)
                _set_status(db, job, "failed")
                await page.wait_for_timeout(8000)
                after = await page.evaluate(GRID)
                assert after["loading"] is False, (during, after)
                assert "failed" not in results
                await browser.close()

    asyncio.run(run())


def test_list_timeout_clears_loading_state(tmp_path: Path):
    from playwright.async_api import async_playwright

    async def run():
        with _Server(tmp_path) as srv:
            async with async_playwright() as p:
                browser = await _launch(p)
                page = await browser.new_page(viewport={"width": 1440, "height": 900})

                async def hang(route):
                    await asyncio.sleep(40)
                    try:
                        await route.abort()
                    except Exception:
                        pass

                await page.route("**/api/v1/media?*", hang)
                await _login(page, srv.base)
                await page.wait_for_timeout(1500)
                assert (await page.evaluate(GRID))["loading"] is True
                await page.wait_for_function(
                    "() => !document.getElementById('mediaGrid').classList.contains('is-loading')",
                    timeout=25000,
                )
                await browser.close()

    asyncio.run(run())
