"""Second delta review fixes: recover when no backup exists, restrict deletions,
and fail closed on unsafe systemd settings. Real rsync, fake installation only."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from test_deploy import HELPER, RSYNC, RSYNC_DESC, Env, env, sha, snapshot  # noqa: F401
from test_deploy_v180_fixes import DROPIN_LAN, UNIT_TRUST, add_systemd, backups, load_deploy, svc_log


@pytest.fixture(autouse=True)
def require_real_rsync():
    assert RSYNC_DESC.startswith("real rsync"), "these tests need the real rsync"


def deploy_args(e: Env, *extra: str) -> list[str]:
    return ["--config", str(e.pkgdir / "kp101-deploy.json"),
            "--root", str(e.root), "--db", str(e.db),
            "--backup-helper", str(HELPER), "--backup-helper-sha256", sha(HELPER.read_bytes()),
            "--from-version", "1.0.0", "--no-sudo",
            "--systemctl", str(e.systemctl), "--rsync", RSYNC, "--health-cmd", str(e.health),
            "--settle-seconds", "0", "--health-wait", "0", *extra]


def run_in_process(e: Env, d, *extra: str) -> int:
    opened_before = set(os.listdir("/proc/self/fd"))
    try:
        return d.main(deploy_args(e, *extra))
    finally:
        # main() relies on process exit to release its deploy lock.
        for fd in set(os.listdir("/proc/self/fd")) - opened_before:
            try:
                target = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if ".kp-deploy-lock-" in target:
                os.close(int(fd))


@pytest.mark.parametrize("failure", ["pillow", "backup-directory"])
def test_failure_after_stop_before_backup_restores_old_service(env: Env, monkeypatch, capsys, failure):
    dropin = add_systemd(env)
    env.wheel("pillow-13.1.0-py3-none-any.whl")
    env.wheel("pillow-13.0.0-py3-none-any.whl")
    fake = env.live / ".venv/bin/python"
    fake.write_text(fake.read_text().replace("echo 11.3.0", "echo 13.0.0"))
    d = load_deploy()
    injected = []
    real_run = d.run
    real_mkdir = Path.mkdir
    backup_root = env.root / "opt/vaultplay-backups"

    def run(cmd, **kw):
        result = real_run(cmd, **kw)
        if failure == "pillow" and "Pillow==13.1.0" in cmd:
            injected.append((env.bin / "svc-state").read_text().strip())
            raise subprocess.CalledProcessError(1, cmd)
        return result

    def mkdir(path, *args, **kw):
        if failure == "backup-directory" and path.parent == backup_root:
            injected.append((env.bin / "svc-state").read_text().strip())
            raise OSError("injected failure before backup")
        return real_mkdir(path, *args, **kw)

    monkeypatch.setattr(d, "run", run)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    rc = run_in_process(env, d, "--pillow-target", "13.1.0", *env.wheel_sha_args())
    out = capsys.readouterr().out
    assert injected == ["inactive"], out
    assert rc == 1
    assert backups(env) == []
    assert "Pillow==13.0.0" in env.pip_calls()
    assert "--force-reinstall" in env.pip_calls()
    assert "started" in svc_log(env)
    assert (env.bin / "svc-state").read_text().strip() == "active"
    assert (env.live / "VERSION").read_text().strip() == "1.0.0"
    assert dropin.read_text() == DROPIN_LAN
    assert "old service restored without code change" in out
    assert "ROLLBACK FAILED" not in out


# ---------------------------------------------------------------- R2

def add_previous_entries(e: Env, names: list[str]) -> None:
    prev = e.pkgdir / "kp100-installed-manifest.sha"
    with prev.open("a") as fh:
        for name in names:
            fh.write(f"{sha((e.live / name).read_bytes())}  {name}\n")
    cfg_path = e.pkgdir / "kp101-deploy.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["previous_manifest_sha256"] = sha(prev.read_bytes())
    cfg_path.write_text(json.dumps(cfg))


def put(path: Path, data: bytes = b"synthetic\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_malicious_manifest_deletes_only_obsolete_release_code(env: Env):
    protected = [
        "vaultplay.db", "user-data.txt", "data/upload.txt", "uploads/photo.jpg",
        "ytdlp-venv/bin/engine-data",
        "app/cache.db", "app/cache.db-wal", "app/cache.db3", "app/store.sqlite",
        "app/store.sqlite3-journal", "app/renamed-database",
        "app/data/user.txt", "tools/uploads/file.txt",
        "app/.env", "app/private.pem",
        "docs/runtime/package.py",
    ]
    deletable = [f"{prefix}/obsolete.py" for prefix in ("app", "scripts", "tools", "docs", "static", "deploy", "tests")]
    deletable.append("app/ytdlp_venv.py")
    for name in protected + deletable:
        put(env.live / name)
    (env.live / "app/renamed-database").write_bytes(b"SQLite format 3" + bytes([0]) + b"synthetic")
    (env.live / "docs/runtime/pyvenv.cfg").write_text("home = synthetic\n")
    # The backup omits some of these files and would stop the deploy earlier.
    # Check those directly; send the rest through a full deploy.
    omitted = ["vaultplay.db", "ytdlp-venv/bin/engine-data", "app/.env", "app/private.pem"]
    spec = importlib.util.spec_from_file_location("test_predeploy_backup", HELPER)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    assert load_deploy().remove_deleted_files(
        env.live, omitted, ("ytdlp-venv", ".venv"), secret_check=helper.is_secret) == []
    add_previous_entries(env, [n for n in protected if n not in omitted] + deletable)
    before = {name: (env.live / name).read_bytes() for name in protected}

    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert {name: (env.live / name).read_bytes() for name in protected} == before
    assert all(not (env.live / name).exists() for name in deletable)


@pytest.mark.parametrize("destination", ["outside", "inside"])
def test_malicious_manifest_never_deletes_through_symlinks(env: Env, tmp_path, destination):
    target_dir = tmp_path / "outside" if destination == "outside" else env.live / "ytdlp-venv/bin"
    victim = put(target_dir / "engine-data")
    (env.live / "app/alias").symlink_to(target_dir, target_is_directory=True)
    add_previous_entries(env, ["app/alias/engine-data"])

    r = env.run()
    assert r.returncode != 0, r.stdout + r.stderr
    assert "refusing to delete through a symlinked" in r.stdout
    assert victim.read_bytes() == b"synthetic\n"
    assert (env.live / "app/alias").is_symlink()
    assert (env.bin / "svc-state").read_text().strip() == "active"


def test_unsafe_manifest_paths_and_venvs_are_kept(tmp_path):
    d = load_deploy()
    live = tmp_path / "live"
    outside = put(tmp_path / "outside.py")
    names = [
        ".venv/lib/package.py", "app/.venv/lib/package.py", "app/venv/lib/package.py",
        "tools/ytdlp-venv.old/bin/x", "app/../../outside.py", "app/./same.py",
        "app//same.py", str(outside), "app/../outside.py",
    ]
    for name in names[:3] + names[3:4] + ["app/same.py"]:
        put(live / name)
    (live / "outside.py").write_text("keep\n")
    d.remove_deleted_files(live, names, ("ytdlp-venv", ".venv"))
    for name in (".venv/lib/package.py", "app/.venv/lib/package.py", "app/venv/lib/package.py",
                 "tools/ytdlp-venv.old/bin/x", "app/same.py", "outside.py"):
        assert (live / name).exists(), name
    assert outside.exists()

    final_link = live / "app/final-link.py"
    final_link.symlink_to(outside)
    d.remove_deleted_files(live, ["app/final-link.py"], ())
    assert outside.exists(), "removing an obsolete symlink must not delete its target"


# ---------------------------------------------------------------- R3

def record_stops(e: Env) -> None:
    e.systemctl.write_text(e.systemctl.read_text().replace(
        '  stop) echo inactive > "$S" ;;',
        '  stop) echo inactive > "$S"; echo stopped >> "$(dirname "$0")/svc-log" ;;'))


def assert_refused_before_stop(e: Env, message: str) -> None:
    before = snapshot(e.live)
    r = e.run()
    assert r.returncode != 0, r.stdout + r.stderr
    assert message in r.stdout, r.stdout + r.stderr
    assert "stopped" not in svc_log(e).splitlines()
    assert snapshot(e.live) == before
    assert backups(e) == []
    assert (e.bin / "svc-state").read_text().strip() == "active"


@pytest.mark.parametrize("setting", [
    "Environment=VAULTPLAY_BIND_HOST=0",
    "Environment=VAULTPLAY_BIND_HOST=0.0.0.0/::",
    "Environment=VAULTPLAY_BIND_HOST=[::]",
    'Environment="A=1" "VAULTPLAY_BIND_HOST=0.0.0.0"',
    "Environment=VAULTPLAY_LISTEN=::ffff:0.0.0.0",
    "ExecStart=/x/python -m app --listen 0 --port 8095",
    "ExecStart=/x/python -m app --listen=[::] --port 8095",
    'ExecStart=/x/python -m app "--listen" --port 8095',
    "ExecStart=/x/uvicorn app --host=0",
    "ExecStart=/x/uvicorn app --host 0.0.0.0/::",
    "Environment=VAULTPLAY_BIND_HOST=0.0.0.0:8095",
])
def test_unusual_listen_addresses_are_refused(env: Env, setting):
    dropin = add_systemd(env, dropin="[Service]\n" + setting + "\n")
    record_stops(env)
    before = dropin.read_bytes()
    assert_refused_before_stop(env, "unsafe or unsupported listen address")
    assert dropin.read_bytes() == before


@pytest.mark.parametrize("location,setting", [
    ("etc/systemd/system/vaultplay.service.d/10-early.conf", "Environment=VAULTPLAY_BIND_HOST=0.0.0.0"),
    ("etc/systemd/system/vaultplay.service.d/50-late.conf", "Environment=VAULTPLAY_HOST=127.0.0.1"),
    ("etc/systemd/system/vaultplay.service.d/50-late.conf", "ExecStart=/x/python -m app --listen [::]"),
    ("run/systemd/system/vaultplay.service.d/50-runtime.conf", "Environment=VAULTPLAY_LISTEN=0"),
    ("etc/systemd/system/service.d/50-all.conf", "Environment=A=1 VAULTPLAY_BIND_HOST=0.0.0.0"),
])
def test_extra_dropins_setting_listen_address_are_refused(env: Env, location, setting):
    dropin = add_systemd(env)
    record_stops(env)
    extra = put(env.root / location, ("[Service]\n" + setting + "\n").encode())
    assert_refused_before_stop(env, "extra drop-in")
    assert dropin.read_text() == DROPIN_LAN
    assert extra.exists()


def test_unrelated_extra_dropins_are_allowed(env: Env):
    dropin = add_systemd(env)
    put(dropin.parent / "10-other.conf", b"[Service]\nEnvironment=VAULTPLAY_BIND_PORT=8095\nEnvironment=A=1 B=2\n")
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--listen 127.0.0.1" in dropin.read_text()


@pytest.mark.parametrize("kind", ["managed", "dangling", "extra", "directory"])
def test_symlinked_dropins_are_refused(env: Env, tmp_path, kind):
    dropin = add_systemd(env)
    record_stops(env)
    outside = put(tmp_path / "external.conf", DROPIN_LAN.encode())
    if kind in ("managed", "dangling"):
        dropin.unlink()
        link = dropin
        link.symlink_to(outside if kind == "managed" else tmp_path / "missing.conf")
    elif kind == "extra":
        link = dropin.parent / "50-extra.conf"
        link.symlink_to(outside)
    else:
        moved = tmp_path / "external-dropins"
        dropin.parent.rename(moved)
        link = dropin.parent
        link.symlink_to(moved, target_is_directory=True)
    target = os.readlink(link)
    assert_refused_before_stop(env, "refusing symlinked systemd configuration")
    assert link.is_symlink() and os.readlink(link) == target
    assert outside.read_text() == DROPIN_LAN


def test_missing_main_dropin_does_not_allow_exposed_unit(env: Env):
    add_systemd(env, unit=UNIT_TRUST + "ExecStart=/x/uvicorn app --host [::]\n", dropin=None)
    record_stops(env)
    assert_refused_before_stop(env, "unsafe or unsupported listen address")


# ---------------------------------------------------------------- R4

@pytest.mark.parametrize("kind", ["missing", "missing-with-dropin", "unreadable", "directory", "unreadable-dropin"])
def test_unverifiable_trust_cf_ip_refuses_deploy(env: Env, kind):
    add_systemd(env)
    record_stops(env)
    unit = env.root / "etc/systemd/system/vaultplay.service"
    restricted = None
    if kind == "missing":
        import shutil
        unit.unlink()
        shutil.rmtree(unit.parent / "vaultplay.service.d")
    elif kind == "missing-with-dropin":
        unit.unlink()
        put(unit.parent / "vaultplay.service.d/50-trust.conf", b"[Service]\nEnvironment=VAULTPLAY_TRUST_CF_IP=1\n")
    elif kind == "directory":
        unit.unlink()
        unit.mkdir()
    else:
        if os.geteuid() == 0:
            pytest.skip("root can read files regardless of mode")
        restricted = unit if kind == "unreadable" else put(
            unit.parent / "vaultplay.service.d/50-other.conf", b"[Service]\nNice=1\n")
        restricted.chmod(0)
    try:
        assert_refused_before_stop(env, "cannot verify VAULTPLAY_TRUST_CF_IP")
    finally:
        if restricted is not None:
            restricted.chmod(0o644)
