/* KeepPlay v1.7.3 — Shared Studio Interactive Overlay Box (Blur Boxes + Image Overlays)
   Pointer-events (mouse + touch + pen), 8-handle resize, aspect-ratio lock (Shift to free),
   keyboard nudge, letterboxing-aware coordinate mapping, and snap guides. */
(function () {
  "use strict";

  var HANDLES = ["nw", "n", "ne", "e", "se", "s", "sw", "w"];
  var SNAP_POINTS = [0, 0.5, 1];
  var SNAP_THRESHOLD = 0.015;

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  /**
   * Compute the actual rendered video/photo content rectangle inside frameEl,
   * accounting for object-fit: contain letterboxing/pillarboxing under any
   * viewport size, CSS scaling, or devicePixelRatio.
   */
  function getVideoContentRect(frameEl, opts) {
    var fr = frameEl.getBoundingClientRect();
    var fw = fr.width || 1;
    var fh = fr.height || 1;
    var o = opts || {};

    var natW = 0;
    var natH = 0;
    var activeVid = frameEl.querySelector("video.st-preview-video.is-active") || frameEl.querySelector("video");
    if (activeVid && activeVid.videoWidth > 0 && activeVid.videoHeight > 0) {
      natW = activeVid.videoWidth;
      natH = activeVid.videoHeight;
    } else if (o.mediaWidth > 0 && o.mediaHeight > 0) {
      natW = Number(o.mediaWidth);
      natH = Number(o.mediaHeight);
    } else {
      var photo = frameEl.querySelector("img.st-preview-photo") || frameEl.querySelector("img");
      if (photo && photo.naturalWidth > 0 && photo.naturalHeight > 0) {
        natW = photo.naturalWidth;
        natH = photo.naturalHeight;
      }
    }
    var rot = (((Number(o.rotate) || 0) % 360) + 360) % 360;
    if ((rot === 90 || rot === 270) && natW > 0 && natH > 0) {
      var tmp = natW;
      natW = natH;
      natH = tmp;
    }

    if (natW <= 0 || natH <= 0) {
      return { left: 0, top: 0, width: fw, height: fh, clientLeft: fr.left, clientTop: fr.top };
    }

    var frameRatio = fw / fh;
    var mediaRatio = natW / natH;
    var cw, ch, left, top;
    if (mediaRatio > frameRatio) {
      cw = fw;
      ch = fw / mediaRatio;
      left = 0;
      top = (fh - ch) / 2;
    } else {
      ch = fh;
      cw = fh * mediaRatio;
      left = (fw - cw) / 2;
      top = 0;
    }
    return {
      left: left,
      top: top,
      width: Math.max(1, cw),
      height: Math.max(1, ch),
      clientLeft: fr.left + left,
      clientTop: fr.top + top,
    };
  }

  /** Align an overlay layer element directly over the rendered video content rect. */
  function syncLayerToContentRect(layerEl, frameEl) {
    if (!layerEl || !frameEl) return { left: 0, top: 0, width: 1, height: 1, clientLeft: 0, clientTop: 0 };
    var fr = frameEl.getBoundingClientRect();
    if (!frameEl.isConnected || fr.width < 2 || fr.height < 2) {
      layerEl.style.left = "0px";
      layerEl.style.top = "0px";
      layerEl.style.width = "100%";
      layerEl.style.height = "100%";
      layerEl.style.right = "auto";
      layerEl.style.bottom = "auto";
      requestAnimationFrame(function () {
        if (layerEl.isConnected && frameEl.isConnected) {
          var fr2 = frameEl.getBoundingClientRect();
          if (fr2.width >= 2 && fr2.height >= 2) syncLayerToContentRect(layerEl, frameEl);
        }
      });
      return { left: 0, top: 0, width: Math.max(1, fr.width), height: Math.max(1, fr.height), clientLeft: fr.left, clientTop: fr.top };
    }
    var rect = getVideoContentRect(frameEl);
    layerEl.style.left = rect.left.toFixed(2) + "px";
    layerEl.style.top = rect.top.toFixed(2) + "px";
    layerEl.style.width = rect.width.toFixed(2) + "px";
    layerEl.style.height = rect.height.toFixed(2) + "px";
    layerEl.style.right = "auto";
    layerEl.style.bottom = "auto";
    return rect;
  }

  /** Apply normalized top-left {x, y, w, h} to a box element as percentages. */
  function applyBoxCss(boxEl, rect) {
    boxEl.style.left = (rect.x * 100).toFixed(3) + "%";
    boxEl.style.top = (rect.y * 100).toFixed(3) + "%";
    boxEl.style.width = (rect.w * 100).toFixed(3) + "%";
    boxEl.style.height = (rect.h * 100).toFixed(3) + "%";
  }

  function clampRect(r, minSize) {
    var ms = minSize || 0.04;
    var w = clamp(Number(r.w) || 0.2, ms, 1);
    var h = clamp(Number(r.h) || 0.2, ms, 1);
    var x = clamp(Number(r.x) || 0, 0, Math.max(0, 1 - w));
    var y = clamp(Number(r.y) || 0, 0, Math.max(0, 1 - h));
    return { x: x, y: y, w: w, h: h };
  }

  /**
   * Attach drag-to-move, 8-handle resize, and keyboard nudge to a stage overlay box.
   * Shared by both Blur Boxes and Image Overlays.
   */
  function attachBoxInteraction(opts) {
    var boxEl = opts.boxEl;
    var frameEl = opts.frameEl;
    var getRect = opts.getRect;
    var setRect = opts.setRect;
    var onCommit = opts.onCommit || function () {};
    var onSelect = opts.onSelect || function () {};
    var onDelete = opts.onDelete || null;
    var onTap = opts.onTap || null;
    var minSize = opts.minSize || 0.04;
    var getKeepAspect = typeof opts.keepAspect === "function" ? opts.keepAspect : function () { return !!opts.keepAspect; };
    var getAspectPx = typeof opts.aspectRatio === "function" ? opts.aspectRatio : function () { return Number(opts.aspectRatio) || 0; };
    var guideV = opts.guideV || null;
    var guideH = opts.guideH || null;

    boxEl.tabIndex = 0;
    boxEl.style.touchAction = "none";

    // Create 8 resize handles (4 corners + 4 edges)
    HANDLES.forEach(function (dir) {
      var h = document.createElement("div");
      h.className = "st-ibox-handle st-ibox-h-" + dir;
      h.setAttribute("data-handle", dir);
      h.setAttribute("data-testid", (opts.testIdPrefix || "st-box") + "-handle-" + dir);
      h.setAttribute("aria-label", "크기 조절 " + dir);
      h.style.touchAction = "none";
      h.addEventListener("pointerdown", function (ev) {
        if (ev.button !== undefined && ev.button !== 0) return;
        ev.preventDefault();
        ev.stopPropagation();
        onSelect();
        startResize(ev, dir);
      });
      h.addEventListener("click", function (ev) { ev.stopPropagation(); });
      boxEl.appendChild(h);
    });

    function showGuides(vx, hy) {
      if (guideV) {
        if (vx !== null) { guideV.hidden = false; guideV.style.left = (vx * 100) + "%"; }
        else guideV.hidden = true;
      }
      if (guideH) {
        if (hy !== null) { guideH.hidden = false; guideH.style.top = (hy * 100) + "%"; }
        else guideH.hidden = true;
      }
    }

    function hideGuides() { showGuides(null, null); }

    function startDrag(ev) {
      var content = getVideoContentRect(frameEl);
      var startRect = clampRect(getRect(), minSize);
      var startX = ev.clientX;
      var startY = ev.clientY;
      var moved = false;
      var cur = startRect;

      try { boxEl.setPointerCapture(ev.pointerId); } catch (_) {}
      boxEl.classList.add("is-dragging");

      function onMove(me) {
        var dxPx = me.clientX - startX;
        var dyPx = me.clientY - startY;
        if (!moved && Math.hypot(dxPx, dyPx) > 2) moved = true;
        var nx = startRect.x + dxPx / content.width;
        var ny = startRect.y + dyPx / content.height;
        var snapV = null;
        var snapH = null;

        if (!me.altKey) {
          var cx = nx + startRect.w / 2;
          var cy = ny + startRect.h / 2;
          if (Math.abs(cx - 0.5) < SNAP_THRESHOLD) { nx = 0.5 - startRect.w / 2; snapV = 0.5; }
          else if (Math.abs(nx) < SNAP_THRESHOLD) { nx = 0; snapV = 0; }
          else if (Math.abs(nx + startRect.w - 1) < SNAP_THRESHOLD) { nx = 1 - startRect.w; snapV = 1; }

          if (Math.abs(cy - 0.5) < SNAP_THRESHOLD) { ny = 0.5 - startRect.h / 2; snapH = 0.5; }
          else if (Math.abs(ny) < SNAP_THRESHOLD) { ny = 0; snapH = 0; }
          else if (Math.abs(ny + startRect.h - 1) < SNAP_THRESHOLD) { ny = 1 - startRect.h; snapH = 1; }
        }

        cur = clampRect({ x: nx, y: ny, w: startRect.w, h: startRect.h }, minSize);
        applyBoxCss(boxEl, cur);
        setRect(cur);
        showGuides(snapV, snapH);
      }

      function onUp(ue) {
        boxEl.classList.remove("is-dragging");
        hideGuides();
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (moved) {
          onCommit(cur);
        } else if (onTap) {
          onTap(ue);
        }
      }

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    }

    function startResize(ev, dir) {
      var content = getVideoContentRect(frameEl);
      var startRect = clampRect(getRect(), minSize);
      var startX = ev.clientX;
      var startY = ev.clientY;
      var cur = startRect;
      var startAspectNorm = (startRect.w * content.width) / Math.max(1, startRect.h * content.height);
      var natAspect = getAspectPx() || startAspectNorm;

      try { ev.target.setPointerCapture(ev.pointerId); } catch (_) {}
      boxEl.classList.add("is-resizing");

      function onMove(me) {
        var dx = (me.clientX - startX) / content.width;
        var dy = (me.clientY - startY) / content.height;
        var left = startRect.x;
        var top = startRect.y;
        var right = startRect.x + startRect.w;
        var bottom = startRect.y + startRect.h;

        if (dir.indexOf("w") !== -1) left = clamp(startRect.x + dx, 0, right - minSize);
        if (dir.indexOf("e") !== -1) right = clamp(startRect.x + startRect.w + dx, left + minSize, 1);
        if (dir.indexOf("n") !== -1) top = clamp(startRect.y + dy, 0, bottom - minSize);
        if (dir.indexOf("s") !== -1) bottom = clamp(startRect.y + startRect.h + dy, top + minSize, 1);

        var nw = right - left;
        var nh = bottom - top;

        // Aspect ratio lock for corner handles when keepAspect is active and Shift is NOT held
        var isCorner = dir.length === 2;
        var lockAspect = getKeepAspect() && !me.shiftKey && natAspect > 0;
        if (lockAspect && isCorner) {
          var targetHFromW = (nw * content.width) / natAspect / content.height;
          if (dir.indexOf("n") !== -1) {
            var newTop = bottom - targetHFromW;
            if (newTop < 0) {
              nh = bottom;
              nw = (nh * content.height * natAspect) / content.width;
              if (dir.indexOf("w") !== -1) left = right - nw;
              else right = left + nw;
              top = 0;
            } else {
              top = newTop;
              nh = targetHFromW;
            }
          } else {
            var newBot = top + targetHFromW;
            if (newBot > 1) {
              nh = 1 - top;
              nw = (nh * content.height * natAspect) / content.width;
              if (dir.indexOf("w") !== -1) left = right - nw;
              else right = left + nw;
              bottom = 1;
            } else {
              bottom = newBot;
              nh = targetHFromW;
            }
          }
        }

        cur = clampRect({ x: left, y: top, w: nw, h: nh }, minSize);
        applyBoxCss(boxEl, cur);
        setRect(cur);
      }

      function onUp() {
        boxEl.classList.remove("is-resizing");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        onCommit(cur);
      }

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    }

    boxEl.addEventListener("pointerdown", function (ev) {
      if (ev.button !== undefined && ev.button !== 0) return;
      if (ev.target && ev.target.classList && ev.target.classList.contains("st-ibox-handle")) return;
      ev.preventDefault();
      ev.stopPropagation();
      onSelect();
      try { boxEl.focus({ preventScroll: true }); } catch (_) {}
      startDrag(ev);
    });

    boxEl.addEventListener("click", function (ev) {
      ev.stopPropagation();
    });

    boxEl.addEventListener("keydown", function (ev) {
      var step = ev.shiftKey ? 0.002 : 0.01;
      var r = clampRect(getRect(), minSize);
      var changed = false;
      if (ev.key === "ArrowLeft") { r.x = clamp(r.x - step, 0, 1 - r.w); changed = true; }
      else if (ev.key === "ArrowRight") { r.x = clamp(r.x + step, 0, 1 - r.w); changed = true; }
      else if (ev.key === "ArrowUp") { r.y = clamp(r.y - step, 0, 1 - r.h); changed = true; }
      else if (ev.key === "ArrowDown") { r.y = clamp(r.y + step, 0, 1 - r.h); changed = true; }
      else if ((ev.key === "Delete" || ev.key === "Backspace") && onDelete) {
        ev.preventDefault();
        ev.stopPropagation();
        onDelete();
        return;
      }
      if (changed) {
        ev.preventDefault();
        ev.stopPropagation();
        applyBoxCss(boxEl, r);
        setRect(r);
        onCommit(r);
      }
    });
  }

  window.VP_STUDIO_BOX = {
    getVideoContentRect: getVideoContentRect,
    syncLayerToContentRect: syncLayerToContentRect,
    applyBoxCss: applyBoxCss,
    clampRect: clampRect,
    attachBoxInteraction: attachBoxInteraction,
  };
})();
