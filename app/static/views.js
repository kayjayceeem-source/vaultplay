/* VaultPlay safe DOM view renderers (no innerHTML with untrusted data). */
(function () {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";

  function svgIcon(paths) {
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    paths.forEach(function (d) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    });
    return svg;
  }

  function formatDuration(sec) {
    return window.VP_PLAYER.formatTime(sec);
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + " MB";
    return (n / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  }

  function aspectLabel(w, h) {
    if (!w || !h) return "";
    const r = w / h;
    if (Math.abs(r - 1) < 0.05) return "1:1";
    if (Math.abs(r - 16 / 9) < 0.08) return "16:9";
    if (Math.abs(r - 9 / 16) < 0.05) return "9:16";
    if (Math.abs(r - 4 / 3) < 0.06) return "4:3";
    return w + "×" + h;
  }

  // Versioned thumbnail URL: the server marks ?v=<thumb asset id> immutable, so
  // the browser reuses cached posters and a replaced poster busts immediately.
  function thumbSrc(item) {
    const rev = item._thumbBust || item.thumb_rev || item.id;
    return item.thumb_url + "?v=" + encodeURIComponent(rev);
  }

  function prepareThumbImg(img) {
    img.loading = "lazy";
    img.decoding = "async";
    img.classList.add("thumb-img");
    const done = function () {
      img.classList.add("loaded");
    };
    img.addEventListener("load", done);
    img.addEventListener("error", done);
    if (img.complete && img.naturalWidth > 0) done();
  }

  // Single-video download of the ORIGINAL file (server sets attachment name).
  function downloadMedia(item) {
    const a = document.createElement("a");
    a.href = "/api/media/" + encodeURIComponent(item.id) + "/download";
    a.download = "";
    a.rel = "noopener";
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  // Lightweight metadata/comments prefetch (deduplicated, fire-and-forget).
  const prefetchedMeta = new Set();
  function prefetchMediaMeta(mediaId) {
    if (!mediaId || prefetchedMeta.has(mediaId)) return;
    prefetchedMeta.add(mediaId);
    const opts = { credentials: "same-origin", priority: "low" };
    fetch("/api/media/" + encodeURIComponent(mediaId), opts).catch(function () {});
    fetch("/api/videos/" + encodeURIComponent(mediaId) + "/comments", opts).catch(function () {});
  }

  // Hover previews currently holding a network stream; cleared on leave/open.
  const livePreviewVideos = new Set();
  function releasePreviewVideo(video) {
    if (!video) return;
    video.pause();
    video.removeAttribute("src");
    video.load();
    video.remove();
    livePreviewVideos.delete(video);
  }
  function stopAllHoverPreviews() {
    Array.from(livePreviewVideos).forEach(releasePreviewVideo);
    document.querySelectorAll(".poster.previewing").forEach(function (p) {
      p.classList.remove("previewing");
    });
  }

  const GRID_BATCH = 48;

  // Google Photos-style justified rows: each tile keeps the video's real
  // orientation (9:16 portrait stays portrait). Clamped to avoid extreme slivers.
  function cardAspectRatio(item) {
    const w = Number(item.width || 0);
    const h = Number(item.height || 0);
    let ar = w > 0 && h > 0 ? w / h : 16 / 9;
    ar = Math.max(0.52, Math.min(2.2, ar));
    return Math.round(ar * 10000) / 10000;
  }

  function applyCardAspect(card, item) {
    card.style.setProperty("--card-ar", String(cardAspectRatio(item)));
  }

  function renderFilters(container, state, handlers) {
    container.textContent = "";
    const chips = [
      { type: "all", label: "전체", active: !state.favoriteOnly && !state.channel && !state.tag },
      { type: "favorite", label: "즐겨찾기", active: state.favoriteOnly },
    ];
    state.channels.forEach(function (ch) {
      chips.push({
        type: "channel",
        value: ch.name,
        label: ch.name + " (" + ch.count + ")",
        active: state.channel === ch.name,
      });
    });
    state.tags.forEach(function (tg) {
      chips.push({
        type: "tag",
        value: tg.name,
        label: "#" + tg.name,
        active: state.tag === tg.name,
      });
    });

    chips.forEach(function (c) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip";
      btn.setAttribute("aria-pressed", c.active ? "true" : "false");
      btn.textContent = c.label;
      btn.addEventListener("click", function () {
        handlers.onSelectFilter(c);
      });
      container.appendChild(btn);
    });
  }

  function gridSignature(items, handlers) {
    return items.map(function (it) { return it.id; }).join(",")
      + "|" + (handlers.selectMode ? "s" : "") + "|" + (handlers.showEditedMeta ? "e" : "");
  }

  function syncCardInPlace(card, item, handlers) {
    const fav = card.querySelector('.poster-actions .icon-btn[aria-label="즐겨찾기"]');
    if (fav) fav.setAttribute("aria-pressed", item.favorite ? "true" : "false");
    const selectedIds = handlers.selectedIds || new Set();
    const isSelected = selectedIds.has(item.id);
    card.classList.toggle("selected", isSelected);
    const chk = card.querySelector(".select-check");
    if (chk) {
      chk.classList.toggle("visible", Boolean(handlers.selectMode) || isSelected);
      chk.setAttribute("aria-pressed", isSelected ? "true" : "false");
      chk.textContent = isSelected ? "✓" : "";
    }
    const img = card.querySelector(".poster > img");
    const want = thumbSrc(item);
    if (img && img.getAttribute("src") !== want) {
      img.classList.remove("loaded");
      img.src = want;
    }
    const poster = card.querySelector(".poster");
    let prog = poster.querySelector(".poster-progress");
    if (item.position_sec > 0 && item.duration_sec > 0) {
      const pct = Math.min(100, Math.round((item.position_sec / item.duration_sec) * 100));
      if (!prog) {
        prog = document.createElement("div");
        prog.className = "poster-progress";
        prog.appendChild(document.createElement("div")).className = "poster-progress-fill";
        poster.appendChild(prog);
      }
      prog.firstChild.style.width = pct + "%";
    } else if (prog) {
      prog.remove();
    }
    const title = card.querySelector(".card-title");
    if (title && title.textContent !== item.title) title.textContent = item.title;
  }

  function renderLibraryGrid(grid, items, handlers) {
    const signature = gridSignature(items, handlers);
    const st = grid._vpGrid;
    // Same list (e.g. player closed, favorite toggled, progress saved):
    // update existing cards in place and keep already-rendered batches + scroll.
    if (st && st.signature === signature && grid.querySelector(".card:not(.skeleton-card)")) {
      st.items = items;
      st.handlers = handlers;
      const byId = new Map(items.map(function (it) { return [it.id, it]; }));
      grid.querySelectorAll(".card").forEach(function (card) {
        const it = byId.get(card.dataset.mediaId);
        if (it) syncCardInPlace(card, it, handlers);
      });
      return;
    }
    if (st && st.observer) st.observer.disconnect();
    stopAllHoverPreviews();
    grid.textContent = "";
    grid._vpGrid = null;
    const state = { signature: signature, items: items, handlers: handlers, rendered: 0, observer: null, sentinel: null };
    grid._vpGrid = state;
    appendGridBatch(grid);
  }

  function appendGridBatch(grid) {
    const state = grid._vpGrid;
    if (!state) return;
    const items = state.items;
    const handlers = state.handlers;
    if (state.sentinel) {
      state.sentinel.remove();
      state.sentinel = null;
    }
    const start = state.rendered;
    const end = Math.min(items.length, start + GRID_BATCH);
    const frag = document.createDocumentFragment();
    buildLibraryCards(frag, items, handlers, start, end, grid);
    grid.appendChild(frag);
    state.rendered = end;
    if (end < items.length) {
      const sentinel = document.createElement("div");
      sentinel.className = "grid-sentinel";
      sentinel.setAttribute("aria-hidden", "true");
      grid.appendChild(sentinel);
      state.sentinel = sentinel;
      if (!state.observer) {
        state.observer = new IntersectionObserver(function (entries) {
          if (entries.some(function (e) { return e.isIntersecting; })) {
            appendGridBatch(grid);
          }
        }, { rootMargin: "800px 0px" });
      }
      state.observer.disconnect();
      state.observer.observe(sentinel);
    } else if (state.observer) {
      state.observer.disconnect();
    }
  }

  // Make sure the card for mediaId exists (used when opening from jobs/history).
  function ensureCardRendered(grid, mediaId) {
    const state = grid._vpGrid;
    if (!state) return;
    const idx = state.items.findIndex(function (it) { return it.id === mediaId; });
    while (idx >= state.rendered && state.rendered < state.items.length) {
      appendGridBatch(grid);
    }
  }

  function buildLibraryCards(grid, items, handlers, fromIdx, toIdx, hostGrid) {
    const selectMode = Boolean(handlers.selectMode);
    const selectedIds = handlers.selectedIds || new Set();

    items.slice(fromIdx, toIdx).forEach(function (item, offset) {
      const idx = fromIdx + offset;
      const isSelected = selectedIds.has(item.id);
      const card = document.createElement("article");
      card.className = "card" + (isSelected ? " selected" : "");
      card.dataset.mediaId = item.id;
      applyCardAspect(card, item);

      const poster = document.createElement("div");
      poster.className = "poster";

      const img = document.createElement("img");
      img.src = thumbSrc(item);
      img.alt = item.title;
      prepareThumbImg(img);
      poster.appendChild(img);

      // Hover preview clip (lazy-loaded on pointerenter, fully released on leave).
      // v0.2.3: fades in only once frames are actually playing (no black flash),
      // and cross-fades to the other quality at the same currentTime when the
      // gallery zoom switches sm<->hd while the pointer is still hovering.
      let previewVid = null;
      let pendingVid = null;
      let hovering = false;
      let hoverPrefetchTimer = null;

      function makePreviewVideo(q) {
        const v = document.createElement("video");
        v.className = "hover-preview";
        v.muted = true;
        v.loop = true;
        v.playsInline = true;
        v.preload = "auto";
        v.poster = thumbSrc(item);
        v.dataset.quality = q;
        v.src = item.preview_url + "?quality=" + q;
        livePreviewVideos.add(v);
        return v;
      }
      function revealWhenPlaying(v) {
        const reveal = function () {
          if (v.isConnected) v.classList.add("ready");
        };
        v.addEventListener("playing", reveal, { once: true });
      }
      function upgradeHoverQuality() {
        if (!hovering || !previewVid) return;
        const want = window.VP_GALLERY ? window.VP_GALLERY.previewQuality() : "sm";
        if (previewVid.dataset.quality === want && !pendingVid) return;
        if (pendingVid) {
          if (pendingVid.dataset.quality === want) return;
          releasePreviewVideo(pendingVid);
          pendingVid = null;
        }
        if (previewVid.dataset.quality === want) return;
        const next = makePreviewVideo(want);
        pendingVid = next;
        const swap = function () {
          if (pendingVid !== next || !hovering) return;
          const at = previewVid ? previewVid.currentTime : 0;
          try { next.currentTime = at; } catch (_e) {}
          const finish = function () {
            if (pendingVid !== next || !hovering) return;
            poster.appendChild(next);
            next.classList.add("ready");
            const old = previewVid;
            previewVid = next;
            pendingVid = null;
            if (old) {
              old.classList.remove("ready");
              setTimeout(function () { releasePreviewVideo(old); }, 220);
            }
          };
          next.play().then(finish).catch(finish);
        };
        if (next.readyState >= 3) swap();
        else next.addEventListener("canplay", swap, { once: true });
      }
      poster._vpUpgradePreview = upgradeHoverQuality;

      poster.addEventListener("pointerenter", function (ev) {
        if (ev.pointerType === "touch" || selectMode) return;
        hovering = true;
        if (!previewVid) {
          const pq = window.VP_GALLERY ? window.VP_GALLERY.previewQuality() : "sm";
          previewVid = makePreviewVideo(pq);
          revealWhenPlaying(previewVid);
          poster.appendChild(previewVid);
        }
        poster.classList.add("previewing");
        previewVid.play().catch(function () {});
        hoverPrefetchTimer = setTimeout(function () {
          const list = hostGrid._vpGrid ? hostGrid._vpGrid.items : items;
          [idx - 1, idx + 1].forEach(function (n) {
            if (n >= 0 && n < list.length) prefetchMediaMeta(list[n].id);
          });
        }, 250);
      });
      poster.addEventListener("pointerleave", function () {
        hovering = false;
        poster.classList.remove("previewing");
        if (hoverPrefetchTimer) clearTimeout(hoverPrefetchTimer);
        hoverPrefetchTimer = null;
        if (pendingVid) {
          releasePreviewVideo(pendingVid);
          pendingVid = null;
        }
        if (previewVid) {
          releasePreviewVideo(previewVid);
          previewVid = null;
        }
        poster.querySelectorAll("video.hover-preview").forEach(releasePreviewVideo);
      });

      // Multi-select checkbox (visible in select mode or on hover)
      if (typeof handlers.onToggleSelect === "function") {
        const chkBtn = document.createElement("button");
        chkBtn.type = "button";
        chkBtn.className = "select-check" + (selectMode || isSelected ? " visible" : "");
        chkBtn.setAttribute("aria-label", "영상 선택");
        chkBtn.setAttribute("aria-pressed", isSelected ? "true" : "false");
        chkBtn.textContent = isSelected ? "✓" : "";
        chkBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          handlers.onToggleSelect(item.id);
        });
        poster.appendChild(chkBtn);
      }

      const actions = document.createElement("div");
      actions.className = "poster-actions";

      const favBtn = document.createElement("button");
      favBtn.type = "button";
      favBtn.className = "icon-btn";
      favBtn.setAttribute("aria-label", "즐겨찾기");
      favBtn.setAttribute("aria-pressed", item.favorite ? "true" : "false");
      favBtn.appendChild(
        svgIcon([
          "M12 20.2s-7-4.4-8.8-8.3C1.9 9 3.5 5.5 7 5.5c2 0 3.6 1.1 5 2.7 1.4-1.6 3-2.7 5-2.7 3.5 0 5.1 3.5 3.8 6.4-1.8 3.9-8.8 8.3-8.8 8.3Z",
        ])
      );
      favBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        handlers.onToggleFavorite(item.id);
      });
      actions.appendChild(favBtn);

      const dlBtn = document.createElement("button");
      dlBtn.type = "button";
      dlBtn.className = "icon-btn card-download";
      dlBtn.setAttribute("aria-label", "다운로드");
      dlBtn.title = "원본 다운로드";
      dlBtn.appendChild(svgIcon(["M12 4v11M7 10.5l5 5 5-5M5 20h14"]));
      dlBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        downloadMedia(item);
      });
      actions.appendChild(dlBtn);

      if (typeof handlers.onOpenCollectionPicker === "function") {
        const colBtn = document.createElement("button");
        colBtn.type = "button";
        colBtn.className = "icon-btn";
        colBtn.setAttribute("aria-label", "컬렉션에 추가");
        colBtn.appendChild(svgIcon(["M12 5v14M5 12h14"]));
        colBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          handlers.onOpenCollectionPicker(item, colBtn);
        });
        actions.appendChild(colBtn);
      }

      if (typeof handlers.onTrashItem === "function") {
        const trBtn = document.createElement("button");
        trBtn.type = "button";
        trBtn.className = "icon-btn";
        trBtn.setAttribute("aria-label", "휴지통으로 이동");
        trBtn.appendChild(svgIcon(["M5 7h14M9 7V5h6v2M8 7l1 12h6l1-12"]));
        trBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          handlers.onTrashItem(item);
        });
        actions.appendChild(trBtn);
      }
      poster.appendChild(actions);

      const badges = document.createElement("div");
      badges.className = "poster-badges";
      if (item.is_edited) {
        const edB = document.createElement("span");
        edB.className = "badge edited-badge";
        edB.textContent = "편집됨";
        badges.appendChild(edB);
      }
      if (handlers.showEditedMeta && item.width && item.height) {
        const arB = document.createElement("span");
        arB.className = "badge";
        arB.textContent = aspectLabel(item.width, item.height);
        badges.appendChild(arB);
      } else if (item.height >= 720) {
        const resB = document.createElement("span");
        resB.className = "badge";
        resB.textContent = item.height + "p";
        badges.appendChild(resB);
      }
      const durB = document.createElement("span");
      durB.className = "badge";
      durB.textContent = formatDuration(item.duration_sec);
      badges.appendChild(durB);
      poster.appendChild(badges);

      if (item.position_sec > 0 && item.duration_sec > 0) {
        const pct = Math.min(100, Math.round((item.position_sec / item.duration_sec) * 100));
        const prog = document.createElement("div");
        prog.className = "poster-progress";
        const fill = document.createElement("div");
        fill.className = "poster-progress-fill";
        fill.style.width = pct + "%";
        prog.appendChild(fill);
        poster.appendChild(prog);
      }

      poster.addEventListener("click", function () {
        if (selectMode && typeof handlers.onToggleSelect === "function") {
          handlers.onToggleSelect(item.id);
        } else {
          handlers.onPlay(idx);
        }
      });
      card.appendChild(poster);

      const body = document.createElement("div");
      body.className = "card-body";
      const h3 = document.createElement("h3");
      h3.className = "card-title";
      h3.textContent = item.title;
      h3.title = item.title;
      h3.addEventListener("click", function () {
        if (selectMode && typeof handlers.onToggleSelect === "function") {
          handlers.onToggleSelect(item.id);
        } else {
          handlers.onPlay(idx);
        }
      });
      body.appendChild(h3);

      const meta = document.createElement("p");
      meta.className = "card-meta";
      const metaParts = [];
      if (handlers.showEditedMeta && item.parent_title) {
        metaParts.push("원본: " + item.parent_title);
      } else {
        metaParts.push(item.channel || "MeTube");
      }
      if (handlers.showEditedMeta) {
        metaParts.push(formatBytes(item.plain_size));
      } else if (item.tags && item.tags.length > 0) {
        metaParts.push("#" + item.tags[0]);
      }
      meta.textContent = metaParts.join(" · ");
      body.appendChild(meta);

      card.appendChild(body);
      grid.appendChild(card);
    });
  }

  function renderTrashGrid(grid, items, handlers) {
    grid.textContent = "";
    items.forEach(function (item) {
      const card = document.createElement("article");
      card.className = "card trash-card";
      card.dataset.mediaId = item.id;
      applyCardAspect(card, item);

      const poster = document.createElement("div");
      poster.className = "poster";
      const img = document.createElement("img");
      img.src = thumbSrc(item);
      img.alt = item.title;
      prepareThumbImg(img);
      poster.appendChild(img);

      const badges = document.createElement("div");
      badges.className = "poster-badges";
      const durB = document.createElement("span");
      durB.className = "badge";
      durB.textContent = formatDuration(item.duration_sec);
      badges.appendChild(durB);
      poster.appendChild(badges);
      card.appendChild(poster);

      const body = document.createElement("div");
      body.className = "card-body";
      const h3 = document.createElement("h3");
      h3.className = "card-title";
      h3.textContent = item.title;
      h3.title = item.title;
      body.appendChild(h3);

      const meta = document.createElement("p");
      meta.className = "card-meta";
      meta.textContent = (item.channel || "MeTube") + " · " + formatBytes(item.plain_size);
      body.appendChild(meta);

      const row = document.createElement("div");
      row.className = "trash-actions";

      const resBtn = document.createElement("button");
      resBtn.type = "button";
      resBtn.className = "pill-btn primary sm";
      resBtn.textContent = "복구";
      resBtn.addEventListener("click", function () {
        handlers.onRestore(item);
      });
      row.appendChild(resBtn);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "pill-btn danger sm";
      delBtn.textContent = "영구 삭제";
      delBtn.addEventListener("click", function () {
        handlers.onPermanentDelete(item);
      });
      row.appendChild(delBtn);

      body.appendChild(row);
      card.appendChild(body);
      grid.appendChild(card);
    });
  }

  function renderCollections(grid, collections, handlers) {
    grid.textContent = "";
    collections.forEach(function (col) {
      const card = document.createElement("article");
      card.className = "col-card";

      const cover = document.createElement("div");
      cover.className = "col-cover";
      const inner = document.createElement("div");
      inner.className = "col-cover-inner";
      if (col.cover_thumb_url) {
        const img = document.createElement("img");
        img.src = col.cover_thumb_url;
        img.alt = col.name;
        inner.appendChild(img);
      } else {
        const empty = document.createElement("div");
        empty.className = "col-cover-empty";
        empty.textContent = "비어 있는 컬렉션";
        inner.appendChild(empty);
      }
      cover.appendChild(inner);
      card.appendChild(cover);

      const body = document.createElement("div");
      body.className = "col-body";
      const txt = document.createElement("div");
      const h3 = document.createElement("h3");
      h3.textContent = col.name;
      const p = document.createElement("p");
      p.textContent = col.item_count + "개 영상 · 총 " + formatDuration(col.total_duration_sec);
      txt.appendChild(h3);
      txt.appendChild(p);
      body.appendChild(txt);

      const colActions = document.createElement("div");
      colActions.className = "col-actions";

      if (col.item_count > 0 && typeof handlers.onDownloadCollectionZip === "function") {
        const zipBtn = document.createElement("button");
        zipBtn.type = "button";
        zipBtn.className = "pill-btn sm";
        zipBtn.textContent = "ZIP";
        zipBtn.title = "컬렉션 전체 ZIP 다운로드";
        zipBtn.addEventListener("click", function (ev) {
          ev.stopPropagation();
          handlers.onDownloadCollectionZip(col);
        });
        colActions.appendChild(zipBtn);
      }

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn";
      delBtn.setAttribute("aria-label", "컬렉션 삭제");
      delBtn.appendChild(svgIcon(["M5 7h14M9 7V5h6v2M8 7l1 12h6l1-12"]));
      delBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (typeof handlers.onDeleteCollection === "function") {
          handlers.onDeleteCollection(col);
        }
      });
      colActions.appendChild(delBtn);
      body.appendChild(colActions);
      card.appendChild(body);

      card.addEventListener("click", function () {
        if (typeof handlers.onOpenCollection === "function") {
          handlers.onOpenCollection(col);
        }
      });
      grid.appendChild(card);
    });
  }

  function renderHistory(container, items, handlers) {
    container.textContent = "";
    items.forEach(function (entry) {
      const row = document.createElement("div");
      row.className = "list-row";

      const img = document.createElement("img");
      img.className = "history-thumb";
      img.src = entry.thumb_url;
      img.alt = entry.title;
      row.appendChild(img);

      const main = document.createElement("div");
      main.className = "list-main";
      const strong = document.createElement("strong");
      strong.textContent = entry.title;
      const small = document.createElement("small");
      small.textContent =
        (entry.channel || "MeTube") +
        " · " +
        formatDuration(entry.position_sec) +
        " / " +
        formatDuration(entry.duration_sec);
      main.appendChild(strong);
      main.appendChild(small);
      row.appendChild(main);

      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "pill-btn";
      playBtn.textContent = "이어보기";
      playBtn.addEventListener("click", function () {
        handlers.onPlayMediaId(entry.media_id);
      });
      row.appendChild(playBtn);
      container.appendChild(row);
    });
  }

  function renderIngestJobs(container, jobs, handlers) {
    container.textContent = "";
    const statusMap = {
      pending: "대기 중",
      processing: "암호화 중",
      done: "완료",
      skipped: "중복 건너뜀",
      failed: "실패",
    };

    jobs.forEach(function (job) {
      const row = document.createElement("div");
      row.className = "list-row";

      const pill = document.createElement("span");
      pill.className = "status-pill status-" + job.status;
      pill.textContent = statusMap[job.status] || job.status;
      row.appendChild(pill);

      const main = document.createElement("div");
      main.className = "list-main";
      const strong = document.createElement("strong");
      strong.textContent = job.filename;
      const small = document.createElement("small");
      small.textContent =
        formatBytes(job.file_size) +
        (job.error ? " · " + job.error : "");
      main.appendChild(strong);
      main.appendChild(small);
      row.appendChild(main);

      if (job.status === "failed") {
        const retryBtn = document.createElement("button");
        retryBtn.type = "button";
        retryBtn.className = "pill-btn";
        retryBtn.textContent = "재시도";
        retryBtn.addEventListener("click", function () {
          handlers.onRetryJob(job.id);
        });
        row.appendChild(retryBtn);
      }
      container.appendChild(row);
    });
  }

  window.VP_VIEWS = {
    renderFilters: renderFilters,
    renderLibraryGrid: renderLibraryGrid,
    renderTrashGrid: renderTrashGrid,
    renderCollections: renderCollections,
    renderHistory: renderHistory,
    thumbSrc: thumbSrc,
    downloadMedia: downloadMedia,
    prefetchMediaMeta: prefetchMediaMeta,
    stopAllHoverPreviews: stopAllHoverPreviews,
    ensureCardRendered: ensureCardRendered,
    renderIngestJobs: renderIngestJobs,
  };
})();
