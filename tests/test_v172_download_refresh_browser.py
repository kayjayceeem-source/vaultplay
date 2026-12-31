
"""Download updates must preserve Library loading and avoid refetching all loaded pages."""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.main import create_app
from tests.test_v172_firstload_browser import _free_port


INIT = "\n(() => {\n const t = window.testDownloads = {completed:0, hold:false, held:0, aborted:0, cursors:0, lists:0};\n let release;\n const gate = new Promise(resolve => { release=resolve; });\n window.releaseTestList=()=>{ t.hold=false; release(); };\n if(sessionStorage.getItem(\"holdFirstList\")){\n   t.hold=true;\n   sessionStorage.removeItem(\"holdFirstList\");\n }\n const original=window.fetch;\n window.fetch=async function(input,opts){\n   const url=new URL(typeof input===\"string\"?input:input.url,location.href);\n   if(url.pathname===\"/api/downloads\" && sessionStorage.getItem(\"simulateDownloads\")){\n     const response=await original.apply(this,arguments);\n     const data=await response.json();\n     data.active_count=3;\n     data.completed_count=t.completed;\n if(url.searchParams.get('status')==='active') t.delivered=t.completed;\n          data.items=[{id:\"pending\",status:\"ingesting\",url:\"https://example.invalid/v\",title:\"pending\",progress_pct:96}];\n     return new Response(JSON.stringify(data),{status:response.status,headers:{\"Content-Type\":\"application/json\"}});\n   }\n   if(url.pathname===\"/api/v1/media\"){\n     const cursor=url.searchParams.has(\"cursor\");\n     if(cursor) t.cursors++; else t.lists++;\n     if(opts && opts.signal) opts.signal.addEventListener(\"abort\",()=>t.aborted++);\n     if(t.hold && !cursor){\n       t.held++;\n       await new Promise((resolve,reject)=>{\n         gate.then(resolve);\n         if(opts && opts.signal) opts.signal.addEventListener(\"abort\",()=>reject(new DOMException(\"Aborted\",\"AbortError\")));\n       });\n     }\n   }\n   return original.apply(this,arguments);\n };\n})();\n"


def _add(cfg: Settings, con, uid: int, title: str, index: int) -> str:
    mid = uuid.uuid4().hex
    ts = "2026-12-30T12:00:00+00:00" if index >= 250 else (
        f"2026-{1 + index // 28:02d}-{1 + index % 28:02d}T12:00:00+00:00"
    )
    con.execute(
        "INSERT INTO media_items "
        "(id, owner_id, title, mime_type, width, height, duration_sec, plain_size, "
        "video_asset_id, thumb_asset_id, preview_asset_id, created_at, ingested_at, taken_at) "
        "VALUES (?, ?, ?, 'video/mp4', 640, 360, 20, 1000, 'v', '', '', ?, ?, ?)",
        (mid, uid, title, ts, ts, ts),
    )
    return mid


def test_download_updates_preserve_loading_and_show_new_media(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "vp.db", inbox_dir=tmp_path / "inbox", vault_dir=tmp_path / "vault",
        tmp_dir=tmp_path / "tmp", cookie_secure=False, enable_worker=False,
        ytdlp_python=tmp_path / "ytdlp" / "python", ytdlp_auto_update_interval_sec=0,
    )
    init_db(cfg.db_path)
    uid = create_user(cfg.db_path, "tester", "Password123!", is_admin=True)
    with db_conn(cfg.db_path) as con:
        for i in range(250):
            _add(cfg, con, uid, f"existing {i}", i)
    app = create_app(settings=cfg, master_key=generate_master_key())
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(.05)
        with sync_playwright() as p:
            exe = "/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None
            browser = p.chromium.launch(executable_path=exe, headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.add_init_script(INIT)
                page.goto(base)
                page.fill('[data-testid="login-username"]', "tester")
                page.fill('[data-testid="login-password"]', "Password123!")
                page.click('[data-testid="login-submit"]')
                page.wait_for_selector("#mediaGrid .media-card", timeout=15000)

                page.evaluate("""() => {
                  sessionStorage.setItem("simulateDownloads", "1");
                  sessionStorage.setItem("holdFirstList", "1");
                }""")
                page.reload()
                page.wait_for_function("() => window.testDownloads && window.testDownloads.held > 0", timeout=15000)

                for count in (1, 2):
                    page.evaluate("(n) => { window.testDownloads.completed = n; }", count)
                    page.wait_for_function(
                        "(n) => window.testDownloads.delivered === n", arg=count, timeout=10000
                    )
                page.wait_for_timeout(300)
                assert page.evaluate("window.testDownloads.aborted") == 0
                assert page.evaluate("window.testDownloads.lists") == 1

                page.evaluate("window.releaseTestList()")
                page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
                page.wait_for_function("() => window.testDownloads.cursors >= 2", timeout=15000)
                page.wait_for_timeout(1500)

                with db_conn(cfg.db_path) as con:
                    new_id = _add(cfg, con, uid, "newly downloaded", 250)
                before = page.evaluate("window.testDownloads.cursors")
                page.evaluate("window.testDownloads.completed = 3")
                page.wait_for_selector(f'#mediaGrid .media-card[data-media-id="{new_id}"]', timeout=10000)
                assert page.evaluate("window.testDownloads.cursors") == before
                assert page.locator("#viewCount").inner_text().strip() == "251개"
                assert not page.locator("#mediaGrid").evaluate("(el) => el.classList.contains('is-loading')")
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
