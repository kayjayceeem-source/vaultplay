/* KeepPlay Studio media picker window ("미디어 추가").
 *
 * Looks like a familiar file-attachment dialog, built from KeepPlay parts:
 * left locations, top title/breadcrumb/search/type filter/view toggle, a grid
 * (the shared Library grid renderer VP_VIEWS.renderMediaGrid) or a list, and a
 * bottom bar with the selection summary, 취소 and 추가 (N).
 *
 * One source of truth for selection: state.selected (Map id -> item, pick order).
 * The window never changes the Studio project itself; it calls opts.onAdd(items, mode).
 */
(function () {
  "use strict";

  var LOCATIONS = [
    { id: "all", label: "보관함", icon: "i-library" },
    { id: "recent", label: "최근", icon: "i-jobs" },
    { id: "favorite", label: "즐겨찾기", icon: "i-heart" },
    { id: "collections", label: "컬렉션", icon: "i-collections" },
    { id: "edited", label: "편집본", icon: "i-edited" },
  ];
  var KINDS = [
    { id: "", label: "전체" },
    { id: "video", label: "영상" },
    { id: "photo", label: "사진" },
    { id: "audio", label: "오디오" },
  ];

  var current = null; // open window state, or null

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function icon(id) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("aria-hidden", "true");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#" + id);
    svg.appendChild(use);
    return svg;
  }

  function kindOf(item) {
    var mime = String(item.mime_type || "");
    if (mime.indexOf("audio/") === 0 || item.media_kind === "audio") return "audio";
    if (mime.indexOf("image/") === 0 || item.media_kind === "photo") return "photo";
    return "video";
  }

  function fmtDuration(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    if (!s) return "—";
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m + ":" + (r < 10 ? "0" : "") + r;
  }

  function fmtSize(bytes) {
    var b = Number(bytes) || 0;
    if (!b) return "—";
    if (b < 1024 * 1024) return (b / 1024).toFixed(0) + " KB";
    if (b < 1024 * 1024 * 1024) return (b / (1024 * 1024)).toFixed(1) + " MB";
    return (b / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  }

  function fmtDate(value) {
    if (!value) return "—";
    var d = new Date(value);
    if (isNaN(d.getTime())) return String(value).slice(0, 10);
    return d.getFullYear() + "." + String(d.getMonth() + 1).padStart(2, "0") + "." + String(d.getDate()).padStart(2, "0");
  }

  function ensureCss() {
    if (document.querySelector('link[data-studio-picker-css="1"]')) return;
    var studioCss = document.querySelector('link[data-studio-css="1"]');
    var token = "";
    if (studioCss && studioCss.href.indexOf("?v=") >= 0) token = studioCss.href.slice(studioCss.href.indexOf("?v="));
    var link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = "/static/studio-picker.css" + token;
    link.setAttribute("data-studio-picker-css", "1");
    document.head.appendChild(link);
  }

  // Query for the current location + type filter + search, using the Library list API.
  function listParams(st) {
    var p = { sort: "newest" };
    if (st.location === "recent") p.sort = "recent";
    if (st.location === "favorite") p.favorite = true;
    if (st.location === "edited") p.filter = "edited";
    if (st.location === "collection" && st.collectionId) p.collection_id = st.collectionId;
    if (st.kind) p.kinds = st.kind;
    if (st.query) p.q = st.query;
    return p;
  }

  function load(st) {
    var gen = ++st.loadGen;
    st.main.setAttribute("aria-busy", "true");
    return window.VP_API.listMedia(listParams(st)).then(function (data) {
      if (st !== current || gen !== st.loadGen) return;
      st.items = ((data && data.items) || []).filter(function (it) { return !it.deleted_at; });
      if (st.focusIndex >= st.items.length) st.focusIndex = st.items.length - 1;
      renderMain(st);
    }).catch(function () {
      if (st !== current || gen !== st.loadGen) return;
      st.items = [];
      renderMain(st, "보관함을 불러오지 못했습니다.");
    }).finally(function () {
      st.main.removeAttribute("aria-busy");
    });
  }

  function loadCollections(st) {
    return window.VP_API.listCollections().then(function (data) {
      if (st !== current) return;
      st.collections = (data && data.items) || [];
      renderSidebar(st);
    }).catch(function () { /* the collections group simply stays empty */ });
  }

  // ===== Selection (single source of truth) =====
  function isSelected(st, id) {
    return st.selected.has(id);
  }

  function selectOnly(st, item) {
    st.selected.clear();
    st.selected.set(item.id, item);
  }

  function toggle(st, item) {
    if (st.selected.has(item.id)) st.selected.delete(item.id);
    else st.selected.set(item.id, item);
  }

  function selectRange(st, index) {
    var anchor = st.anchorIndex >= 0 ? st.anchorIndex : index;
    var from = Math.min(anchor, index);
    var to = Math.max(anchor, index);
    for (var i = from; i <= to; i++) {
      var it = st.items[i];
      if (it) st.selected.set(it.id, it);
    }
  }

  // Click rules follow file dialogs: click = select one, Ctrl = toggle, Shift = range.
  function handleItemClick(st, index, ev) {
    var item = st.items[index];
    if (!item) return;
    st.focusIndex = index;
    if (ev.shiftKey) {
      selectRange(st, index);
    } else if (ev.ctrlKey || ev.metaKey) {
      toggle(st, item);
      st.anchorIndex = index;
    } else {
      selectOnly(st, item);
      st.anchorIndex = index;
    }
    refreshSelection(st);
  }

  function selectionSummary(st) {
    var counts = { video: 0, photo: 0, audio: 0 };
    st.selected.forEach(function (it) { counts[kindOf(it)] += 1; });
    var parts = [];
    if (counts.video) parts.push("영상 " + counts.video + "개");
    if (counts.photo) parts.push("사진 " + counts.photo + "개");
    if (counts.audio) parts.push("오디오 " + counts.audio + "개");
    return parts.length ? parts.join(", ") + " 선택" : "선택된 항목 없음";
  }

  function refreshSelection(st) {
    var ids = new Set(st.selected.keys());
    st.main.querySelectorAll("[data-media-id]").forEach(function (node) {
      var on = ids.has(node.getAttribute("data-media-id"));
      node.classList.toggle("selected", on);
      node.setAttribute("aria-selected", on ? "true" : "false");
    });
    var n = st.selected.size;
    st.summary.textContent = selectionSummary(st);
    st.addBtn.textContent = "추가 (" + n + ")";
    st.addBtn.disabled = n === 0;
  }

  // ===== Rendering =====
  function renderSidebar(st) {
    var box = st.sidebar;
    box.textContent = "";
    LOCATIONS.forEach(function (loc) {
      var b = el("button", "stp-loc" + (st.location === loc.id || (loc.id === "collections" && st.location === "collection") ? " active" : ""));
      b.type = "button";
      b.setAttribute("data-stp-loc", loc.id);
      b.appendChild(icon(loc.icon));
      b.appendChild(el("span", "", loc.label));
      if (loc.id === "collections") {
        var chev = icon(st.collectionsOpen ? "i-chev-up" : "i-chev-down");
        chev.classList.add("stp-loc-chev");
        b.appendChild(chev);
        b.setAttribute("aria-expanded", st.collectionsOpen ? "true" : "false");
      }
      b.addEventListener("click", function () {
        if (loc.id === "collections") {
          st.collectionsOpen = !st.collectionsOpen;
          if (st.collectionsOpen && !st.collections) loadCollections(st);
          renderSidebar(st);
          return;
        }
        setLocation(st, loc.id);
      });
      box.appendChild(b);
      if (loc.id === "collections" && st.collectionsOpen) {
        var list = el("div", "stp-coll-list");
        var cols = st.collections || [];
        if (!cols.length) list.appendChild(el("div", "stp-coll-empty", st.collections ? "컬렉션 없음" : "불러오는 중..."));
        cols.forEach(function (c) {
          var cb = el("button", "stp-loc stp-coll" + (st.location === "collection" && st.collectionId === c.id ? " active" : ""));
          cb.type = "button";
          cb.setAttribute("data-stp-collection", c.id);
          cb.appendChild(el("span", "", c.name || "컬렉션"));
          cb.addEventListener("click", function () { setLocation(st, "collection", c); });
          list.appendChild(cb);
        });
        box.appendChild(list);
      }
    });
  }

  function locationLabel(st) {
    if (st.location === "collection") return "컬렉션 › " + (st.collectionName || "");
    var loc = LOCATIONS.find(function (l) { return l.id === st.location; });
    return loc ? loc.label : "보관함";
  }

  function setLocation(st, loc, collection) {
    st.location = loc;
    st.collectionId = collection ? collection.id : null;
    st.collectionName = collection ? collection.name : "";
    st.focusIndex = -1;
    renderSidebar(st);
    st.crumb.textContent = locationLabel(st);
    load(st);
  }

  function renderKindFilter(st) {
    st.kindSeg.querySelectorAll("button").forEach(function (b) {
      var on = b.getAttribute("data-stp-kind") === st.kind;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function renderViewToggle(st) {
    st.viewSeg.querySelectorAll("button").forEach(function (b) {
      var on = b.getAttribute("data-stp-view") === st.view;
      b.classList.toggle("active", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function markFocus(st) {
    st.main.querySelectorAll(".stp-focused").forEach(function (n) { n.classList.remove("stp-focused"); });
    if (st.focusIndex < 0) return;
    var node = st.main.querySelector('[data-index="' + st.focusIndex + '"]');
    if (node) {
      node.classList.add("stp-focused");
      if (node.scrollIntoView) node.scrollIntoView({ block: "nearest" });
    }
  }

  function renderGrid(st) {
    var grid = el("div", "media-grid stp-grid");
    grid.id = "stpGrid";
    grid.setAttribute("role", "listbox");
    grid.setAttribute("aria-multiselectable", "true");
    st.main.appendChild(grid);
    window.VP_VIEWS.renderMediaGrid(grid, st.items, {
      selectedIds: new Set(st.selected.keys()),
      groupByDate: false,
    });
    if (window.VP_GALLERY_ZOOM) window.VP_GALLERY_ZOOM.layoutGrid(grid);
    grid.querySelectorAll(".media-card").forEach(function (card) {
      card.setAttribute("role", "option");
    });
  }

  function renderList(st) {
    var table = el("div", "stp-list");
    table.setAttribute("role", "listbox");
    table.setAttribute("aria-multiselectable", "true");
    var head = el("div", "stp-row stp-row-head");
    ["이름", "길이", "날짜", "크기"].forEach(function (t) { head.appendChild(el("span", "", t)); });
    table.appendChild(head);
    st.items.forEach(function (item, idx) {
      var row = el("div", "stp-row" + (isSelected(st, item.id) ? " selected" : ""));
      row.setAttribute("data-media-id", item.id);
      row.setAttribute("data-index", String(idx));
      row.setAttribute("role", "option");
      var name = el("span", "stp-row-name");
      if (item.thumb_url) {
        var img = el("img", "stp-row-thumb");
        img.src = item.thumb_url;
        img.alt = "";
        img.loading = "lazy";
        name.appendChild(img);
      } else {
        var ph = el("span", "stp-row-thumb stp-row-thumb-audio");
        ph.appendChild(icon("i-music"));
        name.appendChild(ph);
      }
      name.appendChild(el("span", "", item.title || "미디어"));
      row.appendChild(name);
      row.appendChild(el("span", "", kindOf(item) === "photo" ? "사진" : fmtDuration(item.duration_sec)));
      row.appendChild(el("span", "", fmtDate(item.taken_at || item.ingested_at || item.created_at)));
      row.appendChild(el("span", "", fmtSize(item.plain_size)));
      table.appendChild(row);
    });
    st.main.appendChild(table);
  }

  function renderMain(st, errorText) {
    st.main.textContent = "";
    if (!st.items.length) {
      st.main.appendChild(el("div", "stp-empty", errorText || "여기에 표시할 미디어가 없습니다."));
    } else if (st.view === "list") {
      renderList(st);
    } else {
      renderGrid(st);
    }
    refreshSelection(st);
    markFocus(st);
  }

  // ===== Add / close =====
  function confirmAdd(st, items) {
    var picked = items || Array.from(st.selected.values());
    if (!picked.length) return;
    var mode = st.mode;
    var onAdd = st.onAdd;
    close();
    if (typeof onAdd === "function") onAdd(picked, mode);
  }

  function close() {
    if (!current) return;
    var st = current;
    current = null;
    document.removeEventListener("keydown", st.onKey, true);
    st.backdrop.remove();
    if (st.returnFocus && st.returnFocus.focus) {
      try { st.returnFocus.focus({ preventScroll: true }); } catch (_e) { /* ignore */ }
    }
  }

  function columnsInGrid(st) {
    var cards = Array.prototype.slice.call(st.main.querySelectorAll("[data-index]"));
    if (cards.length < 2) return 1;
    var top = cards[0].offsetTop;
    var cols = 0;
    for (var i = 0; i < cards.length; i++) {
      if (cards[i].offsetTop !== top) break;
      cols += 1;
    }
    return Math.max(1, cols);
  }

  function moveFocus(st, delta, ev) {
    if (!st.items.length) return;
    var next = st.focusIndex < 0 ? 0 : st.focusIndex + delta;
    next = Math.max(0, Math.min(st.items.length - 1, next));
    st.focusIndex = next;
    if (ev.shiftKey) {
      selectRange(st, next);
    } else if (!ev.ctrlKey && !ev.metaKey) {
      selectOnly(st, st.items[next]);
      st.anchorIndex = next;
    }
    refreshSelection(st);
    markFocus(st);
  }

  function onKeyDown(st, ev) {
    if (st !== current) return;
    if (ev.key === "Escape") {
      ev.preventDefault();
      ev.stopPropagation();
      close();
      return;
    }
    // The focused size slider keeps its native arrow keys; Esc above still closes.
    if (st.sizeControl && st.sizeControl.contains(ev.target)) {
      ev.stopPropagation();
      return;
    }
    var inSearch = ev.target === st.search;
    if (ev.key === "Enter") {
      if (ev.target && ev.target.tagName === "BUTTON" && ev.target !== st.addBtn) return;
      ev.preventDefault();
      ev.stopPropagation();
      if (!st.selected.size && st.focusIndex >= 0) selectOnly(st, st.items[st.focusIndex]);
      confirmAdd(st);
      return;
    }
    // Left/Right inside the search field keep moving the text caret while there is text.
    if (inSearch && st.search.value && (ev.key === "ArrowLeft" || ev.key === "ArrowRight")) return;
    var cols = st.view === "list" ? 1 : columnsInGrid(st);
    var delta = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: cols, ArrowUp: -cols }[ev.key];
    if (delta === undefined) return;
    if (st.view === "list" && (ev.key === "ArrowLeft" || ev.key === "ArrowRight")) return;
    ev.preventDefault();
    moveFocus(st, delta, ev);
  }

  function buildSegment(options, attr, testidPrefix) {
    var seg = el("div", "uk-seg stp-seg");
    seg.setAttribute("role", "group");
    options.forEach(function (o) {
      var b = el("button", "uk-seg-item", o.label);
      b.type = "button";
      b.setAttribute(attr, o.id);
      b.setAttribute("data-testid", testidPrefix + (o.id || "all"));
      seg.appendChild(b);
    });
    return seg;
  }

  function open(opts) {
    opts = opts || {};
    close();
    ensureCss();
    var mode = opts.mode || "video";
    var st = {
      mode: mode,
      onAdd: opts.onAdd,
      returnFocus: document.activeElement,
      location: "all",
      collectionId: null,
      collectionName: "",
      collections: null,
      collectionsOpen: false,
      kind: typeof opts.initialKind === "string" ? opts.initialKind
        : (mode === "audio" ? "audio" : (mode === "image" ? "photo" : "video")),
      query: "",
      view: "grid",
      items: [],
      selected: new Map(),
      anchorIndex: -1,
      focusIndex: -1,
      loadGen: 0,
    };
    current = st;

    var backdrop = el("div", "stp-backdrop");
    backdrop.setAttribute("data-testid", "studio-picker-backdrop");
    backdrop.addEventListener("pointerdown", function (ev) {
      if (ev.target === backdrop) close();
    });
    st.backdrop = backdrop;

    var win = el("div", "stp-window");
    win.setAttribute("role", "dialog");
    win.setAttribute("aria-modal", "true");
    win.setAttribute("aria-label", "미디어 추가");
    win.setAttribute("data-testid", "studio-picker-window");
    backdrop.appendChild(win);

    // Top bar: title, breadcrumb, search, type filter, view toggle, close.
    var top = el("div", "stp-top");
    var title = el("h2", "stp-title", "미디어 추가");
    title.id = "stpTitle";
    top.appendChild(title);
    st.crumb = el("span", "stp-crumb", "보관함");
    st.crumb.setAttribute("data-testid", "studio-picker-crumb");
    top.appendChild(st.crumb);
    top.appendChild(el("span", "stp-spacer"));

    var searchWrap = el("label", "stp-search");
    searchWrap.appendChild(icon("i-search"));
    st.search = el("input", "uk-input");
    st.search.type = "search";
    st.search.placeholder = "검색";
    st.search.setAttribute("aria-label", "미디어 검색");
    st.search.setAttribute("data-testid", "studio-picker-search");
    var searchTimer = 0;
    st.search.addEventListener("input", function () {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(function () {
        st.query = st.search.value.trim();
        load(st);
      }, 180);
    });
    searchWrap.appendChild(st.search);
    top.appendChild(searchWrap);

    st.kindSeg = buildSegment(KINDS, "data-stp-kind", "studio-picker-kind-");
    st.kindSeg.setAttribute("aria-label", "종류");
    st.kindSeg.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-stp-kind]");
      if (!b) return;
      st.kind = b.getAttribute("data-stp-kind");
      renderKindFilter(st);
      load(st);
    });
    top.appendChild(st.kindSeg);

    st.viewSeg = buildSegment([{ id: "grid", label: "격자" }, { id: "list", label: "목록" }], "data-stp-view", "studio-picker-view-");
    st.viewSeg.setAttribute("aria-label", "보기 방식");
    st.viewSeg.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-stp-view]");
      if (!b) return;
      st.view = b.getAttribute("data-stp-view");
      renderViewToggle(st);
      renderMain(st);
    });
    // The Library never hides its size slider, so the picker keeps it in list view too.
    if (window.VP_GALLERY_ZOOM) {
      st.sizeControl = window.VP_GALLERY_ZOOM.createSizeControl("studio-picker-size");
      top.appendChild(st.sizeControl);
    }
    top.appendChild(st.viewSeg);

    var closeBtn = el("button", "uk-icon-btn stp-close");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", "닫기");
    closeBtn.setAttribute("data-testid", "studio-picker-close");
    closeBtn.appendChild(icon("i-x"));
    closeBtn.addEventListener("click", function () { close(); });
    top.appendChild(closeBtn);
    win.appendChild(top);

    // Body: locations sidebar + main area.
    var body = el("div", "stp-body");
    st.sidebar = el("nav", "stp-sidebar");
    st.sidebar.setAttribute("aria-label", "위치");
    body.appendChild(st.sidebar);
    st.main = el("div", "stp-main");
    st.main.tabIndex = -1;
    body.appendChild(st.main);
    win.appendChild(body);

    st.main.addEventListener("click", function (ev) {
      // The card's own select circle toggles, like Ctrl+click.
      if (ev.target.closest(".card-select-btn") && !(ev.ctrlKey || ev.metaKey || ev.shiftKey)) {
        var cnode = ev.target.closest("[data-media-id]");
        if (cnode) handleItemClick(st, Number(cnode.getAttribute("data-index")), { ctrlKey: true });
        return;
      }
      var node = ev.target.closest("[data-media-id]");
      if (!node || !st.main.contains(node)) return;
      ev.preventDefault();
      ev.stopPropagation();
      handleItemClick(st, Number(node.getAttribute("data-index")), ev);
    });
    st.main.addEventListener("dblclick", function (ev) {
      var node = ev.target.closest("[data-media-id]");
      if (!node || !st.main.contains(node)) return;
      ev.preventDefault();
      var item = st.items[Number(node.getAttribute("data-index"))];
      if (!item) return;
      // Double-click adds the selection when the item is part of it, else just this item.
      confirmAdd(st, st.selected.has(item.id) && st.selected.size > 1 ? null : [item]);
    });

    // Bottom bar: selection summary, 취소, 추가 (N).
    var bottom = el("div", "stp-bottom");
    st.summary = el("span", "stp-summary", "선택된 항목 없음");
    st.summary.setAttribute("data-testid", "studio-picker-summary");
    bottom.appendChild(st.summary);
    // v1.6.4: select every item in the current filtered view with one click.
    var allBtn = el("button", "uk-btn stp-select-all", "모두 선택");
    allBtn.type = "button";
    allBtn.setAttribute("data-testid", "studio-picker-select-all");
    allBtn.title = "지금 보이는 항목을 모두 선택";
    allBtn.addEventListener("click", function () {
      if (st.main.getAttribute("aria-busy") === "true") return;
      st.items.forEach(function (it) { st.selected.set(it.id, it); });
      refreshSelection(st);
    });
    bottom.appendChild(allBtn);
    bottom.appendChild(el("span", "stp-spacer"));

    // The previous Studio pickers could upload local files; keep that path here.
    if (window.VP_API && typeof window.VP_API.uploadMedia === "function") {
      var upInput = el("input");
      upInput.type = "file";
      upInput.multiple = true;
      upInput.hidden = true;
      upInput.id = "stpUploadInput";
      upInput.accept = mode === "audio"
        ? "audio/*,.mp3,.m4a,.wav,.flac,.ogg,.opus"
        : (mode === "image"
          ? "image/jpeg,image/png,image/webp,.jpg,.jpeg,.png,.webp"
          : "video/*,audio/*,image/jpeg,image/png,image/webp,.mp4,.mkv,.webm,.mov,.m4v");
      var upBtn = el("button", "uk-btn stp-upload", "파일 업로드");
      upBtn.type = "button";
      upBtn.setAttribute("data-testid", "studio-picker-upload");
      upBtn.addEventListener("click", function () { upInput.click(); });
      upInput.addEventListener("change", function () {
        var files = Array.prototype.slice.call(upInput.files || []);
        upInput.value = "";
        if (!files.length) return;
        upBtn.disabled = true;
        var uploaded = [];
        (async function () {
          try {
            for (var i = 0; i < files.length; i++) {
              upBtn.textContent = "업로드 중 (" + (i + 1) + "/" + files.length + ")...";
              var req = window.VP_API.uploadMedia(files[i]);
              var res = await (req && req.promise ? req.promise : req);
              var item = (res && (res.item || res.media || res)) || null;
              if (item && item.id) uploaded.push(item);
            }
            if (st !== current) return;
            if (typeof opts.onUploaded === "function") opts.onUploaded();
            if (uploaded.length) confirmAdd(st, uploaded);
          } catch (err) {
            upBtn.disabled = false;
            upBtn.textContent = "파일 업로드";
            st.summary.textContent = (err && err.message) || "파일 업로드 실패";
          }
        })();
      });
      bottom.appendChild(upInput);
      bottom.appendChild(upBtn);
    }
    // The previous audio picker could import a link as background music; keep that path.
    if (mode === "audio" && typeof opts.onLinkImport === "function") {
      var linkBtn = el("button", "uk-btn stp-link", "링크 가져오기");
      linkBtn.type = "button";
      linkBtn.setAttribute("data-testid", "studio-picker-link");
      linkBtn.addEventListener("click", function () {
        close();
        opts.onLinkImport();
      });
      bottom.appendChild(linkBtn);
    }
    var cancelBtn = el("button", "uk-btn stp-cancel", "취소");
    cancelBtn.type = "button";
    cancelBtn.setAttribute("data-testid", "studio-picker-cancel");
    cancelBtn.addEventListener("click", function () { close(); });
    bottom.appendChild(cancelBtn);
    st.addBtn = el("button", "uk-btn uk-btn-primary stp-add", "추가 (0)");
    st.addBtn.type = "button";
    st.addBtn.disabled = true;
    st.addBtn.setAttribute("data-testid", "studio-picker-add");
    st.addBtn.addEventListener("click", function () { confirmAdd(st); });
    bottom.appendChild(st.addBtn);
    win.appendChild(bottom);

    st.onKey = function (ev) { onKeyDown(st, ev); };
    document.addEventListener("keydown", st.onKey, true);

    document.body.appendChild(backdrop);
    renderSidebar(st);
    renderKindFilter(st);
    renderViewToggle(st);
    load(st);
    st.search.focus({ preventScroll: true });
  }

  window.VP_STUDIO_PICKER = {
    open: open,
    close: close,
    isOpen: function () { return !!current; },
  };
})();
