/* KeepPlay v1.6.1 D4 — Shared Timeline Time Ruler & Single Coordinate System
 * Used by both Quick Edit (#edTimelineRuler) and Studio (#stNleRuler).
 * All time <-> pixel conversions go through timeToX / xToTime here.
 */
(function () {
  "use strict";

  function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
  }

  function timeToX(timeSec, viewStart, viewDuration, widthPx) {
    var dur = Math.max(0.001, Number(viewDuration) || 1);
    var w = Math.max(1, Number(widthPx) || 1);
    return ((Number(timeSec) - Number(viewStart || 0)) / dur) * w;
  }

  function xToTime(px, viewStart, viewDuration, widthPx) {
    var dur = Math.max(0.001, Number(viewDuration) || 1);
    var w = Math.max(1, Number(widthPx) || 1);
    return Number(viewStart || 0) + (Number(px) / w) * dur;
  }

  function pickTickStep(pxPerSec, fps) {
    var rate = Math.max(1, Number(fps) || 30);
    var frameSec = 1 / rate;
    var pps = Math.max(0.1, Number(pxPerSec) || 10);
    // Frame-level mode when 1 frame is at least ~10px wide
    if (pps * frameSec >= 10) {
      return { majorSec: 0.5, minorSec: frameSec, snapSec: frameSec, isFrame: true, fps: rate };
    }
    if (pps >= 120) {
      return { majorSec: 0.5, minorSec: 0.1, snapSec: 0.1, isFrame: false, fps: rate };
    }
    if (pps >= 55) {
      return { majorSec: 1, minorSec: 0.5, snapSec: 0.5, isFrame: false, fps: rate };
    }
    if (pps >= 18) {
      return { majorSec: 5, minorSec: 1, snapSec: 1, isFrame: false, fps: rate };
    }
    return { majorSec: 10, minorSec: 5, snapSec: 1, isFrame: false, fps: rate };
  }

  function snapTime(timeSec, snapSec, duration) {
    var dur = Math.max(0, Number(duration) || 0);
    var step = Math.max(0.001, Number(snapSec) || 0.1);
    var snapped = Math.round(Number(timeSec) / step) * step;
    return clamp(Number(snapped.toFixed(4)), 0, dur);
  }

  function formatTickTime(sec, isFrame, fps) {
    var t = Math.max(0, Number(sec) || 0);
    var m = Math.floor(t / 60);
    var rem = t - m * 60;
    var s = Math.floor(rem);
    var frac = rem - s;
    var sStr = s < 10 ? "0" + s : String(s);
    if (isFrame) {
      var f = Math.round(frac * (Number(fps) || 30));
      return m + ":" + sStr + "." + (f < 10 ? "0" + f : String(f)) + "f";
    }
    if (Math.abs(frac) >= 0.05) {
      return m + ":" + sStr + "." + Math.round(frac * 10);
    }
    return m + ":" + sStr;
  }

  function renderRuler(containerEl, opts) {
    if (!containerEl) return { majorSec: 1, minorSec: 0.5, snapSec: 0.5, isFrame: false };
    var viewStart = Math.max(0, Number(opts.viewStart) || 0);
    var duration = Math.max(0.01, Number(opts.duration) || 1);
    var viewDuration = Math.max(0.01, Number(opts.viewDuration) || duration);
    var widthPx = Math.max(1, Number(opts.widthPx) || containerEl.clientWidth || 300);
    var fps = Number(opts.fps) || 30;
    var tickClass = opts.tickClass || "vp-ruler-tick";
    var labelClass = opts.labelClass || "vp-ruler-lbl";

    var pxPerSec = widthPx / viewDuration;
    var step = pickTickStep(pxPerSec, fps);
    var frag = document.createDocumentFragment();
    var viewEnd = Math.min(duration, viewStart + viewDuration);
    var firstIdx = Math.floor(viewStart / step.minorSec);
    var lastIdx = Math.ceil(viewEnd / step.minorSec);
    var maxTicks = 400;
    var stride = Math.max(1, Math.ceil((lastIdx - firstIdx) / maxTicks));

    for (var i = firstIdx; i <= lastIdx; i += stride) {
      var t = i * step.minorSec;
      if (t < viewStart - 1e-6 || t > viewEnd + 1e-6) continue;
      var x = timeToX(t, viewStart, viewDuration, widthPx);
      if (x < -1 || x > widthPx + 1) continue;
      var majorRatio = t / step.majorSec;
      var isMajor = Math.abs(majorRatio - Math.round(majorRatio)) < 1e-3;
      var tick = document.createElement("div");
      tick.className = tickClass + (isMajor ? " major" : "");
      tick.style.left = x.toFixed(2) + "px";
      tick.dataset.timeSec = t.toFixed(3);
      if (isMajor) {
        var lbl = document.createElement("span");
        lbl.className = labelClass;
        lbl.textContent = formatTickTime(t, step.isFrame, step.fps);
        tick.appendChild(lbl);
      }
      frag.appendChild(tick);
    }

    containerEl.innerHTML = "";
    containerEl.appendChild(frag);
    containerEl.dataset.tickMajor = String(step.majorSec);
    containerEl.dataset.tickMinor = String(step.minorSec);
    containerEl.dataset.frameMode = step.isFrame ? "1" : "0";
    return step;
  }

  // Shared clip frames for Studio and Quick Edit. Frames keep their natural
  // 16:9 ratio; changing a clip or dragging a handle never stretches the sprite.
  function createClipFilmstrip(url, isVideo) {
    var strip = document.createElement("div");
    strip.className = "uk-clip-filmstrip st-nle-filmstrip" + (isVideo ? " continuous" : "");
    strip.style.backgroundImage = 'url("' + url + '")';
    return strip;
  }

  // Sample the same cached sprite across the visible portion of one clip.
  function renderClipFrames(container, opts) {
    var signature = JSON.stringify(opts);
    if (container.dataset.renderKey === signature) return;
    container.dataset.renderKey = signature;
    container.textContent = "";
    if (!opts.url) {
      container.dataset.state = "loading";
      return;
    }
    var height = Math.max(1, opts.height || 48);
    var width = Math.max(1, opts.width || 300);
    var frames = Math.max(1, opts.frames || 12);
    var baseCols = Math.max(1, Math.round(width / (height * 160 / 90)));
    var zoom = Math.max(1, opts.zoom || 1);
    var cols = zoom > 1.01
      ? Math.min(40, Math.max(baseCols + 1, Math.round(baseCols * Math.min(2, Math.sqrt(zoom)))))
      : baseCols;
    var cellWidth = width / cols;
    var scale = Math.max(cellWidth / 160, height / 90);
    var drawW = 160 * scale;
    var drawH = 90 * scale;
    var frag = document.createDocumentFragment();
    for (var i = 0; i < cols; i++) {
      var t = opts.viewStart + ((i + 0.5) / cols) * opts.viewDuration;
      var idx = Math.min(frames - 1, Math.max(0, Math.floor((t / Math.max(0.001, opts.duration)) * frames)));
      var cell = document.createElement("div");
      cell.className = "uk-clip-frame ed-trim-filmstrip-cell";
      cell.dataset.sampleSec = t.toFixed(3);
      cell.dataset.frameIdx = String(idx);
      cell.style.backgroundImage = 'url("' + opts.url + '")';
      cell.style.backgroundSize = (frames * drawW).toFixed(2) + "px " + drawH.toFixed(2) + "px";
      cell.style.backgroundPosition =
        (-idx * drawW - (drawW - cellWidth) / 2).toFixed(2) + "px " +
        (-(drawH - height) / 2).toFixed(2) + "px";
      frag.appendChild(cell);
    }
    container.appendChild(frag);
    container.dataset.state = "ready";
    container.dataset.sampleSpan = opts.viewDuration.toFixed(3);
  }

  function clearClipFrames(container) {
    if (!container) return;
    container.textContent = "";
    delete container.dataset.renderKey;
    delete container.dataset.state;
    delete container.dataset.sampleSpan;
  }

  function decorateTrimHandle(handle, edge) {
    handle.classList.add("uk-trim-edge", "st-trim-edge", edge);
    handle.setAttribute("data-trim-edge", edge);
    return handle;
  }

  window.VaultPlayTimelineRuler = {
    timeToX: timeToX,
    xToTime: xToTime,
    pickTickStep: pickTickStep,
    snapTime: snapTime,
    formatTickTime: formatTickTime,
    renderRuler: renderRuler,
    createClipFilmstrip: createClipFilmstrip,
    renderClipFrames: renderClipFrames,
    clearClipFrames: clearClipFrames,
    decorateTrimHandle: decorateTrimHandle,
  };
})();
