# Push와 Pull

서버에서 시작한 변경은 사용자별 SSE로 보내고, 사용자가 연 화면은 필요할 때 불러와 캐시한다.

## 참고한 구현

Immich는 [연결별 WebSocket](https://github.com/immich-app/immich/blob/main/server/src/repositories/websocket.repository.ts)으로 실시간 변경을 알리고, [동기화 스트림](https://github.com/immich-app/immich/blob/main/server/src/controllers/sync.controller.ts)으로 변경 내용을 스트리밍한다. 동기화 확인(ack)을 저장해 클라이언트가 이미 받은 지점부터 이어 받는다. KeepPlay는 서버에서 브라우저로만 보내는 단방향 통신이므로 브라우저 탭마다 SSE 연결 하나를 사용한다.

## PUSH: 서버 변경

| 이벤트 | 내용 | 화면 반영 |
| --- | --- | --- |
| `download_changed`, `download_removed` | 다운로드 진행률, 상태, 삭제된 작업, 집계 | 해당 다운로드 행과 배지 수정 |
| `download_batch_changed` | 바뀐 다운로드 그룹 | 해당 그룹 수정, 펼침 상태 유지 |
| `media_added` | 파일과 썸네일이 준비된 미디어 | 현재 필터에 맞는 카드 추가 |
| `media_updated` | 제목, 태그 등 미디어 변경 | 해당 카드만 교체 |
| `media_trashed`, `media_restored`, `media_removed` | 휴지통 이동, 복원, 영구 삭제 | 보관함과 휴지통의 해당 카드 추가 또는 제거 |
| `background_job_changed`, `background_job_completed`, `background_job_removed` | 편집, 재압축, Studio, 얼굴 스캔 | 작업 목록 수정; Studio는 완료 시 최종 결과만 한 번 조회 |
| `people_changed` | 인물과 얼굴 변경 | 해당 인물 카드 수정 |
| `collection_changed` | 컬렉션과 소속 미디어 변경 | 해당 컬렉션과 미디어 수정 |
| `storage_changed` | 사용량과 할당량 | 사이드바 저장 공간 수정 |

SQLite 트리거가 데이터 변경과 같은 트랜잭션에 `user_events`를 기록한다(`app/event_store.py`). 앱의 DB 연결이 커밋하면 SSE가 깨어난다(`app/routes_events.py`). 서버는 로그인한 사용자의 이벤트만 보내고, 로그아웃이나 세션 폐기 시 연결을 닫는다. 브라우저는 이전 계정의 이벤트를 무시한다.

다운로드가 완료되면 해당 카드만 추가한다. 이벤트 때문에 전체 목록을 다시 불러오지 않는다. 목록을 불러오는 중에 도착한 이벤트는 응답을 받은 뒤 다시 적용한다. 변경되지 않은 카드와 펼치기 버튼은 그대로 둔다.

## PULL: 사용자가 연 화면

- 보관함 페이지와 스크롤 시 추가 페이지
- 썸네일과 미디어 파일, 사용자가 연 미리보기
- 검색과 필터
- 인물 목록, 컬렉션, 설정, 다운로드 화면을 처음 열 때
- 다운로드 그룹을 처음 펼칠 때 하위 항목

가져온 목록은 캐시하고, 이후 푸시 이벤트로 캐시도 함께 갱신한다.

## 연결과 복구

1. 로그인 또는 세션 확인 응답이 초기 조회보다 앞선 `event_cursor`를 준다.
2. 브라우저가 `/api/v1/events?since=<cursor>`에 연결한다. 서버는 25초마다 heartbeat를 보낸다. heartbeat는 DB를 조회하지 않는다.
3. 연결이 끊긴 동안에만 5초마다 `/api/v1/events/since?since=<cursor>`로 변경분을 받는다. 동시에 1초에서 최대 10초 간격으로 SSE 재연결을 시도한다.
4. 재연결하면 `since` 또는 `Last-Event-ID` 이후의 이벤트를 받고 대체 폴링을 멈춘다. 중복 이벤트는 적용하지 않는다.
5. 서버는 이벤트를 약 20,000개 보관한다. 커서가 너무 오래되어 복구할 수 없을 때만 `reset`을 보내고, 이때 현재 화면을 다시 불러온다.

## 타이머 점검

기준은 745050e이다. 로그인 상태에서는 기존 화면별 폴링 타이머를 실행하지 않는다. 예전 코드는 `VP_EVENTS` 없이 모듈을 사용할 때만 남아 있다.

| 위치 | 기존 동작 | 처리 |
| --- | --- | --- |
| `downloads.js` `schedulePoll` | 진행 중 1초, 대기 작업 약 2.5~10초마다 다운로드 조회 | 중앙 SSE로 통합 |
| `downloads.js` `retryPollTimer` | 재시도 작업을 0.7초 후, 이후 1초마다 조회 | 중앙 SSE로 통합 |
| `downloads.js` `refreshExpandedActiveBatches` | 다운로드 조회 후 펼친 그룹 재조회 | 그룹 하위 항목을 변경분으로 수정 |
| `jobs.js` `syncStudioJobs` | 작업 화면에서 1.5초마다 Studio 조회 | 중앙 SSE로 통합 |
| `jobs.js` `ensureSse` | 편집 작업용 별도 SSE | 하나의 SSE로 통합 |
| `taskbar.js` `scheduleActivityRefresh` | 활동 패널이 열린 동안 1.5초마다 작업 조회 | 열 때 한 번만 조회, 이후 SSE |
| `studio.js` 내보내기 대기 | 1초마다 결과 조회 | SSE 대기, 완료 시 결과 한 번 조회 |
| `studio.js` 편집 작업 | 350ms 후, 이후 450ms마다 조회 | 최초 상태 확인 후 SSE 대기 |
| `compress-ui.js` | 초기화 800ms 후 압축 배너 조회 | 삭제된 중복 요청; 로그인 시 한 번 조회 |
| `events.js` 대체 폴링 | 없음 | 새로 추가; SSE가 끊긴 동안에만 5초마다 변경분 조회 |
| `events.js` 재연결, watchdog | 없음 | 새로 추가; 재연결과 65초 무응답 감지 |
| `downloads.js` 카운트다운 | 1초마다 남은 시간 표시 | 유지; 화면 문구만 변경하며 카운트다운이 없으면 종료 |
| `app.js`, `downloads.js` 요청 제한 시간 | 목록 로딩이 끝나지 않으면 오류 표시 | 유지 및 강화; 성공, 오류, 취소 시 로딩 해제 |
| `downloads.js` 변경분 재적용 | 없음 | 조회 응답 직후 한 번 실행; 네트워크 요청 없음 |
| `app.js` 업로드 후 갱신 | 업로드 완료 요청을 묶어 처리 | SSE 연결 중에는 목록을 다시 요청하지 않음 |
| `app.js`, `filters.js`, `studio-picker.js` 검색 | 입력 디바운스 | 유지; 사용자 검색 |
| `views.js` 썸네일 재시도 | 실패한 썸네일만 제한적으로 재시도 | 유지 |
| `quicklook.js`, `gallery-zoom.js`, `studio.js` 미리 불러오기와 저장 | 사용자가 연 영상의 다음 항목 준비, 편집 내용 저장 | 유지; 사용자 동작에 따른 1회성 요청 |
| 나머지 `app.js`, `api.js`, `downloads.js`, `people.js`, `quicklook.js`, `shorts*.js`, `shutter.js`, `studio.js`, `taskbar.js`, `views.js`, `ui-kit/*` | 토스트, 메뉴, 포커스, 애니메이션, URL 해제, 레이아웃 | 유지; 반복적인 서버 상태 조회 없음 |

## 측정과 테스트

격리된 mock DB에 미디어 3,900개를 넣고, 보관함을 여는 동안 3분 동안 2~5초 간격으로 52개 다운로드를 완료했다. 첫 보관함 응답은 두 버전 모두 1.5초 늦췄다.

| 항목 | 745050e | v1.7.2 |
| --- | ---: | ---: |
| 보관함 목록 요청 | 96 | 1 |
| 다운로드 목록 요청 | 229 | 2 |
| 썸네일을 포함한 API 요청 | 798 | 96 |
| SSE 연결 | 0 | 1 |
| 첫 카드 표시 | 1,737ms | 2,161ms |
| 표시된 완료 카드 | 52 | 52 |

- `tests/test_v172_completion_stream.py`: 연속 완료 중 첫 페이지 유지. 3분 실행은 `KP_COMPLETION_TEST_SECONDS=180`으로 한다.
- `tests/test_v172_idle_cost.py`: 로그인 후 60초 동안 SSE 외 요청이 없는지 확인.
- `tests/test_v172_push_events.py`: 이벤트 종류별 전달, 계정 격리, 재연결.
- `tests/test_v172_push_browser.py`: 브라우저 화면 반영, 연결 끊김, 계정 전환.
- `tests/test_v172_batch_groups.py`: 모든 다운로드 그룹의 실제 클릭 펼치기.

### 로그인 후 60초 유휴 상태

| 항목 | 745050e | v1.7.2 |
| --- | ---: | ---: |
| 유휴 중 HTTP 요청 | 0 | 0 |
| 최초 SSE 연결 | 0 | 1 |
| 서버 DB 쿼리 | 172 (2.867/s) | 208 (3.466/s) |

기존 버전도 활성 작업이 없으면 브라우저에서 폴링하지 않았다. 차이가 큰 경우는 위의 연속 다운로드 상황이다. 서버 DB 쿼리 대부분은 기존 백그라운드 작업이 DB에 연결할 때 실행하는 PRAGMA이다. v1.7.2에서는 백그라운드 쓰기가 커밋될 때 SSE가 변경 여부를 확인하여 쿼리가 소폭 늘었다.

첫 카드 시간은 745050e에서 더 짧게 측정됐다. 테스트는 첫 보관함 응답만 1.5초 지연시켰는데, 745050e는 그 요청을 취소하고 지연 없는 새 요청으로 첫 화면을 표시했다. v1.7.2는 처음 보낸 요청이 끝날 때까지 기다린 뒤 그동안 받은 변경분을 합쳐 표시했다.
