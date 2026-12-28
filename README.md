# KeepPlay (v1.0.0)

크로스 플랫폼(**Linux / macOS / Windows**) 자가 호스팅 **암호화 미디어 볼트 & 내장 `yt-dlp` 다운로더**입니다.
영상·MP3·사진·문서를 **LFMEv2 (AES-256-GCM, 64 KiB 청크 STREAM AEAD)** 로 암호화·읽기 검증 후 보관하며, 평문 디스크 유출 없이 메모리 내 Range 복호화 스트리밍·통합 QuickView·비파괴 편집·멀티유저 용량 관리를 제공합니다.

## 핵심 특징
- **완전 암호화 볼트 (LFMEv2):** 64 KiB 청크 단위 AES-256-GCM, 헤더 40B + 컨텍스트 AAD, 원자적 임시파일 → `fsync` → 전체 읽기 검증 → `os.replace`.
- **OS 공용 암호화 키 (`VAULTPLAY_KEY_MODE`):** 첫 실행 자동 `0600` 키 생성(`auto`), 파일 기반(`file`), 비밀번호 잠금 `master.key.enc` (`passphrase`, `scrypt` + AES-256-GCM, 웹 잠금 해제 화면 지원).
- **내장 `yt-dlp` 듀얼 다운로더:**
  - **Low Floor:** 상단 바 빠른 `[다운로드]` 팝오버(4종 프리셋).
  - **High Ceiling:** 전용 `다운로드` 탭 — 9단계 화질 프리셋(`best`~360p, `audio_best`, `MP3`), 멀티 URL 일괄 붙여넣기, YouTube 채널/재생목록 자동 감지, 스마트 YouTube 속도 조절 & HTTP 429 지수 백오프, 사용자별 LFME2 암호화 `cookies.txt`, 안전 허용목록 `yt-dlp` 플래그, 서버 페이지네이션(`10/25/50/100`), 목록/썸네일 보기 전환 및 즉시 줌.
- **통합 QuickView & 실시간 MP3 이퀄라이저:** Web Audio API `AnalyserNode` 실시간 이퀄라이저(유휴 CPU 0%), 원클릭 좌측 사이드바 작업 표시줄 최소화(미니 이퀄라이저 & 연속 재생).
- **멀티유저 격리 & 관리자 튜닝:** 사용자별 지정 저장 용량 한도(GB, 숫자 통계만 노출), 재시작 없는 실시간 동시성 튜닝 API, `yt-dlp` 자동 업데이트, 선택적 `ml-svc` 의미 검색(미연결 시 즉시 제목/태그 검색 폴백), 크로스 OS 255자 안전 이름 규칙.

## Visual Tour (v1.0.0)

> All screenshots below use 100% synthetic generated demo media.

### Encrypted Media Library, Unified Search & Instant Zoom
![KeepPlay Library Search and Zoom](docs/screenshots/01-library-search-zoom.png)
*Unified search bar (lexical + optional `ml-svc` semantic search) with instant `Shift + Wheel` gallery zoom and left-sidebar taskbar.*

### High-Ceiling Downloader (MeTube Parity+)
![KeepPlay High-Ceiling Downloads Tab](docs/screenshots/03-downloads-high-ceiling-options.png)
*9 granular quality presets (`best` through `360p`, `audio_best`, `MP3`), YouTube channel/playlist auto-detection, smart YouTube pacing & 429 backoff, per-user LFME2-encrypted `cookies.txt`, and allowlisted `yt-dlp` flags.*

### Download History Thumbnail View & Server Pagination
![KeepPlay Downloads Thumbnail View](docs/screenshots/04-downloads-thumbnail-pagination.png)
*Switch between List and Thumbnail views (sharing the same justified gallery zoom) with server-side pagination (`10 / 25 / 50 / 100` per page).*

### Unified Left-Sidebar Taskbar & Floating Queue Popover
![KeepPlay Sidebar Taskbar Download Popover](docs/screenshots/05-sidebar-taskbar-download-popover.png)
*Single compact download status item inside the left-sidebar taskbar with a click-to-open floating details popover.*

