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
