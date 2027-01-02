# VaultPlay 배포 템플릿 (accel-agi)

확정된 설정 (Kaycee, 2026-12-25):

| 항목 | 값 |
|---|---|
| VaultPlay 주소 | `vault.kayjaycee.fyi` → `http://127.0.0.1:8095` |
| MeTube 주소 | `metube.kayjaycee.fyi` → `http://127.0.0.1:8081`, **Cloudflare Access(Kaycee 단독 허용) 필수** |
| VaultPlay 접근 통제 | `vault.kayjaycee.fyi`도 **Cloudflare Access(Kaycee 단독 허용) 필수** (앱 로그인 앞단) |
| 저장소 | 2번째 NVMe `nvme0n1p1` (UUID `54389b2c-c8a9-4156-944f-ac21e9a09e68`) → `/mnt/vault-nvme`, 기존 `timeshift/` 보존 |
| 데이터 폴더 | `/mnt/vault-nvme/vaultplay/{inbox,vault,db}` (+ MeTube 상태 `metube-state/`) |

이 문서의 명령은 템플릿입니다. 실제 서버 적용은 별도 승인 후 진행합니다.

## 1. 2번째 NVMe 마운트 (기존 내용 보존)

포맷하지 않습니다. 마운트 지점만 만들고 UUID로 마운트합니다.

```bash
sudo mkdir -p /mnt/vault-nvme
sudo mount UUID=54389b2c-c8a9-4156-944f-ac21e9a09e68 /mnt/vault-nvme
ls -la /mnt/vault-nvme   # timeshift/ 가 그대로 있는지 확인
```

재부팅 후에도 유지하려면 `/etc/fstab`에 한 줄 추가합니다 (`nofail`로 디스크가 없어도 부팅이 막히지 않게).

```text
UUID=54389b2c-c8a9-4156-944f-ac21e9a09e68 /mnt/vault-nvme ext4 defaults,nofail 0 2
```

먼저 실제로 마운트됐는지 확인합니다. 마운트되지 않았으면 아래 폴더를 만들지 않습니다 (루트 디스크에 쓰이는 것을 막기 위함).

```bash
mountpoint -q /mnt/vault-nvme && echo mounted || echo "NOT mounted"
```

VaultPlay 전용 폴더만 새로 만듭니다.

```bash
sudo mkdir -p /mnt/vault-nvme/vaultplay/inbox \
  /mnt/vault-nvme/vaultplay/vault \
  /mnt/vault-nvme/vaultplay/db \
  /mnt/vault-nvme/vaultplay/metube-state
sudo chown -R accel:accel /mnt/vault-nvme/vaultplay
sudo chmod 700 /mnt/vault-nvme/vaultplay/db
# 이미 DB가 있으면 파일도 소유자 전용으로:
# sudo chmod 600 /mnt/vault-nvme/vaultplay/db/vaultplay.db*
```

## 2. 마스터 키 (systemd-creds)

```bash
sudo mkdir -p /etc/credstore.encrypted
/opt/vaultplay/.venv/bin/python -m app.cli init-key --out /dev/shm/vp.key
sudo systemd-creds encrypt --name=vaultplay_master_key /dev/shm/vp.key /etc/credstore.encrypted/vaultplay_master_key
shred -u /dev/shm/vp.key
```

`vaultplay.service`의 `LoadCredentialEncrypted=vaultplay_master_key:/etc/credstore.encrypted/vaultplay_master_key`가 이 파일을 읽고, 앱은 `$CREDENTIALS_DIRECTORY/vaultplay_master_key`에서 키를 찾습니다.

## 3. 사용자 생성

```bash
cd /opt/vaultplay
VAULTPLAY_DB=/mnt/vault-nvme/vaultplay/db/vaultplay.db .venv/bin/python -m app.cli create-user --username <USERNAME> --admin
```

## 4. MeTube 사이드카

