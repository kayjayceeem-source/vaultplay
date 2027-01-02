/* KeepPlay top-bar activity center: downloads, uploads, and editing jobs in one popover. */
(function () {
  "use strict";

  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

  function createTaskbar(opts) {
    opts = opts || {};
    var mobileDock = document.getElementById("minDockMobile");
    var jobsMinSection = document.getElementById("jobsMinimizedSection");
    var jobsMinList = document.getElementById("jobsMinimizedList");
    var jobsMinCount = document.getElementById("jobsMinimizedCount");

    var minimizedEdits = [];
    var uploadItems = []; // [{ id, name, status: 'queued'|'uploading'|'encrypting'|'done'|'duplicate'|'failed', progress, error }]
    var autoClearTimer = 0;

    var downloadJobs = []; // recent + active download jobs
    var downloadCounts = { active: 0, paused: 0, allPaused: false, completed: 0, failed: 0 };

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


    // --- Top-bar activity center ---------------------------------------------
    var activityButton = document.getElementById("activityBtn");
    var activityPanel = document.getElementById("activityPopover");
    var activityList = document.getElementById("activityList");
    var activityOpen = false;
    var activityTimer = 0;
    var activityJobs = [];
    var activityRows = new Map();
    var activityRetryPending = {};
    var activitySession = 0;

    function actEl(tag, cls, text) {
      var node = document.createElement(tag);
      if (cls) node.className = cls;
      if (text !== undefined && text !== null) node.textContent = text;
      return node;
    }

    function actIcon(name) {
      var wrap = actEl("span", "uk-activity-type");
      var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
      svg.setAttribute("viewBox", "0 0 24 24");
      svg.setAttribute("aria-hidden", "true");
      use.setAttribute("href", "#" + name);
      svg.appendChild(use);
      wrap.appendChild(svg);
      return wrap;
    }

    function downloadGroup(status) {
      if (["queued", "downloading", "ingesting", "sleeping", "paused", "expanding"].indexOf(status) !== -1) return "active";
      if (status === "failed") return "failed";
      if (status === "done" || status === "skipped") return "done";
      return "";
    }

    function shortDownloadName(job) {
      var title = String(job.title || "");
      if (title && !/^https?:\/\//i.test(title)) return title;
      try {
        var url = new URL(job.url || title);
        return url.hostname.replace(/^www\./, "") + " · " + (url.searchParams.get("v") || url.pathname.split("/").filter(Boolean).pop() || "영상");
      } catch (_e) {
        return title || "다운로드";
      }
    }

    function collectActivity() {
      var groups = { active: [], failed: [], done: [] };
      function add(item) {
        if (groups[item.group]) groups[item.group].push(item);
      }

      downloadJobs.forEach(function (job) {
        var group = downloadGroup(job.status);
        if (!group) return;
        var detail;
        if (group === "failed") {
          detail = (job._retried ? "다시 실패 · " : "") + window.VP_DOWNLOADS.failureReason(job);
        } else if (job.status === "sleeping") {
          detail = window.VP_DOWNLOADS.statusLabel(job);
        } else if (job.status === "downloading") {
          detail = "받는 중 · " + Math.round(job.progress_pct || 0) + "%";
        } else if (job.status === "ingesting") {
          detail = "암호화 저장 중";
        } else if (job.status === "paused") {
          detail = "일시정지";
        } else if (job.status === "queued") {
          detail = "대기 중";
        } else {
          detail = job.status === "skipped" ? "이미 보관함에 있음" : "완료";
        }
        var item = {
          key: "download:" + job.id,
          group: group,
          icon: (job.preset === "mp3" || job.preset === "audio_best") ? "i-music" : "i-download",
          title: shortDownloadName(job),
          detail: detail,
          progress: group === "active" ? Number(job.progress_pct || 0) : null,
          pending: !!job._retryPending,
          sleep: job.status === "sleeping",
          wake: job.wake_at || ""
        };
        if (group === "failed") {
          item.action = "재시도";
          item.actionId = "activity-retry";
          item.run = function () { if (opts.onRetryDownload) opts.onRetryDownload(job.id); };
        } else if (group === "active") {
          item.action = "취소";
          item.actionId = "activity-cancel";
          item.run = function () { if (opts.onCancelDownload) opts.onCancelDownload(job.id); };
        } else {
          item.action = "보기";
          item.actionId = "activity-view";
          item.run = function () {
            closeActivity(false);
            var mid = job.media_ids && job.media_ids[0];
            if (mid && opts.onViewMedia) opts.onViewMedia(mid);
            else if (opts.onOpenDownloads) opts.onOpenDownloads();
          };
        }
        add(item);
      });

      uploadItems.forEach(function (up) {
        var group = up.status === "failed" ? "failed" :
          (up.status === "done" || up.status === "duplicate") ? "done" : "active";
        add({
          key: "upload:" + up.id,
          group: group,
          icon: "i-upload",
          title: up.name || "업로드",
          detail: group === "failed" ? (window.VP_DOWNLOADS.failureReason(up.error || "")) :
            group === "done" ? "업로드 완료" : "업로드 중 · " + Math.round(up.progress || 0) + "%",
          progress: group === "active" ? Number(up.progress || 0) : null,
          action: group === "failed" ? "다시 선택" : group === "done" ? "보기" : "",
          actionId: group === "failed" ? "activity-upload-retry" : "activity-view",
          run: function () {
            closeActivity(false);
            if (group === "failed" && opts.onChooseUpload) opts.onChooseUpload();
            else if (opts.onOpenLibrary) opts.onOpenLibrary();
          }
        });
      });

      activityJobs.forEach(function (job) {
        var group = (job.status === "queued" || job.status === "running") ? "active" :
          job.status === "failed" ? "failed" : job.status === "done" ? "done" : "";
        if (!group) return;
        var pendingKey = job.kind + ":" + job.id;
        var item = {
          key: pendingKey,
          group: group,
          icon: job.kind === "studio" ? "i-studio" : "i-edited",
          title: job.title || "편집 작업",
          detail: group === "failed" ? activityJobError(job.error) :
            group === "done" ? "완료" :
            job.status === "queued" ? "대기 중" : "편집 중 · " + Math.round(job.progress || 0) + "%",
          progress: group === "active" ? Number(job.progress || 0) : null,
          pending: !!activityRetryPending[pendingKey]
        };
        if (group === "failed" && job.kind === "edit") {
          item.action = "재시도";
          item.actionId = "activity-retry";
          item.run = function () { retryActivityEdit(job); };
        } else if (group === "active" || group === "failed") {
          if (group === "active" && opts.onCancelActivityJob) {
            item.action = "취소";
            item.actionId = "activity-cancel";
            item.run = function () { opts.onCancelActivityJob(job); };
          } else {
            item.action = "보기";
            item.actionId = "activity-view";
            item.run = function () { closeActivity(false); if (opts.onOpenJobs) opts.onOpenJobs(); };
          }
        } else {
          item.action = "보기";
          item.actionId = "activity-view";
          item.run = function () {
            closeActivity(false);
            if (job.mediaId && opts.onViewMedia) opts.onViewMedia(job.mediaId);
            else if (opts.onOpenJobs) opts.onOpenJobs();
          };
        }
        add(item);
      });

      minimizedEdits.forEach(function (snap) {
        add({
          key: "draft:" + snap.mediaId,
          group: "active",
          icon: snap.mediaKind === "photo" ? "i-frame" : "i-edited",
          title: snap.title || "편집 중",
          detail: "편집 중 · 최소화된 작업",
          progress: null,
          action: "보기",
          actionId: "activity-restore",
          minimized: true,
          run: function () {
            closeActivity(false);
            if (opts.onRestore) opts.onRestore(snap);
          },
          remove: function () { if (opts.onRemove) opts.onRemove(snap.mediaId); }
        });
      });
      return groups;
    }

    function activityJobError(error) {
      var s = String(error || "");
      if (/[가-힣]/.test(s) && !/https?:\/\/|\/|ERROR:|Traceback/i.test(s)) return s;
      if (!s) return "작업을 완료하지 못했어요";
      var reason = window.VP_DOWNLOADS ? window.VP_DOWNLOADS.failureReason(s) : "";
      return reason && reason.indexOf("다운로드하지 못했어요") !== 0 ? reason : "작업을 완료하지 못했어요";
    }

    function retryActivityEdit(job, silent) {
      var key = job.kind + ":" + job.id;
      if (activityRetryPending[key] || !opts.onRetryActivityJob) return Promise.resolve();
      var session = activitySession;
      activityRetryPending[key] = true;
      renderActivity();
      if (!silent && opts.showToast) opts.showToast("실패 1개를 다시 시도해요", false, "activity-edit-retry");
      return Promise.resolve(opts.onRetryActivityJob(job)).then(function (ok) {
        if (session !== activitySession) return;
        delete activityRetryPending[key];
        if (ok === false && opts.showToast) opts.showToast("다시 시도하지 못했어요 — 잠시 후 다시 눌러 주세요", true, "activity-edit-retry");
        else if (!silent && opts.showToast) opts.showToast("편집 작업을 다시 대기열에 넣었어요", false, "activity-edit-retry");
        renderActivity();
      });
    }

    function buildActivityRow(item) {
      var row = actEl("div", "uk-activity-row");
      row.setAttribute("data-activity-key", item.key);
      row.setAttribute("data-activity-group", item.group);
      row.appendChild(actIcon(item.icon));
      var body = actEl("div", "uk-activity-row-body");
      var title = actEl("div", "uk-activity-row-title", item.title);
      title.title = item.title;
      body.appendChild(title);
      var detail = actEl("div", "uk-activity-detail" + (item.group === "failed" ? " uk-dl-error" : ""), item.detail);
      if (item.sleep && item.wake) detail.setAttribute("data-dl-countdown", String(Date.parse(item.wake)));
      body.appendChild(detail);
      if (item.progress !== null && item.progress !== undefined) {
        var progress = actEl("progress", "uk-activity-progress");
        progress.max = 100;
        progress.value = Math.max(0, Math.min(100, item.progress));
        progress.setAttribute("aria-label", item.title + " 진행률");
        body.appendChild(progress);
      }
      row.appendChild(body);
      if (item.action) {
        var btn = actEl("button", "uk-btn uk-btn-ghost uk-btn-xs", item.pending ? "다시 시도 중…" : item.action);
        btn.type = "button";
        btn.setAttribute("data-testid", item.actionId);
        btn.setAttribute("aria-label", item.title + " " + item.action);
        btn.disabled = !!item.pending;
        btn.setAttribute("aria-busy", item.pending ? "true" : "false");
        btn.addEventListener("click", function () {
          if (item.action === "재시도") {
            btn.disabled = true;
            btn.setAttribute("aria-busy", "true");
            btn.textContent = "다시 시도 중…";
          }
          item.run();
        });
        row.appendChild(btn);
      }
      if (item.remove) {
        var remove = actEl("button", "uk-btn uk-btn-ghost uk-btn-xs", "닫기");
        remove.type = "button";
        remove.setAttribute("data-testid", "activity-edit-close");
        remove.setAttribute("aria-label", item.title + " 편집 닫기");
        remove.addEventListener("click", item.remove);
        row.appendChild(remove);
      }
      return row;
    }

    var activitySections = {};

    // Avoid rewriting unchanged DOM on every pushed update.
    function setActivityText(el, value) {
      value = String(value);
      if (el.textContent !== value) el.textContent = value;
    }

    function setActivityAttr(el, name, value) {
      if (el.getAttribute(name) !== value) el.setAttribute(name, value);
    }

    function renderActivity() {
      if (!activityButton || !activityPanel) return;
      var groups = collectActivity();
      var visibleDownloads = downloadJobs;
      var shownDownloadActive = visibleDownloads.filter(function (j) { return downloadGroup(j.status) === "active"; }).length;
      var shownDownloadFailed = visibleDownloads.filter(function (j) { return j.status === "failed"; }).length;
      var extraActive = Math.max(0, (downloadCounts.active || 0) - shownDownloadActive);
      var activeCount = groups.active.length + extraActive;
      var failedCount = groups.failed.length;
      var running = groups.active.some(function (j) { return !j.minimized && j.detail !== "일시정지"; }) || extraActive > 0;
      var count = activeCount || failedCount;

      var badge = document.getElementById("activityCount");
      var dot = document.getElementById("activityFailureDot");
      badge.hidden = count === 0;
      setActivityText(badge, count > 99 ? "99+" : String(count));
      dot.hidden = failedCount === 0;
      activityButton.classList.toggle("is-running", running);
      var ring = activityButton.querySelector(".uk-activity-ring");
      var arc = document.getElementById("activityRingArc");
      if (ring && arc) {
        var progressJobs = groups.active.filter(function (j) {
          return !j.minimized && typeof j.progress === "number" && j.progress > 0;
        });
        var determinate = progressJobs.length > 0;
        var value = determinate
          ? progressJobs.reduce(function (sum, j) { return sum + Math.min(100, j.progress); }, 0) / progressJobs.length
          : 25;
        arc.style.strokeDasharray = "100 100";
        arc.style.strokeDashoffset = String(100 - value);
        ring.classList.toggle("is-indeterminate", !determinate);
      }
      var label = "작업 활동";
      if (activeCount) label += ", 진행 중 " + activeCount + "개";
      if (failedCount) label += ", 실패 " + failedCount + "개";
      setActivityAttr(activityButton, "aria-label", label);
      activityButton.title = label;

      if (!activityOpen) return;

      var retryAll = document.getElementById("activityRetryAllBtn");
      var retryableDownloads = shownDownloadFailed;
      var retryableEdits = groups.failed.filter(function (j) { return j.key.indexOf("edit:") === 0; });
      var downloadRetrying = downloadJobs.some(function (j) { return j._retried && downloadGroup(j.status) === "active"; });
      var editPending = Object.keys(activityRetryPending).length > 0;
      retryAll.hidden = retryableDownloads + retryableEdits.length === 0 && !downloadRetrying && !editPending;
      retryAll.disabled = (retryableDownloads + retryableEdits.length === 0) && (downloadRetrying || editPending);
      setActivityText(retryAll, retryAll.disabled ? "다시 시도 중…" : "모두 재시도");
      setActivityAttr(retryAll, "aria-busy", downloadRetrying || editPending ? "true" : "false");

      var summary = document.getElementById("activityRetrySummary");
      var summaryText = typeof opts.getRetrySummary === "function" ? opts.getRetrySummary() : "";
      setActivityText(summary, summaryText);
      summary.hidden = !summaryText;

      var wanted = new Set();
      [["active", "진행 중"], ["failed", "실패"], ["done", "완료 (최근)"]].forEach(function (def) {
        var group = def[0];
        var section = activitySections[group];
        if (!section) {
          section = actEl("section", "uk-activity-group");
          section.setAttribute("data-testid", "activity-group-" + group);
          section.appendChild(actEl("h3", "uk-activity-group-title"));
          section.appendChild(actEl("div", "uk-activity-group-list"));
          activitySections[group] = section;
          activityList.appendChild(section);
        }
        var items = groups[group];
        var limit = group === "done" ? 5 : 50;
        var heading = def[1] + " " + (items.length + (group === "active" ? extraActive : 0));
        setActivityText(section.firstChild, heading);
        section.hidden = items.length === 0;
        var list = section.lastChild;
        items.slice(0, limit).forEach(function (item, idx) {
          wanted.add(item.key);
          var sig = JSON.stringify([item.group, item.icon, item.title, item.sleep ? ["sleep", item.wake] : item.detail,
            item.progress, item.pending, item.action]);
          var existing = activityRows.get(item.key);
          var node;
          if (existing && existing.sig === sig) {
            node = existing.node;
            existing.current.item = item;
          } else if (existing && item.group === "active" && item.action === "취소"
                     && !item.pending && !item.sleep && existing.progressOnly === JSON.stringify([
                       item.group, item.icon, item.title, item.pending, item.action, item.progress !== null && item.progress !== undefined])) {
            // Keep the cancel button stable while only download progress changes.
            node = existing.node;
            existing.sig = sig;
            existing.current.item = item;
            var body = node.querySelector(".uk-activity-row-body");
            setActivityText(body.querySelector(".uk-activity-detail"), item.detail);
            var bar = body.querySelector(".uk-activity-progress");
            if (bar) bar.value = Math.max(0, Math.min(100, item.progress || 0));
          } else {
            var wrapper = buildActivityRow(item);
            var current = { item: item };
            node = wrapper;
            if (existing) existing.node.remove();
            activityRows.set(item.key, {
              node: node, sig: sig, current: current,
              progressOnly: item.group === "active" && !item.sleep
                ? JSON.stringify([item.group, item.icon, item.title, item.pending, item.action, item.progress !== null && item.progress !== undefined]) : null
            });
          }
          if (list.children[idx] !== node) list.insertBefore(node, list.children[idx] || null);
        });
      });
      activityRows.forEach(function (entry, key) {
        if (!wanted.has(key)) {
          entry.node.remove();
          activityRows.delete(key);
        }
      });

      var empty = document.getElementById("activityEmpty");
      empty.hidden = !!(groups.active.length || groups.failed.length || groups.done.length);
    }

    function positionActivity() {
      if (!activityOpen || !activityPanel || !activityButton) return;
      var anchor = activityButton;
      if (activityButton.closest(".st-topbar") && activityButton.getBoundingClientRect().width === 0) {
        anchor = document.getElementById("stProjectMoreBtn") || activityButton;
      }
      var rect = anchor.getBoundingClientRect();
      var width = Math.min(360, window.innerWidth - 16);
      activityPanel.style.width = width + "px";
      activityPanel.style.top = Math.round(rect.bottom + 8) + "px";
      activityPanel.style.left = Math.round(Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8))) + "px";
      activityPanel.style.maxHeight = Math.round(Math.min(window.innerHeight * .6, window.innerHeight - rect.bottom - 16)) + "px";
    }

    function scheduleActivityRefresh() {
      clearTimeout(activityTimer);
      activityTimer = 0;
      // Opening the panel pulls once; subsequent job changes arrive through SSE.
      if (window.VP_EVENTS && window.VP_EVENTS.isEnabled()) return;
      if (!activityOpen || document.hidden) return;
      activityTimer = setTimeout(function () {
        activityTimer = 0;
        if (!activityOpen) return;
        var session = activitySession;
        Promise.resolve(opts.onActivityRefresh ? opts.onActivityRefresh() : null)
          .catch(function () {})
          .finally(function () {
            if (session === activitySession && activityOpen) scheduleActivityRefresh();
          });
      }, 1500);
    }

    function openActivity() {
      if (!activityPanel || !activityButton) return;
      activityOpen = true;
      activityPanel.hidden = false;
      activityButton.setAttribute("aria-expanded", "true");
      positionActivity();
      renderActivity();
      if (opts.onActivityOpen) opts.onActivityOpen(true);
      if (opts.onActivityRefresh) Promise.resolve(opts.onActivityRefresh()).catch(function () {});
      scheduleActivityRefresh();
      activityPanel.focus({ preventScroll: true });
    }

    function closeActivity(restoreFocus) {
      if (!activityOpen) return;
      activityOpen = false;
      activitySession++;
      clearTimeout(activityTimer);
      activityTimer = 0;
      activityPanel.hidden = true;
      activityButton.setAttribute("aria-expanded", "false");
      if (opts.onActivityOpen) opts.onActivityOpen(false);
      if (restoreFocus) activityButton.focus({ preventScroll: true });
    }

    if (activityButton && activityPanel) {
      activityButton.addEventListener("click", function () {
        if (activityOpen) closeActivity(false);
        else openActivity();
      });
      document.addEventListener("pointerdown", function (ev) {
        if (!activityOpen) return;
        if (activityPanel.contains(ev.target) || activityButton.contains(ev.target)) return;
        if (ev.target && ev.target.closest && ev.target.closest(".toast, .toast-stack")) return;
        closeActivity(false);
      }, true);
      // The open activity popover is above the viewer; close it before any underlying layer.
      window.addEventListener("keydown", function (ev) {
        if (activityOpen && ev.key === "Escape") {
          ev.preventDefault();
          ev.stopImmediatePropagation();
          closeActivity(true);
        }
      }, true);
      window.addEventListener("resize", positionActivity);
      document.addEventListener("visibilitychange", function () {
        if (!activityOpen) return;
        if (document.hidden) {
          clearTimeout(activityTimer);
          activityTimer = 0;
        } else {
          scheduleActivityRefresh();
        }
      });

      document.getElementById("activityRetryAllBtn").addEventListener("click", function (ev) {
        var btn = ev.currentTarget;
        var failedDownloads = downloadJobs.some(function (j) { return j.status === "failed"; });
        if (!failedDownloads && opts.hasFailedDownloads) failedDownloads = opts.hasFailedDownloads();
        var edits = activityJobs.filter(function (j) { return j.kind === "edit" && j.status === "failed"; });
        if (failedDownloads && opts.onRetryAllDownloads) {
          btn.disabled = true;
          btn.textContent = "다시 시도 중…";
          btn.setAttribute("aria-busy", "true");
          opts.onRetryAllDownloads(btn);
        }
        edits.forEach(function (job, idx) {
          retryActivityEdit(job, failedDownloads || idx > 0);
        });
      });
      document.getElementById("activityDownloadsBtn").addEventListener("click", function () {
        closeActivity(false);
        if (opts.onOpenDownloads) opts.onOpenDownloads();
      });
      document.getElementById("activityJobsBtn").addEventListener("click", function () {
        closeActivity(false);
        if (opts.onOpenJobs) opts.onOpenJobs();
      });
      document.getElementById("activityPauseBtn").addEventListener("click", function () {
        if (opts.onTogglePauseAllDownloads) opts.onTogglePauseAllDownloads();
      });
      document.getElementById("activityClearBtn").addEventListener("click", function () {
        if (opts.onClearDownloads) opts.onClearDownloads();
      });
    }

    // Move the single activity button to the toolbar of the current view.
    // Observers run only when those views change; there is no timer or polling here.
    if (activityButton && activityPanel && typeof MutationObserver === "function") {
      var activityHome = activityButton.parentElement;
      var activityHomeNext = activityButton.nextElementSibling;
      var activityPanelHome = activityPanel.parentElement;
      var activityShell = document.getElementById("appShell");
      var activityStudio = document.getElementById("studioView");
      var activityViewer = document.getElementById("quickLookOverlay");
      var activityPhotoStage = document.getElementById("qlPhotoStage");
      var activityVideoStage = document.getElementById("qlVideoStage");

      var placeActivity = function () {
        var host = activityHome;
        var before = activityHomeNext;
        var floating = false;
        var viewerOpen = activityViewer && !activityViewer.hidden &&
          !activityViewer.classList.contains("floating-mode");

        if (viewerOpen) {
          var stage = activityPhotoStage && !activityPhotoStage.hidden ? activityPhotoStage : activityVideoStage;
          host = stage ? stage.querySelector(":scope > .ql-top-right") : null;
          before = host && stage === activityPhotoStage ? document.getElementById("qlPhotoCloseBtn") : null;
        } else if (activityShell && activityShell.classList.contains("studio-mode")) {
          host = activityStudio ? activityStudio.querySelector(":scope > .st-topbar > .st-topbar-right, :scope > .st-proj-list-view > .st-proj-list-head") : null;
          before = null;
        }

        if (!host) {
          host = activityShell || activityHome;
          floating = true;
          before = null;
        }

        // Native fullscreen displays only the fullscreen element's descendants.
        var fullscreen = document.fullscreenElement || document.webkitFullscreenElement;
        if (fullscreen && fullscreen !== document.documentElement && fullscreen !== document.body &&
            !fullscreen.contains(host) && fullscreen.tagName !== "VIDEO" && fullscreen.tagName !== "IMG") {
          host = fullscreen;
          floating = true;
          before = null;
        }
        var panelHost = fullscreen && host !== activityHome && fullscreen.contains(host) &&
          !fullscreen.contains(activityPanelHome) ? fullscreen : activityPanelHome;
        if (activityPanel.parentElement !== panelHost) panelHost.appendChild(activityPanel);

        var moved = activityButton.parentElement !== host;
        activityButton.classList.toggle("uk-activity-floating", floating);
        if (moved) {
          var focused = document.activeElement === activityButton;
          if (before && before.parentElement === host) host.insertBefore(activityButton, before);
          else host.appendChild(activityButton);
          if (focused) activityButton.focus({ preventScroll: true });
          positionActivity();
        }
      };

      var activityPlacementObserver = new MutationObserver(placeActivity);
      var statusChanges = { attributes: true, attributeFilter: ["class", "hidden"] };
      if (activityShell) activityPlacementObserver.observe(activityShell, { attributes: true, attributeFilter: ["class"] });
      if (activityStudio) activityPlacementObserver.observe(activityStudio, { childList: true, attributes: true, attributeFilter: ["hidden"] });
      if (activityViewer) activityPlacementObserver.observe(activityViewer, statusChanges);
      [activityPhotoStage, activityVideoStage].forEach(function (stage) {
        if (stage) activityPlacementObserver.observe(stage, { attributes: true, attributeFilter: ["hidden"] });
      });
      document.addEventListener("fullscreenchange", placeActivity);
      document.addEventListener("webkitfullscreenchange", placeActivity);
      placeActivity();
    }

    function render() {
      var pause = document.getElementById("activityPauseBtn");
      if (pause) {
        pause.hidden = !(downloadCounts.active > 0 || downloadCounts.allPaused);
        setActivityText(pause, downloadCounts.allPaused ? "전체 재개" : "전체 일시정지");
        setActivityAttr(pause, "aria-pressed", downloadCounts.allPaused ? "true" : "false");
      }
      var clear = document.getElementById("activityClearBtn");
      if (clear) clear.hidden = !(downloadCounts.completed > 0);
      renderActivity();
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
          if (nowSum && nowSum.active === 0 && nowSum.failed === 0 && !activityOpen) {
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
        activityJobs = all.filter(function (j) {
          return j && j.kind !== "upload" && j.kind !== "draft";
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
      openUploadPopup: openActivity,
      closeUploadPopup: function () { closeActivity(false); },
      // Drop only upload entries (logout / user switch) and close the queue popup.
      clearUploads: function () {
        clearTimeout(autoClearTimer);
        uploadItems = [];
        render();
      },
      setMiniAudioOpen: function (isOpen) {
        render();
      },
      setDownloadJobs: function (jobs, counts) {
        downloadJobs = Array.isArray(jobs) ? jobs.slice() : [];
        downloadCounts = counts || { active: 0, completed: 0, failed: 0 };
        render();
      },
      openDownloadPopup: openActivity,
      closeDownloadPopup: function () { closeActivity(false); },
      clear: function () {
        clearTimeout(autoClearTimer);
        minimizedEdits = [];
        activityJobs = [];
        activityRetryPending = {};
        uploadItems = [];
        downloadJobs = [];
        downloadCounts = { active: 0, completed: 0, failed: 0 };
        closeActivity(false);
        render();
      },
      render: render,
    };
  }

  window.VP_TASKBAR = {
    create: createTaskbar,
  };
})();
