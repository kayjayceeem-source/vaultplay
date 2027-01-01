# KeepPlay 빠른 패치 흐름 (patch flow)

작은 수정을 고친 뒤 검사·관련 테스트·패키지·해시·배포 설정까지 명령 하나로 끝내는 도구 설명이다.
대상: `tools/affected_tests.py`, `scripts/make_patch.py`. 브랜치 `bupum/kp-patchflow`.
이 도구는 로컬 mock 전용이다. 배포하지 않고, 라이브 서버·라이브 DB·.env를 건드리지 않는다.

## 사용법 (세 줄)

```bash
python tools/affected_tests.py --list                 # 바뀐 파일에 관련된 테스트만 보여 준다 (실행 안 함)
python tools/affected_tests.py                        # 그 테스트만 돌린다 (--base REF, --files ..., --browser)
python scripts/make_patch.py --out /tmp/kp-patch --previous-manifest <이전 설치 manifest>
```

pytest가 있는 인터프리터로 실행한다 (예: `/workspace/vaultplay/.venv/bin/python`).

## 흐름

1. 바뀐 파일: 기본은 작업 트리와 HEAD의 차이 + 추적하지 않는 새 파일. `--base REF`를 주면 REF 이후 커밋도 포함한다. `--files`로 직접 줄 수도 있다.
2. 게이트 (`make_patch`):
   - `deploy/pip-audit-ignore.txt` 형식 검사. 규칙은 기존 게이트 `deploy/pip-audit-gate.sh`와 같다: 빈 줄과 `#` 주석 줄은 건너뛰고, 각 줄의 첫 단어를 `--ignore-vuln`에 넘긴다. 첫 단어가 취약점 ID(CVE-, GHSA-, PYSEC-, OSV-)가 아니거나, ID 뒤 설명이 `#`로 시작하지 않거나, 같은 ID가 두 번 있으면 실패한다.
   - gitleaks: 패키지에 들어갈 트리를 임시 폴더에 풀어 `gitleaks detect --no-git --redact`. PATH에서 찾고, 없으면 `/tmp/audit-tools/gitleaks`를 쓴다(`tools/build_release.py`와 같은 위치).
   - pip-audit: `pip-audit -r requirements.txt --progress-spinner off --desc off --ignore-vuln <ID>...`. 기존 게이트와 같은 명령이다.
   - 도구가 없으면 분명한 메시지와 함께 실패한다. `--skip-gate`는 도구 자체 테스트 전용이며, 쓰면 "NOT run" 경고를 찍는다.
3. 관련 테스트: `tools/affected_tests.py`. 실패하면 패키지를 만들지 않는다.
4. 패키지: 아래 "기존 패키지와의 동일성".
5. 자체 검사: 출력 파일의 sha256, tar.gz를 푼 결과의 sha256, manifest 내용을 다시 계산해 배포 설정과 맞는지 본다.

## 관련 테스트 고르기

- import 그래프: `app/**/*.py`를 ast로 읽어 import 문을 모은다. 함수 안 지연 import, 상대 import, `importlib.import_module("app.x")`나 레지스트리 표처럼 문자열로 적은 모듈 이름도 간선으로 본다.
- 역방향 의존: 바뀐 모듈 자신과, 그것을 직접 import하는 모듈을 "가까운 모듈"로 본다. 테스트 파일이 가까운 모듈을 import하면 고른다.
- 끝까지 거슬러 올라가면 `app/registries/routes.py` → `app/main.py`에 닿고, 앱을 만드는 테스트가 거의 다 걸린다. 그래서 진입점을 import하는 테스트는 기본 선택에서 빼고 "deferred"로 보여 준다.
- 이름 규칙: `test_<모듈>.py`, `test_*_<모듈>_*.py`. `routes_people`은 `people`로도 맞춘다. 너무 흔한 토큰(routes, store, static 등)과 4글자 미만은 쓰지 않는다.
- 정적 파일(js/css/html 등): 테스트 소스에 파일 이름이 나오거나 테스트 이름이 맞으면 고른다.
- 바뀐 테스트 파일은 자기 자신을 고른다. 테스트 도우미 파일은 그것을 부르는 테스트를 고른다.
- 항상 포함: `tests/test_ratchets.py`, `tests/test_layer_boundaries.py` (`tools/patch_check.py`와 같다).
- 브라우저(Playwright) 테스트는 파일 하나에 수십 초가 걸리므로, 바뀐 파일을 직접 import·참조·이름으로 가리킬 때만 넣는다. 나머지는 deferred. `--browser`를 주면 관련 브라우저 테스트를 모두 넣는다.
- 대응할 수 없는 변경(`tests/conftest.py`, `tests/fixtures/`, `pytest.ini`, `requirements*` 등)은 이유를 찍고 전체 테스트를 고른다.
- 문서(.md, docs/)는 항상 포함 검사만 돌린다.

