# VaultPlay 배포 템플릿 (accel-agi)

확정된 설정 (Kaycee, 2026-12-25):

| 항목 | 값 |
|---|---|
| VaultPlay 주소 | `vault.kayjaycee.fyi` → `http://127.0.0.1:8095` |
| MeTube 주소 | `metube.kayjaycee.fyi` → `http://127.0.0.1:8081`, **Cloudflare Access 인증 뒤에서만** |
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

VaultPlay 전용 폴더만 새로 만듭니다.

```bash
sudo mkdir -p /mnt/vault-nvme/vaultplay/inbox \
  /mnt/vault-nvme/vaultplay/vault \
  /mnt/vault-nvme/vaultplay/db \
  /mnt/vault-nvme/vaultplay/metube-state
sudo chown -R accel:accel /mnt/vault-nvme/vaultplay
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

## 6. Cloudflare Tunnel + Access

1. **먼저** Cloudflare Zero Trust에서 `metube.kayjaycee.fyi`에 Access 애플리케이션과 정책(Kaycee 본인만 허용)을 만듭니다. MeTube에는 자체 로그인이 없으므로 Access 없이 라우팅하면 누구나 다운로더를 쓸 수 있습니다.
2. 시크릿 창에서 `https://metube.kayjaycee.fyi`가 Access 로그인 화면으로 막히는지 확인합니다.
3. 그 다음에 `cloudflared-config.yml.example`을 바탕으로 ingress를 설정합니다.
   - `vault.kayjaycee.fyi` → `http://127.0.0.1:8095`
   - `metube.kayjaycee.fyi` → `http://127.0.0.1:8081`
