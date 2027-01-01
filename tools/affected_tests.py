#!/usr/bin/env python3
"""Select and run only the tests related to changed files (KeepPlay v1.8 patch flow).

Selection = Python import graph (reverse-dependency closure, lazy and dynamic
imports included) + test naming conventions + file-name references (static
assets, templates, fixtures). Changes that cannot be mapped (conftest, pytest
config, requirements, ...) widen the selection to every test and say so.

Usage:
    python tools/affected_tests.py                  # working tree vs HEAD (incl. untracked)
    python tools/affected_tests.py --base REF       # working tree + commits vs REF
    python tools/affected_tests.py --files app/db.py app/static/app.js
    python tools/affected_tests.py --list [--json]  # dry run: print selection only
    python tools/affected_tests.py -- -x -k name    # extra pytest args after --

Prior art: pytest-testmon (coverage-based selection), Bazel/Pants (dependency
graph + reverse dependencies), Jest --findRelatedTests (module graph from
changed files), log-freely tools/import_graph.py (ast import graph).
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SOURCE_ROOTS = ("app",)
ASSET_SUFFIXES = {".js", ".css", ".html", ".svg", ".png", ".jpg", ".webp", ".ico", ".woff", ".woff2", ".dat", ".json"}
# Always run: cheap structural guards that any change can break.
ALWAYS = ("tests/test_ratchets.py", "tests/test_layer_boundaries.py",
          "tests/test_security_v012.py", "tests/test_v18_backlog.py")  # L1: security regressions always run
# Changes under these paths cannot be mapped to specific tests -> run everything.
WIDE_PREFIXES = ("tests/conftest.py", "tests/fixtures/", "pytest.ini", "pyproject.toml", "setup.cfg",
                 "tox.ini", "requirements", "conftest.py")
MIN_STEM = 4  # shorter stems (db, ai) match too many unrelated names


def git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, text=True, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def changed_files(root: Path, base: str | None) -> list[str]:
    ref = base or "HEAD"
    names: set[str] = set()
    for line in git(root, "diff", "--name-only", "--no-renames", ref, "--").splitlines():
        if line.strip():
            names.add(line.strip())
    for line in git(root, "ls-files", "--others", "--exclude-standard").splitlines():
        if line.strip():
            names.add(line.strip())
    return sorted(names)


# ---------------------------------------------------------------- import graph

def module_name(root: Path, path: Path) -> str:
    rel = path.relative_to(root).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def discover_modules(root: Path) -> dict[str, Path]:
    mods: dict[str, Path] = {}
    for top in SOURCE_ROOTS:
        base = root / top
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            mods[module_name(root, p)] = p
    return mods


def file_imports(path: Path, name: str, known: dict[str, Path]) -> set[str]:
    """Modules imported by path: import statements (incl. lazy ones inside
    functions), relative imports, and string literals naming a module that is
    loaded dynamically (importlib.import_module / registry tables)."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return set()
    is_pkg = path.name == "__init__.py"
    pkg = name if is_pkg else name.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = pkg.split(".") if pkg else []
                parts = parts[: len(parts) - node.level + 1]
                base = ".".join(parts + ([base] if base else []))
            found.add(base)
            found.update(f"{base}.{a.name}" for a in node.names)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in known:
                found.add(node.value)
    deps = {m for m in found if m in known and m != name}
    # Importing a submodule also executes its parent packages' __init__.
    for d in list(deps):
        parts = d.split(".")
        for i in range(1, len(parts)):
            parent = ".".join(parts[:i])
            if parent in known and known[parent].name == "__init__.py" and parent != name:
                deps.add(parent)
    return deps


def build_graph(root: Path) -> tuple[dict[str, Path], dict[str, set[str]]]:
    mods = discover_modules(root)
    rev: dict[str, set[str]] = defaultdict(set)
    for m, p in mods.items():
        for d in file_imports(p, m, mods):
            rev[d].add(m)
    return mods, rev


def reverse_closure(seeds: set[str], rev: dict[str, set[str]]) -> set[str]:
    seen = set(seeds)
    stack = list(seeds)
    while stack:
        x = stack.pop()
        for y in rev.get(x, ()):
            if y not in seen:
                seen.add(y)
                stack.append(y)
    return seen


