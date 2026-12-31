# KeepPlay v1.8 전체 리팩터링 계획 (Phase A: 도구·기준선·계획)

기준 코드: v1.7.2.1 (`ff93af6`), 브랜치 `refactor/v1.8`, 작업 폴더 `/workspace/kp-v18`.
목표: **사용자 경험**. 구조 지표는 그 목표를 지키는 수단이다. 화면과 동작은 바꾸지 않는다.
얼굴 규칙과 얼굴 검출 동작은 건드리지 않는다(별도 결정 대기).

> 순서: 기능 작업(다운로드 속도 제한, 높은 OS 배율에서 Studio 배치, 제대로 된 모바일 배치)이 리팩터링보다 먼저다(Kaycee, 12-31 6:23 PM ET).
> 리팩터링은 그 기능들이 배포된 릴리스 위로 **rebase** 한 뒤 시작한다. 그때 구조 지표와 UX 기준선을 다시 재서 이 문서의 기준선을 갱신한다.

## 1. 구조 지표 기준선 (v1.7.2.1)

도구: `python tools/refactor_metrics.py [--details] [--json 파일]`. 정의는 도구 맨 위 설명에 있다.
기준선 파일: `docs/metrics/baseline-v1.7.2.1.json`. 래칫 파일: `docs/metrics/ratchet-v1.8.json`. 검사: `tests/test_ratchets.py`.

| 지표 | v1.7.2.1 | F401 제거만 했을 때(시험, 커밋 안 함) | v1.8 목표 |
| --- | ---: | ---: | ---: |
| 모듈 수 | 90 | 90 | 늘어도 됨(쪼개면 늘어남) |
| import 깊이(맨 위 import 최장 사슬, 모듈 수) | 16 | 13 | ≤ 8 |
| 맨 위 import 순환 | 0 | 0 | 0 유지 |
| 지연 import 포함 순환 묶음 / 그 안 모듈 수 | 1 / 36 | 1 / 34 | 0 / 0 |
| import 간선(맨 위 / 지연 포함) | 375 / 464 | 363 / 452 | 지연 포함 ≤ 380 |
| 최대 fan-out(지연 포함, `app.main`) | 35 | 35 | ≤ 25 |
| 함수 안 지연 import | 155 | 154 | ≤ 40 (순환을 숨기는 지연 import 제거) |
| 500줄 넘는 파일 | 30 | 30 | 0 (새 파일은 500줄 이하) |
| 80줄 넘는 함수 | 74 | 73 | ≤ 20 |
| 가장 긴 함수 | 593 (`editor._run_job`) | 593 | ≤ 120 |
| 모듈 경계를 넘는 비공개(`_이름`) 사용 | 87 | 86 | 0 |
| DB 층(`app/db.py`) 밖 raw SQL 문자열 | 625 | 625 | 라우트 파일 0, 전체 ≤ 300 |
| DB 층 밖 execute 호출 | 591 | 591 | ≤ 300 |

가장 긴 import 사슬(16): `__main__ → main → routes_studio → studio → studio_warmup → studio_render → studio_render_filters → studio_render_overlays → editor → smart_cut → editor_ffmpeg → proxy → media_timeline_cache → staging → ram_staging → config`.

500줄 넘는 파일(줄 수): downloader 2648, routes_media 1635, ai_search 1430, ingest 1326, adaptive_controller 1215, db 1150, studio 1136, face_engine 1122, editor 1032, downloader_engine 960, people_suggestions 902, editor_ffmpeg 881, studio_warmup 843, media_timeline_cache 810, routes_extras 794, crypto 788, studio_render 769, compress 727, proxy 724, studio_projects 684, routes_downloads 682, semantic_search 643, studio_render_overlays 597, routes_people 585, audio_extract 559, routes_studio 551, routes_export 545, routes_library 538, routes_system 514, routes_events 502.

F401 시험 결과: ruff 가 쓰지 않는 import 106개를 찾았다. 지우면 import 깊이가 16 → 13, 지연 순환 모듈이 36 → 34 로 줄었다. 교훈대로 줄어드는 것은 **안 쓰는 import 삭제**에서 나오고, 패키지 재배치에서 나오지 않는다. 이 변경은 커밋하지 않고 되돌렸다(기능 작업이 먼저이므로 앱 코드는 그대로 둔다). 나중에 Phase B 에서 다시 한다.

래칫 규칙: 모든 지표는 래칫 값 이하이어야 한다. 모듈별 fan-out 은 그 모듈의 래칫 값 이하, 새 모듈은 최대 fan-out 이하. 500줄 넘는 파일은 늘 수 없고 새 긴 파일은 금지. 래칫 값은 v1.7.2.1 기준선보다 클 수 없다(올리기 금지). 줄였으면 래칫 파일도 같이 낮춘다.

