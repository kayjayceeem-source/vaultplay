/* KeepPlay v1.7.2 — bounded, in-tab cache of account-scoped thumbnails.
 * Keys include the account and thumbnail version because both are in the URL.
 * Nothing is persisted here; logout and account changes revoke every ObjectURL. */
(function () {
  "use strict";

  var lowMemory = typeof navigator !== "undefined" && navigator.deviceMemory && navigator.deviceMemory <= 4;
  var MAX_BYTES = (lowMemory ? 16 : 32) * 1024 * 1024;
  var MAX_ITEMS = lowMemory ? 600 : 1200;
  var THUMB = /^\/api\/media\/([^/?]+)\/thumb\/account\/([^/?]+)\/[^/?]+(?:\?.*)?$/;

  var account = null;
  var generation = 0;
  var entries = new Map();
  var pending = new Map();
  var bindings = new Map();
  var totalBytes = 0;
  var hits = 0;
  var misses = 0;
  var observer = null;

  function apiGen() {
    return window.VP_API && window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
  }

  function current(token) {
    return token.gen === generation && token.api === apiGen() && token.account === account && account !== null;
  }

  function token() {
    return { gen: generation, api: apiGen(), account: account };
  }

  function revoke(entry) {
    try { URL.revokeObjectURL(entry.objectUrl); } catch (_e) {}
  }

  function connectedImages(url) {
    var out = [];
    bindings.forEach(function (b, img) {
      if (b.url !== url) return;
      if (!img.isConnected && b.attached) {
        bindings.delete(img);
      } else if (img.isConnected) {
        b.attached = true;
        out.push(img);
      }
    });
    return out;
  }

  function drop(url, restore) {
    var p = pending.get(url);
    if (p && !restore) {
      pending.delete(url);
      p.controller.abort();
    }
    var e = entries.get(url);
    if (!e) return;
    entries.delete(url);
    totalBytes -= e.size;
    connectedImages(url).forEach(function (img) {
      if (img.getAttribute("src") !== e.objectUrl) return;
      if (restore) img.src = url;
      else img.removeAttribute("src");
    });
    revoke(e);
  }

  function trim() {
    if (entries.size <= MAX_ITEMS && totalBytes <= MAX_BYTES) return;
    // Prefer offscreen entries. Entries still displayed fall back to their
    // original (browser-cached) URL only if the entire cache is displayed.
    var used = new Set();
    bindings.forEach(function (b, img) {
      if (img.isConnected) {
        b.attached = true;
        used.add(b.url);
      } else if (b.attached) {
        bindings.delete(img);
        if (observer) observer.unobserve(img);
      }
    });
    var candidates = Array.from(entries.keys());
    candidates = candidates.filter(function (k) { return !used.has(k); })
      .concat(candidates.filter(function (k) { return used.has(k); }));
    for (var i = 0; i < candidates.length; i++) {
      if (entries.size <= MAX_ITEMS && totalBytes <= MAX_BYTES) break;
      drop(candidates[i], true);
    }
  }

  function cached(url) {
    var e = entries.get(url);
    if (!e) return null;
    entries.delete(url);
    entries.set(url, e);
    return e;
  }

  function load(url, mediaId, eager) {
    var e = cached(url);
    if (e) {
      hits++;
      return Promise.resolve(e);
    }
    if (pending.has(url)) return pending.get(url).promise;

    misses++;
    var t = token();
    var controller = new AbortController();
    var p = { controller: controller, mediaId: mediaId, promise: null };
    var options = {
      credentials: "same-origin",
      headers: { Accept: "image/webp,image/apng,image/*,*/*;q=0.8" },
      signal: controller.signal,
      priority: eager ? "high" : "low",
    };
    p.promise = fetch(url, options).then(function (resp) {
      if (!resp.ok) throw new Error("thumbnail unavailable");
      var control = (resp.headers.get("Cache-Control") || "").toLowerCase();
      if (control.indexOf("no-store") >= 0) throw new Error("thumbnail not cacheable");
      return resp.blob();
    }).then(function (blob) {
      if (!current(t) || pending.get(url) !== p) return null;
      pending.delete(url);
      if (!blob || !blob.size || blob.size > MAX_BYTES) return { fallback: true };
      var rec = {
        objectUrl: URL.createObjectURL(blob),
        size: blob.size,
        mediaId: mediaId,
      };
      entries.set(url, rec);
      totalBytes += rec.size;
      return rec;
    }).catch(function () {
      if (!current(t) || pending.get(url) !== p) return null;
      pending.delete(url);
      return { fallback: true };
    });
    pending.set(url, p);
    return p.promise;
  }

  function release(img) {
    bindings.delete(img);
    if (observer) observer.unobserve(img);
  }

  function start(img) {
    var b = bindings.get(img);
    if (!b) return;
    if (observer) observer.unobserve(img);
    if (!current(b.token)) {
      release(img);
      return;
    }
    if (img.isConnected) b.attached = true;
    b.started = true;
    load(b.url, b.mediaId, b.eager).then(function (result) {
      if (!current(b.token) || bindings.get(img) !== b || !result) return;
      if (img.isConnected) b.attached = true;
      if (b.attached && !img.isConnected) {
        release(img);
        trim();
        return;
      }
      if (!result.fallback && entries.get(b.url) !== result) {
        // Revoked or evicted before this image received it.
        img.src = b.url;
      } else {
        img.src = result.fallback ? b.url : result.objectUrl;
      }
      trim();
    });
  }

  function getObserver() {
    if (!observer && typeof IntersectionObserver === "function") {
      observer = new IntersectionObserver(function (changes) {
        changes.forEach(function (change) {
          if (change.isIntersecting) start(change.target);
        });
      }, { rootMargin: "300px 0px" });
    }
    return observer;
  }

  // Returns true when this cache owns loading the image.
  function attach(img, src, eager) {
    var m = THUMB.exec(String(src || ""));
    if (!m || account === null || m[2] !== encodeURIComponent(account)) return false;
    if (typeof fetch !== "function" || typeof AbortController !== "function" ||
        typeof URL === "undefined" || !URL.createObjectURL) return false;

    var mediaId;
    try { mediaId = decodeURIComponent(m[1]); } catch (_e) { return false; }
    var b = { url: src, mediaId: mediaId, eager: !!eager, token: token(), attached: false, started: false };
    bindings.set(img, b);
    img.setAttribute("data-thumb-src", src);

    var e = cached(src);
    if (e) {
      hits++;
      b.started = true;
      img.src = e.objectUrl;
      return true;
    }
    if (eager || !getObserver()) start(img);
    else getObserver().observe(img);
    return true;
  }

  function releaseWithin(root) {
    if (!root) return;
    if (root.tagName === "IMG") release(root);
    else if (root.querySelectorAll) {
      root.querySelectorAll("img.media-thumb-img").forEach(release);
    }
  }

  function evict(mediaId) {
    var key = String(mediaId || "");
    var urls = new Set();
    entries.forEach(function (e, url) { if (e.mediaId === key) urls.add(url); });
    pending.forEach(function (p, url) { if (p.mediaId === key) urls.add(url); });
    urls.forEach(function (url) {
      var p = pending.get(url);
      if (p) {
        pending.delete(url);
        p.controller.abort();
        // Images waiting for the invalidated request use the normal image path.
        bindings.forEach(function (b, img) {
          if (b.url === url && b.started && current(b.token) && img.isConnected) img.src = url;
        });
      }
      drop(url, true);
    });
  }

  function clear() {
    generation++;
    pending.forEach(function (p) { p.controller.abort(); });
    pending.clear();
    bindings.forEach(function (_b, img) {
      img.removeAttribute("src");
      img.removeAttribute("data-thumb-src");
    });
    bindings.clear();
    if (observer) {
      observer.disconnect();
      observer = null;
    }
    entries.forEach(revoke);
    entries.clear();
    totalBytes = 0;
  }

  function setAccount(uid) {
    clear();
    account = uid === undefined || uid === null ? null : String(uid);
    if (window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.clear();
  }

  window.VP_THUMB_MEMORY = {
    attach: attach,
    releaseWithin: releaseWithin,
    evict: evict,
    clear: clear,
    setAccount: setAccount,
    stats: function () {
      return { count: entries.size, totalBytes: totalBytes, pending: pending.size, hits: hits, misses: misses };
    },
  };
})();
