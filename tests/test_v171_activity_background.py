"""v1.7.1: background pause state and slots stay in the status API, not in the activity tray."""

from pathlib import Path

from playwright.sync_api import sync_playwright
from test_download_retry_feedback import RetryEnv, login
from test_v161_d_behavior_extra import _Server, _launch


def test_activity_tray_has_no_background_slot_display(tmp_path: Path, monkeypatch):
    with _Server(tmp_path) as srv, sync_playwright() as p:
        RetryEnv(srv, tmp_path, monkeypatch)
        browser = _launch(p)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        login(page, srv.base)
        page.locator('[data-testid="activity-open"]').click()
        panel = page.locator('[data-testid="activity-popover"]')
        panel.wait_for(state="visible", timeout=5000)
        assert page.locator("#activityBackground").count() == 0
        assert page.locator('[data-testid="activity-background"]').count() == 0
        text = panel.inner_text()
        assert "백그라운드 작업 슬롯" not in text
        assert "백그라운드 일시정지" not in text
        browser.close()


def test_background_status_reports_pause_reason_and_slots(vp_env):
    from app.adaptive_controller import CONTROLLER, Signals

    client = vp_env["client"]
    login = client.post("/api/auth/login", json={"username": vp_env["username"], "password": vp_env["password"]})
    assert login.status_code == 200
    CONTROLLER.step(Signals(busy=True, ui_p95_ms=20.0, cpu_percent=10.0, ram_available_ratio=0.7, vram_free_ratio=0.02))
    try:
        r = client.get("/api/ai/status")
        assert r.status_code == 200
        ac = r.json()["adaptive_concurrency"]
        assert ac["paused"] is True
        assert ac["pause_reason"] == "vram"
        assert ac["jobs"]["face"]["slots"] >= 1
    finally:
        for _ in range(3):
            CONTROLLER.step(Signals(busy=False, ui_p95_ms=20.0, cpu_percent=10.0, ram_available_ratio=0.7, vram_free_ratio=0.8))
