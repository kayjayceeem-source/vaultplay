/* KeepPlay v1.1.0 — Lazy-Loaded Editing Studio (Option A 2-Track Timeline + Inline Stage Waveform Editor) */
(function () {
  "use strict";

  var studioToolsPromise = null;
  function loadStudioToolsOnce() {
    if (window.VP_STUDIO_TOOLS) return Promise.resolve(window.VP_STUDIO_TOOLS);
    if (studioToolsPromise) return studioToolsPromise;
    studioToolsPromise = new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = "/static/studio-tools.js";
      s.async = true;
      s.onload = function () { resolve(window.VP_STUDIO_TOOLS); };
      s.onerror = function () { studioToolsPromise = null; reject(new Error("studio-tools")); };
      document.head.appendChild(s);
    });
    return studioToolsPromise;
  }


  var MAX_UNDO = 40;
  var SPEEDS = [0.2, 0.5, 0.75, 1, 1.25, 1.5, 2, 4];

  var containerEl = null;
  var hooks = null;
  var currentUserId = null;

  var project = defaultProject();
  var selected = { track: "video", uid: null }; // track: "video" | "audio"
  var playheadSec = 0;
  var isPlaying = false;
  var undoStack = [];
  var redoStack = [];
  var dragState = null;
  var saveTimer = null;
  var activePopover = null;
  var studioSubView = "projects"; // "projects" | "editor"
  var cachedProjectsList = [];
  var projectsListLoading = false;
  var activeExportJobsByProject = {};
  var selectedOverlayUid = null;
  var selectedBlurIndex = -1;
  var pendingOverlayLane = null;
  var activeModal = null;
  var activeWaveSurfer = null;
  var stageMode = "video";
  var timelineCollapsed = false;
  var timelineCustomMaxH = null; // "video" | "audio" — "audio" docks the waveform editor above the timeline
  var audioEditSnapshot = null; // v1.3.1: audio clip values captured when the waveform editor opens (for 취소)

  // v1.3.1: crisp inline SVG transport icons. Text glyphs like "❚❚" render as stacked
  // horizontal bars in some fonts, so play/pause always use SVG rectangles.
  var ICON_PLAY_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" focusable="false"><path d="M7.5 5.5v13l11-6.5z" fill="currentColor"/></svg>';
  var ICON_PAUSE_SVG = '<svg viewBox="0 0 24 24" width="14" height="14" aria-hidden="true" focusable="false"><rect x="6" y="4" width="4" height="16" rx="1" fill="currentColor"/><rect x="14" y="4" width="4" height="16" rx="1" fill="currentColor"/></svg>';
  function setPlayPauseIcon(btn, playing) {
    if (!btn) return;
    btn.innerHTML = playing ? ICON_PAUSE_SVG : ICON_PLAY_SVG;
    btn.setAttribute("aria-label", playing ? "일시정지" : "재생");
  }

  var ytState = { open: false, kind: "audio", url: "", busy: false, status: "", error: false };
  var keyHandlerBound = false;
  var activeProjectId = null; // server studio_projects.id this editor is auto-saving into
  var saveSeq = 0; // invalidates debounced saves scheduled before a project switch
  var saveChain = Promise.resolve(null); // serializes server saves so deletes can wait for them
  var projectsOpen = false;
  var pendingSnapshot = null; // export snapshot requested from the 작업 tab before mount
  var pxPerSec = 36; // NLE timeline zoom scale (14..120 px/sec)
  var activePopKind = null; // null | "speed" | "subtitle" | "add" | "project"
  var nleRefs = { playheadEl: null, timecodeEl: null, subtitleEl: null, stageFrame: null, scrollEl: null, playBtn: null, rulerEl: null };
  var deck = null; // Persistent double-buffered A/B <video> + synced <audio> deck (zero flicker!)
  var rafId = 0;

  function ensureDeck() {
    if (deck) return deck;
    function mkVid(id) {
      var v = document.createElement("video");
      v.id = id;
      v.className = "st-preview-video";
      v.playsInline = true;
      v.preload = "auto";
      return v;
    }
    var a = mkVid("stPreviewVideoA");
    var b = mkVid("stPreviewVideoB");
    a.classList.add("is-active");
    var bgm = document.createElement("audio");
    bgm.id = "stPreviewBgm";
    bgm.preload = "auto";
    deck = {
      slotA: a,
      slotB: b,
      active: "A",
      mediaId: { A: "", B: "" },
      src: { A: "", B: "" },
      loadGen: { A: 0, B: 0 },
      slotCleanup: { A: null, B: null },
      bgm: bgm,
      bgmSrc: "",
      currentClipUid: null,
      swapping: false,
    };
    return deck;
  }

  function clearSlotListeners(d, key) {
    if (d && d.slotCleanup && typeof d.slotCleanup[key] === "function") {
      try { d.slotCleanup[key](); } catch (_e) {}
      d.slotCleanup[key] = null;
    }
  }

  function setSlotListeners(d, key, el, events, handler) {
    clearSlotListeners(d, key);
    events.forEach(function (evName) { el.addEventListener(evName, handler); });
    d.slotCleanup[key] = function () {
      events.forEach(function (evName) { el.removeEventListener(evName, handler); });
    };
  }

  // Saved or imported projects can hold a clip with media_id but no stream_url.
  // Derive the stream URL so the preview does not stay black.
  function clipStreamUrl(clip) {
    if (!clip) return "";
    if (clip.stream_url) return clip.stream_url;
    if (clip.media_id) return "/api/media/" + encodeURIComponent(clip.media_id) + "/stream";
    return "";
  }

  function clipPlaySourceUrl(clip) {
    var streamUrl = clipStreamUrl(clip);
    if (!streamUrl) return "";
    if (window.VP_MEDIA_CACHE && typeof window.VP_MEDIA_CACHE.canonicalProxyUrl === "function") {
      return window.VP_MEDIA_CACHE.canonicalProxyUrl(streamUrl, clip.thumb_rev);
    }
    return streamUrl;
  }

  function resolveClipPlayUrl(clip) {
    if (!clipStreamUrl(clip)) return "";
    var playUrl = clipPlaySourceUrl(clip);
    if (window.VP_MEDIA_CACHE && typeof window.VP_MEDIA_CACHE.getUrl === "function") {
      var cached = window.VP_MEDIA_CACHE.getUrl(clip.media_id, playUrl, clip.thumb_rev);
      if (cached) return cached;
    }
    return playUrl;
  }

  function isVideoTimeBuffered(v, sec) {
    if (!v || !v.buffered || v.readyState < 2) return false;
    for (var i = 0; i < v.buffered.length; i++) {
      if (sec >= v.buffered.start(i) - 0.05 && sec <= v.buffered.end(i) + 0.05) return true;
    }
    return false;
  }

  // Instant filmstrip tile preview while scrubbing unbuffered ranges in Studio
  var stFilmstripDims = {}; // mediaId -> { url, frames }
  function ensureFilmstripDims(mediaId) {
    var key = String(mediaId || "");
    if (!key) return null;
    if (stFilmstripDims[key]) return stFilmstripDims[key];
    var url = "/api/media/" + encodeURIComponent(key) + "/filmstrip";
    var rec = { url: url, frames: 12, loaded: false };
    stFilmstripDims[key] = rec;
    var img = new Image();
    img.decoding = "async";
    img.onload = function () {
      rec.loaded = true;
      if (img.naturalWidth >= 160) {
        rec.frames = Math.max(1, Math.round(img.naturalWidth / 160));
        rec.tileWidth = img.naturalWidth / rec.frames;
        rec.tileHeight = img.naturalHeight;
      }
    };
    img.src = url;
    return rec;
  }

  function positiveScrubDimension(value) {
    var n = Number(value);
    return Number.isFinite(n) && n > 0;
  }

  function scrubPreviewDimensions(clip, rec) {
    var d = ensureDeck();
    var keys = [d.active, d.active === "A" ? "B" : "A"];
    for (var i = 0; i < keys.length; i++) {
      var key = keys[i];
      var video = key === "A" ? d.slotA : d.slotB;
      // Only use dimensions from the same media; another clip may have a different shape.
      if (
        d.mediaId[key] === clip.media_id &&
        positiveScrubDimension(video.videoWidth) &&
        positiveScrubDimension(video.videoHeight)
      ) {
        rec.videoWidth = video.videoWidth;
        rec.videoHeight = video.videoHeight;
        return { width: rec.videoWidth, height: rec.videoHeight };
      }
    }
    if (positiveScrubDimension(rec.videoWidth) && positiveScrubDimension(rec.videoHeight)) {
      return { width: rec.videoWidth, height: rec.videoHeight };
    }
    if (positiveScrubDimension(clip.width) && positiveScrubDimension(clip.height)) {
      return { width: Number(clip.width), height: Number(clip.height) };
    }
    return null;
  }

  function setScrubPreviewBox(el, parentW, parentH, aspectW, aspectH) {
    var scale = Math.min(parentW / aspectW, parentH / aspectH);
    var width = aspectW * scale;
    var height = aspectH * scale;
    el.style.left = ((parentW - width) / 2).toFixed(2) + "px";
    el.style.top = ((parentH - height) / 2).toFixed(2) + "px";
    el.style.width = width.toFixed(2) + "px";
    el.style.height = height.toFixed(2) + "px";
    return { width: width, height: height };
  }

  var stScrubPreviewState = null;
  var stScrubResizeObserver = null;

  function layoutStudioScrubPreview() {
    var s = stScrubPreviewState;
    if (!s) return false;
    var width = s.frame.clientWidth;
    var height = s.frame.clientHeight;
    if (width <= 0 || height <= 0) return false;
    var box = setScrubPreviewBox(s.el, width, height, s.videoWidth, s.videoHeight);
    // Filmstrip tiles are cropped by the server; never stretch those tiles again.
    setScrubPreviewBox(s.tile, box.width, box.height, s.tileWidth, s.tileHeight);
    return true;
  }

  function showStudioScrubPreview(hit) {
    var frame = nleRefs.stageFrame;
    if (!frame || !hit || !hit.clip || hit.clip.is_photo) return;
    var rec = ensureFilmstripDims(hit.clip.media_id);
    if (!rec || !rec.loaded) return;
    var dims = scrubPreviewDimensions(hit.clip, rec);
    var tileWidth = rec.tileWidth || 160;
    var tileHeight = rec.tileHeight || 90;
    if (!dims) {
      hideStudioScrubPreview();
      return;
    }

    var video = activeVideoEl();
    var d = ensureDeck();
    var sameVideoVisible =
      d.mediaId[d.active] === hit.clip.media_id &&
      video &&
      positiveScrubDimension(video.videoWidth) &&
      positiveScrubDimension(video.videoHeight);
    var aspectDifference = Math.abs(
      (dims.width / dims.height) / (tileWidth / tileHeight) - 1
    );
    // Portrait and other cropped thumbnails would replace the full picture with a fragment.
    // Keep the browser's last decoded frame until the actual seek completes.
    if (sameVideoVisible && aspectDifference > 0.03) {
      hideStudioScrubPreview();
      return;
    }

    var el = frame.querySelector(".st-scrub-preview");
    if (!el) {
      el = document.createElement("div");
      el.className = "st-scrub-preview";
      var tile = document.createElement("div");
      tile.className = "st-scrub-preview-tile";
      el.appendChild(tile);
      frame.appendChild(el);
    }
    var tileEl = el.querySelector(".st-scrub-preview-tile");
    var dur = Math.max(0.1, Number(hit.clip.duration_sec) || Number(hit.clip.out_sec) || 1);
    var frac = Math.max(0, Math.min(0.9999, (Number(hit.srcSec) || 0) / dur));
    var frames = Math.max(1, rec.frames || 12);
    var idx = Math.min(frames - 1, Math.floor(frac * frames));
    var posPct = frames > 1 ? ((idx / (frames - 1)) * 100) : 0;

    var previous = stScrubPreviewState;
    stScrubPreviewState = {
      frame: frame,
      el: el,
      tile: tileEl,
      videoWidth: dims.width,
      videoHeight: dims.height,
      tileWidth: tileWidth,
      tileHeight: tileHeight
    };
    var layoutUnchanged =
      previous &&
      previous.frame === frame &&
      previous.el === el &&
      previous.videoWidth === dims.width &&
      previous.videoHeight === dims.height &&
      previous.tileWidth === tileWidth &&
      previous.tileHeight === tileHeight;
    // ResizeObserver updates the layout if the stage changes size.
    if ((!layoutUnchanged || typeof ResizeObserver !== "function") && !layoutStudioScrubPreview()) {
      hideStudioScrubPreview();
      return;
    }
    if (typeof ResizeObserver === "function") {
      if (!stScrubResizeObserver) {
        stScrubResizeObserver = new ResizeObserver(layoutStudioScrubPreview);
      } else if (previous && previous.frame !== frame) {
        stScrubResizeObserver.disconnect();
      }
      if (!previous || previous.frame !== frame) {
        stScrubResizeObserver.observe(frame);
      }
    }

    tileEl.style.backgroundImage = 'url("' + rec.url + '")';
    tileEl.style.backgroundSize = (frames * 100) + "% 100%";
    tileEl.style.backgroundPosition = posPct.toFixed(2) + "% 50%";
    el.hidden = false;
  }

  function hideStudioScrubPreview() {
    if (stScrubResizeObserver) stScrubResizeObserver.disconnect();
    stScrubPreviewState = null;
    var frame = nleRefs.stageFrame;
    if (!frame) return;
    var el = frame.querySelector(".st-scrub-preview");
    if (el) el.hidden = true;
  }

  function activeVideoEl() {
    var d = ensureDeck();
    return d.active === "A" ? d.slotA : d.slotB;
  }

  function standbyVideoEl() {
    var d = ensureDeck();
    return d.active === "A" ? d.slotB : d.slotA;
  }

  function fmtTimecode(sec) {
    var s = Math.max(0, Number(sec) || 0);
    var m = Math.floor(s / 60);
    var rem = s - m * 60;
    var whole = Math.floor(rem);
    var tenths = Math.floor((rem - whole) * 10);
    return (m < 10 ? "0" + m : String(m)) + ":" + (whole < 10 ? "0" + whole : String(whole)) + "." + tenths;
  }

  // Compute flush magnetic timeline layout for all video clips (memoized for 60fps playback/scrubbing)
  var _cachedLayoutKey = "";
  var _cachedLayoutVal = null;
  var _cachedLayoutProject = null;
  var _layoutGen = 0;
  function invalidateTimelineLayout() {
    _layoutGen++;
    _cachedLayoutKey = "";
    _cachedLayoutVal = null;
    _cachedLayoutProject = null;
  }
  function cutRangesKey(ranges) {
    if (!ranges || !ranges.length) return "";
    var parts = new Array(ranges.length);
    for (var r = 0; r < ranges.length; r++) {
      var cr = ranges[r] || {};
      parts[r] = String(cr.start_sec != null ? cr.start_sec : cr.start) + "-" + String(cr.end_sec != null ? cr.end_sec : cr.end);
    }
    return parts.join(",");
  }
  function computeTimelineLayout() {
    var clips = project.clips || [];
    var keyParts = new Array(clips.length);
    for (var k = 0; k < clips.length; k++) {
      var ck = clips[k];
      keyParts[k] = [
        ck.uid, ck.in_sec, ck.out_sec, ck.duration_sec, ck.speed,
        ck.transition, ck.transition_duration, ck.photo_duration,
        cutRangesKey(ck.cut_ranges),
      ].join(":");
    }
    var key = _layoutGen + "#" + keyParts.join("|");
    if (_cachedLayoutVal && _cachedLayoutProject === project && _cachedLayoutKey === key) {
      for (var b = 0; b < _cachedLayoutVal.items.length && b < clips.length; b++) {
        _cachedLayoutVal.items[b].clip = clips[b];
      }
      return _cachedLayoutVal;
    }
    var items = [];
    var cursor = 0;
    for (var i = 0; i < clips.length; i++) {
      var c = clips[i];
      var dur = clipDuration(c);
      var overlap = 0;
      if (i > 0) {
        var prev = clips[i - 1];
        if (prev.transition && prev.transition !== "cut") {
          overlap = Math.min(Number(prev.transition_duration) || 0.6, clipDuration(prev) / 2, dur / 2);
        }
      }
      var start = Math.max(0, cursor - overlap);
      var end = start + dur;
      items.push({ clip: c, idx: i, start: start, end: end, dur: dur, overlap: overlap });
      cursor = end;
    }
    _cachedLayoutKey = key;
    _cachedLayoutProject = project;
    _cachedLayoutVal = { items: items, total: cursor };
    return _cachedLayoutVal;
  }

  function clipAtTimelineTime(t) {
    var lay = computeTimelineLayout();
    if (!lay.items.length) return null;
    var clamped = Math.max(0, Math.min(lay.total, Number(t) || 0));
    var chosen = lay.items[lay.items.length - 1];
    for (var i = 0; i < lay.items.length; i++) {
      if (clamped < lay.items[i].end - 0.001 || i === lay.items.length - 1) {
        chosen = lay.items[i];
        break;
      }
    }
    var localEff = Math.max(0, Math.min(chosen.dur, clamped - chosen.start));
    var srcSec = chosen.clip.is_photo ? 0 : effectiveToSourceTime(chosen.clip, localEff);
    return { item: chosen, clip: chosen.clip, idx: chosen.idx, localEff: localEff, srcSec: srcSec, total: lay.total };
  }

  function applySubtitleLive(clip) {
    if (!nleRefs.subtitleEl) return;
    var el = nleRefs.subtitleEl;
    var sub = clip && clip.subtitle;
    var txt = sub && sub.text ? sub.text.trim() : "";
    if (!txt) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.textContent = txt;
    el.className = "st-subtitle-preview pos-" + (sub.position || "bottom") + " sz-" + (sub.size || "medium");
  }

  function computeFadeOpacity(hit) {
    if (!hit || !hit.clip) return 1;
    var lay = computeTimelineLayout();
    var idx = hit.idx;
    var local = hit.localEff;
    var dur = hit.item.dur;
    var op = 1;
    // Outgoing fade on clip idx -> idx+1
    if (idx < lay.items.length - 1) {
      var tr = hit.clip.transition;
      if (tr && tr !== "cut") {
        var td = Math.min(Number(hit.clip.transition_duration) || 0.6, dur / 2, lay.items[idx + 1].dur / 2);
        if (td > 0.05 && dur - local < td) {
          op = Math.min(op, Math.max(0.08, (dur - local) / td));
        }
      }
    }
    // Incoming fade from clip idx-1 -> idx
    if (idx > 0) {
      var prev = lay.items[idx - 1].clip;
      if (prev.transition && prev.transition !== "cut") {
        var ptd = Math.min(Number(prev.transition_duration) || 0.6, lay.items[idx - 1].dur / 2, dur / 2);
        if (ptd > 0.05 && local < ptd) {
          op = Math.min(op, Math.max(0.08, local / ptd));
        }
      }
    }
    return op;
  }

  function preloadStandbyForIndex(idx) {
    var d = ensureDeck();
    var nextClip = project.clips[idx + 1];
    if (!nextClip || nextClip.is_photo) return;
    var sbKey = d.active === "A" ? "B" : "A";
    var sbEl = sbKey === "A" ? d.slotA : d.slotB;
    var nextUrl = resolveClipPlayUrl(nextClip);
    if (d.mediaId[sbKey] !== nextClip.media_id) {
      // v1.4.0: cancel any stale listeners on standby and bump its generation token.
      clearSlotListeners(d, sbKey);
      var sbGen = ++d.loadGen[sbKey];
      d.mediaId[sbKey] = nextClip.media_id;
      d.src[sbKey] = nextUrl;
      sbEl.src = nextUrl;
      sbEl.muted = true;
      sbEl.preload = "auto";
      setSlotListeners(d, sbKey, sbEl, ["loadedmetadata"], function onSbMeta() {
        clearSlotListeners(d, sbKey);
        if (d.loadGen[sbKey] !== sbGen || d.mediaId[sbKey] !== nextClip.media_id) return;
        try { sbEl.currentTime = Number(nextClip.in_sec) || 0; } catch (_e) {}
      });
    } else if (sbEl.readyState >= 1) {
      var target = Number(nextClip.in_sec) || 0;
      if (Math.abs((sbEl.currentTime || 0) - target) > 0.15) {
        try { sbEl.currentTime = target; } catch (_e) {}
      }
    }
  }

  function syncBgmToTimeline(t, playing) {
    var d = ensureDeck();
    if (!project.audioClips.length) {
      if (!d.bgm.paused) d.bgm.pause();
      return;
    }
    // Find which audio clip covers timeline time t
    var acc = 0;
    var found = null;
    for (var i = 0; i < project.audioClips.length; i++) {
      var a = project.audioClips[i];
      var ad = audioClipDuration(a);
      if (t >= acc && t < acc + ad) {
        found = { clip: a, local: t - acc };
        break;
      }
      acc += ad;
    }
    if (!found) {
      if (!d.bgm.paused) d.bgm.pause();
      return;
    }
    var aClip = found.clip;
    if (d.bgmSrc !== aClip.stream_url) {
      d.bgmSrc = aClip.stream_url;
      d.bgm.src = aClip.stream_url;
    }
    d.bgm.muted = !!aClip.muted;
    var vol = Math.max(0, Math.min(1, Number(aClip.volume !== undefined ? aClip.volume : 0.8) * Number(project.bgmVolume !== undefined ? project.bgmVolume : 0.8)));
    d.bgm.volume = vol;
    var targetSrc = (Number(aClip.in_sec) || 0) + found.local;
    if (Math.abs((d.bgm.currentTime || 0) - targetSrc) > 0.25 && d.bgm.readyState >= 1) {
      try { d.bgm.currentTime = targetSrc; } catch (_e) {}
    }
    if (playing && d.bgm.paused) d.bgm.play().catch(function () {});
    if (!playing && !d.bgm.paused) d.bgm.pause();
  }

  function updatePlayheadVisuals(t, total) {
    if (nleRefs.playheadEl) {
      nleRefs.frameTimeline.setPlayhead(t, { pxPerSec: pxPerSec });
    }
    if (nleRefs.timecodeEl) {
      nleRefs.timecodeEl.textContent = fmtTimecode(t) + " / " + fmtTimecode(total);
    }
  }

  function syncDeckToHit(hit, opts) {
    opts = opts || {};
    var d = ensureDeck();
    if (!hit || !hit.clip) return;
    var clip = hit.clip;
    d.currentClipUid = clip.uid;
    applySubtitleLive(clip);
    // v1.4.0: pass hit.localEff (was hit.localSec which was always undefined -> 0).
    var localEffSec = (hit && typeof hit.localEff === "number" && isFinite(hit.localEff)) ? hit.localEff : 0;
    applyLiveColorAndBlurPreview(clip, localEffSec);

    if (clip.is_photo) {
      if (!d.slotA.paused) d.slotA.pause();
      if (!d.slotB.paused) d.slotB.pause();
      hideStudioScrubPreview();
      return;
    }

    var actKey = d.active;
    var sbKey = actKey === "A" ? "B" : "A";
    var actEl = actKey === "A" ? d.slotA : d.slotB;
    var sbEl = sbKey === "A" ? d.slotA : d.slotB;

    var rate = Math.max(0.2, Math.min(4.0, Number(clip.speed) || 1.0));
    var muted = !!clip.muted;
    var vol = Math.max(0, Math.min(1, Number(clip.volume !== undefined ? clip.volume : 1.0)));
    var playUrl = resolveClipPlayUrl(clip);

    // 0. FIRST LOAD: load ONLY into the active slot; reserve standby strictly for the NEXT clip.
    if (!d.mediaId[actKey]) {
      clearSlotListeners(d, actKey);
      var firstGen = ++d.loadGen[actKey];
      d.mediaId[actKey] = clip.media_id;
      d.src[actKey] = playUrl;
      actEl.src = playUrl;
      actEl.muted = muted;
      actEl.volume = vol;
      actEl.preload = "auto";
      actEl.classList.add("is-active");
      actEl.style.opacity = String(computeFadeOpacity(hit));
      try { actEl.playbackRate = rate; } catch (_e) {}
      setSlotListeners(d, actKey, actEl, ["loadedmetadata"], function onFirst() {
        clearSlotListeners(d, actKey);
        if (d.loadGen[actKey] !== firstGen || d.mediaId[actKey] !== clip.media_id) return;
        try { actEl.currentTime = hit.srcSec; } catch (_e) {}
        if (opts.play && isPlaying) actEl.play().catch(function () {});
        if (window.VP_MEDIA_CACHE && clip.stream_url) {
          window.VP_MEDIA_CACHE.warm(clip.media_id, clipPlaySourceUrl(clip), clip.thumb_rev);
        }
      });
      preloadStandbyForIndex(hit.idx);
      return;
    }

    // 1. SAME-SOURCE EDIT / SEEK: NEVER reassign .src or call .load()!
    if (d.mediaId[actKey] === clip.media_id) {
      actEl.muted = muted;
      actEl.volume = vol;
      try { actEl.playbackRate = rate; } catch (_e) {}
      actEl.style.opacity = String(computeFadeOpacity(hit));
      if (opts.seek !== false) {
        if (actEl.readyState >= 1) {
          if (Math.abs((actEl.currentTime || 0) - hit.srcSec) > 0.04) {
            if (opts.fromScrub && !isVideoTimeBuffered(actEl, hit.srcSec)) {
              showStudioScrubPreview(hit);
              actEl.addEventListener("seeked", hideStudioScrubPreview, { once: true });
            }
            try { actEl.currentTime = hit.srcSec; } catch (_e) {}
          } else {
            hideStudioScrubPreview();
          }
        } else {
          var seekGen = d.loadGen[actKey];
          setSlotListeners(d, actKey, actEl, ["loadedmetadata"], function onM() {
            clearSlotListeners(d, actKey);
            if (d.loadGen[actKey] !== seekGen || d.mediaId[actKey] !== clip.media_id) return;
            try { actEl.currentTime = hit.srcSec; } catch (_e) {}
          });
        }
      }
      if (opts.play && actEl.paused) actEl.play().catch(function () {});
      preloadStandbyForIndex(hit.idx);
      return;
    }

    // 2. CROSS-CLIP SWAP: use preloaded standby buffer if ready, else load into standby with generation guard!
    function finishSwap() {
      d.active = sbKey;
      sbEl.muted = muted;
      sbEl.volume = vol;
      try { sbEl.playbackRate = rate; } catch (_e) {}
      sbEl.classList.add("is-active");
      sbEl.style.opacity = String(computeFadeOpacity(hit));
      actEl.classList.remove("is-active");
      actEl.style.opacity = "0";
      if (!actEl.paused) actEl.pause();
      hideStudioScrubPreview();
      if (opts.play && sbEl.paused) sbEl.play().catch(function () {});
      preloadStandbyForIndex(hit.idx);
    }

    if (d.mediaId[sbKey] === clip.media_id && sbEl.readyState >= 2) {
      clearSlotListeners(d, sbKey);
      try { sbEl.currentTime = hit.srcSec; } catch (_e) {}
      finishSwap();
      return;
    }

    // Load into standby slot while keeping old frame visible underneath (zero black flash, race-free!)
    clearSlotListeners(d, sbKey);
    var swapGen = ++d.loadGen[sbKey];
    d.mediaId[sbKey] = clip.media_id;
    d.src[sbKey] = playUrl;
    sbEl.src = playUrl;
    sbEl.muted = true;
    sbEl.preload = "auto";
    setSlotListeners(d, sbKey, sbEl, ["loadeddata", "canplay"], function onReady() {
      if (
        d.loadGen[sbKey] !== swapGen ||
        d.mediaId[sbKey] !== clip.media_id ||
        d.currentClipUid !== clip.uid ||
        sbEl.readyState < 2
      ) {
        return;
      }
      clearSlotListeners(d, sbKey);
      try { sbEl.currentTime = hit.srcSec; } catch (_e) {}
      finishSwap();
    });
  }

  function seekTimeline(t, opts) {
    opts = opts || {};
    var lay = computeTimelineLayout();
    var total = lay.total;
    playheadSec = Math.max(0, Math.min(total, Number(t) || 0));
    updatePlayheadVisuals(playheadSec, total);
    var hit = clipAtTimelineTime(playheadSec);
    if (hit) {
      syncDeckToHit(hit, { seek: true, play: !!opts.play, fromScrub: !!opts.fromScrub });
      syncBgmToTimeline(playheadSec, !!opts.play);
    }
  }

  function stopPlayback() {
    isPlaying = false;
    if (rafId) { cancelAnimationFrame(rafId); rafId = 0; }
    // The project list does not need video or audio elements.
    if (!deck) {
      setPlayPauseIcon(nleRefs.playBtn, false);
      return;
    }
    var d = ensureDeck();
    if (!d.slotA.paused) d.slotA.pause();
    if (!d.slotB.paused) d.slotB.pause();
    if (!d.bgm.paused) d.bgm.pause();
    setPlayPauseIcon(nleRefs.playBtn, false);
  }

  function startPlayback() {
    var lay = computeTimelineLayout();
    if (!lay.items.length || lay.total <= 0) return;
    if (playheadSec >= lay.total - 0.05) playheadSec = 0;
    isPlaying = true;
    setPlayPauseIcon(nleRefs.playBtn, true);
    var hit = clipAtTimelineTime(playheadSec);
    if (!hit) { stopPlayback(); return; }
    syncDeckToHit(hit, { seek: true, play: true });
    syncBgmToTimeline(playheadSec, true);

    var lastTick = performance.now();
    function tick(now) {
      if (!isPlaying) return;
      var dt = Math.min(0.1, Math.max(0, (now - lastTick) / 1000));
      lastTick = now;
      var curLay = computeTimelineLayout();
      if (!curLay.items.length) { stopPlayback(); return; }
      var curHit = clipAtTimelineTime(playheadSec);
      if (!curHit) { stopPlayback(); return; }

      if (curHit.clip.is_photo) {
        playheadSec += dt;
      } else {
        var v = activeVideoEl();
        var segs = keptSegments(curHit.clip);
        var lastEnd = segs.length ? segs[segs.length - 1].end : (curHit.clip.out_sec || curHit.clip.duration_sec || 1);
        if (v && !v.paused && v.readyState >= 2) {
          var hitCut = findCutAt(curHit.clip, v.currentTime);
          if (hitCut) {
            if (hitCut.end >= lastEnd - 0.03) {
              playheadSec = curHit.item.end + 0.01;
            } else {
              v.currentTime = hitCut.end;
              playheadSec = curHit.item.start + sourceToEffectiveTime(curHit.clip, hitCut.end);
            }
          } else if (v.currentTime >= lastEnd - 0.03 || v.ended) {
            playheadSec = curHit.item.end + 0.01;
          } else {
            playheadSec = curHit.item.start + sourceToEffectiveTime(curHit.clip, v.currentTime);
          }
          v.style.opacity = String(computeFadeOpacity(curHit));
        } else {
          playheadSec += dt;
        }
      }

      if (playheadSec >= curLay.total - 0.02) {
        playheadSec = curLay.total;
        updatePlayheadVisuals(playheadSec, curLay.total);
        stopPlayback();
        return;
      }

      var nextHit = clipAtTimelineTime(playheadSec);
      if (nextHit) {
        if (ensureDeck().currentClipUid !== nextHit.clip.uid) {
          syncDeckToHit(nextHit, { seek: true, play: true });
        } else {
          // v1.4.0: continuously update timed blur overlay during playback within the same clip.
          applyLiveColorAndBlurPreview(nextHit.clip, nextHit.localEff);
        }
      }
      updatePlayheadVisuals(playheadSec, curLay.total);
      syncBgmToTimeline(playheadSec, true);
      rafId = requestAnimationFrame(tick);
    }
    rafId = requestAnimationFrame(tick);
  }

  function togglePlayback() {
    if (isPlaying) stopPlayback();
    else startPlayback();
  }

  var waveformCache = {};
  var ST_COLOR_PRESETS = {
    original: { brightness: 0, contrast: 0, saturation: 1, temperature: 0 },
    vivid: { brightness: 0.05, contrast: 0.18, saturation: 1.35, temperature: 0.05 },
    warm: { brightness: 0.04, contrast: 0.06, saturation: 1.12, temperature: 0.38 },
    cinematic: { brightness: -0.04, contrast: 0.24, saturation: 0.85, temperature: -0.18 },
    bw: { brightness: 0, contrast: 0.18, saturation: 0, temperature: 0 },
  };

  function stHasColor(c) {
    if (!c) return false;
    return (
      Math.abs(Number(c.brightness) || 0) > 1e-3 ||
      Math.abs(Number(c.contrast) || 0) > 1e-3 ||
      Math.abs((c.saturation !== undefined ? Number(c.saturation) : 1) - 1) > 1e-3 ||
      Math.abs(Number(c.temperature) || 0) > 1e-3
    );
  }

  function stColorCssFilter(c) {
    if (!stHasColor(c)) return "";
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

  function drawWaveformCanvas(canvasEl, peaks, colorStr) {
    if (!canvasEl || !Array.isArray(peaks) || !peaks.length) return;
    var w = canvasEl.width || 240;
    var h = canvasEl.height || 26;
    var g = canvasEl.getContext("2d");
    if (!g) return;
    g.clearRect(0, 0, w, h);
    g.fillStyle = colorStr || "rgba(120, 210, 255, 0.72)";
    var n = peaks.length;
    var step = w / n;
    var bw = Math.max(1, step * 0.68);
    var mid = h / 2;
    for (var i = 0; i < n; i++) {
      var amp = Math.max(0.06, Math.min(1, Number(peaks[i]) || 0));
      var bh = Math.max(2, amp * (h - 4));
      g.fillRect(i * step, mid - bh / 2, bw, bh);
    }
  }

  function fetchAndDrawWaveform(mediaId, canvasEl, colorStr) {
    if (!mediaId || !canvasEl || !window.VP_API || !window.VP_API.getMediaWaveform) return;
    var cached = waveformCache[mediaId];
    if (cached && Array.isArray(cached.peaks)) {
      drawWaveformCanvas(canvasEl, cached.peaks, colorStr);
      return;
    }
    if (cached === "pending") return;
    waveformCache[mediaId] = "pending";
    window.VP_API.getMediaWaveform(mediaId, 120).then(function (res) {
      if (res && Array.isArray(res.peaks)) {
        waveformCache[mediaId] = res;
        drawWaveformCanvas(canvasEl, res.peaks, colorStr);
      } else {
        delete waveformCache[mediaId];
      }
    }).catch(function () {
      delete waveformCache[mediaId];
    });
  }

  function collectSnapTargets(excludeSec) {
    var pts = [0];
    var lay = computeTimelineLayout();
    (lay.items || []).forEach(function (it) {
      pts.push(it.start);
      pts.push(it.end);
    });
    var aCur = 0;
    (project.audioClips || []).forEach(function (a) {
      pts.push(aCur);
      aCur += audioClipDuration(a);
      pts.push(aCur);
    });
    if (excludeSec !== undefined) {
      pts = pts.filter(function (p) { return Math.abs(p - excludeSec) > 0.001; });
    }
    return pts;
  }

  function applyMagneticSnap(sec, thresholdSec) {
    if (project.magneticSnap === false) return { sec: sec, snapped: false, target: null };
    var thr = thresholdSec || 0.25;
    var pts = collectSnapTargets();
    var best = null;
    var bestD = thr;
    for (var i = 0; i < pts.length; i++) {
      var d = Math.abs(sec - pts[i]);
      if (d <= bestD) { bestD = d; best = pts[i]; }
    }
    if (best !== null) return { sec: best, snapped: true, target: best };
    return { sec: sec, snapped: false, target: null };
  }

  function showSnapGuide(targetSec, pxPerSec) {
    var guide = document.getElementById("stSnapGuide");
    if (!guide) return;
    if (targetSec === null || targetSec === undefined) {
      guide.hidden = true;
      return;
    }
    guide.hidden = false;
    guide.style.left = (targetSec * pxPerSec).toFixed(1) + "px";
  }

  function applyLiveColorAndBlurPreview(clip, clipLocalSec) {
    var vEl = activeVideoEl();
    var flt = clip ? stColorCssFilter(clip.color) : "";
    if (vEl) vEl.style.filter = flt;
    var pImg = nleRefs.stageFrame && nleRefs.stageFrame.querySelector("img.st-photo-preview");
    if (pImg) pImg.style.filter = flt;
    var frame = nleRefs.stageFrame;
    if (!frame) return;
    var layer = frame.querySelector(".st-timed-blur-preview-layer");
    if (!layer) {
      layer = document.createElement("div");
      layer.className = "st-timed-blur-preview-layer";
      frame.appendChild(layer);
    }
    if (window.VP_STUDIO_BOX) {
      window.VP_STUDIO_BOX.syncLayerToContentRect(layer, frame);
    }
    // Never clobber DOM while user is actively dragging/resizing a blur box
    if (layer.querySelector(".is-dragging, .is-resizing")) return;

    var blurs = (clip && Array.isArray(clip.timed_blurs)) ? clip.timed_blurs : [];
    var t = Number(clipLocalSec || 0);
    var activeEntries = [];
    var keyParts = [clip ? String(clip.uid || "") : "", String(selectedBlurIndex)];
    for (var bi = 0; bi < blurs.length; bi++) {
      var tb = blurs[bi];
      if (t >= Number(tb.start || 0) - 0.05 && t <= Number(tb.end || 0) + 0.05) {
        activeEntries.push({ tb: tb, idx: bi });
        keyParts.push([
          bi,
          tb.mode === "mosaic" ? "m" : "b",
          (Number(tb.x || 0) * 100).toFixed(2),
          (Number(tb.y || 0) * 100).toFixed(2),
          (Number(tb.w || 0.2) * 100).toFixed(2),
          (Number(tb.h || 0.2) * 100).toFixed(2),
          Math.max(4, Math.min(28, Number(tb.strength || 16))),
        ].join(":"));
      }
    }
    var blurSig = keyParts.join("|");
    if (layer.dataset.blurSig === blurSig) return;
    layer.dataset.blurSig = blurSig;
    layer.textContent = "";

    var guideV = document.createElement("div");
    guideV.className = "st-snap-guide vertical";
    guideV.hidden = true;
    var guideH = document.createElement("div");
    guideH.className = "st-snap-guide horizontal";
    guideH.hidden = true;
    layer.appendChild(guideV);
    layer.appendChild(guideH);

    activeEntries.forEach(function (entry) {
      var tb = entry.tb;
      var bi = entry.idx;
      var box = document.createElement("div");
      box.className = "st-timed-blur-box " + (tb.mode === "mosaic" ? "mosaic" : "blur") + (selectedBlurIndex === bi ? " selected" : "");
      box.setAttribute("data-testid", "studio-blur-box");
      box.setAttribute("data-blur-index", String(bi));
      box.setAttribute("aria-label", (tb.mode === "mosaic" ? "모자이크" : "블러") + " 영역 " + (bi + 1));
      var rect = {
        x: Number(tb.x !== undefined ? tb.x : 0.25),
        y: Number(tb.y !== undefined ? tb.y : 0.25),
        w: Number(tb.w !== undefined ? tb.w : 0.35),
        h: Number(tb.h !== undefined ? tb.h : 0.3),
      };
      if (window.VP_STUDIO_BOX) {
        window.VP_STUDIO_BOX.applyBoxCss(box, rect);
      } else {
        box.style.left = (rect.x * 100).toFixed(2) + "%";
        box.style.top = (rect.y * 100).toFixed(2) + "%";
        box.style.width = (rect.w * 100).toFixed(2) + "%";
        box.style.height = (rect.h * 100).toFixed(2) + "%";
      }
      var px = Math.max(4, Math.min(28, Number(tb.strength || 16)));
      box.style.backdropFilter = "blur(" + px + "px)";
      box.style.webkitBackdropFilter = "blur(" + px + "px)";

      if (window.VP_STUDIO_BOX) {
        window.VP_STUDIO_BOX.attachBoxInteraction({
          boxEl: box,
          layerEl: layer,
          frameEl: frame,
          testIdPrefix: "studio-blur-box-" + bi,
          keepAspect: false,
          minSize: 0.04,
          guideV: guideV,
          guideH: guideH,
          getRect: function () {
            return { x: Number(tb.x || 0), y: Number(tb.y || 0), w: Number(tb.w || 0.2), h: Number(tb.h || 0.2) };
          },
          setRect: function (r) {
            tb.x = Number(r.x.toFixed(4));
            tb.y = Number(r.y.toFixed(4));
            tb.w = Number(r.w.toFixed(4));
            tb.h = Number(r.h.toFixed(4));
          },
          onSelect: function () {
            if (selectedBlurIndex !== bi) {
              selectedBlurIndex = bi;
              layer.querySelectorAll(".st-timed-blur-box").forEach(function (el) {
                el.classList.toggle("selected", el === box);
              });
            }
          },
          onCommit: function (r) {
            pushUndo();
            tb.x = Number(r.x.toFixed(4));
            tb.y = Number(r.y.toFixed(4));
            tb.w = Number(r.w.toFixed(4));
            tb.h = Number(r.h.toFixed(4));
            layer.dataset.blurSig = "";
            persistDraft();
          },
          onDelete: function () {
            if (!clip || !Array.isArray(clip.timed_blurs)) return;
            pushUndo();
            clip.timed_blurs.splice(bi, 1);
            selectedBlurIndex = -1;
            layer.dataset.blurSig = "";
            persistDraft();
            render();
          },
        });
      }
      layer.appendChild(box);
    });
  }

  function defaultProject() {
    return {
      title: "새 편집 프로젝트",
      aspectRatio: "16:9",
      fillMode: "blur",
      resolution: "original",
      fps: "original",
      codec: "h264",
      quality: "standard",
      magneticSnap: true,
      bgmDucking: false,
      originalVolume: 1.0,
      bgmVolume: 0.8,
      clips: [],
      audioClips: [],
      overlays: [],
    };
  }

  function cloneProject(p) {
    return JSON.parse(JSON.stringify(p));
  }

  function fmtTime(sec) {
    var s = Math.max(0, Number(sec) || 0);
    var m = Math.floor(s / 60);
    var r = Math.floor(s % 60);
    return m + ":" + (r < 10 ? "0" + r : String(r));
  }

  function fmtSec1(sec) {
    return (Math.max(0, Number(sec) || 0)).toFixed(1) + "초";
  }

  function normalizeCutRanges(c) {
    if (!c || c.is_photo || !Array.isArray(c.cut_ranges) || !c.cut_ranges.length) return [];
    var inS = Math.max(0, Number(c.in_sec) || 0);
    var outS = Math.max(inS + 0.1, Number(c.out_sec) || Number(c.duration_sec) || 1);
    var valid = [];
    for (var i = 0; i < c.cut_ranges.length; i++) {
      var r = c.cut_ranges[i];
      if (!r) continue;
      var s = Math.max(inS, Math.min(outS, Number(r.start)));
      var e = Math.max(inS, Math.min(outS, Number(r.end)));
      if (isFinite(s) && isFinite(e) && e - s >= 0.05) {
        valid.push({ start: Number(s.toFixed(3)), end: Number(e.toFixed(3)) });
      }
    }
    valid.sort(function (a, b) { return a.start - b.start || a.end - b.end; });
    var merged = [];
    for (var j = 0; j < valid.length; j++) {
      var cur = valid[j];
      if (merged.length && cur.start <= merged[merged.length - 1].end + 0.02) {
        merged[merged.length - 1].end = Math.max(merged[merged.length - 1].end, cur.end);
      } else {
        merged.push({ start: cur.start, end: cur.end });
      }
    }
    return merged;
  }

  function keptSegments(c) {
    if (!c || c.is_photo) return [];
    var inS = Math.max(0, Number(c.in_sec) || 0);
    var outS = Math.max(inS + 0.1, Number(c.out_sec) || Number(c.duration_sec) || 1);
    var cuts = normalizeCutRanges(c);
    if (!cuts.length) return [{ start: inS, end: outS }];
    var segs = [];
    var cursor = inS;
    for (var i = 0; i < cuts.length; i++) {
      if (cuts[i].start - cursor >= 0.02) {
        segs.push({ start: cursor, end: cuts[i].start });
      }
      cursor = Math.max(cursor, cuts[i].end);
    }
    if (outS - cursor >= 0.02) {
      segs.push({ start: cursor, end: outS });
    }
    return segs;
  }

  function cutTotalDuration(c) {
    var cuts = normalizeCutRanges(c);
    var sum = 0;
    for (var i = 0; i < cuts.length; i++) sum += (cuts[i].end - cuts[i].start);
    return sum;
  }

  function findCutAt(c, srcSec) {
    var cuts = normalizeCutRanges(c);
    for (var i = 0; i < cuts.length; i++) {
      if (srcSec >= cuts[i].start - 0.02 && srcSec < cuts[i].end - 0.01) {
        return cuts[i];
      }
    }
    return null;
  }

  function sourceToEffectiveTime(c, srcSec) {
    if (!c || c.is_photo) return 0;
    var segs = keptSegments(c);
    var speed = Math.max(0.2, Number(c.speed) || 1);
    var acc = 0;
    for (var i = 0; i < segs.length; i++) {
      if (srcSec <= segs[i].start) break;
      if (srcSec >= segs[i].end) {
        acc += (segs[i].end - segs[i].start);
      } else {
        acc += (srcSec - segs[i].start);
        break;
      }
    }
    return acc / speed;
  }

  function effectiveToSourceTime(c, effSec) {
    if (!c || c.is_photo) return 0;
    var segs = keptSegments(c);
    if (!segs.length) return Number(c.in_sec) || 0;
    var speed = Math.max(0.2, Number(c.speed) || 1);
    var rem = Math.max(0, effSec * speed);
    for (var i = 0; i < segs.length; i++) {
      var len = segs[i].end - segs[i].start;
      if (rem <= len || i === segs.length - 1) {
        return Math.min(segs[i].end, segs[i].start + rem);
      }
      rem -= len;
    }
    return segs[segs.length - 1].end;
  }

  function addMiddleCutRange(c, preferredSrcSec) {
    if (!c || c.is_photo) return false;
    var existing = normalizeCutRanges(c);
    if (existing.length >= 50) {
      toast("클립당 중간 잘라내기는 최대 50개까지 추가할 수 있습니다", true);
      return false;
    }
    var segs = keptSegments(c);
    if (!segs.length) {
      toast("더 이상 잘라낼 구간이 없습니다", true);
      return false;
    }
    // Prefer the kept segment containing the playhead if wide enough, else longest kept segment.
    var target = null;
    if (typeof preferredSrcSec === "number" && isFinite(preferredSrcSec)) {
      for (var i = 0; i < segs.length; i++) {
        if (preferredSrcSec >= segs[i].start && preferredSrcSec <= segs[i].end && (segs[i].end - segs[i].start) >= 0.4) {
          target = segs[i];
          break;
        }
      }
    }
    if (!target) {
      target = segs[0];
      for (var j = 1; j < segs.length; j++) {
        if ((segs[j].end - segs[j].start) > (target.end - target.start)) target = segs[j];
      }
    }
    var segLen = target.end - target.start;
    if (segLen < 0.35) {
      toast("남은 구간이 너무 짧아 중간을 잘라낼 수 없습니다", true);
      return false;
    }
    var cutLen = Math.max(0.2, Math.min(segLen * 0.36, segLen - 0.25));
    var center = (typeof preferredSrcSec === "number" && preferredSrcSec > target.start + 0.1 && preferredSrcSec < target.end - 0.1)
      ? preferredSrcSec
      : (target.start + segLen / 2);
    var s = Math.max(target.start + 0.1, center - cutLen / 2);
    var e = Math.min(target.end - 0.1, s + cutLen);
    if (e - s < 0.15) {
      s = target.start + segLen * 0.3;
      e = target.start + segLen * 0.7;
    }
    pushUndo();
    var next = existing.concat([{ start: Number(s.toFixed(2)), end: Number(e.toFixed(2)) }]);
    c.cut_ranges = next;
    c.cut_ranges = normalizeCutRanges(c);
    persistDraft();
    return true;
  }

  function clipDuration(c) {
    if (!c) return 0;
    if (c.is_photo) return Math.max(1, Math.min(30, Number(c.photo_duration) || 3));
    var segs = keptSegments(c);
    var raw = 0;
    for (var i = 0; i < segs.length; i++) raw += (segs[i].end - segs[i].start);
    raw = Math.max(0.05, raw);
    return raw / Math.max(0.2, Number(c.speed) || 1);
  }

  function audioClipDuration(a) {
    if (!a) return 0;
    return Math.max(0.1, (Number(a.out_sec) || Number(a.duration_sec) || 1) - (Number(a.in_sec) || 0));
  }

  function totalTimelineDuration() {
    var total = 0;
    for (var i = 0; i < project.clips.length; i++) {
      var d = clipDuration(project.clips[i]);
      total += d;
      if (i > 0) {
        var prev = project.clips[i - 1];
        if (prev.transition && prev.transition !== "cut") {
          var td = Math.min(Number(prev.transition_duration) || 0.6, clipDuration(prev) / 2, d / 2);
          total = Math.max(0.1, total - td);
        }
      }
    }
    return total;
  }

  function draftStorageKey() {
    return currentUserId !== null ? ("kp_studio_draft:" + String(currentUserId)) : null;
  }

  // v1.2.1.3: older projects stored "T 텍스트" as a fixed per-clip subtitle that could not
  // be moved or shown on the overlay track. Convert each one into a normal text overlay
  // spanning that clip, so every text item lives on the overlay layer.
  var MAX_STUDIO_OVERLAYS = 30; // backend limit: app/studio.py StudioRenderRequest.overlays

  function migrateClipSubtitlesToOverlays(proj) {
    var lay = computeTimelineLayoutFor(proj.clips);
    proj.clips.forEach(function (c, i) {
      if (!c || !c.subtitle || !String(c.subtitle.text || "").trim()) return;
      // v1.2.1.3 I3: never exceed the 30-overlay limit; extra subtitles stay as clip subtitles,
      // which the renderer still draws, so export keeps working.
      if (proj.overlays.length >= MAX_STUDIO_OVERLAYS) return;
      var it = lay[i];
      var pos = c.subtitle.position || "bottom";
      var size = c.subtitle.size || "medium";
      proj.overlays.push({
        uid: "ov_sub_" + Date.now() + "_" + i + "_" + Math.random().toString(36).slice(2, 5),
        kind: "text",
        text: String(c.subtitle.text).trim().slice(0, 160),
        start_sec: Number(it.start.toFixed(2)),
        end_sec: Number(Math.max(it.start + 0.2, it.end).toFixed(2)),
        x: 0.5,
        y: pos === "top" ? 0.12 : (pos === "center" ? 0.5 : 0.86),
        scale: size === "small" ? 0.72 : (size === "large" ? 1.32 : 1),
        color: "#ffffff",
        opacity: 1,
      });
      c.subtitle = null;
    });
  }

  // Timeline spans for a clip list (same overlap rules as computeTimelineLayout).
  function computeTimelineLayoutFor(clips) {
    var items = [];
    var cursor = 0;
    for (var i = 0; i < clips.length; i++) {
      var c = clips[i];
      var dur = clipDuration(c);
      var overlap = 0;
      if (i > 0) {
        var prev = clips[i - 1];
        if (prev && prev.transition && prev.transition !== "cut") {
          overlap = Math.min(Number(prev.transition_duration) || 0.6, clipDuration(prev) / 2, dur / 2);
        }
      }
      var start = Math.max(0, cursor - overlap);
      items.push({ start: start, end: start + dur });
      cursor = start + dur;
    }
    return items;
  }

  function normalizeProject(parsed) {
    var merged = Object.assign(defaultProject(), parsed || {});
    if (!Array.isArray(merged.clips)) merged.clips = [];
    if (!Array.isArray(merged.audioClips)) merged.audioClips = [];
    if (!Array.isArray(merged.overlays)) merged.overlays = [];
    if (!merged.resolution) merged.resolution = "original";
    merged.clips.forEach(function (c) {
      if (!c) return;
      if (!Array.isArray(c.cut_ranges)) c.cut_ranges = [];
      if (c.rotate === undefined) c.rotate = 0;
      if (c.flip_h === undefined) c.flip_h = false;
      if (c.flip_v === undefined) c.flip_v = false;
      if (c.transition === "fade") c.transition = "crossfade";
    });
    merged.overlays.forEach(function (o) {
      if (!o) return;
      if (!o.uid) o.uid = "ov_" + Date.now() + "_" + Math.random().toString(36).slice(2, 6);
      if (!o.color) o.color = "#ffffff";
      if (o.opacity === undefined || o.opacity === null) o.opacity = 1;
    });
    migrateClipSubtitlesToOverlays(merged);
    delete merged._projectId;
    return merged;
  }

  function readLocalDraft() {
    var key = draftStorageKey();
    if (!key) return null;
    try {
      var raw = localStorage.getItem(key);
      if (!raw) return null;
      var parsed = JSON.parse(raw);
      return (parsed && typeof parsed === "object") ? parsed : null;
    } catch (_err) {
      return null;
    }
  }

  function loadDraftForUser() {
    var parsed = readLocalDraft();
    activeProjectId = (parsed && typeof parsed._projectId === "string") ? parsed._projectId : null;
    return parsed ? normalizeProject(parsed) : defaultProject();
  }

  function writeLocalDraft() {
    var key = draftStorageKey();
    if (!key) return;
    try {
      var stored = cloneProject(project);
      if (activeProjectId) stored._projectId = activeProjectId;
      localStorage.setItem(key, JSON.stringify(stored));
    } catch (_err) {}
  }

  function serverSave() {
    if (currentUserId === null || !window.VP_API.saveStudioDraft) return Promise.resolve(null);
    // Snapshot now: the project or its id may change while an earlier save is still queued.
    var snapshot = cloneProject(project);
    var targetId = activeProjectId;
    var seq = saveSeq;
    var run = saveChain.catch(function () { return null; }).then(function () {
      // A first save has no id yet; if an earlier save created the project and nothing
      // switched/deleted since, reuse the id it returned.
      var sendId = targetId || (seq === saveSeq ? activeProjectId : null);
      return window.VP_API.saveStudioDraft(snapshot, sendId).then(function (res) {
        if (seq !== saveSeq) return res;
        if (res && res.project_id && res.project_id !== activeProjectId) {
          activeProjectId = res.project_id;
          writeLocalDraft();
        }
        return res;
      });
    });
    saveChain = run.catch(function () { return null; });
    return run;
  }

  // v1.2.1.3 L1: before deleting a project, drop queued saves and wait until every
  // save already sent has finished, so no PUT can land after the DELETE.
  function settleSavesBeforeDelete() {
    saveSeq += 1;
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    return saveChain.catch(function () { return null; });
  }

  // Save the current project to the server right now (before switching projects).
  function flushActiveNow() {
    saveSeq += 1;
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    if (currentUserId === null) return Promise.resolve(null);
    writeLocalDraft();
    return serverSave();
  }

  // Replace the editor contents with another project's state.
  function adoptProject(state, projectId) {
    saveSeq += 1;
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    project = normalizeProject(state);
    activeProjectId = projectId || null;
    undoStack = [];
    redoStack = [];
    selected = { track: "video", uid: null };
    stageMode = "video";
    playheadSec = 0;
    isPlaying = false;
    projectsOpen = false;
    closePopover();
    writeLocalDraft();
    ensureValidSelection();
    if (hooks && typeof hooks.onBadgeChange === "function") {
      hooks.onBadgeChange(cachedProjectsList.length > 0 ? cachedProjectsList.length : ((project.clips.length + project.audioClips.length) > 0 ? 1 : 0));
    }
    render();
  }

  function sessionIsCurrent(gen, uid) {
    if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return false;
    return currentUserId !== null && currentUserId === uid;
  }

  function startNewProject(openPicker) {
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    // Always persist the current project first so it stays listed in 최근 프로젝트.
    flushActiveNow().then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.createStudioProject();
    }).then(function (created) {
      if (!created || !sessionIsCurrent(gen, uid)) return;
      adoptProject(created.state, created.id);
      toast("새 편집을 시작했습니다 · 이전 편집은 '최근 프로젝트'에 보관되어 있습니다");
      // A new project starts by choosing its media. Closing the picker leaves an empty project.
      if (openPicker === true) openStudioPickerWindow("video", true);
    }).catch(function (err) {
      if (!sessionIsCurrent(gen, uid)) return;
      toast((err && err.message) || "새 편집을 시작하지 못했습니다", true);
    });
  }

  function switchToProject(projectId) {
    if (projectId === activeProjectId) {
      projectsOpen = false;
      render();
      return;
    }
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    flushActiveNow().then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.openStudioProject(projectId);
    }).then(function (opened) {
      if (!opened || !sessionIsCurrent(gen, uid)) return;
      adoptProject(opened.state, opened.id);
      toast("이전 편집을 불러왔습니다");
    }).catch(function (err) {
      if (!sessionIsCurrent(gen, uid)) return;
      toast((err && err.message) || "프로젝트를 불러오지 못했습니다", true);
    });
  }

  function fmtProjectTime(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    if (d.toDateString() === new Date().toDateString()) return "오늘 " + hh + ":" + mm;
    return (d.getMonth() + 1) + "월 " + d.getDate() + "일 " + hh + ":" + mm;
  }

  function toggleProjectsPanel() {
    projectsOpen = !projectsOpen;
    render();
    if (!projectsOpen) return;
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    // Make sure the latest edits of the current project are reflected in the list.
    flushActiveNow().catch(function () {}).then(function () {
      return window.VP_API.listStudioProjects();
    }).then(function (data) {
      if (!sessionIsCurrent(gen, uid) || !projectsOpen || !containerEl) return;
      fillProjectsPanel((data && data.items) || []);
    }).catch(function () {
      if (!sessionIsCurrent(gen, uid)) return;
      fillProjectsPanel([]);
    });
  }

  function fillProjectsPanel(items) {
    var list = containerEl && containerEl.querySelector("#stProjectsList");
    if (!list) return;
    list.textContent = "";
    if (!items.length) {
      var empty = document.createElement("div");
      empty.className = "st-projects-empty";
      empty.textContent = "아직 저장된 편집이 없습니다";
      list.appendChild(empty);
      return;
    }
    items.forEach(function (it) {
      var row = document.createElement("button");
      row.type = "button";
      row.className = "st-project-row" + (it.is_active ? " active" : "");
      row.setAttribute("data-project-id", it.id);
      var name = document.createElement("span");
      name.className = "st-project-name";
      name.textContent = it.title || "새 편집 프로젝트";
      var meta = document.createElement("span");
      meta.className = "st-project-meta";
      meta.textContent = "클립 " + (it.clip_count || 0) + "개 · " + fmtProjectTime(it.updated_at) + (it.is_active ? " · 지금 편집 중" : "");
      row.appendChild(name);
      row.appendChild(meta);
      row.addEventListener("click", function () { switchToProject(it.id); });
      list.appendChild(row);
    });
  }

  // Open an export snapshot (from 작업 > 다시 편집) as a NEW project.
  // The previously active project is saved first and stays in 최근 프로젝트.
  function restoreJobSnapshot(snapshot, skippedCount) {
    if (!snapshot || typeof snapshot !== "object") return Promise.resolve(false);
    if (!containerEl || currentUserId === null) {
      pendingSnapshot = { snapshot: snapshot, skipped: skippedCount || 0 };
      return Promise.resolve(false);
    }
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    return flushActiveNow().catch(function () { return null; }).then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.createStudioProjectFromState(normalizeProject(snapshot));
    }).then(function (created) {
      if (!created || !sessionIsCurrent(gen, uid)) return false;
      adoptProject(created.state, created.id);
      var skipped = Number(skippedCount) || 0;
      if (skipped > 0) {
        toast("내보내기 당시 편집을 불러왔습니다 · 삭제된 항목 " + skipped + "개는 건너뛰었습니다");
      } else {
        toast("내보내기 당시 편집을 새 프로젝트로 불러왔습니다 · 이전 편집은 '최근 프로젝트'에 보관되어 있습니다");
      }
      return true;
    }).catch(function (err) {
      if (sessionIsCurrent(gen, uid)) toast((err && err.message) || "편집을 불러오지 못했습니다", true);
      return false;
    });
  }

  function persistDraft() {
    writeLocalDraft();
    if (hooks && typeof hooks.onBadgeChange === "function") {
      hooks.onBadgeChange(cachedProjectsList.length > 0 ? cachedProjectsList.length : ((project.clips.length + project.audioClips.length) > 0 ? 1 : 0));
    }
    // Debounced server-side auto-save into the active project
    if (saveTimer) clearTimeout(saveTimer);
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var seq = ++saveSeq;
    saveTimer = setTimeout(function () {
      if (seq !== saveSeq) return;
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
      if (currentUserId === null || !window.VP_API.saveStudioDraft) return;
      serverSave().catch(function () {});
    }, 800);
  }

  function pushUndo() {
    undoStack.push(cloneProject(project));
    if (undoStack.length > MAX_UNDO) undoStack.shift();
    redoStack = [];
  }

  function doUndo() {
    if (!undoStack.length) return;
    redoStack.push(cloneProject(project));
    project = undoStack.pop();
    invalidateTimelineLayout();
    ensureValidSelection();
    persistDraft();
    render();
    toast("이전 상태로 되돌렸습니다");
  }

  function doRedo() {
    if (!redoStack.length) return;
    undoStack.push(cloneProject(project));
    project = redoStack.pop();
    invalidateTimelineLayout();
    ensureValidSelection();
    persistDraft();
    render();
    toast("다시 실행했습니다");
  }

  function toast(msg, isErr, key) {
    if (hooks && typeof hooks.onToast === "function") hooks.onToast(msg, !!isErr, key);
  }

  function ensureValidSelection() {
    if (selectedOverlayUid && !(project.overlays || []).some(function (o) { return o.uid === selectedOverlayUid; })) {
      selectedOverlayUid = null;
    }
    if (selected.track === "video") {
      if (!project.clips.some(function (c) { return c.uid === selected.uid; })) {
        selected.uid = project.clips.length ? project.clips[0].uid : null;
      }
    } else if (selected.track === "audio") {
      if (!project.audioClips.some(function (a) { return a.uid === selected.uid; })) {
        if (project.audioClips.length) {
          selected.uid = project.audioClips[0].uid;
        } else {
          selected.track = "video";
          selected.uid = project.clips.length ? project.clips[0].uid : null;
        }
      }
    }
  }

  function getSelectedVideoClip() {
    if (selected.track !== "video" || !selected.uid) return null;
    return project.clips.find(function (c) { return c.uid === selected.uid; }) || null;
  }

  function getSelectedOverlay() {
    if (!selectedOverlayUid || !project || !Array.isArray(project.overlays)) return null;
    return project.overlays.find(function (o) { return o && o.uid === selectedOverlayUid; }) || null;
  }

  // v1.2.1.3: one selection across every timeline layer (video clip, audio, overlay).
  function selectOverlay(uid) {
    selectedOverlayUid = uid;
  }

  function selectClipItem(track, uid) {
    selectedOverlayUid = null;
    selected = { track: track, uid: uid };
  }

  function getSelectedAudioClip() {
    if (selected.track !== "audio" || !selected.uid) return null;
    return project.audioClips.find(function (a) { return a.uid === selected.uid; }) || null;
  }

  function makeVideoClip(it) {
    var mime = String(it.mime_type || "");
    var isPhoto = mime.indexOf("image/") === 0 || it.media_kind === "image";
    var dur = isPhoto ? 3.0 : (Number(it.duration_sec) || 5.0);
    return {
      uid: "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
      media_id: it.id,
      title: it.title || (isPhoto ? "사진" : "영상"),
      is_photo: isPhoto,
      duration_sec: dur,
      in_sec: 0,
      out_sec: dur,
      cut_ranges: [],
      photo_duration: 3.0,
      gentle_zoom: false,
      speed: 1.0,
      volume: 1.0,
      muted: false,
      transition: "cut",
      transition_duration: 0.6,
      subtitle: { text: "", position: "bottom", size: "medium" },
      thumb_url: it.thumb_url || ((window.VP_API && window.VP_API.fallbackThumbUrl)
          ? window.VP_API.fallbackThumbUrl("media", it.id)
          : ("/api/media/" + encodeURIComponent(it.id) + "/thumb")),
      stream_url: it.stream_url || ("/api/media/" + encodeURIComponent(it.id) + "/stream"),
      thumb_rev: it.thumb_rev || "",
      width: it.width || 0,
      height: it.height || 0,
      fps: Number(it.fps) || 0, // F049: export estimate follows the source fps
    };
  }

  function makeAudioClip(it, rangeOverride) {
    var dur = Number(it.duration_sec) || 10.0;
    var inS = rangeOverride && typeof rangeOverride.in_sec === "number" ? rangeOverride.in_sec : 0;
    var outS = rangeOverride && typeof rangeOverride.out_sec === "number" ? rangeOverride.out_sec : dur;
    var fadeOut = rangeOverride && typeof rangeOverride.fade_out === "number" ? rangeOverride.fade_out : 1.0;
    return {
      uid: "ac_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
      media_id: it.id,
      title: it.title || "오디오",
      duration_sec: dur,
      in_sec: Math.max(0, inS),
      out_sec: Math.max(inS + 0.2, Math.min(dur, outS)),
      volume: 0.8,
      muted: false,
      fade_in: 0,
      fade_out: fadeOut,
      transition: "cut",
      transition_duration: 1.0,
      stream_url: it.stream_url || ("/api/media/" + encodeURIComponent(it.id) + "/stream"),
    };
  }

  function appendItems(items) {
    studioSubView = "editor";
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!valid.length) return;
    pushUndo();
    var vAdded = 0;
    var aAdded = 0;
    valid.forEach(function (it) {
      var mime = String(it.mime_type || "");
      var isAudio = mime.indexOf("audio/") === 0 || it.media_kind === "audio";
      if (isAudio) {
        var ac = makeAudioClip(it);
        project.audioClips.push(ac);
        aAdded += 1;
        if (!selected.uid) { selected.track = "audio"; selected.uid = ac.uid; }
      } else {
        var vc = makeVideoClip(it);
        project.clips.push(vc);
        vAdded += 1;
        selected.track = "video";
        selected.uid = vc.uid;
      }
    });
    persistDraft();
    render();
    var parts = [];
    if (vAdded > 0) parts.push("영상·사진 " + vAdded + "개");
    if (aAdded > 0) parts.push("오디오 " + aAdded + "개");
    toast(parts.join(" · ") + "를 편집실에 추가했습니다", false, "studio-add");
  }

  function splitSelectedClip() {
    var hit = clipAtTimelineTime(playheadSec);
    var c = (hit && hit.clip) ? hit.clip : getSelectedVideoClip();
    if (!c) return;
    var idx = project.clips.findIndex(function (x) { return x.uid === c.uid; });
    if (idx < 0) return;

    if (c.is_photo) {
      var half = Math.max(1.0, Number((clipDuration(c) / 2).toFixed(1)));
      if (half < 1.0) { toast("사진 길이가 너무 짧아 나눌 수 없습니다", true); return; }
      pushUndo();
      c.photo_duration = half;
      var copyP = cloneProject(c);
      copyP.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
      project.clips.splice(idx + 1, 0, copyP);
      selected.track = "video";
      selected.uid = copyP.uid;
      persistDraft();
      render();
      toast("사진 클립을 둘로 나누었습니다");
      return;
    }

    var splitSrc = (c.in_sec + c.out_sec) / 2;
    if (hit && hit.clip.uid === c.uid && hit.srcSec > c.in_sec + 0.15 && hit.srcSec < c.out_sec - 0.15) {
      splitSrc = hit.srcSec;
    }
    if (splitSrc - c.in_sec < 0.15 || c.out_sec - splitSrc < 0.15) {
      toast("클립이 너무 짧아 나눌 수 없습니다", true);
      return;
    }
    var splitPt = Number(splitSrc.toFixed(2));
    var origCuts = normalizeCutRanges(c);
    var leftCuts = [];
    var rightCuts = [];
    for (var ci = 0; ci < origCuts.length; ci++) {
      var cr = origCuts[ci];
      if (cr.end <= splitPt) leftCuts.push({ start: cr.start, end: cr.end });
      else if (cr.start >= splitPt) rightCuts.push({ start: cr.start, end: cr.end });
      else {
        if (splitPt - cr.start >= 0.05) leftCuts.push({ start: cr.start, end: splitPt });
        if (cr.end - splitPt >= 0.05) rightCuts.push({ start: splitPt, end: cr.end });
      }
    }
    var leftTest = Object.assign({}, c, { out_sec: splitPt, cut_ranges: leftCuts });
    var rightTest = Object.assign({}, c, { in_sec: splitPt, cut_ranges: rightCuts });
    if (!keptSegments(leftTest).length || !keptSegments(rightTest).length) {
      toast("잘라낸 구간 안에서는 나눌 수 없습니다", true);
      return;
    }
    pushUndo();
    var right = cloneProject(c);
    right.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
    c.out_sec = splitPt;
    c.cut_ranges = leftCuts;
    c.transition = "cut";
    right.in_sec = splitPt;
    right.cut_ranges = rightCuts;
    project.clips.splice(idx + 1, 0, right);
    selected.track = "video";
    selected.uid = right.uid;
    persistDraft();
    render();
    toast("현재 위치에서 클립을 나누었습니다");
  }

  function duplicateSelectedClip() {
    var selOv = getSelectedOverlay();
    if (selOv) {
      pushUndo();
      var ovDup = cloneProject(selOv);
      ovDup.uid = "ov_" + Date.now() + "_" + Math.random().toString(36).slice(2, 6);
      ovDup.x = Math.min(0.95, (Number(ovDup.x) || 0.5) + 0.04);
      ovDup.y = Math.min(0.95, (Number(ovDup.y) || 0.5) + 0.06);
      project.overlays.push(ovDup);
      selectedOverlayUid = ovDup.uid;
      persistDraft();
      render();
      return;
    }
    if (selected.track === "video") {
      var idx = project.clips.findIndex(function (x) { return x.uid === selected.uid; });
      if (idx < 0) return;
      pushUndo();
      var dup = cloneProject(project.clips[idx]);
      dup.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
      project.clips.splice(idx + 1, 0, dup);
      selected.uid = dup.uid;
    } else {
      var aidx = project.audioClips.findIndex(function (x) { return x.uid === selected.uid; });
      if (aidx < 0) return;
      pushUndo();
      var adup = cloneProject(project.audioClips[aidx]);
      adup.uid = "ac_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
      project.audioClips.splice(aidx + 1, 0, adup);
      selected.uid = adup.uid;
    }
    persistDraft();
    render();
  }

  function deleteSelectedOverlay() {
    var ov = getSelectedOverlay();
    if (!ov) return;
    pushUndo();
    project.overlays = project.overlays.filter(function (x) { return x.uid !== ov.uid; });
    selectedOverlayUid = null;
    persistDraft();
    render();
  }

  function deleteSelectedItem() {
    if (getSelectedOverlay()) {
      deleteSelectedOverlay();
      return;
    }
    deleteSelectedClip();
  }

  function deleteSelectedClip() {
    if (selected.track === "video") {
      var idx = project.clips.findIndex(function (x) { return x.uid === selected.uid; });
      if (idx < 0) return;
      pushUndo();
      project.clips.splice(idx, 1);
    } else {
      var aidx = project.audioClips.findIndex(function (x) { return x.uid === selected.uid; });
      if (aidx < 0) return;
      pushUndo();
      project.audioClips.splice(aidx, 1);
    }
    ensureValidSelection();
    persistDraft();
    render();
  }

  function moveClip(track, idx, delta) {
    var arr = track === "video" ? project.clips : project.audioClips;
    var next = idx + delta;
    if (next < 0 || next >= arr.length) return;
    pushUndo();
    var item = arr.splice(idx, 1)[0];
    arr.splice(next, 0, item);
    persistDraft();
    render();
  }

  function closePopover() {
    if (activePopover) {
      activePopover.remove();
      activePopover = null;
    }
  }

  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && activeModal && activeModal.classList.contains('st-anchored')) {
      ev.stopPropagation();
      closeModal();
    }
  }, true);

  function closeModal() {
    if (activeWaveSurfer) {
      try { activeWaveSurfer.destroy(); } catch (_err) {}
      activeWaveSurfer = null;
    }
    if (activeModal) {
      if (activeModal._detachAnchor) activeModal._detachAnchor();
      activeModal.remove();
      activeModal = null;
    }
  }

  function transLabel(t) {
    if (t === "crossfade") return "부드럽게";
    if (t === "fade_black" || t === "fade") return "페이드";
    return "바로 전환";
  }

  function openTransitionPopover(anchorEl, track, clipIdx) {
    closePopover();
    var arr = track === "video" ? project.clips : project.audioClips;
    var clip = arr[clipIdx];
    if (!clip) return;

    var pop = document.createElement("div");
    pop.className = "st-trans-popover";
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", "전환 효과 선택");

    var opts = track === "video"
      ? [
          { id: "cut", title: "바로 전환", sub: "끊김 없이 바로 다음으로" },
          { id: "crossfade", title: "부드럽게 이어짐", sub: "0.6초 동안 겹쳐서 전환" },
          { id: "fade_black", title: "서서히 페이드", sub: "어두워졌다가 다시 나타남" },
        ]
      : [
          { id: "cut", title: "바로 전환", sub: "곧바로 다음 곡으로" },
          { id: "crossfade", title: "부드럽게 이어짐", sub: "1.5초 동안 겹쳐서" },
          { id: "fade", title: "서서히 페이드", sub: "작아졌다가 다시 커져요" },
        ];

    opts.forEach(function (opt) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "st-trans-opt" + ((clip.transition || "cut") === opt.id ? " active" : "");
      var st = document.createElement("strong");
      st.textContent = opt.title;
      var sp = document.createElement("span");
      sp.textContent = opt.sub;
      btn.appendChild(st);
      btn.appendChild(sp);
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        pushUndo();
        clip.transition = opt.id;
        clip.transition_duration = opt.id === "cut" ? 0 : (track === "audio" ? 1.5 : 0.6);
        closePopover();
        persistDraft();
        render();
      });
      pop.appendChild(btn);
    });

    document.body.appendChild(pop);
    var rect = anchorEl.getBoundingClientRect();
    var popRect = pop.getBoundingClientRect();
    var left = Math.max(12, Math.min(window.innerWidth - popRect.width - 12, rect.left + rect.width / 2 - popRect.width / 2));
    var top = Math.max(12, rect.top - popRect.height - 10);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
    activePopover = pop;
  }

  // ===== Library / YouTube Picker (adding media only; trimming happens inline on the Stage) =====

  // Anchor for studio action popovers: explicit trigger, else the last activated control.
  var lastStudioAnchor = null;
  document.addEventListener("pointerdown", function (ev) {
    var t = ev.target;
    var ctl = t && t.closest ? t.closest("button") : null;
    if (ctl) lastStudioAnchor = ctl;
  }, true);

  /**
   * Turn a studio action dialog into a compact anchored popover (no dimming backdrop).
   * Keeps the .st-modal-backdrop / data-st-modal hooks so existing flows and tests still find it.
   */
  function anchorStudioDialog(backdrop, card, anchorEl, opts) {
    var anchor = anchorEl && anchorEl.nodeType === 1 ? anchorEl : null;
    if (!anchor && anchorEl && anchorEl.currentTarget) anchor = anchorEl.currentTarget;
    if (!anchor && lastStudioAnchor && lastStudioAnchor.isConnected) anchor = lastStudioAnchor;
    backdrop.classList.add("st-anchored");
    card.classList.add("st-anchored-card");
    var o = opts || {};
    function place() {
      if (window.VP_UI && window.VP_UI.anchorFloating) window.VP_UI.anchorFloating(card, anchor, o);
    }
    place();
    requestAnimationFrame(place);
    // Picker lists load asynchronously; re-anchor (and flip above) when content size changes.
    var ro = typeof ResizeObserver === 'function' ? new ResizeObserver(function () { place(); }) : null;
    if (ro) ro.observe(card);
    var detach = window.VP_UI && window.VP_UI.keepAnchored
      ? window.VP_UI.keepAnchored(card, function () { return anchor && anchor.isConnected ? anchor : null; }, o)
      : function () {};
    backdrop._detachAnchor = detach;
    // Backdrop no longer covers the workspace, so dismiss on outside pointerdown instead.
    function onOutside(ev) {
      if (!backdrop.isConnected) { document.removeEventListener('pointerdown', onOutside, true); return; }
      if (card.contains(ev.target)) return;
      if (anchor && anchor.nodeType === 1 && anchor.contains(ev.target)) return;
      closeModal();
    }
    setTimeout(function () { document.addEventListener('pointerdown', onOutside, true); }, 0);
    var prevDetach = detach;
    backdrop._detachAnchor = function () {
      prevDetach();
      if (ro) ro.disconnect();
      document.removeEventListener('pointerdown', onOutside, true);
    };
  }

  function buildAudioUrlImportRow(onImported) {
    var wrap = document.createElement("div");
    wrap.className = "st-audio-url-wrap";
    wrap.id = "stAudioUrlImport";
    var label = document.createElement("div");
    label.className = "st-audio-url-label";
    label.textContent = "링크로 음악 추가 (유튜브 → MP3)";
    var row = document.createElement("div");
    row.className = "st-audio-url-row";
    var input = document.createElement("input");
    input.type = "url";
    input.className = "st-text-input";
    input.id = "stAudioUrlInput";
    input.placeholder = "유튜브 링크 붙여넣기";
    input.setAttribute("aria-label", "음악 링크");
    var btn = document.createElement("button");
    btn.type = "button";
    btn.id = "stAudioUrlGoBtn";
    btn.className = "st-pill-btn primary small";
    btn.textContent = "MP3 받기";
    var status = document.createElement("div");
    status.className = "st-yt-status";
    status.id = "stAudioUrlStatus";
    status.hidden = true;

    function start() {
      var url = input.value.trim();
      if (!url || btn.disabled) return;
      var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
      btn.disabled = true;
      input.disabled = true;
      btn.textContent = "받는 중...";
      status.hidden = false;
      status.className = "st-yt-status";
      status.textContent = "링크에서 음악만 안전하게 내려받아 보관함에 저장하는 중...";
      // Reuses the existing Studio YouTube importer (SSRF guards, quotas, encryption).
      window.VP_API.importStudioYoutube(url, "audio").then(function (res) {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        var item = res && res.item;
        if (!item) throw new Error("가져온 항목 정보가 없습니다.");
        onImported(item);
      }).catch(function (err) {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        status.className = "st-yt-status error";
        status.textContent = (err && err.message) || "링크에서 음악을 가져오지 못했습니다.";
      }).finally(function () {
        btn.disabled = false;
        input.disabled = false;
        btn.textContent = "MP3 받기";
      });
    }
    btn.addEventListener("click", start);
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        start();
      }
    });
    row.appendChild(input);
    row.appendChild(btn);
    wrap.appendChild(label);
    wrap.appendChild(row);
    wrap.appendChild(status);
    return wrap;
  }

  // v1.3.1: "미디어 추가" switches to the full Library in picker mode (Option 1).
  // Opens the media picker window over Studio. mode: "video" | "audio" | "image".
  function openStudioPickerWindow(mode, showAll) {
    if (!window.VP_STUDIO_PICKER) {
      openMediaPickerModal({ mode: mode, tab: "library" });
      return;
    }
    stopPlayback();
    window.VP_STUDIO_PICKER.open({
      mode: mode,
      initialKind: showAll === true ? "" : undefined,
      onAdd: function (items) { addPickedFromWindow(items, mode); },
      onUploaded: function () {
        if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
      },
      onLinkImport: function () { openMediaPickerModal({ mode: "audio", tab: "youtube" }); },
    });
  }

  // Routes picked items to the same tracks as the previous pickers did.
  function addPickedFromWindow(items, mode) {
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!valid.length) return;
    if (mode === "image") {
      valid.forEach(function (it) { addImageOverlayItem(it); });
      return;
    }
    if (mode === "audio") {
      valid.forEach(function (it, i) {
        if (i === valid.length - 1) addAudioClipAndEdit(it);
        else {
          pushUndo();
          project.audioClips.push(makeAudioClip(it, { fade_out: 1.5 }));
          persistDraft();
        }
      });
      return;
    }
    appendItems(valid);
    showVideoStage();
  }

  function requestLibraryPicker() {
    openStudioPickerWindow("video");
  }

  // Called by the Library picker when the user confirms a selection.
  function appendPickedItems(items, projectId) {
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!valid.length) return Promise.resolve(false);
    if (!projectId || projectId === activeProjectId) {
      studioSubView = "editor";
      appendItems(valid);
      return Promise.resolve(true);
    }
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    return flushActiveNow().catch(function () { return null; }).then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.openStudioProject(projectId);
    }).then(function (opened) {
      if (!sessionIsCurrent(gen, uid)) return false;
      // v1.3.1 review I4: never fall back to appending into whatever project is open.
      if (!opened) {
        toast("대상 프로젝트를 열지 못해 미디어를 추가하지 않았습니다", true);
        return false;
      }
      adoptProject(opened.state, opened.id);
      studioSubView = "editor";
      appendItems(valid);
      return true;
    }).catch(function () {
      if (sessionIsCurrent(gen, uid)) {
        toast("대상 프로젝트를 열지 못해 미디어를 추가하지 않았습니다", true);
      }
      return false;
    });
  }

  // Send-to-Studio from the Library: open a NEW project (default) or a chosen existing one.
  function receiveItemsFromLibrary(items, opts) {
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!valid.length) return Promise.resolve(false);
    var targetId = opts && opts.projectId ? String(opts.projectId) : null;
    if (currentUserId === null && opts && opts.userId !== undefined && opts.userId !== null) {
      currentUserId = opts.userId;
    }
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    // Studio may not be mounted yet; adopt the signed-in user id from the app shell.
    return flushActiveNow().catch(function () { return null; }).then(function () {
      if (targetId) return window.VP_API.openStudioProject(targetId);
      return window.VP_API.createStudioProject();
    }).then(function (proj) {
      if (!proj) return false;
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return false;
      if (uid !== null && currentUserId !== uid) return false;
      adoptProject(proj.state, proj.id);
      studioSubView = "editor";
      appendItems(valid);
      if (!targetId) {
        var first = valid[0];
        if ((!project.title || project.title === "새 편집 프로젝트") && first && first.title) {
          project.title = String(first.title).slice(0, 100);
          persistDraft();
        }
      }
      toast(targetId ? "선택한 프로젝트에 추가했습니다" : "새 편집 프로젝트로 열었습니다", false, "studio-add");
      return true;
    });
  }

  function openMediaPickerModal(opts, anchorEl) {
    closeModal();
    closePopover();
    var mode = (opts && opts.mode)
      || (opts && opts.filter === "visual" ? "video" : (opts && opts.filter === "image" ? "image" : "audio"));
    var initialTab = (opts && opts.tab) || "library"; // "library" | "youtube"

    var backdrop = document.createElement("div");
    backdrop.className = "st-modal-backdrop";
    backdrop.setAttribute("data-st-modal", "picker");
    backdrop.addEventListener("pointerdown", function (ev) {
      if (ev.target === backdrop) closeModal();
    });

    var card = document.createElement("div");
    card.className = "st-modal-card";
    card.setAttribute("role", "dialog");
    var modalLabel = mode === "audio" ? "오디오 추가" : (mode === "image" ? "이미지 오버레이 추가" : "영상 · 사진 추가");
    card.setAttribute("aria-label", modalLabel);

    var head = document.createElement("div");
    head.className = "st-modal-head";
    var h3 = document.createElement("h3");
    h3.textContent = modalLabel;
    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "st-pill-btn small icon-only";
    closeBtn.textContent = "✕";
    closeBtn.setAttribute("aria-label", "닫기");
    closeBtn.addEventListener("click", closeModal);
    head.appendChild(h3);
    head.appendChild(closeBtn);
    card.appendChild(head);

    var tabs = document.createElement("div");
    tabs.className = "st-modal-tabs";
    var tabLib = document.createElement("button");
    tabLib.type = "button";
    tabLib.className = "st-modal-tab" + (initialTab === "library" ? " active" : "");
    tabLib.textContent = "보관함에서 고르기";
    var tabYt = document.createElement("button");
    tabYt.type = "button";
    tabYt.className = "st-modal-tab" + (initialTab === "youtube" ? " active" : "");
    tabYt.textContent = "유튜브 링크 붙여넣기";
    tabs.appendChild(tabLib);
    if (mode !== "image") tabs.appendChild(tabYt);

    // Item #10: Seamless local file upload -> encrypt to Library -> immediately append to Studio timeline!
    var upInput = document.createElement("input");
    upInput.type = "file";
    upInput.multiple = true;
    upInput.hidden = true;
    upInput.id = "stPickerUploadInput";
    upInput.accept = mode === "audio"
      ? "audio/*,.mp3,.m4a,.wav,.flac,.ogg,.opus"
      : (mode === "image"
        ? "image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp"
        : "video/*,image/jpeg,image/png,image/webp,.mp4,.mkv,.webm,.mov,.m4v,.jpg,.jpeg,.png,.webp");
    var upBtn = document.createElement("button");
    upBtn.type = "button";
    upBtn.id = "stPickerUploadBtn";
    upBtn.className = "st-pill-btn primary small st-picker-upload-btn";
    upBtn.textContent = "⬆ 파일 업로드";
    upBtn.addEventListener("click", function () { upInput.click(); });
    upInput.addEventListener("change", function () {
      var files = Array.prototype.slice.call(upInput.files || []);
      upInput.value = "";
      if (!files.length || !window.VP_API || typeof window.VP_API.uploadMedia !== "function") return;
      upBtn.disabled = true;
      var uploaded = [];
      (async function () {
        try {
          for (var fi = 0; fi < files.length; fi++) {
            upBtn.textContent = "업로드 중 (" + (fi + 1) + "/" + files.length + ")...";
            var upReq = window.VP_API.uploadMedia(files[fi], function (pct) {
              upBtn.textContent = "업로드 " + Math.round(pct) + "%";
            });
            var res = await (upReq && upReq.promise ? upReq.promise : upReq);
            var item = (res && (res.item || res.media || res)) || null;
            if (item && item.id) uploaded.push(item);
          }
          if (uploaded.length) {
            closeModal();
            if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
            if (mode === "image") {
              addImageOverlayItem(uploaded[0]);
            } else if (mode === "audio") {
              uploaded.forEach(function (it) { addAudioClipAndEdit(it); });
            } else {
              appendItems(uploaded);
              showVideoStage();
            }
            toast(uploaded.length + "개 파일을 보관함에 저장하고 타임라인에 추가했습니다", false, "studio-add");
          }
        } catch (err) {
          toast((err && err.message) || "파일 업로드 실패", true);
        } finally {
          upBtn.disabled = false;
          upBtn.textContent = "⬆ 파일 업로드";
        }
      })();
    });
    tabs.appendChild(upInput);
    card.appendChild(tabs);
    // Upload is an action, not a tab: it sits on its own row under the tab strip.
    var uploadRow = document.createElement("div");
    uploadRow.className = "st-picker-upload-row";
    upBtn.className = "st-pill-btn small st-picker-upload-btn";
    uploadRow.appendChild(upBtn);
    card.appendChild(uploadRow);

    // v1.3.1: paste a YouTube link directly in Add Audio -> safe audio-only import -> BGM track.
    if (mode === "audio") {
      card.appendChild(buildAudioUrlImportRow(function (item) {
        closeModal();
        if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
        addAudioClipAndEdit(item);
      }));
    }

    var body = document.createElement("div");
    body.style.display = "flex";
    body.style.flexDirection = "column";
    body.style.gap = "12px";
    card.appendChild(body);

    var activeTab = initialTab;

    // Audio picked here lands on the track right away and opens in the inline Stage editor.
    function addPickedItem(item) {
      closeModal();
      if (mode === "image") {
        addImageOverlayItem(item);
      } else if (mode === "audio") {
        addAudioClipAndEdit(item);
      } else {
        appendItems([item]);
        showVideoStage();
      }
    }

    function renderTabBody() {
      body.textContent = "";
      if (activeTab === "youtube") {
        var row = document.createElement("div");
        row.className = "st-yt-row";
        var urlIn = document.createElement("input");
        urlIn.type = "url";
        urlIn.className = "st-text-input";
        urlIn.id = "stYoutubeUrlInput";
        urlIn.placeholder = "https://youtu.be/... 또는 https://www.youtube.com/watch?v=...";
        urlIn.style.flex = "1";

        var kindSel = mode === "video" ? "video" : "audio";
        var goBtn = document.createElement("button");
        goBtn.type = "button";
        goBtn.className = "st-pill-btn primary";
        goBtn.textContent = "가져오기";

        var statusEl = document.createElement("div");
        statusEl.hidden = true;

        goBtn.addEventListener("click", function () {
          var u = urlIn.value.trim();
          if (!u) return;
          var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
          goBtn.disabled = true;
          goBtn.textContent = "받는 중...";
          statusEl.hidden = false;
          statusEl.className = "st-yt-status";
          statusEl.textContent = "유튜브에서 안전하게 내려받아 보관함에 저장하는 중...";
          window.VP_API.importStudioYoutube(u, kindSel).then(function (res) {
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
            var item = res && res.item;
            if (!item) throw new Error("가져온 항목 정보가 없습니다.");
            if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
            addPickedItem(item);
          }).catch(function (err) {
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
            statusEl.className = "st-yt-status error";
            statusEl.textContent = (err && err.message) || "유튜브 가져오기에 실패했습니다.";
          }).finally(function () {
            goBtn.disabled = false;
            goBtn.textContent = "가져오기";
          });
        });

        row.appendChild(urlIn);
        row.appendChild(goBtn);
        body.appendChild(row);
        body.appendChild(statusEl);
      } else {
        var list = document.createElement("div");
        list.className = "st-lib-picker-list";
        list.textContent = "보관함을 불러오는 중...";
        body.appendChild(list);

        var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
        window.VP_API.listMedia({ limit: 80 }).then(function (data) {
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          var items = (data && data.items) || [];
          var filtered = items.filter(function (it) {
            if (it.deleted_at) return false;
            var m = String(it.mime_type || "");
            var isA = m.indexOf("audio/") === 0 || it.media_kind === "audio";
            return mode === "audio" ? isA : !isA;
          });
          list.textContent = "";
          if (!filtered.length) {
            var em = document.createElement("div");
            em.style.padding = "16px";
            em.style.textAlign = "center";
            em.style.color = "var(--fg-muted)";
            em.textContent = mode === "audio" ? "보관함에 오디오 파일이 없습니다. 유튜브 링크 탭에서 바로 가져올 수 있어요." : "보관함에 영상·사진이 없습니다.";
            list.appendChild(em);
            return;
          }
          filtered.forEach(function (it) {
            var r = document.createElement("div");
            r.className = "st-lib-row";
            var left = document.createElement("div");
            left.className = "st-lib-row-left";
            if (mode !== "audio" && it.thumb_url) {
              var im = document.createElement("img");
              im.className = "st-lib-row-thumb";
              im.src = it.thumb_url;
              im.alt = "";
              left.appendChild(im);
            }
            var ti = document.createElement("span");
            ti.className = "st-lib-row-title";
            ti.textContent = it.title || "미디어";
            left.appendChild(ti);

            var right = document.createElement("span");
            right.className = "st-insp-sub";
            right.textContent = it.duration_sec ? fmtTime(it.duration_sec) : "사진";
            r.appendChild(left);
            r.appendChild(right);
            r.addEventListener("click", function () { addPickedItem(it); });
            list.appendChild(r);
          });
        }).catch(function () {
          list.textContent = "보관함 목록을 불러오지 못했습니다.";
        });
      }
    }

    tabLib.addEventListener("click", function () {
      activeTab = "library";
      tabLib.classList.add("active");
      tabYt.classList.remove("active");
      renderTabBody();
    });
    tabYt.addEventListener("click", function () {
      activeTab = "youtube";
      tabYt.classList.add("active");
      tabLib.classList.remove("active");
      renderTabBody();
    });

    renderTabBody();

    var hint = document.createElement("div");
    hint.className = "st-modal-hint";
    hint.textContent = "바깥 어두운 곳을 누르면 닫혀요";

    backdrop.appendChild(card);
    backdrop.appendChild(hint);
    document.body.appendChild(backdrop);
    activeModal = backdrop;
    hint.textContent = "바깥을 누르거나 Esc를 누르면 닫혀요";
    anchorStudioDialog(backdrop, card, anchorEl, { width: 420, maxHeight: 560, prefer: mode === "audio" ? "above" : "below" });
  }

  // ===== Inline Stage modes: Video Preview <-> Audio Waveform Editor =====
  function destroyWaveSurfer() {
    if (activeWaveSurfer) {
      try { activeWaveSurfer.destroy(); } catch (_err) {}
      activeWaveSurfer = null;
    }
  }

  function showVideoStage() {
    stageMode = "video";
  }

  function snapshotAudioClip(clip) {
    return {
      uid: clip.uid,
      in_sec: Number(clip.in_sec) || 0,
      out_sec: Number(clip.out_sec) || 0,
      fade_in: Number(clip.fade_in) || 0,
      fade_out: Number(clip.fade_out) || 0,
      volume: typeof clip.volume === "number" ? clip.volume : 0.8,
      muted: !!clip.muted,
    };
  }

  function showAudioStage(clip) {
    if (!clip) return;
    audioEditSnapshot = snapshotAudioClip(clip);
    selected.track = "audio";
    selected.uid = clip.uid;
    stageMode = "audio";
    render();
  }

  function addAudioClipAndEdit(item) {
    if (!item || !item.id) return;
    pushUndo();
    var ac = makeAudioClip(item, { fade_out: 1.5 });
    project.audioClips.push(ac);
    persistDraft();
    toast("오디오를 배경음악 트랙에 넣었습니다 · 타임라인 위 파형에서 구간을 바로 다듬을 수 있어요");
    showAudioStage(ac);
  }

  function fmtClock(sec) {
    var s = Math.max(0, Number(sec) || 0);
    var m = Math.floor(s / 60);
    var r = s - m * 60;
    var whole = Math.floor(r);
    var tenth = Math.floor((r - whole) * 10 + 1e-6);
    return m + ":" + (whole < 10 ? "0" : "") + whole + "." + tenth;
  }

  // Apple-style switch used instead of native checkboxes in the inline editor.
  function makeSwitch(label, on, onToggle, id) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "st-switch" + (on ? " on" : "");
    btn.id = id;
    btn.setAttribute("role", "switch");
    btn.setAttribute("aria-checked", on ? "true" : "false");
    var txt = document.createElement("span");
    txt.className = "st-switch-label";
    txt.textContent = label;
    var track = document.createElement("span");
    track.className = "st-switch-track";
    track.setAttribute("aria-hidden", "true");
    var knob = document.createElement("span");
    knob.className = "st-switch-knob";
    track.appendChild(knob);
    btn.appendChild(txt);
    btn.appendChild(track);
    btn.addEventListener("click", function () { onToggle(!on); });
    return btn;
  }

  // Regions live in WaveSurfer's open shadow root; style the grab handles directly.
  function styleRegionHandles(region) {
    var el = region && region.element;
    if (!el) return;
    el.style.borderRadius = "12px";
    el.style.borderTop = "2px solid color-mix(in srgb, var(--theme) 70%, white)";
    el.style.borderBottom = "2px solid color-mix(in srgb, var(--theme) 70%, white)";
    var handles = el.querySelectorAll('[part*="region-handle"]');
    handles.forEach(function (h) {
      var isLeft = String(h.getAttribute("part")).indexOf("left") !== -1;
      h.style.width = "16px";
      h.style.height = "56px";
      h.style.top = "50%";
      h.style.marginTop = "-28px";
      h.style.borderRadius = "999px";
      h.style.background = "var(--theme)";
      h.style.border = "2px solid #ffffff";
      h.style.borderLeft = "2px solid #ffffff";
      h.style.borderRight = "2px solid #ffffff";
      h.style.boxShadow = "0 2px 8px rgba(15, 23, 42, 0.28)";
      h.style.boxSizing = "border-box";
      h.style.left = isLeft ? "2px" : "";
      h.style.right = isLeft ? "" : "2px";
      h.style.backgroundImage = "linear-gradient(#ffffff, #ffffff)";
      h.style.backgroundSize = "2px 18px";
      h.style.backgroundRepeat = "no-repeat";
      h.style.backgroundPosition = "center";
      h.style.cursor = "ew-resize";
    });
  }

  // Refresh timeline tile + inspector readouts while dragging, without rebuilding the Stage.
  function syncAudioTrimReadouts(clip) {
    if (!containerEl || !clip) return;
    var tile = containerEl.querySelector('[data-audio-uid="' + clip.uid + '"] .st-clip-dur');
    if (tile) {
      tile.textContent = fmtTime(clip.in_sec) + "~" + fmtTime(clip.out_sec) + " (" + fmtSec1(audioClipDuration(clip)) + ")";
    }
    var insp = containerEl.querySelector("#stAudioTrimValue");
    if (insp) insp.textContent = fmtClock(clip.in_sec) + " ~ " + fmtClock(clip.out_sec);
  }

  // v1.3.1 (t4181u): the waveform editor is a compact dock placed above the timeline,
  // so the video preview stays visible while audio is edited. Returns the panel element.
  function buildInlineAudioStage(clip) {
    var panel = document.createElement("div");
    panel.className = "st-inline-wave";
    panel.id = "stInlineWaveEditor";
    panel.setAttribute("data-stage-mode", "audio");

    var head = document.createElement("div");
    head.className = "st-inline-wave-head";
    var meta = document.createElement("div");
    meta.className = "st-inline-wave-meta";
    var kicker = document.createElement("div");
    kicker.className = "st-inline-wave-kicker";
    kicker.textContent = "배경음악 파형 편집";
    var title = document.createElement("div");
    title.className = "st-inline-wave-title";
    title.id = "stInlineWaveTitle";
    title.textContent = clip.title || "오디오";
    var sub = document.createElement("div");
    sub.className = "st-inline-wave-sub";
    sub.textContent = "양쪽 손잡이를 끌면 아래 타임라인에 바로 반영돼요 · 전체 " + fmtTime(clip.duration_sec);
    meta.appendChild(kicker);
    meta.appendChild(title);
    meta.appendChild(sub);

    head.appendChild(meta);
    panel.appendChild(head);

    var waveShell = document.createElement("div");
    waveShell.className = "st-inline-wave-shell";
    var wbox = document.createElement("div");
    wbox.className = "st-inline-wave-box";
    wbox.id = "stWaveSurferContainer";
    waveShell.appendChild(wbox);

    var dimL = document.createElement("div");
    dimL.className = "st-wave-dim left";
    var dimR = document.createElement("div");
    dimR.className = "st-wave-dim right";
    waveShell.appendChild(dimL);
    waveShell.appendChild(dimR);

    var badgeStart = document.createElement("span");
    badgeStart.className = "st-wave-badge start";
    badgeStart.id = "stWaveBadgeStart";
    var badgeEnd = document.createElement("span");
    badgeEnd.className = "st-wave-badge end";
    badgeEnd.id = "stWaveBadgeEnd";
    waveShell.appendChild(badgeStart);
    waveShell.appendChild(badgeEnd);
    panel.appendChild(waveShell);

    var ctrls = document.createElement("div");
    ctrls.className = "st-inline-wave-controls";
    var playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "st-play-circle st-inline-play";
    playBtn.id = "stInlineWavePlay";
    setPlayPauseIcon(playBtn, false);
    playBtn.setAttribute("aria-label", "선택한 구간만 듣기");

    var badges = document.createElement("div");
    badges.className = "st-wave-time-badges";
    function makeTimeBadge(label, id) {
      var b = document.createElement("span");
      b.className = "st-wave-time-badge";
      var l = document.createElement("span");
      l.className = "st-wave-time-badge-label";
      l.textContent = label;
      var v = document.createElement("span");
      v.className = "st-wave-time-badge-value";
      v.id = id;
      b.appendChild(l);
      b.appendChild(v);
      return b;
    }
    badges.appendChild(makeTimeBadge("시작", "stWaveStartVal"));
    badges.appendChild(makeTimeBadge("끝", "stWaveEndVal"));
    badges.appendChild(makeTimeBadge("길이", "stWaveDurVal"));

    var switches = document.createElement("div");
    switches.className = "st-inline-wave-switches";
    switches.appendChild(makeSwitch("시작 페이드", (clip.fade_in || 0) > 0, function (on) {
      pushUndo();
      clip.fade_in = on ? 1.5 : 0;
      persistDraft();
      render();
    }, "stWaveFadeInToggle"));
    switches.appendChild(makeSwitch("끝부분 부드럽게 페이드", (clip.fade_out || 0) > 0, function (on) {
      pushUndo();
      clip.fade_out = on ? 1.5 : 0;
      persistDraft();
      render();
    }, "stWaveFadeOutToggle"));

    // If the waveform is shown for a different clip than the one opened, re-snapshot it.
    if (!audioEditSnapshot || audioEditSnapshot.uid !== clip.uid) {
      audioEditSnapshot = snapshotAudioClip(clip);
    }

    var actions = document.createElement("div");
    actions.className = "st-inline-wave-actions";

    var matchBtn = document.createElement("button");
    matchBtn.type = "button";
    matchBtn.className = "st-wave-action-btn";
    matchBtn.id = "stWaveMatchVideoBtn";
    matchBtn.textContent = "현재 영상 길이에 맞추기";
    matchBtn.title = "배경음악 길이를 현재 편집 영상 전체 길이에 맞춥니다";
    matchBtn.addEventListener("click", function () {
      matchAudioClipToVideoLength(clip);
      render();
    });

    var cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "st-wave-action-btn icon";
    cancelBtn.id = "stWaveCancelBtn";
    cancelBtn.textContent = "✕";
    cancelBtn.title = "취소 · 파형을 열었을 때로 되돌리기";
    cancelBtn.setAttribute("aria-label", "취소");
    cancelBtn.addEventListener("click", function () { cancelAudioWaveEdit(clip); });

    var confirmBtn = document.createElement("button");
    confirmBtn.type = "button";
    confirmBtn.className = "st-wave-action-btn icon primary";
    confirmBtn.id = "stWaveConfirmBtn";
    confirmBtn.textContent = "✓";
    confirmBtn.title = "적용";
    confirmBtn.setAttribute("aria-label", "적용");
    confirmBtn.addEventListener("click", function () {
      audioEditSnapshot = null;
      persistDraft();
      showVideoStage();
      render();
      toast("배경음악 편집을 적용했습니다");
    });

    actions.appendChild(matchBtn);
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);

    ctrls.appendChild(playBtn);
    ctrls.appendChild(badges);
    ctrls.appendChild(switches);
    ctrls.appendChild(actions);
    panel.appendChild(ctrls);
    var totalDur = Math.max(0.2, Number(clip.duration_sec) || 1);
    var gestureUndoPushed = false;

    function paintTrim() {
      var start = Math.max(0, Number(clip.in_sec) || 0);
      var end = Math.max(start + 0.2, Number(clip.out_sec) || totalDur);
      var dur = Math.max(0.2, totalDur);
      var lp = Math.max(0, Math.min(100, (start / dur) * 100));
      var rp = Math.max(0, Math.min(100, (end / dur) * 100));
      dimL.style.width = lp + "%";
      dimR.style.width = Math.max(0, 100 - rp) + "%";
      badgeStart.textContent = fmtClock(start);
      badgeEnd.textContent = fmtClock(end);
      badgeStart.style.left = "calc(" + lp + "% + 46px)";
      badgeEnd.style.left = "calc(" + rp + "% - 46px)";
      var sv = panel.querySelector("#stWaveStartVal");
      var ev = panel.querySelector("#stWaveEndVal");
      var dv = panel.querySelector("#stWaveDurVal");
      if (sv) sv.textContent = fmtClock(start);
      if (ev) ev.textContent = fmtClock(end);
      if (dv) dv.textContent = fmtSec1(end - start);
      syncAudioTrimReadouts(clip);
    }
    paintTrim();

    if (!window.WaveSurfer) {
      sub.textContent = "파형을 불러오지 못했습니다. 오른쪽 설정에서 구간을 조절할 수 있어요.";
      return panel;
    }
    try {
      var regionsPlugin = window.WaveSurfer.Regions ? window.WaveSurfer.Regions.create() : null;
      var wsInst = window.WaveSurfer.create({
        container: wbox,
        waveColor: "#94a3b8",
        progressColor: "#3b82f6",
        cursorColor: "#2563eb",
        barWidth: 3,
        barGap: 2,
        barRadius: 3,
        height: 58,
        normalize: true,
        url: clip.stream_url || ("/api/media/" + encodeURIComponent(clip.media_id) + "/stream"),
        plugins: regionsPlugin ? [regionsPlugin] : [],
      });
      activeWaveSurfer = wsInst;
      var activeRegion = null;

      wsInst.on("ready", function (dur) {
        if (activeWaveSurfer !== wsInst) return;
        if (dur > 0) {
          totalDur = dur;
          if (!clip.duration_sec || Math.abs(clip.duration_sec - dur) > 0.5) clip.duration_sec = dur;
          if (clip.out_sec > dur) clip.out_sec = dur;
          if (clip.out_sec <= clip.in_sec) clip.out_sec = dur;
        }
        if (regionsPlugin) {
          activeRegion = regionsPlugin.addRegion({
            start: Math.max(0, clip.in_sec || 0),
            end: Math.max((clip.in_sec || 0) + 0.2, clip.out_sec || totalDur),
            color: "rgba(59, 130, 246, 0.16)",
            drag: true,
            resize: true,
            minLength: 0.2,
          });
          styleRegionHandles(activeRegion);
          regionsPlugin.on("region-updated", function (reg) {
            if (!gestureUndoPushed) {
              pushUndo();
              gestureUndoPushed = true;
            }
            var start = Math.max(0, reg.start);
            var end = Math.min(totalDur, Math.max(start + 0.2, reg.end));
            clip.in_sec = Number(start.toFixed(2));
            clip.out_sec = Number(end.toFixed(2));
            paintTrim();
          });
        }
        paintTrim();
      });
      wsInst.on("play", function () { setPlayPauseIcon(playBtn, true); });
      wsInst.on("pause", function () { setPlayPauseIcon(playBtn, false); });
      wsInst.on("timeupdate", function (t) {
        if (t >= (clip.out_sec || totalDur) && wsInst.isPlaying()) wsInst.pause();
      });
      playBtn.addEventListener("click", function () {
        if (wsInst.isPlaying()) {
          wsInst.pause();
        } else if (activeRegion && typeof activeRegion.play === "function") {
          activeRegion.play();
        } else {
          wsInst.setTime(clip.in_sec || 0);
          wsInst.play();
        }
      });
      // One undo step per drag gesture; save the draft when the gesture ends.
      // Listen on window: a handle drag can be released outside the waveform shell.
      var endGesture = function () {
        if (gestureUndoPushed) {
          gestureUndoPushed = false;
          persistDraft();
        }
      };
      window.addEventListener("pointerup", endGesture);
      wsInst.on("destroy", function () {
        endGesture();
        window.removeEventListener("pointerup", endGesture);
      });
    } catch (_err) {
      sub.textContent = "파형 미리보기를 준비하지 못했습니다. 오른쪽 설정에서 구간을 조절할 수 있어요.";
    }
    return panel;
  }

  // Set the clip's kept length to the video timeline length, clamped to the audio source.
  function matchAudioClipToVideoLength(clip) {
    if (!clip) return;
    var videoLen = totalTimelineDuration();
    var srcDur = Math.max(0.2, Number(clip.duration_sec) || 0.2);
    if (!(videoLen > 0)) {
      toast("맞출 영상이 없습니다. 먼저 영상이나 사진을 추가해 주세요.", true);
      return;
    }
    pushUndo();
    var start = Math.max(0, Math.min(Number(clip.in_sec) || 0, srcDur - 0.2));
    var target = Math.min(videoLen, srcDur);
    var end = start + target;
    if (end > srcDur) {
      // Not enough audio after the start point: extend backwards from the end of the source.
      end = srcDur;
      start = Math.max(0, srcDur - target);
    }
    clip.in_sec = Number(start.toFixed(2));
    clip.out_sec = Number(end.toFixed(2));
    persistDraft();
    if (videoLen > srcDur + 0.05) {
      toast("오디오가 영상보다 짧아 오디오 전체 길이(" + fmtSec1(srcDur) + ")로 맞췄습니다");
    } else {
      toast("배경음악 길이를 영상 길이(" + fmtSec1(videoLen) + ")에 맞췄습니다");
    }
  }

  function cancelAudioWaveEdit(clip) {
    var snap = audioEditSnapshot;
    if (clip && snap && snap.uid === clip.uid) {
      var changed = clip.in_sec !== snap.in_sec || clip.out_sec !== snap.out_sec
        || (Number(clip.fade_in) || 0) !== snap.fade_in || (Number(clip.fade_out) || 0) !== snap.fade_out
        || clip.volume !== snap.volume || !!clip.muted !== snap.muted;
      if (changed) {
        pushUndo();
        clip.in_sec = snap.in_sec;
        clip.out_sec = snap.out_sec;
        clip.fade_in = snap.fade_in;
        clip.fade_out = snap.fade_out;
        clip.volume = snap.volume;
        clip.muted = snap.muted;
        persistDraft();
      }
    }
    audioEditSnapshot = null;
    showVideoStage();
    render();
  }

  function buildStageModeSwitch() {
    var seg = document.createElement("div");
    seg.className = "st-stage-seg on-video";
    var vidTab = document.createElement("button");
    vidTab.type = "button";
    vidTab.className = "st-stage-seg-btn active";
    vidTab.id = "stStageVideoTab";
    vidTab.textContent = "영상 미리보기";
    seg.appendChild(vidTab);
    var audTab = document.createElement("button");
    audTab.type = "button";
    audTab.className = "st-stage-seg-btn" + (stageMode === "audio" ? " active" : "");
    audTab.id = "stStageAudioTab";
    audTab.textContent = "오디오 파형";
    audTab.setAttribute("aria-pressed", stageMode === "audio" ? "true" : "false");
    audTab.addEventListener("click", function (ev) {
      ev.stopPropagation(); // the tab sits on the stage, whose click toggles video playback
      var target = getSelectedAudioClip() || project.audioClips[0] || null;
      if (target) showAudioStage(target);
    });
    seg.appendChild(audTab);
    return seg;
  }

  // ===== Inline collapsible YouTube import bar (inside the timeline card) =====
  function buildYoutubeInlineBar() {
    var bar = document.createElement("div");
    bar.className = "st-yt-inline";
    bar.id = "stYoutubeInlineBar";

    var kindSeg = document.createElement("div");
    kindSeg.className = "st-stage-seg";
    [["audio", "오디오"], ["video", "영상"]].forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "st-stage-seg-btn" + (ytState.kind === pair[0] ? " active" : "");
      b.setAttribute("data-yt-kind", pair[0]);
      b.textContent = pair[1];
      b.addEventListener("click", function () {
        ytState.kind = pair[0];
        render();
        focusYoutubeInput();
      });
      kindSeg.appendChild(b);
    });

    var urlIn = document.createElement("input");
    urlIn.type = "url";
    urlIn.className = "st-text-input st-yt-inline-input";
    urlIn.id = "stYoutubeInlineInput";
    urlIn.placeholder = "유튜브 링크 붙여넣기 (https://youtu.be/...)";
    urlIn.value = ytState.url;
    urlIn.setAttribute("aria-label", "유튜브 링크");
    urlIn.addEventListener("input", function () { ytState.url = urlIn.value; });
    urlIn.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        goBtn.click();
      }
      if (ev.key === "Escape") {
        ev.stopPropagation();
        ytState.open = false;
        render();
      }
    });

    var goBtn = document.createElement("button");
    goBtn.type = "button";
    goBtn.className = "st-pill-btn primary small";
    goBtn.id = "stYoutubeInlineGo";
    goBtn.textContent = ytState.busy ? "받는 중..." : "가져오기";
    goBtn.disabled = ytState.busy;
    goBtn.addEventListener("click", function () { importYoutubeInline(); });

    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "st-pill-btn small icon-only";
    closeBtn.setAttribute("aria-label", "유튜브 가져오기 닫기");
    closeBtn.textContent = "✕";
    closeBtn.addEventListener("click", function () {
      ytState.open = false;
      render();
    });

    bar.appendChild(kindSeg);
    bar.appendChild(urlIn);
    bar.appendChild(goBtn);
    bar.appendChild(closeBtn);

    if (ytState.status) {
      var st = document.createElement("div");
      st.className = "st-yt-status" + (ytState.error ? " error" : "");
      st.id = "stYoutubeInlineStatus";
      st.textContent = ytState.status;
      bar.appendChild(st);
    }
    return bar;
  }

  function focusYoutubeInput() {
    var el = containerEl && containerEl.querySelector("#stYoutubeInlineInput");
    if (el) el.focus();
  }

  function importYoutubeInline() {
    var url = String(ytState.url || "").trim();
    if (!url || ytState.busy) return;
    var kind = ytState.kind === "video" ? "video" : "audio";
    var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    ytState.busy = true;
    ytState.error = false;
    ytState.status = "유튜브에서 안전하게 내려받아 보관함에 저장하는 중...";
    render();
    window.VP_API.importStudioYoutube(url, kind).then(function (res) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      var item = res && res.item;
      if (!item) throw new Error("가져온 항목 정보가 없습니다.");
      if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
      ytState.busy = false;
      ytState.url = "";
      ytState.status = "";
      ytState.open = false;
      if (kind === "audio") {
        addAudioClipAndEdit(item);
      } else {
        appendItems([item]);
        showVideoStage();
        render();
      }
    }).catch(function (err) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      ytState.busy = false;
      ytState.error = true;
      ytState.status = (err && err.message) || "유튜브 가져오기에 실패했습니다.";
      render();
    });
  }

  // ===== Export Modal =====

  // ===== v1.2.1 Overlay Layers (Text + Image, freely movable & resizable on preview) =====
  function addTextOverlay(initialText) {
    pushUndo();
    var totalDur = Math.max(3.0, totalTimelineDuration());
    var st = Math.max(0, Math.min(playheadSec, Math.max(0, totalDur - 0.5)));
    var en = Math.min(totalDur, st + 3.0);
    if (en <= st + 0.1) en = st + 3.0;
    var ov = {
      uid: "ov_" + Date.now() + "_" + Math.random().toString(36).slice(2, 6),
      kind: "text",
      text: (initialText || "텍스트 오버레이").trim(),
      start_sec: Number(st.toFixed(2)),
      end_sec: Number(en.toFixed(2)),
      x: 0.5,
      y: 0.25,
      scale: 1.0,
      color: "#ffffff",
      opacity: 1,
    };
    project.overlays.push(ov);
    selectedOverlayUid = ov.uid;
    persistDraft();
    render();
    return ov;
  }

  function addImageOverlayItem(item) {
    if (!item || !item.id) return;
    pushUndo();
    var totalDur = Math.max(3.0, totalTimelineDuration());
    var st = Math.max(0, Math.min(playheadSec, Math.max(0, totalDur - 0.5)));
    var en = Math.min(totalDur, st + 3.0);
    if (en <= st + 0.1) en = st + 3.0;
    var ov = {
      uid: "ov_" + Date.now() + "_" + Math.random().toString(36).slice(2, 6),
      kind: "image",
      media_id: item.id,
      title: item.title || "이미지",
      thumb_url: item.thumb_url || ((window.VP_API && window.VP_API.fallbackThumbUrl)
          ? window.VP_API.fallbackThumbUrl("media", item.id)
          : ("/api/media/" + encodeURIComponent(item.id) + "/thumb")),
      stream_url: item.stream_url || ("/api/media/" + encodeURIComponent(item.id) + "/stream"),
      start_sec: Number(st.toFixed(2)),
      end_sec: Number(en.toFixed(2)),
      x: 0.78,
      y: 0.22,
      scale: 1.0,
      opacity: 1,
    };
    project.overlays.push(ov);
    selectedOverlayUid = ov.uid;
    persistDraft();
    render();
    return ov;
  }

  function ensurePlayheadOnClip(clip) {
    if (!clip || !project || !Array.isArray(project.clips)) return;
    var cur = 0;
    for (var i = 0; i < project.clips.length; i++) {
      var c = project.clips[i];
      var d = clipDuration(c);
      if (c === clip) {
        if (playheadSec < cur || playheadSec >= cur + d) {
          playheadSec = cur + Math.min(0.05, d * 0.1);
        }
        return;
      }
      cur += d;
    }
  }
  function applyClipTransformLive(clip, frameEl) {
    if (!frameEl || !clip) return;
    var mediaEls = frameEl.querySelectorAll("video, img.st-preview-photo");
    if (!mediaEls.length) return;
    var isCover = (project.fillMode === "cover");
    var fx = Number.isFinite(Number(clip.fill_x)) ? Math.max(0, Math.min(1, Number(clip.fill_x))) : 0.5;
    var fy = Number.isFinite(Number(clip.fill_y)) ? Math.max(0, Math.min(1, Number(clip.fill_y))) : 0.5;
    frameEl.classList.toggle("fill-cover", isCover);
    var parts = [];
    var rot = ((Number(clip.rotate) || 0) % 360 + 360) % 360;
    if (rot) parts.push("rotate(" + rot + "deg)");
    var sx = clip.flip_h ? -1 : 1;
    var sy = clip.flip_v ? -1 : 1;
    if (clip.is_photo && clip.gentle_zoom) {
      sx *= 1.06;
      sy *= 1.06;
    }
    if (sx !== 1 || sy !== 1) parts.push("scale(" + sx + "," + sy + ")");
    var tfStr = parts.join(" ");
    var clipPathStr = "";
    if (clip.crop && typeof clip.crop === "object") {
      var top = (Number(clip.crop.y) || 0) * 100;
      var left = (Number(clip.crop.x) || 0) * 100;
      var right = Math.max(0, 100 - left - (Number(clip.crop.w) || 1) * 100);
      var bottom = Math.max(0, 100 - top - (Number(clip.crop.h) || 1) * 100);
      clipPathStr = "inset(" + top.toFixed(2) + "% " + right.toFixed(2) + "% " + bottom.toFixed(2) + "% " + left.toFixed(2) + "%)";
    }
    mediaEls.forEach(function (mediaEl) {
      var fit = isCover ? "cover" : "contain";
      var position = isCover ? (Math.round(fx * 100) + "% " + Math.round(fy * 100) + "%") : "50% 50%";
      if (mediaEl.style.objectFit !== fit) mediaEl.style.objectFit = fit;
      if (mediaEl.style.objectPosition !== position) mediaEl.style.objectPosition = position;
      if (mediaEl.style.transform !== tfStr) mediaEl.style.transform = tfStr;
      mediaEl.style.clipPath = clipPathStr;
    });
    // Cover-mode panning is initialized only when that mode is used.
    if (isCover && !frameEl._kpCoverDragBound) {
      frameEl._kpCoverDragBound = true;
      var pan = null;
      frameEl.addEventListener("pointerdown", function (ev) {
        if (project.fillMode !== "cover" || ev.button !== 0) return;
        if (ev.target && ev.target.closest && ev.target.closest(".st-timed-blur-box, .st-ov-img-box, .st-ov-text-box, button")) return;
        var activeClip = getSelectedVideoClip() || project.clips[0];
        if (!activeClip) return;
        ev.preventDefault();
        var fr = frameEl.getBoundingClientRect();
        pan = {
          clip: activeClip,
          startX: ev.clientX,
          startY: ev.clientY,
          fx0: Number.isFinite(Number(activeClip.fill_x)) ? Number(activeClip.fill_x) : 0.5,
          fy0: Number.isFinite(Number(activeClip.fill_y)) ? Number(activeClip.fill_y) : 0.5,
          w: Math.max(100, fr.width),
          h: Math.max(100, fr.height),
        };
        if (frameEl.setPointerCapture) { try { frameEl.setPointerCapture(ev.pointerId); } catch (_e) {} }
      });
      frameEl.addEventListener("pointermove", function (ev) {
        if (!pan) return;
        var dx = (ev.clientX - pan.startX) / pan.w;
        var dy = (ev.clientY - pan.startY) / pan.h;
        pan.clip.fill_x = Number(Math.max(0, Math.min(1, pan.fx0 - dx)).toFixed(4));
        pan.clip.fill_y = Number(Math.max(0, Math.min(1, pan.fy0 - dy)).toFixed(4));
        applyClipTransformLive(pan.clip, frameEl);
      });
      function endPan() {
        if (!pan) return;
        pan = null;
        persistDraft();
      }
      frameEl.addEventListener("pointerup", endPan);
      frameEl.addEventListener("pointercancel", endPan);
    }
  }

  // Preview grid snap lines: safe margins (10%, 90%), thirds (33.3%, 66.7%), center (50%).
  var GRID_SNAP_LINES = [0.1, 1 / 3, 0.5, 2 / 3, 0.9];

  function snapToGrid(value, sizePx) {
    var threshold = Math.max(0.02, sizePx > 0 ? 8 / sizePx : 0.02);
    var best = null;
    GRID_SNAP_LINES.forEach(function (line) {
      var d = Math.abs(value - line);
      if (d <= threshold && (best === null || d < Math.abs(value - best))) best = line;
    });
    if (best === null) return { value: value, guide: null };
    return { value: best, guide: best };
  }

  var STUDIO_EMOJI_STICKERS = [
    { id: "grin", label: "😀" }, { id: "joy", label: "😂" }, { id: "heart", label: "❤️" },
    { id: "fire", label: "🔥" }, { id: "star", label: "⭐" }, { id: "thumbsup", label: "👍" },
    { id: "tada", label: "🎉" }, { id: "clap", label: "👏" }, { id: "bulb", label: "💡" },
    { id: "check", label: "✅" }, { id: "music", label: "🎵" }, { id: "rocket", label: "🚀" },
  ];

  async function extractCurrentFrameToLibrary(insertFreezeSec) {
    var sel = getSelectedVideoClip() || project.clips[0];
    if (!sel || sel.is_photo) {
      toast("영상 클립을 선택한 상태에서 실행하세요", true);
      return null;
    }
    var acc = 0;
    for (var i = 0; i < project.clips.length; i++) {
      if (project.clips[i] === sel) break;
      acc += clipDuration(project.clips[i]);
    }
    var localSec = Math.max(0, playheadSec - acc);
    var srcSec = Math.max(0, Number(sel.in_sec || 0) + localSec * Number(sel.speed || 1));
    var api = window.VP_API || window.VaultPlayAPI;
    var csrf = (api && api.getCsrfToken) ? api.getCsrfToken() : "";
    try {
      var resp = await fetch("/api/v1/media/" + encodeURIComponent(sel.media_id) + "/frames/extract", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
        body: JSON.stringify({ at_sec: Number(srcSec.toFixed(2)) }),
      });
      var data = await resp.json().catch(function () { return {}; });
      if (!resp.ok || !data.media_item) {
        toast((data && data.detail) || "장면 추출에 실패했습니다", true);
        return null;
      }
      var item = data.media_item;
      if (insertFreezeSec && insertFreezeSec > 0) {
        pushUndo();
        var freezeClip = makeVideoClip(item);
        freezeClip.is_photo = true;
        freezeClip.photo_duration = Number(insertFreezeSec);
        freezeClip.duration_sec = Number(insertFreezeSec);
        freezeClip.out_sec = Number(insertFreezeSec);
        freezeClip.title = (sel.title || "영상") + " (정지 " + insertFreezeSec + "초)";
        var clipIdx = project.clips.indexOf(sel);
        var dur = clipDuration(sel);
        if (localSec > 0.25 && localSec < dur - 0.25) {
          var splitAt = Number((Number(sel.in_sec || 0) + localSec * Number(sel.speed || 1)).toFixed(3));
          var secondHalf = JSON.parse(JSON.stringify(sel));
          secondHalf.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
          secondHalf.in_sec = splitAt;
          sel.out_sec = splitAt;
          project.clips.splice(clipIdx + 1, 0, freezeClip, secondHalf);
        } else {
          project.clips.splice(clipIdx + 1, 0, freezeClip);
        }
        selected = { track: "video", uid: freezeClip.uid };
        persistDraft();
        render();
        toast("정지 화면(" + insertFreezeSec + "초)을 삽입했습니다");
      } else {
        toast("현재 장면을 보관함에 사진으로 저장했습니다");
      }
      return item;
    } catch (_e) {
      toast("장면 추출 중 오류가 발생했습니다", true);
      return null;
    }
  }

  async function insertEmojiStickerOverlay(stickerId) {
    try {
      var resp = await fetch("/static/stickers/emoji/" + encodeURIComponent(stickerId) + ".png", { credentials: "same-origin" });
      if (!resp.ok) throw new Error("스티커를 불러오지 못했습니다");
      var blob = await resp.blob();
      var file = new File([blob], "emoji_" + stickerId + ".png", { type: "image/png" });
      await uploadPngOverlayFile(file);
    } catch (e) {
      toast((e && e.message) || "이모지 스티커 추가 실패", true);
    }
  }

  function safeOverlayColor(color) {
    return /^#[0-9a-fA-F]{6}$/.test(String(color || "")) ? String(color) : "#ffffff";
  }

  function overlayOpacity(ov) {
    var op = Number(ov && ov.opacity);
    if (!isFinite(op)) return 1;
    return Math.max(0.05, Math.min(1, op));
  }


  // ===== v1.2.1.3 timeline snapping for overlay blocks =====
  function timelineSnapTargets() {
    var targets = [playheadSec, 0];
    computeTimelineLayout().items.forEach(function (it) {
      targets.push(it.start);
      targets.push(it.end);
    });
    return targets;
  }

  // Snap a time to the nearest clip boundary / playhead within ~9px. Alt disables snapping.
  function snapTimelineTime(t, altKey) {
    if (altKey) return { t: t, guide: null };
    var threshold = 9 / Math.max(1, pxPerSec);
    var best = null;
    timelineSnapTargets().forEach(function (target) {
      var d = Math.abs(t - target);
      if (d <= threshold && (best === null || d < Math.abs(t - best))) best = target;
    });
    if (best === null) return { t: t, guide: null };
    return { t: best, guide: best };
  }

  function showTimelineSnapGuide(canvas, guide) {
    var line = canvas.querySelector(".st-timeline-snap-guide");
    if (!line) {
      line = document.createElement("div");
      line.className = "st-timeline-snap-guide";
      canvas.appendChild(line);
    }
    if (guide === null || guide === undefined) {
      line.hidden = true;
      return;
    }
    line.hidden = false;
    line.style.left = (guide * pxPerSec).toFixed(1) + "px";
  }

  function bindOverlayBlockDrag(ob, ov, stS, enS, canvas) {
    ob.addEventListener("pointerdown", function (ev) {
      if (ev.target && ev.target.classList && ev.target.classList.contains("st-ov-trim")) return;
      if (ev.button !== 0) return;
      ev.stopPropagation();
      ev.preventDefault();
      var startX = ev.clientX;
      var dur = enS - stS;
      var moved = false;
      pushUndo();
      function onMove(me) {
        var dx = me.clientX - startX;
        if (Math.abs(dx) > 2) moved = true;
        if (!moved) return;
        var rawStart = Math.max(0, stS + dx / pxPerSec);
        var snapStart = snapTimelineTime(rawStart, me.altKey);
        var snapEnd = snapTimelineTime(rawStart + dur, me.altKey);
        var guide = null;
        var newStart = rawStart;
        var dStart = snapStart.guide === null ? Infinity : Math.abs(snapStart.t - rawStart);
        var dEnd = snapEnd.guide === null ? Infinity : Math.abs(snapEnd.t - (rawStart + dur));
        if (dStart <= dEnd && snapStart.guide !== null) {
          newStart = snapStart.t;
          guide = snapStart.guide;
        } else if (snapEnd.guide !== null) {
          newStart = Math.max(0, snapEnd.t - dur);
          guide = snapEnd.guide;
        }
        ov.start_sec = Number(newStart.toFixed(2));
        ov.end_sec = Number((newStart + dur).toFixed(2));
        ob.style.left = (newStart * pxPerSec).toFixed(1) + "px";
        showTimelineSnapGuide(canvas, guide);
      }
      function onUp() {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        showTimelineSnapGuide(canvas, null);
        // F048: clicking again on overlapping overlay blocks cycles to the next one underneath.
        var pickUid = ov.uid;
        if (!moved && selectedOverlayUid === ov.uid) {
          var ovSpan = function (o) {
            var s0 = Math.max(0, Number(o.start_sec) || 0);
            return [s0, Math.max(s0 + 0.5, Number(o.end_sec) || (s0 + 3))];
          };
          var me = ovSpan(ov);
          var stack = (project.overlays || []).filter(function (o) {
            var sp = ovSpan(o);
            return sp[0] < me[1] - 0.01 && me[0] < sp[1] - 0.01;
          });
          var at = stack.indexOf(ov);
          if (stack.length > 1 && at >= 0) pickUid = stack[(at + 1) % stack.length].uid;
        }
        selectedOverlayUid = pickUid;
        persistDraft();
        render();
        seekTimeline(playheadSec, { play: false });
        if (!moved) {
          undoStack.pop(); // click without movement is not an edit
          var anchor = document.getElementById("stOverlayPopBtn");
          if (anchor) openOverlayInspectorPopover(anchor, pickUid, false);
        }
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });
    ob.addEventListener("click", function (ev) { ev.stopPropagation(); });
  }

  // Timeline audio trim: left edge moves the source start (in_sec), right edge moves the end (out_sec).
  // Audio clips are laid out back-to-back, so the clip's left edge on the timeline stays put.
  function bindAudioClipTrim(handle, ab, clip, clipStartSec, edge) {
    handle.addEventListener("pointerdown", function (ev) {
      if (ev.button !== 0) return;
      ev.stopPropagation();
      ev.preventDefault();
      var startX = ev.clientX;
      var origIn = Math.max(0, Number(clip.in_sec) || 0);
      var srcDur = Math.max(0.2, Number(clip.duration_sec) || (Number(clip.out_sec) || 1));
      var origOut = Math.min(srcDur, Math.max(origIn + 0.1, Number(clip.out_sec) || srcDur));
      selected.track = "audio";
      selected.uid = clip.uid;
      var pushed = false;
      function onMove(me) {
        var dt = (me.clientX - startX) / pxPerSec;
        if (!pushed && Math.abs(me.clientX - startX) < 2) return;
        if (!pushed) {
          pushUndo();
          pushed = true;
        }
        if (edge === "left") {
          var ni = Math.max(0, Math.min(origOut - 0.2, origIn + dt));
          clip.in_sec = Number(ni.toFixed(2));
        } else {
          var no = Math.max(origIn + 0.2, Math.min(srcDur, origOut + dt));
          clip.out_sec = Number(no.toFixed(2));
        }
        var d = audioClipDuration(clip);
        ab.style.width = Math.max(36, d * pxPerSec).toFixed(1) + "px";
        var lbl = ab.querySelector(".st-audio-clip-label");
        if (lbl) lbl.textContent = "♪ " + (clip.title || "오디오") + " (" + d.toFixed(1) + "s)";
        syncAudioTrimReadouts(clip);
      }
      function onUp() {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (pushed) persistDraft();
        render();
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      // A cancelled gesture (touch interrupted, window lost) must not leave listeners behind.
      window.addEventListener("pointercancel", onUp);
    });
    handle.addEventListener("click", function (ev) { ev.stopPropagation(); });
  }

  function bindOverlayBlockTrim(handle, ob, ov, stS, enS, edge, canvas) {
    handle.addEventListener("pointerdown", function (ev) {
      if (ev.button !== 0) return;
      ev.stopPropagation();
      ev.preventDefault();
      var startX = ev.clientX;
      selectedOverlayUid = ov.uid;
      pushUndo();
      function onMove(me) {
        var dt = (me.clientX - startX) / pxPerSec;
        var guide = null;
        if (edge === "left") {
          var ns = Math.max(0, Math.min(enS - 0.2, stS + dt));
          var sn = snapTimelineTime(ns, me.altKey);
          if (sn.guide !== null && sn.t <= enS - 0.2) { ns = sn.t; guide = sn.guide; }
          ov.start_sec = Number(ns.toFixed(2));
          ob.style.left = (ns * pxPerSec).toFixed(1) + "px";
          ob.style.width = Math.max(12, (enS - ns) * pxPerSec).toFixed(1) + "px";
        } else {
          var ne = Math.max(stS + 0.2, enS + dt);
          var se = snapTimelineTime(ne, me.altKey);
          if (se.guide !== null && se.t >= stS + 0.2) { ne = se.t; guide = se.guide; }
          ov.end_sec = Number(ne.toFixed(2));
          ob.style.width = Math.max(12, (ne - stS) * pxPerSec).toFixed(1) + "px";
        }
        showTimelineSnapGuide(canvas, guide);
      }
      function onUp() {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        showTimelineSnapGuide(canvas, null);
        persistDraft();
        render();
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });
  }


  var OVERLAY_COLORS = ["#ffffff", "#fde047", "#fb7185", "#60a5fa", "#4ade80", "#111827"];

  // Editor popover for one overlay: text, position presets, size, color, opacity, timing, delete.
  function openOverlayInspectorPopover(anchorEl, uid, focusText) {
    var ov = (project.overlays || []).find(function (o) { return o.uid === uid; });
    if (!ov || !anchorEl) return;
    selectedOverlayUid = uid;
    openAbovePopover(anchorEl, "overlay-inspector", function (pop) {
      pop.id = "stNlePopover";
      pop.classList.add("st-ov-inspector");
      var hdr = document.createElement("div");
      hdr.className = "st-pop-head";
      var hTitle = document.createElement("span");
      hTitle.textContent = ov.kind === "image" ? "이미지 오버레이" : "텍스트 오버레이";
      var delB = document.createElement("button");
      delB.type = "button";
      delB.id = "stOverlayInspectorDelete";
      delB.className = "st-pop-clear-btn";
      delB.textContent = "삭제";
      delB.addEventListener("click", function () {
        closePopover();
        deleteSelectedOverlay();
      });
      hdr.appendChild(hTitle);
      hdr.appendChild(delB);
      pop.appendChild(hdr);

      function refreshLayer() {
        persistDraft();
        if (nleRefs.stageFrame && nleRefs.stageFrame.isConnected) renderOverlayStageLayer(nleRefs.stageFrame);
      }

      if (ov.kind === "text") {
        var inp = document.createElement("input");
        inp.type = "text";
        inp.id = "stOverlayTextInput";
        inp.className = "st-pop-text";
        inp.maxLength = 160;
        inp.placeholder = "영상 위에 표시할 텍스트 입력...";
        inp.value = ov.text || "";
        inp.addEventListener("focus", function () {
          if (inp.value === "텍스트 오버레이") inp.select();
        });
        inp.addEventListener("input", function () {
          ov.text = inp.value;
          refreshLayer();
          var laneItem = document.querySelector('#stOverlayTrackLane .st-nle-ov-clip[data-overlay-uid="' + ov.uid + '"]');
          if (laneItem && laneItem.firstChild) laneItem.firstChild.nodeValue = "T " + (ov.text || "텍스트");
        });
        pop.appendChild(inp);
        if (focusText) {
          setTimeout(function () {
            if (inp.isConnected) { inp.focus(); inp.select(); }
          }, 0);
        }

        var colorRow = document.createElement("div");
        colorRow.className = "st-pop-opt-row";
        var colorLbl = document.createElement("span");
        colorLbl.className = "st-pop-opt-lbl";
        colorLbl.textContent = "색";
        colorRow.appendChild(colorLbl);
        OVERLAY_COLORS.forEach(function (hex) {
          var cb = document.createElement("button");
          cb.type = "button";
          cb.className = "st-ov-color-chip" + (safeOverlayColor(ov.color).toLowerCase() === hex ? " active" : "");
          cb.style.background = hex;
          cb.title = "글자 색 " + hex;
          cb.setAttribute("aria-label", "글자 색 " + hex);
          cb.setAttribute("data-color", hex);
          cb.addEventListener("click", function () {
            pushUndo();
            ov.color = hex;
            colorRow.querySelectorAll(".st-ov-color-chip").forEach(function (x) { x.classList.remove("active"); });
            cb.classList.add("active");
            refreshLayer();
          });
          colorRow.appendChild(cb);
        });
        pop.appendChild(colorRow);
      }

      if (ov.kind === "image") {
        var imgOptRow = document.createElement("div");
        imgOptRow.className = "st-pop-opt-row";
        var aspBtn = document.createElement("button");
        aspBtn.type = "button";
        aspBtn.className = "st-pop-chip" + (ov.keep_aspect !== false ? " active" : "");
        aspBtn.textContent = ov.keep_aspect !== false ? "비율 고정 켜짐" : "비율 자유";
        aspBtn.addEventListener("click", function () {
          ov.keep_aspect = ov.keep_aspect === false;
          aspBtn.classList.toggle("active", ov.keep_aspect !== false);
          aspBtn.textContent = ov.keep_aspect !== false ? "비율 고정 켜짐" : "비율 자유";
          refreshLayer();
        });
        var zUp = document.createElement("button");
        zUp.type = "button";
        zUp.className = "st-pop-chip";
        zUp.textContent = "▲ 앞으로";
        zUp.addEventListener("click", function () { moveOverlayZOrder(ov.uid, 1); });
        var zDn = document.createElement("button");
        zDn.type = "button";
        zDn.className = "st-pop-chip";
        zDn.textContent = "▼ 뒤로";
        zDn.addEventListener("click", function () { moveOverlayZOrder(ov.uid, -1); });
        var dupOv = document.createElement("button");
        dupOv.type = "button";
        dupOv.className = "st-pop-chip";
        dupOv.textContent = "복제";
        dupOv.addEventListener("click", function () { closePopover(); duplicateOverlayByUid(ov.uid); });
        imgOptRow.appendChild(aspBtn);
        imgOptRow.appendChild(zUp);
        imgOptRow.appendChild(zDn);
        imgOptRow.appendChild(dupOv);
        pop.appendChild(imgOptRow);
      } else {
        pop.appendChild(makeRangeRow("크기", "stOvScaleRange", 0.3, 3.0, 0.05, Number(ov.scale) || 1, function (v) {
          ov.scale = Number(v.toFixed(2));
          refreshLayer();
        }));
      }
      pop.appendChild(makeRangeRow("투명도", "stOvOpacityRange", 0.1, 1, 0.05, overlayOpacity(ov), function (v) {
        ov.opacity = Number(v.toFixed(2));
        refreshLayer();
      }));

      var posRow = document.createElement("div");
      posRow.className = "st-pop-opt-row";
      var posLbl = document.createElement("span");
      posLbl.className = "st-pop-opt-lbl";
      posLbl.textContent = "위치";
      posRow.appendChild(posLbl);
      [["위", 0.15], ["중앙", 0.5], ["아래", 0.85]].forEach(function (pair) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "st-pop-chip";
        b.textContent = pair[0];
        b.addEventListener("click", function () {
          pushUndo();
          ov.x = 0.5;
          ov.y = pair[1];
          refreshLayer();
        });
        posRow.appendChild(b);
      });
      pop.appendChild(posRow);

      var timeRow = document.createElement("div");
      timeRow.className = "st-pop-opt-row";
      [["시작", "start_sec", "stOvStartInput"], ["끝", "end_sec", "stOvEndInput"]].forEach(function (spec) {
        var lbl = document.createElement("span");
        lbl.className = "st-pop-opt-lbl";
        lbl.textContent = spec[0];
        var num = document.createElement("input");
        num.type = "number";
        num.step = "0.1";
        num.min = "0";
        num.id = spec[2];
        num.className = "st-ov-time-input";
        num.value = String(Number(Number(ov[spec[1]] || 0).toFixed(2)));
        num.addEventListener("change", function () {
          var v = Math.max(0, Number(num.value) || 0);
          pushUndo();
          if (spec[1] === "start_sec") {
            ov.start_sec = Number(v.toFixed(2));
            if ((Number(ov.end_sec) || 0) <= ov.start_sec + 0.1) ov.end_sec = Number((ov.start_sec + 0.5).toFixed(2));
          } else {
            ov.end_sec = Number(Math.max(v, (Number(ov.start_sec) || 0) + 0.2).toFixed(2));
          }
          persistDraft();
          render();
        });
        timeRow.appendChild(lbl);
        timeRow.appendChild(num);
      });
      pop.appendChild(timeRow);

      var hint = document.createElement("div");
      hint.className = "st-pop-note";
      hint.textContent = "미리보기에서 드래그하면 이동해요 · 가운데·3분할·여백 선에 자석처럼 붙고, Alt를 누르면 자유롭게 움직여요.";
      pop.appendChild(hint);
    });
  }

  function makeRangeRow(label, id, min, max, step, value, onInput) {
    var row = document.createElement("div");
    row.className = "st-pop-opt-row";
    var lbl = document.createElement("span");
    lbl.className = "st-pop-opt-lbl";
    lbl.textContent = label;
    var range = document.createElement("input");
    range.type = "range";
    range.id = id;
    range.min = String(min);
    range.max = String(max);
    range.step = String(step);
    range.value = String(value);
    range.addEventListener("input", function () { onInput(Number(range.value)); });
    row.appendChild(lbl);
    row.appendChild(range);
    return row;
  }


  // v1.2.1.3: inspector for whatever is selected on any timeline layer.
  function buildLayerInspector() {
    var box = document.createElement("div");
    box.className = "st-layer-inspector";
    box.id = "stLayerInspector";
    var label = document.createElement("span");
    label.className = "st-layer-inspector-label";
    label.id = "stLayerInspectorLabel";
    box.appendChild(label);

    var ov = getSelectedOverlay();
    var editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.id = "stLayerInspectorEdit";
    editBtn.className = "st-nle-tb-btn";
    editBtn.textContent = "편집";
    var delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.id = "stLayerInspectorDelete";
    delBtn.className = "st-nle-tb-btn danger";
    delBtn.textContent = "삭제";

    if (ov) {
      box.setAttribute("data-selected-kind", ov.kind === "image" ? "image" : "text");
      label.textContent = ov.kind === "image" ? ("이미지 오버레이 · " + (ov.title || "이미지")) : "텍스트 오버레이";
      if (ov.kind === "text") {
        var tin = document.createElement("input");
        tin.type = "text";
        tin.id = "stLayerInspectorText";
        tin.className = "st-pop-text st-layer-inspector-text";
        tin.value = ov.text || "";
        tin.maxLength = 160;
        tin.setAttribute("aria-label", "텍스트 내용");
        tin.addEventListener("input", function () {
          ov.text = tin.value;
          persistDraft();
          if (nleRefs.stageFrame && nleRefs.stageFrame.isConnected) renderOverlayStageLayer(nleRefs.stageFrame);
        });
        box.appendChild(tin);
      }
      editBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        openOverlayInspectorPopover(editBtn, ov.uid, ov.kind === "text");
      });
    } else if (selected.track === "audio" && getSelectedAudioClip()) {
      var a = getSelectedAudioClip();
      box.setAttribute("data-selected-kind", "audio");
      label.textContent = "오디오 · " + (a.title || "오디오");
      var vol = document.createElement("input");
      vol.type = "range";
      vol.id = "stLayerInspectorVolume";
      vol.min = "0";
      vol.max = "1";
      vol.step = "0.05";
      vol.value = String(a.volume !== undefined ? a.volume : 0.8);
      vol.setAttribute("aria-label", "오디오 볼륨");
      vol.addEventListener("input", function () {
        a.volume = Number(vol.value);
        persistDraft();
      });
      box.appendChild(vol);
      editBtn.addEventListener("click", function () {
        stageMode = "audio";
        render();
      });
    } else {
      var c = getSelectedVideoClip();
      box.setAttribute("data-selected-kind", c ? "video" : "none");
      label.textContent = c ? ("영상 클립 · " + (c.title || "클립")) : "선택된 항목 없음";
      editBtn.disabled = !c;
      editBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var tb = document.getElementById("stTransformPopBtn");
        if (tb) tb.click();
      });
    }
    delBtn.disabled = !ov && !getSelectedVideoClip() && !getSelectedAudioClip();
    delBtn.addEventListener("click", function () { deleteSelectedItem(); });
    box.appendChild(editBtn);
    box.appendChild(delBtn);
    return box;
  }

  var MAX_IMAGE_OVERLAYS = 20;

  function nextOverlayZIndex() {
    var maxZ = 0;
    (project.overlays || []).forEach(function (o) {
      var z = Number(o && o.z_index);
      if (isFinite(z) && z > maxZ) maxZ = z;
    });
    return maxZ + 1;
  }

  function addUploadedPngOverlay(assetInfo) {
    if (!project.clips.length) {
      toast("먼저 영상이나 사진 클립을 추가해 주세요", true);
      return null;
    }
    if (!Array.isArray(project.overlays)) project.overlays = [];
    if (project.overlays.length >= 30) {
      toast("오버레이는 최대 30개까지 추가할 수 있어요", true);
      return null;
    }
    var imgCount = project.overlays.filter(function (o) { return o && o.kind === "image"; }).length;
    if (imgCount >= MAX_IMAGE_OVERLAYS) {
      toast("이미지 오버레이는 최대 " + MAX_IMAGE_OVERLAYS + "개까지 추가할 수 있어요", true);
      return null;
    }
    pushUndo();
    var total = totalTimelineDuration();
    var st = Math.max(0, Math.min(Math.max(0, total - 0.5), playheadSec));
    var en = Math.min(total || 4, st + Math.min(4, Math.max(1.5, total - st)));
    var natW = Number(assetInfo.width) || 200;
    var natH = Number(assetInfo.height) || 200;
    var aspect = natW / Math.max(1, natH);
    var frameAspect = project.aspectRatio === "9:16" ? (9 / 16) : (project.aspectRatio === "1:1" ? 1 : (project.aspectRatio === "4:3" ? 4 / 3 : 16 / 9));
    var w = 0.28;
    var h = Number(Math.max(0.06, Math.min(0.65, (w * frameAspect) / aspect)).toFixed(4));
    if (h > 0.6) {
      h = 0.6;
      w = Number(Math.max(0.06, Math.min(0.7, (h * aspect) / frameAspect)).toFixed(4));
    }
    var ov = {
      uid: "ov_" + Math.random().toString(36).slice(2, 10),
      kind: "image",
      overlay_asset_id: assetInfo.asset_id,
      media_id: null,
      title: assetInfo.filename || "PNG 오버레이",
      stream_url: assetInfo.url,
      thumb_url: assetInfo.url,
      start_sec: Number(st.toFixed(2)),
      end_sec: Number(Math.max(st + 0.5, en).toFixed(2)),
      x: 0.5,
      y: 0.5,
      w: w,
      h: h,
      natural_aspect: Number(aspect.toFixed(4)),
      keep_aspect: true,
      z_index: nextOverlayZIndex(),
      scale: 1.0,
      opacity: 1.0,
    };
    project.overlays.push(ov);
    selectedOverlayUid = ov.uid;
    persistDraft();
    render();
    return ov;
  }

  function uploadPngOverlayFile(file) {
    if (!file) return Promise.resolve(null);
    var fd = new FormData();
    fd.append("file", file, file.name || "overlay.png");
    var hdrs = {};
    if (window.VP_API && typeof window.VP_API.getCsrfToken === "function") {
      var tok = window.VP_API.getCsrfToken();
      if (tok) hdrs["X-CSRF-Token"] = tok;
    }
    return fetch("/api/v1/studio/overlays/png", {
      method: "POST",
      headers: hdrs,
      body: fd,
      credentials: "same-origin",
    }).then(function (r) {
      if (!r.ok) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          throw new Error(d.detail || "PNG 업로드 실패");
        });
      }
      return r.json();
    }).then(function (info) {
      var ov = addUploadedPngOverlay(info);
      if (ov) toast("투명 PNG 오버레이를 추가했어요");
      return ov;
    }).catch(function (err) {
      toast(err.message || "PNG 업로드에 실패했어요", true);
      return null;
    });
  }

  function moveOverlayZOrder(uid, delta) {
    var ovs = Array.isArray(project.overlays) ? project.overlays : [];
    if (ovs.length < 2) return;
    // Normalize z_index sequentially first
    var sorted = ovs.slice().sort(function (a, b) {
      return (Number(a.z_index) || 0) - (Number(b.z_index) || 0);
    });
    sorted.forEach(function (o, i) { o.z_index = i + 1; });
    var idx = sorted.findIndex(function (o) { return o.uid === uid; });
    if (idx < 0) return;
    var targetIdx = Math.max(0, Math.min(sorted.length - 1, idx + delta));
    if (targetIdx === idx) return;
    pushUndo();
    var tmpZ = sorted[idx].z_index;
    sorted[idx].z_index = sorted[targetIdx].z_index;
    sorted[targetIdx].z_index = tmpZ;
    persistDraft();
    render();
  }

  function duplicateOverlayByUid(uid) {
    var ov = (project.overlays || []).find(function (o) { return o && o.uid === uid; });
    if (!ov) return null;
    if ((project.overlays || []).length >= 30) {
      toast("오버레이는 최대 30개까지 추가할 수 있어요", true);
      return null;
    }
    if (ov.kind === "image") {
      var imgCount = project.overlays.filter(function (o) { return o && o.kind === "image"; }).length;
      if (imgCount >= MAX_IMAGE_OVERLAYS) {
        toast("이미지 오버레이는 최대 " + MAX_IMAGE_OVERLAYS + "개까지 추가할 수 있어요", true);
        return null;
      }
    }
    pushUndo();
    var copy = JSON.parse(JSON.stringify(ov));
    copy.uid = "ov_" + Math.random().toString(36).slice(2, 10);
    copy.x = Number(Math.min(0.9, (Number(ov.x) || 0.5) + 0.04).toFixed(4));
    copy.y = Number(Math.min(0.9, (Number(ov.y) || 0.5) + 0.04).toFixed(4));
    copy.z_index = nextOverlayZIndex();
    project.overlays.push(copy);
    selectedOverlayUid = copy.uid;
    persistDraft();
    render();
    return copy;
  }

  function renderOverlayStageLayer(frameEl) {
    if (!frameEl) return;
    var existing = frameEl.querySelector(".st-overlay-stage-layer");
    if (existing) existing.remove();
    var ovs = Array.isArray(project.overlays) ? project.overlays : [];
    if (!ovs.length) return;

    var layer = document.createElement("div");
    layer.className = "st-overlay-stage-layer";
    layer.id = "stOverlayStageLayer";
    if (window.VP_STUDIO_BOX) {
      window.VP_STUDIO_BOX.syncLayerToContentRect(layer, frameEl);
    }

    // Snap guide lines (shown only while dragging an overlay onto a grid line).
    var guideV = document.createElement("div");
    guideV.className = "st-snap-guide vertical";
    guideV.hidden = true;
    var guideH = document.createElement("div");
    guideH.className = "st-snap-guide horizontal";
    guideH.hidden = true;
    layer.appendChild(guideV);
    layer.appendChild(guideH);

    // Sort by ascending z_index so higher z_index renders on top (matching ffmpeg render order)
    var sorted = ovs.slice().sort(function (a, b) {
      return (Number(a.z_index) || 0) - (Number(b.z_index) || 0);
    });

    sorted.forEach(function (ov, sortIdx) {
      var visible = playheadSec >= (Number(ov.start_sec) || 0) - 0.05 && playheadSec <= (Number(ov.end_sec) || 9999) + 0.05;
      var zStyle = String(10 + (Number(ov.z_index) || sortIdx));

      // Image overlay: uses shared VP_STUDIO_BOX component (same move/resize/nudge engine as Blur Boxes)
      if (ov.kind === "image" && window.VP_STUDIO_BOX) {
        var w = Number(ov.w) || Number(Math.max(0.08, Math.min(0.85, 0.28 * (Number(ov.scale) || 1))).toFixed(4));
        var h = Number(ov.h) || w;
        ov.w = w;
        ov.h = h;
        var box = document.createElement("div");
        box.className = "st-ov-img-box" + (selectedOverlayUid === ov.uid ? " selected" : "");
        box.setAttribute("data-overlay-uid", ov.uid);
        box.setAttribute("data-overlay-kind", "image");
        box.setAttribute("data-testid", "studio-image-overlay-box");
        box.style.zIndex = zStyle;
        box.style.opacity = String(overlayOpacity(ov));
        box.hidden = !visible && selectedOverlayUid !== ov.uid;

        var img = document.createElement("img");
        img.className = "st-ov-img-el";
        img.src = ov.stream_url || ov.thumb_url || (ov.overlay_asset_id ? "/api/v1/studio/overlays/png/" + ov.overlay_asset_id : "");
        img.alt = ov.title || "이미지 오버레이";
        img.draggable = false;
        img.addEventListener("load", function () {
          if (!ov.natural_aspect && img.naturalWidth > 0 && img.naturalHeight > 0) {
            ov.natural_aspect = Number((img.naturalWidth / img.naturalHeight).toFixed(4));
          }
        });
        box.appendChild(img);

        var initRect = window.VP_STUDIO_BOX.clampRect({
          x: (ov.x !== undefined ? Number(ov.x) : 0.5) - w / 2,
          y: (ov.y !== undefined ? Number(ov.y) : 0.5) - h / 2,
          w: w,
          h: h,
        }, 0.04);
        window.VP_STUDIO_BOX.applyBoxCss(box, initRect);

        window.VP_STUDIO_BOX.attachBoxInteraction({
          boxEl: box,
          layerEl: layer,
          frameEl: frameEl,
          testIdPrefix: "studio-img-ov-" + ov.uid,
          keepAspect: function () { return ov.keep_aspect !== false; },
          aspectRatio: function () { return Number(ov.natural_aspect) || 0; },
          minSize: 0.04,
          guideV: guideV,
          guideH: guideH,
          getRect: function () {
            var cw = Number(ov.w) || 0.25;
            var ch = Number(ov.h) || 0.25;
            return {
              x: (ov.x !== undefined ? Number(ov.x) : 0.5) - cw / 2,
              y: (ov.y !== undefined ? Number(ov.y) : 0.5) - ch / 2,
              w: cw,
              h: ch,
            };
          },
          setRect: function (r) {
            ov.w = Number(r.w.toFixed(4));
            ov.h = Number(r.h.toFixed(4));
            ov.x = Number((r.x + r.w / 2).toFixed(4));
            ov.y = Number((r.y + r.h / 2).toFixed(4));
          },
          onSelect: function () {
            if (selectedOverlayUid !== ov.uid) {
              selectedOverlayUid = ov.uid;
              layer.querySelectorAll(".st-ov-img-box, .st-ov-item").forEach(function (el) {
                el.classList.toggle("selected", el === box);
              });
            }
          },
          onCommit: function (r) {
            pushUndo();
            ov.w = Number(r.w.toFixed(4));
            ov.h = Number(r.h.toFixed(4));
            ov.x = Number((r.x + r.w / 2).toFixed(4));
            ov.y = Number((r.y + r.h / 2).toFixed(4));
            persistDraft();
          },
          onTap: function () {
            var anchor = document.getElementById("stOverlayPopBtn");
            if (anchor) openOverlayInspectorPopover(anchor, ov.uid, false);
          },
          onDelete: function () {
            selectedOverlayUid = ov.uid;
            deleteSelectedOverlay();
          },
        });

        layer.appendChild(box);
        return;
      }

      // Text overlay (separate layer type; existing behavior preserved)
      var box = document.createElement("div");
      box.className = "st-ov-item is-text" + (selectedOverlayUid === ov.uid ? " selected" : "");
      box.setAttribute("data-overlay-uid", ov.uid);
      box.setAttribute("data-overlay-kind", "text");
      box.style.left = ((ov.x !== undefined ? ov.x : 0.5) * 100).toFixed(2) + "%";
      box.style.top = ((ov.y !== undefined ? ov.y : 0.5) * 100).toFixed(2) + "%";
      box.style.zIndex = zStyle;
      box.hidden = !visible && selectedOverlayUid !== ov.uid;

      var span = document.createElement("span");
      span.className = "st-ov-text-pill";
      span.style.fontSize = Math.round(18 * Math.max(0.3, Math.min(3.5, Number(ov.scale) || 1))) + "px";
      span.textContent = ov.text || "텍스트";
      span.style.color = safeOverlayColor(ov.color);
      box.appendChild(span);
      box.style.opacity = String(overlayOpacity(ov));

      var rHandle = document.createElement("span");
      rHandle.className = "st-ov-resize-handle";
      rHandle.title = "드래그하여 크기 조절";
      rHandle.setAttribute("aria-label", "크기 조절");
      rHandle.addEventListener("pointerdown", function (ev) {
        ev.stopPropagation();
        ev.preventDefault();
        selectedOverlayUid = ov.uid;
        var startX = ev.clientX;
        var startY = ev.clientY;
        var startScale = Number(ov.scale) || 1.0;
        pushUndo();
        function onRMove(me) {
          var delta = ((me.clientX - startX) + (me.clientY - startY)) / 140;
          ov.scale = Number(Math.max(0.3, Math.min(3.0, startScale + delta)).toFixed(2));
          var sp = box.querySelector(".st-ov-text-pill");
          if (sp) sp.style.fontSize = Math.round(18 * ov.scale) + "px";
        }
        function onRUp() {
          window.removeEventListener("pointermove", onRMove);
          window.removeEventListener("pointerup", onRUp);
          persistDraft();
        }
        window.addEventListener("pointermove", onRMove);
        window.addEventListener("pointerup", onRUp);
      });
      box.appendChild(rHandle);

      box.addEventListener("pointerdown", function (ev) {
        if (ev.target === rHandle) return;
        ev.stopPropagation();
        ev.preventDefault();
        selectedOverlayUid = ov.uid;
        box.classList.add("selected");
        var rect = layer.getBoundingClientRect();
        var startX = ev.clientX;
        var startY = ev.clientY;
        var origX = ov.x !== undefined ? Number(ov.x) : 0.5;
        var origY = ov.y !== undefined ? Number(ov.y) : 0.5;
        pushUndo();
        function onMove(me) {
          if (rect.width <= 0 || rect.height <= 0) return;
          var rawX = Math.max(0.02, Math.min(0.98, origX + (me.clientX - startX) / rect.width));
          var rawY = Math.max(0.02, Math.min(0.98, origY + (me.clientY - startY) / rect.height));
          var sx = me.altKey ? { value: rawX, guide: null } : snapToGrid(rawX, rect.width);
          var sy = me.altKey ? { value: rawY, guide: null } : snapToGrid(rawY, rect.height);
          ov.x = Number(sx.value.toFixed(4));
          ov.y = Number(sy.value.toFixed(4));
          box.style.left = (ov.x * 100).toFixed(2) + "%";
          box.style.top = (ov.y * 100).toFixed(2) + "%";
          guideV.hidden = sx.guide === null;
          if (sx.guide !== null) guideV.style.left = (sx.guide * 100).toFixed(2) + "%";
          guideH.hidden = sy.guide === null;
          if (sy.guide !== null) guideH.style.top = (sy.guide * 100).toFixed(2) + "%";
        }
        function onUp(ue) {
          window.removeEventListener("pointermove", onMove);
          window.removeEventListener("pointerup", onUp);
          guideV.hidden = true;
          guideH.hidden = true;
          persistDraft();
          render();
          var movedPx = ue ? Math.hypot(ue.clientX - startX, ue.clientY - startY) : 0;
          if (movedPx <= 3) {
            var anchor = document.getElementById("stOverlayPopBtn");
            if (anchor) openOverlayInspectorPopover(anchor, ov.uid, false);
          }
        }
        window.addEventListener("pointermove", onMove);
        window.addEventListener("pointerup", onUp);
      });
      box.addEventListener("click", function (ev) { ev.stopPropagation(); });

      layer.appendChild(box);
    });
    frameEl.appendChild(layer);
  }

  function startExport(mode, anchorEl) {
    if (!project.clips.length) {
      toast("영상이나 사진을 1개 이상 추가해 주세요", true);
      return;
    }
    closeModal();
    closePopover();

    var payload = {
      title: (project.title || "편집실 프로젝트").trim() || "편집실 프로젝트",
      clips: project.clips.map(function (c) {
        var tr = c.transition || "cut";
        if (tr === "fade") tr = "crossfade";
        return {
          media_id: c.media_id,
          in_sec: c.is_photo ? 0 : Number((c.in_sec || 0).toFixed(3)),
          out_sec: c.is_photo ? null : Number((c.out_sec || c.duration_sec || 1).toFixed(3)),
          speed: Number((c.speed || 1).toFixed(2)),
          volume: Number((c.volume !== undefined ? c.volume : 1).toFixed(2)),
          muted: !!c.muted,
          photo_duration: Number((c.photo_duration || 3).toFixed(2)),
          gentle_zoom: !!c.gentle_zoom,
          transition: tr,
          transition_duration: tr === "cut" ? 0 : Number((c.transition_duration || 0.6).toFixed(2)),
          subtitle: c.subtitle && c.subtitle.text && c.subtitle.text.trim()
            ? {
                text: c.subtitle.text.trim().slice(0, 120),
                position: c.subtitle.position || "bottom",
                size: c.subtitle.size || "medium",
              }
            : null,
          cut_ranges: c.is_photo ? [] : normalizeCutRanges(c).map(function (r) {
            return { start: Number(r.start.toFixed(3)), end: Number(r.end.toFixed(3)) };
          }),
          rotate: (((Number(c.rotate) || 0) % 360) + 360) % 360,
          flip_h: !!c.flip_h,
          flip_v: !!c.flip_v,
          fill_x: Number((c.fill_x !== undefined ? c.fill_x : 0.5).toFixed(4)),
          fill_y: Number((c.fill_y !== undefined ? c.fill_y : 0.5).toFixed(4)),
          crop: c.crop && typeof c.crop === "object"
            ? {
                x: Number((c.crop.x || 0).toFixed(4)),
                y: Number((c.crop.y || 0).toFixed(4)),
                w: Number((c.crop.w || 1).toFixed(4)),
                h: Number((c.crop.h || 1).toFixed(4)),
              }
            : null,
          color: stHasColor(c.color)
            ? {
                brightness: Number((Number(c.color.brightness) || 0).toFixed(3)),
                contrast: Number((Number(c.color.contrast) || 0).toFixed(3)),
                saturation: Number((c.color.saturation !== undefined ? Number(c.color.saturation) : 1).toFixed(3)),
                temperature: Number((Number(c.color.temperature) || 0).toFixed(3)),
                preset: c.color.preset || "original",
              }
            : null,
          timed_blurs: Array.isArray(c.timed_blurs)
            ? c.timed_blurs.slice(0, 20).map(function (tb) {
                return {
                  start: Number(Math.max(0, Number(tb.start) || 0).toFixed(3)),
                  end: Number(Math.max((Number(tb.start) || 0) + 0.1, Number(tb.end) || 1).toFixed(3)),
                  x: Number(Math.max(0, Math.min(0.98, Number(tb.x) || 0)).toFixed(4)),
                  y: Number(Math.max(0, Math.min(0.98, Number(tb.y) || 0)).toFixed(4)),
                  w: Number(Math.max(0.02, Math.min(1, Number(tb.w) || 0.25)).toFixed(4)),
                  h: Number(Math.max(0.02, Math.min(1, Number(tb.h) || 0.25)).toFixed(4)),
                  strength: Math.max(4, Math.min(40, Math.round(Number(tb.strength) || 16))),
                  mode: tb.mode === "mosaic" ? "mosaic" : "blur",
                };
              })
            : [],
        };
      }),
      overlays: (project.overlays || []).filter(function (o) {
        return o && (o.kind === "image" ? !!(o.media_id || o.overlay_asset_id) : !!(o.text && o.text.trim()));
      }).map(function (o, idx) {
        var isImg = o.kind === "image";
        return {
          kind: isImg ? "image" : "text",
          text: isImg ? "" : String(o.text || "").trim().slice(0, 160),
          media_id: isImg ? (o.media_id || null) : null,
          overlay_asset_id: isImg ? (o.overlay_asset_id || null) : null,
          start_sec: Number(Math.max(0, Number(o.start_sec) || 0).toFixed(2)),
          end_sec: Number(Math.max((Number(o.start_sec) || 0) + 0.1, Number(o.end_sec) || 3).toFixed(2)),
          x: Number(Math.max(0, Math.min(1, o.x !== undefined ? Number(o.x) : 0.5)).toFixed(4)),
          y: Number(Math.max(0, Math.min(1, o.y !== undefined ? Number(o.y) : 0.5)).toFixed(4)),
          w: isImg && o.w ? Number(Math.max(0.02, Math.min(1, Number(o.w))).toFixed(4)) : null,
          h: isImg && o.h ? Number(Math.max(0.02, Math.min(1, Number(o.h))).toFixed(4)) : null,
          scale: Number(Math.max(0.15, Math.min(3.5, Number(o.scale) || 1)).toFixed(2)),
          z_index: Number.isFinite(Number(o.z_index)) ? Math.max(0, Math.min(1000, Math.round(Number(o.z_index)))) : idx,
          keep_aspect: o.keep_aspect !== false,
          color: safeOverlayColor(o.color),
          opacity: Number(overlayOpacity(o).toFixed(2)),
        };
      }),
      audio_clips: project.audioClips.map(function (a) {
        return {
          media_id: a.media_id,
          in_sec: Number((a.in_sec || 0).toFixed(3)),
          out_sec: Number((a.out_sec || a.duration_sec || 1).toFixed(3)),
          volume: Number((a.volume !== undefined ? a.volume : 0.8).toFixed(2)),
          muted: !!a.muted,
          fade_in: Number((a.fade_in || 0).toFixed(2)),
          fade_out: Number((a.fade_out || 0).toFixed(2)),
          transition: a.transition || "cut",
          transition_duration: Number((a.transition_duration || 0).toFixed(2)),
        };
      }),
      aspect_ratio: project.aspectRatio || "16:9",
      fill_mode: project.fillMode || "blur",
      bgm_ducking: !!project.bgmDucking,
      audio_cleanup: !!project.audioCleanup,
      original_volume: Number((project.originalVolume !== undefined ? project.originalVolume : 1).toFixed(2)),
      bgm_volume: Number((project.bgmVolume !== undefined ? project.bgmVolume : 0.8).toFixed(2)),
      quality: project.quality || "standard",
      resolution: project.resolution || "original",
      fps: project.fps || "original",
      codec: project.codec || "h264",
      mode: mode === "download" ? "download" : (mode === "preview" ? "preview" : "save"),
      project_id: activeProjectId || null,
      // Exact editor state at export time, kept with the job for 작업 > 다시 편집.
      project_snapshot: cloneProject(project),
    };
    delete payload.project_snapshot._projectId;

        // v1.2.1: Save project -> enqueue background export into 편집본 -> toast -> return to Studio Project List!
    if (mode === "save") {
      toast("저장 및 백그라운드 렌더링을 시작했습니다");
      var bgGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
      var pidForJob = activeProjectId || "";
      stopPlayback();
      (async function runBgSave() {
        try {
          await flushActiveNow().catch(function () {});
          if (activeProjectId) {
            payload.project_id = activeProjectId;
            pidForJob = activeProjectId;
          }
          var res = await window.VP_API.startStudioRender(payload);
          var jid = res && (res.job_id || (res.job && res.job.id));
          if (pidForJob && jid) {
            activeExportJobsByProject[pidForJob] = { job_id: jid, status: "running", progress: 5 };
          }
          studioSubView = "projects";
          openProjectsListView();
          if (window.VP_TASKBAR && window.VP_TASKBAR.refresh) window.VP_TASKBAR.refresh();
          if (!jid) return;
          for (var poll = 0; poll < 600 || (window.VP_EVENTS && window.VP_EVENTS.isEnabled()); poll++) {
            var j;
            if (window.VP_EVENTS && window.VP_EVENTS.isEnabled()) {
              var known = window.VP_EVENTS.latestStudioJob(jid);
              if (poll === 0) {
                // One initial read closes the gap if the export finished before subscribing.
                j = known || await window.VP_API.getStudioJob(jid);
                var newer = window.VP_EVENTS.latestStudioJob(jid);
                if (newer && j && ["queued", "running"].indexOf(j.status) !== -1) j = newer;
              } else {
                j = await window.VP_EVENTS.waitForJob("studio", jid, 1000);
                if (!j) j = await window.VP_API.getStudioJob(jid);
              }
              var pushedStatus = j && j.status;
              if (pushedStatus === "done" || pushedStatus === "completed") {
                // Fetch the completed job's full result once.
                j = await window.VP_API.getStudioJob(jid);
              }
            } else {
              await new Promise(function (r) { setTimeout(r, 1000); });
              if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== bgGen) return;
              j = await window.VP_API.getStudioJob(jid);
            }
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== bgGen) return;
            var stVal = j && (j.status || (j.job && j.job.status));
            var pctVal = j && typeof j.progress === "number" ? j.progress : 0;
            if (pidForJob) {
              activeExportJobsByProject[pidForJob] = { job_id: jid, status: stVal || "running", progress: pctVal, error: (j && j.error) || "" };
              if (studioSubView === "projects") renderProjectsListDom();
            }
            if (stVal === "done" || stVal === "completed") {
              if (window.VP_TASKBAR && window.VP_TASKBAR.refresh) window.VP_TASKBAR.refresh();
              toast("편집본에 저장했습니다");
              if (hooks && typeof hooks.onSaved === "function") hooks.onSaved(j);
              if (studioSubView === "projects") openProjectsListView();
              return;
            }
            if (stVal === "failed" || stVal === "error" || stVal === "canceled") {
              if (window.VP_TASKBAR && window.VP_TASKBAR.refresh) window.VP_TASKBAR.refresh();
              if (stVal !== "canceled") {
                toast("저장에 실패했습니다: " + ((j && j.error) || "알 수 없는 오류"), true);
              }
              return;
            }
          }
        } catch (err) {
          toast("저장 요청 실패: " + ((err && err.message) || "오류"), true);
        }
      })();
      return;
    }

    var backdrop = document.createElement("div");
    backdrop.className = "st-modal-backdrop";
    backdrop.setAttribute("data-st-modal", "export");
    var card = document.createElement("div");
    card.className = "st-modal-card";
    card.style.maxWidth = "460px";

    var h3 = document.createElement("h3");
    h3.style.margin = "0";
    h3.textContent = mode === "download" ? "MP4 파일 내보내기" : (mode === "preview" ? "편집 완료 · 미리보기 만드는 중" : "보관함에 저장하는 중");
    var statusTxt = document.createElement("div");
    statusTxt.className = "st-insp-sub";
    statusTxt.textContent = "FFmpeg로 영상과 오디오를 합치는 중입니다...";

    var pbar = document.createElement("div");
    pbar.className = "st-progress-bar";
    var pfill = document.createElement("div");
    pfill.className = "st-progress-fill";
    pfill.style.width = "10%";
    pbar.appendChild(pfill);

    var footer = document.createElement("div");
    footer.className = "st-modal-footer";
    footer.style.justifyContent = "flex-end";

    card.appendChild(h3);
    card.appendChild(statusTxt);
    card.appendChild(pbar);
    card.appendChild(footer);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
    activeModal = backdrop;
    anchorStudioDialog(backdrop, card, anchorEl, { width: 380, maxHeight: 520, prefer: 'below', align: 'right' });

    var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var currentJobId = null;
    var cancelRequested = false;
    var finished = false;

    var cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.id = "stExportCancelBtn";
    cancelBtn.className = "st-pill-btn danger";
    cancelBtn.textContent = "취소";
    cancelBtn.addEventListener("click", function () {
      cancelRequested = true;
      cancelBtn.disabled = true;
      cancelBtn.textContent = "취소하는 중...";
      if (currentJobId) window.VP_API.cancelStudioJob(currentJobId).catch(function () {});
    });
    footer.appendChild(cancelBtn);

    function showCanceled() {
      finished = true;
      h3.textContent = "내보내기를 취소했습니다";
      statusTxt.textContent = "편집 내용은 그대로 남아 있습니다. 언제든 다시 저장을 누를 수 있습니다.";
      footer.textContent = "";
      var cb = document.createElement("button");
      cb.type = "button";
      cb.className = "st-pill-btn";
      cb.textContent = "닫기";
      cb.addEventListener("click", closeModal);
      footer.appendChild(cb);
      backdrop.addEventListener("pointerdown", function (ev) { if (ev.target === backdrop) closeModal(); });
    }

    function finishError(msg) {
      h3.textContent = "내보내기 실패";
      statusTxt.textContent = msg || "영상 합치기에 실패했습니다.";
      pfill.style.background = "var(--danger)";
      var cb = document.createElement("button");
      cb.type = "button";
      cb.className = "st-pill-btn";
      cb.textContent = "닫기";
      cb.addEventListener("click", closeModal);
      footer.textContent = "";
      footer.appendChild(cb);
      backdrop.addEventListener("pointerdown", function (ev) { if (ev.target === backdrop) closeModal(); });
    }

    // Make sure the active project row exists and is current before linking the export to it.
    flushActiveNow().catch(function () { return null; }).then(function () {
    if (cancelRequested) { showCanceled(); return null; }
    return window.VP_API.startStudioRender(payload);
    }).then(function (job) {
      if (!job) return;
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      var jobId = job && job.job_id;
      if (!jobId) throw new Error("작업 ID를 받지 못했습니다.");
      currentJobId = jobId;
      if (cancelRequested) window.VP_API.cancelStudioJob(jobId).catch(function () {});

      function poll() {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        window.VP_API.getStudioJob(jobId).then(function (st) {
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          pfill.style.width = Math.max(10, Math.min(100, Number(st.progress) || 10)) + "%";
          if (st.status === "canceled") {
            showCanceled();
          } else if (st.status === "done" && mode === "preview") {
            finished = true;
            closeModal();
            if (hooks && typeof hooks.onPreviewReady === "function") {
              hooks.onPreviewReady({
                jobId: jobId,
                title: st.title || payload.title,
                previewUrl: st.preview_url || ("/api/v1/studio/jobs/" + encodeURIComponent(jobId) + "/preview"),
                meta: st.preview_meta || {},
              });
            }
          } else if (st.status === "done") {
            finished = true;
            h3.textContent = mode === "download" ? "내보내기 완료!" : "보관함에 저장되었습니다!";
            if (st.result_media) {
              statusTxt.textContent = st.result_media.title + " · " + fmtTime(st.result_media.duration_sec) + " · " + st.result_media.width + "×" + st.result_media.height;
              if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated(st);
            } else {
              statusTxt.textContent = "완성된 MP4 파일을 바로 내려받을 수 있습니다.";
            }
            footer.textContent = "";
            if (st.download_url) {
              var dl = document.createElement("a");
              dl.className = "st-pill-btn primary";
              dl.href = st.download_url;
              dl.setAttribute("download", "");
              dl.textContent = "MP4 다운로드";
              footer.appendChild(dl);
            } else if (hooks && typeof hooks.onOpenLibrary === "function") {
              var goLib = document.createElement("button");
              goLib.type = "button";
              goLib.className = "st-pill-btn primary";
              goLib.textContent = "보관함에서 보기";
              goLib.addEventListener("click", function () {
                closeModal();
                hooks.onOpenLibrary();
              });
              footer.appendChild(goLib);
            }
            var okBtn = document.createElement("button");
            okBtn.type = "button";
            okBtn.className = "st-pill-btn";
            okBtn.textContent = "계속 편집";
            okBtn.addEventListener("click", closeModal);
            footer.appendChild(okBtn);
            backdrop.addEventListener("pointerdown", function (ev) { if (ev.target === backdrop) closeModal(); });
          } else if (st.status === "failed") {
            finished = true;
            finishError(st.error);
          } else {
            scheduleStudioPoll();
          }
        }).catch(function (err) {
          // Stale poll errors from a previous session must not toast after logout.
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          finishError(err && err.message);
        });
      }
      function scheduleStudioPoll() {
        if (window.VP_EVENTS && window.VP_EVENTS.isEnabled()) {
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          var cached = window.VP_EVENTS.latestStudioJob(jobId);
          if (cached && ["done", "failed", "canceled", "error"].indexOf(cached.status) !== -1) {
            poll();
            return;
          }
          window.VP_EVENTS.waitForJob("studio", jobId, 450).then(function (pushed) {
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
            if (pushed && ["done", "failed", "canceled", "error"].indexOf(pushed.status) === -1) {
              pfill.style.width = Math.max(10, Math.min(100, Number(pushed.progress) || 10)) + "%";
              scheduleStudioPoll();
            } else {
              // One pull for the completed result (preview/download URLs), or fallback.
              poll();
            }
          });
        } else {
          setTimeout(poll, 450);
        }
      }
      setTimeout(poll, 350);
    }).catch(function (err) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      finishError(err && err.message);
    });
  }

  // ===== Main Render =====
  // Floating macOS/iOS 2026 popover opening cleanly ABOVE its anchor button
  function openAbovePopover(anchorEl, kind, buildBodyFn) {
    // Secondary header controls opened from the overflow menu anchor to that menu button.
    if (anchorEl && anchorEl.classList.contains("st-header-collapsed")) {
      anchorEl = document.getElementById("stProjectMoreBtn") || anchorEl;
    }
    var wasSame = activePopKind === kind && activePopover;
    closePopover();
    activePopKind = null;
    if (wasSame) return;

    var pop = document.createElement("div");
    pop.className = "st-float-popover";
    pop.setAttribute("data-pop-kind", kind);
    pop.addEventListener("pointerdown", function (ev) { ev.stopPropagation(); });
    pop.addEventListener("click", function (ev) { ev.stopPropagation(); });
    buildBodyFn(pop);
    document.body.appendChild(pop);

    function placePopover() {
      var r = anchorEl.getBoundingClientRect();
      var pw = pop.offsetWidth || 260;
      var ph = pop.offsetHeight || 120;
      var left = Math.max(12, Math.min(window.innerWidth - pw - 12, r.left + r.width / 2 - pw / 2));
      var top = (r.top - ph - 10 >= 12) ? (r.top - ph - 10) : Math.min(window.innerHeight - ph - 12, r.bottom + 10);
      // Keep the whole popover inside the viewport even when it is taller than the space above the anchor.
      var maxTop = Math.max(12, window.innerHeight - ph - 12);
      top = Math.max(12, Math.min(top, maxTop));
      pop.style.left = left + "px";
      pop.style.top = top + "px";
    }
    placePopover();
    // Content loaded after opening (lazy overlay tools) changes the height; keep the popover in view.
    pop.addEventListener("vp:popover-resized", placePopover);
    activePopover = pop;
    activePopKind = kind;
  }


  // ===== v1.2.1 Dedicated Studio Project List View =====
  function openProjectsListView() {
    studioSubView = "projects";
    projectsListLoading = true;
    renderProjectsListDom();
    if (!window.VP_API || typeof window.VP_API.listStudioProjects !== "function") {
      projectsListLoading = false;
      renderProjectsListDom();
      return;
    }
    window.VP_API.listStudioProjects().then(function (res) {
      var pList = res && Array.isArray(res.items) ? res.items : (res && Array.isArray(res.projects) ? res.projects : null);
      if (pList && hooks && typeof hooks.onBadgeChange === "function") {
        hooks.onBadgeChange(pList.length);
      }
      cachedProjectsList = (res && res.items) || [];
      projectsListLoading = false;
      if (studioSubView === "projects") renderProjectsListDom();
    }).catch(function () {
      projectsListLoading = false;
      if (studioSubView === "projects") renderProjectsListDom();
    });
  }

  function renderProjectsListDom() {
    if (!containerEl) return;
    stopPlayback();
    destroyWaveSurfer();
    containerEl.textContent = "";

    var wrap = document.createElement("div");
    wrap.className = "st-proj-list-view";
    wrap.id = "stProjectsListView";

    var head = document.createElement("div");
    head.className = "st-proj-list-head";
    var hLeft = document.createElement("div");
    var title = document.createElement("h2");
    title.className = "st-proj-list-title";
    title.textContent = "편집실 프로젝트";
    var sub = document.createElement("p");
    sub.className = "st-proj-list-sub";
    sub.textContent = "진행 중인 편집을 이어서 작업하거나 새 프로젝트를 시작하세요";
    hLeft.appendChild(title);
    hLeft.appendChild(sub);

    var newBtn = document.createElement("button");
    newBtn.type = "button";
    newBtn.id = "stProjListNewBtn";
    newBtn.className = "st-primary-btn";
    newBtn.textContent = "+ 새 프로젝트";
    newBtn.addEventListener("click", function () {
      studioSubView = "editor";
      startNewProject(true);
    });
    head.appendChild(hLeft);
    head.appendChild(newBtn);
    wrap.appendChild(head);

    if (projectsListLoading && !cachedProjectsList.length) {
      var ld = document.createElement("div");
      ld.className = "st-proj-empty";
      ld.textContent = "프로젝트 목록을 불러오는 중...";
      wrap.appendChild(ld);
      containerEl.appendChild(wrap);
      return;
    }

    if (!cachedProjectsList.length) {
      var emp = document.createElement("div");
      emp.className = "st-proj-empty";
      emp.textContent = "아직 저장된 프로젝트가 없습니다. '+ 새 프로젝트'를 눌러 시작하세요.";
      wrap.appendChild(emp);
      containerEl.appendChild(wrap);
      return;
    }

    var grid = document.createElement("div");
    grid.className = "st-proj-grid";
    cachedProjectsList.forEach(function (p) {
      var card = document.createElement("div");
      card.className = "st-proj-card" + (p.id === activeProjectId ? " active" : "");
      card.setAttribute("data-project-id", p.id);

      var thumb = document.createElement("div");
      thumb.className = "st-proj-thumb";
      if (p.thumb_url) {
        var img = document.createElement("img");
        img.src = p.thumb_url;
        img.alt = p.title || "";
        img.loading = "lazy";
        thumb.appendChild(img);
      } else {
        var ph = document.createElement("div");
        ph.className = "st-proj-thumb-ph";
        ph.textContent = "🎬";
        thumb.appendChild(ph);
      }

      var liveJob = activeExportJobsByProject[p.id] || p.latest_job || null;
      if (liveJob && liveJob.status) {
        var badge = document.createElement("span");
        badge.className = "st-proj-job-badge st-job-" + liveJob.status;
        if (liveJob.status === "queued" || liveJob.status === "running") {
          badge.textContent = "렌더링 중 " + (liveJob.progress || 0) + "%";
        } else if (liveJob.status === "done" || liveJob.status === "completed") {
          badge.textContent = "편집본 저장 완료";
        } else if (liveJob.status === "failed" || liveJob.status === "error") {
          badge.textContent = "렌더링 실패";
        }
        if (badge.textContent) thumb.appendChild(badge);
      }
      card.appendChild(thumb);

      var info = document.createElement("div");
      info.className = "st-proj-info";
      var nameEl = document.createElement("div");
      nameEl.className = "st-proj-name";
      nameEl.textContent = p.title || "새 편집 프로젝트";
      var metaEl = document.createElement("div");
      metaEl.className = "st-proj-meta";
      var metaParts = [
        "클립 " + (p.clip_count || 0) + "개",
        p.duration_sec ? fmtTime(p.duration_sec) : "0:00",
        fmtProjectTime(p.updated_at),
      ].filter(Boolean);
      metaEl.textContent = metaParts.join(" · ");
      info.appendChild(nameEl);
      info.appendChild(metaEl);

      var acts = document.createElement("div");
      acts.className = "st-proj-actions";
      var openB = document.createElement("button");
      openB.type = "button";
      openB.className = "st-proj-act-btn primary";
      openB.textContent = "열기";
      openB.addEventListener("click", function (ev) {
        ev.stopPropagation();
        studioSubView = "editor";
        switchToProject(p.id);
      });

      var renB = document.createElement("button");
      renB.type = "button";
      renB.className = "st-proj-act-btn";
      renB.textContent = "이름";
      renB.addEventListener("click", function (ev) {
        ev.stopPropagation();
        var nextName = window.prompt("새 프로젝트 이름", p.title || "새 편집 프로젝트");
        if (!nextName || !nextName.trim()) return;
        if (!window.VP_API || !window.VP_API.renameStudioProject) return;
        window.VP_API.renameStudioProject(p.id, nextName.trim()).then(function () {
          if (p.id === activeProjectId) project.title = nextName.trim();
          toast("프로젝트 이름을 변경했습니다");
          openProjectsListView();
        }).catch(function (err) {
          toast((err && err.message) || "이름 변경 실패", true);
        });
      });

      var delB = document.createElement("button");
      delB.type = "button";
      delB.className = "st-proj-act-btn danger";
      delB.textContent = "삭제";
      delB.setAttribute("data-testid", "studio-project-delete");
      delB.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (!window.VP_API || !window.VP_API.deleteStudioProject) return;
        window.UIKit.confirmDialog({
          title: "프로젝트 삭제",
          message: "'" + (p.title || "편집 프로젝트") + "' 프로젝트를 영구 삭제할까요? 이 작업은 되돌릴 수 없습니다.",
          confirmLabel: "삭제",
          danger: true,
          onConfirm: function () {
            settleSavesBeforeDelete().then(function () {
              return window.VP_API.deleteStudioProject(p.id);
            }).then(function () {
              if (p.id === activeProjectId) {
                activeProjectId = null;
                project = defaultProject();
                var key = draftStorageKey();
                if (key) { try { localStorage.removeItem(key); } catch (_e) {} }
              }
              toast("프로젝트를 삭제했습니다");
              openProjectsListView();
            }).catch(function (err) {
              toast((err && err.message) || "삭제 실패", true);
            });
          },
        });
      });

      acts.appendChild(openB);
      acts.appendChild(renB);
      acts.appendChild(delB);
      info.appendChild(acts);
      card.appendChild(info);

      card.addEventListener("click", function () {
        studioSubView = "editor";
        switchToProject(p.id);
      });
      grid.appendChild(card);
    });
    wrap.appendChild(grid);
    containerEl.appendChild(wrap);
  }

  // One-row Studio header. Phone moves every secondary control into the project menu;
  // narrow desktop moves only as many as needed, keeping frequent actions one click away.
  function installCompactStudioHeader(topbar, moreBtn, moreMenu, delProjBtn, closeMoreMenu, hasProject) {
    var secondary = [
      ["stShortcutsBtn", "단축키 안내"],
      ["stExportDownloadBtn", "MP4 다운로드"],
      ["stExportOptsBtn", "내보내기 설정"],
      ["stRecentProjectsBtn", "최근 프로젝트"],
      ["stNewProjectBtn", "새 편집"]
    ];
    var title = topbar.querySelector(".st-title-input");
    var auto = topbar.querySelector(".st-autosave-dot");
    var right = topbar.querySelector(".st-topbar-right");

    function setLabel(btn, full, short, accessible) {
      btn.textContent = "";
      var fullEl = document.createElement("span");
      fullEl.className = "st-label-full";
      fullEl.textContent = full;
      var shortEl = document.createElement("span");
      shortEl.className = "st-label-short";
      shortEl.textContent = short;
      btn.appendChild(fullEl);
      btn.appendChild(shortEl);
      btn.setAttribute("aria-label", accessible);
      btn.title = accessible;
    }
    setLabel(topbar.querySelector("#stBackToProjectsBtn"), "← 프로젝트", "←", "프로젝트 목록으로 돌아가기");
    setLabel(topbar.querySelector("#stExportSaveBtn"), "보관함에 내보내기", "내보내기", "보관함에 내보내기");
    title.title = title.value;
    title.addEventListener("input", function () { title.title = title.value; });
    topbar.querySelector("#stUndoBtn").setAttribute("aria-label", "되돌리기");
    topbar.querySelector("#stRedoBtn").setAttribute("aria-label", "다시 실행");

    function overflowing() {
      var box = topbar.getBoundingClientRect();
      var style = getComputedStyle(topbar);
      var end = box.right - (parseFloat(style.paddingRight) || 0) - (parseFloat(style.borderRightWidth) || 0);
      return Array.prototype.some.call(topbar.querySelectorAll(".st-topbar-left > *, .st-topbar-right > *"), function (el) {
        var r = el.getBoundingClientRect();
        return r.width > 0 && r.right > end + 1;
      });
    }

    function fit() {
      var phone = window.innerWidth <= 768;
      var narrow = window.innerWidth <= 1180;
      secondary.forEach(function (item) {
        var el = topbar.querySelector("#" + item[0]);
        if (el) el.classList.toggle("st-header-collapsed", phone);
      });
      auto.classList.toggle("st-header-collapsed", phone);
      moreBtn.hidden = !hasProject && !phone;
      if (phone) return;
      if (narrow && topbar.isConnected && topbar.getBoundingClientRect().width > 0) {
        // Prefer to shrink the title before giving up direct access to secondary actions.
        if (overflowing()) {
          auto.classList.add("st-header-collapsed");
        }
        for (var i = 0; i < secondary.length && overflowing(); i++) {
          var el = topbar.querySelector("#" + secondary[i][0]);
          if (el) el.classList.add("st-header-collapsed");
        }
      }
      var anyCollapsed = !!topbar.querySelector(".st-header-collapsed");
      moreBtn.hidden = !hasProject && !anyCollapsed;
    }

    function fillMenu() {
      fit();
      moreMenu.querySelectorAll(".st-more-extra").forEach(function (el) { el.remove(); });
      var items = [secondary[3], secondary[4], secondary[2], secondary[1], secondary[0]];
      var added = false;
      function addItem(source, label) {
        var item = document.createElement("button");
        item.type = "button";
        item.className = "st-ghost-btn st-more-extra";
        item.setAttribute("role", "menuitem");
        item.setAttribute("data-target", source.id);
        item.textContent = label;
        item.disabled = !!source.disabled;
        item.addEventListener("click", function (ev) {
          ev.stopPropagation();
          closeMoreMenu();
          source.click();
        });
        moreMenu.insertBefore(item, delProjBtn);
        added = true;
      }
      items.forEach(function (entry) {
        var source = topbar.querySelector("#" + entry[0]);
        if (source && source.classList.contains("st-header-collapsed")) addItem(source, entry[1]);
      });
      var activity = topbar.querySelector("#activityBtn");
      if (activity && window.innerWidth <= 768) addItem(activity, "작업 활동");
      if (auto.classList.contains("st-header-collapsed")) {
        var status = document.createElement("div");
        status.className = "st-more-extra st-more-save-status";
        status.textContent = auto.textContent;
        moreMenu.insertBefore(status, delProjBtn);
      }
      delProjBtn.classList.toggle("st-more-separated", added);
    }

    if (window._stHeaderFitCleanup) window._stHeaderFitCleanup();
    var observer = window.ResizeObserver ? new ResizeObserver(function () { fit(); }) : null;
    if (observer) observer.observe(topbar);
    var mutations = new MutationObserver(function () { fit(); });
    mutations.observe(right, { childList: true });
    window.addEventListener("resize", fit);
    window._stHeaderFitCleanup = function () {
      if (observer) observer.disconnect();
      mutations.disconnect();
      window.removeEventListener("resize", fit);
    };
    fit();
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(function () { if (topbar.isConnected) fit(); });
    }
    return fillMenu;
  }

  function render() {
    closePopover();
    if (studioSubView === "projects") { renderProjectsListDom(); return; }
    if (!containerEl) return;
    ensureValidSelection();
    destroyWaveSurfer();

    // Clamp playhead cleanly whenever timeline duration changes (e.g. after delete/trim/split)
    var lay = computeTimelineLayout();
    var totalDur = lay.total;
    if (playheadSec > totalDur) playheadSec = totalDur;
    if (playheadSec < 0) playheadSec = 0;

    var d = ensureDeck();
    containerEl.textContent = "";

    var selV = getSelectedVideoClip();
    var selA = getSelectedAudioClip();
    var hitNow = clipAtTimelineTime(playheadSec);
    var activeVisual = (hitNow && hitNow.clip) || selV || project.clips[0] || null;

    // 1. Compact 1-Row Studio Topbar
    // A portaled project menu from the previous render must not stay on <body>.
    document.querySelectorAll("body > #stProjectMoreMenu").forEach(function (m) { m.remove(); });
    var topbar = document.createElement("div");
    topbar.className = "st-topbar";

    var tLeft = document.createElement("div");
    tLeft.className = "st-topbar-left";
    var backProjBtn = document.createElement("button");
    backProjBtn.type = "button";
    backProjBtn.id = "stBackToProjectsBtn";
    backProjBtn.className = "st-ghost-btn";
    backProjBtn.textContent = "← 프로젝트";
    backProjBtn.addEventListener("click", function () {
      flushActiveNow().catch(function () {});
      openProjectsListView();
    });
    tLeft.appendChild(backProjBtn);
    var delProjBtn = document.createElement("button");
    delProjBtn.type = "button";
    delProjBtn.id = "stDeleteProjectBtn";
    delProjBtn.className = "st-ghost-btn danger";
    delProjBtn.textContent = "프로젝트 삭제";
    delProjBtn.title = "지금 열린 프로젝트 삭제";
    delProjBtn.hidden = !activeProjectId;
    // Deleting asks once inside the menu so a stray click cannot remove a project.
    var delArmed = false;
    delProjBtn.setAttribute("data-testid", "studio-active-project-delete");
    delProjBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!activeProjectId || !window.VP_API || !window.VP_API.deleteStudioProject) return;
      var pid = activeProjectId;
      closeMoreMenu();
      window.UIKit.confirmDialog({
        title: "프로젝트 삭제",
        message: "'" + (project.title || "편집 프로젝트") + "' 프로젝트를 영구 삭제할까요? 이 작업은 되돌릴 수 없습니다.",
        confirmLabel: "삭제",
        danger: true,
        onConfirm: function () {
          settleSavesBeforeDelete().then(function () {
            return window.VP_API.deleteStudioProject(pid);
          }).then(function () {
            if (activeProjectId === pid) {
              activeProjectId = null;
              project = defaultProject();
              var key = draftStorageKey();
              if (key) { try { localStorage.removeItem(key); } catch (_e) {} }
            }
            toast("프로젝트를 삭제했습니다");
            openProjectsListView();
          }).catch(function (err) {
            toast((err && err.message) || "삭제 실패", true);
          });
        },
      });
    });
    var titleIn = document.createElement("input");
    titleIn.type = "text";
    titleIn.className = "st-title-input";
    titleIn.value = project.title || "새 편집 프로젝트";
    titleIn.setAttribute("aria-label", "프로젝트 이름");
    titleIn.addEventListener("input", function () {
      project.title = titleIn.value;
      persistDraft();
    });
    var autoDot = document.createElement("span");
    autoDot.className = "st-autosave-dot";
    autoDot.textContent = "● 자동 저장됨";
    tLeft.appendChild(titleIn);
    tLeft.appendChild(autoDot);

    var tRight = document.createElement("div");
    tRight.className = "st-topbar-right";

    var recentWrap = document.createElement("div");
    recentWrap.className = "st-projects-wrap";
    var recentBtn = document.createElement("button");
    recentBtn.type = "button";
    recentBtn.id = "stRecentProjectsBtn";
    recentBtn.className = "st-ghost-btn" + (projectsOpen ? " active" : "");
    recentBtn.textContent = "최근";
    recentBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      toggleProjectsPanel();
    });
    recentWrap.appendChild(recentBtn);
    if (projectsOpen) {
      var panel = document.createElement("div");
      panel.className = "st-projects-panel";
      panel.id = "stProjectsPanel";
      panel.addEventListener("click", function (ev) { ev.stopPropagation(); });
      var panelHead = document.createElement("div");
      panelHead.className = "st-projects-head";
      panelHead.textContent = "최근 프로젝트";
      panel.appendChild(panelHead);
      var list = document.createElement("div");
      list.className = "st-projects-list";
      list.id = "stProjectsList";
      var loading = document.createElement("div");
      loading.className = "st-projects-empty";
      loading.textContent = "불러오는 중...";
      list.appendChild(loading);
      panel.appendChild(list);
      recentWrap.appendChild(panel);
    }

    var newBtn = document.createElement("button");
    newBtn.type = "button";
    newBtn.id = "stNewProjectBtn";
    newBtn.className = "st-ghost-btn";
    newBtn.textContent = "새 편집";
    newBtn.addEventListener("click", startNewProject);

    var undoBtn = document.createElement("button");
    undoBtn.type = "button";
    undoBtn.className = "st-ghost-btn icon";
    undoBtn.id = "stUndoBtn";
    undoBtn.title = "되돌리기 (Ctrl+Z)";
    undoBtn.textContent = "↶";
    undoBtn.disabled = undoStack.length === 0;
    undoBtn.addEventListener("click", doUndo);

    var redoBtn = document.createElement("button");
    redoBtn.type = "button";
    redoBtn.className = "st-ghost-btn icon";
    redoBtn.id = "stRedoBtn";
    redoBtn.title = "다시 실행 (Ctrl+Shift+Z)";
    redoBtn.textContent = "↷";
    redoBtn.disabled = redoStack.length === 0;
    redoBtn.addEventListener("click", doRedo);

    var dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.className = "st-ghost-btn";
    dlBtn.id = "stExportDownloadBtn";
    dlBtn.setAttribute("data-testid", "studio-export-download");
    dlBtn.textContent = "MP4 다운로드";
    dlBtn.disabled = project.clips.length === 0;
    dlBtn.addEventListener("click", function () { startExport("download", dlBtn); });

    var saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "st-primary-btn";
    saveBtn.id = "stExportSaveBtn";
    saveBtn.setAttribute("data-testid", "studio-export-save");
    saveBtn.textContent = "보관함에 내보내기";
    saveBtn.disabled = project.clips.length === 0;
    saveBtn.addEventListener("click", function () { startExport("save", saveBtn); });

    var moreWrap = document.createElement("div");
    moreWrap.className = "st-more-wrap";
    var moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.id = "stProjectMoreBtn";
    moreBtn.className = "st-ghost-btn icon";
    moreBtn.textContent = "•••";
    moreBtn.title = "프로젝트 더보기";
    moreBtn.setAttribute("aria-label", "프로젝트 더보기");
    moreBtn.setAttribute("aria-haspopup", "menu");
    moreBtn.setAttribute("aria-expanded", "false");
    moreBtn.hidden = !activeProjectId;
    var moreMenu = document.createElement("div");
    moreMenu.className = "st-more-menu";
    moreMenu.id = "stProjectMoreMenu";
    moreMenu.setAttribute("role", "menu");
    moreMenu.hidden = true;
    delProjBtn.setAttribute("role", "menuitem");
    moreMenu.appendChild(delProjBtn);
    var fillCompactMenu = null;
    function closeMoreMenu() {
      moreMenu.hidden = true;
      if (moreMenu.parentNode === document.body) moreWrap.appendChild(moreMenu);
      moreBtn.setAttribute("aria-expanded", "false");
      delArmed = false;
      delProjBtn.textContent = "프로젝트 삭제";
      delProjBtn.classList.remove("armed");
    }
    // The top bar clips overflow (overflow-x:auto and backdrop-filter), so the open
    // menu moves to <body> and is placed with position:fixed under its button.
    function placeMoreMenu() {
      var r = moreBtn.getBoundingClientRect();
      moreMenu.style.position = "fixed";
      moreMenu.style.right = "auto";
      moreMenu.style.top = Math.round(r.bottom + 6) + "px";
      var w = moreMenu.offsetWidth || 168;
      var left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8));
      moreMenu.style.left = Math.round(left) + "px";
    }
    function closeMoreMenuToWrap() {
      closeMoreMenu();
      if (moreMenu.parentNode !== moreWrap) moreWrap.appendChild(moreMenu);
    }
    moreBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var open = moreMenu.hidden;
      closeMoreMenuToWrap();
      if (open) {
        if (fillCompactMenu) fillCompactMenu();
        document.body.appendChild(moreMenu);
        moreMenu.hidden = false;
        placeMoreMenu();
      }
      moreBtn.setAttribute("aria-expanded", open ? "true" : "false");
    });
    if (window._stMoreMenuResizeDetach) {
      try { window._stMoreMenuResizeDetach(); } catch (_e) {}
    }
    var _onMoreMenuResize = function () {
      if (!moreMenu.hidden && moreMenu.parentNode === document.body) placeMoreMenu();
    };
    window.addEventListener("resize", _onMoreMenuResize);
    window._stMoreMenuResizeDetach = function () {
      window.removeEventListener("resize", _onMoreMenuResize);
    };
    window._stMoreMenuCleanup = function () {
      closeMoreMenu();
      if (moreMenu.parentNode === document.body) {
        moreMenu.remove();
      }
    };
    if (window._stMoreMenuDetach) {
      try { window._stMoreMenuDetach(); } catch (_e) {}
    }
    if (window.UIKit && window.UIKit.bindDismissable) {
      window._stMoreMenuDetach = window.UIKit.bindDismissable(
        moreMenu,
        moreBtn,
        function () { return !moreMenu.hidden; },
        closeMoreMenu
      );
    }
    moreWrap.appendChild(moreBtn);
    moreWrap.appendChild(moreMenu);
    tRight.appendChild(moreWrap);
    tRight.appendChild(recentWrap);
    tRight.appendChild(newBtn);
    var shortcutsBtn = document.createElement("button");
    shortcutsBtn.type = "button";
    shortcutsBtn.id = "stShortcutsBtn";
    shortcutsBtn.className = "st-ghost-btn icon st-circle-icon-btn";
    shortcutsBtn.textContent = "?";
    shortcutsBtn.title = "단축키 안내 (?)";
    shortcutsBtn.setAttribute("aria-label", "단축키 안내");
    function openShortcutsPopover(anchor) {
      openAbovePopover(anchor || shortcutsBtn, "shortcuts", function (pop) {
        pop.id = "stShortcutsPopover";
        pop.classList.add("st-shortcuts-popover");
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "편집실 단축키";
        pop.appendChild(hdr);
        var list = [
          ["Space", "재생 / 일시정지"],
          ["J / K / L", "되감기 · 정지 · 빠른재생"],
          ["S / X", "재생 헤드에서 클립 분할"],
          ["← / →", "1초 이동 (Shift: 5초)"],
          ["M", "자석 스냅 켜기 / 끄기"],
          ["⌘/Ctrl + Z", "실행 취소"],
          ["⌘/Ctrl + ⇧ + Z", "다시 실행"],
          ["Delete", "선택한 클립 삭제"],
          ["?", "단축키 안내 열기 / 닫기"],
        ];
        var grid = document.createElement("div");
        grid.className = "st-sc-grid";
        list.forEach(function (pair) {
          var row = document.createElement("div");
          row.className = "st-sc-row";
          var k = document.createElement("kbd");
          k.className = "st-sc-key";
          k.textContent = pair[0];
          var d = document.createElement("span");
          d.className = "st-sc-desc";
          d.textContent = pair[1];
          row.appendChild(k);
          row.appendChild(d);
          grid.appendChild(row);
        });
        pop.appendChild(grid);
      });
    }
    shortcutsBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openShortcutsPopover(shortcutsBtn);
    });

    var expOptsBtn = document.createElement("button");
    expOptsBtn.type = "button";
    expOptsBtn.id = "stExportOptsBtn";
    expOptsBtn.setAttribute("data-testid", "studio-export-opts");
    expOptsBtn.className = "st-ghost-btn";
    expOptsBtn.textContent = "내보내기 설정";
    expOptsBtn.title = "FPS · 코덱(HEVC) · 화질 · 예상 용량";
    expOptsBtn.disabled = project.clips.length === 0;
    expOptsBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openAbovePopover(expOptsBtn, "export-opts", function (pop) {
        pop.id = "stExportPopover";
        pop.classList.add("st-export-opts-popover");
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "내보내기 설정";
        pop.appendChild(hdr);

        var estBadge = document.createElement("div");
        estBadge.id = "stEstSizeVal";
        estBadge.className = "st-est-size-badge";
        estBadge.textContent = "예상 용량 계산 중...";

        function refreshEstimate() {
          if (!window.VP_API || !window.VP_API.estimateStudioSize) return;
          var dur = Math.max(1, totalTimelineDuration());
          var resMap = { "720p": [1280, 720], "1080p": [1920, 1080], "4k": [3840, 2160] };
          var wh = resMap[project.resolution] || [1920, 1080];
          var firstClip = (project.clips || []).filter(function (c) { return c && !c.is_photo; })[0];
          var known = Number(firstClip && firstClip.fps);
          var fpsReady;
          if (known && known > 1 && known <= 240) {
            fpsReady = Promise.resolve(Math.round(known));
          } else if (firstClip && firstClip.media_id && window.VP_API && window.VP_API.getMedia) {
            // Older projects saved before clips carried fps: read it from the source item.
            fpsReady = window.VP_API.getMedia(firstClip.media_id).then(function (m) {
              var f = Number(m && (m.fps || (m.item && m.item.fps)));
              if (f && f > 1 && f <= 240) { firstClip.fps = f; return Math.round(f); }
              return 30;
            }).catch(function () { return 30; });
          } else {
            fpsReady = Promise.resolve(30);
          }
          fpsReady.then(function (srcFps) {
          var fpsNum = project.fps === "original" ? srcFps : Number(project.fps || srcFps);
          window.VP_API.estimateStudioSize({
            duration_sec: Number(dur.toFixed(2)),
            width: wh[0],
            height: wh[1],
            fps: fpsNum,
            codec: project.codec || "h264",
            quality: project.quality || "standard",
            has_audio: true,
          }).then(function (r) {
            if (r && r.estimated_mb !== undefined) {
              estBadge.textContent = "예상 용량: 약 " + r.estimated_mb + " MB (" + (r.codec === "hevc" ? "HEVC" : "H.264") + " · " + r.fps + "fps)";
            }
          }).catch(function () {
            estBadge.textContent = "예상 용량 계산 불가";
          });
          });
        }

        function addSegRow(label, options, curVal, onPick) {
          var lbl = document.createElement("div");
          lbl.className = "st-pop-sublabel";
          lbl.textContent = label;
          pop.appendChild(lbl);
          var row = document.createElement("div");
          row.className = "st-pop-presets";
          options.forEach(function (opt) {
            var b = document.createElement("button");
            b.type = "button";
            b.className = "st-pop-chip" + (String(curVal) === String(opt.id) ? " active" : "");
            b.textContent = opt.label;
            b.setAttribute("data-opt-id", String(opt.id));
            b.addEventListener("click", function () {
              row.querySelectorAll(".st-pop-chip").forEach(function (x) { x.classList.remove("active"); });
              b.classList.add("active");
              onPick(opt.id);
              persistDraft();
              refreshEstimate();
            });
            row.appendChild(b);
          });
          pop.appendChild(row);
        }

        addSegRow("프레임 레이트 (FPS)", [
          { id: "original", label: "원본" },
          { id: "24", label: "24fps" },
          { id: "30", label: "30fps" },
          { id: "60", label: "60fps" },
        ], project.fps || "original", function (v) { project.fps = v; });

        addSegRow("비디오 코덱", [
          { id: "h264", label: "H.264 (호환)" },
          { id: "hevc", label: "HEVC (H.265)" },
        ], project.codec || "h264", function (v) { project.codec = v; });

        addSegRow("화질 프리셋", [
          { id: "high", label: "높음" },
          { id: "standard", label: "표준" },
          { id: "compact", label: "용량 절약" },
        ], project.quality || "standard", function (v) { project.quality = v; });

        pop.appendChild(estBadge);
        refreshEstimate();

        var actRow = document.createElement("div");
        actRow.className = "st-pop-presets";
        actRow.style.marginTop = "8px";
        var pSave = document.createElement("button");
        pSave.type = "button";
        pSave.className = "st-primary-btn";
        pSave.setAttribute("data-testid", "studio-export-save-pop");
        pSave.textContent = "보관함에 내보내기";
        pSave.addEventListener("click", function () { closePopover(); startExport("save", saveBtn); });
        var pDl = document.createElement("button");
        pDl.type = "button";
        pDl.className = "st-ghost-btn";
        pDl.textContent = "MP4 다운로드";
        pDl.addEventListener("click", function () { closePopover(); startExport("download", dlBtn); });
        actRow.appendChild(pSave);
        actRow.appendChild(pDl);
        pop.appendChild(actRow);
      });
    });

    tRight.appendChild(shortcutsBtn);
    tRight.appendChild(undoBtn);
    tRight.appendChild(redoBtn);
    tRight.appendChild(expOptsBtn);
    tRight.appendChild(dlBtn);
    tRight.appendChild(saveBtn);
    topbar.appendChild(tLeft);
    topbar.appendChild(tRight);
    containerEl.appendChild(topbar);
    fillCompactMenu = installCompactStudioHeader(topbar, moreBtn, moreMenu, delProjBtn, closeMoreMenu, !!activeProjectId);

    // 2. ONE Unified Centered NLE Frame (Wide Preview + Seamless Timeline + Bottom Icon Toolbar; ZERO right sidebar!)
    var shell = document.createElement("div");
    shell.className = "st-nle-shell";

    var mon = document.createElement("div");
    mon.className = "st-nle-preview-wrap";

    // The video preview is always rendered; audio editing docks below it (see audioDockClip).
    var audioDockClip = stageMode === "audio" ? getSelectedAudioClip() : null;
    stageMode = audioDockClip ? "audio" : "video";
      var stage = document.createElement("div");
      stage.className = "st-nle-stage";
      if (activeVisual) {
        stage.addEventListener("click", function () { togglePlayback(); });
        var frame = document.createElement("div");
        frame.className = "st-stage-frame" + (project.aspectRatio === "9:16" ? " ratio-9-16" : "");
        nleRefs.stageFrame = frame;

        if (activeVisual.is_photo) {
          var img = document.createElement("img");
          img.className = "st-preview-photo";
          img.src = activeVisual.stream_url || activeVisual.thumb_url;
          img.alt = activeVisual.title;
          frame.appendChild(img);
        } else {
          // Re-attach the persistent double-buffered A/B <video> elements (ZERO src reload / ZERO black flash!)
          frame.appendChild(d.slotA);
          frame.appendChild(d.slotB);
        }

        var subOv = document.createElement("div");
        subOv.className = "st-subtitle-preview";
        subOv.hidden = true;
        nleRefs.subtitleEl = subOv;
        frame.appendChild(subOv);
        stage.appendChild(frame);
        applyClipTransformLive(activeVisual, frame);
        renderOverlayStageLayer(frame);
        if (window.VP_STUDIO_BOX) {
          var syncBothLayers = function () {
            if (!frame.isConnected) return;
            var ovL = frame.querySelector(".st-overlay-stage-layer");
            var blL = frame.querySelector(".st-timed-blur-preview-layer");
            if (ovL) window.VP_STUDIO_BOX.syncLayerToContentRect(ovL, frame);
            if (blL) window.VP_STUDIO_BOX.syncLayerToContentRect(blL, frame);
          };
          if (typeof ResizeObserver === "function") {
            var ro = new ResizeObserver(syncBothLayers);
            ro.observe(frame);
          }
          frame.querySelectorAll("video").forEach(function (v) {
            v.addEventListener("loadedmetadata", syncBothLayers, { once: true });
          });
        }
      } else {
        var emp = document.createElement("div");
        emp.className = "st-stage-empty";
        var ep = document.createElement("p");
        ep.textContent = "보관함에서 영상이나 사진을 추가해 편집을 시작하세요";
        var ebtn = document.createElement("button");
        ebtn.type = "button";
        ebtn.className = "st-primary-btn";
        ebtn.textContent = "+ 미디어 추가";
        ebtn.addEventListener("click", function () { requestLibraryPicker(); });
        emp.appendChild(ep);
        emp.appendChild(ebtn);
        stage.appendChild(emp);
      }
      if (project.audioClips.length) stage.appendChild(buildStageModeSwitch());
      mon.appendChild(stage);

      // Minimal centered transport strip (NO scrub bar here — the unified NLE timeline below IS the single scrubber!)
      var trans = document.createElement("div");
      trans.className = "st-nle-transport";

      var prevBtn = document.createElement("button");
      prevBtn.type = "button";
      prevBtn.className = "st-tr-ico";
      prevBtn.title = "처음으로";
      prevBtn.textContent = "⏮";
      prevBtn.disabled = project.clips.length === 0;
      prevBtn.addEventListener("click", function () { seekTimeline(0, { play: isPlaying }); });

      var playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "st-tr-play";
      playBtn.id = "stPlayPauseBtn";
      playBtn.title = "재생 / 일시정지 (Space)";
      setPlayPauseIcon(playBtn, isPlaying);
      playBtn.disabled = project.clips.length === 0;
      playBtn.addEventListener("click", togglePlayback);
      nleRefs.playBtn = playBtn;

      var nextBtn = document.createElement("button");
      nextBtn.type = "button";
      nextBtn.className = "st-tr-ico";
      nextBtn.title = "끝으로";
      nextBtn.textContent = "⏭";
      nextBtn.disabled = project.clips.length === 0;
      nextBtn.addEventListener("click", function () { seekTimeline(totalDur, { play: false }); });

      var tc = document.createElement("span");
      tc.className = "st-nle-timecode";
      tc.id = "stLiveTimecode";
      tc.textContent = fmtTimecode(playheadSec) + " / " + fmtTimecode(totalDur);
      nleRefs.timecodeEl = tc;

      trans.appendChild(prevBtn);
      trans.appendChild(playBtn);
      trans.appendChild(nextBtn);
      trans.appendChild(tc);

      var tlToggle = document.createElement("button");
      tlToggle.type = "button";
      tlToggle.className = "st-tl-toggle-btn";
      tlToggle.setAttribute("data-testid", "studio-timeline-toggle");
      tlToggle.setAttribute("aria-expanded", timelineCollapsed ? "false" : "true");
      tlToggle.textContent = timelineCollapsed ? "▴ 타임라인 펼치기" : "▾ 타임라인 접기";
      tlToggle.title = "타임라인 접기 / 펼치기 (영상 화면 넓히기)";
      tlToggle.addEventListener("click", function (ev) {
        ev.stopPropagation();
        timelineCollapsed = !timelineCollapsed;
        var nleEl = shell.querySelector(".st-nle-timeline");
        if (nleEl) nleEl.classList.toggle("collapsed", timelineCollapsed);
        tlToggle.setAttribute("aria-expanded", timelineCollapsed ? "false" : "true");
        tlToggle.textContent = timelineCollapsed ? "▴ 타임라인 펼치기" : "▾ 타임라인 접기";
      });
      trans.appendChild(tlToggle);

      mon.appendChild(trans);
    shell.appendChild(mon);

    // Drag splitter between preview stage and timeline (lets TV/scaled users resize freely)
    var resizer = document.createElement("div");
    resizer.className = "st-nle-resizer";
    resizer.setAttribute("role", "separator");
    resizer.setAttribute("aria-orientation", "horizontal");
    resizer.setAttribute("aria-label", "타임라인 높이 조절");
    resizer.title = "드래그하여 타임라인 높이 조절 (더블클릭 초기화)";
    resizer.addEventListener("dblclick", function () {
      timelineCustomMaxH = null;
      timelineCollapsed = false;
      var nleEl = shell.querySelector(".st-nle-timeline");
      if (nleEl) {
        nleEl.classList.remove("collapsed");
        nleEl.style.removeProperty("--st-timeline-max-h");
        nleEl.style.removeProperty("max-height");
      }
      tlToggle.setAttribute("aria-expanded", "true");
      tlToggle.textContent = "▾ 타임라인 접기";
    });
    resizer.addEventListener("pointerdown", function (ev) {
      ev.preventDefault();
      var nleEl = shell.querySelector(".st-nle-timeline");
      if (!nleEl) return;
      if (timelineCollapsed) {
        timelineCollapsed = false;
        nleEl.classList.remove("collapsed");
        tlToggle.setAttribute("aria-expanded", "true");
        tlToggle.textContent = "▾ 타임라인 접기";
      }
      resizer.classList.add("dragging");
      try { resizer.setPointerCapture(ev.pointerId); } catch (_) {}
      var startY = ev.clientY;
      var startH = nleEl.getBoundingClientRect().height;
      var maxAllowed = Math.max(140, Math.round(window.innerHeight * 0.45));
      function onMove(me) {
        var nextH = Math.max(84, Math.min(maxAllowed, Math.round(startH + (startY - me.clientY))));
        timelineCustomMaxH = nextH;
        nleEl.style.maxHeight = nextH + "px";
      }
      function onUp() {
        resizer.classList.remove("dragging");
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    });
    shell.appendChild(resizer);

    if (ytState.open) shell.appendChild(buildYoutubeInlineBar());

    // Docked audio waveform editor: directly above the timeline layers, below preview + transport.
    if (audioDockClip) shell.appendChild(buildInlineAudioStage(audioDockClip));

    // 3. Unified NLE Multi-Track Timeline (Seamlessly attached to the Preview Frame!)
    var nle = document.createElement("section");
    nle.className = "st-nle-timeline" + (timelineCollapsed ? " collapsed" : "");
    if (timelineCustomMaxH && !timelineCollapsed) nle.style.maxHeight = timelineCustomMaxH + "px";
    nle.setAttribute("aria-label", "타임라인");

    var body = document.createElement("div");
    body.className = "st-nle-body";

    // Fixed left track labels
    var headers = document.createElement("div");
    headers.className = "st-nle-headers";
    var hCorner = document.createElement("div");
    hCorner.className = "st-nle-h-ruler";
    var hVid = document.createElement("div");
    hVid.className = "st-nle-h-row video";
    hVid.textContent = "영상";
    var hAud = document.createElement("div");
    hAud.className = "st-nle-h-row audio";
    hAud.textContent = "오디오";
    var hOv = document.createElement("div");
    hOv.className = "st-nle-h-row overlay";
    hOv.textContent = "오버레이";
    headers.appendChild(hCorner);
    headers.appendChild(hVid);
    headers.appendChild(hAud);
    headers.appendChild(hOv);
    body.appendChild(headers);

    // Horizontally scrollable tracks area
    var scroll = document.createElement("div");
    scroll.className = "st-nle-scroll";
    scroll.id = "stNleScroll";
    nleRefs.scrollEl = scroll;
    scroll.addEventListener("wheel", function (ev) {
      if (!ev.ctrlKey && !ev.metaKey) return; // Plain wheel stays vertical scroll in Studio
      ev.preventDefault();
      if (!ev.deltaY) return;
      // Same zoom value and range as the Studio zoom slider.
      var factor = ev.deltaY < 0 ? 1.2 : 0.82;
      pxPerSec = Math.max(14, Math.min(120, pxPerSec * factor));
      var offsetX = ev.clientX - scroll.getBoundingClientRect().left;
      var anchorSec = (scroll.scrollLeft + offsetX) / Math.max(1, parseFloat(scroll.dataset.pxPerSec || "0") || 36);
      var vertical = [];
      for (var parent = scroll.parentElement; parent; parent = parent.parentElement) {
        vertical.push({ id: parent.id, top: parent.scrollTop });
      }
      var windowY = window.scrollY;
      render();
      var nextScroll = document.getElementById("stNleScroll");
      if (nextScroll) nextScroll.scrollLeft = Math.max(0, anchorSec * pxPerSec - offsetX);
      for (var i = 0; i < vertical.length; i++) {
        if (vertical[i].id) {
          var savedParent = document.getElementById(vertical[i].id);
          if (savedParent) savedParent.scrollTop = vertical[i].top;
        }
      }
      window.scrollTo(window.scrollX, windowY);
    }, { passive: false });
    scroll.dataset.pxPerSec = String(pxPerSec);

    var contentW = Math.max(760, Math.ceil((totalDur + 4) * pxPerSec));
    var frameTimeline = window.FrameTimeline.create({
      variant: "studio",
      trackCount: 4,
      deferredTracks: true,
      width: contentW,
      ruler: { id: "stNleRuler" },
      playhead: { id: "stNlePlayhead" },
      tracks: [
        { id: "stVideoTrackLane", name: "video" },
        { id: "stAudioTrackLane", name: "audio", testId: "studio-audio-track" },
        { id: "stOverlayTrackLane", name: "overlay", testId: "studio-overlay-track" },
        { id: "stBlurTrackLane", name: "blur" }
      ]
    });
    var canvas = frameTimeline.element;
    canvas.classList.add("st-nle-canvas");
    var ruler = frameTimeline.ruler;
    nleRefs.rulerEl = ruler;
    var maxSec = Math.max(1, contentW / pxPerSec);
    frameTimeline.renderRuler({
      viewStart: 0,
      viewDuration: maxSec,
      duration: maxSec,
      widthPx: contentW,
      fps: 30,
    });

    // v1.4.0: decouple pointer scrub UI (60fps) from actual video seek via RAF coalescing + filmstrip preview.
    var scrubPendingTime = null;
    var scrubRafId = 0;
    function flushPendingScrubSeek() {
      scrubRafId = 0;
      if (scrubPendingTime === null) return;
      var targetT = scrubPendingTime;
      scrubPendingTime = null;
      seekTimeline(targetT, { play: false, fromScrub: true });
    }
    var activeScrubRect = null;
    function scrubFromPointer(ev, immediate) {
      var rect = activeScrubRect || canvas.getBoundingClientRect();
      var x = Math.max(0, ev.clientX - rect.left);
      var t = Math.max(0, Math.min(totalDur, x / pxPerSec));
      playheadSec = t;
      updatePlayheadVisuals(t, totalDur);
      var hit = clipAtTimelineTime(t);
      if (hit) {
        applyLiveColorAndBlurPreview(hit.clip, hit.localEff);
        var actV = activeVideoEl();
        if (!hit.clip.is_photo && (!actV || actV.seeking || !isVideoTimeBuffered(actV, hit.srcSec))) {
          showStudioScrubPreview(hit);
        }
      }
      if (immediate) {
        if (scrubRafId) { cancelAnimationFrame(scrubRafId); scrubRafId = 0; }
        scrubPendingTime = null;
        seekTimeline(t, { play: false, fromScrub: true });
      } else {
        scrubPendingTime = t;
        if (!scrubRafId) {
          scrubRafId = requestAnimationFrame(flushPendingScrubSeek);
        }
      }
    }
    ruler.addEventListener("pointerdown", function (ev) {
      ev.preventDefault();
      if (isPlaying) stopPlayback();
      activeScrubRect = canvas.getBoundingClientRect();
      scrubFromPointer(ev, true);
      function onMove(mv) { scrubFromPointer(mv, false); }
      function onUp() {
        activeScrubRect = null;
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (scrubRafId) { cancelAnimationFrame(scrubRafId); scrubRafId = 0; }
        if (scrubPendingTime !== null) {
          var finalT = scrubPendingTime;
          scrubPendingTime = null;
          seekTimeline(finalT, { play: false, fromScrub: false });
        }
        hideStudioScrubPreview();
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    });


    // Single Continuous Red Vertical Playhead across all tracks
    var playhead = frameTimeline.playhead;
    frameTimeline.setPlayhead(playheadSec, { pxPerSec: pxPerSec });
    nleRefs.playheadEl = playhead;
    nleRefs.frameTimeline = frameTimeline;

    var snapGuide = document.createElement("div");
    snapGuide.className = "st-snap-guide";
    snapGuide.id = "stSnapGuide";
    snapGuide.hidden = true;
    canvas.appendChild(snapGuide);

    // Video Track: Flush, duration-proportional filmstrip blocks (ZERO gaps!)
    var vLane = frameTimeline.tracks[0];

    lay.items.forEach(function (it, i) {
      var c = it.clip;
      var isSel = selected.track === "video" && selected.uid === c.uid;
      var fsUrl = (!c.is_photo && c.media_id && window.VP_API && window.VP_API.mediaFilmstripUrl)
        ? window.VP_API.mediaFilmstripUrl(c.media_id)
        : c.thumb_url;
      var block = frameTimeline.createClip({
        className: "st-nle-clip" + (isSel ? " selected" : ""),
        filmstripUrl: fsUrl,
        isVideo: !c.is_photo
      });
      block.draggable = true;
      block.setAttribute("data-clip-uid", c.uid);
      block.style.left = (it.start * pxPerSec).toFixed(1) + "px";
      block.style.width = Math.max(36, it.dur * pxPerSec).toFixed(1) + "px";

      if (!c.is_photo && c.media_id) {
        var vWave = document.createElement("canvas");
        vWave.className = "st-wave-canvas video-subwave";
        vWave.width = Math.max(80, Math.min(480, Math.round(it.dur * pxPerSec)));
        vWave.height = 14;
        block.appendChild(vWave);
        fetchAndDrawWaveform(c.media_id, vWave, "rgba(255, 255, 255, 0.36)");
      }

      var meta = document.createElement("div");
      meta.className = "st-nle-clip-meta";
      var nm = document.createElement("span");
      nm.className = "st-nle-clip-title";
      nm.textContent = c.title;
      var durSpan = document.createElement("span");
      durSpan.className = "st-nle-clip-dur";
      var spTag = (Number(c.speed || 1) !== 1) ? (" · " + Number(c.speed).toFixed(1).replace(/.0$/, "") + "×") : "";
      var muteTag = c.muted ? " · 음소거" : "";
      durSpan.textContent = it.dur.toFixed(1) + "s" + spTag + muteTag;
      meta.appendChild(nm);
      meta.appendChild(durSpan);
      block.appendChild(meta);

      // Selected clip: draggable Left & Right Edge Trim Handles (live-seeks video player as you drag!)
      if (isSel && !c.is_photo) {
        ["left", "right"].forEach(function (edge) {
          var handle = frameTimeline.createTrimHandle(edge);
          handle.title = edge === "left" ? "드래그해 시작 지점 자르기" : "드래그해 끝 지점 자르기";
          handle.addEventListener("pointerdown", function (ev) {
            ev.stopPropagation();
            ev.preventDefault();
            if (isPlaying) stopPlayback();
            pushUndo();
            var startX = ev.clientX;
            var origIn = Number(c.in_sec) || 0;
            var origOut = Number(c.out_sec) || Number(c.duration_sec) || 1;
            var maxD = Number(c.duration_sec) || origOut;
            var speed = Math.max(0.2, Number(c.speed) || 1);
            function onMove(mv) {
              var dxSec = ((mv.clientX - startX) / pxPerSec) * speed;
              if (edge === "left") {
                c.in_sec = Number(Math.max(0, Math.min(origOut - 0.2, origIn + dxSec)).toFixed(2));
                var newDur = clipDuration(c);
                block.style.width = Math.max(36, newDur * pxPerSec).toFixed(1) + "px";
                durSpan.textContent = newDur.toFixed(1) + "s";
                // Live-seek preview to exact left trim frame!
                var vEl = activeVideoEl();
                if (vEl && Number.isFinite(c.in_sec)) {
                  try { vEl.currentTime = c.in_sec; } catch (_) {}
                }
              } else {
                c.out_sec = Number(Math.max(origIn + 0.2, Math.min(maxD, origOut + dxSec)).toFixed(2));
                var newDurR = clipDuration(c);
                block.style.width = Math.max(36, newDurR * pxPerSec).toFixed(1) + "px";
                durSpan.textContent = newDurR.toFixed(1) + "s";
                var vElR = activeVideoEl();
                if (vElR && Number.isFinite(c.out_sec)) {
                  try { vElR.currentTime = Math.max(c.in_sec, c.out_sec - 0.05); } catch (_) {}
                }
              }
            }
            function onUp() {
              window.removeEventListener("pointermove", onMove);
              window.removeEventListener("pointerup", onUp);
              persistDraft();
              schedulePrerenderSelected();
              render();
              seekTimeline(playheadSec, { play: false });
            }
            window.addEventListener("pointermove", onMove);
            window.addEventListener("pointerup", onUp);
          });
          block.appendChild(handle);
        });
      }

      block.addEventListener("click", function (ev) {
        ev.stopPropagation();
        selectClipItem("video", c.uid);
        if (playheadSec < it.start || playheadSec > it.end) {
          playheadSec = it.start;
        }
        render();
        seekTimeline(playheadSec, { play: false });
      });

      block.addEventListener("dragstart", function (ev) {
        dragState = { track: "video", uid: c.uid };
        block.classList.add("dragging");
        if (ev.dataTransfer) {
          ev.dataTransfer.effectAllowed = "move";
          ev.dataTransfer.setData("text/plain", c.uid);
        }
      });
      block.addEventListener("dragend", function () {
        dragState = null;
        block.classList.remove("dragging");
      });
      block.addEventListener("dragover", function (ev) {
        if (!dragState || dragState.uid === c.uid) return;
        ev.preventDefault();
        block.classList.add("drag-over");
      });
      block.addEventListener("dragleave", function () {
        block.classList.remove("drag-over");
      });
      block.addEventListener("drop", function (ev) {
        ev.preventDefault();
        block.classList.remove("drag-over");
        if (!dragState || dragState.uid === c.uid) return;
        var fromIdx = project.clips.findIndex(function (x) { return x.uid === dragState.uid; });
        var toIdx = project.clips.findIndex(function (x) { return x.uid === c.uid; });
        if (fromIdx >= 0 && toIdx >= 0 && fromIdx !== toIdx) {
          pushUndo();
          var moved = project.clips.splice(fromIdx, 1)[0];
          project.clips.splice(toIdx, 0, moved);
          persistDraft();
          render();
          seekTimeline(playheadSec, { play: false });
        }
      });

      vLane.appendChild(block);

      // Subtle 18px Transition Seam Hotspot between adjacent clips
      if (i < lay.items.length - 1) {
        var nextClip = lay.items[i + 1].clip;
        var seam = document.createElement("button");
        seam.type = "button";
        var seamFx = !!(c.transition && c.transition !== "cut");
        seam.className = "st-nle-seam" + (seamFx ? " active" : "");
        seam.style.left = (it.end * pxPerSec).toFixed(1) + "px";
        seam.setAttribute("aria-label", "전환 효과 선택");
        seam.title = "전환 효과 선택";
        seam.textContent = "◐";
        seam.addEventListener("click", function (ev) {
          ev.stopPropagation();
          openTransitionPopover(seam, "video", i);
        });
        vLane.appendChild(seam);
      }
    });
    // v1.2.1 Overlay Track Lane (Text & Image overlays). v1.2.1.3: blocks can be dragged
    // and trimmed, and their edges snap to every video clip boundary and the playhead.
    var ovLane = frameTimeline.tracks[2];
    (project.overlays || []).forEach(function (ov) {
      var stS = Math.max(0, Number(ov.start_sec) || 0);
      var enS = Math.max(stS + 0.5, Number(ov.end_sec) || (stS + 3));
      var ob = document.createElement("div");
      ob.className = "st-nle-ov-clip" + (selectedOverlayUid === ov.uid ? " selected" : "");
      ob.setAttribute("data-overlay-uid", ov.uid);
      ob.style.left = (stS * pxPerSec).toFixed(1) + "px";
      ob.style.width = Math.max(42, (enS - stS) * pxPerSec).toFixed(1) + "px";
      ob.textContent = (ov.kind === "image" ? "🖼 " : "T ") + (ov.kind === "image" ? (ov.title || "이미지") : (ov.text || "텍스트"));
      bindOverlayBlockDrag(ob, ov, stS, enS, canvas);
      ["left", "right"].forEach(function (edge) {
        var h = document.createElement("span");
        h.className = "st-ov-trim " + edge;
        h.setAttribute("data-ov-trim", edge);
        h.title = edge === "left" ? "드래그해 시작 시간 조절" : "드래그해 끝 시간 조절";
        bindOverlayBlockTrim(h, ob, ov, stS, enS, edge, canvas);
        ob.appendChild(h);
      });
      ovLane.appendChild(ob);
    });
    if (!project.overlays || !project.overlays.length) {
      var ovEmpty = document.createElement("button");
      ovEmpty.type = "button";
      ovEmpty.className = "st-nle-ov-empty";
      ovEmpty.setAttribute("data-testid", "studio-add-overlay");
      ovEmpty.textContent = "+ 오버레이 추가 (텍스트 · 이미지)";
      ovEmpty.addEventListener("click", function () { addTextOverlay("텍스트 오버레이"); });
      ovLane.appendChild(ovEmpty);
    }
    pendingOverlayLane = ovLane;

    // Empty video track: an intentional drop zone that opens the media picker window.
    if (!project.clips.length) {
      var vEmpty = document.createElement("button");
      vEmpty.type = "button";
      vEmpty.className = "st-nle-video-empty";
      vEmpty.id = "stVideoTrackEmpty";
      vEmpty.textContent = "+ 영상 · 사진 추가";
      vEmpty.addEventListener("click", function (ev) {
        ev.stopPropagation();
        openStudioPickerWindow("video");
      });
      vLane.appendChild(vEmpty);
    }

    // Tracks are appended in display order by the shared FrameTimeline.
    frameTimeline.appendTrack(0);

    // Audio Track aligned underneath Video Track
    var aLane = frameTimeline.tracks[1];
    var aCursor = 0;
    (project.audioClips || []).forEach(function (a) {
      var ad = audioClipDuration(a);
      var ab = document.createElement("div");
      var aSel = selected.track === "audio" && selected.uid === a.uid;
      ab.className = "st-nle-audio-clip" + (aSel ? " selected" : "");
      ab.setAttribute("data-audio-uid", a.uid);
      ab.style.left = (aCursor * pxPerSec).toFixed(1) + "px";
      ab.style.width = Math.max(36, ad * pxPerSec).toFixed(1) + "px";
      var aWave = document.createElement("canvas");
      aWave.className = "st-wave-canvas audio-wave";
      aWave.width = Math.max(80, Math.min(600, Math.round(ad * pxPerSec)));
      aWave.height = 24;
      ab.appendChild(aWave);
      var aLbl = document.createElement("span");
      aLbl.className = "st-audio-clip-label";
      aLbl.textContent = "♪ " + (a.title || "오디오") + " (" + ad.toFixed(1) + "s)";
      ab.appendChild(aLbl);
      if (a.media_id) fetchAndDrawWaveform(a.media_id, aWave, "rgba(96, 210, 255, 0.78)");
      ab.addEventListener("click", function (ev) {
        ev.stopPropagation();
        selectClipItem("audio", a.uid);
        render();
      });
      // v1.3.1: drag the left/right edges to trim or extend this audio clip.
      ["left", "right"].forEach(function (edge) {
        var h = document.createElement("span");
        h.className = "st-audio-trim " + edge;
        h.setAttribute("data-audio-trim", edge);
        h.title = edge === "left" ? "끌어서 시작 부분 조절" : "끌어서 길이 조절";
        bindAudioClipTrim(h, ab, a, aCursor, edge);
        ab.appendChild(h);
      });
      aLane.appendChild(ab);
      aCursor += ad;
    });
    if (!project.audioClips || !project.audioClips.length) {
      var aEmpty = document.createElement("button");
      aEmpty.type = "button";
      aEmpty.className = "st-nle-audio-empty";
      aEmpty.textContent = "+ 배경 음악 추가";
      aEmpty.addEventListener("click", function () { openStudioPickerWindow("audio"); });
      aLane.appendChild(aEmpty);
    }
    frameTimeline.appendTrack(1);
    if (pendingOverlayLane) frameTimeline.appendTrack(2);
    pendingOverlayLane = null;

    // v1.6.0 F047: Dedicated Blur Timeline Track mapped to clip.timed_blurs
    var blurLane = frameTimeline.tracks[3];
    blurLane.setAttribute("data-testid", "studio-blur-track");
    var blurCount = 0;
    lay.items.forEach(function (it) {
      var c = it.clip;
      if (!c || c.is_photo || !Array.isArray(c.timed_blurs) || !c.timed_blurs.length) return;
      var cIn = Number(c.in_sec) || 0;
      var cOut = Number(c.out_sec) || Number(c.duration_sec) || 1;
      var spd = Math.max(0.25, Number(c.speed) || 1);
      c.timed_blurs.forEach(function (tb, tbIdx) {
        blurCount++;
        var bStart = Math.max(cIn, Number(tb.start) || cIn);
        var bEnd = Math.min(cOut, Math.max(bStart + 0.2, Number(tb.end) || (bStart + 1)));
        var tlStart = it.start + Math.max(0, (bStart - cIn) / spd);
        var tlEnd = it.start + Math.max(0.2, (bEnd - cIn) / spd);
        var bb = document.createElement("div");
        bb.className = "st-nle-blur-clip";
        bb.setAttribute("data-testid", "studio-blur-block");
        bb.style.left = (tlStart * pxPerSec).toFixed(1) + "px";
        bb.style.width = Math.max(42, (tlEnd - tlStart) * pxPerSec).toFixed(1) + "px";
        bb.textContent = "블러 #" + (tbIdx + 1) + " (" + (bEnd - bStart).toFixed(1) + "s)";
        bb.title = "드래그하여 블러 구간 이동 · 클릭해 클립 선택";
        bb.addEventListener("pointerdown", function (ev) {
          if (ev.target && ev.target.classList && ev.target.classList.contains("st-ov-trim")) return;
          ev.stopPropagation();
          selectClipItem("video", c.uid);
          var startX = ev.clientX;
          var origS = bStart;
          var origE = bEnd;
          var span = origE - origS;
          var moved = false;
          function onMove(mv) {
            var dx = mv.clientX - startX;
            if (Math.abs(dx) > 3) moved = true;
            if (!moved) return;
            var dt = (dx / pxPerSec) * spd;
            var ns = Math.max(cIn, Math.min(cOut - span, origS + dt));
            tb.start = Number(ns.toFixed(2));
            tb.end = Number((ns + span).toFixed(2));
            var nTl = it.start + (tb.start - cIn) / spd;
            bb.style.left = (nTl * pxPerSec).toFixed(1) + "px";
          }
          function onUp() {
            window.removeEventListener("pointermove", onMove);
            window.removeEventListener("pointerup", onUp);
            if (moved) { pushUndo("블러 구간 이동"); persistDraft(); render(); }
          }
          window.addEventListener("pointermove", onMove);
          window.addEventListener("pointerup", onUp);
        });
        ["left", "right"].forEach(function (edge) {
          var h = document.createElement("span");
          h.className = "st-ov-trim " + edge;
          h.addEventListener("pointerdown", function (ev) {
            ev.stopPropagation();
            var startX = ev.clientX;
            var origS = bStart;
            var origE = bEnd;
            function onMove(mv) {
              var dt = ((mv.clientX - startX) / pxPerSec) * spd;
              if (edge === "left") tb.start = Number(Math.max(cIn, Math.min(origE - 0.2, origS + dt)).toFixed(2));
              else tb.end = Number(Math.min(cOut, Math.max(origS + 0.2, origE + dt)).toFixed(2));
              var nTlS = it.start + (tb.start - cIn) / spd;
              var nTlE = it.start + (tb.end - cIn) / spd;
              bb.style.left = (nTlS * pxPerSec).toFixed(1) + "px";
              bb.style.width = Math.max(42, (nTlE - nTlS) * pxPerSec).toFixed(1) + "px";
            }
            function onUp() {
              window.removeEventListener("pointermove", onMove);
              window.removeEventListener("pointerup", onUp);
              pushUndo("블러 구간 조절"); persistDraft(); render();
            }
            window.addEventListener("pointermove", onMove);
            window.addEventListener("pointerup", onUp);
          });
          bb.appendChild(h);
        });
        blurLane.appendChild(bb);
      });
    });
    if (!blurCount) {
      var blurEmpty = document.createElement("button");
      blurEmpty.type = "button";
      blurEmpty.className = "st-nle-ov-empty";
      blurEmpty.setAttribute("data-testid", "studio-add-blur");
      blurEmpty.textContent = "+ 구간 블러 추가";
      blurEmpty.addEventListener("click", function () {
        var targetClip = getSelectedVideoClip() || (project.clips && project.clips.find(function (x) { return !x.is_photo; }));
        if (!targetClip) { toast("블러를 적용할 영상 클립이 없습니다", true); return; }
        if (!Array.isArray(targetClip.timed_blurs)) targetClip.timed_blurs = [];
        if (targetClip.timed_blurs.length >= 20) return;
        var cIn = Number(targetClip.in_sec) || 0;
        var cOut = Number(targetClip.out_sec) || Number(targetClip.duration_sec) || 3;
        var s = cIn;
        var e = Math.min(cOut, Math.max(cIn + 0.5, cIn + Math.min(3, (cOut - cIn) * 0.5)));
        targetClip.timed_blurs.push({ start: Number(s.toFixed(2)), end: Number(e.toFixed(2)), x: 0.35, y: 0.35, w: 0.3, h: 0.3, strength: 16, mode: "blur" });
        pushUndo("구간 블러 추가"); persistDraft(); render();
      });
      blurLane.appendChild(blurEmpty);
    }
    frameTimeline.appendTrack(3);

    scroll.appendChild(canvas);
    body.appendChild(scroll);
    nle.appendChild(body);
    shell.appendChild(nle);

    shell.appendChild(buildLayerInspector());

    // 4. Sleek Bottom Icon Toolbar with floating macOS/iOS 2026 popovers opening ABOVE each button
    var bar = document.createElement("div");
    bar.className = "st-nle-toolbar";
    bar.id = "stNleToolbar";

    var selClip = getSelectedVideoClip();
    var left = document.createElement("div");
    left.className = "st-nle-tb-group";

    // Split at playhead (X)
    var splitBtn = document.createElement("button");
    splitBtn.type = "button";
    splitBtn.id = "stSplitBtn";
    splitBtn.className = "st-nle-tb-btn";
    splitBtn.title = "재생 헤드에서 나누기 (X)";
    splitBtn.textContent = "✂ 나누기";
    splitBtn.disabled = !project.clips.length;
    splitBtn.addEventListener("click", function () {
      closePopover();
      splitSelectedClip();
      schedulePrerenderSelected();
    });
    left.appendChild(splitBtn);

    // Magnetic Snap toggle (M)
    var snapBtn = document.createElement("button");
    snapBtn.type = "button";
    snapBtn.id = "stSnapToggleBtn";
    snapBtn.className = "st-nle-tb-btn" + (project.magneticSnap !== false ? " active" : "");
    snapBtn.setAttribute("aria-pressed", project.magneticSnap !== false ? "true" : "false");
    snapBtn.title = "자석 스냅 켜기/끄기 (M)";
    snapBtn.textContent = "🧲 스냅";
    snapBtn.addEventListener("click", function () {
      project.magneticSnap = project.magneticSnap === false;
      persistDraft();
      render();
      toast(project.magneticSnap ? "자석 스냅 켜짐" : "자석 스냅 꺼짐");
    });
    left.appendChild(snapBtn);

    // Color Grading anchored floating glass popover
    var colorBtn = document.createElement("button");
    colorBtn.type = "button";
    colorBtn.id = "stColorBtn";
    colorBtn.className = "st-nle-tb-btn" + (selClip && stHasColor(selClip.color) ? " active" : "");
    colorBtn.title = "클립 색보정 (밝기 · 대비 · 채도 · 색온도)";
    colorBtn.textContent = "◐ 색보정";
    colorBtn.disabled = !selClip;
    colorBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!selClip) return;
      openAbovePopover(colorBtn, "color", function (pop) {
        pop.id = "stColorPopover";
        if (!selClip.color) selClip.color = { brightness: 0, contrast: 0, saturation: 1, temperature: 0, preset: "original" };
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "클립 색보정";
        pop.appendChild(hdr);

        var pRow = document.createElement("div");
        pRow.className = "st-pop-presets";
        [
          ["original", "원본"],
          ["vivid", "선명하게"],
          ["warm", "따뜻하게"],
          ["cinematic", "시네마틱"],
          ["bw", "흑백"],
        ].forEach(function (pair) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "st-pop-chip" + ((selClip.color.preset || "original") === pair[0] ? " active" : "");
          b.textContent = pair[1];
          b.addEventListener("click", function () {
            pushUndo();
            var v = ST_COLOR_PRESETS[pair[0]] || ST_COLOR_PRESETS.original;
            selClip.color = { brightness: v.brightness, contrast: v.contrast, saturation: v.saturation, temperature: v.temperature, preset: pair[0] };
            persistDraft();
            applyLiveColorAndBlurPreview(selClip, playheadSec);
            closePopover();
            render();
          });
          pRow.appendChild(b);
        });
        pop.appendChild(pRow);

        [
          ["밝기", "brightness", -1, 1, 0.02],
          ["대비", "contrast", -1, 1, 0.02],
          ["채도", "saturation", 0, 2, 0.02],
          ["색온도", "temperature", -1, 1, 0.02],
        ].forEach(function (cfg) {
          var r = document.createElement("div");
          r.className = "st-pop-slider-row";
          var lb = document.createElement("span");
          lb.className = "st-pop-sl-lbl";
          lb.textContent = cfg[0];
          var inp = document.createElement("input");
          inp.type = "range";
          inp.min = String(cfg[2]);
          inp.max = String(cfg[3]);
          inp.step = String(cfg[4]);
          inp.value = String(selClip.color[cfg[1]] !== undefined ? selClip.color[cfg[1]] : (cfg[1] === "saturation" ? 1 : 0));
          var val = document.createElement("span");
          val.className = "st-pop-sl-val";
          val.textContent = cfg[1] === "saturation" ? Math.round(Number(inp.value) * 100) + "%" : String(Math.round(Number(inp.value) * 100));
          inp.addEventListener("input", function () {
            selClip.color[cfg[1]] = Number(inp.value) || 0;
            selClip.color.preset = "original";
            val.textContent = cfg[1] === "saturation" ? Math.round(Number(inp.value) * 100) + "%" : String(Math.round(Number(inp.value) * 100));
            applyLiveColorAndBlurPreview(selClip, playheadSec);
          });
          inp.addEventListener("change", function () { persistDraft(); });
          r.appendChild(lb);
          r.appendChild(inp);
          r.appendChild(val);
          pop.appendChild(r);
        });
        var applyAllColorBtn = document.createElement("button");
        applyAllColorBtn.type = "button";
        applyAllColorBtn.className = "st-pop-chip";
        applyAllColorBtn.setAttribute("data-testid", "st-color-apply-all");
        applyAllColorBtn.style.marginTop = "8px";
        applyAllColorBtn.style.width = "100%";
        applyAllColorBtn.textContent = "모든 클립에 색보정 적용 (" + project.clips.length + "개)";
        applyAllColorBtn.addEventListener("click", function () {
          pushUndo();
          var snapshot = JSON.parse(JSON.stringify(selClip.color || {}));
          project.clips.forEach(function (c) { c.color = JSON.parse(JSON.stringify(snapshot)); });
          persistDraft();
          toast("모든 클립(" + project.clips.length + "개)에 색보정을 적용했습니다");
          render();
        });
        pop.appendChild(applyAllColorBtn);
      });
    });
    left.appendChild(colorBtn);

    // Timed Video Blur / Mosaic anchored floating glass popover
    var tbBtn = document.createElement("button");
    tbBtn.type = "button";
    tbBtn.id = "stTimedBlurBtn";
    tbBtn.className = "st-nle-tb-btn" + (selClip && Array.isArray(selClip.timed_blurs) && selClip.timed_blurs.length ? " active" : "");
    tbBtn.title = "영상 구간 사각형 블러 · 모자이크";
    tbBtn.textContent = "▦ 구간 블러";
    tbBtn.disabled = !selClip;
    tbBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!selClip) return;
      openAbovePopover(tbBtn, "timed-blur", function (pop) {
        pop.id = "stTimedBlurPopover";
        if (!Array.isArray(selClip.timed_blurs)) selClip.timed_blurs = [];
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "구간 블러 · 모자이크";
        pop.appendChild(hdr);

        var addRow = document.createElement("div");
        addRow.className = "st-pop-presets";
        var addBlurB = document.createElement("button");
        addBlurB.type = "button";
        addBlurB.id = "stAddTimedBlurBtn";
        addBlurB.className = "st-pop-chip active";
        addBlurB.textContent = "+ 블러 구간 추가";
        addBlurB.addEventListener("click", function () {
          if (selClip.timed_blurs.length >= 20) return;
          pushUndo();
          var dur = clipDuration(selClip);
          selClip.timed_blurs.push({
            start: 0,
            end: Number(Math.min(dur, 3).toFixed(2)),
            x: 0.25, y: 0.25, w: 0.4, h: 0.35,
            strength: 18, mode: "blur",
          });
          persistDraft();
          applyLiveColorAndBlurPreview(selClip, playheadSec);
          closePopover();
          render();
        });
        var addMosB = document.createElement("button");
        addMosB.type = "button";
        addMosB.id = "stAddTimedMosaicBtn";
        addMosB.className = "st-pop-chip";
        addMosB.textContent = "+ 모자이크 추가";
        addMosB.addEventListener("click", function () {
          if (selClip.timed_blurs.length >= 20) return;
          pushUndo();
          var dur = clipDuration(selClip);
          selClip.timed_blurs.push({
            start: 0,
            end: Number(Math.min(dur, 3).toFixed(2)),
            x: 0.3, y: 0.3, w: 0.35, h: 0.3,
            strength: 16, mode: "mosaic",
          });
          persistDraft();
          applyLiveColorAndBlurPreview(selClip, playheadSec);
          closePopover();
          render();
        });
        addRow.appendChild(addBlurB);
        addRow.appendChild(addMosB);
        pop.appendChild(addRow);

        var listBox = document.createElement("div");
        listBox.className = "st-tb-list";
        if (!selClip.timed_blurs.length) {
          var emp = document.createElement("div");
          emp.className = "st-pop-note";
          emp.textContent = "얼굴·번호판 등을 가릴 시간 구간과 영역을 추가하세요.";
          listBox.appendChild(emp);
        } else {
          selClip.timed_blurs.forEach(function (tb, idx) {
            var item = document.createElement("div");
            item.className = "st-tb-item";
            var info = document.createElement("span");
            info.textContent = (tb.mode === "mosaic" ? "모자이크" : "블러") + " " + Number(tb.start).toFixed(1) + "s–" + Number(tb.end).toFixed(1) + "s (강도 " + tb.strength + ")";
            var del = document.createElement("button");
            del.type = "button";
            del.className = "st-pop-clear-btn";
            del.textContent = "삭제";
            del.addEventListener("click", function () {
              pushUndo();
              selClip.timed_blurs.splice(idx, 1);
              persistDraft();
              applyLiveColorAndBlurPreview(selClip, playheadSec);
              closePopover();
              render();
            });
            item.appendChild(info);
            item.appendChild(del);
            listBox.appendChild(item);
          });
        }
        pop.appendChild(listBox);
      });
    });
    left.appendChild(tbBtn);

    // Speed popover button (0.2x .. 4.0x with slider + clickable number -> inline numeric input)
    var spBtn = document.createElement("button");
    spBtn.type = "button";
    spBtn.id = "stSpeedPopBtn";
    spBtn.className = "st-nle-tb-btn";
    var curSp = selClip ? Number(selClip.speed || 1) : 1;
    spBtn.textContent = curSp.toFixed(1).replace(/\.0$/, "") + "×";
    spBtn.title = "재생 속도 (0.2× ~ 4.0×)";
    spBtn.disabled = !selClip || selClip.is_photo;
    spBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!selClip) return;
      openAbovePopover(spBtn, "speed", function (pop) {
        pop.id = "stNlePopover";
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        var lbl = document.createElement("span");
        lbl.textContent = "재생 속도";
        var valWrap = document.createElement("span");
        var valBtn = document.createElement("button");
        valBtn.type = "button";
        valBtn.id = "stSpeedValBtn";
        valBtn.className = "st-pop-val-btn";
        valBtn.title = "클릭해 숫자 직접 입력";
        valBtn.textContent = Number(selClip.speed || 1).toFixed(1) + "×";

        function applySpeed(nextSp) {
          var clamped = Math.max(0.2, Math.min(4.0, Math.round(nextSp * 10) / 10));
          pushUndo();
          selClip.speed = clamped;
          valBtn.textContent = clamped.toFixed(1) + "×";
          slider.value = String(clamped);
          spBtn.textContent = clamped.toFixed(1).replace(/\.0$/, "") + "×";
          persistDraft();
          schedulePrerenderSelected();
          render();
          seekTimeline(playheadSec, { play: false });
        }

        valBtn.addEventListener("click", function (e2) {
          e2.stopPropagation();
          var inp = document.createElement("input");
          inp.type = "number";
          inp.id = "stSpeedNumInput";
          inp.className = "st-pop-num-input";
          inp.min = "0.2";
          inp.max = "4.0";
          inp.step = "0.1";
          inp.value = String(Number(selClip.speed || 1).toFixed(1));
          valWrap.innerHTML = "";
          valWrap.appendChild(inp);
          inp.focus();
          inp.select();
          var committed = false;
          function commit() {
            if (committed) return;
            committed = true;
            var v = parseFloat(inp.value);
            if (Number.isFinite(v)) applySpeed(v);
            else { valWrap.innerHTML = ""; valWrap.appendChild(valBtn); }
          }
          inp.addEventListener("keydown", function (ke) {
            if (ke.key === "Enter") { ke.preventDefault(); commit(); }
            if (ke.key === "Escape") { committed = true; valWrap.innerHTML = ""; valWrap.appendChild(valBtn); }
          });
          inp.addEventListener("blur", commit);
        });

        valWrap.appendChild(valBtn);
        hdr.appendChild(lbl);
        hdr.appendChild(valWrap);
        pop.appendChild(hdr);

        var slider = document.createElement("input");
        slider.type = "range";
        slider.className = "st-pop-slider";
        slider.min = "0.2";
        slider.max = "4.0";
        slider.step = "0.1";
        slider.value = String(Number(selClip.speed || 1));
        slider.addEventListener("input", function () {
          var v = parseFloat(slider.value);
          valBtn.textContent = v.toFixed(1) + "×";
          spBtn.textContent = v.toFixed(1).replace(/\.0$/, "") + "×";
        });
        slider.addEventListener("change", function () { applySpeed(parseFloat(slider.value)); });
        pop.appendChild(slider);

        var presets = document.createElement("div");
        presets.className = "st-pop-presets";
        [0.2, 0.5, 1.0, 1.5, 2.0, 4.0].forEach(function (pv) {
          var pb = document.createElement("button");
          pb.type = "button";
          pb.className = "st-pop-chip" + (Math.abs((selClip.speed || 1) - pv) < 0.05 ? " active" : "");
          pb.textContent = pv + "×";
          pb.addEventListener("click", function () { applySpeed(pv); });
          presets.appendChild(pb);
        });
        pop.appendChild(presets);
      });
    });
    left.appendChild(spBtn);

    // 1-click Mute/Unmute toggle
    var muteBtn = document.createElement("button");
    muteBtn.type = "button";
    muteBtn.id = "stSoundToggleBtn";
    muteBtn.className = "st-nle-tb-btn" + (selClip && selClip.muted ? " active" : "");
    muteBtn.title = selClip && selClip.muted ? "소리 켜기" : "음소거";
    muteBtn.textContent = selClip && selClip.muted ? "🔇" : "🔊";
    muteBtn.disabled = !selClip || selClip.is_photo;
    muteBtn.addEventListener("click", function () {
      if (!selClip) return;
      pushUndo();
      selClip.muted = !selClip.muted;
      persistDraft();
      schedulePrerenderSelected();
      render();
      seekTimeline(playheadSec, { play: false });
    });
    left.appendChild(muteBtn);

    var audToolsBtn = document.createElement("button");
    audToolsBtn.type = "button";
    audToolsBtn.id = "stAudioToolsBtn";
    audToolsBtn.setAttribute("data-testid", "st-audio-tools-btn");
    audToolsBtn.className = "st-nle-tb-btn" + ((project.bgmDucking || project.audioCleanup) ? " active" : "");
    audToolsBtn.textContent = "🎚 소리";
    audToolsBtn.title = "배경음 자동 줄이기 · 소리 정리 · 침묵 자동 자르기";
    audToolsBtn.disabled = !project.clips.length;
    audToolsBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openAbovePopover(audToolsBtn, "audio-tools", function (pop) {
        pop.id = "stNlePopover";
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "소리 도구";
        pop.appendChild(hdr);

        function makeToggle(label, checked, testId, onChange) {
          var row = document.createElement("label");
          row.className = "st-pop-opt-row";
          row.style.cursor = "pointer";
          var sp = document.createElement("span");
          sp.className = "st-pop-opt-lbl";
          sp.style.color = "#e5e7eb";
          sp.textContent = label;
          var cb = document.createElement("input");
          cb.type = "checkbox";
          cb.checked = !!checked;
          cb.setAttribute("data-testid", testId);
          cb.addEventListener("change", function () { onChange(cb.checked); });
          row.appendChild(sp);
          row.appendChild(cb);
          return row;
        }

        pop.appendChild(makeToggle("말할 때 배경음 자동 줄이기", !!project.bgmDucking, "st-bgm-ducking-toggle", function (v) {
          pushUndo();
          project.bgmDucking = v;
          persistDraft();
          audToolsBtn.classList.toggle("active", !!(project.bgmDucking || project.audioCleanup));
        }));
        pop.appendChild(makeToggle("소리 정리 (잡음 제거 · 볼륨 맞춤)", !!project.audioCleanup, "st-audio-cleanup-toggle", function (v) {
          pushUndo();
          project.audioCleanup = v;
          persistDraft();
          audToolsBtn.classList.toggle("active", !!(project.bgmDucking || project.audioCleanup));
        }));

        var sep = document.createElement("div");
        sep.style.cssText = "height:1px;background:rgba(255,255,255,0.1);margin:8px 0;";
        pop.appendChild(sep);

        var silBox = document.createElement("div");
        var silBtn = document.createElement("button");
        silBtn.type = "button";
        silBtn.className = "st-pop-chip";
        silBtn.style.width = "100%";
        silBtn.setAttribute("data-testid", "st-detect-silence-btn");
        silBtn.textContent = "침묵 자동 찾기 (긴 무음 구간 감지)";
        silBtn.disabled = !selClip || selClip.is_photo;
        var silResults = document.createElement("div");
        silResults.style.marginTop = "6px";
        silBtn.addEventListener("click", async function () {
          if (!selClip || selClip.is_photo) return;
          silBtn.disabled = true;
          silBtn.textContent = "침묵 분석 중...";
          silResults.innerHTML = "";
          try {
            var api = window.VP_API || window.VaultPlayAPI;
            var csrf = (api && api.getCsrfToken) ? api.getCsrfToken() : "";
            var resp = await fetch("/api/studio/detect-silence", {
              method: "POST",
              credentials: "same-origin",
              headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
              body: JSON.stringify({
                media_id: selClip.media_id,
                noise_db: -32,
                min_duration: 0.6,
                in_sec: Number(selClip.in_sec || 0),
                out_sec: selClip.out_sec ? Number(selClip.out_sec) : null,
              }),
            });
            var initData = await resp.json().catch(function () { return {}; });
            if (!resp.ok) throw new Error(initData.detail || "침묵 감지에 실패했습니다");
            var data = initData;
            if (initData.status === "running" && initData.job_id) {
              var jid = initData.job_id;
              data = await new Promise(function (resolve, reject) {
                var done = false;
                var unsub = null;
                var timer = setTimeout(async function () {
                  if (done) return;
                  try {
                    var r2 = await fetch("/api/studio/detect-silence/" + encodeURIComponent(jid), { credentials: "same-origin" });
                    var d2 = await r2.json().catch(function () { return {}; });
                    if (!done && d2 && d2.status && d2.status !== "running") {
                      done = true;
                      if (unsub) unsub();
                      resolve(d2);
                      return;
                    }
                  } catch (_e) {}
                  if (!done) {
                    done = true;
                    if (unsub) unsub();
                    reject(new Error("침묵 감지 시간 초과"));
                  }
                }, 25000);
                if (window.VP_EVENTS && typeof window.VP_EVENTS.subscribe === "function") {
                  unsub = window.VP_EVENTS.subscribe(function (ev) {
                    if (done || !ev) return;
                    var list = Array.isArray(ev.events) ? ev.events : [ev];
                    for (var k = 0; k < list.length; k++) {
                      var item = list[k];
                      if (item && item.type === "studio_silence_done" && item.entity_id === jid) {
                        done = true;
                        clearTimeout(timer);
                        if (unsub) unsub();
                        resolve(item.result || {});
                        return;
                      }
                    }
                  });
                }
                // Check once after 600ms in case job finished before SSE subscription attached
                setTimeout(async function () {
                  if (done) return;
                  try {
                    var r1 = await fetch("/api/studio/detect-silence/" + encodeURIComponent(jid), { credentials: "same-origin" });
                    var d1 = await r1.json().catch(function () { return {}; });
                    if (!done && d1 && d1.status && d1.status !== "running") {
                      done = true;
                      clearTimeout(timer);
                      if (unsub) unsub();
                      resolve(d1);
                    }
                  } catch (_e) {}
                }, 600);
              });
              if (data.status === "error" || data.ok === false) {
                throw new Error(data.error || "침묵 감지에 실패했습니다");
              }
            }
            var ivs = Array.isArray(data.intervals) ? data.intervals : [];
            if (!ivs.length) {
              var emp = document.createElement("div");
              emp.className = "st-pop-note";
              emp.textContent = "자를 만한 긴 침묵 구간이 없습니다.";
              silResults.appendChild(emp);
            } else {
              var summary = document.createElement("div");
              summary.className = "st-pop-note";
              summary.setAttribute("data-testid", "st-silence-summary");
              summary.textContent = "침묵 " + ivs.length + "곳 발견 · 총 " + Number(data.total_saved_sec || 0).toFixed(1) + "초 절약";
              silResults.appendChild(summary);
              var applyBtn = document.createElement("button");
              applyBtn.type = "button";
              applyBtn.className = "st-pop-chip active";
              applyBtn.style.width = "100%";
              applyBtn.style.marginTop = "6px";
              applyBtn.setAttribute("data-testid", "st-apply-silence-cuts-btn");
              applyBtn.textContent = "침묵 " + ivs.length + "곳 자르기 적용";
              applyBtn.addEventListener("click", function () {
                pushUndo();
                var maxCuts = Number(data.max_cuts) || 20;
                var existing = Array.isArray(selClip.cut_ranges) ? selClip.cut_ranges.slice() : [];
                ivs.forEach(function (iv) {
                  if (existing.length < maxCuts) existing.push({ start: iv.start, end: iv.end });
                });
                selClip.cut_ranges = existing;
                persistDraft();
                closePopover();
                render();
                toast("침묵 " + ivs.length + "곳을 잘라냈습니다");
              });
              silResults.appendChild(applyBtn);
            }
          } catch (err) {
            var eDiv = document.createElement("div");
            eDiv.className = "st-pop-note";
            eDiv.textContent = (err && err.message) || "침묵 감지 오류";
            silResults.appendChild(eDiv);
          } finally {
            silBtn.disabled = false;
            silBtn.textContent = "침묵 다시 찾기";
          }
        });
        silBox.appendChild(silBtn);
        silBox.appendChild(silResults);
        pop.appendChild(silBox);
      });
    });
    left.appendChild(audToolsBtn);

    // v1.2.1.3 "T 텍스트": adds a real text overlay on the overlay layer (preview + overlay
    // track), selects it, and opens its editor so the text can be typed and dragged right away.
    var subBtn = document.createElement("button");
    subBtn.type = "button";
    subBtn.id = "stSubPopBtn";
    subBtn.className = "st-nle-tb-btn" + ((project.overlays || []).some(function (o) { return o.kind === "text"; }) ? " active" : "");
    subBtn.textContent = "T 텍스트";
    subBtn.title = "텍스트 오버레이 추가";
    subBtn.disabled = !project.clips.length;
    subBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!project.clips.length) return;
      closePopover();
      var ov = addTextOverlay("텍스트 오버레이");
      var anchor = document.getElementById("stSubPopBtn") || subBtn;
      openOverlayInspectorPopover(anchor, ov.uid, true);
    });
    left.appendChild(subBtn);

    // Item #4: FullQuickEdit Transform Popover inside Studio (Rotate, Flip H/V, Crop Presets)
    var xfBtn = document.createElement("button");
    xfBtn.type = "button";
    xfBtn.id = "stTransformPopBtn";
    var hasXf = selClip && (selClip.rotate || selClip.flip_h || selClip.flip_v || selClip.crop);
    xfBtn.className = "st-nle-tb-btn" + (hasXf ? " active" : "");
    xfBtn.textContent = "⟳ 변형";
    xfBtn.title = "회전 · 반전 · 크롭 (FullQuickEdit)";
    xfBtn.disabled = !selClip;
    xfBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (!selClip) return;
      openAbovePopover(xfBtn, "transform", function (pop) {
        pop.id = "stNlePopover";
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        var t = document.createElement("span");
        t.textContent = "변형 (회전 · 반전 · 크롭)";
        var rst = document.createElement("button");
        rst.type = "button";
        rst.className = "st-pop-clear-btn";
        rst.textContent = "초기화";
        rst.addEventListener("click", function () {
          pushUndo();
          selClip.rotate = 0;
          selClip.flip_h = false;
          selClip.flip_v = false;
          selClip.crop = null;
          persistDraft();
          schedulePrerenderSelected();
          render();
        });
        hdr.appendChild(t);
        hdr.appendChild(rst);
        pop.appendChild(hdr);

        var row1 = document.createElement("div");
        row1.className = "st-pop-presets";
        var rotB = document.createElement("button");
        rotB.type = "button";
        rotB.id = "stXfRotateBtn";
        rotB.className = "st-pop-chip" + (selClip.rotate ? " active" : "");
        rotB.textContent = "90° 회전 (" + (selClip.rotate || 0) + "°)";
        rotB.addEventListener("click", function () {
          pushUndo();
          selClip.rotate = ((Number(selClip.rotate) || 0) + 90) % 360;
          ensurePlayheadOnClip(selClip);
          persistDraft();
          schedulePrerenderSelected();
          render();
        });
        var fhB = document.createElement("button");
        fhB.type = "button";
        fhB.id = "stXfFlipHBtn";
        fhB.className = "st-pop-chip" + (selClip.flip_h ? " active" : "");
        fhB.textContent = "좌우 반전";
        fhB.addEventListener("click", function () {
          pushUndo();
          selClip.flip_h = !selClip.flip_h;
          ensurePlayheadOnClip(selClip);
          persistDraft();
          schedulePrerenderSelected();
          render();
        });
        var fvB = document.createElement("button");
        fvB.type = "button";
        fvB.id = "stXfFlipVBtn";
        fvB.className = "st-pop-chip" + (selClip.flip_v ? " active" : "");
        fvB.textContent = "상하 반전";
        fvB.addEventListener("click", function () {
          pushUndo();
          selClip.flip_v = !selClip.flip_v;
          ensurePlayheadOnClip(selClip);
          persistDraft();
          schedulePrerenderSelected();
          render();
        });
        row1.appendChild(rotB);
        row1.appendChild(fhB);
        row1.appendChild(fvB);
        pop.appendChild(row1);

        var cLbl = document.createElement("div");
        cLbl.className = "st-pop-opt-lbl";
        cLbl.style.marginTop = "8px";
        cLbl.textContent = "크롭 비율";
        pop.appendChild(cLbl);

        var row2 = document.createElement("div");
        row2.className = "st-pop-presets";
        [
          { id: "orig", label: "원본", crop: null },
          { id: "16:9", label: "16:9", crop: { x: 0, y: 0.125, w: 1, h: 0.75 } },
          { id: "9:16", label: "9:16", crop: { x: 0.34, y: 0, w: 0.32, h: 1 } },
          { id: "1:1", label: "1:1", crop: { x: 0.22, y: 0, w: 0.56, h: 1 } },
          { id: "4:3", label: "4:3", crop: { x: 0.125, y: 0, w: 0.75, h: 1 } },
        ].forEach(function (pr) {
          var cb = document.createElement("button");
          cb.type = "button";
          cb.className = "st-pop-chip" + ((pr.crop === null && !selClip.crop) || (selClip.crop && selClip.cropPreset === pr.id) ? " active" : "");
          cb.textContent = pr.label;
          cb.addEventListener("click", function () {
            pushUndo();
            selClip.crop = pr.crop ? Object.assign({}, pr.crop) : null;
            selClip.cropPreset = pr.id;
            ensurePlayheadOnClip(selClip);
            persistDraft();
            schedulePrerenderSelected();
            render();
          });
          row2.appendChild(cb);
        });
        pop.appendChild(row2);

        var kbRow = document.createElement("label");
        kbRow.className = "st-pop-opt-row";
        kbRow.style.cursor = "pointer";
        kbRow.style.marginTop = "8px";
        var kbLbl = document.createElement("span");
        kbLbl.className = "st-pop-opt-lbl";
        kbLbl.style.color = "#e5e7eb";
        kbLbl.textContent = "사진 천천히 확대 (Ken Burns)";
        var kbCb = document.createElement("input");
        kbCb.type = "checkbox";
        kbCb.checked = !!selClip.gentle_zoom;
        kbCb.setAttribute("data-testid", "st-gentle-zoom-toggle");
        kbCb.addEventListener("change", function () {
          pushUndo();
          selClip.gentle_zoom = kbCb.checked;
          persistDraft();
          if (nleRefs.stageFrame) applyClipTransformLive(selClip, nleRefs.stageFrame);
        });
        kbRow.appendChild(kbLbl);
        kbRow.appendChild(kbCb);
        pop.appendChild(kbRow);

        var frLbl = document.createElement("div");
        frLbl.className = "st-pop-opt-lbl";
        frLbl.style.marginTop = "8px";
        frLbl.textContent = "장면 · 정지 화면";
        pop.appendChild(frLbl);
        var frRow = document.createElement("div");
        frRow.className = "st-pop-presets";
        var freezeBtn = document.createElement("button");
        freezeBtn.type = "button";
        freezeBtn.className = "st-pop-chip";
        freezeBtn.setAttribute("data-testid", "st-freeze-frame-btn");
        freezeBtn.textContent = "정지 화면 삽입 (3초)";
        freezeBtn.disabled = !!selClip.is_photo;
        freezeBtn.addEventListener("click", function () { closePopover(); extractCurrentFrameToLibrary(3); });
        var saveFrBtn = document.createElement("button");
        saveFrBtn.type = "button";
        saveFrBtn.className = "st-pop-chip";
        saveFrBtn.setAttribute("data-testid", "st-save-frame-btn");
        saveFrBtn.textContent = "장면 사진 저장";
        saveFrBtn.disabled = !!selClip.is_photo;
        saveFrBtn.addEventListener("click", function () { closePopover(); extractCurrentFrameToLibrary(0); });
        frRow.appendChild(freezeBtn);
        frRow.appendChild(saveFrBtn);
        pop.appendChild(frRow);
      });
    });
    left.appendChild(xfBtn);

    // Item #5: Dedicated clickable 전환 (Transitions) button!
    var transBtn = document.createElement("button");
    transBtn.type = "button";
    transBtn.id = "stTransPopBtn";
    transBtn.className = "st-nle-tb-btn" + (selClip && selClip.transition && selClip.transition !== "cut" ? " active" : "");
    transBtn.textContent = "◐ 전환";
    transBtn.title = "클립 전환 효과";
    transBtn.disabled = !project.clips.length;
    transBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var idx = selClip ? project.clips.indexOf(selClip) : 0;
      if (idx < 0) idx = 0;
      var targetClip = project.clips[idx];
      if (!targetClip) return;
      openAbovePopover(transBtn, "transition", function (pop) {
        pop.id = "stNlePopover";
        pop.classList.add("st-trans-popover");
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "전환 효과";
        pop.appendChild(hdr);
        if (project.clips.length < 2) {
          var note = document.createElement("div");
          note.className = "st-pop-note";
          note.textContent = "클립이 2개 이상일 때 클립 사이에 전환 효과가 적용됩니다.";
          pop.appendChild(note);
        }
        var curDur = (targetClip.transition && targetClip.transition !== "cut") ? Number(targetClip.transition_duration || 0.6) : 0.6;
        var durRow = document.createElement("div");
        durRow.className = "st-pop-opt-row";
        durRow.style.margin = "6px 0";
        var durLbl = document.createElement("span");
        durLbl.className = "st-pop-opt-lbl";
        durLbl.textContent = "전환 시간 (" + curDur.toFixed(2) + "초)";
        var durInp = document.createElement("input");
        durInp.type = "range";
        durInp.min = "0.15";
        durInp.max = "2.50";
        durInp.step = "0.05";
        durInp.value = String(curDur);
        durInp.setAttribute("data-testid", "st-transition-duration-slider");
        durInp.addEventListener("input", function () {
          curDur = Number(durInp.value) || 0.6;
          durLbl.textContent = "전환 시간 (" + curDur.toFixed(2) + "초)";
          if (targetClip.transition && targetClip.transition !== "cut") {
            targetClip.transition_duration = Number(curDur.toFixed(2));
            persistDraft();
          }
        });
        durRow.appendChild(durLbl);
        durRow.appendChild(durInp);
        pop.appendChild(durRow);

        var presetRow = document.createElement("div");
        presetRow.className = "st-pop-presets";
        presetRow.style.marginBottom = "8px";
        [0.3, 0.6, 1.0, 1.5, 2.0].forEach(function (sec) {
          var pb = document.createElement("button");
          pb.type = "button";
          pb.className = "st-pop-chip" + (Math.abs(curDur - sec) < 0.03 ? " active" : "");
          pb.setAttribute("data-testid", "st-trans-dur-" + String(sec).replace(".", "_"));
          pb.textContent = sec + "초";
          pb.addEventListener("click", function () {
            curDur = sec;
            durInp.value = String(sec);
            durLbl.textContent = "전환 시간 (" + curDur.toFixed(2) + "초)";
            if (targetClip.transition && targetClip.transition !== "cut") {
              pushUndo();
              targetClip.transition_duration = sec;
              persistDraft();
              render();
            }
          });
          presetRow.appendChild(pb);
        });
        pop.appendChild(presetRow);

        var transGrid = document.createElement("div");
        transGrid.className = "st-trans-grid";
        transGrid.setAttribute("data-testid", "st-transition-options");
        pop.appendChild(transGrid);
        [
          { id: "cut", title: "바로 전환", sub: "끊김 없이 바로 다음으로" },
          { id: "crossfade", title: "부드럽게 이어짐", sub: "겹쳐서 자연스럽게 전환" },
          { id: "fade_black", title: "블랙 페이드", sub: "어두워졌다가 다시 나타남" },
          { id: "fade_white", title: "화이트 페이드", sub: "밝아졌다가 다시 나타남" },
          { id: "wipe_left", title: "왼쪽 와이프", sub: "오른쪽에서 왼쪽으로 밀어내기" },
          { id: "wipe_right", title: "오른쪽 와이프", sub: "왼쪽에서 오른쪽으로 밀어내기" },
          { id: "slide_left", title: "슬라이드 전환", sub: "다음 클립이 미끄러져 진입" },
          { id: "dissolve", title: "디졸브", sub: "픽셀이 녹아들며 전환" },
        ].forEach(function (opt) {
          var ob = document.createElement("button");
          ob.type = "button";
          ob.className = "st-trans-opt" + ((targetClip.transition || "cut") === opt.id ? " active" : "");
          ob.setAttribute("data-testid", "st-trans-opt-" + opt.id);
          var st = document.createElement("strong");
          st.textContent = opt.title;
          var sp = document.createElement("span");
          sp.textContent = opt.sub;
          ob.appendChild(st);
          ob.appendChild(sp);
          ob.addEventListener("click", function () {
            pushUndo();
            targetClip.transition = opt.id;
            targetClip.transition_duration = opt.id === "cut" ? 0 : Number(curDur.toFixed(2));
            closePopover();
            persistDraft();
            render();
          });
          transGrid.appendChild(ob);
        });
        var applyAllTransBtn = document.createElement("button");
        applyAllTransBtn.type = "button";
        applyAllTransBtn.className = "st-pop-chip";
        applyAllTransBtn.setAttribute("data-testid", "st-transition-apply-all");
        applyAllTransBtn.style.marginTop = "8px";
        applyAllTransBtn.style.width = "100%";
        applyAllTransBtn.textContent = "모든 클립에 전환 적용 (" + project.clips.length + "개)";
        applyAllTransBtn.addEventListener("click", function () {
          pushUndo();
          var trId = targetClip.transition || "cut";
          var trDur = trId === "cut" ? 0 : (targetClip.transition_duration || 0.6);
          project.clips.forEach(function (c) {
            c.transition = trId;
            c.transition_duration = trDur;
          });
          persistDraft();
          closePopover();
          render();
          toast("모든 클립에 전환 효과를 적용했습니다");
        });
        pop.appendChild(applyAllTransBtn);
      });
    });
    left.appendChild(transBtn);

    // Item #6 & #7: Overlay Layers button (+ 오버레이)
    var ovBtn = document.createElement("button");
    ovBtn.type = "button";
    ovBtn.id = "stOverlayPopBtn";
    ovBtn.className = "st-nle-tb-btn" + (project.overlays && project.overlays.length ? " active" : "");
    ovBtn.innerHTML = '<svg class="st-tool-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#i-pip"/></svg><span>오버레이</span>';
    ovBtn.title = "텍스트 · 이미지 오버레이 레이어";
    ovBtn.disabled = !project.clips.length;
    ovBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openAbovePopover(ovBtn, "overlay", function (pop) {
        pop.id = "stNlePopover";
        pop.setAttribute("data-testid", "studio-overlay-menu");
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "오버레이 메뉴";
        pop.appendChild(hdr);

        var row = document.createElement("div");
        row.className = "st-pop-presets";
        var addTxtB = document.createElement("button");
        addTxtB.type = "button";
        addTxtB.id = "stAddTextOverlayBtn";
        addTxtB.className = "st-pop-chip active";
        addTxtB.textContent = "+ 텍스트 오버레이";
        addTxtB.addEventListener("click", function () {
          closePopover();
          addTextOverlay("텍스트 오버레이");
        });
        var addPngB = document.createElement("button");
        addPngB.type = "button";
        addPngB.id = "stUploadPngOverlayBtn";
        addPngB.setAttribute("data-testid", "studio-upload-png-overlay");
        addPngB.className = "st-pop-chip";
        addPngB.textContent = "+ 투명 PNG 업로드";
        var pngInput = document.createElement("input");
        pngInput.type = "file";
        pngInput.accept = "image/png";
        pngInput.hidden = true;
        pngInput.setAttribute("data-testid", "studio-png-file-input");
        pngInput.addEventListener("change", function () {
          var f = pngInput.files && pngInput.files[0];
          pngInput.value = "";
          if (f) {
            closePopover();
            uploadPngOverlayFile(f);
          }
        });
        addPngB.addEventListener("click", function () { pngInput.click(); });

        var addImgB = document.createElement("button");
        addImgB.type = "button";
        addImgB.id = "stAddImgOverlayBtn";
        addImgB.className = "st-pop-chip";
        addImgB.textContent = "+ 보관함 이미지";
        addImgB.addEventListener("click", function () {
          closePopover();
          openStudioPickerWindow("image");
        });
        row.appendChild(addTxtB);
        row.appendChild(addPngB);
        row.appendChild(addImgB);
        pop.appendChild(pngInput);
        pop.appendChild(row);
        var toolsSlot = document.createElement("div");
        toolsSlot.setAttribute("data-studio-tools-slot", "1");
        pop.appendChild(toolsSlot);
        var toolsCtx = {
            project: project,
            selClip: selClip,
            selectedOverlayUid: selectedOverlayUid,
            setSelectedOverlayUid: function (uid) { selectedOverlayUid = uid; },
            pushUndo: pushUndo,
            persistDraft: persistDraft,
            render: render,
            closePopover: closePopover,
            toast: toast,
            openStudioPickerWindow: openStudioPickerWindow,
            uploadPngOverlayFile: uploadPngOverlayFile,
            nleRefs: nleRefs,
            playhead: playheadSec,
            totalDuration: function () { return Math.max(1, (project.clips || []).reduce(function (acc, c) { return acc + clipDuration(c); }, 0)); },
        };
        function paintStudioTools() {
          if (window.VP_STUDIO_TOOLS && typeof window.VP_STUDIO_TOOLS.renderMenuSection === "function") {
            if (!toolsSlot.querySelector("[data-testid='studio-overlay-menu-tools']")) {
              window.VP_STUDIO_TOOLS.renderMenuSection(toolsSlot, toolsCtx);
            }
          }
        }
        if (window.VP_STUDIO_TOOLS) {
          paintStudioTools();
        } else {
          loadStudioToolsOnce().then(function () {
            paintStudioTools();
            if (pop.isConnected) {
              pop.dispatchEvent(new Event("vp:popover-resized"));
            }
          }).catch(function () {});
        }

        var emLbl = document.createElement("div");
        emLbl.className = "st-pop-opt-lbl";
        emLbl.style.marginTop = "8px";
        emLbl.textContent = "이모지 스티커 (클릭 시 투명 PNG 추가)";
        pop.appendChild(emLbl);
        var emGrid = document.createElement("div");
        emGrid.className = "st-emoji-grid";
        emGrid.setAttribute("data-testid", "st-emoji-picker");
        STUDIO_EMOJI_STICKERS.forEach(function (st) {
          var eb = document.createElement("button");
          eb.type = "button";
          eb.className = "st-emoji-btn";
          eb.title = st.label;
          eb.setAttribute("data-testid", "st-emoji-sticker-" + st.id);
          var im = document.createElement("img");
          im.src = "/static/stickers/emoji/" + st.id + ".png";
          im.alt = st.label;
          im.width = 24;
          im.height = 24;
          eb.appendChild(im);
          eb.addEventListener("click", function () {
            closePopover();
            insertEmojiStickerOverlay(st.id);
          });
          emGrid.appendChild(eb);
        });
        pop.appendChild(emGrid);

        // Layers list sorted top-to-bottom by z_index (matching CapCut/Clipchamp/Resolve convention)
        var allOvs = (project.overlays || []).slice().sort(function (a, b) {
          return (Number(b.z_index) || 0) - (Number(a.z_index) || 0);
        });
        if (allOvs.length) {
          var list = document.createElement("div");
          list.className = "st-ov-layer-list";
          list.setAttribute("data-testid", "studio-overlay-layers");
          allOvs.forEach(function (ovItem) {
            var lr = document.createElement("div");
            lr.className = "st-ov-layer-row" + (selectedOverlayUid === ovItem.uid ? " selected" : "");
            lr.setAttribute("data-overlay-uid", ovItem.uid);
            lr.addEventListener("click", function () {
              selectedOverlayUid = ovItem.uid;
              persistDraft();
              render();
            });
            var badge = document.createElement("span");
            badge.className = "st-ov-layer-badge" + (ovItem.kind === "image" ? " img" : "");
            badge.textContent = ovItem.kind === "image" ? "이미지" : "텍스트";
            var nm = document.createElement("span");
            nm.className = "st-ov-layer-name";
            nm.textContent = ovItem.kind === "image" ? (ovItem.title || "PNG 이미지") : (ovItem.text || "텍스트");
            var acts = document.createElement("span");
            acts.className = "st-ov-layer-act";
            [["▲", "앞으로", 1], ["▼", "뒤로", -1]].forEach(function (cfg) {
              var zb = document.createElement("button");
              zb.type = "button";
              zb.className = "st-ov-mini-btn";
              zb.textContent = cfg[0];
              zb.title = cfg[1];
              zb.setAttribute("aria-label", cfg[1]);
              zb.addEventListener("click", function (cev) {
                cev.stopPropagation();
                moveOverlayZOrder(ovItem.uid, cfg[2]);
              });
              acts.appendChild(zb);
            });
            var dupB = document.createElement("button");
            dupB.type = "button";
            dupB.className = "st-ov-mini-btn";
            dupB.textContent = "복제";
            dupB.addEventListener("click", function (cev) {
              cev.stopPropagation();
              duplicateOverlayByUid(ovItem.uid);
            });
            var rmB = document.createElement("button");
            rmB.type = "button";
            rmB.className = "st-ov-mini-btn danger";
            rmB.textContent = "×";
            rmB.title = "삭제";
            rmB.setAttribute("aria-label", "오버레이 삭제");
            rmB.addEventListener("click", function (cev) {
              cev.stopPropagation();
              pushUndo();
              project.overlays = (project.overlays || []).filter(function (x) { return x.uid !== ovItem.uid; });
              if (selectedOverlayUid === ovItem.uid) selectedOverlayUid = null;
              persistDraft();
              render();
            });
            acts.appendChild(dupB);
            acts.appendChild(rmB);
            lr.appendChild(badge);
            lr.appendChild(nm);
            lr.appendChild(acts);
            list.appendChild(lr);
          });
          pop.appendChild(list);
        }

        var selOv = (project.overlays || []).find(function (x) { return x.uid === selectedOverlayUid; }) || (project.overlays || [])[0];
        if (selOv) {
          var sep = document.createElement("div");
          sep.style.cssText = "height:1px;background:rgba(255,255,255,0.1);margin:8px 0;";
          pop.appendChild(sep);
          if (selOv.kind === "text") {
            var tin = document.createElement("input");
            tin.type = "text";
            tin.id = "stOverlayLayerTextInput";
            tin.className = "st-pop-text";
            tin.value = selOv.text || "";
            tin.placeholder = "오버레이 텍스트 (화면에서 드래그 이동 · 모서리 크기 조절)";
            tin.addEventListener("input", function () {
              selOv.text = tin.value;
              persistDraft();
              if (nleRefs.stageFrame) renderOverlayStageLayer(nleRefs.stageFrame);
            });
            pop.appendChild(tin);
          }
          var hint = document.createElement("div");
          hint.className = "st-pop-note";
          hint.textContent = "미리보기 화면에서 드래그해 이동하고 우하단 핸들로 크기를 조절하세요.";
          pop.appendChild(hint);

          var delOvB = document.createElement("button");
          delOvB.type = "button";
          delOvB.className = "st-pop-clear-btn";
          delOvB.style.marginTop = "6px";
          delOvB.textContent = "선택 오버레이 삭제";
          delOvB.addEventListener("click", function () {
            pushUndo();
            project.overlays = (project.overlays || []).filter(function (x) { return x.uid !== selOv.uid; });
            selectedOverlayUid = null;
            closePopover();
            persistDraft();
            render();
          });
          pop.appendChild(delOvB);
        }
      });
    });
    left.appendChild(ovBtn);

    // Duplicate & Delete
    var dupBtn = document.createElement("button");
    dupBtn.type = "button";
    dupBtn.id = "stDupBtn";
    dupBtn.className = "st-nle-tb-btn";
    dupBtn.title = "클립 복제";
    dupBtn.textContent = "복제";
    dupBtn.disabled = !selClip;
    dupBtn.addEventListener("click", function () { duplicateSelectedClip(); });
    left.appendChild(dupBtn);

    var delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.id = "stDelBtn";
    delBtn.className = "st-nle-tb-btn danger";
    delBtn.title = "선택 클립 삭제 (Delete)";
    delBtn.textContent = "삭제";
    delBtn.disabled = !selClip && !getSelectedAudioClip() && !getSelectedOverlay();
    delBtn.addEventListener("click", function () { closePopover(); deleteSelectedItem(); });
    left.appendChild(delBtn);
    bar.appendChild(left);

    // Right group: + 추가, 비율, 확대 slider
    var right = document.createElement("div");
    right.className = "st-nle-tb-group";

    var addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.id = "stAddPopBtn";
    addBtn.className = "st-nle-tb-btn";
    addBtn.textContent = "+ 추가";
    addBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openAbovePopover(addBtn, "add", function (pop) {
        pop.id = "stNlePopover";
        var b1 = document.createElement("button");
        b1.type = "button";
        b1.className = "st-pop-menu-item";
        b1.textContent = "영상 / 사진 추가";
        b1.addEventListener("click", function () { closePopover(); requestLibraryPicker(); });
        var b2 = document.createElement("button");
        b2.type = "button";
        b2.className = "st-pop-menu-item";
        b2.textContent = "배경 음악 추가";
        b2.addEventListener("click", function () { closePopover(); openStudioPickerWindow("audio"); });
        pop.appendChild(b1);
        pop.appendChild(b2);
      });
    });
    right.appendChild(addBtn);

    var aspBtn = document.createElement("button");
    aspBtn.type = "button";
    aspBtn.id = "stAspectPopBtn";
    aspBtn.className = "st-nle-tb-btn";
    aspBtn.textContent = project.aspectRatio || "16:9";
    aspBtn.title = "화면 비율";
    aspBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openAbovePopover(aspBtn, "project", function (pop) {
        pop.id = "stNlePopover";
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "화면 비율";
        pop.appendChild(hdr);
        var row = document.createElement("div");
        row.className = "st-pop-presets";
        ["source", "16:9", "9:16", "1:1", "4:3"].forEach(function (ar) {
          var ab = document.createElement("button");
          ab.type = "button";
          ab.className = "st-pop-chip" + (project.aspectRatio === ar ? " active" : "");
          ab.setAttribute("data-testid", "st-aspect-" + ar.replace(":", "x"));
          ab.textContent = ar === "source" ? "원본" : ar;
          ab.addEventListener("click", function () {
            pushUndo();
            project.aspectRatio = ar;
            persistDraft();
            render();
          });
          row.appendChild(ab);
        });
        pop.appendChild(row);

        var fmLbl = document.createElement("div");
        fmLbl.className = "st-pop-opt-lbl";
        fmLbl.style.marginTop = "10px";
        fmLbl.textContent = "화면 채우기";
        pop.appendChild(fmLbl);
        var fmRow = document.createElement("div");
        fmRow.className = "st-pop-presets";
        [
          { id: "blur", label: "흐림 배경" },
          { id: "cover", label: "화면 꽉 채우기" },
          { id: "letterbox", label: "검은 여백" },
        ].forEach(function (fm) {
          var fb = document.createElement("button");
          fb.type = "button";
          fb.className = "st-pop-chip" + ((project.fillMode || "blur") === fm.id ? " active" : "");
          fb.setAttribute("data-testid", "st-fill-mode-" + fm.id);
          fb.textContent = fm.label;
          fb.addEventListener("click", function () {
            pushUndo();
            project.fillMode = fm.id;
            persistDraft();
            closePopover();
            render();
          });
          fmRow.appendChild(fb);
        });
        pop.appendChild(fmRow);
        if ((project.fillMode || "blur") === "cover") {
          var panNote = document.createElement("div");
          panNote.className = "st-pop-note";
          panNote.textContent = "미리보기 화면을 드래그해 위치를 조절할 수 있습니다.";
          pop.appendChild(panNote);
        }
      });
    });
    right.appendChild(aspBtn);

    var resBtn = document.createElement("button");
    resBtn.type = "button";
    resBtn.id = "stResPopBtn";
    resBtn.className = "st-nle-tb-btn";
    var curRes = project.resolution || "original";
    resBtn.textContent = curRes === "original" ? "원본 유지" : curRes.toUpperCase();
    resBtn.title = "출력 해상도";
    resBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      openAbovePopover(resBtn, "resolution", function (pop) {
        pop.id = "stNlePopover";
        var hdr = document.createElement("div");
        hdr.className = "st-pop-head";
        hdr.textContent = "출력 해상도";
        pop.appendChild(hdr);
        var row = document.createElement("div");
        row.className = "st-pop-presets";
        [
          { id: "original", label: "원본 유지" },
          { id: "720p", label: "720p" },
          { id: "1080p", label: "1080p" },
          { id: "4k", label: "4K" },
        ].forEach(function (rp) {
          var rb = document.createElement("button");
          rb.type = "button";
          rb.className = "st-pop-chip" + ((project.resolution || "original") === rp.id ? " active" : "");
          rb.textContent = rp.label;
          rb.addEventListener("click", function () {
            pushUndo();
            project.resolution = rp.id;
            persistDraft();
            closePopover();
            render();
          });
          row.appendChild(rb);
        });
        pop.appendChild(row);
      });
    });
    right.appendChild(resBtn);

    var zoomWrap = document.createElement("label");
    zoomWrap.className = "st-nle-zoom";
    zoomWrap.title = "타임라인 확대/축소";
    var zSpan = document.createElement("span");
    zSpan.textContent = "확대";
    var zInp = document.createElement("input");
    zInp.type = "range";
    zInp.id = "stZoomSlider";
    zInp.min = "14";
    zInp.max = "120";
    zInp.step = "2";
    zInp.value = String(pxPerSec);
    zInp.addEventListener("input", function () {
      pxPerSec = parseFloat(zInp.value) || 36;
      render();
    });
    zoomWrap.appendChild(zSpan);
    zoomWrap.appendChild(zInp);
    right.appendChild(zoomWrap);

    bar.appendChild(right);
    shell.appendChild(bar);

    document.querySelectorAll("body > #stToolbarMoreMenu").forEach(function (m) { m.remove(); });
    // Narrow desktop: keep the bottom toolbar on one row (preview keeps its height).
    // Buttons that do not fit move, whole, into a "⋯ 더보기" menu instead of being clipped.
    (function fitToolbarIntoMenu() {
      var moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.id = "stToolbarMoreBtn";
      moreBtn.className = "st-nle-tb-btn";
      moreBtn.textContent = "⋯ 더보기";
      moreBtn.title = "더보기";
      moreBtn.setAttribute("aria-label", "도구 더보기");
      moreBtn.setAttribute("aria-haspopup", "menu");
      moreBtn.setAttribute("aria-expanded", "false");
      moreBtn.hidden = true;
      var menu = document.createElement("div");
      menu.className = "st-toolbar-more-menu";
      menu.id = "stToolbarMoreMenu";
      menu.setAttribute("role", "menu");
      menu.hidden = true;
      document.body.appendChild(menu);
      bar.appendChild(moreBtn);
      var home = [];
      [left, right].forEach(function (group) {
        Array.prototype.forEach.call(group.children, function (child) {
          home.push({ el: child, parent: group });
        });
      });
      function closeMenu() {
        menu.hidden = true;
        moreBtn.setAttribute("aria-expanded", "false");
      }
      function restore() {
        home.forEach(function (h) { h.parent.appendChild(h.el); });
      }
      function placeMenu() {
        var r = moreBtn.getBoundingClientRect();
        menu.style.position = "fixed";
        var w = menu.offsetWidth || 220;
        var h = menu.offsetHeight || 120;
        menu.style.left = Math.round(Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8))) + "px";
        menu.style.top = Math.round(Math.max(8, r.top - h - 6)) + "px";
      }
      moreBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (!menu.hidden) { closeMenu(); return; }
        menu.hidden = false;
        placeMenu();
        moreBtn.setAttribute("aria-expanded", "true");
      });
      menu.addEventListener("click", function () { setTimeout(closeMenu, 0); });
      if (window.UIKit && window.UIKit.bindDismissable) {
        window.UIKit.bindDismissable(menu, moreBtn, function () { return !menu.hidden; }, closeMenu);
      }
      var fitting = false;
      function fit() {
        if (fitting || !bar.isConnected) return;
        fitting = true;
        try {
          closeMenu();
          restore();
          moreBtn.hidden = true;
          var desktop = window.innerWidth > 768;
          bar.classList.toggle("st-toolbar-one-row", desktop);
          if (!desktop) return;
          if (bar.scrollWidth <= bar.clientWidth + 1) return;
          moreBtn.hidden = false;
          // Move whole items from the end (right group first) until the row fits.
          for (var i = home.length - 1; i >= 0 && bar.scrollWidth > bar.clientWidth + 1; i--) {
            menu.insertBefore(home[i].el, menu.firstChild);
          }
        } finally {
          fitting = false;
        }
      }
      if (window.ResizeObserver) new ResizeObserver(function () { fit(); }).observe(bar);
      window.addEventListener("resize", fit);
      requestAnimationFrame(fit);
    })();
    containerEl.appendChild(shell);

    // Non-blocking warm-up for loaded clips
    if (project.clips.length || (project.audioClips && project.audioClips.length)) {
      var warmIds = project.clips.map(function (cl) { return cl.media_id; });
      (project.audioClips || []).forEach(function (ac) { warmIds.push(ac.media_id); });
      triggerWarmup(warmIds);
    }

    if (project.clips.length) {
      seekTimeline(Math.min(playheadSec, totalDur), { play: false });
    }
  }

  // --- Warm-up & Debounced Background Segment Pre-render ---
  var _warmedIds = new Set();
  var _prerenderTimer = null;

  function triggerWarmup(mediaIds) {
    if (!mediaIds || !mediaIds.length || !window.VP_API) return;
    var fresh = [];
    for (var i = 0; i < mediaIds.length; i++) {
      var mid = String(mediaIds[i] || "").trim();
      if (mid && !_warmedIds.has(mid)) {
        _warmedIds.add(mid);
        fresh.push(mid);
      }
    }
    if (!fresh.length) return;
    fetch("/api/studio/warmup", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": window.VP_API.getCsrfToken() || "" },
      body: JSON.stringify({ media_ids: fresh.slice(0, 8) }),
    }).catch(function () {});
  }

  function clearWarmup() {
    if (_prerenderTimer) { clearTimeout(_prerenderTimer); _prerenderTimer = null; }
    if (!_warmedIds.size || !window.VP_API) return;
    _warmedIds.clear();
    fetch("/api/studio/warmup", {
      method: "DELETE",
      headers: { "X-CSRF-Token": window.VP_API.getCsrfToken() || "" },
    }).catch(function () {});
  }

  function schedulePrerenderSelected() {
    if (_prerenderTimer) clearTimeout(_prerenderTimer);
    var clip = getSelectedVideoClip();
    if (!clip || clip.is_photo || !window.VP_API) return;
    _prerenderTimer = setTimeout(function () {
      _prerenderTimer = null;
      if (!clip || !clip.media_id) return;
      fetch("/api/studio/prerender-segment", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": window.VP_API.getCsrfToken() || "" },
        body: JSON.stringify({
          media_id: clip.media_id,
          in_sec: Number(clip.in_sec) || 0,
          out_sec: Number(clip.out_sec) || Number(clip.duration_sec) || 1,
          speed: Number(clip.speed) || 1,
          muted: !!clip.muted,
          volume: clip.volume !== undefined ? Number(clip.volume) : 1,
          subtitle: clip.subtitle || null,
          cut_ranges: clip.cut_ranges || [],
          aspect_ratio: project.aspectRatio || "16:9",
          fill_mode: project.fillMode || "blur",
          quality: "standard",
        }),
      }).catch(function () {});
    }, 1500);
  }

  function handleKeydown(ev) {
    if (!containerEl || containerEl.hidden || activeModal) return;
    if (ev.key === "Escape") {
      // F026: Esc closes the recent-projects popover.
      if (projectsOpen) {
        projectsOpen = false;
        render();
        return;
      }
      closePopover();
      if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
      return;
    }
    var tag = (ev.target && ev.target.tagName || "").toLowerCase();
    if (tag === "input" || tag === "textarea" || tag === "select") return;
    if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
      ev.preventDefault();
      if (ev.shiftKey) doRedo(); else doUndo();
      return;
    }
    if (ev.key === "?") {
      ev.preventDefault();
      var scBtn = document.getElementById("stShortcutsBtn");
      if (scBtn) scBtn.click();
      return;
    }
    if (ev.key.toLowerCase() === "m") {
      ev.preventDefault();
      project.magneticSnap = project.magneticSnap === false;
      persistDraft();
      render();
      toast(project.magneticSnap ? "자석 스냅 켜짐" : "자석 스냅 꺼짐");
      return;
    }
    if (ev.key.toLowerCase() === "j") {
      ev.preventDefault();
      seekTimeline(Math.max(0, playheadSec - 2), { play: false });
      return;
    }
    if (ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      stopPlayback();
      return;
    }
    if (ev.key.toLowerCase() === "l") {
      ev.preventDefault();
      seekTimeline(Math.min(totalTimelineDuration(), playheadSec + 2), { play: true });
      return;
    }
    if (ev.code === "Space") {
      ev.preventDefault();
      togglePlayback();
    } else if (ev.key.toLowerCase() === "x" || ev.key.toLowerCase() === "s") {
      ev.preventDefault();
      splitSelectedClip();
      schedulePrerenderSelected();
    } else if (ev.key === "Delete" || ev.key === "Backspace") {
      ev.preventDefault();
      deleteSelectedItem();
    } else if (ev.key === "ArrowLeft") {
      ev.preventDefault();
      seekTimeline(Math.max(0, playheadSec - (ev.shiftKey ? 5 : 1)), { play: false });
    } else if (ev.key === "ArrowRight") {
      ev.preventDefault();
      seekTimeline(Math.min(totalTimelineDuration(), playheadSec + (ev.shiftKey ? 5 : 1)), { play: false });
    }
  }

  function mount(el, h) {
    containerEl = el;
    hooks = h || {};
    var uid = hooks.getUserId ? hooks.getUserId() : (hooks.user ? hooks.user.id : null);
    if (uid !== currentUserId) {
      currentUserId = uid;
      project = loadDraftForUser();
    }
    if (!keyHandlerBound) {
      keyHandlerBound = true;
      window.addEventListener("keydown", handleKeydown);
      document.addEventListener("click", function (ev) {
        if (activePopover && !activePopover.contains(ev.target)) {
          closePopover();
        }
      });
    }
    if (pendingSnapshot) {
      var snap = pendingSnapshot;
      pendingSnapshot = null;
      studioSubView = "editor";
      restoreJobSnapshot(snap.snapshot, snap.skippedCount);
      return;
    }
    var pendingItems = (hooks && typeof hooks.consumePendingAppend === "function")
      ? hooks.consumePendingAppend()
      : [];
    if (pendingItems && pendingItems.length) {
      studioSubView = "editor";
      appendItems(pendingItems);
      return;
    }
    if (studioSubView === "projects") {
      openProjectsListView();
    } else {
      render();
    }
  }

  function clearSession() {
    clearWarmup();
    stopPlayback();
    closePopover();
    closeModal();
    destroyWaveSurfer();
    project = defaultProject();
    selected = { track: "video", uid: null };
    playheadSec = 0;
    undoStack = [];
    redoStack = [];
    activeProjectId = null;
    currentUserId = null;
    stageMode = "video";
    audioEditSnapshot = null;
    hideStudioScrubPreview();
    stFilmstripDims = {};
    if (deck) {
      clearSlotListeners(deck, "A");
      clearSlotListeners(deck, "B");
      if (deck.slotA && deck.slotA.remove) deck.slotA.remove();
      if (deck.slotB && deck.slotB.remove) deck.slotB.remove();
      if (deck.bgm && deck.bgm.remove) deck.bgm.remove();
      deck = null;
    }
  }

  window.VP_STUDIO = {
    mount: mount,
    clearSession: clearSession,
    clearWarmup: clearWarmup,
    appendItems: appendItems,
    appendPickedItems: appendPickedItems,
    receiveItemsFromLibrary: receiveItemsFromLibrary,
    getActiveProjectId: function () { return activeProjectId; },
    flushActive: function () { return flushActiveNow(); },
    flushDraft: function () { persistDraft(); return cloneProject(project); },
    restoreJobSnapshot: function (snap, skipped) {
      if (!containerEl) { pendingSnapshot = { snapshot: snap, skippedCount: skipped || 0 }; return; }
      restoreJobSnapshot(snap, skipped || 0);
    },
    openWithClip: function (item) {
      if (!item) return;
      project = defaultProject();
      project.title = (item.title || "새 편집") + " 편집";
      appendItems([item]);
      if (containerEl) render();
    },
  };
})();
