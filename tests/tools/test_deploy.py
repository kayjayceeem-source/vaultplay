"""Tests for scripts/deploy.py on a fake installation inside a temp dir.

No live server, no sudo, no systemd: service control and health checks are
small mock commands. Waits are on real state (process exit), never fixed sleeps.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
DEPLOY = REPO / "scripts" / "deploy.py"
HELPER = Path("/workspace/kp173-deploy/final-18cf50c/predeploy_backup.py")
PY = sys.executable


def choose_rsync() -> tuple[str, str]:
    """Prefer the real rsync; use the stand-in only when rsync is not installed."""
    real = shutil.which("rsync")
    if real:
        v = subprocess.run([real, "--version"], capture_output=True, text=True, check=True).stdout.splitlines()[0]
        return real, f"real rsync: {real} ({v.strip()})"
    return str(Path(__file__).with_name("rsync_shim.py")), "fallback rsync shim (rsync not installed)"


RSYNC, RSYNC_DESC = choose_rsync()


pytestmark = pytest.mark.skipif(not HELPER.exists(), reason="predeploy_backup helper not on this box")

SYSTEMCTL = '''#!/bin/sh
# mock systemctl: state file next to the script
S="$(dirname "$0")/svc-state"
case "$1" in
  show) echo "1min 30s" ;;
  is-active) cat "$S" ;;
  stop) echo inactive > "$S" ;;
  start) echo active > "$S"; echo started >> "$(dirname "$0")/svc-log" ;;
esac
'''

HEALTH = '''#!/bin/sh
# mock health: reports the VERSION file of the fake live tree, unless marked bad
L="$1"
if [ -f "$L/.health-bad" ] && [ "$(cat "$L/VERSION")" = "1.0.1" ]; then
  echo '{"ok": false}'
  exit 0
fi
printf '{"ok": true, "version": "%s"}\\n' "$(cat "$L/VERSION")"
'''

FAKE_PY = '''#!/bin/sh
# fake app python: reports an old Pillow, logs pip calls, never touches the network
D="$(dirname "$0")"
if [ "$1" = "-c" ]; then echo 11.3.0; exit 0; fi
echo "$@" >> "$D/pip-calls"
exit 0
'''

OLD = {
    "VERSION": "1.0.0\n",
    "app/a.py": "A = 1\n",
    "app/same.py": "S = 1\n",
    "README.md": "old readme\n",
}
NEW = {
    "VERSION": "1.0.1\n",
    "app/a.py": "A = 2\n",
    "app/same.py": "S = 1\n",
    "app/new.py": "N = 1\n",
    "README.md": "new readme\n",
}


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def make_archives(files: dict[str, str]) -> tuple[bytes, bytes]:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as t:
        for name in sorted(files):
            data = files[name].encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            t.addfile(info, io.BytesIO(data))
    raw_b = raw.getvalue()
    return raw_b, gzip.compress(raw_b, mtime=0)


def snapshot(root: Path) -> dict[str, tuple]:
    out = {}
    for p in [root, *sorted(root.rglob("*"))]:
        rel = "." if p == root else p.relative_to(root).as_posix()
        if rel == ".venv/bin/pip-calls":  # log written by the fake pip, not app state
            continue
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode):
            out[rel] = ("link", os.readlink(p), st.st_mtime_ns)
        elif stat.S_ISDIR(st.st_mode):
            out[rel] = ("dir", stat.S_IMODE(st.st_mode), st.st_mtime_ns)
        else:
            out[rel] = ("file", stat.S_IMODE(st.st_mode), sha(p.read_bytes()), st.st_mtime_ns)
    return out


def set_old_mtimes(root: Path) -> None:
    """Give every entry a distinct past mtime so a rollback that does not restore times is visible."""
    for i, p in enumerate([*reversed(sorted(root.rglob("*"))), root]):
        t = 1_700_000_000_000_000_000 + i * 1_000_000_000
        os.utime(p, ns=(t, t), follow_symlinks=False)


def add_symlinks(env) -> None:
    (env.live / "app/link-a.py").symlink_to("a.py")
    (env.live / "broken-link").symlink_to("missing-target")
    (env.live / "ytdlp-venv/bin/python3").symlink_to("/usr/bin/python3")
    (env.live / "app/run.sh").write_text("#!/bin/sh\n")
    (env.live / "app/run.sh").chmod(0o750)


def assert_rolled_back(before: dict, after: dict) -> None:
    """Assert restored content, permissions, symlinks and mtimes."""
    assert set(after) == set(before), f"{RSYNC_DESC}: missing={set(before) - set(after)} extra={set(after) - set(before)}"
    real = RSYNC_DESC.startswith("real")
    diff = {}
    for k, b in before.items():
        a = after[k]
        b2, a2 = list(b), list(a)
        if b[0] == "link" and not real:
            # the fallback shim (only used when rsync is absent) does not restore symlink mtimes
            b2[-1] = a2[-1]
        if b2 != a2:
            diff[k] = (b, a)
    assert not diff, f"{RSYNC_DESC}: {diff}"


class Env:
    def __init__(self, tmp: Path):
        self.root = tmp / "root"
        self.live = self.root / "opt/vaultplay"
        self.db = self.root / "mnt/db/vaultplay.db"
        self.state = self.root / "tmp"
        self.wheels = self.root / "tmp/kp-wheels"
        self.bin = tmp / "bin"
        self.pkgdir = tmp / "pkg"
        for d in (self.live, self.db.parent, self.state, self.wheels, self.bin, self.pkgdir,
                  self.root / "opt/vaultplay-backups"):
            d.mkdir(parents=True, exist_ok=True)
        for name, text in OLD.items():
            p = self.live / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        unit = self.root / "etc/systemd/system/vaultplay.service"
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Service]\nEnvironment=VAULTPLAY_TRUST_CF_IP=1\n")
        (self.live / ".env").write_text("FAKE_SECRET=not-real\n")
        (self.live / "ytdlp-venv/bin").mkdir(parents=True)
        pip = self.live / "ytdlp-venv/bin/pip"
        pip.write_text("#!/bin/sh\necho fake-freeze\n")
        pip.chmod(0o755)
        (self.live / ".venv/bin").mkdir(parents=True)
        fpy = self.live / ".venv/bin/python"
        fpy.write_text(FAKE_PY)
        fpy.chmod(0o755)
        con = sqlite3.connect(self.db)
        con.execute("create table t(x)")
        con.execute("insert into t values (1)")
        con.commit()
        con.close()
        self.systemctl = self.bin / "systemctl"
        self.systemctl.write_text(SYSTEMCTL)
        self.systemctl.chmod(0o755)
        (self.bin / "svc-state").write_text("active\n")
        self.health = self.bin / "health"
        self.health.write_text(HEALTH.replace('L="$1"', f'L="{self.live}"'))
        self.health.chmod(0o755)
        self.write_package(NEW)

    def write_package(self, files: dict[str, str]) -> None:
        raw, gz = make_archives(files)
        (self.pkgdir / "keepplay-v1.0.1-src.tar").write_bytes(raw)
        (self.pkgdir / "keepplay-v1.0.1.tar.gz").write_bytes(gz)
        man = "".join(f"{sha(files[n].encode())}  {n}\n" for n in sorted(files))
        (self.pkgdir / "kp101-stage-manifest.sha").write_text(man)
        prev = "".join(f"{sha((self.live / n).read_bytes())}  {n}\n" for n in sorted(OLD))
        (self.pkgdir / "kp100-installed-manifest.sha").write_text(prev)
        (self.pkgdir / "kp101-new-files.txt").write_text("app/new.py\n")
        cfg = {
            "format": "keepplay-deploy-config/1",
            "version": "1.0.1",
            "package": "keepplay-v1.0.1.tar.gz",
            "package_sha256": sha(gz),
            "archive": "keepplay-v1.0.1-src.tar",
            "archive_sha256": sha(raw),
            "manifest": "kp101-stage-manifest.sha",
            "manifest_sha256": sha(man.encode()),
            "new_files": "kp101-new-files.txt",
            "new_files_sha256": sha(b"app/new.py\n"),
            "previous_manifest": "kp100-installed-manifest.sha",
            "previous_manifest_sha256": sha(prev.encode()),
        }
        (self.pkgdir / "kp101-deploy.json").write_text(json.dumps(cfg, indent=2))

    def refresh_config_hashes(self) -> None:
        cfg = json.loads((self.pkgdir / "kp101-deploy.json").read_text())
        for fk, hk in (("manifest", "manifest_sha256"), ("new_files", "new_files_sha256")):
            cfg[hk] = sha((self.pkgdir / cfg[fk]).read_bytes())
        (self.pkgdir / "kp101-deploy.json").write_text(json.dumps(cfg, indent=2))

    def run(self, *extra: str, deploy: Path = DEPLOY) -> subprocess.CompletedProcess:
        cmd = [PY, str(deploy), "--config", str(self.pkgdir / "kp101-deploy.json"),
               "--root", str(self.root), "--db", str(self.db),
               "--backup-helper", str(HELPER), "--backup-helper-sha256", sha(HELPER.read_bytes()),
               "--from-version", "1.0.0", "--no-sudo",
               "--systemctl", str(self.systemctl), "--rsync", RSYNC, "--health-cmd", str(self.health),
               "--settle-seconds", "0", "--health-wait", "0", *extra]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120)

    def pillow_args(self) -> list[str]:
        return ["--pillow-target", "13.0.0"]

    def wheel(self, name: str) -> None:
        (self.wheels / name).write_bytes(b"wheel-" + name.encode())

    def wheel_sha_args(self) -> list[str]:
        out = []
        for p in sorted(self.wheels.glob("*.whl")):
            out += ["--pillow-wheel-sha", f"{p.name}={sha(p.read_bytes())}"]
        return out

    def pip_calls(self) -> str:
        p = self.live / ".venv/bin/pip-calls"
        return p.read_text() if p.exists() else ""


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return Env(tmp_path)


def test_happy_deploy(env: Env):
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DEPLOY INSTALLED" in r.stdout
    for name, text in NEW.items():
        assert (env.live / name).read_text() == text
    assert (env.live / ".env").read_text() == "FAKE_SECRET=not-real\n"
    assert (env.bin / "svc-state").read_text().strip() == "active"
    assert not list(env.state.glob("kp-deploy-stage-*"))


@pytest.mark.parametrize("target", ["keepplay-v1.0.1.tar.gz", "kp101-stage-manifest.sha",
                                    "kp101-new-files.txt", "kp100-installed-manifest.sha",
                                    "keepplay-v1.0.1-src.tar"])
def test_sha_mismatch_aborts_before_touching_live(env: Env, target: str):
    p = env.pkgdir / target
    p.write_bytes(p.read_bytes() + b"\n")
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert "mismatch" in r.stdout or "rejected" in r.stdout
    assert snapshot(env.live) == before
    assert (env.bin / "svc-state").read_text().strip() == "active"
    assert not (env.bin / "svc-log").exists()


def test_manifest_changed_together_with_package_is_caught_by_config(env: Env):
    # D1: stage file and manifest line changed together; config pins manifest hash.
    m = env.pkgdir / "kp101-stage-manifest.sha"
    m.write_text(m.read_text().replace(sha(b"A = 2\n"), sha(b"A = 3\n")))
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert snapshot(env.live) == before


def test_package_content_not_matching_manifest_aborts(env: Env):
    # package + its hash updated, but manifest still describes the old content
    files = dict(NEW, **{"app/a.py": "A = 3\n"})
    raw, gz = make_archives(files)
    (env.pkgdir / "keepplay-v1.0.1-src.tar").write_bytes(raw)
    (env.pkgdir / "keepplay-v1.0.1.tar.gz").write_bytes(gz)
    cfg = json.loads((env.pkgdir / "kp101-deploy.json").read_text())
    cfg["package_sha256"] = sha(gz)
    cfg["archive_sha256"] = sha(raw)
    (env.pkgdir / "kp101-deploy.json").write_text(json.dumps(cfg))
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert "does not match manifest" in r.stdout
    assert snapshot(env.live) == before


@pytest.mark.parametrize("wheels", [[], ["pillow-13.0.0-py3-none-any.whl"],
                                    ["pillow-13.0.0-a-py3-none-any.whl", "pillow-13.0.0-b-py3-none-any.whl",
                                     "pillow-11.3.0-py3-none-any.whl"],
                                    ["pillow-13.0.0-py3-none-any.whl", "pillow-11.3.0-a-py3-none-any.whl",
                                     "pillow-11.3.0-b-py3-none-any.whl"]])
def test_wheel_count_not_one_aborts_without_download(env: Env, wheels: list[str]):
    for w in wheels:
        env.wheel(w)
    before = snapshot(env.live)
    r = env.run(*env.pillow_args(), *env.wheel_sha_args())
    assert r.returncode != 0
    assert "exactly one" in r.stdout
    assert "download" not in env.pip_calls()
    assert "install" not in env.pip_calls()
    assert snapshot(env.live) == before


def test_exactly_one_wheel_each_installs_from_local_only(env: Env):
    env.wheel("pillow-13.0.0-py3-none-any.whl")
    env.wheel("pillow-11.3.0-py3-none-any.whl")
    r = env.run(*env.pillow_args(), *env.wheel_sha_args())
    assert r.returncode == 0, r.stdout + r.stderr
    calls = env.pip_calls()
    assert "install" in calls and "--no-index" in calls and "download" not in calls


def test_wheel_hash_mismatch_aborts(env: Env):
    env.wheel("pillow-13.0.0-py3-none-any.whl")
    env.wheel("pillow-11.3.0-py3-none-any.whl")
    r = env.run(*env.pillow_args(), "--pillow-wheel-sha", "pillow-13.0.0-py3-none-any.whl=" + "0" * 64)
    assert r.returncode != 0
    assert "wheel checksum mismatch" in r.stdout
    assert env.pip_calls() == ""


def test_deploy_then_failed_health_rolls_back_byte_identically(env: Env):
    (env.live / ".health-bad").write_text("")
    add_symlinks(env)
    files = dict(NEW, **{"app/run.sh": "changed executable\n"})
    env.write_package(files)
    set_old_mtimes(env.live)
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert "health check failed" in r.stdout
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    assert_rolled_back(before, snapshot(env.live))
    assert not (env.live / "app/new.py").exists()
    assert (env.bin / "svc-state").read_text().strip() == "active"


def test_rollback_restores_pillow_and_files(env: Env):
    env.wheel("pillow-13.0.0-py3-none-any.whl")
    env.wheel("pillow-11.3.0-py3-none-any.whl")
    (env.live / ".health-bad").write_text("")
    set_old_mtimes(env.live)
    before = snapshot(env.live)
    r = env.run(*env.pillow_args(), *env.wheel_sha_args())
    assert r.returncode != 0
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    assert "Pillow restored 11.3.0" in r.stdout
    calls = env.pip_calls()
    assert "Pillow==13.0.0" in calls and "--force-reinstall" in calls and "Pillow==11.3.0" in calls
    assert_rolled_back(before, snapshot(env.live))


def test_rsync_choice_prefers_real_and_falls_back_to_shim(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    path, desc = choose_rsync()
    assert path == str(Path(__file__).with_name("rsync_shim.py"))
    assert "fallback" in desc
    monkeypatch.undo()
    if shutil.which("rsync"):
        assert choose_rsync()[0] == shutil.which("rsync") == RSYNC


def test_secret_left_out_of_backup_survives_rollback(env: Env):
    (env.live / ".health-bad").write_text("")
    root_mode = stat.S_IMODE(env.live.stat().st_mode)
    r = env.run()
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    assert (env.live / "README.md").read_text() == OLD["README.md"]
    assert stat.S_IMODE(env.live.stat().st_mode) == root_mode
    assert (env.live / ".env").read_text() == "FAKE_SECRET=not-real\n"
    backups = [b for b in (env.root / "opt/vaultplay-backups").iterdir() ]
    assert len(backups) == 1
    assert not (backups[0] / ".env").exists()
    assert stat.S_IMODE(backups[0].stat().st_mode) == 0o700


def test_rollback_restores_same_size_file_with_same_mtime(env: Env):
    """Force README.md to have the same size and mtime as its backup right before rollback."""
    (env.live / ".health-bad").write_text("")
    root_before = env.live.stat()
    wrapper = env.bin / "rsync-align"
    wrapper.write_text(
        "#!" + PY + "\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "src, dst = Path(sys.argv[-2]), Path(sys.argv[-1])\n"
        "if src.resolve() != Path(" + repr(str(env.live)) + ").resolve():\n"
        "    sb, db = src / 'README.md', dst / 'README.md'\n"
        "    if sb.exists() and db.exists():\n"
        "        st = sb.stat()\n"
        "        os.utime(db, ns=(st.st_atime_ns, st.st_mtime_ns))\n"
        "        Path(" + repr(str(env.bin / "aligned")) + ").write_text(db.read_text())\n"
        "sys.exit(subprocess.run([" + repr(RSYNC) + ", *sys.argv[1:]]).returncode)\n"
    )
    wrapper.chmod(0o755)
    r = env.run("--rsync", str(wrapper))
    assert (env.bin / "aligned").read_text() == NEW["README.md"]
    assert len(OLD["README.md"]) == len(NEW["README.md"])
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    assert (env.live / "README.md").read_text() == OLD["README.md"]
    root_after = env.live.stat()
    assert stat.S_IMODE(root_after.st_mode) == stat.S_IMODE(root_before.st_mode)
    assert root_after.st_mtime_ns == root_before.st_mtime_ns


def test_rollback_removes_empty_dirs_created_by_deploy(env: Env):
    """A new file in a new directory must not leave that directory behind after rollback."""
    kept_empty = env.live / "app/kept-empty"
    kept_empty.mkdir()
    files = dict(NEW, **{"app/static/ui-kit/bundle/ui-kit-motion.css": "/* motion */\n"})
    env.write_package(files)
    (env.pkgdir / "kp101-new-files.txt").write_text("app/new.py\napp/static/ui-kit/bundle/ui-kit-motion.css\n")
    cfg_path = env.pkgdir / "kp101-deploy.json"
    import json, hashlib
    cfg = json.loads(cfg_path.read_text())
    cfg["new_files_sha256"] = hashlib.sha256((env.pkgdir / "kp101-new-files.txt").read_bytes()).hexdigest()
    cfg_path.write_text(json.dumps(cfg, indent=2))
    (env.live / ".health-bad").write_text("")
    set_old_mtimes(env.live)
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode != 0
    assert "ROLLBACK OK" in r.stdout, r.stdout + r.stderr
    assert not (env.live / "app/static/ui-kit/bundle").exists()
    assert not (env.live / "app/static/ui-kit").exists()
    assert kept_empty.is_dir()
    assert_rolled_back(before, snapshot(env.live))


def test_recovery_rollback_removes_empty_dirs_created_by_deploy(env: Env):
    import hashlib
    import json
    files = dict(NEW, **{"app/static/ui-kit/bundle/ui-kit-motion.css": "/* motion */\n"})
    env.write_package(files)
    nf = env.pkgdir / "kp101-new-files.txt"
    nf.write_text("app/new.py\napp/static/ui-kit/bundle/ui-kit-motion.css\n")
    cfg_path = env.pkgdir / "kp101-deploy.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["new_files_sha256"] = hashlib.sha256(nf.read_bytes()).hexdigest()
    cfg_path.write_text(json.dumps(cfg, indent=2))
    before = snapshot(env.live)
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
    assert (env.live / "app/static/ui-kit/bundle").is_dir()
    backups = sorted((env.root / "opt/vaultplay-backups").glob("pre-v*"))
    r2 = env.run("--rollback", str(backups[-1]))
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert "RECOVERY ROLLBACK OK" in r2.stdout
    assert not (env.live / "app/static/ui-kit").exists()
    assert_rolled_back(before, snapshot(env.live))


def _load_module(path: Path, name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_rollback_dir_removal_does_not_follow_intermediate_symlink(tmp_path: Path):
    deploy = _load_module(DEPLOY, "deploy_symlink_test")
    live = tmp_path / "live"
    backup = tmp_path / "backup"
    outside = tmp_path / "outside"
    for d in (live, backup, outside / "sub", live / "normal" / "sub"):
        d.mkdir(parents=True, exist_ok=True)
    (live / "symparent").symlink_to(outside, target_is_directory=True)

    removed = deploy.remove_dirs_created_by_deploy(
        live, backup, ["symparent/sub/a.js", "normal/sub/b.js"]
    )
    assert (outside / "sub").is_dir()
    assert (live / "symparent").is_symlink()
    assert removed == ["normal/sub", "normal"]


@pytest.mark.parametrize("recovery", [False, True])
def test_backup_helper_hash_must_match_deploy_config(env: Env, recovery: bool):
    cfg_path = env.pkgdir / "kp101-deploy.json"
    extra = []
    if recovery:
        r = env.run()
        assert r.returncode == 0, r.stdout + r.stderr
        backups = sorted((env.root / "opt/vaultplay-backups").glob("pre-v*"))
        extra = ["--rollback", str(backups[-1])]
    cfg = json.loads(cfg_path.read_text())
    cfg["backup_helper_sha256"] = "0" * 64
    cfg_path.write_text(json.dumps(cfg, indent=2))
    before = snapshot(env.live)
    r = env.run(*extra)
    assert r.returncode != 0
    assert "differs from the deploy config" in r.stdout + r.stderr
    assert snapshot(env.live) == before


def test_matching_backup_helper_hash_in_config_allows_deploy(env: Env):
    cfg_path = env.pkgdir / "kp101-deploy.json"
    cfg = json.loads(cfg_path.read_text())
    cfg["backup_helper_sha256"] = hashlib.sha256(HELPER.read_bytes()).hexdigest()
    cfg_path.write_text(json.dumps(cfg, indent=2))
    r = env.run()
    assert r.returncode == 0, r.stdout + r.stderr
