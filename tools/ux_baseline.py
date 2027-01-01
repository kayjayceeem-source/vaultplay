#!/usr/bin/env python3
"""KeepPlay UX 기준선 재기 (격리 mock 전용).

    python tools/ux_baseline.py [--items 400] [--people 300] [--idle-sec 30] [--json out.json]

재는 것:
- 첫 카드 / 첫 화면 썸네일: 로그인 누른 뒤 첫 카드가 보일 때까지, 보이는 썸네일이 모두 뜰 때까지(ms)
- 보관함 다시 열기, 인물 열기, 탭 전환(보관함↔인물↔쇼츠↔편집본) 시간(ms)
- 백그라운드 묶음 작업 중 UI: 내려받기 흉내(영상 등록 = ingest) + 얼굴 스캔을 같이 돌리며
  보관함 열기와 /health, 목록 API 지연
- 유휴: SSE 말고 브라우저 요청 수, 서버 DB 쿼리/초, 서버 CPU %, 메모리(RSS MB)

격리: 모든 데이터는 새 임시 폴더에 둔다. DB·vault·inbox·tmp·yt-dlp venv·쿠키 경로를
그 폴더로 지정하고, HOME/TMPDIR 도 그 폴더로 바꾼 뒤 서버를 자식 프로세스로 띄운다.
라이브 경로와 .env 는 읽지 않는다. 합성 영상(testsrc2)만 쓴다.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

USER, PW = "uxbase", "UxBaseline123!"
MODELS = Path("/workspace/keepplay-v131-models")

INIT_JS = """(() => {
 window.__ux = {card: null, thumbs: null};
 const t0 = () => performance.now();
 function tick() {
  const u = window.__ux;
  if (u.card === null && document.querySelector('#mediaGrid .media-card')) u.card = t0();
  const imgs = [...document.querySelectorAll('#mediaGrid .media-card img')]
   .filter(i => { const r = i.getBoundingClientRect(); return r.width > 0 && r.bottom > 0 && r.top < innerHeight; });
  if (u.thumbs === null && imgs.length && imgs.every(i => i.complete && i.naturalWidth > 0)) u.thumbs = t0();
  if (u.thumbs === null) requestAnimationFrame(tick);
 }
 requestAnimationFrame(tick);
})()"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def proc_cpu_ticks(pid: int) -> int:
    """프로세스와 그 자식들의 utime+stime (clock ticks)."""
    total = 0
    pids = [pid]
    try:
        kids = subprocess.run(["ps", "-o", "pid=", "--ppid", str(pid)], capture_output=True, text=True).stdout.split()
        pids += [int(k) for k in kids]
    except Exception:
        pass
    for p in pids:
        try:
            parts = Path(f"/proc/{p}/stat").read_text().rsplit(")", 1)[1].split()
            total += int(parts[11]) + int(parts[12])
        except (OSError, IndexError, ValueError):
            pass
    return total


def proc_rss_mb(pid: int) -> float:
    total = 0
    pids = [pid]
    kids = subprocess.run(["ps", "-o", "pid=", "--ppid", str(pid)], capture_output=True, text=True).stdout.split()
    pids += [int(k) for k in kids]
    for p in pids:
        try:
            for line in Path(f"/proc/{p}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total += int(line.split()[1])
        except OSError:
            pass
    return round(total / 1024, 1)



HZ = os.sysconf("SC_CLK_TCK")



def proc_self_rss_mb(pid: int) -> float:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024.0, 1)
    except OSError:
        pass
    return 0.0


def proc_self_cpu_ticks(pid: int) -> int:
    try:
        s = Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()
        return int(s[11]) + int(s[12])
    except (OSError, IndexError, ValueError):
        return 0


def tree_ctxt_switches(pid: int) -> int:
    total = 0
    for p in descendants(pid):
        task_dir = Path(f"/proc/{p}/task")
        statuses = list(task_dir.glob("*/status")) if task_dir.exists() else [Path(f"/proc/{p}/status")]
        for st in statuses:
            try:
                for line in st.read_text().splitlines():
                    if line.startswith("voluntary_ctxt_switches:") or line.startswith("nonvoluntary_ctxt_switches:"):
                        total += int(line.split()[1])
            except (OSError, ValueError):
                pass
    return total

