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
    var lo = 0.0, hi = 1.0;
    for (var it = 0; it < 24; it++) {
      var mid = 0.5 * (lo + hi);
      var hw = 0.5 * w * mid, hh = 0.5 * h * mid;
      var ok = pointInQuad(cx - hw, cy - hh, quad, cx, cy)
        && pointInQuad(cx + hw, cy - hh, quad, cx, cy)
        && pointInQuad(cx + hw, cy + hh, quad, cx, cy)
        && pointInQuad(cx - hw, cy + hh, quad, cx, cy);
      if (ok) lo = mid; else hi = mid;
    }
    // Same floor as server compute_inscribed_scale (thin images must not be floored).
    return Math.max(1e-6, lo * 0.996);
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
    var colorPopupOpen = false;
    var COLOR_PRESETS = {
      original: { brightness: 0, contrast: 0, saturation: 1, temperature: 0 },
      vivid: { brightness: 0.05, contrast: 0.18, saturation: 1.35, temperature: 0.05 },
      warm: { brightness: 0.04, contrast: 0.06, saturation: 1.12, temperature: 0.38 },
      cinematic: { brightness: -0.04, contrast: 0.24, saturation: 0.85, temperature: -0.18 },
      bw: { brightness: 0, contrast: 0.18, saturation: 0, temperature: 0 },
    };

    function ensureStateShapes(st) {
      if (!st.tilt) st.tilt = { straighten: 0, horizontal: 0, vertical: 0 };
      if (!st.blur) st.blur = { strokes: [], rects: [] };
      if (!Array.isArray(st.blur.strokes)) st.blur.strokes = [];
      if (!Array.isArray(st.blur.rects)) st.blur.rects = [];
      if (!st.color) st.color = { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" };
      return st;
    }

    function hasColorEdits(st) {
      var c = st && st.color;
      if (!c) return false;
      return (
        Math.abs(Number(c.brightness) || 0) > 1e-3 ||
        Math.abs(Number(c.contrast) || 0) > 1e-3 ||
        Math.abs((c.saturation !== undefined ? Number(c.saturation) : 1) - 1) > 1e-3 ||
        Math.abs(Number(c.temperature) || 0) > 1e-3
      );
    }

    function colorCssFilter(c) {
      if (!c) return "";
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
      return parts.join(" ");
    }

    function applyPhotoColorPreview() {
      var st = ensureStateShapes(ctx.getPhotoEditState());
      var flt = ctx.getMode() === "photo-edit" ? colorCssFilter(st.color) : "";
      if (el.photoImg) el.photoImg.style.filter = flt;
    }

    function syncColorControls() {
      var st = ensureStateShapes(ctx.getPhotoEditState());
      var c = st.color;
      var bEl = document.getElementById("photoColorBright");
      var cEl = document.getElementById("photoColorContrast");
      var sEl = document.getElementById("photoColorSat");
      var tEl = document.getElementById("photoColorTemp");
      if (bEl) bEl.value = String(c.brightness || 0);
      if (cEl) cEl.value = String(c.contrast || 0);
      if (sEl) sEl.value = String(c.saturation !== undefined ? c.saturation : 1);
      if (tEl) tEl.value = String(c.temperature || 0);
      var bv = document.getElementById("photoColorBrightVal");
      var cv = document.getElementById("photoColorContrastVal");
      var sv = document.getElementById("photoColorSatVal");
      var tv = document.getElementById("photoColorTempVal");
      if (bv) bv.textContent = String(Math.round((Number(c.brightness) || 0) * 100));
      if (cv) cv.textContent = String(Math.round((Number(c.contrast) || 0) * 100));
      if (sv) sv.textContent = Math.round((c.saturation !== undefined ? Number(c.saturation) : 1) * 100) + "%";
      if (tv) tv.textContent = String(Math.round((Number(c.temperature) || 0) * 100));
      if (el.photoColorPopup) {
        el.photoColorPopup.hidden = !(ctx.getMode() === "photo-edit" && colorPopupOpen);
        el.photoColorPopup.querySelectorAll("[data-photo-color-preset]").forEach(function (btn) {
          btn.classList.toggle("active", btn.getAttribute("data-photo-color-preset") === (c.preset || "original"));
        });
      }
      if (el.photoToolColor) el.photoToolColor.classList.toggle("active", colorPopupOpen || hasColorEdits(st));
      if (el.photoToolRedo) el.photoToolRedo.disabled = !(ctx.canPhotoRedo && ctx.canPhotoRedo());
      if (el.photoToolUndo) el.photoToolUndo.disabled = !(ctx.canPhotoUndo && ctx.canPhotoUndo());
      applyPhotoColorPreview();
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

    // ===== H1: source-image <-> screen mapping via the photo's CSS transform =====
    // Blur strokes/rects are stored in SOURCE-image normalized coordinates and the
    // server applies blur BEFORE rotate/flip/tilt/crop. The overlay canvas is laid
    // out exactly over the untransformed <img> box and given the same CSS
    // transform, so the preview shows precisely what the server will save.
    function solveLinear8(a, b) {
      var n = 8;
      var mat = a.map(function (row, i) { return row.concat([b[i]]); });
      for (var col = 0; col < n; col++) {
        var piv = col;
        for (var r = col + 1; r < n; r++) {
          if (Math.abs(mat[r][col]) > Math.abs(mat[piv][col])) piv = r;
        }
        var tmp = mat[col]; mat[col] = mat[piv]; mat[piv] = tmp;
        var div = mat[col][col];
        if (Math.abs(div) < 1e-12) return null;
        for (var j = col; j <= n; j++) mat[col][j] /= div;
        for (var r2 = 0; r2 < n; r2++) {
          if (r2 === col) continue;
          var f = mat[r2][col];
          if (f !== 0) {
            for (var j2 = col; j2 <= n; j2++) mat[r2][j2] -= f * mat[col][j2];
          }
        }
      }
      return mat.map(function (row) { return row[n]; });
    }

    // Homography mapping dstPts -> srcPts (4 point pairs).
    function homographyFrom(dstPts, srcPts) {
      var a = [], b = [];
      for (var i = 0; i < 4; i++) {
        var x = dstPts[i][0], y = dstPts[i][1], u = srcPts[i][0], v = srcPts[i][1];
        a.push([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.push(u);
        a.push([0, 0, 0, x, y, 1, -v * x, -v * y]); b.push(v);
      }
      var hm = solveLinear8(a, b);
      if (!hm) return null;
      return function (x, y) {
        var d = hm[6] * x + hm[7] * y + 1;
        if (Math.abs(d) < 1e-12) d = 1e-12;
        return [(hm[0] * x + hm[1] * y + hm[2]) / d, (hm[3] * x + hm[4] * y + hm[5]) / d];
      };
    }

    function layoutOffsetWithin(node, ancestor) {
      var left = 0, top = 0, cur = node;
      while (cur && cur !== ancestor) {
        left += cur.offsetLeft;
        top += cur.offsetTop;
        var parent = cur.offsetParent;
        if (parent && parent !== ancestor && ancestor.contains(parent)) {
          left += parent.clientLeft;
          top += parent.clientTop;
        }
        cur = parent;
      }
      return { left: left, top: top };
    }

    function getPhotoGeometry() {
      var img = el.photoImg;
      var vp = el.photoViewport;
      var vpRect = vp.getBoundingClientRect();
      var lw = Math.max(1, img.offsetWidth || img.clientWidth || 1);
      var lh = Math.max(1, img.offsetHeight || img.clientHeight || 1);
      var off = layoutOffsetWithin(img, vp);
      var tf = window.getComputedStyle(img).transform;
      var m = (!tf || tf === "none" || typeof DOMMatrix !== "function") ? null : new DOMMatrix(tf);
      var ox = lw / 2, oy = lh / 2;
      function forward(nx, ny) {
        var lx = nx * lw, ly = ny * lh;
        var px = lx, py = ly;
        if (m) {
          var pt = m.transformPoint(new DOMPoint(lx - ox, ly - oy, 0, 1));
          var pw = pt.w || 1;
          px = pt.x / pw + ox;
          py = pt.y / pw + oy;
        }
        return [px + off.left, py + off.top];
      }
      var srcCorners = [[0, 0], [1, 0], [1, 1], [0, 1]];
      var dstCorners = srcCorners.map(function (c) { return forward(c[0], c[1]); });
      // Perspective inverse: invert the planar homography (matrix inverse at z=0 is wrong).
      var inverse = homographyFrom(dstCorners, srcCorners);
      function toSource(clientX, clientY) {
        var vx = clientX - vpRect.left - vp.clientLeft;
        var vy = clientY - vpRect.top - vp.clientTop;
        if (!inverse) return { x: (vx - off.left) / lw, y: (vy - off.top) / lh };
        var s = inverse(vx, vy);
        return { x: s[0], y: s[1] };
      }
      function toViewport(nx, ny) {
        return forward(nx, ny);
      }
      return {
        lw: lw, lh: lh, left: off.left, top: off.top,
        transform: img.style.transform || "",
        toSource: toSource, toViewport: toViewport,
      };
    }

    function placeOverlayOnSourceBox(node, g) {
      node.style.left = g.left + "px";
      node.style.top = g.top + "px";
      node.style.width = g.lw + "px";
      node.style.height = g.lh + "px";
      node.style.transformOrigin = "center center";
      node.style.transform = g.transform;
    }

    function rectQuad(r) {
      if (r && Array.isArray(r.quad) && r.quad.length === 4) return r.quad;
      var x = Number(r.x) || 0, y = Number(r.y) || 0;
      var w = Number(r.w) || 0, h = Number(r.h) || 0;
      return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]];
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

      // Canvas lives in SOURCE space: same layout box + same CSS transform as <img>.
      var g = getPhotoGeometry();
      var w = Math.max(1, Math.round(g.lw));
      var h = Math.max(1, Math.round(g.lh));
      placeOverlayOnSourceBox(canvas, g);
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      canvas.classList.toggle("brush-mode", blurActive && blurMode === "brush");
      canvas.classList.toggle("rect-mode", blurActive && blurMode === "rect");
      canvas.style.pointerEvents = blurActive ? "auto" : "none";

      if (rectsLayer) {
        // Handles layer covers the whole viewport in screen space (quads may be rotated).
        rectsLayer.style.left = "0px";
        rectsLayer.style.top = "0px";
        rectsLayer.style.width = "100%";
        rectsLayer.style.height = "100%";
        rectsLayer.style.transform = "";
      }

      var c2d = canvas.getContext("2d");
      if (!c2d) return;
      c2d.setTransform(1, 0, 0, 1, 0, 0);
      c2d.clearRect(0, 0, w, h);

      var strokes = st.blur.strokes;
      var rects = st.blur.rects;
      if ((!strokes.length && !rects.length) || !el.photoImg.complete || !el.photoImg.naturalWidth) {
        renderBlurRectHandles(g);
        return;
      }

      var minDim = Math.min(w, h);
      var sigmaScale = minDim / 720.0;

      // Blurred snapshot of the UNTRANSFORMED source; CSS transform warps it with the photo.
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

      for (var rIdx = 0; rIdx < rects.length; rIdx++) {
        var quad = rectQuad(rects[rIdx]);
        var blurredR = getBlurredOffscreen(rects[rIdx].strength || blurStrength);
        c2d.save();
        c2d.beginPath();
        c2d.moveTo(quad[0][0] * w, quad[0][1] * h);
        for (var qi = 1; qi < 4; qi++) c2d.lineTo(quad[qi][0] * w, quad[qi][1] * h);
        c2d.closePath();
        c2d.clip();
        c2d.drawImage(blurredR, 0, 0);
        c2d.restore();
      }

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

      renderBlurRectHandles(g);
    }

    function renderBlurRectHandles(g) {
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

      rects.forEach(function (r, idx) {
        var quad = rectQuad(r);
        var pts = quad.map(function (q) { return g.toViewport(q[0], q[1]); });
        var box = document.createElement("div");
        box.className = "photo-blur-rect" + (idx === selectedBlurRectIdx ? " selected" : "");
        box.setAttribute("data-blur-rect-idx", String(idx));
        box.style.left = "0px";
        box.style.top = "0px";
        box.style.width = "100%";
        box.style.height = "100%";
        box.style.border = "0";
        box.style.boxShadow = "none";
        box.style.background = "transparent";
        box.style.pointerEvents = "none";

        var svgNs = "http://www.w3.org/2000/svg";
        var svg = document.createElementNS(svgNs, "svg");
        svg.setAttribute("width", "100%");
        svg.setAttribute("height", "100%");
        svg.style.position = "absolute";
        svg.style.left = "0";
        svg.style.top = "0";
        svg.style.overflow = "visible";
        svg.style.pointerEvents = "none";
        var poly = document.createElementNS(svgNs, "polygon");
        poly.setAttribute("points", pts.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" "));
        poly.setAttribute("fill", "rgba(255,255,255,0.02)");
        poly.setAttribute("stroke", idx === selectedBlurRectIdx ? "#3b82f6" : "rgba(255,255,255,0.85)");
        poly.setAttribute("stroke-width", "1.5");
        poly.setAttribute("stroke-dasharray", "5 4");
        poly.style.pointerEvents = "auto";
        svg.appendChild(poly);
        box.appendChild(svg);

        var corners = ["nw", "ne", "se", "sw"];
        corners.forEach(function (corner, ci) {
          var handle = document.createElement("span");
          handle.className = "photo-blur-rect-h " + corner;
          handle.setAttribute("data-rect-handle", corner);
          handle.setAttribute("data-corner-idx", String(ci));
          handle.style.left = pts[ci][0] + "px";
          handle.style.top = pts[ci][1] + "px";
          handle.style.transform = "translate(-50%, -50%)";
          handle.style.pointerEvents = "auto";
          box.appendChild(handle);
        });

        if (idx === selectedBlurRectIdx) {
          var delBtn = document.createElement("button");
          delBtn.type = "button";
          delBtn.className = "photo-blur-rect-del";
          delBtn.setAttribute("aria-label", "블러 사각형 삭제");
          delBtn.title = "삭제";
          delBtn.textContent = "×";
          delBtn.style.left = pts[1][0] + "px";
          delBtn.style.top = pts[1][1] + "px";
          delBtn.style.pointerEvents = "auto";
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
        var hEl = e.target && e.target.closest ? e.target.closest(".photo-blur-rect-h") : null;
        var g = getPhotoGeometry();
        var quad = rectQuad(r).map(function (q) { return [q[0], q[1]]; });
        drag = {
          corner: hEl ? Number(hEl.getAttribute("data-corner-idx")) : -1,
          startX: e.clientX,
          startY: e.clientY,
          geom: g,
          screen: quad.map(function (q) { return g.toViewport(q[0], q[1]); }),
          orig: quad,
        };
        box.setPointerCapture(e.pointerId);
        el.photoBlurRectsLayer.querySelectorAll(".photo-blur-rect").forEach(function (node) {
          node.classList.toggle("selected", Number(node.getAttribute("data-blur-rect-idx")) === idx);
        });
      });
      box.addEventListener("pointermove", function (e) {
        if (!drag) return;
        var st = ensureStateShapes(ctx.getPhotoEditState());
        var r = st.blur.rects[idx];
        if (!r) return;
        var g = drag.geom;
        var nextScreen;
        if (drag.corner < 0) {
          // Move: translate the quad in screen space so it follows the pointer.
          var dx = e.clientX - drag.startX;
          var dy = e.clientY - drag.startY;
          nextScreen = drag.screen.map(function (p) { return [p[0] + dx, p[1] + dy]; });
        } else {
          nextScreen = drag.screen.map(function (p) { return [p[0], p[1]]; });
          var vp = el.photoViewport.getBoundingClientRect();
          nextScreen[drag.corner] = [e.clientX - vp.left, e.clientY - vp.top];
        }
        r.quad = nextScreen.map(function (p) {
          var s = g.toSource(p[0] + el.photoViewport.getBoundingClientRect().left, p[1] + el.photoViewport.getBoundingClientRect().top);
          return [Number(ctx.clamp(s.x, -0.05, 1.05).toFixed(4)), Number(ctx.clamp(s.y, -0.05, 1.05).toFixed(4))];
        });
        delete r.x; delete r.y; delete r.w; delete r.h;
        renderBlurCanvas();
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
      renderBlurCanvas();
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
        if (next && !st.crop) st.crop = { x: 0, y: 0, w: 1, h: 1 };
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

    // F037: drawing a blur is use of the blur tool, not an outside click.
    // Closing the panel here would move the photo in the middle of the stroke.
    function isBlurDrawingSurface(target) {
      return blurActive && !!target && (
        (!!el.photoBlurCanvas && el.photoBlurCanvas.contains(target)) ||
        (!!el.photoBlurRectsLayer && el.photoBlurRectsLayer.contains(target))
      );
    }

    // Standing UX dismissal rule: clicking outside blur popup dismisses popup cleanly
    document.addEventListener("pointerdown", function (ev) {
      if (ctx.getMode() !== "photo-edit") return;
      if (isBlurDrawingSurface(ev.target)) return;
      if (blurPopupOpen && el.photoBlurPopup && !el.photoBlurPopup.hidden) {
        var inPop = el.photoBlurPopup.contains(ev.target);
        var inBtn = el.photoToolBlur && el.photoToolBlur.contains(ev.target);
        if (!inPop && !inBtn) {
          blurPopupOpen = false;
          el.photoBlurPopup.hidden = true;
          window.__kpPhotoPanelClosedAt = Date.now();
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

      function sourcePointFromEvent(ev, g) {
        var s = g.toSource(ev.clientX, ev.clientY);
        return [Number(ctx.clamp(s.x, -0.05, 1.05).toFixed(4)), Number(ctx.clamp(s.y, -0.05, 1.05).toFixed(4))];
      }

      // Brush radius: screen px -> source fraction of min(layout w, h), via local scale.
      function brushRadiusNorm(ev, g) {
        var s0 = g.toSource(ev.clientX, ev.clientY);
        var sx = g.toSource(ev.clientX + blurBrushSize * 0.5, ev.clientY);
        var sy = g.toSource(ev.clientX, ev.clientY + blurBrushSize * 0.5);
        var dx = Math.hypot((sx.x - s0.x) * g.lw, (sx.y - s0.y) * g.lh);
        var dy = Math.hypot((sy.x - s0.x) * g.lw, (sy.y - s0.y) * g.lh);
        var rPx = (dx + dy) * 0.5;
        if (!isFinite(rPx) || rPx <= 0) rPx = blurBrushSize * 0.5;
        return ctx.clamp(rPx / Math.max(1, Math.min(g.lw, g.lh)), 0.004, 0.24);
      }

      function screenRectQuad(drag, clientX, clientY, g) {
        var vp = el.photoViewport.getBoundingClientRect();
        var x0 = Math.min(drag.startClientX, clientX) - vp.left;
        var x1 = Math.max(drag.startClientX, clientX) - vp.left;
        var y0 = Math.min(drag.startClientY, clientY) - vp.top;
        var y1 = Math.max(drag.startClientY, clientY) - vp.top;
        var corners = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]];
        var quad = corners.map(function (c) {
          var s = g.toSource(c[0] + vp.left, c[1] + vp.top);
          return [Number(ctx.clamp(s.x, -0.05, 1.05).toFixed(4)), Number(ctx.clamp(s.y, -0.05, 1.05).toFixed(4))];
        });
        return { quad: quad, sw: x1 - x0, sh: y1 - y0 };
      }

      el.photoBlurCanvas.addEventListener("pointerdown", function (ev) {
        if (!blurActive || ctx.getMode() !== "photo-edit") return;
        ev.stopPropagation();
        ev.preventDefault();
        var g = getPhotoGeometry();
        var st = ensureStateShapes(ctx.getPhotoEditState());

        if (blurMode === "brush") {
          ctx.pushPhotoUndo();
          activeStroke = {
            points: [sourcePointFromEvent(ev, g)],
            radius: Number(brushRadiusNorm(ev, g).toFixed(4)),
            strength: blurStrength,
          };
          st.blur.strokes.push(activeStroke);
          el.photoBlurCanvas.setPointerCapture(ev.pointerId);
          updateCircleCursor(ev);
          renderBlurCanvas();
        } else {
          // Rectangle draw mode: rectangle is axis-aligned on SCREEN; stored as source quad.
          ctx.pushPhotoUndo();
          var newRect = { quad: null, strength: blurStrength };
          var made = screenRectQuad({ startClientX: ev.clientX, startClientY: ev.clientY }, ev.clientX + 1, ev.clientY + 1, g);
          newRect.quad = made.quad;
          st.blur.rects.push(newRect);
          selectedBlurRectIdx = st.blur.rects.length - 1;
          newRectDrag = { startClientX: ev.clientX, startClientY: ev.clientY, rect: newRect, sw: 0, sh: 0 };
          el.photoBlurCanvas.setPointerCapture(ev.pointerId);
          renderBlurCanvas();
        }
      });

      el.photoBlurCanvas.addEventListener("pointermove", function (ev) {
        updateCircleCursor(ev);
        if (activeStroke) {
          var g = getPhotoGeometry();
          var np = sourcePointFromEvent(ev, g);
          var pts = activeStroke.points;
          var last = pts[pts.length - 1];
          if (!last || Math.hypot(np[0] - last[0], np[1] - last[1]) >= 0.004) {
            if (pts.length < 950) pts.push(np);
            renderBlurCanvas();
          }
        } else if (newRectDrag) {
          var madeMove = screenRectQuad(newRectDrag, ev.clientX, ev.clientY, getPhotoGeometry());
          newRectDrag.rect.quad = madeMove.quad;
          newRectDrag.sw = madeMove.sw;
          newRectDrag.sh = madeMove.sh;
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
          // Discard accidental tiny click-without-drag (screen pixels)
          if (newRectDrag.sw < 12 && newRectDrag.sh < 12) {
            st.blur.rects.pop();
            selectedBlurRectIdx = -1;
          }
          newRectDrag = null;
          syncUi();
        }
      }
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
        syncColorControls(); // F035: refresh undo/redo enabled state after rotate
      });
    }
    if (el.photoToolFlipH) {
      el.photoToolFlipH.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        var st = ctx.getPhotoEditState();
        st.flipH = !st.flipH;
        ctx.applyPhotoEditTransform();
        syncUi();
        syncColorControls(); // F035: refresh undo/redo enabled state after flip
      });
    }
    if (el.photoToolFlipV) {
      el.photoToolFlipV.addEventListener("click", function () {
        ctx.pushPhotoUndo();
        var st = ctx.getPhotoEditState();
        st.flipV = !st.flipV;
        ctx.applyPhotoEditTransform();
        syncUi();
        syncColorControls(); // F035: refresh undo/redo enabled state after flip
      });
    }
    function doPhotoUndo() {
      if (!ctx.popPhotoUndo()) return;
      photoLastCropKey = "";
      selectedBlurRectIdx = -1;
      ctx.applyPhotoEditTransform();
      syncUi();
      syncColorControls();
    }
    function doPhotoRedo() {
      if (!ctx.popPhotoRedo || !ctx.popPhotoRedo()) return;
      photoLastCropKey = "";
      selectedBlurRectIdx = -1;
      ctx.applyPhotoEditTransform();
      syncUi();
      syncColorControls();
    }
    if (el.photoToolUndo) {
      el.photoToolUndo.addEventListener("click", doPhotoUndo);
    }
    if (el.photoToolRedo) {
      el.photoToolRedo.addEventListener("click", doPhotoRedo);
    }
    // F028 / F023: clicking outside an open adjustment panel closes only that panel.
    document.addEventListener("pointerdown", function (ev) {
      if (ctx.getMode() !== "photo-edit") return;
      var tgt = ev.target;
      if (!tgt || !tgt.closest) return;
      var panels = [
        { open: colorPopupOpen, el: el.photoColorPopup, btn: el.photoToolColor, close: function () { colorPopupOpen = false; } },
        { open: blurPopupOpen, el: el.photoBlurPopup, btn: el.photoToolBlur, close: function () { blurPopupOpen = false; } },
        { open: tiltActive, el: el.photoTiltPanel, btn: el.photoToolTilt, close: function () { tiltActive = false; } },
      ];
      var changed = false;
      panels.forEach(function (pn) {
        if (!pn.open || !pn.el) return;
        if (pn.el.contains(tgt)) return;
        if (pn.btn && pn.btn.contains && pn.btn.contains(tgt)) return;
        if (pn.el === el.photoBlurPopup && isBlurDrawingSurface(tgt)) return;
        pn.close();
        changed = true;
      });
      if (changed) {
        window.__kpPhotoPanelClosedAt = Date.now();
        syncUi();
      }
    }, true);

    window.addEventListener("keydown", function (ev) {
      if (ctx.getMode() !== "photo-edit") return;
      var tag = (ev.target && ev.target.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
        ev.preventDefault();
        if (ev.shiftKey) doPhotoRedo(); else doPhotoUndo();
      } else if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "y") {
        ev.preventDefault();
        doPhotoRedo();
      }
    });

    // v1.3.0 M2C: Photo Color Grading Popover Controls
    if (el.photoToolColor) {
      el.photoToolColor.addEventListener("click", function (ev) {
        ev.stopPropagation();
        colorPopupOpen = !colorPopupOpen;
        if (colorPopupOpen) {
          blurPopupOpen = false;
          tiltActive = false;
        }
        syncUi();
        syncColorControls();
      });
    }
    if (el.photoColorPopup) {
      el.photoColorPopup.addEventListener("click", function (ev) { ev.stopPropagation(); });
      el.photoColorPopup.querySelectorAll("[data-photo-color-preset]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          var preset = btn.getAttribute("data-photo-color-preset") || "original";
          var vals = COLOR_PRESETS[preset] || COLOR_PRESETS.original;
          ctx.pushPhotoUndo();
          var st = ensureStateShapes(ctx.getPhotoEditState());
          st.color = { brightness: vals.brightness, contrast: vals.contrast, saturation: vals.saturation, temperature: vals.temperature, preset: preset };
          syncColorControls();
        });
      });
      var pColorSliders = [
        ["photoColorBright", "brightness"],
        ["photoColorContrast", "contrast"],
        ["photoColorSat", "saturation"],
        ["photoColorTemp", "temperature"],
      ];
      pColorSliders.forEach(function (pair) {
        var inp = document.getElementById(pair[0]);
        if (!inp) return;
        var pushed = false;
        inp.addEventListener("pointerdown", function () { pushed = false; });
        inp.addEventListener("input", function () {
          if (!pushed) { ctx.pushPhotoUndo(); pushed = true; }
          var st = ensureStateShapes(ctx.getPhotoEditState());
          st.color[pair[1]] = Number(inp.value) || 0;
          st.color.preset = "original";
          syncColorControls();
        });
        inp.addEventListener("change", function () { pushed = false; });
      });
      var pColorReset = document.getElementById("photoColorResetBtn");
      if (pColorReset) {
        pColorReset.addEventListener("click", function () {
          ctx.pushPhotoUndo();
          var st = ensureStateShapes(ctx.getPhotoEditState());
          st.color = { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" };
          syncColorControls();
        });
      }
    }
    document.addEventListener("pointerdown", function (ev) {
      if (!colorPopupOpen) return;
      if (el.photoColorPopup && el.photoColorPopup.contains(ev.target)) return;
      if (el.photoToolColor && el.photoToolColor.contains(ev.target)) return;
      if (el.photoToolUndo && el.photoToolUndo.contains(ev.target)) return;
      if (el.photoToolRedo && el.photoToolRedo.contains(ev.target)) return;
      colorPopupOpen = false;
      syncColorControls();
    });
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
            if (!st.crop) st.crop = { x: 0, y: 0, w: 1, h: 1 };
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
              var q = rectQuad(r);
              return {
                quad: q.map(function (pt) {
                  return [Number(Number(pt[0]).toFixed(4)), Number(Number(pt[1]).toFixed(4))];
                }),
                strength: Number((r.strength || blurStrength).toFixed(1)),
              };
            }),
          } : null,
          color: hasColorEdits(st) ? {
            brightness: Number((Number(st.color.brightness) || 0).toFixed(3)),
            contrast: Number((Number(st.color.contrast) || 0).toFixed(3)),
            saturation: Number((st.color.saturation !== undefined ? Number(st.color.saturation) : 1).toFixed(3)),
            temperature: Number((Number(st.color.temperature) || 0).toFixed(3)),
            preset: st.color.preset || "original",
          } : null,
          save_mode: st.saveMode === "overwrite" ? "overwrite" : "copy",
        };
        function doSave() {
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
        }
        if (payload.save_mode === "overwrite" && window.UIKit && typeof window.UIKit.confirmDialog === "function") {
          window.UIKit.confirmDialog({
            title: "원본 덮어쓰기 확인",
            message: "원본 사진을 편집 결과로 덮어씁니다. 되돌릴 수 없어요. 계속할까요?",
            confirmLabel: "덮어쓰기",
            danger: true,
            onConfirm: doSave,
            onCancel: function () { el.photoSaveBtn.disabled = false; },
          });
        } else {
          doSave();
        }
      });
    }

    window.addEventListener("resize", function () {
      if (ctx.getMode() !== "photo-edit") return;
      renderTiltOverlay();
      renderBlurCanvas();
      if (ctx.isPhotoCropActive()) schedulePhotoCropRender();
    });

    ctx.registerPhotoEditor({
      // F023: Esc / Back closes an open tool panel (color, blur, tilt) before the editor.
      closeOpenPanels: function () {
        if (!colorPopupOpen && !blurPopupOpen && !tiltActive) return false;
        colorPopupOpen = false;
        blurPopupOpen = false;
        tiltActive = false;
        syncUi();
        syncColorControls();
        return true;
      },
      syncUi: function () { syncUi(); syncColorControls(); },
      scheduleCropRender: schedulePhotoCropRender,
    });
  }

  window.VP_EDITORS = window.VP_EDITORS || {};
  window.VP_EDITORS.photo = { bind: bind };
})();
