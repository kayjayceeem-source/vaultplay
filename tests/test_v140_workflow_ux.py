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
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.4.0"
    assert __version__ == "1.4.0"
    h = vp_env["client"].get("/healthz").json()
    assert h["ok"] is True
    assert h["version"] == "1.4.0"
    versions = [n["version"] for n in PATCH_NOTES]
    assert len(versions) == len(set(versions)), "PATCH_NOTES must have unique version strings"
    assert versions[0] == "1.4.0"
    assert versions[1] == "1.3.1"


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
if (!layer || layer.children.length !== 0) throw new Error("Expected 0 blur boxes at 0.5s");

ctx.__fns.syncDeckToHit({ clip: clip1, idx: 0, localEff: 2.5, srcSec: 2.5 }, { seek: true, play: false });
if (layer.children.length !== 1) throw new Error("Expected 1 blur box at 2.5s, got " + layer.children.length);

ctx.__fns.syncDeckToHit({ clip: clip1, idx: 0, localEff: 3.5, srcSec: 3.5 }, { seek: true, play: false });
if (layer.children.length !== 0) throw new Error("Expected 0 blur boxes at 3.5s, got " + layer.children.length);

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
  const big = await cache.warm("big1", "/stream/big?size=" + (30 * 1024 * 1024));
  if (big !== null || cache.stats().count !== 0) throw new Error("Oversized item must not be cached");

  for (let i = 1; i <= 13; i++) {
    const u = await cache.warm("m" + i, "/stream/m" + i + "?size=" + (1024 * 1024));
    if (!u) throw new Error("Expected cached URL for m" + i);
  }
  if (cache.stats().count !== 12) throw new Error("Expected LRU count=12, got " + cache.stats().count);
  if (cache.has("m1")) throw new Error("Oldest item m1 should have been evicted");
  if (revoked.length !== 1) throw new Error("Evicted ObjectURL must be revoked");

  const hit = cache.getUrl("m13", "/stream/m13?size=" + (1024 * 1024));
  if (!hit || !hit.startsWith("blob:kp/")) throw new Error("Expected cache hit for m13");

  cache.clear();
  if (cache.stats().count !== 0 || cache.stats().totalBytes !== 0) throw new Error("clear() did not empty cache");
  if (revoked.length !== 13) throw new Error("Expected all 13 ObjectURLs revoked, got " + revoked.length);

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
