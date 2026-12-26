/* VaultPlay v0.2.6 Shift+wheel gallery zoom: instant (no easing lag) justified
 * rows, one layout per animation frame, pointer-anchored scroll, debounced
 * persistence. The justified layout writes --card-w/--card-h per card; measured
 * at ~0.4 ms for 240 cards, so it stays well inside one frame while keeping the
 * exact edge-to-edge rows (a pure-CSS flex approximation changed row heights). */
(function () {
  "use strict";

  var MIN_H = 140;
  var MAX_H = 400;
  var HD_ABOVE = 250;
  var STORE_KEY = "vp_gallery_row_h";
  var WHEEL_GAIN = 0.0022; // exponential: each wheel pixel scales the row height
  var MAX_DELTA_PER_FRAME = 400;
  var RESIZE_CLASS_MS = 150;
  var PERSIST_MS = 250;
  var GRIDS = ["mediaGrid", "collectionMediaGrid", "trashGrid", "dlDoneList"];

  function clamp(v) { return Math.max(MIN_H, Math.min(MAX_H, v)); }

  function loadSaved() {
    try {
      var v = parseFloat(localStorage.getItem(STORE_KEY) || "");
      if (isFinite(v)) return clamp(v);
    } catch (_e) {}
    return window.innerWidth <= 720 ? 155 : 220;
  }

  var currentH = loadSaved();
  var pendingDelta = 0;
  var wheelRaf = 0;
  var settleTimer = 0;
  var persistTimer = 0;
  var layoutRaf = 0;
  var pointerX = 0;
  var pointerY = 0;
  var pointerKnown = false;

  window.addEventListener("pointermove", function (e) {
    pointerX = e.clientX;
    pointerY = e.clientY;
    pointerKnown = true;
  }, { passive: true });

  function visibleGrids() {
    var out = [];
    GRIDS.forEach(function (id) {
      var g = document.getElementById(id);
      if (g && !g.hidden && g.offsetParent !== null && g.children.length > 0) out.push(g);
    });
    return out;
  }

  function layoutGrid(grid) {
    if (!grid || grid.hidden || grid.offsetParent === null) return;
    var cards = grid.querySelectorAll(".media-card");
    if (!cards.length) return;
    var containerW = Math.floor(grid.getBoundingClientRect().width);
    if (containerW <= 0) return;
    var gap = 10;
    var targetRowH = currentH;

    var row = [];
    var rowAspectSum = 0;

    function setSize(card, w, h) {
      // Skip identical writes so unchanged cards don't invalidate style.
      if (card.__vpW !== w) {
        card.__vpW = w;
        card.style.setProperty("--card-w", w + "px");
      }
      if (card.__vpH !== h) {
        card.__vpH = h;
        card.style.setProperty("--card-h", h + "px");
      }
    }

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
          widths.push(Math.max(64, Math.floor(usableW * (row[i].ar / rowAspectSum))));
          sumW += widths[i];
        }
        var rem = usableW - sumW;
        for (var j = 0; rem > 0 && j < widths.length; j++, rem--) widths[j] += 1;
        for (var k = widths.length - 1; rem < 0 && k >= 0; k--) {
          if (widths[k] > 64) {
            widths[k] -= 1;
            rem += 1;
          }
        }
        for (var m = 0; m < row.length; m++) setSize(row[m].card, widths[m], h);
      } else {
        var lastH = Math.round(Math.max(110, Math.min(targetRowH, usableW / Math.max(0.4, rowAspectSum))));
        for (var n = 0; n < row.length; n++) {
          setSize(row[n].card, Math.max(96, Math.round(lastH * row[n].ar)), lastH);
        }
      }
      row = [];
      rowAspectSum = 0;
    }

    for (var c = 0; c < cards.length; c++) {
      var card = cards[c];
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
          if (Math.abs(curH - targetRowH) <= Math.abs(nextH - targetRowH)) flushRow(false);
        }
      }
      row.push({ card: card, ar: ar });
      rowAspectSum += ar;
    }
    flushRow(true);
  }

  function layoutAll() {
    GRIDS.forEach(function (id) { layoutGrid(document.getElementById(id)); });
  }

  function scheduleLayoutAll() {
    if (layoutRaf) return;
    layoutRaf = requestAnimationFrame(function () {
      layoutRaf = 0;
      layoutAll();
    });
  }

  /** Card under the pointer (or viewport center) and the pointer's fraction inside it. */
  function captureAnchor(grids) {
    var x = pointerKnown ? pointerX : window.innerWidth / 2;
    var y = pointerKnown ? pointerY : window.innerHeight / 2;
    for (var g = 0; g < grids.length; g++) {
      var cards = grids[g].querySelectorAll(".media-card");
      for (var i = 0; i < cards.length; i++) {
        var r = cards[i].getBoundingClientRect();
        if (x >= r.left && x <= r.right && y >= r.top && y <= r.bottom && r.height > 0) {
          return { card: cards[i], frac: (y - r.top) / r.height, y: y };
        }
      }
    }
    return null;
  }

  function restoreAnchor(anchor) {
    if (!anchor || !anchor.card.isConnected) return;
    var r = anchor.card.getBoundingClientRect();
    var want = r.top + anchor.frac * r.height;
    var dy = want - anchor.y;
    if (Math.abs(dy) >= 1) window.scrollBy(0, dy);
  }

  function markResizing(grids) {
    grids.forEach(function (g) { g.classList.add("is-resizing-grid"); });
    clearTimeout(settleTimer);
    settleTimer = setTimeout(function () {
      GRIDS.forEach(function (id) {
        var g = document.getElementById(id);
        if (g) g.classList.remove("is-resizing-grid");
      });
    }, RESIZE_CLASS_MS);
  }

  function schedulePersist() {
    clearTimeout(persistTimer);
    persistTimer = setTimeout(function () {
      try { localStorage.setItem(STORE_KEY, String(Math.round(currentH))); } catch (_e) {}
    }, PERSIST_MS);
  }

  function applyWheel() {
    wheelRaf = 0;
    var delta = pendingDelta;
    pendingDelta = 0;
    if (!delta) return;
    var next = clamp(currentH * Math.exp(-delta * WHEEL_GAIN));
    if (Math.abs(next - currentH) < 0.01) return;
    var grids = visibleGrids();
    var anchor = captureAnchor(grids);
    currentH = next;
    markResizing(grids);
    grids.forEach(layoutGrid);
    restoreAnchor(anchor);
    schedulePersist();
  }

  function normalizeDelta(e) {
    var d = Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
    if (e.deltaMode === 1) d *= 16; // lines
    else if (e.deltaMode === 2) d *= window.innerHeight; // pages
    return Math.max(-MAX_DELTA_PER_FRAME, Math.min(MAX_DELTA_PER_FRAME, d));
  }

  window.addEventListener("wheel", function (e) {
    if (!e.shiftKey || e.ctrlKey || e.metaKey) return;
    var ql = document.getElementById("quickLookOverlay");
    if (ql && !ql.hidden && !ql.classList.contains("floating-mode")) return;
    if (!visibleGrids().length) return;
    e.preventDefault();
    pointerX = e.clientX;
    pointerY = e.clientY;
    pointerKnown = true;
    pendingDelta += normalizeDelta(e);
    if (!wheelRaf) wheelRaf = requestAnimationFrame(applyWheel);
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
      layoutAll();
      schedulePersist();
    },
    previewVariant: function () { return currentH >= HD_ABOVE ? "hd" : "sm"; },
  };
})();
