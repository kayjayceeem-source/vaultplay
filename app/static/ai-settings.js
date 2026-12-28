/* KeepPlay v1.3.0 M2B — Immich-Style AI, Face Recognition & Smart OCR Settings Panel. */
(function () {
  "use strict";

  function createAiSettingsPanel(opts) {
    var api = window.VP_API;
    var toast = opts.toast || function () {};

    var faceMinScore = document.getElementById("aiFaceMinScore");
    var faceMinScoreVal = document.getElementById("aiFaceMinScoreVal");
    var faceMaxDist = document.getElementById("aiFaceMaxDist");
    var faceMaxDistVal = document.getElementById("aiFaceMaxDistVal");
    var faceMinFaces = document.getElementById("aiFaceMinFaces");
    var faceMinAreaPct = document.getElementById("aiFaceMinAreaPct");
    var areaPresetBtns = Array.prototype.slice.call(document.querySelectorAll(".kp-ai-area-preset"));
    var ocrModeSelect = document.getElementById("aiOcrMode");
    var ocrDetScore = document.getElementById("aiOcrDetScore");
    var ocrDetScoreVal = document.getElementById("aiOcrDetScoreVal");
    var ocrRecScore = document.getElementById("aiOcrRecScore");
    var ocrRecScoreVal = document.getElementById("aiOcrRecScoreVal");
    var ocrMaxRes = document.getElementById("aiOcrMaxRes");
    var dupMaxDist = document.getElementById("aiDupMaxDist");
    var idleUnloadSec = document.getElementById("aiIdleUnloadSec");

    var saveBtn = document.getElementById("aiSettingsSaveBtn");
    var scanBtn = document.getElementById("aiScanMissingBtn");
    var reclusterBtn = document.getElementById("aiReclusterBtn");
    var resetFacesBtn = document.getElementById("aiResetFacesBtn");
    var statusGrid = document.getElementById("aiStatusGrid");

    function syncAreaPresets() {
      if (!faceMinAreaPct) return;
      var cur = Number(faceMinAreaPct.value);
      areaPresetBtns.forEach(function (btn) {
        var pv = Number(btn.getAttribute("data-area-pct"));
        var active = Number.isFinite(cur) && Math.abs(cur - pv) < 0.01;
        btn.classList.toggle("is-active", active);
        btn.classList.toggle("uk-btn-primary", active);
        btn.classList.toggle("uk-btn-ghost", !active);
      });
    }
    areaPresetBtns.forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (!faceMinAreaPct) return;
        faceMinAreaPct.value = String(btn.getAttribute("data-area-pct") || "0.5");
        syncAreaPresets();
      });
    });
    if (faceMinAreaPct) faceMinAreaPct.addEventListener("input", syncAreaPresets);

    function syncRangeLabels() {
      if (faceMinScore && faceMinScoreVal) faceMinScoreVal.textContent = Number(faceMinScore.value).toFixed(2);
      if (faceMaxDist && faceMaxDistVal) faceMaxDistVal.textContent = Number(faceMaxDist.value).toFixed(2);
      if (ocrDetScore && ocrDetScoreVal) ocrDetScoreVal.textContent = Number(ocrDetScore.value).toFixed(2);
      if (ocrRecScore && ocrRecScoreVal) ocrRecScoreVal.textContent = Number(ocrRecScore.value).toFixed(2);
    }

    [faceMinScore, faceMaxDist, ocrDetScore, ocrRecScore].forEach(function (el) {
      if (el) el.addEventListener("input", syncRangeLabels);
    });

    function renderSettings(cfg) {
      if (!cfg) return;
      if (faceMinScore) faceMinScore.value = String(cfg.face_min_score != null ? cfg.face_min_score : 0.7);
      if (faceMaxDist) faceMaxDist.value = String(cfg.face_max_distance != null ? cfg.face_max_distance : 0.5);
      if (faceMinFaces) faceMinFaces.value = String(cfg.face_min_faces != null ? cfg.face_min_faces : 3);
      if (faceMinAreaPct) {
        var ratio = cfg.face_min_area_ratio != null ? Number(cfg.face_min_area_ratio) : 0.005;
        faceMinAreaPct.value = String(Number((ratio * 100).toFixed(2)));
        syncAreaPresets();
      }
      if (ocrModeSelect) ocrModeSelect.value = String(cfg.ocr_mode || "smart");
      if (ocrDetScore) ocrDetScore.value = String(cfg.ocr_min_detection_score != null ? cfg.ocr_min_detection_score : 0.5);
      if (ocrRecScore) ocrRecScore.value = String(cfg.ocr_min_recognition_score != null ? cfg.ocr_min_recognition_score : 0.8);
      if (ocrMaxRes) ocrMaxRes.value = String(cfg.ocr_max_resolution != null ? cfg.ocr_max_resolution : 736);
      if (dupMaxDist) dupMaxDist.value = String(cfg.duplicate_max_distance != null ? cfg.duplicate_max_distance : 0.01);
      if (idleUnloadSec) idleUnloadSec.value = String(cfg.idle_unload_seconds != null ? cfg.idle_unload_seconds : 300);
      syncRangeLabels();
    }

    function addStatusCard(label, value) {
      if (!statusGrid) return;
      var card = document.createElement("div");
      card.className = "kp-ai-stat-card";
      var lbl = document.createElement("span");
      lbl.className = "kp-ai-stat-label";
      lbl.textContent = label;
      var val = document.createElement("strong");
      val.className = "kp-ai-stat-val";
      val.textContent = String(value);
      card.appendChild(lbl);
      card.appendChild(val);
      statusGrid.appendChild(card);
    }

    function renderStatus(st) {
      if (!statusGrid || !st) return;
      statusGrid.textContent = "";
      addStatusCard("전체 미디어", (st.total_media || 0) + "개");
      addStatusCard("스마트 OCR 완료", (st.ocr_indexed || 0) + "개");
      addStatusCard("검출된 얼굴", (st.faces_detected || 0) + "개");
      addStatusCard("인물 그룹", (st.people_count || 0) + "명");
      addStatusCard("벡터 인덱스", st.vector_backend || "numpy-f16-atomic");
      renderEngineNotice(statusGrid.parentNode, st);
      addStatusCard("유휴 자동 해제", (st.idle_unload_seconds || 300) + "초 (" + (st.gpu_available ? "GPU 가능" : "CPU 모드") + ")");
    }

    // v1.3.1: visible Korean notice when optional face/OCR packages or models are missing.
    function renderEngineNotice(host, st) {
      if (!host) return;
      var old = host.querySelector(".kp-ai-engine-notice");
      if (old) old.remove();
      var msgs = (st && st.engine_messages) || [];
      if (!msgs.length) return;
      var box = document.createElement("div");
      box.className = "kp-ai-engine-notice";
      box.setAttribute("role", "status");
      msgs.forEach(function (m) {
        var line = document.createElement("div");
        line.textContent = m;
        box.appendChild(line);
      });
      host.insertBefore(box, statusGrid);
    }

    function engineWarning(res) {
      var msgs = (res && res.engine_messages) || [];
      return msgs.length ? msgs.join(" · ") : "";
    }

    function refresh() {
      return Promise.all([api.getAiSettings(), api.getAiStatus()])
        .then(function (pair) {
          renderSettings(pair[0]);
          renderStatus(pair[1]);
        })
        .catch(function (err) {
          toast((err && err.message) || "AI 설정을 불러오지 못했습니다.", true);
        });
    }

    if (saveBtn) {
      saveBtn.addEventListener("click", function () {
        saveBtn.disabled = true;
        var payload = {
          face_min_score: Number(faceMinScore ? faceMinScore.value : 0.7),
          face_max_distance: Number(faceMaxDist ? faceMaxDist.value : 0.5),
          face_min_faces: parseInt(faceMinFaces ? faceMinFaces.value : "3", 10),
          face_min_area_ratio: faceMinAreaPct ? Math.max(0.0005, Math.min(0.25, Number(faceMinAreaPct.value) / 100)) : 0.005,
          ocr_mode: ocrModeSelect ? ocrModeSelect.value : "smart",
          ocr_min_detection_score: Number(ocrDetScore ? ocrDetScore.value : 0.5),
          ocr_min_recognition_score: Number(ocrRecScore ? ocrRecScore.value : 0.8),
          ocr_max_resolution: parseInt(ocrMaxRes ? ocrMaxRes.value : "736", 10),
          duplicate_max_distance: Number(dupMaxDist ? dupMaxDist.value : 0.01),
          idle_unload_seconds: parseInt(idleUnloadSec ? idleUnloadSec.value : "300", 10),
        };
        api.putAiSettings(payload)
          .then(function (saved) {
            renderSettings(saved);
            toast("AI · 얼굴 인식 설정을 저장했습니다.", false);
            return api.getAiStatus().then(renderStatus);
          })
          .catch(function (err) {
            toast((err && err.message) || "설정 저장 실패", true);
          })
          .finally(function () { saveBtn.disabled = false; });
      });
    }

    if (scanBtn) {
      scanBtn.addEventListener("click", function () {
        scanBtn.disabled = true;
        api.scanMissingAi()
          .then(function (res) {
            var warn = engineWarning(res);
            if (warn) toast(warn, true);
            else toast("누락 스캔 완료 (OCR " + (res.ocr_processed || 0) + "건 · 얼굴 " + (res.faces_detected || 0) + "개)", false);
            return api.getAiStatus().then(renderStatus);
          })
          .catch(function (err) { toast((err && err.message) || "스캔 실패", true); })
          .finally(function () { scanBtn.disabled = false; });
      });
    }

    if (reclusterBtn) {
      reclusterBtn.addEventListener("click", function () {
        reclusterBtn.disabled = true;
        api.reclusterFaces(true)
          .then(function (res) {
            toast("얼굴 재클러스터링 완료 (새 인물 " + (res.created_people || 0) + "명 · 연결 " + (res.assigned_faces || 0) + "개)", false);
            return api.getAiStatus().then(renderStatus);
          })
          .catch(function (err) { toast((err && err.message) || "재클러스터링 실패", true); })
          .finally(function () { reclusterBtn.disabled = false; });
      });
    }

    if (resetFacesBtn) {
      resetFacesBtn.addEventListener("click", function () {
        var ui = window.UI_KIT;
        var doReset = function () {
          resetFacesBtn.disabled = true;
          api.resetAiFaces().then(function (res) {
            toast("내 계정의 인물 데이터를 초기화했고, 새 기준으로 재스캔을 시작했습니다 (" + (res.reset_media || 0) + "개 항목)", false);
            refresh();
          }).catch(function (err) {
            toast((err && err.message) || "인물 초기화 실패", true);
          }).finally(function () {
            resetFacesBtn.disabled = false;
          });
        };
        if (ui && typeof ui.openConfirmDialog === "function") {
          ui.openConfirmDialog({
            title: "인물 데이터 초기화 후 재스캔",
            message: "현재 로그인한 내 계정의 기존 얼굴 라벨·인물 그룹·암호화 얼굴 크롭만 모두 정리하고 새 품질 기준으로 처음부터 자동 재스캔합니다. 다른 사용자 계정에는 영향이 없습니다.",
            confirmText: "초기화 후 재스캔",
            danger: true,
            anchor: resetFacesBtn,
            onConfirm: doReset,
          });
        } else {
          doReset();
        }
      });
    }

    return {
      refresh: refresh,
      clearSession: function () {
        if (statusGrid) statusGrid.textContent = "";
      },
    };
  }

  window.VP_AI_SETTINGS = { createAiSettingsPanel: createAiSettingsPanel };
})();
