#!/usr/bin/env python3
"""Fast O(N) audit of provably unused top-level Python functions across app/."""
from __future__ import annotations

import ast
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def main() -> int:
    files = (
        list((ROOT / "app").rglob("*.py"))
        + list((ROOT / "tests").rglob("*.py"))
        + list((ROOT / "tools").rglob("*.py"))
    )
    token_counts: Counter[str] = Counter()
    app_texts: dict[Path, str] = {}
    for p in files:
        txt = p.read_text(encoding="utf-8", errors="replace")
        token_counts.update(IDENT_RE.findall(txt))
        if p.is_relative_to(ROOT / "app"):
            app_texts[p] = txt

    candidates = []
    for p in sorted(app_texts):
        if p.name in ("__init__.py", "__main__.py"):
            continue
        tree = ast.parse(app_texts[p])
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
                if name.startswith("__") or node.decorator_list:
                    continue
                if token_counts[name] <= 1:
                    lines = (node.end_lineno or node.lineno) - node.lineno + 1
                    candidates.append({
                        "file": str(p.relative_to(ROOT)),
                        "name": name,
                        "line": node.lineno,
                        "lines": lines,
                    })
    print(json.dumps({"count": len(candidates), "candidates": candidates}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
