/* KeepPlay v1.6.1 D1 & D2 — Same-Resolution Compression & Bloated Edits Banner UI */
(function () {
  "use strict";

  var currentIds = [];
  var bannerCount = 0;
  var bannerRefreshSeq = 0;
  var MAX_BANNER_ITEMS = 20;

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
    document.dispatchEvent(new CustomEvent("vp:toast", {
      detail: { message: msg, error: kind === "err" },
    }));
  }

  function isCount(value) {
    return Number.isInteger(value) && value >= 0;
  }

  // Only a successful HTTP response with valid result counts is treated as a result.
  async function readCompressResult(res, successKey) {
    if (!res.ok) throw new Error("compress request failed");
    var data = await res.json();
    if (!data || data.ok === false || !isCount(data[successKey]) ||
        !isCount(data.failed) || !isCount(data.skipped)) {
      throw new Error("invalid compress response");
    }
    var resultFailures = Array.isArray(data.results)
      ? data.results.filter(function (r) { return !r || !r.ok; }).length
      : 0;
    data.failed = Math.max(data.failed, resultFailures);
    return data;
  }

  function failureMessage(subject, failed) {
    return subject + " " + failed + "개를 압축하지 못했습니다. 다시 시도해 주세요.";
  }

  function showCompressResult(data, successKey, subject, prefixSuccess) {
    var done = data[successKey];
    var skipped = data.skipped;
    var failed = data.failed;
    if (failed > 0) {
      var text = failureMessage(subject, failed);
      var others = [];
      if (done > 0) others.push("압축 성공 " + done + "개");
      if (skipped > 0) others.push("건너뜀 " + skipped + "개");
      if (others.length) text += " (" + others.join(", ") + ")";
      showToast(text, "err");
    } else if (done > 0) {
      var skipText = skipped > 0 ? ", " + skipped + "개 건너뜀" : "";
      showToast(prefixSuccess(done) + " (" + fmtBytes(data.total_savings_bytes) + " 절약" + skipText + ")", "ok");
    } else if (skipped > 0) {
      showToast("이미 충분히 압축됨 (" + skipped + "개 건너뜀)", "info");
    } else {
      showToast("압축할 영상이 없습니다.", "info");
    }
  }

  function refreshAfterCompress() {
    document.dispatchEvent(new CustomEvent("vp:media-mutated"));
    refreshBloatedBanner();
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
      if (!res.ok) throw new Error("estimate request failed");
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
    var requestIds = currentIds.slice();
    try {
      var res = await fetch("/api/media/compress/batch", {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
        body: JSON.stringify({ media_ids: requestIds, codec: codec, save_mode: saveMode }),
      });
      var data = await readCompressResult(res, "compressed");
      showCompressResult(data, "compressed", "영상", function (n) {
        return "압축 완료: " + n + "개";
      });
    } catch (_e) {
      showToast(failureMessage("영상", requestIds.length), "err");
    } finally {
      closeModal();
      refreshAfterCompress();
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
    var seq = ++bannerRefreshSeq;
    try {
      var res = await fetch("/api/media/bloated-edits", { credentials: "same-origin" });
      if (!res.ok) return;
      var data = await res.json();
      if (seq !== bannerRefreshSeq) return;
      bannerCount = data && data.count > 0 ? data.count : 0;
      if (bannerCount > 0) {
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
    var attempted = Math.min(bannerCount, MAX_BANNER_ITEMS);
    if (btn) btn.disabled = true;
    try {
      var res = await fetch("/api/media/bloated-edits/compress", {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
      });
      var data = await readCompressResult(res, "replaced");
      showCompressResult(data, "replaced", "부푼 편집본", function (n) {
        return "부푼 편집본 " + n + "개 압축 완료";
      });
    } catch (_e) {
      showToast(failureMessage("부푼 편집본", attempted), "err");
    } finally {
      // The server list decides which items remain, including failed ones.
      refreshAfterCompress();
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
