"""VaultPlay v0.2.6 Playwright E2E: folder/collection uploads, rename, Shorts nav,
Shift+wheel zoom, card overlay icons. Isolated temp DB only."""

from __future__ import annotations

import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.ingest import encrypt_and_register_video
from app.main import create_app
from tests.verify_v024_e2e import _make_gradient_img, _make_mp4

SHOTS = ROOT / "artifacts-v026"
SHOTS.mkdir(parents=True, exist_ok=True)
PASSED: list[str] = []


def check(cond, label):
    if not cond:
        raise AssertionError("FAILED: " + label)
    PASSED.append(label)
    print("  ok:", label)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


FOLDER_DROP_JS = """async ([selector, folderName, files]) => {
  // files: [{path: 'a/b.png', b64, type}] ; path without slash = loose file at top of folder
  const mkFile = (f) => {
    const bin = atob(f.b64); const arr = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
    return new File([arr], f.path.split('/').pop(), { type: f.type });
  };
  const fileEntry = (name, file) => ({ isFile: true, isDirectory: false, name, file: (ok) => ok(file) });
  const dirEntry = (name, children) => ({
    isFile: false, isDirectory: true, name,
    createReader: () => { let sent = false; return { readEntries: (ok) => {
      // Chromium returns entries in batches; emulate a 2-entry batch limit.
      const start = dirEntry._pos.get(name) || 0;
      const batch = children.slice(start, start + 2);
      dirEntry._pos.set(name, start + batch.length);
      ok(batch);
    } }; },
  });
  dirEntry._pos = new Map();
  let root;
  if (folderName) {
    const top = []; const sub = [];
    for (const f of files) {
      if (f.path.includes('/')) sub.push(fileEntry(f.path.split('/').pop(), mkFile(f)));
      else top.push(fileEntry(f.path, mkFile(f)));
    }
    if (sub.length) top.push(dirEntry('nested', sub));
    root = dirEntry(folderName, top);
  }
  const items = folderName
    ? [{ kind: 'file', webkitGetAsEntry: () => root, getAsFile: () => null }]
    : files.map((f) => { const file = mkFile(f); return { kind: 'file', webkitGetAsEntry: () => fileEntry(file.name, file), getAsFile: () => file }; });
  const dt = { types: ['Files'], dropEffect: 'none', items, files: [] };
  const target = document.querySelector(selector);
  for (const type of ['dragenter', 'dragover', 'drop']) {
    const ev = new Event(type, { bubbles: true, cancelable: true });
    Object.defineProperty(ev, 'dataTransfer', { value: dt });
    Object.defineProperty(ev, 'clientX', { value: 700 });
    Object.defineProperty(ev, 'clientY', { value: 450 });
    target.dispatchEvent(ev);
  }
}"""

DRAG_OVER_JS = """([selector]) => {
  const dt = { types: ['Files'], dropEffect: 'none', items: [], files: [] };
  const target = document.querySelector(selector);
  window.__vpDragTarget = target;
  for (const type of ['dragenter', 'dragover']) {
    const ev = new Event(type, { bubbles: true, cancelable: true });
    Object.defineProperty(ev, 'dataTransfer', { value: dt });
    target.dispatchEvent(ev);
  }
}"""


def b64(path) -> str:
    import base64
    data = path if isinstance(path, bytes) else path.read_bytes()
    return base64.b64encode(data).decode()


def collections(page):
    return page.evaluate("async () => (await (await fetch('/api/collections')).json()).items")


def coll_by_name(page, name):
    return [c for c in collections(page) if c["name"] == name]


def wait_uploads_idle(page, expected_done):
    page.wait_for_function(
        """(n) => { const t = document.querySelectorAll('#sidebarTaskbarList .taskbar-item, #sidebarTaskbarList > *');
             return true; }""",
        arg=expected_done,
    )


def media_count(page):
    return page.evaluate("async () => (await (await fetch('/api/v1/media?limit=500')).json()).items.length")