## 2. UX 기준선 (격리 mock, 합성 영상만)

도구: `python tools/ux_baseline.py --items 400 --people 300 --idle-sec 30 --json docs/metrics/ux-baseline-v1.7.2.1.json`.
조건: 미디어 400개(실제 암호화된 영상·썸네일), 인물 300명, 데스크톱 1440×900, 서버는 실제 실행처럼 ingest 별도 프로세스 사용. DB·vault·inbox·tmp·yt-dlp venv·쿠키·HOME 은 모두 새 임시 폴더. 유휴를 재기 전에 프록시·영상 얼굴 백필 대상을 "처리 끝"으로 표시해 배경 작업이 없는 보관함으로 만들었다(규칙은 바꾸지 않음).
주의: 측정한 박스의 부하 평균이 11~16(8코어)이라 시간 값은 ±15% 흔들릴 수 있다. 단계마다 같은 도구로 전후를 같은 날 잰다.

| 항목 | 기준선 | v1.8 목표 |
| --- | ---: | ---: |
| 첫 로그인 뒤 첫 카드 / 첫 화면 썸네일 | 558 / 646 ms | 나빠지지 않음 |
| 보관함 다시 열기: 첫 카드 / 썸네일 | 163 / 163 ms | ≤ 기준선 |
| 인물 탭 열기(보관함 → 인물) | 85 ms | ≤ 기준선 |
| 인물 → 보관함 | 66 ms | 나빠지지 않음 (탭 전환 속도는 절대 후퇴 금지) |
| 보관함 → 쇼츠 / 쇼츠 → 편집본 / 편집본 → 보관함 | 67 / 67 / 67 ms | 나빠지지 않음 |
| 목록 API p50 / p95 | 8.0 / 10.5 ms | ≤ 기준선 |
| 유휴 브라우저 요청(SSE 제외, 30초) | 0 | 0 유지 |
| 유휴 서버 DB 쿼리 | 77 / 30초 = 2.57/초 (새 DB 연결 11개) | ≤ 0.1/초, 목표 0 |
| 유휴 서버 CPU | 0.13% (한 코어 기준) | ≤ 0.2% 유지 |
| 유휴 메모리(서버 + 자식 RSS) | 164 MB | 늘지 않음 |
| 배경 묶음 작업 중 보관함 열기: 첫 카드 / 썸네일 | 180 / 225 ms (유휴보다 +11% / +38%) | 유휴 대비 +10% 이내 |
| 배경 묶음 작업 중 인물 탭 열기 | 135 ms (유휴 85 ms, +60%) | 유휴 대비 +10% 이내 |
| 배경 묶음 작업 중 목록 API p95 | 26.4 ms (유휴 10.5 ms) | 유휴 대비 +20% 이내 |
| 배경 묶음 작업 중 메모리 | 736 MB | 기록만 |

배경 묶음 작업 = 내려받기 완료 뒤 등록(ingest)을 흉내 낸 스레드 4개(27초 동안 122개 등록) + 얼굴 스캔(대기 405 → 471: 새 항목이 스캔보다 빨리 들어옴). 실제 yt-dlp 네트워크 내려받기는 하지 않았다.

### 시간이 어디에 쓰이나 (배경 묶음 작업 중, py-spy 100 Hz, 서버 프로세스와 자식)

- CPU(한 코어 기준): 웹 프로세스 Python 76%, ingest 자식 5%, ffmpeg/ffprobe 1%.
- Python 표본 분류: 얼굴 검출 `OnnxFaceBackend._detect_locked` 19.5%, `db.open_connection`(연결마다 PRAGMA 6개) 12.7%, 조건 대기 17%, WebP 저장 4.6%, 암호화 2%.
- 결론: 배경 일(얼굴 검출, DB 연결 열기, 썸네일 인코딩)이 **웹 프로세스 안에서** 돈다. 그래서 같은 프로세스의 요청 처리와 GIL·스레드를 나눠 쓰고 UI 가 느려진다. 디스크·네트워크·ffmpeg 가 병목이 아니다.

## 3. 지금 구조: 웹 프로세스 안에서 도는 배경 일

