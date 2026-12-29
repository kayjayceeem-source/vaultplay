# KeepPlay Live Automated Check (tests/live_check/)

Playwright 기반 자동 점검 스크립트(data-testid 선택자만 사용).

## 실행 방법

### 1) 로컬 격리 Mock 점검
    PATH=/usr/bin:$PATH /workspace/vaultplay/.venv/bin/python tests/live_check/run_live_check.py --mock --out-dir /tmp/kp-mock-check

### 2) 배포 후 라이브 점검
    KP_LIVE_BASE=https://vault.kayjaycee.fyi KP_LIVE_USER=testing \
    PATH=/usr/bin:$PATH /workspace/vaultplay/.venv/bin/python tests/live_check/run_live_check.py \
      --out-dir /tmp/kp-live-check --ssh-host accel@192.168.68.77

(비밀번호는 환경 변수 $KEEPPLAY_TEST_PASSWORD 에서 자동으로 읽음)

## 안전 규칙
- 스크립트가 생성한 미디어·임시 컬렉션만 정리(소프트 휴지통 이동 / 임시 컬렉션 삭제)
- 영구 삭제, 휴지통 비우기, 설정 변경, 인물 초기화는 절대 수행하지 않음
