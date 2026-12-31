/* KeepPlay v1.4.0 — Bounded in-memory proxy Blob/ObjectURL LRU cache.
 *
 * Security invariants:
 * - Strictly volatile RAM only (never writes decrypted media to disk, IndexedDB, or Cache API).
 * - HTTP responses keep Cache-Control: private, no-store.
 * - clear() aborts every in-flight fetch and revokes every ObjectURL on logout / 401.
 *
 * Workflow goal:
 * - Short/medium proxy videos warm in the background AFTER current playback is ready,
 *   making repeat scrubbing, Quick Edit entry, and re-opening 0ms local operations even
 *   over high-RTT external networks.
 */
(function () {
  "use strict";

  var HARD_MAX_BYTES = 512 * 1024 * 1024;  // 512 MiB hard ceiling (never exceeded)
  var LOW_RAM_BYTES = 256 * 1024 * 1024;   // 256 MiB cap for <= 4 GB RAM devices

  function computeBudgetBytes(deviceMemoryGb) {
    var mem = typeof deviceMemoryGb === "number" && isFinite(deviceMemoryGb) && deviceMemoryGb > 0
      ? deviceMemoryGb
      : (typeof navigator !== "undefined" && typeof navigator.deviceMemory === "number" ? navigator.deviceMemory : 8);
    if (mem <= 4) return LOW_RAM_BYTES;
    return HARD_MAX_BYTES;
  }

  var MAX_TOTAL_BYTES = Math.min(HARD_MAX_BYTES, computeBudgetBytes());
  var MAX_ITEM_BYTES = MAX_TOTAL_BYTES >= HARD_MAX_BYTES ? (64 * 1024 * 1024) : (40 * 1024 * 1024);
  var MAX_ITEMS = MAX_TOTAL_BYTES >= HARD_MAX_BYTES ? 32 : 20;

  // Map preserves insertion order: oldest at front, most-recently-used at back.
  var entries = new Map(); // mediaId -> { objectUrl, size, sourceUrl }
  var pending = new Map(); // mediaId -> { controller, promise }
  var totalBytes = 0;
  var hits = 0;
  var misses = 0;
  var sessionGen = 0;

  function revokeEntry(rec) {
    if (!rec) return;
    if (rec.objectUrl) {
      try { URL.revokeObjectURL(rec.objectUrl); } catch (_e) {}
    }
  }

  function evictOldestIfNeeded(incomingBytes) {
    while (
      entries.size > 0 &&
      (entries.size >= MAX_ITEMS || (totalBytes + incomingBytes) > MAX_TOTAL_BYTES)
    ) {
      var oldestKey = entries.keys().next().value;
      if (oldestKey === undefined) break;
      var old = entries.get(oldestKey);
      entries.delete(oldestKey);
      if (old) {
        totalBytes = Math.max(0, totalBytes - (old.size || 0));
        revokeEntry(old);
      }
    }
  }

  function canonicalProxyUrl(streamUrl, rev) {
    var raw = String(streamUrl || "");
    if (!raw) return "";
    var base = raw.split("?")[0];
    var url = base + "?quality=proxy";
    if (rev !== undefined && rev !== null && String(rev) !== "") {
      url += "&v=" + encodeURIComponent(String(rev));
    }
    return url;
  }

  function revisionOf(url, rev) {
    if (rev !== undefined && rev !== null && String(rev) !== "") return String(rev);
    var m = String(url || "").match(/[?&]v=([^&]*)/);
    return m ? decodeURIComponent(m[1]) : "";
  }

  function getUrl(mediaId, expectedSourceUrl, rev) {
    var key = String(mediaId || "");
    if (!key) return null;
    var rec = entries.get(key);
    if (!rec) {
      misses++;
      return null;
    }
    var wantRev = revisionOf(expectedSourceUrl, rev);
    var haveRev = rec.rev || revisionOf(rec.sourceUrl, "");
    if (wantRev && haveRev && wantRev !== haveRev) {
      // Overwrite changed the asset revision: never return the pre-edit blob.
      evict(key);
      misses++;
      return null;
    }
    if (expectedSourceUrl && rec.sourceUrl && rec.sourceUrl !== expectedSourceUrl) {
      // Underlying revision/URL changed: evict stale blob.
      evict(key);
      misses++;
      return null;
    }
    // Refresh LRU position.
    entries.delete(key);
    entries.set(key, rec);
    hits++;
    return rec.objectUrl;
  }

  function has(mediaId) {
    return entries.has(String(mediaId || ""));
  }

  function evict(mediaId) {
    if (window.VP_THUMB_MEMORY) window.VP_THUMB_MEMORY.evict(mediaId);
    var key = String(mediaId || "");
    if (!key) return;
    var inflight = pending.get(key);
    if (inflight) {
      try { inflight.controller.abort(); } catch (_e) {}
      pending.delete(key);
    }
    var rec = entries.get(key);
    if (rec) {
      entries.delete(key);
      totalBytes = Math.max(0, totalBytes - (rec.size || 0));
      revokeEntry(rec);
    }
  }

  function cancelAllPending() {
    pending.forEach(function (item) {
      try { item.controller.abort(); } catch (_e) {}
    });
    pending.clear();
  }

  function cancelExcept(keepMediaId) {
    var keep = String(keepMediaId || "");
    pending.forEach(function (item, key) {
      if (key !== keep) {
        try { item.controller.abort(); } catch (_e) {}
        pending.delete(key);
      }
    });
  }

  function clear() {
    if (window.VP_THUMB_MEMORY) window.VP_THUMB_MEMORY.clear();
    sessionGen++;
    cancelAllPending();
    entries.forEach(function (rec) {
      revokeEntry(rec);
    });
    entries.clear();
    totalBytes = 0;
  }

  function readCappedBlob(resp, maxBytes, signal) {
    var ct = resp.headers.get("Content-Type") || "video/mp4";
    if (!resp.body || typeof resp.body.getReader !== "function") {
      return resp.blob().then(function (b) {
        if (b.size > maxBytes) return null;
        return b;
      });
    }
    var reader = resp.body.getReader();
    var chunks = [];
    var received = 0;
    function pump() {
      if (signal && signal.aborted) {
        try { reader.cancel(); } catch (_e) {}
        return Promise.resolve(null);
      }
      return reader.read().then(function (step) {
        if (step.done) {
          return new Blob(chunks, { type: ct });
        }
        var val = step.value;
        if (val) {
          received += val.byteLength;
          if (received > maxBytes) {
            try { reader.cancel(); } catch (_e) {}
            return null;
          }
          chunks.push(val);
        }
        return pump();
      });
    }
    return pump();
  }

  function warm(mediaId, sourceUrl, rev) {
    var key = String(mediaId || "");
    var url = String(sourceUrl || "");
    if (!key || !url) return Promise.resolve(null);
    var wantRev = revisionOf(url, rev);

    var existing = entries.get(key);
    if (existing && existing.sourceUrl === url && (!wantRev || !existing.rev || existing.rev === wantRev)) {
      return Promise.resolve(existing.objectUrl);
    }
    var inflight = pending.get(key);
    if (inflight && inflight.sourceUrl === url) return inflight.promise;
    if (inflight) {
      try { inflight.controller.abort(); } catch (_e) {}
      pending.delete(key);
    }

    var myGen = sessionGen;
    var controller = typeof AbortController === "function" ? new AbortController() : { abort: function () {}, signal: undefined };

    var p = fetch(url, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      signal: controller.signal,
    }).then(function (resp) {
      if (!resp.ok || myGen !== sessionGen) return null;
      var cl = Number(resp.headers.get("Content-Length") || 0);
      if (cl > MAX_ITEM_BYTES) {
        try { controller.abort(); } catch (_e) {}
        return null;
      }
      return readCappedBlob(resp, MAX_ITEM_BYTES, controller.signal);
    }).then(function (blob) {
      pending.delete(key);
      if (!blob || blob.size === 0 || blob.size > MAX_ITEM_BYTES || myGen !== sessionGen) {
        return null;
      }
      // Replace any older version for this key.
      if (entries.has(key)) {
        var old = entries.get(key);
        entries.delete(key);
        if (old) {
          totalBytes = Math.max(0, totalBytes - (old.size || 0));
          revokeEntry(old);
        }
      }
      evictOldestIfNeeded(blob.size);
      if (totalBytes + blob.size > MAX_TOTAL_BYTES) {
        return null;
      }
      var objectUrl = URL.createObjectURL(blob);
      entries.set(key, { objectUrl: objectUrl, size: blob.size, sourceUrl: url, rev: wantRev });
      totalBytes += blob.size;
      return objectUrl;
    }).catch(function () {
      pending.delete(key);
      return null;
    });

    pending.set(key, { controller: controller, promise: p, sourceUrl: url });
    return p;
  }

  function stats() {
    return {
      count: entries.size,
      totalBytes: totalBytes,
      pending: pending.size,
      hits: hits,
      misses: misses,
      maxTotalBytes: MAX_TOTAL_BYTES,
      maxItemBytes: MAX_ITEM_BYTES,
      maxItems: MAX_ITEMS,
    };
  }

  window.VP_MEDIA_CACHE = {
    canonicalProxyUrl: canonicalProxyUrl,
    getUrl: getUrl,
    has: has,
    warm: warm,
    evict: evict,
    cancelPending: cancelAllPending,
    cancelExcept: cancelExcept,
    clear: clear,
    stats: stats,
  };
})();
