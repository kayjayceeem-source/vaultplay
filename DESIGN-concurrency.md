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

## 작업별 병목

| 작업 | 현재 병목 | 적용한 수정과 출처 | 단일 작업 전/후 | 동시 처리량 전/후 | UI p95 |
|---|---|---|---|---|---|
| edit (정확한 트림) | 구간 전체 재인코딩 | LosslessCut smart cut | 8.08초 → 0.61초 | 4개 0.127 → 3.721건/초 | 아직 측정 안 함 |
| face (영상 프레임) | 시점별 CPU 시크 | 시크 유지. 한 패스는 더 느려서 버림 | 시크 1.25초 vs 한 패스 1.82초 (N=12) | 아직 측정 안 함 | 아직 측정 안 함 |
| thumbnail, preview, proxy, preview_hd, filmstrip, waveform, keyframe, ocr, embedding, download, ingest, studio | 아직 단계별 분해 측정 전 | 컨트롤러 슬롯만 연결 | 아직 측정 안 함 | 아직 측정 안 함 | 아직 측정 안 함 |

Smart cut trade-off: 얻는 것은 정확한 트림 시간 약 13배 단축과 동시 처리량 증가. 잃는 것은 경계 GOP만 다시 인코딩하므로 경계와 가운데의 압축 이력이 다르고, 키프레임 조사와 조각 파일 쓰기가 추가된다. 컷 지점 프레임과 길이, 해상도가 기존 경로와 같아서 채택했다.
