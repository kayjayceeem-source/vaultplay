/* KeepPlay v1.0.1 — Lazy Photo Editor Module (Crop, Aspect Lock, Rotate, Flip, Undo/Reset, Save) */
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
    if (h > maxH) { h = maxH; w = h * aspectRatio; }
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
    var photoCropRaf = 0;
    var photoLastCropKey = "";

    function getPhotoRenderBounds() {
      var vpRect = el.photoViewport.getBoundingClientRect();
      var imgRect = el.photoImg.getBoundingClientRect();
      var rw = Math.max(48, Math.min(vpRect.width, imgRect.width || vpRect.width));
      var rh = Math.max(48, Math.min(vpRect.height, imgRect.height || vpRect.height));
      return {
        vpW: vpRect.width,
        vpH: vpRect.height,
        offsetX: (vpRect.width - rw) / 2,
        offsetY: (vpRect.height - rh) / 2,
        width: rw,
        height: rh,
      };
    }

    function schedulePhotoCropRender(cachedBounds) {
      var st = ctx.getPhotoEditState();
      if (!ctx.isPhotoCropActive() || !st.crop) return;
      if (cachedBounds) {
        if (photoCropRaf) cancelAnimationFrame(photoCropRaf);
        photoCropRaf = requestAnimationFrame(function () {
          photoCropRaf = 0;
          photoLastCropKey = ctx.applyCropDom(el.photoCropOverlay, el.photoCropBox, st.crop, cachedBounds, photoLastCropKey);
        });
        return;
      }
      if (photoCropRaf) return;
      photoCropRaf = requestAnimationFrame(function () {
        photoCropRaf = 0;
        var cur = ctx.getPhotoEditState();
        if (!ctx.isPhotoCropActive() || !cur.crop) return;
        photoLastCropKey = ctx.applyCropDom(el.photoCropOverlay, el.photoCropBox, cur.crop, getPhotoRenderBounds(), photoLastCropKey);
      });
    }

    function syncUi() {
      var st = ctx.getPhotoEditState();
      if (el.photoToolCrop) el.photoToolCrop.classList.toggle("active", ctx.isPhotoCropActive() || !!st.crop);
      if (el.photoToolFlipH) el.photoToolFlipH.classList.toggle("active", !!st.flipH);
      if (el.photoToolFlipV) el.photoToolFlipV.classList.toggle("active", !!st.flipV);
      if (el.photoSaveOverwrite) el.photoSaveOverwrite.classList.toggle("active", st.saveMode === "overwrite");
      if (el.photoSaveCopy) el.photoSaveCopy.classList.toggle("active", st.saveMode !== "overwrite");
      if (el.photoCropAspectBar) {
        el.photoCropAspectBar.hidden = !(ctx.getMode() === "photo-edit" && ctx.isPhotoCropActive());
        el.photoCropAspectBar.querySelectorAll("[data-photo-aspect]").forEach(function (b) {
          b.classList.toggle("active", b.getAttribute("data-photo-aspect") === (st.cropAspect || "free"));
        });
      }
      if (ctx.isPhotoCropActive()) schedulePhotoCropRender();
    }

    if (el.photoToolCrop) {
      el.photoToolCrop.addEventListener("click", function () {
        var next = !ctx.isPhotoCropActive();
        ctx.setPhotoCropActive(next);
        var st = ctx.getPhotoEditState();
        if (next && !st.crop) st.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
        if (el.photoCropOverlay) el.photoCropOverlay.hidden = !next;
        photoLastCropKey = "";
        syncUi();
      });
    }
    if (el.photoToolRotate) {
      el.photoToolRotate.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        var st = ctx.getPhotoEditState();
        st.rotate = (st.rotate + 90) % 360;
        photoLastCropKey = "";
        ctx.applyPhotoEditTransform();
        var ratio = ctx.getCropRatioValue(st.cropAspect);
        if (ratio && st.crop) {
          var b = getPhotoRenderBounds();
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
        syncUi();
      });
    }
    if (el.photoToolFlipH) {
      el.photoToolFlipH.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        var st = ctx.getPhotoEditState();
        st.flipH = !st.flipH;
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }
    if (el.photoToolFlipV) {
      el.photoToolFlipV.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        var st = ctx.getPhotoEditState();
        st.flipV = !st.flipV;
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }
    if (el.photoToolUndo) {
      el.photoToolUndo.addEventListener("click", function () {
        if (!ctx.popPhotoUndo()) return;
        photoLastCropKey = "";
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }
    if (el.photoToolReset) {
      el.photoToolReset.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        ctx.resetPhotoEditState();
        ctx.setPhotoCropActive(false);
        if (el.photoCropOverlay) el.photoCropOverlay.hidden = true;
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }
    if (el.photoSaveOverwrite) {
      el.photoSaveOverwrite.addEventListener("click", function () {
        ctx.getPhotoEditState().saveMode = "overwrite";
        syncUi();
      });
    }
    if (el.photoSaveCopy) {
      el.photoSaveCopy.addEventListener("click", function () {
        ctx.getPhotoEditState().saveMode = "copy";
        syncUi();
      });
    }

    if (el.photoCropAspectBar) {
      el.photoCropAspectBar.querySelectorAll("[data-photo-aspect]").forEach(function (btn) {
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          var aspectId = btn.getAttribute("data-photo-aspect");
          ctx.pushPhotoUndo();
          var st = ctx.getPhotoEditState();
          st.cropAspect = aspectId;
          var b = getPhotoRenderBounds();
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
          photoLastCropKey = "";
          syncUi();
        });
      });
    }

    if (el.photoCropBox) {
      var pdrag = null;
      el.photoCropBox.addEventListener("pointerdown", function (e) {
        var st = ctx.getPhotoEditState();
        if (!ctx.isPhotoCropActive() || !st.crop) return;
        e.stopPropagation();
        e.preventDefault();
        var b = getPhotoRenderBounds();
        var hEl = e.target.closest ? e.target.closest(".crop-h") : null;
        ctx.pushPhotoUndo();
        pdrag = {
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
        el.photoCropBox.setPointerCapture(e.pointerId);
      });
      el.photoCropBox.addEventListener("pointermove", function (e) {
        if (!pdrag) return;
        var st = ctx.getPhotoEditState();
        var dx = e.clientX - pdrag.startX;
        var dy = e.clientY - pdrag.startY;
        var b = pdrag.bounds;
        var next;
        if (pdrag.handle === "move") {
          next = {
            left: ctx.clamp(pdrag.startBox.left + dx, 0, b.width - pdrag.startBox.width),
            top: ctx.clamp(pdrag.startBox.top + dy, 0, b.height - pdrag.startBox.height),
            width: pdrag.startBox.width,
            height: pdrag.startBox.height,
          };
        } else {
          var ratio = ctx.getCropRatioValue(st.cropAspect);
          next = computeLockedCropBox(pdrag.startBox, pdrag.handle, dx, dy, b.width, b.height, ratio);
        }
        st.crop = {
          x: ctx.clamp(next.left / b.width, 0, 0.95),
          y: ctx.clamp(next.top / b.height, 0, 0.95),
          w: ctx.clamp(next.width / b.width, 0.05, 1),
          h: ctx.clamp(next.height / b.height, 0.05, 1),
        };
        schedulePhotoCropRender(b);
      });
      function endPhotoCrop() { pdrag = null; syncUi(); }
      el.photoCropBox.addEventListener("pointerup", endPhotoCrop);
      el.photoCropBox.addEventListener("pointercancel", endPhotoCrop);
    }

    if (el.photoSaveBtn) {
      el.photoSaveBtn.addEventListener("click", function () {
        var media = ctx.getCurrentPhotoMedia();
        if (!media) return;
        var st = ctx.getPhotoEditState();
        el.photoSaveBtn.disabled = true;
        var payload = {
          rotate: st.rotate % 360,
          flip_h: !!st.flipH,
          flip_v: !!st.flipV,
          crop: st.crop ? {
            x: Number(st.crop.x.toFixed(4)),
            y: Number(st.crop.y.toFixed(4)),
            w: Number(st.crop.w.toFixed(4)),
            h: Number(st.crop.h.toFixed(4)),
          } : null,
          save_mode: st.saveMode === "overwrite" ? "overwrite" : "copy",
        };
        window.VP_API.editPhoto(media.id, payload).then(function (updated) {
          ctx.removeMinimizedEdit(media.id);
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast(payload.save_mode === "overwrite" ? "원본 사진이 저장되었습니다" : "편집 사본이 저장되었습니다");
          }
          if (ctx.hooks && typeof ctx.hooks.onMediaMutated === "function") ctx.hooks.onMediaMutated();
          ctx.openVaultPhoto(updated, { enterEdit: false });
        }).catch(function (err) {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast(err.message || "사진 저장 실패", true);
          }
        }).finally(function () {
          el.photoSaveBtn.disabled = false;
        });
      });
    }

    ctx.registerPhotoEditor({
      syncUi: syncUi,
      scheduleCropRender: schedulePhotoCropRender,
    });
  }

  window.VP_EDITORS = window.VP_EDITORS || {};
  window.VP_EDITORS.photo = { bind: bind };
})();