| 일 | 위치 | 실행 방식 | 우선순위 |
| --- | --- | --- | --- |
| 내려받기 조정(대기열, 배차, 깨우기, 감시, 자동 업데이트) | `downloader.py` DownloadWorker | 스레드 kp-dl-dispatch, kp-dl-wake, kp-dl-watchdog(10초), keepplay-ytdlp-autoupdate + 스레드 풀 | 보통 |
| 내려받기·inbox 등록(ingest) | `ingest_process.py` IngestProcess | **이미 별도 자식 프로세스**, 파이프로 일 전달, 놀면 파이프에서 멈춤 | nice 15 |
| inbox 감시 | `ingest.py` IngestWorker | 스레드 vaultplay-ingest, poll_interval 마다 확인 | 보통 |
| 프록시·필름스트립·키프레임·파형(썸네일류 준비) | `proxy.py` ProxyWorker, `media_timeline_cache.py` | 스레드 vp-proxy-N + 풀, 할 일이 없으면 30초마다 DB 확인 | nice 10 |
| 얼굴 스캔·OCR·영상 얼굴 백필 | `ai_search.py` AISearchEngine, `face_engine.py` | 스레드 keepplay-ai + 풀 vp-face-scan, 15초 대기 | nice 10 |
| 의미 검색 색인 | `semantic_search.py` | 스레드 keepplay-semantic-indexer | 보통 |
| 편집·Studio 렌더·Studio 미리 준비 | `editor.py`, `studio.py`, `studio_warmup.py` | 스레드 풀, sweeper 60초 | 보통 |
| 적응형 동시 수 조절 | `adaptive_controller.py` CONTROLLER | 스레드 kp-adaptive, 바쁘면 3초마다 | 보통 |
| SSE 푸시 | `routes_events.py` EventHub | asyncio, 쓰기 때 깨어남, 25초 heartbeat | 웹에 남김 |

문제: ingest 만 별도 프로세스다. 나머지는 스레드라서 GIL 과 프로세스 CPU 를 웹 요청과 같이 쓴다. 스레드 풀은 격리가 아니다(12-31 교훈).

## 4. 목표 구조

### 4.1 모듈 층 (아래에서 위로만 import)

1. `app/core/` 바닥층: 설정, 경로, 암호화, DB 연결·스키마, 이벤트 기록, 작업 표. **앱의 다른 모듈을 import 하지 않는다.**
2. `app/store/` 데이터 층: 미디어, 인물, 다운로드, 컬렉션의 SQL 을 모아 둔 곳. core 만 import.
3. `app/media/` 처리 층: ffmpeg, 썸네일, 프록시, 얼굴, ingest 함수. core·store 만 import.
4. `app/worker/` 작업 프로세스 진입점과 작업 실행기. media 이하만 import.
5. `app/web/` 라우트와 SSE. store·media 의 공개 함수만 부르고 SQL 을 직접 쓰지 않는다.
6. `app/main.py` 조립.

검사: 층 방향을 어기는 import 가 있으면 실패하는 테스트를 추가한다(log-freely `tests/test_v2340_role_split.py` 방식).

### 4.2 작업 프로세스 분리

- 프로세스: **web**(HTTP, SSE, 작업 넣기) + **worker**(배경 작업 전부) + 이미 있는 **ingest 자식**. 처음에는 worker 하나를 두고, 측정해서 필요하면 얼굴 스캔만 따로 뗀다.
- 대화 방법: 같은 SQLite 의 작업 표. web 은 작업을 넣고, worker 는 집어서 처리하고, 결과와 진행률은 이벤트 표에 쓴다. web 의 SSE 가 그 이벤트를 사용자별로 밀어 준다. 프로세스 사이 알림은 작업 표에 넣은 뒤 파이프/소켓 한 번 깨우기로 한다(폴링 없음).
- 우선순위: worker 는 nice 15, I/O 는 idle 등급(`background_priority.py` 재사용). UI 요청은 늘 먼저다.
- ffmpeg·NVENC 한도: 지금 ingest 자식처럼 worker 가 부모(web)에게 허가를 받는다. 전체 한도는 하나로 유지.
- 놀 때: worker 는 할 일이 없으면 멈춤 상태로 기다린다. 나중에 log-freely 처럼 오래 놀면 끝나고 일이 생기면 켜지게 할 수 있다(`docs/WORKER_ON_DEMAND.md`).
- 고장: worker 가 죽으면 web 이 다시 띄우고, 처리 중이던 작업은 작업 표에서 다시 대기 상태가 된다. web 은 worker 없이도 보관함 보기·재생이 된다.
- 보장 목표: 어떤 배경 묶음 작업 중에도 보관함 열기·탭 전환이 유휴 대비 +10% 이내.

