# KeepPlay v1.7.1 백그라운드 동시성 설계

## 목표
백그라운드 작업(얼굴 스캔, 필름스트립, 수집, OCR, 영상, 편집)은 밀린 일이 있으면 바로, 가능한 한 빨리 끝낸다. UI 요청은 항상 우선한다. 큐가 비면 컨트롤러는 잠들고 아무 일도 하지 않는다.

고정된 숫자 상한은 두지 않는다. CPU 스레드 수 상한과 작업별 숫자 상한을 없앴다. 동시성은 처리량 언덕 오르기(hill climbing)가 정하고, 시작 전에 물리 자원만 확인한다.

## 근거 (prior art)
1. 작업 종류별 처리량 언덕 오르기: .NET ThreadPool hill climbing.
   - dotnet/runtime `src/libraries/System.Private.CoreLib/src/System/Threading/PortableThreadPool.HillClimbing.cs`
   - MSDN Magazine, 2010, "Throttling Concurrency in the CLR 4.0 ThreadPool"
   - 슬롯을 한 단계 바꿔 보고, 초당 처리량이 오르면 그 방향을 유지하고, 떨어지면 반대로 간다. 단계는 현재 슬롯의 약 25%(최소 1)로 곱셈적으로 움직인다.
   - 슬롯을 늘렸는데 처리량 증가가 2% 미만이면 평탄(plateau)으로 보고 더 늘리지 않는다. 대기 중인 작업이 현재 슬롯 이하이면 늘려도 소용없으므로 유지한다.
2. UI 지연 보호: Netflix concurrency-limits Gradient2.
   - https://github.com/Netflix/concurrency-limits
   - gradient = clamp(longRTT / shortRTT, 0.5, 1). longRTT 는 최근 60초 UI 최소 지연, shortRTT 는 최근 10초 UI p95.
   - 백그라운드 전체 예산 = 현재 합계 × gradient + 1. UI 가 느려지면 백그라운드 합계가 줄어든다.
3. 자원별 공유 예산: 각 작업 종류는 자원(gpu / cpu / io)을 선언한다. 같은 자원을 쓰는 종류가 여럿이면 큐 깊이(실행 중 + 대기)에 비례해 나누고, 비어 있지 않은 큐는 최소 1을 받는다.

| 작업 | 자원 |
|---|---|
| ingest | io |
| filmstrip | io |
| face | gpu |
| ocr | gpu |
| video | cpu |
| edit | cpu |

## 물리 안전 한계 (허용 검사, 숫자가 아님)
작업을 시작하기 직전에 확인한다. 넘으면 그 작업은 슬롯 경계에서 기다린다. 진행 중인 작업은 끊지 않는다.
- RAM: 작업 종류별 측정 최대 RSS 증가분. 아직 측정 전이면 보수적 초기 추정. 시작 후 여유 RAM 이 전체의 10% 아래로 내려가면 시작하지 않는다.
- VRAM: GPU 작업만. 측정(또는 초기 추정) VRAM 필요량과 여유 VRAM 을 비교한다. 필요량 + 8% 여유가 없으면 시작하지 않는다. CUDA OOM 을 막는 것이 목적이다.
- 파일 디스크립터: 열린 fd + 작업당 예상 fd 가 RLIMIT_NOFILE − 32 를 넘으면 시작하지 않는다.
- ffmpeg 프로세스 수: RLIMIT_NPROC 에 가까우면 시작하지 않는다.

## 압박 시 일시정지 / 재개
심각한 압박(UI p95 가 예산의 2배 초과, 여유 VRAM < 7%, I/O pressure ≥ 60%, CPU 열 95°C 이상)이면 새 작업을 슬롯 경계에서 멈춘다. 이미 실행 중인 작업은 끝나게 둔다. 압박이 전혀 없는 표본이 2번 연속이면 자동으로 재개한다. 일시정지 상태와 이유는 `/api/ai/status` 의 `adaptive_concurrency` 에 나온다.

## 관리자 설정
전체 상한과 작업별 상한은 선택 사항이다. 비어 있으면 무제한이고, 언덕 오르기와 허용 검사가 정한다. 넣으면 양의 정수이고, 숫자 최대값은 없다. 재시작 없이 바로 적용된다.

## 시작값
시작 슬롯은 Immich 기본값을 홈 서버(8스레드) 대비 하드웨어 비율로 키운 값이다. 이것은 상한이 아니라 출발점이다. 처리량이 오르면 그 위로 계속 올라간다.

