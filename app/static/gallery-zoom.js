/* VaultPlay v0.2.4 smooth Shift+wheel rAF gallery zoom + exact 0px-gap justified-row layout. */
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
  var layoutRaf = 0;

  function layoutGrid(grid) {
    if (!grid || grid.hidden || grid.offsetParent === null) return;
    var cards = Array.prototype.slice.call(grid.querySelectorAll(".media-card"));
    if (!cards.length) return;
    var containerW = Math.floor(grid.getBoundingClientRect().width);
    if (containerW <= 0) return;
    var gap = 10;
    var targetRowH = currentH;

    var row = [];
    var rowAspectSum = 0;

    function flushRow(isLast) {
      if (!row.length) return;
      var gaps = gap * (row.length - 1);
      var usableW = Math.max(120, containerW - gaps);
      var naturalW = rowAspectSum * targetRowH;
      var fillFull = !isLast || (naturalW + gaps >= containerW * 0.78);

      if (fillFull) {
        var rawH = usableW / Math.max(0.4, rowAspectSum);
        var h = Math.round(Math.max(110, Math.min(targetRowH * 1.9, rawH)));
        var widths = [];
        var sumW = 0;
        for (var i = 0; i < row.length; i++) {
          var w = Math.max(64, Math.floor(usableW * (row[i].ar / rowAspectSum)));
          widths.push(w);
          sumW += w;
        }
        var rem = usableW - sumW;
        for (var j = 0; rem > 0 && j < widths.length; j++, rem--) {
          widths[j] += 1;
        }
        for (var k = widths.length - 1; rem < 0 && k >= 0; k--) {
          if (widths[k] > 64) {
            widths[k] -= 1;
            rem += 1;
          }
        }
        for (var m = 0; m < row.length; m++) {
          row[m].card.style.setProperty("--card-w", widths[m] + "px");
          row[m].card.style.setProperty("--card-h", h + "px");
        }
      } else {
        var lastH = Math.round(Math.max(110, Math.min(targetRowH, usableW / Math.max(0.4, rowAspectSum))));
        for (var n = 0; n < row.length; n++) {
          var lw = Math.max(96, Math.round(lastH * row[n].ar));
          row[n].card.style.setProperty("--card-w", lw + "px");
          row[n].card.style.setProperty("--card-h", lastH + "px");
        }
      }
      row = [];
      rowAspectSum = 0;
    }

    cards.forEach(function (card) {
      var ar = parseFloat(card.getAttribute("data-ar") || "1.777");
      if (!isFinite(ar) || ar <= 0.2) ar = 1.777;
      ar = Math.max(0.48, Math.min(2.4, ar));

      if (row.length > 0) {
        var curUsable = Math.max(120, containerW - gap * (row.length - 1));
        var nextUsable = Math.max(120, containerW - gap * row.length);
        var curH = curUsable / Math.max(0.4, rowAspectSum);
        var nextH = nextUsable / Math.max(0.4, rowAspectSum + ar);
        var curW = rowAspectSum * targetRowH + gap * (row.length - 1);
        var nextW = (rowAspectSum + ar) * targetRowH + gap * row.length;
        if (nextW > containerW && curW >= containerW * 0.52) {
          if (Math.abs(curH - targetRowH) <= Math.abs(nextH - targetRowH)) {
            flushRow(false);
          }
        }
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

  function scheduleLayoutAll() {
    if (layoutRaf) return;
    layoutRaf = requestAnimationFrame(function () {
      layoutRaf = 0;
      layoutAll();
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

  if (typeof ResizeObserver !== "undefined") {
    var ro = new ResizeObserver(function () { scheduleLayoutAll(); });
    document.addEventListener("DOMContentLoaded", function () {
      GRIDS.forEach(function (id) {
        var el = document.getElementById(id);
        if (el) ro.observe(el);
      });
    });
  }

  window.addEventListener("resize", scheduleLayoutAll);

  window.VP_GALLERY_ZOOM = {
    layoutAll: layoutAll,
    layoutGrid: layoutGrid,
    scheduleLayoutAll: scheduleLayoutAll,
    getRowH: function () { return currentH; },
    setRowH: function (h) {
      currentH = clamp(Number(h) || 220);
      targetH = currentH;
      layoutAll();
      scheduleSettle();
    },
    previewVariant: function () { return currentH >= HD_ABOVE ? "hd" : "sm"; },
  };
})();
