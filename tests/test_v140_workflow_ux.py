"""KeepPlay v1.4.0 end-to-end workflow UX, single-pass preprocessing & bug-fix tests."""

from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app import __version__
from app.auth import create_user
from app.config import Settings
from app.crypto import decrypt_range, read_header, wrap_master_key
from app.db import db_conn, init_db
from app.ingest import asset_path
from app.main import create_app
from app.media_timeline_cache import (
    FILMSTRIP_ENC_NAME,
    LEGACY_FILMSTRIP_PLAIN_NAME,
    adaptive_filmstrip_frames,
    get_or_build_filmstrip,
    get_or_build_keyframes,
    get_or_build_waveform,
    has_complete_timeline_cache,
    timeline_cache_root,
)
from app.proxy import generate_proxy_for_media
from app.routes_system import PATCH_NOTES, reset_unlock_rate_limit
from app.staging import reset_media_stager
from tests.conftest import login_client

ROOT = Path(__file__).resolve().parent.parent


def _make_video(
    dst: Path,
    *,
    duration: float = 4.0,
    fps: int = 30,
    gop: int = 60,
    with_audio: bool = True,
    size: str = "320x240",
) -> Path:
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={size}:rate={fps}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"])
    cmd.extend([
        "-c:v", "libx264", "-preset", "ultrafast",
        "-g", str(gop), "-keyint_min", str(gop),
        "-pix_fmt", "yuv420p",
    ])
    if with_audio:
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    cmd.append(str(dst))
    subprocess.run(cmd, check=True)
    return dst


def _upload_video(client, csrf: str, video_path: Path, title: str = "clip") -> dict:
    with open(video_path, "rb") as fh:
        r = client.post(
            "/api/media/upload",
            headers={"X-CSRF-Token": csrf},
            files={"file": (video_path.name, fh, "video/mp4")},
            data={"title": title},
        )
    assert r.status_code in (200, 201), r.text
    body = r.json()
    return body.get("item") or body.get("media") or body


def _wait_edit_job(client, job_id: str, timeout: float = 45.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get("/api/jobs/edit")
        assert r.status_code == 200, r.text
        body = r.json()
        jobs = body.get("items") or body.get("jobs") or (body if isinstance(body, list) else [])
        match = next((j for j in jobs if j["id"] == job_id), None)
        if match and match["status"] in ("done", "failed", "canceled"):
            return match
        time.sleep(0.15)
    raise AssertionError(f"Edit job {job_id} timed out")


def test_v140_version_and_patch_notes(vp_env) -> None:
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.9.0"
    assert __version__ == "1.9.0"
    h = vp_env["client"].get("/healthz").json()
    assert h["ok"] is True
    assert h["version"] == "1.9.0"
    versions = [n["version"] for n in PATCH_NOTES]
    assert len(versions) == len(set(versions)), "PATCH_NOTES must have unique version strings"
    assert versions[0] == "1.9.0"
    assert "1.4.0" in versions


def test_adaptive_filmstrip_frame_counts() -> None:
    assert adaptive_filmstrip_frames(0.8) <= 6
    assert adaptive_filmstrip_frames(10.0) == 12
    assert adaptive_filmstrip_frames(60.0) == 20
    assert adaptive_filmstrip_frames(300.0) == 28
    assert adaptive_filmstrip_frames(900.0) == 36


def test_quick_edit_accurate_trim_zero_initial_freeze_pts(vp_env, tmp_path: Path) -> None:
    """Item 3: Accurate trim off-keyframe must start video & audio at <= 0.05s (no <1s freeze)."""
    client = vp_env["client"]
    csrf = login_client(client)
    settings = vp_env["settings"]
    key = vp_env["master_key"]

    src = _make_video(tmp_path / "freeze_test.mp4", duration=4.0, fps=30, gop=60, with_audio=True)
    media = _upload_video(client, csrf, src, title="freeze-check")

    r = client.post(
        f"/api/media/{media['id']}/edit",
        headers={"X-CSRF-Token": csrf},
        json={
            "trim_start": 0.75,
            "trim_end": 2.50,
            "trim_mode": "accurate",
            "save_mode": "copy",
        },
    )
    assert r.status_code == 202, r.text
    job = _wait_edit_job(client, r.json()["id"])
    assert job["status"] == "done", job

    out_id = job["result_media_id"]
    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT owner_id, video_asset_id, duration_sec FROM media_items WHERE id = ?",
            (out_id,),
        ).fetchone()
    assert row is not None
    out_enc = asset_path(settings.vault_dir, str(row["video_asset_id"]))
    plain_out = tmp_path / "trimmed_out.mp4"
    hdr = read_header(out_enc)
    with open(plain_out, "wb") as fh:
        for chunk in decrypt_range(out_enc, 0, hdr.plain_size - 1, key, int(row["owner_id"]), str(row["video_asset_id"])):
            fh.write(chunk)

    vf = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-read_intervals", "%+#1",
        "-show_entries", "frame=pts_time,best_effort_timestamp_time",
        "-of", "json", str(plain_out),
    ], text=True))
    af = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-read_intervals", "%+#1",
        "-show_entries", "packet=pts_time",
        "-of", "json", str(plain_out),
    ], text=True))
    fmt = json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "json", str(plain_out),
    ], text=True))

    v_pts = float(vf["frames"][0]["best_effort_timestamp_time"])
    a_pts = float(af["packets"][0]["pts_time"])
    dur = float(fmt["format"]["duration"])
    assert v_pts <= 0.05, f"Video first-frame PTS too late ({v_pts}s) — initial freeze!"
    assert a_pts <= 0.05, f"Audio first-packet PTS too late ({a_pts}s)!"
    assert 1.60 <= dur <= 1.90, f"Trimmed duration off target: {dur}s"

    # Also verify video-only (no audio) accurate trim works cleanly
    src_noa = _make_video(tmp_path / "noaudio.mp4", duration=3.0, fps=30, gop=60, with_audio=False)
    media_noa = _upload_video(client, csrf, src_noa, title="noaudio-trim")
    r2 = client.post(
        f"/api/media/{media_noa['id']}/edit",
        headers={"X-CSRF-Token": csrf},
        json={"trim_start": 0.60, "trim_end": 2.10, "trim_mode": "accurate", "save_mode": "copy"},
    )
    assert r2.status_code == 202, r2.text
    job2 = _wait_edit_job(client, r2.json()["id"])
    assert job2["status"] == "done", job2


