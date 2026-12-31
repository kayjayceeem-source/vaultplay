# KeepPlay Live Automated Check (tests/live_check/)

Playwright 기반 자동 점검 스크립트(data-testid 선택자만 사용).

## 실행 방법

### 1) 로컬 격리 Mock 점검
    PATH=/usr/bin:$PATH .venv/bin/python tests/live_check/run_live_check.py --mock --out-dir /tmp/kp-mock-check

### 2) 배포 후 라이브 점검
    KP_LIVE_BASE=https://vault.kayjaycee.fyi KP_LIVE_USER=testing \
    PATH=/usr/bin:$PATH .venv/bin/python tests/live_check/run_live_check.py \
      --out-dir /tmp/kp-live-check --ssh-host accel@192.168.68.77

(비밀번호는 환경 변수 $KEEPPLAY_TEST_PASSWORD 에서 자동으로 읽음)

라이브 점검은 시작 전에 서비스 사용자 권한으로 yt-dlp --version을 실행합니다.
다른 컴퓨터에서 실행할 때는 --ssh-host가 필요합니다.
다운로드 도구만 확인하려면 --ytdlp-only를 붙입니다.
--mock은 운영 서비스에 접근하지 않으므로 이 단계를 생략합니다.
자세한 내용은 ../../docs/YTDLP_OPERATIONS.md를 참고하세요.

## 안전 규칙
- 이번 실행에서 생성한 미디어 ID만 확인 헤더와 함께 영구 삭제하고, 생성한 임시 컬렉션만 삭제
- 휴지통 비우기, 설정 변경, 인물 초기화는 절대 수행하지 않음
