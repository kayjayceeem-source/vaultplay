/* v1.7.3 cookie drop/paste: drop a Netscape cookies.txt anywhere in the app,
 * or paste Netscape cookie text, to save it as the one stored cookie file.
 * Files are told apart by content, not by name. Media drops keep working:
 * only drops whose files are all small text files are inspected, and a
 * non-cookie text file is passed on to the normal upload path.
 * Cookie values are never shown or logged. */
(function () {
  "use strict";

  var MAX_COOKIE_BYTES = 512 * 1024;
  var overlay = null;

  function looksLikeNetscapeCookies(text) {
    if (!text) return false;
    var lines = String(text).split(/\r?\n/);
    var entries = 0;
    for (var i = 0; i < lines.length; i++) {
      var ln = lines[i].trim();
      if (!ln) continue;
      if (ln.indexOf("#HttpOnly_") === 0) ln = ln.slice(10);
      else if (ln.charAt(0) === "#") continue;
      var parts = ln.split("\t");
      if (parts.length >= 7 && /^(TRUE|FALSE)$/i.test(parts[1]) && /^(TRUE|FALSE)$/i.test(parts[3])) {
        entries += 1;
      }
    }
    return entries > 0;
  }

  function toast(msg, isError) {
    document.dispatchEvent(new CustomEvent("vp:toast", { detail: { message: msg, error: Boolean(isError) } }));
  }

  function savedMessage(st) {
    var sites = (st && Array.isArray(st.sites)) ? st.sites : [];
    if (!sites.length) return "쿠키를 저장했어요.";
    var names = sites.map(function (s) { return s.site; }).join(", ");
    var expiries = sites.map(function (s) { return s.expires_at; }).filter(Boolean);
    var tail = "";
    if (expiries.length) {
      var d = new Date(Math.min.apply(null, expiries) * 1000);
      tail = " · " + d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0") + "까지";
    }
    return names + " 쿠키 저장됨" + tail;
  }

  function uploadBlob(blob, name) {
    if (!window.VP_API || typeof window.VP_API.uploadDownloadCookies !== "function") return;
    var file = blob instanceof File ? blob : new File([blob], name || "cookies.txt", { type: "text/plain" });
    window.VP_API.uploadDownloadCookies(file).then(function (st) {
      toast(savedMessage(st));
      document.dispatchEvent(new CustomEvent("kp-cookies-changed", { detail: st }));
    }).catch(function (err) {
      toast((err && err.message) || "쿠키를 저장하지 못했어요. Netscape 형식의 cookies.txt인지 확인해 주세요.", true);
    });
  }

  function isExternalFileDrag(ev) {
    var dt = ev.dataTransfer;
    if (!dt || !dt.types) return false;
    var types = Array.prototype.slice.call(dt.types);
    if (types.indexOf("Files") === -1) return false;
    if (types.indexOf("text/html") !== -1 || types.indexOf("text/uri-list") !== -1) return false;
    return true;
  }

  function ensureOverlay() {
    if (overlay) return overlay;
    overlay = document.createElement("div");
    overlay.id = "kpCookieDropHint";
    overlay.hidden = true;
    overlay.setAttribute("aria-hidden", "true");
    overlay.style.cssText = "position:fixed;left:0;right:0;bottom:18px;z-index:96;display:flex;justify-content:center;pointer-events:none;";
    var card = document.createElement("div");
    card.style.cssText = "padding:10px 16px;border-radius:12px;background:rgba(20,24,32,.88);color:#fff;font-size:14px;box-shadow:0 6px 24px rgba(0,0,0,.25);";
    card.textContent = "영상·사진은 보관함에 올라가요 · cookies.txt는 쿠키로 저장돼요";
    overlay.appendChild(card);
    document.body.appendChild(overlay);
    return overlay;
  }

  function showHint(on) {
    var el = ensureOverlay();
    el.hidden = !on;
  }

  function candidateTextFiles(files) {
    if (!files.length) return false;
    for (var i = 0; i < files.length; i++) {
      var f = files[i];
      var type = String(f.type || "");
      if (f.size > MAX_COOKIE_BYTES) return false;
      if (type && type.indexOf("text/") !== 0) return false;
    }
    return true;
  }

  function forwardToMediaUpload(files) {
    var snapshot = { entries: [], files: files, usedEntries: false };
    if (!window.VP_DROP_FILES) return;
    window.VP_DROP_FILES.collectDroppedMedia(snapshot).then(function (collected) {
      if (!collected.files.length) toast("업로드할 영상·사진이 없습니다 (건너뜀 " + (collected.skippedUnsupported || files.length) + "개)", true);
    }).catch(function () {});
  }

  var depth = 0;
  window.addEventListener("dragenter", function (ev) {
    if (!isExternalFileDrag(ev)) return;
    depth += 1;
    showHint(true);
  }, true);
  window.addEventListener("dragleave", function (ev) {
    if (!isExternalFileDrag(ev)) return;
    depth = Math.max(0, depth - 1);
    if (depth === 0) showHint(false);
  }, true);
  window.addEventListener("dragend", function () { depth = 0; showHint(false); }, true);

  window.addEventListener("drop", function (ev) {
    depth = 0;
    showHint(false);
    if (!isExternalFileDrag(ev)) return;
    var files = Array.prototype.slice.call((ev.dataTransfer && ev.dataTransfer.files) || []);
    // Folders or media: leave the event to the existing upload handlers.
    var hasDir = false;
    var items = ev.dataTransfer.items;
    if (items) {
      for (var i = 0; i < items.length; i++) {
        try {
          var entry = items[i].webkitGetAsEntry && items[i].webkitGetAsEntry();
          if (entry && entry.isDirectory) hasDir = true;
        } catch (_e) {}
      }
    }
    if (hasDir || !candidateTextFiles(files)) return;
    var snapshotFiles = files;
    ev.preventDefault();
    ev.stopImmediatePropagation();
    Promise.all(snapshotFiles.map(function (f) { return f.text(); })).then(function (texts) {
      var cookieIdx = -1;
      for (var j = 0; j < texts.length; j++) {
        if (looksLikeNetscapeCookies(texts[j])) { cookieIdx = j; break; }
      }
      if (cookieIdx >= 0) {
        uploadBlob(snapshotFiles[cookieIdx], "cookies.txt");
      } else {
        forwardToMediaUpload(snapshotFiles);
      }
    }).catch(function () {
      toast("놓은 파일을 읽지 못했습니다.", true);
    });
  }, true);

  document.addEventListener("paste", function (ev) {
    var cd = ev.clipboardData;
    if (!cd) return;
    var text = cd.getData("text/plain") || "";
    if (!looksLikeNetscapeCookies(text)) return;
    ev.preventDefault();
    ev.stopImmediatePropagation();
    uploadBlob(new Blob([text], { type: "text/plain" }), "cookies.txt");
  }, true);

  document.addEventListener("kp-cookies-changed", function () {
    var status = document.getElementById("dlTabCookiesStatus");
    if (!status || !window.VP_API || !window.VP_API.getDownloadCookies) return;
    window.VP_API.getDownloadCookies().then(function (st) {
      var del = document.getElementById("dlTabCookiesDeleteBtn");
      if (st && st.has_cookies) {
        var sites = Array.isArray(st.sites) ? st.sites : [];
        status.textContent = sites.length ? sites.map(function (s) { return s.site; }).join(", ") + " 쿠키 저장됨" : "암호화 보관 중";
        status.classList.add("is-ready");
        if (del) del.hidden = false;
      }
    }).catch(function () {});
  });

  window.KP_COOKIE_DROP = { looksLikeNetscapeCookies: looksLikeNetscapeCookies };
})();
