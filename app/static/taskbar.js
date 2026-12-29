/* VaultPlay v0.2.4 Sidebar Taskbar (Stage Manager Mini-Window Tiles + Single-Slot Upload Tile & Floating Queue Popup). */
(function () {
  "use strict";

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function createTaskbar(opts) {
    opts = opts || {};
    var container = document.getElementById("sidebarTaskbar");
    var listEl = document.getElementById("sidebarTaskbarList");
    var countEl = document.getElementById("sidebarTaskbarCount");
    var mobileDock = document.getElementById("minDockMobile");
    var jobsMinSection = document.getElementById("jobsMinimizedSection");
    var jobsMinList = document.getElementById("jobsMinimizedList");
    var jobsMinCount = document.getElementById("jobsMinimizedCount");

    var uploadPopover = document.getElementById("uploadQueuePopover");
    var uploadPopTitle = document.getElementById("uploadQueueTitle");
    var uploadPopList = document.getElementById("uploadQueueList");
    var uploadPopClearBtn = document.getElementById("uploadQueueClearBtn");

    var dlPopover = document.getElementById("downloadQueuePopover");
    var dlPopTitle = document.getElementById("downloadQueueTitle");
    var dlPopList = document.getElementById("downloadQueueList");
    var dlPopClearBtn = document.getElementById("downloadQueueClearBtn");
    var dlPopOpenTabBtn = document.getElementById("downloadQueueOpenTabBtn");
    var dlPopPauseBtn = document.getElementById("downloadQueuePauseBtn");

    var minimizedEdits = [];
    var activeExportJobs = [];
    var uploadItems = []; // [{ id, name, status: 'queued'|'uploading'|'encrypting'|'done'|'duplicate'|'failed', progress, error }]
    var uploadPopupOpen = false;
    var autoClearTimer = 0;

    var downloadJobs = []; // recent + active download jobs
    var downloadCounts = { active: 0, paused: 0, allPaused: false, completed: 0, failed: 0 };
    var dlPopupOpen = false;
    var miniAudioOpen = false;

    function closeDownloadPopup() {
      dlPopupOpen = false;
      if (dlPopover) dlPopover.hidden = true;
    }

    function openDownloadPopup(anchorEl) {
      if (!dlPopover) return;
      dlPopupOpen = true;
      renderDownloadPopup();
      dlPopover.hidden = false;
      var rect = (anchorEl && anchorEl.getBoundingClientRect)
        ? anchorEl.getBoundingClientRect()
        : (container ? container.getBoundingClientRect() : { left: 16, right: 240, top: 200, bottom: 260 });
      if (window.VP_UI && window.VP_UI.positionPopover) {
        window.VP_UI.positionPopover(dlPopover, rect, { side: "right", width: 356, maxHeight: 420 });
      }
    }

    if (window.VP_UI && window.VP_UI.bindDismissable && dlPopover) {
      window.VP_UI.bindDismissable(
        dlPopover,
        function () { return listEl ? listEl.querySelector("[data-download-batch]") : null; },
        function () { return dlPopupOpen; },
        closeDownloadPopup
      );
    }

    if (dlPopClearBtn) {
      dlPopClearBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (typeof opts.onClearDownloads === "function") opts.onClearDownloads();
      });
    }
    if (dlPopPauseBtn) {
      dlPopPauseBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (typeof opts.onTogglePauseAllDownloads === "function") opts.onTogglePauseAllDownloads();
      });
    }
    if (dlPopOpenTabBtn) {
      dlPopOpenTabBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeDownloadPopup();
        if (typeof opts.onOpenDownloads === "function") opts.onOpenDownloads();
      });
    }

    function computeDownloadSummary() {
      if (!downloadJobs.length && !downloadCounts.active) return null;
      var active = downloadCounts.active || 0;
      var done = 0;
      var failed = 0;
      var sumPct = 0;
      var actCnt = 0;
      downloadJobs.forEach(function (j) {
        if (j.status === "queued" || j.status === "paused" || j.status === "downloading" || j.status === "ingesting") {
          actCnt += 1;
          sumPct += clamp(Number(j.progress_pct) || 0, 0, 100);
        } else if (j.status === "done") {
          done += 1;
        } else if (j.status === "failed" || j.status === "canceled") {
          failed += 1;
        }
      });
      var effActive = Math.max(active, actCnt);
      var runningCnt = 0;
      var pausedCnt = 0;
      downloadJobs.forEach(function (j) {
        if (j.status === "downloading" || j.status === "ingesting" || j.status === "queued" || j.status === "sleeping") runningCnt += 1;
        else if (j.status === "paused") pausedCnt += 1;
      });
      var allPausedOnly = (runningCnt === 0 && (pausedCnt > 0 || !!downloadCounts.allPaused) && effActive > 0);
      var pct = actCnt > 0 ? (sumPct / actCnt) : (effActive > 0 ? (allPausedOnly ? 0 : 10) : 100);
      return {
        total: Math.max(downloadJobs.length, effActive),
        active: effActive,
        running: runningCnt,
        paused: pausedCnt,
        allPausedOnly: allPausedOnly,
        done: Math.max(done, downloadCounts.completed || 0),
        failed: Math.max(failed, downloadCounts.failed || 0),
        pct: pct,
      };
    }

    function renderDownloadPopup() {
      if (!dlPopList) return;
      var sum = computeDownloadSummary();
      if (dlPopTitle) {
        if (!sum) dlPopTitle.textContent = "다운로드 대기열";
        else if (sum.active > 0) dlPopTitle.textContent = "다운로드 " + sum.active + "개 진행 중";
        else if (sum.failed > 0) dlPopTitle.textContent = "다운로드 · 실패 " + sum.failed + "건";
        else dlPopTitle.textContent = "다운로드 완료 (" + sum.done + "건)";
      }
      if (dlPopPauseBtn) {
        var isAllPaused = !!downloadCounts.allPaused;
        dlPopPauseBtn.textContent = isAllPaused ? "전체 재개" : "전체 일시정지";
        dlPopPauseBtn.setAttribute("aria-pressed", isAllPaused ? "true" : "false");
        dlPopPauseBtn.classList.toggle("is-paused", isAllPaused);
      }
      if (dlPopClearBtn) {
        dlPopClearBtn.hidden = !sum || (sum.done === 0);
      }
      dlPopList.textContent = "";
      var shown = downloadJobs.slice(0, 12);
      if (!shown.length) {
        var empty = document.createElement("div");
        empty.className = "upq-empty";
        empty.textContent = "표시할 다운로드가 없습니다.";
        dlPopList.appendChild(empty);
        return;
      }
      shown.forEach(function (job) {
        var row = document.createElement("div");
        row.className = "upq-row is-" + (job.status || "queued");
        var top = document.createElement("div");
        top.className = "upq-row-top";
        var name = document.createElement("span");
        name.className = "upq-name";
        name.textContent = job.title || job.url || "다운로드";
        name.title = job.title || job.url || "";
        var badge = document.createElement("span");
        badge.className = "upq-badge";
        var isAct = job.status === "queued" || job.status === "paused" || job.status === "downloading" || job.status === "ingesting";
        if (job.status === "downloading") badge.textContent = Math.round(job.progress_pct || 0) + "%";
        else if (job.status === "ingesting") badge.textContent = "암호화";
        else if (job.status === "paused") badge.textContent = "일시정지";
        else if (job.status === "queued") badge.textContent = "대기";
        else if (job.status === "done") badge.textContent = "완료";
        else if (job.status === "canceled") badge.textContent = "취소";
        else badge.textContent = "실패";
        top.appendChild(name);
        top.appendChild(badge);
        row.appendChild(top);

        if (isAct) {
          var bar = document.createElement("div");
          bar.className = "upq-bar";
          var fill = document.createElement("div");
          fill.className = "upq-fill";
          fill.style.width = Math.max(4, Math.min(100, Math.round(job.progress_pct || 0))) + "%";
          bar.appendChild(fill);
          row.appendChild(bar);
        }

        var actRow = document.createElement("div");
        actRow.className = "dlq-row-acts";
        if (job.error_message && (job.status === "failed" || job.status === "canceled")) {
          var err = document.createElement("span");
          err.className = "upq-err";
          err.textContent = job.error_message;
          actRow.appendChild(err);
        } else if (job.format_label) {
          var meta = document.createElement("span");
          meta.className = "dlq-meta";
          meta.textContent = [job.format_label, job.speed_text, job.eta_text ? ("ETA " + job.eta_text) : ""].filter(Boolean).join(" · ");
          actRow.appendChild(meta);
        }

        if (isAct && typeof opts.onCancelDownload === "function") {
          var cBtn = document.createElement("button");
          cBtn.type = "button";
          cBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          cBtn.textContent = "취소";
          cBtn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            opts.onCancelDownload(job.id);
          });
          actRow.appendChild(cBtn);
        } else if ((job.status === "failed" || job.status === "canceled") && typeof opts.onRetryDownload === "function") {
          var rBtn = document.createElement("button");
          rBtn.type = "button";
          rBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
          rBtn.textContent = "재시도";
          rBtn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            opts.onRetryDownload(job.id);
          });
          actRow.appendChild(rBtn);
        }
        row.appendChild(actRow);
        dlPopList.appendChild(row);
      });
    }

    function buildDownloadBatchTile(sum) {
      var tile = document.createElement("div");
      tile.className = "tb-tile exporting tb-download-batch" + (sum.active === 0 ? " is-settled" : "") + (sum.failed > 0 && sum.active === 0 ? " is-failed" : "");
      tile.setAttribute("data-download-batch", "1");
      tile.setAttribute("role", "button");
      tile.setAttribute("aria-haspopup", "dialog");
      tile.setAttribute("aria-expanded", dlPopupOpen ? "true" : "false");
      tile.tabIndex = 0;

      var head = document.createElement("div");
      head.className = "tb-tile-head";

      if (sum.active > 0 && !sum.allPausedOnly) {
        var spin = document.createElement("span");
        spin.className = "spinner tiny";
        head.appendChild(spin);
      } else {
        var ico = document.createElement("span");
        ico.className = "tb-type-ico";
        ico.innerHTML = '<svg><use href="#i-download"/></svg>';
        head.appendChild(ico);
      }

      var titleEl = document.createElement("span");
      titleEl.className = "tb-tile-title";
      if (sum.allPausedOnly) {
        titleEl.textContent = "다운로드 " + sum.active + "개 일시정지";
      } else if (sum.active > 0) {
        titleEl.textContent = "다운로드 " + sum.active + "개 진행 중";
      } else if (sum.failed > 0) {
        titleEl.textContent = "다운로드 실패 " + sum.failed + "건";
      } else {
        titleEl.textContent = "다운로드 완료 (" + sum.done + "건)";
      }
      head.appendChild(titleEl);

      var pct = document.createElement("span");
      pct.className = "tb-export-pct";
      pct.textContent = sum.active > 0
        ? (Math.max(0, Math.min(100, Math.round(sum.pct))) + "%")
        : (sum.failed > 0 ? "확인" : "완료");
      head.appendChild(pct);
      tile.appendChild(head);

      var bar = document.createElement("div");
      bar.className = "tb-export-bar";
      var fill = document.createElement("div");
      fill.className = "tb-export-fill" + (sum.failed > 0 && sum.active === 0 ? " danger" : "");
      fill.style.width = Math.max(4, Math.min(100, Math.round(sum.pct))) + "%";
      bar.appendChild(fill);
      tile.appendChild(bar);

      function toggle(ev) {
        ev.stopPropagation();
        if (dlPopupOpen) closeDownloadPopup();
        else openDownloadPopup(tile);
      }
      tile.addEventListener("click", toggle);
      tile.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          toggle(ev);
        }
      });
      return tile;
    }

    function closeUploadPopup() {
      uploadPopupOpen = false;
      if (uploadPopover) uploadPopover.hidden = true;
    }

    function openUploadPopup(anchorEl) {
      if (!uploadPopover) return;
      uploadPopupOpen = true;
      renderUploadPopup();
      uploadPopover.hidden = false;
      var rect = (anchorEl && anchorEl.getBoundingClientRect)
        ? anchorEl.getBoundingClientRect()
        : (container ? container.getBoundingClientRect() : { left: 16, right: 240, top: 200, bottom: 260 });
      if (window.VP_UI && window.VP_UI.positionPopover) {
        window.VP_UI.positionPopover(uploadPopover, rect, { side: "right", width: 340, maxHeight: 400 });
      }
    }

    if (window.VP_UI && window.VP_UI.bindDismissable && uploadPopover) {
      window.VP_UI.bindDismissable(
        uploadPopover,
        function () { return listEl ? listEl.querySelector("[data-upload-batch]") : null; },
        function () { return uploadPopupOpen; },
        closeUploadPopup
      );
    }

    if (uploadPopClearBtn) {
      uploadPopClearBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        clearTimeout(autoClearTimer);
        uploadItems = uploadItems.filter(function (u) {
          return u.status === "queued" || u.status === "uploading" || u.status === "encrypting";
        });
        if (!uploadItems.length) closeUploadPopup();
        if (typeof opts.onClearUploads === "function") opts.onClearUploads();
        render();
      });
    }

    function computeUploadSummary() {
      if (!uploadItems.length) return null;
      var total = uploadItems.length;
      var active = 0;
      var done = 0;
      var failed = 0;
      var sumPct = 0;
      uploadItems.forEach(function (u) {
        if (u.status === "queued" || u.status === "uploading" || u.status === "encrypting") {
          active += 1;
          sumPct += clamp(Number(u.progress) || 0, 0, 100);
        } else if (u.status === "done" || u.status === "duplicate") {
          done += 1;
          sumPct += 100;
        } else if (u.status === "failed") {
          failed += 1;
          sumPct += 100;
        }
      });
      return {
        total: total,
        active: active,
        done: done,
        failed: failed,
        pct: total ? (sumPct / total) : 0,
      };
    }

    function renderUploadPopup() {
      if (!uploadPopList) return;
      var sum = computeUploadSummary();
      if (uploadPopTitle) {
        if (!sum) uploadPopTitle.textContent = "업로드 대기열";
        else if (sum.active > 0) uploadPopTitle.textContent = "업로드 중 (" + (sum.done + sum.failed) + "/" + sum.total + ")";
        else if (sum.failed > 0) uploadPopTitle.textContent = "업로드 완료 · 실패 " + sum.failed + "건";
        else uploadPopTitle.textContent = "업로드 완료 (" + sum.done + "건)";
      }
      if (uploadPopClearBtn) {
        uploadPopClearBtn.hidden = !sum || (sum.done + sum.failed) === 0;
      }
      uploadPopList.textContent = "";
      uploadItems.forEach(function (item) {
        var row = document.createElement("div");
        row.className = "upq-row status-" + item.status;
        row.setAttribute("data-upq-id", item.id);

        var top = document.createElement("div");
        top.className = "upq-row-top";

        var name = document.createElement("span");
        name.className = "upq-name";
        name.textContent = item.name || "파일";
        name.title = item.name || "";
        top.appendChild(name);

        var badge = document.createElement("span");
        badge.className = "upq-badge " + item.status;
        if (item.status === "queued") badge.textContent = "대기";
        else if (item.status === "uploading") badge.textContent = "업로드 중 " + Math.round(item.progress || 0) + "%";
        else if (item.status === "encrypting") badge.textContent = "암호화 중";
        else if (item.status === "done") badge.textContent = "성공";
        else if (item.status === "duplicate") badge.textContent = "성공 (중복)";
        else badge.textContent = "실패";
        top.appendChild(badge);
        row.appendChild(top);

        if (item.status === "uploading" || item.status === "encrypting" || item.status === "queued") {
          var bar = document.createElement("div");
          bar.className = "upq-bar";
          var fill = document.createElement("div");
          fill.className = "upq-fill";
          fill.style.width = Math.max(4, Math.min(100, Math.round(item.progress || 0))) + "%";
          bar.appendChild(fill);
          row.appendChild(bar);
        }

        if (item.status === "failed" && item.error) {
          var err = document.createElement("div");
          err.className = "upq-error";
          err.textContent = "실패 · " + item.error;
          row.appendChild(err);
        }

        uploadPopList.appendChild(row);
      });
    }

    function buildUploadBatchTile(sum) {
      var tile = document.createElement("div");
      tile.className = "tb-tile uploading" + (sum.failed > 0 && sum.active === 0 ? " has-error" : "");
      tile.setAttribute("data-upload-batch", "1");
      tile.setAttribute("role", "button");
      tile.setAttribute("aria-haspopup", "dialog");
      tile.setAttribute("aria-expanded", uploadPopupOpen ? "true" : "false");
      tile.tabIndex = 0;

      var head = document.createElement("div");
      head.className = "tb-tile-head";

      if (sum.active > 0) {
        var spin = document.createElement("span");
        spin.className = "spinner tiny";
        head.appendChild(spin);
      } else {
        var ico = document.createElement("span");
        ico.className = "tb-type-ico";
        ico.innerHTML = sum.failed > 0 ? '<svg><use href="#i-x"/></svg>' : '<svg><use href="#i-check"/></svg>';
        head.appendChild(ico);
      }

      var titleEl = document.createElement("span");
      titleEl.className = "tb-tile-title";
      if (sum.active > 0) {
        titleEl.textContent = sum.total > 1
          ? ("업로드 중 (" + Math.min(sum.done + sum.failed + 1, sum.total) + "/" + sum.total + ")")
          : "업로드 중";
      } else if (sum.failed > 0) {
        titleEl.textContent = "업로드 실패 " + sum.failed + "건";
      } else {
        titleEl.textContent = "업로드 완료 (" + sum.done + "건)";
      }
      head.appendChild(titleEl);

      var pct = document.createElement("span");
      pct.className = "tb-export-pct";
      pct.textContent = sum.active > 0
        ? (Math.max(0, Math.min(100, Math.round(sum.pct))) + "%")
        : (sum.failed > 0 ? "확인" : "완료");
      head.appendChild(pct);
      tile.appendChild(head);

      var bar = document.createElement("div");
      bar.className = "tb-export-bar";
      var fill = document.createElement("div");
      fill.className = "tb-export-fill" + (sum.failed > 0 && sum.active === 0 ? " danger" : "");
      fill.style.width = Math.max(4, Math.min(100, Math.round(sum.pct))) + "%";
      bar.appendChild(fill);
      tile.appendChild(bar);

      function toggle(ev) {
        ev.stopPropagation();
        if (uploadPopupOpen) closeUploadPopup();
        else openUploadPopup(tile);
      }
      tile.addEventListener("click", toggle);
      tile.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          toggle(ev);
        }
      });
      return tile;
    }

    function buildPreviewStage(snap) {
      var stage = document.createElement("div");
      stage.className = "tb-tile-stage";

      var ed = snap.editState || {};
      var rot = ((Number(ed.rotate) || 0) % 360 + 360) % 360;
      var flipH = !!ed.flipH;
      var flipV = !!ed.flipV;

      var rawW = Number(snap.width) || 16;
      var rawH = Number(snap.height) || 9;
      var dispW = (rot === 90 || rot === 270) ? rawH : rawW;
      var dispH = (rot === 90 || rot === 270) ? rawW : rawH;
      var mediaAr = clamp(dispW / Math.max(1, dispH), 0.35, 3.0);

      var stageAr = 16 / 9;
      var boxWFrac, boxHFrac, boxLFrac, boxTFrac;
      if (mediaAr >= stageAr) {
        boxWFrac = 1;
        boxHFrac = stageAr / mediaAr;
        boxLFrac = 0;
        boxTFrac = (1 - boxHFrac) / 2;
      } else {
        boxHFrac = 1;
        boxWFrac = mediaAr / stageAr;
        boxTFrac = 0;
        boxLFrac = (1 - boxWFrac) / 2;
      }

      var mediaFrame = document.createElement("div");
      mediaFrame.className = "tb-media-frame";
      mediaFrame.style.left = (boxLFrac * 100).toFixed(2) + "%";
      mediaFrame.style.top = (boxTFrac * 100).toFixed(2) + "%";
      mediaFrame.style.width = (boxWFrac * 100).toFixed(2) + "%";
      mediaFrame.style.height = (boxHFrac * 100).toFixed(2) + "%";

      var img = document.createElement("img");
      img.className = "tb-tile-thumb";
      img.src = snap.thumbUrl || "";
      img.alt = "";
      img.loading = "lazy";

      var tf = [];
      if (rot) tf.push("rotate(" + rot + "deg)");
      if (flipH) tf.push("scaleX(-1)");
      if (flipV) tf.push("scaleY(-1)");
      if (rot === 90 || rot === 270) {
        img.style.width = (dispH / Math.max(1, dispW) * 100).toFixed(2) + "%";
        img.style.height = (dispW / Math.max(1, dispH) * 100).toFixed(2) + "%";
      }
      if (tf.length) img.style.transform = tf.join(" ");
      mediaFrame.appendChild(img);

      if (ed.crop && isFinite(ed.crop.w) && isFinite(ed.crop.h)) {
        var cx = clamp(Number(ed.crop.x) || 0, 0, 0.95);
        var cy = clamp(Number(ed.crop.y) || 0, 0, 0.95);
        var cw = clamp(Number(ed.crop.w) || 1, 0.05, 1 - cx);
        var ch = clamp(Number(ed.crop.h) || 1, 0.05, 1 - cy);

        var cropWrap = document.createElement("div");
        cropWrap.className = "tb-crop-wrap";

        var mTop = document.createElement("div");
        mTop.className = "tb-crop-mask";
        mTop.style.cssText = "left:0;top:0;width:100%;height:" + (cy * 100).toFixed(2) + "%;";

        var mBot = document.createElement("div");
        mBot.className = "tb-crop-mask";
        mBot.style.cssText = "left:0;top:" + ((cy + ch) * 100).toFixed(2) + "%;width:100%;height:" + (Math.max(0, 1 - cy - ch) * 100).toFixed(2) + "%;";

        var mLeft = document.createElement("div");
        mLeft.className = "tb-crop-mask";
        mLeft.style.cssText = "left:0;top:" + (cy * 100).toFixed(2) + "%;width:" + (cx * 100).toFixed(2) + "%;height:" + (ch * 100).toFixed(2) + "%;";

        var mRight = document.createElement("div");
        mRight.className = "tb-crop-mask";
        mRight.style.cssText = "left:" + ((cx + cw) * 100).toFixed(2) + "%;top:" + (cy * 100).toFixed(2) + "%;width:" + (Math.max(0, 1 - cx - cw) * 100).toFixed(2) + "%;height:" + (ch * 100).toFixed(2) + "%;";

        var rect = document.createElement("div");
        rect.className = "tb-crop-rect";
        rect.style.left = (cx * 100).toFixed(2) + "%";
        rect.style.top = (cy * 100).toFixed(2) + "%";
        rect.style.width = (cw * 100).toFixed(2) + "%";
        rect.style.height = (ch * 100).toFixed(2) + "%";

        cropWrap.appendChild(mTop);
        cropWrap.appendChild(mBot);
        cropWrap.appendChild(mLeft);
        cropWrap.appendChild(mRight);
        cropWrap.appendChild(rect);
        mediaFrame.appendChild(cropWrap);
      }

      stage.appendChild(mediaFrame);

      var modeBadge = document.createElement("span");
      modeBadge.className = "tb-mode-badge " + (snap.restoreMode === "mini" ? "mini" : "full");
      modeBadge.textContent = snap.restoreMode === "mini" ? "미니창" : "전체화면";
      stage.appendChild(modeBadge);

      if (ed.mute) {
        var muteBadge = document.createElement("span");
        muteBadge.className = "tb-mute-badge";
        muteBadge.title = "음소거";
        muteBadge.innerHTML = '<svg><use href="#i-mute"/></svg>';
        stage.appendChild(muteBadge);
      }

      var dur = Number(snap.durationSec) || 0;
      var ts = Number(ed.trimStart) || 0;
      var te = (ed.trimEnd !== null && ed.trimEnd !== undefined) ? Number(ed.trimEnd) : dur;
      if (snap.mediaKind !== "photo" && dur > 0.2 && (ts > 0.05 || (te > 0 && te < dur - 0.05))) {
        var trimBar = document.createElement("div");
        trimBar.className = "tb-trim-bar";
        var trimRange = document.createElement("div");
        trimRange.className = "tb-trim-range";
        var sPct = clamp((ts / dur) * 100, 0, 98);
        var ePct = clamp((te / dur) * 100, sPct + 2, 100);
        trimRange.style.left = sPct.toFixed(1) + "%";
        trimRange.style.width = (ePct - sPct).toFixed(1) + "%";
        trimBar.appendChild(trimRange);
        stage.appendChild(trimBar);
        stage.classList.add("has-trim");
      }

      var sumBar = document.createElement("div");
      sumBar.className = "tb-tile-summary";
      sumBar.textContent = snap.summary || (snap.mediaKind === "photo" ? "사진 편집 중" : "편집 중");
      stage.appendChild(sumBar);

      return stage;
    }

    function buildEditTile(snap) {
      var tile = document.createElement("div");
      tile.className = "tb-tile";
      tile.setAttribute("data-min-media", snap.mediaId);
      tile.setAttribute("data-restore-mode", snap.restoreMode || "full");
      tile.setAttribute("role", "button");
      tile.tabIndex = 0;

      // Clean Stage Manager window header — NO decorative 3 dots!
      var head = document.createElement("div");
      head.className = "tb-tile-head";

      var typeIcon = document.createElement("span");
      typeIcon.className = "tb-type-ico";
      typeIcon.innerHTML = snap.mediaKind === "photo"
        ? '<svg><use href="#i-frame"/></svg>'
        : '<svg><use href="#i-library"/></svg>';
      head.appendChild(typeIcon);

      var titleEl = document.createElement("span");
      titleEl.className = "tb-tile-title";
      titleEl.textContent = snap.title || "편집 중";
      head.appendChild(titleEl);

      var modeIco = document.createElement("span");
      modeIco.className = "tb-mode-ico";
      modeIco.title = snap.restoreMode === "mini" ? "미니창으로 복원" : "전체화면으로 복원";
      modeIco.textContent = snap.restoreMode === "mini" ? "❐" : "⤢";
      head.appendChild(modeIco);

      var closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "tb-tile-close";
      closeBtn.title = "편집 닫기";
      closeBtn.setAttribute("aria-label", "편집 닫기");
      closeBtn.innerHTML = '<svg><use href="#i-x"/></svg>';
      closeBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (typeof opts.onRemove === "function") opts.onRemove(snap.mediaId);
      });
      head.appendChild(closeBtn);
      tile.appendChild(head);

      tile.appendChild(buildPreviewStage(snap));

      tile.addEventListener("click", function () {
        if (typeof opts.onRestore === "function") opts.onRestore(snap);
      });
      tile.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          if (typeof opts.onRestore === "function") opts.onRestore(snap);
        }
      });

      return tile;
    }

    function buildExportTile(job) {
      var tile = document.createElement("div");
      tile.className = "tb-tile exporting";
      tile.setAttribute("data-export-job", job.id);

      var head = document.createElement("div");
      head.className = "tb-tile-head";

      var spin = document.createElement("span");
      spin.className = "spinner tiny";
      head.appendChild(spin);

      var titleEl = document.createElement("span");
      titleEl.className = "tb-tile-title";
      titleEl.textContent = job.title || "내보내는 중";
      head.appendChild(titleEl);

      var pct = document.createElement("span");
      pct.className = "tb-export-pct";
      pct.textContent = Math.max(0, Math.min(100, Math.round(job.progress || 0))) + "%";
      head.appendChild(pct);
      tile.appendChild(head);

      var bar = document.createElement("div");
      bar.className = "tb-export-bar";
      var fill = document.createElement("div");
      fill.className = "tb-export-fill";
      fill.style.width = Math.max(4, Math.min(100, Math.round(job.progress || 0))) + "%";
      bar.appendChild(fill);
      tile.appendChild(bar);

      tile.addEventListener("click", function () {
        if (typeof opts.onOpenJobs === "function") opts.onOpenJobs();
      });
      return tile;
    }

    function renderJobsMinimized() {
      if (!jobsMinSection || !jobsMinList) return;
      if (!minimizedEdits.length) {
        jobsMinSection.hidden = true;
        jobsMinList.textContent = "";
        return;
      }
      jobsMinSection.hidden = false;
      if (jobsMinCount) jobsMinCount.textContent = String(minimizedEdits.length);
      jobsMinList.textContent = "";

      minimizedEdits.forEach(function (snap) {
        var row = document.createElement("div");
        row.className = "jobs-min-card";
        row.setAttribute("data-jobs-min-media", snap.mediaId);

        var thumbWrap = document.createElement("div");
        thumbWrap.className = "jobs-min-preview";
        thumbWrap.appendChild(buildPreviewStage(snap));
        row.appendChild(thumbWrap);

        var info = document.createElement("div");
        info.className = "jobs-min-info";
        var t = document.createElement("div");
        t.className = "jobs-min-title";
        t.textContent = snap.title || "편집 중";
        var meta = document.createElement("div");
        meta.className = "jobs-min-meta";
        meta.textContent = (snap.restoreMode === "mini" ? "미니창" : "전체화면") + " · " + (snap.summary || "편집 중");
        info.appendChild(t);
        info.appendChild(meta);
        row.appendChild(info);

        var acts = document.createElement("div");
        acts.className = "jobs-min-acts";
        var restoreBtn = document.createElement("button");
        restoreBtn.type = "button";
        restoreBtn.className = "uk-btn uk-btn-primary uk-btn-xs";
        restoreBtn.textContent = "복원";
        restoreBtn.addEventListener("click", function () {
          if (typeof opts.onRestore === "function") opts.onRestore(snap);
        });
        var closeBtn = document.createElement("button");
        closeBtn.type = "button";
        closeBtn.className = "uk-btn uk-btn-ghost uk-btn-xs";
        closeBtn.textContent = "닫기";
        closeBtn.addEventListener("click", function () {
          if (typeof opts.onRemove === "function") opts.onRemove(snap.mediaId);
        });
        acts.appendChild(restoreBtn);
        acts.appendChild(closeBtn);
        row.appendChild(acts);

        jobsMinList.appendChild(row);
      });
    }

    function render() {
      var upSum = computeUploadSummary();
      var dlSum = computeDownloadSummary();
      var total = minimizedEdits.length + activeExportJobs.length + (upSum ? 1 : 0) + (dlSum ? 1 : 0) + (miniAudioOpen ? 1 : 0);
      if (container) container.hidden = total === 0;
      if (countEl) countEl.textContent = total > 0 ? String(total) : "";


      if (listEl) {
        // F033: Reconcile tiles by stable data-tile-key so 700ms polling never destroys
        // an existing tile or drops an in-flight click on its × close button.
        var desired = [];
        if (upSum) {
          desired.push({
            key: "upload",
            sig: "up:" + upSum.active + ":" + upSum.done + ":" + upSum.failed + ":" + Math.round(upSum.pct || 0),
            build: function () { return buildUploadBatchTile(upSum); },
          });
        }
        if (dlSum) {
          desired.push({
            key: "download",
            sig: "dl:" + dlSum.active + ":" + (dlSum.allPausedOnly ? 1 : 0) + ":" + dlSum.done + ":" + dlSum.failed + ":" + Math.round(dlSum.pct || 0),
            build: function () { return buildDownloadBatchTile(dlSum); },
          });
        }
        minimizedEdits.forEach(function (snap) {
          desired.push({
            key: "edit:" + snap.mediaId,
            sig: "ed:" + snap.mediaId + ":" + (snap.title || "") + ":" + (snap.summary || ""),
            build: function () { return buildEditTile(snap); },
          });
        });
        activeExportJobs.forEach(function (job) {
          desired.push({
            key: "export:" + job.id,
            sig: "ex:" + job.id + ":" + job.status + ":" + Math.round(job.progress || 0),
            build: function () { return buildExportTile(job); },
          });
        });

        var existingByKey = {};
        Array.prototype.slice.call(listEl.children).forEach(function (ch) {
          var k = ch.getAttribute("data-tile-key");
          if (k) existingByKey[k] = ch;
        });
        var wantedKeys = {};
        desired.forEach(function (d) { wantedKeys[d.key] = true; });
        Object.keys(existingByKey).forEach(function (k) {
          if (!wantedKeys[k] && existingByKey[k].parentNode === listEl) {
            listEl.removeChild(existingByKey[k]);
          }
        });
        desired.forEach(function (d, idx) {
          var cur = existingByKey[d.key];
          if (cur && cur.getAttribute("data-tile-sig") === d.sig) {
            // Keep exact DOM node intact (preserves hover & click targets)
            return;
          }
          var nextEl = d.build();
          nextEl.setAttribute("data-tile-key", d.key);
          nextEl.setAttribute("data-tile-sig", d.sig);
          if (cur && cur.parentNode === listEl) {
            listEl.replaceChild(nextEl, cur);
          } else if (listEl.children[idx]) {
            listEl.insertBefore(nextEl, listEl.children[idx]);
          } else {
            listEl.appendChild(nextEl);
          }
        });
      }

      if (uploadPopupOpen) {
        if (!upSum) closeUploadPopup();
        else renderUploadPopup();
      }
      if (dlPopupOpen) {
        if (!dlSum) closeDownloadPopup();
        else renderDownloadPopup();
      }

      if (mobileDock) {
        mobileDock.textContent = "";
        if (minimizedEdits.length > 0) {
          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "min-mobile-pill";
          btn.textContent = "편집 중 " + minimizedEdits.length + "개 · 복원";
          btn.addEventListener("click", function () {
            if (typeof opts.onRestore === "function") opts.onRestore(minimizedEdits[0]);
          });
          mobileDock.appendChild(btn);
        }
      }

      renderJobsMinimized();
    }

    function scheduleAutoClearIfAllSucceeded() {
      clearTimeout(autoClearTimer);
      var sum = computeUploadSummary();
      // NEVER auto-clear if any item failed or is still active!
      if (sum && sum.active === 0 && sum.failed === 0 && sum.done > 0) {
        autoClearTimer = setTimeout(function () {
          var nowSum = computeUploadSummary();
          if (nowSum && nowSum.active === 0 && nowSum.failed === 0 && !uploadPopupOpen) {
            uploadItems = [];
            render();
          }
        }, 2600);
      }
    }

    return {
      setMinimizedEdits: function (list) {
        minimizedEdits = Array.isArray(list) ? list.slice() : [];
        render();
      },
      setActiveJobs: function (jobs) {
        var all = Array.isArray(jobs) ? jobs : [];
        activeExportJobs = all.filter(function (j) {
          return j && j.kind !== "upload" && (j.status === "queued" || j.status === "running");
        });
        render();
      },
      upsertUploadItem: function (item) {
        clearTimeout(autoClearTimer);
        var idx = -1;
        for (var i = 0; i < uploadItems.length; i++) {
          if (uploadItems[i].id === item.id) { idx = i; break; }
        }
        if (idx >= 0) uploadItems[idx] = Object.assign({}, uploadItems[idx], item);
        else uploadItems.push(Object.assign({ progress: 0, error: "" }, item));
        render();
        scheduleAutoClearIfAllSucceeded();
      },
      openUploadPopup: function () {
        var tile = listEl ? listEl.querySelector("[data-upload-batch]") : null;
        openUploadPopup(tile);
      },
      closeUploadPopup: closeUploadPopup,
      // Drop only upload entries (logout / user switch) and close the queue popup.
      clearUploads: function () {
        clearTimeout(autoClearTimer);
        uploadItems = [];
        closeUploadPopup();
        render();
      },
      setMiniAudioOpen: function (isOpen) {
        miniAudioOpen = !!isOpen;
        render();
      },
      setDownloadJobs: function (jobs, counts) {
        downloadJobs = Array.isArray(jobs) ? jobs.slice() : [];
        downloadCounts = counts || { active: 0, completed: 0, failed: 0 };
        render();
      },
      openDownloadPopup: function () {
        var tile = listEl ? listEl.querySelector("[data-download-batch]") : null;
        openDownloadPopup(tile);
      },
      closeDownloadPopup: closeDownloadPopup,
      clear: function () {
        clearTimeout(autoClearTimer);
        minimizedEdits = [];
        activeExportJobs = [];
        uploadItems = [];
        downloadJobs = [];
        downloadCounts = { active: 0, completed: 0, failed: 0 };
        miniAudioOpen = false;
        closeUploadPopup();
        closeDownloadPopup();
        render();
      },
      render: render,
    };
  }

  window.VP_TASKBAR = {
    create: createTaskbar,
  };
})();
