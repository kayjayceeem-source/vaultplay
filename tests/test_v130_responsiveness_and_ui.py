"""KeepPlay v1.3.0 tests: worker scaling, optimistic UI + rollback, instant refresh, QuickLook nav, shared UI components."""

from __future__ import annotations

import io
import json
import secrets
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from PIL import Image
from playwright.sync_api import sync_playwright

from app import __version__
from app.auth import create_user
from app.config import Settings, auto_worker_defaults
from app.crypto import generate_master_key
from app.db import db_conn, init_db
from app.ingest import encrypt_and_register_video
from app.main import create_app
from app.routes_system import PATCH_NOTES


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _png_bytes(seed: int, size=(400, 300)) -> bytes:
    img = Image.new("RGB", size, ((seed * 41) % 255, (seed * 67 + 30) % 255, (seed * 97 + 60) % 255))
    img.putpixel((seed % size[0], 0), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def v130_env(tmp_path: Path):
    db_path = tmp_path / "v130.db"
    vault_dir = tmp_path / "vault"
    inbox_dir = tmp_path / "inbox"
    vault_dir.mkdir()
    inbox_dir.mkdir()
    init_db(db_path)
    uid = create_user(db_path, "admin", "AdminPass123!", is_admin=True)
    mk = generate_master_key()
    settings = Settings(
        db_path=db_path,
        inbox_dir=inbox_dir,
        vault_dir=vault_dir,
        enable_worker=False,
        cookie_secure=False,
    )
    for i in range(4):
        p = tmp_path / f"seed_{i}.png"
        data = _png_bytes(10 + i)
        p.write_bytes(data)
        encrypt_and_register_video(
            settings=settings,
            master_key=mk,
            owner_id=uid,
            src_path=p,
            source_name=f"seed_{i}.png",
            file_size=len(data),
            sha256_hex=secrets.token_hex(32),
            default_channel="seed",
            job_id=None,
        )

    app = create_app(settings=settings, master_key=mk)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.1)

    try:
        with sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            browser = p.chromium.launch(headless=True, executable_path=str(chrome)) if chrome.exists() else p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}", wait_until="networkidle")
            page.fill("#loginUsername", "admin")
            page.fill("#loginPassword", "AdminPass123!")
            page.click("#loginForm button[type=submit]")
            page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
            yield page, {"settings": settings, "master_key": mk, "user_id": uid, "tmp": tmp_path, "errors": errors}
            assert not errors, f"Uncaught page errors: {errors}"
            browser.close()
    finally:
        server.should_exit = True
        th.join(timeout=5)


def test_v130_version_and_unique_patch_notes() -> None:
    root_ver = (Path(__file__).resolve().parent.parent / "VERSION").read_text(encoding="utf-8").strip()
    assert root_ver == "1.9.1"
    assert __version__ == "1.9.1"
    versions = [entry["version"] for entry in PATCH_NOTES]
    assert versions[0] == "1.9.1"
    assert "1.2.2" in versions
    assert len(versions) == len(set(versions)), f"Duplicate patch note versions: {versions}"


def test_v130_auto_worker_defaults_cross_platform_scaling(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    d4 = auto_worker_defaults(4)
    d8 = auto_worker_defaults(8)
    d24 = auto_worker_defaults(24)
    d64 = auto_worker_defaults(64)

    assert d24["ingest_workers"] == 12
    assert d24["proxy_workers"] == 6
    assert d24["edit_workers"] == 8
    assert d24["download_workers"] == 8
    assert d24["max_user_download_jobs"] == 4
    assert d24["photo_edit_slots"] == 6
    assert d24["frame_extract_slots"] == 6
    assert d24["audio_extract_slots"] == 6
    assert d24["studio_workers"] == 4
    assert d24["preview_hd_workers"] == 4

    assert d64["ingest_workers"] <= 12
    assert d64["proxy_workers"] <= 8
    assert d64["download_workers"] <= 12
    assert d4["ingest_workers"] >= 4
    assert d8["max_user_download_jobs"] >= 2

    monkeypatch.setenv("VAULTPLAY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("VAULTPLAY_PROXY_WORKERS", "7")
    monkeypatch.setenv("VAULTPLAY_INGEST_WORKERS", "11")
    monkeypatch.setenv("VAULTPLAY_DOWNLOAD_WORKERS", "10")
    cfg = Settings.from_env()
    assert cfg.proxy_workers == 7
    assert cfg.ingest_workers == 11
    assert cfg.download_workers == 10


def test_v130_optimistic_ui_surgical_dom_and_rollback_e2e(v130_env) -> None:
    page, _ctx = v130_env

    # 1. Surgical favorite toggle (0 sibling nodes recreated) + rollback on 500
    def fail_patch(route):
        if route.request.method == "PATCH":
            route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "강제 실패"}))
        else:
            route.continue_()

    page.route("**/api/media/*", fail_patch)
    res = page.evaluate("""() => new Promise((resolve) => {
        const cards = [...document.querySelectorAll('#mediaGrid .media-card')];
        cards.forEach(c => { c.__kept = true; });
        const btn = cards[0].querySelector('.card-act-btn[title*="즐겨찾기"]');
        const wasOn = btn.classList.contains('fav-on');
        btn.click();
        const immediateOn = btn.classList.contains('fav-on');
        const keptAfterClick = [...document.querySelectorAll('#mediaGrid .media-card')].filter(c => c.__kept).length;
        setTimeout(() => {
            const afterRollback = document.querySelector('#mediaGrid .media-card .card-act-btn[title*="즐겨찾기"]').classList.contains('fav-on');
            resolve({ wasOn, immediateOn, keptAfterClick, total: cards.length, afterRollback });
        }, 350);
    })""")
    page.unroute("**/api/media/*", fail_patch)
    assert res["immediateOn"] != res["wasOn"], res
    assert res["keptAfterClick"] == res["total"], res
    assert res["afterRollback"] == res["wasOn"], res

    # 2. Surgical trash (remaining sibling nodes kept intact)
    trash_res = page.evaluate("""() => new Promise((resolve) => {
        const cards = [...document.querySelectorAll('#mediaGrid .media-card')];
        cards.forEach(c => { c.__kept2 = true; });
        const total = cards.length;
        const firstId = cards[0].dataset.mediaId;
        cards[0].querySelector('.card-more-btn').click();
        setTimeout(() => {
            const delBtn = [...document.querySelectorAll('.vp-context-item')].find(b => b.textContent.includes('휴지통'));
            delBtn.click();
            requestAnimationFrame(() => {
                const remaining = [...document.querySelectorAll('#mediaGrid .media-card')];
                resolve({
                    removed: !remaining.some(c => c.dataset.mediaId === firstId),
                    kept: remaining.filter(c => c.__kept2).length,
                    expected: total - 1,
                });
            });
        }, 30);
    })""")
    assert trash_res["removed"] is True
    assert trash_res["kept"] == trash_res["expected"]

    # 3. Optimistic collection create + rollback on 500
    page.click('.sidebar .nav-item[data-view="collections"]')
    page.wait_for_selector("#newCollectionBtn", state="visible", timeout=5000)

    def fail_col_create(route):
        if route.request.method == "POST":
            route.fulfill(status=500, content_type="application/json", body=json.dumps({"detail": "생성 실패"}))
        else:
            route.continue_()

    page.route("**/api/collections", fail_col_create)
    page.click("#newCollectionBtn")
    page.fill("#newColNameIn", "롤백 테스트")
    page.click("#modalCard button[type=submit]")
    page.wait_for_timeout(350)
    page.unroute("**/api/collections", fail_col_create)
    assert "롤백 테스트" not in (page.text_content("#collectionsGrid") or "")


