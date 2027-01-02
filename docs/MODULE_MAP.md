# KeepPlay v1.8 Module Map

What each part does and does **not** do. Read this first; open only the module you need.

## Processes

| Process | Entry | Runs | Never Does |
|---|---|---|---|
| `web` | `python -m app` (`app/main.py`) | HTTP API, HTML, SSE (`routes_events`), RAM read cache (`ram_cache`), enqueue jobs | Heavy face scan / ONNX ML, proxy transcoding when separate worker enabled |
| `worker` | `python -m app.worker` (`app/worker/runner.py`) | Face scan / AI search, proxy & timeline generation; `nice 15` + idle ionice; pipe-woken (0 polling when idle) | Open an HTTP port, render HTML |
| `ingest-child` | `app/ingest_process.py` | Background download/inbox probing, thumb generation, LFMEv2 encryption, DB registration | Serve HTTP requests |

## Layers & Packages (strict top-down, 0 cycles)

| Layer / Package | Does | Does NOT (enforced by `tests/test_layer_boundaries.py`) | Fast Targeted Tests |
|---|---|---|---|
| Bottom core: `app/config.py`, `app/hooks.py`, `app/hardware.py`, `app/ffmpeg_bin.py` | Settings, zero-dep event hooks, CPU/RAM/GPU/NVENC profile, ffmpeg binary discovery | Import routes, workers, or DB | `tests/test_ffmpeg_bin.py`, `tests/test_layer_boundaries.py` |
| Data & Cache: `app/db.py`, `app/ram_cache.py`, `app/stores/` | Thread-local SQLite pool (WAL + 256MB mmap), commit-invalidated RAM read cache, domain SQL stores (`media_store`, `people_store`, `download_store`) | Import `routes_*` or `worker/` | `tests/test_feature_template.py`, `tests/test_api_range.py` |
| Extension Registries: `app/registries/` | Single-file registration for library filters, Studio overlay types, download options, and HTTP routers | Hold business logic or raw SQL | `tests/test_feature_template.py` |
| Workers & Media: `app/worker/`, `app/worker_wiring.py`, `app/ingest*.py`, `app/proxy.py`, `app/ai_search.py`, `app/downloader*.py`, `app/editor*.py`, `app/studio*.py` | Background media processing, event-driven wakeups (0 idle DB polling), hardware-scaled concurrency | Import `app.main` or create import cycles | `tests/test_ingest.py`, `tests/test_idle.py`, `tests/test_download_retry_feedback.py`, `tests/test_studio_scrub_bounds.py` |
| HTTP Routes: `app/routes_*.py`, `app/main.py` | Thin FastAPI endpoints, auth/CSRF/rate-limits, SSE push, static assets | Run heavy ML/transcoding inline; `app.main` mounts routers via `app.registries.routes` | `tests/test_auth.py`, `tests/test_api_range.py`, `tests/test_people_merge_aspect.py` |
| Dev & Release Tools: `tools/` | `affected_tests.py` (import-graph related tests), `scripts/make_patch.py` (gitleaks + pip-audit + sha256 + deploy.json), `scripts/deploy.py` (verified deploy + checksum rollback), `refactor_metrics.py`, `ux_baseline.py`, `unit_cost_bench.py` | Run inside production web requests | `tests/test_ratchets.py` |

## Fast Patch Workflow (minutes, not hours)

```bash
# 1. Edit 1–2 files
# 2. Run targeted tests mapped to your changed files (~3–10 seconds)
python tools/affected_tests.py --run

# 3. Build a clean, gitleaks-checked local release tarball with SHA256SUMS (no deploy)
python scripts/make_patch.py --out /tmp/kp-patch
```

## Patch & Release Tooling Note

Merged `bupum/kp-patchflow` (`6563400..d7d3545`): `tools/affected_tests.py`, `scripts/make_patch.py`, and `scripts/deploy.py` replace the earlier minimal `patch_check.py` / `build_release.py`.

## v1.9 Additions

- `app/studio_v19_filters.py`: Pure FFmpeg filter helpers (video overlay + chroma key, PiP/split layout presets, overlay fade/slide animations, timed xfade transitions). Zero DB/route imports.
- `app/studio_templates.py`: Sanitized Studio template JSON export/import validation (strips all personal media refs).
- `app/static/studio-tools.js`: Lazy-loaded Studio overlay menu & creative tool modals (video+chromakey, layouts, pen tool, templates, overlay animations).
- `app/static/ui-kit/bundle/ui-kit-motion.{css,js}`: Shared ui-kit 0.5.0 motion bundle (opt-in via `.uk-motion`).
