"""KeepPlay v1.5.0 UI Kit static audit, adaptive RAM cache, staging safety, codec & modularization tests."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app import __version__
from app.routes_system import PATCH_NOTES

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "app" / "static"


def test_v150_version_and_unique_patch_notes(vp_env):
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == "1.5.0"
    assert __version__ == "1.5.0"
    versions = [n["version"] for n in PATCH_NOTES]
    assert versions[0] == "1.5.0"
    assert "1.4.0" in versions
    assert len(versions) == len(set(versions)), "Patch note versions must be unique"
    h = vp_env["client"].get("/healthz").json()
    assert h == {"ok": True, "version": "1.5.0"}


def test_v150_ui_kit_single_source_of_truth_and_zero_legacy_buttons():
    # Standalone UI Kit files exist and obsolete files are removed
    for name in ("tokens.css", "components.css", "ui-kit.js", "README.md"):
        assert (STATIC / "ui-kit" / name).is_file(), f"Missing ui-kit/{name}"
    assert not (STATIC / "kp-components.css").exists(), "Obsolete kp-components.css must be removed"
    assert not (STATIC / "ui-shared.js").exists(), "Obsolete ui-shared.js must be folded into ui-kit.js"

    # index.html loads ui-kit assets cleanly
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "/static/ui-kit/tokens.css" in html
    assert "/static/ui-kit/components.css" in html
    assert "/static/ui-kit/ui-kit.js" in html
    assert "kp-components.css" not in html
    assert ">v1.5.0<" in html

    # Zero legacy bespoke button classes in HTML, CSS, or first-party JS
    legacy_re = re.compile(
        r"(?<![a-zA-Z0-9_-])(btn-accent|btn-ghost|btn-danger-ghost|pill-btn|icon-btn|ql-ico|kp-btn(?:-primary|-danger|-ghost|-sm|-xs)?)(?![a-zA-Z0-9_-])"
    )
    audit_files = [
        STATIC / "index.html",
        STATIC / "styles.css",
        STATIC / "studio.css",
        STATIC / "editor.css",
        STATIC / "app.js",
        STATIC / "quicklook.js",
        STATIC / "jobs.js",
        STATIC / "people.js",
        STATIC / "downloads.js",
        STATIC / "taskbar.js",
        STATIC / "admin.js",
    ]
    for path in audit_files:
        text = path.read_text(encoding="utf-8")
        hits = legacy_re.findall(text)
        assert not hits, f"Legacy button classes still present in {path.name}: {hits[:8]}"

    # Performance invariant: never animate backdrop-filter blur radius
    for css_path in (STATIC / "ui-kit" / "components.css", STATIC / "styles.css", STATIC / "studio.css"):
        css_text = css_path.read_text(encoding="utf-8")
        assert not re.search(r"transition\s*:[^;]*backdrop-filter", css_text), (
            f"{css_path.name} must never animate backdrop-filter"
        )


def test_v150_media_cache_adaptive_ram_ceiling():
    src = (STATIC / "media_cache.js").read_text(encoding="utf-8")
    assert "512 * 1024 * 1024" in src
    assert "256 * 1024 * 1024" in src
    assert "computeBudgetBytes" in src
    assert "navigator.deviceMemory" in src


def test_v150_staging_releases_ram_reservation_on_mkdtemp_failure(monkeypatch, tmp_path):
    from app import staging

    before = staging.reserved_work_ram_bytes()
    monkeypatch.setattr(staging, "choose_staging_base", lambda fb, need, current_ram_bytes=0: (tmp_path, True))

    def boom(*args, **kwargs):
        raise OSError("simulated mkdtemp failure")

    monkeypatch.setattr(staging.tempfile, "mkdtemp", boom)
    with pytest.raises(OSError, match="simulated mkdtemp failure"):
        staging.prepare_staging_workdir(tmp_path, 4 * 1024 * 1024, "kp_fail_")

    assert staging.reserved_work_ram_bytes() == before


def test_v150_h264_yuv420p_hw_friendly_codec_preserved():
    proxy_src = (ROOT / "app" / "proxy.py").read_text(encoding="utf-8")
    editor_src = (ROOT / "app" / "editor_ffmpeg.py").read_text(encoding="utf-8")
    assert "yuv420p" in proxy_src
    assert "libx264" in proxy_src
    assert "yuv420p" in editor_src
    ui_kit_js = (STATIC / "ui-kit" / "ui-kit.js").read_text(encoding="utf-8")
    assert "probeVideoHwDecode" in ui_kit_js
    assert "mediaCapabilities" in ui_kit_js


def test_v150_backend_modularization_preserves_public_symbols():
    from app import downloader, downloader_engine, editor, editor_ffmpeg, routes_media, routes_media_helpers, studio_render, studio_render_filters, studio_render_overlays

    assert downloader.build_ytdlp_command is downloader_engine.build_ytdlp_command
    assert downloader.validate_download_url is downloader_engine.validate_download_url
    assert editor.validate_edit_params is editor_ffmpeg.validate_edit_params
    assert editor._build_ffmpeg_command is editor_ffmpeg._build_ffmpeg_command
    assert routes_media._parse_range is routes_media_helpers._parse_range
    assert routes_media._serialize_media is routes_media_helpers._serialize_media
    assert studio_render.resolve_canvas is studio_render_filters.resolve_canvas
    assert studio_render.render_subtitle_png is studio_render_overlays.render_subtitle_png
