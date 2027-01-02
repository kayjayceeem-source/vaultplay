"""v1.8.0 security review fixes in scripts/deploy.py, on a fake installation in a temp dir.

M2 drop-in rewrite + rollback, I2 VAULTPLAY_TRUST_CF_IP check, M3 removal of deleted files,
L1 unchecked package refusal, L2 full Pillow version compare, L3 state dir / counts helper /
manifest bytes, I1 lock and --rollback recovery. Uses the real rsync.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import stat

import pytest

from test_deploy import OLD, RSYNC_DESC, Env, assert_rolled_back, env, sha, snapshot  # noqa: F401
from test_deploy import DEPLOY, REPO

DROPIN_LAN = """# VaultPlay LAN listen (synthetic copy of the live drop-in)
[Service]
Environment=VAULTPLAY_COOKIE_SECURE=auto
Environment=VAULTPLAY_BIND_HOST=0.0.0.0
ExecStart=
ExecStart=/opt/vaultplay/.venv/bin/python -m app --listen --port 8095 --cookie-secure auto
"""
UNIT_TRUST = "[Service]\nEnvironment=VAULTPLAY_BIND_HOST=127.0.0.1\nEnvironment=VAULTPLAY_TRUST_CF_IP=1\n"


def load_deploy():
    spec = importlib.util.spec_from_file_location("kp_deploy", DEPLOY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def add_systemd(env: Env, unit: str = UNIT_TRUST, dropin: str | None = DROPIN_LAN):
    d = env.root / "etc/systemd/system/vaultplay.service.d"
    d.mkdir(parents=True)
    (env.root / "etc/systemd/system/vaultplay.service").write_text(unit)
    if dropin is not None:
        (d / "30-listen-lan.conf").write_text(dropin)
        (d / "30-listen-lan.conf").chmod(0o644)
    text = env.systemctl.read_text().replace('  show) echo "1min 30s" ;;',
                                             '  show) echo "1min 30s" ;;\n  daemon-reload) echo daemon-reload >> "$(dirname "$0")/svc-log" ;;')
    env.systemctl.write_text(text)
    return d / "30-listen-lan.conf"


def svc_log(env: Env) -> str:
    p = env.bin / "svc-log"
    return p.read_text() if p.exists() else ""


def backups(env: Env):
    return sorted(b for b in (env.root / "opt/vaultplay-backups").iterdir() if b.name.startswith("pre-v"))


# ---------------------------------------------------------------- M2 / I2

def test_deploy_rewrites_lan_dropin_to_loopback_and_reloads(env: Env):
    dropin = add_systemd(env)
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    text = dropin.read_text()
    assert not [l for l in text.splitlines() if "0.0.0.0" in l and not l.startswith("#")]
    assert "--listen 127.0.0.1 --port 8095" in text
    assert "VAULTPLAY_BIND_HOST=127.0.0.1" in text
    assert "VAULTPLAY_COOKIE_SECURE=auto" in text
    assert stat.S_IMODE(dropin.stat().st_mode) == 0o644
    assert "daemon-reload" in svc_log(env)
    assert "VAULTPLAY_TRUST_CF_IP=1 confirmed" in r.stdout
    saved = backups(env)[0] / "kp-deploy-30-listen-lan.conf"
    assert saved.read_text() == DROPIN_LAN
    assert not (env.live / "kp-deploy-30-listen-lan.conf").exists()


def test_rollback_restores_old_dropin(env: Env):
    dropin = add_systemd(env)
    (env.live / ".health-bad").write_text("")
    r = env.run()
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    assert dropin.read_text() == DROPIN_LAN
    assert svc_log(env).count("daemon-reload") >= 2


def test_deploy_refuses_when_trust_cf_ip_is_off(env: Env):
    dropin = add_systemd(env, unit=UNIT_TRUST.replace("VAULTPLAY_TRUST_CF_IP=1", "VAULTPLAY_TRUST_CF_IP=0"))
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert "VAULTPLAY_TRUST_CF_IP is not enabled" in r.stdout
    assert snapshot(env.live) == before
    assert dropin.read_text() == DROPIN_LAN
    assert (env.bin / "svc-state").read_text().strip() == "active"


def test_later_dropin_can_unset_trust_cf_ip(tmp_path):
    d = load_deploy()
    dropdir = tmp_path / "etc/systemd/system/vaultplay.service.d"
    dropdir.mkdir(parents=True)
    (tmp_path / "etc/systemd/system/vaultplay.service").write_text(UNIT_TRUST)
    assert d.trust_cf_ip_enabled(tmp_path) is True
    (dropdir / "50-x.conf").write_text("[Service]\nUnsetEnvironment=VAULTPLAY_TRUST_CF_IP\n")
    assert d.trust_cf_ip_enabled(tmp_path) is False
    with pytest.raises(d.DeployError, match="cannot verify VAULTPLAY_TRUST_CF_IP"):
        d.trust_cf_ip_enabled(tmp_path / "nowhere")


def test_dropin_rewrite_variants():
    d = load_deploy()
    for src in ("ExecStart=/x/python -m app --listen\n",
                "ExecStart=/x/python -m app --listen=0.0.0.0 --port 8095\n",
                "ExecStart=/x/uvicorn app --host 0.0.0.0 --port 8095\n"):
        out = d.rewrite_dropin_loopback(src)
        assert not d.dropin_binds_all_interfaces(out), out
        assert "127.0.0.1" in out
    already = "ExecStart=/x/python -m app --listen 127.0.0.1 --port 8095\n"
    assert d.rewrite_dropin_loopback(already) == already


# ---------------------------------------------------------------- M3

def _with_deleted_file(env: Env) -> None:
    """Previous release had tools/old_tool.py; the new release does not ship it."""
    (env.live / "tools").mkdir()
    (env.live / "tools/old_tool.py").write_text("OLD TOOL\n")
    prev = env.pkgdir / "kp100-installed-manifest.sha"
    prev.write_text(prev.read_text() + f"{sha(b'OLD TOOL\n')}  tools/old_tool.py\n")
    cfg_path = env.pkgdir / "kp101-deploy.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["previous_manifest_sha256"] = sha(prev.read_bytes())
    cfg_path.write_text(json.dumps(cfg))


def test_files_deleted_since_previous_release_are_removed(env: Env):
    _with_deleted_file(env)
    (env.live / "user-extra.txt").write_text("not part of any release\n")
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (env.live / "tools/old_tool.py").exists()
    assert (env.live / "user-extra.txt").exists(), "files outside the manifests are left alone"
    assert "tools/old_tool.py" in r.stdout


def test_rollback_restores_files_deleted_by_deploy(env: Env):
    _with_deleted_file(env)
    (env.live / ".health-bad").write_text("")  # before the snapshot: creating it changes the root mtime
    before = snapshot(env.live)
    r = env.run()
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    after = snapshot(env.live)
    assert_rolled_back(before, after)
    assert (env.live / "tools/old_tool.py").read_text() == "OLD TOOL\n"


# ---------------------------------------------------------------- L1

def test_package_built_with_skipped_checks_is_refused(env: Env):
    cfg_path = env.pkgdir / "kp101-deploy.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["checks_skipped"] = ["gate"]
    cfg_path.write_text(json.dumps(cfg))
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert "skipped checks" in r.stdout
    assert snapshot(env.live) == before
    r2 = env.run("--allow-unchecked-package")
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "WARNING: deploying a package built with skipped checks" in r2.stdout


# ---------------------------------------------------------------- L2

def test_pillow_minor_upgrade_is_not_skipped(env: Env):
    env.wheel("pillow-13.1.0-py3-none-any.whl")
    env.wheel("pillow-13.0.0-py3-none-any.whl")
    fake = env.live / ".venv/bin/python"
    fake.write_text(fake.read_text().replace("echo 11.3.0", "echo 13.0.0"))
    r = env.run("--pillow-target", "13.1.0", *env.wheel_sha_args())
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Pillow==13.1.0" in env.pip_calls()


def test_pillow_version_compare_uses_every_part():
    d = load_deploy()
    assert d.pillow_upgrade_needed("13.0.0", "13.1.0")
    assert d.pillow_upgrade_needed("13.0.1", "13.0.2")
    assert d.pillow_upgrade_needed("11.3.0", "13.0.0")
    assert not d.pillow_upgrade_needed("13.1.0", "13.0.0")
    assert not d.pillow_upgrade_needed("13.0", "13.0.0")


# ---------------------------------------------------------------- L3

def test_state_dir_is_private_and_manifest_copy_matches_verified_bytes(env: Env):
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    states = list(env.state.glob("kp-deploy-state-*"))
    assert len(states) == 1
    assert stat.S_IMODE(states[0].stat().st_mode) == 0o700
    assert (states[0] / "kp-deploy-installed-manifest.sha").read_bytes() == (env.pkgdir / "kp101-stage-manifest.sha").read_bytes()
    assert not list(env.live.rglob(".kp-deploy-*.tmp"))


def test_counts_helper_requires_matching_hash(env: Env, tmp_path):
    helper = tmp_path / "counts.py"
    helper.write_text("import sys\nprint('{}')\n")
    before = snapshot(env.live)
    r = env.run("--counts-helper", str(helper))
    assert r.returncode != 0 and "--counts-helper-sha256" in (r.stdout + r.stderr)
    r = env.run("--counts-helper", str(helper), "--counts-helper-sha256", "0" * 64)
    assert r.returncode != 0 and "counts helper checksum mismatch" in (r.stdout + r.stderr)
    assert snapshot(env.live) == before
    r = env.run("--counts-helper", str(helper), "--counts-helper-sha256", sha(helper.read_bytes()))
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------- I1

def test_second_deploy_is_refused_while_lock_is_held(env: Env):
    lock_dir = env.root / f"tmp/.kp-deploy-lock-{os.getuid()}"
    lock_dir.mkdir(mode=0o700, exist_ok=True)
    lock = lock_dir / "kp-deploy.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        before = snapshot(env.live)
        r = env.run()
        assert r.returncode != 0
        assert "lock held" in (r.stdout + r.stderr)
        assert snapshot(env.live) == before
    finally:
        os.close(fd)


def test_recovery_rollback_restores_interrupted_deploy(env: Env):
    dropin = add_systemd(env)
    _with_deleted_file(env)
    before = snapshot(env.live)
    before_dropin = dropin.read_bytes()
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    # Simulate a crash after install: half-written temp file and the service stopped.
    (env.live / "app/.kp-deploy-abc.tmp").write_text("partial")
    (env.bin / "svc-state").write_text("inactive\n")
    backup = backups(env)[0]
    r2 = env.run("--rollback", str(backup))
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "RECOVERY ROLLBACK OK" in r2.stdout
    assert_rolled_back(before, snapshot(env.live))
    assert dropin.read_bytes() == before_dropin
    assert (env.bin / "svc-state").read_text().strip() == "active"


def test_recovery_refuses_backup_outside_backup_root(env: Env, tmp_path):
    other = tmp_path / "pre-v1.0.1-elsewhere"
    other.mkdir()
    r = env.run("--rollback", str(other))
    assert r.returncode != 0
    assert "--rollback must name" in (r.stdout + r.stderr)
