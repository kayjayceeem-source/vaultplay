/* KeepPlay v1.2.2 — Photo FullQuickEdit (Crop, Rotate, Flip, Gaussian Blur Brush & Rect, iOS Perspective/Tilt, Save) */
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

  // Exact same 3D projection & inscribed-crop math as app/photo_transforms.py
  function projectPoint3d(x, y, cx, cy, focal, rotZ, rotY, rotX) {
    var dx = x - cx;
    var dy = y - cy;
    var cz = Math.cos(rotZ), sz = Math.sin(rotZ);
    var x1 = dx * cz - dy * sz;
    var y1 = dx * sz + dy * cz;
    var cyR = Math.cos(rotY), syR = Math.sin(rotY);
    var x2 = x1 * cyR;
    var y2 = y1;
    var z2 = -x1 * syR;
    var cxR = Math.cos(rotX), sxR = Math.sin(rotX);
    var x3 = x2;
    var y3 = y2 * cxR - z2 * sxR;
    var z3 = y2 * sxR + z2 * cxR;
    var denom = Math.max(1e-4, focal - z3);
    var sc = focal / denom;
    return [cx + x3 * sc, cy + y3 * sc];
  }

  function pointInQuad(px, py, quad, cx, cy) {
    for (var i = 0; i < 4; i++) {
      var a = quad[i];
      var b = quad[(i + 1) % 4];
      var ex = b[0] - a[0];
      var ey = b[1] - a[1];
      var cc = ex * (cy - a[1]) - ey * (cx - a[0]);
      var pc = ex * (py - a[1]) - ey * (px - a[0]);
      if (cc === 0 || (pc * cc) <= 0) return false;
    }
    return true;
  }

  function computeInscribedScale(w, h, straighten, horizontal, vertical) {
    var st = (Number(straighten) || 0) * Math.PI / 180;
    var hz = (Number(horizontal) || 0) * Math.PI / 180;
    var vt = (Number(vertical) || 0) * Math.PI / 180;
    if (Math.abs(st) < 1e-5 && Math.abs(hz) < 1e-5 && Math.abs(vt) < 1e-5) return 1.0;
    var cx = w * 0.5, cy = h * 0.5;
    var focal = 1.65 * Math.max(w, h);
    var quad = [
      projectPoint3d(0, 0, cx, cy, focal, st, hz, vt),
      projectPoint3d(w, 0, cx, cy, focal, st, hz, vt),
      projectPoint3d(w, h, cx, cy, focal, st, hz, vt),
      projectPoint3d(0, h, cx, cy, focal, st, hz, vt),
    ];
    var lo = 0.05, hi = 1.0;
    for (var it = 0; it < 24; it++) {
      var mid = 0.5 * (lo + hi);
      var hw = 0.5 * w * mid, hh = 0.5 * h * mid;
      var ok = pointInQuad(cx - hw, cy - hh, quad, cx, cy)
        && pointInQuad(cx + hw, cy - hh, quad, cx, cy)
        && pointInQuad(cx + hw, cy + hh, quad, cx, cy)
        && pointInQuad(cx - hw, cy + hh, quad, cx, cy);
      if (ok) lo = mid; else hi = mid;
    }
    return Math.max(0.05, lo * 0.996);
  }

  function fmtDeg(val) {
    var n = Number(val) || 0;
    if (Math.abs(n) < 0.05) return "0°";
    var s = Math.abs(n - Math.round(n)) < 0.05 ? String(Math.round(n)) : n.toFixed(1);
    return (n > 0 ? "+" : "") + s + "°";
  }

  function bind(ctx) {
    if (bound) return;
    bound = true;

    var el = ctx.el;
    var photoCropRaf = 0;
    var photoLastCropKey = "";

    // v1.2.2 Tool state (blur & tilt)
    var blurActive = false;
    var blurPopupOpen = false;
    var blurMode = "brush"; // "brush" | "rect"
    var blurBrushSize = 44; // screen px diameter
    var blurStrength = 16;  // Gaussian blur px
    var selectedBlurRectIdx = -1;

    var tiltActive = false;
    var tiltAxis = "straighten"; // "straighten" | "vertical" | "horizontal"

    function ensureStateShapes(st) {
      if (!st.tilt) st.tilt = { straighten: 0, horizontal: 0, vertical: 0 };
      if (!st.blur) st.blur = { strokes: [], rects: [] };
      if (!Array.isArray(st.blur.strokes)) st.blur.strokes = [];
      if (!Array.isArray(st.blur.rects)) st.blur.rects = [];
      return st;
    }

    function hasTiltValues(st) {
      var t = st.tilt || {};
      return Math.abs(Number(t.straighten) || 0) > 0.05
        || Math.abs(Number(t.horizontal) || 0) > 0.05
        || Math.abs(Number(t.vertical) || 0) > 0.05;
    }

    function hasBlurEdits(st) {
      var b = st.blur || {};
      return (b.strokes && b.strokes.length > 0) || (b.rects && b.rects.length > 0);
    }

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

    function getUntransformedPhotoBounds() {
      var vpRect = el.photoViewport.getBoundingClientRect();
      var nw = el.photoImg.naturalWidth || el.photoImg.clientWidth || 1;
      var nh = el.photoImg.naturalHeight || el.photoImg.clientHeight || 1;
      var st = ctx.getPhotoEditState();
      var rot90 = (st.rotate % 180) !== 0;
      var effW = rot90 ? nh : nw;
      var effH = rot90 ? nw : nh;
      var maxW = Math.max(48, el.photoImg.clientWidth || vpRect.width * 0.85);
      var maxH = Math.max(48, el.photoImg.clientHeight || vpRect.height * 0.85);
      var sc = Math.min(maxW / effW, maxH / effH);
      var rw = Math.max(48, Math.round(effW * sc));
      var rh = Math.max(48, Math.round(effH * sc));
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

    // ===== LIVE GAUSSIAN BLUR CANVAS & RECTANGLE OVERLAY =====
    function renderBlurCanvas() {
      var canvas = el.photoBlurCanvas;
      var rectsLayer = el.photoBlurRectsLayer;
      if (!canvas) return;
      var st = ensureStateShapes(ctx.getPhotoEditState());
      var isEdit = ctx.getMode() === "photo-edit";
      var showCanvas = isEdit && (blurActive || hasBlurEdits(st));
      canvas.hidden = !showCanvas;
      if (rectsLayer) rectsLayer.hidden = !(isEdit && blurActive && blurMode === "rect" && st.blur.rects.length > 0);
      if (!showCanvas) return;

      var b = getPhotoRenderBounds();
      var w = Math.max(1, Math.round(b.width));
      var h = Math.max(1, Math.round(b.height));
      canvas.style.left = Math.round(b.offsetX) + "px";
      canvas.style.top = Math.round(b.offsetY) + "px";
      canvas.style.width = w + "px";
      canvas.style.height = h + "px";
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      canvas.classList.toggle("brush-mode", blurActive && blurMode === "brush");
      canvas.classList.toggle("rect-mode", blurActive && blurMode === "rect");
      canvas.style.pointerEvents = blurActive ? "auto" : "none";

      if (rectsLayer) {
        rectsLayer.style.left = Math.round(b.offsetX) + "px";
        rectsLayer.style.top = Math.round(b.offsetY) + "px";
        rectsLayer.style.width = w + "px";
        rectsLayer.style.height = h + "px";
      }

      var c2d = canvas.getContext("2d");
      if (!c2d) return;
      c2d.clearRect(0, 0, w, h);

      var strokes = st.blur.strokes;
      var rects = st.blur.rects;
      if ((!strokes.length && !rects.length) || !el.photoImg.complete || !el.photoImg.naturalWidth) {
        renderBlurRectHandles(b);
        return;
      }

      var minDim = Math.min(w, h);
      var sigmaScale = minDim / 720.0;

      // Helper: produce a blurred offscreen snapshot of the photo at a given strength
      var blurCache = {};
      function getBlurredOffscreen(strength) {
        var key = String(Math.round(strength));
        if (blurCache[key]) return blurCache[key];
        var off = document.createElement("canvas");
        off.width = w;
        off.height = h;
        var octx = off.getContext("2d");
        var px = Math.max(1, Math.min(48, strength * sigmaScale));
        octx.filter = "blur(" + px.toFixed(1) + "px)";
        octx.drawImage(el.photoImg, 0, 0, w, h);
        blurCache[key] = off;
        return off;
      }

      // 1. Draw blurred rectangles
      for (var rIdx = 0; rIdx < rects.length; rIdx++) {
        var r = rects[rIdx];
        var rx = Math.round(r.x * w);
        var ry = Math.round(r.y * h);
        var rw = Math.max(2, Math.round(r.w * w));
        var rh = Math.max(2, Math.round(r.h * h));
        var blurredR = getBlurredOffscreen(r.strength || blurStrength);
        c2d.save();
        c2d.beginPath();
        c2d.rect(rx, ry, rw, rh);
        c2d.clip();
        c2d.drawImage(blurredR, 0, 0);
        c2d.restore();
      }

      // 2. Draw blurred brush strokes via soft mask composite
      if (strokes.length) {
        var maskCanvas = document.createElement("canvas");
        maskCanvas.width = w;
        maskCanvas.height = h;
        var mctx = maskCanvas.getContext("2d");

        var tmpCanvas = document.createElement("canvas");
        tmpCanvas.width = w;
        tmpCanvas.height = h;
        var tctx = tmpCanvas.getContext("2d");

        for (var sIdx = 0; sIdx < strokes.length; sIdx++) {
          var s = strokes[sIdx];
          if (!s.points || !s.points.length) continue;
          var rPx = Math.max(2, (s.radius || 0.04) * minDim);
          mctx.clearRect(0, 0, w, h);
          mctx.save();
          mctx.lineCap = "round";
          mctx.lineJoin = "round";
          mctx.strokeStyle = "#fff";
          mctx.fillStyle = "#fff";
          mctx.lineWidth = rPx * 2;
          if (s.points.length === 1) {
            mctx.beginPath();
            mctx.arc(s.points[0][0] * w, s.points[0][1] * h, rPx, 0, Math.PI * 2);
            mctx.fill();
          } else {
            mctx.beginPath();
            mctx.moveTo(s.points[0][0] * w, s.points[0][1] * h);
            for (var p = 1; p < s.points.length; p++) {
              mctx.lineTo(s.points[p][0] * w, s.points[p][1] * h);
            }
            mctx.stroke();
          }
          mctx.restore();

          tctx.clearRect(0, 0, w, h);
          tctx.globalCompositeOperation = "source-over";
          tctx.drawImage(getBlurredOffscreen(s.strength || blurStrength), 0, 0);
          tctx.globalCompositeOperation = "destination-in";
          tctx.drawImage(maskCanvas, 0, 0);
          tctx.globalCompositeOperation = "source-over";
          c2d.drawImage(tmpCanvas, 0, 0);
        }
      }

      renderBlurRectHandles(b);
    }

    function renderBlurRectHandles(b) {
      var layer = el.photoBlurRectsLayer;
      if (!layer) return;
      var st = ensureStateShapes(ctx.getPhotoEditState());
      layer.textContent = "";
      if (!(ctx.getMode() === "photo-edit" && blurActive && blurMode === "rect")) {
        layer.hidden = true;
        return;
      }
      var rects = st.blur.rects;
      layer.hidden = rects.length === 0;
      if (!rects.length) return;
      var w = b.width;
      var h = b.height;

      rects.forEach(function (r, idx) {
        var box = document.createElement("div");
        box.className = "photo-blur-rect" + (idx === selectedBlurRectIdx ? " selected" : "");
        box.setAttribute("data-blur-rect-idx", String(idx));
        box.style.left = Math.round(r.x * w) + "px";
        box.style.top = Math.round(r.y * h) + "px";
        box.style.width = Math.max(12, Math.round(r.w * w)) + "px";
        box.style.height = Math.max(12, Math.round(r.h * h)) + "px";

        ["nw", "ne", "sw", "se"].forEach(function (corner) {
          var handle = document.createElement("span");
          handle.className = "photo-blur-rect-h " + corner;
          handle.setAttribute("data-rect-handle", corner);
          box.appendChild(handle);
        });

        if (idx === selectedBlurRectIdx) {
          var delBtn = document.createElement("button");
          delBtn.type = "button";
          delBtn.className = "photo-blur-rect-del";
          delBtn.setAttribute("aria-label", "블러 사각형 삭제");
          delBtn.title = "삭제";
          delBtn.textContent = "×";
          delBtn.addEventListener("pointerdown", function (ev) { ev.stopPropagation(); });
          delBtn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            ctx.pushPhotoUndo();
            st.blur.rects.splice(idx, 1);
            selectedBlurRectIdx = -1;
            renderBlurCanvas();
            syncUi();
          });
          box.appendChild(delBtn);
        }

        bindBlurRectDrag(box, idx);
        layer.appendChild(box);
      });
    }

    function bindBlurRectDrag(box, idx) {
      var drag = null;
      box.addEventListener("pointerdown", function (e) {
        if (e.target && e.target.classList && e.target.classList.contains("photo-blur-rect-del")) return;
        e.stopPropagation();
        e.preventDefault();
        var st = ensureStateShapes(ctx.getPhotoEditState());
        var r = st.blur.rects[idx];
        if (!r) return;
        selectedBlurRectIdx = idx;
        ctx.pushPhotoUndo();
        var b = getPhotoRenderBounds();
        var hEl = e.target && e.target.closest ? e.target.closest(".photo-blur-rect-h") : null;
        drag = {
          handle: hEl ? hEl.getAttribute("data-rect-handle") : "move",
          startX: e.clientX,
          startY: e.clientY,
          bounds: b,
          orig: { x: r.x, y: r.y, w: r.w, h: r.h },
        };
        box.setPointerCapture(e.pointerId);
        // Update selection highlight without rebuilding the DOM mid-drag
        el.photoBlurRectsLayer.querySelectorAll(".photo-blur-rect").forEach(function (node) {
          node.classList.toggle("selected", Number(node.getAttribute("data-blur-rect-idx")) === idx);
        });
      });
      box.addEventListener("pointermove", function (e) {
        if (!drag) return;
        var st = ensureStateShapes(ctx.getPhotoEditState());
        var r = st.blur.rects[idx];
        if (!r) return;
        var b = drag.bounds;
        var dx = (e.clientX - drag.startX) / b.width;
        var dy = (e.clientY - drag.startY) / b.height;
        var minFrac = 0.03;
        if (drag.handle === "move") {
          r.x = ctx.clamp(drag.orig.x + dx, 0, 1 - drag.orig.w);
          r.y = ctx.clamp(drag.orig.y + dy, 0, 1 - drag.orig.h);
        } else {
          var left = drag.orig.x;
          var top = drag.orig.y;
          var right = drag.orig.x + drag.orig.w;
          var bottom = drag.orig.y + drag.orig.h;
          if (drag.handle.indexOf("w") !== -1) left = ctx.clamp(left + dx, 0, right - minFrac);
          if (drag.handle.indexOf("e") !== -1) right = ctx.clamp(right + dx, left + minFrac, 1);
          if (drag.handle.indexOf("n") !== -1) top = ctx.clamp(top + dy, 0, bottom - minFrac);
          if (drag.handle.indexOf("s") !== -1) bottom = ctx.clamp(bottom + dy, top + minFrac, 1);
          r.x = left; r.y = top; r.w = right - left; r.h = bottom - top;
        }
        box.style.left = Math.round(r.x * b.width) + "px";
        box.style.top = Math.round(r.y * b.height) + "px";
        box.style.width = Math.max(12, Math.round(r.w * b.width)) + "px";
        box.style.height = Math.max(12, Math.round(r.h * b.height)) + "px";
        renderBlurCanvasOnly(b);
      });
      function finish() {
        if (!drag) return;
        drag = null;
        renderBlurCanvas();
      }
      box.addEventListener("pointerup", finish);
      box.addEventListener("pointercancel", finish);
    }

    function renderBlurCanvasOnly(b) {
      // Lightweight redraw of canvas pixels while dragging a rect without rebuilding DOM handles
      var savedLayer = el.photoBlurRectsLayer;
      el.photoBlurRectsLayer = null;
      renderBlurCanvas();
      el.photoBlurRectsLayer = savedLayer;
    }

    // ===== LIVE iOS 3x3 TILT FRAMING OVERLAY =====
    function renderTiltOverlay() {
      var overlay = el.photoTiltOverlay;
      var frame = el.photoTiltFrame;
      if (!overlay || !frame) return;
      var st = ensureStateShapes(ctx.getPhotoEditState());
      var show = ctx.getMode() === "photo-edit" && tiltActive;
      overlay.hidden = !show;
      if (!show) return;

      var b = getUntransformedPhotoBounds();
      var scale = computeInscribedScale(b.width, b.height, st.tilt.straighten, st.tilt.horizontal, st.tilt.vertical);
      var fw = Math.max(32, Math.round(b.width * scale));
      var fh = Math.max(32, Math.round(b.height * scale));
      var fx = Math.round(b.offsetX + (b.width - fw) * 0.5);
      var fy = Math.round(b.offsetY + (b.height - fh) * 0.5);
      var vpW = Math.round(b.vpW);
      var vpH = Math.round(b.vpH);

      frame.style.transform = "translate3d(" + fx + "px," + fy + "px,0)";
      frame.style.width = fw + "px";
      frame.style.height = fh + "px";

      var mt = overlay.querySelector(".tilt-mask-t");
      var mb = overlay.querySelector(".tilt-mask-b");
      var ml = overlay.querySelector(".tilt-mask-l");
      var mr = overlay.querySelector(".tilt-mask-r");
      if (mt) mt.style.height = Math.max(0, fy) + "px";
      if (mb) { mb.style.top = (fy + fh) + "px"; mb.style.height = Math.max(0, vpH - fy - fh) + "px"; }
      if (ml) { ml.style.top = fy + "px"; ml.style.height = fh + "px"; ml.style.width = Math.max(0, fx) + "px"; }
      if (mr) { mr.style.top = fy + "px"; mr.style.height = fh + "px"; mr.style.left = (fx + fw) + "px"; mr.style.width = Math.max(0, vpW - fx - fw) + "px"; }
    }

    function syncTiltControls() {
      var st = ensureStateShapes(ctx.getPhotoEditState());
      var t = st.tilt;
      if (el.photoTiltValStraighten) el.photoTiltValStraighten.textContent = fmtDeg(t.straighten);
      if (el.photoTiltValVertical) el.photoTiltValVertical.textContent = fmtDeg(t.vertical);
      if (el.photoTiltValHorizontal) el.photoTiltValHorizontal.textContent = fmtDeg(t.horizontal);
      if (el.photoTiltPanel) {
        el.photoTiltPanel.querySelectorAll("[data-tilt-axis]").forEach(function (btn) {
          var ax = btn.getAttribute("data-tilt-axis");
          var active = ax === tiltAxis;
          btn.classList.toggle("active", active);
          btn.setAttribute("aria-selected", active ? "true" : "false");
          btn.classList.toggle("has-val", Math.abs(Number(t[ax]) || 0) > 0.05);
        });
      }
      if (el.photoTiltRange) {
        var lim = tiltAxis === "straighten" ? 45 : 30;
        el.photoTiltRange.min = String(-lim);
        el.photoTiltRange.max = String(lim);
        el.photoTiltRange.step = "0.5";
        el.photoTiltRange.value = String(Number(t[tiltAxis]) || 0);
      }
    }

    function syncBlurControls() {
      if (el.photoBlurPopup) {
        el.photoBlurPopup.querySelectorAll("[data-blur-mode]").forEach(function (btn) {
          btn.classList.toggle("active", btn.getAttribute("data-blur-mode") === blurMode);
        });
      }
      if (el.photoBlurSizeRow) el.photoBlurSizeRow.hidden = blurMode !== "brush";
      if (el.photoBlurSizeRange) el.photoBlurSizeRange.value = String(blurBrushSize);
      if (el.photoBlurSizeVal) el.photoBlurSizeVal.textContent = blurBrushSize + "px";
      if (el.photoBlurStrengthRange) el.photoBlurStrengthRange.value = String(blurStrength);
      if (el.photoBlurStrengthVal) el.photoBlurStrengthVal.textContent = blurStrength + "px";
    }

    function closeSubPanels() {
      blurPopupOpen = false;
      if (el.photoBlurPopup) el.photoBlurPopup.hidden = true;
      if (el.photoBlurCursor) el.photoBlurCursor.hidden = true;
    }

    function syncUi() {
      var st = ensureStateShapes(ctx.getPhotoEditState());
      var isEdit = ctx.getMode() === "photo-edit";
      if (!isEdit) {
        blurActive = false;
        blurPopupOpen = false;
        tiltActive = false;
        if (el.photoBlurPopup) el.photoBlurPopup.hidden = true;
        if (el.photoTiltPanel) el.photoTiltPanel.hidden = true;
        if (el.photoTiltOverlay) el.photoTiltOverlay.hidden = true;
        if (el.photoBlurCanvas) el.photoBlurCanvas.hidden = true;
        if (el.photoBlurRectsLayer) el.photoBlurRectsLayer.hidden = true;
        if (el.photoBlurCursor) el.photoBlurCursor.hidden = true;
        return;
      }

      if (el.photoToolCrop) el.photoToolCrop.classList.toggle("active", ctx.isPhotoCropActive() || !!st.crop);
      if (el.photoToolTilt) el.photoToolTilt.classList.toggle("active", tiltActive || hasTiltValues(st));
      if (el.photoToolBlur) el.photoToolBlur.classList.toggle("active", blurActive || hasBlurEdits(st));
      if (el.photoToolFlipH) el.photoToolFlipH.classList.toggle("active", !!st.flipH);
      if (el.photoToolFlipV) el.photoToolFlipV.classList.toggle("active", !!st.flipV);
      if (el.photoSaveOverwrite) el.photoSaveOverwrite.classList.toggle("active", st.saveMode === "overwrite");
      if (el.photoSaveCopy) el.photoSaveCopy.classList.toggle("active", st.saveMode !== "overwrite");

      if (el.photoCropAspectBar) {
        el.photoCropAspectBar.hidden = !ctx.isPhotoCropActive();
        el.photoCropAspectBar.querySelectorAll("[data-photo-aspect]").forEach(function (b) {
          b.classList.toggle("active", b.getAttribute("data-photo-aspect") === (st.cropAspect || "free"));
        });
      }
      if (el.photoBlurPopup) el.photoBlurPopup.hidden = !(blurActive && blurPopupOpen);
      if (el.photoTiltPanel) el.photoTiltPanel.hidden = !tiltActive;

      syncBlurControls();
      syncTiltControls();
      renderTiltOverlay();
      renderBlurCanvas();
      if (ctx.isPhotoCropActive()) schedulePhotoCropRender();
    }

    // ===== TOOL BUTTONS =====
    if (el.photoToolCrop) {
      el.photoToolCrop.addEventListener("click", function () {
        var next = !ctx.isPhotoCropActive();
        if (next) {
          blurActive = false; blurPopupOpen = false; tiltActive = false;
        }
        ctx.setPhotoCropActive(next);
        var st = ctx.getPhotoEditState();
        if (next && !st.crop) st.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
        if (el.photoCropOverlay) el.photoCropOverlay.hidden = !next;
        photoLastCropKey = "";
        syncUi();
      });
    }

    if (el.photoToolTilt) {
      el.photoToolTilt.addEventListener("click", function (ev) {
        ev.stopPropagation();
        tiltActive = !tiltActive;
        if (tiltActive) {
          blurActive = false;
          blurPopupOpen = false;
          ctx.setPhotoCropActive(false);
          if (el.photoCropOverlay) el.photoCropOverlay.hidden = true;
        }
        syncUi();
      });
    }

    if (el.photoToolBlur) {
      el.photoToolBlur.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (!blurActive) {
          blurActive = true;
          blurPopupOpen = true;
          tiltActive = false;
          ctx.setPhotoCropActive(false);
          if (el.photoCropOverlay) el.photoCropOverlay.hidden = true;
        } else {
          blurPopupOpen = !blurPopupOpen;
        }
        syncUi();
      });
    }

    // Standing UX dismissal rule: clicking outside blur popup dismisses popup cleanly
    document.addEventListener("pointerdown", function (ev) {
      if (ctx.getMode() !== "photo-edit") return;
      if (blurPopupOpen && el.photoBlurPopup && !el.photoBlurPopup.hidden) {
        var inPop = el.photoBlurPopup.contains(ev.target);
        var inBtn = el.photoToolBlur && el.photoToolBlur.contains(ev.target);
        if (!inPop && !inBtn) {
          blurPopupOpen = false;
          el.photoBlurPopup.hidden = true;
        }
      }
    }, true);

    // ===== BLUR POPUP CONTROLS =====
    if (el.photoBlurPopup) {
      el.photoBlurPopup.querySelectorAll("[data-blur-mode]").forEach(function (btn) {
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          blurMode = btn.getAttribute("data-blur-mode") === "rect" ? "rect" : "brush";
          if (blurMode === "brush" && el.photoBlurCursor) el.photoBlurCursor.hidden = true;
          syncUi();
        });
      });
    }
    if (el.photoBlurSizeRange) {
      el.photoBlurSizeRange.addEventListener("input", function () {
        blurBrushSize = Math.max(12, Math.min(120, Number(el.photoBlurSizeRange.value) || 44));
        if (el.photoBlurSizeVal) el.photoBlurSizeVal.textContent = blurBrushSize + "px";
        if (el.photoBlurCursor) {
          el.photoBlurCursor.style.width = blurBrushSize + "px";
          el.photoBlurCursor.style.height = blurBrushSize + "px";
        }
      });
    }
    if (el.photoBlurStrengthRange) {
      el.photoBlurStrengthRange.addEventListener("input", function () {
        blurStrength = Math.max(4, Math.min(40, Number(el.photoBlurStrengthRange.value) || 16));
        if (el.photoBlurStrengthVal) el.photoBlurStrengthVal.textContent = blurStrength + "px";
        var st = ensureStateShapes(ctx.getPhotoEditState());
        if (blurMode === "rect" && selectedBlurRectIdx >= 0 && st.blur.rects[selectedBlurRectIdx]) {
          st.blur.rects[selectedBlurRectIdx].strength = blurStrength;
          renderBlurCanvas();
        }
      });
    }
    if (el.photoBlurUndoBtn) {
      el.photoBlurUndoBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (!ctx.popPhotoUndo()) return;
        selectedBlurRectIdx = -1;
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }
    if (el.photoBlurClearBtn) {
      el.photoBlurClearBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var st = ensureStateShapes(ctx.getPhotoEditState());
        if (!hasBlurEdits(st)) return;
        ctx.pushPhotoUndo();
        st.blur.strokes = [];
        st.blur.rects = [];
        selectedBlurRectIdx = -1;
        syncUi();
      });
    }

    // ===== BLUR CANVAS POINTER INTERACTION (CIRCLE CURSOR + BRUSH + RECTANGLE DRAW) =====
    if (el.photoBlurCanvas) {
      var activeStroke = null;
      var newRectDrag = null;

      function updateCircleCursor(ev) {
        var cur = el.photoBlurCursor;
        if (!cur) return;
        if (!(blurActive && blurMode === "brush" && ctx.getMode() === "photo-edit")) {
          cur.hidden = true;
          return;
        }
        var vpRect = el.photoViewport.getBoundingClientRect();
        var x = ev.clientX - vpRect.left - blurBrushSize * 0.5;
        var y = ev.clientY - vpRect.top - blurBrushSize * 0.5;
        cur.hidden = false;
        cur.style.width = blurBrushSize + "px";
        cur.style.height = blurBrushSize + "px";
        cur.style.transform = "translate3d(" + Math.round(x) + "px," + Math.round(y) + "px,0)";
      }

      el.photoBlurCanvas.addEventListener("pointerenter", updateCircleCursor);
      el.photoBlurCanvas.addEventListener("pointerleave", function () {
        if (el.photoBlurCursor) el.photoBlurCursor.hidden = true;
      });

      el.photoBlurCanvas.addEventListener("pointerdown", function (ev) {
        if (!blurActive || ctx.getMode() !== "photo-edit") return;
        ev.stopPropagation();
        ev.preventDefault();
        var rect = el.photoBlurCanvas.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return;
        var nx = ctx.clamp((ev.clientX - rect.left) / rect.width, 0, 1);
        var ny = ctx.clamp((ev.clientY - rect.top) / rect.height, 0, 1);
        var st = ensureStateShapes(ctx.getPhotoEditState());

        if (blurMode === "brush") {
          ctx.pushPhotoUndo();
          var minDim = Math.min(rect.width, rect.height);
          var radiusNorm = ctx.clamp((blurBrushSize * 0.5) / Math.max(1, minDim), 0.004, 0.24);
          activeStroke = {
            points: [[Number(nx.toFixed(4)), Number(ny.toFixed(4))]],
            radius: Number(radiusNorm.toFixed(4)),
            strength: blurStrength,
          };
          st.blur.strokes.push(activeStroke);
          el.photoBlurCanvas.setPointerCapture(ev.pointerId);
          updateCircleCursor(ev);
          renderBlurCanvas();
        } else {
          // Rectangle draw mode
          ctx.pushPhotoUndo();
          var newRect = { x: nx, y: ny, w: 0.01, h: 0.01, strength: blurStrength };
          st.blur.rects.push(newRect);
          selectedBlurRectIdx = st.blur.rects.length - 1;
          newRectDrag = { startX: nx, startY: ny, rect: newRect, bounds: rect };
          el.photoBlurCanvas.setPointerCapture(ev.pointerId);
          renderBlurCanvas();
        }
      });

      el.photoBlurCanvas.addEventListener("pointermove", function (ev) {
        updateCircleCursor(ev);
        if (activeStroke) {
          var rect = el.photoBlurCanvas.getBoundingClientRect();
          var nx = ctx.clamp((ev.clientX - rect.left) / Math.max(1, rect.width), 0, 1);
          var ny = ctx.clamp((ev.clientY - rect.top) / Math.max(1, rect.height), 0, 1);
          var pts = activeStroke.points;
          var last = pts[pts.length - 1];
          if (!last || Math.hypot(nx - last[0], ny - last[1]) >= 0.004) {
            if (pts.length < 950) pts.push([Number(nx.toFixed(4)), Number(ny.toFixed(4))]);
            renderBlurCanvas();
          }
        } else if (newRectDrag) {
          var b = newRectDrag.bounds;
          var cx = ctx.clamp((ev.clientX - b.left) / Math.max(1, b.width), 0, 1);
          var cy = ctx.clamp((ev.clientY - b.top) / Math.max(1, b.height), 0, 1);
          var x0 = Math.min(newRectDrag.startX, cx);
          var y0 = Math.min(newRectDrag.startY, cy);
          var x1 = Math.max(newRectDrag.startX, cx);
          var y1 = Math.max(newRectDrag.startY, cy);
          newRectDrag.rect.x = Number(x0.toFixed(4));
          newRectDrag.rect.y = Number(y0.toFixed(4));
          newRectDrag.rect.w = Number(Math.max(0.02, x1 - x0).toFixed(4));
          newRectDrag.rect.h = Number(Math.max(0.02, y1 - y0).toFixed(4));
          renderBlurCanvas();
        }
      });

      function endBlurDraw() {
        if (activeStroke) {
          activeStroke = null;
          syncUi();
        }
        if (newRectDrag) {
          var st = ensureStateShapes(ctx.getPhotoEditState());
          // Discard accidental tiny click-without-drag
          if (newRectDrag.rect.w < 0.025 && newRectDrag.rect.h < 0.025) {
            st.blur.rects.pop();
            selectedBlurRectIdx = -1;
          }
          newRectDrag = null;
          syncUi();
        }
      }
      el.photoBlurCanvas.addEventListener("pointerup", endBlurDraw);
      el.photoBlurCanvas.addEventListener("pointercancel", endBlurDraw);
    }

    // Delete key deletes selected blur rectangle
    window.addEventListener("keydown", function (ev) {
      if (ctx.getMode() !== "photo-edit" || !blurActive || blurMode !== "rect") return;
      if (selectedBlurRectIdx < 0) return;
      if (ev.key !== "Delete" && ev.key !== "Backspace") return;
      var st = ensureStateShapes(ctx.getPhotoEditState());
      if (!st.blur.rects[selectedBlurRectIdx]) return;
      ev.preventDefault();
      ctx.pushPhotoUndo();
      st.blur.rects.splice(selectedBlurRectIdx, 1);
      selectedBlurRectIdx = -1;
      syncUi();
    });

    // ===== TILT / PERSPECTIVE PANEL CONTROLS =====
    if (el.photoTiltPanel) {
      el.photoTiltPanel.querySelectorAll("[data-tilt-axis]").forEach(function (btn) {
        btn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          tiltAxis = btn.getAttribute("data-tilt-axis") || "straighten";
          syncTiltControls();
        });
        btn.addEventListener("dblclick", function (ev) {
          ev.stopPropagation();
          var ax = btn.getAttribute("data-tilt-axis") || "straighten";
          var st = ensureStateShapes(ctx.getPhotoEditState());
          if (Math.abs(Number(st.tilt[ax]) || 0) < 0.05) return;
          ctx.pushPhotoUndo();
          st.tilt[ax] = 0;
          ctx.applyPhotoEditTransform();
          syncUi();
        });
      });
    }

    if (el.photoTiltRange) {
      var tiltUndoPushed = false;
      el.photoTiltRange.addEventListener("pointerdown", function () { tiltUndoPushed = false; });
      el.photoTiltRange.addEventListener("input", function () {
        var st = ensureStateShapes(ctx.getPhotoEditState());
        if (!tiltUndoPushed) {
          ctx.pushPhotoUndo();
          tiltUndoPushed = true;
        }
        var lim = tiltAxis === "straighten" ? 45 : 30;
        st.tilt[tiltAxis] = ctx.clamp(Number(el.photoTiltRange.value) || 0, -lim, lim);
        ctx.applyPhotoEditTransform();
        syncTiltControls();
        renderTiltOverlay();
      });
      el.photoTiltRange.addEventListener("change", function () {
        tiltUndoPushed = false;
        syncUi();
      });
    }

    if (el.photoTiltAxisReset) {
      el.photoTiltAxisReset.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var st = ensureStateShapes(ctx.getPhotoEditState());
        if (Math.abs(Number(st.tilt[tiltAxis]) || 0) < 0.05) return;
        ctx.pushPhotoUndo();
        st.tilt[tiltAxis] = 0;
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }

    if (el.photoTiltResetAll) {
      el.photoTiltResetAll.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var st = ensureStateShapes(ctx.getPhotoEditState());
        if (!hasTiltValues(st)) return;
        ctx.pushPhotoUndo();
        st.tilt = { straighten: 0, horizontal: 0, vertical: 0 };
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }

    // ===== EXISTING ROTATE / FLIP / UNDO / RESET / CROP / SAVE =====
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
        selectedBlurRectIdx = -1;
        ctx.applyPhotoEditTransform();
        syncUi();
      });
    }
    if (el.photoToolReset) {
      el.photoToolReset.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        ctx.resetPhotoEditState();
        ctx.setPhotoCropActive(false);
        blurActive = false;
        blurPopupOpen = false;
        tiltActive = false;
        selectedBlurRectIdx = -1;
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
        var st = ensureStateShapes(ctx.getPhotoEditState());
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
          tilt: hasTiltValues(st) ? {
            straighten: Number((Number(st.tilt.straighten) || 0).toFixed(2)),
            horizontal: Number((Number(st.tilt.horizontal) || 0).toFixed(2)),
            vertical: Number((Number(st.tilt.vertical) || 0).toFixed(2)),
          } : null,
          blur: hasBlurEdits(st) ? {
            strokes: st.blur.strokes,
            rects: st.blur.rects.map(function (r) {
              return {
                x: Number(r.x.toFixed(4)),
                y: Number(r.y.toFixed(4)),
                w: Number(r.w.toFixed(4)),
                h: Number(r.h.toFixed(4)),
                strength: Number((r.strength || blurStrength).toFixed(1)),
              };
            }),
          } : null,
          save_mode: st.saveMode === "overwrite" ? "overwrite" : "copy",
        };
        window.VP_API.editPhoto(media.id, payload).then(function (updated) {
          ctx.removeMinimizedEdit(media.id);
          closeSubPanels();
          blurActive = false;
          tiltActive = false;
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

    window.addEventListener("resize", function () {
      if (ctx.getMode() !== "photo-edit") return;
      renderTiltOverlay();
      renderBlurCanvas();
      if (ctx.isPhotoCropActive()) schedulePhotoCropRender();
    });

    ctx.registerPhotoEditor({
      syncUi: syncUi,
      scheduleCropRender: schedulePhotoCropRender,
    });
  }

  window.VP_EDITORS = window.VP_EDITORS || {};
  window.VP_EDITORS.photo = { bind: bind };
})();
