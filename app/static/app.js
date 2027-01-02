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
  var dropOverlayTitle = document.getElementById("dropOverlayTitle");
  var sidebarCollections = document.getElementById("sidebarCollections");
  var sidebarCollectionsList = document.getElementById("sidebarCollectionsList");
  var sidebarCollapseBtn = document.getElementById("sidebarCollapseBtn");
  var mobileMenuBtn = document.getElementById("mobileMenuBtn");
  var sidebarBackdrop = document.getElementById("sidebarBackdrop");
  var themePickerBtn = document.getElementById("themePickerBtn");
  var themePopover = document.getElementById("themePopover");
  var logoutBtn = document.getElementById("logoutBtn");

  var searchInput = document.getElementById("searchInput");
  var searchClearBtn = document.getElementById("searchClearBtn");
  var searchCloseBtn = document.getElementById("searchCloseBtn");
  var sortSelect = document.getElementById("sortSelect");
  var uploadBtn = document.getElementById("uploadBtn");
  var uploadFileInput = document.getElementById("uploadFileInput");

  var viewTitle = document.getElementById("viewTitle");
  var renameCollectionBtn = document.getElementById("renameCollectionBtn");
  var viewCount = document.getElementById("viewCount");
  var collectionBackBtn = document.getElementById("collectionBackBtn");
  var newCollectionBtn = document.getElementById("newCollectionBtn");
  var emptyTrashBtn = document.getElementById("emptyTrashBtn");
  var jobsRetryAllBtn = document.getElementById("jobsRetryAllBtn");

  var filterBar = document.getElementById("filterBar");
  var keywordChips = document.getElementById("keywordChips");

  var libraryView = document.getElementById("libraryView");
  var mediaGrid = document.getElementById("mediaGrid");
  var similarResultBanner = document.getElementById("similarResultBanner");
  var similarResultLabel = document.getElementById("similarResultLabel");
  var similarResultClearBtn = document.getElementById("similarResultClearBtn");
  var libraryEmpty = document.getElementById("libraryEmpty");

  var collectionsView = document.getElementById("collectionsView");
  var collectionsGrid = document.getElementById("collectionsGrid");
  var collectionMediaGrid = document.getElementById("collectionMediaGrid");
  var framesGalleryGrid = document.getElementById("framesGalleryGrid");
  var collectionsEmpty = document.getElementById("collectionsEmpty");

  var downloadsView = document.getElementById("downloadsView");
  var adminView = document.getElementById("adminView");
  var peopleView = document.getElementById("peopleView");
  var aiSettingsView = document.getElementById("aiSettingsView");
  var adminNavBtn = document.getElementById("adminNavBtn");
  var sidebarQuotaBox = document.getElementById("sidebarQuotaBox");
  var sidebarQuotaUser = document.getElementById("sidebarQuotaUser");
  var sidebarQuotaText = document.getElementById("sidebarQuotaText");
  var sidebarQuotaFill = document.getElementById("sidebarQuotaFill");
  var jobsView = document.getElementById("jobsView");
  var trashView = document.getElementById("trashView");
  var trashGrid = document.getElementById("trashGrid");
  var trashEmpty = document.getElementById("trashEmpty");

  var bulkBar = document.getElementById("bulkBar");
  var bulkCount = document.getElementById("bulkCount");
  var bulkStudioBtn = document.getElementById("bulkStudioBtn");
  var bulkCollectionBtn = document.getElementById("bulkCollectionBtn");
  var studioView = document.getElementById("studioView");
  var shortsView = document.getElementById("shortsView");
  var studioNavBtn = document.getElementById("studioNavBtn");
  var studioNavBadge = document.getElementById("studioNavBadge");
  var bulkCompressBtn = document.getElementById("bulkCompressBtn");
  if (bulkCompressBtn) {
    bulkCompressBtn.addEventListener("click", function () {
      // M5: selection lives in state.selectedIds; a bare selectedIds threw ReferenceError.
      if (window.VaultPlayCompressUI && state.selectedIds && state.selectedIds.size > 0) {
        window.VaultPlayCompressUI.openModal(Array.from(state.selectedIds));
      }
    });
  }
  document.addEventListener("vp:media-mutated", function () {
    // M5: reload the current media list so new compressed copies appear without a page reload.
    if (typeof loadMediaView === "function") loadMediaView({ force: true });
  });
    var bulkDownloadBtn = document.getElementById("bulkDownloadBtn");
  var bulkTrashBtn = document.getElementById("bulkTrashBtn");
  var bulkRestoreBtn = document.getElementById("bulkRestoreBtn");
  if (bulkRestoreBtn) bulkRestoreBtn.addEventListener("click", bulkRestoreSelected);
  var duplicatesBtn = document.getElementById("duplicatesBtn");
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
    similarSource: null,
    search: "",
    sort: "newest",
    items: [],
    trashItems: [],
    collections: [],
    cameras: [],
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
  // Toasts must never cover controls. If the default top position overlaps a visible
  // control, move the stack to the first vertical slot (preferring the Studio preview)
  // that overlaps none. Runs only when a toast is shown or the window resizes.
  var TOAST_CONTROL_SEL = "button, input, select, textarea, a[href], [role='button'], [role='tab'], [contenteditable='true']";

  function toastOverlapsControl(rect, controls) {
    for (var i = 0; i < controls.length; i++) {
      var c = controls[i];
      if (rect.left < c.right && rect.right > c.left && rect.top < c.bottom && rect.bottom > c.top) return true;
    }
    return false;
  }

  function visibleControlRects() {
    var out = [];
    var els = document.querySelectorAll(TOAST_CONTROL_SEL);
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (toastStack.contains(el)) continue;
      var r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      var cs = getComputedStyle(el);
      if (cs.visibility === "hidden" || cs.display === "none") continue;
      out.push(r);
    }
    return out;
  }

  function placeToastStack() {
    if (!toastStack || !toastStack.children.length) return;
    toastStack.style.top = "";
    var controls = visibleControlRects();
    var rect = toastStack.getBoundingClientRect();
    if (!toastOverlapsControl(rect, controls)) return;
    var h = rect.height;
    var candidates = [];
    var stage = document.querySelector(".studio-view:not([hidden]) .st-nle-stage");
    if (stage) {
      var sr = stage.getBoundingClientRect();
      candidates.push(sr.top + Math.max(4, (sr.height - h) / 2));
    }
    for (var y = 8; y + h <= window.innerHeight - 8; y += 6) candidates.push(y);
    for (var k = 0; k < candidates.length; k++) {
      var top = Math.round(candidates[k]);
      var trial = { left: rect.left, right: rect.right, top: top, bottom: top + h };
      if (top >= 4 && !toastOverlapsControl(trial, controls)) {
        toastStack.style.top = top + "px";
        return;
      }
    }
  }

  window.addEventListener("resize", placeToastStack);

  // Popovers and modals can open while a toast is still showing; re-place the toast then.
  // The observer only watches child lists, and placement writes style, so it cannot loop.
  var toastPlaceQueued = false;
  var toastObserver = new MutationObserver(function () {
    if (!toastStack.children.length || toastPlaceQueued) return;
    toastPlaceQueued = true;
    requestAnimationFrame(function () {
      toastPlaceQueued = false;
      placeToastStack();
    });
  });
  // Watch the document only while a toast is visible, so view switches do no observer work.
  var toastObserverOn = false;
  if (toastStack) {
    new MutationObserver(function () { syncToastObserver(); }).observe(toastStack, { childList: true });
  }
  function syncToastObserver() {
    var showing = !!(toastStack && toastStack.children.length);
    if (showing && !toastObserverOn) {
      toastObserver.observe(document.body, { childList: true, subtree: true });
      toastObserverOn = true;
    } else if (!showing && toastObserverOn) {
      toastObserver.disconnect();
      toastObserverOn = false;
    }
  }
  function showToast(text, isError, key) {
    // Folder drops finish many files together; keep one toast per identical message.
    // A key groups related messages (e.g. repeated "added to studio") into one updated toast.
    var existing = toastStack.querySelectorAll(".toast");
    for (var i = 0; i < existing.length; i++) {
      var sameKey = key && existing[i].dataset.toastKey === key;
      var sameText = existing[i].textContent === text && existing[i].classList.contains("error") === Boolean(isError);
      if (!sameKey && !sameText) continue;
      if (sameKey) {
        existing[i].textContent = text;
        existing[i].classList.toggle("error", Boolean(isError));
        scheduleToastRemoval(existing[i], isError);
      }
      return;
    }
    var el = document.createElement("div");
    el.className = "toast" + (isError ? " error" : "");
    if (key) el.dataset.toastKey = key;
    el.textContent = text;
    toastStack.appendChild(el);
    placeToastStack();
    scheduleToastRemoval(el, isError);
  }

  document.addEventListener("vp:toast", function (e) {
    if (e.detail && e.detail.message) showToast(e.detail.message, Boolean(e.detail.error));
  });

  function scheduleToastRemoval(el, isError) {
    if (el._toastTimer) clearTimeout(el._toastTimer);
    el._toastTimer = setTimeout(function () { el.remove(); }, isError ? 3600 : 2400);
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
    placeToastStack();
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
    if (window.UIKit && window.UIKit.bindDismissable) {
      window.UIKit.bindDismissable(
        themePopover.querySelector(".theme-popover-card") || themePopover,
        themePickerBtn,
        function () { return !themePopover.hidden; },
        function () { themePopover.hidden = true; }
      );
    }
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


  // Last activated control (or pointer point) — anchor for compact floating popovers.
  var lastAnchorEl = null;
  var lastPointerRect = null;
  document.addEventListener("pointerdown", function (ev) {
    var t = ev.target;
    var ctl = t && t.closest ? t.closest("button, [role=menuitem], a, .media-card") : null;
    lastAnchorEl = ctl || null;
    lastPointerRect = { left: ev.clientX, right: ev.clientX, top: ev.clientY, bottom: ev.clientY, width: 0, height: 0 };
  }, true);
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Enter" && ev.key !== " ") return;
    var a = document.activeElement;
    if (a && a !== document.body) lastAnchorEl = a;
  }, true);

  var anchoredDetach = null;
  /** Show #modalCard as a compact popover anchored to anchorEl (falls back to last activation). */
  function presentAnchoredModal(anchorEl, opts) {
    if (anchoredDetach) { anchoredDetach(); anchoredDetach = null; }
    var anchor = anchorEl && anchorEl.isConnected ? anchorEl : null;
    if (!anchor && lastAnchorEl && lastAnchorEl.isConnected) anchor = lastAnchorEl;
    if (!anchor) anchor = lastPointerRect;
    modalLayer.classList.add("anchored");
    modalLayer.hidden = false;
    var o = opts || {};
    function place() {
      if (window.VP_UI && window.VP_UI.anchorFloating) window.VP_UI.anchorFloating(modalCard, anchor, o);
    }
    place();
    anchoredDetach = window.VP_UI && window.VP_UI.keepAnchored
      ? window.VP_UI.keepAnchored(modalCard, function () { return anchor; }, o)
      : function () {};
  }

  function clearAnchoredModal() {
    if (anchoredDetach) { anchoredDetach(); anchoredDetach = null; }
    if (modalLayer) modalLayer.classList.remove("anchored");
  }

  // ===== CLICK-OUTSIDE MODAL HELPER =====
  function closeModal() {
    modalLayer.hidden = true;
    modalCard.textContent = "";
    clearAnchoredModal();
  }
  if (modalLayer) {
    modalLayer.addEventListener("click", function (e) {
      if (e.target === modalLayer) closeModal();
    });
  }
  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && modalLayer && !modalLayer.hidden) closeModal();
  });

  // ===== SIDEBAR TASKBAR & MULTI-TOGGLE FILTER DROPDOWN =====
  var taskbar = window.VP_TASKBAR.create({
    onRestore: function (snap) { quickLook.restoreDraft(snap); },
    onRemove: function (mediaId) { quickLook.removeMinimized(mediaId); },
    onOpenJobs: function () { switchView("jobs"); },
    onOpenDownloads: function () { switchView("downloads"); },
    onCancelDownload: function (id) { if (downloader) downloader.cancelJob(id); },
    onRetryDownload: function (id) { if (downloader) downloader.retryJob(id); },
    onClearDownloads: function () { if (downloader) downloader.clearDone(); },
    onTogglePauseAllDownloads: function () { if (downloader) downloader.togglePauseAll(); },
    showToast: showToast,
    onRetryAllDownloads: function (btn) { if (downloader) return downloader.retryAllFailed(btn, "activity"); },
    hasFailedDownloads: function () { return !!downloader && downloader.hasFailedDownloads(); },
    getRetrySummary: function () { return downloader ? downloader.getRetrySummary() : ""; },
    onActivityOpen: function (open) { if (downloader) downloader.setActivityOpen(open); },
    onActivityRefresh: function () {
      if (!jobsMgr) return Promise.resolve();
      return Promise.all([jobsMgr.syncEditJobs(), jobsMgr.syncStudioJobs()]);
    },
    onViewMedia: function (mediaId) {
      window.VP_API.getMedia(mediaId).then(function (item) {
        if (item) openMediaItem(item);
      });
    },
    onOpenLibrary: function () { switchView("library"); },
    onChooseUpload: function () { document.getElementById("uploadBtn").click(); },
    onRetryActivityJob: function (job) { return jobsMgr.retryJob(job.id); },
    onCancelActivityJob: function (job) {
      var request = job.kind === "studio"
        ? window.VP_API.cancelStudioJob(job.jobId)
        : window.VP_API.cancelEditJob(job.id);
      request.then(function () {
        showToast("작업을 취소했어요.");
        return Promise.all([jobsMgr.syncEditJobs(), jobsMgr.syncStudioJobs()]);
      }).catch(function () {
        showToast("작업을 취소하지 못했어요.", true);
      });
    },
  });

  var miniAudioBar = window.VP_AUDIO_EQ ? window.VP_AUDIO_EQ.createMiniAudioBar({
    onVisibilityChange: function (open) { taskbar.setMiniAudioOpen(open); },
    onExpand: function (media, startTime, wasPlaying) {
      quickLook.openVideo(media);
      var vEl = document.getElementById("qlVideoEl");
      if (vEl && startTime > 0) {
        var seekSession = captureUserSession();
        var seekBack = function () {
          if (!seekSession()) return;
          try { vEl.currentTime = startTime; } catch (_e) {}
          if (wasPlaying) vEl.play().catch(function () {});
        };
        if (vEl.readyState >= 1) seekBack();
        else quickLook.listenOnceForSession(vEl, "loadedmetadata", seekBack);
      }
    },
  }) : null;

  var filterDropdown = window.VP_FILTERS.create({
    getCameras: function () { return state.cameras || []; },
    getCollections: function () { return state.collections || []; },
    onApply: function (f) {
      state.filters = f;
      state.sort = f.sort || "newest";
      if (sortSelect) sortSelect.value = state.sort;
      syncFilterChipStates();
      // F085: a changed filter shows its results from the top.
      window.scrollTo(0, 0);
      if (isMediaListView()) loadMediaView({ force: true });
    },
  });

  // Views whose grid is driven by the filter bar: Library, Edited, and an opened Collection.
  function isMediaListView() {
    return state.view === "library" || state.view === "edited" || Boolean(openedCollection());
  }

  // v1.4.0: session-only set of media just saved from Quick Edit or Studio.
  // Never written to storage, so a reload starts empty. Cleared on logout / 401.
  var freshSavedMediaIds = new Set();

  function markFreshSavedMedia(mediaId) {
    var id = String(mediaId || "");
    if (!id) return;
    freshSavedMediaIds.add(id);
  }

  function dismissFreshSavedMedia(mediaId) {
    var id = String(mediaId || "");
    if (!id || !freshSavedMediaIds.has(id)) return;
    freshSavedMediaIds.delete(id);
    document.querySelectorAll('.media-card[data-media-id="' + CSS.escape(id) + '"]').forEach(function (card) {
      card.classList.remove("is-fresh-saved");
      card.querySelectorAll(".card-fresh-saved-pill").forEach(function (pill) { pill.remove(); });
    });
  }

  function clearFreshSavedMedia() {
    freshSavedMediaIds.clear();
    document.querySelectorAll(".media-card.is-fresh-saved").forEach(function (card) {
      card.classList.remove("is-fresh-saved");
      card.querySelectorAll(".card-fresh-saved-pill").forEach(function (pill) { pill.remove(); });
    });
  }

  function studioSavedMediaId(job) {
    if (!job) return "";
    var j = job.job || job;
    if (j.result_media && j.result_media.id) return String(j.result_media.id);
    if (j.output_media_id) return String(j.output_media_id);
    return "";
  }

  window.VP_FRESH_SAVED = {
    has: function (mediaId) { return freshSavedMediaIds.has(String(mediaId || "")); },
    mark: markFreshSavedMedia,
    dismiss: dismissFreshSavedMedia,
    clear: clearFreshSavedMedia,
  };

  function openMediaItem(item, opts) {
    if (item && item.id) dismissFreshSavedMedia(item.id);
    if (opts && opts.enterEdit && window.VP_UI && window.VP_UI.exitFullscreenSafe) window.VP_UI.exitFullscreenSafe();
    var isPhoto = item && (item.media_kind === "photo" || String(item.mime_type || "").indexOf("image/") === 0);
    if (isPhoto && quickLook.openVaultPhoto) {
      quickLook.openVaultPhoto(item, opts || {});
    } else {
      quickLook.openVideo(item, opts || {});
    }
  }

  // ===== JOBS & QUICK LOOK INSTANCES =====
  var jobsMgr = window.VP_JOBS.create({
    onToast: showToast,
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
    onJobDone: function (item) {
      if (item && item.mediaId) {
        markFreshSavedMedia(item.mediaId);
        if (window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict) window.VP_MEDIA_CACHE.evict(item.mediaId);
      }
      if (item && item.sourceMediaId && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict) {
        window.VP_MEDIA_CACHE.evict(item.sourceMediaId);
      }
      showToast("편집 작업이 완료되었습니다");
      if (window.VP_EVENTS && window.VP_EVENTS.isConnected()) return;
      markMediaCacheDirty();
      if (state.view === "library" || state.view === "edited" || openedCollection()) {
        refreshGridPartial();
      }
    },
    onUploadStart: function (info) {
      if (!info || !info.file || !window.VP_VIEWS || !window.VP_VIEWS.insertUploadingCard) return;
      if (!canInsertUploadIntoCurrentGrid(info.target)) return;
      var grid = activeMediaGrid();
      if (grid) {
        window.VP_VIEWS.insertUploadingCard(grid, info.id, info.file);
        if (libraryEmpty && grid === mediaGrid) libraryEmpty.hidden = true;
      }
    },
    onUploadProgress: function (info) {
      if (!info || !window.VP_VIEWS || !window.VP_VIEWS.updateUploadingCardProgress) return;
      var grid = activeMediaGrid();
      if (grid) window.VP_VIEWS.updateUploadingCardProgress(grid, info.id, info.pct);
    },
    onUploadFail: function (info) {
      if (!info || !window.VP_VIEWS || !window.VP_VIEWS.removeUploadingCard) return;
      window.VP_VIEWS.removeUploadingCard(activeMediaGrid(), info.id);
    },
    onUploadDone: function (res, meta) {
      if (meta && meta.id && window.VP_VIEWS && window.VP_VIEWS.removeUploadingCard) {
        window.VP_VIEWS.removeUploadingCard(activeMediaGrid(), meta.id);
      }
      if (res && res.duplicate) {
        showToast(res.detail || "이미 보관함에 있는 동일한 원본입니다");
      } else {
        showToast("업로드가 완료되었습니다");
      }
      // Instant Finder-like in-place insertion directly from upload response (0ms, no extra GET round-trip!)
      if (res && res.item && res.item.id && !res.in_trash) {
        if (Array.isArray(res.added_to_collections) && res.added_to_collections.length) {
          res.added_to_collections.forEach(function (c) {
            if (!c || !c.id) return;
            var existing = state.collections.find(function (x) { return x.id === c.id; });
            if (existing) {
              existing.item_count = Math.max(0, (existing.item_count || 0) + 1);
            } else {
              state.collections.unshift(Object.assign({ item_count: 1 }, c));
            }
          });
          renderSidebarCollections();
          refreshCollectionsOverviewIfVisible();
        }
        if (canInsertUploadIntoCurrentGrid(meta && meta.target)) {
          var already = state.items.some(function (m) { return m && m.id === res.item.id; });
          if (!already) {
            state.items.unshift(res.item);
            renderCurrentMediaGrid({ partial: true });
            syncActiveMediaCache();
          }
          refreshUserQuota();
          loadKeywords();
          return;
        }
      }
      loadKeywords();
      scheduleUploadRefresh();
    },
    onOpenMedia: function (mediaId) {
      var session = captureUserSession();
      window.VP_API.getMedia(mediaId).then(function (m) {
        if (session()) openMediaItem(m);
      }).catch(function () {});
    },
    onReeditStudioJob: function (jobId) { reeditStudioJob(jobId); },
    onRestoreDraft: function (draft) {
      jobsMgr.removeDraft(draft.mediaId);
      quickLook.restoreDraft(draft);
    },
    onSwitchToJobs: function () { switchView("jobs"); },
    onError: function (msg) { showToast(msg, true); },
  });

  var quickLook = window.VP_QUICKLOOK.create({
    preload: "adjacent",
    onToggleFavorite: function (item) {
      if (!item || !item.id) return;
      optimisticToggleFavorite(item);
    },
    onOpenPerson: function (personId) {
      switchView("people");
      if (peopleCtrl && typeof peopleCtrl.openPerson === "function") {
        peopleCtrl.openPerson(personId);
      }
    },
    getEqualizer: function () { return miniAudioBar ? miniAudioBar.equalizer : null; },
    getAudioList: function () {
      return (state.items || []).filter(function (m) {
        return m && (m.media_kind === "audio" || String(m.mime_type || "").indexOf("audio/") === 0);
      });
    },
    onAudioOpen: function (videoEl) {
      if (miniAudioBar) {
        miniAudioBar.pauseForQuickLook();
        miniAudioBar.equalizer.attachMedia(videoEl);
      }
    },
    onMinimizeAudio: function (media, list, currentTime, shouldPlay) {
      if (miniAudioBar) miniAudioBar.minimizeFromQuickLook(media, list, currentTime, shouldPlay);
    },
    // v0.2.6 Shorts navigation walks the list currently shown in the grid.
    getActiveCollectionId: function () {
      var col = openedCollection();
      return col ? col.id : null;
    },
    getNavItems: function () {
      if (state.view === "trash") return [];
      if (state.view === "collections" && state.activeCollection === "__frames__") return [];
      return state.items || [];
    },
    onToast: showToast,
    onFindSimilar: function (item) {
      if (!item || !item.id) return;
      state.similarSource = { id: item.id, title: item.title || "" };
      state.search = "";
      state.keywordQuery = "";
      if (searchInput) searchInput.value = "";
      syncSearchButtons();
      if (state.view !== "library") {
        switchView("library");
      } else {
        loadMediaView({ force: true });
      }
    },
    onMinimizedChanged: function (list) {
      state.minimizedEdits = list || [];
      taskbar.setMinimizedEdits(state.minimizedEdits);
    },
    onCaptureToast: showCaptureToast,
    onLibraryPhotoAdded: function () {
      // The capture is now a Library photo: drop cached Library views so it shows immediately.
      markMediaCacheDirty();
      if (state.view === "library") loadMediaView({ force: true });
    },
    onEditSubmitted: function (job) { jobsMgr.onJobCreated(job); },
    onOverflowDraft: function (snap) { jobsMgr.addDraft(snap); },
    onClearDraft: function (mediaId) { jobsMgr.removeDraft(mediaId); },
    onOpenMediaById: function (mediaId) {
      var session = captureUserSession();
      window.VP_API.getMedia(mediaId).then(function (m) {
        if (session()) openMediaItem(m);
      }).catch(function () {});
    },
    onMediaMutated: function () {
      markMediaCacheDirty();
      if (state.view === "library" || state.view === "edited") loadMediaView({ force: true });
      else if (openedCollection()) openCollectionDetail(state.activeCollection);
    },
    onFramesChanged: function () {
      if (state.view === "collections" && state.activeCollection === "__frames__") openFramesCollection();
    },
    onEditMeta: openMetaModal,
    onPickCollections: openCollectionPickerModal,
    onSendToStudio: function (item, anchor) {
      if (!item) return;
      if (anchor) openStudioTargetPopover(anchor, [item]);
      else addItemsToStudio([item]);
    },
    onTrashMedia: optimisticTrashMedia,
  });

  // ===== MULTI-SELECT (Shift+Click range select) =====
  function syncBulkBar() {
    var cnt = state.selectedIds.size;
    appShell.classList.toggle("selection-mode", cnt > 0);
    bulkBar.hidden = cnt === 0;
    if (cnt > 0) bulkCount.textContent = cnt + "개 선택";
    syncTrashBulkButtons();
    document.querySelectorAll(".media-card").forEach(function (card) {
      card.classList.toggle("selected", state.selectedIds.has(card.getAttribute("data-media-id")));
    });
  }

  function clearSelection() {
    state.selectedIds.clear();
    state.lastSelectedIdx = -1;
    syncBulkBar();
  }
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    if (state.selectedIds.size > 0) {
      ev.preventDefault();
      clearSelection();
    }
  });

  function selectionList() {
    return state.view === "trash" ? (state.trashItems || []) : state.items;
  }

  function toggleSelect(mediaId, idx, shiftKey) {
    var selList = selectionList();
    if (shiftKey && state.lastSelectedIdx >= 0 && selList.length > 0) {
      var lo = Math.min(state.lastSelectedIdx, idx);
      var hi = Math.max(state.lastSelectedIdx, idx);
      for (var i = lo; i <= hi; i++) {
        if (selList[i]) state.selectedIds.add(selList[i].id);
      }
    } else if (shiftKey) {
      state.selectedIds.add(mediaId);
      state.lastSelectedIdx = idx;
    } else {
      if (state.selectedIds.has(mediaId)) state.selectedIds.delete(mediaId);
      else state.selectedIds.add(mediaId);
      state.lastSelectedIdx = idx;
    }
    syncBulkBar();
  }

  // ===== v1.1.0: LAZY-LOADED STUDIO INTEGRATION =====
  var studioPrewarmed = false;
  var studioLoadPromise = null;

  function studioAssetUrl(file) {
    var tok = (document.body && document.body.getAttribute("data-asset-token")) || "";
    return "/static/" + file + (tok ? ("?v=" + encodeURIComponent(tok)) : "");
  }

  function studioDraftKey() {
    var uid = state.user && state.user.id !== undefined ? state.user.id : null;
    return uid !== null ? ("kp_studio_draft:" + String(uid)) : null;
  }

  function readLocalStudioDraft() {
    var key = studioDraftKey();
    if (!key) return null;
    try {
      var raw = localStorage.getItem(key);
      if (!raw) return null;
      var parsed = JSON.parse(raw);
      return (parsed && typeof parsed === "object") ? parsed : null;
    } catch (_err) {
      return null;
    }
  }

  // The local cache carries the server project id it belongs to (_projectId) so a
  // stale cache from another project never overwrites the active project.
  function stripProjectId(draft) {
    var copy = Object.assign({}, draft || {});
    delete copy._projectId;
    return copy;
  }

  function writeLocalStudioDraft(draft) {
    var key = studioDraftKey();
    if (!key) return;
    try {
      localStorage.setItem(key, JSON.stringify(draft));
    } catch (_err) {}
    // Mirror to the per-user server draft so it survives logout (local copy is wiped then).
    if (window.VP_API.saveStudioDraft) {
      window.VP_API.saveStudioDraft(stripProjectId(draft)).catch(function () {});
    }
  }

  // Server draft hydration after login (local cache is removed on logout, see I1).
  var studioDraftHydration = Promise.resolve();

  function hydrateStudioDraftFromServer() {
    if (!state.user || !window.VP_API.getStudioDraft) return Promise.resolve();
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = state.user.id;
    studioDraftHydration = window.VP_API.getStudioDraft().then(function (res) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
      if (!state.user || state.user.id !== uid) return;
      var key = studioDraftKey();
      if (!key || !res || !res.draft || typeof res.draft !== "object") return;
      try {
        // A local copy written during this session is newer; never overwrite it.
        if (localStorage.getItem(key) !== null) return;
        var cached = Object.assign({}, res.draft);
        if (res.project_id) cached._projectId = res.project_id;
        localStorage.setItem(key, JSON.stringify(cached));
      } catch (_err) {}
      updateStudioNavBadge();
    }).catch(function () {});
    return studioDraftHydration;
  }

  function flushStudioDraftToServer() {
    if (!state.user || !window.VP_API.saveStudioDraft) return Promise.resolve();
    var draft = null;
    if (window.VP_STUDIO && typeof window.VP_STUDIO.flushDraft === "function") {
      draft = window.VP_STUDIO.flushDraft();
    }
    if (!draft) draft = readLocalStudioDraft();
    if (!draft) return Promise.resolve();
    return window.VP_API.saveStudioDraft(stripProjectId(draft)).catch(function () {});
  }

  function clearLocalStudioDrafts() {
    // Remove every kp_studio_draft:* entry (titles/subtitles) from this browser on logout.
    try {
      var doomed = [];
      for (var i = 0; i < localStorage.length; i++) {
        var k = localStorage.key(i);
        if (k && k.indexOf("kp_studio_draft:") === 0) doomed.push(k);
      }
      doomed.forEach(function (k) { localStorage.removeItem(k); });
    } catch (_err) {}
  }

  var studioProjectCount = null;

  function refreshStudioProjectBadgeCount() {
    if (!state.user || !window.VP_API || typeof window.VP_API.listStudioProjects !== "function") return;
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    window.VP_API.listStudioProjects().then(function (res) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
      var list = res && Array.isArray(res.items) ? res.items : (res && Array.isArray(res.projects) ? res.projects : []);
      studioProjectCount = list.length;
      updateStudioNavBadge(studioProjectCount);
    }).catch(function () {});
  }

  function updateStudioNavBadge(countOverride) {
    if (!studioNavBadge) return;
    var count = countOverride;
    if (typeof count === "number") {
      studioProjectCount = count;
    } else if (typeof studioProjectCount === "number") {
      count = studioProjectCount;
    } else {
      var d = readLocalStudioDraft();
      var hasAny = d && ((Array.isArray(d.clips) && d.clips.length > 0) || (Array.isArray(d.audioClips) && d.audioClips.length > 0));
      count = hasAny ? 1 : 0;
      refreshStudioProjectBadgeCount();
    }
    if (count > 0) {
      studioNavBadge.textContent = String(count);
      studioNavBadge.hidden = false;
    } else {
      studioNavBadge.textContent = "";
      studioNavBadge.hidden = true;
    }
  }

  // v1.3.1: "편집실로 보내기" opens a NEW Studio project by default.
  // opts.projectId (optional) appends into that existing project instead.
  function addItemsToStudio(items, opts) {
    if (!state.user) return;
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!valid.length) return;
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = state.user.id;
    studioDraftHydration.then(function () {
      return ensureStudioLoaded();
    }).then(function (studio) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return null;
      if (!studio || typeof studio.receiveItemsFromLibrary !== "function") return null;
      return studio.receiveItemsFromLibrary(valid, {
        projectId: opts && opts.projectId ? opts.projectId : null,
        userId: uid,
      });
    }).then(function (ok) {
      if (!ok) return;
      updateStudioNavBadge();
      switchView("studio");
    }).catch(function (err) {
      showToast((err && err.message) || "편집실로 보내지 못했습니다", true);
    });
  }

  // Compact anchored popover listing existing projects (optional secondary action).
  var studioTargetPop = null;
  function closeStudioTargetPopover() {
    if (studioTargetPop) {
      studioTargetPop.remove();
      studioTargetPop = null;
    }
  }
  function openStudioTargetPopover(anchorEl, items) {
    closeStudioTargetPopover();
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!anchorEl || !valid.length) return;
    var pop = document.createElement("div");
    pop.className = "studio-target-pop";
    pop.id = "studioTargetPop";
    pop.setAttribute("role", "menu");
    var head = document.createElement("div");
    head.className = "studio-target-pop-head";
    head.textContent = "기존 프로젝트에 추가";
    pop.appendChild(head);
    var list = document.createElement("div");
    list.className = "studio-target-pop-list";
    list.textContent = "불러오는 중...";
    pop.appendChild(list);
    document.body.appendChild(pop);
    studioTargetPop = pop;
    var rect = anchorEl.getBoundingClientRect();
    var pw = pop.offsetWidth || 240;
    var left = Math.max(8, Math.min(rect.right - pw, window.innerWidth - pw - 8));
    var top = rect.bottom + 6;
    if (top + pop.offsetHeight > window.innerHeight - 8) top = Math.max(8, rect.top - pop.offsetHeight - 6);
    pop.style.left = left + "px";
    pop.style.top = top + "px";

    window.VP_API.listStudioProjects().then(function (res) {
      if (studioTargetPop !== pop) return;
      var projects = (res && res.items) || [];
      list.textContent = "";
      if (!projects.length) {
        var empty = document.createElement("div");
        empty.className = "studio-target-pop-empty";
        empty.textContent = "저장된 프로젝트가 없습니다";
        list.appendChild(empty);
        return;
      }
      projects.forEach(function (proj) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "studio-target-pop-item";
        b.setAttribute("role", "menuitem");
        b.setAttribute("data-project-id", proj.id);
        var name = document.createElement("span");
        name.className = "studio-target-pop-name";
        name.textContent = proj.title || "새 편집 프로젝트";
        var meta = document.createElement("span");
        meta.className = "studio-target-pop-meta";
        meta.textContent = "클립 " + (proj.clip_count || 0) + "개";
        b.appendChild(name);
        b.appendChild(meta);
        b.addEventListener("click", function (ev) {
          ev.stopPropagation();
          closeStudioTargetPopover();
          addItemsToStudio(valid, { projectId: proj.id });
          clearSelection();
        });
        list.appendChild(b);
      });
    }).catch(function () {
      list.textContent = "프로젝트 목록을 불러오지 못했습니다";
    });

    setTimeout(function () {
      document.addEventListener("pointerdown", function onOut(ev) {
        if (!pop.isConnected) {
          document.removeEventListener("pointerdown", onOut, true);
          return;
        }
        if (pop.contains(ev.target) || anchorEl.contains(ev.target)) return;
        closeStudioTargetPopover();
        document.removeEventListener("pointerdown", onOut, true);
      }, true);
    }, 0);
  }

  var pendingStudioAppend = [];
  function pendingStudioKey() {
    return state.user ? ("vp_studio_pending_v1:" + state.user.id) : null;
  }
  function loadPendingStudioAppend() {
    if (pendingStudioAppend.length) return pendingStudioAppend;
    var k = pendingStudioKey();
    if (!k) return [];
    try {
      var parsed = JSON.parse(sessionStorage.getItem(k) || "[]");
      if (Array.isArray(parsed)) pendingStudioAppend = parsed;
    } catch (_e) {}
    return pendingStudioAppend;
  }
  function savePendingStudioAppend(list) {
    pendingStudioAppend = Array.isArray(list) ? list : [];
    var k = pendingStudioKey();
    if (!k) return;
    try {
      if (pendingStudioAppend.length) sessionStorage.setItem(k, JSON.stringify(pendingStudioAppend));
      else sessionStorage.removeItem(k);
    } catch (_e) {}
  }
  function consumePendingStudioAppend() {
    var items = loadPendingStudioAppend().slice();
    savePendingStudioAppend([]);
    return items;
  }

  function addItemsToStudioNow(valid) {
    if (!state.user || !valid || !valid.length) return;

    if (window.VP_STUDIO && typeof window.VP_STUDIO.appendItems === "function") {
      window.VP_STUDIO.appendItems(valid);
      updateStudioNavBadge();
      return;
    }

    // Queue into user-scoped pending list only (avoid double-writing localStorage draft).
    var q = loadPendingStudioAppend().slice();
    valid.forEach(function (it) { q.push(it); });
    savePendingStudioAppend(q);
    updateStudioNavBadge();
    showToast("영상·사진 " + valid.length + "개를 편집실에 추가했습니다", false, "studio-add");
  }

  // ===== v1.3.1 Library Picker Mode (Studio "미디어 추가" -> full Library) =====
  var studioPicker = null; // { projectId, title, picked: [items in picked order] }
  var studioPickerBanner = null;

  function ensureStudioPickerBanner() {
    if (studioPickerBanner) return studioPickerBanner;
    var bar = document.createElement("div");
    bar.id = "studioPickerBanner";
    bar.className = "studio-picker-banner";
    bar.hidden = true;
    bar.setAttribute("role", "status");
    bar.innerHTML =
      '<span class="studio-picker-icon" aria-hidden="true">🎬</span>' +
      '<span class="studio-picker-title">편집실 미디어 선택 모드 · <b id="studioPickerProject"></b></span>' +
      '<span class="studio-picker-count" id="studioPickerCount">0개 선택됨</span>' +
      '<span class="studio-picker-spacer"></span>' +
      '<button type="button" class="studio-picker-cancel" id="studioPickerCancel">취소 · 편집실로 돌아가기</button>' +
      '<button type="button" class="studio-picker-done" id="studioPickerDone">선택 완료 (0개 추가)</button>';
    document.body.appendChild(bar);
    bar.querySelector("#studioPickerCancel").addEventListener("click", function () { finishStudioPicker(false); });
    bar.querySelector("#studioPickerDone").addEventListener("click", function () { finishStudioPicker(true); });
    studioPickerBanner = bar;
    return bar;
  }

  function startStudioPicker(info) {
    studioPicker = {
      projectId: info && info.projectId ? info.projectId : null,
      title: (info && info.title) || "편집실 프로젝트",
      picked: [],
    };
    clearSelection();
    switchView("library");
    var bar = ensureStudioPickerBanner();
    bar.hidden = false;
    bar.querySelector("#studioPickerProject").textContent = studioPicker.title;
    document.body.classList.add("studio-picker-active");
    updateStudioPickerUi();
  }

  function updateStudioPickerUi() {
    if (!studioPicker || !studioPickerBanner) return;
    var n = studioPicker.picked.length;
    studioPickerBanner.querySelector("#studioPickerCount").textContent = n + "개 선택됨";
    var done = studioPickerBanner.querySelector("#studioPickerDone");
    done.textContent = "선택 완료 (" + n + "개 추가)";
    done.disabled = n === 0;
    decorateStudioPickerCards();
  }

  function decorateStudioPickerCards() {
    if (window.VP_LIBRARY_VIRTUAL) window.VP_LIBRARY_VIRTUAL.setDecorator(decorateStudioPickerCards);
    var cards = document.querySelectorAll(".media-card[data-media-id]");
    cards.forEach(function (card) {
      var badge = card.querySelector(".studio-picker-badge");
      var idx = -1;
      if (studioPicker) {
        var id = card.getAttribute("data-media-id");
        idx = studioPicker.picked.findIndex(function (it) { return it.id === id; });
      }
      card.classList.toggle("studio-picker-selected", idx >= 0);
      if (idx < 0) {
        if (badge) badge.remove();
        return;
      }
      if (!badge) {
        badge = document.createElement("span");
        badge.className = "studio-picker-badge";
        (card.querySelector(".media-thumb-wrap") || card).appendChild(badge);
      }
      badge.textContent = String(idx + 1);
    });
  }

  // v1.3.1 review I5: keep the media kind when the picked card is not in state.items.
  function studioPickerKindFromCard(card) {
    if (card.classList.contains("is-audio")) return "audio";
    if (card.querySelector(".photo-pill")) return "photo";
    return "video";
  }

  function toggleStudioPickerItem(id) {
    if (!studioPicker) return;
    var idx = studioPicker.picked.findIndex(function (it) { return it.id === id; });
    if (idx >= 0) {
      studioPicker.picked.splice(idx, 1);
    } else {
      var item = (state.items || []).find(function (it) { return it.id === id; });
      if (!item) {
        var card = document.querySelector('.media-card[data-media-id="' + CSS.escape(id) + '"]');
        if (!card) return;
        item = {
          id: id,
          title: (card.querySelector(".card-title") || {}).textContent || "미디어",
          media_kind: studioPickerKindFromCard(card),
        };
      }
      studioPicker.picked.push(item);
    }
    updateStudioPickerUi();
  }

  function finishStudioPicker(confirmPick) {
    if (!studioPicker) return;
    var picked = studioPicker.picked.slice();
    var projectId = studioPicker.projectId;
    studioPicker = null;
    if (studioPickerBanner) studioPickerBanner.hidden = true;
    document.body.classList.remove("studio-picker-active");
    decorateStudioPickerCards();
    switchView("studio");
    if (!confirmPick || !picked.length) return;
    ensureStudioLoaded().then(function (studio) {
      if (studio && typeof studio.appendPickedItems === "function") {
        return studio.appendPickedItems(picked, projectId);
      }
      return null;
    }).then(function () {
      updateStudioNavBadge();
    }).catch(function (err) {
      showToast((err && err.message) || "미디어를 추가하지 못했습니다", true);
    });
  }

  // v1.3.1 review L2: drop picker mode completely (state, sticky banner, accent class, badges).
  function exitStudioMediaPicker() {
    var wasActive = !!studioPicker;
    studioPicker = null;
    if (studioPickerBanner) {
      studioPickerBanner.remove();
      studioPickerBanner = null;
    }
    document.body.classList.remove("studio-picker-active");
    if (wasActive) decorateStudioPickerCards();
  }

  // Called on logout / 401 / user switch and when navigation leaves the picker.
  function clearStudioTransientUi() {
    if (window.VP_STUDIO_PICKER && window.VP_STUDIO_PICKER.isOpen()) window.VP_STUDIO_PICKER.close();
    exitStudioMediaPicker();
    closeStudioTargetPopover();
  }

  document.addEventListener("click", function (ev) {
    if (!studioPicker) return;
    var target = ev.target;
    if (!target || !target.closest) return;
    var card = target.closest(".media-card[data-media-id]");
    if (!card) return;
    if (!card.closest("#mediaGrid, #collectionMediaGrid")) return;
    ev.preventDefault();
    ev.stopPropagation();
    toggleStudioPickerItem(card.getAttribute("data-media-id"));
  }, true);

  document.addEventListener("keydown", function (ev) {
    if (studioPicker && ev.key === "Escape") {
      ev.preventDefault();
      finishStudioPicker(false);
    }
  });

  function studioMountHooks() {
    return {
      user: state.user,
      getUserId: function () { return state.user ? state.user.id : null; },
      consumePendingAppend: consumePendingStudioAppend,
      onToast: showToast,
      onBadgeChange: updateStudioNavBadge,
      onOpenLibrary: function () { switchView("library"); },
      onMediaCreated: function (job) {
        var createdId = studioSavedMediaId(job);
        markFreshSavedMedia(createdId);
        if (createdId && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict) window.VP_MEDIA_CACHE.evict(createdId);
        markMediaCacheDirty();
        refreshUserQuota();
      },
      onSaved: function (job) {
        var savedId = studioSavedMediaId(job);
        markFreshSavedMedia(savedId);
        if (savedId && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict) window.VP_MEDIA_CACHE.evict(savedId);
        markMediaCacheDirty();
        refreshUserQuota();
      },
      onPreviewReady: openStudioPreview,
      onPickFromLibrary: startStudioPicker,
    };
  }

  // 편집 완료 -> preview in QuickView. Nothing is saved to the Library until
  // the user presses 보관함에 저장 inside QuickView; closing it saves nothing.
  var studioPreviewBtn = null;
  var studioPreviewObserver = null;

  function clearStudioPreviewUi() {
    if (studioPreviewBtn) { studioPreviewBtn.remove(); studioPreviewBtn = null; }
    if (studioPreviewObserver) { studioPreviewObserver.disconnect(); studioPreviewObserver = null; }
    var overlay = document.getElementById("quickLookOverlay");
    if (overlay) overlay.classList.remove("studio-preview-mode");
  }

  function openStudioPreview(info) {
    if (!info || !info.jobId) return;
    clearStudioPreviewUi();
    var meta = info.meta || {};
    var media = {
      id: "studio-preview-" + info.jobId,
      title: info.title || "편집실 미리보기",
      mime_type: "video/mp4",
      media_kind: "video",
      duration_sec: Number(meta.duration_sec) || 0,
      width: Number(meta.width) || 0,
      height: Number(meta.height) || 0,
      has_proxy: false,
      stream_url: info.previewUrl,
      download_url: info.previewUrl,
    };
    quickLook.openVideo(media);
    var stage = document.getElementById("qlVideoStage");
    var overlay = document.getElementById("quickLookOverlay");
    if (!stage) return;
    if (overlay) overlay.classList.add("studio-preview-mode");
    var btn = document.createElement("button");
    btn.type = "button";
    btn.id = "qlStudioSaveBtn";
    btn.className = "ql-studio-save-btn";
    btn.textContent = "보관함에 저장";
    btn.addEventListener("click", function () {
      btn.disabled = true;
      btn.textContent = "저장하는 중...";
      window.VP_API.saveStudioPreview(info.jobId).then(function () {
        btn.textContent = "✓ 보관함에 저장됨";
        showToast("보관함에 저장했습니다 · 이 편집이 저장된 기준이 됩니다");
        refreshUserQuota();
      }).catch(function (err) {
        btn.disabled = false;
        btn.textContent = "보관함에 저장";
        showToast((err && err.message) || "보관함에 저장하지 못했습니다", true);
      });
    });
    stage.appendChild(btn);
    studioPreviewBtn = btn;
    if (overlay) {
      studioPreviewObserver = new MutationObserver(function () {
        if (overlay.hidden) clearStudioPreviewUi();
      });
      studioPreviewObserver.observe(overlay, { attributes: true, attributeFilter: ["hidden"] });
    }
  }

  function prewarmStudioAssets() {
    if (studioPrewarmed || studioLoadPromise) return;
    studioPrewarmed = true;
    var assets = [
      { file: "studio.css", as: "style" },
      { file: "vendor/wavesurfer/wavesurfer.min.js", as: "script" },
      { file: "vendor/wavesurfer/regions.min.js", as: "script" },
      { file: "studio-overlay-box.js", as: "script" },
      { file: "studio-helpers.js", as: "script" },
      { file: "studio.js", as: "script" },
    ];
    // v1.6.2: <link rel=preload> warned when Studio was never opened; fetch warms the HTTP cache quietly.
    assets.forEach(function (a) {
      if (typeof fetch === "function") fetch(studioAssetUrl(a.file), { credentials: "same-origin" }).catch(function () {});
    });
  }

  function loadScriptOnce(url) {
    return new Promise(function (resolve, reject) {
      var existing = document.querySelector('script[data-studio-src="' + url + '"]');
      if (existing) {
        if (existing.getAttribute("data-loaded") === "1") return resolve();
        existing.addEventListener("load", function () { resolve(); }, { once: true });
        existing.addEventListener("error", function () { reject(new Error("스크립트 로드 실패: " + url)); }, { once: true });
        return;
      }
      var s = document.createElement("script");
      s.src = url;
      s.async = false;
      s.setAttribute("data-studio-src", url);
      s.addEventListener("load", function () { s.setAttribute("data-loaded", "1"); resolve(); }, { once: true });
      s.addEventListener("error", function () { reject(new Error("스크립트 로드 실패: " + url)); }, { once: true });
      document.head.appendChild(s);
    });
  }

  function ensureStudioLoaded() {
    if (window.VP_STUDIO) return Promise.resolve(window.VP_STUDIO);
    if (studioLoadPromise) return studioLoadPromise;
    if (!document.querySelector('link[data-studio-css="1"]')) {
      var l = document.createElement("link");
      l.rel = "stylesheet";
      l.href = studioAssetUrl("studio.css");
      l.setAttribute("data-studio-css", "1");
      document.head.appendChild(l);
    }
    // Motion CSS is only for Studio (.uk-motion). Load the motion rules on Studio entry,
    // not the full ui-kit bundle, and not on every other view.
    if (!document.querySelector('link[data-studio-motion="1"]')) {
      var m = document.createElement("link");
      m.rel = "stylesheet";
      m.href = studioAssetUrl("ui-kit/bundle/ui-kit-motion-only.css");
      m.setAttribute("data-studio-motion", "1");
      document.head.appendChild(m);
    }
    // Download together; async=false (set by loadScriptOnce) preserves execution order.
    var studioScripts = [
      "vendor/wavesurfer/wavesurfer.min.js",
      "vendor/wavesurfer/regions.min.js",
      "studio-overlay-box.js",
      "studio-helpers.js",
      "studio.js",
      "studio-picker.js"
    ];
    studioLoadPromise = Promise.all(studioScripts.map(function (file) {
      return loadScriptOnce(studioAssetUrl(file));
    }))
      .then(function () { return window.VP_STUDIO; })
      .catch(function (err) {
        studioLoadPromise = null;
        throw err;
      });
    return studioLoadPromise;
  }

  if (studioNavBtn) {
    studioNavBtn.addEventListener("mouseenter", prewarmStudioAssets, { passive: true });
    studioNavBtn.addEventListener("focus", prewarmStudioAssets, { passive: true });
  }

  if (bulkStudioBtn) {
    var bulkLabel = bulkStudioBtn.querySelector("span");
    if (bulkLabel) bulkLabel.textContent = "편집실로 보내기";
    bulkStudioBtn.title = "새 편집 프로젝트로 보내기";
    bulkStudioBtn.addEventListener("click", function () {
      var selected = state.items.filter(function (it) { return state.selectedIds.has(it.id); });
      if (!selected.length) return;
      addItemsToStudio(selected);
      clearSelection();
    });
    // Optional split chevron: choose an existing project instead of a new one.
    var bulkChevron = document.createElement("button");
    bulkChevron.type = "button";
    bulkChevron.id = "bulkStudioMoreBtn";
    bulkChevron.className = "uk-btn uk-btn-primary uk-btn-sm studio-split-chevron";
    bulkChevron.title = "기존 프로젝트에 추가";
    bulkChevron.setAttribute("aria-label", "기존 프로젝트에 추가");
    bulkChevron.setAttribute("aria-haspopup", "menu");
    bulkChevron.textContent = "▾";
    bulkChevron.addEventListener("click", function (ev) {
      ev.stopPropagation();
      var selected = state.items.filter(function (it) { return state.selectedIds.has(it.id); });
      if (!selected.length) return;
      if (studioTargetPop) { closeStudioTargetPopover(); return; }
      openStudioTargetPopover(bulkChevron, selected);
    });
    bulkStudioBtn.insertAdjacentElement("afterend", bulkChevron);
  }

  if (bulkClearBtn) bulkClearBtn.addEventListener("click", clearSelection);
  if (bulkCollectionBtn) bulkCollectionBtn.addEventListener("click", function () {
    if (collectionAddTarget) {
      var target = collectionAddTarget;
      var ids = Array.from(state.selectedIds);
      if (!ids.length) return;
      collectionAddTarget = null;
      Promise.all(ids.map(function (mid) { return window.VP_API.addToCollection(target.id, mid); })).then(function () {
        clearSelection();
        markMediaCacheDirty();
        refreshSidebarCollections();
        openCollectionDetail(target);
        showToast("'" + target.name + "'에 " + ids.length + "개를 추가했습니다");
      }).catch(function (err) {
        showToast((err && err.message) || "컬렉션 추가 실패", true);
      });
      return;
    }
    openCollectionPickerModal(Array.from(state.selectedIds), bulkCollectionBtn);
  });
  if (bulkDownloadBtn) bulkDownloadBtn.addEventListener("click", function () {
    var ids = Array.from(state.selectedIds);
    if (!ids.length) return;
    window.VP_API.downloadZip({ media_ids: ids }).catch(function (err) { showToast(err.message || "다운로드 실패", true); });
  });
  var duplicatesCtrl = (window.VP_DUPLICATES && typeof window.VP_DUPLICATES.createDuplicatesController === "function")
    ? window.VP_DUPLICATES.createDuplicatesController({
        toast: showToast,
        onChanged: function () { if (typeof loadLibrary === "function") loadLibrary(); },
      })
    : null;
  if (duplicatesBtn && duplicatesCtrl) {
    duplicatesBtn.addEventListener("click", function () { duplicatesCtrl.open(); });
  }
  if (bulkTrashBtn) bulkTrashBtn.addEventListener("click", function () {
    var ids = Array.from(state.selectedIds);
    clearSelection();
    var targets = state.items.filter(function (m) { return ids.indexOf(m.id) !== -1; });
    if (targets.length) optimisticBulkTrash(targets);
  });

  var userSessionGen = 0;
  var collectionsLoadedOnce = false;

  // Capture the session when a request starts. The returned check is false after
  // logout or an account switch, so late responses cannot reach another account.
  function captureUserSession() {
    var gen = userSessionGen;
    var userId = state.user && state.user.id !== undefined && state.user.id !== null
      ? String(state.user.id) : null;
    return function () {
      if (!state.user || gen !== userSessionGen) return false;
      var currentId = state.user.id !== undefined && state.user.id !== null
        ? String(state.user.id) : null;
      return currentId === userId;
    };
  }

  function activeMediaGrid() {
    if (state.view === "collections" && openedCollection()) return collectionMediaGrid;
    return mediaGrid;
  }

  function canInsertUploadIntoCurrentGrid(target) {
    var opened = openedCollection();
    var inLib = state.view === "library" && !state.similarSource;
    var inCol = state.view === "collections" && Boolean(opened);
    if (!inLib && !inCol) return false;
    if (inCol && target && target.collectionId && target.collectionId !== opened.id) return false;
    if (inCol && (!target || !target.collectionId)) return false;
    if (state.search || state.keywordQuery) return false;
    var sort = state.sort || (state.filters && state.filters.sort) || "newest";
    if (sort !== "newest") return false;
    // F077: with a filter on, the upload response is not enough to know whether
    // the new item matches (dates, size, collection state), so let the server
    // re-list the filtered view instead of inserting it blindly.
    return !hasActiveLibraryFilter();
  }

  function hasActiveLibraryFilter() {
    var f = state.filters || {};
    var lists = ["kinds", "orientations", "qualities", "states"];
    if (lists.some(function (k) { return Array.isArray(f[k]) && f[k].length > 0; })) return true;
    var vals = ["date_from", "date_to", "min_duration", "max_duration", "min_size_mb", "max_size_mb", "camera", "tag", "collection_id"];
    if (vals.some(function (k) { return f[k] !== undefined && f[k] !== null && f[k] !== ""; })) return true;
    if (peopleCtrl && state.view === "library" && peopleCtrl.getSelectedPersonIds().length) return true;
    return false;
  }

  function syncActiveMediaCache() {
    if (!isMediaListView()) return;
    var params = buildMediaQueryParams();
    var cacheKey = state.view + "::" + JSON.stringify(params);
    var sig = computeItemsSignature(state.items);
    mediaViewCache[cacheKey] = { items: state.items.slice(), sig: sig, fetchedAt: Date.now() };
    lastRenderedCacheKey = cacheKey;
    lastRenderedSignature = sig;
    viewCount.textContent = libraryTotalCount() + "개";
    if (libraryEmpty && state.view !== "collections") libraryEmpty.hidden = state.items.length > 0;
  }

  // ===== OPTIMISTIC UI MUTATIONS (instant surgical DOM update + session-safe rollback!) =====
  function optimisticToggleFavorite(item) {
    var gen = userSessionGen;
    var prev = !!item.favorite;
    item.favorite = !prev;
    var patched = window.VP_VIEWS && window.VP_VIEWS.patchCardFavorite
      ? window.VP_VIEWS.patchCardFavorite(activeMediaGrid(), item.id, item.favorite)
      : false;
    if (!patched) renderCurrentMediaGrid({ partial: true });
    syncActiveMediaCache();
    // F078: in the favorites filter, un-favoriting removes the card and updates the count.
    var favStates = (state.filters && state.filters.states) || [];
    if (!item.favorite && favStates.indexOf("favorite") >= 0 && isMediaListView()) {
      state.items = state.items.filter(function (m) { return m.id !== item.id; });
      if (mediaPage.total !== null && mediaPage.total > 0) mediaPage.total -= 1;
      markMediaCacheDirty();
      renderCurrentMediaGrid({ partial: true });
    }
    return window.VP_API.patchMedia(item.id, { favorite: item.favorite }).catch(function (err) {
      if (gen !== userSessionGen) return;
      item.favorite = prev;
      var rolled = window.VP_VIEWS && window.VP_VIEWS.patchCardFavorite
        ? window.VP_VIEWS.patchCardFavorite(activeMediaGrid(), item.id, prev)
        : false;
      if (!rolled) renderCurrentMediaGrid({ partial: true });
      syncActiveMediaCache();
      showToast(err.message || "즐겨찾기 변경 실패", true);
    });
  }

  function optimisticBulkTrash(items) {
    if (!items || !items.length) return;
    var gen = userSessionGen;
    var prevItems = state.items.slice();
    var ids = items.map(function (m) { return m.id; });
    ids.forEach(function (id) {
      if (window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict) window.VP_MEDIA_CACHE.evict(id);
    });
    var idSet = new Set(ids);
    state.items = state.items.filter(function (m) { return !idSet.has(m.id); });
    if (state.view !== "trash" && mediaPage.total !== null) {
      mediaPage.total = Math.max(state.items.length, mediaPage.total - ids.length);
    }
    if (window.VP_VIEWS && window.VP_VIEWS.removeCardsFromGrid) {
      window.VP_VIEWS.removeCardsFromGrid(activeMediaGrid(), ids);
    } else {
      renderCurrentMediaGrid({ partial: true });
    }
    syncActiveMediaCache();
    var trashMsg = ids.length === 1 ? "휴지통으로 이동했습니다" : (ids.length + "개를 휴지통으로 이동했습니다");
    if (window.UIKit && window.UIKit.showUndoToast) {
      window.UIKit.showUndoToast({
        message: trashMsg,
        durationMs: 5000,
        onUndo: function () {
          Promise.all(ids.map(function (id) { return window.VP_API.restoreMedia(id); })).then(function () {
            if (gen !== userSessionGen) return;
            loadMediaView({ force: true });
            refreshSidebarCollections().then(refreshCollectionsOverviewIfVisible);
            showToast("휴지통 이동을 취소했습니다");
          }).catch(function () {});
        },
      });
    } else {
      showToast(trashMsg);
    }
    Promise.all(ids.map(function (id) { return window.VP_API.deleteMedia(id, false); })).then(function () {
      if (gen !== userSessionGen) return;
      refreshSidebarCollections().then(refreshCollectionsOverviewIfVisible);
    }).catch(function (err) {
      if (gen !== userSessionGen) return;
      state.items = prevItems;
      renderCurrentMediaGrid({ partial: true });
      syncActiveMediaCache();
      refreshSidebarCollections().then(refreshCollectionsOverviewIfVisible);
      showToast(err.message || "휴지통 이동 실패", true);
    });
  }

  function optimisticTrashMedia(item) {
    if (!item) return;
    optimisticBulkTrash([item]);
  }

  function refreshCollectionsOverviewIfVisible() {
    if (state.view === "collections" && !state.activeCollection && !collectionsGrid.hidden) {
      renderCollectionsGridNow();
    }
  }

  function optimisticRestoreMedia(item) {
    var prevTrash = state.trashItems.slice();
    state.trashItems = state.trashItems.filter(function (m) { return m.id !== item.id; });
    renderTrashGrid();
    showToast("복원했습니다");
    window.VP_API.restoreMedia(item.id).then(function () {
      refreshSidebarCollections();
    }).catch(function (err) {
      state.trashItems = prevTrash;
      renderTrashGrid();
      showToast(err.message || "복원 실패", true);
    });
  }

  function optimisticPermanentDelete(item) {
    if (item && item.id && window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict) {
      window.VP_MEDIA_CACHE.evict(item.id);
    }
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
      '<div class="modal-actions"><button type="submit" class="uk-btn uk-btn-primary uk-btn-sm">저장</button></div>';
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

  function openCollectionPickerModal(mediaIds, anchorEl) {
    if (!mediaIds || !mediaIds.length) return;
    function renderPicker(cols) {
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
        var nameSpan = document.createElement("span");
        nameSpan.textContent = col.name;
        var countSpan = document.createElement("span");
        countSpan.className = "col-pick-count";
        countSpan.textContent = String(col.item_count || 0) + "개";
        row.appendChild(nameSpan);
        var tail = document.createElement("span");
        tail.className = "col-pick-tail";
        var chev = document.createElement("span");
        chev.className = "col-pick-chev";
        chev.setAttribute("aria-hidden", "true");
        chev.textContent = "›";
        tail.appendChild(countSpan);
        tail.appendChild(chev);
        row.appendChild(tail);
        row.addEventListener("click", function () {
          var gen = userSessionGen;
          var prevCount = col.item_count || 0;
          closeModal();
          clearSelection();
          // Optimistic instant count + toast update (0ms)
          adjustCollectionCount(col.id, mediaIds.length);
          refreshCollectionsOverviewIfVisible();
          showToast("'" + col.name + "'에 추가했습니다");
          Promise.all(mediaIds.map(function (mid) {
            return window.VP_API.addToCollection(col.id, mid);
          })).then(function () {
            if (gen !== userSessionGen) return;
            markMediaCacheDirty();
            // F079: items added to a collection leave the "uncollected" filter result.
            var st = (state.filters && state.filters.states) || [];
            if (st.indexOf("uncollected") >= 0 && state.view === "library") refreshGridPartial();
            refreshSidebarCollections().then(function () {
              if (gen !== userSessionGen) return;
              refreshCollectionsOverviewIfVisible();
              var opened = openedCollection();
              if (opened && opened.id === col.id) refreshGridPartial();
            });
          }).catch(function (err) {
            if (gen !== userSessionGen) return;
            col.item_count = prevCount;
            renderSidebarCollections();
            refreshCollectionsOverviewIfVisible();
            showToast(err.message || "컬렉션 추가 실패", true);
          });
        });
        list.appendChild(row);
      });
      // F116: show which collections already contain the selected item(s), with remove.
      var selectedMedia = mediaIds.map(function (mid) {
        return (state.items || []).concat(state.trashItems || []).find(function (m) { return m && m.id === mid; });
      }).filter(Boolean);
      if (selectedMedia.length === mediaIds.length) {
        list.querySelectorAll(".col-pick-row").forEach(function (row, i) {
          var col = cols[i];
          if (!col) return;
          var inAll = selectedMedia.every(function (m) {
            return Array.isArray(m.collection_ids) && m.collection_ids.indexOf(col.id) >= 0;
          });
          if (!inAll) return;
          row.classList.add("is-member");
          row.setAttribute("data-testid", "collection-pick-member");
          var mark = document.createElement("span");
          mark.className = "col-pick-check";
          mark.textContent = "✓ 포함됨 · 눌러서 빼기";
          row.appendChild(mark);
          row.addEventListener("click", function (ev) {
            ev.stopImmediatePropagation();
            closeModal();
            Promise.all(mediaIds.map(function (mid) {
              return window.VP_API.removeFromCollection(col.id, mid);
            })).then(function () {
              selectedMedia.forEach(function (m) {
                m.collection_ids = (m.collection_ids || []).filter(function (c) { return c !== col.id; });
              });
              markMediaCacheDirty();
              refreshSidebarCollections();
              if (window.UIKit && window.UIKit.showUndoToast) {
                window.UIKit.showUndoToast({
                  message: "'" + col.name + "'에서 뺐습니다",
                  durationMs: 5000,
                  onUndo: function () {
                    Promise.all(mediaIds.map(function (mid) { return window.VP_API.addToCollection(col.id, mid); })).then(function () {
                      selectedMedia.forEach(function (m) {
                        if (!Array.isArray(m.collection_ids)) m.collection_ids = [];
                        if (m.collection_ids.indexOf(col.id) < 0) m.collection_ids.push(col.id);
                      });
                      markMediaCacheDirty();
                      loadMediaView({ force: true });
                      refreshSidebarCollections();
                    }).catch(function () {});
                  },
                });
              } else {
                showToast("'" + col.name + "'에서 뺐습니다");
              }
              var opened = openedCollection();
              if (opened && opened.id === col.id) refreshGridPartial();
            }).catch(function (err) {
              showToast((err && err.message) || "컬렉션에서 빼기 실패", true);
            });
          }, true);
        });
      }

      // F114: create a new collection straight from the picker and add the selection.
      var newRow = document.createElement("button");
      newRow.type = "button";
      newRow.className = "col-pick-row col-pick-new";
      newRow.setAttribute("data-testid", "collection-pick-new");
      newRow.textContent = "+ 새 컬렉션 만들어 추가";
      newRow.addEventListener("click", function () {
        var name = window.prompt("새 컬렉션 이름");
        if (!name || !name.trim()) return;
        closeModal();
        window.VP_API.createCollection(name.trim()).then(function (created) {
          var cid = created && (created.id || (created.collection && created.collection.id));
          if (!cid) throw new Error("컬렉션 생성 실패");
          return Promise.all(mediaIds.map(function (mid) { return window.VP_API.addToCollection(cid, mid); }));
        }).then(function () {
          clearSelection();
          markMediaCacheDirty();
          refreshSidebarCollections().then(refreshCollectionsOverviewIfVisible);
          showToast("'" + name.trim() + "' 컬렉션을 만들고 추가했습니다");
        }).catch(function (err) {
          showToast((err && err.message) || "컬렉션 생성 실패", true);
        });
      });
      modalCard.appendChild(list);
      modalCard.appendChild(newRow);
      presentAnchoredModal(anchorEl, { width: 320, maxHeight: 440 });
    }

    // Open instantly from cached state.collections (0ms!); silently refresh in background
    if (collectionsLoadedOnce || (state.collections && state.collections.length)) {
      renderPicker(state.collections || []);
      refreshSidebarCollections();
    } else {
      window.VP_API.listCollections().then(function (res) {
        state.collections = (res && res.items) || [];
        collectionsLoadedOnce = true;
        renderSidebarCollections();
        renderPicker(state.collections);
      }).catch(function () {});
    }
  }

  function openNewCollectionModal(anchorEl) {
    modalCard.textContent = "";
    var h = document.createElement("h2");
    h.className = "modal-title";
    h.textContent = "새 컬렉션";
    modalCard.appendChild(h);

    var form = document.createElement("form");
    form.className = "login-form";
    form.innerHTML =
      '<label class="field"><span>컬렉션 이름</span><input id="newColNameIn" type="text" required maxlength="80" placeholder="예: 하이라이트" /></label>' +
      '<div class="modal-actions"><button type="submit" class="uk-btn uk-btn-primary uk-btn-sm">만들기</button></div>';
    modalCard.appendChild(form);
    var nameIn = form.querySelector("#newColNameIn");

    form.addEventListener("submit", function (e) {
      e.preventDefault();
      var name = nameIn.value.trim();
      if (!name) return;
      var gen = userSessionGen;
      closeModal();
      // Optimistic instant collection creation (0ms in both sidebar & Collections grid)
      var tempId = "tmp-col-" + Date.now() + "-" + Math.random().toString(36).slice(2, 6);
      var tempCol = { id: tempId, name: name, item_count: 0, cover_thumb_urls: [], _optimistic: true };
      var prevCols = state.collections.slice();
      state.collections = [tempCol].concat(state.collections);
      collectionsLoadedOnce = true;
      renderSidebarCollections();
      refreshCollectionsOverviewIfVisible();
      if (state.view === "collections" && !openedCollection()) {
        viewCount.textContent = (state.collections.length + 1) + "개";
      }
      showToast("컬렉션을 만들었습니다");
      window.VP_API.createCollection(name).then(function (created) {
        if (gen !== userSessionGen) return;
        var idx = state.collections.findIndex(function (c) { return c.id === tempId; });
        if (created && created.id) {
          if (idx >= 0) state.collections[idx] = Object.assign({ item_count: 0, cover_thumb_urls: [] }, created);
          else state.collections.unshift(created);
        }
        renderSidebarCollections();
        refreshCollectionsOverviewIfVisible();
      }).catch(function (err) {
        if (gen !== userSessionGen) return;
        state.collections = prevCols;
        renderSidebarCollections();
        refreshCollectionsOverviewIfVisible();
        if (state.view === "collections" && !openedCollection()) {
          viewCount.textContent = (state.collections.length + 1) + "개";
        }
        showToast(err.message || "컬렉션 생성 실패", true);
      });
    });

    presentAnchoredModal(anchorEl, { width: 320, maxHeight: 360 });
    nameIn.focus();
  }

  // ===== DATA LOADERS & PERSISTENT SHELL TAB ROUTING =====
  var KEYWORD_CHIP_LIMIT = 8;
  var allKeywords = [];
  var keywordsExpanded = false;

  function renderKeywordChips() {
    keywordChips.textContent = "";
    var visible = keywordsExpanded ? allKeywords : allKeywords.slice(0, KEYWORD_CHIP_LIMIT);
    visible.forEach(function (kw) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip" + (state.keywordQuery === kw.query ? " active" : "");
      btn.setAttribute("data-keyword", kw.query);
      btn.textContent = kw.label;
      btn.addEventListener("click", function () {
        state.keywordQuery = state.keywordQuery === kw.query ? "" : kw.query;
        syncFilterChipStates();
        loadMediaView({ force: true });
      });
      keywordChips.appendChild(btn);
    });
    if (allKeywords.length > KEYWORD_CHIP_LIMIT) {
      var more = document.createElement("button");
      more.type = "button";
      more.id = "keywordMoreBtn";
      more.className = "chip keyword-more-btn";
      more.textContent = keywordsExpanded
        ? "접기"
        : ("+" + (allKeywords.length - KEYWORD_CHIP_LIMIT) + " 더보기");
      more.addEventListener("click", function () {
        keywordsExpanded = !keywordsExpanded;
        renderKeywordChips();
      });
      keywordChips.appendChild(more);
    }
  }

  function loadKeywords() {
    return window.VP_API.listKeywords(24).then(function (res) {
      allKeywords = res.items || [];
      renderKeywordChips();
    }).catch(function () {});
  }

  function syncFilterChipStates() {
    var f = state.filters || {};
    var kinds = Array.isArray(f.kinds) ? f.kinds : [];
    var hasExtra = Boolean(
      (f.orientations && f.orientations.length) ||
      (f.qualities && f.qualities.length) ||
      (f.states && f.states.length) ||
      state.keywordQuery
    );
    document.querySelectorAll("[data-filter-kind]").forEach(function (b) {
      var k = b.getAttribute("data-filter-kind");
      if (k === "all") {
        b.classList.toggle("active", kinds.length === 0 && !hasExtra);
      } else {
        b.classList.toggle("active", kinds.indexOf(k) !== -1);
      }
    });
    keywordChips.querySelectorAll("[data-keyword]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-keyword") === state.keywordQuery);
    });
  }

  function renderCurrentMediaGrid(opts) {
    opts = opts || {};
    if (typeof setMediaLoading === "function") setMediaLoading(false);
    var grid = state.view === "collections" ? collectionMediaGrid : mediaGrid;
    var empty = state.view === "collections" ? collectionsEmpty : libraryEmpty;
    viewCount.textContent = libraryTotalCount() + "개";
    if (empty) {
      empty.hidden = state.items.length > 0;
      if (state.items.length === 0 && state.view === "library" && state.search && state.search.trim()) {
        var et = empty.querySelector(".empty-title");
        if (et) et.textContent = "결과 없음";
      } else if (state.view === "library") {
        var et2 = empty.querySelector(".empty-title");
        if (et2) et2.textContent = "표시할 항목이 없습니다";
      }
    }
    var simSec = document.getElementById("librarySimilarSection");
    var simGrid = document.getElementById("librarySimilarGrid");
    var simCnt = document.getElementById("librarySimilarCount");
    if (simSec && simGrid) {
      var simList = (state.view === "library" && state.items.length === 0 && Array.isArray(state.similarItems)) ? state.similarItems : [];
      simSec.hidden = simList.length === 0;
      if (simCnt) simCnt.textContent = simList.length ? (simList.length + "개") : "";
      if (simList.length > 0) {
        window.VP_VIEWS.renderMediaGrid(simGrid, simList, {
          partial: false,
          groupByDate: false,
          selectedIds: state.selectedIds,
          onOpenMedia: function (item) { openMediaItem(item); },
          onOpenEdit: function (item) { openMediaItem(item, { enterEdit: true }); },
          onToggleFavorite: optimisticToggleFavorite,
          onCardMenu: openMediaCardMenu,
        });
      } else {
        simGrid.textContent = "";
      }
    }
    var curSort = state.sort || (state.filters && state.filters.sort) || "newest";
    // F076: similar results are ranked, not chronological, so date groups would repeat.
    var useDateGroup = state.view === "library" && !state.similarSource && (curSort === "newest" || curSort === "oldest");
    window.VP_VIEWS.renderMediaGrid(grid, state.items, {
      partial: !!opts.partial,
      changedIds: opts.changedIds || [],
      groupByDate: useDateGroup,
      selectedIds: state.selectedIds,
      onAnchorSelect: function (idx) { state.lastSelectedIdx = idx; },
      onToggleSelect: toggleSelect,
      onOpenMedia: function (item) { openMediaItem(item); },
      onOpenEdit: function (item) { openMediaItem(item, { enterEdit: true }); },
      onAddToStudio: function (item) { addItemsToStudio([item]); },
      onAddToStudioExisting: function (item, anchor) { openStudioTargetPopover(anchor, [item]); },
      onToggleFavorite: optimisticToggleFavorite,
      onCardMenu: openMediaCardMenu,
      dateCounts: mediaPage.key ? mediaPage.dateCounts : null,
      hasMoreRemote: !!mediaPage.hasMore,
      onNeedMore: function () { loadNextMediaPage(); },
    });
    if (studioPicker) decorateStudioPickerCards();
  }

  // Item menu shared by Library and Collection detail ("더보기" button or right-click).
  // Inside a collection it also offers "컬렉션에서 빼기", kept separate from trashing.
  function openMediaCardMenu(item, x, y) {
    closeCollectionContextMenu();
    var menu = document.createElement("div");
    menu.className = "vp-context-menu";
    menu.id = "mediaCardMenu";
    menu.setAttribute("role", "menu");
    function addItem(text, danger, fn) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "vp-context-item" + (danger ? " danger" : "");
      b.setAttribute("role", "menuitem");
      b.textContent = text;
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeCollectionContextMenu();
        fn();
      });
      menu.appendChild(b);
    }
    addItem("정보 / 이름 수정", false, function () { openMetaModal(item); });
    addItem("컬렉션에 추가", false, function () { openCollectionPickerModal([item.id]); });
    var col = openedCollection();
    if (col) {
      addItem("컬렉션에서 빼기", false, function () { optimisticRemoveFromCollection(col, item); });
    }
    addItem("휴지통으로 이동", true, function () { optimisticTrashMedia(item); });
    document.body.appendChild(menu);
    var rect = menu.getBoundingClientRect();
    var vw = document.documentElement.clientWidth || window.innerWidth;
    var vh = document.documentElement.clientHeight || window.innerHeight;
    menu.style.left = Math.max(8, Math.min(x, vw - rect.width - 8)) + "px";
    menu.style.top = Math.max(8, Math.min(y, vh - rect.height - 8)) + "px";
    collectionMenu = menu;
    setTimeout(function () {
      document.addEventListener("pointerdown", function onDown(ev) {
        if (collectionMenu && !collectionMenu.contains(ev.target)) closeCollectionContextMenu();
        document.removeEventListener("pointerdown", onDown, true);
      }, true);
    }, 0);
  }

  function optimisticRemoveFromCollection(col, item) {
    var gen = userSessionGen;
    var prevItems = state.items.slice();
    state.items = state.items.filter(function (m) { return m.id !== item.id; });
    if (mediaPage.total !== null) mediaPage.total = Math.max(state.items.length, mediaPage.total - 1);
    if (window.VP_VIEWS && window.VP_VIEWS.removeCardsFromGrid) {
      window.VP_VIEWS.removeCardsFromGrid(activeMediaGrid(), [item.id]);
    } else {
      renderCurrentMediaGrid({ partial: true });
    }
    syncActiveMediaCache();
    adjustCollectionCount(col.id, -1);
    // F118: removing from a collection can be undone for a few seconds.
    if (window.UIKit && window.UIKit.showUndoToast) {
      window.UIKit.showUndoToast({
        message: "'" + col.name + "'에서 뺐습니다",
        durationMs: 5000,
        onUndo: function () {
          window.VP_API.addToCollection(col.id, item.id).then(function () {
            if (gen !== userSessionGen) return;
            state.items = prevItems;
            markMediaCacheDirty();
            renderCurrentMediaGrid({ partial: true });
            syncActiveMediaCache();
            adjustCollectionCount(col.id, 1);
            refreshSidebarCollections();
            showToast("컬렉션에서 빼기를 취소했습니다");
          }).catch(function () {});
        },
      });
    } else {
      showToast("'" + col.name + "'에서 뺐습니다");
    }
    window.VP_API.removeFromCollection(col.id, item.id).then(function () {
      if (gen !== userSessionGen) return;
      refreshSidebarCollections();
    }).catch(function (err) {
      if (gen !== userSessionGen) return;
      state.items = prevItems;
      renderCurrentMediaGrid({ partial: true });
      syncActiveMediaCache();
      refreshSidebarCollections();
      showToast(err.message || "컬렉션에서 빼기 실패", true);
    });
  }

  // Update sidebar/overview counts immediately, then reconcile with the server.
  function adjustCollectionCount(colId, delta) {
    (state.collections || []).forEach(function (c) {
      if (c.id === colId) c.item_count = Math.max(0, (c.item_count || 0) + delta);
    });
    renderSidebarCollections();
    if (state.view === "collections" && !state.activeCollection && !collectionsGrid.hidden) {
      renderCollectionsGridNow();
    }
  }

  // Monotonic sequence + AbortController: a newer list request cancels the previous
  // one, and a slow stale response can never overwrite the latest list.
  var mediaLoadSeq = 0;
  var mediaLoadAbort = null;
  var mediaActiveRequest = null;

  function trackMediaRequest(promise, cacheKey, seq) {
    var entry = { promise: Promise.resolve(promise), key: cacheKey, seq: seq, session: captureUserSession() };
    mediaActiveRequest = entry;
    function done() {
      if (mediaActiveRequest === entry) mediaActiveRequest = null;
    }
    entry.promise.then(done, done);
    return promise;
  }

  // True while the Library list request started by loadMediaView is pending.
  var mediaListInFlight = false;
  var MEDIA_LIST_TIMEOUT_MS = 20000;

  function cancelMediaLoad() {
    mediaLoadSeq++;
    mediaListInFlight = false;
    if (mediaLoadAbort) {
      mediaLoadAbort.abort();
      mediaLoadAbort = null;
    }
  }

  var mediaViewCache = {};
  var mediaCacheDirty = false;
  var lastRenderedCacheKey = "";
  var lastRenderedSignature = "";
  var MEDIA_CACHE_FRESH_MS = 8000;

  function markMediaCacheDirty() {
    mediaCacheDirty = true;
    mediaViewCache = {};
  }

  function computeItemsSignature(items) {
    if (!Array.isArray(items) || !items.length) return "0";
    var parts = [String(items.length)];
    var step = Math.max(1, Math.floor(items.length / 40));
    for (var i = 0; i < items.length; i += step) {
      var it = items[i];
      parts.push(it.id + ":" + (it.favorite ? 1 : 0) + ":" + (it.title || "") + ":" + (it.edited_at || ""));
    }
    var last = items[items.length - 1];
    parts.push("L:" + last.id + ":" + (last.favorite ? 1 : 0));
    return parts.join("|");
  }

  function buildMediaQueryParams() {
    var f = state.filters || {};
    var params = {
      sort: state.sort || f.sort || "newest",
      filter: state.view === "edited" ? "edited" : "all",
    };
    var opened = openedCollection();
    if (opened) params.collection_id = opened.id;
    if (f.kinds && f.kinds.length) params.kinds = f.kinds.join(",");
    if (f.orientations && f.orientations.length) params.orientations = f.orientations.join(",");
    if (f.qualities && f.qualities.length) params.qualities = f.qualities.join(",");
    if (f.states && f.states.length) params.states = f.states.join(",");
    if (f.date_from) params.date_from = f.date_from;
    if (f.date_to) params.date_to = f.date_to;
    if (f.date_from || f.date_to) params.tz_offset_min = new Date().getTimezoneOffset();
    if (f.min_duration !== "" && f.min_duration !== undefined) params.min_duration = f.min_duration;
    if (f.max_duration !== "" && f.max_duration !== undefined) params.max_duration = f.max_duration;
    if (f.min_size_mb !== "" && f.min_size_mb !== undefined) params.min_size_mb = f.min_size_mb;
    if (f.max_size_mb !== "" && f.max_size_mb !== undefined) params.max_size_mb = f.max_size_mb;
    if (f.camera) params.camera = f.camera;
    if (f.tag) params.tag = f.tag;
    if (!opened && f.collection_id) params.collection_id = f.collection_id;
    var q = [state.search, state.keywordQuery].filter(Boolean).join(" ").trim();
    if (q) params.q = q;
    var selectedPids = peopleCtrl && state.view === "library" ? peopleCtrl.getSelectedPersonIds() : [];
    if (selectedPids.length) params.person_ids = selectedPids.join(",");
    return params;
  }

  function updateSimilarBanner(count) {
    if (!similarResultBanner) return;
    if (!state.similarSource || state.view !== "library") {
      similarResultBanner.hidden = true;
      return;
    }
    similarResultBanner.hidden = false;
    if (similarResultLabel) {
      similarResultLabel.textContent = "유사 영상 결과 · " + count + "개";
    }
  }

  function clearSimilarSource(reload) {
    if (!state.similarSource) return;
    state.similarSource = null;
    updateSimilarBanner(0);
    if (reload) loadMediaView({ force: true });
  }

  if (similarResultClearBtn) {
    similarResultClearBtn.addEventListener("click", function () {
      clearSimilarSource(true);
    });
  }

  // Client-side mirror of the /api/media filter rules, used for result sets that
  // come from other endpoints (similar videos). Groups OR inside, AND across groups.
  function applyClientFilters(items, f) {
    f = f || {};
    function isPhoto(m) { return m.media_kind === "photo" || String(m.mime_type || "").indexOf("image/") === 0; }
    function isAudio(m) { return m.media_kind === "audio" || String(m.mime_type || "").indexOf("audio/") === 0; }
    function localDay(m) {
      var s = String(m.taken_at || m.created_at || m.ingested_at || "");
      if (!s) return "";
      if (/[zZ]$|[+-]d{2}:?d{2}$/.test(s) && !m.taken_at) {
        var d = new Date(s);
        if (!isNaN(d.getTime())) {
          return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
        }
      }
      return s.slice(0, 10);
    }
    return items.filter(function (m) {
      if (f.kinds && f.kinds.length) {
        var kind = isPhoto(m) ? "photo" : (isAudio(m) ? "audio" : "video");
        if (f.kinds.indexOf(kind) < 0) return false;
      }
      var w = Number(m.width) || 0, h = Number(m.height) || 0;
      if (f.orientations && f.orientations.length) {
        var okO = f.orientations.some(function (o) {
          if (!w || !h) return false;
          if (o === "vertical") return h > w && (h - w) * 20 > h;
          if (o === "horizontal") return w > h && (w - h) * 20 > w;
          if (o === "square") return Math.abs(w - h) * 20 <= Math.max(w, h);
          return false;
        });
        if (!okO) return false;
      }
      if (f.qualities && f.qualities.length) {
        var dur = Number(m.duration_sec) || 0;
        var shortSide = Math.min(w, h);
        var okQ = f.qualities.some(function (qq) {
          if (qq === "4k") return w > 0 && h > 0 && shortSide >= 2160;
          if (qq === "1080p") return w > 0 && h > 0 && shortSide >= 1080;
          if (qq === "short") return !isPhoto(m) && !isAudio(m) && dur > 0 && dur <= 60;
          if (qq === "long") return !isPhoto(m) && !isAudio(m) && dur >= 180;
          return false;
        });
        if (!okQ) return false;
      }
      if (f.states && f.states.length) {
        var okS = f.states.some(function (s) {
          if (s === "favorite") return !!m.favorite;
          if (s === "edited") return !!(m.parent_media_id || m.edited_at);
          if (s === "uncollected") return !(m.collection_ids && m.collection_ids.length);
          return false;
        });
        if (!okS) return false;
      }
      var day = localDay(m);
      if (f.date_from && day && day < f.date_from) return false;
      if (f.date_to && day && day > f.date_to) return false;
      if (f.camera && String(m.camera_model || "").trim().toLowerCase() !== String(f.camera).trim().toLowerCase()) return false;
      if (f.tag) {
        var want = String(f.tag).replace(/^#/, "").trim().toLowerCase();
        var tags = (m.tags || []).map(function (x) { return String(x).toLowerCase(); });
        if (tags.indexOf(want) < 0) return false;
      }
      if (f.min_size_mb !== "" && f.min_size_mb !== undefined && f.min_size_mb !== null) {
        if ((Number(m.plain_size) || 0) < Number(f.min_size_mb) * 1024 * 1024) return false;
      }
      return true;
    });
  }

  function sortClientItems(items, sort) {
    var arr = items.slice();
    function ts(m) { return String(m.taken_at || m.ingested_at || ""); }
    if (sort === "oldest") arr.sort(function (a, b) { return ts(a).localeCompare(ts(b)); });
    else if (sort === "title") arr.sort(function (a, b) { return String(a.title || "").toLowerCase().localeCompare(String(b.title || "").toLowerCase()); });
    else if (sort === "duration") arr.sort(function (a, b) { return (Number(b.duration_sec) || 0) - (Number(a.duration_sec) || 0); });
    else if (sort === "duration_asc") arr.sort(function (a, b) { return (Number(a.duration_sec) || 0) - (Number(b.duration_sec) || 0); });
    else if (sort === "size") arr.sort(function (a, b) { return (Number(b.plain_size) || 0) - (Number(a.plain_size) || 0); });
    else if (sort === "size_asc") arr.sort(function (a, b) { return (Number(a.plain_size) || 0) - (Number(b.plain_size) || 0); });
    return arr;
  }

  // F086: show a loading hint while a list request is in flight.
  var mediaLoadingTimer = null;
  function setMediaLoading(on) {
    var grid = document.getElementById("mediaGrid");
    if (!grid) return;
    clearTimeout(mediaLoadingTimer);
    if (on) {
      mediaLoadingTimer = setTimeout(function () {
        grid.setAttribute("aria-busy", "true");
        grid.classList.add("is-loading");
      }, 120);
    } else {
      grid.removeAttribute("aria-busy");
      grid.classList.remove("is-loading");
    }
  }


  // ===== v1.7.2 first load: paged library list =====
  // The first paint asks for one page (MEDIA_PAGE_SIZE). Later pages follow
  // next_cursor when the grid scroll sentinel reaches the loaded end, or when a
  // feature needs the whole list (select all, collection ZIP, Shorts, audio list).
  var MEDIA_PAGE_SIZE = 120;
  var mediaPage = { key: "", cursor: null, hasMore: false, total: null, dateCounts: null, loading: null };

  function pagedParams(params) {
    var p = Object.assign({}, params, { paged: 1, limit: MEDIA_PAGE_SIZE, tz_offset_min: new Date().getTimezoneOffset() });
    return p;
  }

  function rememberPage(res, key) {
    mediaPage.key = key;
    mediaPage.cursor = res && res.next_cursor ? res.next_cursor : null;
    mediaPage.hasMore = !!(res && res.next_cursor);
    mediaPage.total = res && typeof res.matched_total === "number" ? res.matched_total : null;
    mediaPage.dateCounts = res && res.date_counts ? res.date_counts : null;
    mediaPage.loading = null;
  }

  function libraryTotalCount() {
    if (state.similarSource && state.view === "library") return state.items.length;
    if (mediaPage.total !== null && mediaPage.total !== undefined) return Math.max(mediaPage.total, state.items.length);
    return state.items.length;
  }


  // After the first page is painted, fetch the remaining pages one by one while
  // the browser is idle. Whole-list features then see the same list as before,
  // and the requests stay behind the first paint and visible thumbnails.
  var mediaPrefetchTimer = null;
  function scheduleMediaPrefetch() {
    if (mediaPrefetchTimer) {
      if (window.cancelIdleCallback) window.cancelIdleCallback(mediaPrefetchTimer);
      else clearTimeout(mediaPrefetchTimer);
      mediaPrefetchTimer = null;
    }
    if (!mediaPage.hasMore) return;
    var run = function () {
      mediaPrefetchTimer = null;
      if (!mediaPage.hasMore) return;
      loadNextMediaPage().then(function (ok) { if (ok) scheduleMediaPrefetch(); });
    };
    mediaPrefetchTimer = window.requestIdleCallback
      ? window.requestIdleCallback(run, { timeout: 1500 })
      : setTimeout(run, 200);
  }

  function loadNextMediaPage() {
    if (!mediaPage.hasMore || !mediaPage.cursor) return Promise.resolve(false);
    if (mediaPage.loading) return mediaPage.loading;
    var key = mediaPage.key;
    var params = pagedParams(buildMediaQueryParams());
    params.cursor = mediaPage.cursor;
    var seq = mediaLoadSeq;
    var session = captureUserSession();
    mediaPage.loading = window.VP_API.listMedia(params).then(function (res) {
      mediaPage.loading = null;
      if (seq !== mediaLoadSeq || key !== mediaPage.key || !session()) return false;
      var more = (res && res.items) || [];
      var seen = new Set(state.items.map(function (m) { return m.id; }));
      more.forEach(function (m) { if (m && !seen.has(m.id)) state.items.push(m); });
      mediaPage.cursor = res && res.next_cursor ? res.next_cursor : null;
      mediaPage.hasMore = !!(res && res.next_cursor);
      if (res && res.date_counts) mediaPage.dateCounts = res.date_counts;
      var cached = mediaViewCache[key];
      if (cached) {
        cached.items = state.items.slice();
        cached.page = { cursor: mediaPage.cursor, hasMore: mediaPage.hasMore, total: mediaPage.total, dateCounts: mediaPage.dateCounts };
      }
      renderCurrentMediaGrid({ partial: true });
      return true;
    }).catch(function () {
      mediaPage.loading = null;
      return false;
    });
    return mediaPage.loading;
  }

  function ensureAllMediaLoaded() {
    if (!mediaPage.hasMore) return Promise.resolve();
    return loadNextMediaPage().then(function () { return ensureAllMediaLoaded(); });
  }

  function loadMediaView(opts) {
    var before = mediaLoadSeq;
    var promise = startMediaViewLoad(opts);
    if (promise && mediaLoadSeq !== before) {
      var key = state.view + "::" + JSON.stringify(buildMediaQueryParams());
      return trackMediaRequest(promise, key, mediaLoadSeq);
    }
    return promise;
  }

  function startMediaViewLoad(opts) {
    opts = opts || {};
    setMediaLoading(true);
    if (state.similarSource && state.view === "library") {
      cancelMediaLoad();
      var sSeq = mediaLoadSeq;
      var srcId = state.similarSource.id;
      if (!window.VP_API || typeof window.VP_API.listSimilarMedia !== "function") {
        clearSimilarSource(false);
      } else {
        return window.VP_API.listSimilarMedia(srcId, 36).then(function (res) {
          if (sSeq !== mediaLoadSeq || !state.similarSource || state.similarSource.id !== srcId) return;
          // F076: similar results for a video are videos only.
          // F075: the active library filters also apply to similar results.
          var items = ((res && res.items) || []).filter(function (m) {
            return m && m.media_kind === "video";
          });
          items = applyClientFilters(items, state.filters || {});
          items = sortClientItems(items, state.sort || "newest");
          state.items = items;
          lastRenderedCacheKey = "similar::" + srcId;
          lastRenderedSignature = computeItemsSignature(items);
          renderCurrentMediaGrid();
          updateSimilarBanner(items.length);
        }).catch(function (err) {
          if (sSeq !== mediaLoadSeq) return;
          setMediaLoading(false);
          showToast((err && err.message) || "유사 영상을 불러오지 못했습니다", true);
        });
      }
    }
    updateSimilarBanner(0);
    // F074: person selection goes through the normal list query (buildMediaQueryParams
    // adds person_ids), so every other filter applies and there is no 80-item cap.
    var params = buildMediaQueryParams();
    var cacheKey = state.view + "::" + JSON.stringify(params);
    var cached = !mediaCacheDirty ? mediaViewCache[cacheKey] : null;

    // Instant synchronous render from cache on tab switch (zero blank flash / zero wait!)
    if (cached && !opts.force) {
      cancelMediaLoad();
      state.items = cached.items;
      if (cached.page) {
        mediaPage = { key: cacheKey, cursor: cached.page.cursor, hasMore: cached.page.hasMore, total: cached.page.total, dateCounts: cached.page.dateCounts, loading: null };
      } else {
        mediaPage = { key: "", cursor: null, hasMore: false, total: null, dateCounts: null, loading: null };
      }
      state.similarItems = cached.similarItems || [];
      if (lastRenderedCacheKey !== cacheKey || lastRenderedSignature !== cached.sig || !mediaGrid.children.length) {
        renderCurrentMediaGrid();
        lastRenderedCacheKey = cacheKey;
        lastRenderedSignature = cached.sig;
      } else {
        viewCount.textContent = libraryTotalCount() + "개";
        if (libraryEmpty) libraryEmpty.hidden = state.items.length > 0;
      }
      if (Date.now() - cached.fetchedAt < MEDIA_CACHE_FRESH_MS) {
        setMediaLoading(false);
        return Promise.resolve();
      }
    }

    cancelMediaLoad();
    var seq = mediaLoadSeq;
    var loadSession = captureUserSession();
    var pushStart = pushedMediaSeq;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    mediaLoadAbort = controller;
    mediaListInFlight = true;
    // A list request that never answers must not leave the grid dimmed forever.
    var timedOut = false;
    var timeoutId = controller ? setTimeout(function () {
      timedOut = true;
      controller.abort();
    }, MEDIA_LIST_TIMEOUT_MS) : 0;

    var paged = state.view === "library" || state.view === "edited" || (state.view === "collections" && !!openedCollection());
    var reqParams = paged ? pagedParams(params) : params;
    return window.VP_API.listMedia(reqParams, controller ? { signal: controller.signal } : undefined).then(function (res) {
      clearTimeout(timeoutId);
      if (seq === mediaLoadSeq) mediaListInFlight = false;
      if (seq !== mediaLoadSeq || !loadSession()) return;
      var items = replayPushedMedia(res.items || [], state.view, params, pushStart);
      var similarItems = res.similar_items || [];
      if (paged) rememberPage(res, cacheKey);
      else mediaPage = { key: "", cursor: null, hasMore: false, total: null, dateCounts: null, loading: null };
      scheduleMediaPrefetch();
      var sig = computeItemsSignature(items) + "::sim:" + computeItemsSignature(similarItems);
      mediaCacheDirty = false;
      mediaViewCache[cacheKey] = { items: items, similarItems: similarItems, sig: sig, fetchedAt: Date.now(),
        page: paged ? { cursor: mediaPage.cursor, hasMore: mediaPage.hasMore, total: mediaPage.total, dateCounts: mediaPage.dateCounts } : null };
      var changed = lastRenderedCacheKey !== cacheKey || lastRenderedSignature !== sig || !mediaGrid.children.length;
      state.items = items;
      state.similarItems = similarItems;
      if (changed) {
        renderCurrentMediaGrid();
        lastRenderedCacheKey = cacheKey;
        lastRenderedSignature = sig;
      } else {
        viewCount.textContent = libraryTotalCount() + "개";
        if (libraryEmpty) libraryEmpty.hidden = state.items.length > 0;
      }
      setMediaLoading(false);
    }).catch(function (err) {
      // Only the newest request may clear the loading state; a newer request owns it.
      clearTimeout(timeoutId);
      if (seq !== mediaLoadSeq) return;
      mediaListInFlight = false;
      setMediaLoading(false);
      if (timedOut && loadSession()) {
        showToast("목록을 불러오지 못했습니다. 다시 시도해 주세요", true);
        return;
      }
      if (!loadSession() || (err && err.name === "AbortError")) return;
      showToast(err.message || "목록을 불러오지 못했습니다", true);
    });
  }

  // ===== Push deltas: patch only the affected media, collection and people state. =====
  var pushedMedia = [];
  var pushedMediaSeq = 0;
  var pushRenderPending = false;
  var pushChangedCards = new Set();

  function pushedList(list, view, params, ev) {
    list = Array.isArray(list) ? list : [];
    var id = String(ev.entity_id);
    var index = list.findIndex(function (m) { return String(m.id) === id; });
    var item = ev.item || null;
    if (ev.type === "media_removed") item = null;

    var visible = !!item;
    if (view === "trash") {
      visible = !!item && !!item.deleted_at;
    } else if (item) {
      visible = !item.deleted_at;
      params = params || {};
      if (visible && (view === "edited" || params.filter === "edited")) {
        visible = !!(item.parent_media_id || item.edited_at);
      }
      if (visible && params.collection_id) {
        visible = (item.collection_ids || []).map(String).indexOf(String(params.collection_id)) !== -1;
      }
      if (visible) {
        var split = function (v) { return v ? String(v).split(",") : []; };
        var filters = {
          kinds: split(params.kinds),
          orientations: split(params.orientations),
          qualities: split(params.qualities),
          states: split(params.states),
          date_from: params.date_from || "",
          date_to: params.date_to || "",
          min_duration: params.min_duration === undefined ? "" : params.min_duration,
          max_duration: params.max_duration === undefined ? "" : params.max_duration,
          min_size_mb: params.min_size_mb === undefined ? "" : params.min_size_mb,
          max_size_mb: params.max_size_mb === undefined ? "" : params.max_size_mb,
          camera: params.camera || "",
          tag: params.tag || "",
        };
        visible = applyClientFilters([item], filters).length > 0;
      }
      if (visible && index < 0) {
        if (params.person_ids) visible = false;
        if (params.q) {
          var hay = [item.title, item.channel, item.description, item.source_name]
            .concat(item.tags || []).join(" ").toLowerCase();
          visible = String(params.q).toLowerCase().split(/\s+/).every(function (word) {
            return !word || hay.indexOf(word) !== -1;
          });
        }
      }
    }

    if (!visible && index < 0) return list;
    var out = list.slice();
    if (!visible) {
      out.splice(index, 1);
      return out;
    }
    if (index >= 0) out[index] = Object.assign({}, out[index], item);
    else out.unshift(item);
    var sort = (params && params.sort) || "newest";
    // Default library order is newest first, unlike sortClientItems' default.
    if (sort === "newest") {
      out.sort(function (a, b) { return String(b.taken_at || b.ingested_at || "").localeCompare(String(a.taken_at || a.ingested_at || "")); });
      return out;
    }
    return sortClientItems(out, sort);
  }

  function mediaDeltaFromCollection(ev) {
    if (!ev.media) return null;
    return { type: "media_updated", entity_id: ev.media.id, item: ev.media };
  }

  function flushPushRender() {
    pushRenderPending = false;
    if (!state.user) return;
    var changed = Array.from(pushChangedCards);
    pushChangedCards.clear();
    if (state.view === "trash") {
      renderTrashGrid();
      return;
    }
    if (!isMediaListView() || (state.view === "collections" && !openedCollection())) return;
    if (mediaListInFlight) return;
    var grid = activeMediaGrid();
    var wasLoading = grid && grid.getAttribute("aria-busy") === "true";
    renderCurrentMediaGrid({ partial: true, changedIds: changed });
    if (wasLoading) grid.setAttribute("aria-busy", "true");
  }

  function applyPushedMedia(ev, render) {
    if (!state.user) return;
    var id = String(ev.entity_id);
    if (render !== false) {
      pushedMedia.push({seq: ++pushedMediaSeq, ev: ev});
      if (pushedMedia.length > 500) pushedMedia.shift();
    }

    Object.keys(mediaViewCache).forEach(function (key) {
      var splitAt = key.indexOf("::");
      if (splitAt < 0) return;
      try {
        var view = key.slice(0, splitAt);
        var params = JSON.parse(key.slice(splitAt + 2));
        var entry = mediaViewCache[key];
        entry.items = pushedList(entry.items, view, params, ev);
        entry.sig = computeItemsSignature(entry.items);
      } catch (_e) {
        delete mediaViewCache[key];
      }
    });

    if (state.view === "trash") {
      state.trashItems = pushedList(state.trashItems || [], "trash", {sort: state.sort}, ev);
    } else if (isMediaListView()) {
      if (state.similarSource && state.view === "library") {
        if (ev.type === "media_removed" || ev.type === "media_trashed") {
          state.items = state.items.filter(function (m) { return String(m.id) !== id; });
        } else if (ev.item) {
          state.items = state.items.map(function (m) {
            return String(m.id) === id ? Object.assign({}, m, ev.item) : m;
          });
        }
      } else {
        state.items = pushedList(state.items, state.view, buildMediaQueryParams(), ev);
      }
      lastRenderedSignature = computeItemsSignature(state.items);
    } else {
      // Keep dormant library state consistent for the next visit.
      state.items = (state.items || []).filter(function (m) {
        return !(String(m.id) === id && (ev.type === "media_removed" || ev.type === "media_trashed"));
      });
    }
    state.similarItems = (state.similarItems || []).filter(function (m) {
      return !(String(m.id) === id && (ev.type === "media_removed" || ev.type === "media_trashed"));
    });
    if (ev.type === "media_removed" || ev.type === "media_trashed") {
      if (state.view !== "trash") state.selectedIds.delete(id);
    }
    if (window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.evict &&
        (ev.type === "media_updated" || ev.type === "media_removed" || ev.type === "media_trashed")) {
      window.VP_MEDIA_CACHE.evict(id);
    }
    pushChangedCards.add(id);
    if (!pushRenderPending) {
      pushRenderPending = true;
      queueMicrotask(flushPushRender);
    }
  }

  function replayPushedMedia(items, view, params, since) {
    pushedMedia.forEach(function (entry) {
      if (entry.seq > since) items = pushedList(items, view, params, entry.ev);
    });
    return items;
  }

  function applyPushedCollection(ev) {
    var id = String(ev.entity_id);
    var list = (state.collections || []).slice();
    var idx = list.findIndex(function (c) { return String(c.id) === id; });
    if (!ev.collection) {
      if (idx >= 0) list.splice(idx, 1);
    } else if (idx >= 0) {
      list[idx] = Object.assign({}, list[idx], ev.collection);
    } else {
      list.push(ev.collection);
    }
    state.collections = list;
    renderSidebarCollections();
    refreshCollectionsOverviewIfVisible();
    if (downloader) downloader.syncCollections(list);
    var media = mediaDeltaFromCollection(ev);
    if (media) applyPushedMedia(media);
  }

  if (window.VP_EVENTS) {
    window.VP_EVENTS.subscribe(function (ev) {
      if (!state.user || String(state.user.id) !== String(ev.user_id)) return;
      if (ev.type.indexOf("media_") === 0) {
        applyPushedMedia(ev);
      } else if (ev.type === "collection_changed") {
        applyPushedCollection(ev);
      } else if (ev.type === "storage_changed") {
        state.user.used_bytes = ev.used_bytes;
        state.user.effective_quota_bytes = ev.effective_quota_bytes;
        renderSidebarQuota();

      }
    });
    window.VP_EVENTS.onConnection(function (isConnected, reset) {
      if (!reset || !state.user) return;
      // Only when the retained event log can no longer bridge the disconnect.
      markMediaCacheDirty();
      if (isMediaListView()) loadMediaView({force: true});
      else if (state.view === "trash") loadTrashView();
      refreshSidebarCollections();
      refreshUserQuota();
    });
  }

  function collectionsGridHooks() {
    return {
      onOpenFramesCollection: openFramesCollection,
      onOpenCollection: openCollectionDetail,
      onCollectionMenu: function (col, x, y, nameEl) { openCollectionContextMenu(x, y, col, nameEl); },
      onDeleteCollection: function (col) {
        if (!col) return;
        window.UIKit.confirmDialog({
          title: "컬렉션 삭제",
          message: "'" + (col.name || "컬렉션") + "' 컬렉션을 삭제할까요? 안에 있는 사진·영상 파일은 보관함에 그대로 남습니다.",
          confirmLabel: "삭제",
          danger: true,
          onConfirm: function () {
            var gen = userSessionGen;
            var prev = state.collections.slice();
            state.collections = state.collections.filter(function (c) { return c.id !== col.id; });
            renderCollectionsGridNow();
            renderSidebarCollections();
            viewCount.textContent = (state.collections.length + 1) + "개";
            showToast("컬렉션을 삭제했습니다");
            window.VP_API.deleteCollection(col.id).catch(function (err) {
              if (gen !== userSessionGen) return;
              state.collections = prev;
              renderCollectionsGridNow();
              renderSidebarCollections();
              viewCount.textContent = (state.collections.length + 1) + "개";
              showToast(err.message || "컬렉션 삭제 실패", true);
            });
          },
        });
      },
    };
  }

  function renderCollectionsGridNow() {
    window.VP_VIEWS.renderCollectionsGrid(
      collectionsGrid, state.collections, state.frames, collectionsGridHooks()
    );
  }


  // ===== v0.2.6 INLINE COLLECTION RENAME (Finder-style) =====
  var activeRename = null;

  function applyCollectionName(colId, newName) {
    (state.collections || []).forEach(function (c) {
      if (c.id === colId) c.name = newName;
    });
    if (state.activeCollection && state.activeCollection !== "__frames__" && state.activeCollection.id === colId) {
      state.activeCollection.name = newName;
      if (state.view === "collections") viewTitle.textContent = newName;
    }
    renderSidebarCollections();
    if (downloader) downloader.syncCollections(state.collections);
    if (state.view === "collections" && !state.activeCollection && !collectionsGrid.hidden) {
      renderCollectionsGridNow();
    }
  }

  /**
   * Turn a label element into an inline text field.
   * Enter saves, Escape cancels, blur commits when changed (cancels when empty
   * or unchanged). Save is optimistic and rolls back with a toast on error.
   */
  function startInlineRename(labelEl, col) {
    if (activeRename) activeRename.finish(false);
    var original = col.name;
    var input = document.createElement("input");
    input.type = "text";
    input.className = "inline-rename";
    input.value = original;
    input.maxLength = 120;
    input.setAttribute("aria-label", "컬렉션 이름 바꾸기");
    var previousText = labelEl.textContent;
    labelEl.textContent = "";
    labelEl.appendChild(input);
    var finished = false;

    function finish(commit) {
      if (finished) return;
      finished = true;
      activeRename = null;
      var next = input.value.trim();
      labelEl.textContent = previousText;
      if (!commit || !next || next === original) return;
      applyCollectionName(col.id, next);
      window.VP_API.renameCollection(col.id, next).then(function (res) {
        if (res && res.name && res.name !== next) applyCollectionName(col.id, res.name);
        refreshSidebarCollections();
      }).catch(function (err) {
        applyCollectionName(col.id, original);
        showToast((err && err.message) || "이름을 바꾸지 못했습니다", true);
      });
    }

    activeRename = { finish: finish };
    input.addEventListener("keydown", function (ev) {
      ev.stopPropagation();
      if (ev.key === "Enter") {
        ev.preventDefault();
        finish(true);
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        finish(false);
      }
    });
    input.addEventListener("blur", function () { finish(true); });
    input.addEventListener("click", function (ev) { ev.stopPropagation(); });
    input.addEventListener("dblclick", function (ev) { ev.stopPropagation(); });
    input.addEventListener("mousedown", function (ev) { ev.stopPropagation(); });
    input.focus();
    input.select();
  }

  var collectionMenu = null;
  function closeCollectionContextMenu() {
    if (collectionMenu) {
      collectionMenu.remove();
      collectionMenu = null;
    }
  }

  function openCollectionContextMenu(x, y, col, labelEl) {
    closeCollectionContextMenu();
    var menu = document.createElement("div");
    menu.className = "vp-context-menu";
    menu.setAttribute("role", "menu");
    function addItem(text, danger, fn) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "vp-context-item" + (danger ? " danger" : "");
      b.setAttribute("role", "menuitem");
      b.textContent = text;
      b.addEventListener("click", function (ev) {
        ev.stopPropagation();
        closeCollectionContextMenu();
        fn();
      });
      menu.appendChild(b);
    }
    addItem("이름 바꾸기", false, function () {
      var fresh = sidebarCollectionsList.querySelector('[data-collection-id="' + CSS.escape(col.id) + '"] .sidebar-col-name');
      startInlineRename(fresh || labelEl, col);
    });
    addItem("삭제", true, function () {
      window.UIKit.confirmDialog({
        title: "컬렉션 삭제",
        message: "'" + (col.name || "컬렉션") + "' 컬렉션을 삭제할까요? 안에 있는 사진·영상 파일은 보관함에 그대로 남습니다.",
        confirmLabel: "삭제",
        danger: true,
        onConfirm: function () {
          window.VP_API.deleteCollection(col.id).then(function () {
        showToast("컬렉션을 삭제했습니다");
        if (state.activeCollection && state.activeCollection !== "__frames__" && state.activeCollection.id === col.id) {
          if (state.view === "collections") loadCollectionsView();
          else state.activeCollection = null;
        } else if (state.view === "collections" && !state.activeCollection) {
          loadCollectionsView();
        }
        refreshSidebarCollections();
      }).catch(function (err) {
        showToast((err && err.message) || "컬렉션 삭제 실패", true);
          });
        },
      });
    });
    document.body.appendChild(menu);
    var rect = menu.getBoundingClientRect();
    menu.style.left = Math.min(x, window.innerWidth - rect.width - 8) + "px";
    menu.style.top = Math.min(y, window.innerHeight - rect.height - 8) + "px";
    collectionMenu = menu;
    setTimeout(function () {
      document.addEventListener("pointerdown", function onDown(ev) {
        if (collectionMenu && !collectionMenu.contains(ev.target)) closeCollectionContextMenu();
        document.removeEventListener("pointerdown", onDown, true);
      }, true);
    }, 0);
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") closeCollectionContextMenu();
  });

  // Subtle header trigger: double-click the opened collection's title, or use
  // the small rename button shown beside it.
  if (renameCollectionBtn) {
    renameCollectionBtn.addEventListener("click", function () {
      var col = openedCollection();
      if (col && viewTitle) startInlineRename(viewTitle, col);
    });
  }
  if (viewTitle) {
    viewTitle.addEventListener("dblclick", function () {
      var col = openedCollection();
      if (col) startInlineRename(viewTitle, col);
    });
  }

  // ===== v0.2.6 SIDEBAR COLLECTIONS (folder-like list + file/folder drop targets) =====
  function refreshMediaCameras() {
    if (!window.VP_API || typeof window.VP_API.listMediaCameras !== "function") return;
    window.VP_API.listMediaCameras().then(function (res) {
      state.cameras = (res && res.cameras) || [];
    }).catch(function () {});
  }

  function refreshSidebarCollections() {
    refreshMediaCameras();
    return window.VP_API.listCollections().then(function (res) {
      state.collections = res.items || [];
      renderSidebarCollections();
    }).catch(function () {});
  }

  // Delegated: a single click re-renders the sidebar list, which would detach the
  // button before a dblclick on it could fire. The list element itself survives.
  if (sidebarCollectionsList) {
    sidebarCollectionsList.addEventListener("click", function (ev) {
      if (ev.detail < 2) return; // second click of a double-click (dblclick itself is lost when the list re-renders)
      var hit = ev.target;
      if (hit === sidebarCollectionsList) {
        hit = document.elementFromPoint(ev.clientX, ev.clientY) || hit;
      }
      var item = hit.closest ? hit.closest(".sidebar-col-item") : null;
      if (!item || (hit.closest && hit.closest(".inline-rename"))) return;
      ev.preventDefault();
      var cid = item.getAttribute("data-collection-id");
      var col = (state.collections || []).filter(function (c) { return c.id === cid; })[0];
      var label = item.querySelector(".sidebar-col-name");
      if (col && label) {
        // Defer so the click handlers that re-render the sidebar run first.
        setTimeout(function () {
          var fresh = sidebarCollectionsList.querySelector('[data-collection-id="' + CSS.escape(cid) + '"] .sidebar-col-name');
          startInlineRename(fresh || label, col);
        }, 0);
      }
    }, true);
  }

  function renderSidebarCollections() {
    if (!sidebarCollections || !sidebarCollectionsList) return;
    // Never rebuild the list while an inline rename input is open (it would drop focus).
    if (activeRename && sidebarCollectionsList.querySelector(".inline-rename")) return;
    sidebarCollectionsList.textContent = "";
    var cols = state.collections || [];
    sidebarCollections.hidden = cols.length === 0;
    var active = openedCollection();
    cols.forEach(function (col) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "sidebar-col-item" + (active && active.id === col.id ? " active" : "");
      btn.setAttribute("role", "listitem");
      btn.setAttribute("data-collection-id", col.id);
      btn.title = col.name + " · 파일이나 폴더를 놓으면 여기에 업로드";
      var icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
      use.setAttribute("href", "#i-collections");
      icon.appendChild(use);
      btn.appendChild(icon);
      var name = document.createElement("span");
      name.className = "sidebar-col-name";
      name.textContent = col.name;
      btn.appendChild(name);
      var count = document.createElement("span");
      count.className = "sidebar-col-count";
      count.textContent = String(col.item_count || 0);
      btn.appendChild(count);
      btn.addEventListener("click", function (ev) {
        if (ev.target.closest && ev.target.closest(".inline-rename")) return;
        if (state.view !== "collections") switchView("collections");
        openCollectionDetail(col);
        renderSidebarCollections();
      });
      btn.addEventListener("contextmenu", function (ev) {
        ev.preventDefault();
        openCollectionContextMenu(ev.clientX, ev.clientY, col, name);
      });
      bindCollectionDropTarget(btn, col);
      sidebarCollectionsList.appendChild(btn);
    });
  }

  function loadCollectionsView() {
    state.activeCollection = null;
    filterBar.hidden = true;
    if (renameCollectionBtn) renameCollectionBtn.hidden = true;
    collectionBackBtn.hidden = true;
    newCollectionBtn.hidden = false;
    viewTitle.textContent = "컬렉션";
    collectionsGrid.hidden = false;
    collectionMediaGrid.hidden = true;
    framesGalleryGrid.hidden = true;
    collectionsEmpty.hidden = true;

    // Instant 0ms stale-while-revalidate paint when collections are already in memory
    if (collectionsLoadedOnce || (state.collections && state.collections.length)) {
      viewCount.textContent = (state.collections.length + 1) + "개";
      renderCollectionsGridNow();
    }

    var gen = userSessionGen;
    Promise.all([
      window.VP_API.listCollections(),
      window.VP_API.listAllFrames().catch(function () { return { items: [] }; }),
    ]).then(function (results) {
      if (gen !== userSessionGen) return;
      state.collections = results[0].items || [];
      state.frames = results[1].items || [];
      collectionsLoadedOnce = true;
      if (state.view === "collections" && !state.activeCollection) {
        viewCount.textContent = (state.collections.length + 1) + "개";
        renderCollectionsGridNow();
      }
      renderSidebarCollections();
    }).catch(function () {});
  }

  // v1.2.1.2: a captured frame linked to a live Library photo opens as that full photo
  // (edit/download/collections); legacy frames open in the frame photo viewer.
  function openCapturedFrame(frames, idx) {
    var fr = frames[idx] || {};
    var session = captureUserSession();
    var legacy = function () {
      if (!session()) return;
      quickLook.openPhoto(frames.map(function (f) {
        return {
          url: f.url || f.image_url,
          download_url: f.download_url,
          title: f.media_title || "프레임",
          at_sec: f.at_sec,
          id: f.id,
          media_id: f.media_id,
        };
      }), idx);
    };
    if (!fr.library_media_id) {
      // v1.2.1.3: legacy frames (captured before v1.2.1.2) are promoted to a Library
      // photo on open, so they get the same photo viewer with the Edit button.
      if (fr.id && window.VP_API.promoteFrame) {
        window.VP_API.promoteFrame(fr.id).then(function (res) {
          if (!session()) return;
          var item = res && res.media_item;
          if (item && quickLook.openVaultPhoto) {
            fr.library_media_id = res.library_media_id;
            quickLook.openVaultPhoto(item);
            markMediaCacheDirty();
          } else {
            legacy();
          }
        }).catch(legacy);
      } else {
        legacy();
      }
      return;
    }
    window.VP_API.getMedia(fr.library_media_id).then(function (m) {
      if (!session()) return;
      if (m && !m.deleted_at && quickLook.openVaultPhoto) quickLook.openVaultPhoto(m);
      else legacy();
    }).catch(legacy);
  }

  function openFramesCollection() {
    state.activeCollection = "__frames__";
    filterBar.hidden = true;
    if (renameCollectionBtn) renameCollectionBtn.hidden = true;
    collectionBackBtn.hidden = false;
    newCollectionBtn.hidden = true;
    viewTitle.textContent = "추출한 프레임";
    collectionsGrid.hidden = true;
    collectionMediaGrid.hidden = true;
    framesGalleryGrid.hidden = false;

    var framesSession = captureUserSession();
    window.VP_API.listAllFrames().then(function (res) {
      if (!framesSession()) return;
      state.frames = res.items || [];
      viewCount.textContent = state.frames.length + "장";
      collectionsEmpty.hidden = state.frames.length > 0;
      window.VP_VIEWS.renderFramesGallery(framesGalleryGrid, state.frames, {
        onOpenFrame: openCapturedFrame,
      });
    }).catch(function () {});
  }

  // F121 / F115: collection detail header actions.
  var collectionZipBtn = document.getElementById("collectionZipBtn");
  var collectionAddItemsBtn = document.getElementById("collectionAddItemsBtn");
  function syncCollectionHeaderActions() {
    var col = openedCollection();
    if (collectionZipBtn) collectionZipBtn.hidden = !col;
    if (collectionAddItemsBtn) collectionAddItemsBtn.hidden = !col;
  }
  if (collectionZipBtn) {
    collectionZipBtn.addEventListener("click", function () {
      var ids = (state.items || []).map(function (m) { return m.id; });
      if (!ids.length) { showToast("컬렉션이 비어 있습니다", true); return; }
      if (mediaPage.hasMore) {
        ensureAllMediaLoaded().then(function () {
          var allIds = (state.items || []).map(function (m) { return m.id; });
          window.VP_API.downloadZip({ media_ids: allIds }).catch(function (err) {
            showToast((err && err.message) || "다운로드 실패", true);
          });
        });
        return;
      }
      window.VP_API.downloadZip({ media_ids: ids }).catch(function (err) {
        showToast((err && err.message) || "다운로드 실패", true);
      });
    });
  }
  if (collectionAddItemsBtn) {
    collectionAddItemsBtn.addEventListener("click", function () {
      var col = openedCollection();
      if (!col) return;
      startCollectionAddPicker(col);
    });
  }

  // Pick library items and add them to the open collection.
  var collectionAddTarget = null;
  function startCollectionAddPicker(col) {
    collectionAddTarget = col;
    switchView("library");
    showToast("'" + col.name + "'에 넣을 항목을 고른 뒤 '컬렉션'을 누르세요");
  }

  function openCollectionDetail(col, opts) {
    setTimeout(syncCollectionHeaderActions, 0);
    if (!(opts && opts.fromPop) && window.UIKit && window.UIKit.nav) {
      window.UIKit.nav.pushState("collection:" + col.id);
    }
    state.activeCollection = col;
    renderSidebarCollections();
    if (renameCollectionBtn) renameCollectionBtn.hidden = false;
    collectionBackBtn.hidden = false;
    newCollectionBtn.hidden = true;
    viewTitle.textContent = col.name;
    collectionsGrid.hidden = true;
    framesGalleryGrid.hidden = true;
    collectionMediaGrid.hidden = false;

    filterBar.hidden = false;
    return loadMediaView();
  }

  // F103: bulk restore of the selected trash items.
  function syncTrashBulkButtons() {
    var inTrash = state.view === "trash";
    if (bulkRestoreBtn) bulkRestoreBtn.hidden = !inTrash;
    [bulkStudioBtn, bulkCollectionBtn, bulkDownloadBtn, bulkTrashBtn].forEach(function (b) {
      if (b) b.hidden = inTrash;
    });
  }

  function bulkRestoreSelected() {
    var ids = Array.from(state.selectedIds);
    if (!ids.length) return;
    var gen = userSessionGen;
    Promise.all(ids.map(function (id) { return window.VP_API.restoreMedia(id); })).then(function () {
      if (gen !== userSessionGen) return;
      clearSelection();
      markMediaCacheDirty();
      loadTrashView();
      refreshSidebarCollections();
      showToast(ids.length + "개를 복원했습니다");
    }).catch(function (err) {
      if (gen !== userSessionGen) return;
      loadTrashView();
      showToast((err && err.message) || "복원 실패", true);
    });
  }

  // F104: read-only preview of a trashed item (no edit entry).
  function openTrashPreview(item, list) {
    if (!item) return;
    var navList = Array.isArray(list) && list.length ? list : [item];
    var idx = navList.findIndex(function (m) { return m.id === item.id; });
    if (item.media_kind === "photo" || String(item.mime_type || "").indexOf("image/") === 0) {
      quickLook.openVaultPhoto(item, { items: navList, index: idx >= 0 ? idx : 0 });
    } else {
      quickLook.openVideo(item, { items: navList, index: idx >= 0 ? idx : 0 });
    }
  }

  function openTrashCardMenu(item, x, y) {
    closeCollectionContextMenu();
    var old = document.getElementById("mediaCardMenu");
    if (old) old.remove();
    var menu = document.createElement("div");
    menu.className = "vp-context-menu";
    menu.id = "mediaCardMenu";
    menu.setAttribute("role", "menu");
    menu.setAttribute("data-testid", "trash-card-menu");
    function addItem(label, danger, fn) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "vp-context-item" + (danger ? " danger" : "");
      b.setAttribute("role", "menuitem");
      b.textContent = label;
      b.addEventListener("click", function () { menu.remove(); fn(); });
      menu.appendChild(b);
    }
    addItem("미리보기", false, function () { openTrashPreview(item, state.trashItems); });
    addItem("복원", false, function () { optimisticRestoreMedia(item); });
    addItem("영구 삭제", true, function () {
      window.UIKit.confirmDialog({
        title: "영구 삭제",
        message: "'" + (item.title || "항목") + "' 항목을 영구 삭제할까요? 이 작업은 되돌릴 수 없습니다.",
        confirmLabel: "영구 삭제",
        danger: true,
        onConfirm: function () { optimisticPermanentDelete(item); },
      });
    });
    document.body.appendChild(menu);
    var r = menu.getBoundingClientRect();
    menu.style.left = Math.max(8, Math.min(x, window.innerWidth - r.width - 8)) + "px";
    menu.style.top = Math.max(8, Math.min(y, window.innerHeight - r.height - 8)) + "px";
    setTimeout(function () {
      document.addEventListener("pointerdown", function onDoc(ev) {
        if (!menu.contains(ev.target)) { menu.remove(); document.removeEventListener("pointerdown", onDoc, true); }
      }, true);
    }, 0);
  }

  function renderTrashGrid() {
    viewCount.textContent = state.trashItems.length + "개";
    trashEmpty.hidden = state.trashItems.length > 0;
    emptyTrashBtn.hidden = state.trashItems.length === 0;
    window.VP_VIEWS.renderMediaGrid(trashGrid, state.trashItems, {
      isTrash: true,
      selectedIds: state.selectedIds,
      onToggleSelect: toggleSelect,
      onAnchorSelect: function (idx) { state.lastSelectedIdx = idx; },
      onOpenMedia: function (item) { openTrashPreview(item, state.trashItems); },
      onCardMenu: function (item, x, y) { openTrashCardMenu(item, x, y); },
      onRestore: optimisticRestoreMedia,
      onPermanentDelete: function (item) {
        if (!item) return;
        window.UIKit.confirmDialog({
          title: "영구 삭제",
          message: "'" + (item.title || "항목") + "' 항목을 영구 삭제할까요? 이 작업은 되돌릴 수 없습니다.",
          confirmLabel: "영구 삭제",
          danger: true,
          onConfirm: function () { optimisticPermanentDelete(item); },
        });
      },
    });
  }

  function loadTrashView() {
    // F105: trash follows the same sort control as the library.
    var trashSort = state.sort || "newest";
    var trashSession = captureUserSession();
    window.VP_API.listMedia({ trashed: true, sort: trashSort }).then(function (res) {
      if (!trashSession()) return;
      state.trashItems = res.items || [];
      renderTrashGrid();
    }).catch(function () {});
  }

  function renderSidebarQuota() {
    if (!sidebarQuotaBox) return;
    var u = state.user;
    if (!u) { sidebarQuotaBox.hidden = true; return; }
    sidebarQuotaBox.hidden = false;
    if (sidebarQuotaUser) sidebarQuotaUser.textContent = u.username || "";
    var used = u.used_bytes || 0;
    var lim = u.effective_quota_bytes;
    if (lim && lim > 0) {
      if (sidebarQuotaText) sidebarQuotaText.textContent = window.VP_UI.formatBytes(used) + " / " + window.VP_UI.formatBytes(lim);
      if (sidebarQuotaFill) sidebarQuotaFill.style.width = Math.max(2, Math.min(100, Math.round((used / lim) * 100))) + "%";
    } else {
      if (sidebarQuotaText) sidebarQuotaText.textContent = window.VP_UI.formatBytes(used) + " · 무제한";
      if (sidebarQuotaFill) sidebarQuotaFill.style.width = "100%";
    }
  }

  function refreshUserQuota() {
    return window.VP_API.me().then(function (data) {
      if (data && data.user) {
        state.user = data.user;
        renderSidebarQuota();
    if (sidebarVersionBtn && window.VP_API.getSystemInfo) {
      window.VP_API.getSystemInfo().then(function (info) {
        if (info && info.version) sidebarVersionBtn.textContent = "v" + info.version;
      }).catch(function () {});
    }
        if (downloader) downloader.renderAll();
      }
    }).catch(function () {});
  }

  function openCustomModal(contentEl) {
    clearAnchoredModal();
    modalCard.textContent = "";
    modalCard.appendChild(contentEl);
    modalLayer.hidden = false;
  }

  function openPatchNotesModal() {
    window.VP_API.getPatchNotes().then(function (data) {
      var wrap = document.createElement("div");
      wrap.className = "patch-notes-modal";
      var head = document.createElement("div");
      head.className = "patch-notes-head";
      var h = document.createElement("h3");
      h.textContent = "KeepPlay 패치노트 (v" + (data.current_version || "1.0.0") + ")";
      var closeB = document.createElement("button");
      closeB.type = "button";
      closeB.className = "uk-icon-btn uk-icon-btn-xs";
      closeB.setAttribute("aria-label", "닫기");
      closeB.innerHTML = '<svg><use href="#i-x"/></svg>';
      closeB.addEventListener("click", closeModal);
      head.appendChild(h);
      head.appendChild(closeB);
      wrap.appendChild(head);

      var list = document.createElement("div");
      list.className = "patch-notes-list";
      (data.notes || []).forEach(function (note) {
        var sec = document.createElement("section");
        sec.className = "patch-note-entry";
        var nh = document.createElement("div");
        nh.className = "patch-note-ver-row";
        var vBadge = document.createElement("span");
        vBadge.className = "patch-ver-pill";
        vBadge.textContent = "v" + note.version;
        var nt = document.createElement("strong");
        nt.textContent = note.title || "";
        var dt = document.createElement("span");
        dt.className = "patch-date";
        dt.textContent = note.date || "";
        nh.appendChild(vBadge);
        nh.appendChild(nt);
        nh.appendChild(dt);
        sec.appendChild(nh);

        var ul = document.createElement("ul");
        ul.className = "patch-note-bullets";
        (note.highlights || []).forEach(function (item) {
          var li = document.createElement("li");
          li.textContent = item;
          ul.appendChild(li);
        });
        sec.appendChild(ul);
        list.appendChild(sec);
      });
      wrap.appendChild(list);
      openCustomModal(wrap);
    }).catch(function (err) {
      showToast(err.message || "패치노트를 불러오지 못했습니다.", true);
    });
  }

  var sidebarVersionBtn = document.getElementById("sidebarVersionBtn");
  if (sidebarVersionBtn) {
    sidebarVersionBtn.addEventListener("click", openPatchNotesModal);
  }

  var downloader = window.VP_DOWNLOADS ? window.VP_DOWNLOADS.createDownloader({
    showToast: showToast,
    onOpenDownloadsTab: function () { switchView("downloads"); },
    onOpenLibrary: function () { switchView("library"); },
    onOpenQuickLook: function (mediaId) {
      var session = captureUserSession();
      window.VP_API.getMedia(mediaId).then(function (item) {
        if (session() && item) openMediaItem(item);
      }).catch(function () {
        if (session()) switchView("library");
      });
    },
    onMediaAdded: function () {
      queueDownloadMediaRefresh();
    },
    onTaskbarSync: function (jobs, counts) {
      taskbar.setDownloadJobs(jobs, counts);
    },
  }) : null;

  // The topbar button is visible before the lazy downloads module binds its own click handler.
  var earlyQuickDownloadBtn = document.getElementById("quickDownloadBtn");
  if (earlyQuickDownloadBtn && downloader) {
    var quickDownloadPending = false;
    earlyQuickDownloadBtn.addEventListener("click", function () {
      if (earlyQuickDownloadBtn.dataset.downloadsReady === "1" || quickDownloadPending) return;
      quickDownloadPending = true;
      Promise.resolve(downloader.openQuickPopover(captureUserSession()))
        .catch(function () { showToast("다운로드 화면을 불러오지 못했습니다. 다시 시도해 주세요.", true); })
        .finally(function () { quickDownloadPending = false; });
    });
  }

  // The Downloads view is also visible before its lazy module binds the submit button.
  var earlyDownloadSubmitBtn = document.getElementById("dlTabStartBtn");
  if (earlyDownloadSubmitBtn && downloader && earlyQuickDownloadBtn) {
    var downloadSubmitPending = false;
    earlyDownloadSubmitBtn.addEventListener("click", function () {
      if (earlyQuickDownloadBtn.dataset.downloadsReady === "1" || downloadSubmitPending) return;
      var current = captureUserSession();
      downloadSubmitPending = true;
      earlyDownloadSubmitBtn.disabled = true;
      Promise.resolve(downloader.submitTabWhenReady(current))
        .catch(function () {
          earlyDownloadSubmitBtn.disabled = false;
          showToast("다운로드 화면을 불러오지 못했습니다. 다시 시도해 주세요.", true);
        })
        .finally(function () {
          downloadSubmitPending = false;
          if (!current()) earlyDownloadSubmitBtn.disabled = false;
        });
    });
  }

  var adminPanel = window.VP_ADMIN ? window.VP_ADMIN.createAdminPanel({
    getUser: function () { return state.user; },
    onToast: showToast,
    openModal: openCustomModal,
    closeModal: closeModal,
    onQuotaChanged: refreshUserQuota,
    onOpenPatchNotes: openPatchNotesModal,
  }) : null;

  var peopleCtrl = window.VP_PEOPLE ? window.VP_PEOPLE.createPeopleController({
    toast: showToast,
    onOpenMedia: function (item, list) {
      if (!item) return;
      var navList = Array.isArray(list) && list.length ? list : [item];
      var idx = navList.findIndex(function (m) { return m.id === item.id; });
      if (item.media_kind === "photo" || String(item.mime_type || "").indexOf("image/") === 0) {
        quickLook.openVaultPhoto(item, { items: navList, index: idx >= 0 ? idx : 0 });
      } else {
        quickLook.openVideo(item, { items: navList, index: idx >= 0 ? idx : 0 });
      }
    },
    onSearchFilterChange: function () {
      if (state.view !== "library" && state.view !== "edited") switchView("library");
      loadMediaView({ force: true });
    },
  }) : null;

  var shortsCtrl = window.VP_SHORTS ? window.VP_SHORTS.createShortsView({
    container: shortsView,
    onToggleFavorite: function (item) {
      if (!item || !item.id) return;
      return optimisticToggleFavorite(item);
    },
    onOpenFull: function (item) {
      if (item) openMediaItem(item);
    },
    onEdit: function (item, inline) {
      if (!item || !inline) return false;
      quickLook.openVideo(item, {
        enterEdit: true,
        currentTime: inline.currentTime,
        inlineHost: { host: inline.host, onClose: inline.onClose }
      });
      return true;
    },
    onCloseEdit: function () {
      quickLook.closeInlineEdit();
    },
    onAddToCollection: function (item) {
      if (item) openCollectionPickerModal([item.id]);
    },
    onBack: function () {
      switchView(shortsReturnView || "library");
    },
    onToast: showToast,
    onCardMenu: function (item, x, y) { openMediaCardMenu(item, x, y); },
  }) : null;

  var aiSettingsPanel = window.VP_AI_SETTINGS ? window.VP_AI_SETTINGS.createAiSettingsPanel({
    toast: showToast,
  }) : null;

  var shortsReturnView = "library";

  var sidebarNavCache = null;
  function switchView(nextView, opts) {
    if (!(opts && opts.fromPop) && nextView !== state.view && window.UIKit && window.UIKit.nav) {
      window.UIKit.nav.pushState("view:" + nextView);
    }
    if (window.VP_UI && window.VP_UI.exitFullscreenSafe) window.VP_UI.exitFullscreenSafe();
    var prevView = state.view;
    if (nextView === "shorts" && prevView !== "shorts") {
      shortsReturnView = prevView || "library";
    }
    // v1.3.1 review L2: the project popover belongs to the Library view only.
    closeStudioTargetPopover();
    // v1.5.1 review L3: the duplicate cleanup overlay lives on document.body.
    if (duplicatesCtrl) duplicatesCtrl.close();
    // v1.6.2 N2: the compress modal belongs to the view it was opened from.
    if (window.VaultPlayCompressUI && typeof window.VaultPlayCompressUI.closeModal === "function") {
      window.VaultPlayCompressUI.closeModal();
    }
    // Picker mode lives in the Library (and Collections opened from it). Leaving those
    // views abandons the pick without adding anything. startStudioPicker sets studioPicker
    // before calling switchView("library"), so entering the Library keeps it.
    if (studioPicker && nextView !== "library" && nextView !== "edited" && nextView !== "collections") {
      exitStudioMediaPicker();
    }
    // The Studio media picker window is modal; any view change closes it without adding.
    if (window.VP_STUDIO_PICKER && window.VP_STUDIO_PICKER.isOpen()) window.VP_STUDIO_PICKER.close();
    state.view = nextView;
    if (nextView !== "library") collectionAddTarget = null;
    setTimeout(syncCollectionHeaderActions, 0);
    if (window.VP_VIEWS.clearHoverPreviews) window.VP_VIEWS.clearHoverPreviews();
    if (prevView === "studio" && nextView !== "studio" && window.VP_STUDIO && typeof window.VP_STUDIO.clearWarmup === "function") window.VP_STUDIO.clearWarmup();
    if (nextView !== "library" && nextView !== "edited") {
      cancelMediaLoad();
      setMediaLoading(false);
    }
    clearSelection();
    closeMobileSidebar();

    var navButtons = sidebarNavCache || (sidebarNavCache = document.querySelectorAll(".sidebar .nav-item[data-view]"));
    navButtons.forEach(function (btn) {
      var isAct = btn.getAttribute("data-view") === nextView;
      if (btn.classList.contains("active") !== isAct) btn.classList.toggle("active", isAct);
      var current = btn.getAttribute("aria-current");
      if (isAct && current !== "page") btn.setAttribute("aria-current", "page");
      else if (!isAct && current !== null) btn.removeAttribute("aria-current");
    });
    if (window.innerWidth <= 768 && mobileBottomNavBtns.length) {
      for (var mi = 0; mi < mobileBottomNavBtns.length; mi++) {
        var mbtn = mobileBottomNavBtns[mi];
        var isAct = mbtn.getAttribute("data-view") === nextView;
        mbtn.classList.toggle("active", isAct);
        if (isAct) mbtn.setAttribute("aria-current", "page");
        else mbtn.removeAttribute("aria-current");
      }
    }

    // v1.7.3: Auto-collapse left sidebar in Studio below 1400px width (instant, zero 220ms transition lag)
    function collapseSidebarForStudio() {
      if (window.innerWidth > 768 && window.innerWidth < 1400 && !appShell.classList.contains("sidebar-collapsed")) {
        studioAutoCollapsedSidebar = true;
        appShell.classList.add("studio-sidebar-instant", "sidebar-collapsed");
        requestAnimationFrame(function () { appShell.classList.remove("studio-sidebar-instant"); });
      }
    }
    if (nextView === "studio") {
      if (window.VP_STUDIO || studioLoadPromise || !studioView) {
        collapseSidebarForStudio();
      }
    } else if (studioAutoCollapsedSidebar) {
      studioAutoCollapsedSidebar = false;
      appShell.classList.add("studio-sidebar-instant");
      appShell.classList.remove("sidebar-collapsed");
      requestAnimationFrame(function () { appShell.classList.remove("studio-sidebar-instant"); });
    }

    appShell.classList.toggle("studio-mode", nextView === "studio");
    libraryView.hidden = !(nextView === "library" || nextView === "edited");
    if (studioView) studioView.hidden = nextView !== "studio";
    if (shortsView) shortsView.hidden = nextView !== "shorts";
    if (prevView === "shorts" && nextView !== "shorts" && shortsCtrl) shortsCtrl.close();
    var vh = document.getElementById("viewHeader");
    if (vh) vh.hidden = nextView === "studio" || nextView === "shorts";
    collectionsView.hidden = nextView !== "collections";
    if (downloadsView) downloadsView.hidden = nextView !== "downloads";
    if (adminView) adminView.hidden = nextView !== "admin";
    if (peopleView) peopleView.hidden = nextView !== "people";
    // v1.5.0: the side-by-side people comparison dialog belongs to the People view only.
    if (prevView === "people" && nextView !== "people" && peopleCtrl && peopleCtrl.closePopovers) peopleCtrl.closePopovers();
    if (aiSettingsView) aiSettingsView.hidden = nextView !== "ai-settings";
    if (typeof window._stMoreMenuCleanup === "function") { try { window._stMoreMenuCleanup(); } catch (_e) {} }
    document.querySelectorAll("body > .uk-popover, body > .kp-action-pop, body > .card-more-menu, body > #stMoreMenu").forEach(function (el) {
      if (el.id === "stMoreMenu") { el.hidden = true; el.remove(); } else { el.remove(); }
    });
    jobsView.hidden = nextView !== "jobs";
    trashView.hidden = nextView !== "trash";
    filterBar.hidden = !(nextView === "library" || nextView === "edited");

    collectionBackBtn.hidden = true;
    newCollectionBtn.hidden = nextView !== "collections";
    if (renameCollectionBtn) renameCollectionBtn.hidden = true;
    emptyTrashBtn.hidden = nextView !== "trash";
    jobsRetryAllBtn.hidden = true;

    if (nextView === "library") {
      viewTitle.textContent = "보관함";
      loadMediaView();
    } else if (nextView === "edited") {
      viewTitle.textContent = "편집본";
      loadMediaView();
    } else if (nextView === "studio") {
      viewTitle.textContent = "편집실";
      viewCount.textContent = "";
      if (studioView) {
        studioView.innerHTML = '<div class="studio-loading">편집실을 불러오는 중...</div>';
        // Paint the Studio shell before fetching and initializing the editor on first entry.
        var studioLoad;
        if (!window.VP_STUDIO && !studioLoadPromise) {
          studioLoad = new Promise(function (resolve, reject) {
            var started = false;
            var fallback = 0;
            function start() {
              if (started) return;
              started = true;
              window.clearTimeout(fallback);
              if (state.view !== "studio" || !state.user) {
                resolve(null);
                return;
              }
              collapseSidebarForStudio();
              ensureStudioLoaded().then(resolve, reject);
            }
            // A hidden tab may suspend animation frames; do not leave Studio waiting.
            fallback = window.setTimeout(start, 100);
            window.requestAnimationFrame(function () {
              window.setTimeout(start, 0);
            });
          });
        } else {
          studioLoad = ensureStudioLoaded();
        }
        Promise.all([studioLoad, studioDraftHydration]).then(function (loaded) {
          var studio = loaded[0];
          if (state.view !== "studio" || !state.user || !studio) return;
          studio.mount(studioView, studioMountHooks());
        }).catch(function (err) {
          if (studioView) studioView.innerHTML = '<div class="empty-state"><p class="empty-title">편집실을 불러오지 못했습니다</p></div>';
          showToast((err && err.message) || "편집실 로드 실패", true);
        });
      }
    } else if (nextView === "collections") {
      loadCollectionsView();
    } else if (nextView === "jobs") {
      viewTitle.textContent = "작업";
      jobsMgr.syncEditJobs();
      jobsMgr.syncStudioJobs();
      jobsMgr.renderView();
    } else if (nextView === "downloads") {
      viewTitle.textContent = "다운로드";
      viewCount.textContent = "";
      if (downloader) { downloader.setUser(state.user); downloader.refresh(); }

    } else if (nextView === "people") {
      viewTitle.textContent = "인물";
      viewCount.textContent = "";
      if (peopleCtrl) peopleCtrl.refresh();
    } else if (nextView === "ai-settings") {
      viewTitle.textContent = "AI · 얼굴 인식 설정";
      viewCount.textContent = "";
      if (aiSettingsPanel) aiSettingsPanel.refresh();
    } else if (nextView === "admin") {
      viewTitle.textContent = "관리자 설정";
      viewCount.textContent = "";
      if (adminPanel) adminPanel.refresh();
    } else if (nextView === "shorts") {
      viewTitle.textContent = "쇼츠";
      viewCount.textContent = "";
      if (shortsCtrl) {
        if (state.items && state.items.length) {
          if (mediaPage.hasMore) {
            ensureAllMediaLoaded().then(function () {
              if (state.view === "shorts") shortsCtrl.open(state.items);
            });
          } else {
            shortsCtrl.open(state.items);
          }
        } else {
          var shortsSession = captureUserSession();
          window.VP_API.listMedia({ limit: 500 }).then(function (res) {
            if (!shortsSession()) return;
            var arr = Array.isArray(res) ? res : (res && res.items ? res.items : []);
            if (state.view === "shorts") shortsCtrl.open(arr);
          }).catch(function () {
            if (shortsSession() && state.view === "shorts") shortsCtrl.open([]);
          });
        }
      }
    } else if (nextView === "trash") {
      viewTitle.textContent = "휴지통";
      window.scrollTo(0, 0); // F107: trash opens at the top
      loadTrashView();
    }
  }

  // v1.6.0 F102: Ctrl+A selects all visible cards in library/edited/collection/trash
  document.addEventListener("keydown", function (ev) {
    if (!(ev.ctrlKey || ev.metaKey) || (ev.key !== "a" && ev.key !== "A")) return;
    var t = ev.target;
    if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.isContentEditable)) return;
    if (document.getElementById("quickLookOverlay") && !document.getElementById("quickLookOverlay").hidden) return;
    if (state.view === "library" || state.view === "edited" || state.view === "collections" || state.view === "trash") {
      var list = state.view === "trash" ? (state.trashItems || []) : (state.items || []);
      if (!list.length) return;
      ev.preventDefault();
      if (state.view !== "trash" && mediaPage.hasMore) {
        // v1.7.2: select every matching item, including pages not loaded yet.
        var selectView = state.view;
        ensureAllMediaLoaded().then(function () {
          if (state.view !== selectView) return;
          (state.items || []).forEach(function (it) { if (it && it.id) state.selectedIds.add(it.id); });
          syncBulkBar();
          var gg = openedCollection() ? collectionMediaGrid : mediaGrid;
          if (gg) gg.querySelectorAll(".media-card[data-media-id]").forEach(function (n) { n.classList.add("selected"); });
        });
        return;
      }
      list.forEach(function (it) { if (it && it.id) state.selectedIds.add(it.id); });
      syncBulkBar();  // F102: syncSelectionUi never existed, so the bulk bar stayed hidden after Ctrl+A
      if (state.view === "trash") {
        if (trashGrid) trashGrid.querySelectorAll(".media-card[data-media-id]").forEach(function (n) { n.classList.add("selected"); });
      } else {
        var g = openedCollection() ? collectionMediaGrid : mediaGrid;
        if (g) g.querySelectorAll(".media-card[data-media-id]").forEach(function (n) { n.classList.add("selected"); });
      }
    }
  });

  // ===== UI EVENT BINDINGS =====
  document.querySelectorAll(".sidebar .nav-item[data-view]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      switchView(btn.getAttribute("data-view"));
    });
  });
  var studioAutoCollapsedSidebar = false;
  var mobileBottomNavBtns = Array.prototype.slice.call(
    document.querySelectorAll(".mobile-bottom-nav .mobile-nav-item[data-view]")
  );
  mobileBottomNavBtns.forEach(function (btn) {
    btn.addEventListener("click", function () {
      switchView(btn.getAttribute("data-view"));
    });
  });
  // v1.7.3: Log-freely mobile shell zoom guard (prevent iOS Safari pinch/gesture zoom on shell)
  ["gesturestart", "gesturechange", "gestureend"].forEach(function (evName) {
    document.addEventListener(evName, function (ev) {
      if (ev.target && ev.target.closest && ev.target.closest(".ql-photo-stage")) return;
      ev.preventDefault();
    }, { passive: false });
  });
  var mobileMoreBtn = document.getElementById("mobileMoreBtn");
  if (mobileMoreBtn) {
    mobileMoreBtn.addEventListener("click", function () {
      if (sidebar && sidebar.classList.contains("open")) closeMobileSidebar();
      else if (typeof openMobileSidebar === "function") openMobileSidebar();
      else if (mobileMenuBtn) mobileMenuBtn.click();
    });
  }

  document.querySelectorAll("[data-filter-kind]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      var k = btn.getAttribute("data-filter-kind") || "all";
      if (k === "all") {
        state.filterKind = "all";
        state.keywordQuery = "";
        state.sort = "newest";
        if (sortSelect) sortSelect.value = "newest";
        state.filters = window.VP_FILTERS.emptyState();
        if (filterDropdown && filterDropdown.setState) filterDropdown.setState(state.filters);
      } else {
        var curKinds = Array.isArray(state.filters.kinds) ? state.filters.kinds.slice() : [];
        var alreadyOnly = curKinds.length === 1 && curKinds[0] === k;
        var nextKinds = alreadyOnly ? [] : [k];
        state.filterKind = nextKinds.length ? k : "all";
        state.filters = Object.assign({}, state.filters, { kinds: nextKinds, sort: state.sort || "newest" });
        if (filterDropdown && filterDropdown.setState) filterDropdown.setState(state.filters);
      }
      syncFilterChipStates();
      loadMediaView({ force: true });
    });
  });

  var searchTimer = 0;
  if (searchInput) {
    searchInput.addEventListener("input", function () {
      state.search = searchInput.value.trim();
      if (state.search && state.similarSource) clearSimilarSource(false);
      syncSearchButtons();
      clearTimeout(searchTimer);
      searchTimer = setTimeout(function () {
        if (isMediaListView()) loadMediaView({ force: true });
        else if (state.view === "people" && peopleCtrl && typeof peopleCtrl.refreshList === "function") peopleCtrl.refreshList();
      }, 180);
    });
  }
  // Clear (inside the field) only empties the text; 취소 (outside) leaves search entirely.
  function syncSearchButtons() {
    var hasText = Boolean(searchInput && searchInput.value);
    var engaged = hasText || Boolean(state.search) || document.activeElement === searchInput;
    if (searchClearBtn) searchClearBtn.hidden = !hasText;
    if (searchCloseBtn) searchCloseBtn.hidden = !engaged;
  }
  function clearSearchText() {
    searchInput.value = "";
    state.search = "";
    clearTimeout(searchTimer);
    syncSearchButtons();
    if (isMediaListView()) loadMediaView({ force: true });
  }
  if (searchInput) {
    searchInput.addEventListener("focus", syncSearchButtons);
    searchInput.addEventListener("blur", function () {
      setTimeout(syncSearchButtons, 120);
    });
    searchInput.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") return;
      ev.preventDefault();
      clearSearchText();
      searchInput.blur();
      syncSearchButtons();
    });
  }
  if (searchClearBtn) {
    searchClearBtn.addEventListener("click", function () {
      clearSearchText();
      searchInput.focus();
    });
  }
  if (searchCloseBtn) {
    // Keep focus in the field until the click lands, so blur cannot hide the button first.
    searchCloseBtn.addEventListener("mousedown", function (ev) { ev.preventDefault(); });
    searchCloseBtn.addEventListener("click", function () {
      clearSearchText();
      searchInput.blur();
      syncSearchButtons();
    });
  }
  if (sortSelect) {
    sortSelect.addEventListener("change", function () {
      state.sort = sortSelect.value;
      if (filterDropdown) filterDropdown.setSort(state.sort);
      state.filters.sort = state.sort;
      if (isMediaListView()) loadMediaView();
      else if (state.view === "trash") loadTrashView(); // F105
      else if (peopleCtrl && typeof peopleCtrl.isDetailOpen === "function" && peopleCtrl.isDetailOpen()
          && typeof peopleCtrl.rerenderDetail === "function") {
        peopleCtrl.rerenderDetail(); // F110
      }
    });
  }
  if (collectionBackBtn) collectionBackBtn.addEventListener("click", loadCollectionsView);
  if (newCollectionBtn) newCollectionBtn.addEventListener("click", function () { openNewCollectionModal(newCollectionBtn); });
  function emptyTrashNow() {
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
  }
  function confirmEmptyTrash() {
    var count = state.trashItems.length;
    if (!count) return;
    clearAnchoredModal();
    var dlg = window.UIKit && window.UIKit.confirmDialog
      ? window.UIKit.confirmDialog({
          title: "휴지통을 비울까요?",
          message: count + "개 항목이 영구 삭제되며 되돌릴 수 없습니다.",
          cancelId: "emptyTrashCancelBtn",
          cancelLabel: "취소",
          confirmId: "emptyTrashConfirmBtn",
          confirmLabel: "영구 삭제",
          danger: true,
          onCancel: closeModal,
          onConfirm: function () {
            closeModal();
            emptyTrashNow();
          },
        })
      : null;
    modalLayer.hidden = false;
    if (dlg && dlg.cancelBtn) dlg.cancelBtn.focus();
  }
  if (emptyTrashBtn) {
    emptyTrashBtn.addEventListener("click", confirmEmptyTrash);
  }

  // The collection currently opened in the collections view, or null.
  function openedCollection() {
    if (state.view !== "collections") return null;
    var col = state.activeCollection;
    if (!col || col === "__frames__" || !col.id) return null;
    return col;
  }

  function uploadTargetForOpenedCollection() {
    var col = openedCollection();
    return col ? { collectionId: col.id, collectionName: col.name } : null;
  }

  function enqueueMediaFiles(fileList, target) {
    var files = Array.prototype.slice.call(fileList || []);
    if (!files.length) return;
    var rejected = 0;
    files.forEach(function (file) {
      if (window.VP_UI && !window.VP_UI.isSupportedMediaFile(file)) {
        rejected += 1;
        jobsMgr.recordRejectedUpload(file, "미디어 파일이 아닙니다 (영상·사진만 가능)");
      } else {
        jobsMgr.trackUpload(file, target || null);
      }
    });
    if (rejected > 0) {
      showToast("영상·사진 파일만 업로드할 수 있습니다.", true);
    }
  }

  /**
   * Queue files collected from a drop.
   * destination: a collection {id, name} when dropped inside an opened collection
   * or onto a collection in the sidebar/grid; otherwise null, so loose files go
   * to "업로드" only and folder files also go to a collection named after the folder.
   */
  function enqueueDroppedMedia(collected, destination) {
    var queued = 0;
    collected.files.forEach(function (entry) {
      var target = null;
      if (destination) {
        target = { collectionId: destination.id, collectionName: destination.name };
      } else if (entry.folderName) {
        target = { folderName: entry.folderName };
      }
      jobsMgr.trackUpload(entry.file, target);
      queued += 1;
    });
    var skipped = collected.skippedHidden + collected.skippedUnsupported;
    if (queued === 0) {
      showToast(skipped > 0 ? "업로드할 영상·사진이 없습니다 (건너뜀 " + skipped + "개)" : "업로드할 파일이 없습니다.", true);
      return;
    }
    var notes = [];
    if (skipped > 0) notes.push("건너뜀 " + skipped + "개");
    if (collected.truncated) notes.push("폴더가 너무 커서 일부만 읽었습니다");
    if (destination) notes.push("«" + destination.name + "»에 추가");
    showToast(queued + "개 업로드 시작" + (notes.length ? " · " + notes.join(" · ") : ""));
  }

  function handleDropSnapshot(snapshot, destination) {
    window.VP_DROP_FILES.collectDroppedMedia(snapshot).then(function (collected) {
      enqueueDroppedMedia(collected, destination);
    }).catch(function () {
      showToast("놓은 파일을 읽지 못했습니다.", true);
    });
  }

  // v1.3.1: true while an in-page drag (thumbnail, timeline clip, ...) is running.
  var internalDragActive = false;
  document.addEventListener("dragstart", function (ev) {
    internalDragActive = true;
    var t = ev.target;
    if (!t || t.nodeType !== 1) return;
    var tag = t.tagName;
    if ((tag === "IMG" || tag === "VIDEO") && !(t.closest && t.closest('[draggable="true"]'))) {
      // Block native thumbnail drags so dropping one on empty space never uploads it.
      ev.preventDefault();
    }
  }, true);
  document.addEventListener("dragend", function () {
    internalDragActive = false;
  }, true);
  window.addEventListener("drop", function () {
    setTimeout(function () { internalDragActive = false; }, 0);
  }, true);

  function markMediaElementsNotDraggable(root) {
    var scope = root && root.querySelectorAll ? root : document;
    scope.querySelectorAll("img, video").forEach(function (el) {
      if (el.getAttribute("draggable") !== "false") el.setAttribute("draggable", "false");
    });
  }
  markMediaElementsNotDraggable(document);
  if (typeof MutationObserver === "function") {
    new MutationObserver(function (records) {
      records.forEach(function (rec) {
        rec.addedNodes.forEach(function (node) {
          if (!node || node.nodeType !== 1) return;
          if (node.tagName === "IMG" || node.tagName === "VIDEO") {
            if (node.getAttribute("draggable") !== "false") node.setAttribute("draggable", "false");
          }
          markMediaElementsNotDraggable(node);
        });
      });
    }).observe(document.documentElement, { childList: true, subtree: true });
  }

  function isExternalFileDragEvent(ev) {
    if (appShell.hidden) return false;
    if (internalDragActive) return false;
    var dt = ev.dataTransfer;
    if (!dt || !dt.types) return false;
    var types = Array.prototype.slice.call(dt.types);
    if (types.indexOf("Files") === -1) return false;
    // In-page image/link drags carry text/html or text/uri-list; real OS file drags do not.
    if (types.indexOf("text/html") !== -1 || types.indexOf("text/uri-list") !== -1) return false;
    return true;
  }

  // Make a sidebar item or collection card accept dropped files/folders.
  function bindCollectionDropTarget(el, col) {
    var depth = 0;
    el.addEventListener("dragenter", function (ev) {
      if (!isExternalFileDragEvent(ev)) return;
      ev.preventDefault();
      depth += 1;
      el.classList.add("drop-target");
      if (dropOverlayTitle) dropOverlayTitle.textContent = "«" + col.name + "»에 업로드하고 추가";
    });
    el.addEventListener("dragover", function (ev) {
      if (!isExternalFileDragEvent(ev)) return;
      ev.preventDefault();
      if (ev.dataTransfer) ev.dataTransfer.dropEffect = "copy";
      el.classList.add("drop-target");
    });
    el.addEventListener("dragleave", function (ev) {
      if (!isExternalFileDragEvent(ev)) return;
      depth = Math.max(0, depth - 1);
      if (depth === 0) el.classList.remove("drop-target");
    });
    el.addEventListener("drop", function (ev) {
      if (!isExternalFileDragEvent(ev)) return;
      ev.preventDefault();
      ev.stopPropagation(); // the window drop handler must not upload a second time
      depth = 0;
      el.classList.remove("drop-target");
      if (dropOverlay) dropOverlay.hidden = true;
      var snapshot = window.VP_DROP_FILES.snapshotDrop(ev.dataTransfer);
      handleDropSnapshot(snapshot, { id: col.id, name: col.name });
    });
  }

  // Collection cards in the collections grid behave like the sidebar list.
  if (collectionsGrid) {
    collectionsGrid.addEventListener("dragover", function (ev) {
      if (!isExternalFileDragEvent(ev)) return;
      var card = ev.target.closest ? ev.target.closest(".col-card[data-collection-id]") : null;
      if (!card || card.getAttribute("data-collection-id") === "__frames__") return;
      card.classList.add("drop-target");
    });
    collectionsGrid.addEventListener("dragleave", function (ev) {
      var card = ev.target.closest ? ev.target.closest(".col-card[data-collection-id]") : null;
      if (card && !card.contains(ev.relatedTarget)) card.classList.remove("drop-target");
    });
    collectionsGrid.addEventListener("drop", function (ev) {
      if (!isExternalFileDragEvent(ev)) return;
      var card = ev.target.closest ? ev.target.closest(".col-card[data-collection-id]") : null;
      if (!card) return;
      var cid = card.getAttribute("data-collection-id");
      if (!cid || cid === "__frames__") return;
      var col = (state.collections || []).filter(function (c) { return c.id === cid; })[0];
      if (!col) return;
      ev.preventDefault();
      ev.stopPropagation();
      card.classList.remove("drop-target");
      if (dropOverlay) dropOverlay.hidden = true;
      handleDropSnapshot(window.VP_DROP_FILES.snapshotDrop(ev.dataTransfer), { id: col.id, name: col.name });
    });
  }

  // Live per-file grid refresh (Immich-style): every finished upload schedules a
  // partial grid refresh. Throttled (not debounced) to one refresh per
  // UPLOAD_REFRESH_MS, so a burst of tiny files neither stampedes /api/media nor
  // postpones the refresh until the whole batch is done.
  var UPLOAD_REFRESH_MS = 150;
  var uploadRefreshTimer = 0;
  var uploadRefreshTrailing = false;
  function scheduleUploadRefresh() {
    if (uploadRefreshTimer) {
      uploadRefreshTrailing = true;
      return;
    }
    runUploadRefresh();
  }
  function runUploadRefresh() {
    uploadRefreshTrailing = false;
    refreshAfterUploads();
    uploadRefreshTimer = setTimeout(function () {
      uploadRefreshTimer = 0;
      if (uploadRefreshTrailing) runUploadRefresh();
    }, UPLOAD_REFRESH_MS);
  }

  // Keep previously loaded later pages when a download only adds items to the
  // first page. If the result cannot be verified, use the full refresh instead.
  function mergeDownloadFirstPage(res, cacheKey) {
    var first = (res && res.items) || [];
    if (!res || !res.next_cursor) return null;
    if (lastRenderedCacheKey !== cacheKey || mediaPage.key !== cacheKey) return null;
    if (!first.length || !state.items || !state.items.length) return null;
    var lastId = first[first.length - 1].id;
    var index = state.items.findIndex(function (it) { return it && it.id === lastId; });
    if (index < 0) return null;
    var seen = new Set(first.map(function (it) { return it.id; }));
    var merged = first.slice();
    for (var i = index + 1; i < state.items.length; i++) {
      var item = state.items[i];
      if (item && !seen.has(item.id)) {
        merged.push(item);
        seen.add(item.id);
      }
    }
    // Every added item must be accounted for by the refreshed first page.
    // This also preserves a partially prefetched list and its next cursor.
    if (typeof res.matched_total !== "number" || typeof mediaPage.total !== "number") return null;
    if (merged.length !== state.items.length + res.matched_total - mediaPage.total) return null;
    return merged;
  }

  function refreshGridPartial(opts) {
    var col = openedCollection();
    if (state.view !== "library" && !(state.view === "collections" && col)) return Promise.resolve();
    if (state.similarSource && state.view === "library") return Promise.resolve();
    markMediaCacheDirty();
    // A Library list request that is still loading owns the grid. Aborting it here
    // left the grid empty or dimmed (is-loading) until this refresh finished, and a
    // newer refresh could drop this refresh's result too. Let that request finish;
    // it already reads the latest data.
    if (mediaListInFlight) {
      return Promise.resolve();
    }
    var params = buildMediaQueryParams();
    var cacheKey = state.view + "::" + JSON.stringify(params);
    cancelMediaLoad();
    var pSeq = mediaLoadSeq;
    var refreshSession = captureUserSession();
    var pushStart = pushedMediaSeq;
    var downloadUpdate = !!(opts && typeof opts === "object" && opts.downloadUpdate);
    var wantCount = Math.max(MEDIA_PAGE_SIZE, (state.items || []).length);
    var acc = [];
    var mergedPage = null;
    var fetchPages = function (cursor) {
      var pp = pagedParams(params);
      if (cursor) pp.cursor = cursor;
      return window.VP_API.listMedia(pp).then(function (res) {
        if (pSeq !== mediaLoadSeq || !refreshSession()) return res;
        acc = acc.concat((res && res.items) || []);
        if (downloadUpdate && !cursor) {
          var merged = mergeDownloadFirstPage(res, cacheKey);
          if (merged) {
            mergedPage = {
              key: mediaPage.key, cursor: mediaPage.cursor, hasMore: mediaPage.hasMore,
              total: res.matched_total, dateCounts: res.date_counts || null, loading: null
            };
            return Object.assign({}, res, { items: merged });
          }
        }
        if (res && res.next_cursor && acc.length < wantCount) return fetchPages(res.next_cursor);
        return Object.assign({}, res, { items: acc });
      });
    };
    var promise = fetchPages(null).then(function (res) {
      if (pSeq !== mediaLoadSeq || !refreshSession()) return;
      var items = replayPushedMedia((res && res.items) || [], state.view, params, pushStart);
      if (mergedPage) mediaPage = mergedPage;
      else rememberPage(res, cacheKey);
      scheduleMediaPrefetch();
      var sig = computeItemsSignature(items);
      mediaCacheDirty = false;
      mediaViewCache[cacheKey] = { items: items, sig: sig, fetchedAt: Date.now(),
        page: { cursor: mediaPage.cursor, hasMore: mediaPage.hasMore, total: mediaPage.total, dateCounts: mediaPage.dateCounts } };
      state.items = items;
      renderCurrentMediaGrid({ partial: true });
      lastRenderedCacheKey = cacheKey;
      lastRenderedSignature = sig;
    }).catch(function () {});
    return trackMediaRequest(promise, cacheKey, pSeq);
  }

  // Download completions are coalesced. They never cancel a Library request
  // that is already loading; one trailing refresh brings in the newer items.
  var DOWNLOAD_REFRESH_MS = 1000;
  var downloadRefresh = null;
  var downloadRefreshLast = 0;

  function queueDownloadMediaRefresh() {
    markMediaCacheDirty();
    if (downloadRefresh && downloadRefresh.session()) return;
    if (downloadRefresh) clearTimeout(downloadRefresh.timer);
    var pending = { session: captureUserSession(), timer: 0 };
    downloadRefresh = pending;

    function run() {
      if (downloadRefresh !== pending) return;
      if (!pending.session()) {
        downloadRefresh = null;
        return;
      }
      var active = mediaActiveRequest;
      if (active && active.seq === mediaLoadSeq && active.session()) {
        active.promise.then(run, run);
        return;
      }
      downloadRefresh = null;
      downloadRefreshLast = Date.now();
      refreshUserQuota();
      refreshSidebarCollections().then(refreshCollectionsOverviewIfVisible);
      if (state.view === "library" || openedCollection()) {
        refreshGridPartial({ downloadUpdate: true });
      }
    }

    var delay = Math.max(100, DOWNLOAD_REFRESH_MS - (Date.now() - downloadRefreshLast));
    pending.timer = setTimeout(run, delay);
  }

  function refreshAfterUploads() {
    if (window.VP_EVENTS && window.VP_EVENTS.isConnected()) return;
    refreshUserQuota();
    refreshSidebarCollections().then(function () {
      if (state.view === "collections" && !state.activeCollection) {
        loadCollectionsView();
      }
    });
    if (state.view === "library" || (state.view === "collections" && openedCollection())) {
      refreshGridPartial();
    }
  }

  // ===== v1.2.2 SMART PASTE (clipboard images -> upload, supported video URLs -> Downloads) =====
  if (window.VP_SMART_PASTE && typeof window.VP_SMART_PASTE.bind === "function") {
    window.VP_SMART_PASTE.bind({
      isEnabled: function () {
        return !!state.user && !appShell.hidden;
      },
      onPasteImages: function (files) {
        if (!files || !files.length) return;
        var target = uploadTargetForOpenedCollection();
        var col = openedCollection();
        var msg = col
          ? ("«" + col.name + "»에 클립보드 이미지 " + files.length + "장 업로드 시작")
          : ("클립보드 이미지 " + files.length + "장 업로드 시작");
        showToast(msg);
        enqueueMediaFiles(files, target);
      },
      onPasteVideoUrls: function (urls) {
        if (!urls || !urls.length) return;
        var col = openedCollection();
        var colId = col ? col.id : null;
        var req = urls.length === 1
          ? window.VP_API.createDownload({ url: urls[0], collection_id: colId })
          : window.VP_API.createDownloadBatch({ urls: urls, collection_id: colId });
        req.then(function () {
          showToast(urls.length === 1
            ? "영상 링크를 다운로드 대기열에 추가했습니다"
            : ("영상 링크 " + urls.length + "건을 다운로드 대기열에 추가했습니다"));
          if (downloader && typeof downloader.refresh === "function") downloader.refresh();
        }).catch(function (err) {
          showToast((err && err.message) || "다운로드 추가에 실패했습니다", true);
        });
      },
    });
  }

    if (uploadBtn && uploadFileInput) {
    uploadBtn.addEventListener("click", function () { uploadFileInput.click(); });
    uploadFileInput.addEventListener("change", function () {
      enqueueMediaFiles(uploadFileInput.files, uploadTargetForOpenedCollection());
      uploadFileInput.value = "";
    });
  }

  // ===== WINDOW DRAG-AND-DROP MEDIA UPLOAD (depth counter, ignores internal drags) =====
  (function bindWindowDrop() {
    var dragDepth = 0;
    function isExternalFileDrag(ev) {
      return isExternalFileDragEvent(ev);
    }
    function updateOverlayTitle() {
      if (!dropOverlayTitle) return;
      var col = openedCollection();
      dropOverlayTitle.textContent = col
        ? "«" + col.name + "»에 업로드하고 추가"
        : "보관함에 업로드 · 폴더는 컬렉션으로 정리";
    }
    function hideDrop() {
      dragDepth = 0;
      if (dropOverlay) dropOverlay.hidden = true;
      document.querySelectorAll(".drop-target").forEach(function (el) {
        el.classList.remove("drop-target");
      });
    }
    window.addEventListener("dragenter", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      ev.preventDefault();
      dragDepth += 1;
      if (dragDepth === 1) updateOverlayTitle();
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
    // Capture phase: runs even when a sidebar/card drop calls stopPropagation(),
    // so the overlay and drag depth always reset after any drop.
    window.addEventListener("drop", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      hideDrop();
    }, true);
    window.addEventListener("drop", function (ev) {
      if (!isExternalFileDrag(ev)) return;
      ev.preventDefault();
      hideDrop();
      var snapshot = window.VP_DROP_FILES.snapshotDrop(ev.dataTransfer);
      handleDropSnapshot(snapshot, openedCollection());
    });
    window.addEventListener("blur", hideDrop);
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && dropOverlay && !dropOverlay.hidden) hideDrop();
    });
  })();

  // ===== AUTH & BOOT =====
  // v1.6.3 privacy: remove every rendered card and media element that belongs to
  // the signed-in account. Logout only hid the app shell before, so the previous
  // account's decoded thumbnails stayed in the DOM and were painted for the next
  // account until its own list response arrived.
  var ACCOUNT_MEDIA_CONTAINERS = [
    "mediaGrid", "collectionMediaGrid", "collectionsGrid", "trashGrid",
    "librarySimilarGrid", "framesGalleryGrid", "peopleNamedGrid",
    "peopleUnnamedGrid", "personDetailGrid", "dlDoneList", "dlActiveList",
    "qlSimilarStrip", "qlFramesList", "sidebarCollectionsList",
  ];

  var REUSABLE_ACCOUNT_MEDIA = ["qlPhotoImg", "qlVideoEl", "shortsVideoA", "shortsVideoB"];

  function clearRenderedMediaFromDom() {
    ACCOUNT_MEDIA_CONTAINERS.forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.textContent = "";
    });
    document.querySelectorAll("img, video, audio, source").forEach(function (el) {
      var src = el.getAttribute("src") || "";
      if (src.indexOf("/api/") === -1 && src.indexOf("blob:") !== 0) return;
      el.removeAttribute("src");
      if (typeof el.load === "function" && el.tagName !== "IMG") {
        try { el.load(); } catch (_e) {}
      }
      // Preserve fixed players and viewers: their controllers reuse these elements
      // for the next account. Their sources were already cleared above.
      if (REUSABLE_ACCOUNT_MEDIA.indexOf(el.id) !== -1) {
        el.removeAttribute("data-media-id");
        return;
      }
      if (el.tagName !== "SOURCE" && el.parentNode && el.closest(".ql-overlay, #shortsView, .studio-view")) {
        el.remove();
      }
    });
    // Hidden viewers keep download links and posters after they close.
    document.querySelectorAll("[poster]").forEach(function (el) {
      el.removeAttribute("poster");
    });
    document.querySelectorAll("a[href]").forEach(function (el) {
      var href = el.getAttribute("href") || "";
      if (href.indexOf("/api/") !== -1) el.removeAttribute("href");
    });
  }

  // v1.6.3 privacy: other tabs of the same browser share the session cookie.
  // When one tab logs out or another account logs in, every other tab must drop
  // the previous account's screen instead of keeping it until reload.
  var sessionChannel = null;
  try {
    if (typeof BroadcastChannel === "function") sessionChannel = new BroadcastChannel("kp-session");
  } catch (_e) { sessionChannel = null; }

  function announceSessionChange(kind, userId) {
    var msg = { kind: kind, userId: userId === undefined || userId === null ? null : String(userId) };
    if (sessionChannel) {
      try { sessionChannel.postMessage(msg); } catch (_e) {}
    }
    // Fallback for browsers without BroadcastChannel: identify the account so
    // another tab of the same user does not reload and re-announce in a loop.
    var numericId = msg.userId !== null && /^[0-9]+$/.test(msg.userId) ? Number(msg.userId) : null;
    try { localStorage.setItem("vp_session_signal", JSON.stringify({ kind: kind, userId: numericId, at: Date.now(), nonce: Math.random() })); } catch (_e) {}
  }

  function onOtherTabSessionChange(msg) {
    if (!msg || !msg.kind) return;
    if (msg.kind === "logout") {
      if (state.user) showLogin();
      return;
    }
    if (msg.kind === "login") {
      var myId = state.user && state.user.id !== undefined ? String(state.user.id) : null;
      // BroadcastChannel carries a string id; the localStorage fallback carries a number.
      if (myId !== null && msg.userId !== undefined && msg.userId !== null && myId === String(msg.userId)) return;
      // Reload so this tab boots from the current cookie: either the new account
      // or the login screen. Nothing from the previous account stays on screen.
      window.location.reload();
    }
  }

  if (sessionChannel) {
    sessionChannel.onmessage = function (ev) { onOtherTabSessionChange(ev.data); };
  }
  window.addEventListener("storage", function (ev) {
    if (ev.key !== "vp_session_signal" || !ev.newValue || sessionChannel) return;
    try { onOtherTabSessionChange(JSON.parse(ev.newValue)); } catch (_e) {}
  });

  // Wipe every trace of the signed-in user's edit sessions from this browser tab.
  function clearUserScopedState() {
    userSessionGen++;
    if (window.VP_EVENTS) window.VP_EVENTS.stop();
    pushedMedia = [];
    pushChangedCards.clear();
    collectionsLoadedOnce = false;
    if (window.VP_VIEWS && window.VP_VIEWS.clearUploadingCards) {
      window.VP_VIEWS.clearUploadingCards(mediaGrid);
      window.VP_VIEWS.clearUploadingCards(collectionMediaGrid);
    }
    if (window.VP_API && window.VP_API.bumpSessionGen) window.VP_API.bumpSessionGen();
    if (window.VP_STUDIO && window.VP_STUDIO.clearSession) window.VP_STUDIO.clearSession();
    clearLocalStudioDrafts(); // v1.1.0 review I1: server DB keeps the draft per user
    studioDraftHydration = Promise.resolve();
    studioProjectCount = 0;
    updateStudioNavBadge(0);
    cancelMediaLoad();
    setMediaLoading(false); // N2: do not leave the previous session's loading state behind
    closeCollectionContextMenu(); // v0.2.6.1 (I3): drop any open collection menu on logout / 401
    clearStudioTransientUi(); // v1.3.1 review L2: picker banner + project popover live on document.body
    if (duplicatesCtrl) duplicatesCtrl.close(); // v1.5.1 review L3: drop previous user's duplicate list on logout / 401
    if (window.VP_VIEWS.clearHoverPreviews) window.VP_VIEWS.clearHoverPreviews();
    if (window.VP_MEDIA_CACHE && window.VP_MEDIA_CACHE.clear) window.VP_MEDIA_CACHE.clear();
    if (window.VP_API && window.VP_API.setThumbAccount) window.VP_API.setThumbAccount(null);
    clearFreshSavedMedia();
    if (shortsCtrl) shortsCtrl.clearSession();
    quickLook.clearSession();
    jobsMgr.clearSession();
    if (downloader) downloader.clearSession();
    if (miniAudioBar) miniAudioBar.clearSession();
    if (adminPanel) adminPanel.clearSession();
    if (peopleCtrl) peopleCtrl.clearSession();
    if (shortsCtrl) shortsCtrl.clearSession();
    if (aiSettingsPanel) aiSettingsPanel.clearSession();
    if (adminNavBtn) adminNavBtn.hidden = true;
    savePendingStudioAppend([]);
    markMediaCacheDirty();
    clearRenderedMediaFromDom(); // v1.6.3 privacy: no previous account thumbnails survive logout
    lastRenderedCacheKey = "";
    lastRenderedSignature = "";
    appShell.classList.remove("studio-mode");
    if (sidebarQuotaBox) sidebarQuotaBox.hidden = true;
    state.user = null;
    state.items = [];
    state.trashItems = [];
    state.collections = [];
    state.activeCollection = null;
    state.frames = [];
    if (sidebarCollectionsList) sidebarCollectionsList.textContent = "";
    if (sidebarCollections) sidebarCollections.hidden = true;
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
    if (typeof window._stMoreMenuCleanup === "function") { try { window._stMoreMenuCleanup(); } catch (_e) {} }
    document.querySelectorAll("body > .uk-popover, body > .kp-action-pop, body > .card-more-menu, body > #stMoreMenu").forEach(function (el) {
      if (el.id === "stMoreMenu") { el.hidden = true; el.remove(); } else { el.remove(); }
    });
    var wasSignedIn = !!state.user;
    if (window.VP_GALLERY_ZOOM && typeof window.VP_GALLERY_ZOOM.setUserScope === "function") {
      window.VP_GALLERY_ZOOM.setUserScope("");
    }
    clearUserScopedState();
    // L4: do not leave the previous session's compress dialog for the next login.
    if (window.VaultPlayCompressUI && typeof window.VaultPlayCompressUI.closeModal === "function") {
      window.VaultPlayCompressUI.closeModal();
    }
    appShell.hidden = true;
    loginView.hidden = false;
    if (window.UIKit && window.UIKit.nav) window.UIKit.nav.reset("login");
    if (wasSignedIn) announceSessionChange("logout", null);
  }

  function enterApp(user) {
    userSessionGen++;
    if (window.UIKit && window.UIKit.nav) {
      window.UIKit.nav.initRoot();
      window.UIKit.nav.setPopHandler(function () {
        if (!appShell || appShell.hidden) return false;
        if (state.view === "people" && peopleCtrl && typeof peopleCtrl.isDetailOpen === "function" && peopleCtrl.isDetailOpen()) {
          peopleCtrl.closeDetail();
          return true;
        }
        if (state.view === "collections" && state.activeCollection) {
          loadCollectionsView();
          return true;
        }
        if (state.view !== "library") {
          switchView("library", { fromPop: true });
          return true;
        }
        return false;
      });
    }
    clearRenderedMediaFromDom();
    state.user = user || null;
    var uid = user && user.id !== undefined ? user.id : null;
    if (window.VP_API && window.VP_API.setThumbAccount) window.VP_API.setThumbAccount(uid);
    // The auth response captured this cursor before any initial view was pulled.
    if (window.VP_EVENTS) window.VP_EVENTS.start(uid, user && user.event_cursor);
    announceSessionChange("login", uid);
    hydrateStudioDraftFromServer();
    jobsMgr.bindUser(uid);
    quickLook.bindUser(uid);
    if (window.VP_GALLERY_ZOOM && typeof window.VP_GALLERY_ZOOM.setUserScope === "function") {
      window.VP_GALLERY_ZOOM.setUserScope(uid);
    }
    updateStudioNavBadge();
    loginView.hidden = true;
    appShell.hidden = false;
    initSidebar();
    syncThemeUi();
    loadKeywords();
    refreshSidebarCollections();
    if (adminNavBtn) adminNavBtn.hidden = !(user && user.is_admin);
    renderSidebarQuota();
    if (downloader) downloader.refresh();
    if (window.VaultPlayCompressUI && typeof window.VaultPlayCompressUI.refreshBloatedBanner === "function") {
      window.VaultPlayCompressUI.refreshBloatedBanner();
    }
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
      // Save the latest draft to the server while the session is still valid.
      flushStudioDraftToServer().then(function () {
        return window.VP_API.logout();
      }).finally(showLogin);
    });
  }

  var unlockOverlay = document.getElementById("vaultUnlockOverlay");
  var unlockForm = document.getElementById("vaultUnlockForm");
  var unlockInput = document.getElementById("vaultUnlockPassphrase");
  var unlockError = document.getElementById("vaultUnlockError");

  function bootSession() {
    window.VP_API.me().then(function (data) {
      if (data && data.csrf_token) window.VP_API.setCsrfToken(data.csrf_token);
      enterApp(data && data.user);
    }).catch(showLogin);
  }

  if (unlockForm) {
    unlockForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (unlockError) unlockError.hidden = true;
      var pw = unlockInput ? unlockInput.value : "";
      window.VP_API.unlockVault(pw).then(function () {
        if (unlockInput) unlockInput.value = "";
        if (unlockOverlay) unlockOverlay.hidden = true;
        bootSession();
      }).catch(function (err) {
        if (unlockError) {
          unlockError.textContent = err.message || "볼트 잠금 해제에 실패했습니다.";
          unlockError.hidden = false;
        }
      });
    });
  }

  if (window.VP_API.getUnlockStatus) {
    window.VP_API.getUnlockStatus().then(function (st) {
      if (st && st.locked && unlockOverlay) {
        loginView.hidden = true;
        appShell.hidden = true;
        unlockOverlay.hidden = false;
        if (unlockInput) unlockInput.focus();
      } else {
        bootSession();
      }
    }).catch(bootSession);
  } else {
    bootSession();
  }
})();

  // F131: empty library offers link import.
  var emptyImportLinkBtn = document.getElementById("emptyImportLinkBtn");
  if (emptyImportLinkBtn) {
    emptyImportLinkBtn.addEventListener("click", function () {
      var q = document.getElementById("quickDownloadBtn");
      if (q) q.click();
    });
  }

  // F100: thumbnail density slider, shared with the Studio picker.
  if (window.VP_GALLERY_ZOOM) {
    window.VP_GALLERY_ZOOM.bindSizeControl(document.getElementById("densityControl"));
  }
