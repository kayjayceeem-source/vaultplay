"""Socket-level SSRF guard + http/https-only protocol guard for yt-dlp child processes.

Usage:
    <python_exe> /path/to/app/ytdlp_guard.py [yt-dlp args...]

Before importing or invoking yt-dlp, this script installs three guards:

1. SSRF (IP) guard: monkey-patches socket.getaddrinfo so every outbound
   connection (initial request, HTTP 30x redirects, DNS rebinding, HLS/DASH
   sub-manifests) is checked against ipaddress.ip_address(...).is_global
   (after unwrapping IPv4-mapped IPv6 addresses). Any non-global IP (loopback,
   private LAN, link-local, Tailscale/CGNAT 100.64.0.0/10, benchmark
   198.18.0.0/15, multicast, unspecified, reserved) raises OSError before a
   socket connects.

2. Protocol guard (replaces the curl-only "--proto -all,http,https", which is
   not a yt-dlp option and made every download exit with code 2):
   - CLI arguments: any URL argument whose scheme is not http/https
     (file:, ftp:, gopher:, data:, ...) aborts before yt-dlp starts.
   - yt-dlp networking: RequestHandler.validate rejects every request whose
     scheme is not http/https, so ftp:// and data:// cannot be fetched even
     though yt-dlp's urllib handler supports them.
   - Redirects: yt-dlp's urllib RedirectHandler follows ftp:// redirects
     (CPython allows http/https/ftp); the guard rejects any redirect whose
     target scheme is not http/https.
   - Child programs (ffmpeg for HLS/DASH, rtmpdump, curl/aria2c): Popen is
     wrapped so an input URL with a non-http/https scheme is refused, and
     ffmpeg network inputs get "-protocol_whitelist http,https,tcp,tls,crypto"
     so ffmpeg itself cannot follow a redirect or playlist entry into
     file:/ftp:/... Local-file ffmpeg runs (merging, metadata) are untouched.

3. file:// stays disabled: yt-dlp disables file:// URLs by default and there is
   no "--no-enable-file-urls" option, so the guard never passes
   "--enable-file-urls" and rejects it if present.

Everything here is pure Python and works on Linux, macOS and Windows.
"""

from __future__ import annotations

import ipaddress
import os
import runpy
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
# Protocols ffmpeg may use for network inputs. "crypto" is needed for AES-128 HLS.
FFMPEG_NETWORK_PROTOCOL_WHITELIST = "http,https,tcp,tls,crypto"
_FFMPEG_PROGRAMS = frozenset({"ffmpeg", "ffprobe"})


class ProtocolBlockedError(OSError):
    """Raised when a non-http/https URL would be fetched."""


def is_forbidden_ip(ip_str: str) -> bool:
    """Return True if ip_str is invalid or not a globally routable IP address."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not bool(ip.is_global)


def install_socket_ssrf_guard() -> None:
    """Monkey-patch socket.getaddrinfo to reject any non-global resolved IP."""
    orig_getaddrinfo = socket.getaddrinfo

    def _guarded_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        infos = orig_getaddrinfo(*args, **kwargs)
        for info in infos:
            sockaddr = info[4]
            ip_str = str(sockaddr[0]) if sockaddr else ""
            if not ip_str or is_forbidden_ip(ip_str):
                raise OSError(f"SSRF blocked: forbidden non-global destination IP ({ip_str})")
        return infos

    socket.getaddrinfo = _guarded_getaddrinfo  # type: ignore[assignment]


def url_scheme(url: str) -> str:
    """Lower-case scheme of url, or "" when it has none (relative URL or local path)."""
    try:
        return urllib.parse.urlsplit(url.strip()).scheme.lower()
    except ValueError:
        return ""


def is_blocked_scheme(scheme: str) -> bool:
    """True for an explicit scheme other than http/https.

    Single-letter schemes are Windows drive letters ("C:\\video.mp4"), not URLs.
    """
    return bool(scheme) and len(scheme) > 1 and scheme not in ALLOWED_URL_SCHEMES


_ALLOWED_JS_RUNTIMES = frozenset({"deno", "node", "quickjs", "bun"})


_JS_RUNTIME_PATH_META = frozenset(';|&$`<>(){}[]!*?~\'"\\ \t\r\n')


def is_safe_js_runtime_value(value: str) -> bool:
    """I1: accept "rt" or "rt:/abs/path" (comma lists allowed) only for known runtimes.

    A ":path" must be an absolute path to an existing executable file and must not
    contain shell metacharacters, so a runtime flag can never point at an
    arbitrary program or URL.
    """
    value = (value or "").strip()
    if not value:
        return False
    for part in value.split(","):
        part = part.strip()
        if not part:
            return False
        name, sep, path = part.partition(":")
        if name.strip().lower() not in _ALLOWED_JS_RUNTIMES:
            return False
        if not sep:
            continue
        path = path.strip()
        if not path or any(ch in _JS_RUNTIME_PATH_META for ch in path):
            return False
        if "://" in path or not os.path.isabs(path):
            return False
        if not (os.path.isfile(path) and os.access(path, os.X_OK)):
            return False
    return True


def check_cli_args(args: list[str]) -> None:
    """Abort when yt-dlp is asked to enable file:// URLs or gets a non-http/https URL argument."""
    expect_js_runtime = False
    for arg in args:
        if expect_js_runtime:
            expect_js_runtime = False
            if is_safe_js_runtime_value(arg):
                continue
            raise ProtocolBlockedError("Protocol blocked: unsafe --js-runtimes value refused")
        if arg == "--":
            continue
        if arg.split("=", 1)[0] == "--enable-file-urls":
            raise ProtocolBlockedError("Protocol blocked: --enable-file-urls is not allowed")
        if arg == "--js-runtimes":
            expect_js_runtime = True
            continue
        if arg.startswith("--js-runtimes="):
            if not is_safe_js_runtime_value(arg.split("=", 1)[1]):
                raise ProtocolBlockedError("Protocol blocked: unsafe --js-runtimes value refused")
            continue
        if arg.startswith("-"):
            continue
        scheme = url_scheme(arg)
        if is_blocked_scheme(scheme):
            raise ProtocolBlockedError(f'Protocol blocked: only http/https URLs are allowed (got "{scheme}")')


