"""v1.8 구조 래칫: 한 번 줄인 구조 지표가 다시 늘면 실패한다.

기준은 docs/metrics/ratchet-v1.8.json 이다. 지표를 줄였으면 그 파일의 숫자도 같이 낮춘다.
숫자는 올릴 수 없다: 래칫 파일의 모든 값은 docs/metrics/baseline-v1.7.2.1.json 이하다.
동작이 아니라 코드 구조만 본다(동작은 다른 테스트가 본다).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import refactor_metrics as rm  # noqa: E402

BASELINE = ROOT / "docs" / "metrics" / "baseline-v1.7.2.1.json"
RATCHET = ROOT / "docs" / "metrics" / "ratchet-v1.8.json"

# 작을수록 좋은 숫자 지표
LOWER_IS_BETTER = (
    "import_edges_top",
    "import_edges_with_lazy",
    "max_import_depth_top",
    "cycles_top",
    "cycle_modules_top",
    "cycles_with_lazy",
    "cycle_modules_with_lazy",
    "max_fanout_with_lazy",
    "lazy_imports_in_functions",
    "files_over_500",
    "functions_over_80",
    "longest_function_lines",
    "cross_module_private_uses",
    "raw_sql_strings_outside_db",
    "execute_calls_outside_db",
)


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_ratchet_never_loosened_above_baseline():
    base, ratchet = _load(BASELINE), _load(RATCHET)
    worse = {k: (ratchet[k], base[k]) for k in LOWER_IS_BETTER if ratchet[k] > base[k]}
    assert worse == {}, f"래칫 값이 v1.7.2.1 기준보다 크다: {worse}"
    grown = {
        f: (n, base["files_over_500_list"].get(f))
        for f, n in ratchet["files_over_500_list"].items()
        if f not in base["files_over_500_list"] or n > base["files_over_500_list"][f]
    }
    assert grown == {}, f"래칫의 긴 파일 목록이 기준보다 늘었다: {grown}"


def test_structure_metrics_not_worse_than_ratchet():
    ratchet = _load(RATCHET)
    now = rm.measure(ROOT)
    worse = {k: (now[k], ratchet[k]) for k in LOWER_IS_BETTER if now[k] > ratchet[k]}
    assert worse == {}, f"구조 지표가 나빠졌다 (지금, 래칫): {worse}"


def test_fanout_per_module_not_worse_than_ratchet():
    ratchet = _load(RATCHET)["fanout_with_lazy"]
    now = rm.measure(ROOT)["fanout_with_lazy"]
    limit_for_new = _load(RATCHET)["max_fanout_with_lazy"]
    worse = {}
    for mod, n in now.items():
        limit = ratchet.get(mod, limit_for_new)
        if n > limit:
            worse[mod] = (n, limit)
    assert worse == {}, f"모듈의 직접 의존 수가 늘었다 (지금, 한도): {worse}"


def test_long_files_do_not_grow_and_no_new_long_file():
    ratchet = _load(RATCHET)["files_over_500_list"]
    now = rm.measure(ROOT)["files_over_500_list"]
    worse = {}
    for f, n in now.items():
        if f not in ratchet:
            worse[f] = (n, f"새 파일이 {rm.LONG_FILE_LINES}줄을 넘음")
        elif n > ratchet[f]:
            worse[f] = (n, ratchet[f])
    assert worse == {}, f"500줄 넘는 파일이 늘었다: {worse}"