한계: conftest fixture(`vp_env`)로만 앱을 쓰는 테스트는 import 그래프에 나타나지 않는다. 이름 규칙이 일부를 잡지만 전부는 아니다. deferred 목록과 릴리스 전 전체 테스트가 이 빈틈을 메운다. 관련 테스트 통과는 전체 테스트를 대신하지 않는다.

## 기존 도구와의 관계

- `tools/patch_check.py`(v1.8 phase N, "log-freely style")는 손으로 적은 모듈→테스트 표로 고른다. 표에 없는 모듈은 항상 포함 검사 2개만 돈다. `affected_tests.py`는 표 없이 그래프와 이름으로 고르고, 기존 파일은 바꾸지 않았다.
- log-freely 쪽을 찾아봤다(`/workspace/lf369-wt` v3.6.9 등). 바뀐 파일로 테스트를 고르는 도구는 없었다. 참고한 것은 `tools/import_graph.py`의 ast import 그래프 방식과, `tools/patch_check.py` 설명에 적힌 "log-freely style" 빠른 대상 테스트 흐름이다.
- `tools/build_release.py`는 일부 경로만 담은 .tgz와 파일별 SHA256SUMS를 만든다. 실제 v1.7.3 배포 패키지와는 형식이 다르다. `make_patch.py`는 실제 배포 패키지 형식을 따른다.

## 기존 패키지와의 동일성

v1.7.3 배포 패키지(`/workspace/kp173-fix/pkg`, `/workspace/kp173-deploy/final-18cf50c`)를 확인한 결과:

| 파일 | 만드는 방법 |
| --- | --- |
| `keepplay-v<V>.tar.gz` | `git -c tar.tar.gz.command='gzip -n' archive --format=tar.gz <commit>` |
| `keepplay-v<V>-src.tar` | `git archive --format=tar <commit>` (tar.gz를 푼 것과 같음) |
| `kp<V숫자>-stage-manifest.sha` | tar 안의 일반 파일마다 `<sha256>  <경로>`, tar 순서, 디렉터리 제외 |
| `kp<V숫자>-new-files.txt` | 이전 설치 manifest에 없는 경로, tar 순서 |
| 해시 두 개 | tar.gz의 sha256, 압축을 푼 tar(= git archive)의 sha256. 배포 스크립트가 둘 다 확인한다 |

커밋 `18cf50c`에서 `make_patch`로 다시 만들었을 때 tar.gz, src.tar, stage manifest, new-files가 모두 바이트 단위로 같았다.

작업 트리에 커밋하지 않은 수정이 있으면 임시 인덱스로 트리를 만들어 패키징한다. 이때는 커밋이 아니므로 git archive가 넣는 pax 전역 헤더(`comment=<commit id>`)가 없다. 파일 내용·순서·시각(HEAD 커밋 시각)·소유자는 같다. 커밋한 뒤 실행하면 릴리스와 같은 바이트가 나온다.

추가로 만드는 파일: `SHA256SUMS`(해시 두 개), `<패키지>.sha256`, `<src>.sha256`, `kp<V숫자>-deploy.json`.

## 배포 설정 (해커-도로 D1)

`kp<V>-deploy.json` 예:

