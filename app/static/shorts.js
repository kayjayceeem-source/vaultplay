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
    var titleEl = document.getElementById("shortsTitle");
    var metaEl = document.getElementById("shortsMeta");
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
      if (!item) return;
      if (titleEl) titleEl.textContent = item.title || "";
      if (metaEl) {
        var dur = Math.round(Number(item.duration_sec || 0));
        var m = Math.floor(dur / 60);
        var s = dur % 60;
        metaEl.textContent = (item.width || 0) + "×" + (item.height || 0) + " · " + m + ":" + (s < 10 ? "0" : "") + s;
      }
      if (favBtn) {
        favBtn.textContent = item.favorite ? "♥" : "♡";
        favBtn.classList.toggle("active", Boolean(item.favorite));
      }
      if (muteBtn) muteBtn.classList.toggle("active", muted);
    }

    function showItem(item) {
      if (!item || !videoA || !videoB) return;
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
        sb.muted = muted;
        sb.currentTime = 0;
        sb.play().catch(function () {});
      } else {
        cur.pause();
        cur.dataset.mediaId = item.id;
        cur.src = url;
        cur.muted = muted;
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

    function step(dir) {
      if (!pool.length) return;
      if (dir < 0) {
        if (histIdx > 0) {
          histIdx -= 1;
          showItem(history[histIdx]);
        }
        return;
      }
      if (histIdx + 1 < history.length) {
        histIdx += 1;
        showItem(history[histIdx]);
        return;
      }
      var curId = histIdx >= 0 && history[histIdx] ? history[histIdx].id : null;
      var nxt = nextFromDeck(curId);
      if (!nxt) return;
      // v1.6.2: with a single Short there is nowhere to go; keep playing instead of restarting.
      if (pool.length === 1 && curId && nxt.id === curId) {
        showEndHint();
        return;
      }
      history.push(nxt);
      histIdx = history.length - 1;
      showItem(nxt);
    }

    function open(items) {
      pool = (items || []).filter(isShortEligible);
      history = [];
      histIdx = -1;
      deck = [];
      if (!pool.length) {
        if (emptyEl) emptyEl.hidden = false;
        if (wrapEl) wrapEl.hidden = true;
        pause();
        return;
      }
      if (emptyEl) emptyEl.hidden = true;
      if (wrapEl) wrapEl.hidden = false;
      refillDeck(null);
      step(1);
    }

    function pause() {
      if (videoA) videoA.pause();
      if (videoB) videoB.pause();
    }

    function clearSession() {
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
      if (titleEl) titleEl.textContent = "";
      if (metaEl) metaEl.textContent = "";
      if (favBtn) {
        favBtn.textContent = "♡";
        favBtn.classList.remove("active");
      }
      if (wrapEl) wrapEl.hidden = true;
      clearTimeout(endHintTimer);
      if (endHintEl) endHintEl.hidden = true;
      preloadLinks.forEach(function (lnk) { if (lnk.parentNode) lnk.parentNode.removeChild(lnk); });
      preloadLinks = [];
    }

    if (prevBtn) prevBtn.addEventListener("click", function () { step(-1); });
    if (nextBtn) nextBtn.addEventListener("click", function () { step(1); });
    if (muteBtn) {
      muteBtn.addEventListener("click", function () {
        muted = !muted;
        if (videoA) videoA.muted = muted;
        if (videoB) videoB.muted = muted;
        muteBtn.classList.toggle("active", muted);
      });
    }
    if (favBtn) {
      favBtn.addEventListener("click", function () {
        var cur = histIdx >= 0 ? history[histIdx] : null;
        if (!cur) return;
        if (typeof opts.onToggleFavorite === "function") {
          opts.onToggleFavorite(cur);
          syncMeta(cur);
        }
      });
    }
    if (openFullBtn) {
      openFullBtn.addEventListener("click", function () {
        var cur = histIdx >= 0 ? history[histIdx] : null;
        if (!cur) return;
        pause();
        if (typeof opts.onOpenFull === "function") opts.onOpenFull(cur);
      });
    }
    if (stageEl) {
      var wheelAccum = 0;
      var wheelLastTs = 0;
      stageEl.addEventListener("wheel", function (ev) {
        if (!viewEl || viewEl.hidden) return;
        ev.preventDefault();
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
        step(dir);
      }, { passive: false });
    }
    document.addEventListener("keydown", function (ev) {
      if (!viewEl || viewEl.hidden) return;
      var tag = ev.target && ev.target.tagName ? ev.target.tagName.toLowerCase() : "";
      if (tag === "input" || tag === "textarea" || tag === "select") return;
      if (ev.key === "ArrowDown") { ev.preventDefault(); step(1); }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); step(-1); }
      else if (ev.key.toLowerCase() === "m") {
        muted = !muted;
        if (videoA) videoA.muted = muted;
        if (videoB) videoB.muted = muted;
        if (muteBtn) muteBtn.classList.toggle("active", muted);
      } else if (ev.key === " ") {
        ev.preventDefault();
        var v = activeVideo();
        if (v) { if (v.paused) v.play().catch(function () {}); else v.pause(); }
      }
    });

    return {
      open: open,
      pause: pause, close: pause,
      clearSession: clearSession,
      step: step,
      isShortEligible: isShortEligible,
    };
  }

  window.VP_SHORTS = { create: createShortsController, createShortsView: createShortsController };
})();