def path_to_module(root: Path, rel: str, mods: dict[str, Path]) -> str | None:
    if not rel.endswith(".py"):
        return None
    parts = list(Path(rel).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or parts[0] not in SOURCE_ROOTS:
        return None
    return ".".join(parts)


# ---------------------------------------------------------------- tests

def discover_tests(root: Path) -> list[Path]:
    tdir = root / "tests"
    if not tdir.is_dir():
        return []
    # tests/tools holds the patch-flow tools' own tests; they are not app tests.
    return sorted(p for p in tdir.rglob("test_*.py")
                  if "__pycache__" not in p.parts and "tools" not in p.relative_to(tdir).parts[:-1])


def relpath(root: Path, p: Path) -> str:
    return p.relative_to(root).as_posix()


def test_references(path: Path, known: dict[str, Path]) -> tuple[set[str], str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    mods: set[str] = set()
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
                mods.update(f"{node.module}.{a.name}" for a in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in known:
                mods.add(node.value)
    return {m for m in mods if m in known}, text


GENERIC_TOKENS = {"routes", "store", "stores", "worker", "engine", "utils", "helpers", "common",
                  "static", "index", "main", "test", "tests", "browser", "app"}


def stem_keys(stem: str) -> list[str]:
    """Name keys for a module/asset stem: the stem itself, the stem without a
    routes_ prefix (routes_people -> people), and its underscore tokens."""
    stem = stem.replace("-", "_").lower()
    keys = {stem}
    if stem.startswith("routes_"):
        keys.add(stem[len("routes_"):])
    for k in list(keys):
        keys.update(tok for tok in k.split("_") if len(tok) >= MIN_STEM and tok not in GENERIC_TOKENS)
    return sorted(k for k in keys if len(k) >= MIN_STEM and k not in GENERIC_TOKENS)


def name_matches(test_name: str, stem: str) -> bool:
    t = test_name.replace("-", "_").lower()
    for key in stem_keys(stem):
        if re.search(r"(^|_)" + re.escape(key) + r"(_|\.|$)", t):
            return True
    return False


HUBS = ("app.main", "app.__main__", "app.registries.routes")


def is_browser_test(text: str) -> bool:
    return "playwright" in text


def select(root: Path, files: list[str], include_browser: bool = False) -> dict:
    mods, rev = build_graph(root)
    tests = discover_tests(root)
    all_tests = [relpath(root, t) for t in tests]
    reasons: dict[str, list[str]] = defaultdict(list)
    notes: list[str] = []
    wide = False

    test_info = {relpath(root, t): test_references(t, mods) for t in tests}
    test_set = set(all_tests)
    deferred: dict[str, str] = {}
    hubs = {h for h in HUBS if h in mods}

    def add(t: str, why: str, direct: bool) -> None:
        # Browser tests cost tens of seconds each. Keep them only when the change
        # is one they exercise directly (they import/name/read the changed file),
        # or when the change is a front-end asset, or when asked (--browser).
        if not include_browser and not direct and is_browser_test(test_info[t][1]):
            deferred.setdefault(t, why)
            return
        reasons[t].append(why)

    for raw in files:
        f = raw.replace(os.sep, "/")
        if f.startswith("./"):
            f = f[2:]
        if f in test_set:
            reasons[f].append(f"{f} (changed test)")
            continue
        if any(f == w or f.startswith(w) for w in WIDE_PREFIXES):
            wide = True
            notes.append(f"{f}: shared test config/fixture; cannot map -> all tests")
            continue
        mod = path_to_module(root, f, mods)
        if mod is not None:
            seeds = {mod} | {m for m in mods if m.startswith(mod + ".")}
            full = reverse_closure(seeds, rev)
            # Near set: the module, its direct importers, and parent packages.
            # Going further reaches the hubs (registries.routes -> main), and
            # every test that builds the app would be selected (minutes, not
            # seconds). The full closure is kept for direct hub importers below.
            near = set(seeds)
            for sd in seeds:
                near |= rev.get(sd, set())
            near_specific = near - hubs
            stem = mod.rpartition(".")[2]
            for t, (tmods, text) in test_info.items():
                hit = tmods & near_specific
                if target_hit := (tmods & seeds):
                    add(t, f"{f} -> imports {sorted(target_hit)[0]}", True)
                elif hit:
                    add(t, f"{f} -> imports {sorted(hit)[0]}", False)
                elif name_matches(Path(t).name, stem):
                    add(t, f"{f} -> name matches '{stem}'", True)
                elif mod in text or f in text:
                    add(t, f"{f} -> referenced by name", True)
                elif (tmods & hubs) and (full & hubs):
                    # imports the app entry point: reaches the module through the app
                    deferred.setdefault(t, f"{f} -> via app entry point")
            continue
        suffix = Path(f).suffix.lower()
        top = f.split("/", 1)[0]
        if suffix in ASSET_SUFFIXES or (top in ("app", "deploy") and not f.endswith(".py")):
            base = Path(f).name
            stem = Path(f).stem
            matched = False
            front = suffix in {".js", ".css", ".html"}
            for t, (_, text) in test_info.items():
                if base in text or f in text:
                    add(t, f"{f} -> referenced '{base}'", True)
                    matched = True
                elif name_matches(Path(t).name, stem):
                    add(t, f"{f} -> name matches '{stem}'", True)
                    matched = True
                elif front and is_browser_test(text):
                    # every browser test loads page assets, but running all of
                    # them takes minutes: list them as deferred instead.
                    deferred.setdefault(t, f"{f} -> browser test loads page assets")
            if not matched:
                notes.append(f"{f}: no test references this file; only the always-on checks run")
            continue
        if top == "docs" or suffix == ".md":
            notes.append(f"{f}: documentation; only the always-on checks run")
            continue
        if f.startswith("tests/"):
            stem = Path(f).stem
            for t, (_, text) in test_info.items():
                if stem in text or Path(f).name in text:
                    reasons[t].append(f"{f} -> test helper referenced")
            continue
        wide = True
        notes.append(f"{f}: unmapped change -> all tests")

    if wide:
        selected = list(all_tests)
    else:
        selected = sorted(set(reasons) | {x for x in ALWAYS if (root / x).exists()})
        for x in ALWAYS:
            if x in selected and x not in reasons:
                reasons[x].append("always-on check")
    return {
        "changed": files,
        "wide": wide,
        "selected": selected,
        "total_tests": len(all_tests),
        "reasons": {k: sorted(set(v)) for k, v in sorted(reasons.items()) if k in selected},
        "notes": notes,
        "deferred": {k: v for k, v in sorted(deferred.items()) if k not in selected} if not wide else {},
    }


def isolated_env(tmp: Path) -> dict[str, str]:
    """Mock isolation: every data/cache/temp path points into a temp dir."""
    env = dict(os.environ)
    env.update({
        "HOME": str(tmp), "TMPDIR": str(tmp),
        "VAULTPLAY_DATA_DIR": str(tmp), "VAULTPLAY_DB": str(tmp / "default.db"),
        "VAULTPLAY_INBOX_DIR": str(tmp / "inbox"), "VAULTPLAY_VAULT_DIR": str(tmp / "vault"),
        "VAULTPLAY_TMP_DIR": str(tmp),
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


def run_pytest(root: Path, tests: list[str], extra: list[str]) -> int:
    if not tests:
        print("[affected_tests] no tests selected")
        return 0
    tmp = Path(tempfile.mkdtemp(prefix="kp-affected-"))
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *extra, *tests]
    return subprocess.run(cmd, cwd=str(root), env=isolated_env(tmp)).returncode


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    extra: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", help="changed files (same as --files)")
    ap.add_argument("--files", nargs="+", dest="files_opt")
    ap.add_argument("--base", help="compare the working tree against this ref (default HEAD)")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--list", action="store_true", help="dry run: print the selection, do not run")
    ap.add_argument("--json", action="store_true", help="print the selection as JSON")
    ap.add_argument("--browser", action="store_true",
                    help="also run related browser (Playwright) tests deferred by default")
    a = ap.parse_args(argv)
    root = Path(a.root).resolve()
    files = list(a.files_opt or []) + list(a.files)
    if not files:
        files = changed_files(root, a.base)
    t0 = time.perf_counter()
    res = select(root, files, include_browser=a.browser)
    res["select_seconds"] = round(time.perf_counter() - t0, 3)
    if a.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"[affected_tests] changed={files or ['(none)']}")
        for n in res["notes"]:
            print(f"[affected_tests] note: {n}")
        mode = "ALL tests (fallback)" if res["wide"] else "related"
        print(f"[affected_tests] {mode}: {len(res['selected'])}/{res['total_tests']} test files "
              f"(selection {res['select_seconds']}s)")
        for t in res["selected"]:
            why = "; ".join(res["reasons"].get(t, []))
            print(f"  {t}" + (f"  <- {why}" if why and not res["wide"] else ""))
        if res["deferred"]:
            print(f"[affected_tests] deferred {len(res['deferred'])} related test files "
                  f"(browser tests / app-entry importers); add --browser to include browser tests, "
                  f"and run the full suite before release")
            for t, why in res["deferred"].items():
                print(f"  (deferred) {t}  <- {why}")
    if a.list:
        return 0
    t1 = time.perf_counter()
    rc = run_pytest(root, res["selected"], extra)
    print(f"[affected_tests] exit={rc} elapsed={time.perf_counter() - t1:.2f}s")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