### Unified QuickView MP3 Player & Real-Time Equalizer
![KeepPlay QuickView MP3 Equalizer](docs/screenshots/06-quicklook-mp3-equalizer.png)
*Real-time Web Audio API equalizer rendered directly inside KeepPlay's unified QuickView overlay, with one-click minimize to the sidebar taskbar.*

### Minimized Sidebar Audio Player with Live Equalizer
![KeepPlay Sidebar Minimized MP3 Equalizer](docs/screenshots/07-sidebar-minimized-mp3-equalizer.png)
*Keep listening with compact live equalizer bars and transport controls inside the left-sidebar taskbar while browsing other views.*

### Multi-User Quotas, Live Concurrency Tuning & System Settings
![KeepPlay Admin Quotas and Concurrency](docs/screenshots/08-settings-admin-concurrency-quotas.png)
*Per-user designated storage quotas (numeric metrics only — full privacy isolation), runtime concurrency tuning without restart, `yt-dlp` auto-updater, OS-portable key mode, and `ml-svc` semantic search status.*

### Clickable Version Badge & Patch Notes
![KeepPlay Patch Notes Modal](docs/screenshots/09-version-patch-notes-modal.png)
*Click the `v1.0.0` version pill in the sidebar footer or settings header to view structured release notes.*

## 로컬 실행 / 개발
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 1) 마스터 키 생성 (또는 VAULTPLAY_KEY_MODE=auto 로 첫 실행 자동 생성)
.venv/bin/python -m app.crypto init-key --out ./data/master.key
# 비밀번호로 래핑하려면:
# .venv/bin/python -m app.crypto wrap-key --in ./data/master.key --out ./data/master.key.enc

# 2) 계정 생성 (비밀번호는 프롬프트/stdin 입력)
VAULTPLAY_DB=./data/vaultplay.db .venv/bin/python -m app.cli create-user --username kaycee --admin

# 3) 서버 기동
VAULTPLAY_VAULT_DIR=./data/vault \
VAULTPLAY_INBOX_DIR=./data/inbox \
VAULTPLAY_DB=./data/vaultplay.db \
VAULTPLAY_KEY_FILE=./data/master.key \
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8089
```

## 테스트
```bash
.venv/bin/python -m pytest -q
for f in app/static/*.js; do node --check "$f"; done
```

## 보안 설계 요약
- **인증:** Argon2id 비밀번호 해시(미존재 계정 더미 검증 포함), SHA-256 해시 세션 토큰(`HttpOnly`, `SameSite=Lax`), 자동 HTTPS `__Host-` 세션 쿠키, 세션별 `X-CSRF-Token`, 로그인 실패 5회/15분 잠금(429).
- **권한 & 격리:** 모든 보호 API·썸네일·미리보기·스트림은 미인증 시 `401`. 사용자별 미디어·컬렉션·쿠키·의미 검색 벡터는 `owner_user_id` 기준 완전 격리.
- **다운로더 안전:** `yt-dlp` 추가 플래그 엄격 허용목록 검증(`--exec`, `--paths`, `--output`, `--cookies`, `--proxy` 등 즉시 400 차단), 사용자 `cookies.txt` LFME2 암호화 보관 및 작업 종료 즉시 임시 파일 `unlink`.


## Smart RAM Staging (Linux systemd)

On Linux hosts with >= 32 GiB RAM, KeepPlay automatically stages Studio warm-up, pre-renders, exports, and downloads in a private `0700` directory under `/dev/shm` (falling back cleanly to disk on macOS, Windows, or low-memory hosts). If your systemd unit isolates `/dev/shm`, install the optional drop-in template:

```bash
sudo mkdir -p /etc/systemd/system/vaultplay.service.d
sudo cp deploy/systemd/40-keepplay-ram-staging.conf /etc/systemd/system/vaultplay.service.d/
sudo systemctl daemon-reload && sudo systemctl restart vaultplay.service
```

## 선택 AI 기능 (얼굴 스캔 · 스마트 OCR)

```bash
.venv/bin/python tools/install_ai.py          # requirements-ai.txt 설치 + 얼굴 모델(yunet.onnx, sface.onnx) 내려받기 및 SHA-256 검증
.venv/bin/python tools/install_ai.py --check  # 설치 여부만 확인
```

구성요소나 모델이 없으면 인물 화면과 AI 설정 화면에 한국어 안내가 표시됩니다.
