#!/usr/bin/env python3
"""Private backup before deploying KeepPlay. Run only while the service is stopped.

Call prepare_with_sudo() if the backup parent directory belongs to root, then
create_backup(). Rollback with rsync --delete must pass rollback_excludes(live),
because secrets that were left out of the backup must remain on the server.
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import sqlite3
import stat
import subprocess
from pathlib import Path

SECRET_PATTERNS = (
    ".env", ".env.*", ".envrc", "*.env",
    "*.key", "*.key.enc", "*.key.bak", "*.pem", "*.pem.*",
    "*.p12", "*.pfx", "*.jks", "*.keystore",
    "credstore", "credstore.*", "*.cred",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "master_key", "master_key.*", "master-key", "master-key.*", "vaultplay_master_key*",
    "secret", "secrets", "*.secret", "*.secrets",
    "secret.json", "secrets.json", "secret.txt", "secrets.txt",
    "secret.yaml", "secrets.yaml", "secret.yml", "secrets.yml",
    "credentials", "credentials.json", "credentials.txt", "credentials.yaml",
    "credentials.yml", "credentials.ini",
    ".netrc", "_netrc", ".aws", ".ssh",
    "_cookies", "cookies.txt", "cookies-*.txt",
    "service-account*.json", "service_account*.json",
)
DB_SUFFIXES = ("", "-wal", "-shm", "-journal")
PRIVATE_KEY_BEGIN = b"-----BEGIN "
PRIVATE_KEY_SUFFIX = b"PRIVATE KEY-----"


def is_secret(path: Path, rel: Path) -> bool:
    parts = rel.parts
    # Installed engine packages ship public CA certificates needed by HTTPS.
    in_engine = parts[0].startswith("ytdlp-venv")
    if in_engine and any(p in ("site-packages", "dist-packages") for p in parts[1:-1]):
        return False
    name = path.name.lower()
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in SECRET_PATTERNS):
        return True
    if path.is_symlink() or not path.is_file():
        return False
    # Catch stray private keys saved under an unexpected filename.
    if path.stat().st_size <= 1024 * 1024:
        with path.open("rb") as f:
            head = f.read(256)
        first = head.lstrip().splitlines()[:1]
        if first and first[0].startswith(PRIVATE_KEY_BEGIN) and first[0].endswith(PRIVATE_KEY_SUFFIX):
            return True
    return False


def skipped_top_level(name: str) -> bool:
    return name == ".venv" or name.startswith("ytdlp-venv.")


def copy_metadata(src: Path, dst: Path) -> None:
    shutil.copystat(src, dst, follow_symlinks=False)
    info = src.lstat()
    try:
        os.chown(dst, info.st_uid, info.st_gid, follow_symlinks=False)
    except PermissionError:
        pass


def copy_entry(src: Path, dst: Path, rel: Path) -> None:
    if is_secret(src, rel):
        return
    mode = src.lstat().st_mode
    if stat.S_ISLNK(mode):
        os.symlink(os.readlink(src), dst)
    elif stat.S_ISDIR(mode):
        dst.mkdir(mode=0o700)
        for child in sorted(src.iterdir()):
            copy_entry(child, dst / child.name, rel / child.name)
    elif stat.S_ISREG(mode):
        shutil.copyfile(src, dst, follow_symlinks=False)
    else:
        subprocess.run(["cp", "-a", str(src), str(dst)], check=True)
    copy_metadata(src, dst)


def prepare_with_sudo(backup: Path, owner: str = "accel:accel") -> None:
    subprocess.run(
        [
            "sudo", "-n", "/bin/sh", "-c",
            'umask 077; mkdir -p -- "$2" && chown -- "$1" "$2" && chmod 700 -- "$2"',
            "predeploy-backup", owner, str(backup),
        ],
        check=True,
    )


def backup_database(db: Path, dst: Path) -> None:
    """Create a consistent, self-contained SQLite snapshot, including committed WAL data."""
    for suffix in DB_SUFFIXES:
        old = dst.parent / (dst.name + suffix)
        if old.exists() or old.is_symlink():
            old.unlink()
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        src = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            target = sqlite3.connect(dst)
            try:
                src.backup(target)
                # A single database file is easier to verify and restore.
                target.execute("PRAGMA journal_mode=DELETE").fetchall()
                integrity = target.execute("PRAGMA integrity_check").fetchall()
                if integrity != [("ok",)]:
                    raise RuntimeError(f"backup database integrity check failed: {integrity}")
            finally:
                target.close()
        finally:
            src.close()
        os.chmod(dst, 0o600)
    except BaseException:
        for suffix in DB_SUFFIXES:
            partial = dst.parent / (dst.name + suffix)
            if partial.exists():
                partial.unlink()
        raise


def create_backup(live: Path, db: Path, backup: Path) -> None:
    """Back up app, engine and DB without changing permissions of the source files."""
    live, db, backup = Path(live), Path(db), Path(backup)
    if live.resolve() == backup.resolve() or live.resolve() in backup.resolve().parents:
        raise ValueError("backup directory must be outside the installation")
    if backup.is_symlink():
        raise ValueError("backup directory must not be a symlink")
    previous = os.umask(0o077)
    try:
        backup.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(backup, 0o700)
        for child in sorted(live.iterdir()):
            if not skipped_top_level(child.name):
                copy_entry(child, backup / child.name, Path(child.name))
        if not db.is_file():
            raise FileNotFoundError(f"database not found: {db}")
        backup_database(db, backup / db.name)
    finally:
        os.umask(previous)


def rollback_excludes(live: Path) -> list[str]:
    """Return rsync exclusions so a --delete rollback keeps secrets omitted from backups."""
    live = Path(live)
    result = []
    for root, dirs, files in os.walk(live, followlinks=False):
        root_path = Path(root)
        if root_path == live:
            dirs[:] = [d for d in dirs if not skipped_top_level(d)]
        for name in list(dirs) + files:
            path = root_path / name
            rel = path.relative_to(live)
            if is_secret(path, rel):
                result.append("--exclude=/" + rel.as_posix())
                if name in dirs:
                    dirs.remove(name)
    return result
