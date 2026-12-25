/* VaultPlay camera shutter sound (Web Audio API), viewport flash & capture toast. */
(function () {
  "use strict";

  var audioCtx = null;

  function ensureAudioCtx() {
    var Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    if (!audioCtx) {
      try {
        audioCtx = new Ctx();
      } catch (_e) {
        return null;
      }
    }
    if (audioCtx.state === "suspended") {
      try {
        audioCtx.resume();
      } catch (_e) {}
    }
    return audioCtx;
  }

  function playShutterSound() {
    var ctx = ensureAudioCtx();
    if (!ctx) return;
    try {
      var now = ctx.currentTime;
      // Crisp 2-click mechanical shutter ("찰-칵") via short band-passed white noise bursts
      [0, 0.045].forEach(function (offset, idx) {
        var dur = idx === 0 ? 0.028 : 0.036;
        var sampleCount = Math.floor(ctx.sampleRate * dur);
        var buf = ctx.createBuffer(1, sampleCount, ctx.sampleRate);
        var data = buf.getChannelData(0);
        for (var i = 0; i < sampleCount; i++) {
          var env = Math.pow(1 - i / sampleCount, 2.2);
          data[i] = (Math.random() * 2 - 1) * env;
        }
        var src = ctx.createBufferSource();
        src.buffer = buf;

        var filter = ctx.createBiquadFilter();
        filter.type = "bandpass";
        filter.frequency.value = idx === 0 ? 2800 : 1900;
        filter.Q.value = 1.4;

        var gain = ctx.createGain();
        gain.gain.setValueAtTime(idx === 0 ? 0.24 : 0.18, now + offset);
        gain.gain.exponentialRampToValueAtTime(0.001, now + offset + dur);

        src.connect(filter);
        filter.connect(gain);
        gain.connect(ctx.destination);
        src.start(now + offset);
        src.stop(now + offset + dur + 0.005);
      });
    } catch (_e) {
      // Gracefully no-op if autoplay policy or audio device blocks playback
    }
  }

  function flashViewport(viewportEl) {
    if (!viewportEl) return;
    var flash = viewportEl.querySelector(".ql-shutter-flash");
    if (!flash) {
      flash = document.createElement("div");
      flash.className = "ql-shutter-flash";
      flash.setAttribute("aria-hidden", "true");
      viewportEl.appendChild(flash);
    }
    flash.classList.remove("active");
    // Force reflow so rapid captures re-trigger cleanly
    void flash.offsetWidth;
    flash.classList.add("active");
    clearTimeout(flash._t);
    flash._t = setTimeout(function () {
      flash.classList.remove("active");
    }, 220);
  }

  function triggerCaptureFeedback(viewportEl) {
    flashViewport(viewportEl);
    playShutterSound();
  }

  window.VP_SHUTTER = {
    play: playShutterSound,
    flash: flashViewport,
    trigger: triggerCaptureFeedback,
  };
})();
