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

    function getVideoRenderBounds() {
      var vpRect = el.videoViewport.getBoundingClientRect();
      var media = ctx.getCurrentMedia();
      var vw = el.videoEl.videoWidth || (media && media.width) || 16;
      var vh = el.videoEl.videoHeight || (media && media.height) || 9;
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
      var st = ctx.getEditState();
      var rot = ctx.isVideoEditing() ? ((st.rotate % 360) + 360) % 360 : 0;
      if (rot === 90 || rot === 270) {
        var swap = rw;
        rw = rh;
        rh = swap;
      }
      return {
        vpW: vpRect.width,
        vpH: vpRect.height,
        offsetX: (vpRect.width - rw) / 2,
        offsetY: (vpRect.height - rh) / 2,
        width: Math.max(48, rw),
        height: Math.max(48, rh),
      };
    }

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
      if (el.edToolCrop) el.edToolCrop.classList.toggle("active", ctx.isCropActive() || !!st.crop);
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
        ctx.syncEditUi();
      });
    }
    if (el.edToolCrop) {
      el.edToolCrop.addEventListener("click", function () {
        closeAudioPanel();
        var next = !ctx.isCropActive();
        ctx.setCropActive(next);
        var st = ctx.getEditState();
        if (next && !st.crop) st.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
        if (el.edCropOverlay) el.edCropOverlay.hidden = !next;
        videoLastCropKey = "";
        renderCropBox();
        ctx.syncEditUi();
      });
    }
    if (el.edToolRotate) {
      el.edToolRotate.addEventListener("click", function () {
        ctx.pushUndo();
        var st = ctx.getEditState();
        st.rotate = (st.rotate + 90) % 360;
        ctx.applyVideoEditTransform();
        refitLockedCrop();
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
          save_mode: st.saveMode || "copy",
          trim_mode: "accurate",
        };
        if (dur > 0 && (st.trimStart > 0.05 || (st.trimEnd > 0 && st.trimEnd < dur - 0.05))) {
          payload.trim_start = Number(st.trimStart.toFixed(3));
          payload.trim_end = Number(st.trimEnd.toFixed(3));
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
