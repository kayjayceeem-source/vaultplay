/* VaultPlay v0.2.3 Jobs Tab (timestamps, click detail summary, 임시저장 overflow drafts) & Upload/Edit SSE Tray. */
(function () {
  "use strict";

  // Drafts are scoped per user ("vp_edit_drafts_v1:<userId>") so another account
  // logging in on the same browser never sees the previous user's drafts.
  var DRAFTS_PREFIX = "vp_edit_drafts_v1:";
  var LEGACY_DRAFTS_KEY = "vp_edit_drafts_v1";

  function removeLegacyDraftsKey() {
    try { localStorage.removeItem(LEGACY_DRAFTS_KEY); } catch (_e) {}
  }

  // Remove edit drafts of every user (used when nobody is signed in).
  function removeAllDraftsKeys() {
    try {
      var doomed = [];
      for (var i = 0; i < localStorage.length; i++) {
        var k = localStorage.key(i);
        if (k && (k === LEGACY_DRAFTS_KEY || k.indexOf(DRAFTS_PREFIX) === 0)) doomed.push(k);
      }
      doomed.forEach(function (k) { localStorage.removeItem(k); });
    } catch (_e) {}
  }

  // Persist only what the 작업 list and restore need (no full media object / metadata).
  function minimalDraft(d, userId) {
    return {
      userId: String(userId),
      mediaId: d.mediaId,
      title: d.title || "편집 중인 영상",
      thumbUrl: d.thumbUrl || "",
      currentTime: Number(d.currentTime) || 0,
      editState: d.editState || null,
      summary: d.summary || "",
      savedAt: d.savedAt || "",
    };
  }

  function fmtTime(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    var now = new Date();
    var sameDay = d.toDateString() === now.toDateString();
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    if (sameDay) return "오늘 " + hh + ":" + mm;
    return (d.getMonth() + 1) + "/" + d.getDate() + " " + hh + ":" + mm;
  }

  function fmtDurationMs(ms) {
    if (ms === null || ms === undefined || !isFinite(ms)) return "";
    if (ms < 1000) return ms + "ms";
    var s = ms / 1000;
    if (s < 60) return s.toFixed(1) + "초";
    var m = Math.floor(s / 60);
    var r = Math.round(s % 60);
    return m + "분 " + r + "초";
  }

  function isActive(st) {
    return st === "queued" || st === "running" || st === "uploading" || st === "encrypting";
  }

  function statusText(item) {
    if (item.kind === "draft") return "임시저장";
    if (item.status === "uploading") return "업로드 중 " + item.progress + "%";
    if (item.status === "encrypting") return "암호화 중…";
    if (item.status === "queued") return "대기 중";
    if (item.status === "running") return "편집 중 " + item.progress + "%";
    if (item.status === "done") return item.kind === "studio" && item.mode === "preview" ? "미리보기 완료" : "완료";
    if (item.status === "saved") return "보관함에 저장됨";
    if (item.status === "duplicate") return "중복 원본";
    if (item.status === "canceled") return "취소됨";
    return "실패";
  }

  function createJobsManager(hooks) {
    var trayEl = document.getElementById("jobsTray");
    var trayToggle = document.getElementById("jobsTrayToggle");
    var trayTitle = document.getElementById("jobsTrayTitle");
    var traySpinner = document.getElementById("jobsTraySpinner");
    var trayClear = document.getElementById("jobsTrayClear");
    var trayOpenView = document.getElementById("jobsTrayOpenView");
    var trayList = document.getElementById("jobsTrayList");

    var viewList = document.getElementById("jobsViewList");
    var viewEmpty = document.getElementById("jobsEmpty");
    var retryAllBtn = document.getElementById("jobsRetryAllBtn");

    var filter = "all";
    var collapsed = false;
    var sse = null;
    var uploads = new Map();
    var editJobs = new Map();
    var dismissedTrayIds = new Set();
    var expandedJobIds = new Set();

    var draftsUserId = null; // set by app.js after login; null means no drafts are read or written
    // Upload session guard (M1): every in-flight upload XHR is tracked, and each
    // upload remembers the generation + user it started under. Logout / 401 /
    // user switch bumps the generation and aborts the XHRs, so late callbacks
    // from the previous user can never repaint the taskbar or upload queue.
    var activeUploadXhrs = new Set();
    var uploadSessionGen = 0;
    var activeUploadUserId = null;
    var syncSeq = 0; // ignores edit-job responses that arrive after logout / user switch

    function draftsKey() {
      return DRAFTS_PREFIX + draftsUserId;
    }

    function loadDrafts() {
      removeLegacyDraftsKey();
      if (draftsUserId === null) return [];
      try {
        var raw = localStorage.getItem(draftsKey());
        var parsed = raw ? JSON.parse(raw) : [];
        if (!Array.isArray(parsed)) return [];
        return parsed
          .filter(function (d) {
            return d && d.mediaId && String(d.userId) === String(draftsUserId);
          })
          .map(function (d) { return minimalDraft(d, draftsUserId); });
      } catch (_e) {
        return [];
      }
    }

    function saveDrafts(list) {
      if (draftsUserId === null) return;
      removeLegacyDraftsKey();
      try {
        localStorage.setItem(draftsKey(), JSON.stringify(list));
      } catch (_e) {}
    }

    function getDrafts() {
      return loadDrafts();
    }

    function addDraft(draft) {
      if (!draft || !draft.mediaId || draftsUserId === null) return;
      var list = loadDrafts().filter(function (d) { return d.mediaId !== draft.mediaId; });
      list.unshift(minimalDraft(draft, draftsUserId));
      saveDrafts(list);
      renderView();
    }

    function removeDraft(mediaId) {
      var list = loadDrafts().filter(function (d) { return d.mediaId !== mediaId; });
      saveDrafts(list);
      renderView();
    }

    var studioJobs = new Map();
    var studioSyncSeq = 0;

    function normalizeStudioJob(raw) {
      return {
        id: "studio-" + raw.job_id,
        jobId: raw.job_id,
        kind: "studio",
        title: raw.title || "편집실 내보내기",
        status: raw.status || "queued",
        progress: Number(raw.progress || 0),
        summary: raw.mode === "download" ? "편집실에서 MP4 파일로 내보내기" : "편집실에서 보관함으로 내보내기",
        error: raw.error || "",
        mediaId: raw.output_media_id || null,
        hasSnapshot: !!raw.has_snapshot,
        mode: raw.mode || "save",
        createdAt: raw.created_at || "",
        updatedAt: raw.updated_at || "",
        durationMs: null,
        sortTs: new Date(raw.created_at || 0).getTime() || Date.now(),
      };
    }

    // Changes received while a list request is in flight are newer than its snapshot,
    // so they are reapplied over the returned list, by job id.
    var editSyncChanges = new Set();
    var studioSyncChanges = new Set();

    function recordSyncChange(pending, jobs, id) {
      pending.forEach(function (changes) {
        changes.set(id, jobs.has(id) ? { item: jobs.get(id) } : null);
      });
    }

    function applySyncChanges(fresh, changes) {
      changes.forEach(function (change, id) {
        if (change) fresh.set(id, change.item);
        else fresh.delete(id);
      });
      return fresh;
    }

    function trackSync(pending, request, apply) {
      var changes = new Map();
      pending.add(changes);
      return request.then(function (data) {
        pending.delete(changes);
        apply(data, changes);
      }).catch(function () {}).then(function () {
        pending.delete(changes);
      });
    }

    // Persisted Editing Studio export history (survives server restarts).
    function syncStudioJobs() {
      if (!window.VP_API.listStudioJobs || draftsUserId === null) return Promise.resolve();
      var seq = ++studioSyncSeq;
      var owner = draftsUserId;
      return trackSync(studioSyncChanges, window.VP_API.listStudioJobs(), function (data, changes) {
        if (seq !== studioSyncSeq || owner !== draftsUserId || draftsUserId === null) return;
        var fresh = new Map();
        var anyActive = false;
        (data.items || []).forEach(function (raw) {
          if (!raw || !raw.job_id) return;
          var item = normalizeStudioJob(raw);
          if (isActive(item.status)) anyActive = true;
          fresh.set(item.id, item);
        });
        studioJobs = applySyncChanges(fresh, changes);
        anyActive = Array.from(studioJobs.values()).some(function (item) { return isActive(item.status); });
        renderView();
        // Legacy fallback only; the unified stream replaces this timer.
        var jobsView = document.getElementById("jobsView");
        if (!(window.VP_EVENTS && window.VP_EVENTS.isEnabled()) && anyActive && jobsView && !jobsView.hidden) {
          setTimeout(function () {
            if (owner === draftsUserId && jobsView && !jobsView.hidden) syncStudioJobs();
          }, 1500);
        }
      });
    }

    function allJobs() {
      var arr = [];
      getDrafts().forEach(function (d) {
        arr.push({
          id: "draft-" + d.mediaId,
          kind: "draft",
          mediaId: d.mediaId,
          title: d.title || "편집 중인 영상",
          status: "draft",
          progress: 0,
          summary: d.summary || "편집 상태 임시저장됨",
          createdAt: d.savedAt,
          updatedAt: d.savedAt,
          durationMs: null,
          draft: d,
          sortTs: new Date(d.savedAt || 0).getTime() || Date.now(),
        });
      });
      uploads.forEach(function (u) { arr.push(u); });
      editJobs.forEach(function (j) { arr.push(j); });
      studioJobs.forEach(function (j) { arr.push(j); });
      arr.sort(function (a, b) {
        var aAct = isActive(a.status) ? 0 : (a.kind === "draft" ? 1 : 2);
        var bAct = isActive(b.status) ? 0 : (b.kind === "draft" ? 1 : 2);
        if (aAct !== bAct) return aAct - bAct;
        return (b.sortTs || 0) - (a.sortTs || 0);
      });
      return arr;
    }

    function renderTray() {
      if (trayEl) trayEl.hidden = true; return;
      if (!trayEl) return;
      var items = allJobs().filter(function (it) {
        return it.kind !== "draft" && !dismissedTrayIds.has(it.id);
      });
      var hasActive = items.some(function (it) { return isActive(it.status); });
      if (items.length === 0 || (!hasActive && uploads.size === 0)) {
        trayEl.hidden = true;
        return;
      }
      trayEl.hidden = false;
      var activeCount = items.filter(function (it) { return isActive(it.status); }).length;
      if (traySpinner) traySpinner.hidden = activeCount === 0;
      if (trayTitle) trayTitle.textContent = activeCount > 0 ? ("진행 중 " + activeCount + "건") : ("최근 작업 " + items.length + "건");
      if (trayClear) trayClear.hidden = activeCount > 0;
      if (trayList) {
        trayList.hidden = collapsed;
        trayList.textContent = "";
        items.slice(0, 6).forEach(function (it) {
          var row = document.createElement("div");
          row.className = "tray-item";
          var top = document.createElement("div");
          top.className = "tray-item-top";
          var title = document.createElement("span");
          title.className = "tray-item-title";
          title.textContent = it.title;
          top.appendChild(title);
          var st = document.createElement("span");
          st.textContent = statusText(it);
          top.appendChild(st);
          row.appendChild(top);
          if (isActive(it.status)) {
            var bar = document.createElement("div");
            bar.className = "job-progress-bar";
            var fill = document.createElement("div");
            fill.className = "job-progress-fill";
            fill.style.width = Math.max(4, it.progress || 0) + "%";
            bar.appendChild(fill);
            row.appendChild(bar);
          }
          trayList.appendChild(row);
        });
      }
    }

    function renderView() {
      if (!viewList) return;
      var items = allJobs();
      var failedCount = items.filter(function (it) { return it.kind === "edit" && it.status === "failed"; }).length;
      if (retryAllBtn) retryAllBtn.hidden = failedCount === 0;

      var filtered = items.filter(function (it) {
        if (filter === "active") return isActive(it.status) || it.kind === "draft";
        if (filter === "done") return it.status === "done" || it.status === "duplicate";
        if (filter === "failed") return it.status === "failed" || it.status === "canceled";
        return true;
      });

      if (typeof hooks.onCountChange === "function") {
        hooks.onCountChange(filtered.length);
      }
      if (typeof hooks.onJobsChanged === "function") {
        hooks.onJobsChanged(items);
      }

      viewList.textContent = "";
      if (viewEmpty) viewEmpty.hidden = filtered.length > 0;

      filtered.forEach(function (item) {
        var row = document.createElement("div");
        row.className = "job-row" + (expandedJobIds.has(item.id) ? " expanded" : "");
        row.setAttribute("data-job-id", item.id);
        row.setAttribute("data-job-kind", item.kind);

        var top = document.createElement("div");
        top.className = "job-row-top";

        var kindPill = document.createElement("span");
        kindPill.className = "job-kind-pill" + (item.kind === "draft" ? " draft" : "") + (item.kind === "studio" ? " studio" : "");
        kindPill.textContent = item.kind === "draft" ? "임시저장" : (item.kind === "upload" ? "업로드" : (item.kind === "studio" ? "편집실" : "편집"));
        top.appendChild(kindPill);

        var titleEl = document.createElement("span");
        titleEl.className = "job-title";
        titleEl.textContent = item.title;
        top.appendChild(titleEl);

        var statusPill = document.createElement("span");
        statusPill.className = "job-status-pill " + item.status;
        statusPill.textContent = statusText(item);
        top.appendChild(statusPill);

        if (item.kind === "studio" && isActive(item.status)) {
          var cancelTop = document.createElement("button");
          cancelTop.type = "button";
          cancelTop.className = "uk-btn uk-btn-danger-ghost job-reedit-btn";
          cancelTop.textContent = "취소";
          cancelTop.addEventListener("click", function (ev) {
            ev.stopPropagation();
            cancelTop.disabled = true;
            window.VP_API.cancelStudioJob(item.jobId).then(syncStudioJobs).catch(function () { cancelTop.disabled = false; });
          });
          top.appendChild(cancelTop);
        }

        // 다시 편집 is always visible on the row (no need to expand) so it is easy to find.
        if (item.kind === "studio" && item.hasSnapshot && !isActive(item.status)) {
          var reeditTop = document.createElement("button");
          reeditTop.type = "button";
          reeditTop.className = "uk-btn uk-btn-primary job-reedit-btn";
          reeditTop.textContent = "다시 편집";
          reeditTop.title = "이 내보내기 당시의 편집을 새 프로젝트로 엽니다 (지금 편집은 그대로 보관됩니다)";
          reeditTop.addEventListener("click", function (ev) {
            ev.stopPropagation();
            if (typeof hooks.onReeditStudioJob === "function") hooks.onReeditStudioJob(item.jobId);
          });
          top.appendChild(reeditTop);
        }


        row.appendChild(top);

        var sub = document.createElement("div");
        sub.className = "job-row-sub";
        var ts = document.createElement("span");
        ts.className = "job-timestamp";
        var runTime = fmtTime(item.createdAt);
        var doneTime = (item.updatedAt && item.updatedAt !== item.createdAt) ? fmtTime(item.updatedAt) : "";
        ts.textContent = item.kind === "draft"
          ? ("저장 시각: " + runTime)
          : (doneTime ? ("실행 " + runTime + " · 완료 " + doneTime) : ("실행 " + runTime));
        sub.appendChild(ts);

        if (item.durationMs !== null && item.durationMs !== undefined) {
          var dur = document.createElement("span");
          dur.textContent = "소요 " + fmtDurationMs(item.durationMs);
          sub.appendChild(dur);
        }
        row.appendChild(sub);

        if (isActive(item.status)) {
          var bar = document.createElement("div");
          bar.className = "job-progress-bar";
          var fill = document.createElement("div");
          fill.className = "job-progress-fill";
          fill.style.width = Math.max(4, item.progress || 0) + "%";
          bar.appendChild(fill);
          row.appendChild(bar);
        }

        // Expandable detail panel (or direct restore for 임시저장!)
        if (expandedJobIds.has(item.id)) {
          var detail = document.createElement("div");
          detail.className = "job-detail";

          var sumLine = document.createElement("div");
          sumLine.textContent = "작업 내용: " + (item.summary || (item.kind === "upload" ? "암호화 보관함 직접 업로드" : "영상 편집 작업"));
          detail.appendChild(sumLine);

          if (item.error) {
            var errLine = document.createElement("div");
            errLine.style.color = "var(--danger)";
            errLine.textContent = "오류: " + item.error;
            detail.appendChild(errLine);
          }

          var acts = document.createElement("div");
          acts.className = "job-detail-actions";

          if (item.kind === "draft") {
            var resumeBtn = document.createElement("button");
            resumeBtn.type = "button";
            resumeBtn.className = "uk-btn uk-btn-primary uk-btn-xs";
            resumeBtn.textContent = "이어서 편집";
            resumeBtn.addEventListener("click", function (ev) {
              ev.stopPropagation();
              if (typeof hooks.onRestoreDraft === "function") hooks.onRestoreDraft(item.draft);
            });
            acts.appendChild(resumeBtn);

            var dropBtn = document.createElement("button");
            dropBtn.type = "button";
            dropBtn.className = "uk-btn uk-btn-danger-ghost";
            dropBtn.textContent = "임시저장 삭제";
            dropBtn.addEventListener("click", function (ev) {
              ev.stopPropagation();
              removeDraft(item.mediaId);
            });
            acts.appendChild(dropBtn);
          } else if (item.kind === "edit" && isActive(item.status)) {
            var cancelBtn = document.createElement("button");
            cancelBtn.type = "button";
            cancelBtn.className = "uk-btn uk-btn-danger-ghost";
            cancelBtn.textContent = "작업 취소";
            cancelBtn.addEventListener("click", function (ev) {
              ev.stopPropagation();
              window.VP_API.cancelEditJob(item.id).then(syncEditJobs).catch(function () {});
            });
            acts.appendChild(cancelBtn);
          } else if (item.kind === "edit" && item.status === "failed") {
            var retryBtn = document.createElement("button");
            retryBtn.type = "button";
            retryBtn.className = "uk-btn uk-btn-primary uk-btn-xs";
            retryBtn.textContent = "재시도";
            retryBtn.addEventListener("click", function (ev) {
              ev.stopPropagation();
              retryJob(item.id);
            });
            acts.appendChild(retryBtn);
          } else if (item.mediaId && (item.status === "done" || item.status === "duplicate")) {
            var openBtn = document.createElement("button");
            openBtn.type = "button";
            openBtn.className = "uk-btn uk-btn-primary uk-btn-xs";
            openBtn.textContent = "영상 열기";
            openBtn.addEventListener("click", function (ev) {
              ev.stopPropagation();
              if (typeof hooks.onOpenMedia === "function") hooks.onOpenMedia(item.mediaId);
            });
            acts.appendChild(openBtn);
          }

          if (acts.children.length > 0) detail.appendChild(acts);
          row.appendChild(detail);
        }

        row.addEventListener("click", function () {
          if (item.kind === "draft") {
            // Clicking an 임시저장 row immediately re-opens that video in the Quick Look Editor!
            if (typeof hooks.onRestoreDraft === "function") {
              hooks.onRestoreDraft(item.draft);
              return;
            }
          }
          if (expandedJobIds.has(item.id)) expandedJobIds.delete(item.id);
          else expandedJobIds.add(item.id);
          renderView();
        });

        viewList.appendChild(row);
      });
    }

    function upsertEditJob(raw) {
      if (!raw || !raw.id) return;
      if (draftsUserId === null) return; // logged out: ignore late SSE/job events
      var prev = editJobs.get(raw.id);
      var item = normalizeEditJob(raw);
      editJobs.set(raw.id, item);
      recordSyncChange(editSyncChanges, editJobs, raw.id);
      if (prev && isActive(prev.status) && item.status === "done") {
        if (typeof hooks.onJobDone === "function") hooks.onJobDone(item);
      }
      renderTray();
      renderView();
    }

    if (window.VP_EVENTS) {
      window.VP_EVENTS.subscribe(function (ev) {
        if (draftsUserId === null || String(ev.user_id) !== String(draftsUserId)) return;
        if (ev.kind === "edit") {
          if (ev.type === "background_job_removed") {
            editJobs.delete(ev.entity_id);
            recordSyncChange(editSyncChanges, editJobs, ev.entity_id);
            renderTray();
            renderView();
          } else if (ev.job) {
            upsertEditJob(ev.job);
          }
        } else if (ev.kind === "studio") {
          var key = "studio-" + ev.entity_id;
          if (ev.job) studioJobs.set(key, normalizeStudioJob(ev.job));
          else studioJobs.delete(key);
          recordSyncChange(studioSyncChanges, studioJobs, key);
          renderView();
        }
      });
      window.VP_EVENTS.onConnection(function (connected, reset) {
        if (reset && draftsUserId !== null) {
          syncEditJobs();
          syncStudioJobs();
        }
      });
    }

    function ensureSse() {
      if (window.VP_EVENTS && window.VP_EVENTS.isEnabled()) {
        if (sse) { sse.close(); sse = null; }
        return;
      }
      var hasAct = false;
      editJobs.forEach(function (j) { if (isActive(j.status)) hasAct = true; });
      if (!hasAct) {
        if (sse) { sse.close(); sse = null; }
        return;
      }
      if (sse) return;
      try {
        sse = new EventSource("/api/v1/jobs/edit/stream");
        sse.addEventListener("job", function (ev) {
          try { upsertEditJob(JSON.parse(ev.data)); } catch (_e) {}
        });
        sse.addEventListener("idle", function () {
          if (sse) { sse.close(); sse = null; }
        });
        sse.onerror = function () {
          if (sse) { sse.close(); sse = null; }
        };
      } catch (_e) {}
    }

    function normalizeEditJob(raw) {
      return {
        id: raw.id,
        kind: "edit",
        title: raw.result_title || raw.source_title || "영상 편집",
        status: raw.status || "queued",
        progress: Number(raw.progress || 0),
        summary: raw.summary || "",
        error: raw.error || "",
        mediaId: raw.result_media_id || raw.source_media_id || null,
        sourceMediaId: raw.source_media_id || null,
        createdAt: raw.created_at || "",
        updatedAt: raw.updated_at || "",
        durationMs: raw.duration_ms !== undefined ? raw.duration_ms : null,
        sortTs: new Date(raw.updated_at || raw.created_at || 0).getTime() || Date.now(),
      };
    }

    // Replace (not merge) the in-memory edit jobs with the server list for the
    // current user, so entries from a previous user can never linger.
    function syncEditJobs() {
      var seq = ++syncSeq;
      var owner = draftsUserId;
      return trackSync(editSyncChanges, window.VP_API.listEditJobs(50), function (data, changes) {
        if (seq !== syncSeq || owner !== draftsUserId || draftsUserId === null) return;
        var fresh = new Map();
        (data.items || []).forEach(function (raw) {
          if (!raw || !raw.id) return;
          var prev = editJobs.get(raw.id);
          var item = normalizeEditJob(raw);
          fresh.set(raw.id, item);
          if (prev && isActive(prev.status) && item.status === "done") {
            if (typeof hooks.onJobDone === "function") hooks.onJobDone(item);
          }
        });
        editJobs = applySyncChanges(fresh, changes);
        ensureSse();
        renderTray();
        renderView();
      });
    }

    function isUploadSessionCurrent(gen, userId) {
      return gen === uploadSessionGen && userId !== null && userId === activeUploadUserId;
    }

    // v1.3.0: bounded parallel upload scheduler (up to 6 concurrent XHRs)
    // so large folder/multi-file drops saturate NVMe+LAN without starving sockets.
    var MAX_PARALLEL_UPLOADS = 6;
    var pendingUploadQueue = [];

    function pumpUploadQueue() {
      while (activeUploadXhrs.size < MAX_PARALLEL_UPLOADS && pendingUploadQueue.length > 0) {
        var nextTask = pendingUploadQueue.shift();
        if (nextTask) nextTask();
      }
    }

    // Abort every in-flight upload and invalidate its callbacks.
    function resetUploadSession() {
      uploadSessionGen++;
      pendingUploadQueue.length = 0;
      activeUploadXhrs.forEach(function (xhr) {
        try { xhr.abort(); } catch (_e) {}
      });
      activeUploadXhrs.clear();
      if (typeof hooks.onUploadsCleared === "function") hooks.onUploadsCleared();
    }

    function bindJobsUser(userId) {
      syncSeq++; // discard list responses for the state before this user binding
      var nextUserId = (userId === null || userId === undefined) ? null : String(userId);
      if (nextUserId !== activeUploadUserId) resetUploadSession();
      activeUploadUserId = nextUserId;
      draftsUserId = nextUserId;
      removeLegacyDraftsKey();
      editJobs = new Map();
      studioJobs = new Map();
      studioSyncSeq++;
      uploads = new Map();
      renderTray();
      renderView();
    }

    function clearJobsSession() {
      syncSeq++;
      resetUploadSession();
      activeUploadUserId = null;
      if (sse) { sse.close(); sse = null; }
      removeAllDraftsKeys();
      draftsUserId = null;
      editJobs = new Map();
      studioJobs = new Map();
      studioSyncSeq++;
      uploads = new Map();
      dismissedTrayIds = new Set();
      expandedJobIds = new Set();
      if (trayEl) trayEl.hidden = true;
      if (trayList) trayList.textContent = "";
      if (viewList) viewList.textContent = "";
      renderTray();
      renderView();
    }

    function retryJob(jobId) {
      return window.VP_API.retryEditJob(jobId).then(function (job) {
        upsertEditJob(job);
        ensureSse();
        return true;
      }).catch(function (err) {
        if (typeof hooks.onError === "function") hooks.onError(err.message || "재시도 실패");
        return false;
      });
    }

    // v0.2.6: target ({ collectionId } or { folderName }) is fixed when the file
    // is queued, so navigating elsewhere mid-upload never changes its destination.
    function trackUpload(file, target) {
      var id = "up-" + Date.now() + "-" + Math.random().toString(36).slice(2, 6);
      var gen = uploadSessionGen;
      var owner = activeUploadUserId;
      var entry = {
        id: id,
        kind: "upload",
        title: file.name,
        status: "uploading",
        progress: 0,
        summary: "암호화 보관함 직접 업로드 (" + Math.max(1, Math.round(file.size / 1048576)) + " MB)",
        createdAt: new Date().toISOString(),
        updatedAt: "",
        durationMs: null,
        mediaId: null,
        sortTs: Date.now(),
      };
      uploads.set(id, entry);
      notifyUploadItem({ id: id, name: file.name, status: "uploading", progress: 0, error: "" });
      if (typeof hooks.onUploadStart === "function") hooks.onUploadStart({ id: id, file: file, target: target || null });
      renderTray();
      renderView();

      return new Promise(function (resolve) {
        function startOne() {
          if (!isUploadSessionCurrent(gen, owner)) { resolve(); return; }
          var startMs = Date.now();
          // api.js uploadMedia() resolves (loaded, total) bytes, not a percentage.
          var handle = window.VP_API.uploadMedia(file, function (loaded, total) {
            if (!isUploadSessionCurrent(gen, owner)) return;
            var pct = total > 0 ? Math.min(100, Math.round((loaded / total) * 100)) : 0;
            entry.progress = pct;
            if (pct >= 100) entry.status = "encrypting";
            notifyUploadItem({ id: id, name: file.name, status: entry.status, progress: pct, error: "" });
            if (typeof hooks.onUploadProgress === "function") hooks.onUploadProgress({ id: id, pct: pct, target: target || null });
            renderTray();
            renderView();
          }, target);
          var xhr = handle.xhr;
          activeUploadXhrs.add(xhr);

          // uploadMedia() returns { xhr, promise }; chain on the promise itself.
          handle.promise.then(function (res) {
            if (!isUploadSessionCurrent(gen, owner)) return;
            entry.status = res.duplicate ? "duplicate" : "done";
            entry.progress = 100;
            entry.mediaId = res.media ? res.media.id : (res.id || (res.item && res.item.id) || null);
            entry.updatedAt = new Date().toISOString();
            entry.durationMs = Date.now() - startMs;
            notifyUploadItem({ id: id, name: file.name, status: entry.status, progress: 100, error: "" });
            renderTray();
            renderView();
            if (typeof hooks.onUploadDone === "function") hooks.onUploadDone(res, { id: id, target: target || null });
          }).catch(function (err) {
            if (!isUploadSessionCurrent(gen, owner)) return;
            entry.status = "failed";
            entry.error = err.message || "업로드 실패";
            entry.updatedAt = new Date().toISOString();
            entry.durationMs = Date.now() - startMs;
            notifyUploadItem({ id: id, name: file.name, status: "failed", progress: 100, error: entry.error });
            if (typeof hooks.onUploadFail === "function") hooks.onUploadFail({ id: id, target: target || null });
            renderTray();
            renderView();
          }).finally(function () {
            activeUploadXhrs.delete(xhr);
            pumpUploadQueue();
            resolve();
          });
        }
        pendingUploadQueue.push(startOne);
        pumpUploadQueue();
      });
    }

    function notifyUploadItem(item) {
      if (typeof hooks.onUploadItem === "function") hooks.onUploadItem(item);
    }

    // Bind filter chips
    document.querySelectorAll("[data-job-filter]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        filter = btn.getAttribute("data-job-filter") || "all";
        document.querySelectorAll("[data-job-filter]").forEach(function (b) {
          b.classList.toggle("active", b === btn);
        });
        renderView();
      });
    });

    if (trayToggle) {
      trayToggle.addEventListener("click", function () {
        collapsed = !collapsed;
        renderTray();
      });
    }
    if (trayClear) {
      trayClear.addEventListener("click", function () {
        editJobs.forEach(function (j) { if (!isActive(j.status)) dismissedTrayIds.add(j.id); });
        uploads.forEach(function (u, k) { if (!isActive(u.status)) uploads.delete(k); });
        renderTray();
      });
    }
    if (trayOpenView) {
      trayOpenView.addEventListener("click", function () {
        if (typeof hooks.onSwitchToJobs === "function") hooks.onSwitchToJobs();
      });
    }
    if (retryAllBtn) {
      retryAllBtn.addEventListener("click", function () {
        if (retryAllBtn.disabled) return;
        var failed = Array.from(editJobs.values()).filter(function (j) { return j.status === "failed"; });
        if (!failed.length) return;
        retryAllBtn.disabled = true;
        retryAllBtn.setAttribute("aria-busy", "true");
        retryAllBtn.textContent = "다시 시도 중…";
        var notify = function (message, error) {
          if (typeof hooks.onToast === "function") hooks.onToast(message, error);
        };
        notify("실패 " + failed.length + "개를 다시 시도해요", false);
        Promise.all(failed.map(function (j) { return retryJob(j.id); })).then(function (results) {
          var started = results.filter(Boolean).length;
          notify(started + "개 다시 시도 시작" + (started < failed.length ? ", " + (failed.length - started) + "개 시작 실패" : ""),
            started < failed.length);
        }).finally(function () {
          retryAllBtn.disabled = false;
          retryAllBtn.setAttribute("aria-busy", "false");
          retryAllBtn.textContent = "실패 재시도";
        });
      });
    }

    return {
      syncEditJobs: syncEditJobs,
      retryJob: retryJob,
      onJobCreated: function (job) { upsertEditJob(job); ensureSse(); },
      trackUpload: trackUpload,
      recordRejectedUpload: function (file, reason) {
        var id = "up-rej-" + Date.now() + "-" + Math.random().toString(36).slice(2, 6);
        var entry = {
          id: id,
          kind: "upload",
          title: (file && file.name) || "알 수 없는 파일",
          status: "failed",
          progress: 100,
          error: reason || "미디어 파일이 아닙니다 (영상·사진만 가능)",
          summary: "지원하지 않는 파일 형식",
          createdAt: new Date().toISOString(),
          updatedAt: new Date().toISOString(),
          durationMs: 0,
          mediaId: null,
          sortTs: Date.now(),
        };
        uploads.set(id, entry);
        if (typeof hooks.onUploadItem === "function") {
          hooks.onUploadItem({ id: id, name: entry.title, status: "failed", progress: 100, error: entry.error });
        }
        renderTray();
        renderView();
      },
      addDraft: addDraft,
      removeDraft: removeDraft,
      getDrafts: getDrafts,
      bindUser: bindJobsUser,
      clearSession: clearJobsSession,
      renderView: renderView,
      syncStudioJobs: syncStudioJobs,
      destroy: function () { if (sse) { sse.close(); sse = null; } },
    };
  }

  window.VP_JOBS = { create: createJobsManager };
})();
