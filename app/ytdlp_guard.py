"""Socket-level SSRF guard wrapper for executing yt-dlp in a child Python process.

Usage:
    <python_exe> /path/to/app/ytdlp_guard.py [yt-dlp args...]

Before importing or invoking yt-dlp, this script monkey-patches socket.getaddrinfo
so every outbound connection (initial request, HTTP 30x redirects, DNS rebinding,
HLS/DASH sub-manifests) is checked against ipaddress.ip_address(...).is_global
(after unwrapping IPv4-mapped IPv6 addresses). Any non-global IP (loopback,
private LAN, link-local, Tailscale/CGNAT 100.64.0.0/10, benchmark 198.18.0.0/15,
multicast, unspecified, reserved) raises OSError before a socket connects.
"""

from __future__ import annotations

import ipaddress
import runpy
import socket
import sys
from typing import Any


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


def main(argv: list[str] | None = None) -> None:
    install_socket_ssrf_guard()
    args = list(sys.argv[1:] if argv is None else argv)
    sys.argv = ["yt-dlp", *args]
    runpy.run_module("yt_dlp", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
