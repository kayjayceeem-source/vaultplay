"""Tests for tools/affected_tests.py and scripts/make_patch.py.

Every test builds a small mock git repository in a temporary directory.
Nothing here touches the real app data, live servers, or .env files.
Run: python -m pytest -q tests/tools
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
AFFECTED = REPO / "tools" / "affected_tests.py"
MAKE_PATCH = REPO / "scripts" / "make_patch.py"
PY = sys.executable

APP = {
    "app/__init__.py": "",
    "app/core.py": "VALUE = 1\n",
    "app/util.py": "from .core import VALUE\n",
    "app/feature.py": "from app.util import VALUE\n\ndef f():\n    return VALUE\n",
    "app/lazy.py": "def g():\n    from .core import VALUE\n    return VALUE\n",
    "app/dyn.py": "import importlib\nROUTES = ('app.people',)\ndef load():\n    return [importlib.import_module(m) for m in ROUTES]\n",
    "app/people.py": "X = 1\n",
    "app/lonely.py": "Y = 2\n",
    "app/main.py": "from .feature import f\nfrom .lazy import g\nfrom .dyn import load\nfrom .lonely import Y\n",
    "app/static/mobile.css": "body { color: black; }\n",
    "app/static/other.js": "console.log(1)\n",
}
TESTS = {
    "tests/conftest.py": "import pytest\n\nfrom app.main import f\n\n\n@pytest.fixture\ndef env():\n    return f\n",
    "tests/test_core_unit.py": "from app import core\n\n\ndef test_value():\n    assert core.VALUE == 1\n",
    "tests/test_util_unit.py": "from app.util import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n",
    "tests/test_people_merge.py": "def test_people(env):\n    assert env() == 1\n",
    "tests/test_lonely.py": "from app.lonely import Y\n\n\ndef test_y():\n    assert Y == 2\n",
    "tests/test_mobile_layout.py": "from pathlib import Path\n\n\ndef test_css():\n    assert 'color' in Path('app/static/mobile.css').read_text()\n",
    "tests/test_unrelated.py": "def test_true():\n    assert True\n",
    "tests/test_ratchets.py": "def test_ratchet():\n    assert True\n",
    "tests/test_layer_boundaries.py": "def test_layers():\n    assert True\n",
    "tests/test_browser_view.py": "# uses playwright\nfrom app.main import f\n\n\ndef test_view():\n    assert f() == 1\n",
}


def git(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True,
                       env=dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                                GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid"))
    return r.stdout


def write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")


@pytest.fixture
def mock_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    write(root, APP)
    write(root, TESTS)
    write(root, {
        "VERSION": "1.7.3\n",
        "requirements.txt": "# mock\n",
        "deploy/pip-audit-ignore.txt": "# mock ignore\nCVE-2026-137940  # reason\n",
        ".gitignore": "__pycache__/\n.env\n",
    })
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "mock")
    return root


def run_affected(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([PY, str(AFFECTED), "--root", str(root), *args], capture_output=True, text=True,
                          cwd=str(root))


def selection(root: Path, *args: str) -> dict:
    r = run_affected(root, "--list", "--json", *args)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


# ------------------------------------------------------------ affected_tests

def test_direct_importer_and_reverse_dependents_selected(mock_repo: Path):
    sel = set(selection(mock_repo, "--files", "app/core.py")["selected"])
    assert "tests/test_core_unit.py" in sel          # imports app.core
    assert "tests/test_util_unit.py" in sel          # imports app.util, which imports app.core
    assert "tests/test_ratchets.py" in sel           # always-on
    assert "tests/test_unrelated.py" not in sel


def test_lazy_import_is_an_edge(mock_repo: Path):
    # app/lazy.py imports app.core inside a function; a change in core must reach lazy's importers.
    sys.path.insert(0, str(REPO / "tools"))
    import importlib.util
    spec = importlib.util.spec_from_file_location("affected_tests", AFFECTED)
    at = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(at)
    mods, rev = at.build_graph(mock_repo)
    assert "app.lazy" in rev["app.core"]


def test_dynamic_import_string_is_an_edge(mock_repo: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("affected_tests", AFFECTED)
    at = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(at)
    mods, rev = at.build_graph(mock_repo)
    assert "app.dyn" in rev["app.people"]


def test_naming_convention_selects_people_tests(mock_repo: Path):
    # test_people_merge.py reaches the app only through the conftest fixture; the name links it.
    res = selection(mock_repo, "--files", "app/people.py")
    assert "tests/test_people_merge.py" in res["selected"]
    assert "tests/test_unrelated.py" not in res["selected"]


def test_static_asset_selected_by_reference_and_name(mock_repo: Path):
    res = selection(mock_repo, "--files", "app/static/mobile.css")
    assert "tests/test_mobile_layout.py" in res["selected"]
    assert "tests/test_lonely.py" not in res["selected"]
    assert res["wide"] is False


def test_conftest_change_falls_back_to_all_tests(mock_repo: Path):
    res = selection(mock_repo, "--files", "tests/conftest.py")
    assert res["wide"] is True
    assert len(res["selected"]) == res["total_tests"] == len(TESTS) - 1
    assert any("conftest" in n for n in res["notes"])


def test_changed_test_file_selects_itself(mock_repo: Path):
    res = selection(mock_repo, "--files", "tests/test_unrelated.py")
    assert "tests/test_unrelated.py" in res["selected"]


def test_default_uses_git_working_tree_and_untracked(mock_repo: Path):
    (mock_repo / "app" / "lonely.py").write_text("Y = 3\n", encoding="utf-8")
    res = selection(mock_repo)
    assert res["changed"] == ["app/lonely.py"]
    assert "tests/test_lonely.py" in res["selected"]
    (mock_repo / "app" / "static" / "new.css").write_text("a{}\n", encoding="utf-8")
    assert "app/static/new.css" in selection(mock_repo)["changed"]


def test_base_ref_includes_committed_changes(mock_repo: Path):
    base = git(mock_repo, "rev-parse", "HEAD").strip()
    (mock_repo / "app" / "lonely.py").write_text("Y = 4\n", encoding="utf-8")
    git(mock_repo, "commit", "-qam", "change")
    assert selection(mock_repo)["changed"] == []
    assert selection(mock_repo, "--base", base)["changed"] == ["app/lonely.py"]


def test_browser_tests_deferred_unless_requested(mock_repo: Path):
    res = selection(mock_repo, "--files", "app/lonely.py")
    assert "tests/test_browser_view.py" not in res["selected"]
    res2 = selection(mock_repo, "--browser", "--files", "app/lonely.py")
    # with --browser, browser tests linked through the entry point are included only if selected by rules
    assert "tests/test_browser_view.py" in res2["deferred"] or "tests/test_browser_view.py" in res2["selected"]
    assert "tests/test_browser_view.py" not in res["selected"]


def test_runs_selected_tests_and_reports_failure(mock_repo: Path):
    r = run_affected(mock_repo, "--files", "app/core.py")
    assert r.returncode == 0, r.stdout + r.stderr
    (mock_repo / "app" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    r = run_affected(mock_repo, "--files", "app/core.py")
    assert r.returncode != 0
    assert "test_core_unit" in r.stdout


def test_list_does_not_run_tests(mock_repo: Path):
    (mock_repo / "app" / "core.py").write_text("VALUE = 2\n", encoding="utf-8")
    r = run_affected(mock_repo, "--list", "--files", "app/core.py")
    assert r.returncode == 0
    assert "passed" not in r.stdout and "failed" not in r.stdout


# ------------------------------------------------------------ make_patch

def run_patch(root: Path, out: Path, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run([PY, str(MAKE_PATCH), "--root", str(root), "--out", str(out), "--skip-gate", "--confirm-skip-checks", *args],
                          capture_output=True, text=True, env=env)


def test_make_patch_outputs_layout_and_hashes(mock_repo: Path, tmp_path: Path):
    out = tmp_path / "out"
    r = run_patch(mock_repo, out)
    assert r.returncode == 0, r.stdout + r.stderr
    names = sorted(p.name for p in out.iterdir())
    assert names == sorted([
        "deploy.py",
        "predeploy_backup.py",
        "keepplay-v1.7.3.tar.gz", "keepplay-v1.7.3-src.tar", "keepplay-v1.7.3.tar.gz.sha256",
        "keepplay-v1.7.3-src.tar.sha256", "SHA256SUMS", "kp173-stage-manifest.sha", "kp173-deploy.json"])
    pkg = (out / "keepplay-v1.7.3.tar.gz").read_bytes()
    raw = (out / "keepplay-v1.7.3-src.tar").read_bytes()
    assert gzip.decompress(pkg) == raw
    assert pkg[4:8] == b"\x00\x00\x00\x00"          # gzip -n: no timestamp
    sums = (out / "SHA256SUMS").read_text().splitlines()
    assert sums[0] == f"{hashlib.sha256(pkg).hexdigest()}  keepplay-v1.7.3.tar.gz"
    assert sums[1] == f"{hashlib.sha256(raw).hexdigest()}  keepplay-v1.7.3-src.tar"
    # manifest: sha256sum format, every regular file, matches content
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        expect = [f"{hashlib.sha256(t.extractfile(m).read()).hexdigest()}  {m.name}"
                  for m in t.getmembers() if m.isfile()]
    assert (out / "kp173-stage-manifest.sha").read_text() == "\n".join(expect) + "\n"
    cfg = json.loads((out / "kp173-deploy.json").read_text())
    assert cfg["package_sha256"] == hashlib.sha256(pkg).hexdigest()
    assert cfg["archive_sha256"] == hashlib.sha256(raw).hexdigest()
    assert cfg["manifest_sha256"] == hashlib.sha256((out / "kp173-stage-manifest.sha").read_bytes()).hexdigest()
    assert cfg["manifest"] == "kp173-stage-manifest.sha"
    helper = out / "predeploy_backup.py"
    assert cfg["backup_helper"] == "predeploy_backup.py"
    assert cfg["backup_helper_sha256"] == hashlib.sha256(helper.read_bytes()).hexdigest()


def test_make_patch_is_deterministic_and_matches_git_archive(mock_repo: Path, tmp_path: Path):
    a, b = tmp_path / "a", tmp_path / "b"
    assert run_patch(mock_repo, a).returncode == 0
    assert run_patch(mock_repo, b).returncode == 0
    for p in a.iterdir():
        assert p.read_bytes() == (b / p.name).read_bytes(), p.name
    ref_raw = subprocess.run(["git", "-C", str(mock_repo), "archive", "--format=tar", "HEAD"],
                             capture_output=True, check=True).stdout
    ref_gz = subprocess.run(["git", "-C", str(mock_repo), "-c", "tar.tar.gz.command=gzip -n", "archive",
                             "--format=tar.gz", "HEAD"], capture_output=True, check=True).stdout
    assert (a / "keepplay-v1.7.3-src.tar").read_bytes() == ref_raw
    assert (a / "keepplay-v1.7.3.tar.gz").read_bytes() == ref_gz


def test_make_patch_packages_uncommitted_fix(mock_repo: Path, tmp_path: Path):
    (mock_repo / "app" / "core.py").write_text("VALUE = 42\n", encoding="utf-8")
    out = tmp_path / "out"
    r = run_patch(mock_repo, out, "--skip-tests")
    assert r.returncode == 0, r.stdout + r.stderr
    with tarfile.open(out / "keepplay-v1.7.3-src.tar") as t:
        assert t.extractfile("app/core.py").read() == b"VALUE = 42\n"
    cfg = json.loads((out / "kp173-deploy.json").read_text())
    assert cfg["source"] == "working-tree"
    # deterministic for the same dirty tree
    out2 = tmp_path / "out2"
    assert run_patch(mock_repo, out2, "--skip-tests").returncode == 0
    assert (out / "keepplay-v1.7.3-src.tar").read_bytes() == (out2 / "keepplay-v1.7.3-src.tar").read_bytes()


def test_make_patch_new_files_against_previous_manifest(mock_repo: Path, tmp_path: Path):
    prev = tmp_path / "prev.sha"
    prev.write_text("0" * 64 + "  VERSION\n", encoding="utf-8")
    out = tmp_path / "out"
    assert run_patch(mock_repo, out, "--previous-manifest", str(prev)).returncode == 0
    new = (out / "kp173-new-files.txt").read_text().splitlines()
    assert "VERSION" not in new and "app/core.py" in new
    cfg = json.loads((out / "kp173-deploy.json").read_text())
    assert cfg["new_files_sha256"] == hashlib.sha256((out / "kp173-new-files.txt").read_bytes()).hexdigest()


def test_make_patch_runs_related_tests_and_stops_on_failure(mock_repo: Path, tmp_path: Path):
    (mock_repo / "app" / "core.py").write_text("VALUE = 5\n", encoding="utf-8")
    out = tmp_path / "out"
    r = run_patch(mock_repo, out)
    assert r.returncode != 0
    assert "related tests failed" in r.stdout
    assert not (out / "keepplay-v1.7.3.tar.gz").exists()


@pytest.mark.parametrize("bad", [
    "CVE-2026-137940\nnot-an-id\n",
    "CVE-2026-137940 extra\n",
    "--ignore-vuln CVE-1\n",
    "CVE-2026-137940\nCVE-2026-137940\n",
])
def test_make_patch_rejects_bad_ignore_list(mock_repo: Path, tmp_path: Path, bad: str):
    (mock_repo / "deploy" / "pip-audit-ignore.txt").write_text(bad, encoding="utf-8")
    r = run_patch(mock_repo, tmp_path / "out", "--skip-tests")
    assert r.returncode != 0
    assert "invalid pip-audit-ignore.txt" in r.stdout


def test_make_patch_accepts_repo_ignore_list_format(mock_repo: Path, tmp_path: Path):
    real = REPO / "deploy" / "pip-audit-ignore.txt"
    shutil.copyfile(real, mock_repo / "deploy" / "pip-audit-ignore.txt")
    r = run_patch(mock_repo, tmp_path / "out", "--skip-tests")
    assert r.returncode == 0, r.stdout + r.stderr


def test_make_patch_missing_gate_tool_fails_clearly(mock_repo: Path, tmp_path: Path):
    empty = tmp_path / "nobin"
    empty.mkdir()
    git_dir = str(Path(shutil.which("git")).parent)
    env = dict(os.environ, PATH=os.pathsep.join([str(empty), git_dir]), PIP_AUDIT=str(empty / "pip-audit"))
    r = subprocess.run([PY, str(MAKE_PATCH), "--root", str(mock_repo), "--out", str(tmp_path / "o"), "--skip-tests", "--confirm-skip-checks"],
                       capture_output=True, text=True, env=env)
    if Path("/tmp/audit-tools/gitleaks").exists() or shutil.which("gitleaks"):
        assert r.returncode != 0
        assert "pip-audit" in r.stdout and ("not found" in r.stdout or "could not be started" in r.stdout), r.stdout + r.stderr
        assert "Traceback" not in r.stderr
    r2 = run_patch(mock_repo, tmp_path / "o2", "--skip-tests")
    assert r2.returncode == 0 and "NOT run" in r2.stdout


def test_make_patch_refuses_output_inside_repo(mock_repo: Path):
    r = run_patch(mock_repo, mock_repo / "out", "--skip-tests")
    assert r.returncode != 0
    assert not (mock_repo / "out").exists()


def test_deploy_config_loader_detects_tampering(mock_repo: Path, tmp_path: Path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("make_patch", MAKE_PATCH)
    mp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mp)
    out = tmp_path / "out"
    assert run_patch(mock_repo, out, "--skip-tests").returncode == 0
    cfg = mp.load_deploy_config(out / "kp173-deploy.json")
    assert cfg["version"] == "1.7.3"
    m = out / "kp173-stage-manifest.sha"
    m.write_text(m.read_text() + "0" * 64 + "  evil\n", encoding="utf-8")
    with pytest.raises(mp.StepError):
        mp.load_deploy_config(out / "kp173-deploy.json")


def test_real_release_reproduction_if_available(tmp_path: Path):
    """Equivalence with the v1.7.3 release package, when that commit and package exist on this box."""
    commit = "18cf50cb73f6fb0e7595cc550813d5974a4a00d8"
    pkg = Path("/workspace/kp173-fix/pkg/keepplay-v1.7.3.tar.gz")
    if not pkg.exists():
        pytest.skip("release package not on this box")
    if subprocess.run(["git", "-C", str(REPO), "cat-file", "-e", commit], capture_output=True).returncode != 0:
        pytest.skip("release commit not available")
    src = tmp_path / "src"
    subprocess.run(["git", "-C", str(REPO), "worktree", "add", "-q", "--detach", str(src), commit], check=True)
    try:
        out = tmp_path / "out"
        r = run_patch(src, out, "--skip-tests")
        assert r.returncode == 0, r.stdout + r.stderr
        assert (out / "keepplay-v1.7.3.tar.gz").read_bytes() == pkg.read_bytes()
        man = Path("/workspace/kp173-deploy/final-18cf50c/kp173-stage-manifest.sha")
        if man.exists():
            assert (out / "kp173-stage-manifest.sha").read_bytes() == man.read_bytes()
    finally:
        subprocess.run(["git", "-C", str(REPO), "worktree", "remove", "--force", str(src)], check=False)


@pytest.mark.parametrize("dirty", [False, True])
def test_release_excludes_test_only_files(mock_repo: Path, tmp_path: Path, dirty: bool):
    shutil.copyfile(REPO / ".gitattributes", mock_repo / ".gitattributes")
    write(mock_repo, {
        "tests/layout_checks.py": "",
        "tools/hands_on_studio.py": "",
        "tools/install_ai.py": "",
        "app/tests/keep.txt": "nested directory with the same name is runtime content",
    })
    previous = tmp_path / "previous.sha"
    previous.write_bytes(b"0" * 64 + b"  tests/conftest.py" + bytes([10]))
    git(mock_repo, "add", "-A")
    git(mock_repo, "commit", "-q", "-m", "release rules")
    if dirty:
        write(mock_repo, {"app/core.py": "VALUE = 2"})

    out = tmp_path / "out"
    result = run_patch(mock_repo, out, "--skip-tests", "--previous-manifest", str(previous))
    assert result.returncode == 0, result.stdout + result.stderr

    manifest = {line.split("  ", 1)[1] for line in (out / "kp173-stage-manifest.sha").read_text().splitlines()}
    packages = []
    for name in ("keepplay-v1.7.3.tar.gz", "keepplay-v1.7.3-src.tar"):
        with tarfile.open(out / name) as archive:
            packages.append({m.name for m in archive.getmembers() if m.isfile()})
    packages.append({line for line in (out / "kp173-new-files.txt").read_text().splitlines()})

    for files in [manifest, *packages]:
        assert not any(name.startswith("tests/") for name in files)
        assert "tools/hands_on_studio.py" not in files
        assert {"VERSION", "app/core.py", "tools/install_ai.py", "app/tests/keep.txt"} <= files
    assert manifest == packages[0] == packages[1]
    assert json.loads((out / "kp173-deploy.json").read_text())["files"] == len(manifest)
    assert (mock_repo / "tests/layout_checks.py").is_file()