```json
{
  "format": "keepplay-deploy-config/1",
  "version": "1.7.3",
  "commit": "<HEAD>",
  "tree": "<tree>",
  "source": "commit",
  "package": "keepplay-v1.7.3.tar.gz",
  "package_sha256": "...",
  "archive": "keepplay-v1.7.3-src.tar",
  "archive_sha256": "...",
  "manifest": "kp173-stage-manifest.sha",
  "manifest_sha256": "...",
  "new_files": "kp173-new-files.txt",
  "new_files_sha256": "...",
  "previous_manifest": "...",
  "previous_manifest_sha256": "..."
}
```

D1은 배포 스크립트가 패키지 해시만 확인하고, manifest·new-files·이전 manifest의 해시는 확인하지 않는다는 지적이다. 또 릴리스마다 스크립트 안의 해시를 손으로 바꿨다(`prepare-final.py`가 문자열을 치환).

배포 스크립트에 필요한 변경(개발-도로 담당, 기존 스크립트는 바꾸지 않았다):

1. 상수 `PKG_SHA = "..."`, 압축 해제본 해시 `"c2fd..."` 대신 설정 파일을 읽는다.
   `cfg = load_deploy_config(Path("/tmp/kp173-deploy.json"))` 한 줄. `load_deploy_config`는 `scripts/make_patch.py`에 있고, 설정이 가리키는 패키지·archive·manifest·new-files의 sha256을 모두 확인한 뒤 돌려준다. 배포 스크립트에 복사해 넣어도 된다(약 15줄).
2. `PKG_SHA` → `cfg["package_sha256"]`, 압축 해제본 해시 → `cfg["archive_sha256"]`, `MANIFEST` → 설정 폴더의 `cfg["manifest"]`, `NEW_FILES` → `cfg["new_files"]`.
3. stage는 검증한 패키지를 새 임시 폴더에 직접 풀어서 쓴다(D1 최소 수정).

이렇게 하면 릴리스마다 해시를 손으로 바꾸지 않고, manifest가 바뀌면 설치 전에 멈춘다.

## 측정

임시 클론에서 작은 수정 두 개를 넣고, 수정을 넣은 직후부터 패키지가 나올 때까지 3회씩 재서 중앙값을 썼다. KeepPlay 전체 테스트는 다시 돌리지 않았다. 이전 방식의 전체 테스트 시간은 기존 기록 `/workspace/kp173-fix/full-v2.log`(v1.7.3, 2485.99초, 1 failed / 1170 passed)을 썼다.

| 예시 | 이전: 게이트+패키지+해시 수작업 | 이전: 전체 테스트 포함(기록값 더함) | 이후: make_patch |
| --- | ---: | ---: | ---: |
| A. `app/routes_people.py` 한 줄 추가 | 7.95초 | 약 2494초 | 88.19초 (관련 테스트 8/183, 그중 브라우저 테스트 포함) |
| B. `app/static/mobile.css` 값 하나 변경 | 7.58초 | 약 2494초 | 58.53초 (관련 테스트 4/183, 그중 브라우저 테스트 포함) |

이후 시간의 대부분은 관련 테스트다. 게이트는 약 7–8초, 패키지는 약 0.5초다.

`app/stores/media_store.py` 예시에서는 관련 테스트 `tests/test_v172_first_page_counts.py::test_cursor_pages_skip_counts_and_new_first_page_recounts`가 수정하지 않은 HEAD에서도 실패해서(`assert 2 == 4`) 패키지가 만들어지지 않았다. 기존 실패로 보이며 이 작업에서는 고치지 않았다.

## 다른 곳의 방식 (출처)

- pytest-testmon: 테스트별 커버리지로 바뀐 코드에 닿는 테스트만 다시 돌린다. https://testmon.org/ , https://github.com/tarpas/pytest-testmon
- Bazel: 의존 그래프의 역방향으로 바뀐 대상에 영향받는 대상을 구한다. https://bazel.build/query/guide
- Pants: 파일 의존 관계 추론과 `pants --changed-since` 로 바뀐 파일에 영향받는 대상만 고른다. https://www.pantsbuild.org/stable/docs/using-pants/advanced-target-selection
- Jest `--findRelatedTests`: 바뀐 파일에서 모듈 그래프를 거슬러 관련 테스트를 찾는다. https://jestjs.io/docs/cli#--findrelatedtests-spaceseparatedlistofsourcefiles
- git archive: 커밋에서 결정적인 tar를 만든다. https://git-scm.com/docs/git-archive

