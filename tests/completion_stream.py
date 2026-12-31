"""Continuous download completions while the user opens the Library."""
from __future__ import annotations

import io
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse


def run_scenario(tmp_path: Path, duration: float = 180.0, interval: float = 3.5, library_size: int = 1) -> dict:
    from PIL import Image
    from playwright.sync_api import sync_playwright

    from app.db import db_conn
    from test_v161_d_behavior_extra import _Server, _launch

    db = tmp_path / "vaultplay.db"
    # Deterministic intervals between two and five seconds.
    if interval == 3.5:
        gaps = [2.0, 3.0, 5.0, 4.0]
    else:
        gaps = [interval]
    schedule = []
    at = 0.5
    while at < duration - 1 or not schedule:
        schedule.append(at)
        at += gaps[(len(schedule) - 1) % len(gaps)]
    count = len(schedule)
    with _Server(tmp_path) as srv, sync_playwright() as p:
        browser = _launch(p)
        try:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            login = page.request.post(srv.base + "/api/auth/login",
                                      data={"username": "tester", "password": "Password123!"})
            assert login.ok, login.text()
            image = io.BytesIO()
            Image.new("RGB", (48, 64), "blue").save(image, format="PNG")
            uploaded = page.request.post(
                srv.base + "/api/media/upload",
                headers={"X-CSRF-Token": login.json()["csrf_token"]},
                multipart={"file": {"name": "initial.png", "mimeType": "image/png", "buffer": image.getvalue()}},
            )
            assert uploaded.ok, uploaded.text()
            initial = uploaded.json()["item"]["id"]

            jobs = []
            with db_conn(db) as con:
                row = dict(con.execute("SELECT * FROM media_items WHERE id=?", (initial,)).fetchone())
                for i in range(count):
                    jid = uuid.uuid4().hex
                    jobs.append(jid)
                    # Simulate downloads already running on the server.
                    con.execute(
                        "INSERT INTO download_jobs(id,owner_id,url,status,title,created_at,updated_at) "
                        "VALUES (?,?,'https://example.invalid/shorts','downloading',?,datetime('now'),datetime('now'))",
                        (jid, row["owner_id"], f"Short {i}"),
                    )

                if library_size > 1:
                    cols = list(row)
                    seeded = []
                    for i in range(library_size - 1):
                        old = (datetime.now(timezone.utc) - timedelta(days=1, seconds=i)).isoformat()
                        clone = dict(row)
                        clone.update({
                            "id": uuid.uuid4().hex,
                            "title": f"Existing media {i}",
                            "source_sha256": None,
                            "created_at": old,
                            "ingested_at": old,
                        })
                        if "taken_at" in clone:
                            clone["taken_at"] = None
                        seeded.append([clone[c] for c in cols])
                    con.executemany(
                        f"INSERT INTO media_items ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                        seeded,
                    )

            requests = []
            failed = []

            def record(req):
                path = urlparse(req.url).path
                if path.startswith("/api/"):
                    requests.append((req.method, path))

            page.on("request", record)
            page.on("requestfailed", lambda req: failed.append(urlparse(req.url).path))

            # Serve a same-origin test script through the already loaded theme script,
            # preserving the application's Content Security Policy.
            def inject_timing(route):
                response = route.fetch()
                script = """
                window.__kp={firstCard:null, initial:null, removedInitial:0, empties:0, rendered:0, cleared:0};
                new MutationObserver(records=>{
                  const grid=document.getElementById('mediaGrid');
                  if(!grid) return;
                  const cards=grid.querySelectorAll('.media-card');
                  if(window.__kp.firstCard===null && cards.length) {
                    window.__kp.firstCard=performance.now();
                  }
                  if(window.__expectedInitial) {
                    const el=grid.querySelector('[data-media-id="'+window.__expectedInitial+'"]');
                    if(el && !window.__kp.initial) window.__kp.initial=el;
                  }
                  if(window.__kp.initial && !window.__kp.initial.isConnected) {
                    window.__kp.removedInitial++;
                    window.__kp.initial=grid.querySelector('[data-media-id="'+window.__expectedInitial+'"]');
                  }
                  if(window.__kp.initial && cards.length===0) window.__kp.empties++;
                }).observe(document,{childList:true,subtree:true});
                """
                script = "window.__expectedInitial=" + json.dumps(initial) + ";\n" + script
                route.fulfill(response=response, body=response.text() + "\n" + script)

            page.route("**/static/theme-init.js*", inject_timing)

            held = {"first": True}

            def slow_first(route):
                if held["first"]:
                    held["first"] = False
                    page.wait_for_timeout(1500)
                route.continue_()

            page.route("**/api/v1/media?*", slow_first)

            start = time.monotonic()
            page.goto(srv.base + "/", wait_until="domcontentloaded")
            page.wait_for_selector("#appShell:not([hidden])")

            completed = []
            samples = []
            for i, jid in enumerate(jobs):
                target = start + schedule[i]
                while time.monotonic() < target:
                    page.wait_for_timeout(max(1, min(250, (time.monotonic() < target) * (target-time.monotonic()) * 1000)))

                mid = uuid.uuid4().hex
                now = (datetime.now(timezone.utc) + timedelta(seconds=i + 1)).isoformat()
                clone = dict(row)
                clone.update({
                    "id": mid,
                    "title": f"Completed short {i}",
                    "source_sha256": None,
                    "created_at": now,
                    "ingested_at": now,
                })
                if "taken_at" in clone:
                    clone["taken_at"] = None
                with db_conn(db) as con:
                    cols = list(clone)
                    con.execute(
                        f"INSERT INTO media_items ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                        [clone[c] for c in cols],
                    )
                    con.execute(
                        "UPDATE download_jobs SET status='done',progress_pct=100,media_ids_json=?,updated_at=? WHERE id=?",
                        (json.dumps([mid]), now, jid),
                    )
                completed.append(mid)

                state = page.evaluate("""(id) => {
                  const grid=document.getElementById('mediaGrid');
                  const card=grid.querySelector('[data-media-id="'+id+'"]');
                  if(card && !window.__initialCard) window.__initialCard=card;
                  return {
                    cards:grid.querySelectorAll('.media-card').length,
                    loading:grid.classList.contains('is-loading'),
                    initial:!!card,
                    sameInitial: !window.__initialCard || window.__initialCard===card
                  };
                }""", initial)
                if i > 0:
                    samples.append(state)
            while time.monotonic() < start + duration:
                page.wait_for_timeout(250)

            last = completed[-1]
            try:
                page.wait_for_selector(f'#mediaGrid [data-media-id="{last}"]', timeout=10000)
            except Exception:
                pass
            page.wait_for_timeout(500)
            final = page.evaluate("""(args) => {
              const grid=document.getElementById('mediaGrid');
              const ids=new Set([...grid.querySelectorAll('.media-card[data-media-id]')].map(c=>c.getAttribute('data-media-id')));
              const initial=grid.querySelector('[data-media-id="'+args.initial+'"]');
              return {
                cards:ids.size,
                completedVisible:args.completed.filter(id=>ids.has(id)).length,
                loading:grid.classList.contains('is-loading'),
                busy:grid.getAttribute('aria-busy'),
                sameInitial:!!initial && initial===window.__initialCard,
                firstCardMs:window.__kp ? window.__kp.firstCard : null,
                observedInitialRemovals:window.__kp ? window.__kp.removedInitial : null
              };
            }""", {"initial": initial, "completed": completed})

            lists = [r for r in requests if r[0] == "GET" and r[1] in ("/api/v1/media", "/api/media")]
            return {
                "library_size": library_size,
                "observed_initial_removals": final.pop("observedInitialRemovals"),
                "endpoint_counts": dict(__import__("collections").Counter(path for _, path in requests)),
                "seconds": round(time.monotonic() - start, 2),
                "completions": len(completed),
                "list_requests": len(lists),
                "api_requests": len(requests),
                "download_requests": sum(1 for r in requests if r[1] == "/api/downloads"),
                "sse_connections": sum(1 for r in requests if r[1] == "/api/v1/events"),
                "failed_list_requests": sum(1 for r in failed if r in ("/api/v1/media", "/api/media")),
                "loading_samples": sum(1 for s in samples if s["loading"]),
                "initial_replacements": sum(1 for s in samples if not s["sameInitial"]),
                "empty_samples": sum(1 for s in samples[1:] if s["cards"] == 0),
                **final,
                "errors": errors,
            }
        finally:
            browser.close()
