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

  function fmtDur(sec) {
    var s = Math.max(0, Math.floor(Number(sec) || 0));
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

  function renderMediaGrid(gridEl, items, opts) {
    opts = opts || {};
    var selectedIds = opts.selectedIds || new Set();
    var isTrash = !!opts.isTrash;
    clearHoverPreviews();
    gridEl.textContent = "";

    items.forEach(function (item, idx) {
      var w = Number(item.width) || 16;
      var h = Number(item.height) || 9;
      var ar = w / Math.max(1, h);
      var isPortrait = h > w && w > 0;

      var card = document.createElement("article");
      card.className = "media-card" + (isPortrait ? " portrait" : "") + (selectedIds.has(item.id) ? " selected" : "");
      card.setAttribute("data-media-id", item.id);
      card.setAttribute("data-index", String(idx));
      card.setAttribute("data-ar", ar.toFixed(4));

      var wrap = document.createElement("div");
      wrap.className = "media-thumb-wrap";

      var img = document.createElement("img");
      img.className = "media-thumb-img";
      img.loading = "lazy";
      img.decoding = "async";
      img.alt = item.title || "";
      img.src = item.thumb_url + (item.thumb_rev ? ("?r=" + encodeURIComponent(item.thumb_rev)) : "");
      wrap.appendChild(img);

      // Encrypted moving MP4 preview video (bounded to 1 active at a time)
      var hoverTimer = 0;
      var previewVid = null;
      if (!isTrash && item.preview_url) {
        wrap.addEventListener("pointerenter", function () {
          clearTimeout(hoverTimer);
          hoverTimers.delete(hoverTimer);
          hoverTimer = setTimeout(function () {
            hoverTimers.delete(hoverTimer);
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
      if (!isTrash) {
        var selBtn = document.createElement("button");
        selBtn.type = "button";
        selBtn.className = "card-select-btn";
        selBtn.setAttribute("aria-label", "선택");
        selBtn.innerHTML = '<svg><use href="#i-check"/></svg>';
        selBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          if (typeof opts.onToggleSelect === "function") opts.onToggleSelect(item.id, idx, ev.shiftKey);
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

        var dlLink = document.createElement("a");
        dlLink.className = "card-act-btn";
        dlLink.title = "다운로드";
        dlLink.href = item.download_url || ("/api/media/" + encodeURIComponent(item.id) + "/download");
        dlLink.setAttribute("download", "");
        dlLink.innerHTML = '<svg><use href="#i-download"/></svg>';
        dlLink.addEventListener("click", function (ev) { ev.stopPropagation(); });
        acts.appendChild(dlLink);
      }
      wrap.appendChild(acts);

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
        qPill.className = "card-badge";
        qPill.textContent = "720p";
        badges.appendChild(qPill);
      }
      var durPill = document.createElement("span");
      durPill.className = "card-badge";
      durPill.textContent = fmtDur(item.duration_sec);
      badges.appendChild(durPill);
      wrap.appendChild(badges);

      wrap.addEventListener("click", function (ev) {
        if (!isTrash && (ev.shiftKey || selectedIds.size > 0)) {
          if (typeof opts.onToggleSelect === "function") opts.onToggleSelect(item.id, idx, ev.shiftKey);
          return;
        }
        if (!isTrash && typeof opts.onOpenMedia === "function") opts.onOpenMedia(item);
      });

      card.appendChild(wrap);

      // Always-visible 1-line title
      var titleEl = document.createElement("p");
      titleEl.className = "card-title";
      titleEl.textContent = item.title || "";
      titleEl.title = item.title || "";
      titleEl.addEventListener("click", function () {
        if (!isTrash && typeof opts.onOpenMedia === "function") opts.onOpenMedia(item);
      });
      card.appendChild(titleEl);

      gridEl.appendChild(card);
    });

    if (window.VP_GALLERY_ZOOM) {
      requestAnimationFrame(function () { window.VP_GALLERY_ZOOM.layoutGrid(gridEl); });
    }
  }

  function renderCollectionsGrid(gridEl, collections, framesCount, hooks) {
    gridEl.textContent = "";

    // Built-in Extracted Frames collection
    var framesCard = document.createElement("div");
    framesCard.className = "col-card";
    framesCard.setAttribute("data-collection-id", "__frames__");
    framesCard.innerHTML =
      '<div class="col-card-head"><span class="col-card-name">추출한 프레임</span><svg><use href="#i-frame"/></svg></div>' +
      '<div class="col-card-meta">' + framesCount + "장</div>";
    framesCard.addEventListener("click", function () {
      if (typeof hooks.onOpenFramesCollection === "function") hooks.onOpenFramesCollection();
    });
    gridEl.appendChild(framesCard);

    collections.forEach(function (col) {
      var card = document.createElement("div");
      card.className = "col-card";
      card.setAttribute("data-collection-id", col.id);

      var head = document.createElement("div");
      head.className = "col-card-head";
      var name = document.createElement("span");
      name.className = "col-card-name";
      name.textContent = col.name;
      head.appendChild(name);

      var delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn tiny";
      delBtn.title = "컬렉션 삭제";
      delBtn.innerHTML = '<svg><use href="#i-trash"/></svg>';
      delBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (typeof hooks.onDeleteCollection === "function") hooks.onDeleteCollection(col);
      });
      head.appendChild(delBtn);
      card.appendChild(head);

      var meta = document.createElement("div");
      meta.className = "col-card-meta";
      meta.textContent = (col.item_count || 0) + "개 항목";
      card.appendChild(meta);

      card.addEventListener("click", function () {
        if (typeof hooks.onOpenCollection === "function") hooks.onOpenCollection(col);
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

  window.VP_VIEWS = {
    renderMediaGrid: renderMediaGrid,
    clearHoverPreviews: clearHoverPreviews,
    renderCollectionsGrid: renderCollectionsGrid,
    renderFramesGallery: renderFramesGallery,
  };
})();
