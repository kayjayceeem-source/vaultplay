"""Playwright E2E: bulk ZIP download sends { media_ids: [...] } and gets 200 application/zip."""

from __future__ import annotations

from pathlib import Path

import io
import json
import zipfile

from tests.test_v122_photo_edit_smart_paste import v122_page  # noqa: F401


def _select_three(page) -> None:
    page.reload(wait_until="networkidle")
    cards = page.locator("#mediaGrid .media-card")
    cards.first.wait_for(timeout=8000)
    cards.nth(0).locator(".media-thumb-wrap").click(modifiers=["Shift"])
    cards.nth(2).locator(".media-thumb-wrap").click(modifiers=["Shift"])
    page.wait_for_selector("#bulkBar:not([hidden])", timeout=5000)
    assert page.locator("#mediaGrid .media-card.selected").count() == 3


def test_e2e_bulk_zip_download_sends_media_ids_object(v122_page) -> None:
    page, errors, _ = v122_page
    _select_three(page)
    with page.expect_download(timeout=20000) as dl_info, page.expect_response(
        lambda r: "/export/zip" in r.url and r.request.method == "POST", timeout=20000
    ) as info:
        page.click("#bulkDownloadBtn")
    resp = info.value
    # Chromium hands attachment bodies to the download manager; read the saved file.
    zip_bytes = Path(dl_info.value.path()).read_bytes()
    body = json.loads(resp.request.post_data or "null")
    assert isinstance(body, dict) and isinstance(body.get("media_ids"), list) and len(body["media_ids"]) == 3, body
    assert resp.status == 200, resp.status
    assert resp.headers.get("content-type", "").startswith("application/zip")
    names = zipfile.ZipFile(io.BytesIO(zip_bytes)).namelist()
    assert len(names) == 3, names
    assert not errors, errors


def test_e2e_download_zip_normalizes_raw_id_array(v122_page) -> None:
    page, errors, _ = v122_page
    page.reload(wait_until="networkidle")
    ids = page.evaluate(
        "async () => (await window.VP_API.listMedia({})).items.slice(0, 2).map((m) => m.id)"
    )
    assert len(ids) == 2
    with page.expect_response(lambda r: "/export/zip" in r.url and r.request.method == "POST", timeout=20000) as info:
        page.evaluate("async (ids) => { await window.VP_API.downloadZip(ids); }", ids)
    resp = info.value
    body = json.loads(resp.request.post_data or "null")
    assert body == {"media_ids": ids}, body
    assert resp.status == 200
    assert resp.headers.get("content-type", "").startswith("application/zip")
    assert not errors, errors
