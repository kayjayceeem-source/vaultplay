# VaultPlay (v0.2.0)

독립 실행형 **MeTube 암호화 미디어 볼트 사이드카**입니다.
MeTube 본체를 수정하지 않고 `inbox/` 폴더의 완료된 영상만 감지해 **LFMEv2(AES-256-GCM, 64 KiB 청크 STREAM AEAD)** 로 암호화·읽기 검증 후 원본 평문을 안전하게 삭제하고, 전용 미디어 라이브러리 UI와 메모리 내 Range 복호화 스트리밍을 제공합니다.

## 핵심 특징
- **완전 격리:** `log-freely`·`comfyui-lfme`와 레포·DB·세션·마스터 키·HKDF 도메인(`vaultplay-media-v1:...`) 완전 분리.
- **LFMEv2 스트리밍 AEAD:** 64 KiB 청크 단위 AES-256-GCM, 헤더 40B + 컨텍스트 AAD, 원자적 임시파일→`fsync`→**전체 암호문 읽기 검증**→`os.replace`→디렉터리 `fsync`.
- **원본 안전 원칙:** 인제스트 중 어떤 오류(손상 파일, `ffprobe`/`ffmpeg` 실패, 암호화/검증 실패)가 나도 `inbox/` 원본은 그대로 보존하고 실패 이력을 기록합니다.
- **독립 인증(미공유):** Argon2id 비밀번호 해시(미존재 계정 더미 검증 포함), SHA-256 해시 세션 토큰(`HttpOnly`, `SameSite=Lax`), 세션별 `X-CSRF-Token`, 5회/15분 로그인 잠금(429), 모든 보호 API·썸네일·미리보기·스트림 미인증 시 `401`.
- **미디어 UX:** 포스터 그리드(암호화 썸네일 + 호버 미리보기), 시네마 플레이어(Range `206` 스트리밍, 이어보기, `±10s`, 배속 `0.75x~2x`, 큐·자동 다음 재생, PiP, 다크/라이트 모드), 컬렉션, 시청 기록, 암호화 큐.

## 로컬 실행 / 개발
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 1) 마스터 키 생성 (0600)
.venv/bin/python -m app.cli init-key --out ./data/master.key

# 2) 계정 생성 (비밀번호는 프롬프트/stdin 입력)
VAULTPLAY_DB=./data/vaultplay.db .venv/bin/python -m app.cli create-user --username kayjaycee --admin

# 3) 서버 실행
VAULTPLAY_DATA_DIR=./data VAULTPLAY_KEY_FILE=./data/master.key \
  .venv/bin/uvicorn --factory app.main:app_factory --host 127.0.0.1 --port 8095
```

## `accel-agi` (2번째 NVMe) 배포 가이드
확정 설정: `vault.kayjaycee.fyi` → `127.0.0.1:8095`, MeTube는 **Cloudflare Access 인증 뒤** `metube.kayjaycee.fyi` → `127.0.0.1:8081`, 저장소는 2번째 NVMe(`nvme0n1p1`)를 `/mnt/vault-nvme`에 마운트하고 기존 `timeshift/`는 보존한 채 `/mnt/vault-nvme/vaultplay/{inbox,vault,db}`만 사용합니다. 자세한 절차는 [`deploy/README.md`](deploy/README.md)를 참고하세요.

## 변경 이력
- **v0.2.0** — 원본 삭제에 실패한 뒤 남은 inbox 파일이 프로세스 재시작 후 다시 암호화되어 중복 미디어가 되던 문제를 수정. DB의 완료 작업·남아 있는 미디어·파일명·크기·SHA-256이 모두 맞을 때만 건너뛰고, 원본과 수동 정리 안내는 그대로 둔다.
- **v0.2.0** — 보안 검토 반영: `vault.kayjaycee.fyi`에도 Cloudflare Access 필수(문서), 동시 Argon2id 검증 상한, 루프백 뒤에서만 `CF-Connecting-IP` 신뢰, DB 디렉터리 0700·DB 0600, systemd 강화와 NVMe 마운트 조건, 오류 경로 마스킹 보강, 심볼릭링크 교체 차단(`O_NOFOLLOW`), 원본 삭제 실패 시 경고 기록, 암호화 큐 API·화면 관리자 전용, MeTube 이미지 고정과 컨테이너 제한, 권한 느슨한 키 파일 거부, `Secure` 쿠키는 `__Host-vp_session`, HSTS.
- **v0.2.0** — 플레이어를 닫으면 배속 토스트를 즉시 지움. 암호화 큐 실패 메시지에서 서버 절대 경로(`/tmp/...` 등)를 제거하고 파일명과 원인만 표시(저장된 이전 기록도 API 응답에서 정리). 배포 템플릿을 확정 설정으로 갱신.
- **v0.2.0** — 독립 LFMEv2 미디어 볼트 MVP.

## 테스트
```bash
.venv/bin/pytest -v
.venv/bin/python tests/verify_ui.py
```

## 오픈소스 의존성 및 라이선스
| 패키지 | 용도 | 라이선스 |
|---|---|---|
| FastAPI / Starlette | HTTP API 및 스트리밍 응답 | MIT / BSD-3-Clause |
| Uvicorn | ASGI 서버 | BSD-3-Clause |
| cryptography | AES-256-GCM / HKDF-SHA256 | Apache-2.0 / BSD-3-Clause |
| argon2-cffi | Argon2id 비밀번호 해시 | MIT |
| Pydantic | 요청 스키마 검증 | MIT |
| FFmpeg / FFprobe | 메타데이터 추출·썸네일·미리보기 생성 (CLI 호출) | LGPL / GPL (시스템 바이너리) |
| MeTube (`ghcr.io/alexta69/metube`) | 무수정 사이드카 컨테이너 | MIT |
| pytest / httpx / Playwright | 테스트 및 E2E 검증 (개발 의존) | MIT / BSD-3-Clause / Apache-2.0 |
