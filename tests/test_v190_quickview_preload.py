"""Tests for QuickView preload 'adjacent' mode (Feature 8)."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_quickview_defaults_to_adjacent_preload_mode():
    ql = (ROOT / "app" / "static" / "quicklook.js").read_text(encoding="utf-8")
    app_js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'preload: "adjacent"' in app_js
    assert 'hooks.preload]) ? hooks.preload : "adjacent"' in ql
    assert "getPreloadMode" in ql and "setPreloadMode" in ql
    assert "return [1, -1];" in ql
    assert "[idx + 1, idx - 1]" in ql