커버리지 방식(testmon)은 더 정확하지만 처음 한 번 전체 테스트를 돌려 커버리지를 모아야 하고 DB를 관리해야 한다. 여기서는 준비 없이 바로 쓰는 그래프 방식을 골랐다.

## trade-off

- 얻는 것: 명령 하나로 게이트, 관련 테스트, 기존과 같은 패키지, 해시, 배포 설정이 나온다. 해시를 손으로 바꾸지 않는다.
- 잃는 것: 관련 테스트는 전체를 대신하지 않는다. fixture로만 앱을 쓰는 테스트와 deferred 브라우저 테스트는 빠질 수 있다.
- 판단: 작은 수정의 반복 확인은 빠르게 하고, 릴리스 전에는 전체 테스트를 그대로 돌린다.

## 배포 스크립트 (`scripts/deploy.py`)

v1.7.3 배포 스크립트(`kp173-deploy.py`)를 버전과 상관없이 쓰도록 일반화했다. 라이브 배포는 개발-도로가 한다. 이 저장소의 테스트는 임시 폴더의 가짜 설치 트리에서만 돈다.

```bash
python scripts/deploy.py --config <출력폴더>/kp<VER>-deploy.json \
  --backup-helper <predeploy_backup.py> --backup-helper-sha256 <sha256> --from-version <현재 설치 버전>
```

순서와 기존 스크립트와의 차이:

1. `make_patch.load_deploy_config()`로 설정을 읽고, 설정이 가리키는 패키지·archive·manifest·new-files·이전 manifest를 한 번씩 읽어 그 바이트의 sha256을 확인한다. 하나라도 다르면 라이브를 건드리기 전에 멈춘다. 이전 manifest는 `make_patch --previous-manifest`로 만들어야 설정에 들어간다.
2. manifest와 new-files 목록은 설정에서 읽는다. 버전마다 스크립트 안의 해시를 고치지 않는다. new-files가 설정에 없으면 manifest와 이전 manifest의 차이로 만든다.
3. 확인한 패키지 바이트를 새로 만든 비공개 임시 폴더(0700)에 풀고, 푼 파일을 manifest와 대조한 뒤 그 폴더에서 설치한다(D1). `/tmp/kp173-stage`처럼 다른 곳에서 미리 풀어 둔 폴더를 다시 읽지 않는다. 끝나면 임시 폴더를 지운다.
4. Pillow를 올릴 때는(`--pillow-target`) 새 버전 wheel과 이전 버전 wheel이 각각 정확히 하나여야 하고, `--pillow-wheel-sha`로 준 해시와 맞아야 한다. 아니면 멈춘다. wheel을 내려받지 않는다(D2). `--pillow-target`을 주지 않으면 Pillow를 건드리지 않는다.
5. 백업, 설치(임시 파일에 쓰고 `os.replace`), 시작, health 확인, 실패 시 롤백은 v1.7.3 스크립트와 같은 순서와 같은 rsync 옵션·제외 목록을 쓴다. 롤백은 백업에 없던 새 파일을 지우고 이전 manifest로 확인한다.

테스트용 옵션: `--root`(모든 기본 경로의 앞부분), `--live`, `--db`, `--backup-root`, `--state-dir`, `--wheels`, `--no-sudo`, `--systemctl`, `--health-cmd`, `--rsync`, `--settle-seconds`, `--health-wait`. 기본값은 운영 배치(`/opt/vaultplay`, systemd, sudo)와 같다.

기존 스크립트와 다른 점:

