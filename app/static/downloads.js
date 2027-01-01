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

  // Convert downloader errors into plain language. Raw messages may contain URLs or server details.
  function failureReason(job) {
    var raw = String((job && typeof job === "object" ? job.error_message : job) || "");
    var s = raw.toLowerCase();
    function has() {
      for (var i = 0; i < arguments.length; i++) {
        if (s.indexOf(arguments[i]) !== -1) return true;
      }
      return false;
    }
    if (raw.indexOf("인스타 로그인 쿠키가 필요해요") !== -1) {
      return raw;
    }
    if (has("다운로드 도구를 실행할 수 없어요")) {
      return "다운로드 도구를 실행할 수 없어요 (관리자 확인 필요)";
    }
    if (has("429", "too many requests", "rate limit", "rate-limit", "요청 제한", "속도 제한")) {
      return "YouTube 요청 제한 — 잠시 후 다시 시도해 주세요";
    }
    if (has("private video", "비공개")) return "비공개 영상";
    if (has("requested format", "no video formats", "format is not available", "format unavailable", "형식 없음")) return "형식 없음";
    if (has("too large", "max-filesize", "file size", "quota", "용량", "저장 공간", "no space left", "disk space")) return "용량 또는 저장 공간 제한";
    if (has("members-only", "members only")) return "채널 멤버 전용 영상";
    if (has("sign in", "login", "log in", "not a bot", "age-restricted", "로그인", "쿠키")) return "로그인이 필요하거나 접근이 제한된 영상";
    if (has("403", "forbidden")) return "사이트에서 다운로드를 거절했어요";
    if (has("unavailable", "has been removed", "deleted", "404", "삭제된")) return "영상을 찾을 수 없거나 삭제되었어요";
    if (has("timed out", "timeout", "connection", "network", "name resolution", "네트워크", "연결")) return "네트워크 연결 문제";
    if (has("unsupported url")) return "지원하지 않는 링크";
    if (has("볼트가 잠겨")) return "보관함이 잠겨 있어요";
    return "다운로드하지 못했어요 — 다시 시도해 주세요";
  }

  function countdownText(seconds) {
    var sec = Math.max(0, Math.ceil(seconds));
    if (sec >= 60) {
      var min = Math.floor(sec / 60);
      var rest = sec % 60;
      return min + "분 " + rest + "초";
    }
    return sec + "초";
  }

  function sleepRemaining(job) {
    var wake = job && job.wake_at ? Date.parse(job.wake_at) : NaN;
    if (!isNaN(wake)) return Math.max(0, Math.ceil((wake - Date.now()) / 1000));
    return 0;
  }

  function retryTerminal(status) {
    return ["done", "failed", "canceled", "skipped", "removed"].indexOf(status) !== -1;
  }

  // The cooldown is local to createDownloader(); callers pass it in. Referencing
  // that local here threw ReferenceError for sleeping jobs, leaving only the
  // queue count visible.
  function statusLabel(job, cooldownSec) {
    if (job.status === "queued") return "대기 중";
    if (job.status === "paused") return "일시정지";
    if (job.status === "sleeping") {
      if (job.pause_reason === "instagram_backoff" && job.error_message) return job.error_message;
      var remSec = sleepRemaining(job);
      if (!remSec && cooldownSec > 0) remSec = Math.ceil(cooldownSec);
      if (remSec > 0) return "YouTube가 잠시 막았어요, 약 " + countdownText(remSec) + " 뒤 다시 시도";
      return "YouTube가 잠시 막았어요, 곧 다시 시도";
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
    var popPreset = "best"; // v1.7.3: quick popup defaults to Best (best video + audio)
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
    var pauseSync = null;
    var pauseResyncNeeded = false;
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
          popPreset = btn.getAttribute("data-dl-preset") || "best";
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
      openPopBtn.dataset.downloadsReady = "1";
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
    function cookieSitesText(st) {
      var sites = (st && Array.isArray(st.sites)) ? st.sites : [];
      if (!sites.length) {
        return "암호화 보관 중 (" + Math.max(1, Math.round(((st && st.size_bytes) || 0) / 1024)) + " KB)";
      }
      var names = sites.map(function (x) { return x.site; }).join(", ");
      var expiries = sites.map(function (x) { return x.expires_at; }).filter(function (x) { return !!x; });
      var tail = "";
      if (expiries.length) {
        var soonest = Math.min.apply(null, expiries);
        var d = new Date(soonest * 1000);
        tail = " · " + d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0") + "까지";
        if (soonest * 1000 < Date.now()) tail = " · 만료됨";
      }
      return names + " 쿠키 저장됨" + tail;
    }

    function renderCookiesStatus(st) {
      if (!tabCookiesStatus) return;
      if (st && st.has_cookies) {
        tabCookiesStatus.textContent = cookieSitesText(st);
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
        var runCancel = function () {
          window.VP_API.bulkDownloadAction("cancel-active")
            .then(function () { showToast("진행 중인 다운로드를 모두 취소했습니다."); refresh(); })
            .catch(function (err) { showToast(err.message || "취소 실패", true); });
        };
        if (window.UIKit && typeof window.UIKit.confirmDialog === "function") {
          window.UIKit.confirmDialog({
            title: "진행 중인 다운로드 모두 취소",
            message: "진행 중이거나 대기 중인 모든 다운로드를 취소할까요?",
            confirmLabel: "모두 취소",
            danger: true,
            onConfirm: runCancel,
          });
        } else if (window.confirm("진행 중이거나 대기 중인 모든 다운로드를 취소할까요?")) {
          runCancel();
        }
      });
    }
    if (retryFailedBtn) {
      retryFailedBtn.addEventListener("click", function () {
        retryAllFailed(retryFailedBtn, "history");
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

    // v1.6.4: pasting a link into the Downloads box starts it right away with the
    // chosen (default 1080p) quality. Playlists and channels keep the manual start,
    // because they need the batch options before downloading.
    function pastedLinks(text) {
      return String(text || "").split(/\s+/).map(function (s) { return s.trim(); }).filter(function (s) {
        return /^https?:\/\//i.test(s);
      });
    }

    function startPastedLinks(urls) {
      if (tabUrl) tabUrl.value = urls.join("\n");
      updateUrlDetectBadge();
      var basePayload = {
        preset: tabPreset,
        collection_id: (tabCol && tabCol.value) ? tabCol.value : null,
      };
      var req = urls.length > 1
        ? window.VP_API.createDownloadBatch(Object.assign({ urls: urls }, basePayload))
        : window.VP_API.createDownload(Object.assign({ url: urls[0] }, basePayload));
      req.then(function (res) {
        if (tabUrl) tabUrl.value = "";
        updateUrlDetectBadge();
        var jobs = (res && res.jobs) || (res && res.job ? [res.job] : []);
        var skipped = res && res.skipped_count ? Number(res.skipped_count) : ((res && res.job && res.job.duplicate) ? 1 : 0);
        refresh();
        if (!jobs.length || skipped > 0) {
          showToast(skipped > 0 ? "이미 받았거나 대기 중인 같은 화질 링크라 건너뛰었어요." : "다운로드를 시작하지 못했어요.", skipped === 0);
          return;
        }
        showQualityToast(jobs, tabPreset);
      }).catch(function (err) { showToast((err && err.message) || "다운로드 시작 실패", true); });
    }

    function presetLabel(preset) {
      var btn = tabViewEl && tabViewEl.querySelector('[data-dl-preset="' + preset + '"]');
      return btn ? btn.textContent.trim() : preset;
    }

    // Toast with a "화질 변경" action, built on the shared ui-kit action toast.
    function showQualityToast(jobs, preset) {
      var msg = (jobs.length > 1 ? ("다운로드 " + jobs.length + "건을 시작했어요") : "다운로드를 시작했어요") +
        " · 화질 " + presetLabel(preset);
      if (!(window.UIKit && window.UIKit.showUndoToast)) {
        showToast(msg);
        return;
      }
      window.UIKit.showUndoToast({
        message: msg,
        undoLabel: "화질 변경",
        durationMs: 6000,
        onUndo: function () { openQualityPicker(jobs); },
      });
    }

    var qualityPop = null;
    function closeQualityPicker() {
      if (qualityPop && qualityPop.parentNode) qualityPop.parentNode.removeChild(qualityPop);
      qualityPop = null;
    }

    function openQualityPicker(jobs) {
      closeQualityPicker();
      var layer = document.createElement("div");
      layer.className = "uk-modal-layer";
      var pop = document.createElement("div");
      pop.className = "uk-popover-dialog dl-quality-pop";
      pop.setAttribute("role", "dialog");
      pop.setAttribute("aria-label", "화질 변경");
      pop.setAttribute("data-testid", "download-quality-popover");
      var title = document.createElement("div");
      title.className = "uk-popover-title";
      title.textContent = "화질 변경";
      pop.appendChild(title);
      var sub = document.createElement("div");
      sub.className = "uk-popover-sub";
      sub.textContent = "고른 화질로 다시 받아요. 먼저 시작한 다운로드는 취소돼요.";
      pop.appendChild(sub);
      var actions = document.createElement("div");
      actions.className = "uk-popover-actions";
      ["best", "1080p", "720p", "480p", "mp3"].forEach(function (preset) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "uk-btn uk-btn-sm";
        b.textContent = presetLabel(preset);
        b.setAttribute("data-testid", "download-quality-" + preset);
        b.addEventListener("click", function () {
          closeQualityPicker();
          restartJobsWithPreset(jobs, preset);
        });
        actions.appendChild(b);
      });
      pop.appendChild(actions);
      layer.appendChild(pop);
      layer.addEventListener("pointerdown", function (ev) {
        if (ev.target === layer) closeQualityPicker();
      });
      layer.addEventListener("keydown", function (ev) {
        if (ev.key === "Escape") { ev.stopPropagation(); closeQualityPicker(); }
      });
      document.body.appendChild(layer);
      qualityPop = layer;
      pop.querySelector("button").focus();
    }

    function restartJobsWithPreset(jobs, preset) {
      var chain = Promise.resolve();
      jobs.forEach(function (job) {
        chain = chain.then(function () {
          var cancel = job.status === "done" ? Promise.resolve() : window.VP_API.cancelDownload(job.id).catch(function () {});
          return cancel.then(function () {
            return window.VP_API.createDownload({ url: job.url, preset: preset });
          });
        });
      });
      chain.then(function () {
        showToast("화질을 " + presetLabel(preset) + "(으)로 바꿔 다시 받기 시작했어요.");
        refresh();
      }).catch(function (err) { showToast((err && err.message) || "화질 변경 실패", true); });
    }

    if (tabUrl) {
      tabUrl.addEventListener("paste", function (ev) {
        var text = "";
        try { text = (ev.clipboardData && ev.clipboardData.getData("text/plain")) || ""; } catch (_e) { text = ""; }
        var urls = pastedLinks(text);
        if (!urls.length) return;
        var info = detectUrlClient(urls.join("\n"));
        if (urls.length === 1 && (info.kind === "playlist" || info.kind === "channel")) return;
        ev.preventDefault();
        startPastedLinks(urls);
      });
    }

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

    // Lists and pushed events may have been captured before a pause or resume.
    // When they disagree with the UI, ask the server for its current state.
    function syncPauseState() {
      if (pauseBusy) {
        pauseResyncNeeded = true;
        return;
      }
      if (pauseSync) return;
      var session = retrySession;
      var token = { updated: false, latest: null };
      pauseSync = token;
      window.VP_API.listDownloads({ status: "active", limit: 1 })
        .then(function (data) {
          if (session !== retrySession || pauseSync !== token || pauseBusy) return;
          if (data && typeof data.all_paused === "boolean") {
            allPaused = data.all_paused;
            renderPauseAllButton();
            syncBadgesAndTaskbar();
          }
        })
        .catch(function () {})
        .finally(function () {
          if (pauseSync !== token) return;
          pauseSync = null;
          if (session !== retrySession) return;
          var changedMeanwhile = token.updated && token.latest !== allPaused;
          if (changedMeanwhile || pauseResyncNeeded) {
            pauseResyncNeeded = false;
            syncPauseState();
          }
        });
    }

    function receiveAllPaused(value) {
      if (typeof value !== "boolean") return;
      if (pauseBusy) {
        if (value !== allPaused) pauseResyncNeeded = true;
        return;
      }
      if (pauseSync) {
        pauseSync.updated = true;
        pauseSync.latest = value;
        return;
      }
      if (value !== allPaused) syncPauseState();
    }

    function togglePauseAll() {
      if (pauseBusy) return Promise.resolve();
      var targetPause = !allPaused;
      pauseBusy = true;
      pauseSync = null;
      pauseResyncNeeded = false;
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
          pauseResyncNeeded = true;
          showToast((err && err.message) || "일시정지 상태 변경 실패", true);
        })
        .finally(function () {
          pauseBusy = false;
          renderPauseAllButton();
          syncBadgesAndTaskbar();
          if (pauseResyncNeeded) {
            pauseResyncNeeded = false;
            syncPauseState();
          }
        });
    }

    if (pauseAllBtn) {
      pauseAllBtn.addEventListener("click", function () { togglePauseAll(); });
      var resumeBannerBtn = document.getElementById("dlAllPausedResumeBtn");
      if (resumeBannerBtn) resumeBannerBtn.addEventListener("click", function () { if (allPaused) togglePauseAll(); });
    }

    // --- Retry feedback -------------------------------------------------------
    // Global and per-job retries create new server jobs. Keep each original row
    // connected to its latest attempt so the user sees progress in one place.
    var retryIndex = {};
    var retryRecords = [];
    var retryGroup = [];
    var retrySubmitting = false;
    // SSE can announce a retry before the HTTP response maps it to the original row.
    var retrySubmission = null;
    var retrySubmitKey = "";
    var retrySession = 0;
    var retryPollTimer = 0;
    var retryPollBusy = false;
    var countdownTimer = 0;
    var retryAnchor = { kind: "history", batchId: "" };
    var retryPanel = null;
    var retryPanelClosed = false;
    var retryNotice = "";
    var listGeneration = 0;

    // Shared aliases fix older batch actions that called undefined helpers.
    function toast(message, isError) { showToast(message, !!isError); }
    function refreshAll() { return refresh(); }

    function knownDownloadJobs() {
      var jobs = activeJobs.concat(historyJobs, activityJobs || []);
      Object.keys(expandedBatches).forEach(function (bid) {
        var st = expandedBatches[bid];
        if (st && st.data && Array.isArray(st.data.items)) jobs = jobs.concat(st.data.items);
      });
      retryRecords.forEach(function (rec) { jobs.push(rec.current); });
      return jobs;
    }

    function findDownloadJob(id) {
      if (retryIndex[id]) return retryIndex[id].current;
      var jobs = knownDownloadJobs();
      for (var i = 0; i < jobs.length; i++) {
        if (String(jobs[i].id) === String(id)) return jobs[i];
      }
      return null;
    }

    function recordRetrySubmissionEvent(ev) {
      var sub = retrySubmission;
      if (!sub || (ev.type !== "download_changed" && ev.type !== "download_removed")) return;
      var id = String(ev.entity_id);
      sub.events.set(id, ev);
      if (ev.job && !sub.known.has(id) && sub.urls.has(String(ev.job.url || ""))) {
        sub.unlinked.add(id);
      }
    }

    function awaitingRetryResponse(job) {
      return !!(retrySubmission && job && retrySubmission.unlinked.has(String(job.id)));
    }

    function displayRetryJob(job) {
      var rec = job && retryIndex[job.id];
      if (!rec) return job;
      var cur = Object.assign({}, rec.current);
      var title = String(cur.title || "");
      if (!title || /^https?:\/\//i.test(title)) cur.title = rec.title || title;
      cur._retried = true;
      cur._retryPending = !!rec.pending;
      return cur;
    }

    function statusTextForRetry(job) {
      if (job._retried && job.status === "failed") return "다시 실패";
      if (job.status === "skipped") return "이미 보관함에 있음";
      if (job.status === "removed") return "목록에서 삭제됨";
      var label = statusLabel(job, ytCooldownSec);
      if (job.status === "downloading") {
        label += " · " + Math.max(0, Math.min(100, Math.round(job.progress_pct || 0))) + "%";
      }
      return label;
    }

    function anchorVisible(rec) {
      var anchor = rec.anchor;
      if (!anchor) return false;
      for (var i = 0; i < historyJobs.length; i++) {
        if (String(historyJobs[i].id) === anchor && !isPendingHidden(historyJobs[i])) return true;
      }
      var bids = Object.keys(expandedBatches);
      for (var b = 0; b < bids.length; b++) {
        var st = expandedBatches[bids[b]];
        if (!st || !st.open || !st.data || !Array.isArray(st.data.items)) continue;
        if (st.data.items.some(function (j) { return String(j.id) === anchor && !isPendingHidden(j); })) return true;
      }
      return false;
    }

    // Render only one representation of a retry chain in the main download lists.
    function filterRetryDuplicates(jobs, location) {
      if (!retryRecords.length) return jobs;
      var seen = new Set();
      return jobs.filter(function (job) {
        if (awaitingRetryResponse(job)) return false;
        var rec = retryIndex[job.id];
        if (!rec) return true;
        var anchored = anchorVisible(rec);
        var keep;
        if (anchored) keep = String(job.id) === rec.anchor;
        else if (retryGroup.indexOf(rec) !== -1 && !retryPanelClosed) keep = false;
        else keep = String(job.id) === String(rec.current.id);
        if (!keep) return false;
        if (location !== "batch") {
          if (seen.has(rec)) return false;
          seen.add(rec);
        }
        return true;
      });
    }

    function retryCounts(group) {
      var out = { active: 0, done: 0, failed: 0, canceled: 0, paused: 0 };
      group.forEach(function (rec) {
        var st = rec.current.status;
        if (rec.pending) out.active++;
        else if (st === "done" || st === "skipped") out.done++;
        else if (st === "failed") out.failed++;
        else if (st === "canceled" || st === "removed") out.canceled++;
        else {
          out.active++;
          if (st === "paused") out.paused++;
        }
      });
      return out;
    }

    function groupedFailureReasons(group) {
      var reasons = {};
      group.forEach(function (rec) {
        if (rec.current.status !== "failed") return;
        var reason = failureReason(rec.current);
        reasons[reason] = (reasons[reason] || 0) + 1;
      });
      return Object.keys(reasons).map(function (reason) {
        return reasons[reason] > 1 ? reason + " (" + reasons[reason] + "개)" : reason;
      }).join(", ");
    }

    function retrySummaryText() {
      var c = retryCounts(retryGroup);
      var parts = [
        "다시 시도 중 " + c.active,
        "완료 " + c.done,
        "실패 " + c.failed
      ];
      if (c.paused) parts.push("일시정지 " + c.paused);
      if (c.canceled) parts.push("취소 " + c.canceled);
      return parts.join(" · ");
    }

    function retryResultText(group) {
      var c = retryCounts(group);
      var text = c.done + "개 완료, " + c.failed + "개 다시 실패";
      if (c.canceled) text += ", " + c.canceled + "개 취소";
      if (c.failed) text += " — 이유: " + groupedFailureReasons(group);
      return text;
    }

    function retryOperationActive() {
      return retrySubmitting || (retryGroup.length > 0 && retryCounts(retryGroup).active > 0);
    }

    function retryKeyBusy(key) {
      if (retrySubmitting && retrySubmitKey === key) return true;
      if (key === "global") {
        return retryGroup.some(function (r) { return r.pending || !retryTerminal(r.current.status); });
      }
      var rec = retryIndex[key];
      return !!(rec && (rec.pending || !retryTerminal(rec.current.status)));
    }

    function markRetryButton(btn, key, idleText) {
      btn.setAttribute("data-dl-retry-key", key);
      var busy = retryKeyBusy(key);
      btn.disabled = busy || retrySubmitting;
      btn.setAttribute("aria-busy", busy ? "true" : "false");
      btn.textContent = busy ? "다시 시도 중…" : idleText;
      return btn;
    }

    function retryElement(tag, cls, text) {
      var node = document.createElement(tag);
      if (cls) node.className = cls;
      if (text !== undefined) node.textContent = text;
      return node;
    }

    function ensureRetryPanel() {
      if (retryPanel) return retryPanel;
      retryPanel = retryElement("section", "uk-retry-panel");
      retryPanel.id = "dlRetryPanel";
      retryPanel.setAttribute("data-testid", "dl-retry-panel");
      retryPanel.setAttribute("aria-label", "다시 시도한 다운로드");
      var head = retryElement("div", "uk-retry-head");
      var summary = retryElement("div", "uk-retry-summary");
      summary.setAttribute("data-testid", "dl-retry-summary");
      summary.setAttribute("role", "status");
      summary.setAttribute("aria-live", "polite");
      head.appendChild(summary);
      var close = retryElement("button", "uk-btn uk-btn-ghost uk-btn-xs", "닫기");
      close.type = "button";
      close.setAttribute("data-testid", "dl-retry-close");
      close.hidden = true;
      close.addEventListener("click", function () {
        retryPanelClosed = true;
        renderAll();
      });
      head.appendChild(close);
      retryPanel.appendChild(head);
      retryPanel.appendChild(retryElement("div", "uk-retry-detail"));
      retryPanel.appendChild(retryElement("div", "dl-job-list uk-retry-extra"));
      return retryPanel;
    }

    function renderRetryPanel() {
      if (retryFailedBtn) {
        markRetryButton(retryFailedBtn, "global", "실패 재시도");
        if (retryKeyBusy("global")) retryFailedBtn.hidden = false;
      }
      if (!retryGroup.length || retryPanelClosed) {
        if (retryPanel) retryPanel.hidden = true;
        return;
      }
      var panel = ensureRetryPanel();
      var parent = null;
      var before = null;
      if (retryAnchor.kind === "batch" && batchListEl) {
        var cards = batchListEl.querySelectorAll("[data-batch-id]");
        for (var i = 0; i < cards.length; i++) {
          if (cards[i].getAttribute("data-batch-id") === String(retryAnchor.batchId)) {
            parent = cards[i];
            before = parent.querySelector(".dl-batch-progress");
            break;
          }
        }
      }
      if (!parent && retryAnchor.kind === "activity") {
        var globalControls = document.getElementById("dlGlobalControls");
        if (globalControls) {
          parent = globalControls.parentNode;
          before = globalControls.nextSibling;
          if (before === panel) before = panel.nextSibling;
        }
      }
      if (!parent && doneSection) {
        parent = doneSection;
        doneSection.hidden = false;
        before = doneListEl;
      }
      if (parent && (panel.parentNode !== parent || panel.nextSibling !== before)) {
        parent.insertBefore(panel, before);
      }
      panel.hidden = false;
      var active = retryOperationActive();
      var summary = panel.querySelector(".uk-retry-summary");
      var text = (active ? "" : "다시 시도 결과 · ") + retrySummaryText();
      if (summary.textContent !== text) summary.textContent = text;
      var detail = panel.querySelector(".uk-retry-detail");
      var reasons = groupedFailureReasons(retryGroup);
      var details = [reasons ? "이유: " + reasons : "", retryNotice].filter(Boolean).join(" · ");
      if (detail.textContent !== details) detail.textContent = details;
      detail.hidden = !details;
      panel.querySelector('[data-testid="dl-retry-close"]').hidden = active;

      var extra = panel.querySelector(".uk-retry-extra");
      var extras = retryGroup.filter(function (rec) { return !anchorVisible(rec); });
      var signature = extras.map(function (rec) { return retrySignature(rec.current) + rec.pending; }).join("|");
      if (extra.getAttribute("data-signature") !== signature || extra.childNodes.length !== Math.min(extras.length, 50)) {
        extra.textContent = "";
        extras.slice(0, 50).forEach(function (rec) {
          // Build from the current job; displayRetryJob resolves the same record.
          extra.appendChild(buildJobRow(retryIndex[rec.anchor] ? lookupAnchorJob(rec) : rec.current));
        });
        extra.setAttribute("data-signature", signature);
      }
      extra.hidden = !extras.length;
    }

    function lookupAnchorJob(rec) {
      return Object.assign({}, rec.current, { id: rec.anchor });
    }

    function retrySignature(job) {
      if (!job) return "";
      return [job.id, job.status, Math.round(job.progress_pct || 0), job.error_message || "",
        job.title || "", job.wake_at || "", job.speed_text || ""].join(":");
    }

    function retryRenderSignature() {
      if (!retryRecords.length) return "";
      return retryRecords.map(function (rec) {
        return rec.anchor + ">" + retrySignature(rec.current) + ":" + !!rec.pending;
      }).join("|") + ":" + retrySubmitting + ":" + retryPanelClosed;
    }

    function optimisticRetryJob(original) {
      return Object.assign({}, original, {
        status: "queued",
        progress_pct: 0,
        error_message: "",
        speed_text: "",
        eta_text: "",
        wake_at: null,
        pause_reason: null
      });
    }

    function retryAllFailed(button, source) {
      var unique = {};
      var candidates = [];
      knownDownloadJobs().forEach(function (job) {
        var current = retryIndex[job.id] ? retryIndex[job.id].current : job;
        if (current.status !== "failed" || !current.id || unique[current.id]) return;
        unique[current.id] = true;
        candidates.push(current);
      });
      // The server retries the newest 20 failed records. Do not promise more.
      candidates.sort(function (a, b) {
        return String(b.created_at || "").localeCompare(String(a.created_at || ""));
      });
      candidates = candidates.slice(0, 20);
      return beginRetry({
        kind: "global",
        key: "global",
        button: button || retryFailedBtn,
        candidates: candidates,
        totalHint: candidates.length || Math.min(20, counts.failed || 0),
        source: source || "history",
        request: function () { return window.VP_API.bulkDownloadAction("retry-failed"); }
      });
    }

    function retryDownloadBatch(batch, button) {
      var st = expandedBatches[batch.id] || { open: false, status: "all", page: 1, data: null };
      expandedBatches[batch.id] = st;
      var candidates = st.data && Array.isArray(st.data.items)
        ? st.data.items.filter(function (j) { return j.status === "failed" || j.status === "canceled"; })
        : [];
      st.status = "all";
      return beginRetry({
        kind: "batch",
        key: "batch:" + batch.id,
        batchId: batch.id,
        button: button,
        candidates: candidates,
        totalHint: Number(batch.failed || 0) + Number(batch.canceled || 0),
        source: "batch",
        request: function () { return window.VP_API.retryFailedDownloadBatch(batch.id); }
      });
    }

    function retryJob(id) {
      var job = findDownloadJob(id);
      if (!job) job = { id: id, status: "failed", title: "" };
      var source = "history";
      if (job.batch_id && expandedBatches[job.batch_id] && expandedBatches[job.batch_id].open) source = "batch";
      var activity = document.getElementById("activityPopover");
      if (activity && !activity.hidden) source = "activity";
      return beginRetry({
        kind: "job",
        key: String(job.id),
        batchId: job.batch_id,
        candidates: [job],
        totalHint: 1,
        source: source,
        request: function () { return window.VP_API.retryDownload(job.id); }
      });
    }

    function beginRetry(action) {
      if (retrySubmitting) return Promise.resolve();
      if (action.kind === "job") {
        var existing = retryIndex[action.key];
        if (existing && !retryTerminal(existing.current.status)) return Promise.resolve();
      }
      var session = retrySession;
      var previousGroup = retryGroup.slice();
      var previousClosed = retryPanelClosed;
      var previousAnchor = retryAnchor;
      var previousNotice = retryNotice;
      var snapshots = [];
      var created = [];

      retrySubmitting = true;
      retryCompletionSent = false;
      retrySubmitKey = action.key;
      retryPanelClosed = false;
      retryNotice = "";
      retryAnchor = { kind: action.source, batchId: action.batchId };
      listGeneration++;

      if (action.button) {
        action.button.disabled = true;
        action.button.setAttribute("aria-busy", "true");
        action.button.textContent = "다시 시도 중…";
      }

      var optimistic = [];
      action.candidates.forEach(function (original) {
        var rec = retryIndex[original.id];
        if (rec) {
          snapshots.push({ rec: rec, current: rec.current, pending: rec.pending });
        } else {
          rec = {
            anchor: String(original.id),
            title: original.title && !/^https?:/i.test(original.title) ? original.title : readableDownloadTitle(original),
            current: original,
            pending: true,
            ids: [String(original.id)]
          };
          retryRecords.push(rec);
          retryIndex[rec.anchor] = rec;
          created.push(rec);
        }
        rec.current = optimisticRetryJob(original);
        rec.pending = true;
        rec.batchRetry = action.kind === "batch" ? String(action.batchId) : "";
        rec.requestTarget = String(original.id);
        optimistic.push(rec);
      });

      var retained = previousGroup.filter(function (rec) {
        return optimistic.indexOf(rec) === -1 && (rec.pending || !retryTerminal(rec.current.status));
      });
      retryGroup = retained.concat(optimistic);

      var n = action.totalHint || optimistic.length;
      showToast(n > 0 ? "실패 " + n + "개를 다시 시도해요" : "실패한 다운로드를 다시 시도해요", false, "download-retry");
      renderAll();

      function removeRecord(rec) {
        retryRecords = retryRecords.filter(function (r) { return r !== rec; });
        retryGroup = retryGroup.filter(function (r) { return r !== rec; });
        rec.ids.forEach(function (id) {
          if (retryIndex[id] === rec) delete retryIndex[id];
        });
      }

      function restoreRecord(rec) {
        var snap = snapshots.filter(function (s) { return s.rec === rec; })[0];
        if (snap) {
          rec.current = snap.current;
          rec.pending = snap.pending;
        } else if (created.indexOf(rec) !== -1) {
          removeRecord(rec);
        }
      }

      var known = new Set();
      knownDownloadJobs().forEach(function (job) { if (job && job.id) known.add(String(job.id)); });
      var urls = new Set();
      if (action.kind !== "batch") {
        optimistic.forEach(function (rec) {
          if (rec.current.url) urls.add(String(rec.current.url));
          rec.ids.forEach(function (id) { known.add(String(id)); });
        });
      }
      var submission = { events: new Map(), known: known, urls: urls, unlinked: new Set() };
      retrySubmission = submission;

      var requestAccepted = false;
      return Promise.resolve()
        .then(action.request)
        .then(function (response) {
          requestAccepted = true;
          return response;
        })
        .then(function (response) {
          if (session !== retrySession) return;
          response = response || {};
          var jobs = Array.isArray(response.jobs) ? response.jobs : (response.job ? [response.job] : []);
          var matched = [];
          var accepted = [];
          var byReturnedId = {};

          jobs.forEach(function (job) {
            var sourceId = String(action.kind === "batch" ? job.id : (job.retry_of || (action.kind === "job" ? action.key : "")));
            var rec = retryIndex[sourceId];
            var returnedId = String(job.id || "");
            if (returnedId && byReturnedId[returnedId]) {
              var same = byReturnedId[returnedId];
              if (rec && rec !== same) {
                // Two old failures can resolve to the same replacement through server deduplication.
                rec.ids.forEach(function (id) {
                  retryIndex[id] = same;
                  if (same.ids.indexOf(id) === -1) same.ids.push(id);
                });
                retryRecords = retryRecords.filter(function (r) { return r !== rec; });
                retryGroup = retryGroup.filter(function (r) { return r !== rec; });
                matched.push(rec);
              }
              return;
            }
            if (!rec) {
              rec = {
                anchor: sourceId || returnedId,
                title: job.title && !/^https?:/i.test(job.title) ? String(job.title) : readableDownloadTitle(job),
                current: job,
                pending: false,
                ids: []
              };
              retryRecords.push(rec);
              if (rec.anchor) {
                rec.ids.push(rec.anchor);
                retryIndex[rec.anchor] = rec;
              }
            }
            rec.current = job;
            rec.pending = false;
            rec.batchRetry = action.kind === "batch" ? String(action.batchId) : "";
            if (returnedId) {
              if (rec.ids.indexOf(returnedId) === -1) rec.ids.push(returnedId);
              retryIndex[returnedId] = rec;
              byReturnedId[returnedId] = rec;
            }
            matched.push(rec);
            accepted.push(rec);
          });

          optimistic.forEach(function (rec) {
            if (matched.indexOf(rec) === -1) restoreRecord(rec);
          });
          retryGroup = retained.concat(accepted.filter(function (rec) { return retained.indexOf(rec) === -1; }));
          // The HTTP response may be a snapshot taken before newer pushed progress.
          accepted.forEach(function (rec) {
            var ev = submission.events.get(String(rec.current.id));
            if (!ev || rec.pending) return;
            if (!ev.job) {
              rec.current = Object.assign({}, rec.current, { status: "removed" });
            } else {
              var pushed = String(ev.job.updated_at || "");
              var returned = String(rec.current.updated_at || "");
              if (!pushed || !returned || pushed >= returned) rec.current = ev.job;
            }
          });
          retrySubmission = null;
          retrySubmitting = false;
          retrySubmitKey = "";

          var errors = Array.isArray(response.errors) ? response.errors : [];
          if (errors.length) {
            retryNotice = "일부 항목은 다시 시작하지 못했어요 — " + retryRequestError({ message: errors[0] });
          }
          if (!jobs.length) {
            if (!retained.length) retryPanelClosed = true;
            showToast(retryNotice || "다시 시도할 항목이 없어요", !!errors.length, "download-retry");
          } else if (accepted.length !== n) {
            showToast("실패 " + accepted.length + "개를 다시 시도해요", false, "download-retry");
          }

          if (allPaused && jobs.length) {
            retryNotice = [retryNotice, "전체 일시정지 중이에요. 전체 재개를 누르면 시작해요."].filter(Boolean).join(" · ");
          }
          if (action.kind === "batch") loadBatchPage(action.batchId);
          listGeneration++;
          renderAll();
          syncBadgesAndTaskbar();
          schedulePoll();
          refresh();
          startRetryPolling();
        })
        .catch(function (err) {
          if (session !== retrySession) return;
          retrySubmission = null;
          if (requestAccepted) {
            // A rendering error after acceptance must not pretend the server rejected the retry.
            throw err;
          }
          optimistic.forEach(restoreRecord);
          retryGroup = previousGroup;
          retryPanelClosed = previousClosed;
          retryAnchor = previousAnchor;
          retryNotice = previousNotice;
          retrySubmitting = false;
          retrySubmitKey = "";
          showToast("다시 시도하지 못했어요 — " + retryRequestError(err), true, "download-retry");
          renderAll();
          syncBadgesAndTaskbar();
          refresh();
          startRetryPolling();
        });
    }

    function retryRequestError(err) {
      var msg = err && typeof err.message === "string" ? err.message : "";
      var reason = failureReason(msg);
      if (/용량|저장 공간 제한/.test(reason) && msg) return reason;
      if (/네트워크/.test(reason) || /failed to fetch|networkerror/i.test(msg)) return "네트워크 연결 문제";
      if (err && err.status === 409) return "이미 진행 중인 다운로드예요";
      if (err && err.status === 404) return "다운로드 항목을 찾을 수 없어요";
      if (reason.indexOf("다운로드하지 못했어요") === 0) return "잠시 후 다시 눌러 주세요";
      return reason;
    }

    function pushEnabled() {
      return !!(window.VP_EVENTS && window.VP_EVENTS.isEnabled());
    }

    function startRetryPolling() {
      clearTimeout(retryPollTimer);
      retryPollTimer = 0;
      if (!retryGroup.length || retrySubmitting) return;
      if (!retryOperationActive()) {
        finishRetry();
        return;
      }
      if (pushEnabled() || document.hidden) return;
      retryPollTimer = window.setTimeout(pollRetries, 700);
    }

    function pollRetries() {
      retryPollTimer = 0;
      if (retryPollBusy) return Promise.resolve();
      if (!retryGroup.length || retrySubmitting) return Promise.resolve();
      var session = retrySession;
      var tracked = retryGroup.filter(function (rec) { return rec.current.id && !retryTerminal(rec.current.status); });
      var snapshot = tracked.map(function (rec) { return String(rec.current.id); });
      if (!snapshot.length) {
        finishRetry();
        return Promise.resolve();
      }
      retryPollBusy = true;
      return window.VP_API.downloadRetryStatus(snapshot)
        .then(function (data) {
          if (session !== retrySession) return;
          var byId = {};
          (data.jobs || []).forEach(function (job) { byId[String(job.id)] = job; });
          var changedTerminal = false;
          tracked.forEach(function (rec, i) {
            var id = snapshot[i];
            if (rec.pending || String(rec.current.id) !== id) return;
            var next = byId[id] || Object.assign({}, rec.current, { status: "removed" });
            if (next.status !== rec.current.status && retryTerminal(next.status)) changedTerminal = true;
            rec.current = next;
          });
          retryPanelError = false;
          retryConnectionError(false);
          renderAll();
          syncBadgesAndTaskbar();
          if (changedTerminal && !pushEnabled()) refresh();
        })
        .catch(function () {
          if (session === retrySession) retryConnectionError(true);
        })
        .finally(function () {
          retryPollBusy = false;
          if (session !== retrySession) {
            if (retryOperationActive()) startRetryPolling();
            return;
          }
          if (retrySubmitting) return;
          if (retryOperationActive()) {
            clearTimeout(retryPollTimer);
            if (!pushEnabled() && !document.hidden) retryPollTimer = window.setTimeout(pollRetries, 1000);
          } else {
            finishRetry();
          }
        });
    }

    var retryPanelError = false;
    var retryCompletionSent = true;

    function retryConnectionError(failed) {
      retryPanelError = failed;
      var msg = "연결이 잠시 끊겼어요. 상태를 자동으로 다시 확인해요.";
      if (failed && retryNotice.indexOf(msg) === -1) retryNotice = [retryNotice, msg].filter(Boolean).join(" · ");
      if (!failed) retryNotice = retryNotice.split(" · ").filter(function (p) { return p && p !== msg; }).join(" · ");
      renderRetryPanel();
    }

    function finishRetry() {
      if (!retryGroup.length || retrySubmitting || retryCompletionSent || retryOperationActive()) return;
      retryCompletionSent = true;
      clearTimeout(retryPollTimer);
      retryPollTimer = 0;
      var c = retryCounts(retryGroup);
      showToast(retryResultText(retryGroup), c.failed > 0 && c.done === 0, "download-retry");
      renderAll();
      Object.keys(expandedBatches).forEach(function (bid) {
        if (expandedBatches[bid].open) loadBatchPage(bid);
      });
    }

    function syncTrackedDownloads() {
      if (!retryRecords.length) return;
      var lists = [activeJobs, historyJobs];
      lists.forEach(function (list) {
        list.forEach(function (job) {
          var rec = retryIndex[job.id];
          if (!rec || rec.pending || String(rec.current.id) !== String(job.id)) return;
          // The dedicated retry poll owns active retries; later list updates keep finished rows current.
          if (retryGroup.indexOf(rec) === -1 || !retryOperationActive()) rec.current = job;
        });
      });
    }

    function forgetRetryJob(id) {
      var rec = retryIndex[id];
      if (!rec) return;
      retryRecords = retryRecords.filter(function (r) { return r !== rec; });
      retryGroup = retryGroup.filter(function (r) { return r !== rec; });
      rec.ids.forEach(function (key) {
        if (retryIndex[key] === rec) delete retryIndex[key];
      });
    }

    function resetRetries() {
      retrySession++;
      retrySubmission = null;
      clearTimeout(retryPollTimer);
      clearInterval(countdownTimer);
      retryPollTimer = 0;
      countdownTimer = 0;
      retryIndex = {};
      retryRecords = [];
      retryGroup = [];
      retrySubmitting = false;
      retrySubmitKey = "";
      retryNotice = "";
      retryCompletionSent = true;
      listGeneration++;
      if (retryPanel) retryPanel.hidden = true;
    }

    function tickCountdowns() {
      var nodes = document.querySelectorAll("[data-dl-countdown]");
      if (!nodes.length) {
        clearInterval(countdownTimer);
        countdownTimer = 0;
        return;
      }
      Array.prototype.forEach.call(nodes, function (node) {
        var wake = Number(node.getAttribute("data-dl-countdown"));
        var remaining = Math.max(0, Math.ceil((wake - Date.now()) / 1000));
        var who = node.getAttribute("data-dl-countdown-who") || "YouTube가 잠시 막았어요";
        var text = remaining > 0
          ? who + ", 약 " + countdownText(remaining) + " 뒤 다시 시도"
          : who + ", 곧 다시 시도";
        if (node.textContent !== text) node.textContent = text;
      });
    }

    function makeCountdown(job) {
      var node = document.createElement("div");
      node.className = "uk-dl-waiting";
      var wake = job.wake_at ? Date.parse(job.wake_at) : NaN;
      if (isNaN(wake)) wake = Date.now() + Math.max(0, ytCooldownSec) * 1000;
      node.setAttribute("data-dl-countdown", String(wake));
      var rem = Math.max(0, Math.ceil((wake - Date.now()) / 1000));
      node.setAttribute("data-dl-countdown-who", job.pause_reason === "instagram_backoff" ? "인스타그램이 잠시 요청을 제한했어요" : "YouTube가 잠시 막았어요");
      var igSleep = job.pause_reason === "instagram_backoff";
      var who = igSleep ? "인스타그램이 잠시 요청을 제한했어요" : "YouTube가 잠시 막았어요";
      node.textContent = rem > 0
        ? who + ", 약 " + countdownText(rem) + " 뒤 다시 시도"
        : who + ", 곧 다시 시도";
      if (!countdownTimer) countdownTimer = window.setInterval(tickCountdowns, 1000);
      return node;
    }

    document.addEventListener("visibilitychange", function () {
      if (pushEnabled()) return;
      if (!document.hidden && userKey !== "anon") {
        if (retryOperationActive() && !retrySubmitting) pollRetries();
        if (counts.active > 0 || activityOpen) refresh();
        if (activityOpen) schedulePoll();
      }
    });
    // --- End retry feedback ---------------------------------------------------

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

    function getBatchState(batchId) {
      var key = String(batchId);
      if (!expandedBatches[key]) {
        expandedBatches[key] = { open: false, status: "all", page: 1, data: null };
      }
      return expandedBatches[key];
    }

    function loadBatchPage(batchId, force) {
      var st = expandedBatches[batchId];
      if (!st || !st.open) return;
      if (st.loading && !force) return;
      var limit = 50;
      var offset = Math.max(0, (st.page - 1) * limit);
      var token = (st.requestToken || 0) + 1;
      var session = retrySession;
      st.requestToken = token;
      st.loading = true;
      st.error = "";
      st.pendingDeltas = [];

      function current() {
        return session === retrySession && st.requestToken === token && expandedBatches[batchId] === st;
      }
      var timer = setTimeout(function () {
        if (!current()) return;
        st.requestToken++;
        st.loading = false;
        st.error = "하위 영상 목록을 불러오는 데 시간이 너무 오래 걸립니다.";
        renderBatches();
      }, 20000);

      Promise.resolve().then(function () {
        return window.VP_API.listDownloadBatchJobs(batchId, {
          status: st.status || "all",
          limit: limit,
          offset: offset,
        });
      }).then(function (data) {
        if (!current()) return;
        if (!data || !Array.isArray(data.items)) throw new Error("Invalid batch response");
        var children = data.items.slice();
        var total = Number(data.total) || 0;
        (st.pendingDeltas || []).forEach(function (ev) {
          var job = ev.job;
          var index = children.findIndex(function (j) { return String(j.id) === String(ev.entity_id); });
          var filter = st.status || "all";
          var matches = !!job && (filter === "all" ||
            (filter === "active" && ["queued","paused","sleeping","downloading","ingesting"].indexOf(job.status) !== -1) ||
            job.status === filter);
          if (index >= 0 && matches) children[index] = job;
          else if (index >= 0) { children.splice(index, 1); total = Math.max(0, total - 1); }
          else if (matches && st.page === 1 && children.length < limit) { children.push(job); total++; }
        });
        st.pendingDeltas = [];
        st.data = Object.assign({}, data, { items: children, total: total });
        st.error = "";
      }).catch(function () {
        if (!current()) return;
        st.error = "하위 영상 목록을 불러오지 못했습니다.";
      }).finally(function () {
        clearTimeout(timer);
        if (current()) {
          st.loading = false;
          renderBatches();
        }
      });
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
      var existingCards = new Map();
      Array.prototype.forEach.call(batchListEl.children, function (node) {
        if (node.hasAttribute("data-batch-id")) existingCards.set(node.getAttribute("data-batch-id"), node);
      });
      var orderedCards = [];

      batchGroups.forEach(function (b) {
        if (!b) return;
        if (b.id === undefined || b.id === null || b.id === "") b.id = b.batch_id;
        if (b.id === undefined || b.id === null || b.id === "") return;
        b.id = String(b.id);
        var card = document.createElement("div");
        card.className = "dl-batch-card" + (b.status === "expanding" ? " is-expanding" : "");
        card.setAttribute("data-batch-id", b.id);

        var st = getBatchState(b.id);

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
        titleEl.textContent = (st.open ? "▾ " : "▸ ") + (b.title || b.source_url || "다운로드 그룹");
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
        var toggleLabel = document.createElement("span");
        toggleLabel.className = "dl-batch-toggle-label";
        toggleLabel.textContent = (st.open ? "접기" : "펼치기") + " (" + (Number(b.total) || 0) + "개)";
        titleWrap.appendChild(toggleLabel);
        toggleBtn.setAttribute("data-testid", "dl-batch-toggle-" + b.id);
        toggleBtn.setAttribute("aria-controls", "dl-batch-body-" + b.id);
        // Clicks are handled by the persistent list container below.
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
        var batchRetryBusy = retrySubmitKey === "batch:" + b.id || retryGroup.some(function (r) {
          return r.batchRetry === String(b.id) && (r.pending || !retryTerminal(r.current.status));
        });
        if (b.failed > 0 || batchRetryBusy) {
          var rfBtn = document.createElement("button");
          rfBtn.type = "button";
          rfBtn.className = "uk-btn uk-btn-secondary uk-btn-xs";
          rfBtn.setAttribute("data-testid", "dl-batch-retry");
          markRetryButton(rfBtn, "batch:" + b.id, "실패만 재시도");
          if (batchRetryBusy) {
            rfBtn.disabled = true;
            rfBtn.textContent = "다시 시도 중…";
            rfBtn.setAttribute("aria-busy", "true");
          }
          rfBtn.addEventListener("click", function () { retryDownloadBatch(b, rfBtn); });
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
          errEl.className = "dl-job-err uk-dl-error";
          errEl.textContent = failureReason(b.error_message);
          card.appendChild(errEl);
        }

        if (st.open) {
          var body = document.createElement("div");
          body.className = "dl-batch-body";
          body.id = "dl-batch-body-" + b.id;
          body.setAttribute("aria-busy", st.loading ? "true" : "false");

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
              st.data = null;
              loadBatchPage(b.id, true);
              renderBatches();
            });
            filterRow.appendChild(fb);
          });
          body.appendChild(filterRow);

          var listWrap = document.createElement("div");
          listWrap.className = "dl-batch-items";
          var pageData = st.data;
          var items = (pageData && Array.isArray(pageData.items)) ? pageData.items : [];
          if (st.error) {
            var errorRow = document.createElement("div");
            errorRow.className = "dl-batch-empty";
            errorRow.setAttribute("role", "alert");
            errorRow.textContent = st.error + " ";
            var again = document.createElement("button");
            again.type = "button";
            again.className = "uk-btn uk-btn-xs uk-btn-secondary";
            again.setAttribute("data-testid", "dl-batch-load-retry");
            again.textContent = "다시 불러오기";
            again.addEventListener("click", function () {
              loadBatchPage(b.id, true);
              renderBatches();
            });
            errorRow.appendChild(again);
            listWrap.appendChild(errorRow);
          }
          if (!pageData) {
            if (!st.error) {
              var ld = document.createElement("div");
              ld.className = "dl-batch-empty";
              ld.textContent = "하위 영상 목록 불러오는 중...";
              listWrap.appendChild(ld);
            }
          } else if (!items.length) {
            var em = document.createElement("div");
            em.className = "dl-batch-empty";
            em.textContent = b.status === "expanding"
              ? "하위 영상 목록을 준비하는 중입니다."
              : "해당 상태의 항목이 없습니다.";
            listWrap.appendChild(em);
          } else {
            filterRetryDuplicates(items, "batch").forEach(function (job) {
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
            prevB.addEventListener("click", function () { st.page = Math.max(1, st.page - 1); loadBatchPage(b.id, true); renderBatches(); });
            var infoS = document.createElement("span");
            infoS.className = "dl-page-info";
            infoS.textContent = st.page + " / " + totalPages + " 페이지 (총 " + totalItems + "개)";
            var nextB = document.createElement("button");
            nextB.type = "button";
            nextB.className = "uk-btn uk-btn-ghost uk-btn-xs";
            nextB.textContent = "다음 50개";
            nextB.disabled = st.page >= totalPages;
            nextB.addEventListener("click", function () { st.page = Math.min(totalPages, st.page + 1); loadBatchPage(b.id, true); renderBatches(); });
            nav.appendChild(prevB);
            nav.appendChild(infoS);
            nav.appendChild(nextB);
            body.appendChild(nav);
          }
          card.appendChild(body);
        }

        var oldCard = existingCards.get(b.id);
        existingCards.delete(b.id);
        var signature = card.outerHTML;
        if (oldCard) {
          oldCard.className = card.className;
          if (oldCard._batchSignature !== signature) {
            // Keep the same toggle element (and its focus) across updates.
            var oldToggle = oldCard.querySelector(".dl-batch-toggle");
            var newToggle = card.querySelector(".dl-batch-toggle");
            if (oldToggle && newToggle) {
              oldToggle.setAttribute("aria-expanded", newToggle.getAttribute("aria-expanded"));
              // Browser clicks require the same target for pointer down and up.
              // Preserve the inner label nodes while updating their text.
              var oldWrap = oldToggle.firstElementChild;
              var newWrap = newToggle.firstElementChild;
              if (oldWrap && newWrap && oldWrap.children.length === newWrap.children.length) {
                Array.prototype.forEach.call(newWrap.children, function (next, index) {
                  var previous = oldWrap.children[index];
                  if (previous.textContent !== next.textContent) previous.textContent = next.textContent;
                  if (previous.title !== next.title) previous.title = next.title;
                });
              } else {
                while (oldToggle.firstChild) oldToggle.removeChild(oldToggle.firstChild);
                while (newToggle.firstChild) oldToggle.appendChild(newToggle.firstChild);
              }
            }
            var previousItems = oldCard.querySelector(".dl-batch-items");
            var nextItems = card.querySelector(".dl-batch-items");
            var scrollTop = previousItems ? previousItems.scrollTop : 0;
            if (previousItems && nextItems) {
              var previousRows = new Map();
              Array.prototype.forEach.call(previousItems.children, function (row) {
                var id = row.getAttribute("data-download-id");
                if (id) previousRows.set(id, row);
              });
              Array.prototype.slice.call(nextItems.children).forEach(function (row) {
                var id = row.getAttribute("data-download-id");
                var previous = id ? previousRows.get(id) : null;
                if (previous && previous._batchRowSignature === row.outerHTML) {
                  nextItems.replaceChild(previous, row);
                } else {
                  row._batchRowSignature = row.outerHTML;
                }
              });
            } else if (nextItems) {
              Array.prototype.forEach.call(nextItems.children, function (row) {
                row._batchRowSignature = row.outerHTML;
              });
            }

            var retryPanelHere = oldCard.querySelector(":scope > .uk-retry-panel");
            var freshChildren = Array.prototype.slice.call(card.childNodes);
            var oldChildren = Array.prototype.slice.call(oldCard.childNodes);
            // Reuse unchanged top-level sections; always reuse the head containing the toggle.
            var oldHead = oldCard.querySelector(":scope > .dl-batch-head");
            freshChildren.forEach(function (child, index) {
              var previous = oldHead;
              if (child.classList && child.classList.contains("dl-batch-head") && oldHead) {
                var oldActions = oldHead.querySelector(".dl-batch-acts");
                var newActions = child.querySelector(".dl-batch-acts");
                if (oldActions && newActions && oldActions.outerHTML !== newActions.outerHTML) {
                  oldHead.replaceChild(newActions, oldActions);
                }
                freshChildren[index] = oldHead;
              } else if (child.id && child.classList.contains("dl-batch-body")) {
                var oldBody = oldCard.querySelector(":scope > .dl-batch-body");
                if (oldBody) {
                  oldBody.setAttribute("aria-busy", child.getAttribute("aria-busy"));
                  while (oldBody.firstChild) oldBody.removeChild(oldBody.firstChild);
                  while (child.firstChild) oldBody.appendChild(child.firstChild);
                  freshChildren[index] = oldBody;
                }
              }
            });
            if (retryPanelHere) freshChildren.splice(1, 0, retryPanelHere);
            freshChildren.forEach(function (child, index) {
              var at = oldCard.childNodes[index] || null;
              if (at !== child) oldCard.insertBefore(child, at);
            });
            while (oldCard.childNodes.length > freshChildren.length) {
              oldCard.removeChild(oldCard.lastChild);
            }
            if (nextItems) nextItems.scrollTop = scrollTop;
            oldCard._batchSignature = signature;
          }
          orderedCards.push(oldCard);
        } else {
          card._batchSignature = signature;
          var initialRows = card.querySelectorAll(".dl-batch-items > [data-download-id]");
          Array.prototype.forEach.call(initialRows, function (row) {
            row._batchRowSignature = row.outerHTML;
          });
          orderedCards.push(card);
        }
      });

      existingCards.forEach(function (node) { node.remove(); });
      orderedCards.forEach(function (node, index) {
        var at = batchListEl.childNodes[index] || null;
        if (at !== node) batchListEl.insertBefore(node, at);
      });
      renderRetryPanel();
    }

    // One listener survives every patch, filter change and push update.
    if (batchListEl) {
      batchListEl.addEventListener("click", function (ev) {
        var toggle = ev.target.closest ? ev.target.closest(".dl-batch-toggle") : null;
        if (!toggle || !batchListEl.contains(toggle)) return;
        var card = toggle.closest("[data-batch-id]");
        if (!card) return;
        var id = card.getAttribute("data-batch-id");
        var st = getBatchState(id);
        st.open = !st.open;
        if (st.open && (!st.data || st.error || st.stale)) {
          st.stale = false;
          loadBatchPage(id, true);
        }
        renderBatches();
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
      var visibleActive = filterRetryDuplicates(activeJobs, "active").filter(function (j) { return !isPendingHidden(j); });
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
          var oldQueue = new Map();
          Array.prototype.forEach.call(queueListEl.children, function (node) {
            var key = node.getAttribute("data-download-id");
            if (key) oldQueue.set(key, node);
          });
          var nextQueue = queuedJobs.map(function (job, idx) {
            var signature = JSON.stringify(displayRetryJob(job)) + ":" + idx + ":" + ytCooldownSec + ":" + retrySubmitting;
            var previous = oldQueue.get(String(job.id));
            if (previous && previous._queueSignature === signature) return previous;
            var row = buildJobRow(job);
            row.setAttribute("data-queue-pos", String(idx + 1));
            var badge = document.createElement("span");
            badge.className = "dl-queue-pos-badge";
            badge.textContent = "#" + (idx + 1);
            row.insertBefore(badge, row.firstChild);
            row._queueSignature = signature;
            return row;
          });
          nextQueue.forEach(function (row, idx) {
            var at = queueListEl.childNodes[idx] || null;
            if (at !== row) queueListEl.insertBefore(row, at);
          });
          while (queueListEl.childNodes.length > nextQueue.length) queueListEl.removeChild(queueListEl.lastChild);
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
          statusLabel(job, ytCooldownSec),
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
      job = displayRetryJob(job);
      var row = document.createElement("div");
      row.className = "dl-job-row is-" + (job.status || "queued");
      row.setAttribute("data-download-id", String(job.id || ""));
      row.setAttribute("data-download-status", job.status || "");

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
        statusLabel(job, ytCooldownSec),
        job.status === "downloading" ? (pct + "%") : "",
        job.speed_text,
        job.eta_text ? ("ETA " + job.eta_text) : "",
      ].filter(Boolean).join(" · ");
      body.appendChild(meta);

      if (job._retried && job.status === "failed") {
        meta.textContent = [job.format_label || job.preset, "다시 실패"].filter(Boolean).join(" · ");
      } else if (job.status === "skipped") {
        meta.textContent = "이미 보관함에 있음";
      } else if (job.status === "sleeping") {
        meta.textContent = [job.format_label || job.preset, "대기 중"].filter(Boolean).join(" · ");
        body.appendChild(makeCountdown(job));
      }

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
        err.className = "dl-job-err uk-dl-error";
        err.textContent = job.status === "canceled" ? "취소됨" : failureReason(job);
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
          rBtn.setAttribute("data-testid", "dl-job-retry");
          markRetryButton(rBtn, String(job.id), "재시도");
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
      if (job._retryPending || job.status === "skipped" || job.status === "removed") {
        acts.textContent = "";
      }
      row.appendChild(acts);
      return row;
    }

    function buildThumbCard(job) {
      job = displayRetryJob(job);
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
        img.src = window.VP_API.fallbackThumbUrl("media", mid);
        thumbWrap.appendChild(img);
      } else {
        var ph = document.createElement("div");
        ph.className = "dl-thumb-placeholder" + (isAudio ? " is-audio" : (job.status !== "done" ? " is-failed" : ""));
        var phSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        var phUse = document.createElementNS("http://www.w3.org/2000/svg", "use");
        phUse.setAttribute("href", isAudio ? "#i-music" : "#i-download");
        phSvg.appendChild(phUse);
        var phSpan = document.createElement("span");
        phSpan.textContent = isAudio ? (job.format_label || "MP3") : statusLabel(job, ytCooldownSec);
        ph.appendChild(phSvg);
        ph.appendChild(phSpan);
        thumbWrap.appendChild(ph);
      }

      var pill = document.createElement("span");
      pill.className = "dl-thumb-badge";
      pill.textContent = job.format_label || statusLabel(job, ytCooldownSec);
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
      sub.textContent = job.status === "failed" ? statusTextForRetry(job) + " · " + failureReason(job) : statusTextForRetry(job);
      foot.appendChild(sub);
      if (job.status === "sleeping") foot.appendChild(makeCountdown(job));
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
      var visibleHistory = filterRetryDuplicates(historyJobs, "history").filter(function (j) { return !isPendingHidden(j); });
      var sig = retryRenderSignature() + ":" + historyViewMode + ":" + currentPage + ":" + pageSize + ":" + counts.totalHistory + ":" +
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
      visibleHistory.forEach(function (job) {
        doneListEl.appendChild(historyViewMode === "thumb" ? buildThumbCard(job) : buildJobRow(job));
      });
      renderRetryPanel();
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
      renderRetryPanel();
      if (navBadge) {
        navBadge.textContent = counts.active > 0 ? String(counts.active) : "";
        navBadge.hidden = counts.active === 0;
      }
      if (emptyEl) {
        emptyEl.hidden = (activeJobs.length + batchGroups.length + counts.totalHistory) > 0;
      }
      var combined = [];
      var combinedSeen = new Set();
      function addCombined(job) {
        if (!job || !job.id || awaitingRetryResponse(job)) return;
        var current = displayRetryJob(job);
        if (retryIndex[job.id]) {
          var rec = retryIndex[job.id];
          var key = "retry:" + rec.anchor;
          if (combinedSeen.has(key)) return;
          combinedSeen.add(key);
        }
        if (combinedSeen.has(String(current.id))) return;
        combinedSeen.add(String(current.id));
        combined.push(current);
      }
      if (activityOpen) {
        retryGroup.forEach(function (rec) { addCombined(Object.assign({}, rec.current, { id: rec.anchor })); });
        activityJobs.forEach(addCombined);
      }
      activeJobs.concat(historyJobs).forEach(addCombined);
      onTaskbarSync(combined, {
        active: counts.active,
        paused: counts.paused,
        allPaused: allPaused,
        completed: counts.completed,
        failed: counts.failed,
      });
    }

    var activityOpen = false;
    var activityJobs = [];

    function setActivityOpen(open) {
      activityOpen = !!open;
      if (!open) activityJobs = [];
      listGeneration++;
      schedulePoll();
      if (open) pollActiveOnly();
    }

    var downloadJournal = [];
    var downloadJournalSeq = 0;
    var pendingDownloadPulls = 0;

    function patchList(list, id, job) {
      var out = list.slice();
      var idx = out.findIndex(function (j) { return String(j.id) === String(id); });
      if (!job) {
        if (idx >= 0) out.splice(idx, 1);
      } else if (idx >= 0) {
        out[idx] = job;
      } else {
        out.unshift(job);
      }
      return out;
    }

    function applyDownloadDelta(ev) {
      if (ev.type === "download_batch_changed") {
        batchGroups = batchGroups.filter(function (b) { return String(b.id) !== String(ev.entity_id); });
        if (ev.batch) {
          // Preserve the existing position when updating a known group.
          batchGroups.unshift(ev.batch);
        }
        if (ev.batch) {
          batchGroups.sort(function (a, b) { return String(b.created_at || "").localeCompare(String(a.created_at || "")); });
        }
        batchGroups = batchGroups.slice(0, 50);
        return;
      }
      if (ev.type !== "download_changed" && ev.type !== "download_removed") return;
      var id = String(ev.entity_id);
      var job = ev.job || null;
      var active = !!job && ["queued", "paused", "sleeping", "downloading", "ingesting"].indexOf(job.status) !== -1;
      var historical = !!job && ["done", "failed", "canceled"].indexOf(job.status) !== -1;

      activeJobs = patchList(activeJobs, id, active && !job.batch_id ? job : null);
      var rank = { downloading: 0, ingesting: 1, queued: 2, sleeping: 3, paused: 4 };
      activeJobs.sort(function (a, b) {
        var d = (rank[a.status] === undefined ? 4 : rank[a.status]) - (rank[b.status] === undefined ? 4 : rank[b.status]);
        return d || (Number(b.queue_priority || 0) - Number(a.queue_priority || 0)) ||
          String(a.created_at || "").localeCompare(String(b.created_at || ""));
      });

      var knownHistory = historyJobs.some(function (j) { return String(j.id) === id; });
      if (historical && !job.batch_id && (currentPage === 1 || knownHistory)) {
        historyJobs = patchList(historyJobs, id, job);
        knownDoneIds[id] = job.status === "done" ? true : knownDoneIds[id];
        if (currentPage === 1 && historyJobs.length > pageSize) historyJobs = historyJobs.slice(0, pageSize);
      } else if (knownHistory) {
        historyJobs = patchList(historyJobs, id, null);
      }

      if (activityOpen) activityJobs = patchList(activityJobs, id, job);

      if (ev.counts) counts = Object.assign({}, counts, ev.counts);
      receiveAllPaused(ev.all_paused);
      if (ev.yt_cooldown_remaining_sec !== undefined) ytCooldownSec = Number(ev.yt_cooldown_remaining_sec) || 0;

      var bid = ev.batch_id ? String(ev.batch_id) : "";
      if (bid) {
        var bi = batchGroups.findIndex(function (b) { return String(b.id) === bid; });
        if (ev.batch) {
          if (bi >= 0) batchGroups[bi] = ev.batch;
          else batchGroups.unshift(ev.batch);
        } else if (bi >= 0) {
          batchGroups.splice(bi, 1);
        }
        var bs = expandedBatches[bid];
        if (bs) {
          if (bs.data && Array.isArray(bs.data.items)) {
            var children = bs.data.items.slice();
            var ci = children.findIndex(function (j) { return String(j.id) === id; });
            var filter = bs.status || "all";
            var matches = !!job && (
              filter === "all" ||
              (filter === "active" && active) ||
              (filter === "failed" && job.status === "failed") ||
              (filter === "done" && job.status === "done")
            );
            var changedCount = false;
            if (ci >= 0 && matches) children[ci] = job;
            else if (ci >= 0 && !matches) {
              children.splice(ci, 1);
              changedCount = true;
            } else if (ci < 0 && matches && bs.page === 1 && children.length < 50) {
              children.push(job);
              changedCount = true;
            }
            bs.data = Object.assign({}, bs.data, { items: children });
            if (changedCount) {
              var deltaCount = ci >= 0 ? -1 : 1;
              bs.data.total = Math.max(0, Number(bs.data.total || 0) + deltaCount);
            }
            if (bs.loading) bs.pendingDeltas = (bs.pendingDeltas || []).concat([ev]);
          } else {
            bs.stale = true;
            if (bs.loading) bs.pendingDeltas = (bs.pendingDeltas || []).concat([ev]);
          }
        }
      }

      var retry = retryIndex[id];
      if (retry && !retry.pending && String(retry.current.id) === id) {
        retry.current = job || Object.assign({}, retry.current, { status: "removed" });
        retryPanelError = false;
      }
    }

    function renderDownloadDelta(ev) {
      renderPauseAllButton();
      renderActiveJobs();
      renderHistory(false);
      if (retryIndex[ev.entity_id] && !retryOperationActive()) finishRetry();
      syncBadgesAndTaskbar();
      if (popOpen) renderQuickRecent();
    }

    function syncActivityHistory() {
      if (!activityOpen) return;
      // The activity snapshot already contains the history rows requested by the user.
      historyJobs = activityJobs.filter(function (j) {
        return !j.batch_id && ["done", "failed", "canceled"].indexOf(j.status) !== -1;
      }).slice(0, pageSize);
      renderHistory(false);
    }

    function pullDownloads(params) {
      var start = downloadJournalSeq;
      var session = retrySession;
      pendingDownloadPulls++;
      return window.VP_API.listDownloads(params).finally(function () {
        pendingDownloadPulls--;
      }).then(function (data) {
        if (session === retrySession && downloadJournalSeq > start) {
          // Run after the caller has stored the pulled response.
          setTimeout(function () {
            if (session !== retrySession || !pushEnabled()) return;
            var replay = downloadJournal.filter(function (entry) { return entry.seq > start; });
            replay.forEach(function (entry) { applyDownloadDelta(entry.ev); });
            if (replay.length) renderDownloadDelta(replay[replay.length - 1].ev);
          }, 0);
        }
        return data;
      }).finally(function () {
        setTimeout(function () {
          if (!pendingDownloadPulls) downloadJournal = [];
        }, 0);
      });
    }

    if (window.VP_EVENTS) {
      window.VP_EVENTS.subscribe(function (ev) {
        if (ev.type !== "download_changed" && ev.type !== "download_removed" && ev.type !== "download_batch_changed") return;
        recordRetrySubmissionEvent(ev);
        if (pendingDownloadPulls) {
          downloadJournal.push({ seq: ++downloadJournalSeq, ev: ev });
          if (downloadJournal.length > 500) downloadJournal.shift();
        }
        applyDownloadDelta(ev);
        if (ev.type === "download_batch_changed") {
          renderActiveJobs();
          syncBadgesAndTaskbar();
        } else {
          // Progress-only updates reuse existing rows in renderActiveJobs.
          renderDownloadDelta(ev);
        }
      });
      window.VP_EVENTS.onConnection(function (isConnected, reset) {
        if (reset) refresh();
        schedulePoll();
      });
    }

    function schedulePoll() {
      clearTimeout(pollTimer);
      pollTimer = 0;
      // Connected and disconnected operation both use VP_EVENTS.
      // The central stream owns the only fallback timer.
      if (pushEnabled()) return;
      if (document.hidden) return;
      var hasExpanding = batchGroups.some(function (b) { return b.status === "expanding"; });
      if (counts.active > 0 || hasExpanding || retryOperationActive() || activityOpen) {
        var hasRunningOrQueued = hasExpanding || activeJobs.some(function (j) {
          return j.status === "downloading" || j.status === "ingesting" || j.status === "queued";
        });
        var intervalMs = (hasRunningOrQueued || retryOperationActive() || activityOpen) ? 1000 : 8000;
        if (!hasRunningOrQueued && !activityOpen && !retryOperationActive()) {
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
      var generation = listGeneration;
      var request = activityOpen
        ? pullDownloads({ status: "all", limit: 100, offset: 0, group_batches: false }).then(function (data) {
            data = Object.assign({}, data);
            data.activitySnapshot = true;
            return data;
          })
        : pullDownloads({ status: "active", limit: 50, offset: 0, group_batches: true });
      return request
        .then(function (data) {
          if (generation !== listGeneration) {
            schedulePoll();
            return;
          }
          var items = Array.isArray(data && data.items) ? data.items : [];
          if (data && data.activitySnapshot) {
            activityJobs = items;
            activeJobs = items.filter(function (j) {
              return !j.batch_id && ["queued", "paused", "sleeping", "downloading", "ingesting"].indexOf(j.status) !== -1;
            });
          } else {
            activeJobs = items;
          }
          if (Array.isArray(data && data.batches)) batchGroups = data.batches;
          var prevCompleted = counts.completed;
          ytCooldownSec = Number(data && (data.yt_cooldown_remaining_sec !== undefined ? data.yt_cooldown_remaining_sec : data.youtube_cooldown_sec)) || 0;
          counts.active = Number(data && data.active_count) || 0;
          counts.paused = Number(data && data.paused_count) || 0;
          receiveAllPaused(data && data.all_paused);
          counts.completed = Number(data && data.completed_count) || 0;
          renderPauseAllButton();
          counts.failed = Number(data && data.failed_count) || 0;
          counts.totalHistory = Number(data && data.total_history) || 0;
          renderActiveJobs();
          syncBadgesAndTaskbar();
          if (popOpen) renderQuickRecent();

          syncTrackedDownloads();
          // Only a newly completed download adds media to the Library. A drop in the
          // active count also happens when a job fails or is canceled, and reloading
          // the Library then aborted the list request that was still loading.
          if (counts.completed > prevCompleted) {
            if (!pushEnabled()) onMediaAdded();
            if (!pushEnabled()) refreshHistory();
            else syncActivityHistory();
          } else if (prevActive > 0 && counts.active < prevActive) {
            if (!pushEnabled()) refreshHistory();
            else syncActivityHistory();
          }
          if (!pushEnabled()) refreshExpandedActiveBatches(prevActive > 0 && counts.active === 0);
          schedulePoll();
        })
        .catch(function () {
          schedulePoll();
        });
    }

    function refreshExpandedActiveBatches(force) {
      batchGroups.forEach(function (b) {
        var st = expandedBatches[b.id];
        if (!st || !st.open || st.loading) return;
        var sig = [b.status, b.active, b.done, b.failed, b.canceled].join(":");
        if (force || b.active > 0 || (st.lastSummary && st.lastSummary !== sig)) loadBatchPage(b.id);
        st.lastSummary = sig;
      });
    }

    function refreshHistory() {
      var offset = Math.max(0, (currentPage - 1) * pageSize);
      var generation = listGeneration;
      return pullDownloads({ status: "history", limit: pageSize, offset: offset, group_batches: true })
        .then(function (data) {
          if (generation !== listGeneration) return;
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
          if (newlyDone && !pushEnabled()) onMediaAdded();
        })
        .catch(function () {});
    }

    function refresh() {
      var generation = listGeneration;
      return Promise.all([
        pullDownloads({ status: "active", limit: 50, offset: 0, group_batches: true }),
        pullDownloads({ status: "history", limit: pageSize, offset: Math.max(0, (currentPage - 1) * pageSize), group_batches: true }),
      ]).then(function (res) {
        if (generation !== listGeneration) {
          schedulePoll();
          return;
        }
        var actData = res[0] || {};
        var hisData = res[1] || {};
        activeJobs = Array.isArray(actData.items) ? actData.items : [];
        if (Array.isArray(actData.batches)) batchGroups = actData.batches;
        historyJobs = Array.isArray(hisData.items) ? hisData.items : [];
        counts.active = Number(actData.active_count) || 0;
        counts.paused = Number(actData.paused_count) || 0;
        receiveAllPaused(actData.all_paused);
        counts.completed = Number(hisData.completed_count) || 0;
        renderPauseAllButton();
        counts.failed = Number(hisData.failed_count) || 0;
        counts.totalHistory = Number(hisData.total_history) || 0;

        historyJobs.forEach(function (j) {
          if (j.status === "done") knownDoneIds[j.id] = true;
        });

        syncTrackedDownloads();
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
      var nextUser = (user && user.id) ? String(user.id) : "anon";
      if (nextUser !== userKey) resetRetries();
      userKey = nextUser;
      currentPage = 1;
      knownDoneIds = {};
      lastHistorySig = "";
      loadUserPrefs();
      refreshCookiesStatus();
    }

    function clearSession() {
      downloadJournal = [];
      resetRetries();
      activityOpen = false;
      activityJobs = [];
      batchGroups = [];
      expandedBatches = {};
      clearTimeout(pollTimer);
      pollTimer = 0;
      activeJobs = [];
      historyJobs = [];
      counts = { active: 0, paused: 0, completed: 0, failed: 0, totalHistory: 0 };
      allPaused = false;
      pauseBusy = false;
      pauseSync = null;
      pauseResyncNeeded = false;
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
      retryAllFailed: retryAllFailed,
      setActivityOpen: setActivityOpen,
      hasFailedDownloads: function () {
        return counts.failed > 0 && knownDownloadJobs().some(function (j) {
          return displayRetryJob(j).status === "failed";
        });
      },
      getRetrySummary: function () {
        return retryGroup.length ? retrySummaryText() : "";
      },
      togglePauseAll: togglePauseAll,
      clearDone: function () {
        return window.VP_API.bulkDownloadAction("clear-done").then(function () { currentPage = 1; return refresh(); });
      },
      getHistoryViewMode: function () { return historyViewMode; },
      renderAll: function () { renderActiveJobs(); renderHistory(true); syncBadgesAndTaskbar(); },
      clearSession: clearSession,
      closePopover: closePopover,
      submitTabWhenReady: function (isCurrent) {
        if (tabStartBtn) tabStartBtn.disabled = false;
        if (isCurrent()) submitFromTab();
      },
      openQuickPopover: function (isCurrent) {
        if (isCurrent() && !popOpen) openPopover();
      },
    };
  }

  window.VP_DOWNLOADS = {
    createDownloader: createDownloader,
    detectUrlClient: detectUrlClient,
    failureReason: failureReason,
    statusLabel: statusLabel,
  };
})();

