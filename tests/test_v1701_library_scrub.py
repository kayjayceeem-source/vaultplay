from __future__ import annotations

import re

import io
import subprocess
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
import pytest
from PIL import Image

from app import face_engine
from app.db import db_conn
from test_v161_d_behavior_extra import _Server, _launch, _login_upload


def _video(path: Path, size: str, duration: int = 8) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi",
            "-i", f"testsrc2=size={size}:rate=24:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "48",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path),
        ],
        check=True, timeout=60,
    )
    return path


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from playwright.sync_api import sync_playwright

    tmp = tmp_path_factory.mktemp("v1701")
    land = _video(tmp / "land.mp4", "640x360")
    port = _video(tmp / "port.mp4", "360x640")
    (tmp / "server").mkdir()
    with _Server(tmp / "server") as srv, sync_playwright() as p:
        browser = _launch(p)
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        csrf, ids = _login_upload(page, srv.base, [(land, "video/mp4"), (port, "video/mp4")])
        yield {
            "srv": srv, "browser": browser, "state": ctx.storage_state(),
            "land": ids[0], "port": ids[1], "db": tmp / "server" / "vaultplay.db", "csrf": csrf,
        }
        browser.close()


@pytest.fixture()
def page(env):
    ctx = env["browser"].new_context(viewport={"width": 1440, "height": 900}, storage_state=env["state"])
    pg = ctx.new_page()
    pg.set_default_timeout(15000)
    yield pg
    ctx.close()


LIBRARY_STATE = """() => {
 const g=document.getElementById('mediaGrid');
 const imgs=[...g.querySelectorAll('img.media-thumb-img')].filter(i=>{
   const r=i.getBoundingClientRect(); return r.bottom>0 && r.top<innerHeight && r.width>0;
 });
 return {
   cards:g.querySelectorAll('.media-card').length,
   visible:imgs.length,
   bad:imgs.filter(i=>!i.complete || i.naturalWidth===0).length,
   loading:g.classList.contains('is-loading'),
   opacity:getComputedStyle(g).opacity
 };
}"""


def assert_library_ready(page):
    page.wait_for_function(
        """() => {
          const g=document.getElementById('mediaGrid');
          const imgs=[...g.querySelectorAll('img.media-thumb-img')].filter(i=>{
            const r=i.getBoundingClientRect(); return r.bottom>0 && r.top<innerHeight && r.width>0;
          });
          return g.querySelectorAll('.media-card').length===2 && imgs.length===2 &&
            imgs.every(i=>i.complete && i.naturalWidth>0) &&
            !g.classList.contains('is-loading') && getComputedStyle(g).opacity==='1';
        }""",
        timeout=30000,
    )


@pytest.mark.parametrize("transient_failure", [False, True])
def test_repeated_cold_loads_show_all_visible_thumbnails(env, page, transient_failure):
    failed = set()

    def route_thumb(route):
        url = urlparse(route.request.url).path
        if transient_failure and url not in failed:
            failed.add(url)
            route.fulfill(status=503, body="temporary failure")
        else:
            route.continue_()

    page.route(lambda url: bool(re.search(r"/api/media/[^/]+/thumb(?:[/?]|$)", str(url))), route_thumb)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")
    cdp.send("Network.emulateNetworkConditions", {
        "offline": False, "latency": 100, "downloadThroughput": 2 * 1024 * 1024,
        "uploadThroughput": 1024 * 1024,
    })
    cdp.send("Emulation.setCPUThrottlingRate", {"rate": 4})
    try:
        for _ in range(2):
            failed.clear()
            page.goto(env["srv"].base + "/", wait_until="domcontentloaded")
            assert_library_ready(page)
        if transient_failure:
            assert len(failed) == 2
    finally:
        cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})


