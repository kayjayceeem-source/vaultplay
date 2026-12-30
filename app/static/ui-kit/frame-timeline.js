/* UI Kit — 프레임 타임라인 (FrameTimeline)
 * Shared timeline time ruler and single coordinate system.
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

  function formatTrimTime(sec) {
    var ms = Math.round(Math.max(0, Number(sec) || 0) * 1000);
    var minutes = Math.floor(ms / 60000);
    var seconds = (ms % 60000) / 1000;
    return minutes + ":" + (seconds < 10 ? "0" : "") + seconds.toFixed(3);
  }

  function bindTrimKeyboard(o) {
    var grabbed = null;
    var visibleHandle = null;
    var tip = node("div", "uk-frame-time-tip");
    tip.setAttribute("role", "tooltip");
    tip.setAttribute("data-testid", "frame-timeline-time-tip");
    tip.hidden = true;
    var handles = [o.startHandle, o.endHandle];

    function edgeOf(h) { return h === o.startHandle ? "start" : "end"; }
    function hide() {
      tip.hidden = true;
      visibleHandle = null;
    }
    function refresh() {
      if (!o.enabled()) {
        grabbed = null;
        hide();
        return;
      }
      var h = grabbed || handles.find(function (item) { return document.activeElement === item; });
      if (!h) {
        hide();
        return;
      }
      var state = o.getState();
      var value = edgeOf(h) === "start" ? state.start : state.end;
      var fps = state.fps || 30;
      if (!tip.isConnected) document.body.appendChild(tip);
      tip.textContent = (edgeOf(h) === "start" ? "시작 " : "끝 ") + formatTrimTime(value);
      tip.hidden = false;
      visibleHandle = h;
      var rect = h.getBoundingClientRect();
      var width = tip.offsetWidth;
      var center = rect.left + rect.width / 2;
      tip.style.left = clamp(center - width / 2, 4, Math.max(4, window.innerWidth - width - 4)) + "px";
      tip.style.top = Math.max(4, rect.top - tip.offsetHeight - 6) + "px";
      h.setAttribute("aria-valuetext", formatTrimTime(value));
      h.dataset.fps = String(fps);
    }
    handles.forEach(function (h) {
      h.removeAttribute("title");
      h.setAttribute("role", "slider");
      h.setAttribute("aria-keyshortcuts", "ArrowLeft ArrowRight Shift+ArrowLeft Shift+ArrowRight");
      h.addEventListener("focus", refresh);
      h.addEventListener("blur", function () { if (!grabbed) hide(); });
      h.addEventListener("pointerdown", function (e) {
        if (!o.enabled() || (e.button !== undefined && e.button !== 0)) return;
        grabbed = h;
        h.focus({ preventScroll: true });
        refresh();
      }, true);
    });
    function release() {
      if (!grabbed) return;
      grabbed = null;
      refresh();
    }
    window.addEventListener("pointerup", release);
    window.addEventListener("pointercancel", release);
    window.addEventListener("keydown", function (e) {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      if (e.ctrlKey || e.metaKey || e.altKey || e.isComposing || !o.enabled()) return;
      var h = grabbed || handles.find(function (item) { return item === e.target || item.contains(e.target); });
      if (!h) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      var state = o.getState();
      var duration = Number(state.duration);
      if (!(duration > 0)) return;
      var fps = Number(state.fps) > 0 ? Number(state.fps) : 30;
      var edge = edgeOf(h);
      var current = edge === "start" ? state.start : (state.end || duration);
      var delta = (e.shiftKey ? 1 : 1 / fps) * (e.key === "ArrowRight" ? 1 : -1);
      var gap = Math.min(1 / fps, duration);
      var low = edge === "start" ? 0 : Math.min(duration, state.start + gap);
      var high = edge === "start" ? Math.max(0, (state.end || duration) - gap) : duration;
      var next = clamp(current + delta, low, high);
      next = Number(next.toFixed(6));
      if (Math.abs(next - current) > 0.0000001) {
        o.onChange(edge, next, !grabbed && !e.repeat);
      }
      refresh();
    }, true);
    return {
      refresh: function () { if (visibleHandle || grabbed) refresh(); },
      reset: function () { grabbed = null; hide(); }
    };
  }

  // Only runs while a trimmed video is playing; pause and exit stop all callbacks.
  function bindTrimLoop(o) {
    var video = o.video;
    var raf = 0;
    var timer = 0;
    var videoFrame = 0;

    function range() {
      var r = o.getRange();
      var duration = Number(video.duration) || Number(r.duration) || 0;
      var start = Math.max(0, Number(r.start) || 0);
      var end = Number(r.end) || duration;
      if (duration > 0) end = Math.min(end, duration);
      return { start: start, end: end };
    }
    function active() {
      if (!o.enabled()) return false;
      var r = range();
      return r.end > r.start;
    }
    function stop() {
      if (raf) cancelAnimationFrame(raf);
      if (timer) clearTimeout(timer);
      if (videoFrame && video.cancelVideoFrameCallback) video.cancelVideoFrameCallback(videoFrame);
      raf = 0;
      timer = 0;
      videoFrame = 0;
    }
    function correct() {
      if (!active()) return;
      var r = range();
      if (video.currentTime < r.start - 0.001 || video.currentTime >= r.end) {
        video.currentTime = r.start;
        if (o.onLoop) o.onLoop();
      }
    }
    function scheduleEnd() {
      if (timer) clearTimeout(timer);
      timer = 0;
      if (!active() || video.paused) return;
      var r = range();
      var rate = Math.abs(video.playbackRate) || 1;
      var remaining = (r.end - video.currentTime) / rate;
      // Check the boundary between animation frames as well.
      if (remaining > 0 && remaining < 0.05) {
        timer = setTimeout(function () {
          timer = 0;
          if (active() && !video.paused) correct();
        }, Math.max(0, remaining * 1000));
      }
    }
    function check() {
      if (!active()) {
        stop();
        return;
      }
      if (video.paused) return;
      correct();
      scheduleEnd();
    }
    function tick() {
      raf = 0;
      if (!active() || video.paused) return;
      check();
      if (active() && !video.paused) raf = requestAnimationFrame(tick);
    }
    function frameCheck() {
      videoFrame = 0;
      if (!active() || video.paused) return;
      check();
      if (active() && !video.paused && video.requestVideoFrameCallback) {
        videoFrame = video.requestVideoFrameCallback(frameCheck);
      }
    }
    function sync() {
      if (!active()) {
        stop();
        return;
      }
      if (video.paused) {
        stop();
        return;
      }
      check();
      if (!raf) raf = requestAnimationFrame(tick);
      if (!videoFrame && video.requestVideoFrameCallback) {
        videoFrame = video.requestVideoFrameCallback(frameCheck);
      }
    }
    function prepare() {
      if (active()) correct();
    }
    video.addEventListener("play", sync);
    video.addEventListener("playing", sync);
    video.addEventListener("timeupdate", function () { if (active() && !video.paused) check(); });
    video.addEventListener("seeked", function () { if (active() && !video.paused) sync(); });
    video.addEventListener("ratechange", sync);
    video.addEventListener("pause", stop);
    video.addEventListener("emptied", stop);
    video.addEventListener("ended", function (e) {
      stop();
      if (!active()) return;
      e.stopImmediatePropagation();
      video.currentTime = range().start;
      if (o.onLoop) o.onLoop();
      video.play().catch(function () {});
    }, true);
    return { sync: sync, prepare: prepare, reset: stop };
  }

  // 프레임 타임라인 (FrameTimeline): one timeline for Studio and Quick Edit.

  function node(tag, classes, id) {
    var el = document.createElement(tag);
    if (classes) el.className = classes;
    if (id) el.id = id;
    return el;
  }

  function part(spec, tag, classes) {
    spec = spec || {};
    var el = spec.element || node(tag, "", spec.id);
    classes.split(" ").filter(Boolean).forEach(function (c) { el.classList.add(c); });
    if (spec.className) spec.className.split(" ").filter(Boolean).forEach(function (c) { el.classList.add(c); });
    if (spec.testId) el.setAttribute("data-testid", spec.testId);
    return el;
  }

  function create(options) {
    var o = options || {};
    var variant = o.variant || "default";
    var specs = o.tracks || [];
    var count = o.trackCount === undefined ? (specs.length || 1) : Number(o.trackCount);
    if (!Number.isInteger(count) || count < 1) {
      throw new Error("FrameTimeline trackCount must be a positive integer");
    }
    var root = typeof o.container === "string" ? document.querySelector(o.container) : o.container;
    if (!root && typeof o.container === "string") throw new Error("FrameTimeline container not found: " + o.container);
    root = root || node("div");
    root.classList.add("uk-frame-timeline", "uk-frame-timeline--" + variant);
    root.dataset.ukComponent = "FrameTimeline";
    root.dataset.trackCount = String(count);

    var studio = variant === "studio";
    var quick = variant === "quick";
    var ruler = part(o.ruler, "div", "uk-frame-timeline-ruler" + (studio || quick ? " st-nle-ruler" : ""));
    var playhead = part(o.playhead, "div", "uk-frame-timeline-playhead" + (studio ? " st-nle-playhead" : ""));
    if (studio || variant === "default") {
      playhead.appendChild(node("div", "uk-frame-timeline-cap" + (studio ? " st-nle-playhead-cap" : "")));
    }
    root.appendChild(ruler);
    if (!quick) root.appendChild(playhead);
    if (o.width) root.style.width = Number(o.width) + "px";

    var tracks = [];
    for (var i = 0; i < count; i++) {
      var t = specs[i] || {};
      var name = t.name || (i === 0 ? "video" : "track-" + (i + 1));
      var track = part(t, "div", quick ? (t.className || "") : "uk-frame-timeline-track" + (studio ? " st-nle-lane " + name : ""));
      track.dataset.trackIndex = String(i);
      tracks.push(track);
      if (!o.deferredTracks) root.appendChild(track);
    }

    function createTrimHandle(edge, spec) {
      spec = spec || {};
      var button = quick || variant === "default";
      var handle = part(spec, button ? "button" : "div", "");
      if (button) handle.type = "button";
      return decorateTrimHandle(handle, edge);
    }

    var api = {
      name: "프레임 타임라인",
      element: root,
      ruler: ruler,
      playhead: playhead,
      tracks: tracks,

      // Studio inserts its tracks after attaching clip-specific interaction.
      appendTrack: function (index) {
        if (!tracks[index]) throw new Error("FrameTimeline track is out of range: " + index);
        root.appendChild(tracks[index]);
        return tracks[index];
      },

      renderRuler: function (opts) {
        return renderRuler(ruler, Object.assign({
          fps: o.fps || 30,
          tickClass: "uk-clip-ruler-tick st-ruler-tick",
          labelClass: "uk-clip-ruler-lbl st-ruler-lbl"
        }, opts));
      },

      setPlayhead: function (time, view) {
        view = view || {};
        var seconds = Number(time) || 0;
        if (view.pxPerSec) {
          playhead.style.left = (Math.max(0, seconds) * view.pxPerSec).toFixed(1) + "px";
        } else {
          var width = Math.max(1, view.width || root.clientWidth || 300);
          var x = clamp(timeToX(seconds, view.viewStart || 0, view.viewDuration || 1, width), 0, width);
          playhead.style.left = ((x / width) * 100) + "%";
        }
      },

      createTrimHandle: createTrimHandle,
      bindTrimKeyboard: bindTrimKeyboard,
      bindTrimLoop: bindTrimLoop,

      // A clip contains one frame track and, when requested, its trim handles.
      createClip: function (clip) {
        clip = clip || {};
        var block = part(clip, "div", "uk-frame-timeline-clip");
        if (quick || variant === "default") {
          var fill = part(clip.filmstrip, "div", "uk-frame-timeline-frames");
          fill.setAttribute("aria-hidden", "true");
          block.appendChild(fill);
          var range = part(clip.range, "div", "uk-frame-timeline-range");
          block.appendChild(range);
          block.appendChild(playhead);
          if (clip.trim !== false) {
            ["left", "right"].forEach(function (edge, index) {
              var h = (clip.handles && clip.handles[index]) || {};
              var handle = createTrimHandle(edge, h);
              handle.title = h.title || (edge === "left" ? "드래그해 시작 지점 자르기" : "드래그해 끝 지점 자르기");
              handle.setAttribute("aria-label", h.label || handle.title);
              block.appendChild(handle);
            });
          }
          if (clip.frames) renderClipFrames(fill, clip.frames);
          var trackIndex = clip.track || 0;
          if (!tracks[trackIndex]) throw new Error("FrameTimeline track is out of range: " + trackIndex);
          tracks[trackIndex].appendChild(block);
          block.frameTimelineParts = { frames: fill, range: range };
        } else if (clip.filmstripUrl) {
          block.appendChild(createClipFilmstrip(clip.filmstripUrl, clip.isVideo !== false));
        }
        return block;
      },

      renderFrames: function (clip, opts) {
        renderClipFrames(clip.frameTimelineParts ? clip.frameTimelineParts.frames : clip, opts);
      },

      setTrim: function (clip, range) {
        var target = clip.frameTimelineParts ? clip.frameTimelineParts.range : clip.querySelector(".ed-trim-range");
        var handles = clip.querySelectorAll(":scope > .uk-trim-edge");
        var width = Math.max(1, clip.clientWidth || range.width || 300);
        function pct(time) {
          return (clamp(timeToX(time, range.viewStart || 0, range.viewDuration, width), 0, width) / width) * 100;
        }
        var start = pct(range.start);
        var end = pct(range.end);
        if (handles[0]) handles[0].style.left = start + "%";
        if (handles[1]) handles[1].style.left = end + "%";
        if (target) {
          target.style.left = start + "%";
          target.style.width = Math.max(0, end - start) + "%";
        }
      }
    };
    return api;
  }

  // Build the declarative quick-editor timeline before the editors bind their events.
  document.querySelectorAll("[data-uk-frame-timeline]").forEach(function (root) {
    if (root.getAttribute("data-uk-frame-timeline") !== "quick-edit") return;
    var scroll = root.querySelector("#edTimelineScrollBar");
    var timeline = create({
      container: root,
      variant: "quick",
      trackCount: Number(root.dataset.trackCount) || 1,
      ruler: { id: "edTimelineRuler", className: "ed-timeline-ruler", testId: "ed-timeline-ruler" },
      playhead: { id: "edTrimPlayhead", className: "ed-trim-playhead" },
      tracks: [{ id: "edQuickVideoTrack", name: "video", className: "uk-frame-timeline-track" }]
    });
    timeline.playhead.appendChild(node("span", "uk-playhead-time", "edPlayheadTime"));
    timeline.playhead.firstChild.textContent = "0:00";
    timeline.createClip({
      id: "edTrimTrack",
      className: "ed-trim-track",
      filmstrip: { id: "edTrimFilmstrip", className: "ed-trim-filmstrip" },
      range: { id: "edTrimRange", className: "ed-trim-range" },
      handles: [
        { id: "edTrimStartHandle", className: "ed-handle start", testId: "btn-edtrimstarthandle", title: "시작 지점 (I)", label: "시작 지점" },
        { id: "edTrimEndHandle", className: "ed-handle end", testId: "btn-edtrimendhandle", title: "종료 지점 (O)", label: "끝 지점" }
      ]
    });
    if (scroll) root.appendChild(scroll);
    root.frameTimeline = timeline;
  });

  window.VaultPlayTimelineRuler = {
    formatTrimTime: formatTrimTime,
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
  function containBox(parentW, parentH, aspectW, aspectH) {
    var scale = Math.min(parentW / aspectW, parentH / aspectH);
    var width = aspectW * scale;
    var height = aspectH * scale;
    return {
      left: (parentW - width) / 2,
      top: (parentH - height) / 2,
      width: width,
      height: height
    };
  }

  function applyBox(el, box) {
    el.style.left = box.left.toFixed(2) + "px";
    el.style.top = box.top.toFixed(2) + "px";
    el.style.width = box.width.toFixed(2) + "px";
    el.style.height = box.height.toFixed(2) + "px";
  }

  window.FrameTimeline = Object.assign({}, window.VaultPlayTimelineRuler, {
    name: "프레임 타임라인",
    create: create,
    containBox: containBox,
    applyBox: applyBox
  });
  // Backward-compatible alias for existing coordinate and ruler helpers.
  window.VaultPlayTimelineRuler = window.FrameTimeline;
})();