```bash
mountpoint -q /mnt/vault-nvme || { echo "NVMe not mounted; refusing to start MeTube"; exit 1; }
cd /opt/vaultplay/deploy
docker compose up -d
ss -ltnp | grep 8081   # 127.0.0.1:8081 에만 바인딩되어 있어야 함
```

## 5. systemd 서비스

```bash
sudo cp /opt/vaultplay/deploy/vaultplay.service /etc/systemd/system/vaultplay.service
sudo systemctl daemon-reload
sudo systemctl enable --now vaultplay
curl -s http://127.0.0.1:8095/healthz
```

### 배포 후 yt-dlp 확인

배포할 때마다 서버에서 다음 명령을 실행합니다. 실패하면 배포 완료로 처리하지 않습니다.

    python3 /opt/vaultplay/deploy/check_ytdlp.py

자세한 경로 규칙과 원격 실행 방법은 ../docs/YTDLP_OPERATIONS.md를 참고하세요.

## 6. Cloudflare Tunnel + Access

`vault.kayjaycee.fyi`와 `metube.kayjaycee.fyi` **둘 다** Cloudflare Access(Kaycee 본인만 허용)가 **필수**입니다. Access 없이 터널 트래픽을 연결하지 않습니다.

1. **먼저** Cloudflare Zero Trust에서 두 호스트 각각에 Access 애플리케이션과 정책(Kaycee 본인만 허용)을 만듭니다.
   - `metube.kayjaycee.fyi`: MeTube에는 자체 로그인이 없으므로 Access가 없으면 누구나 다운로더를 쓸 수 있습니다.
   - `vault.kayjaycee.fyi`: 앱 자체 로그인이 있어도, Access가 없으면 외부에서 로그인 5회 실패로 계정을 15분씩 잠그거나 Argon2id 연산으로 CPU/메모리를 소모시킬 수 있습니다.
2. 시크릿 창에서 `https://vault.kayjaycee.fyi`와 `https://metube.kayjaycee.fyi`가 **앱 화면보다 먼저** Cloudflare Access 로그인 화면으로 막히는지 확인합니다.
3. 그 다음에 `cloudflared-config.yml.example`을 바탕으로 ingress를 설정합니다.
   - `vault.kayjaycee.fyi` → `http://127.0.0.1:8095`
   - `metube.kayjaycee.fyi` → `http://127.0.0.1:8081`
4. 터널 연결 뒤 `vaultplay.service`의 `VAULTPLAY_TRUST_CF_IP=1`이 켜져 있으면, 루프백(`cloudflared`)에서 온 요청에 한해 `CF-Connecting-IP`를 로그인 잠금 키에 사용합니다.

## 7. 권한 확인

```bash
stat -c '%a %n' /mnt/vault-nvme/vaultplay/db /mnt/vault-nvme/vaultplay/db/vaultplay.db
# db 디렉터리 700, vaultplay.db 600 이어야 함
systemctl show vaultplay -p ProtectHome -p UMask
```

## 배포 전 백업

배포 스크립트는 서비스를 멈춘 뒤 `deploy/predeploy_backup.py`를 사용합니다.

1. 백업 상위 폴더가 root 소유이면 `prepare_with_sudo(backup)`로 0700 폴더를 만듭니다.
2. `create_backup(LIVE, DB, backup)`은 앱, `ytdlp-venv`, DB는 SQLite backup API로 WAL의 커밋된 내용까지 하나의 파일에 백업한 뒤 integrity_check를 실행합니다. 백업 폴더는 0700, DB 파일은 0600입니다. 환경 설정 파일, 키, 인증서, credstore 파일은 제외하지만 엔진 가상환경의 패키지 인증서는 유지합니다.
3. 롤백에서 `rsync --delete`를 쓸 때는 `rollback_excludes(LIVE)`를 함께 전달해야 서버에 남아 있는 비밀값이 삭제되지 않습니다.
