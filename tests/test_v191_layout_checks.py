"""The layout checker fails on the defects found in the v1.9.0 Studio screenshots."""
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from tests.layout_checks import layout_errors, layout_probe


@pytest.fixture(scope="module")
def page():
    with sync_playwright() as pw:
        chrome = "/usr/bin/google-chrome"
        browser = pw.chromium.launch(executable_path=chrome if Path(chrome).exists() else None)
        ctx = browser.new_context(viewport={"width": 390, "height": 844})
        pg = ctx.new_page()
        yield pg
        browser.close()


def render(page, toolbar_css: str, icon: str = "✂"):
    page.set_content(f"""
      <style>
        body {{ margin: 0; font: 14px -apple-system, "Noto Sans KR", system-ui, sans-serif; }}
        button {{ min-width: 44px; min-height: 44px; font-size: 14px; flex: 0 0 auto; }}
        .st-topbar {{ display: flex; }}
        .st-nle-stage {{ height: 300px; }}
        .st-nle-toolbar {{ display: flex; width: 180px; gap: 4px; {toolbar_css} }}
      </style>
      <div class="st-topbar"><button id="stBackToProjectsBtn">← 프로젝트</button></div>
      <div class="st-nle-stage"></div>
      <div class="st-nle-toolbar">
        <button>{icon} 오버레이</button><button>소리 편집</button><button>텍스트 편집</button>
      </div>
    """)
    return layout_errors("test", layout_probe(page), phone=True)


def test_wrapped_toolbar_fails_and_scrollable_row_passes(page):
    wrapped = render(page, "flex-wrap: wrap;")
    assert any("wraps to" in e for e in wrapped), wrapped
    scrolling = render(page, "flex-wrap: nowrap; overflow-x: auto; scroll-snap-type: x proximity;")
    assert scrolling == []


def test_missing_button_glyph_fails(page):
    errors = render(page, "overflow-x: auto;", icon="⧉")
    assert any("U+29C9" in e for e in errors), errors
    assert render(page, "overflow-x: auto;", icon="✂") == []


def test_missing_svg_icon_fails(page):
    errors = render(
        page,
        "overflow-x: auto;",
        icon='<svg width="15" height="15"><use href="#no-such-icon"/></svg>',
    )
    assert any("no-such-icon" in e or "missing glyph" in e for e in errors), errors
