/* VaultPlay desktop-first video editor — GNOME Footage / iOS Photos minimal dock,
 * live playback while cropping & trimming, LosslessCut-inspired shortcuts (I, O, , . Space). */
(function () {
  "use strict";

  const FRAME_STEP = 1 / 30;
  const MIN_CROP = 0.08;

  function fmtPrecise(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const m = Math.floor(s / 60);
    const r = s - m * 60;
    const whole = Math.floor(r);
    const tenths = Math.floor((r - whole) * 10);
    return m + ":" + String(whole).padStart(2, "0") + "." + tenths;
  }

  function createEditor(hooks) {
    const stageEl = document.getElementById("playerStage");
    const videoEl = document.getElementById("videoEl");
    const playerFoot = document.getElementById("playerFoot");
    const editToggleBtn = document.getElementById("playerEditBtn");
    const editDock = document.getElementById("editDock");

    const cropOverlay = document.getElementById("cropOverlay");
    const cropBox = document.getElementById("cropBox");
    const cropBadge = document.getElementById("cropBadge");
    const cropPresets = document.getElementById("cropPresets");

    const editPlayBtn = document.getElementById("editPlayBtn");
    const editLoopBtn = document.getElementById("editLoopBtn");
    const trimTrack = document.getElementById("trimTrack");
    const trimRangeEl = document.getElementById("trimRange");
    const trimPlayhead = document.getElementById("trimPlayhead");
    const handleStart = document.getElementById("trimHandleStart");
    const handleEnd = document.getElementById("trimHandleEnd");
    const trimReadout = document.getElementById("trimReadout");
    const setInBtn = document.getElementById("editSetInBtn");
    const setOutBtn = document.getElementById("editSetOutBtn");

    const rotLeftBtn = document.getElementById("editRotLeft");
    const rotRightBtn = document.getElementById("editRotRight");
    const flipHBtn = document.getElementById("editFlipH");
    const flipVBtn = document.getElementById("editFlipV");
    const cropToggleBtn = document.getElementById("editCropToggle");
    const muteToggleBtn = document.getElementById("editMuteToggle");
    const posterBtn = document.getElementById("editPosterBtn");
    const trimModeBtn = document.getElementById("editTrimMode");
    const saveCopyBtn = document.getElementById("editSaveCopy");
    const saveReplaceBtn = document.getElementById("editSaveReplace");
    const qualitySel = document.getElementById("editQuality");
    const replaceWarnEl = document.getElementById("editReplaceWarn");
    const cancelBtn = document.getElementById("editCancelBtn");
    const submitBtn = document.getElementById("editSubmitBtn");

    let active = false;
    let item = null;
    let duration = 0;
    let loopInRange = true;
    let submitting = false;

    let st = {
      rotate: 0,
      flip_h: false,
      flip_v: false,
      mute: false,
      cropOn: false,
      crop: { x: 0.1, y: 0.1, w: 0.8, h: 0.8 },
      aspect: null, // null = free, or number w/h
      trimStart: 0,
      trimEnd: 0,
      trimMode: "accurate",
      saveMode: "copy",
    };

    function resetState(mediaItem) {
      item = mediaItem;
      duration = Number(videoEl.duration || (mediaItem && mediaItem.duration_sec) || 0);
      st = {
        rotate: 0,
        flip_h: false,
        flip_v: false,
        mute: false,
        cropOn: false,
        crop: { x: 0.1, y: 0.1, w: 0.8, h: 0.8 },
        aspect: null,
        trimStart: 0,
        trimEnd: duration,
        trimMode: "accurate",
        saveMode: "copy",
      };
      submitting = false;
      syncUI();
    }

    function applyVideoTransform() {
      if (!active) {
        videoEl.style.transform = "";
        return;
      }
      const parts = [];
      if (st.rotate) parts.push("rotate(" + st.rotate + "deg)");
      if (st.flip_h) parts.push("scaleX(-1)");
      if (st.flip_v) parts.push("scaleY(-1)");
      // Scale slightly when rotated 90/270 so landscape video fits stage height cleanly.
      if (st.rotate === 90 || st.rotate === 270) {
        const vw = videoEl.videoWidth || 16;
        const vh = videoEl.videoHeight || 9;
        if (vw > vh) {
          const factor = Math.max(0.45, Math.min(1, vh / vw));
          parts.push("scale(" + factor.toFixed(3) + ")");
        }
      }
      videoEl.style.transform = parts.join(" ");
    }

    function getRenderedVideoRect() {
      const elRect = videoEl.getBoundingClientRect();
      const natW = videoEl.videoWidth || (item && item.width) || 0;
      const natH = videoEl.videoHeight || (item && item.height) || 0;
      if (!natW || !natH || elRect.width < 20 || elRect.height < 20) return elRect;
      const swapped = st.rotate === 90 || st.rotate === 270;
      const effRatio = swapped ? (natH / natW) : (natW / natH);
      const boxRatio = elRect.width / elRect.height;
      let w = elRect.width;
      let h = elRect.height;
      if (boxRatio > effRatio) {
        w = h * effRatio;
      } else {
        h = w / effRatio;
      }
      return {
        left: elRect.left + (elRect.width - w) / 2,
        top: elRect.top + (elRect.height - h) / 2,
        width: w,
        height: h,
      };
    }

    function syncCropOverlayRect() {
      if (!active || !st.cropOn) {
        cropOverlay.hidden = true;
        return;
      }
      const wrapRect = videoEl.parentElement.getBoundingClientRect();
      const vidRect = getRenderedVideoRect();
      if (vidRect.width < 20 || vidRect.height < 20) {
        cropOverlay.hidden = true;
        return;
      }
      cropOverlay.hidden = false;
      cropOverlay.style.left = (vidRect.left - wrapRect.left) + "px";
      cropOverlay.style.top = (vidRect.top - wrapRect.top) + "px";
      cropOverlay.style.width = vidRect.width + "px";
      cropOverlay.style.height = vidRect.height + "px";

      cropBox.style.left = (st.crop.x * 100).toFixed(3) + "%";
      cropBox.style.top = (st.crop.y * 100).toFixed(3) + "%";
      cropBox.style.width = (st.crop.w * 100).toFixed(3) + "%";
      cropBox.style.height = (st.crop.h * 100).toFixed(3) + "%";
      if (cropBadge) {
        const swapped = st.rotate === 90 || st.rotate === 270;
        const baseW = swapped ? (videoEl.videoHeight || (item && item.height) || 1080) : (videoEl.videoWidth || (item && item.width) || 1920);
        const baseH = swapped ? (videoEl.videoWidth || (item && item.width) || 1920) : (videoEl.videoHeight || (item && item.height) || 1080);
        const pxW = Math.max(16, Math.floor((baseW * st.crop.w) / 2) * 2);
        const pxH = Math.max(16, Math.floor((baseH * st.crop.h) / 2) * 2);
        const ratio = pxW / Math.max(1, pxH);
        let rLabel = ratio.toFixed(2) + ":1";
        if (Math.abs(ratio - 1) < 0.04) rLabel = "1:1";
        else if (Math.abs(ratio - 16 / 9) < 0.05) rLabel = "16:9";
        else if (Math.abs(ratio - 9 / 16) < 0.05) rLabel = "9:16";
        else if (Math.abs(ratio - 4 / 3) < 0.05) rLabel = "4:3";
        cropBadge.textContent = pxW + "×" + pxH + " · " + rLabel;
      }
    }

    function syncTrimBar() {
      const dur = Math.max(0.1, duration || Number(videoEl.duration || 0));
      const sPct = Math.max(0, Math.min(100, (st.trimStart / dur) * 100));
      const ePct = Math.max(sPct, Math.min(100, (st.trimEnd / dur) * 100));
      const cPct = Math.max(0, Math.min(100, ((videoEl.currentTime || 0) / dur) * 100));
      trimRangeEl.style.left = sPct + "%";
      trimRangeEl.style.width = Math.max(0.5, ePct - sPct) + "%";
      handleStart.style.left = sPct + "%";
      handleEnd.style.left = ePct + "%";
      trimPlayhead.style.left = cPct + "%";
      const span = Math.max(0, st.trimEnd - st.trimStart);
      trimReadout.textContent =
        fmtPrecise(st.trimStart) + " → " + fmtPrecise(st.trimEnd) + " (" + span.toFixed(1) + "s)";
    }

    function hasAnyChange() {
      const dur = duration || Number(videoEl.duration || 0);
      const trimmed = dur > 0 && (st.trimStart > 0.05 || st.trimEnd < dur - 0.05);
      return (
        st.rotate !== 0 ||
        st.flip_h ||
        st.flip_v ||
        st.mute ||
        st.cropOn ||
        trimmed
      );
    }

    function syncUI() {
      editToggleBtn.setAttribute("aria-pressed", active ? "true" : "false");
      stageEl.classList.toggle("editing", active);
      editDock.hidden = !active;
      playerFoot.hidden = active;

      flipHBtn.setAttribute("aria-pressed", st.flip_h ? "true" : "false");
      flipVBtn.setAttribute("aria-pressed", st.flip_v ? "true" : "false");
      cropToggleBtn.setAttribute("aria-pressed", st.cropOn ? "true" : "false");
      muteToggleBtn.setAttribute("aria-pressed", st.mute ? "true" : "false");
      editLoopBtn.setAttribute("aria-pressed", loopInRange ? "true" : "false");
      cropPresets.hidden = !st.cropOn;

      const mustReencode = st.cropOn || st.flip_h || st.flip_v;
      if (mustReencode && st.trimMode === "lossless") {
        st.trimMode = "accurate";
      }
      trimModeBtn.disabled = mustReencode;
      trimModeBtn.textContent = st.trimMode === "lossless" ? "무손실 트림" : "정밀 인코딩";
      trimModeBtn.title = mustReencode
        ? "크롭/반전 사용 시 자동으로 정밀 인코딩이 적용돼요."
        : "클릭해 정밀 인코딩 / 초고속 무손실 트림을 전환해요.";

      saveCopyBtn.setAttribute("aria-pressed", st.saveMode === "copy" ? "true" : "false");
      saveReplaceBtn.setAttribute("aria-pressed", st.saveMode === "replace" ? "true" : "false");
      replaceWarnEl.hidden = st.saveMode !== "replace";

      const playing = !videoEl.paused && !videoEl.ended;
      editPlayBtn.dataset.playing = playing ? "true" : "false";
      submitBtn.disabled = submitting || !hasAnyChange();

      applyVideoTransform();
      syncTrimBar();
      requestAnimationFrame(syncCropOverlayRect);
    }

    function open(mediaItem) {
      if (!mediaItem) return;
      active = true;
      resetState(mediaItem);
    }

    function close() {
      if (!active) return;
      active = false;
      videoEl.style.transform = "";
      cropOverlay.hidden = true;
      editDock.hidden = true;
      playerFoot.hidden = false;
      stageEl.classList.remove("editing");
      editToggleBtn.setAttribute("aria-pressed", "false");
    }

    function applyAspectPreset(ratio) {
      st.aspect = ratio;
      if (!ratio) {
        syncCropOverlayRect();
        return;
      }
      const vidRect = getRenderedVideoRect();
      const stageRatio = vidRect.width > 0 && vidRect.height > 0 ? vidRect.width / vidRect.height : 16 / 9;
      // Compute normalized w, h such that (w * vidW) / (h * vidH) == ratio
      let w = 0.8;
      let h = (w * stageRatio) / ratio;
      if (h > 0.88) {
        h = 0.88;
        w = (h * ratio) / stageRatio;
      }
      w = Math.max(MIN_CROP, Math.min(1, w));
      h = Math.max(MIN_CROP, Math.min(1, h));
      st.crop = { x: (1 - w) / 2, y: (1 - h) / 2, w: w, h: h };
      syncCropOverlayRect();
    }

    // ---- Trim drag interactions ----
    function bindTrimDrag(el, mode) {
      el.addEventListener("pointerdown", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
        el.setPointerCapture(ev.pointerId);
        const dur = Math.max(0.1, duration || Number(videoEl.duration || 0));

        function onMove(mv) {
          const rect = trimTrack.getBoundingClientRect();
          const frac = Math.max(0, Math.min(1, (mv.clientX - rect.left) / Math.max(1, rect.width)));
          const sec = frac * dur;
          if (mode === "start") {
            st.trimStart = Math.max(0, Math.min(sec, st.trimEnd - 0.2));
            videoEl.currentTime = st.trimStart;
          } else if (mode === "end") {
            st.trimEnd = Math.min(dur, Math.max(sec, st.trimStart + 0.2));
            videoEl.currentTime = st.trimEnd;
          } else {
            videoEl.currentTime = sec;
          }
          syncUI();
        }
        function onUp() {
          el.removeEventListener("pointermove", onMove);
          el.removeEventListener("pointerup", onUp);
          el.removeEventListener("pointercancel", onUp);
        }
        el.addEventListener("pointermove", onMove);
        el.addEventListener("pointerup", onUp);
        el.addEventListener("pointercancel", onUp);
        if (mode === "scrub") onMove(ev);
      });
    }
    bindTrimDrag(handleStart, "start");
    bindTrimDrag(handleEnd, "end");
    bindTrimDrag(trimTrack, "scrub");

    // ---- Crop box & corner handles drag interactions ----
    cropBox.addEventListener("pointerdown", function (ev) {
      if (!active || !st.cropOn) return;
      ev.preventDefault();
      ev.stopPropagation();
      const handle = ev.target.closest("[data-crop-handle]");
      const mode = handle ? handle.dataset.cropHandle : "move";
      const startX = ev.clientX;
      const startY = ev.clientY;
      const orig = Object.assign({}, st.crop);
      const ovRect = cropOverlay.getBoundingClientRect();
      cropBox.setPointerCapture(ev.pointerId);

      function onMove(mv) {
        const dx = (mv.clientX - startX) / Math.max(1, ovRect.width);
        const dy = (mv.clientY - startY) / Math.max(1, ovRect.height);
        let x = orig.x;
        let y = orig.y;
        let w = orig.w;
        let h = orig.h;

        if (mode === "move") {
          x = Math.max(0, Math.min(1 - w, orig.x + dx));
          y = Math.max(0, Math.min(1 - h, orig.y + dy));
        } else {
          if (mode.includes("w")) {
            const nx = Math.max(0, Math.min(orig.x + orig.w - MIN_CROP, orig.x + dx));
            w = orig.x + orig.w - nx;
            x = nx;
          }
          if (mode.includes("e")) {
            w = Math.max(MIN_CROP, Math.min(1 - orig.x, orig.w + dx));
          }
          if (mode.includes("n")) {
            const ny = Math.max(0, Math.min(orig.y + orig.h - MIN_CROP, orig.y + dy));
            h = orig.y + orig.h - ny;
            y = ny;
          }
          if (mode.includes("s")) {
            h = Math.max(MIN_CROP, Math.min(1 - orig.y, orig.h + dy));
          }
        }
        st.crop = { x: x, y: y, w: w, h: h };
        syncCropOverlayRect();
        submitBtn.disabled = submitting || !hasAnyChange();
      }
      function onUp() {
        cropBox.removeEventListener("pointermove", onMove);
        cropBox.removeEventListener("pointerup", onUp);
        cropBox.removeEventListener("pointercancel", onUp);
      }
      cropBox.addEventListener("pointermove", onMove);
      cropBox.addEventListener("pointerup", onUp);
      cropBox.addEventListener("pointercancel", onUp);
    });

    // ---- Button bindings ----
    editToggleBtn.addEventListener("click", function () {
      if (active) {
        close();
      } else {
        open(hooks.getCurrentItem());
      }
    });

    cancelBtn.addEventListener("click", close);

    editPlayBtn.addEventListener("click", function () {
      if (videoEl.paused) {
        if (videoEl.currentTime < st.trimStart || videoEl.currentTime >= st.trimEnd - 0.05) {
          videoEl.currentTime = st.trimStart;
        }
        videoEl.play().catch(function () {});
      } else {
        videoEl.pause();
      }
    });

    editLoopBtn.addEventListener("click", function () {
      loopInRange = !loopInRange;
      syncUI();
    });

    setInBtn.addEventListener("click", function () {
      const cur = Number(videoEl.currentTime || 0);
      st.trimStart = Math.max(0, Math.min(cur, st.trimEnd - 0.2));
      syncUI();
    });

    setOutBtn.addEventListener("click", function () {
      const dur = duration || Number(videoEl.duration || 0);
      const cur = Number(videoEl.currentTime || 0);
      st.trimEnd = Math.min(dur, Math.max(cur, st.trimStart + 0.2));
      syncUI();
    });

    rotLeftBtn.addEventListener("click", function () {
      st.rotate = (st.rotate + 270) % 360;
      syncUI();
    });
    rotRightBtn.addEventListener("click", function () {
      st.rotate = (st.rotate + 90) % 360;
      syncUI();
    });
    flipHBtn.addEventListener("click", function () {
      st.flip_h = !st.flip_h;
      syncUI();
    });
    flipVBtn.addEventListener("click", function () {
      st.flip_v = !st.flip_v;
      syncUI();
    });
    cropToggleBtn.addEventListener("click", function () {
      st.cropOn = !st.cropOn;
      syncUI();
    });
    muteToggleBtn.addEventListener("click", function () {
      st.mute = !st.mute;
      videoEl.muted = st.mute;
      syncUI();
    });
    trimModeBtn.addEventListener("click", function () {
      st.trimMode = st.trimMode === "accurate" ? "lossless" : "accurate";
      syncUI();
    });
    saveCopyBtn.addEventListener("click", function () {
      st.saveMode = "copy";
      syncUI();
    });
    saveReplaceBtn.addEventListener("click", function () {
      st.saveMode = "replace";
      syncUI();
    });

    cropPresets.querySelectorAll("[data-aspect]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const val = btn.dataset.aspect;
        cropPresets.querySelectorAll("[data-aspect]").forEach(function (b) {
          b.setAttribute("aria-pressed", b === btn ? "true" : "false");
        });
        if (val === "reset") {
          st.crop = { x: 0.1, y: 0.1, w: 0.8, h: 0.8 };
          st.aspect = null;
          syncCropOverlayRect();
          return;
        }
        if (val === "free") {
          applyAspectPreset(null);
        } else {
          const parts = val.split(":");
          applyAspectPreset(Number(parts[0]) / Number(parts[1]));
        }
      });
    });

    posterBtn.addEventListener("click", async function () {
      if (!item) return;
      const atSec = Number(videoEl.currentTime || 0);
      posterBtn.disabled = true;
      try {
        await window.VP_API.setPoster(item.id, atSec);
        if (typeof hooks.onPosterUpdated === "function") {
          hooks.onPosterUpdated(item.id);
        }
        if (typeof hooks.onToast === "function") {
          hooks.onToast("현재 장면을 대표 썸네일로 저장했어요.");
        }
      } catch (err) {
        if (typeof hooks.onToast === "function") {
          hooks.onToast("대표 썸네일 저장 실패: " + err.message);
        }
      } finally {
        posterBtn.disabled = false;
      }
    });

    submitBtn.addEventListener("click", async function () {
      if (!item || submitting || !hasAnyChange()) return;
      submitting = true;
      submitBtn.disabled = true;
      const dur = duration || Number(videoEl.duration || 0);
      const trimmed = dur > 0 && (st.trimStart > 0.05 || st.trimEnd < dur - 0.05);
      const payload = {
        rotate: st.rotate,
        flip_h: st.flip_h,
        flip_v: st.flip_v,
        mute: st.mute,
        trim_mode: st.trimMode,
        save_mode: st.saveMode,
        quality: qualitySel ? qualitySel.value : "original",
      };
      if (trimmed) {
        payload.trim_start = Number(st.trimStart.toFixed(3));
        payload.trim_end = Number(st.trimEnd.toFixed(3));
      }
      if (st.cropOn) {
        payload.crop = {
          x: Number(st.crop.x.toFixed(4)),
          y: Number(st.crop.y.toFixed(4)),
          w: Number(st.crop.w.toFixed(4)),
          h: Number(st.crop.h.toFixed(4)),
        };
      }
      try {
        const job = await window.VP_API.createEditJob(item.id, payload);
        close();
        if (typeof hooks.onJobQueued === "function") {
          hooks.onJobQueued(job);
        }
      } catch (err) {
        submitting = false;
        submitBtn.disabled = false;
        if (typeof hooks.onToast === "function") {
          hooks.onToast("편집 시작 실패: " + err.message);
        }
      }
    });

    // ---- Video & Resize sync ----
    videoEl.addEventListener("loadedmetadata", function () {
      if (active && Number.isFinite(videoEl.duration) && videoEl.duration > 0) {
        duration = videoEl.duration;
        if (st.trimEnd <= 0 || st.trimEnd > duration) {
          st.trimEnd = duration;
        }
        syncUI();
      }
    });
    videoEl.addEventListener("timeupdate", function () {
      if (!active) return;
      if (loopInRange && !videoEl.paused && st.trimEnd > st.trimStart + 0.1) {
        if (videoEl.currentTime >= st.trimEnd - 0.03) {
          videoEl.currentTime = st.trimStart;
        }
      }
      syncTrimBar();
    });
    videoEl.addEventListener("play", function () {
      if (active) editPlayBtn.dataset.playing = "true";
    });
    videoEl.addEventListener("pause", function () {
      if (active) editPlayBtn.dataset.playing = "false";
    });
    window.addEventListener("resize", function () {
      if (active && st.cropOn) syncCropOverlayRect();
    });

    // ---- LosslessCut-inspired Keyboard Shortcuts ----
    document.addEventListener("keydown", function (ev) {
      if (!active) return;
      if (ev.target && ["INPUT", "TEXTAREA"].includes(ev.target.tagName)) return;
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        close();
      } else if (ev.key === " ") {
        ev.preventDefault();
        ev.stopPropagation();
        editPlayBtn.click();
      } else if (ev.key === "i" || ev.key === "I") {
        ev.preventDefault();
        ev.stopPropagation();
        setInBtn.click();
      } else if (ev.key === "o" || ev.key === "O") {
        ev.preventDefault();
        ev.stopPropagation();
        setOutBtn.click();
      } else if (ev.key === ",") {
        ev.preventDefault();
        ev.stopPropagation();
        videoEl.pause();
        videoEl.currentTime = Math.max(0, (videoEl.currentTime || 0) - FRAME_STEP);
        syncTrimBar();
      } else if (ev.key === ".") {
        ev.preventDefault();
        ev.stopPropagation();
        videoEl.pause();
        const dur = duration || Number(videoEl.duration || 0);
        videoEl.currentTime = Math.min(dur, (videoEl.currentTime || 0) + FRAME_STEP);
        syncTrimBar();
      }
    }, true);

    return {
      open: open,
      close: close,
      isActive: function () {
        return active;
      },
    };
  }

  window.VP_EDITOR = { createEditor: createEditor };
})();