def test_shared_staging_singleflight_dedup_and_cleanup(vp_env, tmp_path: Path) -> None:
    """Item 6: Concurrent filmstrip + waveform + keyframes decrypt ONCE and clean up immediately."""
    client = vp_env["client"]
    csrf = login_client(client)
    settings = vp_env["settings"]
    key = vp_env["master_key"]

    src = _make_video(tmp_path / "dedup.mp4", duration=3.0, fps=24, gop=24, with_audio=True)
    media = _upload_video(client, csrf, src, title="dedup-test")
    mid = media["id"]

    with db_conn(settings.db_path) as con:
        row = con.execute(
            "SELECT owner_id, video_asset_id, duration_sec FROM media_items WHERE id = ?",
            (mid,),
        ).fetchone()
    owner_id = int(row["owner_id"])
    vid_aid = str(row["video_asset_id"])
    enc_path = asset_path(settings.vault_dir, vid_aid)

    stager = reset_media_stager()

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_fs = pool.submit(
            get_or_build_filmstrip,
            vault_dir=settings.vault_dir,
            owner_id=owner_id,
            media_id=mid,
            enc_path=enc_path,
            asset_id=vid_aid,
            master_key=key,
            duration_sec=float(row["duration_sec"] or 3.0),
            tmp_base=settings.tmp_dir,
        )
        f_wf = pool.submit(
            get_or_build_waveform,
            vault_dir=settings.vault_dir,
            owner_id=owner_id,
            media_id=mid,
            enc_path=enc_path,
            asset_id=vid_aid,
            master_key=key,
            duration_sec=float(row["duration_sec"] or 3.0),
            tmp_base=settings.tmp_dir,
        )
        f_kf = pool.submit(
            get_or_build_keyframes,
            vault_dir=settings.vault_dir,
            owner_id=owner_id,
            media_id=mid,
            enc_path=enc_path,
            asset_id=vid_aid,
            master_key=key,
            duration_sec=float(row["duration_sec"] or 3.0),
            tmp_base=settings.tmp_dir,
        )
        fs_bytes, fs_frames, _, _ = f_fs.result()
        wf = f_wf.result()
        kf = f_kf.result()

    assert len(fs_bytes) > 500 and fs_frames >= 1
    assert wf["has_audio"] is True and len(wf["peaks"]) == 200
    assert len(kf["keyframes"]) >= 1

    st = stager.stats()
    assert st["active_entries"] == 0, "Staged plaintext must be deleted immediately on release"
    assert st["ram_bytes"] == 0
    assert st["decrypt_count"] <= 2

    mdir = timeline_cache_root(settings.vault_dir) / str(owner_id) / mid
    enc_fs = mdir / FILMSTRIP_ENC_NAME
    assert enc_fs.is_file()
    assert not (mdir / LEGACY_FILMSTRIP_PLAIN_NAME).exists()
    if os.name != "nt":
        assert (enc_fs.stat().st_mode & 0o777) == 0o600


