/* v0.2.3 gallery thumbnail zoom: Shift/Ctrl + wheel, toolbar −/slider/+.
 *
 * Smoothness rules (Apple Photos feel):
 * - Tile size is driven only by the CSS variable --row-h, so zooming never
 *   rebuilds cards.
 * - Wheel input moves targetRowH; each animation frame eases currentRowH
 *   toward it (exponential lerp) until settled.
 * - The card under the pointer (or nearest the viewport center) keeps its
 *   screen position while sizes change, so the gallery does not jump.
 * - localStorage save and sm<->hd preview quality switch wait until 150ms
 *   after the zoom settles.
 */
(function () {
  "use strict";

  const MIN_H = 140;
  const MAX_H = 440;
  const HD_ABOVE = 260;
  const STORE_KEY = "vp.galleryRowH";
  const SETTLE_MS = 150;
  const EASE = 0.28; // fraction of remaining distance per frame (~60fps)
  const GRIDS = ["grid", "editedGrid", "trashGrid"];

  const clamp = (v) => Math.max(MIN_H, Math.min(MAX_H, v));
  const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  function loadSaved() {
    try {
      const v = parseFloat(localStorage.getItem(STORE_KEY) || "");
      if (isFinite(v)) return clamp(v);
    } catch (_e) {}
    return window.innerWidth <= 720 ? 150 : 240;
  }

  let currentRowH = loadSaved();
  let targetRowH = currentRowH;
  let rafId = 0;
  let settleTimer = 0;
  let quality = "sm";
  let anchor = null; // { card, top } kept stable across frames
  let pointer = null; // last pointer position over a gallery

  const controls = [];

  function applyRowH(h) {
    document.documentElement.style.setProperty("--row-h", h.toFixed(2) + "px");
  }

  function visibleGrid() {
    for (const id of GRIDS) {
      const g = document.getElementById(id);
      if (g && g.offsetParent !== null && g.querySelector(".card")) return g;
    }
    return null;
  }

  function pickAnchorCard(grid) {
    if (!grid) return null;
    let el = null;
    if (pointer) {
      const hit = document.elementFromPoint(pointer.x, pointer.y);
      el = hit && hit.closest ? hit.closest(".card") : null;
      if (el && !grid.contains(el)) el = null;
    }
    if (!el) {
      const cards = grid.querySelectorAll(".card");
      const mid = window.innerHeight / 2;
      let best = Infinity;
      cards.forEach(function (c) {
        const r = c.getBoundingClientRect();
        if (r.bottom < 0 || r.top > window.innerHeight) return;
        const d = Math.abs((r.top + r.bottom) / 2 - mid);
        if (d < best) { best = d; el = c; }
      });
    }
    return el;
  }

  function captureAnchor() {
    const card = pickAnchorCard(visibleGrid());
    anchor = card ? { card: card, top: card.getBoundingClientRect().top } : null;
  }

  function restoreAnchor() {
    if (!anchor || !anchor.card.isConnected) return;
    const delta = anchor.card.getBoundingClientRect().top - anchor.top;
    if (Math.abs(delta) > 0.5) window.scrollBy(0, delta);
  }

  function syncControls() {
    controls.forEach(function (c) {
      c.slider.value = String(Math.round(targetRowH));
    });
  }

  function onSettled() {
    settleTimer = 0;
    try { localStorage.setItem(STORE_KEY, String(Math.round(currentRowH))); } catch (_e) {}
    refreshQuality();
    anchor = null;
  }

  function scheduleSettle() {
    if (settleTimer) clearTimeout(settleTimer);
    settleTimer = setTimeout(onSettled, SETTLE_MS);
  }

  function frame() {
    rafId = 0;
    const diff = targetRowH - currentRowH;
    if (Math.abs(diff) < 0.25 || reduceMotion) {
      currentRowH = targetRowH;
    } else {
      currentRowH += diff * EASE;
    }
    applyRowH(currentRowH);
    restoreAnchor();
    if (currentRowH !== targetRowH) {
      rafId = requestAnimationFrame(frame);
    } else {
      scheduleSettle();
    }
  }

  function setTarget(next) {
    next = clamp(next);
    if (Math.abs(next - targetRowH) < 0.01) return;
    if (!rafId) captureAnchor();
    targetRowH = next;
    syncControls();
    if (settleTimer) { clearTimeout(settleTimer); settleTimer = 0; }
    if (!rafId) rafId = requestAnimationFrame(frame);
  }

  function zoomBy(factor) {
    setTarget(targetRowH * factor);
  }

  // Only Shift+wheel zooms (Ctrl+wheel stays native browser page zoom); plain wheel scrolls.
  window.addEventListener("wheel", function (e) {
    if (!e.shiftKey || e.ctrlKey || e.metaKey || e.altKey) return;
    const grid = visibleGrid();
    if (!grid) return;
    const ql = document.getElementById("frameQuickLook");
    if (ql && !ql.hidden) return;
    e.preventDefault();
    pointer = { x: e.clientX, y: e.clientY };
    // Shift+wheel often arrives as horizontal delta on some mice/OS.
    const delta0 = Math.abs(e.deltaY) >= Math.abs(e.deltaX) ? e.deltaY : e.deltaX;
    let delta = delta0;
    if (e.deltaMode === 1) delta *= 16;
    else if (e.deltaMode === 2) delta *= window.innerHeight;
    delta = Math.max(-240, Math.min(240, delta));
    zoomBy(Math.exp(-delta * 0.0022));
  }, { passive: false });

  document.addEventListener("pointermove", function (e) {
    pointer = { x: e.clientX, y: e.clientY };
  }, { passive: true });

  function makeControl() {
    const wrap = document.createElement("div");
    wrap.className = "zoom-ctl";
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "썸네일 크기");
    const minus = document.createElement("button");
    minus.type = "button";
    minus.textContent = "−";
    minus.setAttribute("aria-label", "썸네일 작게");
    const slider = document.createElement("input");
    slider.type = "range";
    slider.min = String(MIN_H);
    slider.max = String(MAX_H);
    slider.step = "1";
    slider.value = String(Math.round(currentRowH));
    slider.setAttribute("aria-label", "썸네일 크기");
    slider.dataset.galleryZoom = "1";
    const plus = document.createElement("button");
    plus.type = "button";
    plus.textContent = "+";
    plus.setAttribute("aria-label", "썸네일 크게");
    minus.addEventListener("click", function () { pointer = null; zoomBy(1 / 1.2); });
    plus.addEventListener("click", function () { pointer = null; zoomBy(1.2); });
    slider.addEventListener("input", function () { pointer = null; setTarget(parseFloat(slider.value)); });
    wrap.appendChild(minus);
    wrap.appendChild(slider);
    wrap.appendChild(plus);
    controls.push({ slider: slider });
    return wrap;
  }

  function mountControls() {
    ["view-library", "view-edited", "view-trash"].forEach(function (id) {
      const view = document.getElementById(id);
      const tools = view && view.querySelector(".view-tools");
      if (tools && !tools.querySelector(".zoom-ctl")) tools.insertBefore(makeControl(), tools.firstChild);
    });
  }

  // Density buttons (넓게/촘촘하게) become presets of the same smooth zoom.
  document.addEventListener("click", function (e) {
    const btn = e.target.closest && e.target.closest("[data-density]");
    if (!btn) return;
    pointer = null;
    setTarget(btn.dataset.density === "compact" ? 180 : 240);
  });

  // hd when the rendered tile is tall in CSS px (> 260) or in device px
  // (> 340), so Chrome Ctrl+wheel page zoom also upgrades to crisp hd.
  function renderedTileHeight() {
    const grid = visibleGrid();
    const poster = grid && grid.querySelector(".card > .poster");
    const h = poster ? poster.getBoundingClientRect().height : 0;
    return h > 0 ? h : currentRowH;
  }
  function refreshQuality() {
    const h = renderedTileHeight();
    const dpr = window.devicePixelRatio || 1;
    const next = h > HD_ABOVE || h * dpr > 340 ? "hd" : "sm";
    document.documentElement.dataset.previewQuality = next;
    if (next !== quality) {
      quality = next;
      // Let an active hover preview cross-fade to the new quality.
      document.querySelectorAll(".poster.previewing").forEach(function (p) {
        if (typeof p._vpUpgradePreview === "function") p._vpUpgradePreview();
      });
    }
  }
  let viewportTimer = 0;
  function onViewportChange() {
    if (viewportTimer) clearTimeout(viewportTimer);
    viewportTimer = setTimeout(function () { viewportTimer = 0; refreshQuality(); }, SETTLE_MS);
  }
  window.addEventListener("resize", onViewportChange);
  if (window.visualViewport) window.visualViewport.addEventListener("resize", onViewportChange);

  applyRowH(currentRowH);
  refreshQuality();
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", mountControls);
  } else {
    mountControls();
  }

  window.VP_GALLERY = {
    previewQuality: function () { refreshQuality(); return quality; },
    rowHeight: function () { return currentRowH; },
    targetRowHeight: function () { return targetRowH; },
  };
})();