def descendants(pid: int) -> list[int]:
    out, todo = [], [pid]
    while todo:
        cur = todo.pop()
        kids = subprocess.run(["ps", "-o", "pid=", "--ppid", str(cur)], capture_output=True, text=True).stdout.split()
        for k in kids:
            out.append(int(k))
            todo.append(int(k))
    return out


def tree_ticks(pid: int) -> dict:
    """{이름#pid: ticks} 서버와 모든 자손(ingest 자식, ffmpeg 등)."""
    res = {}
    for q in [pid] + descendants(pid):
        try:
            raw = Path(f"/proc/{q}/stat").read_text()
            name = raw[raw.index("(") + 1: raw.rindex(")")]
            parts = raw.rsplit(")", 1)[1].split()
            cmd = Path(f"/proc/{q}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if "ingest" in cmd and q != pid:
                name = "ingest-child"
            res[f"{name}#{q}"] = int(parts[11]) + int(parts[12])
        except (OSError, ValueError, IndexError):
            pass
    return res


def cpu_by_process(before: dict, after: dict, elapsed: float) -> dict:
    groups: dict = {}
    for k, v in after.items():
        d = v - before.get(k, 0)
        name = k.split("#")[0]
        if name.startswith("ffmpeg") or name.startswith("ffprobe"):
            name = "ffmpeg/ffprobe"
        groups[name] = groups.get(name, 0) + d
    return {k: round(v / HZ / elapsed * 100, 1) for k, v in sorted(groups.items(), key=lambda kv: -kv[1]) if v > 0}


def wait_settled(base: str, root: Path, limit: float = 240.0) -> dict:
    """백그라운드(프록시, 필름스트립, 얼굴 백필)가 끝날 때까지 기다린다.

    5초 동안 새 DB 연결이 3개 이하인 구간이 2번 연속이면 끝난 것으로 본다.
    """
    t0 = time.monotonic()
    quiet = 0
    while time.monotonic() - t0 < limit:
        post(base, "/__ux/snapshot")
        time.sleep(5)
        post(base, "/__ux/snapshot")
        top = json.loads((root / "last.json").read_text())
        quiet = quiet + 1 if top.get("PRAGMA synchronous=NORMAL", 0) <= 3 else 0
        if quiet >= 2:
            break
    return {"settle_seconds": round(time.monotonic() - t0, 1), "settled": quiet >= 2}


def start_pyspy(pid: int, seconds: float, out: Path):
    exe = shutil.which("py-spy") or ("/workspace/kp-v18-measure/spy/bin/py-spy" if Path("/workspace/kp-v18-measure/spy/bin/py-spy").exists() else None)
    if not exe:
        return None
    return subprocess.Popen([exe, "record", "--pid", str(pid), "--duration", str(int(seconds)), "--rate", "100",
                             "--subprocesses", "--format", "raw", "--nonblocking", "-o", str(out)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def summarize_pyspy(path: Path) -> dict:
    """py-spy raw 형식 'stack;...;leaf count' 를 잎 기준으로 분류한다."""
    if not path.exists():
        return {}
    cats: dict = {}
    leaves: dict = {}
    total = 0
    for line in path.read_text().splitlines():
        try:
            stack, cnt = line.rsplit(" ", 1)
            cnt = int(cnt)
        except ValueError:
            continue
        frames = stack.split(";")
        leaf = frames[-1] if frames else ""
        total += cnt
        low = leaf.lower()
        if any(w in low for w in ("select", "poll", "epoll", "wait", "sleep", "lock.acquire", "(idle)")):
            cat = "idle_wait"
        elif "sqlite" in stack.lower() or "db.py" in leaf:
            cat = "sqlite"
        elif any(w in stack for w in ("crypto", "AES", "decrypt", "encrypt")):
            cat = "crypto"
        else:
            cat = "python_other"
        cats[cat] = cats.get(cat, 0) + cnt
        leaves[leaf] = leaves.get(leaf, 0) + cnt
    pct = {k: round(v / total * 100, 1) for k, v in sorted(cats.items(), key=lambda kv: -kv[1])} if total else {}
    top = [(k, round(v / total * 100, 1)) for k, v in sorted(leaves.items(), key=lambda kv: -kv[1])[:12]] if total else []
    return {"samples": total, "categories_pct": pct, "top_leaves_pct": top}


def median(xs):
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


def prepare(root: Path, items: int, people: int) -> dict:
    from app.auth import create_user
    from app.config import Settings
    from app.crypto import generate_master_key
    from app.db import db_conn, init_db
    from bench_perf_stress import make_clip, seed_bulk

    for d in ("vault", "inbox", "tmp", "home", "cookies"):
        (root / d).mkdir(parents=True, exist_ok=True)
    key = generate_master_key()
    kf = root / "master.key"; kf.write_text(__import__("base64").b64encode(key).decode())
    kf.chmod(0o600)
    settings = Settings(db_path=root / "vaultplay.db", inbox_dir=root / "inbox", vault_dir=root / "vault",
                        cookie_secure=False, enable_worker=True)
    init_db(settings.db_path)
    owner = create_user(settings.db_path, USER, PW, is_admin=True)
    clip = root / "seed.mp4"
    make_clip(clip, 1280, 720, 6)
    ids = seed_bulk(settings, key, owner, items, clip, root)
    # 얼굴 스캔 대기 상태로 둔다(스캔 자체는 묶음 작업 때 돈다). 규칙은 바꾸지 않는다.
    with db_conn(settings.db_path) as con:
        ts = "2026-01-01T00:00:00+00:00"
        for p in range(people):
            pid = uuid.uuid4().hex
            con.execute("INSERT INTO people (id, owner_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                        (pid, owner, f"Person {p}" if p % 2 == 0 else "", ts, ts))
            for k in range(3):
                con.execute(
                    "INSERT INTO media_faces (id, media_id, owner_id, person_id, bbox_x, bbox_y, bbox_w, bbox_h,"
                    " created_at, updated_at) VALUES (?, ?, ?, ?, 0.1, 0.1, 0.2, 0.2, ?, ?)",
                    (uuid.uuid4().hex, ids[(p * 3 + k) % len(ids)], owner, pid, ts, ts))
    if MODELS.is_dir():
        (root / "models").mkdir(exist_ok=True)
        for name in ("yunet.onnx", "sface.onnx"):
            if (MODELS / name).is_file():
                shutil.copyfile(MODELS / name, root / "models" / name)
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET face_scanned_at = COALESCE(ingested_at, created_at) WHERE face_scanned_at IS NULL")
    # 유휴 기준선: 이미 처리된 보관함처럼 프록시·영상 얼굴 백필 대상을 없앤다(규칙 자체는 바꾸지 않음).
    with db_conn(settings.db_path) as con:
        con.execute("UPDATE media_items SET proxy_relpath = '-' WHERE proxy_relpath IS NULL")
        con.execute("UPDATE media_items SET video_face_rule = 1")
    short = root / "short.mp4"
    make_clip(short, 640, 360, 3)
    return {"owner": owner, "ids": ids}


def serve(root: Path, port: int, counter_dir: Path) -> subprocess.Popen:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(root / "home"),
        "TMPDIR": str(root / "tmp"),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "VAULTPLAY_DATA_DIR": str(root),
        "VAULTPLAY_DB": str(root / "vaultplay.db"),
        "VAULTPLAY_VAULT_DIR": str(root / "vault"),
        "VAULTPLAY_INBOX_DIR": str(root / "inbox"),
        "VAULTPLAY_TMP_DIR": str(root / "tmp"),
        "VAULTPLAY_KEY_FILE": str(root / "master.key"),
        "VAULTPLAY_KEY_MODE": "file",
        "VAULTPLAY_YTDLP_PYTHON": str(root / "ytdlp-venv" / "bin" / "python"),
        "VAULTPLAY_YTDLP_AUTO_UPDATE_INTERVAL_SEC": "0",
        "VAULTPLAY_COOKIE_SECURE": "false",
        "VAULTPLAY_ENABLE_WORKER": "true",
        "KP_UX_ROOT": str(root),
        "KP_UX_COUNTER": str(counter_dir),
        "KP_UX_PORT": str(port),
        "KP_UX_OWNER": os.environ.get("KP_UX_OWNER", "1"),
    }
    log = open(root / "server.log", "w")
    return subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--serve"], env=env,
                            cwd=str(root), stdout=log, stderr=subprocess.STDOUT)


def serve_main() -> None:
    """자식 프로세스: SQLite 쿼리를 세면서 mock 서버를 띄운다."""
    import collections
    import traceback
    import threading

    root = Path(os.environ["KP_UX_ROOT"])
    counter_dir = Path(os.environ["KP_UX_COUNTER"])
    counts = collections.Counter()
    lock = threading.Lock()
    callers = collections.Counter()
    original = sqlite3.connect

    class Traced(sqlite3.Connection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            super().set_trace_callback(trace)

    def trace(sql):
        with lock:
            counts[" ".join(sql.split())[:140]] += 1
            if sql.startswith("PRAGMA synchronous"):
                stack = traceback.extract_stack()[:-2]
                frames = [f"{Path(f.filename).name}:{f.name}" for f in stack
                          if "/app/" in f.filename and Path(f.filename).name != "db.py"]
                callers[" < ".join(reversed(frames[-4:]))] += 1

    def connect(*a, **kw):
        kw.setdefault("factory", Traced)
        return original(*a, **kw)

    sqlite3.connect = connect
    sys.path.insert(0, str(ROOT))
    from app.config import Settings
    from app.main import create_app

    cfg = Settings(
        db_path=root / "vaultplay.db", vault_dir=root / "vault", inbox_dir=root / "inbox",
        tmp_dir=root / "tmp", key_file=root / "master.key", key_mode="file",
        enable_worker=True, cookie_secure=False, ffmpeg_encoder="libx264",
        ytdlp_python=root / "ytdlp-venv" / "bin" / "python", ytdlp_auto_update_interval_sec=0,
    )
    app = create_app(settings=cfg)
    app.state.separate_ingest = True  # 실제 실행(__main__)과 같게 ingest 를 별도 프로세스로

    batch = {"stop": threading.Event(), "threads": [], "ingested": 0, "errors": 0}

    @app.post("/__ux/snapshot")
    async def snapshot():
        with lock:
            data = dict(counts)
            counts.clear()
        (counter_dir / "last.json").write_text(json.dumps(data))
        with lock:
            (counter_dir / "callers.json").write_text(json.dumps(callers.most_common(15)))
            callers.clear()
        return {"total": sum(data.values())}

    @app.post("/__ux/batch_start")
    async def batch_start():
        from app.ingest import encrypt_and_register_video
        owner = int(os.environ.get("KP_UX_OWNER", "1"))
        batch["stop"].clear()

        def ingest_loop(n: int) -> None:
            while not batch["stop"].is_set():
                f = root / "tmp" / f"dl-{uuid.uuid4().hex}.mp4"
                try:
                    shutil.copyfile(root / "short.mp4", f)
                    with open(f, "ab") as out:
                        out.write(uuid.uuid4().bytes)
                    encrypt_and_register_video(settings=cfg, master_key=app.state.master_key, owner_id=owner,
                                               src_path=f, source_name=f.name, file_size=f.stat().st_size)
                    batch["ingested"] += 1
                except Exception:
                    batch["errors"] += 1
                    time.sleep(0.5)
                finally:
                    f.unlink(missing_ok=True)

        # 내려받기 완료 뒤 등록(ingest)을 흉내 낸다. 4개가 동시에 등록된다.
        batch["threads"] = [threading.Thread(target=ingest_loop, args=(i,), daemon=True) for i in range(4)]
        for t in batch["threads"]:
            t.start()
        # 얼굴 스캔: 기존 항목을 다시 스캔 대기로 돌리고 엔진을 깨운다. 얼굴 규칙은 그대로다.
        with original(cfg.db_path) as con:
            con.execute("UPDATE media_items SET face_scanned_at = NULL WHERE owner_id = ?", (owner,))
            con.commit()
        app.state.ai_engine.notify_owner(owner)
        return {"ok": True}

    @app.get("/__ux/batch_stats")
    async def batch_stats():
        with original(cfg.db_path) as con:
            pending = con.execute("SELECT COUNT(*) FROM media_items WHERE face_scanned_at IS NULL").fetchone()[0]
            faces = con.execute("SELECT COUNT(*) FROM media_faces").fetchone()[0]
        return {"ingested": batch["ingested"], "errors": batch["errors"], "face_pending": pending, "faces": faces,
                "ingest_child": getattr(getattr(app.state, "ingest_process", None), "pid", None)}

    @app.post("/__ux/batch_stop")
    async def batch_stop():
        batch["stop"].set()
        return {"ok": True}

    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ["KP_UX_PORT"]), log_level="warning")


def post(base: str, path: str) -> dict:
    req = urllib.request.Request(base + path, data=b"", method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=60) as r:
        return json.loads(r.read())


def wait_health(base: str, proc: subprocess.Popen) -> None:
    for _ in range(300):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            return
        except Exception:
            try:
                urllib.request.urlopen(base + "/health", timeout=1).read()
                return
            except Exception:
                pass
        if proc.poll() is not None:
            raise RuntimeError("server exited")
        time.sleep(0.2)
    raise RuntimeError("server did not start")


def wait_until(page, js: str, timeout: float = 60.0) -> bool:
    """CSP 가 문자열 eval 을 막으므로 wait_for_function 대신 함수로 폴링한다."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if page.evaluate("() => Boolean(" + js + ")"):
            return True
        page.wait_for_timeout(20)
    raise TimeoutError(js)


def login(page, base: str) -> dict:
    page.add_init_script(INIT_JS)
    page.goto(base, wait_until="domcontentloaded")
    page.fill('[data-testid="login-username"]', USER)
    page.fill('[data-testid="login-password"]', PW)
    t = time.perf_counter()
    page.click('[data-testid="login-submit"]')
    wait_until(page, "window.__ux && window.__ux.thumbs !== null")
    wall = (time.perf_counter() - t) * 1000
    ux = page.evaluate("window.__ux")
    return {"first_card_ms": round(ux["card"], 1) if ux["card"] is not None else None,
            "first_thumbs_ms": round(ux["thumbs"], 1) if ux["thumbs"] is not None else None,
            "wall_ms": round(wall, 1)}


def tab_switch(page, view: str, ready_js: str) -> float:
    t = time.perf_counter()
    page.click(f'[data-testid="nav-{view}"]')
    wait_until(page, ready_js, 30)
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    return round((time.perf_counter() - t) * 1000, 1)


LIB_READY = "document.querySelector('#mediaGrid .media-card') !== null"
PEOPLE_READY = "document.querySelector('#peopleView:not([hidden]) [data-person-id]') !== null"
SHORTS_READY = "document.querySelector('[data-testid=\"nav-shorts\"]').classList.contains('active')"
EDITED_READY = "document.querySelector('[data-testid=\"nav-edited\"]').classList.contains('active')"
STUDIO_READY = "document.querySelector('#studioView:not([hidden]) button') !== null"


def measure_tabs(page) -> dict:
    out = {"to_people": [], "people_to_library": [], "library_to_shorts": [], "shorts_to_edited": [], "edited_to_library": []}
    for _ in range(3):
        out["to_people"].append(tab_switch(page, "people", PEOPLE_READY))
        out["people_to_library"].append(tab_switch(page, "library", LIB_READY))
        out["library_to_shorts"].append(tab_switch(page, "shorts", SHORTS_READY))
        out["shorts_to_edited"].append(tab_switch(page, "edited", EDITED_READY))
        out["edited_to_library"].append(tab_switch(page, "library", LIB_READY))
    return {k: median(v) for k, v in out.items()} | {"samples": out}


def api_latency(base: str, cookie: str, n: int = 20) -> dict:
    res = {}
    for name, path in (("health", "/healthz"), ("media_page", "/api/v1/media?paged=1&sort=newest&filter=all")):
        vals = []
        for _ in range(n):
            t = time.perf_counter()
            try:
                req = urllib.request.Request(base + path, headers={"Cookie": cookie})
                urllib.request.urlopen(req, timeout=60).read()
            except Exception:
                if name == "health":
                    req = urllib.request.Request(base + "/health", headers={"Cookie": cookie})
                    urllib.request.urlopen(req, timeout=60).read()
                else:
                    raise
            vals.append((time.perf_counter() - t) * 1000)
        vals.sort()
        res[name + "_p50_ms"] = round(vals[len(vals) // 2], 1)
        res[name + "_p95_ms"] = round(vals[int(len(vals) * 0.95) - 1], 1)
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--items", type=int, default=400)
    ap.add_argument("--people", type=int, default=300)
    ap.add_argument("--idle-sec", type=float, default=30.0)
    ap.add_argument("--batch-sec", type=float, default=25.0)
    ap.add_argument("--json", default="")
    a = ap.parse_args()
    if a.serve:
        serve_main()
        return 0

    from playwright.sync_api import sync_playwright

    root = Path(tempfile.mkdtemp(prefix="kp-ux-"))
    report: dict = {"items": a.items, "people": a.people, "root": str(root)}
    proc = None
    try:
        info = prepare(root, a.items, a.people)
        port = free_port()
        os.environ["KP_UX_OWNER"] = str(info["owner"])
        t_start = time.perf_counter()
        proc = serve(root, port, root)
        # 자식에게 owner 를 넘기기 위해 환경 파일 대신 프로세스 환경을 쓴다
        base = f"http://127.0.0.1:{port}"
        wait_health(base, proc)
        report["startup_ms"] = round((time.perf_counter() - t_start) * 1000, 1)
        time.sleep(3)
        with sync_playwright() as p:
            exe = "/usr/bin/google-chrome" if Path("/usr/bin/google-chrome").exists() else None
            browser = p.chromium.launch(headless=True, executable_path=exe)
            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            report["cold_login"] = login(page, base)
            page.wait_for_timeout(3000)
            report["tabs_idle"] = measure_tabs(page)
            report["studio_first_entry_ms"] = tab_switch(page, "studio", STUDIO_READY)
            tab_switch(page, "library", LIB_READY)

            # 보관함 다시 열기(새로고침) 3회
            reloads = []
            for _ in range(3):
                page.add_init_script(INIT_JS)
                t = time.perf_counter()
                page.reload(wait_until="domcontentloaded")
                wait_until(page, "window.__ux && window.__ux.thumbs !== null")
                ux = page.evaluate("window.__ux")
                reloads.append({"first_card_ms": round(ux["card"], 1), "first_thumbs_ms": round(ux["thumbs"], 1),
                                "wall_ms": round((time.perf_counter() - t) * 1000, 1)})
            report["library_reload"] = {k: median([r[k] for r in reloads]) for k in reloads[0]}
            cookies = ctx.cookies()
            cookie = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
            report["api_idle"] = api_latency(base, cookie)

            report["settle"] = wait_settled(base, root)
            # 유휴
            reqs: list[str] = []
            recording = [False]
            page.on("request", lambda r: reqs.append(r.url) if recording[0] else None)
            post(base, "/__ux/snapshot")
            tree0 = tree_ticks(proc.pid)
            c0 = proc_cpu_ticks(proc.pid)
            w0 = tree_ctxt_switches(proc.pid)
            t0 = time.monotonic()
            recording[0] = True
            page.wait_for_timeout(a.idle_sec * 1000)
            recording[0] = False
            elapsed = time.monotonic() - t0
            tree1 = tree_ticks(proc.pid)
            c1 = proc_cpu_ticks(proc.pid)
            w1 = tree_ctxt_switches(proc.pid)
            q = post(base, "/__ux/snapshot")["total"]
            idle_done = dict(get(base, "/__ux/batch_stats"))
            hz = os.sysconf("SC_CLK_TCK")
            paths = [urllib.request.urlparse(u).path if hasattr(urllib.request, "urlparse") else u for u in reqs]
            from urllib.parse import urlparse
            paths = [urlparse(u).path for u in reqs]
            report["idle"] = {
                "seconds": round(elapsed, 1),
                "browser_requests_besides_sse": len([x for x in paths if x != "/api/v1/events"]),
                "browser_request_paths": sorted(set(paths)),
                "db_queries": q,
                "db_queries_per_sec": round(q / elapsed, 3),
                "server_cpu_pct_of_one_core": round((c1 - c0) / hz / elapsed * 100, 2),
                "wakeups_per_sec": round(max(0, w1 - w0) / elapsed, 1),
                "server_rss_mb_incl_children": proc_rss_mb(proc.pid),
                "web_rss_mb": proc_self_rss_mb(proc.pid),
            }
            report["idle"]["face_pending_after_idle"] = idle_done["face_pending"]
            report["idle"]["cpu_pct_by_process"] = cpu_by_process(tree0, tree1, elapsed)
            top = json.loads((root / "last.json").read_text())
            report["idle"]["top_queries"] = sorted(top.items(), key=lambda kv: -kv[1])[:10]
            report["idle"]["connection_callers"] = json.loads((root / "callers.json").read_text())

            # 백그라운드 묶음 작업
            post(base, "/__ux/batch_start")
            time.sleep(3)
            before = get(base, "/__ux/batch_stats")
            tree0 = tree_ticks(proc.pid)
            spy_out = root / "pyspy-batch.txt"
            spy = start_pyspy(proc.pid, a.batch_sec, spy_out)
            c0 = proc_cpu_ticks(proc.pid)
            wc0 = proc_self_cpu_ticks(proc.pid)
            t0 = time.monotonic()
            batch_open = []
            end = t0 + a.batch_sec
            while time.monotonic() < end:
                page.add_init_script(INIT_JS)
                t = time.perf_counter()
                page.reload(wait_until="domcontentloaded")
                try:
                    wait_until(page, "window.__ux && window.__ux.thumbs !== null")
                    ux = page.evaluate("window.__ux")
                    batch_open.append({"first_card_ms": round(ux["card"], 1), "first_thumbs_ms": round(ux["thumbs"], 1)})
                except Exception:
                    batch_open.append({"first_card_ms": None, "first_thumbs_ms": None})
                batch_open[-1]["wall_ms"] = round((time.perf_counter() - t) * 1000, 1)
                page.wait_for_timeout(500)
            api_batch = api_latency(base, cookie)
            tabs_batch = measure_tabs(page)
            elapsed = time.monotonic() - t0
            tree1 = tree_ticks(proc.pid)
            c1 = proc_cpu_ticks(proc.pid)
            wc1 = proc_self_cpu_ticks(proc.pid)
            after = get(base, "/__ux/batch_stats")
            post(base, "/__ux/batch_stop")
            report["batch"] = {
                "seconds": round(elapsed, 1),
                "library_open": {k: median([r[k] for r in batch_open]) for k in ("first_card_ms", "first_thumbs_ms", "wall_ms")},
                "library_open_samples": batch_open,
                "api": api_batch,
                "tabs": tabs_batch,
                "ingested_during": after["ingested"] - before["ingested"],
                "ingest_errors": after["errors"],
                "face_pending_before": before["face_pending"],
                "face_pending_after": after["face_pending"],
                "server_cpu_pct_of_one_core": round((c1 - c0) / hz / elapsed * 100, 2),
                "web_cpu_pct_of_one_core": round((wc1 - wc0) / hz / elapsed * 100, 2),
                "server_rss_mb_incl_children": proc_rss_mb(proc.pid),
                "web_rss_mb": proc_self_rss_mb(proc.pid),
                "cpu_pct_by_process": cpu_by_process(tree0, tree1, elapsed),
                "ui_slowdown_pct": {
                    "first_card": round((median([r["first_card_ms"] for r in batch_open]) / max(1.0, report["library_reload"]["first_card_ms"]) - 1) * 100, 1),
                    "people_tab": round((tabs_batch["to_people"] / max(1.0, report["tabs_idle"]["to_people"]) - 1) * 100, 1),
                    "media_page_p95": round((api_batch["media_page_p95_ms"] / max(0.1, report["api_idle"]["media_page_p95_ms"]) - 1) * 100, 1),
                },
            }
            if spy is not None:
                spy.wait(timeout=60)
                report["batch"]["python_profile"] = summarize_pyspy(spy_out)
            browser.close()
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        report["server_log_tail"] = (root / "server.log").read_text(errors="replace")[-1500:] if (root / "server.log").exists() else ""
        shutil.rmtree(root, ignore_errors=True)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if a.json:
        Path(a.json).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
