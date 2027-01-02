#!/usr/bin/env python3
"""General deploy script for KeepPlay, based on the v1.7.3 deploy script (kp173-deploy.py).

Reads the deploy config written by scripts/make_patch.py (kp<VER>-deploy.json),
verifies the sha256 of every referenced file, extracts the verified package bytes
into a new private temp dir, installs, checks health, and rolls back on failure
with the same steps as the v1.7.3 script.

Differences from kp173-deploy.py (intentional):
  * hashes, manifest, new-files list come from the config (nothing per-version hardcoded);
  * the manifest and new-files list are hash-checked (hacker D1);
  * stage = the verified package extracted into a fresh temp dir (hacker D1, no /tmp/kp173-stage);
  * Pillow wheels: exactly one target wheel and one old wheel required, otherwise stop;
    never downloads wheels (hacker D2);
  * paths, service control and health check can be pointed at a fake tree for tests.

Defaults reproduce the production layout (/opt/vaultplay, systemd, sudo).
"""
from __future__ import annotations

import argparse
import fcntl
import fnmatch
import gzip
import hashlib
import importlib.util
import io
import json
import os
import ipaddress
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_config_json(config_path: Path) -> dict:
    """Self-contained config loader (no dependency on make_patch.py)."""
    p = Path(config_path)
    if p.is_symlink() or not p.is_file():
        raise DeployError(f"deploy config missing or symlink: {p}")
    try:
        cfg = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        raise DeployError(f"deploy config invalid JSON: {e}") from e
    if not isinstance(cfg, dict):
        raise DeployError("deploy config must be a JSON object")
    return cfg


class DeployError(RuntimeError):
    pass


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


# ------------------------------------------------------------------ config

def read_config(config_path: Path) -> tuple[dict, dict[str, bytes]]:
    """Load the config self-contained, then read every referenced file once
    and verify the bytes that will actually be used."""
    cfg = _load_config_json(config_path)
    base = Path(config_path).resolve().parent
    data: dict[str, bytes] = {}
    required = [("package", "package_sha256"), ("manifest", "manifest_sha256")]
    optional = [("archive", "archive_sha256"), ("new_files", "new_files_sha256"),
                ("previous_manifest", "previous_manifest_sha256")]
    for fk, hk in required:
        if fk not in cfg or hk not in cfg:
            raise DeployError(f"deploy config missing {fk}/{hk}")
    for fk, hk in required + optional:
        if fk not in cfg:
            continue
        if hk not in cfg:
            raise DeployError(f"deploy config has {fk} without {hk}")
        p = base / cfg[fk]
        if p.is_symlink() or not p.is_file():
            raise DeployError(f"deploy config file missing or symlink: {cfg[fk]}")
        b = p.read_bytes()
        if sha256_bytes(b) != cfg[hk]:
            raise DeployError(f"deploy config checksum mismatch: {cfg[fk]}")
        data[fk] = b
    if "previous_manifest" not in data:
        raise DeployError("deploy config has no previous_manifest (run make_patch with --previous-manifest)")
    if "version" not in cfg:
        raise DeployError("deploy config missing version")
    # the raw archive hash must match the package content
    raw = gzip.decompress(data["package"])
    if "archive_sha256" in cfg and sha256_bytes(raw) != cfg["archive_sha256"]:
        raise DeployError("decompressed git archive checksum mismatch")
    if "archive" in data and data["archive"] != raw:
        raise DeployError("archive file differs from decompressed package")
    data["raw"] = raw
    return cfg, data


def refuse_unchecked_package(cfg: dict, allow: bool) -> None:
    """L1: a package built with skipped gates or tests is refused unless explicitly allowed."""
    skipped = cfg.get("checks_skipped")
    if not skipped:
        return
    if not allow:
        raise DeployError(f"package was built with skipped checks {skipped}; refusing (use --allow-unchecked-package to override)")
    log("!!! WARNING: deploying a package built with skipped checks:", skipped)


def parse_manifest(b: bytes) -> list[tuple[str, str]]:
    out = []
    for line in b.decode("utf-8").splitlines():
        if not line.strip():
            continue
        h, name = line.split("  ", 1)
        out.append((h, name))
    return out


def safe_member(name: str) -> bool:
    p = Path(name)
    return not p.is_absolute() and ".." not in p.parts


def extract_verified(raw: bytes, stage: Path, manifest: list[tuple[str, str]]) -> None:
    """Extract the already verified archive bytes into a new directory and check
    the extracted files against the manifest."""
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        for m in t.getmembers():
            if not safe_member(m.name):
                raise DeployError(f"unsafe path in package: {m.name}")
            if not (m.isfile() or m.isdir()):
                raise DeployError(f"unsupported entry in package: {m.name}")
        t.extractall(stage, filter="data")
    for h, name in manifest:
        if not safe_member(name):
            raise DeployError(f"unsafe path in manifest: {name}")
        f = stage / name
        if f.is_symlink() or not f.is_file() or sha256_bytes(f.read_bytes()) != h:
            raise DeployError(f"staged file does not match manifest: {name}")


def record_dir_metadata(live: Path) -> list[tuple[Path, int, int, int]]:
    """Record mode and times of the install root and every directory below it,
    deepest first. The backup root is private (0700), and rsync with trailing
    slashes still copies the source root's attributes onto the destination root."""
    import stat
    out = []
    for cur, dirs, _files in os.walk(live, followlinks=False):
        p = Path(cur)
        st = p.lstat()
        out.append((p, stat.S_IMODE(st.st_mode), st.st_atime_ns, st.st_mtime_ns))
    out.sort(key=lambda x: -len(x[0].parts))
    return out


def restore_dir_metadata(meta: list[tuple[Path, int, int, int]], live_root: Path) -> None:
    import stat
    for p, mode, atime, mtime in meta:
        if p.is_symlink() or not p.is_dir():
            continue
        st = p.lstat()
        if p == live_root and stat.S_IMODE(st.st_mode) != mode:
            os.chmod(p, mode)
        if st.st_mtime_ns != mtime or p == live_root:
            os.utime(p, ns=(atime, mtime), follow_symlinks=False)


