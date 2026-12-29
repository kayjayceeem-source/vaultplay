/* Shorts presentation controls. Playback and preloading remain in shorts.js. */
(function () {
  "use strict";

  var HINT_KEY = "kp_shorts_hint_seen_v1";
  var IDLE_MS = 2500;

  function timeText(value) {
    var sec = Math.max(0, Math.floor(Number(value) || 0));
    var rest = sec % 60;
    return Math.floor(sec / 60) + ":" + (rest < 10 ? "0" : "") + rest;
  }

  function dateText(value) {
    if (!value) return "날짜 정보 없음";
    var s = String(value);
    var d = new Date(s);
    if (/[zZ]$|[+-]\d{2}:?\d{2}$/.test(s) && !isNaN(d.getTime())) {
      return d.getFullYear() + ". " + (d.getMonth() + 1) + ". " + d.getDate() + ".";
    }
    var m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s);
    return m ? Number(m[1]) + ". " + Number(m[2]) + ". " + Number(m[3]) + "." : "날짜 정보 없음";
  }

  function create(api) {
    var $ = function (id) { return document.getElementById(id); };
    var view = $("shortsView");
    if (!view) return null;
    var item = null;
    var idleTimer = 0;
    var dragging = false;
    var dialog = null;
    var dialogTrigger = null;
    var hintSeen = false;

    function setText(id, value) {
      var el = $(id);
      var text = String(value);
      if (el && el.textContent !== text) el.textContent = text;
    }

    function setTip(el, tip) {
      if (el) el.setAttribute("data-uk-tip", tip);
    }

    function on(id, event, fn) {
      var el = $(id);
      if (el) el.addEventListener(event, fn);
    }

    function isViewOpen() {
      return !view.hidden && api.isOpen();
    }

    function externalOverlayOpen() {
      var ql = $("quickLookOverlay");
      if (ql && !ql.hidden) return true;
      return ["modalLayer", "compressModal", "vaultUnlockOverlay", "mediaCardMenu"].some(function (id) {
        var el = $(id);
        return !!el && !el.hidden;
      });
    }

    function fade() {
      idleTimer = 0;
      if (!isViewOpen()) return;
      var v = api.video();
      var focused = document.activeElement;
      var keyboardFocus = focused && view.contains(focused) && focused.matches(":focus-visible");
      if (dialog || dragging || keyboardFocus || (v && v.paused)) return;
      view.classList.add("shorts-idle");
    }

    function wake() {
      if (!isViewOpen()) return;
      view.classList.remove("shorts-idle");
      clearTimeout(idleTimer);
      idleTimer = setTimeout(fade, IDLE_MS);
    }

    function stopTimer() {
      clearTimeout(idleTimer);
      idleTimer = 0;
      dragging = false;
      view.classList.remove("shorts-idle");
    }

    function showHint() {
      $("shortsHint").hidden = false;
      hintSeen = true;
      try { localStorage.setItem(HINT_KEY, "1"); } catch (_e) {}
    }

    function hideHint() {
      if (document.activeElement === $("shortsHintDismiss")) $("shortsHintDismiss").blur();
      $("shortsHint").hidden = true;
      wake();
    }

    function firstHint() {
      try { hintSeen = hintSeen || localStorage.getItem(HINT_KEY) === "1"; } catch (_e) {}
      if (!hintSeen) showHint();
      else $("shortsHint").hidden = true;
    }

    function openDialog(kind, trigger) {
      if (!item) return;
      closeDialog(false);
      dialog = $(kind === "info" ? "shortsInfoLayer" : "shortsMoreLayer");
      dialogTrigger = trigger;
      if (kind === "info") renderInfo();
      dialog.hidden = false;
      var layers = window.UIKit && window.UIKit.layers;
      if (layers) layers.push({ id: "shorts-dialog", onClose: function () { closeDialog(true); } });
      var first = dialog.querySelector("button");
      if (first) first.focus({ preventScroll: true });
      wake();
    }

    function closeDialog(restoreFocus) {
      if (!dialog) return;
      dialog.hidden = true;
      dialog = null;
      $("shortsInfoList").textContent = "";
      var layers = window.UIKit && window.UIKit.layers;
      if (layers) layers.pop("shorts-dialog");
      if (restoreFocus && dialogTrigger && dialogTrigger.isConnected) {
        dialogTrigger.focus({ preventScroll: true });
      }
      dialogTrigger = null;
      wake();
    }

    ["shortsInfoLayer", "shortsMoreLayer"].forEach(function (id) {
      on(id, "click", function (ev) {
        if (ev.target === $(id)) closeDialog(true);
      });
    });

    function renderInfo() {
      var list = $("shortsInfoList");
      list.textContent = "";
      var rows = [
        [item.taken_at ? "촬영 날짜" : "추가 날짜", dateText(item.taken_at || item.ingested_at || item.created_at)],
        ["길이", timeText(item.duration_sec)],
        ["해상도", (item.width || 0) + "×" + (item.height || 0)],
        ["용량", window.UIKit ? window.UIKit.formatBytes(item.plain_size) || "정보 없음" : "정보 없음"],
        ["즐겨찾기", item.favorite ? "저장됨" : "저장 안 됨"],
        ["재생 방식", "현재 영상 반복 · 다음 영상은 무작위"]
      ];
      rows.forEach(function (row) {
        var line = document.createElement("div");
        var dt = document.createElement("dt");
        var dd = document.createElement("dd");
        dt.textContent = row[0];
        dd.textContent = row[1];
        line.appendChild(dt);
        line.appendChild(dd);
        list.appendChild(line);
      });
    }

    function syncPause() {
      var v = api.video();
      var paused = !!item && !!v && v.paused;
      // Only a user pause shows the center indicator, not the brief initial load.
      $("shortsPausedBtn").hidden = !(paused && api.userPaused());
      setTextIn("shortsPlayBtn", paused ? "재생" : "일시정지");
      $("shortsPlayBtn").setAttribute("aria-label", paused ? "재생" : "일시정지");
      $("shortsPlayBtn").querySelector("use").setAttribute("href", paused ? "#i-play" : "#i-pause");
      setTip($("shortsPlayBtn"), paused ? "재생 (Space)" : "일시정지 (Space)");
    }

    function setTextIn(id, text) {
      var label = $(id).querySelector(".uk-player-label");
      if (label && label.textContent !== text) label.textContent = text;
    }

    function duration() {
      var v = api.video();
      if (v && isFinite(v.duration) && v.duration > 0) return v.duration;
      return item ? Number(item.duration_sec || 0) : 0;
    }

    function progress(reset) {
      var v = api.video();
      if (!v || !item) return;
      var dur = duration();
      var t = reset ? 0 : Number(v.currentTime || 0);
      var ratio = dur > 0 ? Math.max(0, Math.min(1, t / dur)) : 0;
      var seek = $("shortsSeek");
      if (!dragging || reset) seek.value = String(Math.round(ratio * 1000));
      seek.style.setProperty("--uk-player-progress-value", (ratio * 100).toFixed(2) + "%");
      seek.setAttribute("aria-valuetext", timeText(t) + " / " + timeText(dur));
      setText("shortsElapsed", timeText(t));
      setText("shortsDuration", timeText(dur));
    }

    function seekTo(seconds) {
      var v = api.video();
      var dur = duration();
      if (!v || !item || dur <= 0) return;
      try {
        v.currentTime = Math.max(0, Math.min(dur, seconds));
      } catch (_e) {
        return;
      }
      var t = v.currentTime;
      setText("shortsElapsed", timeText(t));
      $("shortsSeek").style.setProperty("--uk-player-progress-value", (Math.max(0, Math.min(1, t / dur)) * 100).toFixed(2) + "%");
      $("shortsSeek").setAttribute("aria-valuetext", timeText(t) + " / " + timeText(dur));
    }

    function syncState(muted) {
      if (!item) return;
      var fav = $("shortsFavBtn");
      fav.classList.toggle("active", Boolean(item.favorite));
      fav.setAttribute("aria-pressed", item.favorite ? "true" : "false");
      var favLabel = item.favorite ? "즐겨찾기 해제" : "즐겨찾기";
      fav.setAttribute("aria-label", favLabel);
      setTip(fav, favLabel + " (F)");
      setText("shortsFavLabel", item.favorite ? "저장됨" : "즐겨찾기");

      var mute = $("shortsMuteBtn");
      mute.classList.toggle("is-muted", muted);
      mute.setAttribute("aria-pressed", muted ? "true" : "false");
      mute.setAttribute("aria-label", muted ? "소리 켜기" : "소리 끄기");
      setTip(mute, (muted ? "소리 켜기" : "소리 끄기") + " (M)");
      setText("shortsMuteLabel", muted ? "소리 켜기" : "소리 끄기");
      $("shortsMuteIcon").setAttribute("href", muted ? "#i-mute" : "#i-vol");
    }

    function syncItem(next, hasPrevious, muted) {
      item = next;
      closeDialog(false);
      var titleEl = $("shortsVideoTitle");
      var title = String(next.title || "");
      titleEl.querySelector(".uk-ellipsis").textContent = title;
      if (title) setTip(titleEl, title);
      else titleEl.removeAttribute("data-uk-tip");
      setText("shortsDate", dateText(item.taken_at || item.ingested_at || item.created_at));
      $("shortsPrevBtn").disabled = !hasPrevious;
      var ratio = Number(item.width) / Number(item.height);
      $("shortsFrame").style.setProperty("--shorts-ratio", String(ratio > 0 ? ratio : 9 / 16));
      dragging = false;
      syncState(muted);
      syncPause();
      progress(true);
      wake();
    }

    function clear() {
      closeDialog(false);
      stopTimer();
      item = null;
      ["shortsDate", "shortsInfoList"].forEach(function (id) { $(id).textContent = ""; });
      $("shortsVideoTitle").querySelector(".uk-ellipsis").textContent = "";
      $("shortsVideoTitle").removeAttribute("data-uk-tip");
      $("shortsSeek").value = "0";
      $("shortsSeek").removeAttribute("aria-valuetext");
      $("shortsSeek").style.removeProperty("--uk-player-progress-value");
      setText("shortsElapsed", "0:00");
      setText("shortsDuration", "0:00");
      $("shortsPausedBtn").hidden = true;
      $("shortsHint").hidden = true;
      syncStateEmpty();
    }

    function syncStateEmpty() {
      $("shortsFavBtn").classList.remove("active");
      $("shortsFavBtn").setAttribute("aria-pressed", "false");
    }

    function leaveDialog() {
      closeDialog(false);
    }

    on("shortsBackBtn", "click", function () { api.back(); });
    on("shortsHelpBtn", "click", function () { showHint(); wake(); });
    on("shortsHintDismiss", "click", hideHint);
    on("shortsInfoBtn", "click", function () { openDialog("info", $("shortsInfoBtn")); });
    on("shortsMoreBtn", "click", function () { openDialog("more", $("shortsMoreBtn")); });
    on("shortsInfoClose", "click", function () { closeDialog(true); });
    on("shortsMoreClose", "click", function () { closeDialog(true); });
    on("shortsPlayBtn", "click", function () { api.togglePlay(); });
    on("shortsPausedBtn", "click", function () { api.togglePlay(); });
    on("shortsReplayHintBtn", "click", function () {
      closeDialog(false);
      showHint();
      wake();
    });
    on("shortsEditBtn", "click", function () {
      closeDialog(false);
      api.callItem("onEdit");
    });
    on("shortsCollectionBtn", "click", function () {
      closeDialog(false);
      api.callItem("onAddToCollection");
    });

    var seek = $("shortsSeek");
    seek.addEventListener("pointerdown", function () { dragging = true; wake(); });
    seek.addEventListener("input", function () {
      seekTo(Number(seek.value) / 1000 * duration());
      wake();
    });
    function endSeek() {
      if (!dragging) return;
      dragging = false;
      progress(false);
      wake();
    }
    window.addEventListener("pointerup", endSeek);
    window.addEventListener("pointercancel", endSeek);

    [api.videos[0], api.videos[1]].forEach(function (v) {
      if (!v) return;
      v.addEventListener("click", function () {
        if (v === api.video()) api.togglePlay();
      });
      ["timeupdate", "loadedmetadata", "durationchange", "seeked"].forEach(function (name) {
        v.addEventListener(name, function () {
          if (v === api.video()) progress(false);
        });
      });
      ["play", "pause"].forEach(function (name) {
        v.addEventListener(name, function () {
          if (v !== api.video() || !isViewOpen()) return;
          syncPause();
          wake();
        });
      });
    });

    view.addEventListener("pointermove", function (ev) {
      if (ev.pointerType !== "mouse" || ev.movementX !== 0 || ev.movementY !== 0) wake();
      else if (view.classList.contains("shorts-idle")) wake();
    }, { passive: true });
    view.addEventListener("pointerdown", wake, { passive: true });
    view.addEventListener("focusin", function (ev) {
      if (ev.target && ev.target.matches && ev.target.matches(":focus-visible")) wake();
    });

    document.addEventListener("keydown", function (ev) {
      if (!dialog || ev.key !== "Tab") return;
      var buttons = Array.prototype.filter.call(dialog.querySelectorAll("button"), function (b) {
        return !b.disabled && !b.hidden;
      });
      if (!buttons.length) return;
      var first = buttons[0];
      var last = buttons[buttons.length - 1];
      if (ev.shiftKey && document.activeElement === first) {
        ev.preventDefault();
        last.focus();
      } else if (!ev.shiftKey && document.activeElement === last) {
        ev.preventDefault();
        first.focus();
      }
    });

    return {
      syncItem: syncItem,
      syncState: syncState,
      syncPause: syncPause,
      firstHint: firstHint,
      wake: wake,
      clear: clear,
      stopTimer: stopTimer,
      seekRelative: function (delta) {
        var v = api.video();
        if (v) seekTo(v.currentTime + delta);
      },
      openDialog: function (kind) {
        openDialog(kind, $(kind === "info" ? "shortsInfoBtn" : "shortsMoreBtn"));
      },
      closeTransient: function () {
        if (dialog) { closeDialog(true); return true; }
        if (!$("shortsHint").hidden) { hideHint(); return true; }
        return false;
      },
      dialogOpen: function () { return !!dialog; },
      closeDialog: function () { closeDialog(false); },
      externalOverlayOpen: externalOverlayOpen,
      leave: function () { leaveDialog(); stopTimer(); }
    };
  }

  window.VP_SHORTS_CONTROLS = { create: create };
})();