def install_ytdlp_protocol_guard() -> bool:
    """Restrict yt-dlp's own HTTP stack and redirect handler to http/https.

    Returns False when yt-dlp is not importable (yt-dlp then cannot run anyway).
    """
    try:
        from yt_dlp.networking import _urllib as ytdlp_urllib
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.networking.exceptions import UnsupportedRequest
    except ImportError:
        return False

    orig_validate = RequestHandler.validate

    def _guarded_validate(self: Any, request: Any) -> Any:
        scheme = url_scheme(str(getattr(request, "url", "") or ""))
        if is_blocked_scheme(scheme):
            raise UnsupportedRequest(f'Protocol blocked: only http/https URLs are allowed (got "{scheme}")')
        return orig_validate(self, request)

    RequestHandler.validate = _guarded_validate  # type: ignore[assignment]

    redirect_handler = ytdlp_urllib.RedirectHandler
    orig_redirect_request = redirect_handler.redirect_request

    def _guarded_redirect_request(self: Any, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        # Relative Location headers resolve against the current http(s) URL.
        target = urllib.parse.urljoin(req.full_url, newurl)
        scheme = url_scheme(target)
        if is_blocked_scheme(scheme):
            raise urllib.error.HTTPError(
                req.full_url, code, f'Protocol blocked: redirect to "{scheme}" URL refused', headers, fp
            )
        return orig_redirect_request(self, req, fp, code, msg, headers, newurl)

    redirect_handler.redirect_request = _guarded_redirect_request
    return True


def _program_name(argv0: Any) -> str:
    name = os.path.basename(str(argv0).replace("\\", "/")).lower()
    return name[:-4] if name.endswith(".exe") else name


def harden_child_argv(args: Any) -> Any:
    """Check a child program's argv; add an ffmpeg protocol whitelist for network inputs.

    Raises ProtocolBlockedError if any argument is a URL with a non-http/https scheme.
    Returns args unchanged for non-ffmpeg programs or local-file ffmpeg runs.
    """
    if isinstance(args, (str, bytes)) or not isinstance(args, (list, tuple)):
        return args
    argv = [os.fsdecode(a) if isinstance(a, (bytes, os.PathLike)) else str(a) for a in args]
    if not argv:
        return args

    for arg in argv[1:]:
        scheme = url_scheme(arg)
        if is_blocked_scheme(scheme):
            raise ProtocolBlockedError(f'Protocol blocked: child process URL scheme "{scheme}" refused')

    if _program_name(argv[0]) not in _FFMPEG_PROGRAMS or "-protocol_whitelist" in argv:
        return args

    hardened: list[str] = [argv[0]]
    changed = False
    i = 1
    while i < len(argv):
        if argv[i] == "-i" and i + 1 < len(argv) and url_scheme(argv[i + 1]) in ALLOWED_URL_SCHEMES:
            hardened.extend(["-protocol_whitelist", FFMPEG_NETWORK_PROTOCOL_WHITELIST])
            changed = True
        hardened.append(argv[i])
        i += 1
    if not changed:
        return args
    return tuple(hardened) if isinstance(args, tuple) else hardened


def install_child_process_protocol_guard() -> None:
    """Wrap subprocess.Popen so programs spawned by yt-dlp cannot fetch non-http/https URLs."""
    orig_popen = subprocess.Popen
    if getattr(orig_popen, "_keepplay_protocol_guard", False):
        return

    class _GuardedPopen(orig_popen):  # type: ignore[misc, valid-type]
        _keepplay_protocol_guard = True

        def __init__(self, args: Any, *pargs: Any, **kwargs: Any) -> None:
            super().__init__(harden_child_argv(args), *pargs, **kwargs)

    subprocess.Popen = _GuardedPopen  # type: ignore[misc]


def install_protocol_guard(args: list[str]) -> None:
    """Install all http/https-only checks for this yt-dlp child process."""
    check_cli_args(args)
    install_ytdlp_protocol_guard()
    install_child_process_protocol_guard()


def _report_tool_failure(exc: BaseException) -> None:
    # Fixed exit code distinguishes a broken tool from a website error.
    sys.stderr.write("KEEPPLAY_DOWNLOAD_TOOL_UNAVAILABLE\n")
    raise SystemExit(78) from exc


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        install_socket_ssrf_guard()
        install_protocol_guard(args)
    except ProtocolBlockedError as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        raise SystemExit(2) from exc
    except Exception as exc:
        _report_tool_failure(exc)
    sys.argv = ["yt-dlp", *args]
    try:
        runpy.run_module("yt_dlp", run_name="__main__", alter_sys=True)
    except ImportError as exc:
        _report_tool_failure(exc)


if __name__ == "__main__":
    main()
