/* KeepPlay v1.0.0 Phase 2 — Dual Downloader (Low-Floor Topbar Popover + High-Ceiling Downloads Tab).
 *
 * Features:
 * - Low-Floor topbar quick popover (4 presets: best, 1080p, 720p, mp3)
 * - High-Ceiling Downloads tab: 9 granular presets, multi-URL batch paste, live YouTube/playlist/channel
 *   auto-detection badge, MeTube-parity advanced options, smart YouTube pacing toggle, encrypted cookies.txt
 *   upload/delete, safe extra yt-dlp flags, bulk actions.
 * - Server-side pagination for history (10 / 25 / 50 / 100 per page, Prev / Page X of Y / Next),
 *   List / Thumbnail view toggle (sharing main library --card-min zoom + Shift+Wheel zoom),
 *   in-place progress updates for active jobs, and ZERO polling when active_count === 0.
 * - Feeds the single compact Download item inside the left-sidebar Taskbar.
 */
(function () {
  "use strict";

  var ACTIVE_STATUSES = { queued: true, downloading: true, ingesting: true };
  var PAGE_SIZES = [10, 25, 50, 100];

  function isActive(status) {
    return !!ACTIVE_STATUSES[status];
  }

  function detectUrlClient(rawText) {
    var lines = String(rawText || "")
      .split(/\r?\n/)
      .map(function (s) { return s.trim(); })
      .filter(Boolean);
    if (!lines.length) return { count: 0, kind: "none", label: "", suggestedBatch: false };
    if (lines.length > 1) {
      return {
        count: lines.length,
        kind: "multi",
        label: "여러 링크 " + lines.length + "개 감지 · 일괄 대기열 등록",
        suggestedBatch: false,
      };
    }
    var url = lines[0];
    try {
      var u = new URL(url);
      var host = (u.hostname || "").toLowerCase();
      var path = (u.pathname || "").toLowerCase();
      var isYt = host === "youtu.be" || host === "youtube.com" || host.endsWith(".youtube.com");
      if (isYt && (path.startsWith("/@") || path.startsWith("/channel/") || path.startsWith("/user/") || path.startsWith("/c/"))) {
        return { count: 1, kind: "channel", label: "YouTube 채널 감지 · 일괄 받기 자동 활성화", suggestedBatch: true, isYoutube: true };
      }
      if (u.searchParams.get("list") || path.indexOf("playlist") >= 0) {
        return { count: 1, kind: "playlist", label: (isYt ? "YouTube " : "") + "재생목록 감지 · 일괄 받기 추천", suggestedBatch: true, isYoutube: isYt };
      }
      if (isYt) {
        return { count: 1, kind: "single", label: "YouTube 단일 영상", suggestedBatch: false, isYoutube: true };
      }
    } catch (_e) {
      return { count: 1, kind: "invalid", label: "", suggestedBatch: false };
    }
    return { count: 1, kind: "single", label: "", suggestedBatch: false };
  }

  function statusLabel(job) {
    if (job.status === "queued") return "대기 중";
    if (job.status === "paused") return "일시정지";
    if (job.status === "sleeping") {
      var remSec = 0;
      if (job.wake_at) {
        var wk = Date.parse(job.wake_at);
        if (!isNaN(wk)) remSec = Math.max(0, Math.ceil((wk - Date.now()) / 1000));
      }
      if (!remSec && ytCooldownSec > 0) remSec = Math.ceil(ytCooldownSec);
      var reason = job.pause_reason ? (" · " + job.pause_reason) : " · YouTube 요청 제한";
      if (remSec >= 60) return "잠시 휴식 · 약 " + Math.ceil(remSec / 60) + "분 뒤 1개 먼저 시험" + reason;
      if (remSec > 0) return "잠시 휴식 · 약 " + remSec + "초 뒤 1개 먼저 시험" + reason;
      return "잠시 휴식 · 곧 1개 먼저 시험" + reason;
    }
    if (job.status === "downloading") return "받는 중";
    if (job.status === "ingesting") return "암호화 저장 중";
    if (job.status === "done") return "완료";
    if (job.status === "canceled") return "취소됨";
    return "실패";
  }

  function createDownloader(opts) {
    opts = opts || {};
    var showToast = opts.showToast || function () {};
    var onMediaAdded = opts.onMediaAdded || function () {};
    var onOpenLibrary = opts.onOpenLibrary || function () {};
    var onOpenQuickLook = opts.onOpenQuickLook || function () {};
    var onOpenDownloadsTab = opts.onOpenDownloadsTab || function () {};
    var onTaskbarSync = opts.onTaskbarSync || function () {};
    var onHistoryViewModeChange = opts.onHistoryViewModeChange || function () {};

    // Topbar Quick Popover (Low Floor)
    var openPopBtn = document.getElementById("quickDownloadBtn");
    var popEl = document.getElementById("quickDownloadPopover");
    var popCloseBtn = document.getElementById("quickDlCloseBtn");
    var popOpenTabBtn = document.getElementById("quickDlOpenTabBtn");
    var popUrl = document.getElementById("quickDlUrl");
    var popPasteBtn = document.getElementById("quickDlPasteBtn");
    var popCol = document.getElementById("quickDlCollection");
    var popStartBtn = document.getElementById("quickDlStartBtn");
    var popProbeBtn = document.getElementById("quickDlProbeBtn");
    var popProbePanel = document.getElementById("quickDlProbePanel");
    var popProbeTitle = document.getElementById("quickDlProbeTitle");
    var popProbeList = document.getElementById("quickDlProbeList");
    var popProbeSelectAll = document.getElementById("quickDlProbeSelectAll");
    var popProbeSelectNone = document.getElementById("quickDlProbeSelectNone");
    var popPresetsBar = document.getElementById("quickDlPresetsBar");
    var popSavePresetToggle = document.getElementById("quickDlSavePresetToggle");
    var popSavePresetRow = document.getElementById("quickDlSavePresetRow");
    var popPresetNameInput = document.getElementById("quickDlPresetNameInput");
    var popPresetSaveBtn = document.getElementById("quickDlPresetSaveBtn");
    var probeItems = [];
    var savedPresets = [];
    var popRecentWrap = document.getElementById("quickDlRecentWrap");
    var popRecentList = document.getElementById("quickDlRecentList");
    var navBadge = document.getElementById("downloadsNavBadge");

    // Dedicated High-Ceiling Downloads Tab
    var tabUrl = document.getElementById("dlTabUrl");
    var tabDetectBadge = document.getElementById("dlUrlDetectBadge");
    var tabPasteBtn = document.getElementById("dlTabPasteBtn");
    var tabStartBtn = document.getElementById("dlTabStartBtn");
    var tabCol = document.getElementById("dlTabCollection");
    var tabMoreToggle = document.getElementById("dlTabMoreToggle");
    var tabMorePanel = document.getElementById("dlTabMorePanel");
    var tabAudioBitrate = document.getElementById("dlTabAudioBitrate");
    var tabContainer = document.getElementById("dlTabContainer");
    var tabVideoCodec = document.getElementById("dlTabVideoCodec");
    var tabPrefix = document.getElementById("dlTabPrefix");
    var tabPlaylist = document.getElementById("dlTabPlaylist");
    var tabMaxItems = document.getElementById("dlTabMaxItems");
    var tabPlaylistItems = document.getElementById("dlTabPlaylistItems");
    var tabEmbedSubs = document.getElementById("dlTabEmbedSubs");
    var tabSubLangs = document.getElementById("dlTabSubLangs");
    var tabEmbedMeta = document.getElementById("dlTabEmbedMeta");
    var tabSponsorblock = document.getElementById("dlTabSponsorblock");
    var tabSmartPacing = document.getElementById("dlTabSmartPacing");
    var tabUseCookies = document.getElementById("dlTabUseCookies");
    var tabCookiesInput = document.getElementById("dlTabCookiesInput");
    var tabCookiesUploadBtn = document.getElementById("dlTabCookiesUploadBtn");
    var tabCookiesDeleteBtn = document.getElementById("dlTabCookiesDeleteBtn");
    var tabCookiesStatus = document.getElementById("dlTabCookiesStatus");
    var tabExtraFlags = document.getElementById("dlTabExtraFlags");

    // Lists & Controls
    var batchSection = document.getElementById("dlBatchSection");
    var batchCountEl = document.getElementById("dlBatchCount");
    var batchListEl = document.getElementById("dlBatchList");
    var activeSection = document.getElementById("dlActiveSection");
    var activeCountEl = document.getElementById("dlActiveCount");
    var activeListEl = document.getElementById("dlActiveList");
    var queueSection = document.getElementById("dlQueueSection");
    var queueCountEl = document.getElementById("dlQueueCount");
    var queueListEl = document.getElementById("dlQueueList");
    var cancelActiveBtn = document.getElementById("dlCancelActiveBtn");
    var pauseAllBtn = document.getElementById("dlPauseAllBtn");

    var doneSection = document.getElementById("dlDoneSection");
    var doneCountEl = document.getElementById("dlDoneCount");
    var doneListEl = document.getElementById("dlDoneList");
    var retryFailedBtn = document.getElementById("dlRetryFailedBtn");
    var clearFailedBtn = document.getElementById("dlClearFailedBtn");
    var clearDoneBtn = document.getElementById("dlClearDoneBtn");
    var viewListBtn = document.getElementById("dlViewListBtn");
    var viewThumbBtn = document.getElementById("dlViewThumbBtn");
    var pageSizeSelect = document.getElementById("dlPageSizeSelect");
    var pagePrevBtn = document.getElementById("dlPagePrevBtn");
    var pageNextBtn = document.getElementById("dlPageNextBtn");
    var pageInfoEl = document.getElementById("dlPageInfo");
    var emptyEl = document.getElementById("dlTabEmpty");
    var footerQuotaEl = document.getElementById("dlTabFooterQuota");

    var userKey = "anon";
    var popOpen = false;
    var popPreset = "1080p";
    var tabPreset = "1080p";
    var pollTimer = 0;
    var ytCooldownSec = 0;

    var activeJobs = [];
    var historyJobs = [];
    var batchGroups = [];
    var expandedBatches = {}; // batch_id -> { open, status, page, data }
    var counts = { active: 0, paused: 0, completed: 0, failed: 0, totalHistory: 0 };
    var allPaused = false;
    var pauseBusy = false;
    var pageSize = 25;
    var currentPage = 1;
    var historyViewMode = "list"; // "list" | "thumb"
    var knownDoneIds = {};
    var lastHistorySig = "";

    function lsKey(suffix) {
      return "kp_dl_" + userKey + "_" + suffix;
    }

    function loadUserPrefs() {
      try {
        var savedSize = Number(window.localStorage.getItem(lsKey("pageSize")));
        pageSize = PAGE_SIZES.indexOf(savedSize) >= 0 ? savedSize : 25;
        var savedMode = window.localStorage.getItem(lsKey("viewMode"));
        historyViewMode = (savedMode === "thumb" || savedMode === "list") ? savedMode : "list";
      } catch (_e) {
        pageSize = 25;
        historyViewMode = "list";
      }
      if (pageSizeSelect) pageSizeSelect.value = String(pageSize);
      syncViewToggleUi();
    }

    function syncViewToggleUi() {
      if (viewListBtn) {
        viewListBtn.classList.toggle("active", historyViewMode === "list");
        viewListBtn.setAttribute("aria-pressed", historyViewMode === "list" ? "true" : "false");
      }
      if (viewThumbBtn) {
        viewThumbBtn.classList.toggle("active", historyViewMode === "thumb");
        viewThumbBtn.setAttribute("aria-pressed", historyViewMode === "thumb" ? "true" : "false");
      }
      if (doneListEl) {
        doneListEl.classList.toggle("is-thumb-grid", historyViewMode === "thumb");
        doneListEl.classList.toggle("media-grid", historyViewMode === "thumb");
      }
      onHistoryViewModeChange(historyViewMode);
    }

    function setActivePreset(container, preset) {
      if (!container) return;
      container.querySelectorAll("[data-dl-preset]").forEach(function (btn) {
        var on = btn.getAttribute("data-dl-preset") === preset;
        btn.classList.toggle("active", on);
        btn.setAttribute("aria-checked", on ? "true" : "false");
      });
    }

    if (popEl) {
      popEl.querySelectorAll("[data-dl-preset]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          popPreset = btn.getAttribute("data-dl-preset") || "1080p";
          setActivePreset(popEl, popPreset);
        });
      });
    }
    var tabViewEl = document.getElementById("downloadsView");
    if (tabViewEl) {
      tabViewEl.querySelectorAll("[data-dl-preset]").forEach(function (btn) {
        btn.addEventListener("click", function () {
          tabPreset = btn.getAttribute("data-dl-preset") || "1080p";
          setActivePreset(tabViewEl, tabPreset);
        });
      });
    }

    function updateUrlDetectBadge() {
      if (!tabUrl || !tabDetectBadge) return;
      var info = detectUrlClient(tabUrl.value);
      if (info.label) {
        tabDetectBadge.textContent = info.label;
        tabDetectBadge.hidden = false;
        tabDetectBadge.className = "dl-detect-badge is-" + info.kind;
      } else {
        tabDetectBadge.hidden = true;
      }
      if (info.suggestedBatch && tabPlaylist && !tabPlaylist.checked && info.kind === "channel") {
        tabPlaylist.checked = true;
      }
    }

    if (tabUrl) {
      tabUrl.addEventListener("input", updateUrlDetectBadge);
      tabUrl.addEventListener("keydown", function (ev) {
        if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
          ev.preventDefault();
          submitFromTab();
        }
      });
    }


    function fmtProbeDur(sec) {
      var s = Math.max(0, Math.floor(Number(sec) || 0));
      if (!s) return "";
      var m = Math.floor(s / 60);
      var r = s % 60;
      return m + ":" + String(r).padStart(2, "0");
    }

    function clearProbePanel() {
      probeItems = [];
      if (popProbePanel) popProbePanel.hidden = true;
      if (popProbeList) popProbeList.textContent = "";
      if (popProbeTitle) popProbeTitle.textContent = "";
    }

    function syncProbeStartLabel() {
      if (!popStartBtn) return;
      if (popProbePanel && !popProbePanel.hidden && probeItems.length) {
        var checked = popProbeList ? popProbeList.querySelectorAll('input[type="checkbox"]:checked').length : 0;
        popStartBtn.textContent = checked > 0 ? ("선택한 " + checked + "개 받기") : "항목을 선택하세요";
        popStartBtn.disabled = checked === 0;
      } else {
        popStartBtn.textContent = "다운로드 시작";
        popStartBtn.disabled = false;
      }
    }

    function renderProbeResult(data) {
      if (!popProbePanel || !popProbeList || !popProbeTitle) return;
      probeItems = (data && Array.isArray(data.items)) ? data.items : [];
      if (!probeItems.length) {
        clearProbePanel();
        showToast("선택할 항목을 찾지 못했습니다.", true);
        return;
      }
      popProbeTitle.textContent = (data.title || "미리보기") + " (" + probeItems.length + "개" + (data.truncated ? "+" : "") + ")";
      popProbeList.textContent = "";
      probeItems.forEach(function (it, idx) {
        var row = document.createElement("label");
        row.className = "quick-dl-probe-item";
        var cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = true;
        cb.setAttribute("data-probe-idx", String(idx));
        cb.addEventListener("change", syncProbeStartLabel);
        var titleSpan = document.createElement("span");
        titleSpan.className = "quick-dl-probe-item-title";
        titleSpan.textContent = (idx + 1) + ". " + (it.title || it.url || "");
        var durSpan = document.createElement("span");
        durSpan.className = "quick-dl-probe-item-dur";
        durSpan.textContent = fmtProbeDur(it.duration_sec);
        row.appendChild(cb);
        row.appendChild(titleSpan);
        if (durSpan.textContent) row.appendChild(durSpan);
        popProbeList.appendChild(row);
      });
      popProbePanel.hidden = false;
      syncProbeStartLabel();
      if (popEl && openPopBtn && window.VP_UI && window.VP_UI.positionPopover) {
        window.VP_UI.positionPopover(popEl, openPopBtn.getBoundingClientRect(), { side: "bottom", align: "right", width: 420, maxHeight: 580 });
      }
    }

    function runProbeFromPopover() {
      var rawUrl = popUrl ? popUrl.value.trim() : "";
      if (!rawUrl) {
        showToast("미리보기할 링크를 입력해 주세요.", true);
        if (popUrl) popUrl.focus();
        return;
      }
      if (!window.VP_API || typeof window.VP_API.probeDownload !== "function") return;
      if (popProbeBtn) {
        popProbeBtn.disabled = true;
        popProbeBtn.textContent = "확인 중...";
      }
      window.VP_API.probeDownload(rawUrl, 200)
        .then(function (res) { renderProbeResult(res); })
        .catch(function (err) { showToast((err && err.message) || "미리보기 실패", true); })
        .finally(function () {
          if (popProbeBtn) {
            popProbeBtn.disabled = false;
            popProbeBtn.textContent = "미리보기";
          }
        });
    }

    function renderSavedPresets() {
      if (!popPresetsBar) return;
      popPresetsBar.textContent = "";
      if (!savedPresets.length) {
        var empty = document.createElement("span");
        empty.className = "quick-dl-saved-empty";
        empty.textContent = "저장된 프리셋 없음";
        popPresetsBar.appendChild(empty);
        return;
      }
      savedPresets.forEach(function (pr) {
        var chip = document.createElement("div");
        chip.className = "quick-dl-saved-chip";
        var applyBtn = document.createElement("button");
        applyBtn.type = "button";
        applyBtn.className = "quick-dl-saved-apply";
        applyBtn.textContent = pr.name;
        applyBtn.title = pr.preset + (pr.audio_only ? " (오디오)" : "");
        applyBtn.addEventListener("click", function () {
          popPreset = pr.preset || "best";
          if (popEl) {
            popEl.querySelectorAll(".quick-dl-preset").forEach(function (b) {
              b.classList.toggle("active", b.getAttribute("data-dl-preset") === popPreset);
            });
          }
          if (popCol && pr.collection_id) popCol.value = pr.collection_id;
          showToast("프리셋 '" + pr.name + "' 적용됨");
        });
        var delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "quick-dl-saved-del";
        delBtn.setAttribute("aria-label", pr.name + " 프리셋 삭제");
        delBtn.textContent = "×";
        delBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          window.VP_API.deleteDownloadPreset(pr.id).then(function () {
            savedPresets = savedPresets.filter(function (x) { return x.id !== pr.id; });
            renderSavedPresets();
            showToast("프리셋을 삭제했어요.");
          }).catch(function (err) { showToast((err && err.message) || "삭제 실패", true); });
        });
        chip.appendChild(applyBtn);
        chip.appendChild(delBtn);
        popPresetsBar.appendChild(chip);
      });
    }

    function loadSavedPresets() {
      if (!window.VP_API || typeof window.VP_API.listDownloadPresets !== "function") return;
      window.VP_API.listDownloadPresets().then(function (res) {
        savedPresets = (res && res.presets) || [];
        renderSavedPresets();
      }).catch(function () {});
    }

    if (popProbeBtn) popProbeBtn.addEventListener("click", runProbeFromPopover);
    if (popUrl) popUrl.addEventListener("input", function () { if (probeItems.length) { clearProbePanel(); syncProbeStartLabel(); } });
    if (popProbeSelectAll) popProbeSelectAll.addEventListener("click", function () {
      if (popProbeList) popProbeList.querySelectorAll('input[type="checkbox"]').forEach(function (cb) { cb.checked = true; });
      syncProbeStartLabel();
    });
    if (popProbeSelectNone) popProbeSelectNone.addEventListener("click", function () {
      if (popProbeList) popProbeList.querySelectorAll('input[type="checkbox"]').forEach(function (cb) { cb.checked = false; });
      syncProbeStartLabel();
    });
    if (popSavePresetToggle && popSavePresetRow) {
      popSavePresetToggle.addEventListener("click", function () {
        popSavePresetRow.hidden = !popSavePresetRow.hidden;
        if (!popSavePresetRow.hidden && popPresetNameInput) popPresetNameInput.focus();
      });
    }
    if (popPresetSaveBtn) {
      popPresetSaveBtn.addEventListener("click", function () {
        var nm = popPresetNameInput ? popPresetNameInput.value.trim() : "";
        if (!nm) { showToast("프리셋 이름을 입력해 주세요.", true); return; }
        popPresetSaveBtn.disabled = true;
        window.VP_API.createDownloadPreset({
          name: nm,
          preset: popPreset || "1080p",
          audio_only: popPreset === "mp3" || popPreset === "audio_best",
          collection_id: (popCol && popCol.value) ? popCol.value : null,
        }).then(function (res) {
          if (res && res.preset) savedPresets.unshift(res.preset);
          if (popPresetNameInput) popPresetNameInput.value = "";
          if (popSavePresetRow) popSavePresetRow.hidden = true;
          renderSavedPresets();
          showToast("프리셋 '" + nm + "' 저장됨");
        }).catch(function (err) {
          showToast((err && err.message) || "프리셋 저장 실패", true);
        }).finally(function () { popPresetSaveBtn.disabled = false; });
      });
    }

    function closePopover() {
      popOpen = false;
      if (popEl) popEl.hidden = true;
    }

    function openPopover() {
      if (!popEl || !openPopBtn) return;
      popOpen = true;
      popEl.hidden = false;
      var rect = openPopBtn.getBoundingClientRect();
      if (window.VP_UI && window.VP_UI.positionPopover) {
        window.VP_UI.positionPopover(popEl, rect, { side: "bottom", align: "right", width: 400, maxHeight: 560 });
      }
      loadSavedPresets();
      renderQuickRecent();
      if (popUrl) setTimeout(function () { popUrl.focus(); }, 20);
    }

    if (window.VP_UI && window.VP_UI.bindDismissable && popEl && openPopBtn) {
      window.VP_UI.bindDismissable(popEl, function () { return openPopBtn; }, function () { return popOpen; }, closePopover);
    }
    if (openPopBtn) {
      openPopBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (popOpen) closePopover();
        else openPopover();
      });
    }
    if (popCloseBtn) popCloseBtn.addEventListener("click", closePopover);
    if (popOpenTabBtn) {
      popOpenTabBtn.addEventListener("click", function () {
        if (popUrl && tabUrl && popUrl.value.trim()) {
          tabUrl.value = popUrl.value.trim();
          updateUrlDetectBadge();
        }
        closePopover();
        onOpenDownloadsTab();
      });
    }

    function wirePaste(btn, input) {
      if (!btn || !input) return;
      btn.addEventListener("click", function () {
        if (!navigator.clipboard || !navigator.clipboard.readText) {
          input.focus();
          showToast("입력창에 Ctrl+V로 붙여넣어 주세요.");
          return;
        }
        navigator.clipboard.readText().then(function (txt) {
          if (txt && txt.trim()) {
            input.value = txt.trim();
            input.focus();
            if (input === tabUrl) updateUrlDetectBadge();
          }
        }).catch(function () {
          input.focus();
          showToast("클립보드 권한이 없어 직접 붙여넣어 주세요.");
        });
      });
    }
    wirePaste(popPasteBtn, popUrl);
    wirePaste(tabPasteBtn, tabUrl);

    if (tabMoreToggle && tabMorePanel) {
      tabMoreToggle.addEventListener("click", function () {
        var nextHidden = !tabMorePanel.hidden;
        tabMorePanel.hidden = nextHidden;
        tabMoreToggle.setAttribute("aria-expanded", nextHidden ? "false" : "true");
        tabMoreToggle.textContent = nextHidden ? "고급 옵션 열기" : "고급 옵션 접기";
      });
    }

    // Cookies UI
    function renderCookiesStatus(st) {
      if (!tabCookiesStatus) return;
      if (st && st.has_cookies) {
        tabCookiesStatus.textContent = "암호화 보관 중 (" + Math.max(1, Math.round((st.size_bytes || 0) / 1024)) + " KB)";
        tabCookiesStatus.classList.add("is-ready");
        if (tabCookiesDeleteBtn) tabCookiesDeleteBtn.hidden = false;
      } else {
        tabCookiesStatus.textContent = "등록된 쿠키 없음";
        tabCookiesStatus.classList.remove("is-ready");
        if (tabCookiesDeleteBtn) tabCookiesDeleteBtn.hidden = true;
      }
    }

    function refreshCookiesStatus() {
      if (!window.VP_API.getDownloadCookies) return;
      window.VP_API.getDownloadCookies().then(renderCookiesStatus).catch(function () {});
    }

    if (tabCookiesUploadBtn && tabCookiesInput) {
      tabCookiesUploadBtn.addEventListener("click", function () {
        tabCookiesInput.click();
      });
      tabCookiesInput.addEventListener("change", function () {
        var file = tabCookiesInput.files && tabCookiesInput.files[0];
        if (!file) return;
        window.VP_API.uploadDownloadCookies(file)
          .then(function (st) {
            renderCookiesStatus(st);
            if (tabUseCookies) tabUseCookies.checked = true;
            showToast("cookies.txt가 LFME2로 암호화 저장되었습니다.");
          })
          .catch(function (err) {
            showToast(err.message || "쿠키 업로드 실패", true);
          })
          .finally(function () {
            tabCookiesInput.value = "";
          });
      });
    }
    if (tabCookiesDeleteBtn) {
      tabCookiesDeleteBtn.addEventListener("click", function () {
        window.VP_API.deleteDownloadCookies()
          .then(function () {
            renderCookiesStatus({ has_cookies: false });
            if (tabUseCookies) tabUseCookies.checked = false;
            showToast("저장된 쿠키를 삭제했습니다.");
          })
          .catch(function (err) { showToast(err.message || "쿠키 삭제 실패", true); });
      });
    }

    // View toggle & pagination controls
    if (viewListBtn) {
      viewListBtn.addEventListener("click", function () {
        historyViewMode = "list";
        try { window.localStorage.setItem(lsKey("viewMode"), "list"); } catch (_e) {}
        syncViewToggleUi();
        renderHistory(true);
      });
    }
    if (viewThumbBtn) {
      viewThumbBtn.addEventListener("click", function () {
        historyViewMode = "thumb";
        try { window.localStorage.setItem(lsKey("viewMode"), "thumb"); } catch (_e) {}
        syncViewToggleUi();
        renderHistory(true);
      });
    }
    if (pageSizeSelect) {
      pageSizeSelect.addEventListener("change", function () {
        var next = Number(pageSizeSelect.value) || 25;
        pageSize = PAGE_SIZES.indexOf(next) >= 0 ? next : 25;
        currentPage = 1;
        try { window.localStorage.setItem(lsKey("pageSize"), String(pageSize)); } catch (_e) {}
        refreshHistory();
      });
    }
    if (pagePrevBtn) {
      pagePrevBtn.addEventListener("click", function () {
        if (currentPage > 1) {
          currentPage -= 1;
          refreshHistory();
        }
      });
    }
    if (pageNextBtn) {
      pageNextBtn.addEventListener("click", function () {
        var totalPages = Math.max(1, Math.ceil(counts.totalHistory / pageSize));
        if (currentPage < totalPages) {
          currentPage += 1;
          refreshHistory();
        }
      });
    }

    // Bulk actions
    if (cancelActiveBtn) {
      cancelActiveBtn.addEventListener("click", function () {
        window.VP_API.bulkDownloadAction("cancel-active")
          .then(function () { showToast("진행 중인 다운로드를 모두 취소했습니다."); refresh(); })
          .catch(function (err) { showToast(err.message || "취소 실패", true); });
      });
    }
    if (retryFailedBtn) {
      retryFailedBtn.addEventListener("click", function () {
        window.VP_API.bulkDownloadAction("retry-failed")
          .then(function (d) { showToast("실패 항목 " + (d.count || 0) + "건을 재시도합니다."); refresh(); })
          .catch(function (err) { showToast(err.message || "재시도 실패", true); });
      });
    }
    var _pendingHiddenIds = new Set();
    var _pendingHideStatuses = new Set();

    function scheduleUndoableDownloadAction(opts) {
      var o = opts || {};
      var ids = o.ids || [];
      var statuses = o.statuses || [];
      ids.forEach(function (id) { _pendingHiddenIds.add(id); });
      statuses.forEach(function (st) { _pendingHideStatuses.add(st); });
      renderAll();
      if (window.UIKit && window.UIKit.showUndoToast) {
        window.UIKit.showUndoToast({
          message: o.message || "정리했습니다.",
          durationMs: 5000,
          onUndo: function () {
            ids.forEach(function (id) { _pendingHiddenIds.delete(id); });
            statuses.forEach(function (st) { _pendingHideStatuses.delete(st); });
            renderAll();
            showToast("실행을 취소했습니다.");
          },
          onCommit: function () {
            Promise.resolve(o.commit()).then(function () {
              ids.forEach(function (id) { _pendingHiddenIds.delete(id); });
              statuses.forEach(function (st) { _pendingHideStatuses.delete(st); });
              if (o.resetPage) currentPage = 1;
              refresh();
            }).catch(function (err) {
              ids.forEach(function (id) { _pendingHiddenIds.delete(id); });
              statuses.forEach(function (st) { _pendingHideStatuses.delete(st); });
              renderAll();
              showToast((err && err.message) || o.errMsg || "처리 실패", true);
            });
          },
        });
      } else {
        o.commit();
      }
    }

    if (clearFailedBtn) {
      clearFailedBtn.addEventListener("click", function () {
        scheduleUndoableDownloadAction({
          statuses: ["failed", "canceled"],
          message: "실패·취소 기록을 정리했습니다.",
          resetPage: true,
          errMsg: "정리 실패",
          commit: function () { return window.VP_API.bulkDownloadAction("clear-failed"); },
        });
      });
    }
    if (clearDoneBtn) {
      clearDoneBtn.addEventListener("click", function () {
        scheduleUndoableDownloadAction({
          statuses: ["done"],
          message: "완료 기록을 정리했습니다.",
          resetPage: true,
          errMsg: "정리 실패",
          commit: function () { return window.VP_API.bulkDownloadAction("clear-done"); },
        });
      });
    }

    function submitFromPopover() {
      var rawUrl = popUrl ? popUrl.value.trim() : "";
      if (!rawUrl) {
        showToast("다운로드할 링크를 입력해 주세요.", true);
        if (popUrl) popUrl.focus();
        return;
      }
      if (popProbePanel && !popProbePanel.hidden && probeItems.length && popProbeList) {
        var selectedUrls = [];
        popProbeList.querySelectorAll('input[type="checkbox"]:checked').forEach(function (cb) {
          var idx = Number(cb.getAttribute("data-probe-idx"));
          if (probeItems[idx] && probeItems[idx].url) selectedUrls.push(probeItems[idx].url);
        });
        if (!selectedUrls.length) {
          showToast("다운로드할 항목을 1개 이상 선택해 주세요.", true);
          return;
        }
        if (popStartBtn) popStartBtn.disabled = true;
        window.VP_API.createDownloadBatch({
          urls: selectedUrls,
          preset: popPreset,
          collection_id: (popCol && popCol.value) ? popCol.value : null,
          audio_bitrate: "192k",
          container: "auto",
          allow_playlist: false,
          smart_pacing: true,
        }).then(function () {
          if (popUrl) popUrl.value = "";
          clearProbePanel();
          syncProbeStartLabel();
          showToast("선택한 " + selectedUrls.length + "개 다운로드를 시작했어요.");
          closePopover();
          refresh();
        }).catch(function (err) {
          showToast((err && err.message) || "다운로드 시작 실패", true);
        }).finally(function () {
          if (popStartBtn) popStartBtn.disabled = false;
        });
        return;
      }
      var payload = {
        url: rawUrl,
        preset: popPreset,
        collection_id: (popCol && popCol.value) ? popCol.value : null,
        audio_bitrate: "192k",
        container: "auto",
        allow_playlist: false,
        smart_pacing: true,
      };
      if (popStartBtn) popStartBtn.disabled = true;
      window.VP_API.createDownload(payload)
        .then(function () {
          if (popUrl) popUrl.value = "";
          showToast(allPaused ? "전체 일시정지 중이라 대기 상태로 추가했어요. '전체 재개'를 누르면 시작해요." : "다운로드를 시작했어요.");
          closePopover();
          refresh();
        })
        .catch(function (err) { showToast(err.message || "다운로드 시작 실패", true); })
        .finally(function () { if (popStartBtn) popStartBtn.disabled = false; });
    }

    function submitFromTab() {
      var raw = tabUrl ? tabUrl.value : "";
      var urls = raw.split(/\r?\n/).map(function (s) { return s.trim(); }).filter(Boolean);
      if (!urls.length) {
        showToast("다운로드할 링크를 입력해 주세요.", true);
        if (tabUrl) tabUrl.focus();
        return;
      }
      var basePayload = {
        preset: tabPreset,
        collection_id: (tabCol && tabCol.value) ? tabCol.value : null,
        audio_bitrate: tabAudioBitrate ? tabAudioBitrate.value : "192k",
        container: tabContainer ? tabContainer.value : "auto",
        video_codec: tabVideoCodec ? tabVideoCodec.value : "auto",
        filename_prefix: tabPrefix ? tabPrefix.value.trim() : "",
        allow_playlist: !!(tabPlaylist && tabPlaylist.checked),
        max_items: (tabMaxItems && Number(tabMaxItems.value) > 0) ? Number(tabMaxItems.value) : null,
        playlist_items: tabPlaylistItems ? tabPlaylistItems.value.trim() : "",
        embed_subs: !!(tabEmbedSubs && tabEmbedSubs.checked),
        sub_langs: tabSubLangs ? tabSubLangs.value.trim() : "ko,en",
        embed_metadata: tabEmbedMeta ? !!tabEmbedMeta.checked : true,
        sponsorblock: tabSponsorblock ? tabSponsorblock.value : "none",
        smart_pacing: tabSmartPacing ? !!tabSmartPacing.checked : true,
        use_cookies: !!(tabUseCookies && tabUseCookies.checked),
        extra_flags: tabExtraFlags ? tabExtraFlags.value.trim() : "",
      };

      if (tabStartBtn) tabStartBtn.disabled = true;
      var req = urls.length > 1
        ? window.VP_API.createDownloadBatch(Object.assign({ urls: urls }, basePayload))
        : window.VP_API.createDownload(Object.assign({ url: urls[0] }, basePayload));

      req.then(function (res) {
        if (tabUrl) tabUrl.value = "";
        updateUrlDetectBadge();
        var skipped = res && res.skipped_count ? Number(res.skipped_count) : ((res && res.job && res.job.duplicate) ? 1 : 0);
        var added = res && typeof res.count === "number" ? res.count : (skipped ? 0 : 1);
        if (skipped > 0) {
          showToast((added > 0 ? ("다운로드 " + added + "건 등록 · ") : "") + "이미 받았거나 대기 중인 같은 화질 " + skipped + "건은 건너뛰었어요.");
        } else {
          showToast(urls.length > 1 ? ("다운로드 " + urls.length + "건을 대기열에 등록했어요.") : "다운로드를 시작했어요.");
        }
        refresh();
      })
        .catch(function (err) { showToast(err.message || "다운로드 시작 실패", true); })
        .finally(function () { if (tabStartBtn) tabStartBtn.disabled = false; });
    }

    if (popStartBtn) popStartBtn.addEventListener("click", submitFromPopover);
    if (popUrl) {
      popUrl.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") { ev.preventDefault(); submitFromPopover(); }
      });
    }
    if (tabStartBtn) tabStartBtn.addEventListener("click", submitFromTab);

    function pauseJob(id) {
      return window.VP_API.pauseDownload(id)
        .then(function () { showToast("다운로드를 일시정지했어요."); refresh(); })
        .catch(function (err) { showToast((err && err.message) || "일시정지 실패", true); });
    }

    function resumeJob(id) {
      return window.VP_API.resumeDownload(id)
        .then(function () { showToast("다운로드를 재개했어요."); refresh(); })
        .catch(function (err) { showToast((err && err.message) || "재개 실패", true); });
    }

    function cancelJob(id) {
      scheduleUndoableDownloadAction({
        ids: [id],
        message: "다운로드를 취소했습니다.",
        errMsg: "취소 실패",
        commit: function () { return window.VP_API.cancelDownload(id); },
      });
    }

    function retryJob(id) {
      return window.VP_API.retryDownload(id)
        .then(function () { showToast("다시 다운로드를 시작했어요."); refresh(); })
        .catch(function (err) { showToast(err.message || "재시도 실패", true); });
    }

    function deleteJob(id) {
      scheduleUndoableDownloadAction({
        ids: [id],
        message: "다운로드 기록을 삭제했습니다.",
        errMsg: "삭제 실패",
        commit: function () { return window.VP_API.deleteDownload(id); },
      });
    }

    function renderPauseAllButton() {
      if (!pauseAllBtn) return;
      pauseAllBtn.textContent = allPaused ? "전체 재개" : "전체 일시정지";
      pauseAllBtn.setAttribute("aria-pressed", allPaused ? "true" : "false");
      pauseAllBtn.classList.toggle("is-paused", allPaused);
      var banner = document.getElementById("dlAllPausedBanner");
      if (banner) banner.hidden = !allPaused;
      pauseAllBtn.disabled = pauseBusy;
    }

    function togglePauseAll() {
      if (pauseBusy) return Promise.resolve();
      var targetPause = !allPaused;
      pauseBusy = true;
      allPaused = targetPause;
      renderPauseAllButton();
      syncBadgesAndTaskbar();
      var req = targetPause
        ? window.VP_API.pauseAllDownloads()
        : window.VP_API.resumeAllDownloads();
      return req
        .then(function (res) {
          allPaused = !!(res && res.all_paused);
          showToast(allPaused ? "모든 다운로드를 일시정지했어요." : "다운로드를 다시 시작했어요.");
          return refresh();
        })
        .catch(function (err) {
          allPaused = !targetPause;
          showToast((err && err.message) || "일시정지 상태 변경 실패", true);
        })
        .finally(function () {
          pauseBusy = false;
          renderPauseAllButton();
          syncBadgesAndTaskbar();
        });
    }

    if (pauseAllBtn) {
      pauseAllBtn.addEventListener("click", function () { togglePauseAll(); });
      var resumeBannerBtn = document.getElementById("dlAllPausedResumeBtn");
      if (resumeBannerBtn) resumeBannerBtn.addEventListener("click", function () { if (allPaused) togglePauseAll(); });
    }

    // In-place update for active jobs (zero flicker, does not touch history DOM!)
    function prioritizeJob(id) {
      if (!window.VP_API.prioritizeDownload) return;
      window.VP_API.prioritizeDownload(id)
        .then(function () {
          showToast("대기열 맨 앞으로 올렸습니다 (먼저 받기).", false);
          refresh();
        })
        .catch(function (err) {
          showToast((err && err.message) || "우선순위 변경 실패", true);
        });
    }

    function loadBatchPage(batchId) {
      var st = expandedBatches[batchId];
      if (!st || !st.open) return;
      var limit = 50;
      var offset = Math.max(0, (st.page - 1) * limit);
      window.VP_API.listDownloadBatchJobs(batchId, {
        status: st.status || "all",
        limit: limit,
        offset: offset,
      }).then(function (data) {
        st.data = data;
        renderBatches();
      }).catch(function () {});
    }

    function batchStatusLabel(b) {
      if (b.status === "expanding") return "목록 불러오는 중...";
      if (b.status === "failed") return "목록 오류";
      if (b.status === "canceled") return "취소됨";
      if (b.active > 0) return "진행 중";
      if (b.failed > 0 && b.done > 0) return "일부 실패";
      if (b.failed > 0) return "실패";
      return "완료";
    }

    function renderBatches() {
      if (!batchSection || !batchListEl) return;
      if (!batchGroups.length) {
        batchSection.hidden = true;
        batchListEl.textContent = "";
        if (batchCountEl) batchCountEl.textContent = "0";
        return;
      }
      batchSection.hidden = false;
      if (batchCountEl) batchCountEl.textContent = String(batchGroups.length);
      batchListEl.textContent = "";

      batchGroups.forEach(function (b) {
        var card = document.createElement("div");
        card.className = "dl-batch-card" + (b.status === "expanding" ? " is-expanding" : "");
        card.setAttribute("data-batch-id", b.id);

        var st = expandedBatches[b.id] || { open: false, status: "all", page: 1, data: null };
        expandedBatches[b.id] = st;

        var head = document.createElement("div");
        head.className = "dl-batch-head";

        var toggleBtn = document.createElement("button");
        toggleBtn.type = "button";
        toggleBtn.className = "dl-batch-toggle";
        toggleBtn.setAttribute("aria-expanded", st.open ? "true" : "false");

        var titleWrap = document.createElement("div");
        titleWrap.className = "dl-batch-title-wrap";
        var titleEl = document.createElement("div");
        titleEl.className = "dl-batch-title";
        titleEl.textContent = (st.open ? "▾ " : "▸ ") + (b.title || b.source_url);
        titleEl.title = b.source_url || "";
        var metaEl = document.createElement("div");
        metaEl.className = "dl-batch-meta";
        metaEl.textContent = b.status === "expanding"
          ? "목록 불러오는 중... (완료되는 영상부터 바로 보관함에 올라옵니다)"
          : [
              batchStatusLabel(b),
              "전체 " + b.total + "개",
              "완료 " + b.done,
              b.running > 0 ? ("진행 중 " + b.running) : "",
              b.queued > 0 ? ("대기 " + b.queued) : "",
              b.paused > 0 ? ("일시정지 " + b.paused) : "",
              b.failed > 0 ? ("실패 " + b.failed) : "",
            ].filter(Boolean).join(" · ");
        titleWrap.appendChild(titleEl);
        titleWrap.appendChild(metaEl);
        toggleBtn.appendChild(titleWrap);
        toggleBtn.addEventListener("click", function () {
          st.open = !st.open;
          if (st.open) loadBatchPage(b.id);
          renderBatches();
        });
        head.appendChild(toggleBtn);

        var acts = document.createElement("div");
        acts.className = "dl-batch-acts";
        if (b.active > 0 && (b.running > 0 || b.queued > 0)) {
          var pBtn = document.createElement("button");
          pBtn.type = "button";
          pBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          pBtn.textContent = "일시정지";
          pBtn.addEventListener("click", function () {
            window.VP_API.pauseDownloadBatch(b.id).then(refresh).catch(function (e) { showToast(e.message || "일시정지 실패", true); });
          });
          acts.appendChild(pBtn);
        }
        if (b.paused > 0) {
          var rBtn = document.createElement("button");
          rBtn.type = "button";
          rBtn.className = "uk-btn uk-btn-primary uk-btn-xs";
          rBtn.textContent = "재개";
          rBtn.addEventListener("click", function () {
            window.VP_API.resumeDownloadBatch(b.id).then(refresh).catch(function (e) { showToast(e.message || "재개 실패", true); });
          });
          acts.appendChild(rBtn);
        }
        if (b.failed > 0) {
          var rfBtn = document.createElement("button");
          rfBtn.type = "button";
          rfBtn.className = "uk-btn uk-btn-secondary uk-btn-xs";
          rfBtn.textContent = "실패만 재시도";
          rfBtn.addEventListener("click", function () {
            window.VP_API.retryFailedDownloadBatch(b.id).then(function () {
              showToast("실패 항목 재시도를 시작했습니다.", false);
              refresh();
            }).catch(function (e) { showToast(e.message || "재시도 실패", true); });
          });
          acts.appendChild(rfBtn);
        }
        if (b.status === "expanding" || b.active > 0) {
          var cBtn = document.createElement("button");
          cBtn.type = "button";
          cBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          cBtn.textContent = "전체 취소";
          cBtn.addEventListener("click", function () {
            window.VP_API.cancelDownloadBatch(b.id).then(refresh).catch(function (e) { showToast(e.message || "취소 실패", true); });
          });
          acts.appendChild(cBtn);
        }
        head.appendChild(acts);
        card.appendChild(head);

        var track = document.createElement("div");
        track.className = "dl-progress-track dl-batch-progress";
        var fill = document.createElement("div");
        fill.className = "dl-progress-fill";
        fill.style.width = Math.max(b.status === "expanding" ? 8 : 0, Math.min(100, b.progress_pct || 0)) + "%";
        track.appendChild(fill);
        card.appendChild(track);

        if (b.error_message) {
          var errEl = document.createElement("div");
          errEl.className = "dl-job-err";
          errEl.textContent = b.error_message;
          card.appendChild(errEl);
        }

        if (st.open) {
          var body = document.createElement("div");
          body.className = "dl-batch-body";

          var filterRow = document.createElement("div");
          filterRow.className = "dl-batch-filters";
          [
            { key: "all", label: "전체 (" + b.total + ")" },
            { key: "active", label: "진행/대기 (" + b.active + ")" },
            { key: "failed", label: "실패 (" + b.failed + ")" },
            { key: "done", label: "완료 (" + b.done + ")" },
          ].forEach(function (f) {
            var fb = document.createElement("button");
            fb.type = "button";
            fb.className = "uk-btn uk-btn-xs " + (st.status === f.key ? "uk-btn-primary" : "uk-btn-ghost");
            fb.textContent = f.label;
            fb.addEventListener("click", function () {
              st.status = f.key;
              st.page = 1;
              loadBatchPage(b.id);
              renderBatches();
            });
            filterRow.appendChild(fb);
          });
          body.appendChild(filterRow);

          var listWrap = document.createElement("div");
          listWrap.className = "dl-batch-items";
          var pageData = st.data;
          var items = (pageData && Array.isArray(pageData.items)) ? pageData.items : [];
          if (!pageData) {
            var ld = document.createElement("div");
            ld.className = "dl-batch-empty";
            ld.textContent = "하위 영상 목록 불러오는 중...";
            listWrap.appendChild(ld);
          } else if (!items.length) {
            var em = document.createElement("div");
            em.className = "dl-batch-empty";
            em.textContent = "해당 상태의 항목이 없습니다.";
            listWrap.appendChild(em);
          } else {
            items.forEach(function (job) {
              listWrap.appendChild(buildJobRow(job));
            });
          }
          body.appendChild(listWrap);

          var totalItems = (pageData && Number(pageData.total)) || 0;
          var totalPages = Math.max(1, Math.ceil(totalItems / 50));
          if (totalItems > 50) {
            var nav = document.createElement("div");
            nav.className = "dl-batch-pager";
            var prevB = document.createElement("button");
            prevB.type = "button";
            prevB.className = "uk-btn uk-btn-ghost uk-btn-xs";
            prevB.textContent = "이전 50개";
            prevB.disabled = st.page <= 1;
            prevB.addEventListener("click", function () { st.page = Math.max(1, st.page - 1); loadBatchPage(b.id); });
            var infoS = document.createElement("span");
            infoS.className = "dl-page-info";
            infoS.textContent = st.page + " / " + totalPages + " 페이지 (총 " + totalItems + "개)";
            var nextB = document.createElement("button");
            nextB.type = "button";
            nextB.className = "uk-btn uk-btn-ghost uk-btn-xs";
            nextB.textContent = "다음 50개";
            nextB.disabled = st.page >= totalPages;
            nextB.addEventListener("click", function () { st.page = Math.min(totalPages, st.page + 1); loadBatchPage(b.id); });
            nav.appendChild(prevB);
            nav.appendChild(infoS);
            nav.appendChild(nextB);
            body.appendChild(nav);
          }
          card.appendChild(body);
        }

        batchListEl.appendChild(card);
      });
    }

    function isPendingHidden(j) {
      if (!j) return false;
      if (_pendingHiddenIds.has(j.id)) return true;
      if (_pendingHideStatuses.has(j.status)) return true;
      return false;
    }

    // F125: show a human-readable name instead of a raw URL or yt-dlp temp name (.f399).
    function readableDownloadTitle(job) {
      var raw = String((job && job.title) || "").trim();
      if (raw && !/^https?:\/\//i.test(raw)) {
        return raw.replace(/\.f\d+(?=\.[A-Za-z0-9]+$|$)/i, "");  // F125: also "Title.f399.mp4"
      }
      var url = String((job && job.url) || raw || "");
      try {
        var u = new URL(url);
        var host = u.hostname.replace(/^www\./, "");
        var tail = decodeURIComponent(u.pathname.split("/").filter(Boolean).pop() || "");
        var vid = u.searchParams.get("v");
        if (vid) return host + " · 영상 " + vid;
        return tail ? (host + " · " + tail.replace(/\.f\d+$/i, "")) : host;
      } catch (_e) {
        return url || "이름 없는 다운로드";
      }
    }

    function renderAll() {
      renderActiveJobs();
      renderHistory(true);
    }

    function renderActiveJobs() {
      renderBatches();
      var visibleActive = activeJobs.filter(function (j) { return !isPendingHidden(j); });
      var runningJobs = visibleActive.filter(function (j) {
        return j.status === "downloading" || j.status === "ingesting";
      });
      var queuedJobs = visibleActive.filter(function (j) {
        return j.status === "queued" || j.status === "paused" || j.status === "sleeping";
      });

      if (queueSection && queueListEl) {
        if (!queuedJobs.length) {
          queueSection.hidden = true;
          queueListEl.textContent = "";
          if (queueCountEl) queueCountEl.textContent = "0";
        } else {
          queueSection.hidden = false;
          if (queueCountEl) queueCountEl.textContent = String(queuedJobs.length);
          queueListEl.textContent = "";
          queuedJobs.forEach(function (job, idx) {
            var row = buildJobRow(job);
            row.setAttribute("data-queue-pos", String(idx + 1));
            var badge = document.createElement("span");
            badge.className = "dl-queue-pos-badge";
            badge.textContent = "#" + (idx + 1);
            row.insertBefore(badge, row.firstChild);
            queueListEl.appendChild(row);
          });
        }
      }

      if (!activeSection || !activeListEl) return;
      if (!runningJobs.length) {
        activeSection.hidden = true;
        activeListEl.textContent = "";
        if (activeCountEl) activeCountEl.textContent = "0";
        if (cancelActiveBtn) cancelActiveBtn.hidden = true;
        return;
      }
      activeSection.hidden = false;
      if (activeCountEl) activeCountEl.textContent = String(runningJobs.length);
      if (cancelActiveBtn) cancelActiveBtn.hidden = false;

      var seenIds = {};
      runningJobs.forEach(function (job) {
        seenIds[job.id] = true;
        var existing = activeListEl.querySelector('[data-active-job-id="' + job.id + '"]');
        var pct = Math.max(2, Math.min(100, Math.round(job.progress_pct || 0)));
        var subText = [
          job.format_label || job.preset,
          statusLabel(job),
          job.status === "downloading" ? (pct + "%") : "",
          job.speed_text,
          job.eta_text ? ("ETA " + job.eta_text) : "",
        ].filter(Boolean).join(" · ");

        if (existing && existing.getAttribute("data-job-status") === job.status) {
          var tEl = existing.querySelector(".dl-job-title");
          if (tEl) tEl.textContent = job.title || job.url;
          var mEl = existing.querySelector(".dl-job-meta");
          if (mEl) mEl.textContent = subText;
          var fEl = existing.querySelector(".dl-progress-fill");
          if (fEl) fEl.style.width = pct + "%";
          return;
        }
        var row = buildJobRow(job);
        row.setAttribute("data-active-job-id", job.id);
        row.setAttribute("data-job-status", job.status || "");
        if (existing && existing.parentNode === activeListEl) {
          activeListEl.replaceChild(row, existing);
        } else {
          activeListEl.appendChild(row);
        }
      });

      Array.prototype.slice.call(activeListEl.children).forEach(function (child) {
        var jid = child.getAttribute("data-active-job-id");
        if (jid && !seenIds[jid]) child.remove();
      });
    }

    function buildJobRow(job) {
      var row = document.createElement("div");
      row.className = "dl-job-row is-" + (job.status || "queued");

      var icon = document.createElement("div");
      icon.className = "dl-job-ico" + (job.preset === "mp3" || job.preset === "audio_best" ? " is-audio" : "");
      icon.innerHTML = (job.preset === "mp3" || job.preset === "audio_best")
        ? '<svg><use href="#i-music"/></svg>'
        : '<svg><use href="#i-download"/></svg>';
      row.appendChild(icon);

      var body = document.createElement("div");
      body.className = "dl-job-body";

      var title = document.createElement("div");
      title.className = "dl-job-title";
      title.textContent = readableDownloadTitle(job);
      title.title = readableDownloadTitle(job);
      body.appendChild(title);

      var meta = document.createElement("div");
      meta.className = "dl-job-meta";
      var pct = Math.max(0, Math.min(100, Math.round(job.progress_pct || 0)));
      meta.textContent = [
        job.format_label || job.preset,
        statusLabel(job),
        job.status === "downloading" ? (pct + "%") : "",
        job.speed_text,
        job.eta_text ? ("ETA " + job.eta_text) : "",
      ].filter(Boolean).join(" · ");
      body.appendChild(meta);

      if (isActive(job.status)) {
        var track = document.createElement("div");
        track.className = "dl-progress-track";
        var fill = document.createElement("div");
        fill.className = "dl-progress-fill";
        fill.style.width = Math.max(3, pct) + "%";
        track.appendChild(fill);
        body.appendChild(track);
      } else if (job.error_message && (job.status === "failed" || job.status === "canceled")) {
        var err = document.createElement("div");
        err.className = "dl-job-err";
        err.textContent = job.error_message;
        body.appendChild(err);
      }
      row.appendChild(body);

      var acts = document.createElement("div");
      acts.className = "dl-job-acts";
      if (job.status === "queued" || job.status === "sleeping") {
        var prioBtn = document.createElement("button");
        prioBtn.type = "button";
        prioBtn.className = "uk-btn uk-btn-secondary uk-btn-xs dl-prio-btn";
        prioBtn.textContent = "먼저 받기";
        prioBtn.addEventListener("click", function () { prioritizeJob(job.id); });
        acts.appendChild(prioBtn);
      }
      if (job.status === "queued" || job.status === "downloading" || job.status === "sleeping") {
        var pBtn = document.createElement("button");
        pBtn.type = "button";
        pBtn.className = "uk-btn uk-btn-ghost uk-btn-xs dl-pause-btn";
        pBtn.textContent = "일시정지";
        pBtn.addEventListener("click", function () { pauseJob(job.id); });
        acts.appendChild(pBtn);
      }
      if (job.status === "paused" || job.status === "sleeping") {
        var resBtn = document.createElement("button");
        resBtn.type = "button";
        resBtn.className = "uk-btn uk-btn-primary uk-btn-xs dl-resume-btn";
        resBtn.textContent = "재개";
        resBtn.addEventListener("click", function () { resumeJob(job.id); });
        acts.appendChild(resBtn);
      }
      if (isActive(job.status) || job.status === "paused" || job.status === "sleeping") {
        var cBtn = document.createElement("button");
        cBtn.type = "button";
        cBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
        cBtn.textContent = "취소";
        cBtn.addEventListener("click", function () { cancelJob(job.id); });
        acts.appendChild(cBtn);
      } else {
        if (job.status === "done" && job.media_ids && job.media_ids.length) {
          var openBtn = document.createElement("button");
          openBtn.type = "button";
          openBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          openBtn.textContent = "열기";
          openBtn.addEventListener("click", function () {
            onOpenQuickLook(job.media_ids[0]);
          });
          acts.appendChild(openBtn);
        }
        if (job.status === "failed" || job.status === "canceled") {
          var rBtn = document.createElement("button");
          rBtn.type = "button";
          rBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          rBtn.textContent = "재시도";
          rBtn.addEventListener("click", function () { retryJob(job.id); });
          acts.appendChild(rBtn);
        }
        var dBtn = document.createElement("button");
        dBtn.type = "button";
        dBtn.className = "uk-icon-btn uk-icon-btn-xs";
        dBtn.title = "기록 삭제";
        dBtn.setAttribute("aria-label", "기록 삭제");
        dBtn.innerHTML = '<svg><use href="#i-x"/></svg>';
        dBtn.addEventListener("click", function () { deleteJob(job.id); });
        acts.appendChild(dBtn);
      }
      row.appendChild(acts);
      return row;
    }

    function buildThumbCard(job) {
      var card = document.createElement("article");
      card.className = "media-card dl-thumb-card is-" + (job.status || "done");
      card.setAttribute("data-ar", "1.7778");
      var mid = (job.media_ids && job.media_ids.length) ? job.media_ids[0] : "";
      var isAudio = job.preset === "mp3" || job.preset === "audio_best";

      var thumbWrap = document.createElement("div");
      thumbWrap.className = "thumb-wrap dl-thumb-wrap";
      if (mid && job.status === "done" && !isAudio) {
        var img = document.createElement("img");
        img.className = "thumb-img";
        img.loading = "lazy";
        img.decoding = "async";
        img.alt = "";
        img.src = "/api/media/" + encodeURIComponent(mid) + "/thumb";
        thumbWrap.appendChild(img);
      } else {
        var ph = document.createElement("div");
        ph.className = "dl-thumb-placeholder" + (isAudio ? " is-audio" : (job.status !== "done" ? " is-failed" : ""));
        var phSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        var phUse = document.createElementNS("http://www.w3.org/2000/svg", "use");
        phUse.setAttribute("href", isAudio ? "#i-music" : "#i-download");
        phSvg.appendChild(phUse);
        var phSpan = document.createElement("span");
        phSpan.textContent = isAudio ? (job.format_label || "MP3") : statusLabel(job);
        ph.appendChild(phSvg);
        ph.appendChild(phSpan);
        thumbWrap.appendChild(ph);
      }

      var pill = document.createElement("span");
      pill.className = "dl-thumb-badge";
      pill.textContent = job.format_label || statusLabel(job);
      thumbWrap.appendChild(pill);
      card.appendChild(thumbWrap);

      var foot = document.createElement("div");
      foot.className = "card-meta dl-thumb-meta";
      var t = document.createElement("div");
      t.className = "card-title";
      t.textContent = job.title || job.url;
      t.title = job.title || job.url;
      foot.appendChild(t);

      var sub = document.createElement("div");
      sub.className = "dl-thumb-sub";
      sub.textContent = job.status === "done" ? "완료" : (job.error_message || statusLabel(job));
      foot.appendChild(sub);
      card.appendChild(foot);

      if (mid && job.status === "done") {
        card.style.cursor = "pointer";
        card.addEventListener("click", function () {
          onOpenQuickLook(mid);
        });
      }
      return card;
    }

    function renderHistory(force) {
      if (!doneSection || !doneListEl) return;
      var visibleHistory = historyJobs.filter(function (j) { return !isPendingHidden(j); });
      var sig = historyViewMode + ":" + currentPage + ":" + pageSize + ":" + counts.totalHistory + ":" +
        visibleHistory.map(function (j) { return j.id + "@" + j.status; }).join(",");
      if (!force && sig === lastHistorySig) return;
      lastHistorySig = sig;

      if (counts.totalHistory === 0 && !historyJobs.length) {
        doneSection.hidden = true;
        doneListEl.textContent = "";
        if (doneCountEl) doneCountEl.textContent = "0";
        return;
      }

      doneSection.hidden = false;
      if (doneCountEl) doneCountEl.textContent = String(counts.totalHistory);
      if (clearDoneBtn) clearDoneBtn.hidden = counts.completed === 0;
      if (clearFailedBtn) clearFailedBtn.hidden = counts.failed === 0;
      if (retryFailedBtn) retryFailedBtn.hidden = counts.failed === 0;

      syncViewToggleUi();
      doneListEl.textContent = "";
      historyJobs.forEach(function (job) {
        doneListEl.appendChild(historyViewMode === "thumb" ? buildThumbCard(job) : buildJobRow(job));
      });
      if (historyViewMode === "thumb" && window.VP_GALLERY_ZOOM && window.VP_GALLERY_ZOOM.scheduleLayoutAll) {
        window.VP_GALLERY_ZOOM.scheduleLayoutAll();
      }

      var totalPages = Math.max(1, Math.ceil(counts.totalHistory / pageSize));
      if (currentPage > totalPages) currentPage = totalPages;
      if (pageInfoEl) pageInfoEl.textContent = currentPage + " / " + totalPages + " 페이지";
      if (pagePrevBtn) pagePrevBtn.disabled = currentPage <= 1;
      if (pageNextBtn) pageNextBtn.disabled = currentPage >= totalPages;
    }

    function renderQuickRecent() {
      if (!popRecentWrap || !popRecentList) return;
      var recent = activeJobs.concat(historyJobs).slice(0, 3);
      if (!recent.length) {
        popRecentWrap.hidden = true;
        return;
      }
      popRecentWrap.hidden = false;
      popRecentList.textContent = "";
      recent.forEach(function (j) {
        var row = document.createElement("div");
        row.className = "quick-dl-recent-row";
        var t = document.createElement("span");
        t.className = "quick-dl-recent-title";
        t.textContent = j.title || j.url;
        var st = document.createElement("span");
        st.className = "quick-dl-recent-st";
        st.textContent = isActive(j.status) ? (Math.round(j.progress_pct || 0) + "%") : statusLabel(j);
        row.appendChild(t);
        row.appendChild(st);
        popRecentList.appendChild(row);
      });
    }

    function syncBadgesAndTaskbar() {
      if (navBadge) {
        navBadge.textContent = counts.active > 0 ? String(counts.active) : "";
        navBadge.hidden = counts.active === 0;
      }
      if (emptyEl) {
        emptyEl.hidden = (activeJobs.length + batchGroups.length + counts.totalHistory) > 0;
      }
      var combined = activeJobs.concat(historyJobs.slice(0, 8));
      onTaskbarSync(combined, {
        active: counts.active,
        paused: counts.paused,
        allPaused: allPaused,
        completed: counts.completed,
        failed: counts.failed,
      });
    }

    function schedulePoll() {
      clearTimeout(pollTimer);
      pollTimer = 0;
      if (document.hidden) return;
      var hasExpanding = batchGroups.some(function (b) { return b.status === "expanding"; });
      if (counts.active > 0 || hasExpanding) {
        var hasRunningOrQueued = hasExpanding || activeJobs.some(function (j) {
          return j.status === "downloading" || j.status === "ingesting" || j.status === "queued";
        });
        var intervalMs = hasRunningOrQueued ? 1000 : 8000;
        if (!hasRunningOrQueued) {
          var soonest = Infinity;
          activeJobs.forEach(function (j) {
            if (j.status === "sleeping" && j.wake_at) {
              var ms = Date.parse(j.wake_at) - Date.now();
              if (!isNaN(ms) && ms > 0 && ms < soonest) soonest = ms;
            }
          });
          if (isFinite(soonest)) {
            intervalMs = Math.max(2500, Math.min(10000, Math.round(soonest) + 500));
          }
        }
        pollTimer = window.setTimeout(pollActiveOnly, intervalMs);
      }
    }

    function pollActiveOnly() {
      var prevActive = counts.active;
      return window.VP_API.listDownloads({ status: "active", limit: 50, offset: 0, group_batches: true })
        .then(function (data) {
          activeJobs = Array.isArray(data && data.items) ? data.items : [];
          if (Array.isArray(data && data.batches)) batchGroups = data.batches;
          var prevCompleted = counts.completed;
          ytCooldownSec = Number(data && (data.yt_cooldown_remaining_sec !== undefined ? data.yt_cooldown_remaining_sec : data.youtube_cooldown_sec)) || 0;
          counts.active = Number(data && data.active_count) || 0;
          counts.paused = Number(data && data.paused_count) || 0;
          if (typeof (data && data.all_paused) === "boolean") allPaused = data.all_paused;
          counts.completed = Number(data && data.completed_count) || 0;
          renderPauseAllButton();
          counts.failed = Number(data && data.failed_count) || 0;
          counts.totalHistory = Number(data && data.total_history) || 0;
          renderActiveJobs();
          syncBadgesAndTaskbar();
          if (popOpen) renderQuickRecent();

          if (counts.completed > prevCompleted || (prevActive > 0 && counts.active < prevActive)) {
            onMediaAdded();
            refreshHistory();
          }
          schedulePoll();
        })
        .catch(function () {
          schedulePoll();
        });
    }

    function refreshHistory() {
      var offset = Math.max(0, (currentPage - 1) * pageSize);
      return window.VP_API.listDownloads({ status: "history", limit: pageSize, offset: offset, group_batches: true })
        .then(function (data) {
          historyJobs = Array.isArray(data && data.items) ? data.items : [];
          ytCooldownSec = Number(data && (data.yt_cooldown_remaining_sec !== undefined ? data.yt_cooldown_remaining_sec : data.youtube_cooldown_sec)) || 0;
          counts.active = Number(data && data.active_count) || 0;
          counts.completed = Number(data && data.completed_count) || 0;
          counts.failed = Number(data && data.failed_count) || 0;
          counts.totalHistory = Number(data && data.total_history) || 0;

          var newlyDone = false;
          historyJobs.forEach(function (j) {
            if (j.status === "done" && !knownDoneIds[j.id]) {
              if (Object.keys(knownDoneIds).length > 0) newlyDone = true;
              knownDoneIds[j.id] = true;
            }
          });
          renderHistory(false);
          syncBadgesAndTaskbar();
          if (popOpen) renderQuickRecent();
          if (newlyDone) onMediaAdded();
        })
        .catch(function () {});
    }

    function refresh() {
      return Promise.all([
        window.VP_API.listDownloads({ status: "active", limit: 50, offset: 0, group_batches: true }),
        window.VP_API.listDownloads({ status: "history", limit: pageSize, offset: Math.max(0, (currentPage - 1) * pageSize), group_batches: true }),
      ]).then(function (res) {
        var actData = res[0] || {};
        var hisData = res[1] || {};
        activeJobs = Array.isArray(actData.items) ? actData.items : [];
        if (Array.isArray(actData.batches)) batchGroups = actData.batches;
        historyJobs = Array.isArray(hisData.items) ? hisData.items : [];
        counts.active = Number(actData.active_count) || 0;
        counts.paused = Number(actData.paused_count) || 0;
        if (typeof actData.all_paused === "boolean") allPaused = actData.all_paused;
        counts.completed = Number(hisData.completed_count) || 0;
        renderPauseAllButton();
        counts.failed = Number(hisData.failed_count) || 0;
        counts.totalHistory = Number(hisData.total_history) || 0;

        historyJobs.forEach(function (j) {
          if (j.status === "done") knownDoneIds[j.id] = true;
        });

        renderActiveJobs();
        renderHistory(false);
        syncBadgesAndTaskbar();
        if (popOpen) renderQuickRecent();
        schedulePoll();
      }).catch(function () {});
    }

    function syncCollections(collections) {
      var list = Array.isArray(collections) ? collections : [];
      [popCol, tabCol].forEach(function (sel) {
        if (!sel) return;
        var prev = sel.value;
        sel.textContent = "";
        var defOpt = document.createElement("option");
        defOpt.value = "";
        defOpt.textContent = "다운로드 (기본)";
        sel.appendChild(defOpt);
        list.forEach(function (c) {
          if (c.name === "다운로드") return;
          var opt = document.createElement("option");
          opt.value = c.id;
          opt.textContent = c.name;
          sel.appendChild(opt);
        });
        if (prev) sel.value = prev;
      });
    }

    function syncQuotaText(text) {
      if (footerQuotaEl) footerQuotaEl.textContent = text || "";
    }

    function setUser(user) {
      userKey = (user && user.id) ? String(user.id) : "anon";
      currentPage = 1;
      knownDoneIds = {};
      lastHistorySig = "";
      loadUserPrefs();
      refreshCookiesStatus();
    }

    function clearSession() {
      clearTimeout(pollTimer);
      pollTimer = 0;
      activeJobs = [];
      historyJobs = [];
      counts = { active: 0, paused: 0, completed: 0, failed: 0, totalHistory: 0 };
      allPaused = false;
      pauseBusy = false;
      renderPauseAllButton();
      knownDoneIds = {};
      lastHistorySig = "";
      userKey = "anon";
      closePopover();
      renderActiveJobs();
      renderHistory(true);
      syncBadgesAndTaskbar();
      renderCookiesStatus({ has_cookies: false });
    }

    return {
      refresh: refresh,
      refreshCookiesStatus: refreshCookiesStatus,
      setUser: setUser,
      syncCollections: syncCollections,
      syncQuotaText: syncQuotaText,
      cancelJob: cancelJob,
      retryJob: retryJob,
      togglePauseAll: togglePauseAll,
      clearDone: function () {
        return window.VP_API.bulkDownloadAction("clear-done").then(function () { currentPage = 1; return refresh(); });
      },
      getHistoryViewMode: function () { return historyViewMode; },
      renderAll: function () { renderActiveJobs(); renderHistory(true); syncBadgesAndTaskbar(); },
      clearSession: clearSession,
      closePopover: closePopover,
    };
  }

  window.VP_DOWNLOADS = {
    createDownloader: createDownloader,
    detectUrlClient: detectUrlClient,
  };
})();