def test_v130_quicklook_photo_nav_and_shared_components_e2e(v130_env) -> None:
    page, _ctx = v130_env

    ui_ok = page.evaluate("""() => {
        const hasSheet = [...document.styleSheets].some(s => String(s.href || '').includes('ui-kit/components.css'));
        const btn = window.VP_UI && window.VP_UI.createButton({ label: '테스트', variant: 'primary' });
        const seg = window.VP_UI && window.VP_UI.createSegmented([{ value: 'a', label: 'A' }, { value: 'b', label: 'B' }], 'a');
        return {
            hasSheet,
            btnClass: btn ? btn.className : '',
            segCount: seg ? seg.querySelectorAll('.uk-seg-item').length : 0,
        };
    }""")
    assert ui_ok["hasSheet"] is True
    assert "uk-btn-primary" in ui_ok["btnClass"]
    assert ui_ok["segCount"] == 2

    page.locator("#mediaGrid .media-card").first.click()
    page.wait_for_selector("#qlPhotoImg", state="visible", timeout=5000)
    assert page.locator("#qlPhotoNext").is_enabled()
    first_src = page.evaluate("() => document.getElementById('qlPhotoImg').src")
    page.click("#qlPhotoNext")
    page.wait_for_function(
        "(prev) => { const img = document.getElementById('qlPhotoImg'); return img && img.src !== prev && img.complete && img.naturalWidth > 0; }",
        arg=first_src,
        timeout=5000,
    )
    page.keyboard.press("Escape")


def test_v130_download_complete_instant_grid_refresh_and_idle_quiet_e2e(v130_env) -> None:
    page, ctx = v130_env
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    dl_id = secrets.token_hex(8)
    with db_conn(ctx["settings"].db_path) as con:
        con.execute(
            """INSERT INTO download_jobs (id, owner_id, url, title, status, progress_pct, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'downloading', 40, ?, ?)""",
            (dl_id, ctx["user_id"], "https://example.com/dl1", "즉시 반영 테스트", now, now),
        )

    page.click('.sidebar .nav-item[data-view="downloads"]')
    page.wait_for_timeout(200)
    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_selector("#mediaGrid .media-card", timeout=5000)

    src = ctx["tmp"] / "dl_done.png"
    data = _png_bytes(88)
    src.write_bytes(data)
    mid = encrypt_and_register_video(
        settings=ctx["settings"],
        master_key=ctx["master_key"],
        owner_id=ctx["user_id"],
        src_path=src,
        source_name="dl_done.png",
        file_size=len(data),
        sha256_hex=secrets.token_hex(32),
        default_channel="다운로드",
        job_id=None,
    )
    with db_conn(ctx["settings"].db_path) as con:
        con.execute(
            "UPDATE download_jobs SET status = 'done', progress_pct = 100, media_ids_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps([mid]), time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), dl_id),
        )

    page.wait_for_function(
        "(m) => !![...document.querySelectorAll('#mediaGrid .media-card')].find(el => el.dataset.mediaId === m)",
        arg=mid,
        timeout=3000,
    )

    page.wait_for_timeout(900)
    hits = []
    page.on("request", lambda req: hits.append(req.url) if "/api/" in req.url else None)
    page.wait_for_timeout(2500)
    assert len(hits) == 0, f"Unexpected idle API requests: {hits}"