def test_proactive_single_pass_preprocessing(vp_env, tmp_path: Path) -> None:
    """Item 6: generate_proxy_for_media decrypts ONCE and builds proxy + filmstrip + waveform + keyframes."""
    client = vp_env["client"]
    csrf = login_client(client)
    settings = vp_env["settings"]
    key = vp_env["master_key"]

    src = _make_video(tmp_path / "proactive_1080.mp4", duration=2.5, fps=24, gop=24, with_audio=True, size="1280x1080")
    media = _upload_video(client, csrf, src, title="proactive-test")
    mid = media["id"]
    with db_conn(settings.db_path) as con:
        owner_id = int(con.execute("SELECT owner_id FROM media_items WHERE id = ?", (mid,)).fetchone()[0])

    stager = reset_media_stager()
    result = generate_proxy_for_media(settings, key, mid, build_timeline=True)
    assert result in ("done", "skipped")
    assert has_complete_timeline_cache(settings.vault_dir, owner_id, mid)

    st = stager.stats()
    assert st["decrypt_count"] == 1, f"Expected exactly 1 decrypt for single-pass prep, got {st}"
    assert st["active_entries"] == 0


def test_locked_boot_unlock_propagates_to_proxy_worker(tmp_path: Path, master_key: bytes, monkeypatch) -> None:
    """Item 6: Locked boot -> /api/system/unlock propagates master_key to ProxyWorker."""
    reset_unlock_rate_limit()
    key_path = tmp_path / "master.key.enc"
    key_path.write_bytes(wrap_master_key(master_key, "UnlockPass123!"))
    os.chmod(key_path, 0o600)
    monkeypatch.setenv("VAULTPLAY_KEY_FILE", str(key_path))
    monkeypatch.delenv("VAULTPLAY_MASTER_KEY", raising=False)
    monkeypatch.delenv("VAULTPLAY_PASSPHRASE", raising=False)
    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        key_file=key_path,
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=True,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    app = create_app(settings=settings, master_key=None)
    with TestClient(app) as client:
        assert app.state.vault_locked is True
        assert app.state.proxy_worker.master_key is None
        r = client.post("/api/system/unlock", json={"passphrase": "UnlockPass123!"})
        assert r.status_code == 200, r.text
        assert app.state.vault_locked is False
        assert app.state.proxy_worker.master_key == master_key


