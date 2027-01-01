#!/usr/bin/env python3
"""Frontend (app/static/) & dead-code metrics tool for KeepPlay v1.8."""
from __future__ import annotations

import argparse
import ast
import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"


def parse_index_assets() -> tuple[list[str], list[str]]:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    # Match eager <script src="/static/..."> and <link rel="stylesheet" href="/static/...">
    scripts = re.findall(r'<script[^>]+src="/static/([^"?]+)', html)
    styles = re.findall(r'<link[^>]+rel="stylesheet"[^>]+href="/static/([^"?]+)', html)
    styles += re.findall(r'<link[^>]+href="/static/([^"?]+)"[^>]+rel="stylesheet"', html)
    # Deduplicate preserving order
    return list(dict.fromkeys(scripts)), list(dict.fromkeys(styles))


def measure_css_rules(paths: list[Path]) -> dict:
    total_rules = 0
    selector_counts: Counter[str] = Counter()
    rule_body_counts: Counter[str] = Counter()
    for p in paths:
        text = p.read_text(encoding="utf-8", errors="replace")
        # Strip comments
        text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
        # Count selector { ... } blocks (non-nested heuristic)
        for m in re.finditer(r"([^{}@;]+)\{([^{}]+)\}", text):
            sel = " ".join(m.group(1).split())
            body = " ".join(m.group(2).split())
            if sel and body:
                total_rules += 1
                selector_counts[sel] += 1
                rule_body_counts[f"{sel} {{{body}}}"] += 1
    dup_exact = sum(v - 1 for v in rule_body_counts.values() if v > 1)
    dup_selectors = sum(1 for v in selector_counts.values() if v > 1)
    return {
        "css_rule_count": total_rules,
        "exact_duplicate_rules": dup_exact,
        "duplicate_selector_names": dup_selectors,
    }


def longest_js_function(js_paths: list[Path]) -> dict:
    best = {"file": "", "name": "", "lines": 0, "line": 0}
    fn_re = re.compile(r"^\s*(?:async\s+)?function\s+([A-Za-z0-9_$]+)\s*\(")
    for p in js_paths:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        i = 0
        while i < len(lines):
            m = fn_re.match(lines[i])
            if m:
                name = m.group(1)
                depth = 0
                started = False
                start = i
                for j in range(i, len(lines)):
                    depth += lines[j].count("{") - lines[j].count("}")
                    if "{" in lines[j]:
                        started = True
                    if started and depth <= 0:
                        length = j - start + 1
                        if length > best["lines"]:
                            best = {
                                "file": str(p.relative_to(ROOT)),
                                "name": name,
                                "lines": length,
                                "line": start + 1,
                            }
                        break
            i += 1
    return best


def find_unused_static() -> list[dict]:
    # Collect all text in app/ (py, html, js, css) to check references
    corpus = []
    for ext in ("*.py", "*.html", "*.js", "*.css"):
        for p in (ROOT / "app").rglob(ext):
            corpus.append(p.read_text(encoding="utf-8", errors="replace"))
    big = "\n".join(corpus)
    unused = []
    for p in sorted(STATIC.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(STATIC).as_posix()
        if rel in ("index.html", "favicon.ico", "manifest.json", "sw.js"):
            continue
        if rel.startswith("stickers/") or rel.startswith("icons/"):
            continue
        if rel not in big and p.name not in big:
            unused.append({"path": f"app/static/{rel}", "bytes": p.stat().st_size})
    return unused


def find_unused_python_modules() -> list[dict]:
    app_dir = ROOT / "app"
    # Check references across app/, tests/, tools/
    corpus_parts = []
    for folder in ("app", "tests", "tools"):
        d = ROOT / folder
        if not d.exists():
            continue
        for p in d.rglob("*.py"):
            corpus_parts.append((p, p.read_text(encoding="utf-8", errors="replace")))
    unused = []
    for p in sorted(app_dir.rglob("*.py")):
        if p.name in ("__init__.py", "__main__.py", "main.py", "cli.py"):
            continue
        stem = p.stem
        refs = 0
        for other_p, text in corpus_parts:
            if other_p == p:
                continue
            if stem in text:
                refs += 1
        if refs == 0:
            lines = len(p.read_text(encoding="utf-8", errors="replace").splitlines())
            unused.append({"path": str(p.relative_to(ROOT)), "lines": lines, "bytes": p.stat().st_size})
    return unused


def measure() -> dict:
    scripts, styles = parse_index_assets()
    first_js_bytes = sum((STATIC / s).stat().st_size for s in scripts if (STATIC / s).exists())
    first_css_bytes = sum((STATIC / s).stat().st_size for s in styles if (STATIC / s).exists())

    all_js = sorted(STATIC.rglob("*.js"))
    all_css = sorted(STATIC.rglob("*.css"))
    non_vendor_js = [p for p in all_js if "vendor" not in p.parts]
    largest_js = max(non_vendor_js, key=lambda p: p.stat().st_size)
    largest_js_lines = len(largest_js.read_text(encoding="utf-8", errors="replace").splitlines())

    css_stats = measure_css_rules(all_css)
    longest_fn = longest_js_function(non_vendor_js)
    unused_static = find_unused_static()
    unused_py = find_unused_python_modules()

    return {
        "first_load_js_files": len(scripts),
        "first_load_js_bytes": first_js_bytes,
        "first_load_css_files": len(styles),
        "first_load_css_bytes": first_css_bytes,
        "first_load_total_bytes": first_js_bytes + first_css_bytes,
        "total_js_files": len(non_vendor_js),
        "total_css_files": len(all_css),
        "largest_js_file": {
            "file": str(largest_js.relative_to(ROOT)),
            "lines": largest_js_lines,
            "bytes": largest_js.stat().st_size,
        },
        "longest_js_function": longest_fn,
        **css_stats,
        "unused_static_candidates": unused_static,
        "unused_python_module_candidates": unused_py,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    data = measure()
    text = json.dumps(data, indent=2)
    if args.json:
        Path(args.json).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
