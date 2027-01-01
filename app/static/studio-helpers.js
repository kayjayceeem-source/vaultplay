/* KeepPlay v1.8 — Pure stateless Studio helpers & project model utilities.
 * Loaded before studio.js via ensureStudioLoaded().
 */
(function () {
  "use strict";

  function positiveScrubDimension(value) {
    var n = Number(value);
    return Number.isFinite(n) && n > 0 ? n : 0;
  }

  function scrubPreviewDimensions(clip, rec) {
    var cw = positiveScrubDimension(clip && clip.width);
    var ch = positiveScrubDimension(clip && clip.height);
    if (cw && ch) return { width: cw, height: ch };
    var rw = positiveScrubDimension(rec && rec.width);
    var rh = positiveScrubDimension(rec && rec.height);
    if (rw && rh) return { width: rw, height: rh };
    return { width: 16, height: 9 };
  }

  function setScrubPreviewBox(el, parentW, parentH, aspectW, aspectH) {
    if (!el || parentW <= 0 || parentH <= 0 || aspectW <= 0 || aspectH <= 0) return;
    var scale = Math.min(parentW / aspectW, parentH / aspectH);
    var boxW = Math.max(1, Math.round(aspectW * scale));
    var boxH = Math.max(1, Math.round(aspectH * scale));
    el.style.width = boxW + "px";
    el.style.height = boxH + "px";
    el.style.left = Math.round((parentW - boxW) / 2) + "px";
    el.style.top = Math.round((parentH - boxH) / 2) + "px";
  }

  function fmtTimecode(sec) {
    if (!isFinite(sec) || sec < 0) sec = 0;
    var totalMs = Math.round(sec * 1000);
    var m = Math.floor(totalMs / 60000);
    var s = Math.floor((totalMs % 60000) / 1000);
    var tenths = Math.floor((totalMs % 1000) / 100);
    return String(m).padStart(2, "0") + ":" + String(s).padStart(2, "0") + "." + tenths;
  }

  function fmtTime(sec) {
    if (!isFinite(sec) || sec < 0) sec = 0;
    var m = Math.floor(sec / 60);
    var s = Math.floor(sec % 60);
    return m + ":" + String(s).padStart(2, "0");
  }

  function fmtSec1(sec) {
    return (Math.round((Number(sec) || 0) * 10) / 10).toFixed(1) + "s";
  }

  function cutRangesKey(ranges) {
    if (!Array.isArray(ranges) || !ranges.length) return "";
    return ranges.map(function (r) {
      return (Number(r.start) || 0).toFixed(3) + "-" + (Number(r.end) || 0).toFixed(3);
    }).join(",");
  }

  function stHasColor(c) {
    if (!c) return false;
    return !!(
      (c.brightness && Math.abs(c.brightness) > 0.001) ||
      (c.contrast && Math.abs(c.contrast - 1) > 0.001) ||
      (c.saturation && Math.abs(c.saturation - 1) > 0.001) ||
      (c.temperature && Math.abs(c.temperature) > 0.001) ||
      (c.vignette && c.vignette > 0.001) ||
      (c.preset && c.preset !== "none")
    );
  }

  function stColorCssFilter(c) {
    if (!c) return "";
    var parts = [];
    if (c.brightness) parts.push("brightness(" + Math.max(0.1, 1 + Number(c.brightness)).toFixed(3) + ")");
    if (c.contrast && c.contrast !== 1) parts.push("contrast(" + Number(c.contrast).toFixed(3) + ")");
    if (c.saturation !== undefined && c.saturation !== 1) parts.push("saturate(" + Number(c.saturation).toFixed(3) + ")");
    if (c.temperature) parts.push("sepia(" + Math.min(1, Math.abs(Number(c.temperature)) * 0.5).toFixed(3) + ")");
    return parts.join(" ");
  }

  window.VP_STUDIO_HELPERS = {
    positiveScrubDimension: positiveScrubDimension,
    scrubPreviewDimensions: scrubPreviewDimensions,
    setScrubPreviewBox: setScrubPreviewBox,
    fmtTimecode: fmtTimecode,
    fmtTime: fmtTime,
    fmtSec1: fmtSec1,
    cutRangesKey: cutRangesKey,
    stHasColor: stHasColor,
    stColorCssFilter: stColorCssFilter,
  };
})();
