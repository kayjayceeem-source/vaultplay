/* VaultPlay v0.2.3 smooth Shift+wheel rAF gallery zoom + Google Photos justified-row layout. */
(function () {
  "use strict";

  var MIN_H = 140;
  var MAX_H = 400;
  var HD_ABOVE = 250;
  var STORE_KEY = "vp_gallery_row_h";
  var EASE = 0.28;
  var GRIDS = ["mediaGrid", "collectionMediaGrid", "trashGrid"];

  function clamp(v) { return Math.max(MIN_H, Math.min(MAX_H, v)); }

  function loadSaved() {
    try {
      var v = parseFloat(localStorage.getItem(STORE_KEY) || "");
      if (isFinite(v)) return clamp(v);
    } catch (_e) {}
    return window.innerWidth <= 720 ? 155 : 220;
  }

  var currentH = loadSaved();
  var targetH = currentH;
  var rafId = 0;
  var settleTimer = 0;

  function layoutGrid(grid) {
    if (!grid || grid.hidden || grid.offsetParent === null) return;
    var cards = Array.prototype.slice.call(grid.querySelectorAll(".media-card"));
    if (!cards.length) return;
    var containerW = grid.clientWidth;
    if (containerW <= 0) return;
    var gap = 10;
    var targetRowH = currentH;

    var row = [];
    var rowAspectSum = 0;

    function flushRow(isLast) {
      if (!row.length) return;
      var gaps = gap * (row.length - 1);
      var usableW = Math.max(120, containerW - gaps);
      var h = isLast ? Math.min(targetRowH, usableW / Math.max(0.4, rowAspectSum)) : (usableW / Math.max(0.4, rowAspectSum));
      // Prevent oversized last single card
      h = Math.max(110, Math.min(targetRowH * 1.35, h));
      row.forEach(function (entry) {
        var w = Math.max(96, Math.round(h * entry.ar));
        entry.card.style.setProperty("--card-w", w + "px");
        entry.card.style.setProperty("--card-h", Math.round(h) + "px");
      });
      row = [];
      rowAspectSum = 0;
    }

    cards.forEach(function (card) {
      var ar = parseFloat(card.getAttribute("data-ar") || "1.777");
      if (!isFinite(ar) || ar <= 0.2) ar = 1.777;
      ar = Math.max(0.5, Math.min(2.4, ar));
      var estW = ar * targetRowH;
      var curW = rowAspectSum * targetRowH + gap * row.length;
      if (row.length > 0 && curW + estW > containerW * 1.06) {
        flushRow(false);
      }
      row.push({ card: card, ar: ar });
      rowAspectSum += ar;
    });
    flushRow(true);
  }

  function layoutAll() {
    GRIDS.forEach(function (id) {
      layoutGrid(document.getElementById(id));
    });
  }

  function step() {
    rafId = 0;
    var diff = targetH - currentH;
    if (Math.abs(diff) < 0.35) {
      currentH = targetH;
      layoutAll();
      return;
    }
    currentH += diff * EASE;
    layoutAll();
    rafId = requestAnimationFrame(step);
  }

  function scheduleSettle() {
    clearTimeout(settleTimer);
    settleTimer = setTimeout(function () {
      try { localStorage.setItem(STORE_KEY, String(Math.round(currentH))); } catch (_e) {}
    }, 160);
  }

  // Smooth Shift+wheel gallery zoom (NEVER intercepts Ctrl+wheel browser zoom!)
  window.addEventListener("wheel", function (e) {
    if (!e.shiftKey || e.ctrlKey || e.metaKey) return;
    var ql = document.getElementById("quickLookOverlay");
    if (ql && !ql.hidden && !ql.classList.contains("floating-mode")) return;
    var hasVisible = GRIDS.some(function (id) {
      var g = document.getElementById(id);
      return g && !g.hidden && g.offsetParent !== null && g.children.length > 0;
    });
    if (!hasVisible) return;
    e.preventDefault();
    var delta = Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
    targetH = clamp(targetH - delta * 0.22);
    if (!rafId) rafId = requestAnimationFrame(step);
    scheduleSettle();
  }, { passive: false });

  var resizeTimer = 0;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(layoutAll, 50);
  });

  window.VP_GALLERY_ZOOM = {
    layoutAll: layoutAll,
    layoutGrid: layoutGrid,
    getRowH: function () { return currentH; },
    previewVariant: function () { return currentH >= HD_ABOVE ? "hd" : "sm"; },
  };
})();
