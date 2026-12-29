# Shorts UI proposal

Status: proposal on `feature/shorts-ui`, based on release/v1.6.3 (`2cd6c70`). Not deployed.

## Checklist
- [x] Capture current desktop view and diagnose with synthetic media.
- [ ] Add labeled actions, navigation, seeking, details and first-use hints with ui-kit.
- [ ] Add real-click behavior tests and extend the button coverage gate.
- [ ] Capture proposal screenshots and compare first-frame timing on an isolated mock.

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
