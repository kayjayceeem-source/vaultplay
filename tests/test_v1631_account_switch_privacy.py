"""v1.6.3.1 review fixes: late responses and hidden titles stay with their account."""
from __future__ import annotations

import io
import wave
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.auth import create_user
from test_v161_d_behavior_extra import _Server, _launch
from test_v163_account_switch import _login_ui, _logout_ui
from test_v1631_account_switch_render import (
    ACCOUNTS, _assert_private, _navigate, _open_and_close, _open_shorts, _seed, _wait_grid,
)

TITLE_IDS = [
    "qlPhotoTitle", "qlPhotoMeta", "qlPhotoCounter",
    "qlVideoTitle", "qlVideoMeta",
    "qlAudioTitle", "qlAudioCodec",
    "qlFloatTitle", "qlTimeCur", "qlTimeDur",
    "miniAudioTitle", "miniAudioSub", "miniAudioTime",
]


def _upload_audio(p, srv) -> str:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000 * 3)
    ctx = p.request.new_context()
    try:
        username, password = ACCOUNTS["A"]
        login = ctx.post(srv.base + "/api/auth/login", data={"username": username, "password": password})
        assert login.ok, login.text()
        res = ctx.post(
            srv.base + "/api/media/upload",
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
            multipart={"file": {"name": "audio_A.wav", "mimeType": "audio/wav", "buffer": buf.getvalue()}},
        )
        assert res.status in (200, 201), res.text()
        return str(res.json()["item"]["id"])
    finally:
        ctx.dispose()


@contextmanager
def _two_accounts(tmp_path: Path):
    from playwright.sync_api import sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        create_user(srv.app.state.settings.db_path, "userb", "PasswordB123!")
        ids = {who: _seed(p, srv, tmp_path, who) for who in ("A", "B")}
        ids["A"]["audio"] = _upload_audio(p, srv)
        browser = _launch(p)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(srv.base)
            page.wait_for_selector("#loginUsername", state="visible")
            yield page, ids
            assert errors == [], errors
        finally:
            browser.close()


def _open_card(page, media_id: str) -> None:
    wrap = page.locator(f'#mediaGrid [data-media-id="{media_id}"] .media-thumb-wrap')
    wrap.scroll_into_view_if_needed()
    wrap.click(timeout=5000)
    page.wait_for_selector("#quickLookOverlay", state="visible")