def test_studio_ab_race_and_timed_blur_node_harness() -> None:
    """Items 1 & 2: Execute real studio.js functions in Node to prove zero A/B race and accurate timed blur."""
    script = r"""
const fs = require("fs");
const vm = require("vm");
const code = fs.readFileSync("app/static/studio.js", "utf8");

// Static contracts
if (!code.includes("loadGen: { A: 0, B: 0 }")) throw new Error("Missing per-slot loadGen");
if (/hits*&&s*hit.localSec/.test(code)) throw new Error("Legacy hit.localSec expression still present!");
if (!code.includes("hit.localEff")) throw new Error("Missing hit.localEff in timed blur preview");
if (!code.includes("scrubPendingTime")) throw new Error("Missing RAF-coalesced scrub in studio.js");
if (!code.includes("showStudioScrubPreview")) throw new Error("Missing filmstrip scrub preview in studio.js");

// Extract real functions from studio.js by wrapping the top section in a harness
function extractFn(src, name) {
  const start = src.indexOf("function " + name + "(");
  if (start < 0) throw new Error("Function not found: " + name);
  let depth = 0, i = src.indexOf("{", start);
  for (; i < src.length; i++) {
    if (src[i] === "{") depth++;
    else if (src[i] === "}") { depth--; if (depth === 0) return src.slice(start, i + 1); }
  }
  throw new Error("Unclosed function: " + name);
}

const fnNames = [
  "clearSlotListeners",
  "setSlotListeners",
  "clipStreamUrl",
  "clipPlaySourceUrl",
  "resolveClipPlayUrl",
  "isVideoTimeBuffered",
  "preloadStandbyForIndex",
  "syncDeckToHit",
  "applyLiveColorAndBlurPreview",
];
const extracted = fnNames.map(n => extractFn(code, n)).join("\n\n");

function makeMockEl(tag) {
  const listeners = new Map();
  const el = {
    tagName: tag,
    className: "",
    _tc: "",
    get textContent() { return this._tc; },
    set textContent(v) { this._tc = String(v); if (this._tc === "") this.children = []; },
    hidden: false,
    dataset: {},
    setAttribute(name, value) { this[name] = String(value); },
    children: [],
    style: { opacity: "", filter: "" },
    src: "",
    muted: false,
    volume: 1,
    playbackRate: 1,
    preload: "",
    readyState: 0,
    currentTime: 0,
    paused: true,
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); },
    },
    appendChild(c) { this.children.push(c); return c; },
    querySelector(sel) {
      const cls = sel.replace(/^./, "");
      return this.children.find(c => (c.className || "").split(" ").includes(cls)) || null;
    },
    addEventListener(ev, fn) {
      if (!listeners.has(ev)) listeners.set(ev, new Set());
      listeners.get(ev).add(fn);
    },
    removeEventListener(ev, fn) {
      if (listeners.has(ev)) listeners.get(ev).delete(fn);
    },
    dispatch(ev) {
      const fns = listeners.has(ev) ? Array.from(listeners.get(ev)) : [];
      for (const fn of fns) fn();
    },
    play() { this.paused = false; return Promise.resolve(); },
    pause() { this.paused = true; },
  };
  return el;
}

const slotA = makeMockEl("video");
const slotB = makeMockEl("video");
const stageFrame = makeMockEl("div");
const deck = {
  slotA, slotB, active: "A",
  mediaId: { A: "", B: "" },
  src: { A: "", B: "" },
  loadGen: { A: 0, B: 0 },
  slotCleanup: { A: null, B: null },
  currentClipUid: null,
};
const clip1 = {
  uid: "c1", media_id: "m1", stream_url: "/s/1", in_sec: 0, out_sec: 5, duration_sec: 5,
  timed_blurs: [{ start: 2.0, end: 3.0, x: 0.1, y: 0.1, w: 0.3, h: 0.3, strength: 16, mode: "blur" }],
};
const clip2 = { uid: "c2", media_id: "m2", stream_url: "/s/2", in_sec: 0, out_sec: 5, duration_sec: 5, timed_blurs: [] };

const ctx = {
  window: {},
  document: { createElement: (t) => makeMockEl(t) },
  project: { clips: [clip1, clip2] },
  isPlaying: false,
  selectedBlurIndex: -1,
  nleRefs: { stageFrame },
  ensureDeck: () => deck,
  activeVideoEl: () => (deck.active === "A" ? deck.slotA : deck.slotB),
  applySubtitleLive: () => {},
  computeFadeOpacity: () => 1,
  hideStudioScrubPreview: () => {},
  showStudioScrubPreview: () => {},
  stColorCssFilter: () => "",
};

vm.runInNewContext(extracted + "\nthis.__fns = { syncDeckToHit, applyLiveColorAndBlurPreview };", ctx);

// 1. First load clip 1: must load ONLY into slotA; slotB gets clip 2!
ctx.__fns.syncDeckToHit({ clip: clip1, idx: 0, localEff: 0.5, srcSec: 0.5 }, { seek: true, play: false });
if (deck.mediaId.A !== "m1") throw new Error("First load must populate slotA with m1");
if (deck.mediaId.B !== "m2") throw new Error("Standby slotB must preload next clip m2");

// Simulate out-of-order loadeddata/canplay firing on standby slotB while user is still on clip 1!
slotB.readyState = 4;
slotB.dispatch("loadeddata");
slotB.dispatch("canplay");
if (deck.active !== "A" || deck.mediaId[deck.active] !== "m1") {
  throw new Error("A/B RACE REPRODUCED! Standby clip 2 hijacked active slot A!");
}

// 2. Timed blur accuracy on 2.0-3.0s window: 0.5s -> 0 boxes, 2.5s -> 1 box, 3.5s -> 0 boxes
const layer = stageFrame.querySelector(".st-timed-blur-preview-layer");
// The preview layer also contains alignment guides; count only the blur boxes.
const blurCount = () => layer.children.filter(c => c.className.split(" ").includes("st-timed-blur-box")).length;
if (!layer || blurCount() !== 0) throw new Error("Expected 0 blur boxes at 0.5s");

ctx.__fns.syncDeckToHit({ clip: clip1, idx: 0, localEff: 2.5, srcSec: 2.5 }, { seek: true, play: false });
if (blurCount() !== 1) throw new Error("Expected 1 blur box at 2.5s, got " + blurCount());

ctx.__fns.syncDeckToHit({ clip: clip1, idx: 0, localEff: 3.5, srcSec: 3.5 }, { seek: true, play: false });
if (blurCount() !== 0) throw new Error("Expected 0 blur boxes at 3.5s, got " + blurCount());

// 3. Cross-clip swap to clip 2 now swaps cleanly to B (already readyState=4)
ctx.__fns.syncDeckToHit({ clip: clip2, idx: 1, localEff: 0.0, srcSec: 0.0 }, { seek: true, play: false });
if (deck.active !== "B" || deck.mediaId.B !== "m2") throw new Error("Expected clean swap to slot B (m2)");

console.log("STUDIO_HARNESS_OK");
"""
    proc = subprocess.run(["node", "-e", script], cwd=str(ROOT), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "STUDIO_HARNESS_OK" in proc.stdout


def test_media_cache_lru_bounds_and_logout_wipe_node() -> None:
    """Item 5: Verify VP_MEDIA_CACHE LRU eviction, size cap, and full ObjectURL revocation on clear()."""
    script = r"""
const fs = require("fs");
const vm = require("vm");

let revoked = [];
let nextUrlId = 1;

const sandbox = {
  window: {},
  Blob: class FakeBlob {
    constructor(parts, opts) {
      this.size = parts.reduce((a, p) => a + (p.byteLength || p.length || 0), 0);
      this.type = (opts && opts.type) || "";
    }
  },
  URL: {
    createObjectURL(blob) { return "blob:kp/" + (nextUrlId++) + "/" + blob.size; },
    revokeObjectURL(u) { revoked.push(u); },
  },
  AbortController: class FakeAC {
    constructor() { this.signal = { aborted: false }; }
    abort() { this.signal.aborted = true; }
  },
  fetch: (url) => {
    const idx = url.indexOf("size=");
    const sz = idx >= 0 ? Number(url.slice(idx + 5)) : 1024;
    return Promise.resolve({
      ok: true,
      headers: { get(k) { return k.toLowerCase() === "content-length" ? String(sz) : "video/mp4"; } },
      blob() { return Promise.resolve({ size: sz, type: "video/mp4" }); },
    });
  },
};

vm.runInNewContext(fs.readFileSync("app/static/media_cache.js", "utf8"), sandbox);
const cache = sandbox.window.VP_MEDIA_CACHE;

(async () => {
  const big = await cache.warm("big1", "/stream/big?size=" + (70 * 1024 * 1024));
  if (big !== null || cache.stats().count !== 0) throw new Error("Oversized item must not be cached");

  for (let i = 1; i <= 33; i++) {
    const u = await cache.warm("m" + i, "/stream/m" + i + "?size=" + (1024 * 1024));
    if (!u) throw new Error("Expected cached URL for m" + i);
  }
  if (cache.stats().count !== 32) throw new Error("Expected LRU count=32, got " + cache.stats().count);
  if (cache.has("m1")) throw new Error("Oldest item m1 should have been evicted");
  if (revoked.length !== 1) throw new Error("Evicted ObjectURL must be revoked");

  const hit = cache.getUrl("m33", "/stream/m33?size=" + (1024 * 1024));
  if (!hit || !hit.startsWith("blob:kp/")) throw new Error("Expected cache hit for m33");

  cache.clear();
  if (cache.stats().count !== 0 || cache.stats().totalBytes !== 0) throw new Error("clear() did not empty cache");
  if (revoked.length !== 33) throw new Error("Expected all 33 ObjectURLs revoked, got " + revoked.length);

  const appJs = fs.readFileSync("app/static/app.js", "utf8");
  if (!appJs.includes("VP_MEDIA_CACHE.clear()")) throw new Error("app.js missing VP_MEDIA_CACHE.clear() on logout");

  const qlJs = fs.readFileSync("app/static/quicklook.js", "utf8");
  if (!qlJs.includes('trimMode: "accurate"')) throw new Error("quicklook.js must default trimMode to accurate");
  if (!qlJs.includes("schedulePostReadyPreload")) throw new Error("quicklook.js missing current-media-first preload");
  if (!qlJs.includes("trimSeekRaf")) throw new Error("quicklook.js missing RAF-coalesced trim seek");

  console.log("MEDIA_CACHE_CHECKS_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
    proc = subprocess.run(["node", "-e", script], cwd=str(ROOT), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "MEDIA_CACHE_CHECKS_OK" in proc.stdout


def test_fresh_saved_highlight_pill_and_clear(tmp_path: Path) -> None:
    """Freshly saved cards show a pill highlight once, then clear on open or logout."""
    import socket
    import threading

    import uvicorn
    from playwright.sync_api import sync_playwright

    from app.crypto import generate_master_key

    settings = Settings(
        db_path=tmp_path / "vaultplay.db",
        inbox_dir=tmp_path / "inbox",
        vault_dir=tmp_path / "vault",
        poll_interval_sec=60.0,
        stable_checks=2,
        cookie_secure=False,
        enable_worker=False,
    )
    init_db(settings.db_path)
    create_user(settings.db_path, "kayjaycee", "VaultPass123!", is_admin=True)
    app = create_app(settings=settings, master_key=generate_master_key())

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(80):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)

        video = _make_video(tmp_path / "fresh.mp4", duration=2.0, fps=24, gop=24)
        with sync_playwright() as p:
            chrome = Path("/usr/bin/google-chrome")
            browser = p.chromium.launch(
                headless=True,
                executable_path=str(chrome) if chrome.exists() else None,
            )
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base, wait_until="domcontentloaded")
            page.fill("#loginUsername", "kayjaycee")
            page.fill("#loginPassword", "VaultPass123!")
            page.click("#loginForm button[type='submit']")
            page.wait_for_selector("#appShell:not([hidden])", timeout=15000)

            page.set_input_files("#uploadFileInput", str(video))
            page.wait_for_selector("#mediaGrid .media-card", timeout=20000)
            media_id = page.locator("#mediaGrid .media-card").first.get_attribute("data-media-id")
            assert media_id

            nav_before = page.locator(".sidebar .nav-item, aside .nav-item").count()
            page.evaluate("(id) => window.VP_FRESH_SAVED.mark(id)", media_id)
            page.click('.nav-item[data-view="edited"]')
            page.click('.nav-item[data-view="library"]')
            page.wait_for_selector("#mediaGrid .media-card", timeout=15000)
            # If the cached grid did not rebuild, rebuild by reloading is forbidden.
            # Force a library refresh through the public view switch; if still missing, re-render via filter.
            highlighted = page.locator(f'#mediaGrid .media-card[data-media-id="{media_id}"].is-fresh-saved')
            if highlighted.count() == 0:
                page.reload(wait_until="domcontentloaded")
                raise AssertionError("reload would clear session highlight; grid did not re-render")
            assert highlighted.count() == 1
            pill = highlighted.locator(".card-fresh-saved-pill")
            assert pill.count() == 1
            # textContent is the label itself. inner_text can be empty when content-visibility skips painting.
            assert (pill.text_content() or "").strip() == "방금 저장됨"
            assert pill.is_visible()
            radius = pill.evaluate("el => getComputedStyle(el).borderRadius")
            assert radius.endswith("px") and float(radius.replace("px", "")) >= 10

            shot = tmp_path / "04-fresh-saved-highlight.png"
            shot.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(shot))

            highlighted.click()
            page.wait_for_selector("#quickLookOverlay:not([hidden])", timeout=10000)
            assert page.locator(".media-card.is-fresh-saved").count() == 0
            assert page.locator(".card-fresh-saved-pill").count() == 0
            assert page.evaluate("(id) => window.VP_FRESH_SAVED.has(id)", media_id) is False

            page.keyboard.press("Escape")
            page.evaluate("(id) => window.VP_FRESH_SAVED.mark(id)", media_id)
            page.evaluate("() => window.VP_FRESH_SAVED.clear()")
            assert page.evaluate("() => document.querySelectorAll('.card-fresh-saved-pill').length") == 0

            nav_after = page.locator(".sidebar .nav-item, aside .nav-item").count()
            assert nav_after == nav_before
            sidebar_html = (Path(__file__).resolve().parents[1] / "app" / "static" / "index.html").read_text(encoding="utf-8")
            assert "방금 저장됨" not in sidebar_html
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_m1_i1_media_cache_revision_and_shared_proxy_url() -> None:
    script = r'''
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync('app/static/media_cache.js', 'utf8');
const blobs = [];
const context = {
  window: {},
  URL: {
    createObjectURL(blob) { const u = 'blob:test-' + blobs.length; blobs.push(blob); return u; },
    revokeObjectURL() {},
  },
  Blob,
  AbortController,
  fetch: async (url) => ({
    ok: true,
    headers: { get: (k) => k === 'Content-Type' ? 'video/mp4' : '4' },
    blob: async () => new Blob([String(url)]),
  }),
  console,
};
vm.createContext(context);
vm.runInContext(src, context);
const cache = context.window.VP_MEDIA_CACHE;
(async () => {
  const proxyA = cache.canonicalProxyUrl('/api/media/m1/stream', 'rev-a');
  const proxySame = cache.canonicalProxyUrl('/api/media/m1/stream?quality=original', 'rev-a');
  if (proxyA !== proxySame) throw new Error('canonical proxy url diverged');
  if (!proxyA.includes('quality=proxy') || !proxyA.includes('v=rev-a')) throw new Error('canonical missing quality or rev');
  await cache.warm('m1', proxyA, 'rev-a');
  const hit = cache.getUrl('m1', proxyA, 'rev-a');
  if (!hit) throw new Error('expected cached proxy blob');
  const stale = cache.getUrl('m1', cache.canonicalProxyUrl('/api/media/m1/stream', 'rev-b'), 'rev-b');
  if (stale) throw new Error('stale pre-overwrite blob was returned');
  await cache.warm('m1', cache.canonicalProxyUrl('/api/media/m1/stream', 'rev-b'), 'rev-b');
  const current = cache.getUrl('m1', cache.canonicalProxyUrl('/api/media/m1/stream', 'rev-b'), 'rev-b');
  if (!current) throw new Error('new revision missing');
  const old = cache.getUrl('m1', proxyA, 'rev-a');
  if (old) throw new Error('old revision still served after rewarm');
  cache.evict('m1');
  if (cache.getUrl('m1', cache.canonicalProxyUrl('/api/media/m1/stream', 'rev-b'), 'rev-b')) throw new Error('evict did not drop blob');
  console.log('ok');
})().catch((e) => { console.error(e); process.exit(1); });
'''
    proc = subprocess.run(['node', '-e', script], cwd=ROOT, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    app_js = (ROOT / 'app/static/app.js').read_text(encoding='utf-8')
    assert 'VP_MEDIA_CACHE.evict' in app_js
    studio = (ROOT / 'app/static/studio.js').read_text(encoding='utf-8')
    quick = (ROOT / 'app/static/quicklook.js').read_text(encoding='utf-8')
    assert 'canonicalProxyUrl' in studio
    assert 'canonicalProxyUrl' in quick


def test_m2_stale_timeline_commit_discarded_after_overwrite(vp_env, tmp_path: Path, monkeypatch) -> None:
    from app import media_timeline_cache as mtc

    client = vp_env['client']
    csrf = login_client(client)
    settings = vp_env['settings']
    key = vp_env['master_key']
    src = _make_video(tmp_path / 'stale.mp4', duration=2.0, fps=24, gop=24)
    media = _upload_video(client, csrf, src, title='stale-cache')
    mid = media['id']
    with db_conn(settings.db_path) as con:
        row = con.execute(
            'SELECT owner_id, video_asset_id, duration_sec FROM media_items WHERE id = ?',
            (mid,),
        ).fetchone()
    owner_id = int(row['owner_id'])
    asset_id = str(row['video_asset_id'])
    enc = asset_path(settings.vault_dir, asset_id)
    real_current = mtc._staged_source_still_current

    def flip_then_check(vault_dir, owner, media_id, expected, db_path=None):
        with db_conn(settings.db_path) as con:
            con.execute(
                'UPDATE media_items SET video_asset_id = ? WHERE id = ?',
                ('vid_replaced_after_stage', media_id),
            )
            con.commit()
        return real_current(vault_dir, owner, media_id, expected, db_path)

    monkeypatch.setattr(mtc, '_staged_source_still_current', flip_then_check)
    data, _frames, _w, _h = get_or_build_filmstrip(
        vault_dir=settings.vault_dir,
        owner_id=owner_id,
        media_id=mid,
        enc_path=enc,
        asset_id=asset_id,
        master_key=key,
        duration_sec=float(row['duration_sec'] or 2.0),
        tmp_base=settings.tmp_dir,
        db_path=settings.db_path,
    )
    assert data
    written = list(timeline_cache_root(settings.vault_dir).rglob(FILMSTRIP_ENC_NAME))
    assert written == [], written

    with db_conn(settings.db_path) as con:
        con.execute(
            "UPDATE media_items SET video_asset_id = ?, deleted_at = datetime('now') WHERE id = ?",
            (asset_id, mid),
        )
        con.commit()
    assert real_current(settings.vault_dir, owner_id, mid, asset_id, settings.db_path) is False


def test_m3_layout_memo_tracks_project_and_cut_values() -> None:
    studio = (ROOT / 'app/static/studio.js').read_text(encoding='utf-8')
    assert '_cachedLayoutProject === project' in studio
    assert 'cutRangesKey(ck.cut_ranges)' in studio
    assert 'ck.photo_duration' in studio
    undo = studio.split('function doUndo()', 1)[1].split('function doRedo()', 1)[0]
    redo = studio.split('function doRedo()', 1)[1].split('function ', 1)[0]
    assert 'invalidateTimelineLayout();' in undo
    assert 'invalidateTimelineLayout();' in redo


def test_l1_staging_budget_uses_actual_size_and_accounts_workdirs(tmp_path: Path, monkeypatch) -> None:
    import shutil
    from app import staging

    staging._work_ram_bytes = 0
    monkeypatch.setattr(staging, 'staging_ram_cap_bytes', lambda: 10 * 1024 * 1024)
    monkeypatch.setattr(staging, 'ram_headroom_ok', lambda need=0: True)
    disk = tmp_path / 'disk-tmp'
    disk.mkdir()
    small, token_small = staging.prepare_staging_workdir(disk, 1024 * 1024, 'kp-small-')
    try:
        huge, token_huge = staging.prepare_staging_workdir(disk, 64 * 1024 * 1024, 'kp-huge-')
        try:
            assert 'keepplay-ram-' not in str(huge)
            assert str(huge.resolve()).startswith(str(disk.resolve()))
        finally:
            staging.release_staging_workdir(token_huge)
            shutil.rmtree(huge, ignore_errors=True)
    finally:
        staging.release_staging_workdir(token_small)
        shutil.rmtree(small, ignore_errors=True)
    assert staging.reserved_work_ram_bytes() == 0
    editor = (ROOT / 'app/editor.py').read_text(encoding='utf-8')
    proxy = (ROOT / 'app/proxy.py').read_text(encoding='utf-8')
    assert 'source_need' in editor
    assert 'proxy_need' in proxy


def test_l2_pointercancel_cleans_scrub_and_trim() -> None:
    studio = (ROOT / 'app/static/studio.js').read_text(encoding='utf-8')
    quick = (ROOT / 'app/static/quicklook.js').read_text(encoding='utf-8')
    assert 'window.addEventListener("pointercancel", onUp);' in studio
    assert 'window.removeEventListener("pointercancel", onUp);' in studio
    assert 'window.addEventListener("pointercancel", onUp);' in quick
    assert 'window.removeEventListener("pointercancel", onUp);' in quick


def test_i2_private_dir_rejects_foreign_owner(tmp_path: Path, monkeypatch) -> None:
    from app.ram_staging import ensure_private_dir

    target = tmp_path / 'stage'
    ensure_private_dir(target)
    if os.name != 'posix':
        return
    monkeypatch.setattr(os, 'geteuid', lambda: os.stat(target).st_uid + 1)
    raised = False
    try:
        ensure_private_dir(target)
    except OSError:
        raised = True
    assert raised


def test_i3_client_edit_error_hides_internal_paths() -> None:
    from app.editor import _client_safe_edit_error

    leaked = RuntimeError('ffmpeg 편집 실패: /dev/shm/keepplay-ram-1000/vp-edit-x/in.mp4: Invalid data')
    msg = _client_safe_edit_error(leaked)
    assert '/dev/shm' not in msg
    assert 'ffmpeg' not in msg.lower()
    assert msg == '편집에 실패했습니다.'
    assert _client_safe_edit_error(RuntimeError('원본 영상을 찾을 수 없습니다.')) == '원본 영상을 찾을 수 없습니다.'
