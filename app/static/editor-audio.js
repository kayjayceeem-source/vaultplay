/* KeepPlay v1.0.1 — Lazy Audio Editor Module (Trim + Direct MP3/M4A Extract Save & Download) */
(function () {
  "use strict";

  var bound = false;

  function bind(ctx) {
    if (bound) return;
    bound = true;

    var el = ctx.el;
    var selectedFmt = "mp3";

    if (el.edAudioDirectBar) {
      el.edAudioDirectBar.querySelectorAll("[data-a-audio-fmt]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          selectedFmt = btn.getAttribute("data-a-audio-fmt") === "m4a" ? "m4a" : "mp3";
          el.edAudioDirectBar.querySelectorAll("[data-a-audio-fmt]").forEach(function (b) {
            b.classList.toggle("active", b.getAttribute("data-a-audio-fmt") === selectedFmt);
          });
        });
      });
    }

    function runDirectExtract(mode, btn) {
      var media = ctx.getCurrentMedia();
      if (!media) return;
      var st = ctx.getEditState();
      var dur = el.videoEl.duration || media.duration_sec || 0;
      var payload = { format: selectedFmt, mode: mode };
      if (dur > 0 && (st.trimStart > 0.05 || (st.trimEnd > 0 && st.trimEnd < dur - 0.15))) {
        payload.start_sec = Number(st.trimStart.toFixed(3));
        payload.end_sec = Number((st.trimEnd || dur).toFixed(3));
      }
      var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
      if (btn) btn.disabled = true;
      var req = mode === "save"
        ? window.VP_API.extractAudioSave(media.id, payload)
        : window.VP_API.extractAudioDownload(media.id, payload, { sessionGen: startGen });
      req.then(function (res) {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        if (mode === "save") {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast("추출한 오디오가 보관함에 저장되었습니다 (" + selectedFmt.toUpperCase() + ")");
          }
          if (ctx.hooks && typeof ctx.hooks.onMediaMutated === "function") ctx.hooks.onMediaMutated();
        } else if (res) {
          if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
            ctx.hooks.onToast("오디오 다운로드 시작: " + res);
          }
        }
      }).catch(function (err) {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        if (ctx.hooks && typeof ctx.hooks.onToast === "function") {
          ctx.hooks.onToast(err.message || "오디오 추출 실패", true);
        }
      }).finally(function () {
        if (btn) btn.disabled = false;
      });
    }

    if (el.edAudioSaveBtn) {
      el.edAudioSaveBtn.addEventListener("click", function () {
        runDirectExtract("save", el.edAudioSaveBtn);
      });
    }
    if (el.edAudioDownloadBtn) {
      el.edAudioDownloadBtn.addEventListener("click", function () {
        runDirectExtract("download", el.edAudioDownloadBtn);
      });
    }

    ctx.registerAudioEditor({
      syncUi: function () {
        if (el.edAudioExtractPanel) el.edAudioExtractPanel.hidden = true;
      },
    });
  }

  window.VP_EDITORS = window.VP_EDITORS || {};
  window.VP_EDITORS.audio = { bind: bind };
})();