@pytest.mark.parametrize("outcome", ["success", "error"])
def test_delayed_shorts_response_does_not_overwrite_next_account(tmp_path: Path, outcome: str):
    with _two_accounts(tmp_path) as (page, ids):
        page.evaluate(
            """outcome => {
              const original = window.fetch;
              const h = window.__delayedShorts = {
                active: true, held: false, delivered: false, release: null
              };
              window.fetch = async function (input, options) {
                const url = new URL(typeof input === "string" ? input : input.url, location.href);
                if (!h.active || url.pathname !== "/api/v1/media") {
                  return original.call(this, input, options);
                }
                if (url.search !== "?limit=500" || h.held) {
                  return new Response(JSON.stringify({items: []}), {
                    status: 200, headers: {"Content-Type": "application/json"}
                  });
                }
                h.held = true;
                const response = await original.call(this, input, options);
                const body = await response.text();
                await new Promise(resolve => { h.release = resolve; });
                h.delivered = true;
                if (outcome === "error") throw new Error("delayed failure");
                return new Response(body, {
                  status: 200, headers: {"Content-Type": "application/json"}
                });
              };
            }""",
            outcome,
        )
        _login_ui(page, *ACCOUNTS["A"])
        page.wait_for_selector("#libraryEmpty", state="visible")
        _navigate(page, "shorts")
        page.wait_for_function("() => window.__delayedShorts.release !== null")

        page.evaluate("() => { window.__delayedShorts.active = false; }")
        _logout_ui(page)
        _login_ui(page, *ACCOUNTS["B"])
        _wait_grid(page, ids["B"])
        _open_shorts(page, ids["B"])

        before = page.evaluate(
            """previous => {
              window.__readShorts = () => ({
                title: document.getElementById("shortsVideoTitle").textContent,
                ids: [...document.querySelectorAll("#shortsView video[data-media-id]")]
                  .map(v => v.dataset.mediaId),
              });
              window.__shortsLeaks = [];
              const check = () => {
                const now = window.__readShorts();
                const html = document.getElementById("shortsView").outerHTML;
                if (html.includes("short_A") || now.ids.some(id => previous.includes(id))) {
                  window.__shortsLeaks.push(now);
                }
              };
              window.__shortsObserver = new MutationObserver(check);
              window.__shortsObserver.observe(document.getElementById("shortsView"), {
                subtree: true, childList: true, attributes: true, characterData: true
              });
              return window.__readShorts();
            }""",
            ids["A"]["all"],
        )
        assert before["title"].startswith("short_B")
        assert before["ids"] and set(before["ids"]) <= set(ids["B"]["videos"])

        page.evaluate("() => window.__delayedShorts.release()")
        page.wait_for_function("() => window.__delayedShorts.delivered")
        page.evaluate(
            """() => new Promise(resolve =>
                 requestAnimationFrame(() => requestAnimationFrame(resolve)))"""
        )

        after = page.evaluate(
            """() => {
              window.__shortsObserver.disconnect();
              return {
                ...window.__readShorts(),
                leaks: window.__shortsLeaks,
                playerVisible: !document.getElementById("shortsPlayerWrap").hidden,
                emptyVisible: !document.getElementById("shortsEmpty").hidden,
              };
            }"""
        )
        assert after["leaks"] == []
        assert after["title"] == before["title"]
        assert after["ids"] == before["ids"]
        assert after["playerVisible"] is True
        assert after["emptyVisible"] is False
        _assert_private(page, ids["A"])


def test_switch_clears_hidden_quicklook_and_mini_player_metadata(tmp_path: Path):
    with _two_accounts(tmp_path) as (page, ids):
        _login_ui(page, *ACCOUNTS["A"])
        _wait_grid(page, ids["A"])

        _open_and_close(page, ids["A"]["photos"], "photo")
        assert page.locator("#qlPhotoTitle").text_content().startswith("photo_A")

        _open_card(page, ids["A"]["videos"][0])
        page.wait_for_function("() => document.getElementById('qlVideoEl').readyState >= 2")
        page.locator("#qlVideoEl").hover()
        page.locator("#qlFloatBtn").click()
        page.wait_for_function(
            "() => document.getElementById('qlFloatTitle').textContent.startsWith('short_A')"
        )
        page.locator("#qlFloatCloseBtn").click()
        page.wait_for_selector("#quickLookOverlay", state="hidden")
        assert page.locator("#qlVideoTitle").text_content().startswith("short_A")

        _open_card(page, ids["A"]["audio"])
        page.wait_for_selector("#qlAudioCover", state="visible")
        page.locator("#qlAudioMinimizeBtn").click()
        page.wait_for_selector("#miniAudioBar", state="visible")
        assert page.locator("#miniAudioTitle").text_content().startswith("audio_A")

        def remaining_metadata():
            return page.evaluate(
                """ids => Object.fromEntries(ids.map(id => [
                     id, document.getElementById(id).textContent
                   ]).filter(([, text]) => text !== ""))""",
                TITLE_IDS,
            )

        _logout_ui(page)
        assert remaining_metadata() == {}
        previous = {**ids["A"], "all": ids["A"]["all"] + [ids["A"]["audio"]]}
        _assert_private(page, previous)
        page.wait_for_function(
            """() => [...document.querySelectorAll("video, audio")].every(v =>
                 v.paused && v.buffered.length === 0 && v.readyState === 0)"""
        )

        _login_ui(page, *ACCOUNTS["B"])
        _wait_grid(page, ids["B"])
        assert remaining_metadata() == {}
        html = page.evaluate("document.documentElement.outerHTML")
        for name in ("photo_A_", "short_A_", "audio_A"):
            assert name not in html

        _open_card(page, ids["B"]["photos"][0])
        for key in ("ArrowRight", "ArrowRight", "ArrowLeft"):
            page.keyboard.press(key)
            assert page.locator("#qlPhotoTitle").text_content().startswith("photo_B")
            src = page.locator("#qlPhotoImg").get_attribute("src")
            assert any(media_id in src for media_id in ids["B"]["photos"])
        page.keyboard.press("Escape")


