import pytest

from app.cookie_pick import cookie_domain_matches, filter_cookies_for_url


@pytest.mark.parametrize("domain,host", [
    ("com", "youtube.com"),
    (".com", "youtube.com"),
    ("co.uk", "www.bbc.co.uk"),
    ("co.kr", "www.naver.co.kr"),
    ("com.au", "example.com.au"),
    ("github.io", "alice.github.io"),
    ("foo.ck", "a.foo.ck"),
    ("youtube.com", "evilyoutube.com"),
    ("www.youtube.com", "youtube.com"),
    ("localhost", "a.localhost"),
    ("168.1.1", "192.168.1.1"),
    ("example..com", "a.example..com"),
])
def test_broad_or_unrelated_cookie_domains_are_rejected(domain, host):
    assert not cookie_domain_matches(domain, host)
    raw = f"{domain}\tTRUE\t/\tTRUE\t1\tSID\tsynthetic\n".encode()
    assert filter_cookies_for_url(raw, f"https://{host}/") == b""


@pytest.mark.parametrize("domain,host", [
    (".youtube.com", "www.youtube.com"),
    ("youtube.com", "youtube.com"),
    ("#HttpOnly_.instagram.com", "www.instagram.com"),
    ("bbc.co.uk", "www.bbc.co.uk"),
    ("alice.github.io", "www.alice.github.io"),
    ("www.ck", "www.ck"),
    ("test.example", "www.test.example"),
    ("한국.kr", "한국.kr".encode("idna").decode()),
    ("localhost", "localhost"),
    ("127.0.0.1", "127.0.0.1"),
])
def test_exact_and_subdomain_cookies_are_kept(domain, host):
    assert cookie_domain_matches(domain, host)
