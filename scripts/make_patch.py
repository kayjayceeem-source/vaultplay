#!/usr/bin/env python3
"""One-command patch packaging for KeepPlay (v1.8 patch flow). Local/mock only; never deploys.

    python scripts/make_patch.py --out /tmp/kp-patch [--base REF] [--previous-manifest FILE]

Steps (stops at the first failure):
  1. gates: pip-audit ignore-list format, gitleaks (source tree), pip-audit
     (deploy/pip-audit-gate.sh rules and ignore list)
  2. related tests: tools/affected_tests.py
  3. package, byte-compatible with the v1.7.3 release process:
       keepplay-v<VERSION>.tar.gz        git archive --format=tar.gz (gzip -n)
       keepplay-v<VERSION>-src.tar       git archive --format=tar
       kp<VER>-stage-manifest.sha        "<sha256>  <path>" per file, tar order
       kp<VER>-new-files.txt             files not in --previous-manifest
       SHA256SUMS                        package sha256 and raw-archive sha256 ("two sha256")
       kp<VER>-deploy.json               deploy config: hashes + manifest paths (hacker D1)
  4. self-check: re-hash every output and compare the manifest with the package

Files marked export-ignore in .gitattributes (tests and the hands-on checker)
remain in git but are omitted from both release archives and the install manifest.

The packaged content is the working tree (tracked + untracked, .gitignore
respected), written through a temporary git index, so an uncommitted fix is
packaged as-is. When the tree equals HEAD's tree the archive is built from the
commit, which reproduces the release bytes exactly (pax comment = commit id).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAG = "[make_patch]"


class StepError(RuntimeError):
    pass


def log(*a: object) -> None:
    print(TAG, *a, flush=True)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    return sha256_bytes(p.read_bytes())


def git(root: Path, *args: str, env: dict | None = None, binary: bool = False):
    r = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, env=env, check=False)
    if r.returncode != 0:
        raise StepError(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout if binary else r.stdout.decode()


# ------------------------------------------------------------------ gates

VULN_ID = re.compile(r"^(CVE-\d{4}-\d{4,}|GHSA-[23456789cfghjmpqrvwx]{4}-[23456789cfghjmpqrvwx]{4}-[23456789cfghjmpqrvwx]{4}|PYSEC-\d{4}-\d+|OSV-\S+|PYSEC-\S+)$")


def validate_ignore_list(path: Path) -> list[str]:
    """deploy/pip-audit-ignore.txt: one vulnerability id per line, optional
    trailing '# comment', blank lines and '#' comment lines allowed.
    The gate passes the first word of each line to --ignore-vuln, so a malformed
    line would silently ignore nothing (or the wrong thing)."""
    if not path.exists():
        raise StepError(f"pip-audit ignore list missing: {path}")
    ids: list[str] = []
    errors: list[str] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        parts = s.split()
        vid = parts[0]
        if len(parts) > 1 and not parts[1].startswith("#"):
            errors.append(f"line {n}: unexpected text after id (comments must start with '#')")
        elif not VULN_ID.match(vid):
            errors.append(f"line {n}: not a vulnerability id: {vid!r}")
        elif vid in ids:
            errors.append(f"line {n}: duplicate id {vid}")
        elif len(parts) < 2 or not s.split('#', 1)[1].strip():
            # N4: every exception needs a written reason, so stale ignores get re-checked.
            errors.append(f"line {n}: {vid} has no reason comment (add '# why this is ignored')")
        else:
            ids.append(vid)
    if errors:
        raise StepError(f"invalid {path.name}: " + "; ".join(errors))
    return ids


def find_gitleaks() -> str | None:
    """L4: only $GITLEAKS or PATH. No fallback to a world-writable /tmp location."""
    return os.environ.get("GITLEAKS") or shutil.which("gitleaks")


def find_pip_audit() -> str | None:
    return os.environ.get("PIP_AUDIT") or shutil.which("pip-audit")


def _gitleaks(args: list[str], what: str) -> None:
    gl = find_gitleaks()
    if not gl:
        raise StepError("gitleaks not found ($GITLEAKS or PATH); install it or use --skip-gate for tool tests only")
    try:
        r = subprocess.run([gl, *args, "--redact", "--exit-code", "1"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    except OSError as e:
        raise StepError(f"gitleaks could not be started ({gl}): {e}")
    if r.returncode != 0:
        raise StepError(f"gitleaks found potential secrets in {what} (exit {r.returncode}):\n{r.stdout[-2000:]}\n{r.stderr[-2000:]}")


def run_gitleaks(src_dir: Path) -> None:
    """Scan the full source snapshot (catches uncommitted content)."""
    _gitleaks(["detect", "--no-git", "--source", str(src_dir)], "packaged tree")
    log("gitleaks clean (source tree)")


def run_gitleaks_history(root: Path, base: str | None) -> None:
    """L4: scan git history. With --base REF, the commits REF..HEAD; otherwise every commit of HEAD."""
    log_opts = f"{base}..HEAD" if base else "HEAD"
    _gitleaks(["detect", "--source", str(root), f"--log-opts={log_opts}"], f"git history {log_opts}")
    log(f"gitleaks clean (git history {log_opts})")


def run_pip_audit(root: Path, ignore_ids: list[str]) -> None:
    audit = find_pip_audit()
    if not audit:
        raise StepError("pip-audit not found (PATH or $PIP_AUDIT); install it or use --skip-gate for tool tests only")
    reqs = [root / "requirements.txt"]
    if not reqs[0].exists():
        raise StepError("requirements.txt missing")
    if (root / "requirements-ai.txt").exists():
        reqs.append(root / "requirements-ai.txt")  # N4: optional AI extras are audited too
    for req in reqs:
        args = [audit, "-r", str(req), "--progress-spinner", "off", "--desc", "off"]
        for vid in ignore_ids:
            args += ["--ignore-vuln", vid]
        try:
            r = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        except OSError as e:
            raise StepError(f"pip-audit could not be started ({audit}): {e}")
        if r.returncode != 0:
            raise StepError(f"pip-audit failed for {req.name} (exit {r.returncode}):\n{r.stdout[-3000:]}\n{r.stderr[-2000:]}")
        log(f"pip-audit clean for {req.name} (ignored: {', '.join(ignore_ids) or 'none'})")


# ------------------------------------------------------------------ snapshot

def snapshot(root: Path) -> dict:
    """Write the working tree to a tree object via a temporary index."""
    head = git(root, "rev-parse", "HEAD").strip()
    head_tree = git(root, "rev-parse", "HEAD^{tree}").strip()
    tmp = Path(tempfile.mkdtemp(prefix="kp-patch-index-"))
    try:
        env = dict(os.environ, GIT_INDEX_FILE=str(tmp / "index"))
        git(root, "read-tree", "HEAD", env=env)
        git(root, "add", "-A", "--", ".", env=env)
        tree = git(root, "write-tree", env=env).strip()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"head": head, "tree": tree, "clean": tree == head_tree}


def archive(root: Path, snap: dict, fmt: str) -> bytes:
    gz = ["-c", "tar.tar.gz.command=gzip -n"] if fmt == "tar.gz" else []
    if snap["clean"]:
        target = snap["head"]
        extra: list[str] = []
    else:
        target = snap["tree"]
        ct = git(root, "log", "-1", "--format=%ct", "HEAD").strip()
        extra = [f"--mtime=@{ct}"]
    return git(root, *gz, "archive", f"--format={fmt}", *extra, target, binary=True)


def changed_since(root: Path, base: str | None, snap: dict) -> list[str]:
    ref = base or "HEAD"
    out = git(root, "diff", "--name-only", "--no-renames", ref, snap["tree"], "--")
    return sorted(x for x in out.splitlines() if x.strip())


# ------------------------------------------------------------------ package

def version_tag(version: str) -> str:
    return "kp" + version.strip().replace(".", "")


def manifest_lines(raw_tar: bytes) -> tuple[list[str], list[str]]:
    lines, names = [], []
    with tarfile.open(fileobj=io.BytesIO(raw_tar)) as t:
        for m in t.getmembers():
            if m.isdir():
                continue
            if not m.isfile():
                raise StepError(f"unsupported archive entry (not a regular file): {m.name}")
            if m.name.startswith("/") or ".." in Path(m.name).parts:
                raise StepError(f"unsafe archive path: {m.name}")
            lines.append(sha256_bytes(t.extractfile(m).read()) + "  " + m.name)
            names.append(m.name)
    return lines, names


def read_manifest_names(path: Path) -> set[str]:
    names = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            names.add(line.split("  ", 1)[1])
    return names


def build(root: Path, out: Path, snap: dict, previous_manifest: Path | None) -> dict:
    raw = archive(root, snap, "tar")
    tgz = archive(root, snap, "tar.gz")
    if gzip.decompress(tgz) != raw and snap["clean"]:
        raise StepError("tar.gz does not decompress to the raw archive")
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        try:
            version = t.extractfile("VERSION").read().decode().strip()
        except KeyError:
            raise StepError("VERSION file missing from archive")
    if not re.fullmatch(r"[0-9]+(\.[0-9]+)*", version):
        raise StepError(f"unexpected VERSION content: {version!r}")
    tag = version_tag(version)
    pkg_name = f"keepplay-v{version}.tar.gz"
    src_name = f"keepplay-v{version}-src.tar"
    out.mkdir(parents=True, exist_ok=True)
    (out / pkg_name).write_bytes(tgz)
    (out / src_name).write_bytes(raw)

    lines, names = manifest_lines(raw)
    manifest_name = f"{tag}-stage-manifest.sha"
    (out / manifest_name).write_text("\n".join(lines) + "\n", encoding="utf-8")

    new_name = None
    if previous_manifest is not None:
        prev = read_manifest_names(previous_manifest)
        new_name = f"{tag}-new-files.txt"
        (out / new_name).write_text("".join(n + "\n" for n in names if n not in prev), encoding="utf-8")

    pkg_sha = sha256_bytes(tgz)
    raw_sha = sha256_bytes(raw)
    (out / f"{pkg_name}.sha256").write_text(f"{pkg_sha}  {pkg_name}\n", encoding="utf-8")
    (out / f"{src_name}.sha256").write_text(f"{raw_sha}  {src_name}\n", encoding="utf-8")
    sums = [f"{pkg_sha}  {pkg_name}", f"{raw_sha}  {src_name}"]
    (out / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")

    config = {
        "format": "keepplay-deploy-config/1",
        "version": version,
        "commit": snap["head"],
        "tree": snap["tree"],
        "source": "commit" if snap["clean"] else "working-tree",
        "package": pkg_name,
        "package_sha256": pkg_sha,
        "archive": src_name,
        "archive_sha256": raw_sha,
        "manifest": manifest_name,
        "manifest_sha256": sha256_file(out / manifest_name),
        "files": len(names),
    }
    if new_name:
        config["new_files"] = new_name
        config["new_files_sha256"] = sha256_file(out / new_name)
        # M2: deploy.py reads the previous manifest next to the config, so ship a copy in --out.
        prev_copy = out / previous_manifest.name
        if prev_copy.resolve() != previous_manifest.resolve():
            if prev_copy.exists():
                raise StepError(f"--out already has a different file named {previous_manifest.name}")
            shutil.copyfile(previous_manifest, prev_copy)
        config["previous_manifest"] = previous_manifest.name
        config["previous_manifest_sha256"] = sha256_file(prev_copy)
    config["systemd_dropin_note"] = (
        "v1.8 binds 127.0.0.1 by default. deploy.py rewrites "
        "/etc/systemd/system/vaultplay.service.d/30-listen-lan.conf to bind 127.0.0.1 "
        "(--listen 127.0.0.1 and VAULTPLAY_BIND_HOST=127.0.0.1) and runs daemon-reload; "
        "rollback restores the old drop-in. It refuses to deploy if VAULTPLAY_TRUST_CF_IP=1 "
        "is not set. cloudflared for vault.kayjaycee.fyi already targets http://127.0.0.1:8095."
    )
    cfg_name = f"{tag}-deploy.json"
    (out / cfg_name).write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    config["config"] = cfg_name
    return config


def verify_outputs(out: Path, config: dict) -> None:
    """Self-check: hashes in the config match the files, manifest matches the package."""
    pkg = out / config["package"]
    raw = out / config["archive"]
    checks = [
        (sha256_file(pkg) == config["package_sha256"], "package sha256"),
        (sha256_file(raw) == config["archive_sha256"], "archive sha256"),
        (sha256_bytes(gzip.decompress(pkg.read_bytes())) == config["archive_sha256"], "tar.gz -> archive sha256"),
        (sha256_file(out / config["manifest"]) == config["manifest_sha256"], "manifest sha256"),
    ]
    lines, _ = manifest_lines(raw.read_bytes())
    checks.append(((out / config["manifest"]).read_text(encoding="utf-8") == "\n".join(lines) + "\n", "manifest content"))
    if "new_files" in config:
        checks.append((sha256_file(out / config["new_files"]) == config["new_files_sha256"], "new-files sha256"))
    bad = [name for ok, name in checks if not ok]
    if bad:
        raise StepError("self-check failed: " + ", ".join(bad))
    log("self-check OK")


def load_deploy_config(path: Path, base_dir: Path | None = None) -> dict:
    """Helper for deploy scripts: load the config and verify every referenced
    file's sha256 before use (closes hacker D1: manifest/new-files unchecked)."""
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    base = Path(base_dir) if base_dir else Path(path).parent
    pairs = [("package", "package_sha256"), ("archive", "archive_sha256"), ("manifest", "manifest_sha256"),
             ("new_files", "new_files_sha256")]
    for fk, hk in pairs:
        if fk in cfg:
            p = base / cfg[fk]
            if p.is_symlink() or not p.is_file() or sha256_file(p) != cfg[hk]:
                raise StepError(f"deploy config checksum mismatch: {cfg[fk]}")
    return cfg


