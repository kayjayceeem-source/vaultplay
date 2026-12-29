"""Shared helpers for the v1.6.4 result-verification tests (audit coverage items).

All tests run against an isolated mock server (``_Server``) with synthetic media.
Helpers wait on real UI/server state (Playwright auto-wait, wait_for_function,
expect_response) and never rely on fixed sleeps for correctness.
"""
from __future__ import annotations

import json
import subprocess
import time
import uuid
from pathlib import Path

from app.db import db_conn, db_write_conn
from test_v161_d_behavior_extra import _Server, _launch  # noqa: F401  (re-exported)
from test_v163_workflows import (  # noqa: F401
    _attach_error_guards,
    _decrypt_media,
    _ffprobe,
    _make_audio,
    _make_color_video,
    _make_photo,
    _make_portrait,
)

RUN = uuid.uuid4().hex[:8]


def uid(prefix: str) -> str:
    """Unique sample name per run so reruns never collide with leftovers."""
    return f"{prefix}_{RUN}_{uuid.uuid4().hex[:6]}"


class Api:
    """Thin JSON client bound to a Playwright page's request context (shares cookies)."""

    def __init__(self, page, base: str):
        self.page = page
        self.base = base
        self.csrf = None

    def login(self, username: str = "tester", password: str = "Password123!") -> str:
        r = self.page.request.post(self.base + "/api/auth/login", data={"username": username, "password": password})
        assert r.ok, r.text()
        self.csrf = r.json()["csrf_token"]
        return self.csrf

    def _h(self, extra=None):
        h = {"X-CSRF-Token": self.csrf} if self.csrf else {}
        if extra:
            h.update(extra)
        return h

    def get(self, path: str):
        r = self.page.request.get(self.base + path)
        assert r.ok, f"GET {path}: {r.status} {r.text()}"
        return r.json()

    def send(self, method: str, path: str, body=None, *, ok: bool = True):
        kw = {"headers": self._h({"Content-Type": "application/json"})}
        if body is not None:
            kw["data"] = json.dumps(body)
        r = getattr(self.page.request, method)(self.base + path, **kw)
        if ok:
            assert r.ok, f"{method.upper()} {path}: {r.status} {r.text()}"
        if r.status == 204 or not r.text():
            return {"status": r.status}
        try:
            return r.json()
        except Exception:
            return {"status": r.status, "text": r.text()}

    def post(self, path, body=None, **kw):
        return self.send("post", path, body, **kw)

    def patch(self, path, body=None, **kw):
        return self.send("patch", path, body, **kw)

    def delete(self, path, body=None, **kw):
        return self.send("delete", path, body, **kw)

    def upload(self, path: Path, mime: str) -> str:
        r = self.page.request.post(
            self.base + "/api/media/upload",
            headers=self._h(),
            multipart={"file": {"name": path.name, "mimeType": mime, "buffer": path.read_bytes()}},
        )
        assert r.status in (200, 201), r.text()
        return r.json()["item"]["id"]

    def media(self, **params) -> list[dict]:
        from urllib.parse import urlencode
        q = urlencode({k: v for k, v in params.items() if v is not None})
        data = self.get("/api/media" + ("?" + q if q else ""))
        return data.get("items", data if isinstance(data, list) else [])

    def media_ids(self, **params) -> list[str]:
        return [m["id"] for m in self.media(**params)]


def login_ui(page, base: str, username: str = "tester", password: str = "Password123!") -> Api:
    api = Api(page, base)
    api.login(username, password)
    page.goto(base)
    page.wait_for_selector("#appShell", state="visible", timeout=15000)
    return api


def db_rows(srv, sql: str, params=()) -> list[dict]:
    with db_conn(srv.app.state.settings.db_path) as con:
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def db_exec(srv, sql: str, params=()) -> None:
    with db_write_conn(srv.app.state.settings.db_path) as con:
        con.execute(sql, params)


def owner_id(srv, username: str = "tester") -> int:
    return db_rows(srv, "SELECT id FROM users WHERE username = ?", (username,))[0]["id"]


def wait_until(page, predicate, timeout: float = 10.0, interval_ms: int = 50, what: str = "condition"):
    """Poll a Python predicate (e.g. a DB/API check) until truthy; returns its value."""
    deadline = time.monotonic() + timeout
    while True:
        val = predicate()
        if val:
            return val
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        page.wait_for_timeout(interval_ms)


def visible_cards(page, grid: str = "#mediaGrid") -> list[str]:
    return page.evaluate(
        """g => Array.from(document.querySelectorAll(g + ' [data-media-id]'))
            .filter(c => c.offsetParent !== null || c.getClientRects().length)
            .map(c => c.getAttribute('data-media-id'))""",
        grid,
    )


def wait_cards(page, expected_ids, grid: str = "#mediaGrid", timeout: int = 10000, exact: bool = True):
    """Wait until the visible cards in grid equal (or contain) expected ids."""
    exp = sorted(expected_ids)
    page.wait_for_function(
        """([g, exp, exact]) => {
            const ids = Array.from(document.querySelectorAll(g + ' [data-media-id]'))
              .filter(c => c.offsetParent !== null || c.getClientRects().length)
              .map(c => c.getAttribute('data-media-id'));
            const s = Array.from(new Set(ids)).sort();
            if (exact) return JSON.stringify(s) === JSON.stringify(exp);
            return exp.every(e => s.includes(e));
        }""",
        arg=[grid, exp, exact],
        timeout=timeout,
    )


def confirm_visible(page) -> bool:
    return page.evaluate("() => { const l = document.getElementById('modalLayer'); return !!l && !l.hidden && !!l.querySelector('[data-testid=confirm-ok]'); }")


def expect_confirm(page, timeout: int = 5000):
    page.wait_for_function(
        "() => { const l = document.getElementById('modalLayer'); return !!l && !l.hidden && !!l.querySelector('[data-testid=confirm-ok]'); }",
        timeout=timeout,
    )


def answer_confirm(page, ok: bool):
    sel = '[data-testid="confirm-ok"]' if ok else '[data-testid="confirm-cancel"]'
    page.locator("#modalLayer " + sel).click()
    page.wait_for_function("() => { const l = document.getElementById('modalLayer'); return !l || l.hidden; }", timeout=5000)


def undo_toast_visible(page) -> bool:
    return page.locator('[data-testid="toast-undo"]:visible').count() > 0


def click_undo(page):
    btn = page.locator('[data-testid="toast-undo"]:visible').last
    btn.wait_for(state="visible", timeout=5000)
    btn.click()


def nav(page, testid: str):
    page.locator(f'[data-testid="{testid}"]').first.click()


def make_video(path: Path, *, dur: float = 3.0, size: str = "640x360", color: str | None = None, audio: bool = True, fps: int = 24) -> Path:
    src = f"color=c={color}:s={size}:r={fps}:d={dur}" if color else f"testsrc2=size={size}:rate={fps}:duration={dur}"
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}", "-c:a", "aac", "-shortest"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True, timeout=60)
    return path


def unique_copy(src: Path, dst: Path) -> Path:
    """Append a unique MP4 free atom so SHA-256 dedup does not merge identical samples."""
    tag = uuid.uuid4().hex.encode()
    atom = (len(tag) + 8).to_bytes(4, "big") + b"free" + tag
    dst.write_bytes(src.read_bytes() + atom)
    return dst
