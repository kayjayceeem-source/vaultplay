/* KeepPlay v1.6.1 D1 & D2 — Same-Resolution Compression & Bloated Edits Banner UI */
(function () {
  "use strict";

  var currentIds = [];

  function csrfHeaders() {
    var api = window.VP_API || window.VaultPlayAPI;
    var tok = (api && api.getCsrfToken) ? api.getCsrfToken() : "";
    var h = { "Content-Type": "application/json" };
    if (tok) h["X-CSRF-Token"] = tok;
    return h;
  }

  function fmtBytes(b) {
    var n = Math.max(0, Number(b) || 0);
    if (n >= 1024 * 1024 * 1024) return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
    if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
    return n + " B";
  }

  // v1.6.3: single-item uses a short sample encode (accurate single value);
  // batch uses the fast formula range ("low–high") so the user does not wait.
  function fmtEstimateRange(data) {
    if (data.estimate_method === "sample") {
      return fmtBytes(data.total_estimated_bytes);
    }
    var low = data.total_estimated_bytes_low;
    var high = data.total_estimated_bytes_high;
    if (typeof low !== "number" || typeof high !== "number" || high <= low) {
      return fmtBytes(data.total_estimated_bytes);
    }
    return fmtBytes(low) + "–" + fmtBytes(high);
  }

  function showToast(msg, kind) {
    if (window.VaultPlayUI && typeof window.VaultPlayUI.toast === "function") {
      window.VaultPlayUI.toast(msg, kind || "info");
    }
  }

  async function refreshEstimate() {
    var summaryEl = document.getElementById("compressEstimateSummary");
    var runBtn = document.getElementById("compressRunBtn");
    var codecEl = document.getElementById("compressCodecSelect");
    if (!summaryEl || !currentIds.length) return;
    var codec = codecEl ? codecEl.value : "h264";
    summaryEl.textContent = "예상 크기 계산 중...";
    if (runBtn) runBtn.disabled = true;
    try {
      var res = await fetch("/api/media/compress/estimate", {
        method: "POST",
        credentials: "same-origin",
        headers: csrfHeaders(),
        body: JSON.stringify({ media_ids: currentIds, codec: codec }),
      });
      var data = await res.json();
      var items = data.items || [];
      var allSkip = items.length > 0 && items.every(function (i) { return i.skip; });
      if (allSkip) {
        summaryEl.textContent = "이미 충분히 압축됨 (예상 절감률 " + (data.total_savings_pct || 0) + "% < 15%, 건너뜀)";
        if (runBtn) runBtn.disabled = true;
      } else {
        summaryEl.textContent =
          "대상 " + items.length + "개 · 현재 " + fmtBytes(data.total_current_bytes) +
          " → 예상 약 " + fmtEstimateRange(data) +
          " (약 " + (data.total_savings_pct || 0) + "% / " + fmtBytes(data.total_savings_bytes) + " 절약)";
        if (runBtn) runBtn.disabled = false;
      }
    } catch (_e) {
      summaryEl.textContent = "예상 크기를 계산하지 못했습니다.";
    }
  }

  function openModal(mediaIds) {
    currentIds = (mediaIds || []).filter(Boolean);
    if (!currentIds.length) return;
    var modal = document.getElementById("compressModal");
    if (!modal) return;
    var modeCopy = document.getElementById("compressModeCopy");
    if (modeCopy) modeCopy.checked = true;
    modal.hidden = false;
    refreshEstimate();
  }

  function closeModal() {
    var modal = document.getElementById("compressModal");
    if (modal) modal.hidden = true;
  }

  function confirmDestructive(message) {
    return new Promise(function (resolve) {
      if (window.UIKit && typeof window.UIKit.confirmDialog === "function") {
        window.UIKit.confirmDialog({
          title: "덮어쓰기 확인",
          message: message,
          confirmLabel: "덮어쓰기",
          danger: true,
          onConfirm: function () { resolve(true); },
          onCancel: function () { resolve(false); },
        });
      } else {
        resolve(window.confirm(message));
      }
    });
  }

  async function runCompress() {
    var runBtn = document.getElementById("compressRunBtn");
    var codecEl = document.getElementById("compressCodecSelect");
    var overwriteEl = document.getElementById("compressModeOverwrite");
    var summaryEl = document.getElementById("compressEstimateSummary");
    if (!currentIds.length) return;
    var codec = codecEl ? codecEl.value : "h264";
    var saveMode = (overwriteEl && overwriteEl.checked) ? "overwrite" : "copy";
    var headers = csrfHeaders();
    if (saveMode === "overwrite") {
      // L1: the server requires X-Confirm-Destructive for overwrite.
      // The confirm dialog sits below the compress backdrop, so hide the modal while asking.
      var modalEl = document.getElementById("compressModal");
      if (modalEl) modalEl.hidden = true;
      var okOverwrite = await confirmDestructive("선택한 영상의 저장된 파일을 압축본으로 바꿉니다. 계속할까요?");
      if (!okOverwrite) {
        if (modalEl) modalEl.hidden = false;
        return;
      }
      headers["X-Confirm-Destructive"] = "1";
    }
    if (runBtn) runBtn.disabled = true;
    if (summaryEl) summaryEl.textContent = "압축 중... 잠시만 기다려 주세요.";
    try {
      var res = await fetch("/api/media/compress/batch", {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
        body: JSON.stringify({ media_ids: currentIds, codec: codec, save_mode: saveMode }),
      });
      var data = await res.json();
      if (data.compressed > 0) {
        showToast("압축 완료: " + data.compressed + "개 (" + fmtBytes(data.total_savings_bytes) + " 절약)", "ok");
      } else if (data.skipped > 0) {
        showToast("이미 충분히 압축됨 (" + data.skipped + "개 건너뜀)", "info");
      } else {
        showToast("압축에 실패했습니다.", "err");
      }
      closeModal();
      document.dispatchEvent(new CustomEvent("vp:media-mutated"));
      refreshBloatedBanner();
    } catch (_e) {
      showToast("압축 요청에 실패했습니다.", "err");
    } finally {
      if (runBtn) runBtn.disabled = false;
    }
  }

  async function refreshBloatedBanner() {
    var banner = document.getElementById("bloatedEditsBanner");
    var textEl = document.getElementById("bloatedEditsText");
    if (!banner || !textEl) return;
    // Logged-out page loads must not call this endpoint: a 401 is logged by the browser.
    var shell = document.getElementById("appShell");
    if (!shell || shell.hidden) return;
    try {
      var res = await fetch("/api/media/bloated-edits", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      if (data && data.count > 0) {
        textEl.textContent = data.summary || ("편집본 " + data.count + "개 절약 가능");
        banner.hidden = false;
      } else {
        banner.hidden = true;
      }
    } catch (_e) {}
  }

  async function compressBloatedEdits() {
    var btn = document.getElementById("bloatedEditsCompressBtn");
    var okBloated = await confirmDestructive("부푼 편집본을 압축본으로 바꿉니다. 계속할까요?");
    if (!okBloated) return;
    var headers = csrfHeaders();
    headers["X-Confirm-Destructive"] = "1";
    if (btn) btn.disabled = true;
    try {
      var res = await fetch("/api/media/bloated-edits/compress", {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
      });
      var data = await res.json();
      showToast("부푼 편집본 " + (data.replaced || 0) + "개 압축 완료 (" + fmtBytes(data.total_savings_bytes) + " 절약)", "ok");
      document.dispatchEvent(new CustomEvent("vp:media-mutated"));
      refreshBloatedBanner();
    } catch (_e) {
      showToast("부푼 편집본 압축에 실패했습니다.", "err");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  function init() {
    var codecEl = document.getElementById("compressCodecSelect");
    var runBtn = document.getElementById("compressRunBtn");
    var cancelBtn = document.getElementById("compressCancelBtn");
    var bloatedBtn = document.getElementById("bloatedEditsCompressBtn");
    if (codecEl) codecEl.addEventListener("change", refreshEstimate);
    if (runBtn) runBtn.addEventListener("click", runCompress);
    if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
    if (bloatedBtn) bloatedBtn.addEventListener("click", compressBloatedEdits);
    // The signed-in app loads this banner in enterApp(); no delayed duplicate request.
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.VaultPlayCompressUI = {
    openModal: openModal,
    closeModal: closeModal,
    refreshBloatedBanner: refreshBloatedBanner,
  };
})();