참고한 설계:
- Immich: 같은 서버 코드를 두 역할로 띄운다. `api` 는 요청만 받고, `microservices` 는 썸네일·인코딩 같은 작업을 처리한다(`IMMICH_WORKERS_INCLUDE/EXCLUDE`). 작업은 대기열(Redis)로 넘긴다. ML 은 별도 Python 서비스다. https://docs.immich.app/developer/architecture , https://immich.app/docs/administration/jobs-workers
- log-freely(여기): web 은 `bg_job` 표에 작업을 쓰고 변환·OCR·ML 을 하지 않는다. worker 는 `python -m core.worker` 로 따로 돌고 포트를 열지 않는다. 둘은 DB 작업 표로만 대화한다. 웹이 `work/` 를 import 하지 않는지 테스트가 검사한다. (`docs/MODULE_MAP.md`, `docs/refactor/worker_plan.md`)
- KeepPlay 자신: v1.7.2 의 ingest 자식 프로세스(`app/ingest_process.py`)가 이미 같은 방식이다. 이것을 worker 전체로 넓힌다.
- PhotoPrism: Go 로 된 한 서비스 안에서 색인·썸네일 worker 를 돌린다. Jellyfin: .NET 서버. 둘 다 참고만 하고, 언어를 바꿀 근거로는 쓰지 않는다(6절).

## 5. 유휴 DB 쿼리 원인과 고칠 계획

기준선 30초 동안 새 DB 연결 11개:
- `proxy.py:_claim_next < _loop`: 8개. 할 일이 없어도 30초마다 프록시 대상이 있는지 DB 를 본다.
- `downloader.py:_watchdog_check < _watchdog_loop`: 3개. 10초마다 대기 중인 다운로드 수를 센다.

고칠 계획: 두 루프 모두 **일이 들어올 때 깨우는 방식**으로 바꾼다. 다운로드 작업 추가, 새 미디어 등록, 설정 변경 때 Event 를 켠다. 시간 초과 확인은 안전망으로만 길게(예: 10분) 둔다. 연결을 열 때 실행하는 PRAGMA 6개가 쿼리 수의 대부분이라, 연결 수를 줄이면 쿼리도 같이 준다. 연결 재사용(스레드별 연결)은 그 다음 선택지이고, 먼저 깨우기 방식으로 충분한지 잰다.
목표: 유휴 DB 쿼리 2.57/초 → 0.1/초 이하.

## 6. 다른 언어·런타임 검토

원칙: 프로파일에서 **Python 자체가** 병목일 때만 언어를 바꾼다.

| 후보 | 바꾸는 경로 | 프로파일 근거 | 기대 효과 | 비용 | 판단 |
| --- | --- | --- | --- | --- | --- |
| Go/Rust 미디어·썸네일 서버 | 썸네일·프록시 생성과 제공 | 배경 중 CPU 는 얼굴 검출(ONNX, 네이티브) 19.5%, DB 연결 12.7%, WebP 4.6%. 요청 처리 자체는 유휴 p95 10.5 ms | 배경 일을 다른 프로세스로 옮기는 효과는 Python 별도 프로세스로도 얻는다 | 두 번째 도구 체인, accel-agi(Mint) 빌드·배포, 암호화 형식(LFMEv2) 재구현, 다음 에이전트의 DX 저하 | 하지 않음 |
| Caddy/nginx 정적·Range 제공 | 정적 파일, 영상 Range 응답 | ffmpeg 1%, 스트리밍 병목 근거 없음. 영상은 암호화되어 있어 서버가 복호화해야 하므로 정적 제공이 안 됨 | 거의 없음 | 배포 구성 추가, 권한·복호화 경로 복잡 | 하지 않음 |
| 컴파일 worker(Go/Rust) | 배경 작업 프로세스 | 병목은 "웹 프로세스 안에서 도는 것"이지 Python 속도가 아님 | 프로세스 분리 효과와 같음 | 위와 같음 | 하지 않음 |
| 프런트엔드 빌드 도구(번들·압축) | 첫 화면 로드 | 첫 로그인 첫 카드 558 ms 중 서버·네트워크 비중은 아직 안 나눔 | 측정 전에는 모름 | 빌드 단계 추가 | 보류. 첫 로드 시간을 구간별로 잰 뒤 판단 |

다시 볼 조건: worker 분리 뒤에도 UI 지연이 남고, 그때 프로파일에서 Python 바이트코드 실행이 요청 경로의 큰 몫이면 다시 검토한다.

## 7. 큰 파일 나누기 계획

동작은 그대로 두고, 한 파일은 한 가지 일만 하게 나눈다. 다른 모듈이 쓰던 이름은 원래 파일에서 다시 내보내 호출 쪽을 바꾸지 않는다(기존 `# noqa: F401 - public re-exports` 방식). 테스트는 동작만 확인한다.

