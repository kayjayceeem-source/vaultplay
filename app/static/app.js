/* VaultPlay v0.2.3 Persistent App Shell, LF Color Themes, Optimistic UI & View Coordinator. */
(function () {
  "use strict";

  var loginView = document.getElementById("loginView");
  var loginForm = document.getElementById("loginForm");
  var loginUsername = document.getElementById("loginUsername");
  var loginPassword = document.getElementById("loginPassword");
  var loginError = document.getElementById("loginError");
  var appShell = document.getElementById("appShell");

  var sidebarEl = document.getElementById("sidebar");
  var sidebarResizeHandle = document.getElementById("sidebarResizeHandle");
  var dropOverlay = document.getElementById("dropOverlay");
  var sidebarCollapseBtn = document.getElementById("sidebarCollapseBtn");
  var mobileMenuBtn = document.getElementById("mobileMenuBtn");
  var sidebarBackdrop = document.getElementById("sidebarBackdrop");
  var themePickerBtn = document.getElementById("themePickerBtn");
  var themePopover = document.getElementById("themePopover");
  var logoutBtn = document.getElementById("logoutBtn");

  var searchInput = document.getElementById("searchInput");
  var searchClearBtn = document.getElementById("searchClearBtn");
  var sortSelect = document.getElementById("sortSelect");
  var uploadBtn = document.getElementById("uploadBtn");
  var uploadFileInput = document.getElementById("uploadFileInput");

  var viewTitle = document.getElementById("viewTitle");
  var viewCount = document.getElementById("viewCount");
  var collectionBackBtn = document.getElementById("collectionBackBtn");
  var newCollectionBtn = document.getElementById("newCollectionBtn");
  var emptyTrashBtn = document.getElementById("emptyTrashBtn");
  var jobsRetryAllBtn = document.getElementById("jobsRetryAllBtn");

  var filterBar = document.getElementById("filterBar");
  var keywordChips = document.getElementById("keywordChips");

  var libraryView = document.getElementById("libraryView");
  var mediaGrid = document.getElementById("mediaGrid");
  var libraryEmpty = document.getElementById("libraryEmpty");

  var collectionsView = document.getElementById("collectionsView");
  var collectionsGrid = document.getElementById("collectionsGrid");
  var collectionMediaGrid = document.getElementById("collectionMediaGrid");
  var framesGalleryGrid = document.getElementById("framesGalleryGrid");
  var collectionsEmpty = document.getElementById("collectionsEmpty");

  var jobsView = document.getElementById("jobsView");
  var trashView = document.getElementById("trashView");
  var trashGrid = document.getElementById("trashGrid");
  var trashEmpty = document.getElementById("trashEmpty");

  var bulkBar = document.getElementById("bulkBar");
  var bulkCount = document.getElementById("bulkCount");
  var bulkCollectionBtn = document.getElementById("bulkCollectionBtn");
  var bulkDownloadBtn = document.getElementById("bulkDownloadBtn");
  var bulkTrashBtn = document.getElementById("bulkTrashBtn");
  var bulkClearBtn = document.getElementById("bulkClearBtn");

  var modalLayer = document.getElementById("modalLayer");
  var modalCard = document.getElementById("modalCard");
  var toastStack = document.getElementById("toastStack");

  // App state
  var state = {
    view: "library", // library | edited | collections | jobs | trash
    filterKind: "all",
    filters: { kinds: [], orientations: [], qualities: [], states: [], sort: "newest" },
    keywordQuery: "",
    search: "",
    sort: "newest",
    items: [],
    trashItems: [],
    collections: [],
    activeCollection: null, // null | { id, name } | "__frames__"
    frames: [],
    user: null,
    minimizedEdits: [],
    editDrafts: [],
    editJobs: [],
    selectedIds: new Set(),
    lastSelectedIdx: -1,
  };

  // ===== TOASTS =====
  function showToast(text, isError) {
    var el = document.createElement("div");
    el.className = "toast" + (isError ? " error" : "");
    el.textContent = text;
    toastStack.appendChild(el);
    setTimeout(function () { el.remove(); }, isError ? 3600 : 2400);
  }

  function showCaptureToast(text, thumbUrl) {
    var el = document.createElement("div");
    el.className = "toast";
    if (thumbUrl) {
      var img = document.createElement("img");
      img.className = "toast-thumb";
      img.src = thumbUrl;
      img.alt = "";
      el.appendChild(img);
    }
    var span = document.createElement("span");
    span.textContent = text;
    el.appendChild(span);
    toastStack.appendChild(el);
    setTimeout(function () { el.remove(); }, 2800);
  }

  // ===== THEME & LF 10 COLOR ACCENTS =====
  function syncThemeUi() {
    var mode = document.documentElement.getAttribute("data-theme") || "light";
    var accent = document.documentElement.getAttribute("data-accent") || "blue";
    document.querySelectorAll("[data-theme-mode]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-theme-mode") === mode);
    });
    document.querySelectorAll("[data-accent-pick]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-accent-pick") === accent);
    });
  }

  function setThemeMode(mode) {
    document.documentElement.setAttribute("data-theme", mode);
    try { localStorage.setItem("vp_theme", mode); } catch (_e) {}
    syncThemeUi();
  }

  function setAccent(accent) {
    document.documentElement.setAttribute("data-accent", accent);
    try { localStorage.setItem("vp_accent", accent); } catch (_e) {}
    syncThemeUi();
  }

  // v0.2.5: the card sits inside a full-screen .popover-layer, and the shared
  // ".popover-layer .vp-popover" rule makes it position:relative, so the old
  // fixed left/bottom never applied and it rendered at the top-left. Anchor it
  // to the right of the sidebar "테마" button, bottoms aligned, clamped inside
  // the viewport.
  var THEME_POP_GAP = 8;
  var THEME_POP_MARGIN = 12;

  function positionThemePopover() {
    if (!themePopover || themePopover.hidden || !themePickerBtn) return;
    var card = themePopover.querySelector(".theme-popover-card");
    if (!card) return;
    var btn = themePickerBtn.getBoundingClientRect();
    var vw = window.innerWidth;
    var vh = window.innerHeight;
    var popW = card.offsetWidth;
    var popH = card.offsetHeight;
    var left = btn.right + THEME_POP_GAP;
    if (left + popW > vw - THEME_POP_MARGIN) {
      // Not enough room on the right (narrow screens): open above the button.
      left = Math.max(THEME_POP_MARGIN, Math.min(btn.left, vw - popW - THEME_POP_MARGIN));
    }
    var top = btn.bottom - popH;
    if (left < btn.right + THEME_POP_GAP && left + popW > btn.left && top > btn.top - THEME_POP_GAP - popH) {
      var above = btn.top - THEME_POP_GAP - popH;
      if (above >= THEME_POP_MARGIN) top = above;
    }
    top = Math.max(THEME_POP_MARGIN, Math.min(top, vh - popH - THEME_POP_MARGIN));
    left = Math.max(THEME_POP_MARGIN, Math.min(left, vw - popW - THEME_POP_MARGIN));
    card.style.left = Math.round(left) + "px";
    card.style.top = Math.round(top) + "px";
  }

  if (themePickerBtn) {
    themePickerBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      themePopover.hidden = !themePopover.hidden;
      syncThemeUi();
      positionThemePopover();
    });
  }
  window.addEventListener("resize", positionThemePopover);
  if (themePopover) {
    themePopover.addEventListener("click", function (e) {
      if (e.target === themePopover) themePopover.hidden = true;
    });
  }
  document.querySelectorAll("[data-theme-mode]").forEach(function (btn) {
    btn.addEventListener("click", function () { setThemeMode(btn.getAttribute("data-theme-mode")); });
  });
  document.querySelectorAll("[data-accent-pick]").forEach(function (btn) {
    btn.addEventListener("click", function () { setAccent(btn.getAttribute("data-accent-pick")); });
  });

  // ===== SIDEBAR COLLAPSE, DRAG RESIZE & MOBILE DRAWER =====
  var DEFAULT_SIDEBAR_W = 232;
  var MIN_SIDEBAR_W = 190;
  var MAX_SIDEBAR_W = 380;

  function sidebarWidthKey() {
    var uid = state.user && state.user.id !== undefined ? String(state.user.id) : "";
    return uid ? ("vp_sidebar_w_v1:" + uid) : "";
  }

  function applySidebarWidth(px, persist) {
    var w = Math.round(Math.max(MIN_SIDEBAR_W, Math.min(MAX_SIDEBAR_W, px)));
    document.documentElement.style.setProperty("--sidebar-w", w + "px");
    if (persist) {
      var k = sidebarWidthKey();
      if (k) { try { localStorage.setItem(k, String(w)); } catch (_e) {} }
    }
    if (window.VP_GALLERY_ZOOM && window.VP_GALLERY_ZOOM.scheduleLayoutAll) {
      window.VP_GALLERY_ZOOM.scheduleLayoutAll();
    }
  }

  function initSidebar() {
    var collapsed = false;
    try { collapsed = localStorage.getItem("vp_sidebar_collapsed") === "1"; } catch (_e) {}
    appShell.classList.toggle("sidebar-collapsed", collapsed);
    document.documentElement.classList.remove("sidebar-collapsed-init");
    var k = sidebarWidthKey();
    var savedW = DEFAULT_SIDEBAR_W;
    if (k) {
      try {
        var parsed = parseFloat(localStorage.getItem(k) || "");
        if (isFinite(parsed)) savedW = parsed;
      } catch (_e) {}
    }
    applySidebarWidth(savedW, false);
  }

  if (sidebarResizeHandle && sidebarEl) {
    var sbDrag = null;
    var sbRaf = 0;
    sidebarResizeHandle.addEventListener("pointerdown", function (ev) {
      if (window.innerWidth <= 860 || appShell.classList.contains("sidebar-collapsed")) return;
      ev.preventDefault();
      sbDrag = { startX: ev.clientX, startW: sidebarEl.getBoundingClientRect().width, curW: sidebarEl.getBoundingClientRect().width };
      sidebarResizeHandle.classList.add("dragging");
      document.body.classList.add("sidebar-resizing");
      sidebarResizeHandle.setPointerCapture(ev.pointerId);
    });
    sidebarResizeHandle.addEventListener("pointermove", function (ev) {
      if (!sbDrag) return;
      sbDrag.curW = sbDrag.startW + (ev.clientX - sbDrag.startX);
      if (sbRaf) return;
      sbRaf = requestAnimationFrame(function () {
        sbRaf = 0;
        if (sbDrag) applySidebarWidth(sbDrag.curW, false);
      });
    });
    function endSidebarDrag() {
      if (!sbDrag) return;
      applySidebarWidth(sbDrag.curW, true);
      sbDrag = null;
      sidebarResizeHandle.classList.remove("dragging");
      document.body.classList.remove("sidebar-resizing");
    }
    sidebarResizeHandle.addEventListener("pointerup", endSidebarDrag);
    sidebarResizeHandle.addEventListener("pointercancel", endSidebarDrag);
    sidebarResizeHandle.addEventListener("dblclick", function () {
      applySidebarWidth(DEFAULT_SIDEBAR_W, true);
    });
  }

  if (sidebarCollapseBtn) {
    sidebarCollapseBtn.addEventListener("click", function () {
      if (window.innerWidth <= 860) {
        closeMobileSidebar();
        return;
      }
      var next = !appShell.classList.contains("sidebar-collapsed");
      appShell.classList.toggle("sidebar-collapsed", next);
      try { localStorage.setItem("vp_sidebar_collapsed", next ? "1" : "0"); } catch (_e) {}
      if (window.VP_GALLERY_ZOOM) setTimeout(window.VP_GALLERY_ZOOM.layoutAll, 220);
    });
  }

  function openMobileSidebar() {
    appShell.classList.add("mobile-sidebar-open");
    sidebarBackdrop.hidden = false;
  }
  function closeMobileSidebar() {
    appShell.classList.remove("mobile-sidebar-open");
    sidebarBackdrop.hidden = true;
  }
  if (mobileMenuBtn) mobileMenuBtn.addEventListener("click", openMobileSidebar);
  if (sidebarBackdrop) sidebarBackdrop.addEventListener("click", closeMobileSidebar);

  // ===== CLICK-OUTSIDE MODAL HELPER =====
  function closeModal() {
    modalLayer.hidden = true;
    modalCard.textContent = "";
  }
  if (modalLayer) {
    modalLayer.addEventListener("click", function (e) {
      if (e.target === modalLayer) closeModal();
    });
  }

  // ===== SIDEBAR TASKBAR & MULTI-TOGGLE FILTER DROPDOWN =====
  var taskbar = window.VP_TASKBAR.create({
    onRestore: function (snap) { quickLook.restoreDraft(snap); },
    onRemove: function (mediaId) { quickLook.removeMinimized(mediaId); },
    onOpenJobs: function () { switchView("jobs"); },
  });

  var filterDropdown = window.VP_FILTERS.create({
    onApply: function (f) {
      state.filters = f;
      state.sort = f.sort || "newest";
      if (sortSelect) sortSelect.value = state.sort;
      syncFilterChipStates();
      if (state.view === "library" || state.view === "edited") loadMediaView();
    },
  });

  function openMediaItem(item, opts) {
    var isPhoto = item && (item.media_kind === "photo" || String(item.mime_type || "").indexOf("image/") === 0);
    if (isPhoto && quickLook.openVaultPhoto) {
      quickLook.openVaultPhoto(item, opts || {});
    } else {
      quickLook.openVideo(item, opts || {});
    }
  }

  // ===== JOBS & QUICK LOOK INSTANCES =====
  var jobsMgr = window.VP_JOBS.create({
    onJobsChanged: function (items) {
      taskbar.setActiveJobs(items);
    },
    onUploadItem: function (upItem) {
      taskbar.upsertUploadItem(upItem);
    },
    onUploadsCleared: function () {
      taskbar.clearUploads();
    },
    onCountChange: function (cnt) {
      if (state.view === "jobs") viewCount.textContent = cnt + "건";
    },
    onJobDone: function () {
      showToast("편집 작업이 완료되었습니다");
      if (state.view === "library" || state.view === "edited") loadMediaView();
    },
    onUploadDone: function () {
      showToast("업로드가 완료되었습니다");
      loadKeywords();
      if (state.view === "library") loadMediaView();
    },
    onOpenMedia: function (mediaId) {
      window.VP_API.getMedia(mediaId).then(function (m) { openMediaItem(m); }).catch(function () {});
    },
    onRestoreDraft: function (draft) {
      jobsMgr.removeDraft(draft.mediaId);
      quickLook.restoreDraft(draft);
    },
    onSwitchToJobs: function () { switchView("jobs"); },
    onError: function (msg) { showToast(msg, true); },
  });

  var quickLook = window.VP_QUICKLOOK.create({
    onToast: showToast,
    onMinimizedChanged: function (list) {
      state.minimizedEdits = list || [];
      taskbar.setMinimizedEdits(state.minimizedEdits);
    },
    onCaptureToast: showCaptureToast,
    onEditSubmitted: function (job) { jobsMgr.onJobCreated(job); },
    onOverflowDraft: function (snap) { jobsMgr.addDraft(snap); },
    onClearDraft: function (mediaId) { jobsMgr.removeDraft(mediaId); },
    onOpenMediaById: function (mediaId) {
      window.VP_API.getMedia(mediaId).then(function (m) { openMediaItem(m); }).catch(function () {});
    },
    onMediaMutated: function () {
      if (state.view === "library" || state.view === "edited") loadMediaView();
    },
    onFramesChanged: function () {
      if (state.view === "collections" && state.activeCollection === "__frames__") openFramesCollection();
    },
    onEditMeta: openMetaModal,
    onPickCollections: openCollectionPickerModal,
    onTrashMedia: optimisticTrashMedia,
  });

  // ===== MULTI-SELECT (Shift+Click range select) =====
  function syncBulkBar() {
    var cnt = state.selectedIds.size;
    appShell.classList.toggle("selection-mode", cnt > 0);
    bulkBar.hidden = cnt === 0;
    if (cnt > 0) bulkCount.textContent = cnt + "개 선택";
    document.querySelectorAll(".media-card").forEach(function (card) {
      card.classList.toggle("selected", state.selectedIds.has(card.getAttribute("data-media-id")));
    });
  }

  function clearSelection() {
    state.selectedIds.clear();
    state.lastSelectedIdx = -1;
    syncBulkBar();
  }

  function toggleSelect(mediaId, idx, shiftKey) {
    if (shiftKey && state.lastSelectedIdx >= 0 && state.items.length > 0) {
      var lo = Math.min(state.lastSelectedIdx, idx);
      var hi = Math.max(state.lastSelectedIdx, idx);
      for (var i = lo; i <= hi; i++) {
        if (state.items[i]) state.selectedIds.add(state.items[i].id);
      }
    } else {
      if (state.selectedIds.has(mediaId)) state.selectedIds.delete(mediaId);
      else state.selectedIds.add(mediaId);
      state.lastSelectedIdx = idx;
    }
    syncBulkBar();
  }

  if (bulkClearBtn) bulkClearBtn.addEventListener("click", clearSelection);
  if (bulkCollectionBtn) bulkCollectionBtn.addEventListener("click", function () {
    openCollectionPickerModal(Array.from(state.selectedIds));
  });
  if (bulkDownloadBtn) bulkDownloadBtn.addEventListener("click", function () {
    var ids = Array.from(state.selectedIds);
    if (!ids.length) return;
    window.VP_API.downloadZip(ids).catch(function (err) { showToast(err.message || "다운로드 실패", true); });
  });
  if (bulkTrashBtn) bulkTrashBtn.addEventListener("click", function () {
    var ids = Array.from(state.selectedIds);
    clearSelection();
    ids.forEach(function (id) {
      var found = state.items.find(function (m) { return m.id === id; });
      if (found) optimisticTrashMedia(found);
    });
  });

  // ===== OPTIMISTIC UI MUTATIONS (instant UI update + clean rollback on server error!) =====
  function optimisticToggleFavorite(item) {
    var prev = !!item.favorite;
    item.favorite = !prev;
    renderCurrentMediaGrid();
    window.VP_API.patchMedia(item.id, { favorite: item.favorite }).catch(function (err) {
      item.favorite = prev;
      renderCurrentMediaGrid();
      showToast(err.message || "즐겨찾기 변경 실패", true);
    });
  }

  function optimisticTrashMedia(item) {
    var prevItems = state.items.slice();
    state.items = state.items.filter(function (m) { return m.id !== item.id; });
    renderCurrentMediaGrid();
    showToast("휴지통으로 이동했습니다");
    window.VP_API.deleteMedia(item.id, false).catch(function (err) {
      state.items = prevItems;
      renderCurrentMediaGrid();
      showToast(err.message || "휴지통 이동 실패", true);
    });
  }

  function optimisticRestoreMedia(item) {
    var prevTrash = state.trashItems.slice();
    state.trashItems = state.trashItems.filter(function (m) { return m.id !== item.id; });
    renderTrashGrid();
    showToast("복원했습니다");
    window.VP_API.restoreMedia(item.id).catch(function (err) {
      state.trashItems = prevTrash;
      renderTrashGrid();
      showToast(err.message || "복원 실패", true);
    });
  }

  function optimisticPermanentDelete(item) {
    var prevTrash = state.trashItems.slice();
    state.trashItems = state.trashItems.filter(function (m) { return m.id !== item.id; });
    renderTrashGrid();
    window.VP_API.deleteMedia(item.id, true).catch(function (err) {
      state.trashItems = prevTrash;
      renderTrashGrid();
      showToast(err.message || "영구 삭제 실패", true);
    });
  }

  function openMetaModal(media) {
    modalCard.textContent = "";
    var h = document.createElement("h2");
    h.className = "modal-title";
    h.textContent = "영상 정보 수정";
    modalCard.appendChild(h);

    var form = document.createElement("form");
    form.className = "login-form";
    form.innerHTML =
      '<label class="field"><span>제목</span><input id="metaTitleIn" type="text" required maxlength="240" /></label>' +
      '<label class="field"><span>태그 (쉼표 구분)</span><input id="metaTagsIn" type="text" placeholder="예: 브이로그, 여행" /></label>' +
      '<div class="modal-actions"><button type="submit" class="btn-accent compact">저장</button></div>';
    modalCard.appendChild(form);
    var titleIn = form.querySelector("#metaTitleIn");
    var tagsIn = form.querySelector("#metaTagsIn");
    titleIn.value = media.title || "";
    tagsIn.value = (media.tags || []).join(", ");

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var nextTitle = titleIn.value.trim();
      if (!nextTitle) return;
      var nextTags = tagsIn.value.split(",").map(function (s) { return s.trim(); }).filter(Boolean);
      var prevTitle = media.title;
      var prevTags = (media.tags || []).slice();
      media.title = nextTitle;
      media.tags = nextTags;
      renderCurrentMediaGrid();
      closeModal();
      window.VP_API.patchMedia(media.id, { title: nextTitle, tags: nextTags }).then(function () {
        loadKeywords();
      }).catch(function (err) {
        media.title = prevTitle;
        media.tags = prevTags;
        renderCurrentMediaGrid();
        showToast(err.message || "정보 수정 실패", true);
      });
    });

    modalLayer.hidden = false;
    titleIn.focus();
  }

  function openCollectionPickerModal(mediaIds) {
    if (!mediaIds || !mediaIds.length) return;
    window.VP_API.listCollections().then(function (res) {
      var cols = res.items || [];
      modalCard.textContent = "";
      var h = document.createElement("h2");
      h.className = "modal-title";
      h.textContent = "컬렉션에 추가";
      modalCard.appendChild(h);

      var list = document.createElement("div");
      list.className = "col-pick-list";
      if (!cols.length) {
        var empty = document.createElement("p");
        empty.className = "empty-sub";
        empty.textContent = "생성된 컬렉션이 없습니다.";
        list.appendChild(empty);
      }
      cols.forEach(function (col) {
        var row = document.createElement("button");
        row.type = "button";
        row.className = "col-pick-row";
        row.textContent = col.name;
        row.addEventListener("click", function () {
          closeModal();
          Promise.all(mediaIds.map(function (mid) {
            return window.VP_API.addToCollection(col.id, mid);
          })).then(function () {
            showToast("'" + col.name + "'에 추가했습니다");
          }).catch(function (err) {
            showToast(err.message || "컬렉션 추가 실패", true);
          });
        });
        list.appendChild(row);
      });
      modalCard.appendChild(list);
      modalLayer.hidden = false;
    }).catch(function () {});
  }

  function openNewCollectionModal() {
    modalCard.textContent = "";
    var h = document.createElement("h2");
    h.className = "modal-title";
    h.textContent = "새 컬렉션";
    modalCard.appendChild(h);

    var form = document.createElement("form");
    form.className = "login-form";
    form.innerHTML =
      '<label class="field"><span>컬렉션 이름</span><input id="newColNameIn" type="text" required maxlength="80" placeholder="예: 하이라이트" /></label>' +
      '<div class="modal-actions"><button type="submit" class="btn-accent compact">만들기</button></div>';
    modalCard.appendChild(form);
    var nameIn = form.querySelector("#newColNameIn");

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var name = nameIn.value.trim();
      if (!name) return;
      closeModal();
      window.VP_API.createCollection(name).then(function () {
        showToast("컬렉션을 만들었습니다");
        loadCollectionsView();
      }).catch(function (err) {
        showToast(err.message || "컬렉션 생성 실패", true);
      });
    });

    modalLayer.hidden = false;
    nameIn.focus();
  }

  // ===== DATA LOADERS & PERSISTENT SHELL TAB ROUTING =====
  function loadKeywords() {
    return window.VP_API.listKeywords(24).then(function (res) {
      keywordChips.textContent = "";
      (res.items || []).forEach(function (kw) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "chip" + (state.keywordQuery === kw.query ? " active" : "");
        btn.setAttribute("data-keyword", kw.query);
        // ZERO numeric count badges on filter chips!
        btn.textContent = kw.label;
        btn.addEventListener("click", function () {
          state.keywordQuery = state.keywordQuery === kw.query ? "" : kw.query;
          syncFilterChipStates();
          loadMediaView();
        });
        keywordChips.appendChild(btn);
      });
    }).catch(function () {});
  }

  function syncFilterChipStates() {
    var fltCount = filterDropdown ? filterDropdown.getActiveCount() : 0;
    document.querySelectorAll("[data-filter-kind]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-filter-kind") === "all" && fltCount === 0 && !state.keywordQuery);
    });
    keywordChips.querySelectorAll("[data-keyword]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-keyword") === state.keywordQuery);
    });
  }

  function renderCurrentMediaGrid() {
    var grid = state.view === "collections" ? collectionMediaGrid : mediaGrid;
    var empty = state.view === "collections" ? collectionsEmpty : libraryEmpty;
    viewCount.textContent = state.items.length + "개";
    if (empty) empty.hidden = state.items.length > 0;
    window.VP_VIEWS.renderMediaGrid(grid, state.items, {
      selectedIds: state.selectedIds,
      onToggleSelect: toggleSelect,
      onOpenMedia: function (item) { openMediaItem(item); },
      onOpenEdit: function (item) { openMediaItem(item, { enterEdit: true }); },
      onToggleFavorite: optimisticToggleFavorite,
    });
  }

  // Monotonic sequence + AbortController: a newer list request cancels the previous
  // one, and a slow stale response can never overwrite the latest list.
  var mediaLoadSeq = 0;
  var mediaLoadAbort = null;

  function cancelMediaLoad() {
    mediaLoadSeq++;
    if (mediaLoadAbort) {
      mediaLoadAbort.abort();
      mediaLoadAbort = null;
    }
  }

  function loadMediaView() {
    var f = state.filters || {};
    var params = {
      sort: state.sort || f.sort || "newest",
      filter: state.view === "edited" ? "edited" : "all",
    };
    if (f.kinds && f.kinds.length) params.kinds = f.kinds.join(",");
    if (f.orientations && f.orientations.length) params.orientations = f.orientations.join(",");
    if (f.qualities && f.qualities.length) params.qualities = f.qualities.join(",");
    if (f.states && f.states.length) params.states = f.states.join(",");
    var q = [state.search, state.keywordQuery].filter(Boolean).join(" ").trim();
    if (q) params.q = q;

    cancelMediaLoad();
    var seq = mediaLoadSeq;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    mediaLoadAbort = controller;

    return window.VP_API.listMedia(params, controller ? { signal: controller.signal } : undefined).then(function (res) {
      if (seq !== mediaLoadSeq) return;
      state.items = res.items || [];
      renderCurrentMediaGrid();
    }).catch(function (err) {
      if (seq !== mediaLoadSeq || (err && err.name === "AbortError")) return;
      showToast(err.message || "목록을 불러오지 못했습니다", true);
    });
  }

  function loadCollectionsView() {
    state.activeCollection = null;
    collectionBackBtn.hidden = true;
    newCollectionBtn.hidden = false;
    viewTitle.textContent = "컬렉션";
    collectionsGrid.hidden = false;
    collectionMediaGrid.hidden = true;
    framesGalleryGrid.hidden = true;
    collectionsEmpty.hidden = true;

    Promise.all([
      window.VP_API.listCollections(),
      window.VP_API.listAllFrames().catch(function () { return { items: [] }; }),
    ]).then(function (results) {
      state.collections = results[0].items || [];
      state.frames = results[1].items || [];
      viewCount.textContent = (state.collections.length + 1) + "개";
      window.VP_VIEWS.renderCollectionsGrid(collectionsGrid, state.collections, state.frames, {
        onOpenFramesCollection: openFramesCollection,
        onOpenCollection: openCollectionDetail,
        onDeleteCollection: function (col) {
          var prev = state.collections.slice();
          state.collections = state.collections.filter(function (c) { return c.id !== col.id; });
          window.VP_VIEWS.renderCollectionsGrid(collectionsGrid, state.collections, state.frames, {
            onOpenFramesCollection: openFramesCollection,
            onOpenCollection: openCollectionDetail,
            onDeleteCollection: function () {},
          });
          window.VP_API.deleteCollection(col.id).then(loadCollectionsView).catch(function (err) {
            state.collections = prev;
            loadCollectionsView();
            showToast(err.message || "컬렉션 삭제 실패", true);
          });
        },
      });
    }).catch(function () {});
  }

  function openFramesCollection() {
    state.activeCollection = "__frames__";
    collectionBackBtn.hidden = false;
    newCollectionBtn.hidden = true;
    viewTitle.textContent = "추출한 프레임";
    collectionsGrid.hidden = true;
    collectionMediaGrid.hidden = true;
    framesGalleryGrid.hidden = false;

    window.VP_API.listAllFrames().then(function (res) {
      state.frames = res.items || [];
      viewCount.textContent = state.frames.length + "장";
      collectionsEmpty.hidden = state.frames.length > 0;
      window.VP_VIEWS.renderFramesGallery(framesGalleryGrid, state.frames, {
        onOpenFrame: function (frames, idx) {
          quickLook.openPhoto(frames.map(function (f) {
            return { url: f.url || f.image_url, title: f.media_title || "프레임", at_sec: f.at_sec, id: f.id, media_id: f.media_id };
          }), idx);
        },
      });
    }).catch(function () {});
  }

  function openCollectionDetail(col) {
    state.activeCollection = col;
    collectionBackBtn.hidden = false;
    newCollectionBtn.hidden = true;
    viewTitle.textContent = col.name;
    collectionsGrid.hidden = true;
    framesGalleryGrid.hidden = true;
    collectionMediaGrid.hidden = false;

    window.VP_API.listMedia({ collection_id: col.id, sort: state.sort }).then(function (res) {
      state.items = res.items || [];
      renderCurrentMediaGrid();
    }).catch(function () {});
  }

  function renderTrashGrid() {
    viewCount.textContent = state.trashItems.length + "개";
    trashEmpty.hidden = state.trashItems.length > 0;
    emptyTrashBtn.hidden = state.trashItems.length === 0;
    window.VP_VIEWS.renderMediaGrid(trashGrid, state.trashItems, {
      isTrash: true,
      onRestore: optimisticRestoreMedia,
      onPermanentDelete: optimisticPermanentDelete,
    });
  }

  function loadTrashView() {
    window.VP_API.listMedia({ trashed: true, sort: "newest" }).then(function (res) {
      state.trashItems = res.items || [];
      renderTrashGrid();
    }).catch(function () {});
  }

  function switchView(nextView) {
    state.view = nextView;
    if (window.VP_VIEWS.clearHoverPreviews) window.VP_VIEWS.clearHoverPreviews();
    if (nextView !== "library" && nextView !== "edited") cancelMediaLoad();
    clearSelection();
    closeMobileSidebar();

    document.querySelectorAll(".sidebar-nav .nav-item").forEach(function (btn) {
      var isAct = btn.getAttribute("data-view") === nextView;
      btn.classList.toggle("active", isAct);
      if (isAct) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });

    libraryView.hidden = !(nextView === "library" || nextView === "edited");
    collectionsView.hidden = nextView !== "collections";
    jobsView.hidden = nextView !== "jobs";
    trashView.hidden = nextView !== "trash";
    filterBar.hidden = !(nextView === "library" || nextView === "edited");

    collectionBackBtn.hidden = true;
    newCollectionBtn.hidden = nextView !== "collections";
    emptyTrashBtn.hidden = nextView !== "trash";
    jobsRetryAllBtn.hidden = true;

    if (nextView === "library") {
      viewTitle.textContent = "보관함";
      loadMediaView();
    } else if (nextView === "edited") {
      viewTitle.textContent = "편집본";
      loadMediaView();
    } else if (nextView === "collections") {
      loadCollectionsView();
    } else if (nextView === "jobs") {
      viewTitle.textContent = "작업";
      jobsMgr.syncEditJobs();
      jobsMgr.renderView();
    } else if (nextView === "trash") {
      viewTitle.textContent = "휴지통";
      loadTrashView();
    }
  }

  // ===== UI EVENT BINDINGS =====
  document.querySelectorAll(".sidebar-nav .nav-item").forEach(function (btn) {
    btn.addEventListener("click", function () {
      switchView(btn.getAttribute("data-view"));
    });
  });

  document.querySelectorAll("[data-filter-kind]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      state.filterKind = "all";
      state.keywordQuery = "";
      state.sort = "newest";
      if (sortSelect) sortSelect.value = "newest";
      if (filterDropdown) filterDropdown.reset(false);
      state.filters = window.VP_FILTERS.emptyState();
      syncFilterChipStates();
      loadMediaView();
    });
  });

  var searchTimer = 0;
  if (searchInput) {
    searchInput.addEventListener("input", function () {
      state.search = searchInput.value.trim();
      searchClearBtn.hidden = !state.search;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(function () {
        if (state.view === "library" || state.view === "edited") loadMediaView();
      }, 180);
    });
  }
  if (searchClearBtn) {
    searchClearBtn.addEventListener("click", function () {
      searchInput.value = "";
      state.search = "";
      searchClearBtn.hidden = true;
      loadMediaView();
    });
  }
  if (sortSelect) {
    sortSelect.addEventListener("change", function () {
      state.sort = sortSelect.value;
      if (filterDropdown) filterDropdown.setSort(state.sort);
      state.filters.sort = state.sort;
      if (state.view === "library" || state.view === "edited") loadMediaView();
      else if (state.view === "collections" && state.activeCollection && state.activeCollection !== "__frames__") {
        openCollectionDetail(state.activeCollection);
      }
    });
  }
  if (collectionBackBtn) collectionBackBtn.addEventListener("click", loadCollectionsView);
  if (newCollectionBtn) newCollectionBtn.addEventListener("click", openNewCollectionModal);
  if (emptyTrashBtn) {
    emptyTrashBtn.addEventListener("click", function () {
      var prev = state.trashItems.slice();
      state.trashItems = [];
      renderTrashGrid();
      window.VP_API.emptyTrash().then(function () {
        showToast("휴지통을 비웠습니다");
      }).catch(function (err) {
        state.trashItems = prev;
        renderTrashGrid();
        showToast(err.message || "휴지통 비우기 실패", true);
      });
    });
  }

  function enqueueMediaFiles(fileList) {
    var files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return;
    var rejected = 0;
    files.forEach(function (file) {
      if (window.VP_UI && !window.VP_UI.isSupportedMediaFile(file)) {
        rejected += 1;
        jobsMgr.recordRejectedUpload(file, "미디어 파일이 아닙니다 (영상·사진만 가능)");
      } else {
        jobsMgr.trackUpload(file);
      }
    });
    if (rejected > 0) {
      showToast("영상·사진 파일만 업로드할 수 있습니다.", true);
    }
  }

  if (uploadBtn && uploadFileInput) {
    uploadBtn.addEventListener("click", function () { uploadFileInput.click(); });
    uploadFileInput.addEventListener("change", function () {
      enqueueMediaFiles(uploadFileInput.files);
      uploadFileInput.value = "";
    });
  }

  // ===== WINDOW DRAG-AND-DROP MEDIA UPLOAD (depth counter, ignores internal drags) =====
  (function bindWindowDrop() {
    var dragDepth = 0;
    function isExternalFileDrag(ev) {
      if (appShell.hidden) return false;
      var dt = ev.dataTransfer;
      if (!dt || !dt.types) return false;
      var types = Array.prototype.slice.call(dt.types);
      return types.indexOf("Files") !== -1;
    }
    function hideDrop() {
      dragDepth = 0;
      if (dropOverlay) dropOverlay.hidden = true;
    }
    window.addEventListener("dragenter", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      ev.preventDefault();
      dragDepth += 1;
      if (dropOverlay) dropOverlay.hidden = false;
    });
    window.addEventListener("dragover", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = "copy";
    });
    window.addEventListener("dragleave", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      dragDepth = Math.max(0, dragDepth - 1);
      if (dragDepth === 0 && dropOverlay) dropOverlay.hidden = true;
    });
    window.addEventListener("drop", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      ev.preventDefault();
      hideDrop();
      if (ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files.length) {
        enqueueMediaFiles(ev.dataTransfer.files);
      }
    });
    window.addEventListener("blur", hideDrop);
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && dropOverlay && !dropOverlay.hidden) hideDrop();
    });
  })();

  // ===== AUTH & BOOT =====
  // Wipe every trace of the signed-in user's edit sessions from this browser tab.
  function clearUserScopedState() {
    cancelMediaLoad();
    if (window.VP_VIEWS.clearHoverPreviews) window.VP_VIEWS.clearHoverPreviews();
    quickLook.clearSession();
    jobsMgr.clearSession();
    state.user = null;
    state.items = [];
    state.trashItems = [];
    state.collections = [];
    state.frames = [];
    state.minimizedEdits = [];
    state.editDrafts = [];
    state.editJobs = [];
    clearSelection();
    closeModal();
    taskbar.clear();
    if (filterDropdown) filterDropdown.reset(false);
    state.filters = window.VP_FILTERS.emptyState();
    if (dropOverlay) dropOverlay.hidden = true;
    document.documentElement.style.setProperty("--sidebar-w", DEFAULT_SIDEBAR_W + "px");
  }

  function showLogin() {
    clearUserScopedState();
    appShell.hidden = true;
    loginView.hidden = false;
  }

  function enterApp(user) {
    state.user = user || null;
    var uid = user && user.id !== undefined ? user.id : null;
    jobsMgr.bindUser(uid);
    quickLook.bindUser(uid);
    loginView.hidden = true;
    appShell.hidden = false;
    initSidebar();
    syncThemeUi();
    loadKeywords();
    jobsMgr.syncEditJobs();
    switchView("library");
  }

  window.VP_API.setUnauthorizedHandler(showLogin);

  if (loginForm) {
    loginForm.addEventListener("submit", function (e) {
      e.preventDefault();
      loginError.hidden = true;
      window.VP_API.login(loginUsername.value.trim(), loginPassword.value).then(function (data) {
        if (data && data.csrf_token) window.VP_API.setCsrfToken(data.csrf_token);
        loginPassword.value = "";
        enterApp(data && data.user);
      }).catch(function (err) {
        loginError.textContent = err.message || "로그인에 실패했습니다.";
        loginError.hidden = false;
      });
    });
  }

  if (logoutBtn) {
    logoutBtn.addEventListener("click", function () {
      window.VP_API.logout().finally(showLogin);
    });
  }

  window.VP_API.me().then(function (data) {
    if (data && data.csrf_token) window.VP_API.setCsrfToken(data.csrf_token);
    enterApp(data && data.user);
  }).catch(showLogin);
})();
