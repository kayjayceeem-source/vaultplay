/* VaultPlay floating bottom-right tray for Edit Jobs & Direct Uploads.
 * Styled like log-freely's collapsible upload tray; zero idle polling/SSE. */
(function () {
  "use strict";

  function createJobsTray(hooks) {
    const trayEl = document.getElementById("jobsTray");
    const headBtn = document.getElementById("jobsTrayToggle");
    const titleEl = document.getElementById("jobsTrayTitle");
    const spinnerEl = document.getElementById("jobsTraySpinner");
    const clearBtn = document.getElementById("jobsTrayClear");
    const listEl = document.getElementById("jobsTrayList");

    let collapsed = false;
    let sse = null;
    const uploads = new Map(); // id -> { id, kind:'upload', title, status, progress, detail, mediaId, xhr }
    const editJobs = new Map(); // id -> { id, kind:'edit', title, status, progress, detail, mediaId, updatedAt }
    const dismissedEditIds = new Set();

    function allItems() {
      const list = [];
      uploads.forEach(function (u) {
        list.push(u);
      });
      editJobs.forEach(function (j) {
        if (!dismissedEditIds.has(j.id)) {
          list.push(j);
        }
      });
      list.sort(function (a, b) {
        const aAct = isActiveStatus(a.status) ? 0 : 1;
        const bAct = isActiveStatus(b.status) ? 0 : 1;
        if (aAct !== bAct) return aAct - bAct;
        return (b.sortTs || 0) - (a.sortTs || 0);
      });
      return list;
    }

    function isActiveStatus(st) {
      return st === "queued" || st === "running" || st === "uploading" || st === "encrypting";
    }

    function statusLabel(item) {
      if (item.status === "uploading") return "업로드 중 " + item.progress + "%";
      if (item.status === "encrypting") return "암호화 중…";
      if (item.status === "queued") return "대기 중";
      if (item.status === "running") return "편집 중 " + item.progress + "%";
      if (item.status === "done") return item.detail || "완료";
      if (item.status === "duplicate") return "중복 원본 (이미 보관됨)";
      if (item.status === "canceled") return "취소됨";
      return item.detail || "실패";
    }

    function render() {
      const items = allItems();
      if (items.length === 0) {
        trayEl.hidden = true;
        return;
      }
      trayEl.hidden = false;
      trayEl.classList.toggle("collapsed", collapsed);

      const activeCount = items.filter(function (x) {
        return isActiveStatus(x.status);
      }).length;

      spinnerEl.hidden = activeCount === 0;
      if (activeCount > 0) {
        titleEl.textContent = "진행 중 " + activeCount + "건";
      } else {
        titleEl.textContent = "최근 작업 " + items.length + "건";
      }
      clearBtn.hidden = activeCount > 0;
      listEl.hidden = collapsed;
      listEl.textContent = "";

      items.forEach(function (item) {
        const row = document.createElement("div");
        row.className = "tray-item status-" + item.status;

        const top = document.createElement("div");
        top.className = "tray-item-top";

        const badge = document.createElement("span");
        badge.className = "tray-kind";
        badge.textContent = item.kind === "upload" ? "업로드" : "편집";
        top.appendChild(badge);

        const name = document.createElement("strong");
        name.className = "tray-item-title";
        name.textContent = item.title;
        name.title = item.title;
        top.appendChild(name);

        if (isActiveStatus(item.status)) {
          const cancelBtn = document.createElement("button");
          cancelBtn.type = "button";
          cancelBtn.className = "tray-action";
          cancelBtn.textContent = "취소";
          cancelBtn.addEventListener("click", function () {
            if (item.kind === "upload" && item.xhr) {
              item.xhr.abort();
            } else if (item.kind === "edit") {
              window.VP_API.cancelEditJob(item.id).catch(function () {});
            }
          });
          top.appendChild(cancelBtn);
        } else if (item.mediaId && (item.status === "done" || item.status === "duplicate")) {
          const openBtn = document.createElement("button");
          openBtn.type = "button";
          openBtn.className = "tray-action primary";
          openBtn.textContent = "열기";
          openBtn.addEventListener("click", function () {
            if (typeof hooks.onOpenMedia === "function") {
              hooks.onOpenMedia(item.mediaId);
            }
          });
          top.appendChild(openBtn);
        }
        row.appendChild(top);

        const meta = document.createElement("div");
        meta.className = "tray-item-meta";
        meta.textContent = statusLabel(item);
        row.appendChild(meta);

        const bar = document.createElement("div");
        bar.className = "tray-bar";
        const fill = document.createElement("div");
        fill.className = "tray-bar-fill";
        const pct = item.status === "done" || item.status === "duplicate"
          ? 100
          : Math.max(0, Math.min(100, Number(item.progress || 0)));
        fill.style.width = pct + "%";
        bar.appendChild(fill);
        row.appendChild(bar);

        listEl.appendChild(row);
      });
    }

    function upsertEditJob(job, notifyIfDone) {
      const prev = editJobs.get(job.id);
      const prevActive = prev ? isActiveStatus(prev.status) : false;
      const entry = {
        id: job.id,
        kind: "edit",
        title: job.result_title || job.source_title || "영상 편집",
        status: job.status,
        progress: job.progress || 0,
        detail: job.error || (job.save_mode === "replace" ? "원본 덮어쓰기 완료" : "편집 사본 저장 완료"),
        mediaId: job.result_media_id || job.source_media_id || null,
        sortTs: Date.parse(job.updated_at || "") || Date.now(),
      };
      editJobs.set(job.id, entry);
      if (isActiveStatus(job.status)) {
        dismissedEditIds.delete(job.id);
      }
      render();
      if (notifyIfDone && prevActive && job.status === "done") {
        if (typeof hooks.onMediaChanged === "function") {
          hooks.onMediaChanged();
        }
        if (typeof hooks.onToast === "function") {
          hooks.onToast("편집 완료: " + entry.title);
        }
      }
    }

    function closeStream() {
      if (sse) {
        sse.close();
        sse = null;
      }
    }

    function ensureStream() {
      if (sse) return;
      if (typeof EventSource !== "function") return;
      sse = new EventSource("/api/v1/jobs/edit/stream", { withCredentials: true });
      sse.addEventListener("snapshot", function (ev) {
        try {
          const data = JSON.parse(ev.data || "{}");
          (data.items || []).forEach(function (j) {
            if (isActiveStatus(j.status) || editJobs.has(j.id)) {
              upsertEditJob(j, true);
            }
          });
        } catch (_err) {}
      });
      sse.addEventListener("job", function (ev) {
        try {
          const job = JSON.parse(ev.data || "{}");
          if (job && job.id) {
            upsertEditJob(job, true);
          }
        } catch (_err) {}
      });
      sse.addEventListener("idle", function () {
        closeStream();
      });
      sse.onerror = function () {
        closeStream();
      };
    }

    function trackEditJob(job) {
      collapsed = false;
      dismissedEditIds.delete(job.id);
      upsertEditJob(job, false);
      ensureStream();
    }

    function syncActiveOnLogin() {
      // One lightweight fetch on login; opens SSE only if an edit job is currently running.
      window.VP_API.listEditJobs()
        .then(function (res) {
          const items = (res && res.items) || [];
          let hasActive = false;
          items.forEach(function (j) {
            if (isActiveStatus(j.status)) {
              hasActive = true;
              upsertEditJob(j, false);
            }
          });
          if (hasActive) {
            ensureStream();
          }
        })
        .catch(function () {});
    }

    function enqueueUploads(fileList) {
      const files = Array.from(fileList || []).filter(function (f) {
        return f && f.size > 0;
      });
      if (files.length === 0) return;
      collapsed = false;

      files.forEach(function (file) {
        const uid = "up_" + Date.now() + "_" + Math.random().toString(36).slice(2, 8);
        const entry = {
          id: uid,
          kind: "upload",
          title: file.name,
          status: "uploading",
          progress: 2,
          detail: "",
          mediaId: null,
          xhr: null,
          sortTs: Date.now(),
        };
        uploads.set(uid, entry);
        render();

        const req = window.VP_API.uploadMedia(file, function (loaded, total) {
          if (total > 0) {
            const pct = Math.min(85, Math.max(2, Math.round((loaded / total) * 85)));
            entry.progress = pct;
            if (loaded >= total) {
              entry.status = "encrypting";
              entry.progress = 90;
            }
            render();
          }
        });
        entry.xhr = req.xhr;

        req.promise
          .then(function (res) {
            entry.xhr = null;
            if (res && res.duplicate) {
              entry.status = "duplicate";
              entry.progress = 100;
              entry.mediaId = res.media_id || null;
              entry.detail = "중복 원본 건너뜀";
            } else {
              entry.status = "done";
              entry.progress = 100;
              entry.mediaId = res && res.item ? res.item.id : null;
              entry.detail = "암호화 완료";
              if (typeof hooks.onMediaChanged === "function") {
                hooks.onMediaChanged();
              }
            }
            render();
          })
          .catch(function (err) {
            entry.xhr = null;
            if (err && err.aborted) {
              entry.status = "canceled";
              entry.detail = "취소됨";
            } else {
              entry.status = "failed";
              entry.detail = (err && err.message) || "업로드 실패";
            }
            render();
          });
      });
    }

    function reset() {
      closeStream();
      uploads.forEach(function (u) {
        if (u.xhr) u.xhr.abort();
      });
      uploads.clear();
      editJobs.clear();
      dismissedEditIds.clear();
      render();
    }

    headBtn.addEventListener("click", function () {
      collapsed = !collapsed;
      render();
    });

    clearBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      uploads.forEach(function (u, id) {
        if (!isActiveStatus(u.status)) uploads.delete(id);
      });
      editJobs.forEach(function (j, id) {
        if (!isActiveStatus(j.status)) dismissedEditIds.add(id);
      });
      render();
    });

    return {
      trackEditJob: trackEditJob,
      enqueueUploads: enqueueUploads,
      syncActiveOnLogin: syncActiveOnLogin,
      reset: reset,
    };
  }

  window.VP_JOBS = { createJobsTray: createJobsTray };
})();