| 파일(줄) | 나눌 조각 |
| --- | --- |
| downloader 2648 | 대기열·배차 / 작업 실행 / 재시도·속도 제한 처리 / 감시·자동 업데이트 / 직렬화 |
| routes_media 1635 | 목록·페이징 / 스트리밍·Range / 썸네일 / 수정·삭제 / 직렬화(일부는 helpers 로 이미 이동) |
| ai_search 1430 | 엔진 루프 / 얼굴 스캔 / 영상 얼굴 백필 / OCR / 설정 |
| ingest 1326 | 파일 판별 / 탐색·썸네일 생성 / 암호화·등록 / inbox 감시 |
| adaptive_controller 1209 | 측정 / 조절 규칙 / 컨트롤러 루프 |

## 8. 단계 (각 단계 약 30분, 가능하면 서로 다른 파일)

모든 단계 공통: 시작 전에 기능 릴리스 위로 rebase, 구조 지표·래칫, 관련 targeted 테스트, UX 도구 전후 측정, 커밋. 단계마다 "좋아지는 UX 항목과 예상 폭"을 적는다. 예상은 측정 전까지 추정이다.

| 단계 | 내용 | 주로 만지는 파일 | 좋아지는 것(예상) |
| --- | --- | --- | --- |
| B | rebase 뒤 기준선 다시 재기, 안 쓰는 import 삭제(F401) | 여러 파일의 import 줄만 | 깊이 16 → 약 13, 동작 변화 없음 |
| C | 프록시 루프를 깨우기 방식으로 | `proxy.py` | 유휴 DB 2.57 → 약 0.7/초 |
| D | 다운로드 감시를 깨우기 방식으로 | `downloader.py` (감시 부분만) | 유휴 DB → 0.1/초 이하 |
| E | 작업 표와 worker 진입점 뼈대(아직 아무 일도 옮기지 않음) | 새 `app/worker/`, `db.py` 스키마 추가 | 준비 단계, UX 변화 없음 |
| F | 프록시·썸네일 준비를 worker 로 | `proxy.py`, `main.py` | 배경 중 썸네일 +38% → +10% 이내 |
| G | 얼굴 스캔·OCR 을 worker 로(얼굴 규칙 그대로) | `ai_search.py`, `main.py` | 배경 중 인물 탭 +60% → +10% 이내 |
| H | 내려받기 조정을 worker 로 | `downloader.py`, `routes_downloads.py` | 배경 중 보관함 열기 +11% → +10% 이내 |
| I | 편집·Studio 렌더를 worker 로 | `editor.py`, `studio.py` | 렌더 중 UI 지연 감소 |
| J | 층 검사 테스트, core 바닥층 정리 | 새 테스트, `config.py`·`crypto.py` | 깊이 감소 |
| K | 지연 import 순환 끊기 | 순환 36개 모듈 중 연결 지점 | 순환 모듈 36 → 0 |
| L | downloader 나누기 | `downloader.py` | 긴 파일 -1 |
| M | routes_media 나누기, 라우트 SQL 을 store 로 | `routes_media.py`, 새 store | 긴 파일 -1, 라우트 SQL 감소 |
| N | ai_search, ingest, adaptive_controller 나누기(각각 한 단계씩) | 각 파일 | 긴 파일 -3 |
| O | 모듈 경계 비공개 사용 정리 | 해당 모듈 | 비공개 사용 87 → 0 |
| P | 전체 스위트, 모든 버튼 실제 클릭, 해커-도로 검토, 배포 | - | 최종 확인 |

C 와 D 는 파일이 달라 동시에 할 수 있다. F~I 는 모두 `main.py` 를 건드리므로 한 번에 하나씩 한다(12-31 교훈: 같은 파일을 만지는 작업은 병렬로 하지 않는다).

## 9. trade-off

- 얻는 것: 배경 작업이 웹 프로세스 밖으로 나가 묶음 작업 중에도 UI 가 유휴 때처럼 반응한다. 유휴 DB 쿼리가 0 에 가까워진다. 구조 지표를 래칫이 지킨다.
- 잃는 것: 프로세스가 하나 늘어 메모리가 조금 늘고(ingest 자식 방식과 같음), 작업 표와 프로세스 관리 코드가 생긴다. 단계가 많아 시간이 든다.
- 판단: 프로파일에서 배경 일이 웹 프로세스 CPU 의 대부분(76%)을 쓰므로 분리할 가치가 있다. 언어 변경은 근거가 없어 하지 않는다.
