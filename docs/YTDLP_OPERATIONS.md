# yt-dlp 실행 환경과 배포 후 점검

## 인스턴스별 다운로드 도구

yt-dlp Python 경로는 다음 순서로 정합니다.

1. VAULTPLAY_YTDLP_PYTHON: 관리자가 명시적으로 지정한 인터프리터
2. 현재 설치된 앱 폴더의 ytdlp-venv/bin/python
3. 전용 가상환경이 없으면 앱을 실행 중인 Python

/opt/vaultplay에 설치된 서비스는 기존 /opt/vaultplay/ytdlp-venv를 계속 사용합니다.
다른 폴더에 복사한 테스트나 성능 측정 인스턴스는 자기 폴더만 확인합니다.
DB, 보관함, 업로드 폴더, 임시 폴더는 VAULTPLAY_DATA_DIR 또는 각각의 환경 변수로 지정합니다.

격리된 인스턴스를 실행할 때는 VAULTPLAY_DATA_DIR를 임시 폴더로 지정하고,
물려받은 VAULTPLAY_DB, VAULTPLAY_VAULT_DIR, VAULTPLAY_INBOX_DIR,
VAULTPLAY_TMP_DIR, VAULTPLAY_YTDLP_PYTHON이 운영 경로를 가리키지 않는지 확인하세요.

## 운영 다운로드 도구 보호

업데이트 직전에 환경 변수로 지정한 경로와 기본 경로를 모두 확인하고, 심볼릭 링크의
중간 경로와 최종 경로까지 검사합니다. 대상이 /opt/vaultplay 아래이면 운영 인스턴스만
가상환경을 만들거나 업데이트할 수 있습니다.

- 운영 인스턴스: 실행 중인 앱 코드가 /opt/vaultplay에 있고,
  DB가 /mnt/vault-nvme/vaultplay/db/vaultplay.db인 경우입니다.
- 그 밖의 모든 인스턴스: 운영 경로가 아닌 다른 인스턴스입니다. 업데이트를 거부하고
  오류 로그와 `blocked: production venv` 상태를 남깁니다.
- 다른 운영 위치를 추가 보호하려면 VAULTPLAY_PRODUCTION_DIR와
  VAULTPLAY_PRODUCTION_DB를 함께 설정합니다. DB 설정이 없으면 추가 위치의 업데이트는 모두 거부합니다.
- 격리된 경로의 가상환경은 계속 업데이트할 수 있습니다. 이 제한은 생성·업데이트에만 적용되며
  다운로드 실행 자체는 바꾸지 않습니다.

업데이트는 /usr/bin/python3으로 임시 가상환경을 만듭니다. 이 파일이 없으면
기본 Python을 사용하되, /usr/bin 또는 /usr/local/bin에 있는 시스템 Python만 허용합니다.
원래 경로와 심볼릭 링크가 가리키는 경로가 모두 이 두 폴더에 있어야 합니다.
가상환경을 최종 위치로 옮길 때 실행 스크립트와 활성화 파일의 경로를 바꾸고,
옮긴 뒤 다시 확인합니다. 실패하면 이전 가상환경을 복원합니다.

기존 가상환경을 제자리에서 업데이트할 때는 같은 가상환경의 bin 안에 있는 기본 링크
(예: bin/python → bin/python3)를 따라갑니다. 그 뒤의 링크와 최종 Python은
/usr/bin 또는 /usr/local/bin에 있어야 합니다. 다른 위치를 거치거나 링크가 순환하면 업데이트를 거부합니다.

참고:
- 환경 변수로 배포별 설정을 분리하는 방식: https://12factor.net/config
- Python 가상환경이 절대 경로를 저장하는 방식: https://docs.python.org/3/library/venv.html
- systemd의 임시 서비스 실행: https://www.freedesktop.org/software/systemd/man/latest/systemd-run.html

## 배포 후 점검

서비스가 실행되는 서버에서 실행합니다.

    python3 /opt/vaultplay/deploy/check_ytdlp.py

다른 컴퓨터에서는 SSH로 실행합니다.

    python3 deploy/check_ytdlp.py --ssh-host <SSH_HOST>

전체 라이브 점검도 브라우저를 열기 전에 같은 확인을 자동으로 수행합니다.
이 단계만 실행하려면 다음 명령을 사용합니다.

    python3 tests/live_check/run_live_check.py --ytdlp-only --ssh-host <SSH_HOST>

1. systemctl show로 vaultplay.service의 사용자, 작업 폴더, 관련 환경 변수, 보안 설정을 읽습니다.
2. systemd-run으로 같은 사용자와 ProtectHome, ProtectSystem, PrivateTmp 설정을 적용한 임시 서비스를 실행합니다.
3. 그 안에서 설정된 yt-dlp Python으로 -m yt_dlp --version을 실행합니다.

성공하면 종료 코드 0, 실패하면 오류 메시지와 종료 코드 1을 반환합니다.
root가 아니면 sudo -n 권한이 필요합니다. 권한이 없을 때 현재 사용자로 대신 실행하지 않습니다.
DB와 암호화 키 파일은 열지 않습니다. --mock 점검은 운영 서비스에 접근하지 않도록 이 단계를 실행하지 않습니다.

### systemd를 사용할 수 없는 경우

자동 점검은 실패로 종료합니다. systemd가 없는 운영체제에서는 서비스를 실행하는 것과
같은 사용자로 직접 확인해야 합니다. 아래 경로는 해당 인스턴스의 설정으로 바꿉니다.

    sudo -u <SERVICE_USER> env -i PATH=/usr/bin:/bin <YTDLP_PYTHON> -m yt_dlp --version

이 수동 명령은 systemd 보안 설정을 재현하지 않으므로, systemd 서버에서는
위의 자동 점검을 사용해야 합니다.
