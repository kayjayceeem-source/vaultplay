"""Tests for ui-kit 0.5.0 motion bundle adoption, CSS syntax balance, and B1 sheet/confirm stacking."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _strip_css_comments_and_strings(css: str) -> str:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    css = re.sub(r'"(?:\\.|[^"\\])*"', '""', css)
    css = re.sub(r"'(?:\\.|[^'\\])*'", "''", css)
    return css


def _check_balanced_braces(path: Path) -> None:
    cleaned = _strip_css_comments_and_strings(path.read_text(encoding="utf-8"))
    depth = 0
    for idx, ch in enumerate(cleaned):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            assert depth >= 0, f"{path}: unexpected '}}' at offset {idx}"
    assert depth == 0, f"{path}: {depth} unclosed '{{' block(s)"


def test_all_static_css_files_have_balanced_braces():
    css_files = sorted((ROOT / "app" / "static").rglob("*.css"))
    assert len(css_files) >= 5
    for p in css_files:
        _check_balanced_braces(p)


def test_ui_kit_motion_bundle_installed_and_opted_in():
    css_bundle = ROOT / "app" / "static" / "ui-kit" / "bundle" / "ui-kit-motion.css"
    js_bundle = ROOT / "app" / "static" / "ui-kit" / "bundle" / "ui-kit-motion.js"
    assert css_bundle.is_file() and css_bundle.stat().st_size > 10_000
    assert js_bundle.is_file() and js_bundle.stat().st_size > 10_000
    _check_balanced_braces(css_bundle)
    index_html = (ROOT / "app" / "static" / "index.html").read_text(encoding="utf-8")
    assert "/static/ui-kit/bundle/ui-kit-motion.css" not in index_html
    app_js = (ROOT / "app" / "static" / "app.js").read_text(encoding="utf-8")
    assert "ui-kit/bundle/ui-kit-motion-only.css" in app_js
    motion_only = ROOT / "app" / "static" / "ui-kit" / "bundle" / "ui-kit-motion-only.css"
    assert motion_only.is_file() and motion_only.stat().st_size < css_bundle.stat().st_size
    assert 'id="studioView" class="tab-view studio-view uk-motion"' in index_html
    lazy_js = (ROOT / "app" / "static" / "lazy-loader.js").read_text(encoding="utf-8")
    assert "/static/ui-kit/bundle/ui-kit-motion.js" in lazy_js


def test_b1_confirm_dialog_stacks_above_mobile_sheet():
    styles = (ROOT / "app" / "static" / "styles.css").read_text(encoding="utf-8")
    assert "#modalLayer" in styles
    assert "calc(var(--uk-z-popover, 90) + 30)" in styles
