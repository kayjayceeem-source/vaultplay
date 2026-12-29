# Shorts UI proposal

Status: proposal on `feature/shorts-ui`, based on release/v1.6.3 (`2cd6c70`). Not deployed.

## Checklist
- [x] Capture current desktop view and diagnose with synthetic media.
- [x] Add labeled actions, navigation, seeking, details and first-use hints with ui-kit.
- [x] Add real-click behavior tests and extend the button coverage gate.
- [x] Capture proposal screenshots and compare first-frame timing on an isolated mock.

## Diagnosis (v1.6.3)
The HTML and CSS class names do not match. HTML uses `shorts-player-wrap`,
`shorts-video`, `shorts-overlay-info` and `shorts-side-actions`; CSS styles
`shorts-video-slot`, `shorts-actions` and `shorts-action-btn`. The video therefore
renders at its intrinsic 360 px width in the test, and five unlabeled 34 px buttons
sit in a small row underneath it. In light mode the title is not readable.
The end message overlaps those buttons.

| Existing action | Discoverability before |
|---|---|
| Previous / next with wheel | Wheel only; no visible explanation |
| Arrow up / down | Tooltip on previous / next buttons only |
| Space to pause / resume | No visible hint; clicking the video does nothing |
| M to mute | Tooltip only; mute button icon does not change |
| Favorite | Unlabeled heart; no keyboard shortcut |
| Edit / crop | Open full viewer via unlabeled expand icon, then Edit |
| More actions | Right-click only |
| Back | Sidebar only; `onBack` callback exists but is never called |
| Seek, position, date | Unavailable |

Videos loop. Multiple Shorts reshuffle after the last item. Only a single Short
shows the end message, for 1.6 seconds.

## Gaps compared with YouTube Shorts, Instagram Reels and TikTok desktop
1. Conventional apps place labeled actions in a vertical rail beside the video.
2. They provide a visible play/pause action, including clicking the video.
3. They provide a progress bar and allow seeking.
4. YouTube and TikTok desktop show prominent vertical previous / next buttons.
5. A personal library also needs position, date and a clear way back to the library.
6. A first-use hint and tooltips should explain navigation and keyboard shortcuts.
7. The portrait video should use the available desktop height.
8. Controls and text should remain readable in both themes.

## Implementation
Playback starts through the same dual-video player and preload path as before.
Control updates happen after calling `play()`. Progress uses media events, and
the only visibility timer stops when the user leaves Shorts.
The top bar shows the current video title on one line, with the full title in a tooltip.
The title and its tooltip are cleared with the other Shorts metadata when the session ends.
Multiple Shorts continue in a shuffled loop.

## Pointer actions from the Shorts player
| Action | v1.6.3 | Proposal |
|---|---:|---:|
| Next / previous | 1 / 1 | 1 / 1 |
| Favorite / mute | 1 / 1 | 1 / 1 |
| Pause | Keyboard only | 1 |
| Edit | 2 | 1 |
| View details | 2 (right-click context menu, then details) | 1 |
| Open full viewer | 1 | 2 |
| Seek | Unavailable | 1 |

The first visit adds one optional click to dismiss the guidance. Playback does
not wait for that dismissal.

## Transition
The centered video frame keeps the same layout and position.
Next moves the current video up 15% while fading to black over 120 ms.
The preloaded next video then moves up from 15% below while fading in over 180 ms.
Previous reverses the direction. Both phases use the same ease-out curve.
Only the video moves and fades. The action rail, navigation buttons, top bar and
seek bar stay still and fully visible. The seek bar resets to 0 for the new video.
Controls hide after 2.5 seconds of inactivity. Initial opening has no transition.
Reduced-motion preference uses an instant cut. Repeated input during fade-out is
combined into one swap; input during fade-in goes directly to the latest target.
There is no position counter.

The transition retains the second video element because it preloads the next Short.
The separate full-player Shorts navigation remains unchanged.

## Inline editing
편집 and E open the existing Quick Edit module over the current Short.
The Short pauses while editing. Saving creates a copy through the existing editor.
Closing or saving restores the same Short and playback position without reloading.
Previously paused Shorts remain paused. "편집실에서 열기" explicitly opens the separate Studio.

Shorts and QuickView use the same editor markup. In edit mode, the existing
player control bar moves into one glass dock below the video, and its seek control
contains a single clip timeline. The timeline reuses Studio's cached filmstrip,
shared ruler and trim handles from ui-kit/frame-timeline.js. The playhead moves from
left to right, as it does in the existing player. Returning to playback restores
the original control bar.
