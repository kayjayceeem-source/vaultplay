"""Standalone UI Kit MediaGrid component tests (synthetic media only)."""
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

KIT = Path(__file__).resolve().parent.parent / "app" / "static" / "ui-kit"
ORIGIN = "http://media-grid.test"

SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="90" height="160"><rect width="90" height="160" fill="#456"/></svg>'


@pytest.fixture()
def page():
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path="/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None)
        context = browser.new_context(viewport={"width": 1000, "height": 800})
        pg = context.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))

        def serve(route):
            path = route.request.url[len(ORIGIN):].split("?")[0]
            if path == "/":
                route.fulfill(content_type="text/html", body="""<!doctype html><html><head><meta charset="utf-8">
<link rel="stylesheet" href="/tokens.css"><link rel="stylesheet" href="/components.css"><link rel="stylesheet" href="/media-grid.css">
<script defer src="/ui-kit.js"></script><script defer src="/media-grid.js"></script>
</head><body><div id="host" style="height:420px;display:flex;flex-direction:column"></div>
<div id="second"></div></body></html>""")
            elif path in ("/tokens.css", "/components.css", "/media-grid.css", "/ui-kit.js", "/media-grid.js"):
                route.fulfill(path=str(KIT / path[1:]), content_type='text/css' if path.endswith('.css') else 'application/javascript')
            elif path.startswith("/thumb/"):
                route.fulfill(content_type="image/svg+xml", body=SVG)
            else:
                route.fulfill(status=404, body="")

        pg.route(ORIGIN + "/**", serve)
        pg.goto(ORIGIN)
        mount(pg, {})
        yield pg
        browser.close()
        assert errors == []


def mount(page, options, count=6):
    page.evaluate("""({options, count}) => {
      if (window.grid) window.grid.destroy();
      localStorage.removeItem('uk_media_grid_cols:' );
      const items = Array.from({length: count}, (_, i) => ({
        id: 'i' + i,
        title: i === 1 ? '특별한 가로 영상' : 'Sample ' + i,
        mime_type: ['video/mp4', 'video/mp4', 'image/png', 'audio/mpeg'][i % 4],
        width: i % 2 ? 1920 : 1080,
        height: i % 2 ? 1080 : 1920,
        duration_sec: 65,
        thumb_url: '/thumb/' + i
      }));
      window.opened = [];
      window.selections = [];
      window.sampleItems = items;
      window.grid = UIKit.createMediaGrid(document.getElementById('host'), Object.assign({
        items,
        onOpen: item => window.opened.push(item.id),
        onSelectionChange: ids => window.selections.push(ids)
      }, options));
    }""", {"options": options, "count": count})


CONTROLS = [
    ("search", "media-grid-search"),
    ("typeFilter", "media-grid-type"),
    ("sizeSlider", "media-grid-size"),
    ("viewToggle", "media-grid-view-list"),
]


@pytest.mark.parametrize("option,testid", CONTROLS)
@pytest.mark.parametrize("enabled", [False, True])
def test_media_grid_control_option(page, option, testid, enabled):
    mount(page, {option: enabled})
    expect(page.get_by_test_id(testid)).to_have_count(1 if enabled else 0)
    expect(page.get_by_test_id("media-grid-toolbar")).to_have_count(1 if enabled else 0)
    expect(page.locator("#host .uk-mg-card")).to_have_count(6)


def test_media_grid_search_filter_and_view_interactions(page):
    mount(page, {"search": True, "typeFilter": True, "viewToggle": True})
    cards = page.locator("#host .uk-mg-card")
    page.get_by_test_id("media-grid-search").fill("특별한")
    expect(cards).to_have_count(1)
    page.get_by_test_id("media-grid-type").select_option("image")
    expect(cards).to_have_count(0)
    expect(page.locator("#host .uk-mg-status")).to_have_text("검색 결과가 없습니다.")
    page.get_by_test_id("media-grid-search").fill("")
    expect(cards).to_have_count(1)
    page.get_by_test_id("media-grid-type").select_option("all")
    expect(cards).to_have_count(6)

    page.get_by_test_id("media-grid-view-list").click()
    expect(page.locator("#host .uk-mg-grid")).to_have_class("uk-mg-grid is-list")
    page.get_by_test_id("media-grid-view-grid").click()
    assert not page.locator("#host .uk-mg-grid").evaluate("e => e.classList.contains('is-list')")

    cards.first.get_by_role("button").click()
    assert page.evaluate("window.opened") == ["i0"]


@pytest.mark.parametrize("enabled", [False, True])
def test_media_grid_selection_and_badges(page, enabled):
    mount(page, {"selection": enabled, "typeBadge": enabled, "durationBadge": enabled})
    expect(page.get_by_test_id("media-grid-select")).to_have_count(6 if enabled else 0)
    expect(page.get_by_test_id("media-grid-type-badge")).to_have_count(6 if enabled else 0)
    expect(page.get_by_test_id("media-grid-duration-badge")).to_have_count(5 if enabled else 0)
    if enabled:
        checks = page.get_by_test_id("media-grid-select")
        checks.nth(0).click()
        checks.nth(2).click(modifiers=["Shift"])
        assert page.evaluate("window.grid.getSelected().map(x => x.id)") == ["i0", "i1", "i2"]
        checks.nth(1).click()
        assert page.evaluate("window.grid.getSelected().map(x => x.id)") == ["i0", "i2"]
        assert page.evaluate("window.opened") == []


