# VaultPlay (v0.2.6)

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

# 또는 v0.2.5 실행기 (ComfyUI와 같은 --listen 방식)
VAULTPLAY_DATA_DIR=./data VAULTPLAY_KEY_FILE=./data/master.key .venv/bin/python -m app            # 127.0.0.1:8095 (이 컴퓨터에서만)
VAULTPLAY_DATA_DIR=./data VAULTPLAY_KEY_FILE=./data/master.key .venv/bin/python -m app --listen    # 0.0.0.0:8095 (LAN 공개)
.venv/bin/python -m app --listen 192.168.68.77 --port 9000                                        # 지정한 주소에만 바인드
```

`--listen` 규칙: 옵션을 빼면 `VAULTPLAY_LISTEN` → `VAULTPLAY_HOST` → `VAULTPLAY_BIND_HOST` → `127.0.0.1` 순서로 정하고, `--listen`만 쓰면 `0.0.0.0`, `--listen 주소`는 그 주소에 바인드합니다. 포트는 `--port` → `VAULTPLAY_PORT` → `VAULTPLAY_BIND_PORT` → `8095`입니다. 세션 쿠키 `Secure`는 `--cookie-secure true|false|auto` 또는 `VAULTPLAY_COOKIE_SECURE`로 정합니다. 따로 지정하지 않으면 루프백에서는 `true`, LAN 주소에서는 `auto`이고 시작할 때 경고를 남깁니다. `auto`는 HTTPS이거나 루프백 프록시가 보낸 `X-Forwarded-Proto: https`일 때만 `Secure`를 붙이고, LAN 클라이언트가 보낸 `X-Forwarded-Proto`는 믿지 않습니다. 기존 `uvicorn --factory app.main:app_factory` 실행과 systemd 설정은 그대로 동작합니다.

## `accel-agi` (2번째 NVMe) 배포 가이드
확정 설정: `vault.kayjaycee.fyi` → `127.0.0.1:8095`, MeTube는 **Cloudflare Access 인증 뒤** `metube.kayjaycee.fyi` → `127.0.0.1:8081`, 저장소는 2번째 NVMe(`nvme0n1p1`)를 `/mnt/vault-nvme`에 마운트하고 기존 `timeshift/`는 보존한 채 `/mnt/vault-nvme/vaultplay/{inbox,vault,db}`만 사용합니다. 자세한 절차는 [`deploy/README.md`](deploy/README.md)를 참고하세요.

## 변경 이력
- **v0.2.6** — 직접 업로드는 «업로드» 컬렉션에 자동 정리되고, 폴더를 끌어다 놓으면 폴더 이름의 컬렉션으로 들어간다. 열린 컬렉션이나 사이드바 컬렉션에 놓으면 그 컬렉션에도 추가된다. 컬렉션 이름은 더블클릭·우클릭·헤더에서 바로 바꿀 수 있다. Shift+휠 썸네일 크기 조절이 즉시 반응한다. 영상 플레이어와 미니 플레이어에 같은 비율·비슷한 길이의 영상을 무작위로 넘기는 ▲/▼ 바가 있고, 다음 영상을 미리 받아 둔다. 미니 플레이어에서는 이 바가 평소 숨고 hover 때 나타나며, YouTube Shorts처럼 음소거 버튼과 hover 볼륨 슬라이더가 있다. 넘길 때 음소거·볼륨·배속과 미니 플레이어 위치·크기는 유지된다.
- **v0.2.5** — `python -m app --listen [주소] --port 포트` 실행기와 쿠키 `Secure=auto`(LAN HTTP 로그인 가능, 루프백 프록시의 `X-Forwarded-Proto`만 신뢰)를 추가. 사이드바 "테마" 팝업이 화면 위쪽이 아니라 버튼 바로 오른쪽에 뜨도록 수정. 전체 Quick Look 플레이어·미니 플레이어·편집 화면의 배경, 유리 패널, 탐색바, 버튼 hover/active가 선택한 색상 테마를 아주 연하게 반영.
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