- 이전 버전 확인은 `--from-version`으로 받는다(기존: `1.7.2.1` 고정).
- 백업 도우미 경로와 해시는 `--backup-helper`, `--backup-helper-sha256`로 받는다(기존: `/tmp/predeploy_backup.py` 고정).
- 개수 기록(`kp173-counts.py`)은 `--counts-helper`를 줄 때만 한다.
- 상태 파일 이름이 `kp-deploy-*`이다(기존: `kp173-*`). 시작 시각 파일(`kp173-start.txt`)은 쓰지 않는다.
- 설치할 때 지키는 경로는 `ytdlp-venv`, `.venv`, `ytdlp-venv.*`이다(기존: 날짜가 붙은 이름 두 개를 따로 적음).
- 임시 설치 파일 이름은 `.kp-deploy-tmp`이다(기존: `.kp173-tmp`).

롤백 테스트는 설치된 실제 rsync를 먼저 쓰고, rsync가 없을 때만 `tests/tools/rsync_shim.py`를 쓴다. pytest 마지막 줄에 어느 쪽을 썼는지 나온다.

실제 rsync로 확인한 롤백 결과에서 보인 차이 두 가지를 고쳤다(별도 커밋).

1. 롤백 rsync 두 번에 --checksum을 붙인다. 크기와 mtime이 같아도 내용이 다른 파일을 복구한다.
2. 설치 루트: rsync는 backup/ 처럼 끝에 슬래시가 있어도 출발 폴더 자체의 권한을 도착 폴더에 복사한다. 백업 폴더는 비공개로 0700이어야 하므로 백업 권한을 바꾸지 않는다. 배포가 무언가를 바꾸기 전에 설치 루트의 권한과 모든 폴더의 mtime을 기록하고, 롤백에서 새 파일을 지운 뒤 되돌린다.

## v1.8.0 보안 검토 반영 (2027-01-01)

- `make_patch --previous-manifest FILE`: 이전 manifest를 `--out` 폴더에 복사한다. `deploy.py`는 설정 파일 옆에서 이전 manifest를 읽는다.
- 게이트: gitleaks는 `$GITLEAKS` 또는 PATH에서만 찾는다. 패키지 트리와 git 이력(`--base REF`가 있으면 `REF..HEAD`, 없으면 `HEAD`의 모든 커밋)을 모두 검사한다. pip-audit는 `requirements.txt`와 `requirements-ai.txt`를 검사한다. `deploy/pip-audit-ignore.txt`의 각 ID에는 `# 사유`가 있어야 한다.
- `--skip-gate`, `--skip-tests`는 `--confirm-skip-checks`와 함께 써야 한다. 건너뛰면 배포 설정에 `checks_skipped`가 기록되고, `deploy.py`는 `--allow-unchecked-package` 없이는 그 패키지를 거부한다.
- `tools/affected_tests.py`는 항상 `tests/test_security_v012.py`, `tests/test_v18_backlog.py`도 고른다.
- `deploy.py`는 서비스가 멈춘 동안 `30-listen-lan.conf`를 127.0.0.1 바인드로 고치고 `daemon-reload`를 한다. 이전 drop-in은 백업 폴더에 `kp-deploy-30-listen-lan.conf`로 저장하고, 롤백 때 되돌린다. 유닛 파일에서 `VAULTPLAY_TRUST_CF_IP=1`이 꺼져 있으면 배포하지 않는다.
- `deploy.py`는 이전 manifest에만 있는 파일(이번 릴리스에서 삭제된 파일)을 라이브 트리에서 지운다. 보존 경로와 비밀 파일은 지우지 않는다. 롤백은 백업에서 되살린다.
- `--counts-helper`를 쓰면 `--counts-helper-sha256`도 줘야 한다. 상태 파일은 `<root>/tmp/kp-deploy-state-*`(0700)에 둔다.
- 동시에 두 배포가 돌지 않도록 잠금을 잡는다. 잠금 파일은 배포 사용자 소유의 0700 폴더에 있다(운영: `~/.kp-deploy-lock-<uid>/kp-deploy.lock`).
- 배포가 중간에 끊기면 `deploy.py --rollback <백업 폴더> ...`(다른 인자는 배포 때와 같게)로 백업, 새 파일, 폴더 권한·시각, drop-in을 되돌린다. 백업 폴더의 `kp-deploy-journal.json`에 복구에 필요한 정보가 있다.