def test_media_grid_shared_size_is_persisted_per_user(page):
    mount(page, {})
    page.evaluate("""() => {
      localStorage.clear();
      UIKit.setMediaGridUser('alice');
      window.secondGrid = UIKit.createMediaGrid(document.getElementById('second'), {items: window.sampleItems});
      window.grid.update({sizeSlider: true});
    }""")
    first = page.locator("#host .uk-mg-thumb").nth(1)
    second = page.locator("#second .uk-mg-thumb").nth(1)
    before = first.bounding_box()["height"]
    slider = page.get_by_test_id("media-grid-size")
    slider.fill("10")
    slider.dispatch_event("input")
    after = first.bounding_box()["height"]
    assert after > before
    assert abs(second.bounding_box()["height"] - after) < 2
    assert page.evaluate("localStorage.getItem('uk_media_grid_cols:alice')") == "3"

    page.evaluate("UIKit.setMediaGridUser('bob')")
    assert abs(first.bounding_box()["height"] - before) < 2
    page.evaluate("UIKit.setMediaGridUser('alice')")
    assert abs(first.bounding_box()["height"] - after) < 2
    expect(slider).to_have_value("10")


def test_media_grid_fixed_and_infinite_pagination(page):
    mount(page, {"pagination": "fixed", "limit": 3}, count=30)
    expect(page.locator("#host .uk-mg-card")).to_have_count(3)
    expect(page.locator("#host .uk-mg-sentinel")).to_have_count(0)

    mount(page, {"pagination": "infinite", "batchSize": 4, "scroll": True}, count=30)
    cards = page.locator("#host .uk-mg-card")
    grid = page.locator("#host .uk-mg-grid")
    # Capture the synchronous first batch, before IntersectionObserver fills the viewport.
    initial = page.evaluate("""() => {
      window.grid.setItems(window.sampleItems);
      return document.querySelectorAll('#host .uk-mg-card').length;
    }""")
    assert initial == 4
    # The grid automatically adds batches until its end is outside the preload margin.
    page.wait_for_function("""() => {
      const g = document.querySelector('#host .uk-mg-grid');
      const s = g.querySelector('.uk-mg-sentinel');
      return !!s && s.getBoundingClientRect().top > g.getBoundingClientRect().bottom + 120;
    }""")
    before = cards.count()
    assert 4 <= before < 30 and before % 4 == 0, before
    grid.evaluate("e => { e.scrollTop = e.scrollHeight; }")
    page.wait_for_function("n => document.querySelectorAll('#host .uk-mg-card').length > n", arg=before)
    after = cards.count()
    assert after < 30 and after % 4 == 0, after

    # Remote pages are requested once at a time and appended.
    page.evaluate("""() => {
      window.remoteCalls = 0;
      window.grid.destroy();
      window.grid = UIKit.createMediaGrid(document.getElementById('host'), {
        items: window.sampleItems.slice(0, 1),
        pagination: 'infinite',
        batchSize: 4,
        scroll: true,
        loadMore: async () => {
          window.remoteCalls += 1;
          return window.remoteCalls === 1 ? window.sampleItems.slice(1, 3) : [];
        }
      });
    }""")
    expect(cards).to_have_count(3)
    page.wait_for_function("window.remoteCalls === 2")
    expect(page.locator("#host .uk-mg-sentinel")).to_have_count(0)


def test_media_grid_aspect_ratio_content_and_destroy(page):
    mount(page, {"title": "overlay", "metadata": None})
    page.evaluate("""() => window.grid.setItems([
      {id:'p', title:'<img src=x onerror=alert(1)>', mime_type:'video/mp4', width:1080, height:1920, thumb_url:'/thumb/p'},
      {id:'l', title:'wide', mime_type:'image/png', width:1920, height:1080, thumb_url:'/thumb/l'},
      {id:'unknown', title:'unknown', mime_type:'image/png', thumb_url:'/thumb/u'}
    ])""")
    page.wait_for_function("[...document.querySelectorAll('#host img')].every(i => i.complete && i.naturalWidth > 0)")
    ratios = page.locator("#host .uk-mg-thumb").evaluate_all(
        "els => els.map(e => { const r=e.getBoundingClientRect(); return r.width/r.height; })")
    assert ratios[0] == pytest.approx(9 / 16, rel=.03)
    assert ratios[1] == pytest.approx(16 / 9, rel=.03)
    assert ratios[2] == pytest.approx(9 / 16, rel=.03)
    expect(page.locator("#host .uk-mg-overlay-title").first).to_have_text("<img src=x onerror=alert(1)>")

    page.evaluate("window.grid.update({title:false, pagination:'infinite'})")
    expect(page.locator("#host .uk-mg-overlay-title")).to_have_count(0)
    page.evaluate("window.grid.destroy()")
    expect(page.locator("#host .uk-mg")).to_have_count(0)
