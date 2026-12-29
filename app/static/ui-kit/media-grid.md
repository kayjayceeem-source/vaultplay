# 미디어 격자 (MediaGrid)

`UIKit.createMediaGrid(container, options)`는 원본 비율을 유지하는 미디어 카드를 그립니다.
Load `tokens.css`, `components.css`, `media-grid.css`, `ui-kit.js`, then `media-grid.js`.

```js
const grid = UIKit.createMediaGrid(document.getElementById("host"), { items, search: true, typeFilter: true, sizeSlider: true, viewToggle: true, selection: true, pagination: "infinite", onOpen: (item) => openMedia(item) });
```

Creating another MediaGrid in the same container destroys the previous one.

## Options

| Option | Default | Description |
|---|---|---|
| `items` | `[]` | Media items: `id`, `title`, `source_name`, `mime_type` or `media_kind`, `width`, `height`, `duration_sec`, `thumb_url`, `thumb_rev`. |
| `search` | `false` | Show an instant search field for titles and source names. |
| `searchPlaceholder` | `"미디어 검색"` | Search field placeholder and accessible name. |
| `typeFilter` | `false` | Show a filter for all media, videos, photos, or audio. |
| `type` | `"all"` | Initial type: `"all"`, `"video"`, `"image"`, or `"audio"`. Applies even when the filter control is hidden. |
| `sizeSlider` | `false` | Show the shared size slider. Every grid follows the same per-user size, even when its own slider is hidden. |
| `scaleWithSize` | `true` | Follow the shared size preference. Set to `false` for a fixed size. |
| `rowHeight` | `190` | Row height in pixels at the default size. |
| `viewToggle` | `false` | Show the grid/list switch. |
| `view` | `"grid"` | Initial view: `"grid"` or `"list"`. |
| `selection` | `false` | Show selection checkboxes. Shift-click selects a range. |
| `selectedIds` | `[]` | Initially selected item IDs. |
| `typeBadge` | `true` | Show 사진 / 영상 / 오디오. |
| `durationBadge` | `true` | Show the duration of videos and audio. |
| `title` | `"below"` | `"below"`, `"overlay"`, or `false`. |
| `metadata` | `null` | Function `(item) => string` returning a second caption line. |
| `thumbnail` | `/api/media/{id}/thumb` | Function `(item) => url`. By default uses `thumb_url` when present. |
| `pagination` | `"fixed"` | `"fixed"` renders the fixed set; `"infinite"` loads more when scrolling. |
| `limit` | `0` | Maximum items in fixed mode; `0` means all filtered items. |
| `batchSize` | `30` | Number of items loaded per infinite-scroll batch. |
| `loadMore` | — | Optional async function returning the next array of items in infinite mode. Return an empty array when finished. |
| `scroll` | `false` | Scroll inside the grid. The container needs a constrained height. |
| `loading` | `false` | Show a loading message initially; a string sets its text. |
| `emptyText` | `"표시할 사진·영상이 없습니다."` | Message when there are no items. |
| `doubleClickToOpen` | `false` | Open with a double-click (or Enter) instead of a single click. |
| `onOpen` | — | `(item, visibleItems, event) => void`. |
| `onSelectionChange` | — | `(ids, items) => void`. |
| `label` | `"미디어 격자"` | Accessible name of the component. |
| `className`, `gridClass`, `cardClass` | `""` | Additional classes for the outer component, scrolling grid, and each card. |
| `cardTestId` | `"media-grid-card"` | Card test ID. Its open button uses the same ID plus `-open`. |

## Instance methods

- `el`, `grid`: outer element and the element containing the cards.
- `setItems(items)`: replace items and clear the loading message.
- `setMessage(text)`: show a loading or error message in place of the items.
- `update(options)`: change options and re-render.
- `getSelected()`, `clearSelection()`: read or clear selected items.
- `destroy()`: remove the component and disconnect its observers and listeners. Call this when removing a temporary view.

## Shared size

KeepPlay registers its Library preference, so MediaGrid and the Library use the same saved per-user value.
To put one slider above several grids, leave `sizeSlider: false` on those grids:

```js
const slider = UIKit.createMediaGridSizeSlider("my-size");
header.appendChild(slider);
// On cleanup: slider.destroy();
```

Other hosts can call `UIKit.setMediaGridUser(userId)` to separate saved standalone preferences, or register their own store with `UIKit.setMediaGridSizeStore({ min, max, defaultCols, get, set, rowHeight })`. Call `UIKit.refreshMediaGridSize()` after changing that store externally.