# ------------------------------------------------------------------ main

def run_affected(root: Path, files: list[str], browser: bool, pytest_python: str) -> None:
    tool = root / "tools" / "affected_tests.py"
    if not tool.exists():
        tool = Path(__file__).resolve().parent.parent / "tools" / "affected_tests.py"
    cmd = [pytest_python, str(tool), "--root", str(root), "--files", *(files or ["docs/__none__.md"])]
    if browser:
        cmd.append("--browser")
    r = subprocess.run(cmd, cwd=str(root), check=False)
    if r.returncode != 0:
        raise StepError(f"related tests failed (exit {r.returncode})")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--out", required=True, help="output directory (use a temp dir)")
    ap.add_argument("--base", help="changed files = diff of the working tree against this ref (default HEAD)")
    ap.add_argument("--previous-manifest", type=Path, help="installed manifest of the previous release (for new-files list)")
    ap.add_argument("--browser", action="store_true", help="also run related browser tests")
    ap.add_argument("--skip-tests", action="store_true", help="skip related tests (packaging check only)")
    ap.add_argument("--skip-gate", action="store_true", help="TOOL TESTS ONLY: skip gitleaks and pip-audit")
    ap.add_argument("--confirm-skip-checks", action="store_true",
                    help="required together with --skip-gate or --skip-tests; the config then records the skip")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    out = Path(a.out).resolve()
    t0 = time.perf_counter()
    timings: dict[str, float] = {}
    try:
        if out == root or root in out.parents:
            raise StepError("--out must be outside the repository")
        if (a.skip_gate or a.skip_tests) and not a.confirm_skip_checks:
            # L1: fail closed. Skipping checks must be deliberate.
            raise StepError("--skip-gate/--skip-tests refused without --confirm-skip-checks (tool tests only)")
        snap = snapshot(root)
        files = changed_since(root, a.base, snap)
        log(f"head={snap['head'][:12]} tree={snap['tree'][:12]} source={'commit' if snap['clean'] else 'working-tree'} changed={files or ['(none)']}")

        t = time.perf_counter()
        ids = validate_ignore_list(root / "deploy" / "pip-audit-ignore.txt")
        log(f"pip-audit ignore list format OK ({len(ids)} ids)")
        if a.skip_gate:
            log("WARNING: --skip-gate given; gitleaks and pip-audit NOT run (tool tests only)")
        else:
            stage = Path(tempfile.mkdtemp(prefix="kp-patch-scan-"))
            try:
                # Scan the whole snapshot, including test files excluded from releases.
                with tempfile.TemporaryDirectory(prefix="kp-patch-scan-index-") as index_dir:
                    env = dict(os.environ, GIT_INDEX_FILE=str(Path(index_dir) / "index"))
                    git(root, "read-tree", snap["tree"], env=env)
                    git(root, "checkout-index", "-a", f"--prefix={stage.as_posix()}/", env=env)
                run_gitleaks(stage)
            finally:
                shutil.rmtree(stage, ignore_errors=True)
            run_gitleaks_history(root, a.base)
            run_pip_audit(root, ids)
        timings["gates"] = time.perf_counter() - t

        t = time.perf_counter()
        if a.skip_tests:
            log("related tests skipped (--skip-tests)")
        else:
            run_affected(root, files, a.browser, sys.executable)
        timings["tests"] = time.perf_counter() - t

        t = time.perf_counter()
        config = build(root, out, snap, a.previous_manifest)
        skipped = [name for name, on in (("gate", a.skip_gate), ("tests", a.skip_tests)) if on]
        if skipped:
            cfg_path = out / config["config"]
            stored = json.loads(cfg_path.read_text(encoding="utf-8"))
            stored["checks_skipped"] = skipped
            cfg_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            log("!!! WARNING: checks skipped:", skipped, "- deploy.py will refuse this package")
        deploy_src = Path(__file__).resolve().parent / "deploy.py"
        if deploy_src.is_file():
            deploy_dst = out / "deploy.py"
            shutil.copy2(deploy_src, deploy_dst)
            cfg_path = out / config["config"]
            stored = json.loads(cfg_path.read_text(encoding="utf-8"))
            stored["deploy_script"] = "deploy.py"
            stored["deploy_script_sha256"] = sha256_file(deploy_dst)
            cfg_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            config["deploy_script"] = "deploy.py"
            config["deploy_script_sha256"] = stored["deploy_script_sha256"]
        helper_src = Path(__file__).resolve().parent.parent / "deploy" / "predeploy_backup.py"
        if helper_src.is_file():
            helper_dst = out / "predeploy_backup.py"
            shutil.copy2(helper_src, helper_dst)
            cfg_path = out / config["config"]
            stored = json.loads(cfg_path.read_text(encoding="utf-8"))
            stored["backup_helper"] = "predeploy_backup.py"
            stored["backup_helper_sha256"] = sha256_file(helper_dst)
            cfg_path.write_text(json.dumps(stored, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        verify_outputs(out, config)
        timings["package"] = time.perf_counter() - t
    except StepError as e:
        log(f"FAIL: {e}")
        return 1
    total = time.perf_counter() - t0
    log(f"built {out / config['package']} sha256={config['package_sha256']}")
    log(f"archive sha256={config['archive_sha256']} manifest={config['manifest']} deploy-config={config['config']}")
    log("timings " + " ".join(f"{k}={v:.2f}s" for k, v in timings.items()) + f" total={total:.2f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
