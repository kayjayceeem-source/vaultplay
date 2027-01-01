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
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _load_make_patch():
    spec = importlib.util.spec_from_file_location("make_patch", HERE / "make_patch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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
    """Load the config through make_patch.load_deploy_config, then read every
    referenced file once and verify the bytes that will actually be used."""
    mp = _load_make_patch()
    try:
        cfg = mp.load_deploy_config(config_path)
    except Exception as e:  # StepError or JSON errors
        raise DeployError(f"deploy config rejected: {e}")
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
    STATE = Path(a.state_dir) if a.state_dir else root / "tmp"
    WHEELS = Path(a.wheels) if a.wheels else root / "tmp/kp-wheels"
    FROM = a.from_version
    sudo = [] if a.no_sudo else ["sudo", "-n"]
    wheel_sha = dict(x.split("=", 1) for x in a.pillow_wheel_sha)

    helper = Path(a.backup_helper)
    if sha256_bytes(helper.read_bytes()) != a.backup_helper_sha256:
        raise RuntimeError("predeploy backup helper checksum mismatch")
    spec = importlib.util.spec_from_file_location("predeploy_backup", helper)
    predeploy_backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(predeploy_backup)

    PRESERVE = ("ytdlp-venv", ".venv")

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

    stage = None
    backup = None
    dir_meta = []
    new_files: list[str] = []
    installed = False
    backup_ok = False
    pillow_changed = False
    pillow_wheels = None
    old_pillow = None
    app_py = str(LIVE / ".venv/bin/python")
    TO = None
    try:
        cfg, data = read_config(Path(a.config))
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

        dir_meta = record_dir_metadata(LIVE)
        if a.pillow_target:
            old_pillow = subprocess.run([app_py, "-c", "import importlib.metadata as m; print(m.version('pillow'))"],
                                        check=True, capture_output=True, text=True).stdout.strip()
            if old_pillow != a.pillow_target and \
                    tuple(int(x) for x in old_pillow.split(".")[:1]) < tuple(int(x) for x in a.pillow_target.split(".")[:1]):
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
        if not (backup / "vaultplay.db").exists() or (backup / "vaultplay.db").stat().st_size != DB.stat().st_size:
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
            tmp = old.with_name(old.name + ".kp-deploy-tmp")
            shutil.copyfile(new, tmp)
            os.chmod(tmp, old.stat().st_mode & 0o777 if old.exists() else 0o664)
            os.replace(tmp, old)
        check_manifest_in(LIVE, manifest)
        shutil.copyfile(Path(a.config).resolve().parent / cfg["manifest"], STATE / "kp-deploy-installed-manifest.sha")
        after_install = venv_state()
        if after_install != before_venv:
            raise DeployError(f"ytdlp-venv changed during install: {before_venv} -> {after_install}")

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
                     *secret_excludes, str(backup) + "/", str(LIVE) + "/"])
                if pillow_changed:
                    run([app_py, "-m", "pip", "install", "--no-index", "--no-deps", "--force-reinstall",
                         "--find-links", pillow_wheels, "Pillow==" + old_pillow])
                    log("Pillow restored", old_pillow)
                for nf in new_files:
                    if not (backup / nf).exists() and (LIVE / nf).exists():
                        (LIVE / nf).unlink()
                restore_dir_metadata(dir_meta, LIVE)
                check_manifest_in(LIVE, old_manifest)
                svc("start")
                log("ROLLBACK OK", health(FROM, 45 if a.health_wait is None else a.health_wait))
            else:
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


if __name__ == "__main__":
    raise SystemExit(main())
