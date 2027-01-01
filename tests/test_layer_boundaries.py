"""Architectural layer boundary tests (log-freely style)."""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import refactor_metrics as rm  # noqa: E402


def _imports_of_file(rel: str) -> set[str]:
    path = ROOT / rel
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
        elif isinstance(node, ast.Import):
            for a in node.names:
                found.add(a.name)
    return found


def test_zero_import_cycles():
    m = rm.measure(ROOT)
    assert m["cycles_top"] == 0, f"Top-level cycles found: {m['cycle_list_top']}"
    assert m["cycles_with_lazy"] == 0, f"Lazy cycles found: {m['cycle_list_with_lazy']}"


def test_bottom_layer_never_imports_routes_or_worker():
    for rel in ("app/config.py", "app/hooks.py", "app/hardware.py", "app/db.py"):
        imps = _imports_of_file(rel)
        bad = [i for i in imps if "routes_" in i or "worker" in i]
        assert not bad, f"{rel} must not import higher layers: {bad}"


def test_main_uses_route_registry_not_direct_route_imports():
    imps = _imports_of_file("app/main.py")
    bad = [i for i in imps if i.startswith("routes_") or ".routes_" in i]
    assert not bad, f"app/main.py should mount routers via app.registries.routes, found: {bad}"
