/* KeepPlay v1.0.1 — Lazy Video Editor Module (Trim, Crop, Rotate, Flip, Mute, Export & Full-View Extract Audio) */
(function () {
  "use strict";

  var bound = false;

  function computeLockedCropBox(startBox, handle, dx, dy, boundsW, boundsH, aspectRatio) {
    var minDim = 28;
    var left = startBox.left;
    var top = startBox.top;
    var right = startBox.left + startBox.width;
    var bottom = startBox.top + startBox.height;

    if (!aspectRatio) {
      if (handle.indexOf("w") !== -1) left = Math.max(0, Math.min(left + dx, right - minDim));
      if (handle.indexOf("e") !== -1) right = Math.min(boundsW, Math.max(right + dx, left + minDim));
      if (handle.indexOf("n") !== -1) top = Math.max(0, Math.min(top + dy, bottom - minDim));
      if (handle.indexOf("s") !== -1) bottom = Math.min(boundsH, Math.max(bottom + dy, top + minDim));
      return { left: left, top: top, width: right - left, height: bottom - top };
    }

    var anchorX = handle.indexOf("w") !== -1 ? right : left;
    var anchorY = handle.indexOf("n") !== -1 ? bottom : top;
    var rawW = handle.indexOf("w") !== -1 ? (anchorX - (left + dx)) : ((right + dx) - anchorX);
    var rawH = handle.indexOf("n") !== -1 ? (anchorY - (top + dy)) : ((bottom + dy) - anchorY);

    var maxW = handle.indexOf("w") !== -1 ? anchorX : (boundsW - anchorX);
    var maxH = handle.indexOf("n") !== -1 ? anchorY : (boundsH - anchorY);
    var maxWFit = Math.min(maxW, maxH * aspectRatio);
    var minWFit = Math.max(minDim, minDim * aspectRatio);

    var candW = Math.abs(dx) >= Math.abs(dy) ? rawW : (rawH * aspectRatio);
    var w = Math.max(minWFit, Math.min(candW, maxWFit));
    var h = w / aspectRatio;
    if (h > maxH) {
      h = maxH;
      w = h * aspectRatio;
    }
    var nLeft = handle.indexOf("w") !== -1 ? (anchorX - w) : anchorX;
    var nTop = handle.indexOf("n") !== -1 ? (anchorY - h) : anchorY;
    return {
      left: Math.max(0, Math.min(nLeft, boundsW - w)),
      top: Math.max(0, Math.min(nTop, boundsH - h)),
      width: w,
      height: h,
    };
  }

  function bind(ctx) {
    if (bound) return;
    bound = true;

    var el = ctx.el;
    var videoCropRaf = 0;
    var videoLastCropKey = "";
    var audioExtractFmt = "mp3";
    var audioPanelOpen = false;
    var edColorPopupOpen = false;
    var cachedKeyframes = [];
    var cachedKeyframesMediaId = "";
    var ED_COLOR_PRESETS = {
      original: { brightness: 0, contrast: 0, saturation: 1, temperature: 0 },
      vivid: { brightness: 0.05, contrast: 0.18, saturation: 1.35, temperature: 0.05 },
      warm: { brightness: 0.04, contrast: 0.06, saturation: 1.12, temperature: 0.38 },
      cinematic: { brightness: -0.04, contrast: 0.24, saturation: 0.85, temperature: -0.18 },
      bw: { brightness: 0, contrast: 0.18, saturation: 0, temperature: 0 },
    };

    function hasEdColor(c) {
      if (!c) return false;
      return (
        Math.abs(Number(c.brightness) || 0) > 1e-3 ||
        Math.abs(Number(c.contrast) || 0) > 1e-3 ||
        Math.abs((c.saturation !== undefined ? Number(c.saturation) : 1) - 1) > 1e-3 ||
        Math.abs(Number(c.temperature) || 0) > 1e-3
      );
    }

    function applyEdColorPreview() {
      var st = ctx.getEditState();
      var c = st && st.color;
      if (!el.videoEl) return;
      if (!ctx.isVideoEditing() || !hasEdColor(c)) {
        el.videoEl.style.filter = "";
        return;
      }
      var b = 1 + (Number(c.brightness) || 0) * 0.55;
      var co = 1 + (Number(c.contrast) || 0) * 0.65;
      var s = c.saturation !== undefined ? Number(c.saturation) : 1;
      var t = Number(c.temperature) || 0;
      var parts = [];
      if (Math.abs(b - 1) > 0.005) parts.push("brightness(" + b.toFixed(3) + ")");
      if (Math.abs(co - 1) > 0.005) parts.push("contrast(" + co.toFixed(3) + ")");
      if (Math.abs(s - 1) > 0.005) parts.push("saturate(" + s.toFixed(3) + ")");
      if (t > 0.02) parts.push("sepia(" + (t * 0.35).toFixed(3) + ")");
      else if (t < -0.02) parts.push("hue-rotate(" + (t * 18).toFixed(1) + "deg)");
      el.videoEl.style.filter = parts.join(" ");
    }

    function snapToNearestKeyframe(sec) {
      if (!cachedKeyframes.length) return sec;
      var best = cachedKeyframes[0];
      var bestDist = Math.abs(sec - best);
      for (var i = 1; i < cachedKeyframes.length; i++) {
        var d = Math.abs(sec - cachedKeyframes[i]);
        if (d < bestDist) { bestDist = d; best = cachedKeyframes[i]; }
      }
      return best;
    }

    function snapStartToKeyframe(sec) {
      if (!cachedKeyframes.length) return sec;
      var floorKf = null;
      for (var i = 0; i < cachedKeyframes.length; i++) {
        if (cachedKeyframes[i] <= sec + 1e-3) floorKf = cachedKeyframes[i];
      }
      return floorKf !== null ? floorKf : Math.max(0, sec);
    }

    function snapEndToKeyframe(sec, dur) {
      if (!cachedKeyframes.length) return sec;
      for (var i = 0; i < cachedKeyframes.length; i++) {
        if (cachedKeyframes[i] >= sec - 1e-3) return cachedKeyframes[i];
      }
      return dur > 0 ? Math.min(dur, Math.max(sec, 0)) : sec;
    }

    function renderSegmentsUi() {
      var st = ctx.getEditState();
      if (!Array.isArray(st.segments)) st.segments = [];
      if (el.edKeyframeSnapBtn) {
        el.edKeyframeSnapBtn.classList.toggle("active", !!st.keyframeSnap);
        el.edKeyframeSnapBtn.setAttribute("aria-pressed", st.keyframeSnap ? "true" : "false");
      }
      if (el.edLosslessModeBtn) {
        var isL = (st.trimMode || "accurate") === "lossless";
        el.edLosslessModeBtn.classList.toggle("active", isL);
        el.edLosslessModeBtn.setAttribute("aria-pressed", isL ? "true" : "false");
      }
      if (!el.edSegmentsList) return;
      el.edSegmentsList.textContent = "";
      if (!st.segments.length) {
        var hint = document.createElement("span");
        hint.className = "ed-seg-empty";
        hint.textContent = "구간을 추가하면 여러 구간을 무손실로 이어 붙입니다";
        el.edSegmentsList.appendChild(hint);
        return;
      }
      st.segments.forEach(function (seg, idx) {
        var chip = document.createElement("span");
        chip.className = "ed-seg-chip";
        var lbl = document.createElement("span");
        lbl.textContent = "#" + (idx + 1) + " " + ctx.fmtSec(seg.start) + "–" + ctx.fmtSec(seg.end);
        var rm = document.createElement("button");
        rm.type = "button";
        rm.className = "ed-seg-rm";
        rm.setAttribute("aria-label", "구간 삭제");
        rm.textContent = "×";
        rm.addEventListener("click", function () {
          ctx.pushUndo();
          st.segments.splice(idx, 1);
          renderSegmentsUi();
          ctx.syncEditUi();
        });
        chip.appendChild(lbl);
        chip.appendChild(rm);
        el.edSegmentsList.appendChild(chip);
      });
    }

    function syncEdColorUi() {
      var st = ctx.getEditState();
      if (!st.color) st.color = { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" };
      var c = st.color;
      var bEl = document.getElementById("edColorBright");
      var cEl = document.getElementById("edColorContrast");
      var sEl = document.getElementById("edColorSat");
      var tEl = document.getElementById("edColorTemp");
      if (bEl) bEl.value = String(c.brightness || 0);
      if (cEl) cEl.value = String(c.contrast || 0);
      if (sEl) sEl.value = String(c.saturation !== undefined ? c.saturation : 1);
      if (tEl) tEl.value = String(c.temperature || 0);
      var bv = document.getElementById("edColorBrightVal");
      var cv = document.getElementById("edColorContrastVal");
      var sv = document.getElementById("edColorSatVal");
      var tv = document.getElementById("edColorTempVal");
      if (bv) bv.textContent = String(Math.round((Number(c.brightness) || 0) * 100));
      if (cv) cv.textContent = String(Math.round((Number(c.contrast) || 0) * 100));
      if (sv) sv.textContent = Math.round((c.saturation !== undefined ? Number(c.saturation) : 1) * 100) + "%";
      if (tv) tv.textContent = String(Math.round((Number(c.temperature) || 0) * 100));
      if (el.edColorPopup) {
        el.edColorPopup.hidden = !(ctx.isVideoEditing() && edColorPopupOpen);
        el.edColorPopup.querySelectorAll("[data-ed-color-preset]").forEach(function (btn) {
          btn.classList.toggle("active", btn.getAttribute("data-ed-color-preset") === (c.preset || "original"));
        });
      }
      if (el.edToolColor) el.edToolColor.classList.toggle("active", edColorPopupOpen || hasEdColor(c));
      applyEdColorPreview();
      renderSegmentsUi();
    }

    function getVideoRenderBounds() {
      var vpRect = el.videoViewport.getBoundingClientRect();
      var media = ctx.getCurrentMedia();
      var st = ctx.getEditState();
      var rot = ctx.isVideoEditing() ? (((st.rotate || 0) % 360) + 360) % 360 : 0;
      if (window.VP_STUDIO_BOX && typeof window.VP_STUDIO_BOX.getVideoContentRect === "function") {
        var r = window.VP_STUDIO_BOX.getVideoContentRect(el.videoViewport, {
          rotate: rot,
          mediaWidth: (media && media.width) || 16,
          mediaHeight: (media && media.height) || 9,
        });
        return {
          vpW: vpRect.width,
          vpH: vpRect.height,
          offsetX: r.left,
          offsetY: r.top,
          width: Math.max(48, r.width),
          height: Math.max(48, r.height),
        };
      }
      var vw = el.videoEl.videoWidth || (media && media.width) || 16;
      var vh = el.videoEl.videoHeight || (media && media.height) || 9;
      var effW = (rot === 90 || rot === 270) ? vh : vw;
      var effH = (rot === 90 || rot === 270) ? vw : vh;
      var vr = effW / Math.max(1, effH);
      var pr = vpRect.width / Math.max(1, vpRect.height);
      var rw = vr > pr ? vpRect.width : vpRect.height * vr;
      var rh = vr > pr ? rw / vr : vpRect.height;
      return {
        vpW: vpRect.width,
        vpH: vpRect.height,
        offsetX: (vpRect.width - rw) / 2,
        offsetY: (vpRect.height - rh) / 2,
        width: Math.max(48, rw),
        height: Math.max(48, rh),
      };
    }

    // Keep crop overlay & handles synced on viewport resize or metadata load (DPR/resize/rotate safe)
    if (typeof ResizeObserver !== "undefined" && el.videoViewport) {
      var cropRo = new ResizeObserver(function () {
        if (ctx.isCropActive()) {
          videoLastCropKey = "";
          renderCropBox();
        }
      });
      cropRo.observe(el.videoViewport);
    }
    window.addEventListener("resize", function () {
      if (ctx.isCropActive()) {
        videoLastCropKey = "";
        renderCropBox();
      }
    });

    function refitLockedCrop() {
      var st = ctx.getEditState();
      var ratio = ctx.getCropRatioValue(st.cropAspect);
      if (!ratio || !st.crop) return;
      var b = getVideoRenderBounds();
      var c = st.crop;
      var cx = (c.x + c.w / 2) * b.width;
      var cy = (c.y + c.h / 2) * b.height;
      var w = c.w * b.width;
      var h = w / ratio;
      if (h > b.height) { h = b.height; w = h * ratio; }
      if (w > b.width) { w = b.width; h = w / ratio; }
      var left = ctx.clamp(cx - w / 2, 0, b.width - w);
      var top = ctx.clamp(cy - h / 2, 0, b.height - h);
      st.crop = { x: left / b.width, y: top / b.height, w: w / b.width, h: h / b.height };
    }

    function renderCropBox(cachedBounds) {
      if (!el.edCropOverlay || !el.edCropBox || !ctx.isCropActive()) return;
      var st = ctx.getEditState();
      if (!st.crop) st.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
      if (cachedBounds) {
        if (videoCropRaf) cancelAnimationFrame(videoCropRaf);
        videoCropRaf = requestAnimationFrame(function () {
          videoCropRaf = 0;
          if (!ctx.isCropActive() || !st.crop) return;
          videoLastCropKey = ctx.applyCropDom(el.edCropOverlay, el.edCropBox, st.crop, cachedBounds, videoLastCropKey);
        });
        return;
      }
      if (videoCropRaf) return;
      videoCropRaf = requestAnimationFrame(function () {
        videoCropRaf = 0;
        var cur = ctx.getEditState();
        if (!ctx.isCropActive() || !cur.crop) return;
        videoLastCropKey = ctx.applyCropDom(el.edCropOverlay, el.edCropBox, cur.crop, getVideoRenderBounds(), videoLastCropKey);
      });
    }

    function applyCropAspect(aspectId) {
      ctx.pushUndo();
      var st = ctx.getEditState();
      st.cropAspect = aspectId;
      var b = getVideoRenderBounds();
      var ratio = ctx.getCropRatioValue(aspectId);
      if (!ratio) {
        if (!st.crop) st.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
      } else {
        var w = b.width * 0.82;
        var h = w / ratio;
        if (h > b.height * 0.82) { h = b.height * 0.82; w = h * ratio; }
        st.crop = {
          x: ctx.clamp(((b.width - w) / 2) / b.width, 0, 1),
          y: ctx.clamp(((b.height - h) / 2) / b.height, 0, 1),
          w: ctx.clamp(w / b.width, 0.05, 1),
          h: ctx.clamp(h / b.height, 0.05, 1),
        };
      }
      if (el.cropAspectPill) {
        el.cropAspectPill.querySelectorAll("[data-crop-aspect]").forEach(function (btn) {
          btn.classList.toggle("active", btn.getAttribute("data-crop-aspect") === aspectId);
        });
      }
      videoLastCropKey = "";
      renderCropBox();
      ctx.syncEditUi();
    }

    function syncAudioPanelRange() {
      var st = ctx.getEditState();
      var media = ctx.getCurrentMedia();
      var dur = el.videoEl.duration || (media && media.duration_sec) || 0;
      var start = st.trimStart || 0;
      var end = (st.trimEnd && st.trimEnd > 0) ? st.trimEnd : dur;
      var isTrimmed = dur > 0 && (start > 0.05 || (end > 0 && end < dur - 0.15));
      if (el.edAudioRangeLabel) {
        el.edAudioRangeLabel.textContent = isTrimmed
          ? ("선택 구간 " + ctx.fmtSecPrecise(start) + " – " + ctx.fmtSecPrecise(end))
          : ("전체 (" + ctx.fmtSec(dur) + ")");
      }
    }

    function closeAudioPanel() {
      audioPanelOpen = false;
      if (el.edAudioExtractPanel) el.edAudioExtractPanel.hidden = true;
      if (el.edToolExtractAudio) el.edToolExtractAudio.classList.remove("active");
    }

    function syncUi() {
      var st = ctx.getEditState();
      var isAudio = ctx.isAudioMedia();
      var isFloat = ctx.isFloating();
      if (el.edToolFlipH) el.edToolFlipH.classList.toggle("active", !!st.flipH);
      if (el.edToolFlipV) el.edToolFlipV.classList.toggle("active", !!st.flipV);
      if (el.edToolMute) el.edToolMute.classList.toggle("active", !!st.mute);
      if (el.edToolCrop) el.edToolCrop.classList.toggle("active", ctx.isCropActive());
      if (el.edQualityBtn) {
        el.edQualityBtn.textContent = st.quality === "high" ? "고화질" : (st.quality === "balanced" ? "균형" : "원본");
      }
      if (el.edSaveOverwriteBtn) el.edSaveOverwriteBtn.classList.toggle("active", st.saveMode === "replace");
      if (el.edSaveCopyBtn) el.edSaveCopyBtn.classList.toggle("active", st.saveMode !== "replace");
      if (el.cropAspectPill) {
        el.cropAspectPill.hidden = !(ctx.isVideoEditing() && ctx.isCropActive() && !isAudio);
        el.cropAspectPill.querySelectorAll("[data-crop-aspect]").forEach(function (btn) {
          btn.classList.toggle("active", btn.getAttribute("data-crop-aspect") === (st.cropAspect || "free"));
        });
      }
      // Enforce Low Floor / High Ceiling: Extract Audio NEVER shown in Video floating mini-player
      if (el.edToolExtractAudio) {
        var showExtractBtn = !isAudio && !isFloat && ctx.isVideoEditing();
        el.edToolExtractAudio.hidden = !showExtractBtn;
        if (!showExtractBtn) closeAudioPanel();
      }
      syncAudioPanelRange();
      if (ctx.isCropActive() && !isAudio) renderCropBox();
      // F041: reset (and undo/redo) replace the edit state, so the kept-segment chips
      // must be redrawn from the current state.
      renderSegmentsUi();
    }

    // Bind crop drag
    if (el.edCropBox) {
      var drag = null;
      el.edCropBox.addEventListener("pointerdown", function (e) {
        var st = ctx.getEditState();
        if (!ctx.isCropActive() || !st.crop) return;
        e.stopPropagation();
        e.preventDefault();
        var b = getVideoRenderBounds();
        var hEl = e.target.closest ? e.target.closest(".crop-h") : null;
        ctx.pushUndo();
        drag = {
          handle: hEl ? hEl.getAttribute("data-handle") : "move",
          startX: e.clientX,
          startY: e.clientY,
          bounds: b,
          startBox: {
            left: st.crop.x * b.width,
            top: st.crop.y * b.height,
            width: st.crop.w * b.width,
            height: st.crop.h * b.height,
          },
        };
        el.edCropBox.setPointerCapture(e.pointerId);
      });
      el.edCropBox.addEventListener("pointermove", function (e) {
        if (!drag) return;
        var st = ctx.getEditState();
        var dx = e.clientX - drag.startX;
        var dy = e.clientY - drag.startY;
        var b = drag.bounds;
        var next;
        if (drag.handle === "move") {
          next = {
            left: ctx.clamp(drag.startBox.left + dx, 0, b.width - drag.startBox.width),
            top: ctx.clamp(drag.startBox.top + dy, 0, b.height - drag.startBox.height),
            width: drag.startBox.width,
            height: drag.startBox.height,
          };
        } else {
          var ratio = ctx.getCropRatioValue(st.cropAspect);
          next = computeLockedCropBox(drag.startBox, drag.handle, dx, dy, b.width, b.height, ratio);
        }
        st.crop = {
          x: ctx.clamp(next.left / b.width, 0, 0.95),
          y: ctx.clamp(next.top / b.height, 0, 0.95),
          w: ctx.clamp(next.width / b.width, 0.05, 1),
          h: ctx.clamp(next.height / b.height, 0.05, 1),
        };
        renderCropBox(b);
      });
      function endCrop() { drag = null; ctx.syncEditUi(); }
      el.edCropBox.addEventListener("pointerup", endCrop);
      el.edCropBox.addEventListener("pointercancel", endCrop);
    }

    // Detection runs on the source orientation; the editor crop uses the displayed orientation.
    function orientedDetectedCrop(crop, st) {
      var x = crop.x, y = crop.y, w = crop.w, h = crop.h;
      var rot = (((st.rotate || 0) % 360) + 360) % 360;
      if (rot === 90) {
        return flipDetectedCrop({ x: 1 - y - h, y: x, w: h, h: w }, st);
      }
      if (rot === 180) {
        return flipDetectedCrop({ x: 1 - x - w, y: 1 - y - h, w: w, h: h }, st);
      }
      if (rot === 270) {
        return flipDetectedCrop({ x: y, y: 1 - x - w, w: h, h: w }, st);
      }
      return flipDetectedCrop({ x: x, y: y, w: w, h: h }, st);
    }

    function flipDetectedCrop(c, st) {
      return {
        x: Math.max(0, st.flipH ? 1 - c.x - c.w : c.x),
        y: Math.max(0, st.flipV ? 1 - c.y - c.h : c.y),
        w: c.w,
        h: c.h
      };
    }

    var autoCropBtn = document.getElementById("edAutoCropBtn");
    if (autoCropBtn) {
      autoCropBtn.addEventListener("click", async function () {
        var cur = ctx.getCurrentMedia();
        if (!cur || !cur.id) return;
        var editAtStart = ctx.getEditState();
        function notify(message, isError) {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast(message, !!isError);
          }
        }
        autoCropBtn.disabled = true;
        try {
          var api = window.VP_API || window.VaultPlayAPI;
          var csrf = (api && api.getCsrfToken) ? api.getCsrfToken() : "";
          var resp = await fetch("/api/media/" + encodeURIComponent(cur.id) + "/detect-crop", {
            method: "POST",
            credentials: "same-origin",
            headers: csrf ? { "X-CSRF-Token": csrf } : {},
          });
          if (!resp.ok) throw new Error("detect-crop failed: " + resp.status);
          var data = await resp.json();
          var now = ctx.getCurrentMedia();
          var st = ctx.getEditState();
          // The user may have closed the editor or opened another item while detection ran.
          if (!now || now.id !== cur.id || !ctx.isVideoEditing() || st !== editAtStart) return;
          if (data && data.detected && data.crop) {
            ctx.pushUndo();
            st.cropAspect = "free";
            st.crop = orientedDetectedCrop(data.crop, st);
            syncUi();
            renderCropBox();
            ctx.applyVideoEditTransform();
            notify("검은 띠 크롭 영역을 제안했습니다.");
          } else {
            notify("감지된 검은 띠가 없습니다.");
          }
        } catch (_e) {
          notify("검은 띠 감지에 실패했습니다.", true);
        } finally {
          autoCropBtn.disabled = false;
        }
      });
    }
    if (el.cropAspectPill) {
      el.cropAspectPill.querySelectorAll("[data-crop-aspect]").forEach(function (btn) {
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          applyCropAspect(btn.getAttribute("data-crop-aspect"));
        });
      });
    }

    if (el.edToolTrim) {
      el.edToolTrim.addEventListener("click", function () {
        ctx.setCropActive(false);
        if (el.edCropOverlay) el.edCropOverlay.hidden = true;
        ctx.applyVideoEditTransform();
        ctx.syncEditUi();
      });
    }
    if (el.edToolCrop) {
      el.edToolCrop.addEventListener("click", function () {
        closeAudioPanel();
        var next = !ctx.isCropActive();
        ctx.setCropActive(next);
        var st = ctx.getEditState();
        if (next && !st.crop) st.crop = { x: 0, y: 0, w: 1, h: 1 };
        if (el.edCropOverlay) el.edCropOverlay.hidden = !next;
        videoLastCropKey = "";
        ctx.applyVideoEditTransform();
        renderCropBox();
        ctx.syncEditUi();
      });
    }
    function flipAspectLabel(ar) {
      var map = { "16:9": "9:16", "9:16": "16:9", "4:3": "3:4", "3:4": "4:3", "4:5": "5:4", "5:4": "4:5" };
      return map[ar] || ar;
    }

    if (el.edToolRotate) {
      el.edToolRotate.addEventListener("click", function () {
        ctx.pushUndo();
        var st = ctx.getEditState();
        st.rotate = (st.rotate + 90) % 360;
        if (st.crop) {
          var c = st.crop;
          st.crop = {
            x: ctx.clamp(1 - (c.y + c.h), 0, 1),
            y: ctx.clamp(c.x, 0, 1),
            w: ctx.clamp(c.h, 0.05, 1),
            h: ctx.clamp(c.w, 0.05, 1),
          };
          if (st.cropAspect && st.cropAspect !== "free") {
            st.cropAspect = flipAspectLabel(st.cropAspect);
          }
        }
        ctx.applyVideoEditTransform();
        renderCropBox();
        ctx.syncEditUi();
      });
    }
    if (el.edToolFlipH) {
      el.edToolFlipH.addEventListener("click", function () {
        ctx.pushUndo();
        var st = ctx.getEditState();
        st.flipH = !st.flipH;
        ctx.applyVideoEditTransform();
        ctx.syncEditUi();
      });
    }
    if (el.edToolFlipV) {
      el.edToolFlipV.addEventListener("click", function () {
        ctx.pushUndo();
        var st = ctx.getEditState();
        st.flipV = !st.flipV;
        ctx.applyVideoEditTransform();
        ctx.syncEditUi();
      });
    }
    if (el.edToolMute) {
      el.edToolMute.addEventListener("click", function () {
        ctx.pushUndo();
        var st = ctx.getEditState();
        st.mute = !st.mute;
        ctx.applyVideoEditTransform();
        ctx.syncEditUi();
      });
    }
    if (el.edQualityBtn) {
      el.edQualityBtn.addEventListener("click", function () {
        var st = ctx.getEditState();
        var order = ["original", "high", "balanced"];
        st.quality = order[(order.indexOf(st.quality) + 1) % order.length];
        ctx.syncEditUi();
      });
    }
    if (el.edSaveOverwriteBtn) {
      el.edSaveOverwriteBtn.addEventListener("click", function () {
        ctx.getEditState().saveMode = "replace";
        ctx.syncEditUi();
      });
    }
    if (el.edSaveCopyBtn) {
      el.edSaveCopyBtn.addEventListener("click", function () {
        ctx.getEditState().saveMode = "copy";
        ctx.syncEditUi();
      });
    }

    // Export video edit job
    if (el.edExportBtn) {
      el.edExportBtn.addEventListener("click", function () {
        var media = ctx.getCurrentMedia();
        if (!media) return;
        var st = ctx.getEditState();
        var dur = el.videoEl.duration || media.duration_sec || 0;
        var payload = {
          rotate: st.rotate % 360,
          flip_h: !!st.flipH,
          flip_v: !!st.flipV,
          mute: !!st.mute,
          quality: st.quality || "original",
          save_mode: "copy",
          trim_mode: (st.trimMode === "lossless" && !hasEdColor(st.color) && !st.crop && !st.flipH && !st.flipV) ? "lossless" : "accurate",
          keyframe_snap: !!st.keyframeSnap,
        };
        if (Array.isArray(st.segments) && st.segments.length > 0) {
          payload.segments = st.segments.map(function (seg) {
            return { start: Number(seg.start.toFixed(3)), end: Number(seg.end.toFixed(3)) };
          });
        } else if (dur > 0 && (st.trimStart > 0.0005 || (st.trimEnd > 0 && st.trimEnd < dur - 0.0005))) {
          payload.trim_start = Number(st.trimStart.toFixed(3));
          payload.trim_end = Number(st.trimEnd.toFixed(3));
        }
        if (hasEdColor(st.color)) {
          payload.color = {
            brightness: Number((Number(st.color.brightness) || 0).toFixed(3)),
            contrast: Number((Number(st.color.contrast) || 0).toFixed(3)),
            saturation: Number((st.color.saturation !== undefined ? Number(st.color.saturation) : 1).toFixed(3)),
            temperature: Number((Number(st.color.temperature) || 0).toFixed(3)),
            preset: st.color.preset || "original",
          };
        }
        if (st.crop) {
          payload.crop = {
            x: Number(st.crop.x.toFixed(4)),
            y: Number(st.crop.y.toFixed(4)),
            w: Number(st.crop.w.toFixed(4)),
            h: Number(st.crop.h.toFixed(4)),
          };
        }
        el.edExportBtn.disabled = true;
        window.VP_API.createEditJob(media.id, payload).then(function (job) {
          ctx.removeMinimizedEdit(media.id);
          if (ctx.hooks && typeof ctx.hooks.onClearDraft === "function") ctx.hooks.onClearDraft(media.id);
          if (ctx.hooks && typeof ctx.hooks.onEditSubmitted === "function") ctx.hooks.onEditSubmitted(job);
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") ctx.hooks.onToast("편집 내보내기 작업이 시작되었습니다");
          ctx.closeCompletely();
        }).catch(function (err) {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") ctx.hooks.onToast(err.message || "편집 요청 실패", true);
        }).finally(function () {
          el.edExportBtn.disabled = false;
        });
      });
    }

    // v1.3.0 M2C: Video QuickEdit Color Popover + Multi-Segment Lossless Cut + Keyframe Snap
    if (el.edToolColor) {
      el.edToolColor.addEventListener("click", function (ev) {
        ev.stopPropagation();
        edColorPopupOpen = !edColorPopupOpen;
        syncEdColorUi();
      });
    }
    if (el.edColorPopup) {
      el.edColorPopup.addEventListener("click", function (ev) { ev.stopPropagation(); });
      el.edColorPopup.querySelectorAll("[data-ed-color-preset]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          var preset = btn.getAttribute("data-ed-color-preset") || "original";
          var vals = ED_COLOR_PRESETS[preset] || ED_COLOR_PRESETS.original;
          ctx.pushUndo();
          var st = ctx.getEditState();
          st.color = { brightness: vals.brightness, contrast: vals.contrast, saturation: vals.saturation, temperature: vals.temperature, preset: preset };
          syncEdColorUi();
        });
      });
      [["edColorBright", "brightness"], ["edColorContrast", "contrast"], ["edColorSat", "saturation"], ["edColorTemp", "temperature"]].forEach(function (pair) {
        var inp = document.getElementById(pair[0]);
        if (!inp) return;
        var pushed = false;
        inp.addEventListener("pointerdown", function () { pushed = false; });
        inp.addEventListener("input", function () {
          if (!pushed) { ctx.pushUndo(); pushed = true; }
          var st = ctx.getEditState();
          if (!st.color) st.color = { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" };
          st.color[pair[1]] = Number(inp.value) || 0;
          st.color.preset = "original";
          syncEdColorUi();
        });
        inp.addEventListener("change", function () { pushed = false; });
      });
      var edColReset = document.getElementById("edColorResetBtn");
      if (edColReset) {
        edColReset.addEventListener("click", function () {
          ctx.pushUndo();
          ctx.getEditState().color = { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" };
          syncEdColorUi();
        });
      }
    }
    document.addEventListener("pointerdown", function (ev) {
      if (!edColorPopupOpen) return;
      if (el.edColorPopup && el.edColorPopup.contains(ev.target)) return;
      if (el.edToolColor && el.edToolColor.contains(ev.target)) return;
      edColorPopupOpen = false;
      syncEdColorUi();
    });
    if (el.edKeyframeSnapBtn) {
      el.edKeyframeSnapBtn.addEventListener("click", function () {
        var st = ctx.getEditState();
        st.keyframeSnap = !st.keyframeSnap;
        var media = ctx.getCurrentMedia();
        if (st.keyframeSnap && media && cachedKeyframesMediaId !== media.id && window.VP_API && window.VP_API.getMediaKeyframes) {
          window.VP_API.getMediaKeyframes(media.id).then(function (res) {
            cachedKeyframesMediaId = media.id;
            cachedKeyframes = Array.isArray(res && res.keyframes) ? res.keyframes : [];
            renderSegmentsUi();
          }).catch(function () {});
        }
        renderSegmentsUi();
      });
    }
    if (el.edLosslessModeBtn) {
      el.edLosslessModeBtn.addEventListener("click", function () {
        var st = ctx.getEditState();
        st.trimMode = (st.trimMode || "accurate") === "lossless" ? "accurate" : "lossless";
        renderSegmentsUi();
      });
    }
    if (el.edAddSegmentBtn) {
      el.edAddSegmentBtn.addEventListener("click", function () {
        var media = ctx.getCurrentMedia();
        var st = ctx.getEditState();
        var dur = el.videoEl.duration || (media && media.duration_sec) || 0;
        var s = Number(st.trimStart || 0);
        var e = Number(st.trimEnd || dur);
        if (st.keyframeSnap && cachedKeyframes.length) {
          var snappedS = snapStartToKeyframe(s);
          var snappedE = snapEndToKeyframe(e, dur);
          if (snappedE - snappedS >= 0.2) {
            s = snappedS;
            e = snappedE;
          }
        }
        if (e - s < 0.2) return;
        ctx.pushUndo();
        if (!Array.isArray(st.segments)) st.segments = [];
        if (st.segments.length >= 50) return;
        st.segments.push({ start: Number(s.toFixed(3)), end: Number(e.toFixed(3)) });
        st.segments.sort(function (a, b) { return a.start - b.start; });
        renderSegmentsUi();
        ctx.syncEditUi();
      });
    }

    // Full-View Extract Audio popover toggle & actions
    if (el.edToolExtractAudio) {
      el.edToolExtractAudio.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (ctx.isFloating() && !ctx.isAudioMedia()) return;
        audioPanelOpen = !audioPanelOpen;
        if (el.edAudioExtractPanel) el.edAudioExtractPanel.hidden = !audioPanelOpen;
        el.edToolExtractAudio.classList.toggle("active", audioPanelOpen);
        if (audioPanelOpen) syncAudioPanelRange();
      });
    }

    if (el.edAudioExtractPanel) {
      el.edAudioExtractPanel.addEventListener("click", function (ev) {
        ev.stopPropagation();
      });
      el.edAudioExtractPanel.querySelectorAll("[data-v-audio-fmt]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          audioExtractFmt = btn.getAttribute("data-v-audio-fmt") === "m4a" ? "m4a" : "mp3";
          el.edAudioExtractPanel.querySelectorAll("[data-v-audio-fmt]").forEach(function (b) {
            b.classList.toggle("active", b.getAttribute("data-v-audio-fmt") === audioExtractFmt);
          });
        });
      });
    }

    // Click outside dismisses Extract Audio panel
    document.addEventListener("pointerdown", function (ev) {
      if (!audioPanelOpen) return;
      if (el.edAudioExtractPanel && el.edAudioExtractPanel.contains(ev.target)) return;
      if (el.edToolExtractAudio && el.edToolExtractAudio.contains(ev.target)) return;
      closeAudioPanel();
    });

    function runVideoAudioExtract(mode, btn) {
      var media = ctx.getCurrentMedia();
      if (!media) return;
      var st = ctx.getEditState();
      var dur = el.videoEl.duration || media.duration_sec || 0;
      var payload = { format: audioExtractFmt, mode: mode };
      if (dur > 0 && (st.trimStart > 0.05 || (st.trimEnd > 0 && st.trimEnd < dur - 0.15))) {
        payload.start_sec = Number(st.trimStart.toFixed(3));
        payload.end_sec = Number((st.trimEnd || dur).toFixed(3));
      }
      var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
      if (btn) btn.disabled = true;
      var req = mode === "save"
        ? window.VP_API.extractAudioSave(media.id, payload)
        : window.VP_API.extractAudioDownload(media.id, payload, { sessionGen: startGen });
      req.then(function (res) {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        closeAudioPanel();
        if (mode === "save") {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast("오디오가 보관함에 저장되었습니다 (" + audioExtractFmt.toUpperCase() + ")");
          }
          if (ctx.hooks && typeof ctx.hooks.onMediaMutated === "function") ctx.hooks.onMediaMutated();
        } else if (res) {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast("오디오 다운로드 시작: " + res);
          }
        }
      }).catch(function (err) {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
          ctx.hooks.onToast(err.message || "오디오 추출 실패", true);
        }
      }).finally(function () {
        if (btn) btn.disabled = false;
      });
    }

    if (el.edVideoAudioSaveBtn) {
      el.edVideoAudioSaveBtn.addEventListener("click", function () {
        runVideoAudioExtract("save", el.edVideoAudioSaveBtn);
      });
    }
    if (el.edVideoAudioDlBtn) {
      el.edVideoAudioDlBtn.addEventListener("click", function () {
        runVideoAudioExtract("download", el.edVideoAudioDlBtn);
      });
    }

    ctx.registerVideoEditor({
      syncUi: syncUi,
      closePopovers: closeAudioPanel,
      renderCropBox: renderCropBox,
    });
  }

  window.VP_EDITORS = window.VP_EDITORS || {};
  window.VP_EDITORS.video = { bind: bind, computeLockedCropBox: computeLockedCropBox };
})();
