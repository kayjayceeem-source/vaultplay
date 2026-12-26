/* KeepPlay v1.0.0 Dual Downloader UI: Quick Popover + Dedicated Tab + Live Bottom-Right Dock. */
(function () {
  "use strict";

  var PRESET_META = {
    best: { title: "영상 · 최고", sub: "원본 화질" },
    "1080p": { title: "영상 · 1080p", sub: "MP4" },
    "720p": { title: "영상 · 720p", sub: "가벼움" },
    mp3: { title: "음악 · MP3", sub: "오디오" },
  };

  function createDownloader(opts) {
    opts = opts || {};
    var quickBtn = document.getElementById("quickDownloadBtn");
    var quickPop = document.getElementById("quickDownloadPopover");
    var quickUrlInput = document.getElementById("quickDlUrl");
    var quickPasteBtn = document.getElementById("quickDlPasteBtn");
    var quickColSelect = document.getElementById("quickDlCollection");
    var quickQuotaHint = document.getElementById("quickDlQuotaHint");
    var quickStartBtn = document.getElementById("quickDlStartBtn");
    var quickCloseBtn = document.getElementById("quickDlCloseBtn");
    var quickOpenTabBtn = document.getElementById("quickDlOpenTabBtn");

    var tabUrlInput = document.getElementById("dlTabUrl");
    var tabPasteBtn = document.getElementById("dlTabPasteBtn");
    var tabStartBtn = document.getElementById("dlTabStartBtn");
    var tabColSelect = document.getElementById("dlTabCollection");
    var tabMoreToggle = document.getElementById("dlTabMoreToggle");
    var tabMorePanel = document.getElementById("dlTabMorePanel");
    var tabAudioBitrate = document.getElementById("dlTabAudioBitrate");
    var tabContainer = document.getElementById("dlTabContainer");
    var tabPlaylist = document.getElementById("dlTabPlaylist");
    var tabActiveSection = document.getElementById("dlActiveSection");
    var tabActiveCount = document.getElementById("dlActiveCount");
    var tabActiveList = document.getElementById("dlActiveList");
    var tabDoneSection = document.getElementById("dlDoneSection");
    var tabDoneCount = document.getElementById("dlDoneCount");
    var tabDoneList = document.getElementById("dlDoneList");
    var tabClearDoneBtn = document.getElementById("dlClearDoneBtn");
    var tabEmpty = document.getElementById("dlTabEmpty");
    var tabFooterQuota = document.getElementById("dlTabFooterQuota");

    var navBadge = document.getElementById("downloadsNavBadge");
    var dockEl = document.getElementById("downloadDock");
    var dockCountEl = document.getElementById("downloadDockCount");
    var dockListEl = document.getElementById("downloadDockList");
    var dockOpenBtn = document.getElementById("downloadDockOpenBtn");
    var dockDismissBtn = document.getElementById("downloadDockDismissBtn");

    var jobs = [];
    var quickPreset = "1080p";
    var tabPreset = "1080p";
    var quickOpen = false;
    var dockDismissed = false;
    var pollTimer = 0;
    var prevActiveIds = {};

    function isActiveStatus(s) {
      return s === "queued" || s === "downloading" || s === "ingesting";
    }

    function fmtQuotaLine() {
      var u = opts.getUser ? opts.getUser() : null;
      if (!u) return "";
      var used = window.VP_UI.formatBytes(u.used_bytes || 0);
      if (u.effective_quota_bytes) {
        return "내 용량 " + used + " / " + window.VP_UI.formatBytes(u.effective_quota_bytes);
      }
      return "내 용량 " + used + " (무제한)";
    }

    function syncCollectionSelects(collections) {
      var list = collections || [];
      [quickColSelect, tabColSelect].forEach(function (sel) {
        if (!sel) return;
        var prev = sel.value;
        sel.textContent = "";
        var defOpt = document.createElement("option");
        defOpt.value = "";
        defOpt.textContent = "다운로드 (기본)";
        sel.appendChild(defOpt);
        list.forEach(function (c) {
          var o = document.createElement("option");
          o.value = c.id;
          o.textContent = c.name;
          sel.appendChild(o);
        });
        sel.value = prev;
      });
    }

    function syncPresetPills(containerSelector, selected) {
      document.querySelectorAll(containerSelector).forEach(function (btn) {
        btn.classList.toggle("active", btn.getAttribute("data-dl-preset") === selected);
      });
    }

    function closeQuickPopover() {
      quickOpen = false;
      if (quickPop) quickPop.hidden = true;
      if (quickBtn) quickBtn.setAttribute("aria-expanded", "false");
    }

    function openQuickPopover() {
      if (!quickPop || !quickBtn) return;
      quickOpen = true;
      if (quickQuotaHint) quickQuotaHint.textContent = fmtQuotaLine();
      quickPop.hidden = false;
      quickBtn.setAttribute("aria-expanded", "true");
      var rect = quickBtn.getBoundingClientRect();
      window.VP_UI.positionPopover(quickPop, rect, { width: 420, maxHeight: 520 });
      if (quickUrlInput) {
        quickUrlInput.focus();
        quickUrlInput.select();
      }
    }

    function pasteInto(inputEl) {
      if (!inputEl) return;
      if (navigator.clipboard && navigator.clipboard.readText) {
        navigator.clipboard.readText().then(function (txt) {
          if (txt) {
            inputEl.value = txt.trim();
            inputEl.focus();
          }
        }).catch(function () {
          if (opts.onToast) opts.onToast("클립보드에서 직접 붙여넣어 주세요 (Ctrl+V).");
          inputEl.focus();
        });
      } else {
        inputEl.focus();
      }
    }

    function submitDownload(payload, inputEl, closePop) {
      var url = String((payload && payload.url) || "").trim();
      if (!url) {
        if (opts.onToast) opts.onToast("다운로드할 링크를 입력해 주세요.", true);
        if (inputEl) inputEl.focus();
        return;
      }
      window.VP_API.createDownload(payload).then(function (data) {
        if (inputEl) inputEl.value = "";
        dockDismissed = false;
        if (closePop) closeQuickPopover();
        if (opts.onToast) opts.onToast("다운로드를 시작했습니다.");
        if (data && data.job) {
          jobs = [data.job].concat(jobs.filter(function (j) { return j.id !== data.job.id; }));
          renderAll();
        }
        startPolling();
      }).catch(function (err) {
        if (opts.onToast) opts.onToast(err.message || "다운로드를 시작하지 못했습니다.", true);
      });
    }

    function statusLabel(j) {
      if (j.status === "queued") return "대기 중";
      if (j.status === "downloading") {
        var parts = ["받는 중"];
        if (j.speed_text) parts.push(j.speed_text);
        if (j.eta_text) parts.push("약 " + j.eta_text);
        return parts.join(" · ");
      }
      if (j.status === "ingesting") return "암호화 저장 중...";
      if (j.status === "done") return "완료 · 암호화됨";
      if (j.status === "canceled") return "취소됨";
      return j.error_message || "실패";
    }

    function makeJobRow(j) {
      var row = document.createElement("div");
      row.className = "dl-job-row status-" + j.status;
      row.setAttribute("data-dl-job-id", j.id);

      var info = document.createElement("div");
      info.className = "dl-job-info";

      var titleLine = document.createElement("div");
      titleLine.className = "dl-job-title-line";
      var titleEl = document.createElement("span");
      titleEl.className = "dl-job-title";
      titleEl.textContent = j.title || j.url;
      titleEl.title = j.url;
      titleLine.appendChild(titleEl);

      var fmt = document.createElement("span");
      fmt.className = "dl-fmt-badge" + (j.preset === "mp3" ? " is-audio" : "");
      fmt.textContent = j.format_label || (PRESET_META[j.preset] ? PRESET_META[j.preset].title : j.preset);
      titleLine.appendChild(fmt);
      info.appendChild(titleLine);

      var subLine = document.createElement("div");
      subLine.className = "dl-job-sub";
      subLine.textContent = statusLabel(j);
      info.appendChild(subLine);

      if (isActiveStatus(j.status)) {
        var barWrap = document.createElement("div");
        barWrap.className = "dl-prog-track";
        var barFill = document.createElement("div");
        barFill.className = "dl-prog-fill";
        barFill.style.width = Math.max(3, Math.min(100, Math.round(j.progress_pct || 0))) + "%";
        barWrap.appendChild(barFill);
        info.appendChild(barWrap);
      }

      row.appendChild(info);

      var acts = document.createElement("div");
      acts.className = "dl-job-actions";

      if (isActiveStatus(j.status)) {
        var pctEl = document.createElement("span");
        pctEl.className = "dl-job-pct";
        pctEl.textContent = Math.round(j.progress_pct || 0) + "%";
        acts.appendChild(pctEl);

        var cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn-ghost tiny";
        cancelBtn.textContent = "취소";
        cancelBtn.addEventListener("click", function () {
          window.VP_API.cancelDownload(j.id).then(function () {
            refresh();
          }).catch(function (err) {
            if (opts.onToast) opts.onToast(err.message || "취소하지 못했습니다.", true);
          });
        });
        acts.appendChild(cancelBtn);
      } else {
        if (j.status === "done" && j.media_ids && j.media_ids.length) {
          var openBtn = document.createElement("button");
          openBtn.type = "button";
          openBtn.className = "btn-ghost tiny";
          openBtn.textContent = "보관함에서 열기";
          openBtn.addEventListener("click", function () {
            if (opts.onOpenMediaId) opts.onOpenMediaId(j.media_ids[0]);
          });
          acts.appendChild(openBtn);
        }
        if (j.status === "failed" || j.status === "canceled") {
          var retryBtn = document.createElement("button");
          retryBtn.type = "button";
          retryBtn.className = "btn-ghost tiny";
          retryBtn.textContent = "다시 시도";
          retryBtn.addEventListener("click", function () {
            window.VP_API.retryDownload(j.id).then(function () {
              if (opts.onToast) opts.onToast("다시 다운로드를 시작했습니다.");
              refresh();
              startPolling();
            }).catch(function (err) {
              if (opts.onToast) opts.onToast(err.message || "다시 시도하지 못했습니다.", true);
            });
          });
          acts.appendChild(retryBtn);
        }
        var delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "icon-btn tiny";
        delBtn.title = "목록에서 제거";
        delBtn.setAttribute("aria-label", "목록에서 제거");
        delBtn.innerHTML = '<svg><use href="#i-x"/></svg>';
        delBtn.addEventListener("click", function () {
          window.VP_API.deleteDownload(j.id).then(function () {
            jobs = jobs.filter(function (x) { return x.id !== j.id; });
            renderAll();
          }).catch(function () {});
        });
        acts.appendChild(delBtn);
      }

      row.appendChild(acts);
      return row;
    }

    function renderDock(activeJobs) {
      if (!dockEl || !dockListEl) return;
      var inDownloadsTab = opts.getView && opts.getView() === "downloads";
      if (!activeJobs.length || inDownloadsTab || dockDismissed) {
        dockEl.hidden = true;
        return;
      }
      dockEl.hidden = false;
      if (dockCountEl) dockCountEl.textContent = activeJobs.length + "개 진행 중";
      dockListEl.textContent = "";
      activeJobs.slice(0, 3).forEach(function (j) {
        var item = document.createElement("div");
        item.className = "dl-dock-item";
        var top = document.createElement("div");
        top.className = "dl-dock-top";
        var t = document.createElement("span");
        t.className = "dl-dock-title";
        t.textContent = j.title || j.url;
        var p = document.createElement("span");
        p.className = "dl-dock-pct";
        p.textContent = Math.round(j.progress_pct || 0) + "%";
        top.appendChild(t);
        top.appendChild(p);
        item.appendChild(top);

        var track = document.createElement("div");
        track.className = "dl-prog-track";
        var fill = document.createElement("div");
        fill.className = "dl-prog-fill";
        fill.style.width = Math.max(4, Math.min(100, Math.round(j.progress_pct || 0))) + "%";
        track.appendChild(fill);
        item.appendChild(track);
        dockListEl.appendChild(item);
      });
    }

    function renderAll() {
      var active = jobs.filter(function (j) { return isActiveStatus(j.status); });
      var done = jobs.filter(function (j) { return !isActiveStatus(j.status); });

      if (navBadge) {
        navBadge.textContent = active.length > 0 ? String(active.length) : "";
        navBadge.hidden = active.length === 0;
      }
      if (tabFooterQuota) tabFooterQuota.textContent = fmtQuotaLine();
      if (quickQuotaHint && quickOpen) quickQuotaHint.textContent = fmtQuotaLine();

      if (tabActiveSection && tabActiveList) {
        tabActiveSection.hidden = active.length === 0;
        if (tabActiveCount) tabActiveCount.textContent = String(active.length);
        tabActiveList.textContent = "";
        active.forEach(function (j) { tabActiveList.appendChild(makeJobRow(j)); });
      }
      if (tabDoneSection && tabDoneList) {
        tabDoneSection.hidden = done.length === 0;
        if (tabDoneCount) tabDoneCount.textContent = String(done.length);
        if (tabClearDoneBtn) tabClearDoneBtn.hidden = done.length === 0;
        tabDoneList.textContent = "";
        done.forEach(function (j) { tabDoneList.appendChild(makeJobRow(j)); });
      }
      if (tabEmpty) tabEmpty.hidden = jobs.length > 0;

      renderDock(active);
    }

    function stopPolling() {
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = 0;
      }
    }

    function startPolling() {
      if (pollTimer) return;
      pollTimer = setInterval(refresh, 1500);
    }

    function refresh() {
      return window.VP_API.listDownloads().then(function (data) {
        var nextJobs = (data && data.jobs) || [];
        var newlyCompleted = false;
        nextJobs.forEach(function (j) {
          if (prevActiveIds[j.id] && j.status === "done") {
            newlyCompleted = true;
          }
        });
        prevActiveIds = {};
        var hasActive = false;
        nextJobs.forEach(function (j) {
          if (isActiveStatus(j.status)) {
            prevActiveIds[j.id] = true;
            hasActive = true;
          }
        });
        jobs = nextJobs;
        renderAll();
        if (newlyCompleted && opts.onDownloadCompleted) {
          opts.onDownloadCompleted();
        }
        if (hasActive) {
          startPolling();
        } else {
          stopPolling();
        }
      }).catch(function () {
        stopPolling();
      });
    }

    // Bind quick popover
    if (quickBtn && quickPop) {
      quickBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (quickOpen) closeQuickPopover();
        else openQuickPopover();
      });
      window.VP_UI.bindDismissable(quickPop, quickBtn, function () { return quickOpen; }, closeQuickPopover);
    }
    if (quickCloseBtn) quickCloseBtn.addEventListener("click", closeQuickPopover);
    if (quickOpenTabBtn) {
      quickOpenTabBtn.addEventListener("click", function () {
        closeQuickPopover();
        if (opts.onOpenDownloadsTab) opts.onOpenDownloadsTab();
      });
    }
    if (quickPasteBtn) quickPasteBtn.addEventListener("click", function () { pasteInto(quickUrlInput); });
    document.querySelectorAll("#quickDownloadPopover [data-dl-preset]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        quickPreset = btn.getAttribute("data-dl-preset") || "1080p";
        syncPresetPills("#quickDownloadPopover [data-dl-preset]", quickPreset);
      });
    });
    if (quickStartBtn) {
      quickStartBtn.addEventListener("click", function () {
        submitDownload({
          url: quickUrlInput ? quickUrlInput.value : "",
          preset: quickPreset,
          collection_id: quickColSelect && quickColSelect.value ? quickColSelect.value : null,
          audio_bitrate: "192k",
          allow_playlist: false,
          container: quickPreset === "1080p" || quickPreset === "720p" ? "mp4" : "auto",
        }, quickUrlInput, true);
      });
    }
    if (quickUrlInput) {
      quickUrlInput.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          if (quickStartBtn) quickStartBtn.click();
        }
      });
    }

    // Bind dedicated downloads tab
    if (tabPasteBtn) tabPasteBtn.addEventListener("click", function () { pasteInto(tabUrlInput); });
    document.querySelectorAll("#downloadsView [data-dl-preset]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        tabPreset = btn.getAttribute("data-dl-preset") || "1080p";
        syncPresetPills("#downloadsView [data-dl-preset]", tabPreset);
      });
    });
    if (tabMoreToggle && tabMorePanel) {
      tabMoreToggle.addEventListener("click", function () {
        var nextHidden = !tabMorePanel.hidden;
        tabMorePanel.hidden = nextHidden;
        tabMoreToggle.setAttribute("aria-expanded", nextHidden ? "false" : "true");
      });
    }
    if (tabStartBtn) {
      tabStartBtn.addEventListener("click", function () {
        submitDownload({
          url: tabUrlInput ? tabUrlInput.value : "",
          preset: tabPreset,
          collection_id: tabColSelect && tabColSelect.value ? tabColSelect.value : null,
          audio_bitrate: tabAudioBitrate ? tabAudioBitrate.value : "192k",
          container: tabContainer ? tabContainer.value : "auto",
          allow_playlist: Boolean(tabPlaylist && tabPlaylist.checked),
        }, tabUrlInput, false);
      });
    }
    if (tabUrlInput) {
      tabUrlInput.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") {
          ev.preventDefault();
          if (tabStartBtn) tabStartBtn.click();
        }
      });
    }
    if (tabClearDoneBtn) {
      tabClearDoneBtn.addEventListener("click", function () {
        var finished = jobs.filter(function (j) { return !isActiveStatus(j.status); });
        Promise.all(finished.map(function (j) {
          return window.VP_API.deleteDownload(j.id).catch(function () {});
        })).then(refresh);
      });
    }

    if (dockOpenBtn) {
      dockOpenBtn.addEventListener("click", function () {
        if (opts.onOpenDownloadsTab) opts.onOpenDownloadsTab();
      });
    }
    if (dockDismissBtn) {
      dockDismissBtn.addEventListener("click", function () {
        dockDismissed = true;
        if (dockEl) dockEl.hidden = true;
      });
    }

    function clearSession() {
      stopPolling();
      closeQuickPopover();
      jobs = [];
      prevActiveIds = {};
      dockDismissed = false;
      if (quickUrlInput) quickUrlInput.value = "";
      if (tabUrlInput) tabUrlInput.value = "";
      renderAll();
    }

    return {
      refresh: refresh,
      renderAll: renderAll,
      syncCollections: syncCollectionSelects,
      closePopovers: closeQuickPopover,
      clearSession: clearSession,
    };
  }

  window.VP_DOWNLOADS = {
    createDownloader: createDownloader,
  };
})();