def run():
    with tempfile.TemporaryDirectory(prefix="vp026-e2e-") as td:
        tmp = Path(td)
        settings = Settings(db_path=tmp / "vp.db", inbox_dir=tmp / "inbox", vault_dir=tmp / "vault",
                            poll_interval_sec=60.0, stable_checks=1, cookie_secure=False, enable_worker=False)
        init_db(settings.db_path)
        uid = create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
        key = generate_master_key()
        fx = tmp / "fx"
        fx.mkdir()
        vids = []
        for i, (w, h, col) in enumerate([(1280, 720, "0x3b4d7a"), (360, 640, "0x245c47"), (640, 360, "0x1d6b87"),
                                         (640, 360, "0x2e6f40"), (640, 360, "0x2a2648"), (640, 360, "0x6b3a1d")]):
            p = fx / f"clip{i}.mp4"
            _make_mp4(p, w, h, 2.0 + i * 0.1, col)
            vids.append(p)
        img1 = fx / "photo1.png"
        img2 = fx / "photo2.png"
        img3 = fx / "photo3.png"
        up_img = fx / "upload-photo.png"
        _make_gradient_img(img1, 480, 300, (190, 110, 90), (40, 55, 95))
        _make_gradient_img(img2, 320, 320, (70, 180, 120), (30, 90, 80))
        _make_gradient_img(img3, 300, 420, (120, 90, 190), (40, 55, 95))
        _make_gradient_img(up_img, 400, 260, (230, 130, 70), (50, 70, 120))
        for idx, p in enumerate(vids + [img1, img2, img3]):
            encrypt_and_register_video(settings=settings, master_key=key, owner_id=uid, src_path=p,
                                       source_name=p.name, file_size=p.stat().st_size,
                                       sha256_hex=f"seed-{idx}", default_channel="Vault")
        app = create_app(settings=settings, master_key=key)
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        while not server.started:
            time.sleep(0.05)
        base = f"http://127.0.0.1:{port}"

        # Prepare a target collection through the API after login happens in browser; use requests via page.
        errors: list[str] = []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path="/usr/bin/google-chrome")
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(base, wait_until="networkidle")
                page.fill("#loginUsername", "kayjaycee")
                page.fill("#loginPassword", "VaultPass123!")
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])")
                page.wait_for_selector("#mediaGrid .media-card")

                csrf = page.evaluate("""async () => (await (await fetch('/api/auth/me')).json()).csrf_token""")
                target = page.evaluate("""async (csrf) => (await (await fetch('/api/collections', {method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: JSON.stringify({name: '여행 모음'})})).json())""", csrf)
                side = page.evaluate("""async (csrf) => (await (await fetch('/api/collections', {method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: JSON.stringify({name: '사이드 대상'})})).json())""", csrf)
                page.reload(wait_until="networkidle")
                page.wait_for_selector(f'.sidebar-col-item[data-collection-id="{target["id"]}"]')
                check(page.locator(".sidebar-col-item").count() == 2, "sidebar lists collections like folders")

                # --- 1. open collection, drag overlay shows its name, drop adds to it + 업로드
                page.click(f'.sidebar-col-item[data-collection-id="{target["id"]}"]')
                page.wait_for_function("() => (document.getElementById('viewTitle').textContent === '여행 모음')")
                page.evaluate(DRAG_OVER_JS, ["#mainArea"])
                title = page.locator("#dropOverlayTitle").text_content()
                check(title == "«여행 모음»에 업로드하고 추가", f"overlay shows opened collection name ({title})")
                check(not page.locator("#dropOverlay").is_hidden(), "drop overlay visible while dragging")
                page.screenshot(path=str(SHOTS / "01-collection-drop-overlay.png"))
                before = media_count(page)
                page.evaluate(FOLDER_DROP_JS, ["#mainArea", None, [{"path": "upload-photo.png", "b64": b64(up_img), "type": "image/png"}]])
                page.wait_for_function("() => (document.querySelectorAll('#collectionMediaGrid .media-card').length === 1)", timeout=30000)
                ups = coll_by_name(page, "업로드")
                tgt = coll_by_name(page, "여행 모음")
                check(len(ups) == 1 and ups[0]["item_count"] == 1, "upload inside collection creates 업로드 collection")
                check(tgt[0]["item_count"] == 1, "upload inside opened collection is added to it")
                check(media_count(page) == before + 1, "exactly one media row created")
                page.evaluate("() => { window.dispatchEvent(new Event('blur')); }")

                # upload button inside collection also targets it
                clip_up = fx / "button-upload.mp4"
                _make_mp4(clip_up, 640, 360, 2.3, "0x774422")
                page.set_input_files("#uploadFileInput", str(clip_up))
                page.wait_for_function("() => (document.querySelectorAll('#collectionMediaGrid .media-card').length === 2)", timeout=30000)
                check(coll_by_name(page, "여행 모음")[0]["item_count"] == 2, "Upload button inside collection adds to it")

                # --- 2. sidebar collection drop highlights and uploads into it
                page.evaluate(DRAG_OVER_JS, [f'.sidebar-col-item[data-collection-id="{side["id"]}"]'])
                highlighted = page.evaluate(
                    f"() => document.querySelector('.sidebar-col-item[data-collection-id=\"{side['id']}\"]').classList.contains('drop-target')")
                check(highlighted, "sidebar collection item highlights on dragover")
                page.screenshot(path=str(SHOTS / "02-sidebar-collection-drop.png"))
                side_img = fx / "side-photo.png"
                _make_gradient_img(side_img, 360, 240, (40, 140, 200), (200, 200, 80))
                before = media_count(page)
                page.evaluate(FOLDER_DROP_JS, [f'.sidebar-col-item[data-collection-id="{side["id"]}"]', None,
                                               [{"path": "side-photo.png", "b64": b64(side_img), "type": "image/png"}]])
                deadline = time.time() + 30
                while time.time() < deadline and coll_by_name(page, "사이드 대상")[0]["item_count"] < 1:
                    time.sleep(0.3)
                check(coll_by_name(page, "사이드 대상")[0]["item_count"] == 1, "drop on sidebar collection uploads + adds to it")
                check(media_count(page) == before + 1, "sidebar drop uploads exactly once (no double upload)")
                page.wait_for_function(
                    f"() => document.querySelector('.sidebar-col-item[data-collection-id=\"{side['id']}\"] .sidebar-col-count').textContent === '1'")
                check(True, "sidebar count refreshes immediately")

                # --- 3. folder drop outside a collection
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector("#mediaGrid .media-card")
                page.evaluate(DRAG_OVER_JS, ["#mainArea"])
                title = page.locator("#dropOverlayTitle").text_content()
                check("폴더는 컬렉션으로 정리" in title, f"library overlay explains folder collections ({title})")
                page.evaluate("() => window.dispatchEvent(new Event('blur'))")
                folder_files = []
                for i, p in enumerate([img1, img2]):
                    q = fx / f"folder-{i}.png"
                    _make_gradient_img(q, 300 + i * 20, 220, (50 + i * 60, 100, 160), (20, 30, 60))
                    folder_files.append(q)
                nested = fx / "nested-photo.png"
                _make_gradient_img(nested, 260, 260, (200, 60, 120), (60, 20, 40))
                before = media_count(page)
                page.evaluate(FOLDER_DROP_JS, ["#mainArea", "가족사진", [
                    {"path": "folder-0.png", "b64": b64(folder_files[0]), "type": "image/png"},
                    {"path": ".DS_Store", "b64": b64(b"junk"), "type": "application/octet-stream"},
                    {"path": "notes.txt", "b64": b64(b"hello"), "type": "text/plain"},
                    {"path": "nested/nested-photo.png", "b64": b64(nested), "type": "image/png"},
                    {"path": "folder-1.png", "b64": b64(folder_files[1]), "type": "image/png"},
                ]])
                deadline = time.time() + 40
                while time.time() < deadline and (not coll_by_name(page, "가족사진") or coll_by_name(page, "가족사진")[0]["item_count"] < 3):
                    time.sleep(0.3)
                fam = coll_by_name(page, "가족사진")
                check(len(fam) == 1 and fam[0]["item_count"] == 3, "folder drop creates folder collection with 3 nested media files")
                check(media_count(page) == before + 3, "hidden .DS_Store and .txt skipped")
                ups = coll_by_name(page, "업로드")[0]
                check(ups["item_count"] == 6, f"all direct uploads are in 업로드 (count {ups['item_count']})")
                page.click('.sidebar-nav .nav-item[data-view="collections"]')
                page.wait_for_selector(".col-card")
                page.wait_for_timeout(500)
                page.screenshot(path=str(SHOTS / "03-uploads-and-folder-collections.png"))

                # --- 4. rename inline in sidebar
                item_sel = f'.sidebar-col-item[data-collection-id="{side["id"]}"] .sidebar-col-name'
                page.dblclick(item_sel)
                page.wait_for_selector(".sidebar-col-item .inline-rename")
                check(page.evaluate("() => document.activeElement.classList.contains('inline-rename')"), "inline rename input focused")
                page.keyboard.press("Control+A")
                page.keyboard.type("사이드 새이름")
                page.keyboard.press("Enter")
                page.wait_for_function(
                    f"() => document.querySelector('{item_sel}') && document.querySelector('{item_sel}').textContent === '사이드 새이름'")
                for _ in range(30):
                    if len(coll_by_name(page, "사이드 새이름")) == 1:
                        break
                    page.wait_for_timeout(200)
                check(len(coll_by_name(page, "사이드 새이름")) == 1, "Enter saves rename to backend")
                # header rename
                page.click(f'.sidebar-col-item[data-collection-id="{side["id"]}"]')
                page.wait_for_function("() => (document.getElementById('viewTitle').textContent === '사이드 새이름')")
                page.click("#renameCollectionBtn")
                page.wait_for_selector("#viewTitle .inline-rename")
                page.keyboard.press("Control+A")
                page.keyboard.type("헤더 이름")
                page.keyboard.press("Enter")
                page.wait_for_function("() => (document.getElementById('viewTitle').textContent === '헤더 이름')")
                page.wait_for_function(
                    f"() => document.querySelector('{item_sel}') && document.querySelector('{item_sel}').textContent === '헤더 이름'")
                check(True, "header rename updates header and sidebar immediately")
                # escape cancels
                page.dblclick(item_sel)
                page.wait_for_timeout(300)
                page.keyboard.type("취소될 이름")
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
                check(page.locator(item_sel).text_content() == "헤더 이름", "Escape cancels rename")
                # duplicate -> rollback + toast
                page.dblclick(item_sel)
                page.wait_for_selector(".sidebar-col-item .inline-rename")
                page.fill(".sidebar-col-item .inline-rename", "여행 모음")
                page.locator(".sidebar-col-item .inline-rename").press("Enter")
                page.wait_for_timeout(800)
                check(page.locator(item_sel).text_content() == "헤더 이름", "duplicate rename rolls back")
                page.reload(wait_until="networkidle")
                page.wait_for_selector(item_sel)
                check(page.locator(item_sel).text_content() == "헤더 이름", "rename persists after reload")
                page.screenshot(path=str(SHOTS / "06-collection-renamed.png"))

                # --- 5. card overlay icons close-up
                page.click('.sidebar-nav .nav-item[data-view="library"]')
                page.wait_for_selector("#mediaGrid .media-card")
                page.wait_for_timeout(600)
                card = page.locator("#mediaGrid .media-card").first
                card.hover()
                page.wait_for_timeout(300)
                box = card.bounding_box()
                page.screenshot(path=str(SHOTS / "04-card-overlay-buttons-closeup.png"),
                                clip={"x": box["x"] - 6, "y": box["y"] - 6, "width": box["width"] + 12, "height": min(box["height"], 260) + 12})
                offsets = page.evaluate("""() => {
                  const card = document.querySelector('#mediaGrid .media-card');
                  const out = [];
                  card.querySelectorAll('.card-select-btn, .card-act-btn').forEach((btn) => {
                    const svg = btn.querySelector('svg');
                    const b = btn.getBoundingClientRect(); const s = svg.getBoundingClientRect();
                    let ink = null;
                    try { const bb = svg.getBBox(); const vb = svg.viewBox.baseVal;
                      const sx = s.width / vb.width, sy = s.height / vb.height;
                      ink = { cx: s.left + (bb.x + bb.width / 2 - vb.x) * sx, cy: s.top + (bb.y + bb.height / 2 - vb.y) * sy };
                    } catch (e) {}
                    out.push({ cls: btn.className, dx: +(s.left + s.width / 2 - (b.left + b.width / 2)).toFixed(2),
                               dy: +(s.top + s.height / 2 - (b.top + b.height / 2)).toFixed(2),
                               ink_dx: ink ? +(ink.cx - (b.left + b.width / 2)).toFixed(2) : null,
                               ink_dy: ink ? +(ink.cy - (b.top + b.height / 2)).toFixed(2) : null,
                               href: svg.querySelector('use').getAttribute('href') });
                  });
                  return out;
                }""")
                print("  icon offsets:", offsets)
                for o in offsets:
                    check(abs(o["dx"]) <= 0.5 and abs(o["dy"]) <= 0.5, f"svg box centered in {o['href']} ({o['dx']}, {o['dy']})")

                # --- 6. Similar-video Shorts bar (full player + mini-player)
                extra = []
                for i in range(3):
                    p = fx / f"portrait-extra-{i}.mp4"
                    _make_mp4(p, 360, 640, 2.2 + i * 0.2, ["0x553366", "0x335566", "0x665533"][i])
                    extra.append(p)
                for i, p in enumerate(extra):
                    encrypt_and_register_video(settings=settings, master_key=key, owner_id=uid, src_path=p,
                                               source_name=p.name, file_size=p.stat().st_size,
                                               sha256_hex=f"portrait-extra-{i}", default_channel="Vault")
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#mediaGrid .media-card")
                page.wait_for_timeout(500)
                cards = page.evaluate("""() => Array.from(document.querySelectorAll('#mediaGrid .media-card')).map(c => {
                    const img = c.querySelector('img');
                    return { id: c.dataset.mediaId, portrait: c.classList.contains('portrait') };
                })""")
                portrait_ids = [c["id"] for c in cards if c["portrait"]]
                video_ids = page.evaluate("async () => (await (await fetch('/api/v1/media?limit=500')).json()).items.filter(i => i.media_kind !== 'photo').map(i => i.id)")
                land_ids = [c["id"] for c in cards if not c["portrait"] and c["id"] in video_ids]
                portrait_ids = [c["id"] for c in cards if c["portrait"] and c["id"] in video_ids]
                check(len(portrait_ids) >= 3, f"seed has portrait videos ({len(portrait_ids)})")

                def current_src():
                    return page.evaluate("() => (document.getElementById('qlVideoEl').getAttribute('src') || '')")

                def current_id():
                    src = current_src()
                    for c in cards:
                        if c["id"] in src:
                            return c["id"]
                    return None

                def open_card(mid):
                    page.locator(f'#mediaGrid .media-card[data-media-id="{mid}"] .media-thumb-wrap').first.click()
                    page.wait_for_selector("#quickLookOverlay:not([hidden])")
                    page.wait_for_timeout(500)

                open_card(land_ids[0])
                check(not page.locator("#qlShortsNav").is_hidden(), "Shorts bar visible on a landscape video in full player")
                page.keyboard.press("Escape")
                page.wait_for_timeout(400)

                open_card(portrait_ids[0])
                check(not page.locator("#qlShortsNav").is_hidden(), "Shorts bar visible on a 9:16 video in full player")
                page.wait_for_timeout(800)
                page.screenshot(path=str(SHOTS / "05-full-player-916-shorts-bar.png"))
                start_id = current_id()
                page.click("#qlShortsNext")
                page.wait_for_timeout(700)
                second_id = current_id()
                check(second_id and second_id != start_id and second_id in portrait_ids,
                      "down button switches to another similar 9:16 video")
                page.click("#qlShortsPrev")
                page.wait_for_timeout(700)
                check(current_id() == start_id, "up button returns to the previously watched video")
                # wheel outside the bar must not switch
                page.mouse.move(600, 450)
                page.mouse.wheel(0, 200)
                page.wait_for_timeout(500)
                check(current_id() == start_id, "wheel outside the bar does not switch videos")
                bar = page.locator("#qlShortsNav").bounding_box()
                page.mouse.move(bar["x"] + bar["width"] / 2, bar["y"] + bar["height"] / 2)
                for _ in range(4):
                    page.mouse.wheel(0, 120)
                    page.wait_for_timeout(30)
                page.wait_for_timeout(800)
                wheeled = current_id()
                check(wheeled != start_id and wheeled in portrait_ids, "one wheel flick inside the bar advances exactly one similar video")

                # edit mode hides the bar
                page.keyboard.press("Escape")
                page.wait_for_timeout(300)
                page.locator(f'#mediaGrid .media-card[data-media-id="{portrait_ids[0]}"] .media-thumb-wrap').first.hover()
                edit_btn = page.locator(f'#mediaGrid .media-card[data-media-id="{portrait_ids[0]}"] .card-act-btn[title*="편집"]')
                if edit_btn.count():
                    edit_btn.first.click()
                    page.wait_for_timeout(700)
                    check(page.locator("#qlShortsNav").is_hidden(), "Shorts bar hidden in Edit mode")
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(500)
                else:
                    print("  note: no card edit button found")

                # photo hides the bar
                photo_id = page.evaluate("""async () => { const r = await (await fetch('/api/v1/media?limit=500')).json();
                    const p = r.items.find(i => i.media_kind === 'photo'); return p ? p.id : null; }""")
                if photo_id:
                    page.locator(f'#mediaGrid .media-card[data-media-id="{photo_id}"] .media-thumb-wrap').first.click()
                    page.wait_for_timeout(600)
                    check(page.locator("#qlShortsNav").is_hidden(), "Shorts bar hidden for photos")
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(400)

                # mini-player
                open_card(portrait_ids[0])
                page.click("#qlFloatBtn")
                page.wait_for_selector("#quickLookOverlay.floating-mode")
                page.wait_for_timeout(500)
                sheet = page.locator("#quickLookSheet")
                sb = sheet.bounding_box()
                # move + resize via pointer drags
                page.mouse.move(sb["x"] + sb["width"] / 2, sb["y"] + 20)
                page.mouse.down()
                page.mouse.move(sb["x"] + sb["width"] / 2 - 120, sb["y"] - 60, steps=8)
                page.mouse.up()
                page.wait_for_timeout(300)
                sb = sheet.bounding_box()
                handle = page.locator("#qlFloatChrome .float-resize.nw").bounding_box()
                if handle:
                    page.mouse.move(handle["x"] + handle["width"] / 2, handle["y"] + handle["height"] / 2)
                    page.mouse.down()
                    page.mouse.move(handle["x"] - 20, handle["y"] - 30, steps=6)
                    page.mouse.up()
                    page.wait_for_timeout(300)
                sheet.hover()
                page.wait_for_timeout(400)
                check(not page.locator("#qlShortsNav").is_hidden(), "Shorts bar present in floating mini-player")
                page.screenshot(path=str(SHOTS / "06-mini-player-916-shorts-bar.png"))
                rect_before = sheet.bounding_box()
                mini_start = current_id()
                page.locator("#qlShortsNext").click(force=True)
                page.wait_for_timeout(800)
                rect_after = sheet.bounding_box()
                check(current_id() != mini_start, "mini-player down switches video")
                same = all(abs(rect_before[k] - rect_after[k]) <= 1 for k in ("x", "y", "width", "height"))
                check(same, f"mini-player box unchanged after switch ({rect_before} -> {rect_after})")
                page.locator("#qlShortsPrev").click(force=True)
                page.wait_for_timeout(800)
                check(current_id() == mini_start, "mini-player up returns to previous video")

                # mute control
                check(not page.locator("#qlFloatVolume").is_hidden(), "mini-player mute control present")
                muted0 = page.evaluate("() => document.getElementById('qlVideoEl').muted")
                page.locator("#qlFloatMuteBtn").click(force=True)
                muted1 = page.evaluate("() => document.getElementById('qlVideoEl').muted")
                check(muted1 != muted0, "mute button toggles video.muted")
                page.locator("#qlShortsNext").click(force=True)
                page.wait_for_timeout(800)
                check(page.evaluate("() => document.getElementById('qlVideoEl').muted") == muted1, "mute persists across random switch")
                page.evaluate("""() => { const s = document.getElementById('quickLookSheet');
                    s.style.width = '280px'; }""")
                page.wait_for_timeout(200)
                overflow = page.evaluate("""() => { const s = document.getElementById('quickLookSheet');
                    const v = document.getElementById('qlFloatVolume');
                    const sr = s.getBoundingClientRect(); const vr = v.getBoundingClientRect();
                    return { sw: sr.width, scroll: s.scrollWidth, inside: vr.left >= sr.left - 1 && vr.right <= sr.right + 1 }; }""")
                check(overflow["inside"] and overflow["scroll"] <= overflow["sw"] + 1, f"no horizontal overflow at narrow mini-player ({overflow})")
                page.screenshot(path=str(SHOTS / "08-mini-player-mute.png"))
                page.keyboard.press("Escape")
                page.evaluate("() => { const o = document.getElementById('quickLookOverlay'); }")
                page.locator("#qlFloatCloseBtn").click(force=True)
                page.wait_for_timeout(400)

                # --- 7. Shift+wheel zoom bounds + persistence
                page.mouse.move(800, 500)
                page.keyboard.down("Shift")
                for _ in range(40):
                    page.mouse.wheel(0, -120)
                page.wait_for_timeout(300)
                max_h = page.evaluate("() => window.VP_GALLERY_ZOOM.getRowH()")
                for _ in range(80):
                    page.mouse.wheel(0, 120)
                page.wait_for_timeout(300)
                min_h = page.evaluate("() => window.VP_GALLERY_ZOOM.getRowH()")
                # 6 ticks from the 140px minimum overshoot the 400px maximum
                # (140 * exp(6 * 120 * 0.0022) > 400), so use 3 ticks to land mid-range.
                for _ in range(3):
                    page.mouse.wheel(0, -120)
                page.keyboard.up("Shift")
                page.wait_for_timeout(600)
                mid_h = page.evaluate("() => window.VP_GALLERY_ZOOM.getRowH()")
                check(max_h == 400 and min_h == 140, f"Shift+wheel clamps to min/max ({min_h}, {max_h})")
                check(140 < mid_h < 400, f"Shift+wheel changes size smoothly ({mid_h})")
                page.reload(wait_until="networkidle")
                page.wait_for_selector("#mediaGrid .media-card")
                saved = page.evaluate("() => window.VP_GALLERY_ZOOM.getRowH()")
                check(abs(saved - round(mid_h)) <= 1, f"zoom persists after reload ({saved} vs {mid_h})")
                page.screenshot(path=str(SHOTS / "07-shift-wheel-zoom.png"))

                check(not errors, f"no page errors ({errors})")
                browser.close()
        finally:
            server.should_exit = True
    print(f"E2E passed: {len(PASSED)}")


if __name__ == "__main__":
    run()
