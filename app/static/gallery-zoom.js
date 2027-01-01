/* KeepPlay v1.2.2 — Thumbnail Grid Width Zoom (strict 3..10 columns, per-user persistence, smooth CSS grid) */
(function () {
  "use strict";

  var MIN_COLS = 3;
  var MAX_COLS = 10;
  var DEFAULT_COLS = 5;
  var MIN_H = 140;
  var MAX_H = 400;
  var HD_COLS_AT_OR_BELOW = 5;
  var STORE_PREFIX = "vp_gallery_cols";
  var WHEEL_STEP_PX = 90;
  var RESIZE_CLASS_MS = 180;
  var PERSIST_MS = 200;
  var GRIDS = ["mediaGrid", "collectionMediaGrid", "trashGrid", "dlDoneList", "stpGrid"];

  var userScope = "";
  var currentCols = DEFAULT_COLS;
  var wheelAccum = 0;
  var wheelRaf = 0;
  var settleTimer = 0;
  var persistTimer = 0;

  function clampCols(v) {
    var n = Math.round(Number(v));
    if (!isFinite(n)) return DEFAULT_COLS;
    return Math.max(MIN_COLS, Math.min(MAX_COLS, n));
  }

  function storeKey() {
    return userScope ? (STORE_PREFIX + ":" + userScope) : STORE_PREFIX;
  }

  function colsToRowH(cols) {
    var t = (MAX_COLS - clampCols(cols)) / (MAX_COLS - MIN_COLS);
    return Math.round(MIN_H + t * (MAX_H - MIN_H));
  }

  function rowHToCols(h) {
    var clampedH = Math.max(MIN_H, Math.min(MAX_H, Number(h) || 220));
    var t = (clampedH - MIN_H) / (MAX_H - MIN_H);
    return clampCols(MAX_COLS - t * (MAX_COLS - MIN_COLS));
  }

  function loadSaved() {
    try {
      var raw = localStorage.getItem(storeKey());
      if (raw !== null && raw !== "") {
        var parsed = parseInt(raw, 10);
        if (isFinite(parsed)) return clampCols(parsed);
      }
    } catch (_e) {}
    return window.innerWidth <= 768 ? 5 : DEFAULT_COLS;
  }

  currentCols = loadSaved();

  function visibleGrids() {
    var out = [];
    GRIDS.forEach(function (id) {
      var g = document.getElementById(id);
      if (g && !g.hidden && g.offsetParent !== null && g.children.length > 0) out.push(g);
    });
    return out;
  }

  function applyColsToGrid(grid) {
    if (!grid) return;
    var cols = clampCols(currentCols);
    grid.style.setProperty("--grid-cols", String(cols));
    var mobileCols = cols <= 4 ? 2 : (cols <= 7 ? 3 : 4);
    grid.style.setProperty("--mobile-grid-cols", String(mobileCols));
    grid.setAttribute("data-grid-cols", String(cols));
    var rowH = Math.round(Math.max(150, Math.min(350, 400 - cols * 30)));
    // Large screens (e.g. 4K TV at 100% scaling): thumbnails grow with the viewport
    // instead of staying desktop-sized. The density slider still sets the base size.
    if (window.innerWidth >= 2200) {
      rowH = Math.round(rowH * Math.min(1.7, window.innerWidth / 1920));
    }
    grid.style.setProperty("--justified-row-h", rowH + "px");
    grid.classList.toggle("compact-clean", cols >= 6);
  }

  function layoutGrid(grid) {
    applyColsToGrid(grid);
    if (grid && window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.refresh(grid);
  }

  // All size controls reflect one shared, per-user value.
  function syncSizeControls() {
    var value = String(MAX_COLS + MIN_COLS - currentCols);
    document.querySelectorAll(".density-control input[type='range']").forEach(function (slider) {
      if (slider.value !== value) slider.value = value;
    });
  }

  // F100: thumbnail density slider (fewer columns = larger thumbnails).
  function bindSizeControl(control) {
    var slider = control && control.querySelector("input[type='range']");
    if (!slider) return;
    slider.min = String(MIN_COLS);
    slider.max = String(MAX_COLS);
    slider.value = String(MAX_COLS + MIN_COLS - currentCols);
    slider.addEventListener("input", function () {
      setCols(MAX_COLS + MIN_COLS - Number(slider.value));
    });
  }

  // Clone the Library control so every entry point has the same look and label.
  function createSizeControl(testId) {
    var control = document.getElementById("densityControl").cloneNode(true);
    control.removeAttribute("id");
    control.setAttribute("data-testid", testId + "-control");
    var slider = control.querySelector("input[type='range']");
    slider.removeAttribute("id");
    slider.setAttribute("data-testid", testId);
    bindSizeControl(control);
    return control;
  }

  function layoutAll() {
    if (window.UIKit && window.UIKit.refreshMediaGridSize) window.UIKit.refreshMediaGridSize();
    GRIDS.forEach(function (id) {
      layoutGrid(document.getElementById(id));
    });
    syncSizeControls();
  }

  function scheduleLayoutAll() {
    requestAnimationFrame(layoutAll);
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

  function persistNow() {
    try { localStorage.setItem(storeKey(), String(clampCols(currentCols))); } catch (_e) {}
  }

  function schedulePersist() {
    clearTimeout(persistTimer);
    persistTimer = setTimeout(persistNow, PERSIST_MS);
  }

  function setCols(n) {
    var next = clampCols(n);
    var changed = next !== currentCols;
    currentCols = next;
    layoutAll();
    persistNow();
    if (changed) {
      var grids = visibleGrids();
      if (grids.length) markResizing(grids);
    }
    return currentCols;
  }

  function setUserScope(uid) {
    userScope = uid !== null && uid !== undefined && uid !== "" ? String(uid) : "";
    currentCols = loadSaved();
    layoutAll();
    return currentCols;
  }

  function normalizeDelta(e) {
    var d = Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
    if (e.deltaMode === 1) d *= 16;
    else if (e.deltaMode === 2) d *= window.innerHeight;
    return d;
  }

  function applyWheel() {
    wheelRaf = 0;
    if (Math.abs(wheelAccum) < WHEEL_STEP_PX) return;
    // Wheel up (negative delta) => zoom in => fewer, wider columns (toward MIN_COLS = 3)
    // Wheel down (positive delta) => zoom out => more, narrower columns (toward MAX_COLS = 10)
    var steps = wheelAccum > 0 ? Math.floor(wheelAccum / WHEEL_STEP_PX) : Math.ceil(wheelAccum / WHEEL_STEP_PX);
    wheelAccum -= steps * WHEEL_STEP_PX;
    var next = clampCols(currentCols + steps);
    if (next !== currentCols) {
      currentCols = next;
      var grids = visibleGrids();
      markResizing(grids);
      layoutAll();
      schedulePersist();
    }
  }

  window.addEventListener("wheel", function (e) {
    if (!e.shiftKey || e.ctrlKey || e.metaKey) return;
    var ql = document.getElementById("quickLookOverlay");
    if (ql && !ql.hidden && !ql.classList.contains("floating-mode")) return;
    if (!visibleGrids().length) return;
    e.preventDefault();
    wheelAccum += normalizeDelta(e);
    if (!wheelRaf) wheelRaf = requestAnimationFrame(applyWheel);
  }, { passive: false });

  document.addEventListener("DOMContentLoaded", layoutAll);

  // MediaGrid uses the same per-user preference as the Library.
  function registerSharedSize() {
    if (!window.UIKit || !window.UIKit.setMediaGridSizeStore) return;
    window.UIKit.setMediaGridSizeStore({
      min: MIN_COLS,
      max: MAX_COLS,
      defaultCols: DEFAULT_COLS,
      get: function () { return currentCols; },
      set: function (cols) {
        setCols(cols);
        var librarySlider = document.getElementById("densitySlider");
        if (librarySlider) librarySlider.value = String(MAX_COLS + MIN_COLS - currentCols);
      },
      rowHeight: function (cols) {
        return Math.round(Math.max(150, Math.min(350, 400 - clampCols(cols) * 30)));
      }
    });
  }
  document.addEventListener("uk-media-grid-ready", registerSharedSize);

  window.VP_GALLERY_ZOOM = {
    MIN_COLS: MIN_COLS,
    MAX_COLS: MAX_COLS,
    layoutAll: layoutAll,
    layoutGrid: layoutGrid,
    bindSizeControl: bindSizeControl,
    createSizeControl: createSizeControl,
    scheduleLayoutAll: scheduleLayoutAll,
    getCols: function () { return currentCols; },
    setCols: setCols,
    setUserScope: setUserScope,
    getRowH: function () { return colsToRowH(currentCols); },
    setRowH: function (h) {
      setCols(rowHToCols(h));
      return colsToRowH(currentCols);
    },
    previewVariant: function () { return currentCols <= HD_COLS_AT_OR_BELOW ? "hd" : "sm"; },
  };
})();
