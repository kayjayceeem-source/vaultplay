"""Playwright check for v0.2.1: reload keeps session, library renders, scope pills stay one line."""

from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

import uvicorn
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app.auth import create_user  # noqa: E402
from app.config import Settings  # noqa: E402
from app.crypto import generate_master_key  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import create_app  # noqa: E402
from verify_ui import _free_port, _make_clip, _wait_health  # noqa: E402

SHOT = ROOT / "shots" / "v021-reload-verified.png"
USER, PASSWORD = "tester", "VaultPass123!"


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: object = "") -> None:
        results.append((name, bool(ok), str(detail)))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" ({detail})" if detail != "" else ""), flush=True)

    with tempfile.TemporaryDirectory(prefix="vp-v021-") as tmp:
        root = Path(tmp)
        settings = Settings(
            db_path=root / "vaultplay.db",
            inbox_dir=root / "inbox",
            vault_dir=root / "vault",
            poll_interval_sec=60.0,
            stable_checks=1,
            cookie_secure=False,
            enable_worker=False,
        )
        init_db(settings.db_path)
        create_user(settings.db_path, USER, PASSWORD, is_admin=True)
        app = create_app(settings=settings, master_key=generate_master_key())
        for i, src in enumerate(["testsrc2", "smptebars", "mandelbrot", "rgbtestsrc"], start=1):
            _make_clip(settings.inbox_dir / f"sample-clip-{i}.mp4", src, 640, 360, 3, 400 + i * 30)
        seeded = app.state.ingest_worker.scan_once()
        check("seeded synthetic clips", len(seeded) == 4, len(seeded))

        port = _free_port()
        base = f"http://127.0.0.1:{port}"
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        _wait_health(base)

        token = app.state.asset_token
        try:
            with sync_playwright() as p:
                chrome = Path("/usr/bin/google-chrome")
                kw = {"executable_path": str(chrome)} if chrome.exists() else {}
                browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"], **kw)
                page = browser.new_context(viewport={"width": 1440, "height": 900}).new_page()
                errors: list[str] = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                static_seen: list[str] = []
                page.on("request", lambda r: static_seen.append(r.url.split("/static/")[1]) if "/static/" in r.url else None)

                page.goto(base, wait_until="networkidle")
                check("login gate visible before login", page.locator("#loginGate").is_visible())
                page.fill("#loginUsername", USER)
                page.fill("#loginPassword", PASSWORD)
                page.click("#loginSubmit")
                page.wait_for_selector("#appShell:not([hidden])")
                page.wait_for_function("document.querySelectorAll('#grid .card').length >= 4", timeout=10000)
                cards = page.locator("#grid .card").count()
                check("library renders videos after login", cards >= 4, cards)

                page.reload(wait_until="networkidle")
                page.wait_for_timeout(800)
                check("reload: html marks session", page.evaluate("document.documentElement.dataset.hasSession") == "1")
                check("reload: app shell visible", page.locator("#appShell").is_visible())
                check("reload: login gate hidden", not page.locator("#loginGate").is_visible())
                page.wait_for_function("document.querySelectorAll('#grid .card').length >= 4", timeout=10000)
                cards = page.locator("#grid .card").count()
                check("reload: library still renders videos", cards >= 4, cards)

                unversioned = [s for s in static_seen if "?v=" + token not in s]
                check("all static requests carry ?v=token", not unversioned, f"{len(static_seen)} requests")

                for width in (1440, 768, 420):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.wait_for_timeout(300)
                    boxes = [page.locator(f'.scope-btn[data-scope="{s}"]').bounding_box() for s in ("all", "originals", "edited")]
                    heights = [round(b["height"], 1) for b in boxes]
                    tops = {round(b["y"]) for b in boxes}
                    check(f"scope pills single-line at {width}px", all(h <= 40 for h in heights) and len(tops) == 1, heights)

                page.set_viewport_size({"width": 1440, "height": 900})
                page.wait_for_timeout(300)
                SHOT.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(SHOT))
                check("no page JS errors", not errors, errors)
                browser.close()
        finally:
            server.should_exit = True

    failed = [r for r in results if not r[1]]
    print(f"{len(results) - len(failed)}/{len(results)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
