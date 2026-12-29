"""v1.6.3: every text/html response carries Cache-Control no-transform.

Cloudflare Web Analytics injects its beacon script into HTML unless the response
says no-transform. The injected script is blocked by KeepPlay's CSP and showed up
as console errors. The free plan allows only one configuration rule, so the app
sends the directive itself, keeping the existing directives.
"""
from __future__ import annotations


def _directives(resp) -> list[str]:
    return [d.strip().lower() for d in resp.headers.get("cache-control", "").split(",") if d.strip()]


def test_index_html_get_and_head_send_no_transform(vp_env) -> None:
    client = vp_env["client"]
    for method in ("GET", "HEAD"):
        r = client.request(method, "/")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/html")
        d = _directives(r)
        assert "no-transform" in d, (method, d)
        assert "private" in d and "no-store" in d, (method, d)
        assert d.count("no-transform") == 1


def test_non_html_responses_are_not_changed(vp_env) -> None:
    client = vp_env["client"]
    r = client.get("/healthz")
    assert "no-transform" not in _directives(r)
