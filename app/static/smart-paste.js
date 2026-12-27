/* KeepPlay v1.2.2 — Smart Paste (clipboard image upload + supported video URL -> Downloads) */
(function () {
  "use strict";

  var VIDEO_HOST_SUFFIXES = [
    "youtube.com",
    "youtu.be",
    "vimeo.com",
    "tiktok.com",
    "x.com",
    "twitter.com",
    "fxtwitter.com",
    "vxtwitter.com",
    "instagram.com",
    "twitch.tv",
    "reddit.com",
    "redd.it",
    "bilibili.com",
    "b23.tv",
    "dailymotion.com",
    "dai.ly",
    "facebook.com",
    "fb.watch",
    "rumble.com",
    "soundcloud.com",
    "kick.com",
    "tv.naver.com",
    "tv.kakao.com",
    "sooplive.co.kr",
    "afreecatv.com",
    "nicovideo.jp",
    "streamable.com",
    "loom.com",
    "threads.net",
    "threads.com",
  ];

  var DIRECT_VIDEO_EXT = /\.(mp4|webm|mov|m4v|mkv|m3u8)(\?|#|$)/i;

  function isEditableElement(el) {
    if (!el || el.nodeType !== 1) return false;
    var tag = (el.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (el.isContentEditable) return true;
    if (typeof el.closest === "function") {
      if (el.closest('input, textarea, select, [contenteditable="true"], [contenteditable=""]')) {
        return true;
      }
    }
    return false;
  }

  function isEditableContext(ev) {
    if (isEditableElement(ev && ev.target)) return true;
    if (isEditableElement(document.activeElement)) return true;
    return false;
  }

  function hostMatches(hostname, suffix) {
    return hostname === suffix || hostname.endsWith("." + suffix);
  }


  // Client-side guard only; backend validate_download_url is the real enforcement.
  function isPrivateOrLoopbackHost(hostname) {
    var host = String(hostname || "").toLowerCase().replace(/^\[|\]$/g, "");
    if (!host) return true;
    if (host === "localhost" || host.endsWith(".localhost")) return true;
    if (host === "::1" || host === "::" || host === "0.0.0.0") return true;
    if (host.indexOf("::ffff:") === 0) host = host.slice(7);
    var m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
    if (!m) return false;
    var a = Number(m[1]);
    var b = Number(m[2]);
    if (a === 0 || a === 10 || a === 127) return true;
    if (a === 192 && b === 168) return true;
    if (a === 169 && b === 254) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    return false;
  }

  function parseSupportedVideoUrl(raw) {
    var trimmed = String(raw || "").trim();
    if (!trimmed || /\s/.test(trimmed)) return null;
    var parsed;
    try {
      parsed = new URL(trimmed);
    } catch (_err) {
      return null;
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    var host = (parsed.hostname || "").toLowerCase();
    if (!host) return null;
    if (isPrivateOrLoopbackHost(host)) return null;
    for (var i = 0; i < VIDEO_HOST_SUFFIXES.length; i++) {
      if (hostMatches(host, VIDEO_HOST_SUFFIXES[i])) return parsed.href;
    }
    if (DIRECT_VIDEO_EXT.test(parsed.pathname || "")) return parsed.href;
    return null;
  }

  function extractVideoUrls(text) {
    var lines = String(text || "").split(/[\r\n]+/);
    var urls = [];
    var seen = new Set();
    for (var i = 0; i < lines.length; i++) {
      var candidate = lines[i].trim();
      if (!candidate) continue;
      var valid = parseSupportedVideoUrl(candidate);
      if (!valid) return [];
      if (!seen.has(valid)) {
        seen.add(valid);
        urls.push(valid);
      }
    }
    return urls;
  }

  function extForMime(mime) {
    var m = String(mime || "").toLowerCase();
    if (m === "image/jpeg" || m === "image/jpg") return ".jpg";
    if (m === "image/webp") return ".webp";
    if (m === "image/gif") return ".gif";
    return ".png";
  }

  function stampFilename(mime, idx) {
    var now = new Date();
    function pad(n) { return n < 10 ? "0" + n : String(n); }
    var stamp = now.getFullYear() + pad(now.getMonth() + 1) + pad(now.getDate())
      + "-" + pad(now.getHours()) + pad(now.getMinutes()) + pad(now.getSeconds());
    return "paste-" + stamp + (idx > 0 ? ("-" + (idx + 1)) : "") + extForMime(mime);
  }

  function extractClipboardImages(dt) {
    if (!dt) return [];
    var files = [];
    var seen = new Set();
    function pushFile(f) {
      if (!f || !String(f.type || "").startsWith("image/")) return;
      var key = (f.name || "") + ":" + f.size + ":" + f.type + ":" + (f.lastModified || 0);
      if (seen.has(key)) return;
      seen.add(key);
      var needsName = !f.name || /^image\.(png|jpe?g|webp|gif)$/i.test(f.name);
      if (needsName && typeof File === "function") {
        try {
          files.push(new File([f], stampFilename(f.type, files.length), { type: f.type || "image/png" }));
          return;
        } catch (_err) {}
      }
      files.push(f);
    }
    if (dt.items && dt.items.length) {
      for (var i = 0; i < dt.items.length; i++) {
        var it = dt.items[i];
        if (it && it.kind === "file" && String(it.type || "").startsWith("image/")) {
          pushFile(it.getAsFile());
        }
      }
    }
    if (!files.length && dt.files && dt.files.length) {
      for (var j = 0; j < dt.files.length; j++) {
        pushFile(dt.files[j]);
      }
    }
    return files;
  }

  function bind(hooks) {
    hooks = hooks || {};
    function onPaste(ev) {
      if (!ev || ev.defaultPrevented) return;
      if (typeof hooks.isEnabled === "function" && !hooks.isEnabled()) return;
      if (isEditableContext(ev)) return;
      var dt = ev.clipboardData;
      if (!dt) return;

      var images = extractClipboardImages(dt);
      if (images.length > 0) {
        ev.preventDefault();
        if (typeof hooks.onPasteImages === "function") hooks.onPasteImages(images);
        return;
      }

      var text = "";
      try { text = dt.getData("text/plain") || ""; } catch (_err) { text = ""; }
      var urls = extractVideoUrls(text);
      if (urls.length > 0) {
        ev.preventDefault();
        if (typeof hooks.onPasteVideoUrls === "function") hooks.onPasteVideoUrls(urls);
      }
    }
    window.addEventListener("paste", onPaste);
    return function unbind() { window.removeEventListener("paste", onPaste); };
  }

  window.VP_SMART_PASTE = {
    bind: bind,
    isEditableContext: isEditableContext,
    parseSupportedVideoUrl: parseSupportedVideoUrl,
    isPrivateOrLoopbackHost: isPrivateOrLoopbackHost,
    extractVideoUrls: extractVideoUrls,
  };
})();
