"""Pre-deploy backup uses a fake installation and never reads real secrets."""
import importlib.util
import os
import sqlite3
import stat
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "predeploy_backup.py"
spec = importlib.util.spec_from_file_location("predeploy_backup", SCRIPT)
backup_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup_mod)


def put(root: Path, name: str, content: bytes = b"synthetic") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture()
def tree(tmp_path):
    live = tmp_path / "opt" / "vaultplay"
    db = tmp_path / "data" / "vaultplay.db"
    db.parent.mkdir()
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE sample (value TEXT)")
        con.execute("INSERT INTO sample VALUES ('saved')")
    os.chmod(db, 0o644)
    kept = {
        "VERSION": b"1.7.2.1\n",
        "app/main.py": b"print('app')\n",
        "app/secrets.py": b"# source module\n",
        "app/static/ui-kit/tokens.css": b":root {}\n",
        "ytdlp-venv/bin/activate": b"synthetic activate\n",
        "ytdlp-venv/lib/python3/site-packages/certifi/cacert.pem": b"synthetic public certificates",
        "ytdlp-venv/lib/python3/site-packages/pkg/test.key": b"synthetic package fixture",
    }
    excluded = {
        ".env": b"SYNTHETIC=1",
        ".env.production": b"SYNTHETIC=2",
        "app/.env": b"SYNTHETIC=3",
        "master.key": b"synthetic key",
        "app/nested/server.key": b"synthetic key",
        "master.key.enc": b"synthetic encrypted key",
        "cert.pem": b"synthetic certificate",
        "credstore.encrypted/vaultplay_master_key": b"synthetic credential",
        "credstore/value": b"synthetic credential",
        "credentials.json": b"{}",
        "secrets.json": b"{}",
        "cookies.txt": b"synthetic cookies",
        "ytdlp-venv/.env": b"SYNTHETIC=4",
        "random-name.txt": b"-----BEGIN " + b"PRIVATE KEY-----\nsynthetic\n-----END PRIVATE KEY-----\n",
    }
    for name, content in {**kept, **excluded}.items():
        put(live, name, content)
    put(live, ".venv/marker")
    (live / "ytdlp-venv/bin/python3").symlink_to("activate")
    return {"live": live, "db": db, "backup": tmp_path / "backups" / "pre-test",
            "kept": kept, "excluded": excluded}


@pytest.mark.parametrize("precreated", [False, True])
def test_backup_is_private_and_excludes_secrets(tree, precreated):
    live, db, backup = tree["live"], tree["db"], tree["backup"]
    if precreated:
        backup.mkdir(parents=True)
        os.chmod(backup, 0o755)
    previous = os.umask(0o022)
    try:
        backup_mod.create_backup(live, db, backup)
        restored_umask = os.umask(0o022)
        assert restored_umask == 0o022
    finally:
        os.umask(previous)

    assert mode(backup) == 0o700
    for name, content in tree["kept"].items():
        assert (backup / name).read_bytes() == content, name
    for name in tree["excluded"]:
        assert not (backup / name).exists(), name
        assert (live / name).exists(), name
    assert not (backup / ".venv").exists()
    assert (backup / "ytdlp-venv/bin/python3").is_symlink()
    assert os.readlink(backup / "ytdlp-venv/bin/python3") == "activate"
    copied = backup / db.name
    with sqlite3.connect(copied) as con:
        assert con.execute("SELECT value FROM sample").fetchall() == [("saved",)]
        assert con.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    assert mode(copied) == 0o600
    assert mode(db) == 0o644
    for suffix in ("-wal", "-shm", "-journal"):
        assert not (backup / (db.name + suffix)).exists()

def test_rollback_excludes_live_secrets_omitted_from_backup(tree):
    live, db, backup = tree["live"], tree["db"], tree["backup"]
    backup_mod.create_backup(live, db, backup)
    excludes = set(backup_mod.rollback_excludes(live))
    for name in tree["excluded"]:
        parts = Path(name).parts
        candidates = {"--exclude=/" + "/".join(parts[:i]) for i in range(1, len(parts) + 1)}
        assert excludes & candidates, name
    for name in tree["kept"]:
        assert "--exclude=/" + name not in excludes, name

def test_backup_includes_committed_wal_data_while_connection_is_open(tree):
    live, db, backup = tree["live"], tree["db"], tree["backup"]
    con = sqlite3.connect(db)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA wal_autocheckpoint=0")
        con.execute("INSERT INTO sample VALUES ('in wal')")
        con.commit()
        con.execute("INSERT INTO sample VALUES ('uncommitted')")
        assert Path(str(db) + "-wal").stat().st_size > 0

        backup_mod.create_backup(live, db, backup)

        copied = sqlite3.connect((backup / db.name).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            assert copied.execute("SELECT value FROM sample ORDER BY rowid").fetchall() == [("saved",), ("in wal",)]
            assert copied.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        finally:
            copied.close()
    finally:
        con.rollback()
        con.close()


def test_backup_rejects_corrupt_database_and_removes_partial_copy(tree):
    live, db, backup = tree["live"], tree["db"], tree["backup"]
    db.write_bytes(b"not a sqlite database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        backup_mod.create_backup(live, db, backup)
    assert not (backup / db.name).exists()
    assert db.read_bytes() == b"not a sqlite database" * 100