def check_manifest_in(root: Path, entries: list[tuple[str, str]]) -> None:
    for h, name in entries:
        f = root / name
        if not f.is_file() or sha256_bytes(f.read_bytes()) != h:
            raise DeployError(f"manifest check failed: {name}")


# ------------------------------------------------------------------ versions (L2)

def version_key(v: str) -> tuple[int, ...]:
    """Full numeric version as a tuple, padded to 4 parts: 13.0 -> (13, 0, 0, 0)."""
    nums = []
    for part in v.strip().split("."):
        m = re.match(r"\d+", part)
        if not m:
            raise DeployError(f"unsupported version string: {v!r}")
        nums.append(int(m.group(0)))
    return tuple(nums + [0] * max(0, 4 - len(nums)))


def pillow_upgrade_needed(old: str, target: str) -> bool:
    """True only when target is strictly newer than old, comparing every version part."""
    return version_key(old) < version_key(target)


# ------------------------------------------------------------------ systemd drop-in (M2, I2)

DROPIN_REL = "etc/systemd/system/vaultplay.service.d/30-listen-lan.conf"
UNIT_REL = "etc/systemd/system/vaultplay.service"
DROPIN_BACKUP_NAME = "kp-deploy-30-listen-lan.conf"
TRUST_VAR = "VAULTPLAY_TRUST_CF_IP"


def rewrite_dropin_loopback(text: str) -> str:
    """Return the drop-in rewritten so the app binds 127.0.0.1 instead of all interfaces.

    Only bind settings change: a bare `--listen` (all interfaces) gets the address
    127.0.0.1, `--listen 0.0.0.0` / `--host 0.0.0.0` become 127.0.0.1, and
    VAULTPLAY_BIND_HOST=0.0.0.0 becomes 127.0.0.1. Cookie and other lines stay."""
    out = []
    for line in text.splitlines(keepends=True):
        if line.lstrip().startswith("ExecStart="):
            line = re.sub(r"--listen(?=\s+--|\s*$)", "--listen 127.0.0.1", line)
            line = re.sub(r"(--listen[=\s]+|--host[=\s]+)(0\.0\.0\.0|::)(?=\s|$)", r"\g<1>127.0.0.1", line)
        line = re.sub(r"^(Environment=\"?VAULTPLAY_(?:BIND_HOST|LISTEN|HOST)=)(0\.0\.0\.0|::)", r"\g<1>127.0.0.1", line)
        out.append(line)
    body = "".join(out)
    if body != text and "KeepPlay v1.8" not in body:
        body = "# KeepPlay v1.8 deploy: rewritten to bind 127.0.0.1 only (was LAN listen).\n" + body
    return body


def dropin_binds_all_interfaces(text: str) -> bool:
    for line in text.splitlines():
        t = line.strip()
        if t.startswith("ExecStart=") and re.search(
                r"--listen\s*$|--listen[=\s]+(0\.0\.0\.0|::)(\s|$)|--host[=\s]+(0\.0\.0\.0|::)(\s|$)", t):
            return True
        if re.match(r"Environment=\"?VAULTPLAY_(BIND_HOST|LISTEN|HOST)=(0\.0\.0\.0|::)\"?$", t):
            return True
    return False


BIND_VARS = ("VAULTPLAY_BIND_HOST", "VAULTPLAY_LISTEN", "VAULTPLAY_HOST", "UVICORN_HOST")
# Other locations from which systemd can load drop-ins for this service.
OTHER_DROPIN_DIRS = (
    "etc/systemd/system.control/vaultplay.service.d",
    "run/systemd/system.control/vaultplay.service.d",
    "run/systemd/transient/vaultplay.service.d",
    "run/systemd/generator.early/vaultplay.service.d",
    "run/systemd/system/vaultplay.service.d",
    "run/systemd/generator/vaultplay.service.d",
    "usr/local/lib/systemd/system/vaultplay.service.d",
    "usr/lib/systemd/system/vaultplay.service.d",
    "run/systemd/generator.late/vaultplay.service.d",
    "etc/systemd/system/service.d",
    "run/systemd/system/service.d",
    "usr/local/lib/systemd/system/service.d",
    "usr/lib/systemd/system/service.d",
)


def check_no_systemd_symlinks(root: Path, path: Path) -> None:
    """Reject a symlink at path or in any parent between root and path."""
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            raise DeployError(f"refusing symlinked systemd configuration: {current}; use a regular file or directory")


