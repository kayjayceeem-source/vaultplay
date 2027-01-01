#!/usr/bin/env python3
"""KeepPlay 구조 지표 재기 (정적 분석, 앱을 실행하지 않음).

    python tools/refactor_metrics.py [--json out.json] [--details]

log-freely tools/import_metrics.py 의 생각을 옮겼다: import 깊이, 순환(SCC), 직접 의존(fan-out).
여기에 KeepPlay 리팩터링(v1.8)이 줄이려는 것을 더했다: 함수 안 지연 import, 500줄 넘는 파일,
긴 함수, 모듈 경계를 넘는 비공개(_이름) 사용, DB 층 밖의 raw SQL.

정의 (모두 app/ 아래 .py 만 본다):
- 모듈: app/x.py -> "app.x", app/__init__.py -> "app".
- 맨 위 import: 함수 밖에 있는 import. 지연 import: 함수(또는 메서드) 안에 있는 import.
- import 깊이: 맨 위 import 그래프에서 가장 긴 사슬의 모듈 수. 순환 묶음(SCC)은 한 칸으로 접는다.
- 순환: 서로 import 하는 모듈 묶음(SCC, 크기 2 이상 또는 자기 자신). 묶음 수와 그 안의 모듈 수를 적는다.
- fan-out: 한 모듈이 직접 import 하는 앱 모듈 수(지연 포함). 최대값과 모듈별 값을 적는다.
- 함수 안 지연 import 수: 함수 안 import 문 가운데 앱 모듈을 가리키는 것의 수.
- 500줄 넘는 파일: 줄 수 > 500.
- 긴 함수: 함수 하나의 줄 수(끝 - 시작 + 1). 80줄 넘는 함수 수와 가장 긴 10개를 적는다.
- 모듈 경계를 넘는 비공개 사용: 다른 앱 모듈에서 '_' 로 시작하는 이름을 import 하거나
  '모듈._이름' 으로 쓰는 곳의 수(dunder 제외).
- DB 층 밖 raw SQL: app/db.py 밖에서 SQL 문(SELECT/INSERT/UPDATE/DELETE/CREATE/ALTER/DROP/PRAGMA ...)이
  든 문자열 리터럴의 수, 그리고 app/db.py 밖의 .execute/.executemany/.executescript 호출 수.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LONG_FILE_LINES = 500
LONG_FUNCTION_LINES = 80
SQL_RE = re.compile(
    r"^\s*(SELECT|INSERT\s+(OR\s+\w+\s+)?INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|"
    r"CREATE\s+(UNIQUE\s+)?(TABLE|INDEX|TRIGGER|VIEW)|ALTER\s+TABLE|DROP\s+(TABLE|INDEX)|"
    r"PRAGMA|WITH\s+\w+\s+AS|REPLACE\s+INTO)\b",
    re.IGNORECASE,
)
EXEC_METHODS = {"execute", "executemany", "executescript"}


def module_name(path: Path, app_dir: Path) -> str:
    rel = path.relative_to(app_dir.parent).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def app_modules(root: Path) -> dict[str, Path]:
    app_dir = root / "app"
    return {module_name(p, app_dir): p for p in sorted(app_dir.rglob("*.py"))}


def _inside_function(node: ast.AST, parents: dict) -> bool:
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return True
        cur = parents.get(cur)
    return False


def resolve_targets(mod: str, node: ast.AST, mods: set[str]) -> list[str]:
    """import 문 하나가 가리키는 앱 모듈 이름들."""
    out: list[str] = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in mods:
                out.append(alias.name)
        return out
    if not isinstance(node, ast.ImportFrom):
        return out
    if node.level:
        base_parts = mod.split(".")
        # 패키지 자신(__init__)은 level 1 이 자기 패키지다.
        if not (ROOT_IS_PACKAGE.get(mod)):
            base_parts = base_parts[:-1]
        base_parts = base_parts[: len(base_parts) - (node.level - 1)]
        base = ".".join(base_parts + ([node.module] if node.module else []))
    else:
        base = node.module or ""
    if base in mods:
        out.append(base)
    for alias in node.names:
        cand = f"{base}.{alias.name}" if base else alias.name
        if cand in mods and cand not in out:
            out.append(cand)
    return out


ROOT_IS_PACKAGE: dict[str, bool] = {}


def parse_module(mod: str, path: Path, mods: set[str]) -> dict:
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    parents: dict = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    top: set[str] = set()
    lazy: set[str] = set()
    lazy_count = 0
    private: list[str] = []
    module_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        targets = resolve_targets(mod, node, mods)
        is_lazy = _inside_function(node, parents)
        for t in targets:
            if t != mod:
                (lazy if is_lazy else top).add(t)
        if is_lazy and targets:
            lazy_count += 1
        # 비공개 이름 import
        if isinstance(node, ast.ImportFrom) and targets:
            owner = targets[0]
            for alias in node.names:
                if alias.name.startswith("_") and not alias.name.startswith("__") and owner != mod:
                    private.append(f"{path.name}:{node.lineno} from {owner} import {alias.name}")
        # 'from . import x as y' / 'import app.x as y' 별칭 기록
        if isinstance(node, ast.ImportFrom):
            base = targets[0] if targets else None
            for alias in node.names:
                cand_owner = base
                if cand_owner:
                    full = f"{cand_owner}.{alias.name}"
                    if full in mods:
                        module_aliases[alias.asname or alias.name] = full
        else:
            for alias in node.names:
                if alias.name in mods:
                    module_aliases[alias.asname or alias.name.split(".")[0]] = alias.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__"):
            val = node.value
            if isinstance(val, ast.Name) and val.id in module_aliases and module_aliases[val.id] != mod:
                private.append(f"{path.name}:{node.lineno} {val.id}.{node.attr}")
    sql_strings = 0
    exec_calls = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and SQL_RE.match(node.value):
            sql_strings += 1
        elif isinstance(node, ast.JoinedStr):
            head = "".join(v.value for v in node.values[:1] if isinstance(v, ast.Constant) and isinstance(v.value, str))
            if head and SQL_RE.match(head):
                sql_strings += 1
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in EXEC_METHODS:
            exec_calls += 1
    functions = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.append((node.end_lineno - node.lineno + 1, f"{mod}:{node.name}", node.lineno))
    return {
        "top": top,
        "lazy": lazy,
        "lazy_count": lazy_count,
        "private": private,
        "sql_strings": sql_strings,
        "exec_calls": exec_calls,
        "lines": len(src.splitlines()),
        "functions": functions,
    }


def sccs(graph: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan SCC (반복 방식)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    result: list[list[str]] = []
    counter = [0]

    def strong(v: str) -> None:
        work = [(v, iter(sorted(graph.get(v, ()))))]
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        while work:
            node, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(sorted(graph.get(w, ())))))
                    advanced = True
                    break
                if w in on_stack:
                    low[node] = min(low[node], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                result.append(sorted(comp))

    for v in sorted(graph):
        if v not in index:
            strong(v)
    return result


def cyclic_components(graph: dict[str, set[str]]) -> list[list[str]]:
    return [c for c in sccs(graph) if len(c) > 1 or (len(c) == 1 and c[0] in graph.get(c[0], ()))]


def longest_chain(graph: dict[str, set[str]]) -> list[str]:
    """SCC 를 접은 DAG 에서 가장 긴 사슬(모듈 수 기준, 순환 묶음은 1)."""
    comps = sccs(graph)
    comp_of = {m: i for i, c in enumerate(comps) for m in c}
    dag: dict[int, set[int]] = {i: set() for i in range(len(comps))}
    for m, deps in graph.items():
        for d in deps:
            if comp_of[d] != comp_of[m]:
                dag[comp_of[m]].add(comp_of[d])
    memo: dict[int, list[int]] = {}

    def best(i: int) -> list[int]:
        if i not in memo:
            tail = max((best(j) for j in dag[i]), key=len, default=[])
            memo[i] = [i] + tail
        return memo[i]

    chain = max((best(i) for i in dag), key=len, default=[])
    return [comps[i][0] if len(comps[i]) == 1 else "{" + ",".join(comps[i]) + "}" for i in chain]


def measure(root: Path = ROOT) -> dict:
    mods = app_modules(root)
    names = set(mods)
    for m, p in mods.items():
        ROOT_IS_PACKAGE[m] = p.name == "__init__.py"
    info = {m: parse_module(m, p, names) for m, p in mods.items()}
    top_graph = {m: set(info[m]["top"]) for m in mods}
    all_graph = {m: set(info[m]["top"]) | set(info[m]["lazy"]) for m in mods}
    top_cycles = cyclic_components(top_graph)
    all_cycles = cyclic_components(all_graph)
    chain = longest_chain(top_graph)
    fanout_all = {m: len(all_graph[m]) for m in mods}
    fanout_top = {m: len(top_graph[m]) for m in mods}
    long_files = {str(mods[m].relative_to(root)): info[m]["lines"] for m in mods if info[m]["lines"] > LONG_FILE_LINES}
    functions = sorted((f for m in mods for f in info[m]["functions"]), reverse=True)
    private = sorted(x for m in mods for x in info[m]["private"])
    db_layer = {"app.db", *{m for m in mods if m == "app.stores" or m.startswith("app.stores.")}}
    sql_by_mod = {m: info[m]["sql_strings"] for m in mods if m not in db_layer and info[m]["sql_strings"]}
    exec_by_mod = {m: info[m]["exec_calls"] for m in mods if m not in db_layer and info[m]["exec_calls"]}
    edges_top = sum(len(v) for v in top_graph.values())
    edges_all = sum(len(v) for v in all_graph.values())
    return {
        "modules": len(mods),
        "import_edges_top": edges_top,
        "import_edges_with_lazy": edges_all,
        "max_import_depth_top": len(chain),
        "longest_import_chain_top": chain,
        "cycles_top": len(top_cycles),
        "cycle_modules_top": sum(len(c) for c in top_cycles),
        "cycles_with_lazy": len(all_cycles),
        "cycle_modules_with_lazy": sum(len(c) for c in all_cycles),
        "cycle_list_top": top_cycles,
        "cycle_list_with_lazy": all_cycles,
        "max_fanout_with_lazy": max(fanout_all.values(), default=0),
        "max_fanout_module": max(fanout_all, key=fanout_all.get) if fanout_all else None,
        "max_fanout_top": max(fanout_top.values(), default=0),
        "fanout_with_lazy": dict(sorted(fanout_all.items())),
        "lazy_imports_in_functions": sum(info[m]["lazy_count"] for m in mods),
        "files_over_500": len(long_files),
        "files_over_500_list": dict(sorted(long_files.items(), key=lambda kv: -kv[1])),
        "total_lines": sum(info[m]["lines"] for m in mods),
        "functions_over_80": sum(1 for f in functions if f[0] > LONG_FUNCTION_LINES),
        "longest_function_lines": functions[0][0] if functions else 0,
        "longest_functions": [{"lines": n, "function": f, "line": ln} for n, f, ln in functions[:10]],
        "cross_module_private_uses": len(private),
        "cross_module_private_list": private,
        "raw_sql_strings_outside_db": sum(sql_by_mod.values()),
        "raw_sql_strings_by_module": dict(sorted(sql_by_mod.items(), key=lambda kv: -kv[1])),
        "execute_calls_outside_db": sum(exec_by_mod.values()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--json", default="")
    ap.add_argument("--details", action="store_true")
    a = ap.parse_args()
    data = measure(Path(a.root).resolve())
    if a.json:
        Path(a.json).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json).write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    view = data if a.details else {k: v for k, v in data.items() if not isinstance(v, (dict, list)) or k in ("longest_import_chain_top",)}
    json.dump(view, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
