"""Second delta review fixes: recover when no backup exists, restrict deletions,
and fail closed on unsafe systemd settings. Real rsync, fake installation only."""
from __future__ import annotations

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
