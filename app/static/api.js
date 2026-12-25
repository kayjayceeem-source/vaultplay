/* VaultPlay API client — attaches X-CSRF-Token on mutating calls. */
(function () {
  "use strict";

  let csrfToken = "";
  let onUnauthorized = null;

  function setCsrfToken(token) {
    csrfToken = token || "";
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

  window.VP_API = {
    setCsrfToken: setCsrfToken,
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
    logout: function () {
      return request("/api/auth/logout", { method: "POST" });
    },
    listMedia: function (params) {
      return request("/api/media" + qs(params));
    },
    patchMedia: function (id, patch) {
      return request("/api/media/" + encodeURIComponent(id), {
        method: "PATCH",
        body: patch,
      });
    },
    deleteMedia: function (id) {
      return request("/api/media/" + encodeURIComponent(id), { method: "DELETE" });
    },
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
    listTags: function () {
      return request("/api/tags");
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
  };
})();
