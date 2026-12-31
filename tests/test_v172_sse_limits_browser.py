from test_v172_push_browser import ui  # noqa: F401


def test_replaced_browser_tab_resumes_on_click(ui):
    page = ui["page"]
    others = []
    connections = []
    page.on("request", lambda r: connections.append(r.url) if "/api/v1/events?" in r.url
            or r.url.split("?")[0].endswith("/api/v1/events") else None)

    other = page
    for _ in range(4):
        browser = page.context.browser
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        context.add_cookies(page.context.cookies())
        other = context.new_page()
        others.append(other)
        other.goto(ui["srv"].base + "/")
        other.wait_for_function("() => window.VP_EVENTS && VP_EVENTS.isConnected()")

    page.wait_for_function("() => !VP_EVENTS.isConnected()")
    assert connections == []

    added = ui["upload"]()
    page.bring_to_front()
    page.click('.sidebar .nav-item[data-view="library"]')
    page.wait_for_function("() => VP_EVENTS.isConnected()")
    page.locator(f'#mediaGrid [data-media-id="{added}"]').wait_for()
    assert len(connections) == 1

    later = ui["upload"]()
    page.locator(f'#mediaGrid [data-media-id="{later}"]').wait_for()
