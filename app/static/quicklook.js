/* VaultPlay v0.2.3 Unified Quick Look (Photo + Video + Apple Photos In-Place Editor + Aspect-Locked Floating PiP + Minimize Dock). */
(function () {
  "use strict";

  var MIN_DOCK_CAP = 5;
  var MIN_DOCK_VISIBLE = 3;
  // Minimized edits are scoped per user so a later login in the same tab never sees them.
  var SESSION_STORE_PREFIX = "vp_min_edits_v1:";
  var LEGACY_SESSION_STORE_KEY = "vp_min_edits_v1";

  var CROP_RATIOS = [
    { id: "free", label: "자유", ratio: null },
    { id: "9:16", label: "9:16", ratio: 9 / 16 },
    { id: "16:9", label: "16:9", ratio: 16 / 9 },
    { id: "1:1", label: "1:1", ratio: 1 },
    { id: "4:5", label: "4:5", ratio: 4 / 5 },
    { id: "4:3", label: "4:3", ratio: 4 / 3 },
  ];

  function fmtSec(sec) {
    var s = Math.max(0, Math.floor(Number(sec) || 0));
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    var r = s % 60;
    if (h > 0) return h + ":" + String(m).padStart(2, "0") + ":" + String(r).padStart(2, "0");
    return m + ":" + String(r).padStart(2, "0");
  }

  function fmtSecPrecise(sec) {
    var v = Math.max(0, Number(sec) || 0);
    var m = Math.floor(v / 60);
    var r = v - m * 60;
    var rStr = (Math.abs(r - Math.round(r)) < 0.05) ? String(Math.round(r)).padStart(2, "0") : r.toFixed(1).padStart(4, "0");
    return m + ":" + rStr;
  }

  function parseTimeStr(raw) {
    var s = String(raw || "").trim();
    if (!s) return NaN;
    if (/^\d+(?:\.\d+)?$/.test(s)) return parseFloat(s);
    var parts = s.split(":");
    if (parts.length === 2) {
      var m = parseFloat(parts[0]);
      var sec = parseFloat(parts[1]);
      if (isFinite(m) && isFinite(sec) && m >= 0 && sec >= 0) return m * 60 + sec;
    } else if (parts.length === 3) {
      var h = parseFloat(parts[0]);
      var m3 = parseFloat(parts[1]);
      var s3 = parseFloat(parts[2]);
      if (isFinite(h) && isFinite(m3) && isFinite(s3) && h >= 0 && m3 >= 0 && s3 >= 0) return h * 3600 + m3 * 60 + s3;
    }
    return NaN;
  }

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function defaultEditState(duration) {
    return {
      trimStart: 0,
      trimEnd: Math.max(0, Number(duration) || 0),
      rotate: 0,
      flipH: false,
      flipV: false,
      mute: false,
      crop: null,
      cropAspect: "free",
      quality: "original",
      saveMode: "copy",
      trimMode: "accurate",
      keyframeSnap: false,
      segments: [],
      color: { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" },
    };
  }

  function summarizeEdit(ed, dur) {
    var parts = [];
    if (dur > 0 && (ed.trimStart > 0.05 || (ed.trimEnd > 0 && ed.trimEnd < dur - 0.05))) {
      parts.push("구간 " + fmtSec(ed.trimStart) + "–" + fmtSec(ed.trimEnd));
    }
    if (ed.rotate % 360) parts.push((ed.rotate % 360) + "° 회전");
    if (ed.flipH) parts.push("좌우 반전");
    if (ed.flipV) parts.push("상하 반전");
    if (ed.crop) parts.push("크롭" + (ed.cropAspect && ed.cropAspect !== "free" ? " (" + ed.cropAspect + ")" : ""));
    if (ed.mute) parts.push("음소거");
    return parts.length ? parts.join(" · ") : "편집 대기";
  }

  /**
   * Pure aspect-locked crop box computation in pixel space (exposed for unit/E2E verification too).
   * Clamps strictly inside [0, boundsW] x [0, boundsH] WITHOUT ever distorting aspectRatio.
   */
  function computeLockedCropBox(startBox, handle, dx, dy, boundsW, boundsH, aspectRatio) {
    var minPx = 32;
    var left = startBox.left;
    var top = startBox.top;
    var right = startBox.left + startBox.width;
    var bottom = startBox.top + startBox.height;

    if (!aspectRatio) {
      if (handle.indexOf("w") !== -1) left = clamp(left + dx, 0, right - minPx);
      if (handle.indexOf("e") !== -1) right = clamp(right + dx, left + minPx, boundsW);
      if (handle.indexOf("n") !== -1) top = clamp(top + dy, 0, bottom - minPx);
      if (handle.indexOf("s") !== -1) bottom = clamp(bottom + dy, top + minPx, boundsH);
      return { left: left, top: top, width: right - left, height: bottom - top };
    }

    var anchorX = handle.indexOf("w") !== -1 ? right : left;
    var anchorY = handle.indexOf("n") !== -1 ? bottom : top;
    var dirX = handle.indexOf("w") !== -1 ? -1 : 1;
    var dirY = handle.indexOf("n") !== -1 ? -1 : 1;

    var rawW = Math.max(minPx, (dirX > 0 ? (right + dx - anchorX) : (anchorX - (left + dx))));
    var rawH = Math.max(minPx, (dirY > 0 ? (bottom + dy - anchorY) : (anchorY - (top + dy))));

    var w = Math.abs(dx) >= Math.abs(dy) ? rawW : rawH * aspectRatio;
    var h = w / aspectRatio;

    var maxW = dirX > 0 ? (boundsW - anchorX) : anchorX;
    var maxH = dirY > 0 ? (boundsH - anchorY) : anchorY;

    if (w > maxW) {
      w = maxW;
      h = w / aspectRatio;
    }
    if (h > maxH) {
      h = maxH;
      w = h * aspectRatio;
    }

    var minW = Math.max(minPx, minPx * aspectRatio);
    var minH = minW / aspectRatio;
    if (w < minW && minW <= maxW && minH <= maxH) {
      w = minW;
      h = minH;
    }

    return {
      left: dirX > 0 ? anchorX : anchorX - w,
      top: dirY > 0 ? anchorY : anchorY - h,
      width: w,
      height: h,
    };
  }

  // v1.6.4 inline "이름 추가": type a name under an unnamed face and press Enter.
  // Shared by the viewer face chips and the People cards.
  function buildInlineNameField(opts) {
    var wrap = document.createElement("div");
    wrap.className = "kp-inline-name";
    var input = document.createElement("input");
    input.type = "text";
    input.className = "uk-input kp-inline-name-input";
    input.placeholder = "이름 추가";
    input.setAttribute("aria-label", "이름 추가");
    input.setAttribute("data-testid", opts.testId || "inline-name-input");
    input.autocomplete = "off";
    ["click", "pointerdown", "mousedown", "dblclick"].forEach(function (type) {
      wrap.addEventListener(type, function (ev) { ev.stopPropagation(); });
    });
    input.addEventListener("keydown", function (ev) {
      ev.stopPropagation();
      if (ev.key === "Escape") {
        input.value = "";
        input.blur();
        return;
      }
      if (ev.key !== "Enter" || ev.isComposing) return;
      ev.preventDefault();
      var name = input.value.trim();
      if (!name || input.disabled) return;
      input.disabled = true;
      Promise.resolve(opts.onSubmit(name)).then(function () {
        input.disabled = false;
        input.value = "";
      }, function () {
        input.disabled = false;
        input.focus();
      });
    });
    wrap.appendChild(input);
    return wrap;
  }

  function createQuickLook(hooks) {
    // Changes only when the signed-in session ends, unlike qlOpenGen, which also
    // changes when the same user opens another video.
    var qlSessionGen = 0;
    var pendingSessionListeners = new Set();

    function captureQlSession() {
      var session = qlSessionGen;
      return function () { return session === qlSessionGen; };
    }

    // Track one-time media listeners: they retain the previous media through their
    // closures, so ending the session removes them immediately.
    function listenOnceForSession(el, type, handler) {
      var session = captureQlSession();
      function remove() {
        el.removeEventListener(type, wrapped);
        pendingSessionListeners.delete(remove);
      }
      function wrapped(ev) {
        remove();
        if (session()) handler(ev);
      }
      pendingSessionListeners.add(remove);
      el.addEventListener(type, wrapped, { once: true });
      return remove;
    }
    var overlay = document.getElementById("quickLookOverlay");
    var inlineEdit = null;
    var inlineHome = overlay ? overlay.parentNode : null;
    var inlineNext = overlay ? overlay.nextSibling : null;

    function mountInlineEdit(options) {
      inlineEdit = {
        onClose: options.onClose,
        host: options.host
      };
      options.host.appendChild(overlay);
      overlay.classList.add("ql-shorts-inline");
      var back = document.getElementById("edBackToPlayerBtn");
      var label = back && back.querySelector("span");
      if (label) label.textContent = "쇼츠로";
      return inlineEdit;
    }

    function unmountInlineEdit() {
      if (!inlineEdit) return;
      var session = inlineEdit;
      inlineEdit = null;
      qlOpenGen += 1;
      if (inlineHome) {
        if (inlineNext && inlineNext.parentNode === inlineHome) inlineHome.insertBefore(overlay, inlineNext);
        else inlineHome.appendChild(overlay);
      }
      overlay.classList.remove("ql-shorts-inline");
      var back = document.getElementById("edBackToPlayerBtn");
      var label = back && back.querySelector("span");
      if (label) label.textContent = "플레이어로";
      if (typeof session.onClose === "function") session.onClose();
    }
    var sheet = document.getElementById("quickLookSheet");

    // Photo elements
    var photoStage = document.getElementById("qlPhotoStage");
    var photoViewport = document.getElementById("qlPhotoViewport");
    var photoImg = document.getElementById("qlPhotoImg");
    var photoTitle = document.getElementById("qlPhotoTitle");
    var photoMeta = document.getElementById("qlPhotoMeta");
    var photoCounter = document.getElementById("qlPhotoCounter");
    var photoPrev = document.getElementById("qlPhotoPrev");
    var photoNext = document.getElementById("qlPhotoNext");
    var photoZoomOut = document.getElementById("qlPhotoZoomOut");
    var photoZoomReset = document.getElementById("qlPhotoZoomReset");
    var photoZoomIn = document.getElementById("qlPhotoZoomIn");
    var photoRotateBtn = document.getElementById("qlPhotoRotate");
    var photoDownload = document.getElementById("qlPhotoDownload");
    var photoMoreBtn = document.getElementById("qlPhotoMoreBtn");

    // Unified Video / Edit / Floating elements
    var videoStage = document.getElementById("qlVideoStage");
    var videoViewport = document.getElementById("qlVideoViewport");
    var videoEl = document.getElementById("qlVideoEl");
    var qlAudioCover = document.getElementById("qlAudioCover");
    var qlAudioArt = document.getElementById("qlAudioArt");
    var qlAudioTitle = document.getElementById("qlAudioTitle");
    var qlAudioCodec = document.getElementById("qlAudioCodec");
    var qlAudioEqCanvas = document.getElementById("qlAudioEqCanvas");
    var qlAudioMinimizeBtn = document.getElementById("qlAudioMinimizeBtn");
    if (qlAudioEqCanvas && hooks && hooks.getEqualizer) {
      var sharedEq = hooks.getEqualizer();
      if (sharedEq) sharedEq.registerCanvas(qlAudioEqCanvas, { bars: 28 });
    }
    if (qlAudioMinimizeBtn) {
      qlAudioMinimizeBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (!currentMedia) return;
        var m = currentMedia;
        var t = Number(videoEl && videoEl.currentTime) || 0;
        var wasPlaying = !!(videoEl && !videoEl.paused && !videoEl.ended);
        var list = hooks && hooks.getAudioList ? hooks.getAudioList() : [m];
        closeCompletely();
        if (hooks && typeof hooks.onMinimizeAudio === "function") {
          hooks.onMinimizeAudio(m, list, t, wasPlaying);
        }
      });
    }
    var bufferingEl = document.getElementById("qlVideoBuffering");
    var videoTitle = document.getElementById("qlVideoTitle");
    var videoMeta = document.getElementById("qlVideoMeta");
    var qualityBtn = document.getElementById("qlQualityBtn");
    var floatBtn = document.getElementById("qlFloatBtn");
    var enterEditBtn = document.getElementById("qlEnterEditBtn");
    var similarBtn = document.getElementById("qlSimilarBtn");
    var floatSimilarBtn = document.getElementById("qlFloatSimilarBtn");
    var similarPopover = document.getElementById("qlSimilarPopover");
    var similarStrip = document.getElementById("qlSimilarStrip");
    var similarCloseBtn = document.getElementById("qlSimilarCloseBtn");
    var notesBtn = document.getElementById("qlNotesBtn");
    var framesBtn = document.getElementById("qlFramesBtn");
    var videoMoreBtn = document.getElementById("qlVideoMoreBtn");
    var playPauseBtn = document.getElementById("qlPlayPauseBtn");
    var timeCur = document.getElementById("qlTimeCur");
    var timeDur = document.getElementById("qlTimeDur");
    var seekTrack = document.getElementById("qlSeekTrack");
    var seekFill = document.getElementById("qlSeekFill");
    var seekKnob = document.getElementById("qlSeekKnob");
    var speedBtn = document.getElementById("qlSpeedBtn");
    var muteBtn = document.getElementById("qlMuteBtn");
    var captureBtn = document.getElementById("qlCaptureBtn");
    var vZoomOut = document.getElementById("qlVideoZoomOut");
    var vZoomReset = document.getElementById("qlVideoZoomReset");
    var vZoomIn = document.getElementById("qlVideoZoomIn");
    var videoDownload = document.getElementById("qlVideoDownload");

    // In-place Edit controls (same sheet, same <video>)
    var edBackBtn = document.getElementById("edBackToPlayerBtn");
    var edToolsBar = document.getElementById("edToolsBar");
    var edToolTrim = document.getElementById("edToolTrim");
    var edToolCrop = document.getElementById("edToolCrop");
    var edToolRotate = document.getElementById("edToolRotate");
    var edToolFlipH = document.getElementById("edToolFlipH");
    var edToolFlipV = document.getElementById("edToolFlipV");
    var edToolMute = document.getElementById("edToolMute");
    var edToolCapture = document.getElementById("edToolCapture");
    var edToolUndo = document.getElementById("edToolUndo");
    var edToolReset = document.getElementById("edToolReset");
    var edQualityBtn = document.getElementById("edQualityBtn");
    var edSaveOverwriteBtn = document.getElementById("edSaveOverwriteBtn");
    var edSaveCopyBtn = document.getElementById("edSaveCopyBtn");
    var edTrimStartInput = document.getElementById("edTrimStartInput");
    var edTrimEndInput = document.getElementById("edTrimEndInput");
    var qlFloatEditBtn = document.getElementById("qlFloatEditBtn");
    var qlFloatMinBtn = document.getElementById("qlFloatMinBtn");
    var qlEditDock = document.getElementById("qlEditDock");
    var cropAspectPill = document.getElementById("edCropAspectBar");

    // Photo Edit DOM refs
    var qlPhotoEditBtn = document.getElementById("qlPhotoEditBtn");
    var photoEdBackBtn = document.getElementById("photoEdBackBtn");
    var photoEdMinBtn = document.getElementById("photoEdMinBtn");
    var photoCropOverlay = document.getElementById("photoCropOverlay");
    var photoCropBox = document.getElementById("photoCropBox");
    var photoCropAspectBar = document.getElementById("photoCropAspectBar");
    var photoToolCrop = document.getElementById("photoToolCrop");
    var photoToolRotate = document.getElementById("photoToolRotate");
    var photoToolFlipH = document.getElementById("photoToolFlipH");
    var photoToolFlipV = document.getElementById("photoToolFlipV");
    var photoToolUndo = document.getElementById("photoToolUndo");
    var photoToolRedo = document.getElementById("photoToolRedo");
    var photoToolColor = document.getElementById("photoToolColor");
    var photoColorPopup = document.getElementById("photoColorPopup");
    var edToolColor = document.getElementById("edToolColor");
    var edColorPopup = document.getElementById("edColorPopup");
    var edKeyframeSnapBtn = document.getElementById("edKeyframeSnapBtn");
    var edLosslessModeBtn = document.getElementById("edLosslessModeBtn");
    var edAddSegmentBtn = document.getElementById("edAddSegmentBtn");
    var edSegmentsList = document.getElementById("edSegmentsList");
    var photoToolReset = document.getElementById("photoToolReset");
    var photoSaveOverwrite = document.getElementById("photoSaveOverwrite");
    var photoSaveCopy = document.getElementById("photoSaveCopy");
    var photoSaveBtn = document.getElementById("photoSaveBtn");
    var edMoreBtn = document.getElementById("edMoreBtn");
    var edMinBtn = document.getElementById("edMinBtn");
    var edExportBtn = document.getElementById("edExportBtn");
    var edCurTime = document.getElementById("edCurTime");
    var edFrameTimeline = document.getElementById("edTimelineViewport").frameTimeline;
    var edTrimTrack = document.getElementById("edTrimTrack");
    var edTimelineViewport = document.getElementById("edTimelineViewport");
    var edTimelineRuler = document.getElementById("edTimelineRuler");
    var edTimelineScrollBar = document.getElementById("edTimelineScrollBar");
    var edTrimFilmstrip = document.getElementById("edTrimFilmstrip");
    var edZoomInBtn = document.getElementById("edZoomInBtn");
    var edZoomOutBtn = document.getElementById("edZoomOutBtn");
    var edZoomFitBtn = document.getElementById("edZoomFitBtn");
    var edZoomLabel = document.getElementById("edZoomLabel");
    var edDragTimeBadge = document.getElementById("edDragTimeBadge");
    var qlCompressBtn = document.getElementById("qlCompressBtn");
    var edZoom = 1;
    var edViewStart = 0;
    var edLastStep = { majorSec: 1, minorSec: 0.5, snapSec: 0.5, isFrame: false, fps: 30 };
    var edFilmstripRaf = 0;

    function getEdDur() {
      return Math.max(0.01, (videoEl && videoEl.duration) || (currentMedia && currentMedia.duration_sec) || 1);
    }
    function getEdFps() {
      return Math.max(1, (currentMedia && Number(currentMedia.fps)) || 30);
    }
    function getEdMaxZoom() {
      var dur = getEdDur();
      return Math.max(20, Math.min(120, (dur * getEdFps()) / 4));
    }
    function getEdViewDuration() {
      return getEdDur() / Math.max(1, edZoom);
    }
    function clampEdViewStart() {
      var dur = getEdDur();
      var vDur = getEdViewDuration();
      edViewStart = clamp(edViewStart, 0, Math.max(0, dur - vDur));
    }
    var edPlayheadTime = document.getElementById("edPlayheadTime");
    function updateEdPlayheadTime() {
      if (!edPlayheadTime || !videoEl) return;
      var pct = edTimeToPct(videoEl.currentTime || 0);
      var text = fmtSec(videoEl.currentTime || 0);
      if (edPlayheadTime.textContent !== text) edPlayheadTime.textContent = text;
      // Keep the label inside the timeline at either end.
      edPlayheadTime.dataset.edge = pct < 5 ? "start" : (pct > 95 ? "end" : "middle");
    }

    function refreshEdZoomedFilmstrip() {
      edFilmstripRaf = 0;
      if (!edTrimFilmstrip || !currentMedia || !(overlay && overlay.classList.contains("editing-mode"))) return;
      var R = window.FrameTimeline;
      if (!R) return;
      var rec = isAudioMedia(currentMedia) ? null : ensureQlFilmstripDims(currentMedia.id);
      edFrameTimeline.renderFrames(edTrimTrack, {
        url: rec && rec.loaded ? rec.url : "",
        frames: rec && rec.loaded ? Math.max(1, rec.frames || 12) : 12,
        width: Math.max(1, edTrimTrack.clientWidth || 240),
        height: Math.max(1, edTrimTrack.clientHeight || 48),
        duration: getEdDur(),
        viewStart: edViewStart,
        viewDuration: getEdViewDuration(),
        zoom: edZoom,
      });
    }

    // Single place that maps a time to its horizontal % inside the visible (possibly zoomed) window.
    // updateTrimVisuals, timeupdate and renderEdTimelineView all use it so handles, playhead and ruler never disagree.
    function edTimeToPct(sec) {
      var R = window.FrameTimeline;
      if (!R || !(overlay && overlay.classList.contains("editing-mode"))) {
        var d0 = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 1;
        return clamp((Number(sec) || 0) / d0 * 100, 0, 100);
      }
      var trackW = Math.max(1, (edTrimTrack && edTrimTrack.clientWidth) || 300);
      var x = clamp(R.timeToX(Number(sec) || 0, edViewStart, getEdViewDuration(), trackW), 0, trackW);
      return (x / trackW) * 100;
    }
    function resetEdTimelineZoom() {
      edZoom = 1;
      edViewStart = 0;
    }
    function renderEdTimelineView() {
      clampEdViewStart();
      var dur = getEdDur();
      var vDur = getEdViewDuration();
      var trackW = Math.max(1, (edTrimTrack && edTrimTrack.clientWidth) || 300);
      var R = window.FrameTimeline;
      if (R && edTimelineRuler) {
        edLastStep = edFrameTimeline.renderRuler({
          viewStart: edViewStart,
          viewDuration: vDur,
          duration: dur,
          widthPx: trackW,
          fps: getEdFps(),
        });
      }
      if (edZoomLabel) edZoomLabel.textContent = edZoom.toFixed(1) + "×";
      if (edTimelineScrollBar) {
        var maxStart = Math.max(0, dur - vDur);
        edTimelineScrollBar.hidden = edZoom <= 1.01;
        edTimelineScrollBar.max = maxStart.toFixed(3);
        edTimelineScrollBar.value = edViewStart.toFixed(3);
      }
      if (R && edTrimTrack) {
        edFrameTimeline.setTrim(edTrimTrack, {
          start: editState.trimStart,
          end: editState.trimEnd,
          viewStart: edViewStart,
          viewDuration: vDur,
          width: trackW,
        });
        if (edTrimPlayhead && videoEl) {
          edFrameTimeline.setPlayhead(videoEl.currentTime || 0, {
            viewStart: edViewStart, viewDuration: vDur, width: trackW,
          });
        }
      }
      if (!edFilmstripRaf) edFilmstripRaf = requestAnimationFrame(refreshEdZoomedFilmstrip);
    }
    if (edTrimTrack && window.ResizeObserver) {
      var edLastTrackWidth = 0;
      new ResizeObserver(function () {
        var width = edTrimTrack.clientWidth;
        if (width === edLastTrackWidth) return;
        edLastTrackWidth = width;
        if (width > 0 && overlay.classList.contains("editing-mode")) renderEdTimelineView();
      }).observe(edTrimTrack);
    }

    function setEdZoom(nextZoom, anchorPx) {
      var dur = getEdDur();
      var trackW = Math.max(1, (edTrimTrack && edTrimTrack.clientWidth) || 300);
      var R = window.FrameTimeline;
      var oldVDur = getEdViewDuration();
      var px = typeof anchorPx === "number" ? clamp(anchorPx, 0, trackW) : trackW / 2;
      var anchorSec = R ? R.xToTime(px, edViewStart, oldVDur, trackW) : (edViewStart + (px / trackW) * oldVDur);
      edZoom = clamp(nextZoom, 1, getEdMaxZoom());
      var newVDur = getEdViewDuration();
      edViewStart = anchorSec - (px / trackW) * newVDur;
      clampEdViewStart();
      renderEdTimelineView();
    }
    if (qlCompressBtn) {
      qlCompressBtn.addEventListener("click", function () {
        if (currentMedia && currentMedia.id && window.VaultPlayCompressUI) {
          window.VaultPlayCompressUI.openModal([currentMedia.id]);
        }
      });
    }
    if (edZoomInBtn) edZoomInBtn.addEventListener("click", function () { setEdZoom(edZoom * 1.6); });
    if (edZoomOutBtn) edZoomOutBtn.addEventListener("click", function () { setEdZoom(edZoom / 1.6); });
    if (edZoomFitBtn) edZoomFitBtn.addEventListener("click", function () { edZoom = 1; edViewStart = 0; renderEdTimelineView(); });
    if (edTimelineScrollBar) {
      edTimelineScrollBar.addEventListener("input", function () {
        edViewStart = Number(edTimelineScrollBar.value) || 0;
        renderEdTimelineView();
      });
    }
    if (edTimelineViewport) {
      edTimelineViewport.addEventListener("wheel", function (ev) {
        if (!(overlay && overlay.classList.contains("editing-mode"))) return;
        ev.preventDefault();
        var dur = getEdDur();
        var vDur = getEdViewDuration();
        if (ev.shiftKey || Math.abs(ev.deltaX) > Math.abs(ev.deltaY)) {
          var delta = Math.abs(ev.deltaX) > Math.abs(ev.deltaY) ? ev.deltaX : ev.deltaY;
          edViewStart += (delta / 240) * vDur;
          clampEdViewStart();
          renderEdTimelineView();
          return;
        }
        var rect = edTrimTrack ? edTrimTrack.getBoundingClientRect() : edTimelineViewport.getBoundingClientRect();
        var cursorX = ev.clientX - rect.left;
        var factor = ev.deltaY < 0 ? 1.25 : 0.8;
        setEdZoom(edZoom * factor, cursorX);
      }, { passive: false });
    }
    var edTrimRange = document.getElementById("edTrimRange");
    var edTrimPlayhead = document.getElementById("edTrimPlayhead");
    var edTrimStartHandle = document.getElementById("edTrimStartHandle");
    var edTrimEndHandle = document.getElementById("edTrimEndHandle");
    var edRangeMeta = document.getElementById("edRangeMeta");
    var edStateSummary = document.getElementById("edStateSummary");
    var edCropOverlay = document.getElementById("edCropOverlay");
    var edCropBox = document.getElementById("edCropBox");
    var edToolExtractAudio = document.getElementById("edToolExtractAudio");
    var edAudioExtractPanel = document.getElementById("edAudioExtractPanel");
    var edAudioRangeLabel = document.getElementById("edAudioRangeLabel");
    var edVideoAudioSaveBtn = document.getElementById("edVideoAudioSaveBtn");
    var edVideoAudioDlBtn = document.getElementById("edVideoAudioDlBtn");
    var edAudioDirectBar = document.getElementById("edAudioDirectBar");
    var edAudioSaveBtn = document.getElementById("edAudioSaveBtn");
    var edAudioDownloadBtn = document.getElementById("edAudioDownloadBtn");

    // Floating mini-player chrome
    var floatChrome = document.getElementById("qlFloatChrome");
    var floatTitle = document.getElementById("qlFloatTitle");
    var floatPlayBtn = document.getElementById("qlFloatPlayBtn");
    var floatExpandBtn = document.getElementById("qlFloatExpandBtn");
    var floatCloseBtn = document.getElementById("qlFloatCloseBtn");

    // Drawers & overflow menu & dock
    var drawerBackdrop = document.getElementById("qlDrawerBackdrop");
    var notesDrawer = document.getElementById("qlNotesDrawer");
    var infoDrawer = document.getElementById("qlInfoDrawer");
    var infoBody = document.getElementById("qlInfoBody");
    var infoCloseBtn = document.getElementById("qlInfoCloseBtn");
    var faceBoxOverlay = document.getElementById("qlFaceBoxOverlay");
    var activeFacePopover = null;
    var activeFacePopoverDetach = null;
    function closeFacePopover() {
      if (activeFacePopoverDetach) { activeFacePopoverDetach(); activeFacePopoverDetach = null; }
      if (activeFacePopover && activeFacePopover.parentNode) activeFacePopover.parentNode.removeChild(activeFacePopover);
      activeFacePopover = null;
      if (faceBoxOverlay) faceBoxOverlay.hidden = true;
    }
    function highlightFaceBox(f) {
      if (!faceBoxOverlay || !photoImg || !f) return;
      var imgRect = photoImg.getBoundingClientRect();
      var stageEl = photoImg.parentElement;
      if (!stageEl || !imgRect.width || !imgRect.height) return;
      var stageRect = stageEl.getBoundingClientRect();
      faceBoxOverlay.style.left = (imgRect.left - stageRect.left + f.bbox_x * imgRect.width) + "px";
      faceBoxOverlay.style.top = (imgRect.top - stageRect.top + f.bbox_y * imgRect.height) + "px";
      faceBoxOverlay.style.width = Math.max(16, f.bbox_w * imgRect.width) + "px";
      faceBoxOverlay.style.height = Math.max(16, f.bbox_h * imgRect.height) + "px";
      faceBoxOverlay.hidden = false;
    }
    function openFacePopover(anchorBtn, f, mediaObj) {
      closeFacePopover();
      var pop = document.createElement("div");
      pop.className = "kp-popover ql-face-popover";
      pop.setAttribute("role", "dialog");
      pop.setAttribute("aria-label", "얼굴 인물 지정");

      var title = document.createElement("div");
      title.className = "kp-pop-section-label";
      title.textContent = f.person_name ? ("인물: " + f.person_name) : "인물 이름 지정";
      pop.appendChild(title);

      var row = document.createElement("div");
      row.className = "kp-pop-input-row";
      var inp = document.createElement("input");
      inp.type = "text";
      inp.className = "kp-input kp-input-sm";
      inp.placeholder = "이름 입력...";
      inp.value = f.person_name || "";
      inp.maxLength = 120;
      var saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "uk-btn uk-btn-primary uk-btn-sm";
      saveBtn.textContent = "저장";
      function doAssignName() {
        var nm = inp.value.trim();
        if (!nm) return;
        saveBtn.disabled = true;
        var session = captureQlSession();
        window.VP_API.patchFace(f.id, { new_person_name: nm }).then(function () {
          if (!session()) return;
          closeFacePopover();
          if (opts.onToast) opts.onToast("인물 이름을 지정했습니다.", false);
          refreshInfoDrawerData(mediaObj);
        }).catch(function (err) {
          if (opts.onToast) opts.onToast((err && err.message) || "지정 실패", true);
          saveBtn.disabled = false;
        });
      }
      saveBtn.addEventListener("click", doAssignName);
      inp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") { ev.preventDefault(); doAssignName(); }
      });
      row.appendChild(inp);
      row.appendChild(saveBtn);
      pop.appendChild(row);

      var existWrap = document.createElement("div");
      existWrap.className = "ql-face-pop-existing";
      pop.appendChild(existWrap);
      var peopleSession = captureQlSession();
      window.VP_API.listPeople({ include_hidden: false }).then(function (pdata) {
        if (!peopleSession()) return;
        var people = ((pdata && pdata.named) || []).concat((pdata && pdata.unnamed) || []).filter(function (p) {
          return p.id !== f.person_id;
        }).slice(0, 5);
        if (!people.length || !activeFacePopover) return;
        var elbl = document.createElement("div");
        elbl.className = "kp-pop-section-label";
        elbl.textContent = "기존 인물에 연결";
        existWrap.appendChild(elbl);
        people.forEach(function (p) {
          var pb = document.createElement("button");
          pb.type = "button";
          pb.className = "kp-pop-list-item";
          pb.textContent = (p.name || "이름 없음") + " (" + (p.media_count || 0) + "개)";
          pb.addEventListener("click", function () {
            window.VP_API.patchFace(f.id, { person_id: p.id }).then(function () {
              closeFacePopover();
              if (opts.onToast) opts.onToast("기존 인물에 연결했습니다.", false);
              refreshInfoDrawerData(mediaObj);
            }).catch(function (err) {
              if (opts.onToast) opts.onToast((err && err.message) || "연결 실패", true);
            });
          });
          existWrap.appendChild(pb);
        });
      }).catch(function () {});

      var sep = document.createElement("div");
      sep.className = "kp-pop-sep";
      pop.appendChild(sep);

      if (f.person_id) {
        var viewAllBtn = document.createElement("button");
        viewAllBtn.type = "button";
        viewAllBtn.className = "kp-pop-list-item";
        viewAllBtn.textContent = "이 인물 사진 모두 보기";
        viewAllBtn.addEventListener("click", function () {
          closeFacePopover();
          closeCompletely();
          if (hooks && typeof hooks.onOpenPerson === "function") hooks.onOpenPerson(f.person_id);
        });
        pop.appendChild(viewAllBtn);

        var detachBtn = document.createElement("button");
        detachBtn.type = "button";
        detachBtn.className = "kp-pop-list-item danger";
        detachBtn.textContent = "이 사람 아니에요 (분리)";
        detachBtn.addEventListener("click", function () {
          window.VP_API.patchFace(f.id, { detach: true }).then(function () {
            closeFacePopover();
            if (opts.onToast) opts.onToast("얼굴을 인물에서 분리했습니다.", false);
            refreshInfoDrawerData(mediaObj);
          }).catch(function (err) {
            if (opts.onToast) opts.onToast((err && err.message) || "분리 실패", true);
          });
        });
        pop.appendChild(detachBtn);
      }

      document.body.appendChild(pop);
      activeFacePopover = pop;
      if (window.VP_UI && window.VP_UI.anchorFloating) {
        window.VP_UI.anchorFloating(pop, anchorBtn, { placement: "left", align: "start", gap: 8 });
      }
      if (window.VP_UI && window.VP_UI.bindDismissable) {
        activeFacePopoverDetach = window.VP_UI.bindDismissable(pop, function () { return anchorBtn; }, function () { return Boolean(activeFacePopover); }, closeFacePopover);
      }
      setTimeout(function () { inp.focus(); }, 20);
    }
    function refreshInfoDrawerData(mediaObj) {
      if (!mediaObj || !mediaObj.id) return;
      var session = captureQlSession();
      window.VP_API.getMediaInfo(mediaObj.id).then(function (d) {
        if (!session()) return;
        if (!infoDrawer.hidden) renderInfoDrawer(d);
      }).catch(function () {});
    }
    var photoInfoBtn = document.getElementById("qlPhotoInfoBtn");
    var videoInfoBtn = document.getElementById("qlVideoInfoBtn");
    var infoReqSeq = 0;
    var notesCount = document.getElementById("qlNotesCount");
    var noteForm = document.getElementById("qlNoteForm");
    var noteInput = document.getElementById("qlNoteInput");
    var noteAtBadge = document.getElementById("qlNoteAtBadge");
    var notesList = document.getElementById("qlNotesList");
    var framesDrawer = document.getElementById("qlFramesDrawer");
    var drawerCaptureBtn = document.getElementById("qlDrawerCaptureBtn");
    var drawerSheetBtn = document.getElementById("qlDrawerSheetBtn");
    var framesList = document.getElementById("qlFramesList");
    var overflowMenu = document.getElementById("qlOverflowMenu");
    var minDock = document.getElementById("minDock");

    // v1.0.1: On-demand lazy editor loader + hover/focus pre-warming (0 editor fetches on initial load / passive playback)
    var assetToken = (document.body && document.body.getAttribute("data-asset-token")) || "";
    var editorPromises = {};
    var editorPrewarmed = {};
    var editorCssLoaded = false;
    var editorCssPrewarmed = false;
    var videoEditorApi = null;
    var audioEditorApi = null;
    var photoEditorApi = null;
    var editorMetrics = (window.__VP_EDITOR_METRICS__ = window.__VP_EDITOR_METRICS__ || {});

    function versionedStatic(file) {
      return "/static/" + file + (assetToken ? ("?v=" + encodeURIComponent(assetToken)) : "");
    }

    function ensureEditorCss() {
      if (editorCssLoaded) return;
      editorCssLoaded = true;
      var link = document.createElement("link");
      link.rel = "stylesheet";
      link.href = versionedStatic("editor.css");
      document.head.appendChild(link);
    }

    // v1.6.2: warm the HTTP cache without <link rel=preload>, which warns when unused.
    function warmStaticAsset(url) {
      if (typeof fetch === "function") fetch(url, { credentials: "same-origin" }).catch(function () {});
    }

    function prewarmEditor(kind) {
      if (!kind || editorPrewarmed[kind] || editorPromises[kind]) return;
      editorPrewarmed[kind] = true;
      if (!editorCssPrewarmed && !editorCssLoaded) {
        editorCssPrewarmed = true;
        warmStaticAsset(versionedStatic("editor.css"));
      }
      warmStaticAsset(versionedStatic("editor-" + kind + ".js"));
    }


    function exitFullscreenSafe() {
      if (window.VP_UI && typeof window.VP_UI.exitFullscreenSafe === "function") {
        return window.VP_UI.exitFullscreenSafe();
      }
      try {
        var fsEl = document.fullscreenElement || document.webkitFullscreenElement;
        if (fsEl && typeof (document.exitFullscreen || document.webkitExitFullscreen) === "function") {
          var p = (document.exitFullscreen || document.webkitExitFullscreen).call(document);
          if (p && typeof p.then === "function") return p.catch(function () {});
        }
        if (videoEl && videoEl.webkitDisplayingFullscreen && typeof videoEl.webkitExitFullscreen === "function") {
          videoEl.webkitExitFullscreen();
        }
      } catch (_e) {}
      return Promise.resolve();
    }

    function isAudioMedia(media) {
      var m = media || currentMedia;
      if (!m) return false;
      return m.media_kind === "audio" || String(m.mime_type || "").indexOf("audio/") === 0;
    }

    function getEditorContext() {
      return {
        el: {
          videoViewport: videoViewport,
          videoEl: videoEl,
          edCropOverlay: edCropOverlay,
          edCropBox: edCropBox,
          cropAspectPill: cropAspectPill,
          edToolTrim: edToolTrim,
          edToolCrop: edToolCrop,
          edToolRotate: edToolRotate,
          edToolFlipH: edToolFlipH,
          edToolFlipV: edToolFlipV,
          edToolMute: edToolMute,
          edQualityBtn: edQualityBtn,
          edSaveOverwriteBtn: edSaveOverwriteBtn,
          edSaveCopyBtn: edSaveCopyBtn,
          edExportBtn: edExportBtn,
          edToolExtractAudio: edToolExtractAudio,
          edAudioExtractPanel: edAudioExtractPanel,
          edAudioRangeLabel: edAudioRangeLabel,
          edVideoAudioSaveBtn: edVideoAudioSaveBtn,
          edVideoAudioDlBtn: edVideoAudioDlBtn,
          edAudioDirectBar: edAudioDirectBar,
          edAudioSaveBtn: edAudioSaveBtn,
          edAudioDownloadBtn: edAudioDownloadBtn,
          photoViewport: photoViewport,
          photoImg: photoImg,
          photoCropOverlay: photoCropOverlay,
          photoCropBox: photoCropBox,
          photoCropAspectBar: photoCropAspectBar,
          photoToolCrop: photoToolCrop,
          photoToolTilt: document.getElementById("photoToolTilt"),
          photoToolBlur: document.getElementById("photoToolBlur"),
          photoToolRotate: photoToolRotate,
          photoToolFlipH: photoToolFlipH,
          photoToolFlipV: photoToolFlipV,
          photoToolUndo: photoToolUndo,
          photoToolRedo: photoToolRedo,
          photoToolColor: photoToolColor,
          photoColorPopup: photoColorPopup,
          edToolColor: edToolColor,
          edColorPopup: edColorPopup,
          edKeyframeSnapBtn: edKeyframeSnapBtn,
          edLosslessModeBtn: edLosslessModeBtn,
          edAddSegmentBtn: edAddSegmentBtn,
          edSegmentsList: edSegmentsList,
          photoToolReset: photoToolReset,
          photoSaveOverwrite: photoSaveOverwrite,
          photoSaveCopy: photoSaveCopy,
          photoSaveBtn: photoSaveBtn,
          photoBlurCanvas: document.getElementById("photoBlurCanvas"),
          photoBlurRectsLayer: document.getElementById("photoBlurRectsLayer"),
          photoBlurCursor: document.getElementById("photoBlurCursor"),
          photoBlurPopup: document.getElementById("photoBlurPopup"),
          photoBlurSizeRow: document.getElementById("photoBlurSizeRow"),
          photoBlurSizeRange: document.getElementById("photoBlurSizeRange"),
          photoBlurSizeVal: document.getElementById("photoBlurSizeVal"),
          photoBlurStrengthRange: document.getElementById("photoBlurStrengthRange"),
          photoBlurStrengthVal: document.getElementById("photoBlurStrengthVal"),
          photoBlurUndoBtn: document.getElementById("photoBlurUndoBtn"),
          photoBlurClearBtn: document.getElementById("photoBlurClearBtn"),
          photoTiltOverlay: document.getElementById("photoTiltOverlay"),
          photoTiltFrame: document.getElementById("photoTiltFrame"),
          photoTiltPanel: document.getElementById("photoTiltPanel"),
          photoTiltRange: document.getElementById("photoTiltRange"),
          photoTiltValStraighten: document.getElementById("photoTiltValStraighten"),
          photoTiltValVertical: document.getElementById("photoTiltValVertical"),
          photoTiltValHorizontal: document.getElementById("photoTiltValHorizontal"),
          photoTiltAxisReset: document.getElementById("photoTiltAxisReset"),
          photoTiltResetAll: document.getElementById("photoTiltResetAll"),
        },
        hooks: hooks,
        clamp: clamp,
        fmtSec: fmtSec,
        fmtSecPrecise: fmtSecPrecise,
        applyCropDom: applyCropDom,
        getCropRatioValue: getCropRatioValue,
        getMode: function () { return mode; },
        isFloating: function () { return mode === "floating"; },
        isVideoEditing: isVideoEditing,
        isAudioMedia: function () { return isAudioMedia(currentMedia); },
        getCurrentMedia: function () { return currentMedia; },
        getCurrentPhotoMedia: function () { return currentPhotoMedia; },
        getEditState: function () { return editState; },
        isCropActive: function () { return cropActive; },
        setCropActive: function (v) { cropActive = !!v; },
        pushUndo: pushUndo,
        syncEditUi: syncEditUi,
        applyVideoEditTransform: applyVideoEditTransform,
        isVideoComparingOriginal: function () { return videoComparingOriginal; },
        getPhotoEditState: function () { return photoEditState; },
        resetPhotoEditState: function () {
          photoEditState = { rotate: 0, flipH: false, flipV: false, crop: null, cropAspect: "free", tilt: { straighten: 0, horizontal: 0, vertical: 0 }, blur: { strokes: [], rects: [] }, color: { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" }, saveMode: photoEditState.saveMode };
        },
        isPhotoCropActive: function () { return photoCropActive; },
        setPhotoCropActive: function (v) { photoCropActive = !!v; },
        pushPhotoUndo: function () {
          photoUndoStack.push(JSON.parse(JSON.stringify(photoEditState)));
          if (photoUndoStack.length > 30) photoUndoStack.shift();
          photoRedoStack = [];
        },
        popPhotoUndo: function () {
          if (!photoUndoStack.length) return false;
          photoRedoStack.push(JSON.parse(JSON.stringify(photoEditState)));
          if (photoRedoStack.length > 30) photoRedoStack.shift();
          photoEditState = photoUndoStack.pop();
          return true;
        },
        popPhotoRedo: function () {
          if (!photoRedoStack.length) return false;
          photoUndoStack.push(JSON.parse(JSON.stringify(photoEditState)));
          if (photoUndoStack.length > 30) photoUndoStack.shift();
          photoEditState = photoRedoStack.pop();
          return true;
        },
        canPhotoUndo: function () { return photoUndoStack.length > 0; },
        canPhotoRedo: function () { return photoRedoStack.length > 0; },
        applyPhotoEditTransform: applyPhotoEditTransform,
        removeMinimizedEdit: removeMinimizedEdit,
        closeCompletely: closeCompletely,
        openVaultPhoto: openVaultPhoto,
        registerVideoEditor: function (api) { videoEditorApi = api; },
        registerAudioEditor: function (api) { audioEditorApi = api; },
        registerPhotoEditor: function (api) { photoEditorApi = api; },
      };
    }

    function ensureEditor(kind) {
      var t0 = performance.now();
      ensureEditorCss();
      if (editorPromises[kind]) {
        return editorPromises[kind].then(function () {
          var m = editorMetrics[kind] || {};
          m.warmMs = Number((performance.now() - t0).toFixed(2));
          editorMetrics[kind] = m;
        });
      }
      var wasPrewarmed = !!editorPrewarmed[kind];
      editorPromises[kind] = new Promise(function (resolve, reject) {
        if (window.VP_EDITORS && window.VP_EDITORS[kind]) {
          window.VP_EDITORS[kind].bind(getEditorContext());
          resolve();
          return;
        }
        var s = document.createElement("script");
        s.src = versionedStatic("editor-" + kind + ".js");
        s.async = false;
        s.onload = function () {
          if (window.VP_EDITORS && window.VP_EDITORS[kind]) {
            window.VP_EDITORS[kind].bind(getEditorContext());
          }
          editorMetrics[kind] = {
            coldMs: Number((performance.now() - t0).toFixed(2)),
            prewarmed: wasPrewarmed,
          };
          resolve();
        };
        s.onerror = function () {
          delete editorPromises[kind];
          reject(new Error("편집 모듈을 불러오지 못했습니다."));
        };
        document.head.appendChild(s);
      });
      return editorPromises[kind];
    }

    var mode = null; // null | "photo" | "photo-edit" | "video" | "editor" | "floating"
    var floatingEditing = false;
    var currentPhotoMedia = null;
    var photoEditState = { rotate: 0, flipH: false, flipV: false, crop: null, cropAspect: "free", tilt: { straighten: 0, horizontal: 0, vertical: 0 }, blur: { strokes: [], rects: [] }, saveMode: "copy" };
    var photoUndoStack = [];
    var photoRedoStack = [];
    var photoCropActive = false;
    var currentMedia = null;
    var photoItems = [];
    var photoIdx = 0;
    var photoRot = 0;
    var useProxy = false;
    var speeds = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0];
    var speedIdx = 2;

    var zoom = { scale: 1, tx: 0, ty: 0, dragging: false, startX: 0, startY: 0 };
    var idleTimer = 0;

    var editState = defaultEditState(0);
    var editUndoStack = [];
    var cropActive = false;

    var floatRect = { left: 28, top: 82, width: 380, height: 214, ratio: 16 / 9 };

    var minimizedEdits = [];
    var dockExpanded = false;

    var dockUserId = null; // set by app.js after login; null means nothing is persisted or shown

    function removeLegacyMinimizedKey() {
      try { sessionStorage.removeItem(LEGACY_SESSION_STORE_KEY); } catch (_e) {}
    }

    // Remove minimized-edit entries of every user (used when nobody is signed in).
    function removeAllMinimizedKeys() {
      try {
        var doomed = [];
        for (var i = 0; i < sessionStorage.length; i++) {
          var k = sessionStorage.key(i);
          if (k && (k === LEGACY_SESSION_STORE_KEY || k.indexOf(SESSION_STORE_PREFIX) === 0)) doomed.push(k);
        }
        doomed.forEach(function (k) { sessionStorage.removeItem(k); });
      } catch (_e) {}
    }

    // Keep only the fields the dock and restore need (no full media object / metadata).
    function minimalSnapshot(s, userId) {
      var rect = (s.miniRect && isFinite(s.miniRect.width) && isFinite(s.miniRect.height))
        ? {
            left: Math.round(Number(s.miniRect.left) || 24),
            top: Math.round(Number(s.miniRect.top) || 72),
            width: Math.round(Number(s.miniRect.width) || 440),
            height: Math.round(Number(s.miniRect.height) || 280),
          }
        : null;
      return {
        userId: String(userId),
        mediaId: s.mediaId,
        mediaKind: s.mediaKind === "photo" ? "photo" : "video",
        title: s.title || "편집 중",
        thumbUrl: s.thumbUrl || "",
        width: Number(s.width) || 0,
        height: Number(s.height) || 0,
        durationSec: Number(s.durationSec) || 0,
        restoreMode: s.restoreMode === "mini" ? "mini" : "full",
        miniRect: rect,
        currentTime: Number(s.currentTime) || 0,
        editState: s.editState || null,
        summary: s.summary || "",
        savedAt: s.savedAt || "",
      };
    }

    function loadMinimizedEdits() {
      minimizedEdits = [];
      removeLegacyMinimizedKey();
      if (dockUserId === null) return;
      try {
        var raw = sessionStorage.getItem(SESSION_STORE_PREFIX + dockUserId);
        var arr = raw ? JSON.parse(raw) : [];
        if (!Array.isArray(arr)) return;
        minimizedEdits = arr
          .filter(function (s) {
            return s && s.mediaId && String(s.userId) === String(dockUserId);
          })
          .map(function (s) { return minimalSnapshot(s, dockUserId); });
      } catch (_e) {
        minimizedEdits = [];
      }
    }

    function saveMinimizedEdits() {
      if (dockUserId === null) return;
      removeLegacyMinimizedKey();
      try {
        sessionStorage.setItem(SESSION_STORE_PREFIX + dockUserId, JSON.stringify(minimizedEdits));
      } catch (_e) {}
    }

    // Called on login / session restore with the authenticated user's id.
    function bindDockUser(userId) {
      dockUserId = (userId === null || userId === undefined) ? null : String(userId);
      loadMinimizedEdits();
      renderMinDock();
    }

    // Called on logout / 401 / login screen: drop this tab's minimized edits and close viewers.
    function clearSessionMetadata() {
      [
        photoTitle, photoMeta, photoCounter, videoTitle, videoMeta,
        qlAudioTitle, qlAudioCodec, floatTitle, timeCur, timeDur,
        infoBody, notesList, notesCount, noteAtBadge, framesList,
        faceBoxOverlay, overflowMenu,
      ].forEach(function (el) {
        if (el) el.textContent = "";
      });
      if (qlAudioArt) qlAudioArt.innerHTML = '<svg><use href="#i-music"/></svg>';
      if (noteInput) noteInput.value = "";
    }

    function clearDockSession() {
      qlSessionGen += 1;
      pendingSessionListeners.forEach(function (remove) { remove(); });
      pendingSessionListeners.clear();
      photoImg.onload = null;
      removeAllMinimizedKeys();
      dockUserId = null;
      minimizedEdits = [];
      dockExpanded = false;
      closeCompletely();
      renderMinDock();
      if (minDock) minDock.textContent = "";
      // v0.2.6.1 (I3): forget this user's Shorts history and any prefetched item.
      shortsHistory = [];
      shortsIdx = -1;
      shortsPrefetch = null;
      shortsSeq += 1;
      qlOpenGen += 1;
      shortsBusy = false;
      preloadCache.clear();
      qlFilmstripDims = {};
      photoItems = [];
      photoIdx = 0;
      currentNotes = [];
      currentFrames = [];
      infoReqSeq += 1;
      clearSessionMetadata();
      // currentSrc is read-only: the browser may keep its last URL after src is
      // removed and load() resets the reused player. Do not use it as media state.
    }

    function closePopovers() {
      if (typeof closeCollectionPopover === "function") closeCollectionPopover();
      if (overflowMenu) overflowMenu.hidden = true;
      if (similarPopover) similarPopover.hidden = true;
      if (similarBtn) similarBtn.classList.remove("active");
      if (floatSimilarBtn) floatSimilarBtn.classList.remove("active");
      if (videoEditorApi && typeof videoEditorApi.closePopovers === "function") videoEditorApi.closePopovers();
      if (drawerBackdrop) drawerBackdrop.hidden = true;
      if (notesDrawer) notesDrawer.hidden = true;
      if (framesDrawer) framesDrawer.hidden = true;
      closeFacePopover();
      if (infoDrawer) infoDrawer.hidden = true;
      if (notesBtn) notesBtn.classList.remove("active");
      if (framesBtn) framesBtn.classList.remove("active");
      if (photoInfoBtn) photoInfoBtn.classList.remove("active");
      if (videoInfoBtn) videoInfoBtn.classList.remove("active");
    }

    function clearRevealZones() {
      if (!videoStage) return;
      videoStage.classList.remove("ql-bottom-reveal");
      videoStage.classList.remove("ql-top-reveal");
    }

    function setIdleAutoFade() {
      clearTimeout(idleTimer);
      if (videoStage) {
        videoStage.classList.remove("ql-idle-hide");
        clearRevealZones();
      }
      if (mode !== "video" || videoEl.paused || !notesDrawer.hidden || !framesDrawer.hidden || (infoDrawer && !infoDrawer.hidden) || !overflowMenu.hidden) {
        return;
      }
      idleTimer = setTimeout(function () {
        if (mode === "video" && !videoEl.paused && notesDrawer.hidden && framesDrawer.hidden && (!infoDrawer || infoDrawer.hidden) && overflowMenu.hidden) {
          videoStage.classList.add("ql-idle-hide");
          clearRevealZones();
        }
      }, 2000);
    }

    if (videoStage) {
      videoStage.addEventListener("pointermove", function (ev) {
        if (mode !== "video" || videoEl.paused || overlay.classList.contains("editing-mode") || overlay.classList.contains("floating-mode")) {
          return;
        }
        var rect = videoStage.getBoundingClientRect();
        var relY = ev.clientY - rect.top;
        var nearBottom = relY >= rect.height - 140 || (ev.target && ev.target.closest && !!ev.target.closest(".ql-bottom-center"));
        var nearTop = relY <= 88 || (ev.target && ev.target.closest && !!ev.target.closest(".ql-top-left, .ql-top-center, .ql-top-right"));
        if (videoStage.classList.contains("ql-idle-hide")) {
          videoStage.classList.toggle("ql-bottom-reveal", nearBottom);
          videoStage.classList.toggle("ql-top-reveal", nearTop && !nearBottom);
          if (nearBottom || nearTop) {
            clearTimeout(idleTimer);
          }
        } else if (nearBottom || nearTop) {
          clearTimeout(idleTimer);
        } else {
          setIdleAutoFade();
        }
      });
      videoStage.addEventListener("pointerleave", function () {
        if (mode === "video" && !videoEl.paused) {
          clearRevealZones();
          videoStage.classList.add("ql-idle-hide");
        }
      });
    }

    function applyZoomTransform(targetEl, extraTransform) {
      if (!targetEl) return;
      var t = "translate(" + zoom.tx.toFixed(1) + "px, " + zoom.ty.toFixed(1) + "px) scale(" + zoom.scale.toFixed(3) + ")";
      if (extraTransform) t += " " + extraTransform;
      targetEl.style.transform = t;
      var pct = Math.round(zoom.scale * 100) + "%";
      if (photoZoomReset) {
        photoZoomReset.textContent = pct;
        photoZoomReset.classList.toggle("is-zoomed", zoom.scale > 1.01);
      }
      if (vZoomReset) {
        vZoomReset.textContent = zoom.scale > 1.01 ? (pct + " · 100%") : pct;
        vZoomReset.classList.toggle("is-zoomed", zoom.scale > 1.01);
      }
    }

    function resetZoom() {
      zoom.scale = 1;
      zoom.tx = 0;
      zoom.ty = 0;
      if (mode === "photo") {
        applyZoomTransform(photoImg, photoRot ? "rotate(" + photoRot + "deg)" : "");
      } else {
        applyVideoEditTransform();
      }
    }

    function zoomAtPoint(viewportEl, targetEl, nextScale, clientX, clientY, extraTransform) {
      nextScale = clamp(nextScale, 1, 5);
      if (nextScale <= 1.01) {
        zoom.scale = 1;
        zoom.tx = 0;
        zoom.ty = 0;
        applyZoomTransform(targetEl, extraTransform);
        return;
      }
      var rect = viewportEl.getBoundingClientRect();
      var prev = zoom.scale;
      if (nextScale < prev) {
        var ratio = (nextScale - 1) / Math.max(0.001, prev - 1);
        zoom.tx *= ratio;
        zoom.ty *= ratio;
      } else {
        var cx = clientX - rect.left - rect.width / 2;
        var cy = clientY - rect.top - rect.height / 2;
        var factor = nextScale / prev;
        zoom.tx = cx - (cx - zoom.tx) * factor;
        zoom.ty = cy - (cy - zoom.ty) * factor;
      }
      zoom.scale = nextScale;
      applyZoomTransform(targetEl, extraTransform);
    }

    function bindWheelZoom(viewportEl, getTarget, getExtra, isEnabled) {
      var isVideoVp = !!(viewportEl && viewportEl.closest && viewportEl.closest(".ql-video-stage"));
      var isPhoneViewport = function () { return window.innerWidth <= 768; };
      viewportEl.addEventListener("wheel", function (e) {
        if (isVideoVp && isPhoneViewport()) return;
        if (!isEnabled() || e.ctrlKey || e.metaKey) return;
        e.preventDefault();
        var factor = e.deltaY < 0 ? 1.16 : (1 / 1.16);
        zoomAtPoint(viewportEl, getTarget(), zoom.scale * factor, e.clientX, e.clientY, getExtra());
      }, { passive: false });

      viewportEl.addEventListener("dblclick", function (e) {
        if (isVideoVp && isPhoneViewport()) return;
        if (!isEnabled()) return;
        if (zoom.scale > 1.05) resetZoom();
        else zoomAtPoint(viewportEl, getTarget(), 2.2, e.clientX, e.clientY, getExtra());
      });

      viewportEl.addEventListener("pointerdown", function (e) {
        if (isVideoVp && isPhoneViewport()) return;
        if (!isEnabled() || zoom.scale <= 1.02) return;
        if (e.target.closest && e.target.closest(".ed-crop-box, .crop-h")) return;
        zoom.dragging = true;
        zoom.startX = e.clientX - zoom.tx;
        zoom.startY = e.clientY - zoom.ty;
        viewportEl.setPointerCapture(e.pointerId);
      });

      viewportEl.addEventListener("pointermove", function (e) {
        if (!zoom.dragging) return;
        zoom.tx = e.clientX - zoom.startX;
        zoom.ty = e.clientY - zoom.startY;
        applyZoomTransform(getTarget(), getExtra());
      });

      viewportEl.addEventListener("pointerup", function () { zoom.dragging = false; });
      viewportEl.addEventListener("pointercancel", function () { zoom.dragging = false; });
    }

    bindWheelZoom(
      photoViewport,
      function () { return photoImg; },
      function () { return photoRot ? "rotate(" + photoRot + "deg)" : ""; },
      function () { return mode === "photo"; }
    );

    bindWheelZoom(
      videoViewport,
      function () { return videoEl; },
      function () { return mode === "editor" ? buildEditTransform() : ""; },
      function () { return mode === "video"; }
    );

    // Scope add 4: a 90/270 CSS rotation keeps the unrotated pixel size, so a
    // landscape frame can overflow the viewport and no longer match the crop box,
    // which is laid out on the fitted rotated content rect. Scale the rotated
    // element down so the displayed content is exactly that rect.
    var videoComparingOriginal = false;
    var videoClipWrap = document.getElementById("qlVideoClipWrap");
    var edCompareOrigBtn = document.getElementById("edCompareOrigBtn");

    function rotationFitScale(rot, contentW, contentH, vpW, vpH) {
      rot = ((rot % 360) + 360) % 360;
      if ((rot !== 90 && rot !== 270) || !contentW || !contentH || !vpW || !vpH) return 1;
      var vr = contentW / contentH;
      var pr = vpW / vpH;
      var cw, ch;
      if (vr > pr) { cw = vpW; ch = cw / vr; }
      else { ch = vpH; cw = ch * vr; }
      return Math.min(vpW / ch, vpH / cw);
    }

    function computeVideoContentRect(rotDeg) {
      if (!videoViewport || !videoEl) return null;
      var vpRect = videoViewport.getBoundingClientRect();
      if (!vpRect.width || !vpRect.height) return null;
      var vw = videoEl.videoWidth || (currentMedia && currentMedia.width) || 16;
      var vh = videoEl.videoHeight || (currentMedia && currentMedia.height) || 9;
      var rot = ((rotDeg % 360) + 360) % 360;
      var effW = (rot === 90 || rot === 270) ? vh : vw;
      var effH = (rot === 90 || rot === 270) ? vw : vh;
      var vr = effW / Math.max(1, effH);
      var pr = vpRect.width / Math.max(1, vpRect.height);
      var rw, rh;
      if (vr > pr) { rw = vpRect.width; rh = rw / vr; }
      else { rh = vpRect.height; rw = rh * vr; }
      return {
        vpW: vpRect.width,
        vpH: vpRect.height,
        offsetX: (vpRect.width - rw) / 2,
        offsetY: (vpRect.height - rh) / 2,
        width: rw,
        height: rh,
      };
    }

    function buildEditTransform() {
      if (videoComparingOriginal) return "";
      var parts = [];
      // CSS transforms apply right-to-left, so write in reverse of server order (rotate -> flip).
      if (videoViewport && videoEl) {
        var vp = videoViewport.getBoundingClientRect();
        var fit = rotationFitScale(editState.rotate, videoEl.videoWidth, videoEl.videoHeight, vp.width, vp.height);
        if (Math.abs(fit - 1) > 0.001) parts.push("scale(" + fit.toFixed(4) + ")");
      }
      if (editState.flipH || editState.flipV) {
        parts.push("scale(" + (editState.flipH ? -1 : 1) + ", " + (editState.flipV ? -1 : 1) + ")");
      }
      if (editState.rotate % 360) parts.push("rotate(" + (editState.rotate % 360) + "deg)");
      return parts.join(" ");
    }

    function applyVideoCropPreview() {
      if (!videoClipWrap) return;
      var ed = isVideoEditing();
      var c = editState && editState.crop;
      var isFull = !c || (c.x <= 0.001 && c.y <= 0.001 && c.w >= 0.999 && c.h >= 0.999);
      var b = computeVideoContentRect(ed && !videoComparingOriginal ? editState.rotate : 0);
      if (ed && !videoComparingOriginal && !cropActive && c && !isFull && b) {
        var top = Math.max(0, b.offsetY + c.y * b.height);
        var left = Math.max(0, b.offsetX + c.x * b.width);
        var right = Math.max(0, b.vpW - (b.offsetX + (c.x + c.w) * b.width));
        var bottom = Math.max(0, b.vpH - (b.offsetY + (c.y + c.h) * b.height));
        videoClipWrap.style.clipPath =
          "inset(" + top.toFixed(2) + "px " + right.toFixed(2) + "px " + bottom.toFixed(2) + "px " + left.toFixed(2) + "px)";
        videoClipWrap.dataset.previewRect = JSON.stringify({
          x: left,
          y: top,
          w: Math.max(1, b.vpW - left - right),
          h: Math.max(1, b.vpH - top - bottom),
        });
      } else {
        videoClipWrap.style.clipPath = "";
        if (b) {
          var rx = (ed && !videoComparingOriginal && c && !isFull) ? (b.offsetX + c.x * b.width) : b.offsetX;
          var ry = (ed && !videoComparingOriginal && c && !isFull) ? (b.offsetY + c.y * b.height) : b.offsetY;
          var rw = (ed && !videoComparingOriginal && c && !isFull) ? (c.w * b.width) : b.width;
          var rh = (ed && !videoComparingOriginal && c && !isFull) ? (c.h * b.height) : b.height;
          videoClipWrap.dataset.previewRect = JSON.stringify({ x: rx, y: ry, w: rw, h: rh });
        } else {
          delete videoClipWrap.dataset.previewRect;
        }
      }
    }

    function applyVideoEditTransform() {
      var ed = isVideoEditing();
      applyZoomTransform(videoEl, ed ? buildEditTransform() : "");
      if (ed) {
        videoEl.muted = videoComparingOriginal ? false : !!editState.mute;
        if (videoComparingOriginal) {
          videoEl.style.filter = "";
        }
      }
      applyVideoCropPreview();
    }

    function detachVideo() {
      try { videoEl.pause(); } catch (_e) {}
      videoEl.removeAttribute("src");
      try { videoEl.load(); } catch (_e) {}
    }

    function isVideoEditing() {
      return mode === "editor" || (mode === "floating" && floatingEditing);
    }

    // Both viewers reuse this editor. Move the original playback controls into
    // the single editing dock and put them back when returning to playback.
    var editorPlayerControls = document.getElementById("qlPlayControls");
    var editorPlayerHome = editorPlayerControls.parentNode;
    var editorPlayerNext = editorPlayerControls.nextSibling;
    var editorDockShell = document.getElementById("edDockShell");
    var editorSpeed = document.getElementById("qlSpeedBtn");
    var editorSpeedNext = editorSpeed.nextSibling;
    var editorContext = document.getElementById("edContextRow");
    var editorHeader = document.querySelector("#qlVideoStage .ql-video-title-bar");
    var editorHeaderActions = document.getElementById("edHeaderActions");
    var editorSaveActions = document.getElementById("edSaveActions");
    var editorFloatingSave = document.getElementById("edFloatingSaveSlot");
    var editorSegments = document.getElementById("edSegmentsBar");

    function placeEditorControls(isEditor) {
      if (isEditor) {
        if (editorPlayerControls.parentNode !== editorDockShell) {
          editorDockShell.insertBefore(editorPlayerControls, editorDockShell.firstChild);
        }
        if (!isAudioMedia(currentMedia) && editorSpeed.parentNode !== editorContext) {
          editorContext.insertBefore(editorSpeed, editorSegments.nextSibling);
        }
        var saveHome = overlay.classList.contains("floating-mode") ? editorFloatingSave : editorHeaderActions;
        if (editorSaveActions.parentNode !== saveHome) saveHome.appendChild(editorSaveActions);
      } else {
        if (editorSpeed.parentNode !== editorPlayerControls) {
          editorPlayerControls.insertBefore(editorSpeed, editorSpeedNext);
        }
        if (editorPlayerControls.parentNode !== editorPlayerHome) {
          editorPlayerHome.insertBefore(editorPlayerControls, editorPlayerNext);
        }
        if (editorSaveActions.parentNode !== editorHeaderActions) {
          editorHeaderActions.appendChild(editorSaveActions);
        }
      }
      editorHeader.classList.toggle("uk-player-glass", !!isEditor);
      editorHeader.classList.toggle("uk-edit-header", !!isEditor);
      edTimelineViewport.hidden = !isEditor;
      seekFill.hidden = !!isEditor;
      document.getElementById("qlSeekKnob").hidden = !!isEditor;
      seekTrack.setAttribute("role", isEditor ? "group" : "slider");
    }

    var cancelPendingTrimSeek = null;
    var edTrimKeyboard = null;
    var edTrimLoop = null;
    function isVideoTrimEditing() {
      return !!(currentMedia && !isAudioMedia(currentMedia) && overlay && !overlay.hidden &&
        overlay.classList.contains("editing-mode"));
    }
    function resetTrimPreview() {
      if (edTrimKeyboard) edTrimKeyboard.reset();
      if (edTrimLoop) edTrimLoop.reset();
    }

    function setVideoUiMode(isEditor) {
      placeEditorControls(isEditor);
      if (isEditor || currentMedia) {
        overlay.classList.toggle("uk-quick-video-edit", !!(isEditor && currentMedia && !isAudioMedia(currentMedia)));
      } else {
        overlay.classList.remove("uk-quick-video-edit");
      }
      if (!isEditor) resetTrimPreview();
      if (!isEditor) {
        if (edFilmstripRaf) {
          cancelAnimationFrame(edFilmstripRaf);
          edFilmstripRaf = 0;
        }
        window.FrameTimeline.clearClipFrames(edTrimFilmstrip);
      }
      videoStage.querySelectorAll(".play-only").forEach(function (el) { el.hidden = isEditor; });
      videoStage.querySelectorAll(".edit-only").forEach(function (el) { el.hidden = !isEditor; });
      if (qlEditDock) qlEditDock.hidden = !isEditor;
      if (!isEditor) videoComparingOriginal = false;
      if (edCropOverlay) edCropOverlay.hidden = !(isEditor && cropActive && !videoComparingOriginal);
      if (cropAspectPill) cropAspectPill.hidden = !(isEditor && cropActive && !videoComparingOriginal);
      overlay.classList.toggle("editing-mode", isEditor);
      resetEdTimelineZoom();
      applyVideoCropPreview();
      syncShortsNav();
      if (isEditor) {
        overlay.hidden = false;
        videoStage.hidden = false;
        videoStage.classList.remove("ql-idle-hide");
        clearTimeout(idleTimer);
      } else {
        cropActive = false;
        setIdleAutoFade();
      }
      syncEditUi();
    }

    // F015/F018: the photo viewer must own a history entry and a layer like the video
    // viewer, so browser Back closes the viewer/editor instead of leaving the app.
    function registerPhotoViewerNav() {
      if (window.UIKit && window.UIKit.nav) window.UIKit.nav.pushState("quicklook-photo");
      if (window.UIKit && window.UIKit.layers) {
        window.UIKit.layers.push({
          id: "quicklook",
          kind: "viewer",
          isOpen: function () { return !overlay.hidden && mode !== "floating"; },
          onClose: function () {
            if (mode === "photo-edit" && photoEditorApi && typeof photoEditorApi.closeOpenPanels === "function" && photoEditorApi.closeOpenPanels()) {
              return false;
            }
            if (mode === "editor" || mode === "photo-edit") return requestExitCurrentEdit();
            closeCompletely();
            return true;
          },
        });
      }
    }

    function openPhoto(items, startIndex) {
      if (inlineEdit) closeCompletely();
      currentPhotoMedia = null;
      photoCropActive = false;
      if (mode === "floating") closeCompletely();
      photoItems = items || [];
      if (!photoItems.length) return;
      photoIdx = clamp(startIndex || 0, 0, photoItems.length - 1);
      mode = "photo";
      photoRot = 0;
      closePopovers();
      overlay.classList.remove("floating-mode");
      // v1.2.1.2: this function has no `opts`; referencing it threw ReferenceError,
      // so clicking an extracted frame never opened the photo viewer.
      overlay.classList.remove("studio-preview-mode");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      photoStage.hidden = false;
      videoStage.hidden = true;
      if (overlay.hidden) registerPhotoViewerNav();
      overlay.hidden = false;
      renderPhoto();
    }

    // v1.4.0: generation counter to cancel stale preloads on fast navigation + filmstrip scrub preview cache
    var qlOpenGen = 0;
    var qlFilmstripDims = {};
    function ensureQlFilmstripDims(mediaId) {
      var key = String(mediaId || "");
      if (!key) return null;
      if (qlFilmstripDims[key]) return qlFilmstripDims[key];
      var url = "/api/media/" + encodeURIComponent(key) + "/filmstrip";
      var rec = { url: url, frames: 12, loaded: false };
      qlFilmstripDims[key] = rec;
      var img = new Image();
      img.decoding = "async";
      img.onload = function () {
        rec.loaded = true;
        rec.tileHeight = img.naturalHeight || 90;
        if (img.naturalWidth >= 160) {
          rec.frames = Math.max(1, Math.round(img.naturalWidth / 160));
        }
        if (qlFilmstripDims[key] === rec && currentMedia && String(currentMedia.id) === key &&
            overlay.classList.contains("editing-mode") && !edFilmstripRaf) {
          edFilmstripRaf = requestAnimationFrame(refreshEdZoomedFilmstrip);
        }
      };
      img.src = url;
      return rec;
    }
    function isQlVideoBuffered(sec) {
      if (!videoEl || !videoEl.buffered || videoEl.readyState < 2) return false;
      for (var i = 0; i < videoEl.buffered.length; i++) {
        if (sec >= videoEl.buffered.start(i) - 0.05 && sec <= videoEl.buffered.end(i) + 0.05) return true;
      }
      return false;
    }
    function displayedVideoRect() {
      var host = videoEl.parentElement;
      var hostW = host.clientWidth;
      var hostH = host.clientHeight;
      var vw = videoEl.videoWidth;
      var vh = videoEl.videoHeight;
      if (!(hostW > 0 && hostH > 0 && vw > 0 && vh > 0)) return null;
      var fit = window.FrameTimeline && window.FrameTimeline.containBox;
      if (!fit) return null;
      return fit(hostW, hostH, vw, vh);
    }

    function showQlScrubPreview(sec, dur) {
      if (!currentMedia || !videoEl || !videoEl.parentElement) return;
      var rec = ensureQlFilmstripDims(currentMedia.id);
      if (!rec || !rec.loaded) return;
      var box = displayedVideoRect();
      if (!box) return;
      var frames = Math.max(1, rec.frames || 12);
      var tileWidth = 160;
      var tileHeight = rec.tileHeight || 90;
      var aspectDifference = Math.abs((videoEl.videoWidth / videoEl.videoHeight) / (tileWidth / tileHeight) - 1);
      if (aspectDifference > 0.03) {
        hideQlScrubPreview();
        return;
      }
      var host = videoEl.parentElement;
      var el = host.querySelector(".ql-scrub-preview");
      if (!el) {
        el = document.createElement("div");
        el.className = "ql-scrub-preview";
        var tile = document.createElement("div");
        tile.className = "ql-scrub-preview-tile";
        el.appendChild(tile);
        host.appendChild(el);
      }
      var tileEl = el.querySelector(".ql-scrub-preview-tile");
      if (!tileEl) {
        tileEl = document.createElement("div");
        tileEl.className = "ql-scrub-preview-tile";
        el.appendChild(tileEl);
      }
      window.FrameTimeline.applyBox(el, box);
      var inner = window.FrameTimeline.containBox(box.width, box.height, tileWidth, tileHeight);
      window.FrameTimeline.applyBox(tileEl, inner);
      var safeDur = Math.max(0.1, Number(dur) || Number(currentMedia.duration_sec) || 1);
      var frac = Math.max(0, Math.min(0.9999, (Number(sec) || 0) / safeDur));
      var idx = Math.min(frames - 1, Math.floor(frac * frames));
      var posPct = frames > 1 ? ((idx / (frames - 1)) * 100) : 0;
      tileEl.style.backgroundImage = 'url("' + rec.url + '")';
      tileEl.style.backgroundSize = (frames * 100) + "% 100%";
      tileEl.style.backgroundPosition = posPct.toFixed(2) + "% 50%";
      el.hidden = false;
    }

    function hideQlScrubPreview() {
      if (!videoEl || !videoEl.parentElement) return;
      var el = videoEl.parentElement.querySelector(".ql-scrub-preview");
      if (el) el.hidden = true;
    }

    // v1.9.0: configurable QuickView preload mode ('adjacent' default = ±1 only; 'none'; 'window' = ±1, ±2)
    var VALID_PRELOAD_MODES = { none: true, adjacent: true, window: true };
    var preloadMode = (hooks && VALID_PRELOAD_MODES[hooks.preload]) ? hooks.preload : "adjacent";
    function preloadOffsetsForMode() {
      if (preloadMode === "none") return [];
      if (preloadMode === "window") return [1, -1, 2, -2];
      return [1, -1];
    }
    var preloadCache = new Map();
    var MAX_PRELOAD_CACHE = 12;
    function preloadImageUrl(url) {
      if (!url || preloadCache.has(url)) return;
      var img = new Image();
      img.decoding = "async";
      img.src = url;
      preloadCache.set(url, img);
      if (preloadCache.size > MAX_PRELOAD_CACHE) {
        var oldestKey = preloadCache.keys().next().value;
        if (oldestKey) preloadCache.delete(oldestKey);
      }
    }
    function preloadAdjacentPhotos() {
      var offsets = preloadOffsetsForMode();
      if (!offsets.length || !photoItems || photoItems.length <= 1) return;
      for (var i = 0; i < offsets.length; i++) {
        var idx = (photoIdx + offsets[i] + photoItems.length) % photoItems.length;
        if (idx === photoIdx) continue;
        var adj = photoItems[idx];
        var u = adj && (adj.url || adj.image_url);
        if (u) preloadImageUrl(u);
      }
    }
    function preloadAdjacentGridMedia(media) {
      var offsets = preloadOffsetsForMode();
      if (!offsets.length || !media || !hooks || typeof hooks.getNavItems !== "function") return;
      var list = hooks.getNavItems() || [];
      if (list.length <= 1) return;
      var idx = list.findIndex(function (m) { return m && m.id === media.id; });
      if (idx < 0) return;
      for (var i = 0; i < offsets.length; i++) {
        var ni = (idx + offsets[i] + list.length) % list.length;
        if (ni === idx) continue;
        var adj = list[ni];
        if (!adj) continue;
        var isP = adj.media_kind === "photo" || String(adj.mime_type || "").indexOf("image/") === 0;
        var rev = adj.thumb_rev ? ("?v=" + encodeURIComponent(adj.thumb_rev)) : "";
        if (isP && adj.stream_url) preloadImageUrl(adj.stream_url + rev);
        else if (adj.thumb_url) preloadImageUrl(adj.thumb_url + rev);
      }
    }

    function renderPhoto() {
      var item = photoItems[photoIdx];
      if (!item) return;
      if (item.isVaultPhoto && item.media) {
        currentPhotoMedia = item.media;
        currentMedia = item.media;
      }
      photoRot = 0;
      resetZoom();
      photoImg.src = item.url || item.image_url;
      photoTitle.textContent = item.title || item.media_title || "추출한 프레임";
      if (item.isVaultPhoto && item.media) {
        photoMeta.textContent = (item.media.width && item.media.height) ? (item.media.width + "×" + item.media.height) : "사진";
      } else {
        photoMeta.textContent = item.at_sec !== undefined ? ("@ " + fmtSec(item.at_sec)) : "";
      }
      photoCounter.textContent = (photoIdx + 1) + " / " + photoItems.length;
      if (photoDownload) {
        var photoUrl = item.url || item.image_url || "";
        photoDownload.href = item.download_url || (photoUrl + (photoUrl.indexOf("?") >= 0 ? "&" : "?") + "download=1");
      }
      photoPrev.disabled = photoItems.length <= 1;
      photoNext.disabled = photoItems.length <= 1;
      if (qlPhotoEditBtn) qlPhotoEditBtn.hidden = !currentPhotoMedia;
      preloadAdjacentPhotos();
    }

    function setPhotoUiMode(isEditing) {
      syncShortsNav();
      photoStage.querySelectorAll(".photo-view-only").forEach(function (el) { el.hidden = isEditing; });
      photoStage.querySelectorAll(".photo-edit-only").forEach(function (el) { el.hidden = !isEditing; });
      if (!isEditing && qlPhotoEditBtn) qlPhotoEditBtn.hidden = !currentPhotoMedia;
      if (photoCropOverlay) photoCropOverlay.hidden = !(isEditing && photoCropActive);
      if (photoCropAspectBar) photoCropAspectBar.hidden = !(isEditing && photoCropActive);
      applyPhotoEditTransform();
      syncPhotoEditUi();
    }

    function buildPhotoEditTransform() {
      var parts = [];
      var t = photoEditState.tilt || {};
      var hasTilt = Math.abs(Number(t.straighten) || 0) > 0.01 || Math.abs(Number(t.horizontal) || 0) > 0.01 || Math.abs(Number(t.vertical) || 0) > 0.01;
      // CSS applies transform functions right-to-left, so the list is written in
      // reverse of the server order (app/photo_edit.py: rotate -> flip -> tilt).
      // Written order: perspective, tilt, flip(scale), rotate.
      if (hasTilt) {
        // B2: same focal length as app/photo_transforms.py (1.65 * max edge), in
        // the displayed image's own layout pixels (pre-transform box).
        var lw = photoImg.offsetWidth || photoImg.clientWidth || 1;
        var lh = photoImg.offsetHeight || photoImg.clientHeight || 1;
        parts.push("perspective(" + (1.65 * Math.max(lw, lh)).toFixed(2) + "px)");
        if (Math.abs(Number(t.vertical) || 0) > 0.01) parts.push("rotateX(" + Number(t.vertical).toFixed(2) + "deg)");
        if (Math.abs(Number(t.horizontal) || 0) > 0.01) parts.push("rotateY(" + Number(t.horizontal).toFixed(2) + "deg)");
        if (Math.abs(Number(t.straighten) || 0) > 0.01) parts.push("rotateZ(" + Number(t.straighten).toFixed(2) + "deg)");
      }
      if (photoEditState.flipH || photoEditState.flipV) {
        parts.push("scale(" + (photoEditState.flipH ? -1 : 1) + ", " + (photoEditState.flipV ? -1 : 1) + ")");
      }
      if (photoEditState.rotate % 360) parts.push("rotate(" + (photoEditState.rotate % 360) + "deg)");
      if (photoViewport && photoImg) {
        var pvp = photoViewport.getBoundingClientRect();
        var pfit = rotationFitScale(
          photoEditState.rotate,
          photoImg.naturalWidth || photoImg.offsetWidth,
          photoImg.naturalHeight || photoImg.offsetHeight,
          pvp.width,
          pvp.height
        );
        // Photo edit lays the <img> out at its contained size, so compare against that box.
        var layoutW = photoImg.offsetWidth || 0;
        var layoutH = photoImg.offsetHeight || 0;
        var rotp = ((photoEditState.rotate % 360) + 360) % 360;
        if ((rotp === 90 || rotp === 270) && layoutW && layoutH) {
          pfit = Math.min(1, pvp.width / layoutH, pvp.height / layoutW);
        }
        if (pfit < 0.999) parts.push("scale(" + pfit.toFixed(4) + ")");
      }
      return parts.join(" ");
    }

    var photoComparingOriginal = false;

    function createEmptyPhotoEditState() {
      return {
        rotate: 0,
        flipH: false,
        flipV: false,
        crop: null,
        cropAspect: "free",
        tilt: { straighten: 0, horizontal: 0, vertical: 0 },
        blur: { strokes: [], rects: [] },
        color: { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" },
        saveMode: "copy",
      };
    }

    function resetPhotoEditState() {
      photoEditState = createEmptyPhotoEditState();
      photoUndoStack = [];
      photoRedoStack = [];
      photoCropActive = false;
      photoComparingOriginal = false;
      if (photoImg) photoImg.classList.remove("comparing-original");
    }

    function isPhotoEditDirty() {
      var st = photoEditState || {};
      if (st.rotate % 360 !== 0 || st.flipH || st.flipV || st.crop) return true;
      var t = st.tilt || {};
      if (Math.abs(t.straighten || 0) > 0.01 || Math.abs(t.horizontal || 0) > 0.01 || Math.abs(t.vertical || 0) > 0.01) return true;
      var b = st.blur || {};
      if ((b.strokes && b.strokes.length) || (b.rects && b.rects.length)) return true;
      var c = st.color || {};
      if (Math.abs(c.brightness || 0) > 0.01 || Math.abs(c.contrast || 0) > 0.01 || Math.abs((c.saturation === undefined ? 1 : c.saturation) - 1) > 0.01 || Math.abs(c.temperature || 0) > 0.01) return true;
      return false;
    }

    function isVideoEditDirty() {
      var st = editState || {};
      var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0;
      if ((st.rotate || 0) % 360 !== 0 || st.flipH || st.flipV || st.mute || st.crop) return true;
      if (Array.isArray(st.segments) && st.segments.length > 0) return true;
      if ((st.trimStart || 0) > 0.05) return true;
      if (dur > 0 && st.trimEnd && Math.abs(dur - st.trimEnd) > 0.15) return true;
      var c = st.color || {};
      if (Math.abs(c.brightness || 0) > 0.01 || Math.abs(c.contrast || 0) > 0.01 || Math.abs((c.saturation === undefined ? 1 : c.saturation) - 1) > 0.01 || Math.abs(c.temperature || 0) > 0.01) return true;
      return false;
    }

    function applyPhotoEditTransform() {
      if (photoComparingOriginal) {
        applyZoomTransform(photoImg, "");
        if (photoImg) photoImg.style.filter = "";
        return;
      }
      var tf = mode === "photo-edit" ? buildPhotoEditTransform() : (photoRot ? "rotate(" + photoRot + "deg)" : "");
      if (mode === "photo-edit" && (photoEditState.rotate % 180) !== 0 && photoImg && photoImg.naturalWidth && photoImg.naturalHeight) {
        var vp = photoImg.parentElement;
        if (vp) {
          var vw = vp.clientWidth || 1;
          var vh = vp.clientHeight || 1;
          var iw = photoImg.clientWidth || photoImg.naturalWidth;
          var ih = photoImg.clientHeight || photoImg.naturalHeight;
          if (iw > 0 && ih > 0) {
            var fitScale = Math.min(1, vw / ih, vh / iw);
            if (fitScale < 0.995) tf = (tf ? tf + " " : "") + "scale(" + fitScale.toFixed(4) + ")";
          }
        }
      }
      applyZoomTransform(photoImg, tf);
    }

    // Photo crop bounds & drag live in lazy editor-photo.js
    function applyCropDom(overlayEl, boxEl, crop, b, lastKeyRef) {
      if (!overlayEl || !boxEl || !crop || !b) return lastKeyRef;
      var x = Math.round(b.offsetX + crop.x * b.width);
      var y = Math.round(b.offsetY + crop.y * b.height);
      var w = Math.max(24, Math.round(crop.w * b.width));
      var h = Math.max(24, Math.round(crop.h * b.height));
      var vpW = Math.round(b.vpW || overlayEl.clientWidth || 1);
      var vpH = Math.round(b.vpH || overlayEl.clientHeight || 1);
      var key = x + "," + y + "," + w + "," + h + "," + vpW + "," + vpH;
      if (key === lastKeyRef) return lastKeyRef;

      boxEl.style.transform = "translate3d(" + x + "px," + y + "px,0)";
      boxEl.style.width = w + "px";
      boxEl.style.height = h + "px";

      var mt = overlayEl.querySelector(".crop-mask-t");
      var mb = overlayEl.querySelector(".crop-mask-b");
      var ml = overlayEl.querySelector(".crop-mask-l");
      var mr = overlayEl.querySelector(".crop-mask-r");
      if (mt) { mt.style.height = Math.max(0, y) + "px"; }
      if (mb) { mb.style.top = (y + h) + "px"; mb.style.height = Math.max(0, vpH - y - h) + "px"; }
      if (ml) { ml.style.top = y + "px"; ml.style.height = h + "px"; ml.style.width = Math.max(0, x) + "px"; }
      if (mr) { mr.style.top = y + "px"; mr.style.height = h + "px"; mr.style.left = (x + w) + "px"; mr.style.width = Math.max(0, vpW - x - w) + "px"; }
      return key;
    }

    function schedulePhotoCropRender(cachedBounds) {
      if (photoEditorApi && typeof photoEditorApi.scheduleCropRender === "function") {
        photoEditorApi.scheduleCropRender(cachedBounds);
      }
    }

    function syncPhotoEditUi() {
      if (photoEditorApi && typeof photoEditorApi.syncUi === "function") {
        photoEditorApi.syncUi();
      }
    }

    function openVaultPhoto(media, opts) {
      if (inlineEdit) closeCompletely();
      opts = opts || {};
      if (mode === "floating") closeCompletely();
      currentPhotoMedia = media;
      currentMedia = media;
      var navList = (hooks && typeof hooks.getNavItems === "function") ? (hooks.getNavItems() || []) : [];
      var vaultPhotos = navList.filter(function (m) {
        return m && (m.media_kind === "photo" || String(m.mime_type || "").indexOf("image/") === 0);
      });
      if (!vaultPhotos.some(function (m) { return m.id === media.id; })) {
        vaultPhotos = [media];
      }
      photoItems = vaultPhotos.map(function (m) {
        var r = m.thumb_rev ? ("?v=" + encodeURIComponent(m.thumb_rev)) : "";
        return {
          url: m.stream_url + r,
          download_url: m.download_url || ("/api/media/" + encodeURIComponent(m.id) + "/download"),
          title: m.title || "사진",
          id: m.id,
          media: m,
          isVaultPhoto: true,
        };
      });
      photoIdx = Math.max(0, photoItems.findIndex(function (p) { return p.id === media.id; }));
      photoRot = 0;
      photoUndoStack = [];
      photoRedoStack = [];
      photoEditState = opts.editState
        ? Object.assign({ rotate: 0, flipH: false, flipV: false, crop: null, cropAspect: "free", tilt: { straighten: 0, horizontal: 0, vertical: 0 }, blur: { strokes: [], rects: [] }, saveMode: "copy" }, JSON.parse(JSON.stringify(opts.editState)))
        : { rotate: 0, flipH: false, flipV: false, crop: null, cropAspect: "free", tilt: { straighten: 0, horizontal: 0, vertical: 0 }, blur: { strokes: [], rects: [] }, saveMode: "copy" };
      photoCropActive = !!(opts.enterEdit && photoEditState.crop);

      closePopovers();
      overlay.classList.remove("floating-mode");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      videoStage.hidden = true;
      photoStage.hidden = false;
      if (overlay.hidden) registerPhotoViewerNav();
      overlay.hidden = false;

      mode = opts.enterEdit ? "photo-edit" : "photo";
      renderPhoto();
      if (photoMeta) photoMeta.textContent = (media.width && media.height) ? (media.width + "×" + media.height) : "사진";
      if (photoDownload) photoDownload.href = media.download_url || ("/api/media/" + encodeURIComponent(media.id) + "/download");
      if (opts.enterEdit) {
        var photoEditorSession = captureQlSession();
        ensureEditor("photo").then(function () {
          if (photoEditorSession()) setPhotoUiMode(true);
        }).catch(function () {
          if (photoEditorSession()) setPhotoUiMode(true);
        });
      } else {
        setPhotoUiMode(false);
      }
      syncShortsNav();
      playShortsAnim();
      photoImg.onload = function () {
        if (mode === "photo-edit") {
          if (photoCropActive) schedulePhotoCropRender();
          syncPhotoEditUi();
        }
      };
    }

    function openVideo(media, opts) {
      opts = opts || {};
      if (inlineEdit) closeCompletely();
      var editSession = opts.inlineHost ? mountInlineEdit(opts.inlineHost) : null;
      if (mode === "floating" && currentMedia && currentMedia.id !== media.id) {
        detachVideo();
      }
      currentMedia = media;
      useProxy = Boolean(media.has_proxy);
      speedIdx = 2;
      zoom = { scale: 1, tx: 0, ty: 0, dragging: false, startX: 0, startY: 0 };
      closePopovers();
      overlay.classList.remove("floating-mode");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      photoStage.hidden = true;
      videoStage.hidden = false;
      overlay.hidden = false;

      var isAudio = media.media_kind === "audio" || String(media.mime_type || "").indexOf("audio/") === 0;
      overlay.classList.toggle("audio-mode", isAudio);
      if (similarBtn) similarBtn.hidden = isAudio;
      if (framesBtn) framesBtn.hidden = isAudio;
      if (qualityBtn) qualityBtn.hidden = isAudio;
      if (vZoomOut) vZoomOut.hidden = isAudio;
      if (vZoomReset) vZoomReset.hidden = isAudio;
      if (vZoomIn) vZoomIn.hidden = isAudio;
      syncFavButtons(media);
      if (!inlineEdit && window.UIKit && window.UIKit.nav) window.UIKit.nav.pushState("quicklook-video");
      if (window.UIKit && window.UIKit.layers) {
        window.UIKit.layers.push({
          id: "quicklook",
          kind: "viewer",
          isOpen: function () { return !overlay.hidden && mode !== "floating"; },
          onClose: function () {
            if (mode === "photo-edit" && photoEditorApi && typeof photoEditorApi.closeOpenPanels === "function" && photoEditorApi.closeOpenPanels()) {
              return false;
            }
            if (mode === "editor" || mode === "photo-edit") return requestExitCurrentEdit();
            closeCompletely();
            return true;
          },
        });
      }
      if (enterEditBtn) { var tip = isAudio ? "오디오 편집" : "영상 편집"; enterEditBtn.setAttribute("data-tip", tip); enterEditBtn.setAttribute("aria-label", tip); }
      // v1.4.0: cancel stale background fetches immediately so current video owns 100% of bandwidth.
      if (window.VP_MEDIA_CACHE && typeof window.VP_MEDIA_CACHE.cancelExcept === "function") {
        window.VP_MEDIA_CACHE.cancelExcept(media.id);
      }
      if (isAudio && hooks && hooks.onAudioOpen) {
        hooks.onAudioOpen(videoEl);
      }
      if (qlAudioCover) {
        qlAudioCover.hidden = !isAudio;
        if (isAudio) {
          if (qlAudioTitle) qlAudioTitle.textContent = media.title || "";
          if (qlAudioCodec) qlAudioCodec.textContent = [String(media.codec || "MP3").toUpperCase(), fmtSec(media.duration_sec)].filter(Boolean).join(" · ");
          if (qlAudioArt) {
            qlAudioArt.textContent = "";
            if (media.thumb_url) {
              var aImg = document.createElement("img");
              aImg.src = media.thumb_url + (media.thumb_rev ? ("?v=" + encodeURIComponent(media.thumb_rev)) : "");
              aImg.alt = "";
              qlAudioArt.appendChild(aImg);
            } else {
              qlAudioArt.innerHTML = '<svg><use href="#i-music"/></svg>';
            }
          }
        }
      }
      videoTitle.textContent = media.title || "";
      var resLabel = isAudio
        ? String(media.codec || "MP3").toUpperCase()
        : (media.height >= 2160 ? "4K" : (media.height >= 1080 ? "1080p" : (media.height ? media.height + "p" : "")));
      videoMeta.textContent = [resLabel, fmtSec(media.duration_sec)].filter(Boolean).join(" · ");
      if (videoDownload) videoDownload.href = media.download_url || ("/api/media/" + encodeURIComponent(media.id) + "/download");
      updateQualityBtn();

      // v1.4.0 workflow-vibe: show already-cached grid thumbnail as instant poster (zero black flash on external networks).
      if (!isAudio && media.thumb_url) {
        var posterRev = media.thumb_rev ? ("?v=" + encodeURIComponent(media.thumb_rev)) : "";
        videoEl.poster = media.thumb_url + posterRev;
      } else {
        videoEl.removeAttribute("poster");
      }

      var srcUrl = (useProxy && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.canonicalProxyUrl ? window.VP_MEDIA_CACHE.canonicalProxyUrl(media.stream_url, media.thumb_rev) : (media.stream_url + (useProxy ? "?quality=proxy" : "?quality=original") + (media.thumb_rev ? ((useProxy ? "&" : "&") + "v=" + encodeURIComponent(media.thumb_rev)) : "")));
      var cachedUrl = (!isAudio && window.VP_MEDIA_CACHE && typeof window.VP_MEDIA_CACHE.getUrl === "function")
        ? window.VP_MEDIA_CACHE.getUrl(media.id, srcUrl)
        : null;
      var playSrc = cachedUrl || srcUrl;
      if (videoEl.getAttribute("src") !== playSrc) {
        videoEl.src = playSrc;
      }
      // v1.4.0: current-media-first preload — let current video secure bandwidth before warming cache, filmstrip & next video.
      var myOpenGen = ++qlOpenGen;
      var adjPreloaded = false;
      function warmNextVideoProxy() {
        if (preloadMode === "none") return;
        if (myOpenGen !== qlOpenGen || !window.VP_MEDIA_CACHE || !hooks || typeof hooks.getNavItems !== "function") return;
        var list = hooks.getNavItems() || [];
        var idx = list.findIndex(function (it) { return it && it.id === media.id; });
        if (idx < 0) return;
        var adjIndices = [idx + 1, idx - 1];
        for (var ai = 0; ai < adjIndices.length; ai++) {
          var targetIdx = adjIndices[ai];
          if (targetIdx < 0 || targetIdx >= list.length) continue;
          var nxt = list[targetIdx];
          if (!nxt || !nxt.stream_url) continue;
          var nxtIsVideo = nxt.media_kind === "video" || String(nxt.mime_type || "").indexOf("video/") === 0;
          if (!nxtIsVideo) continue;
          var nxtUrl = (window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.canonicalProxyUrl ? window.VP_MEDIA_CACHE.canonicalProxyUrl(nxt.stream_url, nxt.thumb_rev) : (nxt.stream_url + "?quality=proxy"));
          window.VP_MEDIA_CACHE.warm(nxt.id, nxtUrl);
        }
      }
      function schedulePostReadyPreload() {
        if (adjPreloaded || myOpenGen !== qlOpenGen) return;
        adjPreloaded = true;
        if (!isAudio) {
          ensureQlFilmstripDims(media.id);
        }
        if (!isAudio && !cachedUrl && window.VP_MEDIA_CACHE && typeof window.VP_MEDIA_CACHE.warm === "function") {
          window.VP_MEDIA_CACHE.warm(media.id, srcUrl).then(warmNextVideoProxy);
        } else if (!isAudio) {
          warmNextVideoProxy();
        }
        preloadAdjacentGridMedia(media);
      }
      if (cachedUrl || videoEl.readyState >= 2) {
        schedulePostReadyPreload();
      } else {
        var cancelPreload = [];
        function onPreloadReady() {
          cancelPreload.forEach(function (cancel) { cancel(); });
          schedulePostReadyPreload();
        }
        cancelPreload.push(listenOnceForSession(videoEl, "loadeddata", onPreloadReady));
        cancelPreload.push(listenOnceForSession(videoEl, "canplay", onPreloadReady));
        setTimeout(function () {
          cancelPreload.forEach(function (cancel) { cancel(); });
          schedulePostReadyPreload();
        }, 1500);
      }
      videoEl.playbackRate = 1.0;
      if (speedBtn) speedBtn.textContent = "1.0x";

      if (opts.enterEdit) {
        mode = "editor";
        editState = opts.editState ? Object.assign(defaultEditState(media.duration_sec), opts.editState) : defaultEditState(media.duration_sec);
        editUndoStack = [];
        cropActive = Boolean(editState.crop);
        var editorSession = captureQlSession();
        exitFullscreenSafe().then(function () {
          return ensureEditor(isAudio ? "audio" : "video");
        }).then(function () {
          // Keep both guards: the account session (v1.6.3.1) and the inline Shorts edit session.
          if (!editorSession()) return;
          if (editSession && inlineEdit !== editSession) return;
          setVideoUiMode(true);
          applyVideoEditTransform();
        }).catch(function () {
          if (!editorSession()) return;
          if (editSession && inlineEdit !== editSession) return;
          setVideoUiMode(true);
        });
        if (editSession) {
          videoEl.pause();
          if (videoEl.getAttribute("src") && videoEl.readyState >= 1) {
            videoEl.currentTime = opts.currentTime || 0;
          }
        }
        if (opts.currentTime) {
          listenOnceForSession(videoEl, "loadedmetadata", function () {
            if (myOpenGen !== qlOpenGen) return;
            try { videoEl.currentTime = opts.currentTime; } catch (_e) {}
          });
        }
      } else {
        mode = "video";
        setVideoUiMode(false);
        videoEl.play().catch(function () {});
      }
      applyVideoEditTransform();
      setIdleAutoFade();
      syncShortsNav();
      playShortsAnim();
    }

    function updateQualityBtn() {
      if (!qualityBtn || !currentMedia) return;
      qualityBtn.textContent = useProxy ? "720p" : "원본";
      qualityBtn.disabled = !currentMedia.has_proxy;
      // Disabled state stays readable (P1-9); styles.css handles #qlQualityBtn:disabled.
      qualityBtn.style.opacity = "";
    }

    function closeCompletely() {
      closePopovers();
      clearTimeout(idleTimer);
      detachVideo();
      if (window.UIKit && window.UIKit.layers) {
        window.UIKit.layers.pop("quicklook-editor");
        window.UIKit.layers.pop("quicklook");
      }
      resetPhotoEditState();
      overlay.hidden = true;
      overlay.classList.remove("floating-mode");
      sheet.classList.remove("minimizing");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      photoStage.hidden = true;
      videoStage.hidden = true;
      mode = null;
      currentMedia = null;
      syncShortsNav();
      currentPhotoMedia = null;
      cropActive = false;
      photoCropActive = false;
      floatingEditing = false;
      resetTrimPreview();
      overlay.classList.remove("editing-mode", "uk-quick-video-edit");
      overlay.classList.remove("audio-mode");
      placeEditorControls(false);
      if (edFilmstripRaf) {
        cancelAnimationFrame(edFilmstripRaf);
        edFilmstripRaf = 0;
      }
      if (window.FrameTimeline) window.FrameTimeline.clearClipFrames(edTrimFilmstrip);
      unmountInlineEdit();
      if (qlAudioCover) qlAudioCover.hidden = true;
      if (hooks && hooks.getEqualizer) {
        var eqStop = hooks.getEqualizer();
        if (eqStop && eqStop.activeEl === videoEl) eqStop.stop(true);
      }
    }

    // ===== UNIFIED FLOATING / RESIZABLE ASPECT-LOCKED MINI-PLAYER =====
    function enterFloatingMode(opts) {
      opts = opts || {};
      if ((mode !== "video" && mode !== "editor") || !currentMedia) return;
      var wasEditing = opts.editing !== undefined ? !!opts.editing : (mode === "editor");
      closePopovers();
      clearTimeout(idleTimer);
      resetZoom();
      mode = "floating";
      syncShortsNav();
      floatingEditing = wasEditing;

      var vw = videoEl.videoWidth || currentMedia.width || 16;
      var vh = videoEl.videoHeight || currentMedia.height || 9;
      var ratio = Math.max(0.4, Math.min(2.5, vw / Math.max(1, vh)));
      var maxFloatH = Math.min(440, Math.max(260, window.innerHeight - 140));
      var defW = wasEditing ? Math.max(440, ratio < 1 ? 440 : 460) : (ratio < 1 ? 260 : 420);
      var defH = Math.min(maxFloatH, Math.max(wasEditing ? 270 : 210, Math.round(defW / ratio)));
      if (opts.rect && isFinite(opts.rect.width) && isFinite(opts.rect.height)) {
        var rw = clamp(opts.rect.width, 260, Math.max(280, window.innerWidth - 16));
        var rh = clamp(opts.rect.height, 180, Math.max(200, window.innerHeight - 16));
        floatRect = {
          left: clamp(opts.rect.left, 8, Math.max(8, window.innerWidth - rw - 8)),
          top: clamp(opts.rect.top, 8, Math.max(8, window.innerHeight - rh - 8)),
          width: rw,
          height: rh,
          ratio: ratio,
        };
      } else {
        floatRect = {
          left: Math.max(24, window.innerWidth - defW - 28),
          top: Math.max(72, window.innerHeight - defH - 36),
          width: defW,
          height: defH,
          ratio: ratio,
        };
      }
      overlay.classList.add("floating-mode");
      floatChrome.hidden = false;
      if (floatTitle) floatTitle.textContent = (currentMedia.title || "") + (floatingEditing ? " · 편집 중" : "");
      setVideoUiMode(floatingEditing);
      applyVideoEditTransform();
      applyFloatRect();
      syncPlayIcons();
    }

    // Edit dock needs ~380px; widen a narrow (e.g. portrait) mini-player to 450px.
    // Height follows the aspect ratio unless that would exceed the viewport, in which
    // case the height stops at the viewport and the picture letterboxes.
    function widenFloatForEdit() {
      var maxW = Math.max(160, window.innerWidth - 16);
      var maxH = Math.max(160, window.innerHeight - 16);
      var nextW = Math.min(Math.max(floatRect.width, 450), maxW);
      var nextH = nextW / floatRect.ratio;
      if (nextH > maxH) nextH = Math.min(maxH, Math.max(floatRect.height, 180));
      floatRect.width = nextW;
      floatRect.height = nextH;
      applyFloatRect();
    }

    function applyFloatRect() {
      floatRect.left = clamp(floatRect.left, 8, Math.max(8, window.innerWidth - floatRect.width - 8));
      floatRect.top = clamp(floatRect.top, 8, Math.max(8, window.innerHeight - floatRect.height - 8));
      sheet.style.left = Math.round(floatRect.left) + "px";
      sheet.style.top = Math.round(floatRect.top) + "px";
      sheet.style.width = Math.round(floatRect.width) + "px";
      sheet.style.height = Math.round(floatRect.height) + "px";
    }

    function exitFloatingToQuickLook() {
      if (mode !== "floating" || !currentMedia) return;
      var wasEditing = floatingEditing;
      floatingEditing = false;
      mode = wasEditing ? "editor" : "video";
      overlay.classList.remove("floating-mode");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      setVideoUiMode(wasEditing);
      applyVideoEditTransform();
      if (!wasEditing) setIdleAutoFade();
      syncShortsNav();
    }

    (function bindFloatingDragResize() {
      var dragState = null;
      sheet.addEventListener("pointerdown", function (e) {
        if (mode !== "floating") return;
        if (e.target.closest && e.target.closest("button, input, .ql-bottom-center, .ed-crop-box")) return;
        var resHandle = e.target.closest ? e.target.closest(".float-resize") : null;
        if (resHandle) {
          e.preventDefault();
          dragState = {
            kind: "resize",
            dir: resHandle.getAttribute("data-resize"),
            startX: e.clientX,
            startY: e.clientY,
            orig: Object.assign({}, floatRect),
          };
        } else {
          e.preventDefault();
          dragState = {
            kind: "move",
            startX: e.clientX - floatRect.left,
            startY: e.clientY - floatRect.top,
          };
        }
        sheet.classList.add("float-dragging");
        sheet.setPointerCapture(e.pointerId);
      });

      sheet.addEventListener("pointermove", function (e) {
        if (!dragState) return;
        if (dragState.kind === "move") {
          floatRect.left = e.clientX - dragState.startX;
          floatRect.top = e.clientY - dragState.startY;
          applyFloatRect();
        } else {
          var dx = e.clientX - dragState.startX;
          var o = dragState.orig;
          var dir = dragState.dir;
          var deltaW = dir.indexOf("w") !== -1 ? -dx : dx;
          // Horizontal size is limited only by the viewport (8px margin), never by a
          // fixed cap. The anchored edge stays put, so the far edge cannot leave the screen.
          var availW = dir.indexOf("w") !== -1
            ? (o.left + o.width - 8)
            : (window.innerWidth - 8 - o.left);
          var availH = dir.indexOf("n") !== -1
            ? (o.top + o.height - 8)
            : (window.innerHeight - 8 - o.top);
          var maxW = Math.max(160, Math.min(window.innerWidth - 16, availW));
          var maxH = Math.max(120, Math.min(window.innerHeight - 16, availH));
          var minW = o.ratio < 1 ? 160 : 240;
          var nextW = clamp(o.width + deltaW, minW, maxW);
          var nextH = nextW / o.ratio;
          // Aspect is preferred, but when the height would pass the viewport the width
          // keeps growing and the picture letterboxes (object-fit: contain).
          if (nextH > maxH) nextH = maxH;
          floatRect.width = nextW;
          floatRect.height = nextH;
          if (dir.indexOf("w") !== -1) floatRect.left = o.left + (o.width - nextW);
          if (dir.indexOf("n") !== -1) floatRect.top = o.top + (o.height - nextH);
          applyFloatRect();
        }
      });

      function endDrag() {
        dragState = null;
        sheet.classList.remove("float-dragging");
      }
      sheet.addEventListener("pointerup", endDrag);
      sheet.addEventListener("pointercancel", endDrag);
      sheet.addEventListener("dblclick", function () {
        if (mode === "floating") exitFloatingToQuickLook();
      });
    })();

    // ===== MULTITASKING EDIT MINIMIZE DOCK (ONLY in Editor mode! Cap 5, 3 visible + "+N개 더", 6th -> 작업->임시저장) =====
    function notifyMinimizedChanged() {
      if (typeof hooks.onMinimizedChanged === "function") {
        hooks.onMinimizedChanged(minimizedEdits.slice());
      }
    }

    function minimizeCurrentEdit() {
      var isPhotoEd = mode === "photo-edit" && currentPhotoMedia;
      var isVidEd = (mode === "editor" || mode === "floating") && currentMedia;
      if (!isPhotoEd && !isVidEd) return;

      var m = isPhotoEd ? currentPhotoMedia : currentMedia;
      var restoreMode = (mode === "floating") ? "mini" : "full";
      var miniRect = (mode === "floating")
        ? { left: floatRect.left, top: floatRect.top, width: floatRect.width, height: floatRect.height }
        : null;
      var dur = isPhotoEd ? 0 : (videoEl.duration || m.duration_sec || 0);
      var edCopy = JSON.parse(JSON.stringify(isPhotoEd ? photoEditState : editState));

      var snap = minimalSnapshot({
        mediaId: m.id,
        mediaKind: isPhotoEd ? "photo" : "video",
        title: m.title || "편집 중",
        thumbUrl: m.thumb_url + (m.thumb_rev ? ("?v=" + encodeURIComponent(m.thumb_rev)) : ""),
        width: isPhotoEd ? (photoImg.naturalWidth || m.width || 0) : (videoEl.videoWidth || m.width || 0),
        height: isPhotoEd ? (photoImg.naturalHeight || m.height || 0) : (videoEl.videoHeight || m.height || 0),
        durationSec: dur,
        restoreMode: restoreMode,
        miniRect: miniRect,
        currentTime: isPhotoEd ? 0 : (videoEl.currentTime || 0),
        editState: edCopy,
        summary: isPhotoEd ? ("사진 · " + summarizeEdit(edCopy, 0)) : summarizeEdit(edCopy, dur),
        savedAt: new Date().toISOString(),
      }, dockUserId);

      minimizedEdits = minimizedEdits.filter(function (s) { return s.mediaId !== snap.mediaId; });
      minimizedEdits.unshift(snap);

      while (minimizedEdits.length > MIN_DOCK_CAP) {
        var overflow = minimizedEdits.pop();
        if (overflow && typeof hooks.onOverflowDraft === "function") {
          hooks.onOverflowDraft(overflow);
        }
        if (typeof hooks.onToast === "function") {
          hooks.onToast("오래된 편집이 '작업 → 임시저장'으로 이동되었습니다");
        }
      }
      saveMinimizedEdits();

      sheet.classList.add("minimizing");
      setTimeout(function () {
        closeCompletely();
        renderMinDock();
      }, 180);
    }

    function removeMinimizedEdit(mediaId) {
      minimizedEdits = minimizedEdits.filter(function (s) { return s.mediaId !== mediaId; });
      saveMinimizedEdits();
      renderMinDock();
    }

    function restoreMinimizedEdit(snap) {
      removeMinimizedEdit(snap.mediaId);
      if (typeof hooks.onClearDraft === "function") hooks.onClearDraft(snap.mediaId);
      var session = captureQlSession();
      window.VP_API.getMedia(snap.mediaId).then(function (m) {
        if (!session()) return;
        if (!m || m.deleted_at) {
          if (typeof hooks.onToast === "function") hooks.onToast("삭제된 항목이어서 작업표시줄에서 정리했습니다", true);
          return;
        }
        var isPhoto = snap.mediaKind === "photo" || m.media_kind === "photo" || String(m.mime_type || "").indexOf("image/") === 0;
        if (isPhoto) {
          openVaultPhoto(m, { enterEdit: true, editState: snap.editState });
        } else {
          openVideo(m, { enterEdit: true, editState: snap.editState, currentTime: snap.currentTime || 0 });
          if (snap.restoreMode === "mini") {
            enterFloatingMode({ editing: true, rect: snap.miniRect });
          }
        }
      }).catch(function () {
        if (!session()) return;
        if (typeof hooks.onToast === "function") hooks.onToast("삭제된 항목이어서 작업표시줄에서 정리했습니다", true);
      });
    }

    function renderMinDock() {
      notifyMinimizedChanged();
    }

    // ===== IN-PLACE EDITOR LOGIC =====
    var editRedoStack = [];
    function syncVideoUndoBtns() {
      var uBtn = document.getElementById("edToolUndo");
      var rBtn = document.getElementById("edToolRedo");
      if (uBtn) uBtn.disabled = editUndoStack.length === 0;
      if (rBtn) rBtn.disabled = editRedoStack.length === 0;
    }
    function pushUndo() {
      editUndoStack.push(JSON.parse(JSON.stringify(editState)));
      if (editUndoStack.length > 30) editUndoStack.shift();
      editRedoStack = [];
      syncVideoUndoBtns();
    }
    function undoVideoEdit() {
      if (!editUndoStack.length) return;
      editRedoStack.push(JSON.parse(JSON.stringify(editState)));
      editState = editUndoStack.pop();
      applyVideoEditTransform();
      syncEditUi();
      syncVideoUndoBtns();
    }
    function redoVideoEdit() {
      if (!editRedoStack.length) return;
      editUndoStack.push(JSON.parse(JSON.stringify(editState)));
      editState = editRedoStack.pop();
      applyVideoEditTransform();
      syncEditUi();
      syncVideoUndoBtns();
    }
    var edRedoBtnEl = document.getElementById("edToolRedo");
    if (edRedoBtnEl) edRedoBtnEl.addEventListener("click", redoVideoEdit);

    function syncEditUi() {
      if (edToolTrim) {
        edToolTrim.classList.toggle("active", !cropActive);
        edToolTrim.setAttribute("aria-pressed", String(!cropActive));
      }
      var showingCrop = !!(cropActive && !isAudioMedia(currentMedia));
      editorSegments.hidden = showingCrop;
      var trimInputs = editorContext.querySelector(".uk-player-trim-inputs");
      if (trimInputs) trimInputs.hidden = showingCrop;
      if ((overlay && overlay.classList.contains("editing-mode")) && edTimelineRuler) renderEdTimelineView();
      var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0;
      if (dur > 0 && (!editState.trimEnd || editState.trimEnd > dur)) {
        editState.trimEnd = dur;
      }
      if (edRangeMeta) {
        edRangeMeta.textContent = fmtSec(editState.trimStart) + " – " + fmtSec(editState.trimEnd || dur);
      }
      if (edStateSummary) {
        edStateSummary.textContent = summarizeEdit(editState, dur);
      }
      updateTrimVisuals();
      if (edTrimLoop) edTrimLoop.sync();
      if (isAudioMedia(currentMedia)) {
        if (audioEditorApi && typeof audioEditorApi.syncUi === "function") audioEditorApi.syncUi();
      } else {
        if (videoEditorApi && typeof videoEditorApi.syncUi === "function") videoEditorApi.syncUi();
      }
    }

    function updateTrimVisuals() {
      var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 1;
      var sPct = edTimeToPct(editState.trimStart);
      var ePct = edTimeToPct(editState.trimEnd || dur);
      var pPct = edTimeToPct(videoEl.currentTime || 0);
      if (edTrimRange) {
        edTrimRange.style.left = sPct + "%";
        edTrimRange.style.width = Math.max(0, ePct - sPct) + "%";
      }
      if (edTrimStartHandle) edTrimStartHandle.style.left = sPct + "%";
      if (edTrimEndHandle) edTrimEndHandle.style.left = ePct + "%";
      if (edTrimPlayhead) edFrameTimeline.setPlayhead(pPct, { viewStart: 0, viewDuration: 100, width: 100 });
      if (overlay.classList.contains("editing-mode")) updateEdPlayheadTime();
      if (edTrimStartInput && document.activeElement !== edTrimStartInput) {
        edTrimStartInput.value = window.FrameTimeline.formatTrimTime(editState.trimStart);
      }
      if (edTrimEndInput && document.activeElement !== edTrimEndInput) {
        edTrimEndInput.value = window.FrameTimeline.formatTrimTime(editState.trimEnd || dur);
      }
      if (typeof edTrimKeyboard !== "undefined" && edTrimKeyboard) edTrimKeyboard.refresh();
    }

    function getCropRatioValue(id) {
      for (var i = 0; i < CROP_RATIOS.length; i++) {
        if (CROP_RATIOS[i].id === id) return CROP_RATIOS[i].ratio;
      }
      return null;
    }

    // Video crop math, drag & export live in lazy editor-video.js

    (function bindTrimDrag() {
      // v1.4.0: decouple 60fps trim handle UI from video seeking via RAF coalescing + filmstrip preview.
      var trimSeekRaf = 0;
      var pendingTrimSec = null;
      function flushTrimSeek() {
        trimSeekRaf = 0;
        if (pendingTrimSec === null) return;
        var target = pendingTrimSec;
        pendingTrimSec = null;
        if (!isQlVideoBuffered(target)) {
          listenOnceForSession(videoEl, "seeked", hideQlScrubPreview);
        } else {
          hideQlScrubPreview();
        }
        try { videoEl.currentTime = target; } catch (_e) {}
      }
      cancelPendingTrimSeek = function () {
        if (trimSeekRaf) cancelAnimationFrame(trimSeekRaf);
        trimSeekRaf = 0;
        pendingTrimSec = null;
      };
      function startHandle(which, e) {
        e.stopPropagation();
        e.preventDefault();
        pushUndo();
        if (currentMedia) ensureQlFilmstripDims(currentMedia.id);
        var rect = edTrimTrack.getBoundingClientRect();
        var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 1;
        function onMove(ev) {
          var R = window.FrameTimeline;
          var vDur = getEdViewDuration();
          var relX = clamp(ev.clientX - rect.left, 0, Math.max(1, rect.width));
          var rawSec = R ? R.xToTime(relX, edViewStart, vDur, rect.width) : (edViewStart + (relX / Math.max(1, rect.width)) * vDur);
          var sec = R ? R.snapTime(rawSec, edLastStep.snapSec, dur) : rawSec;
          var minGap = edLastStep.isFrame ? (1 / getEdFps()) : 0.2;
          var targetSec;
          if (which === "start") {
            editState.trimStart = clamp(sec, 0, Math.max(0, editState.trimEnd - minGap));
            targetSec = editState.trimStart;
          } else {
            editState.trimEnd = clamp(sec, Math.min(dur, editState.trimStart + minGap), dur);
            targetSec = editState.trimEnd;
          }
          if (edDragTimeBadge && R) {
            edDragTimeBadge.textContent = R.formatTickTime(targetSec, edLastStep.isFrame, getEdFps());
            edDragTimeBadge.hidden = false;
          }
          syncEditUi();
          renderEdTimelineView();
          if (videoEl.seeking || !isQlVideoBuffered(targetSec)) {
            showQlScrubPreview(targetSec, dur);
          }
          pendingTrimSec = targetSec;
          if (!trimSeekRaf) {
            trimSeekRaf = requestAnimationFrame(flushTrimSeek);
          }
        }
        function onUp() {
          if (edDragTimeBadge) edDragTimeBadge.hidden = true;
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          window.removeEventListener("pointercancel", onUp);
          if (trimSeekRaf) { cancelAnimationFrame(trimSeekRaf); trimSeekRaf = 0; }
          if (pendingTrimSec !== null) {
            var finalSec = pendingTrimSec;
            pendingTrimSec = null;
            listenOnceForSession(videoEl, "seeked", hideQlScrubPreview);
            try { videoEl.currentTime = finalSec; } catch (_e) {}
          } else {
            hideQlScrubPreview();
          }
        }
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
        window.addEventListener("pointercancel", onUp);
      }
      if (edTrimStartHandle) edTrimStartHandle.addEventListener("pointerdown", function (e) { startHandle("start", e); });
      if (edTrimEndHandle) edTrimEndHandle.addEventListener("pointerdown", function (e) { startHandle("end", e); });
      if (edTrimTrack) {
        edTrimTrack.addEventListener("click", function (e) {
          if (e.target === edTrimStartHandle || e.target === edTrimEndHandle) return;
          var rect = edTrimTrack.getBoundingClientRect();
          var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0;
          if (dur > 0) {
            var R = window.FrameTimeline;
            var relX = clamp(e.clientX - rect.left, 0, Math.max(1, rect.width));
            var rawT = R ? R.xToTime(relX, edViewStart, getEdViewDuration(), rect.width) : ((relX / Math.max(1, rect.width)) * dur);
            videoEl.currentTime = R ? R.snapTime(rawT, edLastStep.snapSec, dur) : rawT;
            renderEdTimelineView();
          }
        });
      }
    })();

    // ===== SEPARATE NOTES & FRAMES DRAWERS (Optimistic UI) =====
    var currentNotes = [];
    var currentFrames = [];


    edTrimKeyboard = edFrameTimeline.bindTrimKeyboard({
      startHandle: edTrimStartHandle,
      endHandle: edTrimEndHandle,
      enabled: isVideoTrimEditing,
      getState: function () {
        return {
          start: editState.trimStart,
          end: editState.trimEnd || videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0,
          duration: videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0,
          fps: getEdFps()
        };
      },
      onChange: function (edge, value, recordUndo) {
        if (cancelPendingTrimSeek) cancelPendingTrimSeek();
        if (recordUndo) pushUndo();
        editState[edge === "start" ? "trimStart" : "trimEnd"] = value;
        videoEl.pause();
        videoEl.currentTime = value;
        if (edZoom > 1.01 && (value < edViewStart || value > edViewStart + getEdViewDuration())) {
          edViewStart = value < edViewStart ? value : value - getEdViewDuration();
          clampEdViewStart();
        }
        syncEditUi();
      }
    });
    edTrimLoop = edFrameTimeline.bindTrimLoop({
      video: videoEl,
      enabled: isVideoTrimEditing,
      getRange: function () {
        return {
          start: editState.trimStart,
          end: editState.trimEnd,
          duration: currentMedia && currentMedia.duration_sec
        };
      },
      onLoop: function () { updateTrimVisuals(); }
    });

    function fmtInfoBytes(bytes) {
      var n = Number(bytes) || 0;
      if (window.VP_UI && typeof window.VP_UI.formatBytes === "function") return window.VP_UI.formatBytes(n);
      if (n >= 1073741824) return (n / 1073741824).toFixed(2) + " GB";
      if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
      if (n >= 1024) return (n / 1024).toFixed(1) + " KB";
      return n + " B";
    }

    function fmtInfoDate(iso) {
      if (!iso) return "";
      var s = String(iso).trim();
      var norm = s.indexOf("T") === -1 && /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s)
        ? s.replace(" ", "T") + "Z"
        : (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(s) && !/[zZ]$|[+-]\d{2}:?\d{2}$/.test(s) ? s + "Z" : s);
      var d = new Date(norm);
      if (!isNaN(d.getTime())) {
        var pad = function (n) { return n < 10 ? "0" + n : String(n); };
        return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes());
      }
      var m = s.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})/);
      return m ? (m[1] + " " + m[2]) : s.slice(0, 19);
    }

    function addInfoSection(container, heading) {
      var sec = document.createElement("section");
      sec.className = "ql-info-section";
      var h = document.createElement("h3");
      h.className = "ql-info-sec-title";
      h.textContent = heading;
      sec.appendChild(h);
      container.appendChild(sec);
      return sec;
    }

    function addInfoRow(sec, label, value) {
      if (value === null || value === undefined || value === "") return;
      var row = document.createElement("div");
      row.className = "ql-info-row";
      var k = document.createElement("span");
      k.className = "ql-info-key";
      k.textContent = label;
      var v = document.createElement("span");
      v.className = "ql-info-val";
      v.textContent = String(value);
      row.appendChild(k);
      row.appendChild(v);
      sec.appendChild(row);
    }

    function renderInfoDrawer(data) {
      if (!infoBody) return;
      infoBody.textContent = "";
      var m = (data && data.media) || currentMedia || currentPhotoMedia || {};
      var ex = (data && data.exif) || {};

      // 1. Basic Metadata (textContent ONLY — zero innerHTML)
      var basicSec = addInfoSection(infoBody, "기본 정보");
      addInfoRow(basicSec, "제목", m.title || "");
      if (m.source_name) addInfoRow(basicSec, "파일명", m.source_name);
      if (m.width && m.height) addInfoRow(basicSec, "해상도", m.width + " × " + m.height);
      if (m.duration_sec > 0) addInfoRow(basicSec, "길이", fmtSec(m.duration_sec));
      if (m.fps > 0) addInfoRow(basicSec, "프레임레이트", Number(m.fps).toFixed(2).replace(/\.00$/, "") + " fps");
      if (m.codec) addInfoRow(basicSec, "코덱", m.codec.toUpperCase() + (ex.audio_codec ? (" · " + String(ex.audio_codec).toUpperCase()) : ""));
      if (ex.bitrate) addInfoRow(basicSec, "비트레이트", (Number(ex.bitrate) / 1000000).toFixed(2) + " Mbps");
      if (m.plain_size) addInfoRow(basicSec, "용량", fmtInfoBytes(m.plain_size));
      if (m.taken_at) addInfoRow(basicSec, "촬영 일시", fmtInfoDate(m.taken_at));
      if (m.ingested_at || m.created_at) addInfoRow(basicSec, "등록 일시", fmtInfoDate(m.ingested_at || m.created_at));
      if (m.tags && m.tags.length) addInfoRow(basicSec, "태그", m.tags.map(function (t) { return "#" + t; }).join(" "));

      // 2. Camera / EXIF (GPS strictly plain text — NEVER auto-calls external map tiles/APIs)
      var camLabel = [ex.camera_make, ex.camera_model].filter(Boolean).join(" ").trim();
      var hasExif = !!(camLabel || ex.lens || ex.focal_length || ex.aperture || ex.shutter_speed || ex.iso || ex.gps_text);
      if (hasExif) {
        var exifSec = addInfoSection(infoBody, "카메라 · EXIF");
        if (camLabel) addInfoRow(exifSec, "카메라", camLabel);
        if (ex.lens) addInfoRow(exifSec, "렌즈", ex.lens);
        if (ex.focal_length) addInfoRow(exifSec, "초점거리", ex.focal_length);
        if (ex.aperture) addInfoRow(exifSec, "조리개", ex.aperture);
        if (ex.shutter_speed) addInfoRow(exifSec, "셔터 속도", ex.shutter_speed);
        if (ex.iso) addInfoRow(exifSec, "ISO", "ISO " + ex.iso);
        if (ex.gps_text) addInfoRow(exifSec, "GPS 좌표", ex.gps_text);
      }

      // 3. Faces (v1.3.0 M2B — hover bbox highlight + click anchored popover)
      var facesSec = addInfoSection(infoBody, "인물");
      var faces = (data && Array.isArray(data.faces)) ? data.faces : [];
      if (faces.length) {
        var faceWrap = document.createElement("div");
        faceWrap.className = "ql-info-faces";
        faces.forEach(function (f) {
          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "ql-info-face-btn";
          btn.setAttribute("data-face-id", f.id || "");
          if (f.thumbnail_url) {
            var fimg = document.createElement("img");
            fimg.className = "ql-info-face-avatar";
            fimg.src = f.thumbnail_url;
            fimg.alt = f.person_name || "얼굴";
            btn.appendChild(fimg);
          }
          var fnm = document.createElement("span");
          fnm.className = "ql-info-face-name";
          fnm.textContent = f.person_name ? String(f.person_name) : "이름 없음";
          btn.appendChild(fnm);
          if (!f.person_name) {
            var nameBox = document.createElement("div");
            nameBox.className = "ql-info-face-cell";
            nameBox.appendChild(btn);
            nameBox.appendChild(buildInlineNameField({
              testId: "ql-face-inline-name",
              onSubmit: function (nm) {
                var session = captureQlSession();
                return window.VP_API.patchFace(f.id, { new_person_name: nm }).then(function () {
                  if (!session()) return;
                  if (opts.onToast) opts.onToast("'" + nm + "'(으)로 이름을 지정했어요.", false);
                  refreshInfoDrawerData(m);
                }).catch(function (err) {
                  if (session() && opts.onToast) opts.onToast((err && err.message) || "이름을 저장하지 못했어요.", true);
                  throw err;
                });
              },
            }));
            faceWrap.appendChild(nameBox);
          } else {
            faceWrap.appendChild(btn);
          }
          btn.addEventListener("mouseenter", function () { highlightFaceBox(f); });
          btn.addEventListener("mouseleave", function () { if (faceBoxOverlay && !activeFacePopover) faceBoxOverlay.hidden = true; });
          btn.title = f.person_id
            ? ((f.person_name || "이름 없는 인물") + "의 모든 미디어 보기")
            : "인물 지정하기";
          btn.addEventListener("click", function () {
            // F113: assigned faces also open the popover, which offers detach / reassign.
            highlightFaceBox(f);
            openFacePopover(btn, f, m);
          });
        });
        facesSec.appendChild(faceWrap);
      } else {
        var emptyFace = document.createElement("p");
        emptyFace.className = "ql-info-muted";
        emptyFace.textContent = "인식된 인물 없음";
        facesSec.appendChild(emptyFace);
      }

      // 3b. Smart OCR section (strictly textContent — zero innerHTML!)
      var ocrSec = addInfoSection(infoBody, "글자 인식 (OCR)");
      var ocr = (data && data.ocr) ? data.ocr : { status: "none", text: "", box_count: 0 };
      if (ocr.text) {
        var ocrPre = document.createElement("div");
        ocrPre.className = "ql-info-ocr-text";
        ocrPre.textContent = String(ocr.text);
        ocrSec.appendChild(ocrPre);
      } else {
        var ocrMuted = document.createElement("p");
        ocrMuted.className = "ql-info-muted";
        ocrMuted.textContent = ocr.status === "skipped"
          ? "영상은 기본 생략됩니다 · 필요할 때 추출할 수 있습니다."
          : "추출된 글자가 없습니다.";
        ocrSec.appendChild(ocrMuted);
      }
      var ocrBtn = document.createElement("button");
      ocrBtn.type = "button";
      ocrBtn.className = "uk-btn uk-btn-secondary uk-btn-sm ql-info-ocr-btn";
      ocrBtn.textContent = ocr.text ? "글자 다시 추출 (OCR)" : "글자 추출 (OCR)";
      ocrBtn.addEventListener("click", function () {
        ocrBtn.disabled = true;
        ocrBtn.textContent = "추출 중...";
        window.VP_API.triggerMediaOcr(m.id).then(function (res) {
          if (opts.onToast) opts.onToast(res && res.text ? "글자를 추출했습니다." : "추출할 글자가 없습니다.", false);
          refreshInfoDrawerData(m);
        }).catch(function (err) {
          if (opts.onToast) opts.onToast((err && err.message) || "OCR 추출 실패", true);
          ocrBtn.disabled = false;
          ocrBtn.textContent = "글자 추출 (OCR)";
        });
      });
      ocrSec.appendChild(ocrBtn);

      // 4. Related media
      var related = (data && Array.isArray(data.related)) ? data.related : [];
      if (related.length) {
        var relSec = addInfoSection(infoBody, "관련 미디어");
        var relGrid = document.createElement("div");
        relGrid.className = "ql-info-related-grid";
        related.forEach(function (rel) {
          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "ql-info-rel-card";
          btn.title = rel.title || "";
          if (rel.thumb_url) {
            var img = document.createElement("img");
            img.src = rel.thumb_url + (rel.thumb_rev ? ("?v=" + encodeURIComponent(rel.thumb_rev)) : "");
            img.alt = rel.title || "";
            img.loading = "lazy";
            btn.appendChild(img);
          }
          var cap = document.createElement("span");
          cap.className = "ql-info-rel-title";
          cap.textContent = rel.title || "";
          btn.appendChild(cap);
          btn.addEventListener("click", function () {
            closePopovers();
            if (rel.media_kind === "photo" || String(rel.mime_type || "").indexOf("image/") === 0) {
              openVaultPhoto(rel);
            } else {
              openVideo(rel);
            }
          });
          relGrid.appendChild(btn);
        });
        relSec.appendChild(relGrid);
      }
    }

    function openInfoDrawer() {
      var target = currentMedia || currentPhotoMedia;
      if (!target || !target.id || !infoDrawer) return;
      exitFullscreenSafe();
      var wasOpen = !infoDrawer.hidden;
      closePopovers();
      if (wasOpen) return;
      if (drawerBackdrop) drawerBackdrop.hidden = false;
      infoDrawer.hidden = false;
      if (photoInfoBtn) photoInfoBtn.classList.add("active");
      if (videoInfoBtn) videoInfoBtn.classList.add("active");
      if (infoBody) {
        infoBody.textContent = "";
        var loading = document.createElement("p");
        loading.className = "ql-info-muted";
        loading.textContent = "정보 불러오는 중...";
        infoBody.appendChild(loading);
      }
      var seq = ++infoReqSeq;
      var session = captureQlSession();
      window.VP_API.getMediaInfo(target.id).then(function (res) {
        if (!session()) return;
        if (seq !== infoReqSeq || infoDrawer.hidden) return;
        renderInfoDrawer(res);
      }).catch(function () {
        if (!session()) return;
        if (seq !== infoReqSeq || infoDrawer.hidden) return;
        renderInfoDrawer({ media: target, exif: {}, related: [], faces: [] });
      });
    }

    function openNotesDrawer() {
      if (!currentMedia) return;
      exitFullscreenSafe();
      var wasOpen = !notesDrawer.hidden;
      closePopovers();
      if (wasOpen) return;
      drawerBackdrop.hidden = false;
      notesDrawer.hidden = false;
      notesBtn.classList.add("active");
      noteAtBadge.textContent = "@ " + fmtSec(videoEl.currentTime || 0);
      var session = captureQlSession();
      window.VP_API.listComments(currentMedia.id).then(function (res) {
        if (!session()) return;
        currentNotes = res.items || [];
        renderNotes();
      }).catch(function () {});
    }

    function renderNotes() {
      notesCount.textContent = currentNotes.length ? (currentNotes.length + "개") : "";
      notesList.textContent = "";
      if (!currentNotes.length) {
        var empty = document.createElement("p");
        empty.style.cssText = "color:rgba(255,255,255,0.5);font-size:12.5px;text-align:center;margin:24px 0;";
        empty.textContent = "메모가 없습니다";
        notesList.appendChild(empty);
        return;
      }
      currentNotes.forEach(function (n) {
        var card = document.createElement("div");
        card.className = "note-item";
        var top = document.createElement("div");
        top.className = "note-item-top";
        var jump = document.createElement("button");
        jump.type = "button";
        jump.className = "note-jump-btn";
        jump.textContent = "@ " + fmtSec(n.at_sec || 0);
        jump.addEventListener("click", function () {
          try { videoEl.currentTime = Number(n.at_sec || 0); } catch (_e) {}
        });
        top.appendChild(jump);
        var del = document.createElement("button");
        del.type = "button";
        del.className = "uk-icon-btn uk-icon-btn-xs";
        del.title = "메모 삭제";
        del.innerHTML = '<svg><use href="#i-x"/></svg>';
        del.addEventListener("click", function () {
          var runDeleteNote = function () {
            var prev = currentNotes.slice();
            currentNotes = currentNotes.filter(function (x) { return x.id !== n.id; });
            renderNotes();
            var session = captureQlSession();
            window.VP_API.deleteComment(currentMedia.id, n.id).catch(function (err) {
              if (!session()) return;
              currentNotes = prev;
              renderNotes();
              if (typeof hooks.onToast === "function") hooks.onToast(err.message || "메모 삭제 실패", true);
            });
          };
          if (window.UIKit && typeof window.UIKit.confirmDialog === "function") {
            window.UIKit.confirmDialog({
              title: "메모 삭제",
              message: "이 메모를 삭제할까요?",
              confirmLabel: "삭제",
              danger: true,
              onConfirm: runDeleteNote,
            });
          } else if (window.confirm("이 메모를 삭제할까요?")) {
            runDeleteNote();
          }
        });
        top.appendChild(del);
        card.appendChild(top);
        var body = document.createElement("p");
        body.className = "note-body";
        body.textContent = n.body;
        card.appendChild(body);
        notesList.appendChild(card);
      });
    }

    if (noteForm) {
      noteForm.addEventListener("submit", function (e) {
        e.preventDefault();
        if (!currentMedia) return;
        var text = (noteInput.value || "").trim();
        if (!text) return;
        var atSec = Number((videoEl.currentTime || 0).toFixed(2));
        var tempId = "opt-" + Date.now();
        var prev = currentNotes.slice();
        currentNotes.unshift({ id: tempId, body: text, at_sec: atSec });
        noteInput.value = "";
        renderNotes();
        var session = captureQlSession();
        window.VP_API.createComment(currentMedia.id, text, atSec).then(function (saved) {
          if (!session()) return;
          currentNotes = currentNotes.map(function (x) { return x.id === tempId ? saved : x; });
          renderNotes();
        }).catch(function (err) {
          if (!session()) return;
          currentNotes = prev;
          noteInput.value = text;
          renderNotes();
          if (typeof hooks.onToast === "function") hooks.onToast(err.message || "메모 저장 실패", true);
        });
      });
    }

    function openFramesDrawer() {
      if (!currentMedia) return;
      exitFullscreenSafe();
      var wasOpen = !framesDrawer.hidden;
      closePopovers();
      if (wasOpen) return;
      drawerBackdrop.hidden = false;
      framesDrawer.hidden = false;
      framesBtn.classList.add("active");
      var session = captureQlSession();
      window.VP_API.listFrames(currentMedia.id).then(function (res) {
        if (!session()) return;
        currentFrames = res.items || [];
        renderFramesDrawer();
      }).catch(function () {});
    }

    function renderFramesDrawer() {
      framesList.textContent = "";
      if (!currentFrames.length) {
        var empty = document.createElement("p");
        empty.style.cssText = "grid-column:1/-1;color:rgba(255,255,255,0.5);font-size:12.5px;text-align:center;margin:24px 0;";
        empty.textContent = "추출한 프레임이 없습니다";
        framesList.appendChild(empty);
        return;
      }
      currentFrames.forEach(function (fr, idx) {
        var card = document.createElement("div");
        card.className = "drawer-frame-card";
        var img = document.createElement("img");
        img.src = fr.url || fr.image_url;
        img.alt = "";
        card.appendChild(img);
        var del = document.createElement("button");
        del.type = "button";
        del.className = "drawer-frame-del";
        del.title = "프레임 삭제";
        del.innerHTML = '<svg><use href="#i-x"/></svg>';
        del.addEventListener("click", function (ev) {
          ev.stopPropagation();
          var prev = currentFrames.slice();
          currentFrames = currentFrames.filter(function (x) { return x.id !== fr.id; });
          renderFramesDrawer();
          var session = captureQlSession();
          window.VP_API.deleteFrame(currentMedia.id, fr.id).catch(function (err) {
            if (!session()) return;
            currentFrames = prev;
            renderFramesDrawer();
            if (typeof hooks.onToast === "function") hooks.onToast(err.message || "프레임 삭제 실패", true);
          });
        });
        card.appendChild(del);
        card.addEventListener("click", function () {
          // v1.2.1.3: open frames as Library photos (promoting legacy frames) so Edit is available.
          var framesSnapshot = currentFrames.slice();
          var session = captureQlSession();
          var openLegacy = function () {
            if (!session()) return;
            openPhoto(framesSnapshot.map(function (f) {
              return { url: f.url || f.image_url, title: currentMedia.title, at_sec: f.at_sec, id: f.id, media_id: currentMedia.id };
            }), idx);
          };
          var openLinked = function (libId) {
            window.VP_API.getMedia(libId).then(function (m) {
              if (!session()) return;
              if (m && !m.deleted_at) openVaultPhoto(m);
              else openLegacy();
            }).catch(openLegacy);
          };
          if (fr.library_media_id) {
            openLinked(fr.library_media_id);
          } else if (fr.id && window.VP_API.promoteFrame) {
            window.VP_API.promoteFrame(fr.id).then(function (res) {
              if (!session()) return;
              if (res && res.library_media_id) {
                fr.library_media_id = res.library_media_id;
                openLinked(res.library_media_id);
              } else {
                openLegacy();
              }
            }).catch(openLegacy);
          } else {
            openLegacy();
          }
        });
        framesList.appendChild(card);
      });
    }

    function captureCurrentFrame() {
      if (!currentMedia) return;
      var atSec = Number((videoEl.currentTime || 0).toFixed(2));
      if (window.VP_SHUTTER) window.VP_SHUTTER.trigger(videoViewport);
      var session = captureQlSession();
      window.VP_API.extractFrame(currentMedia.id, atSec).then(function (frame) {
        if (!session()) return;
        currentFrames.unshift(frame);
        if (!framesDrawer.hidden) renderFramesDrawer();
        if (typeof hooks.onCaptureToast === "function") {
          var savedToLibrary = !!(frame && frame.library_media_id);
          hooks.onCaptureToast((savedToLibrary ? "보관함에 프레임 저장됨 · " : "프레임 캡처됨 · ") + fmtSec(atSec), frame.url || frame.image_url);
        }
        if (frame && frame.library_media_id && typeof hooks.onLibraryPhotoAdded === "function") {
          hooks.onLibraryPhotoAdded(frame.media_item || null);
        }
      }).catch(function (err) {
        if (!session()) return;
        if (typeof hooks.onToast === "function") hooks.onToast(err.message || "프레임 캡처 실패", true);
      });
    }

    function openOverflowMenu(items) {
      if (!overflowMenu) return;
      exitFullscreenSafe();
      var wasOpen = !overflowMenu.hidden;
      closePopovers();
      if (wasOpen) return;
      overflowMenu.textContent = "";
      items.forEach(function (it) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ql-menu-item" + (it.danger ? " danger" : "");
        btn.textContent = it.label;
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          overflowMenu.hidden = true;
          it.action();
        });
        overflowMenu.appendChild(btn);
      });
      overflowMenu.hidden = false;
    }

    function syncPlayIcons() {
      var iconId = videoEl.paused ? "#i-play" : "#i-pause";
      var svgHtml = '<svg><use href="' + iconId + '"/></svg>';
      if (playPauseBtn) playPauseBtn.innerHTML = svgHtml;
      if (floatPlayBtn) floatPlayBtn.innerHTML = svgHtml;
    }

    function togglePlay() {
      if (videoEl.paused) {
        if (edTrimLoop) edTrimLoop.prepare();
        videoEl.play().catch(function () {});
      } else videoEl.pause();
    }

    videoEl.addEventListener("play", function () { syncPlayIcons(); setIdleAutoFade(); if (window.UIKit && window.UIKit.probeVideoHwDecode) window.UIKit.probeVideoHwDecode(); });
    videoEl.addEventListener("pause", function () { syncPlayIcons(); setIdleAutoFade(); });
    videoEl.addEventListener("waiting", function () { if (bufferingEl) bufferingEl.hidden = false; });
    videoEl.addEventListener("playing", function () { if (bufferingEl) bufferingEl.hidden = true; });
    videoEl.addEventListener("canplay", function () { if (bufferingEl) bufferingEl.hidden = true; });
    videoEl.addEventListener("loadedmetadata", function () {
      var d = videoEl.duration || 0;
      if (timeDur) timeDur.textContent = fmtSec(d);
      if (mode === "editor") {
        if (!editState.trimEnd || editState.trimEnd > d) editState.trimEnd = d;
        syncEditUi();
      }
    });
    videoEl.addEventListener("timeupdate", function () {
      var cur = videoEl.currentTime || 0;
      var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0;
      if (timeCur) timeCur.textContent = fmtSec(cur);
      if (edCurTime) edCurTime.textContent = fmtSec(cur);
      if (noteAtBadge) noteAtBadge.textContent = "@ " + fmtSec(cur);
      if (dur > 0) {
        var pct = clamp((cur / dur) * 100, 0, 100) + "%";
        if (seekFill) seekFill.style.width = pct;
        if (seekKnob) seekKnob.style.left = pct;
        if (edTrimPlayhead) edFrameTimeline.setPlayhead(edTimeToPct(cur), { viewStart: 0, viewDuration: 100, width: 100 });
        if (overlay.classList.contains("editing-mode")) updateEdPlayheadTime();
      }
    });

    if (seekTrack) {
      seekTrack.addEventListener("click", function (e) {
        var dur = videoEl.duration || 0;
        if (!dur) return;
        if (overlay.classList.contains("editing-mode")) {
          // The edit timeline owns seeking. Trim-handle clicks must not seek again.
          if (edTimelineRuler.contains(e.target)) {
            var editRect = edTrimTrack.getBoundingClientRect();
            var fraction = clamp((e.clientX - editRect.left) / Math.max(1, editRect.width), 0, 1);
            videoEl.currentTime = clamp(edViewStart + fraction * getEdViewDuration(), 0, dur);
            updateTrimVisuals();
          }
          return;
        }
        var rect = seekTrack.getBoundingClientRect();
        videoEl.currentTime = clamp((e.clientX - rect.left) / Math.max(1, rect.width), 0, 1) * dur;
      });
    }

    // v1.5.1 N1: idle fade & edge reveal are handled solely by pointermove above.
    if (playPauseBtn) playPauseBtn.addEventListener("click", togglePlay);
    if (floatPlayBtn) floatPlayBtn.addEventListener("click", function (e) { e.stopPropagation(); togglePlay(); });
    if (floatExpandBtn) floatExpandBtn.addEventListener("click", function (e) { e.stopPropagation(); exitFloatingToQuickLook(); });
    if (floatCloseBtn) floatCloseBtn.addEventListener("click", function (e) { e.stopPropagation(); closeCompletely(); });
    if (floatBtn) floatBtn.addEventListener("click", enterFloatingMode);

    if (qualityBtn) {
      qualityBtn.addEventListener("click", function () {
        if (!currentMedia || !currentMedia.has_proxy) return;
        var t = videoEl.currentTime || 0;
        var wasPlaying = !videoEl.paused;
        useProxy = !useProxy;
        updateQualityBtn();
        videoEl.src = (useProxy && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.canonicalProxyUrl ? window.VP_MEDIA_CACHE.canonicalProxyUrl(currentMedia.stream_url, currentMedia.thumb_rev) : (currentMedia.stream_url + (useProxy ? "?quality=proxy" : "?quality=original") + (currentMedia.thumb_rev ? ("&v=" + encodeURIComponent(currentMedia.thumb_rev)) : "")));
        var qualityOpenGen = qlOpenGen;
        listenOnceForSession(videoEl, "loadedmetadata", function () {
          if (qualityOpenGen !== qlOpenGen) return;
          try { videoEl.currentTime = t; } catch (_e) {}
          if (wasPlaying) videoEl.play().catch(function () {});
        });
      });
    }

    if (speedBtn) {
      speedBtn.addEventListener("click", function () {
        speedIdx = (speedIdx + 1) % speeds.length;
        videoEl.playbackRate = speeds[speedIdx];
        speedBtn.textContent = speeds[speedIdx].toFixed(1) + "x";
      });
    }

    if (muteBtn) {
      muteBtn.addEventListener("click", function () {
        videoEl.muted = !videoEl.muted;
        muteBtn.innerHTML = '<svg><use href="' + (videoEl.muted ? "#i-mute" : "#i-vol") + '"/></svg>';
      });
    }

    if (captureBtn) captureBtn.addEventListener("click", captureCurrentFrame);
    if (edToolCapture) edToolCapture.addEventListener("click", captureCurrentFrame);
    if (drawerCaptureBtn) drawerCaptureBtn.addEventListener("click", captureCurrentFrame);
    if (drawerSheetBtn) {
      drawerSheetBtn.addEventListener("click", function () {
        if (!currentMedia) return;
        var session = captureQlSession();
        window.VP_API.createContactSheet(currentMedia.id, 12).then(function (fr) {
          if (!session()) return;
          currentFrames.unshift(fr);
          renderFramesDrawer();
          if (typeof hooks.onToast === "function") hooks.onToast("12컷 연락시트가 생성되었습니다");
        }).catch(function (err) {
          if (!session()) return;
          if (typeof hooks.onToast === "function") hooks.onToast(err.message || "연락시트 생성 실패", true);
        });
      });
    }

    if (notesBtn) notesBtn.addEventListener("click", openNotesDrawer);
    if (photoInfoBtn) photoInfoBtn.addEventListener("click", openInfoDrawer);
    if (videoInfoBtn) videoInfoBtn.addEventListener("click", openInfoDrawer);
    if (infoCloseBtn) infoCloseBtn.addEventListener("click", closePopovers);
    if (framesBtn) framesBtn.addEventListener("click", openFramesDrawer);
    if (drawerBackdrop) drawerBackdrop.addEventListener("click", closePopovers);

    if (vZoomIn) vZoomIn.addEventListener("click", function () {
      var r = videoViewport.getBoundingClientRect();
      zoomAtPoint(videoViewport, videoEl, zoom.scale * 1.25, r.left + r.width / 2, r.top + r.height / 2, "");
    });
    if (vZoomOut) vZoomOut.addEventListener("click", function () {
      var r = videoViewport.getBoundingClientRect();
      zoomAtPoint(videoViewport, videoEl, zoom.scale / 1.25, r.left + r.width / 2, r.top + r.height / 2, "");
    });
    if (vZoomReset) vZoomReset.addEventListener("click", resetZoom);

    if (photoPrev) photoPrev.addEventListener("click", function () { if (photoItems.length > 1) { resetPhotoEditState(); photoIdx = (photoIdx - 1 + photoItems.length) % photoItems.length; renderPhoto(); } });
    if (photoNext) photoNext.addEventListener("click", function () { if (photoItems.length > 1) { resetPhotoEditState(); photoIdx = (photoIdx + 1) % photoItems.length; renderPhoto(); } });
    if (photoZoomIn) photoZoomIn.addEventListener("click", function () {
      var r = photoViewport.getBoundingClientRect();
      zoomAtPoint(photoViewport, photoImg, zoom.scale * 1.25, r.left + r.width / 2, r.top + r.height / 2, photoRot ? "rotate(" + photoRot + "deg)" : "");
    });
    if (photoZoomOut) photoZoomOut.addEventListener("click", function () {
      var r = photoViewport.getBoundingClientRect();
      zoomAtPoint(photoViewport, photoImg, zoom.scale / 1.25, r.left + r.width / 2, r.top + r.height / 2, photoRot ? "rotate(" + photoRot + "deg)" : "");
    });
    if (photoZoomReset) photoZoomReset.addEventListener("click", resetZoom);
    if (photoRotateBtn) photoRotateBtn.addEventListener("click", function () {
      photoRot = (photoRot + 90) % 360;
      applyZoomTransform(photoImg, photoRot ? "rotate(" + photoRot + "deg)" : "");
    });

    if (enterEditBtn) {
      var prewarmCurrentMediaEditor = function () {
        if (!currentMedia) return;
        prewarmEditor(isAudioMedia(currentMedia) ? "audio" : "video");
      };
      enterEditBtn.addEventListener("pointerenter", prewarmCurrentMediaEditor);
      enterEditBtn.addEventListener("focus", prewarmCurrentMediaEditor);
      enterEditBtn.addEventListener("click", function (ev) {
        if (ev) { ev.stopPropagation(); ev.preventDefault(); }
        if (!currentMedia) return;
        var targetMedia = currentMedia;
        var kind = isAudioMedia(targetMedia) ? "audio" : "video";
        videoStage.classList.remove("ql-idle-hide");
        clearTimeout(idleTimer);
        var enterNow = function () {
          if (!currentMedia || currentMedia.id !== targetMedia.id) return;
          closePopovers();
          resetZoom();
          overlay.classList.remove("floating-mode");
          overlay.classList.remove("studio-preview-mode");
          overlay.hidden = false;
          videoStage.hidden = false;
          mode = "editor";
          editState = defaultEditState(videoEl.duration || targetMedia.duration_sec || 0);
          editUndoStack = [];
          cropActive = false;
          setVideoUiMode(true);
          applyVideoEditTransform();
        };
        exitFullscreenSafe().then(function () {
          return ensureEditor(kind);
        }).then(enterNow).catch(function (err) {
          enterNow();
          if (typeof hooks.onToast === "function") hooks.onToast((err && err.message) || "편집기 로딩 실패", true);
        });
      });
    }

    if (edBackBtn) {
      edBackBtn.addEventListener("click", function () {
        closePopovers();
        mode = "video";
        cropActive = false;
        setVideoUiMode(false);
        applyVideoEditTransform();
      });
    }

    if (edToolUndo) edToolUndo.addEventListener("click", function () {
      if (!editUndoStack.length) return;
      editState = editUndoStack.pop();
      applyVideoEditTransform();
      syncEditUi();
    });
    if (edToolReset) edToolReset.addEventListener("click", function () {
      pushUndo();
      editState = defaultEditState(videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0);
      cropActive = false;
      if (edCropOverlay) edCropOverlay.hidden = true;
      applyVideoEditTransform();
      syncEditUi();
    });

    // Bidirectional numeric trim inputs (validated & clamped on Enter / blur)
    function commitTrimInput(which) {
      var input = which === "start" ? edTrimStartInput : edTrimEndInput;
      if (!input) return;
      var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0;
      if (dur <= 0) return;
      var parsed = parseTimeStr(input.value);
      if (!isFinite(parsed)) {
        updateTrimVisuals();
        return;
      }
      pushUndo();
      if (which === "start") {
        var maxS = Math.max(0, (editState.trimEnd || dur) - 0.1);
        editState.trimStart = clamp(parsed, 0, maxS);
        videoEl.currentTime = editState.trimStart;
      } else {
        var minE = Math.min(dur, editState.trimStart + 0.1);
        editState.trimEnd = clamp(parsed, minE, dur);
        videoEl.currentTime = editState.trimEnd;
      }
      syncEditUi();
    }
    [
      { el: edTrimStartInput, which: "start" },
      { el: edTrimEndInput, which: "end" },
    ].forEach(function (pair) {
      if (!pair.el) return;
      pair.el.addEventListener("keydown", function (ev) {
        ev.stopPropagation();
        if (ev.key === "Enter") {
          ev.preventDefault();
          commitTrimInput(pair.which);
          pair.el.blur();
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          updateTrimVisuals();
          pair.el.blur();
        }
      });
      pair.el.addEventListener("blur", function () { commitTrimInput(pair.which); });
    });

    // Mini-player edit toggle & minimize button (with hover/focus pre-warming)
    if (qlFloatEditBtn) {
      var prewarmFloatEditor = function () {
        if (!currentMedia) return;
        prewarmEditor(isAudioMedia(currentMedia) ? "audio" : "video");
      };
      qlFloatEditBtn.addEventListener("pointerenter", prewarmFloatEditor);
      qlFloatEditBtn.addEventListener("focus", prewarmFloatEditor);
      qlFloatEditBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (mode !== "floating" || !currentMedia) return;
        var nextEditing = !floatingEditing;
        var applyToggle = function () {
          floatingEditing = nextEditing;
          if (floatingEditing && (!editState.trimEnd || editState.trimEnd <= 0)) {
            editState = defaultEditState(videoEl.duration || currentMedia.duration_sec || 0);
          }
          if (floatingEditing && floatRect.width < 420) {
            widenFloatForEdit();
          }
          if (floatTitle) floatTitle.textContent = (currentMedia.title || "") + (floatingEditing ? " · 편집 중" : "");
          setVideoUiMode(floatingEditing);
          applyVideoEditTransform();
        };
        if (nextEditing) {
          // v1.6.2: show the mini editor immediately; tool bindings arrive when the module loads.
          applyToggle();
          exitFullscreenSafe().then(function () {
            return ensureEditor(isAudioMedia(currentMedia) ? "audio" : "video");
          }).then(function () {
            // Tools are bound by ensureEditor; do not re-toggle if the user already left edit.
            if (floatingEditing) applyVideoEditTransform();
          }).catch(function (err) {
            if (typeof hooks.onToast === "function") hooks.onToast((err && err.message) || "편집기 로딩 실패", true);
          });
        } else {
          applyToggle();
        }
      });
    }
    if (qlFloatMinBtn) {
      qlFloatMinBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        minimizeCurrentEdit();
      });
    }

    // ===== PHOTO EDIT ENTRY (heavy controls lazy-loaded from editor-photo.js) =====
    if (qlPhotoEditBtn) {
      var prewarmPhoto = function () { if (currentPhotoMedia) prewarmEditor("photo"); };
      qlPhotoEditBtn.addEventListener("pointerenter", prewarmPhoto);
      qlPhotoEditBtn.addEventListener("focus", prewarmPhoto);
      qlPhotoEditBtn.addEventListener("click", function (ev) {
        if (ev) ev.stopPropagation();
        if (!currentPhotoMedia) return;
        exitFullscreenSafe().then(function () {
          return ensureEditor("photo");
        }).then(function () {
          if (mode !== "photo" || !currentPhotoMedia) return;
          resetZoom();
          // The pencil starts a new edit. Only the taskbar restores a minimized edit,
          // directly through openVaultPhoto({ enterEdit: true, editState: ... }).
          photoEditState = {
            rotate: 0,
            flipH: false,
            flipV: false,
            crop: null,
            cropAspect: "free",
            tilt: { straighten: 0, horizontal: 0, vertical: 0 },
            blur: { strokes: [], rects: [] },
            color: { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" },
            saveMode: "copy",
          };
          photoUndoStack = [];
          photoRedoStack = [];
          photoCropActive = false;
          mode = "photo-edit";
          setPhotoUiMode(true);
        }).catch(function (err) {
          if (typeof hooks.onToast === "function") hooks.onToast((err && err.message) || "사진 편집기 로딩 실패", true);
        });
      });
    }
    function exitPhotoEditClean() {
      if (window.UIKit && window.UIKit.layers) window.UIKit.layers.pop("quicklook-editor");
      resetPhotoEditState();
      mode = "photo";
      setPhotoUiMode(false);
    }

    function exitVideoEditClean() {
      if (inlineEdit) {
        closeCompletely();
        return;
      }
      if (window.UIKit && window.UIKit.layers) window.UIKit.layers.pop("quicklook-editor");
      mode = "video";
      cropActive = false;
      if (edCropOverlay) edCropOverlay.hidden = true;
      setVideoUiMode(false);
    }

    function requestExitCurrentEdit() {
      if (mode === "photo-edit") {
        if (isPhotoEditDirty() && window.UIKit && window.UIKit.confirmDialog) {
          window.UIKit.confirmDialog({
            title: "편집 취소",
            message: "저장하지 않은 사진 변경 사항을 버릴까요?",
            confirmLabel: "버리기",
            cancelLabel: "계속 편집",
            danger: true,
            onConfirm: exitPhotoEditClean,
          });
          return false;
        }
        exitPhotoEditClean();
        return true;
      }
      if (mode === "editor") {
        if (isVideoEditDirty() && window.UIKit && window.UIKit.confirmDialog) {
          window.UIKit.confirmDialog({
            title: "편집 취소",
            message: "저장하지 않은 영상 변경 사항을 버릴까요?",
            confirmLabel: "버리기",
            cancelLabel: "계속 편집",
            danger: true,
            onConfirm: exitVideoEditClean,
          });
          return false;
        }
        exitVideoEditClean();
        return true;
      }
      return true;
    }

    if (photoEdBackBtn) {
      var startCompare = function (ev) {
        if (ev) ev.preventDefault();
        photoComparingOriginal = true;
        photoEdBackBtn.classList.add("active");
        applyPhotoEditTransform();
      };
      var endCompare = function () {
        if (!photoComparingOriginal) return;
        photoComparingOriginal = false;
        photoEdBackBtn.classList.remove("active");
        applyPhotoEditTransform();
        syncPhotoEditUi();
      };
      photoEdBackBtn.addEventListener("pointerdown", startCompare);
      photoEdBackBtn.addEventListener("pointerup", endCompare);
      photoEdBackBtn.addEventListener("pointerleave", endCompare);
      photoEdBackBtn.addEventListener("pointercancel", endCompare);
    }
    if (edCompareOrigBtn) {
      var savedVideoFilter = "";
      var startVideoCompare = function (ev) {
        if (ev) ev.preventDefault();
        if (!isVideoEditing()) return;
        videoComparingOriginal = true;
        savedVideoFilter = videoEl ? (videoEl.style.filter || "") : "";
        edCompareOrigBtn.classList.add("active");
        if (edCropOverlay) edCropOverlay.hidden = true;
        if (cropAspectPill) cropAspectPill.hidden = true;
        applyVideoEditTransform();
      };
      var endVideoCompare = function () {
        if (!videoComparingOriginal) return;
        videoComparingOriginal = false;
        edCompareOrigBtn.classList.remove("active");
        if (videoEl) videoEl.style.filter = savedVideoFilter;
        if (edCropOverlay) edCropOverlay.hidden = !(isVideoEditing() && cropActive);
        if (cropAspectPill) cropAspectPill.hidden = !(isVideoEditing() && cropActive);
        applyVideoEditTransform();
        syncEditUi();
      };
      edCompareOrigBtn.addEventListener("pointerdown", startVideoCompare);
      edCompareOrigBtn.addEventListener("pointerup", endVideoCompare);
      edCompareOrigBtn.addEventListener("pointerleave", endVideoCompare);
      edCompareOrigBtn.addEventListener("pointercancel", endVideoCompare);
    }
    var photoEdCancelBtn = document.getElementById("photoEdCancelBtn");
    if (photoEdCancelBtn) {
      photoEdCancelBtn.addEventListener("click", function () { requestExitCurrentEdit(); });
    }
    var edCancelBtn = document.getElementById("edCancelBtn");
    if (edCancelBtn) {
      edCancelBtn.addEventListener("click", function () { requestExitCurrentEdit(); });
    }
    var edOpenStudioBtn = document.getElementById("edOpenStudioBtn");
    if (edOpenStudioBtn) {
      edOpenStudioBtn.addEventListener("click", function () {
        var m = currentMedia;
        if (!m) return;
        closeCompletely();
        if (typeof hooks.onSendToStudio === "function") hooks.onSendToStudio(m, null);
      });
    }
    // v1.6.4: add the open photo/video to a collection without leaving the viewer.
    var collectionPop = null;
    function closeCollectionPopover() {
      if (collectionPop && collectionPop.parentNode) collectionPop.parentNode.removeChild(collectionPop);
      collectionPop = null;
    }
    function viewerMedia() {
      return mode === "photo" || mode === "photo-edit" ? (currentPhotoMedia || currentMedia) : currentMedia;
    }
    function openCollectionPopover(anchor) {
      if (collectionPop) { closeCollectionPopover(); return; }
      var media = viewerMedia();
      if (!media || !media.id) return;
      var session = captureQlSession();
      var pop = document.createElement("div");
      pop.className = "uk-popover-dialog ql-collection-pop";
      pop.setAttribute("role", "dialog");
      pop.setAttribute("aria-label", "컬렉션에 추가");
      pop.setAttribute("data-testid", "ql-collection-popover");
      var title = document.createElement("div");
      title.className = "uk-popover-title";
      title.textContent = "컬렉션에 추가";
      pop.appendChild(title);
      var list = document.createElement("div");
      list.className = "ql-collection-list";
      pop.appendChild(list);

      function toast(msg, err) {
        if (typeof hooks.onToast === "function") hooks.onToast(msg, Boolean(err));
      }
      function addTo(col) {
        window.VP_API.addToCollection(col.id, media.id).then(function () {
          if (!session()) return;
          closeCollectionPopover();
          toast("'" + col.name + "' 컬렉션에 추가했어요.");
        }).catch(function (err) {
          if (session()) toast((err && err.message) || "컬렉션에 추가하지 못했어요.", true);
        });
      }
      function renderList(cols) {
        list.textContent = "";
        if (!cols.length) {
          var empty = document.createElement("div");
          empty.className = "uk-popover-sub";
          empty.textContent = "아직 컬렉션이 없어요. 아래에서 새로 만들어 보세요.";
          list.appendChild(empty);
        }
        cols.forEach(function (c) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "uk-btn uk-btn-ghost uk-btn-sm ql-collection-item";
          b.setAttribute("data-testid", "ql-collection-item");
          b.setAttribute("data-collection-id", c.id);
          b.textContent = c.name;
          b.addEventListener("click", function () { addTo(c); });
          list.appendChild(b);
        });
      }
      window.VP_API.listCollections().then(function (data) {
        if (!session() || collectionPop !== pop) return;
        renderList((data && data.items) || []);
      }).catch(function () { renderList([]); });

      var createRow = document.createElement("form");
      createRow.className = "ql-collection-new";
      var input = document.createElement("input");
      input.type = "text";
      input.className = "uk-input";
      input.placeholder = "새 컬렉션";
      input.setAttribute("aria-label", "새 컬렉션 이름");
      input.setAttribute("data-testid", "ql-collection-new-input");
      var createBtn = document.createElement("button");
      createBtn.type = "submit";
      createBtn.className = "uk-btn uk-btn-primary uk-btn-sm";
      createBtn.textContent = "만들기";
      createBtn.setAttribute("data-testid", "ql-collection-new-create");
      createRow.appendChild(input);
      createRow.appendChild(createBtn);
      createRow.addEventListener("submit", function (ev) {
        ev.preventDefault();
        var name = input.value.trim();
        if (!name) { input.focus(); return; }
        createBtn.disabled = true;
        window.VP_API.createCollection(name).then(function (res) {
          if (!session()) return;
          var col = (res && (res.collection || res.item)) || res;
          if (!col || !col.id) throw new Error("컬렉션을 만들지 못했어요.");
          addTo(col);
        }).catch(function (err) {
          createBtn.disabled = false;
          if (session()) toast((err && err.message) || "컬렉션을 만들지 못했어요.", true);
        });
      });
      pop.appendChild(createRow);
      pop.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape") { ev.stopPropagation(); closeCollectionPopover(); anchor.focus(); }
      });
      pop.addEventListener("pointerdown", function (ev) { ev.stopPropagation(); });
      document.body.appendChild(pop);
      collectionPop = pop;
      var rect = anchor.getBoundingClientRect();
      pop.style.left = Math.max(8, Math.min(window.innerWidth - 268, rect.right - 260)) + "px";
      pop.style.top = (rect.bottom + 6) + "px";
      setTimeout(function () {
        document.addEventListener("pointerdown", function onOut(ev) {
          if (!collectionPop) { document.removeEventListener("pointerdown", onOut, true); return; }
          if (!collectionPop.contains(ev.target) && !anchor.contains(ev.target)) closeCollectionPopover();
        }, true);
      }, 0);
      input.focus();
    }
    [document.getElementById("qlPhotoCollectionBtn"), document.getElementById("qlVideoCollectionBtn")].forEach(function (b) {
      if (!b) return;
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        openCollectionPopover(b);
      });
    });

    var qlPhotoFavBtn = document.getElementById("qlPhotoFavBtn");
    var qlVideoFavBtn = document.getElementById("qlVideoFavBtn");
    function syncFavButtons(m) {
      var fav = Boolean(m && m.favorite);
      [qlPhotoFavBtn, qlVideoFavBtn].forEach(function (b) {
        if (!b) return;
        b.textContent = fav ? "♥" : "♡";
        b.classList.toggle("active", fav);
        b.setAttribute("aria-pressed", fav ? "true" : "false");
      });
    }
    [qlPhotoFavBtn, qlVideoFavBtn].forEach(function (b) {
      if (!b) return;
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var m = mode === "photo" || mode === "photo-edit" ? (currentPhotoMedia || currentMedia) : currentMedia;
        if (!m) return;
        if (typeof hooks.onToggleFavorite === "function") {
          hooks.onToggleFavorite(m);
          syncFavButtons(m);
        }
      });
    });
    var qlVideoPrev = document.getElementById("qlVideoPrev");
    var qlVideoNext = document.getElementById("qlVideoNext");
    function stepLibraryMedia(dir) {
      var navList = (hooks && typeof hooks.getNavItems === "function") ? (hooks.getNavItems() || []) : [];
      if (!navList.length || !currentMedia) return false;
      var idx = navList.findIndex(function (it) { return it && it.id === currentMedia.id; });
      if (idx < 0) return false;
      var nextIdx = (idx + dir + navList.length) % navList.length;
      if (nextIdx === idx) return false;
      var nextItem = navList[nextIdx];
      if (!nextItem) return false;
      if (nextItem.media_kind === "photo" || String(nextItem.mime_type || "").indexOf("image/") === 0) {
        openVaultPhoto(nextItem);
      } else {
        openVideo(nextItem);
      }
      return true;
    }
    // Phone viewer: a horizontal one-finger swipe goes to the next/previous item.
    // Swipe left = next, swipe right = previous (photo-app convention).
    // Skipped while zoomed in (a drag pans the zoomed image), with 2+ fingers (pinch),
    // in edit modes, and when the touch starts on a control.
    function stepViewerItem(dir) {
      if (mode === "photo") {
        if (photoItems.length > 1) {
          resetPhotoEditState();
          photoIdx = (photoIdx + dir + photoItems.length) % photoItems.length;
          renderPhoto();
          return true;
        }
        return false;
      }
      if (mode === "video") return stepLibraryMedia(dir);
      return false;
    }
    function bindViewerSwipe(stageEl) {
      if (!stageEl) return;
      var sx = 0, sy = 0, st = 0, active = false;
      stageEl.addEventListener("touchstart", function (ev) {
        active = false;
        if (window.innerWidth > 768) return;
        if (!ev.touches || ev.touches.length !== 1) return;
        if (mode !== "photo" && mode !== "video") return;
        if (zoom && zoom.scale > 1.02) return;
        var tgt = ev.target;
        if (tgt && tgt.closest && tgt.closest("button, input, textarea, select, a, [role='slider'], .ql-bottom-center, .ql-video-controls")) return;
        sx = ev.touches[0].clientX;
        sy = ev.touches[0].clientY;
        st = Date.now();
        active = true;
      }, { passive: true });
      stageEl.addEventListener("touchmove", function (ev) {
        if (ev.touches && ev.touches.length > 1) active = false;
      }, { passive: true });
      stageEl.addEventListener("touchend", function (ev) {
        if (!active || !ev.changedTouches || !ev.changedTouches.length) return;
        active = false;
        if (zoom && zoom.scale > 1.02) return;
        var dx = ev.changedTouches[0].clientX - sx;
        var dy = ev.changedTouches[0].clientY - sy;
        var dt = Math.max(1, Date.now() - st);
        if (Math.abs(dx) < Math.abs(dy) * 1.5) return;
        if (Math.abs(dx) < 50 && !(Math.abs(dx) >= 30 && dt < 250)) return;
        stepViewerItem(dx < 0 ? 1 : -1);
      }, { passive: true });
      stageEl.addEventListener("touchcancel", function () { active = false; }, { passive: true });
    }
    bindViewerSwipe(document.getElementById("qlPhotoStage"));
    bindViewerSwipe(document.getElementById("qlVideoStage"));

    if (qlVideoPrev) qlVideoPrev.addEventListener("click", function (ev) { ev.stopPropagation(); stepLibraryMedia(-1); });
    if (qlVideoNext) qlVideoNext.addEventListener("click", function (ev) { ev.stopPropagation(); stepLibraryMedia(1); });
    var qlVideoZoomReset = document.getElementById("qlVideoZoomReset");
    if (qlVideoZoomReset) {
      qlVideoZoomReset.addEventListener("click", function (ev) {
        ev.stopPropagation();
        resetZoom();
        // Keep the zoom readout visible; it shows "100%" again after reset.
      });
    }
    if (photoEdMinBtn) {
      photoEdMinBtn.addEventListener("click", minimizeCurrentEdit);
      var photoCloseBtn = document.getElementById("qlPhotoCloseBtn");
      if (photoCloseBtn) photoCloseBtn.addEventListener("click", closeCompletely);
    }
    if (edMinBtn) edMinBtn.addEventListener("click", minimizeCurrentEdit);

    if (photoMoreBtn) {
      photoMoreBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        var item = photoItems[photoIdx];
        if (!item) return;
        var menuItems = [];
        if (item.media_id && typeof hooks.onOpenMediaById === "function") {
          menuItems.push({ label: "원본 영상 열기", action: function () { hooks.onOpenMediaById(item.media_id); } });
        }
        if (item.media_id && item.id) {
          menuItems.push({
            label: "프레임 삭제",
            danger: true,
            action: function () {
              var runDeleteFrame = function () {
                var session = captureQlSession();
                window.VP_API.deleteFrame(item.media_id, item.id).then(function () {
                if (!session()) return;
                photoItems.splice(photoIdx, 1);
                if (!photoItems.length) closeCompletely();
                else { photoIdx = Math.min(photoIdx, photoItems.length - 1); renderPhoto(); }
                if (typeof hooks.onFramesChanged === "function") hooks.onFramesChanged();
                }).catch(function () {});
              };
              if (window.UIKit && typeof window.UIKit.confirmDialog === "function") {
                window.UIKit.confirmDialog({
                  title: "프레임 삭제",
                  message: "저장된 프레임을 영구 삭제할까요?",
                  confirmLabel: "삭제",
                  danger: true,
                  onConfirm: runDeleteFrame,
                });
              } else if (window.confirm("저장된 프레임을 영구 삭제할까요?")) {
                runDeleteFrame();
              }
            },
          });
        }
        if (currentMedia && !String(currentMedia.id || "").startsWith("studio-preview-")) {
          menuItems.push({ label: "편집실로 보내기 (새 프로젝트)", action: function () {
            var m = currentMedia;
            closeCompletely();
            if (typeof hooks.onSendToStudio === "function") hooks.onSendToStudio(m, null);
          }});
          menuItems.push({ label: "기존 편집 프로젝트에 추가…", action: function () {
            if (typeof hooks.onSendToStudio === "function") hooks.onSendToStudio(currentMedia, photoMoreBtn);
          }});
        }
        if (menuItems.length) openOverflowMenu(menuItems);
      });
    }

    if (videoMoreBtn) {
      videoMoreBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        if (!currentMedia) return;
        openOverflowMenu([
          { label: "정보 / 이름 수정", action: function () { if (typeof hooks.onEditMeta === "function") hooks.onEditMeta(currentMedia); } },
          { label: "현재 장면을 대표 썸네일로", action: function () {
            window.VP_API.setPoster(currentMedia.id, Number((videoEl.currentTime || 0).toFixed(2))).then(function () {
              if (typeof hooks.onToast === "function") hooks.onToast("대표 썸네일이 변경되었습니다");
              if (typeof hooks.onMediaMutated === "function") hooks.onMediaMutated();
            }).catch(function () {});
          }},
          { label: "컬렉션에 추가", action: function () { if (typeof hooks.onPickCollections === "function") hooks.onPickCollections([currentMedia.id]); } },
          { label: "편집실로 보내기 (새 프로젝트)", action: function () {
            var m = currentMedia;
            closeCompletely();
            if (typeof hooks.onSendToStudio === "function") hooks.onSendToStudio(m, null);
          }},
          { label: "기존 편집 프로젝트에 추가…", action: function () {
            if (typeof hooks.onSendToStudio === "function") hooks.onSendToStudio(currentMedia, videoMoreBtn);
          }},
          { label: "휴지통으로 이동", danger: true, action: function () {
            var m = currentMedia;
            closeCompletely();
            if (typeof hooks.onTrashMedia === "function") hooks.onTrashMedia(m);
          }},
        ]);
      });
    }

    if (edMoreBtn) {
      edMoreBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        var qualityLabel = edQualityBtn ? ("내보내기 화질: " + edQualityBtn.textContent.trim()) : "내보내기 화질";
        var menu = [
          { label: "원본 보기 (누르고 있기 대신 전환)", action: function () {
            videoComparingOriginal = !videoComparingOriginal;
            applyVideoEditTransform();
          }},
          { label: qualityLabel, action: function () { if (edQualityBtn) edQualityBtn.click(); } },
          { label: "편집 최소화", action: minimizeCurrentEdit },
          { label: "취소", action: function () { requestExitCurrentEdit(); } },
          { label: "편집 취소 (변경 버리기)", danger: true, action: function () {
            if (currentMedia) {
              removeMinimizedEdit(currentMedia.id);
              if (typeof hooks.onClearDraft === "function") hooks.onClearDraft(currentMedia.id);
            }
            closeCompletely();
          }},
        ];
        if (overlay.classList.contains("uk-quick-video-edit")) {
          // Keep advanced cut options reachable without cluttering the main editor.
          menu.splice(2, 0,
            { label: "키프레임 스냅: " + (editState.keyframeSnap ? "켜짐" : "꺼짐"), action: function () { edKeyframeSnapBtn.click(); } },
            { label: "무손실 컷: " + (editState.trimMode === "lossless" ? "켜짐" : "꺼짐"), action: function () { edLosslessModeBtn.click(); } },
            { label: "현재 구간을 유지 목록에 추가", action: function () { edAddSegmentBtn.click(); } });
        }
        openOverflowMenu(menu);
      });
    }

    overlay.addEventListener("click", function (e) {
      if (e.target !== overlay) return;
      if (mode === "editor") minimizeCurrentEdit();
      else if (mode === "photo-edit") {
        // F023/F028: the same outside click that closed an adjustment panel must not also exit the editor.
        if (Date.now() - (window.__kpPhotoPanelClosedAt || 0) < 400) return;
        requestExitCurrentEdit(); // F027: unchanged closes, changed asks
      }
      else if (mode === "photo" || mode === "video") closeCompletely();
    });


    // ===== v1.2.1 FIND SIMILAR -> LIBRARY SEARCH RESULTS =====
    function triggerFindSimilar(ev) {
      if (ev) { ev.stopPropagation(); ev.preventDefault(); }
      if (!currentMedia) return;
      var target = currentMedia;
      closePopovers();
      var done = function () {
        closeCompletely();
        if (hooks && typeof hooks.onFindSimilar === "function") {
          hooks.onFindSimilar(target);
        }
      };
      if (document.fullscreenElement && window.VP_UI && typeof window.VP_UI.exitFullscreenSafe === "function") {
        window.VP_UI.exitFullscreenSafe().then(done, done);
      } else {
        done();
      }
    }
    if (similarBtn) similarBtn.addEventListener("click", triggerFindSimilar);
    if (floatSimilarBtn) floatSimilarBtn.addEventListener("click", triggerFindSimilar);

    sheet.addEventListener("click", function (e) {
      if (!overflowMenu.hidden && !overflowMenu.contains(e.target) && !e.target.closest("#qlVideoMoreBtn, #qlPhotoMoreBtn, #edMoreBtn")) {
        overflowMenu.hidden = true;
      }
    });

    // ===== v0.2.6 floating mini-player mute + hover volume =====
    var floatVolume = document.getElementById("qlFloatVolume");
    var floatMuteBtn = document.getElementById("qlFloatMuteBtn");
    var floatVolumeSlider = document.getElementById("qlFloatVolumeSlider");

    function syncMuteUi() {
      var muted = videoEl.muted || videoEl.volume === 0;
      if (muteBtn) muteBtn.innerHTML = '<svg><use href="' + (muted ? "#i-mute" : "#i-vol") + '"/></svg>';
      if (floatMuteBtn) {
        floatMuteBtn.innerHTML = '<svg><use href="' + (muted ? "#i-mute" : "#i-vol") + '"/></svg>';
        floatMuteBtn.setAttribute("aria-pressed", muted ? "true" : "false");
        floatMuteBtn.title = muted ? "소리 켜기 (M)" : "음소거 (M)";
      }
      if (floatVolumeSlider) floatVolumeSlider.value = String(videoEl.muted ? 0 : videoEl.volume);
    }

    function syncFloatVolumeVisibility() {
      if (!floatVolume) return;
      var show = mode === "floating" && !floatingEditing && !overlay.hidden;
      floatVolume.hidden = !show;
      if (show) syncMuteUi();
    }

    if (floatMuteBtn) {
      floatMuteBtn.addEventListener("click", function (e) {
        e.stopPropagation();
        if (videoEl.muted && videoEl.volume === 0) videoEl.volume = 1;
        videoEl.muted = !videoEl.muted;
        syncMuteUi();
      });
      floatMuteBtn.addEventListener("pointerdown", function (e) { e.stopPropagation(); });
    }
    if (floatVolumeSlider) {
      floatVolumeSlider.addEventListener("input", function () {
        var v = Number(floatVolumeSlider.value);
        videoEl.volume = v;
        videoEl.muted = v === 0;
        syncMuteUi();
      });
      floatVolumeSlider.addEventListener("pointerdown", function (e) { e.stopPropagation(); });
    }
    if (floatVolume) floatVolume.addEventListener("pointerdown", function (e) { e.stopPropagation(); });
    videoEl.addEventListener("volumechange", syncMuteUi);

    // ===== v0.2.6 SIMILAR-VIDEO RANDOM SHORTS BAR (full player + floating mini-player) =====
    // The compact ▲/▼ bar shows on every video. Down plays the
    // next reel entry or fetches a random similar (aspect + length) video; Up walks back through
    // the exact clips already watched this session.
    var shortsNav = document.getElementById("qlShortsNav");
    var shortsPrev = document.getElementById("qlShortsPrev");
    var shortsNext = document.getElementById("qlShortsNext");
    var SHORTS_COOLDOWN_MS = 280;
    var SHORTS_DELTA_THRESHOLD = 20;
    var shortsLastNavAt = 0;
    var shortsWheelAccum = 0;
    var shortsPendingAnim = 0;
    var shortsHistory = [];
    var shortsIdx = -1;
    var shortsBusy = false;
    var shortsInternalOpen = false;
    var shortsSeq = 0;

    // The bar shows on any video; the backend picks only same-aspect, similar-length ones.
    function isVideoMedia(media) {
      if (!media) return false;
      return !(media.media_kind === "photo" || String(media.mime_type || "").indexOf("image/") === 0);
    }

    function shortsAvailable() {
      return false;
      if (overlay.hidden || !currentMedia) return false;
      if (mode === "video") return isVideoMedia(currentMedia);
      if (mode === "floating") return !floatingEditing && isVideoMedia(currentMedia);
      return false; // edit modes, photos
    }

    function syncShortsNav() {
      syncFloatVolumeVisibility();
      if (!shortsNav) return;
      var ok = shortsAvailable();
      shortsNav.hidden = !ok;
      if (!ok) return;
      // A video opened from the grid (not by the bar) starts a fresh reel.
      if (!shortsInternalOpen && (shortsIdx < 0 || !shortsHistory[shortsIdx] || shortsHistory[shortsIdx].id !== currentMedia.id)) {
        shortsHistory = [currentMedia];
        shortsIdx = 0;
      }
      shortsPrev.disabled = false;
      shortsNext.disabled = false;
      shortsSchedulePrefetch();
    }

    function playShortsAnim() {
      var dir = shortsPendingAnim;
      shortsPendingAnim = 0;
      if (!dir) return;
      var cls = dir > 0 ? "ql-shorts-anim-next" : "ql-shorts-anim-prev";
      videoStage.classList.remove("ql-shorts-anim-next", "ql-shorts-anim-prev");
      void videoStage.offsetWidth;
      videoStage.classList.add(cls);
      setTimeout(function () { videoStage.classList.remove(cls); }, 200);
    }

    /** Swap the playing video in floating mode without touching the mini-player box. */
    function swapFloatingVideo(media) {
      currentMedia = media;
      useProxy = Boolean(media.has_proxy);
      zoom = { scale: 1, tx: 0, ty: 0, dragging: false, startX: 0, startY: 0 };
      if (floatTitle) floatTitle.textContent = media.title || "";
      if (videoTitle) videoTitle.textContent = media.title || "";
      if (videoDownload) videoDownload.href = media.download_url || ("/api/media/" + encodeURIComponent(media.id) + "/download");
      updateQualityBtn();
      var srcUrl = (useProxy && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.canonicalProxyUrl ? window.VP_MEDIA_CACHE.canonicalProxyUrl(media.stream_url, media.thumb_rev) : (media.stream_url + (useProxy ? "?quality=proxy" : "?quality=original") + (media.thumb_rev ? ((useProxy ? "&" : "&") + "v=" + encodeURIComponent(media.thumb_rev)) : "")));
      var keepRate = videoEl.playbackRate;
      var keepVolume = videoEl.volume;
      var keepMuted = videoEl.muted;
      videoEl.src = srcUrl;
      videoEl.playbackRate = keepRate;
      videoEl.volume = keepVolume;
      videoEl.muted = keepMuted;
      videoEl.play().catch(function () {});
      // Intentionally no applyFloatRect()/enterFloatingMode(): left/top/width/height stay as the user left them.
    }

    function shortsPlay(media, dir) {
      shortsPendingAnim = dir;
      shortsInternalOpen = true;
      try {
        if (mode === "floating") swapFloatingVideo(media);
        else {
          var keepRate = videoEl.playbackRate;
          var keepVolume = videoEl.volume;
          var keepMuted = videoEl.muted;
          var keepSpeedIdx = speedIdx;
          openVideo(media, {});
          videoEl.playbackRate = keepRate;
          videoEl.volume = keepVolume;
          videoEl.muted = keepMuted;
          speedIdx = keepSpeedIdx;
          if (speedBtn) speedBtn.textContent = keepRate + "x";
        }
      } finally {
        shortsInternalOpen = false;
      }
      syncShortsNav();
      playShortsAnim();
    }

    function fetchRandomSimilar(excludeIds) {
      // Temporary studio previews are not library items, so skip the similar-media lookup (avoids 404).
      if (!currentMedia || String(currentMedia.id || "").indexOf("studio-preview-") === 0) {
        return Promise.resolve({ item: null });
      }
      var params = new URLSearchParams();
      if (excludeIds.length) params.set("exclude_ids", excludeIds.slice(0, 100).join(","));
      var cid = typeof hooks.getActiveCollectionId === "function" ? hooks.getActiveCollectionId() : null;
      params.set("media_id", currentMedia.id);
      var url = "/api/v1/media/random-similar?" + params.toString();
      var session = captureQlSession();
      function get(u) {
        return fetch(u, { credentials: "same-origin" }).then(function (r) {
          if (!session() || r.status === 404) return { item: null };
          if (!r.ok) throw new Error("random similar failed");
          return r.json();
        }).then(function (res) {
          if (!session()) return { item: null };
          return res;
        }).catch(function (err) {
          if (!session()) return { item: null };
          throw err;
        });
      }
      if (!cid) return get(url);
      // Inside a collection, stay within it (folder-like behavior).
      return get(url + "&collection_id=" + encodeURIComponent(cid));
    }

    // Prefetch one next random similar video so Down feels instant.
    var shortsPrefetch = null; // { anchorId, promise, media }

    function shortsPrefetchNext() {
      if (!shortsAvailable() || !currentMedia) return;
      if (shortsIdx < shortsHistory.length - 1) return; // next is already in history
      var anchorId = currentMedia.id;
      if (shortsPrefetch && shortsPrefetch.anchorId === anchorId) return;
      var exclude = [anchorId];
      shortsHistory.forEach(function (m) { if (exclude.indexOf(m.id) === -1) exclude.push(m.id); });
      var entry = { anchorId: anchorId, media: null, done: false };
      entry.promise = fetchRandomSimilar(exclude).then(function (res) {
        entry.done = true;
        entry.media = res && res.item ? res.item : null;
        return entry.media;
      }).catch(function () { entry.done = true; return null; });
      shortsPrefetch = entry;
    }

    function shortsSchedulePrefetch() {
      setTimeout(shortsPrefetchNext, 120);
    }

    function shortsStep(dir) {
      if (!shortsAvailable() || shortsBusy) return;
      if (dir > 0 && shortsIdx < shortsHistory.length - 1) {
        shortsIdx += 1;
        shortsPlay(shortsHistory[shortsIdx], dir);
        shortsSchedulePrefetch();
        return;
      }
      if (dir > 0 && shortsPrefetch && shortsPrefetch.anchorId === currentMedia.id && shortsPrefetch.done && shortsPrefetch.media) {
        var ready = shortsPrefetch.media;
        shortsPrefetch = null;
        shortsHistory.push(ready);
        shortsIdx = shortsHistory.length - 1;
        shortsPlay(ready, dir);
        shortsSchedulePrefetch();
        return;
      }
      if (dir < 0 && shortsIdx > 0) {
        shortsIdx -= 1;
        shortsPlay(shortsHistory[shortsIdx], dir);
        shortsSchedulePrefetch();
        return;
      }
      var seq = ++shortsSeq;
      var session = captureQlSession();
      var anchorId = currentMedia.id;
      var exclude = [anchorId];
      shortsHistory.forEach(function (m) { if (exclude.indexOf(m.id) === -1) exclude.push(m.id); });
      shortsBusy = true;
      fetchRandomSimilar(exclude).then(function (res) {
        if (!session()) return;
        shortsBusy = false;
        if (seq !== shortsSeq || !shortsAvailable() || !currentMedia || currentMedia.id !== anchorId) return;
        var media = res && res.item;
        if (!media) {
          if (typeof hooks.onToast === "function") hooks.onToast("비슷한 비율·길이의 다른 영상이 없습니다");
          return;
        }
        if (dir > 0) {
          shortsHistory.push(media);
          shortsIdx = shortsHistory.length - 1;
        } else {
          shortsHistory.unshift(media);
          shortsIdx = 0;
        }
        shortsPlay(media, dir);
        shortsSchedulePrefetch();
      }).catch(function () {
        if (session()) shortsBusy = false;
      });
    }

    if (shortsPrev) shortsPrev.addEventListener("click", function (e) { e.stopPropagation(); shortsStep(-1); });
    if (shortsNext) shortsNext.addEventListener("click", function (e) { e.stopPropagation(); shortsStep(1); });

    // Wheel switches videos ONLY while the pointer is over the bar.
    if (shortsNav) {
      shortsNav.addEventListener("wheel", function (e) {
        if (!shortsAvailable()) return;
        e.preventDefault();
        e.stopPropagation();
        var now = performance.now();
        if (now - shortsLastNavAt < SHORTS_COOLDOWN_MS) {
          shortsWheelAccum = 0;
          return;
        }
        var d = e.deltaY;
        if (e.deltaMode === 1) d *= 16;
        if ((d > 0) !== (shortsWheelAccum > 0)) shortsWheelAccum = 0;
        shortsWheelAccum += d;
        if (Math.abs(shortsWheelAccum) < SHORTS_DELTA_THRESHOLD) return;
        var dir = shortsWheelAccum > 0 ? 1 : -1;
        shortsWheelAccum = 0;
        shortsLastNavAt = now;
        shortsStep(dir);
      }, { passive: false });
      // Keep bar clicks/drags from starting mini-player drags or toggling playback.
      shortsNav.addEventListener("pointerdown", function (e) { e.stopPropagation(); });
      shortsNav.addEventListener("dblclick", function (e) { e.stopPropagation(); });
    }

    document.addEventListener("keydown", function (e) {
      if (!mode || mode === "floating") return;
      var tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "textarea" || tag === "select" || (e.target && e.target.isContentEditable)) {
        if (e.key === "Escape") e.target.blur();
        return;
      }
      if ((e.key === "i" || e.key === "I") && !e.ctrlKey && !e.metaKey && !e.altKey && (mode === "photo" || mode === "video")) {
        e.preventDefault();
        openInfoDrawer();
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        if (!overflowMenu.hidden || !notesDrawer.hidden || !framesDrawer.hidden || (infoDrawer && !infoDrawer.hidden)) {
          closePopovers();
          return;
        }
        if (mode === "editor" || mode === "photo-edit") {
          requestExitCurrentEdit();
        } else {
          closeCompletely();
        }
        return;
      }
      if (mode === "photo") {
        if (e.key === "ArrowLeft" && photoItems.length > 1) { resetPhotoEditState(); photoIdx = (photoIdx - 1 + photoItems.length) % photoItems.length; renderPhoto(); }
        else if (e.key === "ArrowRight" && photoItems.length > 1) { resetPhotoEditState(); photoIdx = (photoIdx + 1) % photoItems.length; renderPhoto(); }
      } else if (mode === "video") {
        if (e.key === "ArrowLeft") { e.preventDefault(); stepLibraryMedia(-1); }
        else if (e.key === "ArrowRight") { e.preventDefault(); stepLibraryMedia(1); }
        else if (e.key === " ") { e.preventDefault(); togglePlay(); }
        else if (e.key.toLowerCase() === "m") { videoEl.muted = !videoEl.muted; }
        else if ((e.shiftKey || e.ctrlKey) && e.key.toLowerCase() === "s") { e.preventDefault(); captureCurrentFrame(); }
      } else if (mode === "editor") {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "z") {
          e.preventDefault();
          if (e.shiftKey) {
            if (typeof redoVideoEdit === "function") redoVideoEdit();
          } else {
            if (typeof undoVideoEdit === "function") undoVideoEdit();
          }
        } else if (e.key === " ") { e.preventDefault(); togglePlay(); }
        else if (e.key.toLowerCase() === "m") { videoEl.muted = !videoEl.muted; }
        else if ((e.shiftKey || e.ctrlKey) && e.key.toLowerCase() === "s") { e.preventDefault(); captureCurrentFrame(); }
        else if (e.key.toLowerCase() === "i") { pushUndo(); editState.trimStart = videoEl.currentTime || 0; syncEditUi(); }
        else if (e.key.toLowerCase() === "o") { pushUndo(); editState.trimEnd = videoEl.currentTime || 0; syncEditUi(); }
      }
    });

    renderMinDock();

    return {
      openPhoto: openPhoto,
      openVaultPhoto: openVaultPhoto,
      openVideo: openVideo,
      restoreDraft: restoreMinimizedEdit,
      removeMinimized: removeMinimizedEdit,
      minimizeCurrentEdit: minimizeCurrentEdit,
      close: closeCompletely,
      getMode: function () { return mode; },
      getMinimizedCount: function () { return minimizedEdits.length; },
      bindUser: bindDockUser,
      clearSession: clearDockSession,
      listenOnceForSession: listenOnceForSession,
      closeInlineEdit: function () { if (inlineEdit) closeCompletely(); },
      computeLockedCropBox: computeLockedCropBox,
      getPreloadMode: function () { return preloadMode; },
      setPreloadMode: function (m) { if (VALID_PRELOAD_MODES[m]) preloadMode = m; return preloadMode; },
    };
  }

  window.VP_QUICKLOOK = {
    create: createQuickLook,
    computeLockedCropBox: computeLockedCropBox,
  };
})();