def test_library_return_after_interrupted_refresh_is_not_gray(env, page):
    page.goto(env["srv"].base + "/", wait_until="networkidle")
    assert_library_ready(page)
    cdp = page.context.new_cdp_session(page)
    cdp.send("Network.enable")

    def network(latency):
        cdp.send("Network.emulateNetworkConditions", {
            "offline": False, "latency": latency,
            "downloadThroughput": -1, "uploadThroughput": -1,
        })

    page.locator('[data-testid="nav-collections"]').click()
    page.evaluate("""() => {
       window.__realNow = Date.now;
       window.__offset = 10000;
       Date.now = () => window.__realNow() + window.__offset;
    }""")
    network(1500)
    page.locator('[data-testid="nav-library"]').click()
    page.locator("#mediaGrid.is-loading").wait_for(state="attached")
    page.locator('[data-testid="nav-collections"]').click()
    network(0)
    page.evaluate("() => { window.__offset = 0; }")
    page.locator('[data-testid="nav-library"]').click()
    assert_library_ready(page)
    state = page.evaluate(LIBRARY_STATE)
    assert not state["loading"] and state["opacity"] == "1", state


@pytest.mark.parametrize(
    "kind,viewer,portrait_filmstrip",
    [
        ("land", "quicklook", False),
        ("port", "quicklook", False),
        ("port", "shorts", False),
        ("port", "shorts", True),
    ],
)
def test_quick_edit_scrub_preview_stays_inside_video(env, page, kind, viewer, portrait_filmstrip):
    mid = env[kind]
    if portrait_filmstrip:
        buf = io.BytesIO()
        Image.new("RGB", (160 * 12, 284), (30, 160, 90)).save(buf, format="PNG")
        page.route(
            "**/api/media/*/filmstrip*",
            lambda route: route.fulfill(status=200, content_type="image/png", body=buf.getvalue()),
        )
    page.goto(env["srv"].base + "/", wait_until="networkidle")
    if viewer == "shorts":
        page.locator('[data-testid="nav-shorts"]').click()
        page.wait_for_function(
            """id => {const v=document.querySelector('#shortsView video.shorts-video.active');
               return v && v.dataset.mediaId===id && v.readyState>=2;}""",
            arg=mid,
        )
        page.mouse.move(500, 500)
        page.mouse.move(520, 520)
        page.locator('[data-testid="shorts-edit"]').click()
    else:
        page.locator(f'#mediaGrid .media-card[data-media-id="{mid}"] .media-thumb-wrap').click()
        page.locator('[data-testid="ql-video-edit"]').click()

    handle = page.locator("#edTrimEndHandle")
    handle.wait_for(state="visible")
    page.wait_for_function(
        """id => [...document.querySelectorAll('video')].some(v =>
          v.id==='qlVideoEl' && v.videoWidth>0 && v.readyState>=2)""",
        arg=mid,
    )
    page.wait_for_function(
        """id => performance.getEntriesByType('resource').some(e => e.name.includes('/api/media/'+id+'/filmstrip'))""",
        arg=mid,
    )

    page.evaluate("""() => {
      const v=document.getElementById('qlVideoEl');
      Object.defineProperty(v,'buffered',{configurable:true,get:()=>({length:0})});
      window.__scrubFrames=[];
      window.__recordScrub=true;
      function sample(){
        const r=v.getBoundingClientRect();
        const s=Math.min(r.width/v.videoWidth,r.height/v.videoHeight);
        const w=v.videoWidth*s,h=v.videoHeight*s;
        const el=document.querySelector('.ql-scrub-preview');
        if(el && !el.hidden && el.getClientRects().length && getComputedStyle(el).display!=='none'){
          const video={x:r.x+(r.width-w)/2,y:r.y+(r.height-h)/2,w,h};
          const rect=e=>{const q=e.getBoundingClientRect();return {x:q.x,y:q.y,w:q.width,h:q.height};};
          window.__scrubFrames.push({video,preview:rect(el),tile:rect(el.querySelector('.ql-scrub-preview-tile')||el)});
        }
        if(window.__recordScrub) requestAnimationFrame(sample);
      }
      requestAnimationFrame(sample);
    }""")
    hb = handle.bounding_box()
    x = hb["x"] + hb["width"] / 2
    y = hb["y"] + hb["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    try:
        for k in range(1, 13):
            page.mouse.move(x - k * 25, y)
            page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    finally:
        frames = page.evaluate("() => {window.__recordScrub=false; return window.__scrubFrames;}")
        page.mouse.up()

    for f in frames:
        v, q = f["video"], f["preview"]
        assert q["x"] >= v["x"] - 1 and q["y"] >= v["y"] - 1, f
        assert q["x"] + q["w"] <= v["x"] + v["w"] + 1, f
        assert q["y"] + q["h"] <= v["y"] + v["h"] + 1, f
        tile = f["tile"]
        ratio = (tile["w"] / tile["h"]) / (v["w"] / v["h"])
        assert abs(ratio - 1) <= 0.01, f
    if kind == "land" or portrait_filmstrip:
        assert frames, "landscape drag did not show any scrub preview"
    else:
        assert not frames, "portrait drag should retain the decoded video when filmstrip tiles have another aspect ratio"
    assert page.locator("#qlVideoEl").evaluate("v => !!v.currentSrc || !!v.querySelector('source')")


def test_people_large_dataset_shows_named_and_unnamed(env, page):
    now = "2026-12-30T00:00:00"
    rng = np.random.default_rng(11)
    with db_conn(env["db"]) as con:
        owner = con.execute("SELECT id FROM users WHERE username='tester'").fetchone()["id"]
        people, faces = [], []
        for i in range(5000):
            pid = f"person-{i}"
            visible = i < 40
            name = f"Named {i}" if i < 20 else ""
            people.append((pid, owner, name, now, now))
            vec = face_engine.pack_embedding(rng.normal(size=16))
            for j in range(3 if visible else 1):
                faces.append((uuid.uuid4().hex, env["land"], owner, pid, now, now, vec))
        con.executemany(
            "INSERT INTO people (id,owner_id,name,created_at,updated_at) VALUES (?,?,?,?,?)",
            people,
        )
        # Background face scan replaces automatic faces. Seeded people must stay visible.
        con.executemany(
            "INSERT INTO media_faces (id,media_id,owner_id,person_id,bbox_x,bbox_y,bbox_w,bbox_h,created_at,updated_at,embedding,is_manual) "
            "VALUES (?,?,?,?,0,0,1,1,?,?,?,1)",
            faces,
        )
    page.goto(env["srv"].base + "/", wait_until="domcontentloaded")
    start = time.perf_counter()
    page.locator('[data-testid="nav-people"]').click()
    page.wait_for_function("() => document.querySelectorAll('.kp-person-card').length >= 40", timeout=8000)
    elapsed = time.perf_counter() - start
    ids = page.locator(".kp-person-card").evaluate_all("els => els.map(e => e.dataset.personId)")
    assert set(f"person-{i}" for i in range(40)) <= set(ids)
    named = page.locator('.kp-person-card[data-person-id="person-0"] .kp-person-name').text_content()
    assert named == "Named 0"
    assert elapsed < 8


@pytest.mark.parametrize("width,height", [(1024, 555), (1920, 1080)])
def test_quickview_duration_stays_inside_control_pill(env, page, width, height):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(env["srv"].base + "/", wait_until="networkidle")
    page.locator(f'#mediaGrid .media-card[data-media-id="{env["port"]}"] .media-thumb-wrap').click()
    page.locator("#qlPlayControls").wait_for(state="visible")
    for floating in (False, True):
        if floating:
            page.locator("#qlFloatBtn").click()
            page.locator("#quickLookOverlay.floating-mode").wait_for(state="visible")
        page.wait_for_function("() => document.getElementById('quickLookOverlay').getAnimations({subtree:true}).every(a => a.effect.getTiming().iterations === Infinity || a.playState !== 'running' || a instanceof CSSTransition)")
        m = page.evaluate("""() => {
          const pill=document.getElementById('qlPlayControls');
          const label=document.getElementById('qlTimeDur');
          const p=pill.getBoundingClientRect(), l=label.getBoundingClientRect();
          const cs=getComputedStyle(pill);
          return {labelRight:l.right, limit:p.right-Math.min(parseFloat(cs.borderTopRightRadius),p.height/2),
                  left:cs.paddingLeft,right:cs.paddingRight,width:l.width};
        }""")
        assert m["width"] > 0 and m["labelRight"] <= m["limit"] + 0.5, (floating, m)
        assert m["left"] == m["right"], (floating, m)
