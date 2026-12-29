# Quiet Glass UI Kit (v1.5.0)

Standalone, framework-agnostic UI component library built around **70% Clean Modern Minimal + 30% Subtle Liquid Glass**.
Designed for drop-in reuse across **KeepPlay**, **log-freely**, and future self-hosted services.

## Files

- `tokens.css` — Light & Dark design tokens (`--uk-*`), accent inheritance (`--theme`), hover-responsive opacity/alpha tokens, and automatic software-rendering fallback (`html.uk-reduced-glass` / `prefers-reduced-transparency`).
- `components.css` — Shared components:
  - Floating glass surfaces: `.uk-glass`, `.uk-glass-bar`, `.uk-glass-dock`, `.uk-glass-popover`
  - Buttons: `.uk-btn`, `.uk-btn-primary`, `.uk-btn-ghost`, `.uk-btn-danger`, `.uk-btn-danger-ghost`, `.uk-btn-sm`, `.uk-btn-xs`
  - Icon-only buttons: `.uk-icon-btn` (subtle frosted LED-backlight inner glow on hover + lightweight `opacity`-only `data-uk-tip` tooltip)
  - Segmented controls (`.uk-seg`), chips (`.uk-chip`), badges (`.uk-badge`), inputs (`.uk-input`), sliders (`.uk-slider`)
  - Unified Floating Glass Popover / Confirm Dialog (`.uk-modal-layer`, `.uk-popover-dialog`)
  - Floating Glass Bulk Bar (`.uk-bulk-bar`) & Toast Stack (`.uk-toast-stack`, `.uk-toast`)
  - QuickView in-place `opacity`-only control bar (`.uk-ql-controls`)
  - Shared player glass (.uk-player-glass), player titles (.uk-player-title), editing dock (.uk-edit-dock) and clip timeline (.uk-clip-filmstrip, .uk-clip-frame, .uk-clip-ruler-tick, .uk-trim-edge)
- `ui-kit.js` — Runtime helpers (`window.UIKit`):
  - `UIKit.detectReducedGlass()` — Auto-detects SwiftShader / llvmpipe / `prefers-reduced-transparency` and toggles `html.uk-reduced-glass`.
  - `UIKit.hydrateIconTooltips(root)` — Converts `title` on `.uk-icon-btn` into `data-uk-tip`.
  - `UIKit.createButton(opts)` / `UIKit.createIconButton(opts)` / `UIKit.confirmDialog(opts)`
  - `UIKit.probeVideoHwDecode()` — Lightweight `MediaCapabilities` probe for H.264 8-bit (`yuv420p`) hardware decode with automatic software fallback.

## 미디어 격자 (MediaGrid)

- `media-grid.js` + `media-grid.css` — Configurable aspect-true media grid: `UIKit.createMediaGrid(container, options)`. See [media-grid.md](media-grid.md).

## Drop-in Usage

```html
<link rel="stylesheet" href="/static/ui-kit/tokens.css" />
<link rel="stylesheet" href="/static/ui-kit/components.css" />
<script defer src="/static/ui-kit/ui-kit.js"></script>
```

## Performance & Design Rules

1. Apply glass (`backdrop-filter`) **only** to floating & navigational layers (sidebar, topbar, popovers, bottom docks, QuickView controls). Keep content grids/cards crisp and minimal.
2. **Never** animate `backdrop-filter` blur radius. Transition only `opacity`, `background-color`, `border-color`, `color`, and `box-shadow`.
3. Do not stack `backdrop-filter` on individual `.uk-icon-btn` buttons inside a glass bar; the parent bar holds the blur.

## `data-testid` Naming Convention (v1.6.0)

Interactive elements carry stable `data-testid` attributes using lowercase kebab-case `<view>-<action>` (e.g. `confirm-ok`, `confirm-cancel`, `toast-undo`, `nav-shorts`, `ql-next`, `photo-edit-save`, `studio-blur-track`, `filter-chip-clear`). Automated Playwright checks (`tests/live_check/`) target `data-testid` exclusively so copy or layout changes do not break verification.

## 프레임 타임라인 (FrameTimeline)

Studio and the Shorts/QuickView quick editor share `window.FrameTimeline` (`frame-timeline.js`). Frames reuse the existing cached media filmstrip.

| Option | Meaning |
|---|---|
| `container` | Element or selector to render into; creates a div if omitted. |
| `trackCount` | Number of tracks. Default: 1. Studio uses 4; quick edit uses 1. |
| `tracks` | Track descriptors: name, id, className, testId, or an existing element. |
| `variant` | default, studio, or quick; controls layout styling. |
| `ruler`, `playhead` | Descriptors for the ruler and playhead, using the same element fields as tracks. |
| `width` | Width in pixels. |
| `fps` | Default ruler frame rate; defaults to 30. |
| `deferredTracks` | Create tracks without inserting them; Studio configures clips before appendTrack(index). |

Methods: createClip() creates a clip in a track; renderFrames() fills it with existing frames; renderRuler() and setPlayhead() render time; createTrimHandle() and setTrim() provide trim controls. bindTrimKeyboard() enables focused or grabbed trim-handle stepping (Left/Right: one frame, Shift: one second) and its time tooltip. bindTrimLoop() loops a video within the selected range while it is playing.

```js
const timeline = FrameTimeline.create({ container: "#timeline", trackCount: 1 }); timeline.createClip({ trim: true });
```
