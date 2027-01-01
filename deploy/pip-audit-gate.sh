#!/bin/bash
# 의존성 보안 게이트. 사용: deploy/pip-audit-gate.sh [추가 freeze 파일...]
# 예외는 deploy/pip-audit-ignore.txt 에 적힌 것만 적용한다. 그 밖의 취약점이 있으면 실패한다.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AUDIT="${PIP_AUDIT:-pip-audit}"
args=()
while read -r id rest || [ -n "$id" ]; do
  case "$id" in ''|'#'*) continue ;; esac
  args+=(--ignore-vuln "$id")
done < "$ROOT/deploy/pip-audit-ignore.txt"
fail=0
for f in requirements.txt; do
  echo "== $f"
  "$AUDIT" -r "$ROOT/$f" --progress-spinner off --desc off "${args[@]}" || fail=1
done
for f in "$@"; do
  echo "== $f"
  "$AUDIT" -r "$f" --no-deps --disable-pip --progress-spinner off --desc off "${args[@]}" || fail=1
done
exit "$fail"
