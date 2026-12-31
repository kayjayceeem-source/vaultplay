"""Server launcher: `python -m app [--listen [ADDRESS]] [--port PORT]`.

Mirrors ComfyUI's `--listen` ergonomics:
  (no flag)              bind VAULTPLAY_LISTEN / VAULTPLAY_HOST / VAULTPLAY_BIND_HOST,
                         else 127.0.0.1 (loopback only, never exposed by accident)
  --listen               bind 0.0.0.0 (all interfaces, LAN HTTP)
  --listen 192.168.68.77 bind that one address

`uvicorn --factory app.main:app_factory` keeps working unchanged; this launcher
only adds argument parsing on top of the same app factory.
"""

from __future__ import annotations

import argparse
import ipaddress
import logging
import os
import sys
from dataclasses import replace

import uvicorn

from .config import Settings, normalize_cookie_secure_mode
from .main import create_app

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8095
ALL_INTERFACES = "0.0.0.0"

logger = logging.getLogger("vaultplay.launcher")


def _first_env(*names: str) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip():
            return value.strip()
    return None


def is_loopback_host(host: str) -> bool:
    """True for localhost and loopback IPs (127.0.0.0/8, ::1)."""
    if host.strip().lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip()).is_loopback
    except ValueError:
        return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app",
        description="Run the VaultPlay server.",
        epilog=(
            "Examples:\n"
            "  python -m app                         # 127.0.0.1:8095 (this computer only)\n"
            "  python -m app --listen                # 0.0.0.0:8095 (LAN, cookie Secure=auto)\n"
            "  python -m app --listen 192.168.68.77 --port 9000\n"
            "Env: VAULTPLAY_LISTEN / VAULTPLAY_HOST (bind address), VAULTPLAY_PORT,\n"
            "     VAULTPLAY_COOKIE_SECURE=true|false|auto."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--listen",
        nargs="?",
        const=ALL_INTERFACES,
        default=None,
        metavar="ADDRESS",
        help=(
            "bind address; without a value binds 0.0.0.0 (all interfaces). "
            "Omitted: VAULTPLAY_LISTEN / VAULTPLAY_HOST or 127.0.0.1"
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="TCP port (default: VAULTPLAY_PORT or 8095)",
    )
    parser.add_argument(
        "--cookie-secure",
        choices=("true", "false", "auto"),
        default=None,
        help=(
            "session cookie Secure flag (default: VAULTPLAY_COOKIE_SECURE; "
            "if unset, true on loopback and auto on a LAN address)"
        ),
    )
    return parser


def resolve_launch_options(
    argv: list[str] | None = None,
) -> tuple[str, int, str, bool]:
    """Return (host, port, cookie_secure_mode, lan_auto_defaulted)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.listen is not None:
        host = args.listen.strip()
        if not host:
            parser.error("--listen ADDRESS must not be empty")
    else:
        host = _first_env("VAULTPLAY_LISTEN", "VAULTPLAY_HOST", "VAULTPLAY_BIND_HOST") or DEFAULT_HOST

    if args.port is not None:
        port = args.port
    else:
        raw_port = _first_env("VAULTPLAY_PORT", "VAULTPLAY_BIND_PORT")
        try:
            port = int(raw_port) if raw_port is not None else DEFAULT_PORT
        except ValueError:
            parser.error(f"invalid port in environment: {raw_port!r}")
    if not 1 <= port <= 65535:
        parser.error(f"port must be 1..65535, got {port}")

    explicit = args.cookie_secure or normalize_cookie_secure_mode(
        os.environ.get("VAULTPLAY_COOKIE_SECURE")
    )
    lan_auto = False
    if explicit is not None:
        mode = explicit
    elif is_loopback_host(host):
        # Loopback keeps the strict deployment default used behind the tunnel.
        mode = "true"
    else:
        # Plain HTTP on the LAN: decide Secure per request so login works.
        mode = "auto"
        lan_auto = True
    return host, port, mode, lan_auto


def main(argv: list[str] | None = None) -> int:
    host, port, mode, lan_auto = resolve_launch_options(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    settings = replace(Settings.from_env(), bind_host=host, bind_port=port, cookie_secure_mode=mode)
    if lan_auto:
        logger.warning(
            "LAN HTTP is active: listening on %s:%s. Session cookies use Secure=auto "
            "(Secure on HTTPS, not Secure on direct LAN HTTP). Traffic on the LAN is "
            "not encrypted; set VAULTPLAY_COOKIE_SECURE=true if a TLS proxy is in front.",
            host,
            port,
        )
    logger.info("VaultPlay listening on http://%s:%s (cookie Secure=%s)", host, port, mode)
    app = create_app(settings=settings)
    app.state.separate_ingest = True
    # The app decides HTTPS itself (loopback proxy X-Forwarded-Proto only).
    # uvicorn's proxy header handling would rewrite scheme/client first and,
    # with FORWARDED_ALLOW_IPS=* in the environment, trust any LAN client.
    uvicorn.run(
        app,
        host=host,
        port=port,
        timeout_graceful_shutdown=5,
        proxy_headers=False,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
