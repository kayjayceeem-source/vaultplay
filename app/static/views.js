/* VaultPlay v0.2.3 Gallery Cards, Collections & Extracted Frames Renderer. */
(function () {
  "use strict";

  var activePreviewVid = null;
  // Hover previews are tracked so a re-render, view switch, or logout can stop them.
  var hoverTimers = new Set();
  var previewVids = new Set();

  function clearHoverPreviews() {
    hoverTimers.forEach(function (id) { clearTimeout(id); });
    hoverTimers.clear();
    previewVids.forEach(function (vid) {
      vid.classList.remove("playing");
      try { vid.pause(); } catch (_e) {}
      vid.removeAttribute("src");
      try { vid.load(); } catch (_e) {}
      if (vid.parentNode) vid.parentNode.removeChild(vid);
    });
    previewVids.clear();
    activePreviewVid = null;
  }

  function stopCardPreviews(card) {
    if (!card.querySelectorAll) return;
    card.querySelectorAll("video.media-preview-vid").forEach(function (vid) {
      stopPreview(vid);
      previewVids.delete(vid);
      vid.remove();
      if (activePreviewVid === vid) activePreviewVid = null;
    });
  }

  function fmtDur(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    var r = s % 60;
    if (h > 0) return h + ":" + String(m).padStart(2, "0") + ":" + String(r).padStart(2, "0");
    return m + ":" + String(r).padStart(2, "0");
  }

  function stopPreview(vid) {
    if (!vid) return;
    vid.classList.remove("playing");
    try { vid.pause(); } catch (_e) {}
    vid.removeAttribute("src");
    try { vid.load(); } catch (_e) {}
    if (activePreviewVid === vid) activePreviewVid = null;
  }


  function itemDateKey(item) {
    var raw = (item && (item.taken_at || item.ingested_at || item.created_at)) || "";
    var s = String(raw).trim();
    if (!s) return "0000-00-00";
    // Convert UTC / offset-aware timestamps to local date; leave naive EXIF YYYY-MM-DD as-is.
    if (/[zZ]$|[+-]\d{2}:?\d{2}$/.test(s)) {
      var dt = new Date(s);
      if (!isNaN(dt.getTime())) {
        return dt.getFullYear() + "-" + String(dt.getMonth() + 1).padStart(2, "0") + "-" + String(dt.getDate()).padStart(2, "0");
      }
    }
    var m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (m) return m[1] + "-" + m[2] + "-" + m[3];
    return "0000-00-00";
  }

  function formatDateGroupLabel(dateKey) {
    if (!dateKey || dateKey === "0000-00-00") return "날짜 없음";
    var parts = dateKey.split("-");
    var y = Number(parts[0]), mo = Number(parts[1]), d = Number(parts[2]);
    if (!y || !mo || !d) return dateKey;
    var now = new Date();
    var todayKey = now.getFullYear() + "-" + String(now.getMonth() + 1).padStart(2, "0") + "-" + String(now.getDate()).padStart(2, "0");
    var yest = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
    var yestKey = yest.getFullYear() + "-" + String(yest.getMonth() + 1).padStart(2, "0") + "-" + String(yest.getDate()).padStart(2, "0");
    if (dateKey === todayKey) return "오늘 · " + mo + "월 " + d + "일";
    if (dateKey === yestKey) return "어제 · " + mo + "월 " + d + "일";
    return y + "년 " + mo + "월 " + d + "일";
  }

  function formatScrubberMonth(dateKey) {
    if (!dateKey || dateKey === "0000-00-00") return "날짜 없음";
    var parts = dateKey.split("-");
    return parts[0] + "년 " + Number(parts[1]) + "월";
  }

  function syncTimelineScrubber(gridEl) {
    var scrubber = document.getElementById("timelineScrubber");
    if (!scrubber) return;
    if (!gridEl || gridEl.id !== "mediaGrid") {
      scrubber.hidden = true;
      return;
    }
    var virtualDates = window.VP_LIBRARY_VIRTUAL && window.VP_LIBRARY_VIRTUAL.dates(gridEl);
    var headers = virtualDates || Array.prototype.slice.call(gridEl.querySelectorAll(".media-date-header[data-date-key]"));
    if (headers.length < 1) {
      scrubber.hidden = true;
      return;
    }
    scrubber.hidden = false;
    var track = scrubber.querySelector(".timeline-scrubber-track");
    var pill = scrubber.querySelector(".timeline-scrubber-pill");
    if (!track || !pill) return;
    track.textContent = "";

    var stops = headers;
    if (stops.length > 24) {
      var sampled = [];
      for (var s = 0; s < 24; s++) {
        var idx = Math.min(stops.length - 1, Math.round((s / 23) * (stops.length - 1)));
        sampled.push(stops[idx]);
      }
      stops = sampled;
    }

    stops.forEach(function (hdr, i) {
      var key = hdr.getAttribute("data-date-key") || "";
      var tick = document.createElement("button");
      tick.type = "button";
      tick.className = "timeline-scrubber-tick";
      tick.setAttribute("data-date-key", key);
      tick.setAttribute("aria-label", formatDateGroupLabel(key));
      // F101: show a short date label on the tick itself (hover pill still shows full date).
      var tickLbl = document.createElement("span");
      tickLbl.className = "timeline-scrubber-tick-label";
      tickLbl.textContent = formatDateGroupLabel(key).replace(/^[0-9]{4}년\s*/, "");
      tick.appendChild(tickLbl);
      var pct = stops.length === 1 ? 50 : (i / (stops.length - 1)) * 100;
      tick.style.top = pct.toFixed(2) + "%";
      tick.addEventListener("pointerenter", function () {
        pill.textContent = formatDateGroupLabel(key);
        pill.style.top = pct.toFixed(2) + "%";
        pill.hidden = false;
      });
      tick.addEventListener("click", function () {
        hdr.scrollIntoView({ behavior: "smooth", block: "start" });
      });
      track.appendChild(tick);
    });

    if (!scrubber._bound) {
      scrubber._bound = true;
      var dragging = false;
      function jumpAtClientY(clientY) {
        var rect = track.getBoundingClientRect();
        if (rect.height <= 0) return;
        var ratio = Math.max(0, Math.min(1, (clientY - rect.top) / rect.height));
        var library = document.getElementById("mediaGrid");
        var curHeaders = (window.VP_LIBRARY_VIRTUAL && library && window.VP_LIBRARY_VIRTUAL.dates(library)) ||
          Array.prototype.slice.call(document.querySelectorAll("#mediaGrid .media-date-header[data-date-key]"));
        if (!curHeaders.length) return;
        var idx = Math.min(curHeaders.length - 1, Math.round(ratio * (curHeaders.length - 1)));
        var target = curHeaders[idx];
        var k = target.getAttribute("data-date-key") || "";
        pill.textContent = formatDateGroupLabel(k);
        pill.style.top = (ratio * 100).toFixed(2) + "%";
        pill.hidden = false;
        target.scrollIntoView({ behavior: "auto", block: "start" });
      }
      track.addEventListener("pointerdown", function (ev) {
        dragging = true;
        try { track.setPointerCapture(ev.pointerId); } catch (_e) {}
        jumpAtClientY(ev.clientY);
      });
      track.addEventListener("pointermove", function (ev) {
        if (!dragging) return;
        jumpAtClientY(ev.clientY);
      });
      track.addEventListener("pointerup", function () {
        dragging = false;
        setTimeout(function () { if (!dragging) pill.hidden = true; }, 450);
      });
      scrubber.addEventListener("pointerleave", function () {
        if (!dragging) pill.hidden = true;
      });
    }
  }

  var gridObservers = new WeakMap();
  var GRID_INITIAL_BATCH = 60;
  var GRID_NEXT_BATCH = 60;

  // Map server UTC-day counts to local day keys. Items store their UTC day, so a
  // local day gets the UTC days of the loaded items that fall on it. Days that
  // straddle midnight are split by the loaded items' share.
  function utcDayOf(item) {
    var raw = String((item && (item.taken_at || item.ingested_at || item.created_at)) || "").trim();
    if (!raw) return "";
    if (/[zZ]$|[+-]\d{2}:?\d{2}$/.test(raw)) {
      var dt = new Date(raw);
      if (!isNaN(dt.getTime())) return dt.toISOString().slice(0, 10);
    }
    return raw.slice(0, 10);
  }

  function localDateCounts(list, utcCounts) {
    var localOfUtc = {};
    var loadedPerUtc = {};
    for (var i = 0; i < list.length; i++) {
      var u = utcDayOf(list[i]);
      var l = itemDateKey(list[i]);
      loadedPerUtc[u] = (loadedPerUtc[u] || 0) + 1;
      localOfUtc[u] = localOfUtc[u] || {};
      localOfUtc[u][l] = (localOfUtc[u][l] || 0) + 1;
    }
    var out = {};
    Object.keys(utcCounts || {}).forEach(function (u) {
      var total = Number(utcCounts[u]) || 0;
      var split = localOfUtc[u];
      if (!split) return;
      var loaded = loadedPerUtc[u] || 1;
      Object.keys(split).forEach(function (l) {
        var share = split[l] === loaded ? total : Math.round(total * split[l] / loaded);
        out[l] = (out[l] || 0) + share;
      });
    });
    return out;
  }

  function renderMediaGrid(gridEl, items, opts) {
    opts = opts || {};
    var selectedIds = opts.selectedIds || new Set();
    var isTrash = !!opts.isTrash;
    var groupByDate = opts.groupByDate !== undefined ? !!opts.groupByDate : (!isTrash && gridEl && gridEl.id === "mediaGrid");
    var prevObs = gridObservers.get(gridEl);
    if (prevObs) {
      prevObs.disconnect();
      gridObservers.delete(gridEl);
    }
    var list = Array.isArray(items) ? items : [];
    var virtual = window.VP_LIBRARY_VIRTUAL;
    var useVirtual = !!virtual && virtual.enabled(gridEl, list);
    if (virtual && virtual.has(gridEl) && !useVirtual) {
      virtual.detach(gridEl);
      if (window.VP_THUMB_MEMORY) window.VP_THUMB_MEMORY.releaseWithin(gridEl);
      opts = Object.assign({}, opts, { partial: false });
    }
    var isPartial = !!opts.partial && gridEl.querySelectorAll(".media-card").length > 0;
    if (!isPartial) {
      clearHoverPreviews();
      if (window.VP_THUMB_MEMORY) window.VP_THUMB_MEMORY.releaseWithin(gridEl);
      gridEl.textContent = "";
    }

    function buildCard(item, idx) {
      var isAudio = item.media_kind === "audio" || String(item.mime_type || "").indexOf("audio/") === 0;
      var w = isAudio ? 16 : (Number(item.width) || 16);
      var h = isAudio ? 10 : (Number(item.height) || 9);
      var ar = w / Math.max(1, h);
      var isPortrait = !isAudio && h > w && w > 0;

      var card = document.createElement("article");
      card.className = "media-card" + (isPortrait ? " portrait" : "") + (isAudio ? " is-audio" : "") + (selectedIds.has(item.id) ? " selected" : "");
      card.setAttribute("data-media-id", item.id);
      card.setAttribute("data-testid", "media-card");
      card.setAttribute("data-index", String(idx));
      var clampedAr = Math.max(0.55, Math.min(2.2, Number.isFinite(ar) && ar > 0 ? ar : (isPortrait ? 0.62 : 1.6)));
      card.setAttribute("data-ar", ar.toFixed(4));
      card.style.setProperty("--ar", clampedAr.toFixed(4));

      var wrap = document.createElement("div");
      wrap.className = "media-thumb-wrap";

      if (isAudio && !item.thumb_url) {
        var tile = document.createElement("div");
        tile.className = "audio-card-tile";
        tile.innerHTML = '<svg><use href="#i-music"/></svg>';
        var extLbl = document.createElement("span");
        extLbl.className = "audio-tile-ext";
        extLbl.textContent = (String(item.codec || "MP3").toUpperCase()).slice(0, 6);
        tile.appendChild(extLbl);
        wrap.appendChild(tile);
      } else {
        var img = document.createElement("img");
        img.className = "media-thumb-img";
        img.decoding = "async";
        if (idx < 12) {
          img.loading = "eager";
          img.setAttribute("fetchpriority", "high");
        } else {
          img.loading = "lazy";
        }
        img.alt = item.title || "";
        var thumbSrc = (item.thumb_url || "") + (item.thumb_rev ? ("?v=" + encodeURIComponent(item.thumb_rev)) : "");
        var thumbCache = window.VP_THUMB_MEMORY;
        if (!thumbCache || !thumbCache.attach(img, thumbSrc, idx < 12)) {
          img.src = thumbSrc;
        }
        if (thumbSrc) {
          var thumbRetry = 0;
          var thumbDelays = [400, 1200, 3000];
          img.addEventListener("error", function () {
            if (thumbRetry >= thumbDelays.length) return;
            var expected = img.getAttribute("src");
            var delay = thumbDelays[thumbRetry];
            thumbRetry += 1;
            setTimeout(function () {
              if (!img.isConnected || img.getAttribute("src") !== expected) return;
              img.loading = "eager";
              img.src = thumbSrc + (thumbSrc.indexOf("?") === -1 ? "?" : "&") + "retry=" + thumbRetry;
            }, delay);
          });
        }
        wrap.appendChild(img);
      }

      // Encrypted moving MP4 preview video (bounded to 1 active at a time)
      var hoverTimer = 0;
      var previewVid = null;
      if (!isTrash && item.preview_url) {
        wrap.addEventListener("pointerenter", function () {
          clearTimeout(hoverTimer);
          hoverTimers.delete(hoverTimer);
          hoverTimer = setTimeout(function () {
            hoverTimers.delete(hoverTimer);
            if (!card.isConnected) return;
            if (activePreviewVid && activePreviewVid !== previewVid) stopPreview(activePreviewVid);
            if (!previewVid) {
              previewVid = document.createElement("video");
              previewVid.className = "media-preview-vid";
              previewVid.muted = true;
              previewVid.loop = true;
              previewVid.playsInline = true;
              previewVid.preload = "none";
              wrap.insertBefore(previewVid, wrap.children[1] || null);
              previewVids.add(previewVid);
            }
            var variant = window.VP_GALLERY_ZOOM ? window.VP_GALLERY_ZOOM.previewVariant() : "sm";
            previewVid.src = item.preview_url + "?v=" + variant;
            activePreviewVid = previewVid;
            previewVid.play().then(function () {
              if (previewVid) previewVid.classList.add("playing");
            }).catch(function () {});
          }, 220);
          hoverTimers.add(hoverTimer);
        });
        wrap.addEventListener("pointerleave", function () {
          clearTimeout(hoverTimer);
          hoverTimers.delete(hoverTimer);
          stopPreview(previewVid);
        });
      }

      // Top-left selection circle (Shift+click range select!)
      // F103: trash cards are selectable too (bulk restore).
      if (!isTrash || typeof opts.onToggleSelect === "function") {
        var selBtn = document.createElement("button");
        selBtn.type = "button";
        selBtn.className = "card-select-btn";
        selBtn.setAttribute("data-testid", "card-select");
        selBtn.setAttribute("aria-label", "선택");
        selBtn.innerHTML = '<svg><use href="#i-check"/></svg>';
        selBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (ev.shiftKey) ev.preventDefault();
          var curIdx = Number(card.getAttribute("data-index"));
          if (typeof opts.onToggleSelect === "function") opts.onToggleSelect(item.id, isFinite(curIdx) ? curIdx : idx, ev.shiftKey);
        });
        wrap.appendChild(selBtn);
      }

      // Hover actions (right-edge vertical 1-col on 9:16 cards!)
      var acts = document.createElement("div");
      acts.className = "card-hover-actions";

      if (isTrash) {
        var restoreBtn = document.createElement("button");
        restoreBtn.type = "button";
        restoreBtn.className = "card-act-btn";
        restoreBtn.title = "복원";
        restoreBtn.setAttribute("data-testid", "trash-restore");
        restoreBtn.innerHTML = '<svg><use href="#i-restore"/></svg>';
        restoreBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onRestore === "function") opts.onRestore(item);
        });
        acts.appendChild(restoreBtn);

        var permBtn = document.createElement("button");
        permBtn.type = "button";
        permBtn.className = "card-act-btn";
        permBtn.title = "영구 삭제";
        permBtn.setAttribute("data-testid", "trash-permanent-delete");
        permBtn.innerHTML = '<svg><use href="#i-x"/></svg>';
        permBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onPermanentDelete === "function") opts.onPermanentDelete(item);
        });
        acts.appendChild(permBtn);
      } else {
        var favBtn = document.createElement("button");
        favBtn.type = "button";
        favBtn.className = "card-act-btn" + (item.favorite ? " fav-on" : "");
        favBtn.title = item.favorite ? "즐겨찾기 해제" : "즐겨찾기";
        favBtn.innerHTML = '<svg><use href="#i-heart"/></svg>';
        favBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onToggleFavorite === "function") opts.onToggleFavorite(item);
        });
        acts.appendChild(favBtn);

        var studioBtn = document.createElement("button");
        studioBtn.type = "button";
        studioBtn.className = "card-act-btn";
        studioBtn.title = "편집실로 보내기 (새 프로젝트)";
        studioBtn.setAttribute("aria-label", "편집실로 보내기");
        studioBtn.innerHTML = '<svg><use href="#i-studio"/></svg>';
        studioBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onAddToStudio === "function") opts.onAddToStudio(item);
        });
        acts.appendChild(studioBtn);

        var studioMoreBtn = document.createElement("button");
        studioMoreBtn.type = "button";
        studioMoreBtn.className = "card-act-btn card-studio-more-btn";
        studioMoreBtn.title = "기존 프로젝트에 추가";
        studioMoreBtn.setAttribute("aria-label", "기존 프로젝트에 추가");
        studioMoreBtn.textContent = "▾";
        studioMoreBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onAddToStudioExisting === "function") opts.onAddToStudioExisting(item, studioMoreBtn);
        });
        acts.appendChild(studioMoreBtn);

        if (!isAudio) {
        var editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "card-act-btn";
        editBtn.title = "편집";
        editBtn.innerHTML = '<svg><use href="#i-edited"/></svg>';
        editBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onOpenEdit === "function") opts.onOpenEdit(item);
        });
        acts.appendChild(editBtn);
        }

        var dlLink = document.createElement("a");
        dlLink.className = "card-act-btn";
        dlLink.title = "다운로드";
        dlLink.href = item.download_url || ("/api/media/" + encodeURIComponent(item.id) + "/download");
        dlLink.setAttribute("download", "");
        dlLink.innerHTML = '<svg><use href="#i-download"/></svg>';
        dlLink.addEventListener("click", function (ev) { ev.stopPropagation(); });
        acts.appendChild(dlLink);

        // "더보기": same item menu in Library and inside a Collection.
        if (typeof opts.onCardMenu === "function") {
          var moreBtn = document.createElement("button");
          moreBtn.type = "button";
          moreBtn.className = "card-act-btn card-more-btn";
          moreBtn.title = "더보기";
          moreBtn.setAttribute("aria-label", "더보기");
          moreBtn.setAttribute("aria-haspopup", "menu");
          moreBtn.innerHTML = '<svg><use href="#i-more"/></svg>';
          moreBtn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            var rect = moreBtn.getBoundingClientRect();
            opts.onCardMenu(item, rect.left, rect.bottom + 4);
          });
          acts.appendChild(moreBtn);
        }
      }
      wrap.appendChild(acts);

      // F108: trash cards get a context menu too when the view provides one.
      if (typeof opts.onCardMenu === "function") {
        wrap.addEventListener("contextmenu", function (ev) {
          ev.preventDefault();
          opts.onCardMenu(item, ev.clientX, ev.clientY);
        });
      }

      // Fixed 20px single-line bottom badges
      var badges = document.createElement("div");
      badges.className = "card-badges";
      if (item.is_edited) {
        var edPill = document.createElement("span");
        edPill.className = "card-badge edited-pill";
        edPill.textContent = "편집";
        badges.appendChild(edPill);
      }
      if (item.has_proxy) {
        var qPill = document.createElement("span");
        qPill.className = "card-badge proxy-pill";
        // F084: this marks that a lighter proxy exists; "720p" read as the video's resolution.
        qPill.textContent = "프록시";
        qPill.title = "가벼운 재생용 사본(프록시)이 있습니다";
        badges.appendChild(qPill);
      }
      var isPhoto = item.media_kind === "photo" || String(item.mime_type || "").indexOf("image/") === 0;
      if (isAudio) {
        var audPill = document.createElement("span");
        audPill.className = "card-badge audio-pill";
        audPill.textContent = String(item.codec || "MP3").toUpperCase();
        badges.appendChild(audPill);
      }
      var durPill = document.createElement("span");
      durPill.className = "card-badge" + (isPhoto ? " photo-pill" : "");
      durPill.textContent = isPhoto ? "사진" : fmtDur(item.duration_sec);
      badges.appendChild(durPill);
      wrap.appendChild(badges);

      // v1.4.0: first-sight highlight for a clip just saved from Quick Edit or Studio.
      if (!isTrash && window.VP_FRESH_SAVED && window.VP_FRESH_SAVED.has(item.id)) {
        card.classList.add("is-fresh-saved");
        var freshPill = document.createElement("span");
        freshPill.className = "card-fresh-saved-pill";
        freshPill.textContent = "방금 저장됨";
        wrap.appendChild(freshPill);
      }

      wrap.addEventListener("click", function (ev) {
        var curIdx = Number(card.getAttribute("data-index"));
        var safeIdx = isFinite(curIdx) ? curIdx : idx;
        var canSelect = !isTrash || typeof opts.onToggleSelect === "function";
        if (canSelect && (ev.shiftKey || selectedIds.size > 0)) {
          if (ev.shiftKey) ev.preventDefault();
          if (typeof opts.onToggleSelect === "function") opts.onToggleSelect(item.id, safeIdx, ev.shiftKey);
          return;
        }
        if (!isTrash && typeof opts.onAnchorSelect === "function") opts.onAnchorSelect(safeIdx);
        // F104: trash items open a read-only preview when the view provides onOpenMedia.
        if ((!isTrash || typeof opts.onOpenMedia === "function") && typeof opts.onOpenMedia === "function") opts.onOpenMedia(item);
      });

      card.appendChild(wrap);

      // Always-visible 1-line title
      var titleEl = document.createElement("p");
      titleEl.className = "card-title";
      titleEl.textContent = item.title || "";
      titleEl.title = item.title || "";
      titleEl.addEventListener("click", function (ev) {
        var curIdx = Number(card.getAttribute("data-index"));
        var safeIdx = isFinite(curIdx) ? curIdx : idx;
        if (!isTrash && (ev.shiftKey || selectedIds.size > 0)) {
          if (ev.shiftKey) ev.preventDefault();
          if (typeof opts.onToggleSelect === "function") opts.onToggleSelect(item.id, safeIdx, ev.shiftKey);
          return;
        }
        if (!isTrash && typeof opts.onAnchorSelect === "function") opts.onAnchorSelect(safeIdx);
        if (!isTrash && typeof opts.onOpenMedia === "function") opts.onOpenMedia(item);
      });
      card.appendChild(titleEl);

      return card;
    }

    var dateCounts = {};
    if (groupByDate) {
      // v1.7.2: with paged loading the server sends counts for every matching
      // item per UTC day; regroup them into the local day keys used here.
      var serverCounts = opts.dateCounts || null;
      if (serverCounts) {
        dateCounts = serverCounts;
      } else {
        for (var dc = 0; dc < list.length; dc++) {
          var dk = itemDateKey(list[dc]);
          dateCounts[dk] = (dateCounts[dk] || 0) + 1;
        }
      }
    }
    var lastDateKey = "";
    function buildDateSpacer() {
      var sp = document.createElement("div");
      sp.className = "media-date-spacer";
      sp.setAttribute("aria-hidden", "true");
      return sp;
    }
    function buildDateHeader(dk) {
      var h = document.createElement("div");
      h.className = "media-date-header";
      h.setAttribute("data-date-key", dk);
      var lbl = document.createElement("span");
      lbl.className = "media-date-label";
      lbl.textContent = formatDateGroupLabel(dk);
      var cnt = document.createElement("span");
      cnt.className = "media-date-count";
      cnt.textContent = (dateCounts[dk] || 0) + "개";
      h.appendChild(lbl);
      h.appendChild(cnt);
      return h;
    }

    var rendered = 0;
    var sentinel = null;
    var remoteRequested = false;

    if (useVirtual) {
      virtual.render(gridEl, list, {
        opts: opts,
        partial: isPartial,
        grouped: groupByDate,
        selected: selectedIds,
        card: buildCard,
        header: buildDateHeader,
        dateKey: itemDateKey,
        dateSpacer: buildDateSpacer,
        release: stopCardPreviews,
        sync: function () { syncTimelineScrubber(groupByDate ? gridEl : null); },
      });
      return;
    }

    if (isPartial) {
      var savedScrollY = window.scrollY;
      var existingMap = new Map();
      gridEl.querySelectorAll(".media-card[data-media-id]").forEach(function (node) {
        existingMap.set(node.getAttribute("data-media-id"), node);
      });
      var wantIds = new Set();
      var renderCount = Math.min(list.length, Math.max(GRID_INITIAL_BATCH, existingMap.size));
      for (var p = 0; p < renderCount; p++) wantIds.add(list[p].id);
      existingMap.forEach(function (node, id) {
        if (!wantIds.has(id) && node.parentNode === gridEl) gridEl.removeChild(node);
      });
      var oldSent = gridEl.querySelector(".media-grid-sentinel");
      if (oldSent && oldSent.parentNode === gridEl) gridEl.removeChild(oldSent);
      gridEl.querySelectorAll(".media-date-header, .media-date-spacer").forEach(function (h) { if (h.parentNode === gridEl) gridEl.removeChild(h); });

      // Keep any live uploading placeholder cards pinned at the very top of the grid.
      var cursor = gridEl.firstChild;
      while (cursor && cursor.classList && cursor.classList.contains("kp-uploading-card")) {
        cursor = cursor.nextSibling;
      }
      var partialLastDk = "";
      for (var q = 0; q < renderCount; q++) {
        var it = list[q];
        if (groupByDate) {
          var pdk = itemDateKey(it);
          if (pdk !== partialLastDk) {
            if (partialLastDk) gridEl.insertBefore(buildDateSpacer(), cursor || null);
            partialLastDk = pdk;
            gridEl.insertBefore(buildDateHeader(pdk), cursor || null);
          }
        }
        var cardNode = existingMap.get(it.id);
        if (cardNode && opts.changedIds && opts.changedIds.map(String).indexOf(String(it.id)) !== -1) {
          var replacement = buildCard(it, q);
          cardNode.parentNode.replaceChild(replacement, cardNode);
          if (cursor === cardNode) cursor = replacement;
          cardNode = replacement;
        }
        if (cardNode) {
          cardNode.setAttribute("data-index", String(q));
          cardNode.classList.toggle("selected", selectedIds.has(it.id));
        } else {
          cardNode = buildCard(it, q);
        }
        if (cardNode !== cursor) {
          gridEl.insertBefore(cardNode, cursor || null);
        } else {
          cursor = cursor.nextSibling;
        }
      }
      lastDateKey = partialLastDk;
      if (groupByDate) syncTimelineScrubber(gridEl);
      if (window.VP_GALLERY_ZOOM) window.VP_GALLERY_ZOOM.layoutGrid(gridEl);
      if (Math.abs(window.scrollY - savedScrollY) > 1) window.scrollTo(window.scrollX, savedScrollY);
      // Continue infinite scroll from the partial batch instead of stopping here.
      rendered = renderCount;
      if (rendered < list.length) attachSentinel();
      return;
    }

    function appendBatch(count) {
      var end = Math.min(list.length, rendered + count);
      if (end <= rendered) return;
      var frag = document.createDocumentFragment();
      for (var i = rendered; i < end; i++) {
        if (groupByDate) {
          var dk = itemDateKey(list[i]);
          if (dk !== lastDateKey) {
            if (lastDateKey) frag.appendChild(buildDateSpacer());
            lastDateKey = dk;
            frag.appendChild(buildDateHeader(dk));
          }
        }
        frag.appendChild(buildCard(list[i], i));
      }
      rendered = end;
      if (sentinel && sentinel.parentNode === gridEl) {
        gridEl.insertBefore(frag, sentinel);
      } else {
        gridEl.appendChild(frag);
      }
      if (rendered >= list.length) {
        if (typeof opts.onNeedMore === "function" && opts.hasMoreRemote && !remoteRequested) {
          remoteRequested = true;
          opts.onNeedMore();
          return;
        }
        if (opts.hasMoreRemote) return;
        if (sentinel && sentinel.parentNode) sentinel.parentNode.removeChild(sentinel);
        sentinel = null;
        var ob = gridObservers.get(gridEl);
        if (ob) { ob.disconnect(); gridObservers.delete(gridEl); }
      }
      // IntersectionObserver only fires on intersection CHANGES; if the sentinel
      // stays inside the root margin after a batch, keep loading while it is near.
      if (sentinel && rendered < list.length) {
        requestAnimationFrame(fillWhileSentinelNear);
      }
      if (groupByDate) syncTimelineScrubber(gridEl);
      else if (gridEl && gridEl.id === "mediaGrid") syncTimelineScrubber(null);
      if (window.VP_GALLERY_ZOOM) {
        requestAnimationFrame(function () { window.VP_GALLERY_ZOOM.layoutGrid(gridEl); });
      }
    }

    appendBatch(GRID_INITIAL_BATCH);

    if (rendered < list.length) attachSentinel();

    function fillWhileSentinelNear() {
      if (!sentinel || rendered >= list.length) return;
      var rect = sentinel.getBoundingClientRect();
      var vh = window.innerHeight || document.documentElement.clientHeight || 0;
      if (rect.top <= vh + 900 && rect.bottom >= -900) {
        var before = rendered;
        appendBatch(GRID_NEXT_BATCH);
        if (rendered === before) return;
      }
    }

    function attachSentinel() {
      sentinel = document.createElement("div");
      sentinel.className = "media-grid-sentinel";
      sentinel.setAttribute("aria-hidden", "true");
      sentinel.style.cssText = "grid-column: 1 / -1; height: 1px; width: 100%; pointer-events: none;";
      gridEl.appendChild(sentinel);
      if (typeof IntersectionObserver === "function") {
        var obs = new IntersectionObserver(function (entries) {
          for (var k = 0; k < entries.length; k++) {
            if (entries[k].isIntersecting) {
              appendBatch(GRID_NEXT_BATCH);
              break;
            }
          }
        }, { rootMargin: "900px 0px" });
        obs.observe(sentinel);
        gridObservers.set(gridEl, obs);
      } else {
        appendBatch(list.length - rendered);
      }
    }
  }

  function buildCoverMosaic(urls, fallbackIconId) {
    var cover = document.createElement("div");
    var list = (urls || []).filter(Boolean).slice(0, 4);
    var n = list.length;
    cover.className = "col-cover mosaic-" + n;
    if (n === 0) {
      var ph = document.createElement("div");
      ph.className = "col-cover-empty";
      ph.innerHTML = '<svg><use href="#' + (fallbackIconId || "i-collections") + '"/></svg>';
      cover.appendChild(ph);
      return cover;
    }
    list.forEach(function (u) {
      var cell = document.createElement("div");
      cell.className = "col-cover-cell";
      var img = document.createElement("img");
      img.loading = "lazy";
      img.decoding = "async";
      img.alt = "";
      img.src = u;
      cell.appendChild(img);
      cover.appendChild(cell);
    });
    return cover;
  }

  function renderCollectionsGrid(gridEl, collections, framesOrCount, hooks) {
    gridEl.textContent = "";
    var frameItems = Array.isArray(framesOrCount) ? framesOrCount : [];
    var framesCount = Array.isArray(framesOrCount) ? framesOrCount.length : (Number(framesOrCount) || 0);
    var frameCoverUrls = frameItems.slice(0, 4).map(function (f) { return f.url || f.image_url; });

    // Built-in Extracted Frames album card
    var framesCard = document.createElement("article");
    framesCard.className = "col-card visual";
    framesCard.setAttribute("data-collection-id", "__frames__");

    var framesCover = buildCoverMosaic(frameCoverUrls, "i-frame");
    var framesPill = document.createElement("span");
    framesPill.className = "col-count-pill";
    framesPill.textContent = framesCount + "장";
    framesCover.appendChild(framesPill);
    framesCard.appendChild(framesCover);

    var framesBody = document.createElement("div");
    framesBody.className = "col-card-body";
    var framesHead = document.createElement("div");
    framesHead.className = "col-card-head";
    framesHead.innerHTML = '<span class="col-card-name">추출한 프레임</span>';
    framesBody.appendChild(framesHead);
    var framesMeta = document.createElement("div");
    framesMeta.className = "col-card-meta";
    framesMeta.textContent = "캡처된 스틸 이미지";
    framesBody.appendChild(framesMeta);
    framesCard.appendChild(framesBody);

    framesCard.addEventListener("click", function () {
      if (typeof hooks.onOpenFramesCollection === "function") hooks.onOpenFramesCollection();
    });
    gridEl.appendChild(framesCard);

    collections.forEach(function (col) {
      var card = document.createElement("article");
      card.className = "col-card visual";
      card.setAttribute("data-collection-id", col.id);

      var coverUrls = Array.isArray(col.cover_thumb_urls) && col.cover_thumb_urls.length
        ? col.cover_thumb_urls
        : (col.cover_thumb_url ? [col.cover_thumb_url] : []);
      var cover = buildCoverMosaic(coverUrls, "i-collections");

      var countPill = document.createElement("span");
      countPill.className = "col-count-pill";
      countPill.textContent = (col.item_count || 0) + "개";
      cover.appendChild(countPill);

      var delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "col-del-btn";
      delBtn.title = "컬렉션 삭제";
      delBtn.setAttribute("aria-label", "컬렉션 삭제");
      delBtn.innerHTML = '<svg><use href="#i-trash"/></svg>';
      delBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (typeof hooks.onDeleteCollection === "function") hooks.onDeleteCollection(col);
      });
      cover.appendChild(delBtn);
      card.appendChild(cover);

      var body = document.createElement("div");
      body.className = "col-card-body";
      var head = document.createElement("div");
      head.className = "col-card-head";
      var name = document.createElement("span");
      name.className = "col-card-name";
      name.textContent = col.name;
      name.title = col.name;
      head.appendChild(name);
      body.appendChild(head);

      var meta = document.createElement("div");
      meta.className = "col-card-meta";
      var durText = col.total_duration_sec > 0 ? (" · " + fmtDur(col.total_duration_sec)) : "";
      meta.textContent = (col.item_count || 0) + "개 항목" + durText;
      body.appendChild(meta);
      card.appendChild(body);

      card.addEventListener("click", function () {
        if (typeof hooks.onOpenCollection === "function") hooks.onOpenCollection(col);
      });
      // F117: the second click of a double-click must not fall through to a photo
      // that the opened collection renders under the pointer.
      card.addEventListener("dblclick", function (ev) {
        ev.preventDefault();
        ev.stopPropagation();
      });
      // F108: collection cards support the same right-click menu as the sidebar.
      card.addEventListener("contextmenu", function (ev) {
        ev.preventDefault();
        if (typeof hooks.onCollectionMenu === "function") hooks.onCollectionMenu(col, ev.clientX, ev.clientY, name);
      });
      gridEl.appendChild(card);
    });
  }

  function renderFramesGallery(gridEl, frames, hooks) {
    gridEl.textContent = "";
    frames.forEach(function (fr, idx) {
      var tile = document.createElement("div");
      tile.className = "frame-tile";
      var img = document.createElement("img");
      img.loading = "lazy";
      img.decoding = "async";
      img.src = fr.url || fr.image_url;
      img.alt = fr.media_title || "";
      tile.appendChild(img);

      var meta = document.createElement("div");
      meta.className = "frame-tile-meta";
      var b1 = document.createElement("span");
      b1.className = "card-badge";
      b1.textContent = fmtDur(fr.at_sec || 0);
      meta.appendChild(b1);
      tile.appendChild(meta);

      tile.addEventListener("click", function () {
        if (typeof hooks.onOpenFrame === "function") hooks.onOpenFrame(frames, idx);
      });
      gridEl.appendChild(tile);
    });
  }

  // ===== v1.3.0 SURGICAL DOM HELPERS (zero full-grid rebuilds on common actions) =====
  var uploadingBlobUrls = new Map();

  function patchCardFavorite(gridEl, mediaId, isFav) {
    if (!gridEl || !mediaId) return false;
    if (window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.patch(gridEl, mediaId, "favorite", isFav);
    var card = gridEl.querySelector('.media-card[data-media-id="' + CSS.escape(String(mediaId)) + '"]');
    if (!card) return false;
    var btn = card.querySelector('.card-act-btn[title*="즐겨찾기"]');
    if (!btn) return false;
    btn.classList.toggle("fav-on", !!isFav);
    btn.title = isFav ? "즐겨찾기 해제" : "즐겨찾기";
    return true;
  }

  function patchCardTitle(gridEl, mediaId, title) {
    if (!gridEl || !mediaId) return false;
    if (window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.patch(gridEl, mediaId, "title", title);
    var card = gridEl.querySelector('.media-card[data-media-id="' + CSS.escape(String(mediaId)) + '"]');
    if (!card) return false;
    var el = card.querySelector(".card-title");
    if (!el) return false;
    el.textContent = title || "";
    el.title = title || "";
    return true;
  }

  function removeCardsFromGrid(gridEl, mediaIds) {
    if (!gridEl || !mediaIds || !mediaIds.length) return 0;
    if (window.VP_LIBRARY_VIRTUAL && window.VP_LIBRARY_VIRTUAL.has(gridEl)) {
      return window.VP_LIBRARY_VIRTUAL.remove(gridEl, mediaIds);
    }
    var idSet = new Set(mediaIds.map(String));
    var removed = 0;
    gridEl.querySelectorAll(".media-card[data-media-id]").forEach(function (card) {
      if (idSet.has(card.getAttribute("data-media-id"))) {
        if (card.parentNode === gridEl) gridEl.removeChild(card);
        removed++;
      }
    });
    if (removed > 0) {
      var idx = 0;
      gridEl.querySelectorAll(".media-card[data-media-id]").forEach(function (card) {
        card.setAttribute("data-index", String(idx++));
      });
      if (window.VP_GALLERY_ZOOM) window.VP_GALLERY_ZOOM.layoutGrid(gridEl);
    }
    return removed;
  }

  function insertUploadingCard(gridEl, uploadId, file) {
    if (!gridEl || !uploadId || !file) return null;
    if (gridEl.querySelector('.kp-uploading-card[data-upload-id="' + CSS.escape(String(uploadId)) + '"]')) return null;
    var card = document.createElement("article");
    card.className = "kp-uploading-card";
    card.setAttribute("data-upload-id", String(uploadId));
    var wrap = document.createElement("div");
    wrap.className = "card-thumb";
    wrap.style.aspectRatio = "4 / 3";
    var isImg = String(file.type || "").indexOf("image/") === 0;
    if (isImg && typeof URL !== "undefined" && typeof URL.createObjectURL === "function") {
      try {
        var blobUrl = URL.createObjectURL(file);
        uploadingBlobUrls.set(String(uploadId), blobUrl);
        var img = document.createElement("img");
        img.className = "card-img";
        img.alt = "";
        img.src = blobUrl;
        wrap.appendChild(img);
      } catch (_e) {}
    } else {
      var ph = document.createElement("div");
      ph.className = "kp-uploading-placeholder";
      ph.innerHTML = '<svg><use href="#i-upload"/></svg>';
      wrap.appendChild(ph);
    }
    var overlay = document.createElement("div");
    overlay.className = "kp-uploading-overlay";
    overlay.innerHTML = '<span class="kp-uploading-badge">업로드 중</span><div class="kp-uploading-bar"><div class="kp-uploading-fill" style="width:6%"></div></div>';
    wrap.appendChild(overlay);
    card.appendChild(wrap);
    var titleEl = document.createElement("p");
    titleEl.className = "card-title";
    titleEl.textContent = String(file.name || "업로드 중").replace(/\.[^.]+$/, "");
    card.appendChild(titleEl);
    gridEl.insertBefore(card, gridEl.firstChild);
    if (window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.refresh(gridEl);
    if (window.VP_GALLERY_ZOOM) window.VP_GALLERY_ZOOM.layoutGrid(gridEl);
    return card;
  }

  function updateUploadingCardProgress(gridEl, uploadId, pct) {
    if (!gridEl || !uploadId) return;
    var card = gridEl.querySelector('.kp-uploading-card[data-upload-id="' + CSS.escape(String(uploadId)) + '"]');
    if (!card) return;
    var fill = card.querySelector(".kp-uploading-fill");
    if (fill) fill.style.width = Math.max(6, Math.min(100, Math.round(pct || 0))) + "%";
    var badge = card.querySelector(".kp-uploading-badge");
    if (badge) badge.textContent = pct >= 99 ? "암호화 중" : (Math.round(pct || 0) + "%");
  }

  function removeUploadingCard(gridEl, uploadId) {
    var key = String(uploadId || "");
    var blob = uploadingBlobUrls.get(key);
    if (blob) {
      try { URL.revokeObjectURL(blob); } catch (_e) {}
      uploadingBlobUrls.delete(key);
    }
    if (!gridEl || !key) return;
    var card = gridEl.querySelector('.kp-uploading-card[data-upload-id="' + CSS.escape(key) + '"]');
    if (card && card.parentNode === gridEl) gridEl.removeChild(card);
    if (window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.refresh(gridEl);
  }

  function clearUploadingCards(gridEl) {
    uploadingBlobUrls.forEach(function (blob) {
      try { URL.revokeObjectURL(blob); } catch (_e) {}
    });
    uploadingBlobUrls.clear();
    if (!gridEl) return;
    gridEl.querySelectorAll(".kp-uploading-card").forEach(function (c) {
      if (c.parentNode === gridEl) gridEl.removeChild(c);
    });
  }

  window.VP_VIEWS = {
    renderMediaGrid: renderMediaGrid,
    clearHoverPreviews: clearHoverPreviews,
    renderCollectionsGrid: renderCollectionsGrid,
    renderFramesGallery: renderFramesGallery,
    patchCardFavorite: patchCardFavorite,
    patchCardTitle: patchCardTitle,
    removeCardsFromGrid: removeCardsFromGrid,
    insertUploadingCard: insertUploadingCard,
    updateUploadingCardProgress: updateUploadingCardProgress,
    removeUploadingCard: removeUploadingCard,
    clearUploadingCards: clearUploadingCards,
  };
})();