"""v1.8 구조 지표 래칫 테스트.

기준선(docs/metrics/baseline-v1.7.3.json)과 현재 래칫(docs/metrics/ratchet-v1.8.json)을
비교해 구조 지표가 절대 나빠지지 않게 지킨다.
500줄 초과 파일 수는 가이드라인(soft metric)으로 보고만 하고 강제 실패시키지 않는다.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import refactor_metrics as rm  # noqa: E402

BASELINE = ROOT / "docs" / "metrics" / "baseline-v1.7.3.json"
RATCHET = ROOT / "docs" / "metrics" / "ratchet-v1.8.json"

LOWER_IS_BETTER = (
    "max_import_depth_top",
    "cycles_top",
    "cycle_modules_top",
    "cycles_with_lazy",
    "cycle_modules_with_lazy",
    "max_fanout_with_lazy",
    "lazy_imports_in_functions",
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
    assert worse == {}, f"래칫 값이 v1.7.3 기준보다 크다: {worse}"


def test_structure_metrics_not_worse_than_ratchet():
    ratchet = _load(RATCHET)
    now = rm.measure(ROOT)
    worse = {k: (now[k], ratchet[k]) for k in LOWER_IS_BETTER if now[k] > ratchet[k]}
    assert worse == {}, f"구조 지표가 나빠졌다 (지금, 래칫): {worse}"


def test_fanout_within_global_ratchet():
    limit = _load(RATCHET)["max_fanout_with_lazy"]
    now = rm.measure(ROOT)["fanout_with_lazy"]
    worse = {mod: (n, limit) for mod, n in now.items() if n > limit}
    assert worse == {}, f"모듈의 직접 의존 수가 최대 한도를 넘었다 (지금, 한도): {worse}"


def test_files_over_500_soft_report():
    """500 lines is a guideline, not a hard limit (report only)."""
    now = rm.measure(ROOT)
    assert isinstance(now["files_over_500"], int)
    assert isinstance(now["files_over_500_list"], dict)


def test_average_import_edges_per_module_not_worse():
    """Total import edges grow as monoliths split into stores; edges per module must not rise."""
    base, now = _load(BASELINE), rm.measure(ROOT)
    base_avg = base["import_edges_with_lazy"] / max(1, base["modules"])
    now_avg = now["import_edges_with_lazy"] / max(1, now["modules"])
    assert now_avg <= base_avg, f"모듈당 평균 import 엣지가 기준선보다 높다: {now_avg:.2f} > {base_avg:.2f}"
