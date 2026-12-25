"""Administrative CLI for VaultPlay (key init and user management)."""

from __future__ import annotations

import argparse
import base64
import getpass
import os
import sys
from pathlib import Path

from .auth import create_user
from .config import Settings
from .crypto import generate_master_key
from .db import db_conn, init_db


def _cmd_init_key(args: argparse.Namespace) -> int:
    out_path = Path(args.out)
    if out_path.exists() and not args.force:
        print(f"Refusing to overwrite existing key file: {out_path}", file=sys.stderr)
        return 1
    out_path.parent.mkdir(parents=True, exist_ok=True)
    raw = generate_master_key()
    encoded = base64.b64encode(raw) + b"\n"
    if args.force and (out_path.exists() or out_path.is_symlink()):
        # Remove first so O_EXCL creates a fresh inode instead of truncating
        # a file (or following a symlink) that someone else may control.
        out_path.unlink()
    try:
        fd = os.open(
            str(out_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
    except FileExistsError:
        print(f"Refusing to overwrite existing key file: {out_path}", file=sys.stderr)
        return 1
    try:
        os.write(fd, encoded)
        os.fchmod(fd, 0o600)  # umask must not loosen, and must not leave group bits
        os.fsync(fd)
    finally:
        os.close(fd)
    print(f"Generated 32-byte master key at {out_path} (mode 0600)")
    return 0


def _cmd_create_user(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db_path = Path(args.db) if args.db else settings.db_path
    init_db(db_path)

    if not sys.stdin.isatty():
        password = sys.stdin.readline().rstrip("\r\n")
    else:
        password = getpass.getpass("Password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Passwords do not match.", file=sys.stderr)
            return 1

    try:
        uid = create_user(db_path, args.username, password, is_admin=args.admin)
    except Exception as exc:
        print(f"Failed to create user: {exc}", file=sys.stderr)
        return 1
    print(f"Created user '{args.username}' (id={uid}, admin={bool(args.admin)})")
    return 0


def _cmd_list_users(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    db_path = Path(args.db) if args.db else settings.db_path
    init_db(db_path)
    with db_conn(db_path) as con:
        rows = con.execute(
            "SELECT id, username, is_admin, created_at FROM users ORDER BY id ASC"
        ).fetchall()
    if not rows:
        print("No users found.")
        return 0
    for r in rows:
        role = "admin" if r["is_admin"] else "user"
        print(f"{r['id']}\t{r['username']}\t{role}\t{r['created_at']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)

    p_key = sub.add_parser("init-key", help="Generate a 32-byte master key file (0600)")
    p_key.add_argument("--out", required=True, help="Output file path")
    p_key.add_argument("--force", action="store_true", help="Overwrite if exists")
    p_key.set_defaults(func=_cmd_init_key)

    p_user = sub.add_parser("create-user", help="Create a VaultPlay user")
    p_user.add_argument("--username", required=True)
    p_user.add_argument("--admin", action="store_true")
    p_user.add_argument("--db", default=None, help="Override SQLite DB path")
    p_user.set_defaults(func=_cmd_create_user)

    p_list = sub.add_parser("list-users", help="List VaultPlay users")
    p_list.add_argument("--db", default=None, help="Override SQLite DB path")
    p_list.set_defaults(func=_cmd_list_users)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