def test_pending_quality_change_does_not_affect_next_account(tmp_path: Path):
    from urllib.parse import urlsplit

    with _two_accounts(tmp_path) as (page, ids):
        def is_list(url):
            return urlsplit(str(url)).path == "/api/v1/media"

        def enable_proxy(route):
            response = route.fetch()
            data = response.json()
            for item in data.get("items", []):
                if str(item.get("id")) in ids["A"]["videos"]:
                    item["has_proxy"] = True
            route.fulfill(response=response, json=data)

        page.route(is_list, enable_proxy)
        _login_ui(page, *ACCOUNTS["A"])
        _wait_grid(page, ids["A"])
        page.unroute(is_list)

        video_id = ids["A"]["videos"][0]
        _open_card(page, video_id)
        page.wait_for_function("() => document.getElementById('qlVideoEl').readyState >= 2")

        held = []

        def hold_stream(route):
            if video_id in route.request.url:
                held.append(route)
            else:
                route.continue_()

        page.route(lambda url: "/stream" in str(url), hold_stream)
        page.evaluate(
            """() => {
              const v = document.getElementById("qlVideoEl");
              v.pause();
              v.currentTime = 1.5;
              // Record one-time metadata listeners added and removed from now on.
              window.__metadataListeners = new Set();
              const add = v.addEventListener.bind(v);
              const remove = v.removeEventListener.bind(v);
              v.addEventListener = (type, fn, opts) => {
                if (type === "loadedmetadata") window.__metadataListeners.add(fn);
                return add(type, fn, opts);
              };
              v.removeEventListener = (type, fn, opts) => {
                if (type === "loadedmetadata") window.__metadataListeners.delete(fn);
                return remove(type, fn, opts);
              };
            }"""
        )
        page.wait_for_function(
            """() => {
              const v = document.getElementById("qlVideoEl");
              return !v.seeking && v.currentTime >= 1.4;
            }"""
        )
        page.locator("#qlVideoEl").hover()
        page.locator("#qlQualityBtn").click()
        page.wait_for_function("() => window.__metadataListeners.size > 0")
        page.evaluate("() => { window.__oldListeners = [...window.__metadataListeners]; }")

        page.keyboard.press("Escape")
        page.wait_for_selector("#quickLookOverlay", state="hidden")
        _logout_ui(page)
        assert page.evaluate("() => window.__metadataListeners.size") == 0

        for route in held:
            try:
                route.abort()
            except Exception:
                pass
        page.unroute(lambda url: "/stream" in str(url))

        _login_ui(page, *ACCOUNTS["B"])
        _wait_grid(page, ids["B"])
        _open_card(page, ids["B"]["videos"][0])
        page.wait_for_function("() => document.getElementById('qlVideoEl').readyState >= 2")
        result = page.evaluate(
            """() => {
              const v = document.getElementById("qlVideoEl");
              v.pause();
              const before = v.currentTime;
              // Even if an already queued event delivers a stale callback, B must not move.
              window.__oldListeners.forEach(fn => fn.call(v, new Event("loadedmetadata")));
              return {before, after: v.currentTime, paused: v.paused};
            }"""
        )
        assert result["before"] < 1.4
        assert result["after"] == result["before"]
        assert result["paused"] is True
