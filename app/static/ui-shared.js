/* VaultPlay v0.2.4 Shared UI Helpers — unified popover dismissal & strict media-only validation. */
(function () {
  "use strict";

  var ALLOWED_EXTS = {
    ".mp4": true, ".mkv": true, ".webm": true, ".mov": true, ".m4v": true,
    ".jpg": true, ".jpeg": true, ".png": true, ".webp": true,
    ".mp3": true, ".m4a": true, ".opus": true, ".flac": true, ".wav": true, ".ogg": true,
  };
  var ALLOWED_MIMES = {
    "video/mp4": true, "video/webm": true, "video/quicktime": true, "video/x-matroska": true,
    "video/x-m4v": true, "image/jpeg": true, "image/png": true, "image/webp": true,
    "audio/mpeg": true, "audio/mp4": true, "audio/opus": true, "audio/flac": true, "audio/wav": true, "audio/ogg": true,
  };

  function getExt(name) {
    var s = String(name || "");
    var dot = s.lastIndexOf(".");
    return dot >= 0 ? s.slice(dot).toLowerCase() : "";
  }

  /** Strict media-only check matching backend ingest.ALLOWED_EXTS. */
  function isSupportedMediaFile(file) {
    if (!file) return false;
    var ext = getExt(file.name);
    if (ext && ALLOWED_EXTS[ext]) return true;
    var mime = String(file.type || "").toLowerCase();
    if (!ext && mime && ALLOWED_MIMES[mime]) return true;
    return false;
  }

  /**
   * Unified click-outside + Escape dismissal for all .vp-popover floating panels.
   * Returns a detach function.
   */
  function bindDismissable(popoverEl, getTriggerEl, isOpenFn, onClose) {
    function onDocClick(ev) {
      if (!isOpenFn()) return;
      if (popoverEl && popoverEl.contains(ev.target)) return;
      var trig = typeof getTriggerEl === "function" ? getTriggerEl() : getTriggerEl;
      if (trig && trig.contains(ev.target)) return;
      onClose();
    }
    function onDocKey(ev) {
      if (!isOpenFn()) return;
      if (ev.key === "Escape") {
        ev.stopPropagation();
        onClose();
      }
    }
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onDocKey);
    return function detach() {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onDocKey);
    };
  }

  /** Position a floating .vp-popover cleanly next to an anchor rect, clamped in viewport. */
  function positionPopover(popoverEl, anchorRect, opts) {
    if (!popoverEl || !anchorRect) return;
    opts = opts || {};
    // Use the visible viewport, not window.innerWidth: on phones a too-wide top bar
    // widens the layout viewport, and innerWidth then places the popover (and its
    // "적용" button) partly off-screen.
    var vv = window.visualViewport;
    var vw = Math.min(window.innerWidth, document.documentElement.clientWidth || window.innerWidth);
    var vh = Math.min(window.innerHeight, document.documentElement.clientHeight || window.innerHeight);
    if (vv && vv.scale === 1) {
      vw = Math.min(vw, vv.width);
      vh = Math.min(vh, vv.height);
    }
    var popW = Math.min(opts.width || 340, vw - 24);
    var left, top, maxH;
    if (opts.side === "right") {
      left = Math.min(anchorRect.right + 10, vw - popW - 12);
      if (left < 12) left = 12;
      maxH = Math.min(opts.maxHeight || 420, vh - 24);
      top = Math.max(12, Math.min(anchorRect.top, vh - maxH - 12));
    } else {
      left = Math.max(12, Math.min(anchorRect.left, vw - popW - 12));
      top = anchorRect.bottom + 8;
      maxH = Math.min(opts.maxHeight || 460, Math.max(220, vh - top - 16));
    }
    popoverEl.style.left = left + "px";
    popoverEl.style.top = top + "px";
    popoverEl.style.width = popW + "px";
    popoverEl.style.maxHeight = maxH + "px";
  }

  function formatBytes(n) {
    var v = Math.max(0, Number(n) || 0);
    if (v >= 1099511627776) return (v / 1099511627776).toFixed(2) + " TB";
    if (v >= 1073741824) return (v / 1073741824).toFixed(1) + " GB";
    if (v >= 1048576) return (v / 1048576).toFixed(1) + " MB";
    if (v >= 1024) return Math.round(v / 1024) + " KB";
    return v + " B";
  }


  /** Safely exit any active browser / native video fullscreen before showing editors, modals, or Studio. */
  function exitFullscreenSafe() {
    try {
      var vids = document.querySelectorAll("video");
      for (var i = 0; i < vids.length; i++) {
        if (vids[i] && vids[i].webkitDisplayingFullscreen && typeof vids[i].webkitExitFullscreen === "function") {
          try { vids[i].webkitExitFullscreen(); } catch (_ve) {}
        }
      }
      var fsEl = document.fullscreenElement || document.webkitFullscreenElement || document.mozFullScreenElement || document.msFullscreenElement;
      if (fsEl) {
        var exitFn = document.exitFullscreen || document.webkitExitFullscreen || document.mozCancelFullScreen || document.msExitFullscreen;
        if (typeof exitFn === "function") {
          return new Promise(function (resolve) {
            var done = false;
            var finish = function () {
              if (done) return;
              done = true;
              document.removeEventListener("fullscreenchange", onChange);
              document.removeEventListener("webkitfullscreenchange", onChange);
              requestAnimationFrame(function () { resolve(); });
            };
            var onChange = function () {
              if (!document.fullscreenElement && !document.webkitFullscreenElement) finish();
            };
            document.addEventListener("fullscreenchange", onChange);
            document.addEventListener("webkitfullscreenchange", onChange);
            setTimeout(finish, 260);
            try {
              var res = exitFn.call(document);
              if (res && typeof res.then === "function") {
                res.then(finish, finish);
              }
            } catch (_err) {
              finish();
            }
          });
        }
      }
    } catch (_e) {}
    return Promise.resolve();
  }

  
  // ===== KeepPlay v1.3.0 Shared UI Component Factories (macOS / iOS Surface Grammar) =====
  function createButton(opts) {
    opts = opts || {};
    var btn = document.createElement("button");
    btn.type = opts.type || "button";
    var cls = ["kp-btn"];
    if (opts.variant) cls.push("kp-btn-" + opts.variant);
    if (opts.size) cls.push("kp-btn-" + opts.size);
    if (opts.className) cls.push(opts.className);
    btn.className = cls.join(" ");
    if (opts.icon) {
      btn.innerHTML = '<svg aria-hidden="true"><use href="#' + opts.icon + '"/></svg>';
    }
    if (opts.label) {
      var sp = document.createElement("span");
      sp.textContent = opts.label;
      btn.appendChild(sp);
    }
    if (opts.title) btn.title = opts.title;
    if (opts.disabled) btn.disabled = true;
    if (typeof opts.onClick === "function") btn.addEventListener("click", opts.onClick);
    return btn;
  }

  function createSegmented(options, initialValue, onChange) {
    var wrap = document.createElement("div");
    wrap.className = "kp-segmented";
    wrap.setAttribute("role", "tablist");
    var current = initialValue;
    var btns = [];
    (options || []).forEach(function (opt) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "kp-seg-btn" + (opt.value === current ? " active" : "");
      b.setAttribute("role", "tab");
      b.setAttribute("aria-selected", opt.value === current ? "true" : "false");
      b.textContent = opt.label;
      b.addEventListener("click", function () {
        if (current === opt.value) return;
        current = opt.value;
        btns.forEach(function (item) {
          var on = item.value === current;
          item.el.classList.toggle("active", on);
          item.el.setAttribute("aria-selected", on ? "true" : "false");
        });
        if (typeof onChange === "function") onChange(current);
      });
      btns.push({ value: opt.value, el: b });
      wrap.appendChild(b);
    });
    return wrap;
  }

  window.VP_UI = {
    createButton: createButton,
    createSegmented: createSegmented,
    exitFullscreenSafe: exitFullscreenSafe,
    formatBytes: formatBytes,
    isSupportedMediaFile: isSupportedMediaFile,
    bindDismissable: bindDismissable,
    positionPopover: positionPopover,
  };
})();
