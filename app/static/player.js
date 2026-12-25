/* VaultPlay cinema player — Range-streamed LFMEv2 playback, resume, speed, queue. */
(function () {
  "use strict";

  const SPEEDS = [0.75, 1.0, 1.25, 1.5, 2.0];

  function formatTime(sec) {
    const s = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const mm = h > 0 ? String(m).padStart(2, "0") : String(m);
    const ss = String(r).padStart(2, "0");
    return h > 0 ? h + ":" + mm + ":" + ss : mm + ":" + ss;
  }

  function createPlayer(hooks) {
    const overlay = document.getElementById("playerOverlay");
    const video = document.getElementById("videoEl");
    const titleEl = document.getElementById("playerTitle");
    const metaEl = document.getElementById("playerMeta");
    const favBtn = document.getElementById("playerFav");
    const closeBtn = document.getElementById("playerClose");
    const queueBtn = document.getElementById("playerQueueBtn");
    const queueDrawer = document.getElementById("queueDrawer");
    const queueClose = document.getElementById("queueClose");
    const queueCount = document.getElementById("queueCount");
    const queueList = document.getElementById("queueList");
    const autoplayToggle = document.getElementById("autoplayToggle");
    const playToggleBtn = document.getElementById("playToggleBtn");
    const skipBackBtn = document.getElementById("skipBackBtn");
    const skipFwdBtn = document.getElementById("skipFwdBtn");
    const nextBtn = document.getElementById("nextBtn");
    const speedBtn = document.getElementById("speedBtn");
    const muteBtn = document.getElementById("muteBtn");
    const pipBtn = document.getElementById("pipBtn");
    const shortcutsBtn = document.getElementById("shortcutsBtn");
    const shortcutsPop = document.getElementById("shortcutsPop");
    const seekSlider = document.getElementById("seekSlider");
    const timeCur = document.getElementById("timeCur");
    const timeDur = document.getElementById("timeDur");
    const resumeBanner = document.getElementById("resumeBanner");
    const resumeText = document.getElementById("resumeText");
    const resumeApplyBtn = document.getElementById("resumeApplyBtn");
    const resumeDismissBtn = document.getElementById("resumeDismissBtn");
    const bufferingEl = document.getElementById("playerBuffering");
    const errorEl = document.getElementById("playerError");
    const errorText = document.getElementById("playerErrorText");
    const retryBtn = document.getElementById("playerRetryBtn");
    const downloadBtn = document.getElementById("playerDownloadBtn");
    const qualityBtn = document.getElementById("playerQualityBtn");

    // "proxy" (720p, default when available) or "original".
    let qualityPref = "proxy";
    let warmedNextId = null;

    function thumbFor(item) {
      if (window.VP_VIEWS && window.VP_VIEWS.thumbSrc) return window.VP_VIEWS.thumbSrc(item);
      return item.thumb_url;
    }

    function setBuffering(on) {
      if (bufferingEl) bufferingEl.hidden = !on;
    }

    function showError(message) {
      setBuffering(false);
      if (errorText) errorText.textContent = message;
      if (errorEl) errorEl.hidden = false;
    }

    function hideError() {
      if (errorEl) errorEl.hidden = true;
    }

    function streamUrlFor(item) {
      const base = "/api/media/" + encodeURIComponent(item.id) + "/stream";
      return base + (qualityPref === "original" ? "?quality=original" : "?quality=proxy");
    }

    function syncQualityBtn(item) {
      if (!qualityBtn) return;
      qualityBtn.hidden = !(item && item.has_proxy);
      const original = qualityPref === "original";
      qualityBtn.textContent = original ? "원본" : "720p";
      qualityBtn.setAttribute("aria-pressed", original ? "true" : "false");
    }

    function startPlayback() {
      const p = video.play();
      if (p && typeof p.catch === "function") {
        p.catch(function (err) {
          // Autoplay blocks and aborts from a new load are not playback failures.
          if (err && (err.name === "AbortError" || err.name === "NotAllowedError")) return;
          showError("영상을 재생하지 못했어요. 다시 시도해 주세요.");
        });
      }
    }

    // Warm only the first bytes of the next queue item, after current canplay.
    function warmNextItem() {
      const next = queue[currentIdx + 1];
      if (!next || warmedNextId === next.id) return;
      warmedNextId = next.id;
      fetch("/api/media/" + encodeURIComponent(next.id) + "/stream", {
        credentials: "same-origin",
        headers: { Range: "bytes=0-1" },
        priority: "low",
      }).then(function (r) {
        if (r.body && r.body.cancel) r.body.cancel();
      }).catch(function () {});
    }

    let queue = [];
    let currentIdx = -1;
    let speedIdx = 1;
    let pendingResumeSec = 0;
    let lastSavedAt = 0;
    let seeking = false;

    function currentItem() {
      return currentIdx >= 0 && currentIdx < queue.length ? queue[currentIdx] : null;
    }

    function syncPlayState() {
      const playing = !video.paused && !video.ended;
      playToggleBtn.dataset.playing = playing ? "true" : "false";
    }

    function renderQueue() {
      queueList.textContent = "";
      queueCount.textContent = queue.length + "개 영상";
      queue.forEach(function (item, idx) {
        const li = document.createElement("li");
        li.className = "queue-item" + (idx === currentIdx ? " active" : "");
        li.dataset.index = String(idx);

        const img = document.createElement("img");
        img.src = thumbFor(item);
        img.alt = "";
        img.loading = "lazy";
        img.decoding = "async";
        li.appendChild(img);

        const txt = document.createElement("div");
        txt.className = "queue-item-text";
        const strong = document.createElement("strong");
        strong.textContent = item.title;
        const small = document.createElement("small");
        small.textContent = (item.channel || "MeTube") + " · " + formatTime(item.duration_sec);
        txt.appendChild(strong);
        txt.appendChild(small);
        li.appendChild(txt);

        li.addEventListener("click", function () {
          loadIndex(idx);
        });
        queueList.appendChild(li);
      });
    }

    function saveProgress(force) {
      const item = currentItem();
      if (!item) return;
      const now = Date.now();
      if (!force && now - lastSavedAt < 4000) return;
      const pos = Number(video.currentTime || 0);
      const dur = Number(video.duration || item.duration_sec || 0);
      if (!Number.isFinite(pos) || pos < 0) return;
      lastSavedAt = now;
      item.position_sec = pos;
      window.VP_API.putProgress(item.id, pos, dur, true).catch(function () {});
      if (typeof hooks.onProgressSaved === "function") {
        hooks.onProgressSaved(item.id, pos);
      }
    }

    function loadIndex(idx) {
      if (idx < 0 || idx >= queue.length) return;
      if (typeof hooks.onBeforeLoad === "function") {
        hooks.onBeforeLoad();
      }
      currentIdx = idx;
      const item = queue[idx];
      titleEl.textContent = item.title;
      const resLabel = item.height ? item.height + "p" : "";
      metaEl.textContent = [item.channel || "MeTube", resLabel, formatTime(item.duration_sec)]
        .filter(Boolean)
        .join(" · ");
      favBtn.setAttribute("aria-pressed", item.favorite ? "true" : "false");

      resumeBanner.hidden = true;
      pendingResumeSec = 0;
      if (item.position_sec && item.position_sec >= 1.5 && item.position_sec < item.duration_sec - 1.0) {
        pendingResumeSec = item.position_sec;
        resumeText.textContent = formatTime(pendingResumeSec) + "부터 이어볼까요?";
        resumeBanner.hidden = false;
      }

      if (window.VP_VIEWS && window.VP_VIEWS.stopAllHoverPreviews) {
        window.VP_VIEWS.stopAllHoverPreviews();
      }
      hideError();
      setBuffering(true);
      // Poster = already-cached thumbnail, so the stage never flashes black.
      video.poster = thumbFor(item);
      if (downloadBtn) {
        downloadBtn.href = "/api/media/" + encodeURIComponent(item.id) + "/download";
      }
      syncQualityBtn(item);
      video.src = streamUrlFor(item);
      video.playbackRate = SPEEDS[speedIdx];
      speedBtn.textContent = SPEEDS[speedIdx].toFixed(2).replace(/0$/, "") + "x";
      timeCur.textContent = "0:00";
      timeDur.textContent = formatTime(item.duration_sec);
      seekSlider.value = "0";
      seekSlider.max = String(item.duration_sec || 100);
      video.load();
      startPlayback();
      renderQueue();
      // Prefetch neighbor metadata/comments (lightweight JSON only).
      if (window.VP_VIEWS && window.VP_VIEWS.prefetchMediaMeta) {
        [idx - 1, idx + 1].forEach(function (n) {
          if (n >= 0 && n < queue.length) window.VP_VIEWS.prefetchMediaMeta(queue[n].id);
        });
      }
      if (typeof hooks.onItemLoaded === "function") hooks.onItemLoaded(item);
    }

    function open(items, startIdx) {
      queue = items.slice();
      overlay.hidden = false;
      shortcutsPop.hidden = true;
      loadIndex(startIdx >= 0 ? startIdx : 0);
    }

    function close(options) {
      const keepToast = options && options.keepToast;
      if (typeof hooks.onBeforeClose === "function") {
        hooks.onBeforeClose();
      }
      saveProgress(true);
      video.pause();
      video.removeAttribute("src");
      video.removeAttribute("poster");
      video.load();
      setBuffering(false);
      hideError();
      overlay.hidden = true;
      queueDrawer.hidden = true;
      shortcutsPop.hidden = true;
      if (typeof hooks.onClose === "function") {
        hooks.onClose({ keepToast: Boolean(keepToast) });
      }
    }

    function skip(deltaSec) {
      if (!Number.isFinite(video.duration)) return;
      const next = Math.min(Math.max(0, video.currentTime + deltaSec), video.duration);
      video.currentTime = next;
      saveProgress(true);
    }

    function playNext() {
      if (currentIdx + 1 < queue.length) {
        saveProgress(true);
        loadIndex(currentIdx + 1);
      } else if (typeof hooks.onToast === "function") {
        hooks.onToast("재생 큐의 마지막 영상이에요.");
      }
    }

    function cycleSpeed() {
      speedIdx = (speedIdx + 1) % SPEEDS.length;
      const rate = SPEEDS[speedIdx];
      video.playbackRate = rate;
      speedBtn.textContent = rate.toFixed(2).replace(/0$/, "") + "x";
      if (typeof hooks.onToast === "function") {
        hooks.onToast("재생 속도 " + speedBtn.textContent);
      }
    }

    playToggleBtn.addEventListener("click", function () {
      if (video.paused) startPlayback();
      else video.pause();
    });

    ["loadstart", "waiting", "stalled"].forEach(function (name) {
      video.addEventListener(name, function () {
        if (!overlay.hidden && !(errorEl && !errorEl.hidden)) setBuffering(true);
      });
    });
    ["playing", "canplay", "pause", "error"].forEach(function (name) {
      video.addEventListener(name, function () {
        setBuffering(false);
      });
    });
    video.addEventListener("canplay", warmNextItem);
    video.addEventListener("error", function () {
      if (!video.getAttribute("src")) return; // cleared on close
      showError("영상을 불러오지 못했어요. 다시 시도하거나 원본으로 전환해 보세요.");
    });
    if (retryBtn) {
      retryBtn.addEventListener("click", function () {
        const item = currentItem();
        if (!item) return;
        const at = video.currentTime;
        hideError();
        setBuffering(true);
        video.src = streamUrlFor(item);
        video.load();
        if (at > 0) video.currentTime = at;
        startPlayback();
      });
    }
    if (qualityBtn) {
      qualityBtn.addEventListener("click", function () {
        const item = currentItem();
        if (!item) return;
        qualityPref = qualityPref === "original" ? "proxy" : "original";
        // Snapshot playback state BEFORE swapping src so the switch is seamless.
        const at = video.currentTime;
        const wasPlaying = !video.paused;
        const rate = video.playbackRate;
        const wasMuted = video.muted;
        const vol = video.volume;
        hideError();
        setBuffering(true);
        syncQualityBtn(item);
        // Keep the current frame visible: freeze it as the poster while loading.
        try {
          if (video.videoWidth > 0 && video.readyState >= 2) {
            const canvas = document.createElement("canvas");
            canvas.width = video.videoWidth;
            canvas.height = video.videoHeight;
            canvas.getContext("2d").drawImage(video, 0, 0);
            video.poster = canvas.toDataURL("image/jpeg", 0.85);
          }
        } catch (_err) {
          video.poster = thumbFor(item);
        }
        video.src = streamUrlFor(item);
        video.load();
        video.addEventListener("loadedmetadata", function restore() {
          video.removeEventListener("loadedmetadata", restore);
          video.playbackRate = rate;
          video.muted = wasMuted;
          video.volume = vol;
          if (at > 0) video.currentTime = at;
          if (wasPlaying) startPlayback();
        });
      });
    }
    if (downloadBtn) {
      downloadBtn.addEventListener("click", function (ev) {
        if (!currentItem()) ev.preventDefault();
      });
    }
    skipBackBtn.addEventListener("click", function () {
      skip(-10);
    });
    skipFwdBtn.addEventListener("click", function () {
      skip(10);
    });
    nextBtn.addEventListener("click", playNext);
    speedBtn.addEventListener("click", cycleSpeed);
    muteBtn.addEventListener("click", function () {
      video.muted = !video.muted;
      muteBtn.setAttribute("aria-pressed", video.muted ? "true" : "false");
    });
    pipBtn.addEventListener("click", function () {
      if (document.pictureInPictureElement) {
        document.exitPictureInPicture().catch(function () {});
      } else if (typeof video.requestPictureInPicture === "function") {
        video.requestPictureInPicture().catch(function () {
          if (typeof hooks.onToast === "function") {
            hooks.onToast("이 브라우저에서는 PiP를 바로 열 수 없어요.");
          }
        });
      }
    });
    shortcutsBtn.addEventListener("click", function () {
      shortcutsPop.hidden = !shortcutsPop.hidden;
    });
    closeBtn.addEventListener("click", function () {
      close();
    });
    queueBtn.addEventListener("click", function () {
      queueDrawer.hidden = !queueDrawer.hidden;
    });
    queueClose.addEventListener("click", function () {
      queueDrawer.hidden = true;
    });

    favBtn.addEventListener("click", function () {
      const item = currentItem();
      if (!item || typeof hooks.onToggleFavorite !== "function") return;
      hooks.onToggleFavorite(item.id, function (newVal) {
        item.favorite = newVal;
        favBtn.setAttribute("aria-pressed", newVal ? "true" : "false");
      });
    });

    resumeApplyBtn.addEventListener("click", function () {
      if (pendingResumeSec > 0) {
        video.currentTime = pendingResumeSec;
      }
      resumeBanner.hidden = true;
    });
    resumeDismissBtn.addEventListener("click", function () {
      resumeBanner.hidden = true;
    });

    seekSlider.addEventListener("input", function () {
      seeking = true;
      timeCur.textContent = formatTime(Number(seekSlider.value));
    });
    seekSlider.addEventListener("change", function () {
      video.currentTime = Number(seekSlider.value);
      seeking = false;
      saveProgress(true);
    });

    video.addEventListener("loadedmetadata", function () {
      if (Number.isFinite(video.duration) && video.duration > 0) {
        seekSlider.max = String(video.duration);
        timeDur.textContent = formatTime(video.duration);
      }
    });
    video.addEventListener("timeupdate", function () {
      if (!seeking) {
        seekSlider.value = String(video.currentTime || 0);
        timeCur.textContent = formatTime(video.currentTime);
      }
      saveProgress(false);
    });
    video.addEventListener("play", syncPlayState);
    video.addEventListener("pause", function () {
      syncPlayState();
      saveProgress(true);
    });
    video.addEventListener("ended", function () {
      syncPlayState();
      saveProgress(true);
      if (autoplayToggle.checked && currentIdx + 1 < queue.length && !(hooks.isEditing && hooks.isEditing())) {
        loadIndex(currentIdx + 1);
      }
    });

    document.addEventListener("keydown", function (ev) {
      if (overlay.hidden) return;
      if (hooks.isEditing && hooks.isEditing()) return;
      if (ev.target && ["INPUT", "TEXTAREA"].includes(ev.target.tagName)) return;
      if (ev.key === "Escape") {
        ev.preventDefault();
        close();
      } else if (ev.key === " " || ev.key === "k" || ev.key === "K") {
        ev.preventDefault();
        if (video.paused) startPlayback();
        else video.pause();
      } else if (ev.key === "ArrowLeft" || ev.key === "j" || ev.key === "J") {
        ev.preventDefault();
        skip(-10);
      } else if (ev.key === "ArrowRight" || ev.key === "l" || ev.key === "L") {
        ev.preventDefault();
        skip(10);
      } else if (ev.key === "m" || ev.key === "M") {
        video.muted = !video.muted;
      } else if (ev.key === "n" || ev.key === "N") {
        playNext();
      } else if (ev.key === "?") {
        shortcutsPop.hidden = !shortcutsPop.hidden;
      }
    });

    // Seek once metadata is ready (used by "원본 영상 열기" from a captured frame).
    function seekWhenReady(sec) {
      if (!Number.isFinite(sec) || sec < 0) return;
      const apply = function () {
        video.currentTime = sec;
        resumeBanner.hidden = true;
      };
      if (video.readyState >= 1) apply();
      else video.addEventListener("loadedmetadata", apply, { once: true });
    }

    return {
      open: open,
      close: close,
      seekWhenReady: seekWhenReady,
      currentItem: currentItem,
      isOpen: function () {
        return !overlay.hidden;
      },
      formatTime: formatTime,
    };
  }

  window.VP_PLAYER = { createPlayer: createPlayer, formatTime: formatTime };
})();
