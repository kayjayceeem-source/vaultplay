/* ==========================================================================
   Quiet Glass UI Kit — Runtime Helpers (v1.5.0)
   Standalone, framework-agnostic, zero external dependencies.
   Provides:
   - Auto GPU/software-rendering detection & uk-reduced-glass fallback
   - Unified Floating Glass Popover, Anchoring & Confirm Dialog API
   - Declarative Button / Icon Button / Segmented builders + opacity tooltip sync
   - Hardware video decode capability probe (H.264 8-bit yuv420p)
   - Backwards-compatible window.VP_UI facade for KeepPlay modules
   ========================================================================== */
(function (global) {
  "use strict";

  var SOFTWARE_GPU_RE = /(swiftshader|llvmpipe|softpipe|software|basic render driver|mesa offscreen)/i;

  var ALLOWED_EXTS = {
    ".mp4": true, ".mkv": true, ".webm": true, ".mov": true, ".m4v": true,
    ".avi": true, ".ts": true, ".mts": true, ".m2ts": true, ".flv": true, ".wmv": true,
    ".jpg": true, ".jpeg": true, ".png": true, ".webp": true, ".gif": true,
    ".bmp": true, ".tif": true, ".tiff": true, ".avif": true, ".heic": true, ".heif": true,
    ".mp3": true, ".m4a": true, ".aac": true, ".flac": true, ".wav": true,
    ".ogg": true, ".opus": true, ".wma": true,
  };

  function isSupportedMediaFile(file) {
    if (!file) return false;
    var name = String(file.name || "").toLowerCase();
    var dot = name.lastIndexOf(".");
    var ext = dot >= 0 ? name.slice(dot) : "";
    if (ext && ALLOWED_EXTS[ext]) return true;
    var mime = String(file.type || "").toLowerCase();
    return mime.indexOf("video/") === 0 || mime.indexOf("image/") === 0 || mime.indexOf("audio/") === 0;
  }

  function formatBytes(bytes) {
    var b = Number(bytes || 0);
    if (!b || b < 0) return "0 B";
    var units = ["B", "KB", "MB", "GB", "TB"];
    var i = 0;
    while (b >= 1024 && i < units.length - 1) { b /= 1024; i += 1; }
    return (i === 0 ? b.toFixed(0) : b.toFixed(b >= 100 ? 0 : 1)) + " " + units[i];
  }

  function exitFullscreenSafe() {
    var fs = document.fullscreenElement || document.webkitFullscreenElement;
    if (!fs) return Promise.resolve();
    try {
      var fn = document.exitFullscreen || document.webkitExitFullscreen;
      if (fn) {
        var r = fn.call(document);
        return r && typeof r.then === "function" ? r.catch(function () {}) : Promise.resolve();
      }
    } catch (_e) {}
    return Promise.resolve();
  }

  function detectReducedGlass() {
    var reduced = false;
    try {
      if (global.matchMedia && global.matchMedia("(prefers-reduced-transparency: reduce)").matches) {
        reduced = true;
      }
    } catch (_e) {}

    if (!reduced) {
      try {
        var canvas = document.createElement("canvas");
        var gl = canvas.getContext("webgl") || canvas.getContext("experimental-webgl");
        if (!gl) {
          reduced = true;
        } else {
          var dbg = gl.getExtension("WEBGL_debug_renderer_info");
          var renderer = dbg ? String(gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) || "") : "";
          if (renderer && SOFTWARE_GPU_RE.test(renderer)) {
            reduced = true;
          }
          var lose = gl.getExtension("WEBGL_lose_context");
          if (lose) lose.loseContext();
        }
      } catch (_e) {}
    }

    if (document.documentElement) {
      document.documentElement.classList.toggle("uk-reduced-glass", reduced);
    }
    return reduced;
  }

  function hydrateIconTooltips(root) {
    var scope = root || document;
    var nodes = scope.querySelectorAll ? scope.querySelectorAll(".uk-icon-btn[title]:not([data-uk-tip])") : [];
    for (var i = 0; i < nodes.length; i++) {
      var el = nodes[i];
      var tip = el.getAttribute("title");
      if (!tip) continue;
      el.setAttribute("data-uk-tip", tip);
      if (!el.getAttribute("aria-label")) el.setAttribute("aria-label", tip);
      el.removeAttribute("title");
    }
  }

  function createButton(opts) {
    var o = opts || {};
    var btn = document.createElement("button");
    btn.type = o.type || "button";
    var cls = ["uk-btn"];
    if (o.variant && o.variant !== "secondary") cls.push("uk-btn-" + o.variant);
    if (o.size) cls.push("uk-btn-" + o.size);
    if (o.full) cls.push("uk-btn-full");
    if (o.className) cls.push(o.className);
    btn.className = cls.join(" ");
    if (o.id) btn.id = o.id;
    if (o.icon) {
      var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("aria-hidden", "true");
      var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
      use.setAttribute("href", "#" + String(o.icon).replace(/^#/, ""));
      svg.appendChild(use);
      btn.appendChild(svg);
    }
    if (o.label) {
      var span = document.createElement("span");
      span.textContent = o.label;
      btn.appendChild(span);
    }
    if (o.tip) btn.setAttribute("data-uk-tip", o.tip);
    if (o.ariaLabel) btn.setAttribute("aria-label", o.ariaLabel);
    if (typeof o.onClick === "function") btn.addEventListener("click", o.onClick);
    return btn;
  }

  function createIconButton(opts) {
    var o = opts || {};
    var btn = document.createElement("button");
    btn.type = o.type || "button";
    var cls = ["uk-icon-btn"];
    if (o.size) cls.push("uk-icon-btn-" + o.size);
    if (o.danger) cls.push("is-danger");
    if (o.className) cls.push(o.className);
    btn.className = cls.join(" ");
    if (o.id) btn.id = o.id;
    if (o.label) {
      btn.setAttribute("aria-label", o.label);
      btn.setAttribute("data-uk-tip", o.tip || o.label);
    } else if (o.tip) {
      btn.setAttribute("data-uk-tip", o.tip);
    }
    if (o.icon) {
      var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("aria-hidden", "true");
      var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
      use.setAttribute("href", "#" + String(o.icon).replace(/^#/, ""));
      svg.appendChild(use);
      btn.appendChild(svg);
    }
    if (typeof o.onClick === "function") btn.addEventListener("click", o.onClick);
    return btn;
  }

  function createSegmented(opts, valueArg, onChangeArg) {
    var o = Array.isArray(opts) ? { items: opts, value: valueArg, onChange: onChangeArg } : (opts || {});
    var wrap = document.createElement("div");
    wrap.className = "uk-seg" + (o.className ? " " + o.className : "");
    wrap.setAttribute("role", "tablist");
    var items = o.items || [];
    var current = o.value;
    var buttons = [];

    function setValue(val, notify) {
      current = val;
      buttons.forEach(function (b) {
        var active = b.dataset.value === String(val);
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-selected", active ? "true" : "false");
      });
      if (notify && typeof o.onChange === "function") o.onChange(val);
    }

    items.forEach(function (it) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "uk-seg-item";
      b.dataset.value = String(it.value);
      b.textContent = it.label;
      b.setAttribute("role", "tab");
      b.addEventListener("click", function () { setValue(it.value, true); });
      buttons.push(b);
      wrap.appendChild(b);
    });
    setValue(current, false);
    wrap.setValue = function (v) { setValue(v, false); };
    return wrap;
  }

  function bindDismissable(panelOrOpts, triggerArg, isOpenArg, onCloseArg) {
    var panel, triggerOrFn, isOpenFn, onClose;
    if (panelOrOpts && panelOrOpts.nodeType === 1) {
      panel = panelOrOpts;
      triggerOrFn = triggerArg;
      isOpenFn = typeof isOpenArg === "function" ? isOpenArg : function () { return !panel.hidden; };
      onClose = onCloseArg;
    } else {
      var o = panelOrOpts || {};
      panel = o.panel;
      triggerOrFn = o.trigger;
      isOpenFn = typeof o.isOpen === "function" ? o.isOpen : function () { return !panel.hidden; };
      onClose = o.onClose;
    }
    if (!panel || typeof onClose !== "function") return function () {};
    function resolveTrigger() {
      return typeof triggerOrFn === "function" ? triggerOrFn() : triggerOrFn;
    }
    function onDocClick(ev) {
      if (!isOpenFn()) return;
      if (panel.contains(ev.target)) return;
      var trig = resolveTrigger();
      if (trig && trig.contains && trig.contains(ev.target)) return;
      onClose();
    }
    var entry = { isOpenFn: isOpenFn, onClose: onClose };
    _dismissables.push(entry);
    document.addEventListener("pointerdown", onDocClick, true);
    return function () {
      document.removeEventListener("pointerdown", onDocClick, true);
      var idx = _dismissables.indexOf(entry);
      if (idx >= 0) _dismissables.splice(idx, 1);
    };
  }

  // ===== Shared Layer Stack (Esc priority + History back stack, v1.6.0) =====
  var _layerStack = [];
  var _dismissables = [];
  var _navHandler = null;
  var _navDepth = 0;

  function pushLayer(entry) {
    if (!entry || !entry.id) return;
    popLayer(entry.id);
    _layerStack.push(entry);
  }

  function popLayer(id) {
    for (var i = _layerStack.length - 1; i >= 0; i--) {
      if (_layerStack[i].id === id) {
        _layerStack.splice(i, 1);
      }
    }
  }

  function hasLayer(id) {
    for (var i = 0; i < _layerStack.length; i++) {
      if (_layerStack[i].id === id) return true;
    }
    return false;
  }

  function closeTopDismissable() {
    for (var i = _dismissables.length - 1; i >= 0; i--) {
      var d = _dismissables[i];
      try {
        if (d.isOpenFn && d.isOpenFn()) {
          d.onClose();
          return true;
        }
      } catch (_e) {}
    }
    return false;
  }

  function closeTopLayer(reason) {
    var ml = document.getElementById("modalLayer");
    if (ml && !ml.hidden) {
      for (var m = _layerStack.length - 1; m >= 0; m--) {
        if (_layerStack[m].kind === "modal") {
          var mEntry = _layerStack.splice(m, 1)[0];
          if (typeof mEntry.onClose === "function") mEntry.onClose(reason || "escape");
          return true;
        }
      }
      ml.hidden = true;
      var mc = document.getElementById("modalCard");
      if (mc) mc.textContent = "";
      ml.classList.remove("anchored");
      return true;
    }
    if (closeTopDismissable()) return true;
    for (var i = _layerStack.length - 1; i >= 0; i--) {
      var e = _layerStack[i];
      if (typeof e.isOpen === "function" && !e.isOpen()) {
        _layerStack.splice(i, 1);
        continue;
      }
      var res = typeof e.onClose === "function" ? e.onClose(reason || "escape") : true;
      if (res !== false) {
        popLayer(e.id);
      }
      return true;
    }
    return false;
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    if (closeTopLayer("escape")) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
    }
  }, true);

  function initNavHistory() {
    _navDepth = 0;
    try { history.replaceState({ kpNav: "root", depth: 0 }, ""); } catch (_e) {}
  }

  function pushNavState(tag) {
    _navDepth += 1;
    try { history.pushState({ kpNav: tag || "layer", depth: _navDepth }, ""); } catch (_e) {}
  }

  function resetNavHistory(tag) {
    _navDepth = 0;
    try { history.replaceState({ kpNav: tag || "login", depth: 0 }, ""); } catch (_e) {}
  }

  function setNavPopHandler(fn) {
    _navHandler = typeof fn === "function" ? fn : null;
  }

  window.addEventListener("popstate", function (ev) {
    if (closeTopLayer("popstate")) {
      try {
        if (!ev.state || !ev.state.kpNav) {
          history.pushState({ kpNav: "root", depth: 0 }, "");
        }
      } catch (_e) {}
      return;
    }
    if (_navHandler) {
      _navHandler(ev.state || null);
    }
  });

  function positionPopover(panelEl, anchorEl, opts) {
    return anchorFloating(panelEl, anchorEl, opts);
  }

  function anchorFloating(panelEl, anchor, opts) {
    if (!panelEl) return "below";
    var o = opts || {};
    var gap = typeof o.gap === "number" ? o.gap : 8;
    var margin = typeof o.margin === "number" ? o.margin : 12;
    var vw = window.innerWidth || document.documentElement.clientWidth || 1280;
    var vh = window.innerHeight || document.documentElement.clientHeight || 800;

    var rect = null;
    if (anchor && typeof anchor.getBoundingClientRect === "function") {
      rect = anchor.getBoundingClientRect();
    } else if (anchor && typeof anchor.left === "number" && typeof anchor.top === "number") {
      rect = anchor;
    }

    var pw = panelEl.offsetWidth || 320;
    var ph = panelEl.offsetHeight || 200;

    if (!rect || (rect.width === 0 && rect.height === 0 && rect.left === 0 && rect.top === 0)) {
      panelEl.style.left = Math.round(Math.max(margin, (vw - pw) / 2)) + "px";
      panelEl.style.top = Math.round(Math.max(margin, (vh - ph) / 2)) + "px";
      panelEl.setAttribute("data-placement", "center");
      return "center";
    }

    var spaceBelow = vh - rect.bottom - margin;
    var spaceAbove = rect.top - margin;
    var place = o.preferAbove ? (spaceAbove >= ph + gap || spaceAbove > spaceBelow ? "above" : "below")
                              : (spaceBelow >= ph + gap || spaceBelow >= spaceAbove ? "below" : "above");
    var top = place === "below" ? rect.bottom + gap : rect.top - ph - gap;
    if (top < margin) top = margin;
    if (top + ph > vh - margin) top = Math.max(margin, vh - ph - margin);

    var align = o.align || "center";
    var left;
    if (align === "left") left = rect.left;
    else if (align === "right") left = rect.right - pw;
    else left = rect.left + (rect.width / 2) - (pw / 2);

    left = Math.max(margin, Math.min(left, vw - pw - margin));
    panelEl.style.left = Math.round(left) + "px";
    panelEl.style.top = Math.round(top) + "px";
    panelEl.setAttribute("data-placement", place);
    return place;
  }

  function keepAnchored(panelEl, getAnchor, opts) {
    function reposition() {
      if (!panelEl || !panelEl.isConnected) return;
      anchorFloating(panelEl, typeof getAnchor === "function" ? getAnchor() : getAnchor, opts);
    }
    window.addEventListener("resize", reposition);
    return function () { window.removeEventListener("resize", reposition); };
  }

  function confirmDialog(opts) {
    var o = opts || {};
    var layer = document.getElementById("modalLayer");
    var card = document.getElementById("modalCard");
    if (!layer || !card) return null;
    var closed = false;

    function finish(confirmed) {
      if (closed) return;
      closed = true;
      popLayer("uk-confirm-dialog");
      layer.hidden = true;
      layer.classList.remove("anchored");
      card.textContent = "";
      card.style.left = "";
      card.style.top = "";
      if (confirmed) {
        if (typeof o.onConfirm === "function") o.onConfirm();
      } else {
        if (typeof o.onCancel === "function") o.onCancel();
      }
    }

    card.textContent = "";
    card.style.left = "";
    card.style.top = "";
    layer.classList.remove("anchored");

    var h = document.createElement("h2");
    h.className = "uk-popover-title modal-title";
    h.textContent = o.title || "확인";
    card.appendChild(h);

    if (o.message) {
      var p = document.createElement("p");
      p.className = "uk-popover-sub modal-sub";
      p.textContent = o.message;
      card.appendChild(p);
    }

    var actions = document.createElement("div");
    actions.className = "uk-popover-actions modal-actions";

    var cancelBtn = createButton({
      id: o.cancelId || "modalCancelBtn",
      variant: "ghost",
      label: o.cancelLabel || o.cancelText || "취소",
      onClick: function () { finish(false); },
    });
    cancelBtn.setAttribute("data-testid", o.cancelTestId || "confirm-cancel");
    var okBtn = createButton({
      id: o.confirmId || "modalConfirmBtn",
      variant: o.danger ? "danger" : "primary",
      label: o.confirmLabel || o.confirmText || "확인",
      onClick: function () { finish(true); },
    });
    okBtn.setAttribute("data-testid", o.confirmTestId || "confirm-ok");

    actions.appendChild(cancelBtn);
    actions.appendChild(okBtn);
    card.appendChild(actions);

    layer.hidden = false;
    pushLayer({
      id: "uk-confirm-dialog",
      kind: "modal",
      isOpen: function () { return !layer.hidden; },
      onClose: function () { finish(false); },
    });

    setTimeout(function () {
      try { (o.danger ? cancelBtn : okBtn).focus(); } catch (_e) {}
    }, 0);

    return { cancelBtn: cancelBtn, okBtn: okBtn, close: function () { finish(false); } };
  }

  function showUndoToast(opts) {
    var o = opts || {};
    var stack = document.getElementById("toastStack");
    if (!stack) {
      if (typeof o.onCommit === "function") o.onCommit();
      return null;
    }
    var settled = false;
    var durationMs = typeof o.durationMs === "number" ? o.durationMs : 5000;
    var el = document.createElement("div");
    el.className = "toast toast-undo";
    var span = document.createElement("span");
    span.className = "toast-msg";
    span.textContent = o.message || "";
    el.appendChild(span);

    var undoBtn = document.createElement("button");
    undoBtn.type = "button";
    undoBtn.className = "uk-btn uk-btn-ghost uk-btn-xs toast-undo-btn";
    undoBtn.setAttribute("data-testid", "toast-undo");
    undoBtn.textContent = o.undoLabel || "실행 취소";
    el.appendChild(undoBtn);

    function commitNow() {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      window.removeEventListener("beforeunload", commitNow);
      if (el.parentNode) el.remove();
      if (typeof o.onCommit === "function") o.onCommit();
    }

    function undoNow() {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      window.removeEventListener("beforeunload", commitNow);
      if (el.parentNode) el.remove();
      if (typeof o.onUndo === "function") o.onUndo();
    }

    undoBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      undoNow();
    });

    stack.appendChild(el);
    var timer = setTimeout(commitNow, durationMs);
    window.addEventListener("beforeunload", commitNow);

    return { undo: undoNow, commit: commitNow, el: el };
  }

  var _hwDecodePromise = null;
  function probeVideoHwDecode() {
    if (_hwDecodePromise) return _hwDecodePromise;
    var fallback = {
      supported: true,
      smooth: true,
      powerEfficient: false,
      codec: "avc1.640028",
      mode: "software-fallback",
    };
    if (!navigator.mediaCapabilities || typeof navigator.mediaCapabilities.decodingInfo !== "function") {
      _hwDecodePromise = Promise.resolve(fallback);
      global.VP_HW_DECODE = fallback;
      return _hwDecodePromise;
    }
    _hwDecodePromise = navigator.mediaCapabilities.decodingInfo({
      type: "file",
      video: {
        contentType: 'video/mp4; codecs="avc1.640028"',
        width: 1280,
        height: 720,
        bitrate: 2500000,
        framerate: 30,
      },
    }).then(function (info) {
      var res = {
        supported: !!(info && info.supported),
        smooth: !!(info && info.smooth),
        powerEfficient: !!(info && info.powerEfficient),
        codec: "avc1.640028",
        mode: info && info.powerEfficient ? "hardware" : "software-fallback",
      };
      global.VP_HW_DECODE = res;
      return res;
    }).catch(function () {
      global.VP_HW_DECODE = fallback;
      return fallback;
    });
    return _hwDecodePromise;
  }

  var api = {
    version: "1.6.0",
    detectReducedGlass: detectReducedGlass,
    hydrateIconTooltips: hydrateIconTooltips,
    createButton: createButton,
    createIconButton: createIconButton,
    createSegmented: createSegmented,
    confirmDialog: confirmDialog,
    openConfirmDialog: confirmDialog,
    showUndoToast: showUndoToast,
    layers: {
      push: pushLayer,
      pop: popLayer,
      has: hasLayer,
      closeTop: closeTopLayer,
    },
    nav: {
      initRoot: initNavHistory,
      pushState: pushNavState,
      reset: resetNavHistory,
      setPopHandler: setNavPopHandler,
    },
    probeVideoHwDecode: probeVideoHwDecode,
    exitFullscreenSafe: exitFullscreenSafe,
    formatBytes: formatBytes,
    isSupportedMediaFile: isSupportedMediaFile,
    bindDismissable: bindDismissable,
    positionPopover: positionPopover,
    anchorFloating: anchorFloating,
    keepAnchored: keepAnchored,
  };

  global.UIKit = api;
  global.VP_UI = api;

  function boot() {
    detectReducedGlass();
    hydrateIconTooltips(document);
    probeVideoHwDecode();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})(window);
