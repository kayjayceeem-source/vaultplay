/* VaultPlay main controller — auth lifecycle, optimistic updates, upload, edit, ZIP, trash. */
(function () {
  "use strict";

  const state = {
    user: null,
    view: "library",
    scope: "all", // all | originals | edited
    sort: "newest",
    editedSort: "edited_recent",
    query: "",
    favoriteOnly: false,
    channel: "",
    tag: "",
    collectionId: "",
    selectMode: false,
    selectedIds: new Set(),
    media: [],
    editedMedia: [],
    trashMedia: [],
    collections: [],
    channels: [],
    tags: [],
    history: [],
    trashCount: 0,
    editedCount: 0,
  };

  const SORT_LABELS = {
    newest: "최신순",
    recent: "최근 시청순",
    duration: "긴 영상순",
    size: "용량순",
    title: "제목순",
    oldest: "오래된순",
  };

  const loginGate = document.getElementById("loginGate");
  const appShell = document.getElementById("appShell");
  const loginForm = document.getElementById("loginForm");
  const loginUsername = document.getElementById("loginUsername");
  const loginPassword = document.getElementById("loginPassword");
  const loginError = document.getElementById("loginError");
  const logoutBtn = document.getElementById("logoutBtn");
  const themeToggle = document.getElementById("themeToggle");
  const loginThemeToggle = document.getElementById("loginThemeToggle");
  const searchInput = document.getElementById("searchInput");
  const searchClear = document.getElementById("searchClear");
  const sortBtn = document.getElementById("sortBtn");
  const sortLabel = document.getElementById("sortLabel");
  const sortMenu = document.getElementById("sortMenu");
  const filterRow = document.getElementById("filterRow");
  const grid = document.getElementById("grid");
  const librarySub = document.getElementById("librarySub");
  const libraryEmpty = document.getElementById("libraryEmpty");
  const resetFiltersBtn = document.getElementById("resetFiltersBtn");
  const collectionBanner = document.getElementById("collectionBanner");
  const collectionBannerName = document.getElementById("collectionBannerName");
  const collectionBannerDesc = document.getElementById("collectionBannerDesc");
  const collectionBannerZip = document.getElementById("collectionBannerZip");
  const collectionBannerClear = document.getElementById("collectionBannerClear");
  const collectionsGrid = document.getElementById("collectionsGrid");
  const collectionsEmpty = document.getElementById("collectionsEmpty");
  const newCollectionForm = document.getElementById("newCollectionForm");
  const newCollectionName = document.getElementById("newCollectionName");
  const historyList = document.getElementById("historyList");
  const historyEmpty = document.getElementById("historyEmpty");
  const clearHistoryBtn = document.getElementById("clearHistoryBtn");
  const editedCountEl = document.getElementById("editedCount");
  const trashCountEl = document.getElementById("trashCount");
  const editedGrid = document.getElementById("editedGrid");
  const editedEmpty = document.getElementById("editedEmpty");
  const editedSelectBtn = document.getElementById("editedSelectBtn");
  const downloadEditedZipBtn = document.getElementById("downloadEditedZipBtn");
  const trashGrid = document.getElementById("trashGrid");
  const trashEmpty = document.getElementById("trashEmpty");
  const emptyTrashBtn = document.getElementById("emptyTrashBtn");
  const uploadBtn = document.getElementById("uploadBtn");
  const uploadInput = document.getElementById("uploadInput");
  const dropOverlay = document.getElementById("dropOverlay");
  const selectModeBtn = document.getElementById("selectModeBtn");
  const selectBar = document.getElementById("selectBar");
  const selectCountEl = document.getElementById("selectCount");
  const selectZipBtn = document.getElementById("selectZipBtn");
  const selectTrashBtn = document.getElementById("selectTrashBtn");
  const selectCancelBtn = document.getElementById("selectCancelBtn");
  const collectionPicker = document.getElementById("collectionPicker");
  const toastEl = document.getElementById("toast");

  let toastTimer = null;
  function showToast(msg, action) {
    toastEl.textContent = "";
    const span = document.createElement("span");
    span.textContent = msg;
    toastEl.appendChild(span);
    if (action && action.label && typeof action.onClick === "function") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "toast-action";
      btn.textContent = action.label;
      btn.addEventListener("click", function () {
        hideToast();
        action.onClick();
      });
      toastEl.appendChild(btn);
    }
    toastEl.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.hidden = true;
    }, action ? 4800 : 2800);
  }

  function hideToast() {
    if (toastTimer) {
      clearTimeout(toastTimer);
      toastTimer = null;
    }
    toastEl.hidden = true;
    toastEl.textContent = "";
  }

  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme === "dark" ? "dark" : "light";
    try {
      localStorage.setItem("vp_theme", document.documentElement.dataset.theme);
    } catch (_err) {}
  }

  function toggleTheme() {
    const cur = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(cur);
  }

  function updateBadges() {
    editedCountEl.textContent = String(state.editedCount || 0);
    trashCountEl.textContent = String(state.trashCount || 0);
    trashCountEl.hidden = (state.trashCount || 0) <= 0;
  }

  function syncSelectBar() {
    const n = state.selectedIds.size;
    selectModeBtn.setAttribute("aria-pressed", state.selectMode ? "true" : "false");
    editedSelectBtn.setAttribute("aria-pressed", state.selectMode ? "true" : "false");
    selectCountEl.textContent = n + "개 선택";
    selectZipBtn.disabled = n === 0;
    selectTrashBtn.disabled = n === 0;
    selectBar.hidden = !state.selectMode && n === 0;
  }

  function exitSelectMode() {
    state.selectMode = false;
    state.selectedIds.clear();
    syncSelectBar();
    renderActiveGrid();
  }

  function toggleSelectId(mediaId) {
    if (state.selectedIds.has(mediaId)) {
      state.selectedIds.delete(mediaId);
    } else {
      state.selectedIds.add(mediaId);
      state.selectMode = true;
    }
    syncSelectBar();
    renderActiveGrid();
  }

  function showLoginGate() {
    state.user = null;
    state.media = [];
    state.editedMedia = [];
    state.trashMedia = [];
    exitSelectMode();
    jobsTray.reset();
    grid.textContent = "";
    editedGrid.textContent = "";
    trashGrid.textContent = "";
    collectionsGrid.textContent = "";
    historyList.textContent = "";
    appShell.hidden = true;
    loginGate.hidden = false;
    document.body.dataset.hasSession = "0";
    document.documentElement.dataset.hasSession = "0";
    loginPassword.value = "";
  }

  function isAdmin() {
    return !!(state.user && state.user.is_admin);
  }

  function applyAdminNav() {
    const admin = isAdmin();
    document.querySelectorAll("[data-view='ingest']").forEach(function (btn) {
      btn.hidden = !admin;
    });
  }

  function showAppShell(user) {
    state.user = user;
    loginGate.hidden = true;
    appShell.hidden = false;
    document.body.dataset.hasSession = "1";
    document.documentElement.dataset.hasSession = "1";
    applyAdminNav();
    applyHashView();
    jobsTray.syncActiveOnLogin();
  }

  function applyHashView() {
    const name = (location.hash || "").replace(/^#/, "");
    if (name) switchView(name);
  }

  let editor = null;
  let extrasDrawer = null;
  const player = window.VP_PLAYER.createPlayer({
    isEditing: function () {
      return editor ? editor.isActive() : false;
    },
    onBeforeLoad: function () {
      if (editor) editor.close();
    },
    onBeforeClose: function () {
      if (editor) editor.close();
      if (extrasDrawer) extrasDrawer.close();
    },
    onItemLoaded: function (item) {
      if (extrasDrawer) extrasDrawer.setMedia(item ? item.id : null);
    },
    onToggleFavorite: function (mediaId, cb) {
      toggleFavoriteOptimistic(mediaId, cb);
    },
    onProgressSaved: function (mediaId, pos) {
      const m = state.media.find(function (x) {
        return x.id === mediaId;
      });
      if (m) m.position_sec = pos;
    },
    onClose: function (opts) {
      if (!opts || !opts.keepToast) {
        hideToast();
      }
      // Keep the grid DOM (and cached thumbnails) intact; only refresh progress bars.
      renderActiveGrid();
    },
    onToast: showToast,
  });

  const jobsTray = window.VP_JOBS.createJobsTray({
    onMediaChanged: function () {
      refreshAfterMutation();
    },
    onOpenMedia: function (mediaId) {
      openMediaById(mediaId);
    },
    onOpenJobsView: function () {
      switchView("jobs");
    },
    onToast: showToast,
  });

  extrasDrawer = window.VP_EXTRAS.createExtrasDrawer({ onToast: showToast });

  editor = window.VP_EDITOR.createEditor({
    getCurrentItem: function () {
      return player.currentItem();
    },
    onPosterUpdated: function (mediaId) {
      const stamp = String(Date.now());
      [state.media, state.editedMedia].forEach(function (arr) {
        const hit = arr.find(function (x) {
          return x.id === mediaId;
        });
        if (hit) hit._thumbBust = stamp;
      });
      renderActiveGrid();
    },
    onJobQueued: function (job) {
      jobsTray.trackEditJob(job);
      // Immediately close Player Overlay so user returns straight to the main library grid!
      player.close({ keepToast: true });
      showToast("편집 작업을 시작했어요. 다른 영상을 자유롭게 보세요.");
    },
    onToast: showToast,
  });

  async function openMediaById(mediaId) {
    let idx = state.media.findIndex(function (m) {
      return m.id === mediaId;
    });
    if (idx >= 0) {
      player.open(state.media, idx);
      return;
    }
    await loadMedia();
    idx = state.media.findIndex(function (m) {
      return m.id === mediaId;
    });
    if (idx >= 0) {
      player.open(state.media, idx);
    }
  }

  function switchView(viewName) {
    const views = ["library", "edited", "collections", "history", "jobs", "trash"];
    if (views.indexOf(viewName) < 0) {
      viewName = "library";
    }
    state.view = viewName;
    views.forEach(function (v) {
      const sec = document.getElementById("view-" + v);
      if (sec) sec.hidden = v !== viewName;
    });
    document.querySelectorAll("[data-view]").forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.dataset.view === viewName ? "true" : "false");
    });
    if (viewName === "library") loadMedia();
    if (viewName === "edited") loadEditedMedia();
    if (viewName === "collections") loadCollections();
    if (viewName === "history") loadHistory();
    if (viewName === "trash") loadTrashMedia();
    if (viewName === "jobs") jobsTray.renderJobsView();
  }

  function renderActiveGrid() {
    if (state.view === "edited") {
      renderEditedView();
    } else if (state.view === "trash") {
      renderTrashView();
    } else {
      renderCurrentLibrary();
    }
  }

  function renderCurrentLibrary() {
    window.VP_VIEWS.renderFilters(filterRow, state, {
      onSelectFilter: function (chip) {
        state.favoriteOnly = chip.type === "favorite";
        state.channel = chip.type === "channel" ? chip.value : "";
        state.tag = chip.type === "tag" ? chip.value : "";
        grid._vpGrid = null;
        grid.textContent = "";
        showGridSkeleton(grid);
        loadMedia();
      },
    });

    if (state.collectionId) {
      const col = state.collections.find(function (c) {
        return c.id === state.collectionId;
      });
      collectionBannerName.textContent = col ? col.name : "컬렉션";
      collectionBannerDesc.textContent = col && col.description ? "· " + col.description : "";
      collectionBanner.hidden = false;
    } else {
      collectionBanner.hidden = true;
    }

    window.VP_VIEWS.renderLibraryGrid(grid, state.media, {
      selectMode: state.selectMode,
      selectedIds: state.selectedIds,
      onToggleSelect: toggleSelectId,
      onPlay: function (idx) {
        player.open(state.media, idx);
      },
      onToggleFavorite: function (mediaId) {
        toggleFavoriteOptimistic(mediaId);
      },
      onOpenCollectionPicker: function (item, anchorBtn) {
        openCollectionPicker(item, anchorBtn);
      },
      onTrashItem: function (item) {
        trashMediaOptimistic([item]);
      },
    });

    libraryEmpty.hidden = state.media.length > 0;
    librarySub.textContent =
      "암호화된 영상 " + state.media.length + "개 · LFMEv2 스트리밍 재생";
  }

  function renderEditedView() {
    window.VP_VIEWS.renderLibraryGrid(editedGrid, state.editedMedia, {
      selectMode: state.selectMode,
      selectedIds: state.selectedIds,
      showEditedMeta: true,
      onToggleSelect: toggleSelectId,
      onPlay: function (idx) {
        player.open(state.editedMedia, idx);
      },
      onToggleFavorite: function (mediaId) {
        toggleFavoriteOptimistic(mediaId);
      },
      onOpenCollectionPicker: function (item, anchorBtn) {
        openCollectionPicker(item, anchorBtn);
      },
      onTrashItem: function (item) {
        trashMediaOptimistic([item]);
      },
    });
    editedEmpty.hidden = state.editedMedia.length > 0;
    downloadEditedZipBtn.disabled = state.editedMedia.length === 0;
  }

  function renderTrashView() {
    window.VP_VIEWS.renderTrashGrid(trashGrid, state.trashMedia, {
      onRestore: async function (item) {
        const prev = state.trashMedia.slice();
        state.trashMedia = prev.filter(function (x) {
          return x.id !== item.id;
        });
        state.trashCount = Math.max(0, state.trashCount - 1);
        updateBadges();
        renderTrashView();
        try {
          await window.VP_API.restoreMedia(item.id);
          showToast("'" + item.title + "'을 복구했어요.");
          await loadMedia();
        } catch (err) {
          state.trashMedia = prev;
          state.trashCount = prev.length;
          updateBadges();
          renderTrashView();
          showToast("복구 실패: " + err.message);
        }
      },
      onPermanentDelete: async function (item) {
        const prev = state.trashMedia.slice();
        state.trashMedia = prev.filter(function (x) {
          return x.id !== item.id;
        });
        state.trashCount = Math.max(0, state.trashCount - 1);
        updateBadges();
        renderTrashView();
        try {
          await window.VP_API.deleteMedia(item.id, true);
          showToast("영구 삭제했어요.");
        } catch (err) {
          state.trashMedia = prev;
          state.trashCount = prev.length;
          updateBadges();
          renderTrashView();
          showToast("삭제 실패: " + err.message);
        }
      },
    });
    trashEmpty.hidden = state.trashMedia.length > 0;
    emptyTrashBtn.disabled = state.trashMedia.length === 0;
  }

  async function trashMediaOptimistic(items) {
    if (!items || items.length === 0) return;
    const ids = new Set(items.map(function (x) { return x.id; }));
    const prevMedia = state.media.slice();
    const prevEdited = state.editedMedia.slice();
    state.media = state.media.filter(function (x) { return !ids.has(x.id); });
    state.editedMedia = state.editedMedia.filter(function (x) { return !ids.has(x.id); });
    ids.forEach(function (id) { state.selectedIds.delete(id); });
    state.trashCount += items.length;
    updateBadges();
    syncSelectBar();
    renderActiveGrid();

    try {
      await Promise.all(items.map(function (x) {
        return window.VP_API.deleteMedia(x.id, false);
      }));
      const msg = items.length === 1
        ? "'" + items[0].title + "'을 휴지통으로 옮겼어요."
        : items.length + "개 영상을 휴지통으로 옮겼어요.";
      showToast(msg, {
        label: "실행 취소",
        onClick: async function () {
          await Promise.all(items.map(function (x) {
            return window.VP_API.restoreMedia(x.id);
          }));
          showToast("복구했어요.");
          await refreshAfterMutation();
        },
      });
    } catch (err) {
      state.media = prevMedia;
      state.editedMedia = prevEdited;
      state.trashCount = Math.max(0, state.trashCount - items.length);
      updateBadges();
      renderActiveGrid();
      showToast("이동 실패: " + err.message);
    }
  }

  async function toggleFavoriteOptimistic(mediaId, onDone) {
    const item = state.media.find(function (m) { return m.id === mediaId; })
      || state.editedMedia.find(function (m) { return m.id === mediaId; });
    if (!item) return;
    const prev = Boolean(item.favorite);
    const next = !prev;
    item.favorite = next;
    renderActiveGrid();
    if (typeof onDone === "function") onDone(next);

    try {
      await window.VP_API.patchMedia(mediaId, { favorite: next });
      showToast(next ? "즐겨찾기에 추가했어요." : "즐겨찾기를 해제했어요.");
    } catch (err) {
      item.favorite = prev;
      renderActiveGrid();
      if (typeof onDone === "function") onDone(prev);
      showToast("저장 실패: " + err.message);
    }
  }

  function openCollectionPicker(item, anchorBtn) {
    collectionPicker.textContent = "";
    const title = document.createElement("div");
    title.className = "menu-title";
    title.textContent = "컬렉션 선택";
    collectionPicker.appendChild(title);

    if (state.collections.length === 0) {
      const empty = document.createElement("div");
      empty.className = "menu-title";
      empty.textContent = "먼저 컬렉션을 만들어 주세요.";
      collectionPicker.appendChild(empty);
    } else {
      state.collections.forEach(function (col) {
        const has = (item.collection_ids || []).includes(col.id);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "menu-item";
        btn.setAttribute("aria-checked", has ? "true" : "false");
        btn.textContent = (has ? "✓ " : "") + col.name;
        btn.addEventListener("click", async function () {
          collectionPicker.hidden = true;
          const prevIds = (item.collection_ids || []).slice();
          item.collection_ids = has
            ? prevIds.filter(function (id) { return id !== col.id; })
            : prevIds.concat([col.id]);
          try {
            if (has) {
              await window.VP_API.removeFromCollection(col.id, item.id);
              showToast("'" + col.name + "'에서 뺐어요.");
            } else {
              await window.VP_API.addToCollection(col.id, item.id);
              showToast("'" + col.name + "'에 담았어요.");
            }
            await loadCollections();
          } catch (err) {
            item.collection_ids = prevIds;
            showToast("컬렉션 변경 실패: " + err.message);
          }
        });
        collectionPicker.appendChild(btn);
      });
    }

    const rect = anchorBtn.getBoundingClientRect();
    collectionPicker.style.left = Math.max(12, Math.min(rect.left - 140, window.innerWidth - 224)) + "px";
    collectionPicker.style.top = Math.min(rect.bottom + 6, window.innerHeight - 200) + "px";
    collectionPicker.hidden = false;
  }

  async function runZipDownload(payload) {
    showToast("ZIP 스트리밍 다운로드를 시작해요…");
    try {
      const fname = await window.VP_API.downloadZip(payload);
      showToast("다운로드 완료: " + fname);
    } catch (err) {
      showToast("ZIP 다운로드 실패: " + err.message);
    }
  }

  function showGridSkeleton(target) {
    if (target.querySelector(".card:not(.skeleton-card)")) return;
    if (target.querySelector(".skeleton-card")) return;
    target._vpGrid = null;
    for (let i = 0; i < 8; i += 1) {
      const card = document.createElement("div");
      card.className = "card skeleton-card";
      card.setAttribute("aria-hidden", "true");
      const poster = document.createElement("div");
      poster.className = "poster skeleton-poster";
      card.appendChild(poster);
      target.appendChild(card);
    }
  }

  async function loadMedia() {
    const res = await window.VP_API.listMedia({
      q: state.query,
      channel: state.channel,
      tag: state.tag,
      collection_id: state.collectionId,
      favorite: state.favoriteOnly ? "true" : "",
      filter: state.scope,
      sort: state.sort,
    });
    state.media = res.items || [];
    state.trashCount = res.trash_count || 0;
    state.editedCount = res.edited_count || 0;
    updateBadges();
    renderCurrentLibrary();
  }

  async function loadEditedMedia() {
    const res = await window.VP_API.listMedia({
      filter: "edited",
      sort: state.editedSort,
    });
    state.editedMedia = res.items || [];
    state.trashCount = res.trash_count || 0;
    state.editedCount = res.edited_count || 0;
    updateBadges();
    renderEditedView();
  }

  async function loadTrashMedia() {
    const res = await window.VP_API.listMedia({ trashed: "true", sort: "newest" });
    state.trashMedia = res.items || [];
    state.trashCount = res.trash_count || 0;
    state.editedCount = res.edited_count || 0;
    updateBadges();
    renderTrashView();
  }

  async function loadMetaFilters() {
    const [chRes, tgRes] = await Promise.all([
      window.VP_API.listChannels(),
      window.VP_API.listTags(),
    ]);
    state.channels = chRes.items || [];
    state.tags = tgRes.items || [];
  }

  async function loadCollections() {
    const res = await window.VP_API.listCollections();
    state.collections = res.items || [];
    window.VP_VIEWS.renderCollections(collectionsGrid, state.collections, {
      onOpenCollection: function (col) {
        state.collectionId = col.id;
        switchView("library");
      },
      onDownloadCollectionZip: function (col) {
        runZipDownload({ collection_id: col.id });
      },
      onDeleteCollection: async function (col) {
        const prev = state.collections.slice();
        state.collections = prev.filter(function (c) { return c.id !== col.id; });
        window.VP_VIEWS.renderCollections(collectionsGrid, state.collections, {});
        try {
          await window.VP_API.deleteCollection(col.id);
          if (state.collectionId === col.id) state.collectionId = "";
          showToast("컬렉션을 삭제했어요.");
          await loadCollections();
        } catch (err) {
          state.collections = prev;
          await loadCollections();
          showToast("삭제 실패: " + err.message);
        }
      },
    });
    collectionsEmpty.hidden = state.collections.length > 0;
  }

  async function loadHistory() {
    const res = await window.VP_API.listHistory();
    state.history = res.items || [];
    window.VP_VIEWS.renderHistory(historyList, state.history, {
      onPlayMediaId: function (mediaId) {
        openMediaById(mediaId);
      },
    });
    historyEmpty.hidden = state.history.length > 0;
  }

  async function refreshAfterMutation() {
    await loadMetaFilters();
    if (state.view === "edited") {
      await loadEditedMedia();
    } else if (state.view === "trash") {
      await loadTrashMedia();
    } else {
      await loadMedia();
    }
  }

  async function loadAllData() {
    await Promise.all([loadMetaFilters(), loadCollections()]);
    await loadMedia();
  }

  /* ---------- Event Wiring ---------- */
  loginForm.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    loginError.hidden = true;
    try {
      const res = await window.VP_API.login(loginUsername.value.trim(), loginPassword.value);
      window.VP_API.setCsrfToken(res.csrf_token);
      showAppShell(res.user);
      await loadAllData();
    } catch (err) {
      loginError.textContent = err.message || "로그인에 실패했어요.";
      loginError.hidden = false;
    }
  });

  logoutBtn.addEventListener("click", async function () {
    try {
      await window.VP_API.logout();
    } catch (_err) {}
    window.VP_API.setCsrfToken("");
    showLoginGate();
    showToast("로그아웃되었어요.");
  });

  themeToggle.addEventListener("click", toggleTheme);
  loginThemeToggle.addEventListener("click", toggleTheme);

  document.querySelectorAll("[data-view]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      switchView(btn.dataset.view);
    });
  });

  document.querySelectorAll("[data-scope]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      state.scope = btn.dataset.scope;
      document.querySelectorAll("[data-scope]").forEach(function (b) {
        b.setAttribute("aria-pressed", b.dataset.scope === state.scope ? "true" : "false");
      });
      grid._vpGrid = null;
      grid.textContent = "";
      showGridSkeleton(grid);
      loadMedia();
    });
  });

  document.querySelectorAll("[data-edited-sort]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      state.editedSort = btn.dataset.editedSort;
      document.querySelectorAll("[data-edited-sort]").forEach(function (b) {
        b.setAttribute("aria-pressed", b.dataset.editedSort === state.editedSort ? "true" : "false");
      });
      loadEditedMedia();
    });
  });

  document.querySelectorAll("[data-density]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const d = btn.dataset.density;
      grid.dataset.density = d;
      editedGrid.dataset.density = d;
      document.querySelectorAll("[data-density]").forEach(function (b) {
        b.setAttribute("aria-pressed", b.dataset.density === d ? "true" : "false");
      });
    });
  });

  // Upload button & drag-and-drop
  uploadBtn.addEventListener("click", function () {
    uploadInput.value = "";
    uploadInput.click();
  });
  uploadInput.addEventListener("change", function () {
    if (uploadInput.files && uploadInput.files.length > 0) {
      jobsTray.enqueueUploads(uploadInput.files);
    }
  });

  let dragDepth = 0;
  window.addEventListener("dragenter", function (ev) {
    if (!state.user || player.isOpen()) return;
    if (ev.dataTransfer && ev.dataTransfer.types && Array.from(ev.dataTransfer.types).includes("Files")) {
      ev.preventDefault();
      dragDepth += 1;
      dropOverlay.hidden = false;
    }
  });
  window.addEventListener("dragover", function (ev) {
    if (!dropOverlay.hidden) ev.preventDefault();
  });
  window.addEventListener("dragleave", function () {
    if (dragDepth > 0) {
      dragDepth -= 1;
      if (dragDepth === 0) dropOverlay.hidden = true;
    }
  });
  window.addEventListener("drop", function (ev) {
    if (!state.user) return;
    ev.preventDefault();
    dragDepth = 0;
    dropOverlay.hidden = true;
    if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length > 0) {
      jobsTray.enqueueUploads(ev.dataTransfer.files);
    }
  });

  // Multi-select mode & floating bar
  function toggleSelectMode() {
    if (state.selectMode) {
      exitSelectMode();
    } else {
      state.selectMode = true;
      syncSelectBar();
      renderActiveGrid();
    }
  }
  selectModeBtn.addEventListener("click", toggleSelectMode);
  editedSelectBtn.addEventListener("click", toggleSelectMode);
  selectCancelBtn.addEventListener("click", exitSelectMode);

  selectZipBtn.addEventListener("click", function () {
    const ids = Array.from(state.selectedIds);
    if (ids.length > 0) {
      runZipDownload({ media_ids: ids });
    }
  });

  selectTrashBtn.addEventListener("click", function () {
    const pool = state.view === "edited" ? state.editedMedia : state.media;
    const picked = pool.filter(function (x) { return state.selectedIds.has(x.id); });
    if (picked.length > 0) {
      trashMediaOptimistic(picked);
      exitSelectMode();
    }
  });

  downloadEditedZipBtn.addEventListener("click", function () {
    runZipDownload({ filter: "edited" });
  });

  collectionBannerZip.addEventListener("click", function () {
    if (state.collectionId) {
      runZipDownload({ collection_id: state.collectionId });
    }
  });

  emptyTrashBtn.addEventListener("click", async function () {
    const prev = state.trashMedia.slice();
    state.trashMedia = [];
    state.trashCount = 0;
    updateBadges();
    renderTrashView();
    try {
      await window.VP_API.emptyTrash();
      showToast("휴지통을 비웠어요.");
    } catch (err) {
      state.trashMedia = prev;
      state.trashCount = prev.length;
      updateBadges();
      renderTrashView();
      showToast("비우기 실패: " + err.message);
    }
  });

  sortBtn.addEventListener("click", function (ev) {
    ev.stopPropagation();
    const open = !sortMenu.hidden;
    sortMenu.hidden = open;
    sortBtn.setAttribute("aria-expanded", String(!open));
  });

  sortMenu.querySelectorAll("[data-sort]").forEach(function (opt) {
    opt.addEventListener("click", function () {
      state.sort = opt.dataset.sort;
      sortLabel.textContent = SORT_LABELS[state.sort] || "최신순";
      sortMenu.querySelectorAll("[data-sort]").forEach(function (o) {
        o.setAttribute("aria-selected", o.dataset.sort === state.sort ? "true" : "false");
      });
      sortMenu.hidden = true;
      sortBtn.setAttribute("aria-expanded", "false");
      grid._vpGrid = null;
      grid.textContent = "";
      showGridSkeleton(grid);
      loadMedia();
    });
  });

  let searchDebounce = null;
  searchInput.addEventListener("input", function () {
    state.query = searchInput.value.trim();
    searchClear.hidden = !state.query;
    if (searchDebounce) clearTimeout(searchDebounce);
    searchDebounce = setTimeout(function () {
      if (state.view !== "library") switchView("library");
      else loadMedia();
    }, 180);
  });

  searchClear.addEventListener("click", function () {
    searchInput.value = "";
    state.query = "";
    searchClear.hidden = true;
    loadMedia();
  });

  resetFiltersBtn.addEventListener("click", function () {
    state.query = "";
    state.scope = "all";
    state.favoriteOnly = false;
    state.channel = "";
    state.tag = "";
    state.collectionId = "";
    searchInput.value = "";
    searchClear.hidden = true;
    document.querySelectorAll("[data-scope]").forEach(function (b) {
      b.setAttribute("aria-pressed", b.dataset.scope === "all" ? "true" : "false");
    });
    loadMedia();
  });

  collectionBannerClear.addEventListener("click", function () {
    state.collectionId = "";
    loadMedia();
  });

  newCollectionForm.addEventListener("submit", async function (ev) {
    ev.preventDefault();
    const name = newCollectionName.value.trim();
    if (!name) return;
    try {
      await window.VP_API.createCollection(name, "");
      newCollectionName.value = "";
      showToast("컬렉션 '" + name + "'을 만들었어요.");
      await loadCollections();
    } catch (err) {
      showToast("생성 실패: " + err.message);
    }
  });

  clearHistoryBtn.addEventListener("click", async function () {
    const prev = state.history.slice();
    state.history = [];
    historyList.textContent = "";
    historyEmpty.hidden = false;
    try {
      await window.VP_API.clearHistory();
      showToast("시청 기록을 비웠어요.");
    } catch (err) {
      state.history = prev;
      await loadHistory();
      showToast("비우기 실패: " + err.message);
    }
  });

  document.addEventListener("click", function () {
    sortMenu.hidden = true;
    sortBtn.setAttribute("aria-expanded", "false");
    collectionPicker.hidden = true;
  });

  window.addEventListener("hashchange", function () {
    if (!appShell.hidden) applyHashView();
  });

  document.addEventListener("keydown", function (ev) {
    if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
      ev.preventDefault();
      if (!appShell.hidden) searchInput.focus();
    }
  });

  /* ---------- Boot ---------- */
  window.VP_API.setUnauthorizedHandler(function () {
    if (player.isOpen()) player.close();
    showLoginGate();
  });

  try {
    const saved = localStorage.getItem("vp_theme");
    if (saved === "dark" || saved === "light") applyTheme(saved);
  } catch (_err) {}

  if (document.documentElement.dataset.hasSession === "1") {
    window.VP_API.me()
      .then(function (res) {
        window.VP_API.setCsrfToken(res.csrf_token);
        showAppShell(res.user);
        return loadAllData();
      })
      .catch(function () {
        showLoginGate();
      });
  } else {
    showLoginGate();
  }
})();
