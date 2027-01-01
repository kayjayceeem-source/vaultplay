/* KeepPlay v1.6.0 — Dedicated Shorts View (portrait <= 4:5, <= 90s, preload next 2, wheel = next/prev). */
(function () {
  "use strict";

  function isShortEligible(item) {
    if (!item) return false;
    var isVideo = item.media_kind === "video" || String(item.mime_type || "").indexOf("video/") === 0;
    if (!isVideo) return false;
    var dur = Number(item.duration_sec || 0);
    if (dur <= 0 || dur > 90.5) return false;
    var w = Number(item.width || 0);
    var h = Number(item.height || 0);
    if (w <= 0 || h <= 0) return false;
    return (w / h) <= 0.805;
  }

  function shuffleCopy(arr) {
    var out = arr.slice();
    for (var i = out.length - 1; i > 0; i--) {
      var j = Math.floor(Math.random() * (i + 1));
      var tmp = out[i];
      out[i] = out[j];
      out[j] = tmp;
    }
    return out;
  }

  function createShortsController(opts) {
    opts = opts || {};
    var viewEl = document.getElementById("shortsView");
    var stageEl = document.getElementById("shortsStage");
    var emptyEl = document.getElementById("shortsEmpty");
    var wrapEl = document.getElementById("shortsPlayerWrap");
    var videoA = document.getElementById("shortsVideoA");
    var videoB = document.getElementById("shortsVideoB");
    var prevBtn = document.getElementById("shortsPrevBtn");
    var nextBtn = document.getElementById("shortsNextBtn");
    var favBtn = document.getElementById("shortsFavBtn");
    var muteBtn = document.getElementById("shortsMuteBtn");
    var openFullBtn = document.getElementById("shortsOpenFullBtn");

    var activeSlot = 0;
    var pool = [];
    var deck = [];
    var history = [];
    var histIdx = -1;
    var muted = false;
    var wheelLockUntil = 0;
    var controls = null;
    var isOpen = false;
    var userPaused = false;
    var inlineEditing = null;

    function currentItem() { return histIdx >= 0 ? history[histIdx] : null; }

    // F067: vertical shorts support the same right-click menu as library cards.
    if (stageEl) {
      stageEl.addEventListener("contextmenu", function (ev) {
        var item = histIdx >= 0 ? history[histIdx] : null;
        if (!item || typeof opts.onCardMenu !== "function") return;
        ev.preventDefault();
        opts.onCardMenu(item, ev.clientX, ev.clientY);
      });
    }
    var preloadLinks = [];

    function activeVideo() { return activeSlot === 0 ? videoA : videoB; }
    function standbyVideo() { return activeSlot === 0 ? videoB : videoA; }

    function streamUrlFor(item) {
      if (!item) return "";
      return item.stream_url || ("/api/media/" + encodeURIComponent(item.id) + "/stream");
    }

    function refillDeck(excludeId) {
      var fresh = shuffleCopy(pool);
      if (fresh.length > 1 && excludeId && fresh[0].id === excludeId) {
        var first = fresh.shift();
        fresh.push(first);
      }
      deck = fresh;
    }

    function nextFromDeck(curId) {
      if (!pool.length) return null;
      if (!deck.length) refillDeck(curId);
      return deck.shift() || null;
    }

    function preloadNextTwo() {
      var candidates = [];
      if (histIdx >= 0 && histIdx + 1 < history.length) candidates.push(history[histIdx + 1]);
      else if (deck.length > 0) candidates.push(deck[0]);
      if (histIdx >= 0 && histIdx + 2 < history.length) candidates.push(history[histIdx + 2]);
      else if (deck.length > 1) candidates.push(deck[1]);

      var sb = standbyVideo();
      if (sb && candidates[0]) {
        var u0 = streamUrlFor(candidates[0]);
        if (sb.dataset.mediaId !== candidates[0].id) {
          sb.dataset.mediaId = candidates[0].id;
          sb.src = u0;
          sb.preload = "auto";
          try { sb.load(); } catch (_e) {}
        }
      }
      // v1.6.1 B6: Chromium does not support <link rel="preload" as="video">.
      preloadLinks.forEach(function (lnk) { if (lnk.parentNode) lnk.parentNode.removeChild(lnk); });
      preloadLinks = [];
    }

    function syncMeta(item) {
      if (!item || !controls) return;
      controls.syncItem(item, histIdx > 0, muted);
    }

    function showItem(item) {
      if (!item || !videoA || !videoB) return;
      closeShortsNotes();
      refreshNotesBadge(item);
      userPaused = false;
      if (endHintEl) endHintEl.hidden = true;
      var sb = standbyVideo();
      var cur = activeVideo();
      var url = streamUrlFor(item);
      if (sb && sb.dataset.mediaId === item.id && sb.src) {
        cur.pause();
        cur.hidden = true;
        cur.classList.remove("active");
        activeSlot = 1 - activeSlot;
        sb.hidden = false;
        sb.classList.add("active");
        sb.muted = muted || volume === 0;
        sb.volume = volume;
        sb.currentTime = 0;
        sb.play().catch(function () {});
      } else {
        cur.pause();
        cur.dataset.mediaId = item.id;
        cur.src = url;
        cur.muted = muted || volume === 0;
        cur.volume = volume;
        cur.hidden = false;
        cur.classList.add("active");
        if (sb) { sb.pause(); sb.hidden = true; sb.classList.remove("active"); }
        cur.play().catch(function () {});
      }
      syncMeta(item);
      preloadNextTwo();
    }

    // v1.6.2: tell the user there is no next Short instead of silently doing nothing.
    var endHintEl = null;
    var endHintTimer = 0;
    function showEndHint() {
      if (!stageEl) return;
      if (!endHintEl) {
        endHintEl = document.createElement("div");
        endHintEl.className = "shorts-end-hint";
        endHintEl.setAttribute("data-testid", "shorts-end-hint");
        endHintEl.setAttribute("role", "status");
        endHintEl.textContent = "마지막 쇼츠입니다";
        stageEl.appendChild(endHintEl);
      }
      endHintEl.hidden = false;
      clearTimeout(endHintTimer);
      endHintTimer = setTimeout(function () { endHintEl.hidden = true; }, 1600);
    }

    // Change history without starting intermediate videos when inputs arrive together.
    function advance(dir) {
      if (!pool.length) return null;
      if (dir < 0) {
        if (histIdx > 0) {
          histIdx -= 1;
          return history[histIdx];
        }
        return null;
      }
      if (histIdx + 1 < history.length) {
        histIdx += 1;
        return history[histIdx];
      }
      var curId = histIdx >= 0 && history[histIdx] ? history[histIdx].id : null;
      var nxt = nextFromDeck(curId);
      if (!nxt) return null;
      // v1.6.2: with a single Short there is nowhere to go; keep playing instead of restarting.
      if (pool.length === 1 && curId && nxt.id === curId) {
        showEndHint();
        return null;
      }
      history.push(nxt);
      histIdx = history.length - 1;
      return nxt;
    }

    function step(dir) {
      var item = advance(dir);
      if (item) showItem(item);
    }

    // The centered frame and all controls stay fixed. Only the video moves and fades.
    var frameEl = document.getElementById("shortsFrame");
    var queuedSteps = [];
    var transitionAnimations = [];
    var transitionPhase = "idle";
    var transitionDirection = 1;
    var BLACKOUT_MS = 120;
    var REVEAL_MS = 180;
    var SCROLL_DISTANCE = 0.15;
    var SCROLL_EASING = "cubic-bezier(0.22, 0.61, 0.36, 1)";

    function stopTransitionAnimations() {
      transitionAnimations.forEach(function (animation) { animation.cancel(); });
      transitionAnimations = [];
    }

    function cancelTransition() {
      queuedSteps = [];
      stopTransitionAnimations();
      transitionPhase = "idle";
    }

    function translate(y) {
      return "translate3d(0, " + y + "px, 0)";
    }

    function animatePhase(reveal) {
      var duration = reveal ? REVEAL_MS : BLACKOUT_MS;
      var video = activeVideo();
      var distance = (frameEl ? frameEl.offsetHeight : video.offsetHeight) * SCROLL_DISTANCE;
      var offset = (reveal ? 1 : -1) * transitionDirection * distance;
      stopTransitionAnimations();

      var animation = video.animate([
        { opacity: reveal ? 0 : 1, transform: translate(reveal ? offset : 0) },
        { opacity: reveal ? 1 : 0, transform: translate(reveal ? 0 : offset) }
      ], { duration: duration, easing: SCROLL_EASING, fill: "forwards" });
      transitionAnimations.push(animation);
      animation.onfinish = function () {
        if (transitionAnimations[0] !== animation) return;
        if (!reveal) {
          finishScrollOut();
          return;
        }
        stopTransitionAnimations();
        transitionPhase = "idle";
      };
    }

    function finishScrollOut() {
      transitionPhase = "in";
      var before = histIdx;
      var target = null;
      var directions = queuedSteps;
      queuedSteps = [];
      directions.forEach(function (d) {
        var next = advance(d);
        if (next) target = next;
      });
      if (histIdx !== before) transitionDirection = histIdx > before ? 1 : -1;
      if (target && isOpen) showItem(target);
      if (controls) controls.wake();
      animatePhase(true);
    }

    function navigateDuringReveal(dir) {
      var before = histIdx;
      step(dir);
      if (histIdx === before) return;

      var previous = transitionAnimations[0];
      if (!previous || dir !== transitionDirection) {
        transitionDirection = dir;
        animatePhase(true);
        return;
      }

      // Carry the current fade-in over to the latest video without a flash.
      var replacement = activeVideo().animate(previous.effect.getKeyframes(), {
        duration: REVEAL_MS, easing: SCROLL_EASING, fill: "forwards"
      });
      var start = previous.startTime;
      previous.cancel();
      transitionAnimations[0] = replacement;
      replacement.onfinish = function () {
        if (transitionAnimations[0] !== replacement) return;
        stopTransitionAnimations();
        transitionPhase = "idle";
      };
      if (start !== null) {
        replacement.startTime = start;
      }
    }

    function navigate(dir) {
      if (!pool.length || !isOpen) return;
      var reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      var video = activeVideo();
      if (!video || reduced || !currentItem() || typeof video.animate !== "function") {
        cancelTransition();
        step(dir);
        return;
      }

      // During fade-in, switch straight to the newest target.
      if (transitionPhase === "in") {
        navigateDuringReveal(dir);
        return;
      }

      if (transitionPhase === "out") {
        queuedSteps.push(dir);
        return;
      }

      if ((dir < 0 && histIdx <= 0) || (dir > 0 && pool.length === 1)) {
        step(dir);
        return;
      }

      transitionPhase = "out";
      transitionDirection = dir;
      queuedSteps = [dir];
      animatePhase(false);
    }

    function open(items) {
      cancelTransition();
      isOpen = true;
      userPaused = false;
      if (endHintEl) endHintEl.hidden = true;
      pool = (items || []).filter(isShortEligible);
      history = [];
      histIdx = -1;
      deck = [];
      if (!pool.length) {
        if (emptyEl) emptyEl.hidden = false;
        if (wrapEl) wrapEl.hidden = true;
        pause();
        if (controls) controls.clear();
        return;
      }
      if (emptyEl) emptyEl.hidden = true;
      if (wrapEl) wrapEl.hidden = false;
      refillDeck(null);
      step(1);
    }

    function pause() {
      cancelTransition();
      if (videoA) videoA.pause();
      if (videoB) videoB.pause();
    }

    function togglePlay() {
      var v = activeVideo();
      if (!v || !currentItem()) return;
      if (v.paused) {
        userPaused = false;
        v.play().catch(function () {});
      } else {
        userPaused = true;
        v.pause();
      }
      if (controls) {
        controls.syncPause();
        controls.wake();
      }
    }

    function syncState() {
      if (controls) controls.syncState(muted);
    }

    var volume = 1;

    function applyVolume() {
      var silent = muted || volume === 0;
      [videoA, videoB].forEach(function (v) {
        if (!v) return;
        v.volume = volume;
        v.muted = silent;
      });
      var slider = document.getElementById("shortsVolumeSlider");
      if (slider) slider.value = String(silent ? 0 : volume);
    }

    function toggleMute() {
      muted = !muted;
      if (!muted && volume === 0) volume = 1;
      applyVolume();
      syncState();
    }

    function toggleFavorite() {
      var cur = currentItem();
      if (!cur || typeof opts.onToggleFavorite !== "function") return;
      var result = opts.onToggleFavorite(cur);
      syncState();
      if (result && typeof result.then === "function") {
        result.then(syncState, syncState);
      }
    }

    function setNotesBadge(n) {
      var badge = document.getElementById("shortsNotesBadge");
      if (!badge) return;
      badge.textContent = n > 0 ? String(n) : "";
      badge.hidden = !(n > 0);
    }

    function refreshNotesBadge(item) {
      setNotesBadge(0);
      if (!item || !window.VP_NOTES) return;
      var id = String(item.id);
      window.VP_NOTES.count(id, function (n) {
        var cur = currentItem();
        if (cur && String(cur.id) === id) setNotesBadge(n);
      });
    }

    function closeShortsNotes() {
      if (window.VP_NOTES && window.VP_NOTES.isOpen()) window.VP_NOTES.close();
      var btn = document.getElementById("shortsNotesBtn");
      if (btn) btn.setAttribute("aria-pressed", "false");
    }

    function toggleShortsNotes() {
      if (!window.VP_NOTES) return;
      if (window.VP_NOTES.isOpen()) {
        closeShortsNotes();
        return;
      }
      var item = currentItem();
      if (!item) return;
      var id = String(item.id);
      window.VP_NOTES.open({
        mediaId: id,
        video: activeVideo(),
        host: stageEl,
        onCount: function (n) {
          var cur = currentItem();
          if (cur && String(cur.id) === id) setNotesBadge(n);
        },
        onClose: function () {
          var btn = document.getElementById("shortsNotesBtn");
          if (btn) btn.setAttribute("aria-pressed", "false");
        }
      });
      var btn = document.getElementById("shortsNotesBtn");
      if (btn) btn.setAttribute("aria-pressed", "true");
    }

    function back() {
      if (typeof opts.onBack === "function") opts.onBack();
    }

    function close() {
      isOpen = false;
      if (inlineEditing) {
        inlineEditing = null;
        viewEl.classList.remove("shorts-editing");
        stageEl.inert = false;
        if (typeof opts.onCloseEdit === "function") opts.onCloseEdit();
      }
      closeShortsNotes();
      setNotesBadge(0);
      pause();
      if (controls) controls.clear();
      clearTimeout(endHintTimer);
      if (endHintEl) endHintEl.hidden = true;
    }

    // Account switch / logout: close Shorts and drop every trace of the previous
    // account's media (v1.6.3.1 behavior), including the top-bar video title.
    function clearSession() {
      close();
      [videoA, videoB].forEach(function (v, index) {
        if (!v) return;
        v.pause();
        v.removeAttribute("src");
        v.removeAttribute("poster");
        v.removeAttribute("data-media-id");
        try { v.load(); } catch (_e) {}
        v.hidden = index !== 0;
        v.classList.toggle("active", index === 0);
      });
      activeSlot = 0;
      pool = [];
      deck = [];
      history = [];
      histIdx = -1;
      userPaused = false;
      if (wrapEl) wrapEl.hidden = true;
      preloadLinks.forEach(function (lnk) { if (lnk.parentNode) lnk.parentNode.removeChild(lnk); });
      preloadLinks = [];
    }

    if (prevBtn) prevBtn.addEventListener("click", function () { navigate(-1); });
    if (nextBtn) nextBtn.addEventListener("click", function () { navigate(1); });
    if (muteBtn) muteBtn.addEventListener("click", toggleMute);
    var notesButton = document.getElementById("shortsNotesBtn");
    if (notesButton) notesButton.addEventListener("click", toggleShortsNotes);
    var volumeSlider = document.getElementById("shortsVolumeSlider");
    if (volumeSlider) {
      volumeSlider.addEventListener("input", function () {
        volume = Math.max(0, Math.min(1, Number(volumeSlider.value) || 0));
        muted = volume === 0;
        applyVolume();
        syncState();
      });
    }
    if (favBtn) favBtn.addEventListener("click", toggleFavorite);
    if (openFullBtn) {
      openFullBtn.addEventListener("click", function () {
        var cur = histIdx >= 0 ? history[histIdx] : null;
        if (!cur) return;
        if (controls) controls.closeDialog();
        userPaused = true;
        pause();
        if (controls) controls.syncPause();
        if (typeof opts.onOpenFull === "function") opts.onOpenFull(cur);
      });
    }
    if (stageEl) {
      var wheelAccum = 0;
      var wheelLastTs = 0;
      stageEl.addEventListener("wheel", function (ev) {
        if (!viewEl || viewEl.hidden) return;
        ev.preventDefault();
        if (controls && (controls.dialogOpen() || controls.externalOverlayOpen())) return;
        var now = Date.now();
        if (now < wheelLockUntil) return;
        if (now - wheelLastTs > 260 || (wheelAccum !== 0 && (wheelAccum > 0) !== (ev.deltaY > 0))) {
          wheelAccum = 0;
        }
        wheelLastTs = now;
        wheelAccum += ev.deltaY;
        if (Math.abs(wheelAccum) < 48) return;
        var dir = wheelAccum > 0 ? 1 : -1;
        wheelAccum = 0;
        wheelLockUntil = now + 260;
        navigate(dir);
      }, { passive: false });

      // v1.7.3: Vertical touch swipe for mobile Shorts (YouTube Mobile convention: swipe up = next, down = prev)
      var touchStartY = 0;
      var touchStartX = 0;
      var touchStartTs = 0;
      var touchActive = false;
      stageEl.addEventListener("touchstart", function (ev) {
        if (!viewEl || viewEl.hidden || !ev.touches || ev.touches.length !== 1) return;
        if (controls && (controls.dialogOpen() || controls.externalOverlayOpen())) return;
        var tgt = ev.target;
        if (tgt && tgt.closest && tgt.closest("button, input, textarea, select, [role='slider']")) return;
        var sx = ev.touches[0].clientX;
        // Leave 32px edge margins free for iOS Safari / Android browser back-swipe navigation
        if (sx < 32 || sx > (window.innerWidth - 32)) return;
        touchStartY = ev.touches[0].clientY;
        touchStartX = sx;
        touchStartTs = Date.now();
        touchActive = true;
      }, { passive: true });
      stageEl.addEventListener("touchend", function (ev) {
        if (!touchActive || !ev.changedTouches || !ev.changedTouches.length) return;
        touchActive = false;
        var dy = ev.changedTouches[0].clientY - touchStartY;
        var dx = ev.changedTouches[0].clientX - touchStartX;
        var dt = Math.max(1, Date.now() - touchStartTs);
        // Require clear vertical swipe (>=50px or fast flick >=34px in <220ms) so horizontal nav never conflicts
        if (Math.abs(dy) < 34 || Math.abs(dy) < Math.abs(dx) * 1.5) return;
        if (Math.abs(dy) < 50 && dt > 220) return;
        var now = Date.now();
        if (now < wheelLockUntil) return;
        wheelLockUntil = now + 260;
        navigate(dy < 0 ? 1 : -1);
      }, { passive: true });
      stageEl.addEventListener("touchcancel", function () { touchActive = false; }, { passive: true });
    }
    function shortcutKey(ev) {
      var key = String(ev.key || "").toLowerCase();
      // Physical letter shortcuts also work while a Korean input method is active.
      if (/^[가-힣ㄱ-ㅎㅏ-ㅣ]$/.test(key) && /^Key[A-Z]$/.test(ev.code || "")) {
        return ev.code.slice(3).toLowerCase();
      }
      return key;
    }

    function handleShortcut(ev, key) {
      if (key === "arrowdown") { ev.preventDefault(); navigate(1); }
      else if (key === "arrowup") { ev.preventDefault(); navigate(-1); }
      else if (key === "arrowleft" || key === "arrowright") {
        ev.preventDefault();
        if (controls) controls.seekRelative(key === "arrowleft" ? -5 : 5);
      } else if (key === "m") {
        if (!ev.repeat) toggleMute();
      } else if (key === "f") {
        if (!ev.repeat) toggleFavorite();
      } else if (key === " ") {
        ev.preventDefault();
        if (!ev.repeat) togglePlay();
      } else if (key === "e" && !ev.repeat && currentItem()) {
        callItem("onEdit");
      } else if (key === "i" && !ev.repeat && controls) {
        controls.openDialog("info");
      } else if (key === "escape" && controls && !ev.repeat) {
        ev.preventDefault();
        if (!controls.closeTransient()) back();
      }
    }

    document.addEventListener("keydown", function (ev) {
      if (!viewEl || viewEl.hidden || !isOpen || ev.defaultPrevented) return;
      if (ev.ctrlKey || ev.metaKey || ev.altKey || ev.isComposing) return;
      var target = ev.target;
      var tag = target && target.tagName ? target.tagName.toLowerCase() : "";
      if (inlineEditing) return;
      if (controls && (controls.externalOverlayOpen() || controls.dialogOpen())) return;
      if (target && target.isContentEditable) return;
      var key = shortcutKey(ev);
      if (tag === "input" || tag === "textarea" || tag === "select") {
        // The seek slider owns its arrow keys; Space still pauses or resumes.
        if (!target || target.id !== "shortsSeek" || key !== " ") return;
      }
      handleShortcut(ev, key);
      if (controls && transitionPhase !== "out") controls.wake();
    });

    function finishInlineEdit(session) {
      if (inlineEditing !== session) return;
      inlineEditing = null;
      viewEl.classList.remove("shorts-editing");
      stageEl.inert = false;
      if (!isOpen) return;
      var v = session.video;
      if (currentItem() && currentItem().id === session.item.id && v === activeVideo()) {
        if (Math.abs(v.currentTime - session.time) > 0.01) v.currentTime = session.time;
        userPaused = !session.wasPlaying;
        if (session.wasPlaying) v.play().catch(function () {});
        else v.pause();
      }
      if (controls) {
        controls.syncPause();
        controls.wake();
      }
      var editButton = document.getElementById("shortsEditBtn");
      if (editButton && !viewEl.hidden) editButton.focus({ preventScroll: true });
    }

    function callItem(name) {
      var cur = currentItem();
      if (!cur || typeof opts[name] !== "function") return;
      if (name === "onEdit") {
        if (inlineEditing) return;
        var v = activeVideo();
        var session = {
          item: cur,
          video: v,
          time: v ? v.currentTime : 0,
          wasPlaying: !!(v && !v.paused && !userPaused)
        };
        userPaused = true;
        pause();
        inlineEditing = session;
        viewEl.classList.add("shorts-editing");
        if (controls) controls.stopTimer();
        var opened = opts.onEdit(cur, {
          host: viewEl,
          currentTime: session.time,
          onClose: function () { finishInlineEdit(session); }
        });
        if (opened !== false) {
          // The editor is a sibling of the stage, so only the underlying Shorts controls are inert.
          stageEl.inert = true;
        } else {
          finishInlineEdit(session);
          return;
        }
        if (controls) controls.syncPause();
        return;
      }
      opts[name](cur);
      if (controls) controls.syncPause();
    }

    if (window.VP_SHORTS_CONTROLS) {
      controls = window.VP_SHORTS_CONTROLS.create({
        videos: [videoA, videoB],
        video: activeVideo,
        isOpen: function () { return isOpen; },
        userPaused: function () { return userPaused; },
        togglePlay: togglePlay,
        callItem: callItem,
        back: back
      });
    }

    return {
      open: open,
      pause: pause,
      close: close,
      clearSession: clearSession,
      step: step,
      isShortEligible: isShortEligible,
    };
  }

  window.VP_SHORTS = { create: createShortsController, createShortsView: createShortsController };
})();
