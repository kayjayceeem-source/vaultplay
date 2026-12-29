/* KeepPlay v1.0.0 Phase 2 — Real-Time Audio Equalizer & Persistent Mini Bottom Audio Bar.
 *
 * Resource efficiency guarantee:
 * - requestAnimationFrame runs ONLY while audio is playing AND visible (!document.hidden).
 * - Pauses/stops RAF immediately on pause, ended, error, or tab hidden (zero idle CPU).
 * - Gracefully falls back to smooth rhythmic bars if Web Audio API is unavailable.
 */
(function () {
  "use strict";

  function AudioEqualizer(barCount) {
    this.barCount = barCount || 28;
    this.audioCtx = null;
    this.analyser = null;
    this.sources = new WeakMap();
    this.activeEl = null;
    this.canvases = [];
    this.peaks = new Float32Array(this.barCount);
    this.levels = new Float32Array(this.barCount);
    this.freqData = null;
    this.rafId = 0;
    this.phase = 0;
    this.boundTick = this._tick.bind(this);
    this.boundVis = this._onVisibility.bind(this);
    document.addEventListener("visibilitychange", this.boundVis);
  }

  AudioEqualizer.prototype.registerCanvas = function (canvasEl, opts) {
    if (!canvasEl) return;
    for (var i = 0; i < this.canvases.length; i++) {
      if (this.canvases[i].el === canvasEl) return;
    }
    this.canvases.push({
      el: canvasEl,
      bars: (opts && opts.bars) || this.barCount,
    });
  };

  AudioEqualizer.prototype.attachMedia = function (mediaEl) {
    if (!mediaEl) return;
    this.activeEl = mediaEl;
    this._ensureAudioGraph(mediaEl);
    this._bindMediaEvents(mediaEl);
    if (!mediaEl.paused && !mediaEl.ended) {
      this.start();
    } else {
      this.drawIdle();
    }
  };

  AudioEqualizer.prototype._bindMediaEvents = function (el) {
    if (el._kpEqBound) return;
    el._kpEqBound = true;
    var self = this;
    el.addEventListener("play", function () {
      if (self.activeEl !== el) return;
      self._ensureAudioGraph(el);
      if (self.audioCtx && self.audioCtx.state === "suspended") {
        self.audioCtx.resume().catch(function () {});
      }
      self.start();
    });
    el.addEventListener("pause", function () {
      if (self.activeEl === el) self.stop(true);
    });
    el.addEventListener("ended", function () {
      if (self.activeEl === el) self.stop(true);
    });
    el.addEventListener("error", function () {
      if (self.activeEl === el) self.stop(true);
    });
  };

  AudioEqualizer.prototype._ensureAudioGraph = function (mediaEl) {
    var AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    try {
      if (!this.audioCtx) {
        this.audioCtx = new AudioCtx();
      }
      if (!this.analyser) {
        this.analyser = this.audioCtx.createAnalyser();
        this.analyser.fftSize = 128;
        this.analyser.smoothingTimeConstant = 0.78;
        this.analyser.connect(this.audioCtx.destination);
        this.freqData = new Uint8Array(this.analyser.frequencyBinCount);
      }
      if (!this.sources.has(mediaEl)) {
        var src = this.audioCtx.createMediaElementSource(mediaEl);
        src.connect(this.analyser);
        this.sources.set(mediaEl, src);
      }
    } catch (_err) {
      // Gracefully fall back if Web Audio API cannot attach.
    }
  };

  AudioEqualizer.prototype._onVisibility = function () {
    if (document.hidden) {
      this.stop(false);
    } else if (this.activeEl && !this.activeEl.paused && !this.activeEl.ended) {
      this.start();
    }
  };

  AudioEqualizer.prototype.start = function () {
    if (this.rafId || document.hidden) return;
    if (!this.activeEl || this.activeEl.paused || this.activeEl.ended) return;
    this.rafId = window.requestAnimationFrame(this.boundTick);
  };

  AudioEqualizer.prototype.stop = function (drawRest) {
    if (this.rafId) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
    if (drawRest) this.drawIdle();
  };

  AudioEqualizer.prototype._hasVisibleCanvas = function () {
    for (var i = 0; i < this.canvases.length; i++) {
      var c = this.canvases[i].el;
      if (c && c.offsetParent !== null && c.clientWidth > 0 && c.clientHeight > 0) {
        return true;
      }
    }
    return false;
  };

  AudioEqualizer.prototype._readAccentColor = function () {
    try {
      var cs = window.getComputedStyle(document.documentElement);
      var val = cs.getPropertyValue("--theme").trim() || cs.getPropertyValue("--accent").trim();
      return val || "#2563eb";
    } catch (_e) {
      return "#2563eb";
    }
  };

  AudioEqualizer.prototype.drawIdle = function () {
    var accent = this._readAccentColor();
    for (var cIdx = 0; cIdx < this.canvases.length; cIdx++) {
      var entry = this.canvases[cIdx];
      var canvas = entry.el;
      if (!canvas) continue;
      var ctx = canvas.getContext("2d");
      if (!ctx) continue;
      var w = canvas.width;
      var h = canvas.height;
      ctx.clearRect(0, 0, w, h);
      var count = entry.bars;
      var gap = Math.max(2, Math.floor(w / (count * 3.5)));
      var bw = Math.max(2, (w - gap * (count - 1)) / count);
      ctx.fillStyle = accent;
      ctx.globalAlpha = 0.28;
      for (var i = 0; i < count; i++) {
        var bh = Math.max(3, Math.round(h * 0.12));
        var x = i * (bw + gap);
        var y = h - bh;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x, y, bw, bh, Math.min(3, bw / 2));
        else ctx.rect(x, y, bw, bh);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    }
  };

  AudioEqualizer.prototype._tick = function () {
    this.rafId = 0;
    if (document.hidden || !this.activeEl || this.activeEl.paused || this.activeEl.ended) {
      this.drawIdle();
      return;
    }
    if (!this._hasVisibleCanvas()) {
      return;
    }

    var hasRealData = false;
    if (this.analyser && this.freqData) {
      this.analyser.getByteFrequencyData(this.freqData);
      for (var s = 0; s < this.freqData.length; s++) {
        if (this.freqData[s] > 0) { hasRealData = true; break; }
      }
    }

    this.phase += 0.14;
    var accent = this._readAccentColor();

    for (var cIdx = 0; cIdx < this.canvases.length; cIdx++) {
      var entry = this.canvases[cIdx];
      var canvas = entry.el;
      if (!canvas || canvas.offsetParent === null) continue;
      var ctx = canvas.getContext("2d");
      if (!ctx) continue;
      var w = canvas.width;
      var h = canvas.height;
      ctx.clearRect(0, 0, w, h);

      var count = entry.bars;
      var gap = Math.max(2, Math.floor(w / (count * 3.6)));
      var bw = Math.max(2, (w - gap * (count - 1)) / count);

      for (var i = 0; i < count; i++) {
        var norm = 0;
        if (hasRealData && this.freqData) {
          var binIdx = Math.min(this.freqData.length - 1, Math.floor((i / count) * (this.freqData.length * 0.78)));
          norm = this.freqData[binIdx] / 255;
        } else {
          norm = 0.22 + 0.35 * Math.abs(Math.sin(this.phase + i * 0.45)) + 0.18 * Math.abs(Math.cos(this.phase * 0.7 - i * 0.25));
        }
        var pIdx = Math.min(this.barCount - 1, i);
        this.levels[pIdx] = this.levels[pIdx] * 0.65 + norm * 0.35;
        if (this.levels[pIdx] > this.peaks[pIdx]) {
          this.peaks[pIdx] = this.levels[pIdx];
        } else {
          this.peaks[pIdx] = Math.max(this.levels[pIdx], this.peaks[pIdx] - 0.015);
        }

        var val = Math.max(0.1, Math.min(1, this.levels[pIdx]));
        var bh = Math.max(3, Math.round(val * (h - 4)));
        var x = i * (bw + gap);
        var y = h - bh;

        ctx.fillStyle = accent;
        ctx.globalAlpha = 0.55 + 0.45 * val;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(x, y, bw, bh, Math.min(3, bw / 2));
        else ctx.rect(x, y, bw, bh);
        ctx.fill();

        // Smooth peak cap
        var py = Math.max(1, h - Math.round(Math.max(val, this.peaks[pIdx]) * (h - 4)) - 2);
        ctx.globalAlpha = 0.85;
        ctx.fillRect(x, py, bw, 2);
      }
      ctx.globalAlpha = 1;
    }

    this.rafId = window.requestAnimationFrame(this.boundTick);
  };

  function fmtTime(sec) {
    var s = Math.max(0, Math.floor(Number(sec) || 0));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m + ":" + (r < 10 ? "0" : "") + r;
  }

  function createMiniAudioBar(opts) {
    opts = opts || {};
    var barEl = document.getElementById("miniAudioBar");
    var audioEl = document.getElementById("miniAudioEl");
    var eqCanvas = document.getElementById("miniAudioEqCanvas");
    var titleEl = document.getElementById("miniAudioTitle");
    var subEl = document.getElementById("miniAudioSub");
    var playBtn = document.getElementById("miniAudioPlayBtn");
    var prevBtn = document.getElementById("miniAudioPrevBtn");
    var nextBtn = document.getElementById("miniAudioNextBtn");
    var scrubEl = document.getElementById("miniAudioScrub");
    var timeEl = document.getElementById("miniAudioTime");
    var expandBtn = document.getElementById("miniAudioExpandBtn");
    var closeBtn = document.getElementById("miniAudioCloseBtn");

    var eq = new AudioEqualizer(28);
    if (eqCanvas) eq.registerCanvas(eqCanvas, { bars: 18 });

    var currentMedia = null;
    var playlist = [];
    var currentIndex = -1;
    var pendingSeek = null;

    function clearPendingSeek() {
      if (pendingSeek && audioEl) audioEl.removeEventListener("loadedmetadata", pendingSeek);
      pendingSeek = null;
    }

    function syncPlayBtn() {
      if (!playBtn || !audioEl) return;
      var playing = !audioEl.paused && !audioEl.ended;
      playBtn.innerHTML = playing
        ? '<svg><use href="#i-pause"/></svg>'
        : '<svg><use href="#i-play"/></svg>';
      playBtn.setAttribute("aria-label", playing ? "일시정지" : "재생");
      playBtn.title = playing ? "일시정지" : "재생";
    }

    function updateMeta() {
      if (!currentMedia) return;
      if (titleEl) titleEl.textContent = currentMedia.title || "오디오";
      if (subEl) {
        subEl.textContent = [String(currentMedia.codec || "MP3").toUpperCase(), fmtTime(currentMedia.duration_sec)].join(" · ");
      }
      if (prevBtn) prevBtn.disabled = currentIndex <= 0;
      if (nextBtn) nextBtn.disabled = currentIndex < 0 || currentIndex >= playlist.length - 1;
    }

    function loadTrack(media, list, startTime, autoPlay) {
      if (!barEl || !audioEl || !media) return;
      currentMedia = media;
      if (Array.isArray(list) && list.length) {
        playlist = list.filter(function (m) {
          return m && (m.media_kind === "audio" || String(m.mime_type || "").indexOf("audio/") === 0);
        });
        currentIndex = playlist.findIndex(function (m) { return m.id === media.id; });
      }
      barEl.hidden = false;
      if (typeof opts.onVisibilityChange === "function") opts.onVisibilityChange(true);
      updateMeta();

      var nextSrc = "/api/media/" + encodeURIComponent(media.id) + "/stream?quality=original";
      if (audioEl.getAttribute("data-media-id") !== media.id) {
        audioEl.setAttribute("data-media-id", media.id);
        audioEl.src = nextSrc;
      }
      eq.attachMedia(audioEl);
      clearPendingSeek();
      var seekTo = Number(startTime) || 0;
      if (seekTo > 0) {
        var applySeek = function () {
          if (pendingSeek === applySeek) pendingSeek = null;
          if (currentMedia !== media) return;
          try { audioEl.currentTime = seekTo; } catch (_e) {}
        };
        if (audioEl.readyState >= 1) applySeek();
        else {
          pendingSeek = applySeek;
          audioEl.addEventListener("loadedmetadata", applySeek, { once: true });
        }
      }
      if (autoPlay !== false) {
        audioEl.play().catch(function () {});
      }
      syncPlayBtn();
    }

    function closeBar() {
      clearPendingSeek();
      if (audioEl) {
        try { audioEl.pause(); } catch (_e) {}
        audioEl.removeAttribute("src");
        audioEl.removeAttribute("data-media-id");
        audioEl.load();
      }
      eq.stop(true);
      currentMedia = null;
      playlist = [];
      currentIndex = -1;
      if (barEl) barEl.hidden = true;
      if (typeof opts.onVisibilityChange === "function") opts.onVisibilityChange(false);
    }

    if (audioEl) {
      audioEl.addEventListener("play", syncPlayBtn);
      audioEl.addEventListener("pause", syncPlayBtn);
      audioEl.addEventListener("timeupdate", function () {
        if (!currentMedia) return;
        var dur = Number(audioEl.duration) || Number(currentMedia && currentMedia.duration_sec) || 0;
        var cur = Number(audioEl.currentTime) || 0;
        if (scrubEl && dur > 0) {
          scrubEl.value = String(Math.round((cur / dur) * 1000));
        }
        if (timeEl) {
          timeEl.textContent = fmtTime(cur) + " / " + fmtTime(dur);
        }
      });
      audioEl.addEventListener("ended", function () {
        syncPlayBtn();
        if (currentIndex >= 0 && currentIndex < playlist.length - 1) {
          loadTrack(playlist[currentIndex + 1], playlist, 0, true);
        }
      });
    }

    if (playBtn && audioEl) {
      playBtn.addEventListener("click", function () {
        if (audioEl.paused || audioEl.ended) {
          audioEl.play().catch(function () {});
        } else {
          audioEl.pause();
        }
      });
    }
    if (prevBtn) {
      prevBtn.addEventListener("click", function () {
        if (currentIndex > 0) loadTrack(playlist[currentIndex - 1], playlist, 0, true);
      });
    }
    if (nextBtn) {
      nextBtn.addEventListener("click", function () {
        if (currentIndex >= 0 && currentIndex < playlist.length - 1) {
          loadTrack(playlist[currentIndex + 1], playlist, 0, true);
        }
      });
    }
    if (scrubEl && audioEl) {
      scrubEl.addEventListener("input", function () {
        var dur = Number(audioEl.duration) || 0;
        if (dur > 0) {
          audioEl.currentTime = (Number(scrubEl.value) / 1000) * dur;
        }
      });
    }
    if (expandBtn) {
      expandBtn.addEventListener("click", function () {
        if (!currentMedia) return;
        var media = currentMedia;
        var curTime = audioEl ? Number(audioEl.currentTime) || 0 : 0;
        var wasPlaying = audioEl ? (!audioEl.paused && !audioEl.ended) : false;
        closeBar();
        if (typeof opts.onExpand === "function") {
          opts.onExpand(media, curTime, wasPlaying);
        }
      });
    }
    if (closeBtn) {
      closeBtn.addEventListener("click", closeBar);
    }

    return {
      equalizer: eq,
      minimizeFromQuickLook: function (media, list, currentTime, shouldPlay) {
        loadTrack(media, list, currentTime, shouldPlay);
      },
      pauseForQuickLook: function () {
        if (audioEl && !audioEl.paused) {
          try { audioEl.pause(); } catch (_e) {}
        }
      },
      isOpen: function () {
        return !!(barEl && !barEl.hidden);
      },
      clearSession: function () {
        closeBar();
        [titleEl, subEl, timeEl].forEach(function (el) {
          if (el) el.textContent = "";
        });
        if (scrubEl) scrubEl.value = "0";
      },
    };
  }

  window.VP_AUDIO_EQ = {
    AudioEqualizer: AudioEqualizer,
    createMiniAudioBar: createMiniAudioBar,
  };
})();
