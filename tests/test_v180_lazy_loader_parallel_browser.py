"""I3: lazy-loader fetches a script list in parallel but runs the scripts in list order."""
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from playwright.sync_api import sync_playwright

LOADER = __file__.rsplit("/tests/", 1)[0] + "/app/static/lazy-loader.js"


class Handler(BaseHTTPRequestHandler):
    started: list = []

    def log_message(self, *_a):
        pass

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            body = b"<html><body><script src='/lazy-loader.js'></script></body></html>"
            ctype = "text/html"
        elif path == "/lazy-loader.js":
            body = open(LOADER, "rb").read()
            ctype = "application/javascript"
        elif path.startswith("/s") and path.endswith(".js"):
            n = path[2:-3]
            Handler.started.append((n, time.monotonic()))
            # The first script is slow, so a sequential loader starts the next one late.
            time.sleep(0.6 if n == "1" else 0.05)
            body = f"window.ORDER = (window.ORDER || []); window.ORDER.push({n}); window.DEP{n} = (window.DEP{int(n) - 1} || 0) + 1;".encode()
            ctype = "application/javascript"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server():
    Handler.started = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_scripts_download_in_parallel_and_execute_in_order(server):
    with sync_playwright() as p:
        exe = shutil.which('chromium') or shutil.which('chromium-browser') or shutil.which('google-chrome')
        browser = p.chromium.launch(headless=True, executable_path=exe)
        page = browser.new_page()
        page.goto(server + "/")
        page.evaluate("() => window.VP_LAZY.loadSeq(['/s1.js', '/s2.js', '/s3.js'])")
        order = page.evaluate("() => window.ORDER")
        deps = page.evaluate("() => [window.DEP1, window.DEP2, window.DEP3]")
        browser.close()
    assert order == [1, 2, 3]
    assert deps == [1, 2, 3], "each script must run after the previous one"
    starts = dict(Handler.started)
    assert starts["3"] - starts["1"] < 0.4, f"downloads were sequential: {starts}"
