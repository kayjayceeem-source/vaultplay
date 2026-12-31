"""v1.7.2 integration: an SSE media_added inserts a card into the windowed Library.

The Library uses virtual scrolling once it holds more than 60 items, so this test
seeds a larger library and checks that a pushed new item becomes a visible card
without any full-list reload, and that the existing cards stay the same nodes.
"""
import io
import uuid
from urllib.parse import urlparse

from PIL import Image

from app.db import db_conn
from test_v161_d_behavior_extra import _Server, _launch

LIBRARY_SIZE = 200


def _png(color):
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


def test_pushed_media_added_inserts_card_into_virtual_library(tmp_path):
    from playwright.sync_api import expect, sync_playwright

    with _Server(tmp_path) as srv, sync_playwright() as p:
        db = srv.app.state.settings.db_path
        browser = _launch(p)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors, requests = [], []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("request", lambda r: requests.append((r.method, urlparse(r.url).path)))
            login = page.request.post(srv.base + "/api/auth/login",
                                      data={"username": "tester", "password": "Password123!"})
            assert login.ok, login.text()
            csrf = login.json()["csrf_token"]

            first = page.request.post(
                srv.base + "/api/media/upload",
                headers={"X-CSRF-Token": csrf},
                multipart={"file": {"name": "seed.png", "mimeType": "image/png", "buffer": _png((10, 20, 30))}},
            )
            assert first.ok, first.text()
            seed_id = first.json()["item"]["id"]

            with db_conn(db) as con:
                row = dict(con.execute("SELECT * FROM media_items WHERE id=?", (seed_id,)).fetchone())
                cols = list(row)
                clones = []
                for i in range(LIBRARY_SIZE - 1):
                    clone = dict(row)
                    clone.update({
                        "id": uuid.uuid4().hex,
                        "title": f"Existing media {i}",
                        "source_sha256": None,
                        "taken_at": f"2026-01-{1 + i % 28:02d}T10:{i % 60:02d}:00+00:00",
                        "ingested_at": f"2026-01-{1 + i % 28:02d}T10:{i % 60:02d}:00+00:00",
                    })
                    clones.append([clone[c] for c in cols])
                con.executemany(
                    f"INSERT INTO media_items ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                    clones,
                )

            page.goto(srv.base + "/")
            page.wait_for_function("() => window.VP_EVENTS && VP_EVENTS.isConnected()")
            page.wait_for_selector("#mediaGrid.kp-virtual .media-card[data-media-id]")
            page.wait_for_function("() => !document.getElementById('mediaGrid').classList.contains('is-loading')")

            before_cards = page.evaluate("""() => {
              const cards = [...document.querySelectorAll('#mediaGrid .media-card[data-media-id]')];
              window.__before = new Map(cards.map(c => [c.dataset.mediaId, c]));
              return cards.length;
            }""")
            assert 0 < before_cards < LIBRARY_SIZE, "library should be windowed, not fully in the DOM"
            list_requests_before = sum(1 for m, path in requests if m == "GET" and path in ("/api/v1/media", "/api/media"))

            added = page.request.post(
                srv.base + "/api/media/upload",
                headers={"X-CSRF-Token": csrf},
                multipart={"file": {"name": uuid.uuid4().hex + ".png", "mimeType": "image/png",
                                    "buffer": _png((200, 30, 30))}},
            )
            assert added.ok, added.text()
            added_id = added.json()["item"]["id"]

            added_card = page.locator(f'#mediaGrid [data-media-id="{added_id}"]')
            expect(added_card).to_be_visible(timeout=5000)
            after = page.evaluate("""(id) => {
              const grid = document.getElementById('mediaGrid');
              const cards = [...grid.querySelectorAll('.media-card[data-media-id]')];
              const kept = cards.filter(c => window.__before.get(c.dataset.mediaId) === c).length;
              const first = cards[0];
              return {
                virtual: grid.classList.contains('kp-virtual'),
                kept,
                beforeCount: window.__before.size,
                firstId: first && first.dataset.mediaId,
                loading: grid.classList.contains('is-loading'),
                total: cards.length,
              };
            }""", added_id)
            list_requests_after = sum(1 for m, path in requests if m == "GET" and path in ("/api/v1/media", "/api/media"))

            assert after["virtual"], after
            assert after["firstId"] == added_id, after
            assert after["kept"] == after["beforeCount"], after
            assert not after["loading"], after
            assert list_requests_after == list_requests_before, (list_requests_before, list_requests_after)
            assert errors == [], errors
        finally:
            browser.close()
