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

  function thumbSrc(item) {
    return item._thumbBust ? item.thumb_url + "?t=" + item._thumbBust : item.thumb_url;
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

  function renderLibraryGrid(grid, items, handlers) {
    grid.textContent = "";
    const selectMode = Boolean(handlers.selectMode);
    const selectedIds = handlers.selectedIds || new Set();

    items.forEach(function (item, idx) {
      const isSelected = selectedIds.has(item.id);
      const card = document.createElement("article");
      card.className = "card" + (isSelected ? " selected" : "");
      card.dataset.mediaId = item.id;

      const poster = document.createElement("div");
      poster.className = "poster";

      const img = document.createElement("img");
      img.src = thumbSrc(item);
      img.alt = item.title;
      img.loading = "lazy";
      poster.appendChild(img);

      // Hover preview clip (lazy-loaded on pointerenter)
      let previewVid = null;
      poster.addEventListener("pointerenter", function (ev) {
        if (ev.pointerType === "touch" || selectMode) return;
        if (!previewVid) {
          previewVid = document.createElement("video");
          previewVid.className = "hover-preview";
          previewVid.muted = true;
          previewVid.loop = true;
          previewVid.playsInline = true;
          previewVid.preload = "none";
          previewVid.src = item.preview_url;
          poster.appendChild(previewVid);
        }
        poster.classList.add("previewing");
        previewVid.play().catch(function () {});
      });
      poster.addEventListener("pointerleave", function () {
        poster.classList.remove("previewing");
        if (previewVid) previewVid.pause();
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

      const poster = document.createElement("div");
      poster.className = "poster";
      const img = document.createElement("img");
      img.src = thumbSrc(item);
      img.alt = item.title;
      img.loading = "lazy";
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
    renderIngestJobs: renderIngestJobs,
  };
})();