def read_systemd_file(root: Path, path: Path) -> str:
    import stat
    check_no_systemd_symlinks(root, path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise DeployError(f"systemd configuration is not a regular file: {path}")
            return fh.read()
    except (OSError, UnicodeError) as e:
        raise DeployError(f"cannot read systemd configuration {path}: {e}") from e


def systemd_directives(text: str) -> list[tuple[str, str]]:
    """Logical systemd key/value lines, joining backslash continuations."""
    out = []
    pending = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        pending += line
        if pending.endswith(chr(92)):
            pending = pending[:-1] + " "
            continue
        key, sep, value = pending.partition("=")
        if sep:
            out.append((key.strip(), value.strip()))
        pending = ""
    if pending:
        key, sep, value = pending.partition("=")
        if sep:
            out.append((key.strip(), value.strip()))
    return out


def is_loopback_address(value: str) -> bool:
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def listen_settings(text: str, path: Path) -> list[tuple[str, str]]:
    """All listen-address settings as (setting, value). An empty value is unsafe."""
    found = []
    for key, value in systemd_directives(text):
        if key == "Environment":
            try:
                tokens = shlex.split(value, posix=True)
            except ValueError as e:
                raise DeployError(f"cannot parse Environment in {path}: {e}") from e
            if chr(92) in value or any("%" in t for t in tokens if t.split("=", 1)[0] in BIND_VARS):
                raise DeployError(f"unsupported escape or specifier in Environment in {path}; write the setting explicitly")
            for token in tokens:
                name, _, val = token.partition("=")
                if name in BIND_VARS:
                    found.append((name, val))
        elif key == "PassEnvironment":
            for name in value.split():
                if name in BIND_VARS:
                    found.append((f"PassEnvironment {name}", "<inherited from systemd manager>"))
        elif key in ("ExecStart", "ExecStartPre", "ExecStartPost", "ExecReload"):
            try:
                # shlex punctuation separates shell operators inside sh -c commands.
                lexer = shlex.shlex(value, posix=True, punctuation_chars=";&|")
                lexer.whitespace_split = True
                lexer.commenters = ""
                tokens = list(lexer)
            except ValueError as e:
                raise DeployError(f"cannot parse {key} in {path}: {e}") from e
            if chr(92) in value:
                raise DeployError(f"unsupported escape in {key} in {path}; write the command explicitly")
            for i, token in enumerate(tokens):
                option, sep, val = token.partition("=")
                if len(option) >= 4 and ("--listen".startswith(option) or "--host".startswith(option)):
                    if not sep:
                        nxt = tokens[i + 1] if i + 1 < len(tokens) else ""
                        val = "" if (not nxt or nxt.startswith("-")) else nxt
                    found.append((option, val))
                # A whole shell command may be one quoted argument to sh -c.
                elif any(c.isspace() for c in token) and re.search(r"--(listen|host|li|ho)", token):
                    nested = listen_settings("ExecStart=" + token, path)
                    found.extend(nested)
    return found


def systemd_dropins(root: Path) -> list[Path]:
    dirs = [str(Path(DROPIN_REL).parent), *OTHER_DROPIN_DIRS]
    files = []
    for rel in dirs:
        d = root / rel
        check_no_systemd_symlinks(root, d)
        if not d.exists():
            continue
        if not d.is_dir():
            raise DeployError(f"systemd drop-in directory is not a directory: {d}")
        try:
            entries = sorted(d.iterdir())
        except OSError as e:
            raise DeployError(f"cannot read systemd drop-in directory {d}: {e}") from e
        for entry in entries:
            if entry.name.endswith(".conf") or entry.is_symlink():
                check_no_systemd_symlinks(root, entry)
            if entry.name.endswith(".conf"):
                files.append(entry)
    return files


def check_listen_config(root: Path, managed_text: str | None = None) -> None:
    """R3: only 30-listen-lan.conf may control the listen address, and after its
    rewrite every effective address must be loopback. Otherwise fail closed."""
    managed = root / DROPIN_REL
    unit = root / UNIT_REL
    check_no_systemd_symlinks(root, managed)
    check_no_systemd_symlinks(root, unit)
    paths = ([unit] if unit.exists() else []) + systemd_dropins(root)
    if managed.exists() and managed not in paths:
        paths.append(managed)
    for path in paths:
        text = read_systemd_file(root, path)
        if path == managed:
            text = rewrite_dropin_loopback(text) if managed_text is None else managed_text
        settings = listen_settings(text, path)
        if path != managed and path != unit and settings:
            names = ", ".join(name for name, _ in settings)
            raise DeployError(
                f"extra drop-in {path} sets the listen address ({names}); "
                f"remove that setting or move it to {managed}")
        for name, value in settings:
            if not is_loopback_address(value):
                shown = value if value else "<no address: all interfaces>"
                raise DeployError(
                    f"unsafe or unsupported listen address in {path}: {name}={shown!r}; "
                    "set it explicitly to 127.0.0.1")


def _environment_of_file(path: Path, trust, root: Path):
    """Track VAULTPLAY_TRUST_CF_IP through one unit or drop-in file."""
    try:
        text = read_systemd_file(root, path)
    except DeployError as e:
        raise DeployError(f"cannot verify {TRUST_VAR}: {e}") from e
    for key, value in systemd_directives(text):
        if key == "Environment":
            if not value:
                trust = False
            try:
                tokens = shlex.split(value, posix=True)
            except ValueError as e:
                raise DeployError(f"cannot verify {TRUST_VAR}: cannot parse Environment in {path}: {e}") from e
            for token in tokens:
                if token.startswith(TRUST_VAR + "="):
                    trust = token.split("=", 1)[1].strip().lower() in ("1", "true", "yes", "on")
        elif key == "UnsetEnvironment":
            if not value:
                continue
            for token in value.replace('"', "").replace("'", "").split():
                if token.split("=", 1)[0] == TRUST_VAR or fnmatch.fnmatchcase(TRUST_VAR, token):
                    trust = False
    return trust


def trust_cf_ip_enabled(root: Path) -> bool:
    """Effective VAULTPLAY_TRUST_CF_IP from unit files under root, in systemd order.
    A missing or unreadable unit file is an error; never skip this check."""
    unit = root / UNIT_REL
    trust = _environment_of_file(unit, None, root)
    for conf in sorted((root / Path(DROPIN_REL).parent).glob("*.conf")):
        trust = _environment_of_file(conf, trust, root)
    # Drop-ins in other systemd locations must not silently turn the setting off.
    primary = (root / Path(DROPIN_REL).parent)
    for conf in systemd_dropins(root):
        if conf.parent != primary:
            if not _environment_of_file(conf, True, root):
                raise DeployError(f"cannot verify {TRUST_VAR}: additional drop-in disables it: {conf}")
    return bool(trust)


def removed_release_files(old_manifest, manifest) -> list[str]:
    """M3: files the previous release installed that the new release no longer ships."""
    new_names = {n for _, n in manifest}
    return sorted(n for _, n in old_manifest if n not in new_names)


def is_preserved(name: str, preserve) -> bool:
    top = name.split("/", 1)[0]
    return (top in preserve or top.startswith("ytdlp-venv.") or name in preserve
            or top == ".env" or top.startswith(".env."))


# Only obsolete files under these release directories may be deleted.
DELETABLE_PREFIXES = ("app", "scripts", "tools", "docs", "static", "deploy", "tests")
PROTECTED_DIRS = {
    "data", "userdata", "user-data", "user_data", "uploads", "vault", "vaults",
    "db", "database", "databases", "inbox", "backups", "storage", ".git", "node_modules",
}


def is_venv_name(name: str) -> bool:
    return (name in ("venv", ".venv", "virtualenv", ".virtualenvs", "env")
            or name.startswith(("ytdlp-venv", ".venv."))
            or name.endswith(("-venv", "_venv", ".venv")))


def deletion_skip_reason(name: str, preserve) -> str | None:
    """Why an old manifest entry must be kept, or None if it is deletable release code."""
    parts = name.split("/")
    if (chr(92) in name or chr(0) in name or any(part in ("", ".", "..") for part in parts)):
        return "unsafe path"
    if len(parts) < 2 or parts[0] not in DELETABLE_PREFIXES:
        return "outside the deletable code directories"
    if is_preserved(name, preserve):
        return "preserved path"
    for part in parts:
        low = part.lower()
        if (low in {x.lower() for x in preserve}
                or is_venv_name(low) or low in PROTECTED_DIRS):
            return "data directory or virtual environment"
        if low == ".env" or low.startswith(".env.") or low == ".envrc" or low.endswith(".env"):
            return "secret file"
    leaf = parts[-1].lower()
    if "sqlite" in leaf or re.search(r"\.db\d*(?:$|[-.])", leaf):
        return "database file"
    return None



def _has_symlink_component(base: Path, rel: Path) -> bool:
    cur = base
    if cur.is_symlink():
        return True
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def remove_dirs_created_by_deploy(live: Path, backup: Path, new_files: list[str]) -> list[str]:
    """After rollback deletes the new release files, drop directories that deploy created.

    Only a directory that is empty, is not a symlink, and did not exist in the backup
    is removed. Parents are checked after their children, so a chain of new empty
    directories goes away, while a directory that existed before the deploy stays.
    """
    candidates: set[Path] = set()
    for name in new_files:
        if not safe_member(name):
            continue
        parent = Path(name).parent
        while parent != Path("."):
            candidates.add(parent)
            parent = parent.parent
    removed = []
    for rel in sorted(candidates, key=lambda x: -len(x.parts)):
        # Never follow a symlink in any component, in either the live tree or the backup.
        if _has_symlink_component(live, rel) or _has_symlink_component(backup, rel):
            continue
        if (backup / rel).exists():
            continue
        fd = None
        try:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            fd = os.open(live, flags)
            for part in rel.parts[:-1]:
                nxt = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = nxt
            leaf = os.stat(rel.name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(leaf.st_mode):
                continue
            os.rmdir(rel.name, dir_fd=fd)
        except OSError:
            continue
        finally:
            if fd is not None:
                os.close(fd)
        removed.append(rel.as_posix())
    if removed:
        log("removed empty directories created by deploy:", len(removed), removed)
    return removed


def remove_deleted_files(live: Path, names: list[str], preserve, secret_check=None) -> list[str]:
    """Delete obsolete release code only. Open every directory without following symlinks,
    then unlink relative to that directory, so a symlink can never redirect a deletion."""
    import stat

    removed = []
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    for name in names:
        reason = deletion_skip_reason(name, preserve)
        if reason:
            log(f"kept {name!r}: {reason}")
            continue
        parts = name.split("/")
        # The install root itself is chosen by the operator and may be reached through a link.
        fd = os.open(live.resolve(), dir_flags)
        try:
            missing = False
            for part in parts[:-1]:
                try:
                    child = os.open(part, dir_flags, dir_fd=fd)
                except FileNotFoundError:
                    missing = True
                    break
                except OSError as e:
                    raise DeployError(f"refusing to delete through a symlinked or invalid directory: {name}") from e
                os.close(fd)
                fd = child
                try:
                    os.stat("pyvenv.cfg", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    missing = True
                    log(f"kept {name!r}: inside a virtual environment")
                    break
            if missing:
                continue
            leaf = parts[-1]
            try:
                st = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                continue
            if secret_check is not None and secret_check(live / name, Path(name)):
                log(f"kept {name!r}: secret file")
                continue
            if stat.S_ISREG(st.st_mode):
                header_fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                with os.fdopen(header_fd, "rb") as fh:
                    header = fh.read(16)
                if header == b"SQLite format 3" + bytes([0]):
                    log(f"kept {name!r}: database file")
                    continue
            os.unlink(leaf, dir_fd=fd)
            removed.append(name)
        finally:
            os.close(fd)
    return removed


def remove_deploy_temps(live: Path) -> int:
    """Remove leftover install temp files (.kp-deploy-*.tmp) after an interrupted install."""
    count = 0
    for p in live.rglob(".kp-deploy-*.tmp"):
        if p.is_file() and not p.is_symlink() and "ytdlp-venv" not in p.relative_to(live).parts:
            p.unlink()
            count += 1
    return count


# ------------------------------------------------------------------ main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", required=True, help="kp<VER>-deploy.json from make_patch")
    ap.add_argument("--root", default="/", help="prefix for all default paths (tests: a temp dir)")
    ap.add_argument("--live", help="installation dir (default <root>/opt/vaultplay)")
    ap.add_argument("--db", help="database path (default <root>/mnt/vault-nvme/vaultplay/db/vaultplay.db)")
    ap.add_argument("--backup-root", help="default <root>/opt/vaultplay-backups")
    ap.add_argument("--state-dir", help="where start/backup-path/count files go (default <root>/tmp)")
    ap.add_argument("--wheels", help="pre-downloaded Pillow wheels (default <root>/tmp/kp-wheels)")
    ap.add_argument("--backup-helper", required=True, help="predeploy_backup.py")
    ap.add_argument("--backup-helper-sha256", required=True)
    ap.add_argument("--from-version", required=True, help="VERSION expected on the installed app")
    ap.add_argument("--counts-helper", help="counts script run on the backup DB copy (optional)")
    ap.add_argument("--counts-helper-sha256", help="expected sha256 of --counts-helper (required with it)")
    ap.add_argument("--rollback", metavar="BACKUP_DIR",
                    help="recover an interrupted deploy: restore BACKUP_DIR (a pre-v<VER>-* backup) and exit")
    ap.add_argument("--allow-unchecked-package", action="store_true",
                    help="deploy a package whose config records skipped gates/tests (loud warning)")
    ap.add_argument("--pillow-target", default=None, help="Pillow version to upgrade to (default: no Pillow change)")
    ap.add_argument("--pillow-wheel-sha", action="append", default=[], metavar="FILE=SHA256",
                    help="expected sha256 of a Pillow wheel (repeatable)")
    ap.add_argument("--no-sudo", action="store_true", help="tests: do not use sudo for service/backup dir")
    ap.add_argument("--systemctl", default="systemctl")
    ap.add_argument("--rsync", default="rsync", help="rsync binary (tests: a compatible stand-in)")
    ap.add_argument("--health-url", default="http://127.0.0.1:8095/healthz")
    ap.add_argument("--health-cmd", help="tests: command that prints the health JSON instead of HTTP")
    ap.add_argument("--settle-seconds", type=float, default=10.0)
    ap.add_argument("--health-wait", type=float, default=None,
                    help="override health wait seconds (tests)")
    a = ap.parse_args(argv)

    root = Path(a.root)
    LIVE = Path(a.live) if a.live else root / "opt/vaultplay"
    DB = Path(a.db) if a.db else root / "mnt/vault-nvme/vaultplay/db/vaultplay.db"
    BACKUP_ROOT = Path(a.backup_root) if a.backup_root else root / "opt/vaultplay-backups"
    if a.state_dir:
        STATE = Path(a.state_dir)
        STATE.mkdir(parents=True, exist_ok=True)
    else:
        # L3: private 0700 state dir with an unpredictable name instead of fixed names in shared /tmp.
        tmp_root = root / "tmp"
        tmp_root.mkdir(parents=True, exist_ok=True)
        STATE = Path(tempfile.mkdtemp(prefix="kp-deploy-state-", dir=tmp_root))
    if STATE.is_symlink():
        raise DeployError(f"state dir is a symlink: {STATE}")
    os.chmod(STATE, 0o700)
    log("state dir", STATE)
    WHEELS = Path(a.wheels) if a.wheels else root / "tmp/kp-wheels"
    FROM = a.from_version
    sudo = [] if a.no_sudo else ["sudo", "-n"]
    wheel_sha = dict(x.split("=", 1) for x in a.pillow_wheel_sha)

    helper = Path(a.backup_helper)
    if sha256_bytes(helper.read_bytes()) != a.backup_helper_sha256:
        raise RuntimeError("predeploy backup helper checksum mismatch")
    # Check before importing the helper. Older packages without this field still use the CLI hash.
    recorded = _load_config_json(Path(a.config))
    if "backup_helper_sha256" in recorded and recorded["backup_helper_sha256"] != a.backup_helper_sha256:
        raise DeployError("predeploy backup helper checksum differs from the deploy config")
    spec = importlib.util.spec_from_file_location("predeploy_backup", helper)
    predeploy_backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(predeploy_backup)

    if a.counts_helper:
        if not a.counts_helper_sha256:
            raise DeployError("--counts-helper needs --counts-helper-sha256")
        if sha256_bytes(Path(a.counts_helper).read_bytes()) != a.counts_helper_sha256:
            raise DeployError("counts helper checksum mismatch")

    PRESERVE = ("ytdlp-venv", ".venv")

    # I1: one deploy or recovery at a time. The backup root is root-owned on the live host,
    # so the lock lives in a private 0700 directory owned by the deploy user.
    lock_dir = (root / "tmp" if a.root != "/" else Path.home()) / f".kp-deploy-lock-{os.getuid()}"
    if lock_dir.is_symlink():
        raise DeployError(f"lock dir is a symlink: {lock_dir}")
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if lock_dir.stat().st_uid != os.getuid():
        raise DeployError(f"lock dir is not owned by this user: {lock_dir}")
    os.chmod(lock_dir, 0o700)
    lock_fd = os.open(lock_dir / "kp-deploy.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise DeployError("another deploy or rollback is running (lock held)")

    def svc(action):
        value = subprocess.run([a.systemctl, "show", "vaultplay", "-p", "TimeoutStopUSec", "--value"],
                               check=True, capture_output=True, text=True).stdout.strip()
        units = {"us": 0.000001, "ms": 0.001, "s": 1, "min": 60, "h": 3600, "d": 86400, "w": 604800}
        seconds = 0.0
        for number, unit in re.findall(r"([0-9.]+)\s*([a-z]*)", value):
            if unit not in units:
                raise RuntimeError(f"unsupported service stop timeout: {value}")
            seconds += float(number) * units[unit]
        if seconds <= 0:
            raise RuntimeError(f"could not read service stop timeout: {value}")
        run([*sudo, a.systemctl if a.no_sudo else "/usr/bin/systemctl", action, "vaultplay"], timeout=seconds + 30)

    def is_active():
        return subprocess.run([a.systemctl, "is-active", "vaultplay"], capture_output=True, text=True).stdout.strip()

    def stopped():
        state = is_active()
        if state not in ("inactive", "failed"):
            raise RuntimeError(f"service is not stopped: {state}")
        if a.no_sudo:
            return
        f = subprocess.run(["sudo", "-n", "fuser", str(DB)], capture_output=True, text=True)
        if f.stdout.strip() or f.returncode == 0:
            raise RuntimeError("database is still open by a process")

    def health_once():
        if a.health_cmd:
            r = subprocess.run(a.health_cmd, shell=True, capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                raise RuntimeError("health command failed")
            return json.loads(r.stdout)
        with urllib.request.urlopen(a.health_url, timeout=3) as r:
            return json.loads(r.read())

    def health(version, wait=45):
        end = time.time() + wait
        last = None
        while True:
            try:
                last = health_once()
                if last == {"ok": True, "version": version}:
                    return last
            except Exception as e:
                last = type(e).__name__
            if time.time() >= end:
                raise RuntimeError(f"health check failed: {last}")
            time.sleep(1)

    def venv_state():
        p = LIVE / "ytdlp-venv"
        st = p.stat()
        py = os.readlink(p / "bin" / "python3") if (p / "bin" / "python3").is_symlink() else "not-symlink"
        return {"mtime_ns": st.st_mtime_ns, "python3": py, "realpath": str(p.resolve())}

    def write_system_file(dst: Path, content: bytes, mode: int) -> None:
        """Replace a root-owned system file atomically (sudo unless --no-sudo)."""
        fd, tmp_name = tempfile.mkstemp(prefix=".kp-deploy-dropin-", dir=STATE)
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
        if a.no_sudo:
            os.chmod(tmp_name, mode)
            os.replace(tmp_name, dst)
        else:
            run(["sudo", "-n", "install", "-m", format(mode, "o"), tmp_name, str(dst)])
            os.unlink(tmp_name)

    def daemon_reload() -> None:
        run([*sudo, a.systemctl if a.no_sudo else "/usr/bin/systemctl", "daemon-reload"])

    def apply_loopback_dropin() -> None:
        """M2: rewrite 30-listen-lan.conf to bind 127.0.0.1 and reload systemd. Service is stopped."""
        nonlocal dropin_changed
        check_listen_config(root)
        if not dropin.is_file():
            log("drop-in not present, bind stays as the unit file sets it:", dropin)
            return
        old = dropin.read_bytes()
        new_text = rewrite_dropin_loopback(old.decode("utf-8"))
        if dropin_binds_all_interfaces(new_text):
            raise DeployError("drop-in still binds all interfaces after rewrite")
        (backup / DROPIN_BACKUP_NAME).write_bytes(old)
        if new_text.encode("utf-8") == old:
            log("drop-in already binds loopback only")
        else:
            import stat as _stat
            write_system_file(dropin, new_text.encode("utf-8"), _stat.S_IMODE(dropin.stat().st_mode))
            dropin_changed = True
            log("drop-in rewritten to bind 127.0.0.1:", dropin)
        daemon_reload()
        log("daemon-reload done")
        check_listen_config(root, managed_text=read_systemd_file(root, dropin))
        check_trust_cf_ip("after drop-in rewrite")

    def restore_dropin() -> None:
        """Put back the drop-in saved in the backup, then reload systemd."""
        nonlocal dropin_changed
        # R1: before a backup exists the drop-in has not been changed; leave it as it is
        # so the caller can still restore Pillow and restart the old service.
        if backup is None or not dropin_changed:
            return
        saved = backup / DROPIN_BACKUP_NAME
        if not dropin_changed or not saved.is_file():
            return
        import stat as _stat
        mode = _stat.S_IMODE(dropin.stat().st_mode) if dropin.exists() else 0o644
        write_system_file(dropin, saved.read_bytes(), mode)
        daemon_reload()
        dropin_changed = False
        log("drop-in restored", dropin)

    def check_trust_cf_ip(when: str) -> None:
        """I2: behind the Cloudflare tunnel the per user+IP lockout needs VAULTPLAY_TRUST_CF_IP=1."""
        state = trust_cf_ip_enabled(root)
        if not state:
            raise DeployError(f"VAULTPLAY_TRUST_CF_IP is not enabled {when}; tunnel clients would share 127.0.0.1")
        log("VAULTPLAY_TRUST_CF_IP=1 confirmed", when)

    def save_journal(**fields) -> None:
        """I1: record what recovery needs in the backup dir, so --rollback can finish an interrupted deploy."""
        path = backup / "kp-deploy-journal.json"
        current = json.loads(path.read_text()) if path.exists() else {}
        current.update(fields)
        path.write_text(json.dumps(current, indent=2) + "\n")

    if a.rollback:
        return recover_interrupted(a, root, LIVE, BACKUP_ROOT, sudo, svc, stopped, health, predeploy_backup)

    stage = None
    backup = None
    dir_meta = []
    new_files: list[str] = []
    installed = False
    backup_ok = False
    dropin_changed = False
    dropin = root / DROPIN_REL
    pillow_changed = False
    pillow_wheels = None
    old_pillow = None
    app_py = str(LIVE / ".venv/bin/python")
    TO = None
    try:
        cfg, data = read_config(Path(a.config))
        refuse_unchecked_package(cfg, a.allow_unchecked_package)
        TO = cfg["version"]
        log("config OK", "version", TO)
        manifest = parse_manifest(data["manifest"])
        old_manifest = parse_manifest(data["previous_manifest"])
        if "new_files" in data:
            new_files = [l.strip() for l in data["new_files"].decode().splitlines() if l.strip()]
        else:
            prev = {n for _, n in old_manifest}
            new_files = [n for _, n in manifest if n not in prev]

        stage = Path(tempfile.mkdtemp(prefix="kp-deploy-stage-"))
        os.chmod(stage, 0o700)
        extract_verified(data["raw"], stage, manifest)
        log("package verified and extracted", stage)

        if (LIVE / "VERSION").read_text().strip() != FROM:
            raise DeployError(f"live version is not {FROM}")
        before_venv = venv_state()
        log("ytdlp before", before_venv)
        freeze = subprocess.run([str(LIVE / "ytdlp-venv/bin/pip"), "freeze"], capture_output=True, text=True)

        for name in new_files:
            if (LIVE / name).exists() or (LIVE / name).is_symlink():
                raise DeployError(f"new release file already exists on live: {name}")

        check_trust_cf_ip("before deploy")
        check_listen_config(root)
        dir_meta = record_dir_metadata(LIVE)
        if a.pillow_target:
            old_pillow = subprocess.run([app_py, "-c", "import importlib.metadata as m; print(m.version('pillow'))"],
                                        check=True, capture_output=True, text=True).stdout.strip()
            if pillow_upgrade_needed(old_pillow, a.pillow_target):
                target_wheels = list(WHEELS.glob(f"pillow-{a.pillow_target}-*.whl"))
                old_wheels = list(WHEELS.glob("pillow-" + old_pillow + "-*.whl"))
                if len(target_wheels) != 1 or len(old_wheels) != 1:
                    raise DeployError(f"need exactly one Pillow {a.pillow_target} wheel and one {old_pillow} wheel "
                                      f"in {WHEELS} (found {len(target_wheels)} and {len(old_wheels)}); not downloading")
                for wheel in target_wheels + old_wheels:
                    expected = wheel_sha.get(wheel.name)
                    if expected != sha256_bytes(wheel.read_bytes()):
                        raise DeployError(f"Pillow wheel checksum mismatch: {wheel.name}")
                pillow_wheels = str(WHEELS)
                log("Pillow wheels verified", old_pillow, "->", a.pillow_target)

        svc("stop")
        stopped()
        log("stopped")

        if pillow_wheels:
            pillow_changed = True
            run([app_py, "-m", "pip", "install", "--no-index", "--no-deps",
                 "--find-links", pillow_wheels, "Pillow==" + a.pillow_target])
            log("Pillow upgraded after service stopped (no ingest active)")

        ts = time.strftime("%Y%m%d-%H%M%S")
        backup = BACKUP_ROOT / f"pre-v{TO}-{ts}"
        if a.no_sudo:
            backup.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            predeploy_backup.prepare_with_sudo(backup)
        (STATE / "kp-deploy-backup-path.txt").write_text(str(backup) + "\n")
        predeploy_backup.create_backup(LIVE, DB, backup)
        (backup / "ytdlp-venv-freeze.txt").write_text(freeze.stdout)
        (backup / "ytdlp-venv-state.json").write_text(json.dumps(before_venv, indent=2) + "\n")
        check_manifest_in(backup, old_manifest)
        # SQLite's backup API merges WAL pages, so the snapshot size may differ from the source file.
        # Completeness is verified by PRAGMA integrity_check below.
        if not (backup / "vaultplay.db").exists() or (backup / "vaultplay.db").stat().st_size == 0:
            raise DeployError("database backup incomplete")
        backup_db = backup / "vaultplay.db"
        assert backup_db.resolve() != DB.resolve()
        check = sqlite3.connect(f"file:{backup_db}?mode=ro", uri=True)
        try:
            integrity = check.execute("PRAGMA integrity_check").fetchall()
        finally:
            check.close()
        if integrity != [("ok",)]:
            raise DeployError(f"backup database integrity check failed: {integrity}")
        log("backup database integrity: ok")
        backup_ok = True
        save_journal(from_version=FROM, to_version=TO, new_files=new_files,
                     pillow_changed=pillow_changed, old_pillow=old_pillow,
                     dir_meta=[[str(pth), mode, at, mt] for pth, mode, at, mt in dir_meta],
                     state="backup-done")
        if a.counts_helper:
            with open(STATE / "kp-deploy-pre-counts.json", "w") as fh:
                run(["/usr/bin/python3", a.counts_helper, str(backup / "vaultplay.db")], stdout=fh)
        log("backup", backup)

        installed = True
        for _, name in manifest:
            top = name.split("/", 1)[0]
            if top in PRESERVE or top.startswith("ytdlp-venv.") or name in PRESERVE:
                raise DeployError(f"manifest unexpectedly includes preserved path: {name}")
            old = LIVE / name
            new = stage / name
            content = new.read_bytes()
            if old.exists() and old.read_bytes() == content:
                continue
            old.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".kp-deploy-", suffix=".tmp", dir=old.parent)
            os.close(fd)
            tmp = Path(tmp_name)
            try:
                shutil.copyfile(new, tmp)
                os.chmod(tmp, old.stat().st_mode & 0o777 if old.exists() else 0o664)
                os.replace(tmp, old)
            finally:
                tmp.unlink(missing_ok=True)
        gone = remove_deleted_files(LIVE, removed_release_files(old_manifest, manifest), PRESERVE,
                                    secret_check=getattr(predeploy_backup, "is_secret", None))
        log("removed files deleted since previous release:", len(gone), gone)
        check_manifest_in(LIVE, manifest)
        (STATE / "kp-deploy-installed-manifest.sha").write_bytes(data["manifest"])
        after_install = venv_state()
        if after_install != before_venv:
            raise DeployError(f"ytdlp-venv changed during install: {before_venv} -> {after_install}")

        apply_loopback_dropin()
        save_journal(dropin_changed=dropin_changed, state="installed")

        svc("start")
        log("started", health(TO, 120 if a.health_wait is None else a.health_wait))
        if (LIVE / "VERSION").read_text().strip() != TO:
            raise DeployError("VERSION mismatch")
        time.sleep(a.settle_seconds)
        health(TO, 5 if a.health_wait is None else a.health_wait)
        log("DEPLOY INSTALLED")
        return 0
    except Exception as e:
        log("FAILED:", repr(e))
        try:
            if installed and backup_ok:
                svc("stop")
                stopped()
                secret_excludes = predeploy_backup.rollback_excludes(LIVE)
                engine_prefix = "--exclude=/ytdlp-venv/"
                engine_excludes = ["--exclude=/" + x[len(engine_prefix):]
                                   for x in secret_excludes if x.startswith(engine_prefix)]
                run([a.rsync, "-a", "--checksum", "--delete", *engine_excludes,
                     str(backup / "ytdlp-venv") + "/", str(LIVE / "ytdlp-venv") + "/"])
                run([a.rsync, "-a", "--checksum", "--exclude=/ytdlp-venv", "--exclude=/vaultplay.db",
                     "--exclude=/vaultplay.db-wal", "--exclude=/vaultplay.db-shm",
                     "--exclude=/vaultplay.db-journal", "--exclude=/ytdlp-venv-freeze.txt",
                     "--exclude=/ytdlp-venv-state.json", "--exclude=/.venv", "--exclude=/ytdlp-venv.*",
                     "--exclude=/kp-deploy-journal.json", "--exclude=/" + DROPIN_BACKUP_NAME,
                     *secret_excludes, str(backup) + "/", str(LIVE) + "/"])
                if pillow_changed:
                    run([app_py, "-m", "pip", "install", "--no-index", "--no-deps", "--force-reinstall",
                         "--find-links", pillow_wheels, "Pillow==" + old_pillow])
                    log("Pillow restored", old_pillow)
                for nf in new_files:
                    if not (backup / nf).exists() and (LIVE / nf).exists():
                        (LIVE / nf).unlink()
                remove_dirs_created_by_deploy(LIVE, backup, new_files)
                restore_dir_metadata(dir_meta, LIVE)
                check_manifest_in(LIVE, old_manifest)
                restore_dropin()
                svc("start")
                log("ROLLBACK OK", health(FROM, 45 if a.health_wait is None else a.health_wait))
            else:
                restore_dropin()
                if pillow_changed:
                    run([app_py, "-m", "pip", "install", "--no-index", "--no-deps", "--force-reinstall",
                         "--find-links", pillow_wheels, "Pillow==" + old_pillow])
                    log("Pillow restored", old_pillow)
                if is_active() != "active":
                    svc("start")
                log("old service restored without code change", health(FROM, 45 if a.health_wait is None else a.health_wait))
        except Exception as re_:
            log("ROLLBACK FAILED:", repr(re_))
        return 1
    finally:
        if stage is not None:
            shutil.rmtree(stage, ignore_errors=True)


def recover_interrupted(a, root: Path, live: Path, backup_root: Path, sudo, svc, stopped, health,
                       predeploy_backup) -> int:
    """I1: --rollback BACKUP_DIR. Finish an interrupted deploy by restoring the backup tree,
    files the new release added, directory modes/times, and the saved systemd drop-in."""
    backup = Path(a.rollback).resolve()
    if backup.parent != backup_root.resolve() or not backup.name.startswith("pre-v"):
        raise DeployError(f"--rollback must name a pre-v* backup directly inside {backup_root}")
    cfg, data = read_config(Path(a.config))
    old_manifest = parse_manifest(data["previous_manifest"])
    journal_path = backup / "kp-deploy-journal.json"
    journal = json.loads(journal_path.read_text()) if journal_path.is_file() else {}
    if "new_files" in journal:
        new_files = list(journal["new_files"])
    elif "new_files" in data:
        new_files = [l.strip() for l in data["new_files"].decode().splitlines() if l.strip()]
    else:
        prev = {n for _, n in old_manifest}
        new_files = [n for _, n in parse_manifest(data["manifest"]) if n not in prev]
    dropin = root / DROPIN_REL
    saved_dropin = backup / DROPIN_BACKUP_NAME

    svc("stop")
    stopped()
    log("recovery: stopped")
    remove_deploy_temps(live)
    secret_excludes = predeploy_backup.rollback_excludes(live)
    engine_prefix = "--exclude=/ytdlp-venv/"
    engine_excludes = ["--exclude=/" + x[len(engine_prefix):]
                       for x in secret_excludes if x.startswith(engine_prefix)]
    run([a.rsync, "-a", "--checksum", "--delete", *engine_excludes,
         str(backup / "ytdlp-venv") + "/", str(live / "ytdlp-venv") + "/"])
    run([a.rsync, "-a", "--checksum", "--exclude=/ytdlp-venv", "--exclude=/vaultplay.db",
         "--exclude=/vaultplay.db-wal", "--exclude=/vaultplay.db-shm",
         "--exclude=/vaultplay.db-journal", "--exclude=/ytdlp-venv-freeze.txt",
         "--exclude=/ytdlp-venv-state.json", "--exclude=/.venv", "--exclude=/ytdlp-venv.*",
         "--exclude=/kp-deploy-journal.json", "--exclude=/" + DROPIN_BACKUP_NAME,
         *secret_excludes, str(backup) + "/", str(live) + "/"])
    for nf in new_files:
        target = live / nf
        if safe_member(nf) and not (backup / nf).exists() and (target.is_file() or target.is_symlink()):
            target.unlink()
    remove_dirs_created_by_deploy(live, backup, new_files)
    if journal.get("dir_meta"):
        restore_dir_metadata([(Path(pth), mode, at, mt) for pth, mode, at, mt in journal["dir_meta"]], live)
    check_manifest_in(live, old_manifest)
    if saved_dropin.is_file():
        check_no_systemd_symlinks(root, dropin)
    if saved_dropin.is_file() and dropin.parent.is_dir():
        import stat as _stat
        mode = _stat.S_IMODE(dropin.stat().st_mode) if dropin.exists() else 0o644
        if not dropin.exists() or dropin.read_bytes() != saved_dropin.read_bytes():
            fd, tmp_name = tempfile.mkstemp(prefix=".kp-deploy-dropin-", dir=backup)
            with os.fdopen(fd, "wb") as fh:
                fh.write(saved_dropin.read_bytes())
            if a.no_sudo:
                os.chmod(tmp_name, mode)
                os.replace(tmp_name, dropin)
            else:
                run(["sudo", "-n", "install", "-m", format(mode, "o"), tmp_name, str(dropin)])
                os.unlink(tmp_name)
            log("recovery: drop-in restored", dropin)
        run([*sudo, a.systemctl if a.no_sudo else "/usr/bin/systemctl", "daemon-reload"])
    if journal.get("pillow_changed"):
        log("recovery: Pillow was upgraded during the deploy; restore it with the old wheel if needed:",
            journal.get("old_pillow"))
    svc("start")
    log("RECOVERY ROLLBACK OK", health(a.from_version, 45 if a.health_wait is None else a.health_wait))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
