"""Starting a photo edit from the viewer must not reuse an earlier edit."""

import base64
import io
import itertools
import socket
import threading
import time
import urllib.request
from pathlib import Path

import pytest
import uvicorn
from PIL import Image, ImageDraw

from app.auth import create_user
from app.config import Settings
from app.crypto import generate_master_key
from app.db import init_db
from app.main import create_app


def _photo(marker: int) -> Image.Image:
    img = Image.new("RGB", (1200, 800))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, 599, 399), fill=(220, 30, 30))
    draw.rectangle((600, 0, 1199, 399), fill=(30, 200, 30))
    draw.rectangle((0, 400, 599, 799), fill=(30, 30, 220))
    draw.rectangle((600, 400, 1199, 799), fill=(220, 220, 30))
    img.putpixel((0, 0), (marker, marker, marker))
    return img


@pytest.fixture(scope="module")
def editor_page(tmp_path_factory):
    sync_api = pytest.importorskip("playwright.sync_api")
    root = tmp_path_factory.mktemp("photo-edit-session")
    cfg = Settings(
        db_path=root / "vp.db",
        vault_dir=root / "vault",
        inbox_dir=root / "inbox",
        tmp_dir=root / "tmp",
        enable_worker=False,
        cookie_secure=False,
    )
    cfg.vault_dir.mkdir(parents=True, exist_ok=True)
    init_db(cfg.db_path)
    create_user(cfg.db_path, "alice", "AlicePass1234!", is_admin=True)
    app = create_app(settings=cfg, master_key=generate_master_key())
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"{base}/healthz", timeout=0.5):
                    break
            except OSError:
                time.sleep(0.05)
        with sync_api.sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            options = {"headless": True}
            if chrome.exists():
                options["executable_path"] = str(chrome)
            browser = p.chromium.launch(**options)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.goto(base)
                page.fill("#loginUsername", "alice")
                page.fill("#loginPassword", "AlicePass1234!")
                page.click("#loginForm button[type=submit]")
                page.wait_for_selector("#appShell:not([hidden])")
                yield page, base
            finally:
                browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


_markers = itertools.count(1)


@pytest.mark.parametrize(
    "scenario, expected_rotation, previous_rotation",
    [
        ("fresh", 90, 1),
        ("back", 90, 1),
        ("back", 90, 3),
        ("other_photo", 90, 1),
        ("minimize_reopen", 90, 1),
        ("restore_minimized", 180, 1),
    ],
)
def test_new_photo_edit_does_not_reuse_previous_edit(
    editor_page, scenario, expected_rotation, previous_rotation
):
    page, base = editor_page

    def upload(name):
        buf = io.BytesIO()
        _photo(next(_markers)).save(buf, format="PNG")
        return page.evaluate(
            """async ({ b64, name }) => {
              const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
              const file = new File([bytes], name, { type: "image/png" });
              await window.VP_API.uploadMedia(file, () => {}).promise;
            }""",
            {"b64": base64.b64encode(buf.getvalue()).decode("ascii"), "name": name},
        )

    marker = next(_markers)
    first = f"first_{marker}.png"
    second = f"second_{marker}.png"
    upload(first)
    if scenario == "other_photo":
        upload(second)
    page.evaluate("() => sessionStorage.clear()")
    page.reload()
    page.wait_for_selector("#appShell:not([hidden])")

    def enter_edit():
        page.click("#qlPhotoEditBtn")
        page.wait_for_selector("#qlPhotoEditDock:not([hidden])")
        page.wait_for_selector("#photoToolRotate", state="visible")

    card = page.locator("#mediaGrid .media-card").filter(
        has=page.locator(f'.card-title[title="{first[:-4]}"]')
    )
    card.locator(".media-thumb-wrap").click()
    page.wait_for_selector("#qlPhotoStage:not([hidden])")
    enter_edit()

    if scenario != "fresh":
        for _ in range(previous_rotation):
            page.click("#photoToolRotate")
        page.click("#photoToolCrop")
        page.click("#photoToolCrop")
        if scenario == "other_photo":
            page.click("#photoSaveOverwrite")

        if scenario in ("minimize_reopen", "restore_minimized"):
            page.click("#photoEdMinBtn")
            page.wait_for_selector("#quickLookOverlay", state="hidden")
            if scenario == "restore_minimized":
                # The sidebar tray moved to the top-bar activity panel (v1.6.4).
                page.click('[data-testid="activity-open"]')
                page.locator('[data-activity-key^="draft:"]').filter(has_text=first[:-4]).locator('[data-testid="activity-restore"]').click()
                page.wait_for_selector("#qlPhotoEditDock:not([hidden])")
            else:
                card.locator(".media-thumb-wrap").click()
                enter_edit()
        else:
            page.click("#photoEdCancelBtn")
            ok_btn = page.locator('[data-testid="confirm-ok"]')
            try:
                ok_btn.wait_for(state="visible", timeout=1500)
                ok_btn.click()
            except Exception:
                pass
            page.wait_for_selector("#qlPhotoEditBtn", state="visible", timeout=5000)
            if scenario == "other_photo":
                # Move to the other photo inside the same viewer.
                total = int(page.locator("#qlPhotoCounter").inner_text().split("/")[1])
                for _ in range(total):
                    page.keyboard.press("ArrowRight")
                    if page.locator("#qlPhotoTitle").inner_text() == second[:-4]:
                        break
                assert page.locator("#qlPhotoTitle").inner_text() == second[:-4]
            enter_edit()

    history_available = (
        page.locator("#photoToolUndo").is_enabled()
        or page.locator("#photoToolRedo").is_enabled()
    )
    page.click("#photoToolRotate")
    assert "active" in (page.locator("#photoSaveCopy").get_attribute("class") or "")
    page.click("#photoSaveCopy")
    with page.expect_response(lambda resp: resp.url.endswith("/edit-photo")) as pending:
        page.click("#photoSaveBtn")
    response = pending.value
    assert response.ok, response.text()
    saved = response.json()
    downloaded = page.request.get(base + saved["download_url"])
    assert downloaded.ok
    actual = Image.open(io.BytesIO(downloaded.body())).convert("RGB")

    expected = _photo(1)
    for _ in range((expected_rotation // 90) % 4):
        expected = expected.transpose(Image.Transpose.ROTATE_270)
    # F057: initial crop is full-frame (0,0,1,1)

    assert actual.size == expected.size
    for fx in (0.25, 0.75):
        for fy in (0.25, 0.75):
            point = (int(actual.width * fx), int(actual.height * fy))
            diff = [
                abs(a - b)
                for a, b in zip(actual.getpixel(point), expected.getpixel(point))
            ]
            assert max(diff) <= 30, (point, actual.getpixel(point), expected.getpixel(point))
    if scenario != "restore_minimized":
        assert not history_available, "New edit retained history from an earlier edit"