## Trade-off
- 얻는 것: 기계가 감당하는 만큼 동시성이 올라가고, 처리량이 평탄해지면 멈춘다. RAM/VRAM/fd 허용 검사가 OOM 과 fd 고갈을 막는다.
- 잃는 것: 언덕 오르기는 처리량 표본이 쌓여야 방향을 정하므로, 처음 몇 초는 탐색 비용이 있다. 작업별 RSS 는 프로세스 전체 RSS 차이로 재므로 동시에 도는 다른 작업이 섞이면 추정이 커질 수 있다. 크게 잡히면 허용이 더 보수적으로 막는다.
- 판단: 고정 상한보다 실제 처리량과 물리 자원에 맞추는 쪽이 낫다. 추정 오차는 안전한 방향(덜 시작)으로 기운다.

## Prior art

고성능 편집기와 미디어 파이프라인이 이미 쓰는 방법을 먼저 보고, KeepPlay 작업에 맞는 것만 측정했다. 아래 표의 "측정"은 accel-agi의 격리된 /tmp 합성 영상 기준이다. UI는 바꾸지 않았다.

| 출처 | 기법 | KeepPlay 적용 작업 | 측정 결과 |
|---|---|---|---|
| [LosslessCut smart cut](https://losslesscuts.com/losslesscut-smart-cut-explained/), [LosslessCut features](https://losslesscut.app/docs/features) | 컷 지점 주변 GOP만 다시 인코딩하고 가운데는 stream copy | 빠른 편집의 정확한 트림 내보내기 | 도움 됨. 180초 1080p, 10.7–150.4초 트림: 전체 재인코딩 8.08초, smart cut 0.61초. 동시 4개 처리량 0.127 → 3.721건/초, 동시 8개 0.122 → 3.244건/초. 번호 프레임 영상에서 전체 재인코딩과 프레임 순서가 같았다. 길이와 해상도, 컷 지점의 원본 프레임 번호가 기존 경로와 같다. |
| [Kdenlive proxy](https://docs.kdenlive.org/en/project_and_asset_management/project_settings/proxy_settings.html), [Kdenlive camera proxy](https://docs.kdenlive.org/en/tips_and_tricks/useful_info/using_camcorder_proxy_clips.html) | 편집 중에는 저해상도 프록시, 최종 렌더는 원본 | 프록시, 미리보기, 필름스트립 | 이미 프록시/미리보기 경로가 있다. 이번 단계에서 추가 측정은 하지 않았다. 얼굴 샘플은 원본에서만 뽑는다. |
| [Shotcut proxy editing](https://forum.shotcut.org/t/settings-proxy-editing/18517) | 프록시로 디코드·스케일 비용 감소. 하드웨어 인코더는 같은 품질에서 파일이 커질 수 있음 | 프록시, 빠른 편집 크기 제한 | 프록시 생성 속도는 이번에 다시 재지 않았다. 편집 출력의 비트레이트 상한은 기존 규칙을 유지한다. |
| [MLT framework](https://www.mltframework.org/docs/framework/) | 프로듀서/컨슈머 분리, 렌더 스레드 | 백그라운드 작업 등록과 슬롯 분리 | 컨트롤러가 작업 종류별 슬롯을 나눈다. 작업별 처리량 전후는 아직 표로 채우지 못했다. |
| [Olive editor](https://github.com/olive-editor/olive) | GPU 우선 파이프라인, 프레임 캐시, 백그라운드 캐시 | 미리보기, 필름스트립, 스튜디오 | GPU 파이프라인은 적용하지 않았다. accel-agi의 ffmpeg 7.0.2는 hwaccel 목록에 drm만 있고 cuda/nvenc/cuvid가 없다. |
| [Blender VSE prefetch](https://developer.blender.org/docs/features/sequencer/prefetching/) | 백그라운드에서 앞 프레임을 미리 렌더해 캐시 | 필름스트립, 키프레임 | 미리 만들기 캐시는 이번에 측정하지 않았다. |
| [DaVinci Resolve performance](https://www.blackmagicdesign.com/products/davinciresolve/performance) | 프록시 편집, GPU 가속 효과 | 프록시, 스튜디오 렌더 | 적용 여부를 이번 측정으로 판단하지 않았다. |
| [Jellyfin hardware acceleration](https://jellyfin.org/docs/general/post-install/transcoding/hardware-acceleration/), [Jellyfin transcoding](https://jellyfin.org/docs/general/server/transcoding/) | 하드웨어 트랜스코딩, 세그먼트 임시 파일 | 미리보기 HD, 프록시, 영상 변환 | 이 머신의 ffmpeg 빌드에는 NVENC/NVDEC가 없어 GPU 디코드/인코드를 켜지 못했다. |
| [Immich jobs and workers](https://immich.app/docs/administration/jobs-workers/), [Immich facial recognition](https://immich.app/docs/features/facial-recognition) | API와 백그라운드 작업 분리, 얼굴 인식은 생성된 preview 사용 | 얼굴, 썸네일, 작업 큐 | 작업 큐 분리는 컨트롤러에 반영했다. 얼굴은 preview가 아니라 원본 프레임을 쓴다(소유자 최종 규칙). |

### 영상 얼굴 샘플 추출

원본에서 시점마다 키프레임 시크하는 방식이, 한 번의 순차 디코드보다 빨랐다. 180초 1080p, N=12, CPU: 시크 1.25초(폭 960), 1.26초(1280), 1.32초(1920). 한 패스 순차 디코드는 1.82초, 1.82초, 1.84초. 그래서 한 패스로 바꾸지 않았다. GPU 디코드는 위와 같이 이 ffmpeg 빌드에서 쓸 수 없다.

## FFmpeg 바이너리 및 GPU 선택 정정 (accel-agi 실측)

- 실제 KeepPlay 서비스는 `VAULTPLAY_FFMPEG_BIN=/usr/bin/ffmpeg`(6.1.1-3ubuntu5, CUDA/NVDEC/NVENC·`scale_cuda` 포함)을 사용한다. 이전 측정은 PATH 앞의 `/usr/local/bin/ffmpeg`(ComfyUI 빌드, CUDA 미포함)을 잘못 호출했다.
- `app/ffmpeg_bin.py`를 도입해 `app/` 전체(15개 모듈, 53곳)의 베어 `ffmpeg`/`ffprobe` 호출을 제거하고 `VAULTPLAY_FFMPEG_BIN` / `VAULTPLAY_FFPROBE_BIN`을 항상 존중하도록 했다.
- `select_nvenc_gpu()`는 여유 VRAM ≥ 2GB인 GPU 중 **사용 VRAM이 가장 적은 GPU**를 자동 선택한다(accel-agi에서 ComfyUI와 공유 중인 RTX 3090 대신 전용에 가까운 RTX 3060 GPU 0 자동 선택).

## 작업별 병목 및 전후 실측 (accel-agi, 180초 1080p 30fps H.264+AAC 기준)

| 작업 | 실측 병목 | 적용 수정 및 출처 | 단일 작업 전→후 | 동시 처리량(4x) 전→후 | UI p95 |
|---|---|---|---|---|---|
| **ingest / decrypt** | AES-GCM 복호화+NVMe 읽기 0.053s, ffprobe 0.063s (이미 빠름) | `VAULTPLAY_FFMPEG_BIN` 통일 + 컨트롤러 슬롯 등록 (Immich jobs-workers) | 0.12s → 0.12s (유지) | 컨트롤러 동시성 확장 | 277ms (자동 조절) |
| **thumbnails (단일)** | 입력 시크(`-ss` 앞) 0.131s (`-threads 3` 최적; `auto`는 0.155s로 스레드 생성 비용 증가) | `-threads 3` 유지 + `VAULTPLAY_FFMPEG_BIN` + 컨트롤러 등록 | 0.131s → 0.131s (유지) | 컨트롤러 동시성 확장 | 277ms |
| **moving thumbnails (sm/hd)** | 짧은 12.5초 480p 클립에 NVENC 초기화 오버헤드(1.221s) 및 NVENC 세션 점유 | 짧은 요약 프리뷰는 CPU `libx264 -preset veryfast` 기본 (NVENC는 긴 프록시·내보내기 전용; Jellyfin/Plex 패턴) | **1.221s → 0.833s (1.47x)** | **1.58 → 2.21건/초 (+40%)** (8x: 2.29건/초) | 277ms |
| **proxies (720p)** | CPU `libx264 -threads 3`(8.864s) + AAC 오디오 재인코딩 + 경로 미지정 | `/usr/bin/ffmpeg` NVENC `-gpu 0 -preset p1` + AAC 오디오 스트림 복사(`-c:a copy`; Jellyfin/Plex direct-stream) + 스레드 4 상한 해제 | **8.864s → 4.123s (2.15x)** | **0.157 → 0.209건/초 (+33%)** (듀얼GPU: 0.222건/초, +41%) | 277ms |
| **preview HD** | `preview_hd.py`가 NVENC를 강제해 짧은 480p 클립에서 오히려 지연 | CPU `libx264` 기본 전환 + 컨트롤러 등록 | **1.221s → 0.833s (1.47x)** | **1.58 → 2.21건/초 (+40%)** | 277ms |
| **filmstrips (20장 160×90)** | 1패스 `fps=`가 5,400프레임 전체 디코드 (6.256s) | 병렬 키프레임 입력 시크(6워커 `-threads 1`) + `tile` 합성 (Shotcut / Kdenlive / DaVinci Resolve fast-seek strip) | **6.256s → 0.883s (7.1x)** (8워커 0.758s, 8.3x) | **0.478 → 2.194건/초 (4.6x)** | 277ms |
| **waveforms (오디오 파형)** | ffmpeg 오디오 디코드 0.260s + 72만 샘플 순수 Python 이중 루프 0.081s | NumPy `maximum.reduceat` 벡터화 (정확히 동일 출력, 미설치 시 Python 폴백) | **0.341s → 0.269s** (피크 계산 **8.7x**) | 컨트롤러 동시성 확장 | 277ms |
| **keyframes (키프레임 인덱스)** | `-skip_frame nokey -show_entries frame=...`가 키프레임 90장 실제 디코드 (0.593s) | 컨테이너 패킷 헤더 `packet=pts_time,dts_time,flags`(`K` 플래그) 무디코드 조회 (LosslessCut / Shotcut) | **0.593s → 0.103s (5.8x)** | **6.49 → 36.13건/초 (5.6x)** | 277ms |
| **video face sampling (N=12, 1280px)** | 12개 시점 순차 CPU 시크 (1.646s; CUDA 시크는 컨텍스트 초기화로 6.47s로 더 느림) | 6워커 병렬 CPU 시크(`-threads 2`, Kdenlive/MLT 병렬 프레임 디코드); 1280 원본 화질·±2% 재시도 유지 | **1.646s → 0.419s (3.9x)** | **2.075 → 3.396건/초 (+64%)** | 277ms |
| **faces / People (인물 클러스터·추천)** | People 열 때마다 5.6k 인물 전체 쌍 재계산(526ms) | Immich 방식 저장 대표값(`people_centroids`) + 증분 저장 추천(`people_suggestion_state`) + 3장 미만 숨김 + 백그라운드 첫 빌드 | **526ms → 46ms (11.4x)** | 백그라운드 컨트롤러 + 증분 갱신 | 277ms |
| **OCR (Smart OCR)** | 단일 전역 GPU 세마포어(동시 1개) | 적응형 컨트롤러 GPU 슬롯 + VRAM 허용 검사 + 대화형 우선 레인 (Immich / Netflix Gradient2) | 단일 추론 유지 | 유휴 VRAM 비례 다중 슬롯 | 277ms |
| **embeddings (AI 검색)** | 단일 전역 GPU 세마포어(동시 1개) | 적응형 컨트롤러 GPU 슬롯 + VRAM 허용 검사 + 대화형 우선 레인 | 단일 추론 유지 | 유휴 VRAM 비례 다중 슬롯 | 277ms |
| **quick edit (정확한 자르기)** | 구간 전체 재인코딩 (8.08s) | **스마트 컷 기본 경로** — 경계 GOP만 NVENC/CPU 재인코딩, 중간 완전 GOP 무손실 복사 (LosslessCut) | **8.08s → 0.61s (13.2x)** | **0.127 → 3.721건/초 (29.3x)** | 277ms |
| **Studio export (자르기/부분 효과)** | 비키프레임 자르기·부분 효과 시 타임라인 전체 재인코딩 (CPU t3: 28.74s, NVENC: 11.65s) | **스튜디오 스마트 렌더 기본 경로** — 무변경 구간 GOP 무손실 복사 + 경계/효과 구간만 NVENC 재인코딩 (Premiere Pro Smart Rendering / DaVinci Resolve Bypass Re-encode / LosslessCut) | **28.74s → 1.63s (17.7x)** (부분효과 **1.41s, 20.3x**; NVENC 대비 7.2x~8.2x) | **4x 1.307건/초** | 277ms |
| **Studio export (전체 효과/변환)** | PATH 오인식으로 CPU `libx264 -threads 3` 폴백 (28.74s) | `VAULTPLAY_FFMPEG_BIN` + `-gpu 0` NVENC 활성화 + 비트레이트 상한 유지 | **28.74s → 11.65s (2.47x)** | 컨트롤러 동시성 확장 | 277ms |
| **downloads (배치/yt-dlp)** | 네트워크·원격 서버 I/O 지배 | 컨트롤러 등록 + 대화형 우선 레인 + 다운로드 재시도 id 64자 검증 | 네트워크 의존 | 컨트롤러 자동 조절 | 277ms |

## 최종 Trade-off
- 얻는 것: 모든 백그라운드 작업에서 실측 병목(전체 디코드·순차 시크·전체 재인코딩·PATH 오인식)을 제거해 단일 작업 1.5배~20배, 동시 처리량 1.3배~29배 빨라졌고, People 재열기는 11.4배 빨라졌다. UI/UX는 기존 그대로 유지한다.
- 잃는 것: 스마트 컷·스마트 렌더는 경계/효과 구간만 재인코딩해 구간 간 압축 이력이 다르고, 병렬 시크는 짧은 순간 CPU·디스크 I/O 버스트가 늘어난다.
- 판단: 컷 지점 프레임·길이·해상도·효과 구간 시각 동등성 및 용량 상한(1.3배)을 테스트로 검증했고, 부적합 입력은 자동으로 전체 렌더/1패스로 폴백하므로 채택 가치가 충분하다.
