# Adding a Feature in KeepPlay v1.8

Every common extension point has a **single-file registry** under `app/registries/`.
Start from `tests/test_feature_template.py` to add behavior tests.

## 1. Add a New Library Filter (1 file, 1 call, ~10 lines)

Edit `app/registries/library_filters.py`:

```python
register_library_filter(
    "long_videos",
    "m.duration_sec >= 600 AND m.mime_type LIKE 'video/%'",
    description="Videos 10 minutes or longer",
)
```

`GET /api/v1/media?filter=long_videos` works automatically — no changes to `routes_media.py`.

## 2. Add a New Studio Overlay Type (1 file, 1 call, ~20 lines)

Edit `app/registries/studio_overlays.py`:

```python
def _validate_watermark(item: dict) -> dict:
    return {"kind": "watermark", "opacity": float(item.get("opacity", 0.5))}

register_overlay_type(
    "watermark",
    validate=_validate_watermark,
    description="Corner watermark overlay",
)
```

## 3. Add a New Download Option (1 file, 1 call, ~15 lines)

Edit `app/registries/download_options.py`:

```python
register_download_option(
    "sponsorblock",
    default=False,
    normalize=bool,
    to_argv=lambda v: ["--sponsorblock-remove", "sponsor"] if v else [],
    description="Skip sponsor segments via SponsorBlock",
)
```

## 4. Add a New HTTP Route Module (1 line)

Create `app/routes_myfeature.py` exporting `router = APIRouter(prefix="/api")`, then add
`"app.routes_myfeature"` to `ROUTE_MODULES` in `app/registries/routes.py`.
`app/main.py` mounts it automatically.

## 5. Verify & Package

```bash
python tools/affected_tests.py --run
python scripts/make_patch.py --out /tmp/kp-patch
```
