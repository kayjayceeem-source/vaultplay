"""Second delta review fixes: recover when no backup exists, restrict deletions,
and fail closed on unsafe systemd settings. Real rsync, fake installation only."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

from test_deploy import HELPER, RSYNC, RSYNC_DESC, Env, env, sha  # noqa: F401
from test_deploy_v180_fixes import DROPIN_LAN, add_systemd, backups, load_deploy, svc_log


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
