/* VaultPlay API client — attaches X-CSRF-Token on mutating calls. */
(function () {
  "use strict";

  let csrfToken = "";
  let thumbAccount = null;

  function setThumbAccount(uid) {
    thumbAccount = uid === undefined || uid === null ? null : String(uid);
    if (window.VP_THUMB_MEMORY) window.VP_THUMB_MEMORY.setAccount(thumbAccount);
  }

  // Fallback URLs built by the browser still separate accounts. Without a
  // thumbnail version the server returns them as no-store.
  function fallbackThumbUrl(kind, id) {
    const suffix = kind === "media" ? "/thumb" : "/thumbnail";
    const base = "/api/" + kind + "/" + encodeURIComponent(id) + suffix;
    return thumbAccount === null ? base : base + "/account/" + encodeURIComponent(thumbAccount);
  }

  let onUnauthorized = null;
  let sessionGen = 0;

  function setCsrfToken(token) {
    csrfToken = token || "";
  }

  function getCsrfToken() {
    return csrfToken;
  }

  function setUnauthorizedHandler(fn) {
    onUnauthorized = fn;
  }

  async function request(path, options) {
    const opts = Object.assign({ credentials: "same-origin" }, options || {});
    const method = (opts.method || "GET").toUpperCase();
    const headers = Object.assign({}, opts.headers || {});

    if (opts.body !== undefined && typeof opts.body !== "string") {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    if (["POST", "PUT", "PATCH", "DELETE"].includes(method) && csrfToken) {
      headers["X-CSRF-Token"] = csrfToken;
    }
    opts.headers = headers;

    const resp = await fetch(path, opts);
    let data = null;
    const ctype = resp.headers.get("content-type") || "";
    if (ctype.includes("application/json")) {
      try {
        data = await resp.json();
      } catch (_err) {
        data = null;
      }
    }

    if (resp.status === 401 && path !== "/api/auth/login") {
      csrfToken = "";
      if (typeof onUnauthorized === "function") {
        onUnauthorized();
      }
    }

    if (!resp.ok) {
      const msg = (data && data.detail) || ("요청 실패 (" + resp.status + ")");
      const err = new Error(msg);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  function qs(params) {
    const sp = new URLSearchParams();
    Object.keys(params || {}).forEach(function (k) {
      const v = params[k];
      if (v !== null && v !== undefined && v !== "") {
        sp.set(k, String(v));
      }
    });
    const str = sp.toString();
    return str ? "?" + str : "";
  }

  async function downloadZip(payload) {
    const headers = { "Content-Type": "application/json" };
    if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
    // Accept either { media_ids: [...] } or a raw id array (bulk bar used to pass the array -> 422).
    const body = Array.isArray(payload) ? { media_ids: payload } : (payload || {});
    const resp = await fetch("/api/v1/export/zip", {
      method: "POST",
      credentials: "same-origin",
      headers: headers,
      body: JSON.stringify(body),
    });
    if (resp.status === 401 && typeof onUnauthorized === "function") {
      csrfToken = "";
      onUnauthorized();
    }
    if (!resp.ok) {
      let msg = "ZIP 다운로드 실패 (" + resp.status + ")";
      try {
        const d = await resp.json();
        if (d && d.detail) msg = d.detail;
      } catch (_err) {}
      throw new Error(msg);
    }
    const cd = resp.headers.get("content-disposition") || "";
    let filename = "vaultplay-export.zip";
    const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
    const plainMatch = cd.match(/filename="([^"]+)"/i);
    if (utf8Match) {
      try {
        filename = decodeURIComponent(utf8Match[1]);
      } catch (_err) {}
    } else if (plainMatch) {
      filename = plainMatch[1];
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 30000);
    return filename;
  }

  // v0.2.6: optional target { collectionId } or { folderName } goes in the query
  // string so the streaming multipart body stays a single file part.
  function uploadMedia(file, onProgress, target) {
    const xhr = new XMLHttpRequest();
    const promise = new Promise(function (resolve, reject) {
      let url = "/api/v1/media/upload";
      const params = new URLSearchParams();
      if (target && target.collectionId) {
        params.set("collection_id", target.collectionId);
      } else if (target && target.folderName) {
        params.set("folder_name", target.folderName);
      }
      const qs = params.toString();
      if (qs) url += "?" + qs;
      xhr.open("POST", url, true);
      xhr.withCredentials = true;
      if (csrfToken) {
        xhr.setRequestHeader("X-CSRF-Token", csrfToken);
      }
      xhr.upload.addEventListener("progress", function (ev) {
        if (ev.lengthComputable && typeof onProgress === "function") {
          onProgress(ev.loaded, ev.total);
        }
      });
      xhr.addEventListener("load", function () {
        let data = null;
        try {
          data = JSON.parse(xhr.responseText || "null");
        } catch (_err) {}
        if (xhr.status === 401 && typeof onUnauthorized === "function") {
          csrfToken = "";
          onUnauthorized();
        }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(data || {});
        } else {
          const msg = (data && data.detail) || ("업로드 실패 (" + xhr.status + ")");
          const err = new Error(msg);
          err.status = xhr.status;
          reject(err);
        }
      });
      xhr.addEventListener("error", function () {
        reject(new Error("네트워크 오류로 업로드에 실패했어요."));
      });
      xhr.addEventListener("abort", function () {
        const err = new Error("업로드가 취소되었어요.");
        err.aborted = true;
        reject(err);
      });
      const fd = new FormData();
      fd.append("file", file, file.name);
      xhr.send(fd);
    });
    return { xhr: xhr, promise: promise };
  }

  window.VP_API = {
    getSessionGen: function () { return sessionGen; },
    bumpSessionGen: function () { sessionGen += 1; return sessionGen; },
    setCsrfToken: setCsrfToken,
    getCsrfToken: getCsrfToken,
    setUnauthorizedHandler: setUnauthorizedHandler,
    me: function () {
      return request("/api/auth/me");
    },
    login: function (username, password) {
      return request("/api/auth/login", {
        method: "POST",
        body: { username: username, password: password },
      });
    },
    setThumbAccount: setThumbAccount,
    fallbackThumbUrl: fallbackThumbUrl,
    logout: function () {
      return request("/api/auth/logout", { method: "POST" });
    },
    listMedia: function (params, options) {
      return request("/api/v1/media" + qs(params), options);
    },
    listSimilarMedia: function (id, limit) {
      return request("/api/media/" + encodeURIComponent(id) + "/similar" + qs({ limit: limit || 12 }));
    },
    getMediaInfo: function (id) {
      return request("/api/media/" + encodeURIComponent(id) + "/info");
    },
    listMediaCameras: function () {
      return request("/api/media/cameras");
    },
    getMedia: function (id) {
      return request("/api/media/" + encodeURIComponent(id));
    },
    patchMedia: function (id, patch) {
      return request("/api/media/" + encodeURIComponent(id), {
        method: "PATCH",
        body: patch,
      });
    },
    deleteMedia: function (id, permanent) {
      return request(
        "/api/v1/media/" + encodeURIComponent(id) + (permanent ? "?permanent=1" : ""),
        permanent ? { method: "DELETE", headers: { "X-Confirm-Destructive": "1" } } : { method: "DELETE" }
      );
    },
    restoreMedia: function (id) {
      return request("/api/v1/media/" + encodeURIComponent(id) + "/restore", {
        method: "POST",
      });
    },
    emptyTrash: function () {
      return request("/api/v1/trash/empty", { method: "POST", headers: { "X-Confirm-Destructive": "1" } });
    },
    createEditJob: function (mediaId, params) {
      return request("/api/v1/media/" + encodeURIComponent(mediaId) + "/edit", {
        method: "POST",
        body: params,
      });
    },
    setPoster: function (mediaId, atSec) {
      return request("/api/v1/media/" + encodeURIComponent(mediaId) + "/poster", {
        method: "POST",
        body: { at_sec: atSec },
      });
    },
    listEditJobs: function () {
      return request("/api/v1/jobs/edit");
    },
    editPhoto: function (mediaId, payload) {
      return request("/api/v1/media/" + encodeURIComponent(mediaId) + "/edit-photo", {
        method: "POST",
        body: payload,
      });
    },
    retryEditJob: function (jobId) {
      return request("/api/edit/jobs/" + encodeURIComponent(jobId) + "/retry", {
        method: "POST",
      });
    },
    cancelEditJob: function (jobId) {
      return request("/api/v1/jobs/edit/" + encodeURIComponent(jobId) + "/cancel", {
        method: "POST",
      });
    },
    downloadZip: downloadZip,
    uploadMedia: uploadMedia,
    getProgress: function (id) {
      return request("/api/media/" + encodeURIComponent(id) + "/progress");
    },
    putProgress: function (id, positionSec, durationSec, logHistory) {
      return request("/api/media/" + encodeURIComponent(id) + "/progress", {
        method: "PUT",
        body: {
          position_sec: positionSec,
          duration_sec: durationSec,
          log_history: logHistory !== false,
        },
      });
    },
    listHistory: function () {
      return request("/api/history");
    },
    clearHistory: function () {
      return request("/api/history", { method: "DELETE" });
    },
    listCollections: function () {
      return request("/api/collections");
    },
    createCollection: function (name, description) {
      return request("/api/collections", {
        method: "POST",
        body: { name: name, description: description || "" },
      });
    },
    renameCollection: function (id, name) {
      return request("/api/collections/" + encodeURIComponent(id), {
        method: "PATCH",
        body: { name: name },
      });
    },
    deleteCollection: function (id) {
      return request("/api/collections/" + encodeURIComponent(id), { method: "DELETE" });
    },
    addToCollection: function (colId, mediaId) {
      return request("/api/collections/" + encodeURIComponent(colId) + "/items", {
        method: "POST",
        body: { media_id: mediaId },
      });
    },
    removeFromCollection: function (colId, mediaId) {
      return request(
        "/api/collections/" + encodeURIComponent(colId) + "/items" + qs({ media_id: mediaId }),
        { method: "DELETE" }
      );
    },
    listChannels: function () {
      return request("/api/channels");
    },
    listKeywords: function (limit) {
      var q = limit ? "?limit=" + encodeURIComponent(String(limit)) : "";
      return request("/api/keywords" + q);
    },
    listTags: function () {
      return request("/api/tags");
    },
    listComments: function (mediaId) {
      return request("/api/videos/" + encodeURIComponent(mediaId) + "/comments");
    },
    createComment: function (mediaId, body, atSec) {
      return request("/api/videos/" + encodeURIComponent(mediaId) + "/comments", {
        method: "POST",
        body: { body: body, at_sec: atSec },
      });
    },
    updateComment: function (mediaId, commentId, body, atSec) {
      return request(
        "/api/videos/" + encodeURIComponent(mediaId) + "/comments/" + encodeURIComponent(commentId),
        { method: "PATCH", body: { body: body, at_sec: atSec } }
      );
    },
    deleteComment: function (mediaId, commentId) {
      return request(
        "/api/videos/" + encodeURIComponent(mediaId) + "/comments/" + encodeURIComponent(commentId),
        { method: "DELETE" }
      );
    },
    listFrames: function (mediaId) {
      return request("/api/videos/" + encodeURIComponent(mediaId) + "/frames");
    },
    listAllFrames: function () {
      return request("/api/frames");
    },
    promoteFrame: function (frameId) {
      return request("/api/videos/frames/" + encodeURIComponent(frameId) + "/promote", { method: "POST", body: {} });
    },
    extractFrame: function (mediaId, atSec) {
      return request("/api/videos/" + encodeURIComponent(mediaId) + "/frames/extract", {
        method: "POST",
        body: { at_sec: atSec },
      });
    },
    createContactSheet: function (mediaId, count) {
      return request("/api/videos/" + encodeURIComponent(mediaId) + "/frames/contact-sheet", {
        method: "POST",
        body: { count: count || 12 },
      });
    },
    deleteFrame: function (mediaId, frameId) {
      return request(
        "/api/videos/" + encodeURIComponent(mediaId) + "/frames/" + encodeURIComponent(frameId),
        { method: "DELETE" }
      );
    },
    listIngestJobs: function () {
      return request("/api/ingest/jobs");
    },
    triggerScan: function () {
      return request("/api/ingest/scan", { method: "POST" });
    },
    retryIngestJob: function (jobId) {
      return request("/api/ingest/jobs/" + encodeURIComponent(jobId) + "/retry", {
        method: "POST",
      });
    },

    // v1.0.0: URL Downloads (Phase 2 High-Ceiling + Pagination + Cookies)
    listDownloads: function (params) {
      return request("/api/downloads" + qs(params || {}));
    },
    createDownload: function (payload) {
      return request("/api/downloads", { method: "POST", body: payload });
    },
    createDownloadBatch: function (payload) {
      return request("/api/downloads/batch", { method: "POST", body: payload });
    },
    bulkDownloadAction: function (action) {
      return request("/api/downloads/bulk/" + encodeURIComponent(action), { method: "POST" });
    },
    pauseAllDownloads: function () {
      return request("/api/downloads/pause-all", { method: "POST" });
    },
    resumeAllDownloads: function () {
      return request("/api/downloads/resume-all", { method: "POST" });
    },
    getDownloadCookies: function () {
      return request("/api/downloads/cookies");
    },
    uploadDownloadCookies: async function (file) {
      var fd = new FormData();
      fd.append("file", file);
      var headers = {};
      if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
      var resp = await fetch("/api/downloads/cookies", {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
        body: fd,
      });
      if (resp.status === 401 && typeof onUnauthorized === "function") {
        csrfToken = "";
        onUnauthorized();
      }
      var data = null;
      try { data = await resp.json(); } catch (_e) {}
      if (!resp.ok) {
        var err = new Error((data && data.detail) || ("쿠키 업로드 실패 (" + resp.status + ")"));
        err.status = resp.status;
        throw err;
      }
      return data;
    },
    deleteDownloadCookies: function () {
      return request("/api/downloads/cookies", { method: "DELETE" });
    },
    probeDownload: function (url, maxItems) {
      return request("/api/downloads/probe", {
        method: "POST",
        body: { url: url, max_items: maxItems || 200 },
      });
    },
    listDownloadPresets: function () {
      return request("/api/downloads/presets");
    },
    createDownloadPreset: function (payload) {
      return request("/api/downloads/presets", { method: "POST", body: payload });
    },
    deleteDownloadPreset: function (id) {
      return request("/api/downloads/presets/" + encodeURIComponent(id), { method: "DELETE" });
    },
    pauseDownload: function (id) {
      return request("/api/downloads/" + encodeURIComponent(id) + "/pause", { method: "POST" });
    },
    resumeDownload: function (id) {
      return request("/api/downloads/" + encodeURIComponent(id) + "/resume", { method: "POST" });
    },
    cancelDownload: function (id) {
      return request("/api/downloads/" + encodeURIComponent(id) + "/cancel", { method: "POST" });
    },
    retryDownload: function (id) {
      return request("/api/downloads/" + encodeURIComponent(id) + "/retry", { method: "POST" });
    },
    downloadRetryStatus: function (ids) {
      return request("/api/downloads/retry-status", { method: "POST", body: { ids: ids } });
    },
    deleteDownload: function (id) {
      return request("/api/downloads/" + encodeURIComponent(id), { method: "DELETE" });
    },
    prioritizeDownload: function (id) {
      return request("/api/downloads/" + encodeURIComponent(id) + "/prioritize", { method: "POST" });
    },
    listDownloadBatches: function (params) {
      return request("/api/downloads/batches" + qs(params || {}));
    },
    listDownloadBatchJobs: function (batchId, params) {
      return request("/api/downloads/batches/" + encodeURIComponent(batchId) + "/jobs" + qs(params || {}));
    },
    pauseDownloadBatch: function (batchId) {
      return request("/api/downloads/batches/" + encodeURIComponent(batchId) + "/pause", { method: "POST" });
    },
    resumeDownloadBatch: function (batchId) {
      return request("/api/downloads/batches/" + encodeURIComponent(batchId) + "/resume", { method: "POST" });
    },
    cancelDownloadBatch: function (batchId) {
      return request("/api/downloads/batches/" + encodeURIComponent(batchId) + "/cancel", { method: "POST" });
    },
    retryFailedDownloadBatch: function (batchId) {
      return request("/api/downloads/batches/" + encodeURIComponent(batchId) + "/retry-failed", { method: "POST" });
    },

    // v1.0.0 Phase 2: System info, Korean patch notes, Vault unlock
    getSystemInfo: function () {
      return request("/api/system/info");
    },
    getPatchNotes: function () {
      return request("/api/system/patch-notes");
    },
    getUnlockStatus: function () {
      return request("/api/system/unlock-status");
    },
    unlockVault: function (passphrase) {
      return request("/api/system/unlock", { method: "POST", body: { passphrase: passphrase } });
    },

    // v1.0.0: Admin multi-user, quotas & yt-dlp engine
    getAdminOverview: function () {
      return request("/api/admin/overview");
    },
    createAdminUser: function (payload) {
      return request("/api/admin/users", { method: "POST", body: payload });
    },
    patchAdminUser: function (uid, payload) {
      return request("/api/admin/users/" + encodeURIComponent(uid), { method: "PATCH", body: payload });
    },
    patchAdminSettings: function (payload) {
      return request("/api/admin/settings", { method: "PATCH", body: payload });
    },
    getAdminYtdlp: function () {
      return request("/api/admin/ytdlp");
    },
    updateAdminYtdlp: function () {
      return request("/api/admin/ytdlp/update", { method: "POST" });
    },
    getAdminConcurrency: function () {
      return request("/api/admin/settings/concurrency");
    },
    putAdminConcurrency: function (payload) {
      return request("/api/admin/settings/concurrency", { method: "PUT", body: payload });
    },
    triggerSemanticReindex: function () {
      return request("/api/admin/semantic/reindex", { method: "POST" });
    },

    // v1.0.1: Full or trimmed audio extraction (MP3 / M4A) — save to library or direct download
    extractAudioSave: function (mediaId, payload) {
      return request("/api/v1/media/" + encodeURIComponent(mediaId) + "/extract-audio", {
        method: "POST",
        body: Object.assign({}, payload || {}, { mode: "save" }),
      });
    },
    extractAudioDownload: async function (mediaId, payload, opts) {
      const startGen = (opts && opts.sessionGen != null) ? opts.sessionGen : sessionGen;
      const headers = { "Content-Type": "application/json" };
      if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
      const resp = await fetch("/api/v1/media/" + encodeURIComponent(mediaId) + "/extract-audio", {
        method: "POST",
        credentials: "same-origin",
        headers: headers,
        body: JSON.stringify(Object.assign({}, payload || {}, { mode: "download" })),
      });
      if (resp.status === 401 && typeof onUnauthorized === "function") {
        csrfToken = "";
        onUnauthorized();
      }
      if (!resp.ok) {
        let msg = "오디오 추출 실패 (" + resp.status + ")";
        try {
          const d = await resp.json();
          if (d && d.detail) msg = d.detail;
        } catch (_err) {}
        throw new Error(msg);
      }
      const cd = resp.headers.get("content-disposition") || "";
      let filename = "audio." + ((payload && payload.format) || "mp3");
      const utf8Match = cd.match(/filename\*=UTF-8''([^;]+)/i);
      const plainMatch = cd.match(/filename="([^"]+)"/i);
      if (utf8Match) {
        try { filename = decodeURIComponent(utf8Match[1]); } catch (_err) {}
      } else if (plainMatch) {
        filename = plainMatch[1];
      }
      const blob = await resp.blob();
      if (sessionGen !== startGen) {
        return null;
      }
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(function () { URL.revokeObjectURL(url); }, 30000);
      return filename;
    },

    // v1.1.0: Editing Studio APIs
    startStudioRender: function (payload) {
      return request("/api/v1/studio/render", { method: "POST", body: payload });
    },
    getStudioJob: function (jobId) {
      return request("/api/v1/studio/jobs/" + encodeURIComponent(jobId));
    },
    importStudioYoutube: function (url, kind) {
      return request("/api/v1/studio/youtube-import", {
        method: "POST",
        body: { url: url, kind: kind || "audio" },
      });
    },
    getStudioDraft: function () {
      return request("/api/v1/studio/draft");
    },
    saveStudioDraft: function (draft, projectId) {
      // v1.2.1.3 L1: name the target project so a late save cannot revive a deleted one.
      var body = { draft: draft };
      if (projectId) body.project_id = String(projectId);
      return request("/api/v1/studio/draft", {
        method: "PUT",
        body: body,
      });
    },
    deleteStudioDraft: function () {
      return request("/api/v1/studio/draft", { method: "DELETE" });
    },
    listStudioProjects: function () {
      return request("/api/v1/studio/projects");
    },
    createStudioProject: function () {
      return request("/api/v1/studio/projects", { method: "POST", body: {} });
    },
    createStudioProjectFromState: function (state) {
      return request("/api/v1/studio/projects/from-state", { method: "POST", body: { state: state } });
    },
    openStudioProject: function (projectId) {
      return request("/api/v1/studio/projects/" + encodeURIComponent(projectId));
    },
    renameStudioProject: function (projectId, title) {
      return request("/api/v1/studio/projects/" + encodeURIComponent(projectId), {
        method: "PATCH",
        body: { title: title },
      });
    },
    deleteStudioProject: function (projectId) {
      return request("/api/v1/studio/projects/" + encodeURIComponent(projectId), { method: "DELETE" });
    },
    listStudioJobs: function () {
      return request("/api/v1/studio/jobs");
    },
    getStudioJobSnapshot: function (jobId) {
      return request("/api/v1/studio/jobs/" + encodeURIComponent(jobId) + "/snapshot");
    },
    cancelStudioJob: function (jobId) {
      return request("/api/v1/studio/jobs/" + encodeURIComponent(jobId) + "/cancel", { method: "POST", body: {} });
    },
    saveStudioPreview: function (jobId) {
      return request("/api/v1/studio/jobs/" + encodeURIComponent(jobId) + "/save", { method: "POST", body: {} });
    },
    // v1.3.0 M2C: Studio size estimation + Timeline filmstrip, waveform, keyframes
    estimateStudioSize: function (payload) {
      return request("/api/studio/estimate-size", { method: "POST", body: payload });
    },
    mediaFilmstripUrl: function (id) {
      return "/api/media/" + encodeURIComponent(id) + "/filmstrip";
    },
    getMediaWaveform: function (id, buckets) {
      var q = buckets ? ("?buckets=" + encodeURIComponent(String(buckets))) : "";
      return request("/api/media/" + encodeURIComponent(id) + "/waveform" + q);
    },
    getMediaKeyframes: function (id) {
      return request("/api/media/" + encodeURIComponent(id) + "/keyframes");
    },

    // v1.3.0 M2B: Hybrid AI Search, Smart OCR, People & Faces, Immich-style AI Settings
    hybridSearch: function (params) {
      var q = new URLSearchParams();
      if (params && params.q) q.set("q", params.q);
      if (params && params.person_ids && params.person_ids.length) q.set("person_ids", params.person_ids.join(","));
      if (params && params.similar_to) q.set("similar_to", params.similar_to);
      if (params && params.limit) q.set("limit", String(params.limit));
      if (params && params.offset) q.set("offset", String(params.offset));
      return request("/api/search/hybrid?" + q.toString());
    },
    triggerMediaOcr: function (mediaId) {
      return request("/api/media/" + encodeURIComponent(mediaId) + "/ocr", { method: "POST", body: {} });
    },
    getAiSettings: function () {
      return request("/api/ai/settings");
    },
    putAiSettings: function (payload) {
      return request("/api/ai/settings", { method: "PUT", body: payload });
    },
    getAiStatus: function () {
      return request("/api/ai/status");
    },
    scanMissingAi: function () {
      return request("/api/ai/scan-missing", { method: "POST", body: {} });
    },
    reclusterFaces: function (reset) {
      return request("/api/ai/recluster", { method: "POST", body: { reset: Boolean(reset) } });
    },
    resetAiFaces: function () {
      return request("/api/ai/faces/reset", { method: "POST", headers: { "X-Confirm-Destructive": "1" } });
    },
    getMediaDuplicates: function () {
      return request("/api/media/duplicates");
    },
    listPeople: function (opts) {
      var q = new URLSearchParams();
      if (opts && opts.include_hidden) q.set("include_hidden", "true");
      if (opts && opts.include_all) q.set("include_all", "true");
      var qs = q.toString();
      return request("/api/people" + (qs ? "?" + qs : ""));
    },
    getPersonDetail: function (personId) {
      return request("/api/people/" + encodeURIComponent(personId));
    },
    patchPerson: function (personId, payload) {
      return request("/api/people/" + encodeURIComponent(personId), { method: "PATCH", body: payload });
    },
    mergePeople: function (targetId, sourceIds) {
      return request("/api/people/merge", { method: "POST", headers: { "X-Confirm-Destructive": "1" }, body: { target_id: targetId, source_ids: sourceIds } });
    },
    deletePerson: function (personId) {
      return request("/api/people/" + encodeURIComponent(personId), { method: "DELETE" });
    },
    patchFace: function (faceId, payload) {
      return request("/api/faces/" + encodeURIComponent(faceId), { method: "PATCH", body: payload });
    },
    detectMediaFaces: function (mediaId) {
      return request("/api/media/" + encodeURIComponent(mediaId) + "/faces/detect", { method: "POST", body: {} });
    },
  };
})();
