/* VaultPlay main controller — auth lifecycle, optimistic updates, navigation. */
(function () {
  "use strict";

  const state = {
    user: null,
    view: "library",
    sort: "newest",
    query: "",
    favoriteOnly: false,
    channel: "",
    tag: "",
    collectionId: "",
    media: [],
    collections: [],
    channels: [],
    tags: [],
    history: [],
    ingestJobs: [],
  };

  const SORT_LABELS = {
    newest: "최신순",
    recent: "최근 시청순",
    duration: "긴 영상순",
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
  const collectionBannerClear = document.getElementById("collectionBannerClear");
  const collectionsGrid = document.getElementById("collectionsGrid");
  const collectionsEmpty = document.getElementById("collectionsEmpty");
  const newCollectionForm = document.getElementById("newCollectionForm");
  const newCollectionName = document.getElementById("newCollectionName");
  const historyList = document.getElementById("historyList");
  const historyEmpty = document.getElementById("historyEmpty");
  const clearHistoryBtn = document.getElementById("clearHistoryBtn");
  const ingestList = document.getElementById("ingestList");
  const ingestEmpty = document.getElementById("ingestEmpty");
  const ingestCount = document.getElementById("ingestCount");
  const scanNowBtn = document.getElementById("scanNowBtn");
  const collectionPicker = document.getElementById("collectionPicker");
  const toastEl = document.getElementById("toast");

  let toastTimer = null;
  function showToast(msg) {
    toastEl.textContent = msg;
    toastEl.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      toastEl.hidden = true;
    }, 2600);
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

  function showLoginGate() {
    state.user = null;
    state.media = [];
    grid.textContent = "";
    collectionsGrid.textContent = "";
    historyList.textContent = "";
    ingestList.textContent = "";
    appShell.hidden = true;
    loginGate.hidden = false;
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
    applyAdminNav();
    applyHashView();
  }

  function applyHashView() {
    const name = (location.hash || "").replace(/^#/, "");
    if (name) switchView(name);
  }

  const player = window.VP_PLAYER.createPlayer({
    onToggleFavorite: function (mediaId, cb) {
      toggleFavoriteOptimistic(mediaId, cb);
    },
    onProgressSaved: function (mediaId, pos) {
      const m = state.media.find(function (x) {
        return x.id === mediaId;
      });
      if (m) m.position_sec = pos;
    },
    onClose: function () {
      // Player feedback (e.g. "재생 속도 1.25x") must not linger over the library.
      hideToast();
      renderCurrentLibrary();
    },
    onToast: showToast,
  });

  function switchView(viewName) {
    if (viewName === "ingest" && !isAdmin()) {
      viewName = "library";
    }
    if (["library", "collections", "history", "ingest"].indexOf(viewName) < 0) {
      viewName = "library";
    }
    state.view = viewName;
    ["library", "collections", "history", "ingest"].forEach(function (v) {
      const sec = document.getElementById("view-" + v);
      if (sec) sec.hidden = v !== viewName;
    });
    document.querySelectorAll("[data-view]").forEach(function (btn) {
      btn.setAttribute("aria-pressed", btn.dataset.view === viewName ? "true" : "false");
    });
    if (viewName === "collections") loadCollections();
    if (viewName === "history") loadHistory();
    if (viewName === "ingest") loadIngestJobs();
  }

  function renderCurrentLibrary() {
    window.VP_VIEWS.renderFilters(filterRow, state, {
      onSelectFilter: function (chip) {
        state.favoriteOnly = chip.type === "favorite";
        state.channel = chip.type === "channel" ? chip.value : "";
        state.tag = chip.type === "tag" ? chip.value : "";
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
      onPlay: function (idx) {
        player.open(state.media, idx);
      },
      onToggleFavorite: function (mediaId) {
        toggleFavoriteOptimistic(mediaId);
      },
      onOpenCollectionPicker: function (item, anchorBtn) {
        openCollectionPicker(item, anchorBtn);
      },
    });

    libraryEmpty.hidden = state.media.length > 0;
    librarySub.textContent =
      "암호화된 영상 " + state.media.length + "개 · LFMEv2 스트리밍 재생";
  }

  async function toggleFavoriteOptimistic(mediaId, onDone) {
    const item = state.media.find(function (m) {
      return m.id === mediaId;
    });
    if (!item) return;
    const prev = Boolean(item.favorite);
    const next = !prev;
    // Optimistic UI update
    item.favorite = next;
    renderCurrentLibrary();
    if (typeof onDone === "function") onDone(next);

    try {
      await window.VP_API.patchMedia(mediaId, { favorite: next });
      showToast(next ? "즐겨찾기에 추가했어요." : "즐겨찾기를 해제했어요.");
    } catch (err) {
      // Roll back cleanly on failure
      item.favorite = prev;
      renderCurrentLibrary();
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
            ? prevIds.filter(function (id) {
                return id !== col.id;
              })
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

  async function loadMedia() {
    const res = await window.VP_API.listMedia({
      q: state.query,
      channel: state.channel,
      tag: state.tag,
      collection_id: state.collectionId,
      favorite: state.favoriteOnly ? "true" : "",
      sort: state.sort,
    });
    state.media = res.items || [];
    renderCurrentLibrary();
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
        loadMedia();
      },
      onDeleteCollection: async function (col) {
        const prev = state.collections.slice();
        state.collections = prev.filter(function (c) {
          return c.id !== col.id;
        });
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
        const idx = state.media.findIndex(function (m) {
          return m.id === mediaId;
        });
        if (idx >= 0) {
          player.open(state.media, idx);
        }
      },
    });
    historyEmpty.hidden = state.history.length > 0;
  }

  async function loadIngestJobs() {
    if (!isAdmin()) return;
    const res = await window.VP_API.listIngestJobs();
    state.ingestJobs = res.items || [];
    const active = state.ingestJobs.filter(function (j) {
      return j.status === "pending" || j.status === "processing" || j.status === "failed";
    }).length;
    ingestCount.textContent = String(active || state.ingestJobs.length);
    window.VP_VIEWS.renderIngestJobs(ingestList, state.ingestJobs, {
      onRetryJob: async function (jobId) {
        try {
          await window.VP_API.retryIngestJob(jobId);
          showToast("재시도를 요청했어요.");
          await Promise.all([loadIngestJobs(), loadMetaFilters(), loadMedia()]);
        } catch (err) {
          showToast("재시도 실패: " + err.message);
        }
      },
    });
    ingestEmpty.hidden = state.ingestJobs.length > 0;
  }

  async function loadAllData() {
    await Promise.all([loadMetaFilters(), loadCollections(), loadIngestJobs()]);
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

  document.querySelectorAll("[data-density]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const d = btn.dataset.density;
      grid.dataset.density = d;
      document.querySelectorAll("[data-density]").forEach(function (b) {
        b.setAttribute("aria-pressed", b.dataset.density === d ? "true" : "false");
      });
    });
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
      loadMedia();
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
    state.favoriteOnly = false;
    state.channel = "";
    state.tag = "";
    state.collectionId = "";
    searchInput.value = "";
    searchClear.hidden = true;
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

  scanNowBtn.addEventListener("click", async function () {
    try {
      const res = await window.VP_API.triggerScan();
      const n = (res.ingested_ids || []).length;
      showToast(n > 0 ? n + "개 영상을 암호화했어요." : "새로 처리할 완료 영상이 없어요.");
      await Promise.all([loadIngestJobs(), loadMetaFilters(), loadMedia()]);
    } catch (err) {
      showToast("스캔 실패: " + err.message);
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
