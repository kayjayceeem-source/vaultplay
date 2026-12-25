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
    items.forEach(function (item, idx) {
      const card = document.createElement("article");
      card.className = "card";
      card.dataset.mediaId = item.id;

      const poster = document.createElement("div");
      poster.className = "poster";

      const img = document.createElement("img");
      img.src = item.thumb_url;
      img.alt = item.title;
      img.loading = "lazy";
      poster.appendChild(img);

      // Hover preview clip (lazy-loaded on pointerenter)
      let previewVid = null;
      poster.addEventListener("pointerenter", function (ev) {
        if (ev.pointerType === "touch") return;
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
        if (previewVid) {
          previewVid.pause();
        }
      });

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
      poster.appendChild(actions);

      const badges = document.createElement("div");
      badges.className = "poster-badges";
      if (item.height >= 720) {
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
        handlers.onPlay(idx);
      });
      card.appendChild(poster);

      const body = document.createElement("div");
      body.className = "card-body";
      const h3 = document.createElement("h3");
      h3.className = "card-title";
      h3.textContent = item.title;
      h3.addEventListener("click", function () {
        handlers.onPlay(idx);
      });
      body.appendChild(h3);

      const meta = document.createElement("p");
      meta.className = "card-meta";
      const metaParts = [item.channel || "MeTube"];
      if (item.tags && item.tags.length > 0) {
        metaParts.push("#" + item.tags[0]);
      }
      meta.textContent = metaParts.join(" · ");
      body.appendChild(meta);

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

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-btn";
      delBtn.setAttribute("aria-label", "컬렉션 삭제");
      delBtn.appendChild(svgIcon(["M5 7h14M9 7V5h6v2M8 7l1 12h6l1-12"]));
      delBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        handlers.onDeleteCollection(col);
      });
      body.appendChild(delBtn);
      card.appendChild(body);

      card.addEventListener("click", function () {
        handlers.onOpenCollection(col);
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
        " · 이어보기 " +
        formatDuration(entry.position_sec) +
        " / " +
        formatDuration(entry.duration_sec);
      main.appendChild(strong);
      main.appendChild(small);
      row.appendChild(main);

      const playBtn = document.createElement("button");
      playBtn.type = "button";
      playBtn.className = "pill-btn";
      playBtn.textContent = "재생";
      playBtn.addEventListener("click", function () {
        handlers.onPlayMediaId(entry.media_id);
      });
      row.appendChild(playBtn);
      container.appendChild(row);
    });
  }

  function renderIngestJobs(container, jobs, handlers) {
    container.textContent = "";
    const statusLabels = {
      pending: "대기 중",
      processing: "암호화 중",
      done: "완료",
      failed: "실패 (원본 보존됨)",
    };

    jobs.forEach(function (job) {
      const row = document.createElement("div");
      row.className = "list-row";

      const main = document.createElement("div");
      main.className = "list-main";
      const strong = document.createElement("strong");
      strong.textContent = job.filename;
      const small = document.createElement("small");
      small.textContent =
        formatBytes(job.file_size) +
        " · " +
        job.updated_at +
        (job.error ? " · 오류: " + job.error : "");
      main.appendChild(strong);
      main.appendChild(small);
      row.appendChild(main);

      const pill = document.createElement("span");
      pill.className = "status-pill status-" + job.status;
      pill.textContent = statusLabels[job.status] || job.status;
      row.appendChild(pill);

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
    renderCollections: renderCollections,
    renderHistory: renderHistory,
    renderIngestJobs: renderIngestJobs,
  };
})();
