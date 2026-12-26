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

  function createQuickLook(hooks) {
    var overlay = document.getElementById("quickLookOverlay");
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
    var bufferingEl = document.getElementById("qlVideoBuffering");
    var videoTitle = document.getElementById("qlVideoTitle");
    var videoMeta = document.getElementById("qlVideoMeta");
    var qualityBtn = document.getElementById("qlQualityBtn");
    var floatBtn = document.getElementById("qlFloatBtn");
    var enterEditBtn = document.getElementById("qlEnterEditBtn");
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
    var edSaveModeBtn = document.getElementById("edSaveModeBtn");
    var edMoreBtn = document.getElementById("edMoreBtn");
    var edMinBtn = document.getElementById("edMinBtn");
    var edExportBtn = document.getElementById("edExportBtn");
    var edPlayBtn = document.getElementById("edPlayBtn");
    var edCurTime = document.getElementById("edCurTime");
    var edTrimTrack = document.getElementById("edTrimTrack");
    var edTrimRange = document.getElementById("edTrimRange");
    var edTrimPlayhead = document.getElementById("edTrimPlayhead");
    var edTrimStartHandle = document.getElementById("edTrimStartHandle");
    var edTrimEndHandle = document.getElementById("edTrimEndHandle");
    var edRangeMeta = document.getElementById("edRangeMeta");
    var edStateSummary = document.getElementById("edStateSummary");
    var edCropOverlay = document.getElementById("edCropOverlay");
    var edCropBox = document.getElementById("edCropBox");

    // Floating mini-player chrome
    var floatChrome = document.getElementById("qlFloatChrome");
    var floatTitle = document.getElementById("qlFloatTitle");
    var floatPlayBtn = document.getElementById("qlFloatPlayBtn");
    var floatExpandBtn = document.getElementById("qlFloatExpandBtn");
    var floatCloseBtn = document.getElementById("qlFloatCloseBtn");

    // Drawers & overflow menu & dock
    var drawerBackdrop = document.getElementById("qlDrawerBackdrop");
    var notesDrawer = document.getElementById("qlNotesDrawer");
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

    // Ultra-minimal floating Crop Aspect Ratio pill inside edCropOverlay
    var cropAspectPill = document.createElement("div");
    cropAspectPill.className = "glass-pill";
    cropAspectPill.id = "edCropAspectBar";
    cropAspectPill.style.cssText = "position:absolute;bottom:92px;left:50%;transform:translateX(-50%);z-index:11;padding:4px 8px;gap:3px;";
    CROP_RATIOS.forEach(function (r) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "ql-txt-btn" + (r.id === "free" ? " active" : "");
      b.setAttribute("data-crop-aspect", r.id);
      b.textContent = r.label;
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        applyCropAspect(r.id);
      });
      cropAspectPill.appendChild(b);
    });
    if (edCropOverlay) edCropOverlay.appendChild(cropAspectPill);

    var mode = null; // null | "photo" | "video" | "editor" | "floating"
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
      return {
        userId: String(userId),
        mediaId: s.mediaId,
        title: s.title || "편집 중",
        thumbUrl: s.thumbUrl || "",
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
    function clearDockSession() {
      removeAllMinimizedKeys();
      dockUserId = null;
      minimizedEdits = [];
      dockExpanded = false;
      closeCompletely();
      renderMinDock();
      if (minDock) minDock.textContent = "";
    }

    function closePopovers() {
      if (overflowMenu) overflowMenu.hidden = true;
      if (drawerBackdrop) drawerBackdrop.hidden = true;
      if (notesDrawer) notesDrawer.hidden = true;
      if (framesDrawer) framesDrawer.hidden = true;
      if (notesBtn) notesBtn.classList.remove("active");
      if (framesBtn) framesBtn.classList.remove("active");
    }

    function setIdleAutoFade() {
      clearTimeout(idleTimer);
      if (videoStage) videoStage.classList.remove("ql-idle-hide");
      if (mode !== "video" || videoEl.paused || !notesDrawer.hidden || !framesDrawer.hidden || !overflowMenu.hidden) {
        return;
      }
      idleTimer = setTimeout(function () {
        if (mode === "video" && !videoEl.paused && notesDrawer.hidden && framesDrawer.hidden && overflowMenu.hidden) {
          videoStage.classList.add("ql-idle-hide");
        }
      }, 2500);
    }

    function applyZoomTransform(targetEl, extraTransform) {
      if (!targetEl) return;
      var t = "translate(" + zoom.tx.toFixed(1) + "px, " + zoom.ty.toFixed(1) + "px) scale(" + zoom.scale.toFixed(3) + ")";
      if (extraTransform) t += " " + extraTransform;
      targetEl.style.transform = t;
      var pct = Math.round(zoom.scale * 100) + "%";
      if (photoZoomReset) photoZoomReset.textContent = pct;
      if (vZoomReset) vZoomReset.textContent = pct;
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
      viewportEl.addEventListener("wheel", function (e) {
        if (!isEnabled() || e.ctrlKey || e.metaKey) return;
        e.preventDefault();
        var factor = e.deltaY < 0 ? 1.16 : (1 / 1.16);
        zoomAtPoint(viewportEl, getTarget(), zoom.scale * factor, e.clientX, e.clientY, getExtra());
      }, { passive: false });

      viewportEl.addEventListener("dblclick", function (e) {
        if (!isEnabled()) return;
        if (zoom.scale > 1.05) resetZoom();
        else zoomAtPoint(viewportEl, getTarget(), 2.2, e.clientX, e.clientY, getExtra());
      });

      viewportEl.addEventListener("pointerdown", function (e) {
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

    function buildEditTransform() {
      var parts = [];
      if (editState.rotate % 360) parts.push("rotate(" + (editState.rotate % 360) + "deg)");
      if (editState.flipH || editState.flipV) {
        parts.push("scale(" + (editState.flipH ? -1 : 1) + ", " + (editState.flipV ? -1 : 1) + ")");
      }
      return parts.join(" ");
    }

    function applyVideoEditTransform() {
      applyZoomTransform(videoEl, mode === "editor" ? buildEditTransform() : "");
      if (mode === "editor") videoEl.muted = !!editState.mute;
    }

    function detachVideo() {
      try { videoEl.pause(); } catch (_e) {}
      videoEl.removeAttribute("src");
      try { videoEl.load(); } catch (_e) {}
    }

    function setVideoUiMode(isEditor) {
      videoStage.querySelectorAll(".play-only").forEach(function (el) { el.hidden = isEditor; });
      videoStage.querySelectorAll(".edit-only").forEach(function (el) { el.hidden = !isEditor; });
      if (edToolsBar) edToolsBar.hidden = !isEditor;
      if (edCropOverlay) edCropOverlay.hidden = !(isEditor && cropActive);
      if (isEditor) {
        videoStage.classList.remove("ql-idle-hide");
        clearTimeout(idleTimer);
      } else {
        cropActive = false;
        setIdleAutoFade();
      }
      syncEditUi();
    }

    function openPhoto(items, startIndex) {
      if (mode === "floating") closeCompletely();
      photoItems = items || [];
      if (!photoItems.length) return;
      photoIdx = clamp(startIndex || 0, 0, photoItems.length - 1);
      mode = "photo";
      photoRot = 0;
      closePopovers();
      overlay.classList.remove("floating-mode");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      photoStage.hidden = false;
      videoStage.hidden = true;
      overlay.hidden = false;
      renderPhoto();
    }

    function renderPhoto() {
      var item = photoItems[photoIdx];
      if (!item) return;
      photoRot = 0;
      resetZoom();
      photoImg.src = item.url || item.image_url;
      photoTitle.textContent = item.title || item.media_title || "추출한 프레임";
      photoMeta.textContent = item.at_sec !== undefined ? ("@ " + fmtSec(item.at_sec)) : "";
      photoCounter.textContent = (photoIdx + 1) + " / " + photoItems.length;
      if (photoDownload) photoDownload.href = (item.url || item.image_url) + "?download=1";
      photoPrev.disabled = photoItems.length <= 1;
      photoNext.disabled = photoItems.length <= 1;
    }

    function openVideo(media, opts) {
      opts = opts || {};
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

      videoTitle.textContent = media.title || "";
      var resLabel = media.height >= 2160 ? "4K" : (media.height >= 1080 ? "1080p" : (media.height ? media.height + "p" : ""));
      videoMeta.textContent = [resLabel, fmtSec(media.duration_sec)].filter(Boolean).join(" · ");
      if (videoDownload) videoDownload.href = media.download_url || ("/api/media/" + encodeURIComponent(media.id) + "/download");
      updateQualityBtn();

      var srcUrl = media.stream_url + (useProxy ? "?quality=proxy" : "?quality=original");
      if (videoEl.getAttribute("src") !== srcUrl) {
        videoEl.src = srcUrl;
      }
      videoEl.playbackRate = 1.0;
      if (speedBtn) speedBtn.textContent = "1.0x";

      if (opts.enterEdit) {
        mode = "editor";
        editState = opts.editState ? Object.assign(defaultEditState(media.duration_sec), opts.editState) : defaultEditState(media.duration_sec);
        editUndoStack = [];
        cropActive = Boolean(editState.crop);
        setVideoUiMode(true);
        if (opts.currentTime) {
          videoEl.addEventListener("loadedmetadata", function onMeta() {
            videoEl.removeEventListener("loadedmetadata", onMeta);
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
    }

    function updateQualityBtn() {
      if (!qualityBtn || !currentMedia) return;
      qualityBtn.textContent = useProxy ? "720p" : "원본";
      qualityBtn.disabled = !currentMedia.has_proxy;
      qualityBtn.style.opacity = currentMedia.has_proxy ? "1" : "0.55";
    }

    function closeCompletely() {
      closePopovers();
      clearTimeout(idleTimer);
      detachVideo();
      overlay.hidden = true;
      overlay.classList.remove("floating-mode");
      sheet.classList.remove("minimizing");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      photoStage.hidden = true;
      videoStage.hidden = true;
      mode = null;
      currentMedia = null;
      cropActive = false;
    }

    // ===== UNIFIED FLOATING / RESIZABLE ASPECT-LOCKED MINI-PLAYER =====
    function enterFloatingMode() {
      if (mode !== "video" || !currentMedia) return;
      closePopovers();
      clearTimeout(idleTimer);
      resetZoom();
      mode = "floating";

      var vw = videoEl.videoWidth || currentMedia.width || 16;
      var vh = videoEl.videoHeight || currentMedia.height || 9;
      var ratio = Math.max(0.4, Math.min(2.5, vw / Math.max(1, vh)));
      var w = ratio < 1 ? 230 : 380;
      var h = Math.round(w / ratio);
      floatRect = {
        left: Math.max(24, window.innerWidth - w - 32),
        top: Math.max(72, window.innerHeight - h - 120),
        width: w,
        height: h,
        ratio: ratio,
      };
      overlay.classList.add("floating-mode");
      floatChrome.hidden = false;
      if (floatTitle) floatTitle.textContent = currentMedia.title || "";
      applyFloatRect();
      syncPlayIcons();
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
      mode = "video";
      overlay.classList.remove("floating-mode");
      sheet.style.cssText = "";
      floatChrome.hidden = true;
      setVideoUiMode(false);
      setIdleAutoFade();
    }

    (function bindFloatingDragResize() {
      var dragState = null;
      sheet.addEventListener("pointerdown", function (e) {
        if (mode !== "floating") return;
        if (e.target.closest && e.target.closest("button")) return;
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
          var maxW = Math.min(760, window.innerWidth - 32);
          var minW = o.ratio < 1 ? 160 : 240;
          var nextW = clamp(o.width + deltaW, minW, maxW);
          var nextH = nextW / o.ratio;
          if (nextH > window.innerHeight - 40) {
            nextH = window.innerHeight - 40;
            nextW = nextH * o.ratio;
          }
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
    function minimizeCurrentEdit() {
      if (mode !== "editor" || !currentMedia) return;
      var dur = videoEl.duration || currentMedia.duration_sec || 0;
      var snap = {
        mediaId: currentMedia.id,
        title: currentMedia.title || "편집 중",
        thumbUrl: currentMedia.thumb_url + (currentMedia.thumb_rev ? ("?r=" + encodeURIComponent(currentMedia.thumb_rev)) : ""),
        currentTime: videoEl.currentTime || 0,
        editState: JSON.parse(JSON.stringify(editState)),
        summary: summarizeEdit(editState, dur),
        savedAt: new Date().toISOString(),
      };
      snap = minimalSnapshot(snap, dockUserId);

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
      }, 220);
    }

    function removeMinimizedEdit(mediaId) {
      minimizedEdits = minimizedEdits.filter(function (s) { return s.mediaId !== mediaId; });
      saveMinimizedEdits();
      renderMinDock();
    }

    function restoreMinimizedEdit(snap) {
      removeMinimizedEdit(snap.mediaId);
      if (typeof hooks.onClearDraft === "function") hooks.onClearDraft(snap.mediaId);
      var openWith = function (m) {
        openVideo(m, { enterEdit: true, editState: snap.editState, currentTime: snap.currentTime || 0 });
      };
      // Snapshots no longer carry the media object; always fetch fresh metadata.
      window.VP_API.getMedia(snap.mediaId).then(openWith).catch(function () {
        if (typeof hooks.onToast === "function") hooks.onToast("영상을 불러오지 못했습니다", true);
      });
    }

    function renderMinDock() {
      if (!minDock) return;
      minDock.textContent = "";
      if (!minimizedEdits.length) return;

      var visible = dockExpanded ? minimizedEdits : minimizedEdits.slice(0, MIN_DOCK_VISIBLE);
      var hiddenCount = minimizedEdits.length - visible.length;

      if (hiddenCount > 0) {
        var moreBtn = document.createElement("button");
        moreBtn.type = "button";
        moreBtn.className = "min-more-pill";
        moreBtn.textContent = "+" + hiddenCount + "개 더";
        moreBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          dockExpanded = true;
          renderMinDock();
        });
        minDock.appendChild(moreBtn);
      }

      visible.forEach(function (snap) {
        var pill = document.createElement("div");
        pill.className = "min-pill";
        pill.setAttribute("data-min-media", snap.mediaId);

        var img = document.createElement("img");
        img.className = "min-pill-thumb";
        img.src = snap.thumbUrl || "";
        img.alt = "";
        pill.appendChild(img);

        var info = document.createElement("div");
        info.className = "min-pill-info";
        var t = document.createElement("span");
        t.className = "min-pill-title";
        t.textContent = snap.title;
        var st = document.createElement("span");
        st.className = "min-pill-status";
        st.textContent = "편집 중 · " + snap.summary;
        info.appendChild(t);
        info.appendChild(st);
        pill.appendChild(info);

        var closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "min-pill-close";
        closeBtn.title = "편집 닫기";
        closeBtn.innerHTML = '<svg><use href="#i-x"/></svg>';
        closeBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          removeMinimizedEdit(snap.mediaId);
        });
        pill.appendChild(closeBtn);

        pill.addEventListener("click", function () {
          restoreMinimizedEdit(snap);
        });
        minDock.appendChild(pill);
      });
    }

    document.addEventListener("click", function (e) {
      if (dockExpanded && minDock && !minDock.contains(e.target)) {
        dockExpanded = false;
        renderMinDock();
      }
    });

    // ===== IN-PLACE EDITOR LOGIC =====
    function pushUndo() {
      editUndoStack.push(JSON.parse(JSON.stringify(editState)));
      if (editUndoStack.length > 30) editUndoStack.shift();
    }

    function syncEditUi() {
      if (edToolFlipH) edToolFlipH.classList.toggle("active", !!editState.flipH);
      if (edToolFlipV) edToolFlipV.classList.toggle("active", !!editState.flipV);
      if (edToolMute) edToolMute.classList.toggle("active", !!editState.mute);
      if (edToolCrop) edToolCrop.classList.toggle("active", cropActive || !!editState.crop);
      if (edQualityBtn) {
        edQualityBtn.textContent = editState.quality === "high" ? "고화질" : (editState.quality === "balanced" ? "균형" : "원본");
      }
      if (edSaveModeBtn) {
        edSaveModeBtn.textContent = editState.saveMode === "replace" ? "덮어쓰기" : "사본";
      }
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
      if (cropActive) renderCropBox();
    }

    function updateTrimVisuals() {
      var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 1;
      var sPct = clamp((editState.trimStart / dur) * 100, 0, 100);
      var ePct = clamp(((editState.trimEnd || dur) / dur) * 100, 0, 100);
      var pPct = clamp(((videoEl.currentTime || 0) / dur) * 100, 0, 100);
      if (edTrimRange) {
        edTrimRange.style.left = sPct + "%";
        edTrimRange.style.width = Math.max(0, ePct - sPct) + "%";
      }
      if (edTrimStartHandle) edTrimStartHandle.style.left = sPct + "%";
      if (edTrimEndHandle) edTrimEndHandle.style.left = ePct + "%";
      if (edTrimPlayhead) edTrimPlayhead.style.left = pPct + "%";
    }

    function getCropRatioValue(id) {
      for (var i = 0; i < CROP_RATIOS.length; i++) {
        if (CROP_RATIOS[i].id === id) return CROP_RATIOS[i].ratio;
      }
      return null;
    }

    function getVideoRenderBounds() {
      var vpRect = videoViewport.getBoundingClientRect();
      var vw = videoEl.videoWidth || (currentMedia && currentMedia.width) || 16;
      var vh = videoEl.videoHeight || (currentMedia && currentMedia.height) || 9;
      var vr = vw / Math.max(1, vh);
      var pr = vpRect.width / Math.max(1, vpRect.height);
      var rw, rh;
      if (vr > pr) {
        rw = vpRect.width;
        rh = rw / vr;
      } else {
        rh = vpRect.height;
        rw = rh * vr;
      }
      // The <video> fills the viewport (object-fit: contain), so its element box is
      // NOT the picture. At 90/270 the picture turns around the element centre and
      // its on-screen width/height swap; crop coordinates are normalized to that
      // rotated picture because the backend crops AFTER rotate/flip.
      var rot = mode === "editor" ? ((editState.rotate % 360) + 360) % 360 : 0;
      if (rot === 90 || rot === 270) {
        var swap = rw;
        rw = rh;
        rh = swap;
      }
      return {
        offsetX: (vpRect.width - rw) / 2,
        offsetY: (vpRect.height - rh) / 2,
        width: Math.max(64, rw),
        height: Math.max(64, rh),
      };
    }

    /** Re-fit a ratio-locked crop to the current picture bounds, keeping its centre. */
    function refitLockedCrop() {
      var ratio = getCropRatioValue(editState.cropAspect);
      if (!ratio || !editState.crop) return;
      var b = getVideoRenderBounds();
      var c = editState.crop;
      var cx = (c.x + c.w / 2) * b.width;
      var cy = (c.y + c.h / 2) * b.height;
      var w = c.w * b.width;
      var h = w / ratio;
      if (h > b.height) {
        h = b.height;
        w = h * ratio;
      }
      if (w > b.width) {
        w = b.width;
        h = w / ratio;
      }
      var left = clamp(cx - w / 2, 0, b.width - w);
      var top = clamp(cy - h / 2, 0, b.height - h);
      editState.crop = { x: left / b.width, y: top / b.height, w: w / b.width, h: h / b.height };
    }

    function applyCropAspect(aspectId) {
      pushUndo();
      editState.cropAspect = aspectId;
      var b = getVideoRenderBounds();
      var ratio = getCropRatioValue(aspectId);
      if (!ratio) {
        if (!editState.crop) editState.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
      } else {
        var w = b.width * 0.82;
        var h = w / ratio;
        if (h > b.height * 0.82) {
          h = b.height * 0.82;
          w = h * ratio;
        }
        editState.crop = {
          x: clamp(((b.width - w) / 2) / b.width, 0, 1),
          y: clamp(((b.height - h) / 2) / b.height, 0, 1),
          w: clamp(w / b.width, 0.05, 1),
          h: clamp(h / b.height, 0.05, 1),
        };
      }
      cropAspectPill.querySelectorAll("[data-crop-aspect]").forEach(function (btn) {
        btn.classList.toggle("active", btn.getAttribute("data-crop-aspect") === aspectId);
      });
      renderCropBox();
      syncEditUi();
    }

    function renderCropBox() {
      if (!edCropOverlay || !edCropBox || !cropActive) return;
      if (!editState.crop) editState.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
      var b = getVideoRenderBounds();
      edCropBox.style.left = (b.offsetX + editState.crop.x * b.width).toFixed(1) + "px";
      edCropBox.style.top = (b.offsetY + editState.crop.y * b.height).toFixed(1) + "px";
      edCropBox.style.width = (editState.crop.w * b.width).toFixed(1) + "px";
      edCropBox.style.height = (editState.crop.h * b.height).toFixed(1) + "px";
    }

    (function bindCropDrag() {
      if (!edCropBox) return;
      var drag = null;
      edCropBox.addEventListener("pointerdown", function (e) {
        if (!cropActive || !editState.crop) return;
        e.stopPropagation();
        e.preventDefault();
        var b = getVideoRenderBounds();
        var hEl = e.target.closest ? e.target.closest(".crop-h") : null;
        pushUndo();
        drag = {
          handle: hEl ? hEl.getAttribute("data-handle") : "move",
          startX: e.clientX,
          startY: e.clientY,
          bounds: b,
          startBox: {
            left: editState.crop.x * b.width,
            top: editState.crop.y * b.height,
            width: editState.crop.w * b.width,
            height: editState.crop.h * b.height,
          },
        };
        edCropBox.setPointerCapture(e.pointerId);
      });

      edCropBox.addEventListener("pointermove", function (e) {
        if (!drag) return;
        var dx = e.clientX - drag.startX;
        var dy = e.clientY - drag.startY;
        var b = drag.bounds;
        var next;
        if (drag.handle === "move") {
          next = {
            left: clamp(drag.startBox.left + dx, 0, b.width - drag.startBox.width),
            top: clamp(drag.startBox.top + dy, 0, b.height - drag.startBox.height),
            width: drag.startBox.width,
            height: drag.startBox.height,
          };
        } else {
          var ratio = getCropRatioValue(editState.cropAspect);
          next = computeLockedCropBox(drag.startBox, drag.handle, dx, dy, b.width, b.height, ratio);
        }
        editState.crop = {
          x: clamp(next.left / b.width, 0, 0.95),
          y: clamp(next.top / b.height, 0, 0.95),
          w: clamp(next.width / b.width, 0.05, 1),
          h: clamp(next.height / b.height, 0.05, 1),
        };
        renderCropBox();
      });

      function endCrop() { drag = null; syncEditUi(); }
      edCropBox.addEventListener("pointerup", endCrop);
      edCropBox.addEventListener("pointercancel", endCrop);
    })();

    (function bindTrimDrag() {
      function startHandle(which, e) {
        e.stopPropagation();
        e.preventDefault();
        pushUndo();
        var rect = edTrimTrack.getBoundingClientRect();
        var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 1;
        function onMove(ev) {
          var frac = clamp((ev.clientX - rect.left) / Math.max(1, rect.width), 0, 1);
          var sec = frac * dur;
          if (which === "start") {
            editState.trimStart = clamp(sec, 0, Math.max(0, editState.trimEnd - 0.2));
            videoEl.currentTime = editState.trimStart;
          } else {
            editState.trimEnd = clamp(sec, Math.min(dur, editState.trimStart + 0.2), dur);
            videoEl.currentTime = editState.trimEnd;
          }
          syncEditUi();
        }
        function onUp() {
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
        }
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
      }
      if (edTrimStartHandle) edTrimStartHandle.addEventListener("pointerdown", function (e) { startHandle("start", e); });
      if (edTrimEndHandle) edTrimEndHandle.addEventListener("pointerdown", function (e) { startHandle("end", e); });
      if (edTrimTrack) {
        edTrimTrack.addEventListener("click", function (e) {
          if (e.target === edTrimStartHandle || e.target === edTrimEndHandle) return;
          var rect = edTrimTrack.getBoundingClientRect();
          var dur = videoEl.duration || (currentMedia && currentMedia.duration_sec) || 0;
          if (dur > 0) {
            videoEl.currentTime = clamp((e.clientX - rect.left) / Math.max(1, rect.width), 0, 1) * dur;
          }
        });
      }
    })();

    function submitExport() {
      if (!currentMedia) return;
      var mediaId = currentMedia.id;
      var dur = videoEl.duration || currentMedia.duration_sec || 0;
      var payload = {
        rotate: editState.rotate % 360,
        flip_h: !!editState.flipH,
        flip_v: !!editState.flipV,
        mute: !!editState.mute,
        quality: editState.quality || "original",
        save_mode: editState.saveMode || "copy",
        trim_mode: "accurate",
      };
      if (dur > 0 && (editState.trimStart > 0.05 || (editState.trimEnd > 0 && editState.trimEnd < dur - 0.05))) {
        payload.trim_start = Number(editState.trimStart.toFixed(3));
        payload.trim_end = Number(editState.trimEnd.toFixed(3));
      }
      if (editState.crop) {
        payload.crop = {
          x: Number(editState.crop.x.toFixed(4)),
          y: Number(editState.crop.y.toFixed(4)),
          w: Number(editState.crop.w.toFixed(4)),
          h: Number(editState.crop.h.toFixed(4)),
        };
      }
      edExportBtn.disabled = true;
      window.VP_API.createEditJob(mediaId, payload).then(function (job) {
        removeMinimizedEdit(mediaId);
        if (typeof hooks.onClearDraft === "function") hooks.onClearDraft(mediaId);
        if (typeof hooks.onEditSubmitted === "function") hooks.onEditSubmitted(job);
        if (typeof hooks.onToast === "function") hooks.onToast("편집 내보내기 작업이 시작되었습니다");
        closeCompletely();
      }).catch(function (err) {
        if (typeof hooks.onToast === "function") hooks.onToast(err.message || "편집 요청 실패", true);
      }).finally(function () {
        edExportBtn.disabled = false;
      });
    }

    // ===== SEPARATE NOTES & FRAMES DRAWERS (Optimistic UI) =====
    var currentNotes = [];
    var currentFrames = [];

    function openNotesDrawer() {
      if (!currentMedia) return;
      var wasOpen = !notesDrawer.hidden;
      closePopovers();
      if (wasOpen) return;
      drawerBackdrop.hidden = false;
      notesDrawer.hidden = false;
      notesBtn.classList.add("active");
      noteAtBadge.textContent = "@ " + fmtSec(videoEl.currentTime || 0);
      window.VP_API.listComments(currentMedia.id).then(function (res) {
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
        del.className = "ql-ico tiny";
        del.title = "메모 삭제";
        del.innerHTML = '<svg><use href="#i-x"/></svg>';
        del.addEventListener("click", function () {
          var prev = currentNotes.slice();
          currentNotes = currentNotes.filter(function (x) { return x.id !== n.id; });
          renderNotes();
          window.VP_API.deleteComment(currentMedia.id, n.id).catch(function (err) {
            currentNotes = prev;
            renderNotes();
            if (typeof hooks.onToast === "function") hooks.onToast(err.message || "메모 삭제 실패", true);
          });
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
        window.VP_API.createComment(currentMedia.id, text, atSec).then(function (saved) {
          currentNotes = currentNotes.map(function (x) { return x.id === tempId ? saved : x; });
          renderNotes();
        }).catch(function (err) {
          currentNotes = prev;
          noteInput.value = text;
          renderNotes();
          if (typeof hooks.onToast === "function") hooks.onToast(err.message || "메모 저장 실패", true);
        });
      });
    }

    function openFramesDrawer() {
      if (!currentMedia) return;
      var wasOpen = !framesDrawer.hidden;
      closePopovers();
      if (wasOpen) return;
      drawerBackdrop.hidden = false;
      framesDrawer.hidden = false;
      framesBtn.classList.add("active");
      window.VP_API.listFrames(currentMedia.id).then(function (res) {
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
          window.VP_API.deleteFrame(currentMedia.id, fr.id).catch(function (err) {
            currentFrames = prev;
            renderFramesDrawer();
            if (typeof hooks.onToast === "function") hooks.onToast(err.message || "프레임 삭제 실패", true);
          });
        });
        card.appendChild(del);
        card.addEventListener("click", function () {
          openPhoto(currentFrames.map(function (f) {
            return { url: f.url || f.image_url, title: currentMedia.title, at_sec: f.at_sec, id: f.id, media_id: currentMedia.id };
          }), idx);
        });
        framesList.appendChild(card);
      });
    }

    function captureCurrentFrame() {
      if (!currentMedia) return;
      var atSec = Number((videoEl.currentTime || 0).toFixed(2));
      if (window.VP_SHUTTER) window.VP_SHUTTER.trigger(videoViewport);
      window.VP_API.extractFrame(currentMedia.id, atSec).then(function (frame) {
        currentFrames.unshift(frame);
        if (!framesDrawer.hidden) renderFramesDrawer();
        if (typeof hooks.onCaptureToast === "function") {
          hooks.onCaptureToast("프레임 캡처됨 · " + fmtSec(atSec), frame.url || frame.image_url);
        }
      }).catch(function (err) {
        if (typeof hooks.onToast === "function") hooks.onToast(err.message || "프레임 캡처 실패", true);
      });
    }

    function openOverflowMenu(items) {
      if (!overflowMenu) return;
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
      if (edPlayBtn) edPlayBtn.innerHTML = svgHtml;
      if (floatPlayBtn) floatPlayBtn.innerHTML = svgHtml;
    }

    function togglePlay() {
      if (videoEl.paused) videoEl.play().catch(function () {});
      else videoEl.pause();
    }

    videoEl.addEventListener("play", function () { syncPlayIcons(); setIdleAutoFade(); });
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
        if (edTrimPlayhead) edTrimPlayhead.style.left = pct;
      }
    });

    if (seekTrack) {
      seekTrack.addEventListener("click", function (e) {
        var dur = videoEl.duration || 0;
        if (!dur) return;
        var rect = seekTrack.getBoundingClientRect();
        videoEl.currentTime = clamp((e.clientX - rect.left) / Math.max(1, rect.width), 0, 1) * dur;
      });
    }

    if (videoStage) videoStage.addEventListener("mousemove", setIdleAutoFade);
    if (playPauseBtn) playPauseBtn.addEventListener("click", togglePlay);
    if (edPlayBtn) edPlayBtn.addEventListener("click", togglePlay);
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
        videoEl.src = currentMedia.stream_url + (useProxy ? "?quality=proxy" : "?quality=original");
        videoEl.addEventListener("loadedmetadata", function onM() {
          videoEl.removeEventListener("loadedmetadata", onM);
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
        window.VP_API.createContactSheet(currentMedia.id, 12).then(function (fr) {
          currentFrames.unshift(fr);
          renderFramesDrawer();
          if (typeof hooks.onToast === "function") hooks.onToast("12컷 연락시트가 생성되었습니다");
        }).catch(function (err) {
          if (typeof hooks.onToast === "function") hooks.onToast(err.message || "연락시트 생성 실패", true);
        });
      });
    }

    if (notesBtn) notesBtn.addEventListener("click", openNotesDrawer);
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

    if (photoPrev) photoPrev.addEventListener("click", function () { if (photoItems.length > 1) { photoIdx = (photoIdx - 1 + photoItems.length) % photoItems.length; renderPhoto(); } });
    if (photoNext) photoNext.addEventListener("click", function () { if (photoItems.length > 1) { photoIdx = (photoIdx + 1) % photoItems.length; renderPhoto(); } });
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
      enterEditBtn.addEventListener("click", function () {
        if (!currentMedia) return;
        closePopovers();
        resetZoom();
        mode = "editor";
        editState = defaultEditState(videoEl.duration || currentMedia.duration_sec || 0);
        editUndoStack = [];
        cropActive = false;
        setVideoUiMode(true);
        applyVideoEditTransform();
      });
    }

    if (edBackBtn) {
      edBackBtn.addEventListener("click", function () {
        mode = "video";
        cropActive = false;
        setVideoUiMode(false);
        applyVideoEditTransform();
      });
    }

    if (edToolTrim) edToolTrim.addEventListener("click", function () { cropActive = false; if (edCropOverlay) edCropOverlay.hidden = true; syncEditUi(); });
    if (edToolCrop) edToolCrop.addEventListener("click", function () {
      cropActive = !cropActive;
      if (cropActive && !editState.crop) editState.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
      if (edCropOverlay) edCropOverlay.hidden = !cropActive;
      renderCropBox();
      syncEditUi();
    });
    if (edToolRotate) edToolRotate.addEventListener("click", function () { pushUndo(); editState.rotate = (editState.rotate + 90) % 360; applyVideoEditTransform(); refitLockedCrop(); syncEditUi(); });
    if (edToolFlipH) edToolFlipH.addEventListener("click", function () { pushUndo(); editState.flipH = !editState.flipH; applyVideoEditTransform(); syncEditUi(); });
    if (edToolFlipV) edToolFlipV.addEventListener("click", function () { pushUndo(); editState.flipV = !editState.flipV; applyVideoEditTransform(); syncEditUi(); });
    if (edToolMute) edToolMute.addEventListener("click", function () { pushUndo(); editState.mute = !editState.mute; applyVideoEditTransform(); syncEditUi(); });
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
    if (edQualityBtn) edQualityBtn.addEventListener("click", function () {
      var order = ["original", "high", "balanced"];
      editState.quality = order[(order.indexOf(editState.quality) + 1) % order.length];
      syncEditUi();
    });
    if (edSaveModeBtn) edSaveModeBtn.addEventListener("click", function () {
      editState.saveMode = editState.saveMode === "copy" ? "replace" : "copy";
      syncEditUi();
    });
    if (edMinBtn) edMinBtn.addEventListener("click", minimizeCurrentEdit);
    if (edExportBtn) edExportBtn.addEventListener("click", submitExport);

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
              window.VP_API.deleteFrame(item.media_id, item.id).then(function () {
                photoItems.splice(photoIdx, 1);
                if (!photoItems.length) closeCompletely();
                else { photoIdx = Math.min(photoIdx, photoItems.length - 1); renderPhoto(); }
                if (typeof hooks.onFramesChanged === "function") hooks.onFramesChanged();
              }).catch(function () {});
            },
          });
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
        openOverflowMenu([
          { label: "편집 최소화", action: minimizeCurrentEdit },
          { label: "편집 취소 (변경 버리기)", danger: true, action: function () {
            if (currentMedia) {
              removeMinimizedEdit(currentMedia.id);
              if (typeof hooks.onClearDraft === "function") hooks.onClearDraft(currentMedia.id);
            }
            closeCompletely();
          }},
        ]);
      });
    }

    overlay.addEventListener("click", function (e) {
      if (e.target !== overlay) return;
      if (mode === "editor") minimizeCurrentEdit();
      else if (mode === "photo" || mode === "video") closeCompletely();
    });

    sheet.addEventListener("click", function (e) {
      if (!overflowMenu.hidden && !overflowMenu.contains(e.target) && !e.target.closest("#qlVideoMoreBtn, #qlPhotoMoreBtn, #edMoreBtn")) {
        overflowMenu.hidden = true;
      }
    });

    document.addEventListener("keydown", function (e) {
      if (!mode || mode === "floating") return;
      var tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "textarea" || tag === "select") {
        if (e.key === "Escape") e.target.blur();
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        if (!overflowMenu.hidden || !notesDrawer.hidden || !framesDrawer.hidden) {
          closePopovers();
          return;
        }
        if (mode === "editor") minimizeCurrentEdit();
        else closeCompletely();
        return;
      }
      if (mode === "photo") {
        if (e.key === "ArrowLeft" && photoItems.length > 1) { photoIdx = (photoIdx - 1 + photoItems.length) % photoItems.length; renderPhoto(); }
        else if (e.key === "ArrowRight" && photoItems.length > 1) { photoIdx = (photoIdx + 1) % photoItems.length; renderPhoto(); }
      } else if (mode === "video" || mode === "editor") {
        if (e.key === " ") { e.preventDefault(); togglePlay(); }
        else if (e.key.toLowerCase() === "m") { videoEl.muted = !videoEl.muted; }
        else if ((e.shiftKey || e.ctrlKey) && e.key.toLowerCase() === "s") { e.preventDefault(); captureCurrentFrame(); }
        else if (mode === "editor" && e.key.toLowerCase() === "i") { pushUndo(); editState.trimStart = videoEl.currentTime || 0; syncEditUi(); }
        else if (mode === "editor" && e.key.toLowerCase() === "o") { pushUndo(); editState.trimEnd = videoEl.currentTime || 0; syncEditUi(); }
      }
    });

    renderMinDock();

    return {
      openPhoto: openPhoto,
      openVideo: openVideo,
      restoreDraft: restoreMinimizedEdit,
      minimizeCurrentEdit: minimizeCurrentEdit,
      close: closeCompletely,
      getMode: function () { return mode; },
      getMinimizedCount: function () { return minimizedEdits.length; },
      bindUser: bindDockUser,
      clearSession: clearDockSession,
      computeLockedCropBox: computeLockedCropBox,
    };
  }

  window.VP_QUICKLOOK = {
    create: createQuickLook,
    computeLockedCropBox: computeLockedCropBox,
  };
})();
