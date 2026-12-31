/* Quiet Glass UI Kit — 미디어 격자 (MediaGrid). Options: media-grid.md */
(function (global) {
  "use strict";

  var kit = global.UIKit;
  var listeners = new Set();
  var instances = new WeakMap();

  // Standalone persistence; host apps may register their existing shared preference.
  var fallbackCols = 5;
  var fallbackUser = "";
  function fallbackKey() { return "uk_media_grid_cols:" + fallbackUser; }
  function defaultRowHeight(cols) {
    return Math.round(Math.max(150, Math.min(350, 400 - cols * 30)));
  }
  var store = {
    min: 3,
    max: 10,
    defaultCols: 5,
    get: function () {
      try {
        var saved = Number(localStorage.getItem(fallbackKey()));
        if (saved >= 3 && saved <= 10) return saved;
      } catch (_e) { /* Storage may be unavailable. */ }
      return fallbackCols || 5;
    },
    set: function (cols) {
      fallbackCols = cols;
      try { localStorage.setItem(fallbackKey(), String(cols)); } catch (_e) { /* Keep in-memory value. */ }
    },
    rowHeight: defaultRowHeight,
    setUser: function (user) { fallbackUser = user == null ? "" : String(user); fallbackCols = 5; notifySize(); }
  };

  function notifySize() {
    Array.from(listeners).forEach(function (fn) { fn(); });
  }
  function subscribe(fn) {
    listeners.add(fn);
    return function () { listeners.delete(fn); };
  }
  function setStore(next) {
    if (next) store = next;
    notifySize();
  }

  function el(tag, cls, text, testId) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    if (testId) node.setAttribute("data-testid", testId);
    return node;
  }
  function button(cls, text, testId, label) {
    var b = el("button", cls, text, testId);
    b.type = "button";
    if (label) b.setAttribute("aria-label", label);
    return b;
  }

  function createSizeSlider(testId) {
    var label = el("label", "uk-mg-size");
    label.title = "썸네일 크기";
    label.appendChild(el("span", "", "크기"));
    var input = el("input", "uk-slider", null, testId || "media-grid-size");
    input.type = "range";
    input.step = "1";
    input.setAttribute("aria-label", "썸네일 크기");
    function sync() {
      input.min = String(store.min);
      input.max = String(store.max);
      input.value = String(store.max + store.min - store.get());
    }
    input.addEventListener("input", function () {
      var cols = store.max + store.min - Number(input.value);
      store.set(Math.max(store.min, Math.min(store.max, cols)));
      notifySize();
    });
    label.appendChild(input);
    var unsubscribe = subscribe(sync);
    sync();
    label.destroy = unsubscribe;
    return label;
  }

  function kindOf(item) {
    if (item.media_kind === "photo" || item.media_kind === "image") return "image";
    if (item.media_kind === "video" || item.media_kind === "audio") return item.media_kind;
    var mime = String(item.mime_type || "");
    if (mime.indexOf("image/") === 0) return "image";
    if (mime.indexOf("audio/") === 0) return "audio";
    return "video";
  }
  function duration(sec) {
    var n = Math.max(0, Math.round(Number(sec) || 0));
    if (!n) return "";
    var h = Math.floor(n / 3600);
    var m = Math.floor((n % 3600) / 60);
    var s = String(n % 60).padStart(2, "0");
    return h ? h + ":" + String(m).padStart(2, "0") + ":" + s : m + ":" + s;
  }
  function ratio(w, h) {
    w = Number(w);
    h = Number(h);
    return Number.isFinite(w) && Number.isFinite(h) && w > 0 && h > 0 ? w / h : 0;
  }
  function titleOf(item) {
    return item.title || item.source_name || "(제목 없음)";
  }
  function thumbnailOf(item) {
    if (item.thumb_url) return item.thumb_url + (item.thumb_rev ? "?v=" + encodeURIComponent(item.thumb_rev) : "");
    if (window.VP_API && window.VP_API.fallbackThumbUrl) return window.VP_API.fallbackThumbUrl("media", item.id);
    return "/api/media/" + encodeURIComponent(item.id) + "/thumb";
  }
  function safeUrl(url) {
    var value = String(url || "");
    var compact = value.replace(/[\u0000-\u0020]/g, "").toLowerCase();
    if (/^(javascript|vbscript|data):/.test(compact)) return "";
    return value;
  }

  var defaults = {
    search: false,
    typeFilter: false,
    sizeSlider: false,
    viewToggle: false,
    selection: false,
    typeBadge: true,
    durationBadge: true,
    title: "below",
    metadata: null,
    view: "grid",
    type: "all",
    pagination: "fixed",
    limit: 0,
    batchSize: 30,
    rowHeight: 190,
    scaleWithSize: true,
    scroll: false,
    doubleClickToOpen: false,
    emptyText: "표시할 사진·영상이 없습니다.",
    thumbnail: thumbnailOf,
    cardClass: "",
    gridClass: "",
    className: "",
    cardTestId: "media-grid-card"
  };

  function createMediaGrid(container, options) {
    if (!container) throw new Error("MediaGrid requires a container");
    var previous = instances.get(container);
    if (previous) previous.destroy();

    var o = Object.assign({}, defaults, options || {});
    var items = Array.isArray(o.items) ? o.items.slice() : [];
    var selected = new Map();
    var query = "";
    var type = o.type;
    var view = o.view === "list" ? "list" : "grid";
    var filtered = [];
    var shown = 0;
    var message = o.loading ? (typeof o.loading === "string" ? o.loading : "불러오는 중…") : "";
    var destroyed = false;
    var observer = null;
    var sentinel = null;
    var toolbar = null;
    var toolbarSlider = null;
    var generation = 0;
    var fetching = false;
    var remoteDone = false;
    var anchorId = null;

    var root = el("section", "uk-mg" + (o.className ? " " + o.className : ""), null, "media-grid");
    root.setAttribute("aria-label", o.label || "미디어 격자");
    var grid = el("div", "uk-mg-grid" + (o.gridClass ? " " + o.gridClass : ""), null, "media-grid-items");
    root.appendChild(grid);
    container.appendChild(root);

    (o.selectedIds || []).forEach(function (id) {
      var found = items.find(function (it) { return String(it.id) === String(id); });
      if (found) selected.set(String(found.id), found);
    });

    function setAspect(card, ar) {
      card.style.setProperty("--uk-mg-ar", String(ar || 16 / 9));
    }

    function syncSize() {
      var base = store.rowHeight(store.defaultCols);
      var scale = o.scaleWithSize ? store.rowHeight(store.get()) / base : 1;
      root.style.setProperty("--uk-mg-h", Math.round(Number(o.rowHeight) * scale) + "px");
    }

    function renderToolbar() {
      if (toolbarSlider) { toolbarSlider.destroy(); toolbarSlider = null; }
      if (toolbar) { toolbar.remove(); toolbar = null; }
      if (!o.search && !o.typeFilter && !o.sizeSlider && !o.viewToggle) return;
      toolbar = el("div", "uk-mg-toolbar", null, "media-grid-toolbar");

      if (o.search) {
        var search = el("input", "uk-input uk-mg-search", null, "media-grid-search");
        search.type = "search";
        search.placeholder = o.searchPlaceholder || "미디어 검색";
        search.setAttribute("aria-label", search.placeholder);
        search.value = query;
        search.addEventListener("input", function () {
          query = search.value;
          render(true);
        });
        toolbar.appendChild(search);
      }
      if (o.typeFilter) {
        var filter = el("select", "uk-select uk-mg-filter", null, "media-grid-type");
        filter.setAttribute("aria-label", "미디어 종류");
        [["all", "전체"], ["video", "영상"], ["image", "사진"], ["audio", "오디오"]].forEach(function (pair) {
          var opt = el("option", "", pair[1]);
          opt.value = pair[0];
          filter.appendChild(opt);
        });
        filter.value = type;
        filter.addEventListener("change", function () {
          type = filter.value;
          render(true);
        });
        toolbar.appendChild(filter);
      }
      var right = el("div", "uk-mg-toolbar-end");
      if (o.sizeSlider) {
        toolbarSlider = createSizeSlider("media-grid-size");
        right.appendChild(toolbarSlider);
      }
      if (o.viewToggle) {
        var toggle = kit.createSegmented({
          items: [{ value: "grid", label: "격자" }, { value: "list", label: "목록" }],
          value: view,
          onChange: function (next) {
            view = next;
            grid.classList.toggle("is-list", view === "list");
          }
        });
        toggle.setAttribute("aria-label", "보기 방식");
        toggle.querySelectorAll("button").forEach(function (b) {
          b.setAttribute("data-testid", "media-grid-view-" + b.dataset.value);
        });
        right.appendChild(toggle);
      }
      toolbar.appendChild(right);
      root.insertBefore(toolbar, grid);
    }

    function badgeBar(item) {
      var kind = kindOf(item);
      var bar = el("span", "uk-mg-badges");
      if (o.typeBadge) {
        var labels = { image: "사진", video: "영상", audio: "오디오" };
        bar.appendChild(el("span", "uk-mg-badge", labels[kind], "media-grid-type-badge"));
      }
      if (o.durationBadge && kind !== "image") {
        var d = duration(item.duration_sec);
        if (d) bar.appendChild(el("span", "uk-mg-badge", d, "media-grid-duration-badge"));
      }
      return bar.childNodes.length ? bar : null;
    }

    function emitSelection() {
      grid.querySelectorAll(".uk-mg-card").forEach(function (card) {
        var id = card.getAttribute("data-uk-mg-id");
        var on = selected.has(id);
        card.classList.toggle("is-selected", on);
        var check = card.querySelector(".uk-mg-select");
        if (check) {
          check.setAttribute("aria-pressed", on ? "true" : "false");
          check.textContent = on ? "✓" : "";
        }
      });
      if (typeof o.onSelectionChange === "function") {
        o.onSelectionChange(Array.from(selected.values()).map(function (it) { return it.id; }), Array.from(selected.values()));
      }
    }

    function toggleSelection(item, range) {
      var id = String(item.id);
      var turnOn = !selected.has(id);
      if (range && anchorId !== null) {
        var a = filtered.findIndex(function (it) { return String(it.id) === anchorId; });
        var b = filtered.findIndex(function (it) { return String(it.id) === id; });
        if (a >= 0 && b >= 0) {
          filtered.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(function (it) {
            if (turnOn) selected.set(String(it.id), it);
            else selected.delete(String(it.id));
          });
          emitSelection();
          return;
        }
      }
      if (turnOn) selected.set(id, item);
      else selected.delete(id);
      anchorId = id;
      emitSelection();
    }

    function openItem(item, ev) {
      if (typeof o.onOpen === "function") o.onOpen(item, filtered.slice(), ev);
    }

    function buildCard(item) {
      var id = String(item.id);
      var kind = kindOf(item);
      var name = titleOf(item);
      var card = el("article", "uk-mg-card" + (o.cardClass ? " " + o.cardClass : ""), null, o.cardTestId);
      card.setAttribute("data-uk-mg-id", id);
      var ar = ratio(item.width, item.height);
      setAspect(card, kind === "audio" ? 16 / 10 : ar);

      var open = button("uk-mg-open", null, o.cardTestId + "-open");
      open.title = name;
      var thumb = el("span", "uk-mg-thumb");
      var src = safeUrl(o.thumbnail(item));
      if (kind === "audio" && !item.thumb_url && o.thumbnail === thumbnailOf && !item.width) {
        thumb.appendChild(el("span", "uk-mg-audio", "♪"));
      } else if (src) {
        var img = el("img", "uk-mg-img");
        img.alt = "";
        img.loading = "lazy";
        img.decoding = "async";
        img.draggable = false;
        if (!ar && kind !== "audio") {
          img.addEventListener("load", function () {
            var natural = ratio(img.naturalWidth, img.naturalHeight);
            if (natural) setAspect(card, natural);
          }, { once: true });
        }
        img.src = src;
        thumb.appendChild(img);
      }
      var badges = badgeBar(item);
      if (badges) thumb.appendChild(badges);
      open.appendChild(thumb);

      if (o.title === "overlay") {
        thumb.appendChild(el("span", "uk-mg-overlay-title", name));
        card.classList.add("has-overlay-title");
      }
      var meta = typeof o.metadata === "function" ? o.metadata(item) : "";
      if (o.title === "below" || meta) {
        var caption = el("span", "uk-mg-caption");
        if (o.title === "below") caption.appendChild(el("span", "uk-mg-title", name));
        if (meta) caption.appendChild(el("span", "uk-mg-meta", String(meta)));
        open.appendChild(caption);
      }
      open.setAttribute("aria-label", name);

      open.addEventListener("click", function (ev) {
        if (o.selection && (ev.shiftKey || ev.ctrlKey || ev.metaKey || typeof o.onOpen !== "function")) {
          toggleSelection(item, ev.shiftKey);
          return;
        }
        if (!o.doubleClickToOpen) openItem(item, ev);
      });
      if (o.doubleClickToOpen) {
        open.addEventListener("dblclick", function (ev) { openItem(item, ev); });
        open.addEventListener("keydown", function (ev) {
          if (ev.key === "Enter") { ev.preventDefault(); openItem(item, ev); }
        });
      }
      card.appendChild(open);

      if (o.selection) {
        var on = selected.has(id);
        var check = button("uk-mg-select", on ? "✓" : "", "media-grid-select", name + " 선택");
        check.setAttribute("aria-pressed", on ? "true" : "false");
        card.classList.toggle("is-selected", on);
        check.addEventListener("click", function (ev) {
          ev.stopPropagation();
          toggleSelection(item, ev.shiftKey);
        });
        card.appendChild(check);
        card.classList.add("is-selectable");
      }
      return card;
    }

    function append(count) {
      if (sentinel) { sentinel.remove(); sentinel = null; }
      var end = Math.min(filtered.length, shown + count);
      var frag = document.createDocumentFragment();
      for (var i = shown; i < end; i++) frag.appendChild(buildCard(filtered[i]));
      shown = end;
      grid.appendChild(frag);
      attachMore();
    }

    function hasMore() {
      if (o.pagination !== "infinite" || message) return false;
      return shown < filtered.length || (typeof o.loadMore === "function" && !remoteDone);
    }

    function loadNext() {
      if (destroyed || fetching || !hasMore()) return;
      if (shown < filtered.length) {
        append(o.batchSize);
        return;
      }
      fetching = true;
      var gen = generation;
      Promise.resolve().then(function () {
        return o.loadMore();
      }).then(function (next) {
        if (destroyed || gen !== generation) return;
        fetching = false;
        next = Array.isArray(next) ? next : [];
        if (!next.length) remoteDone = true;
        var known = new Set(items.map(function (it) { return String(it.id); }));
        var added = next.filter(function (it) {
          var id = String(it.id);
          if (known.has(id)) return false;
          known.add(id);
          return true;
        });
        if (next.length && !added.length) remoteDone = true;
        items = items.concat(added);
        filtered = applyFilters();
        if (!filtered.length) render(false);
        else {
          var status = grid.querySelector(".uk-mg-status");
          if (status) status.remove();
          append(o.batchSize);
        }
      }).catch(function () {
        if (destroyed || gen !== generation) return;
        fetching = false;
        if (observer) observer.disconnect();
        if (sentinel) sentinel.remove();
        sentinel = button("uk-btn uk-btn-sm uk-mg-more", "다시 불러오기", "media-grid-retry");
        sentinel.addEventListener("click", loadNext);
        grid.appendChild(sentinel);
      });
    }

    function attachMore() {
      if (observer) { observer.disconnect(); observer = null; }
      if (sentinel) { sentinel.remove(); sentinel = null; }
      if (!hasMore() || destroyed) return;
      if (typeof IntersectionObserver !== "function") {
        sentinel = button("uk-btn uk-btn-sm uk-mg-more", "더 보기", "media-grid-more");
        sentinel.addEventListener("click", loadNext);
        grid.appendChild(sentinel);
        return;
      }
      sentinel = el("div", "uk-mg-sentinel");
      sentinel.setAttribute("aria-hidden", "true");
      grid.appendChild(sentinel);
      var current = sentinel;
      observer = new IntersectionObserver(function (entries) {
        if (current === sentinel && entries.some(function (e) { return e.isIntersecting; })) loadNext();
      }, { root: o.scroll ? grid : null, rootMargin: "120px" });
      observer.observe(sentinel);
    }

    function applyFilters() {
      var q = o.search ? query.trim().toLocaleLowerCase() : "";
      return items.filter(function (it) {
        if (type !== "all" && kindOf(it) !== type) return false;
        if (!q) return true;
        return (String(it.title || "") + " " + String(it.source_name || "")).toLocaleLowerCase().indexOf(q) !== -1;
      });
    }

    function render(resetScroll) {
      if (destroyed) return;
      if (observer) observer.disconnect();
      grid.textContent = "";
      sentinel = null;
      shown = 0;
      grid.classList.toggle("is-list", view === "list");
      grid.classList.toggle("is-scroll", !!o.scroll);
      filtered = applyFilters();
      if (message || !filtered.length) {
        grid.appendChild(el("div", "uk-mg-status", message || (items.length ? "검색 결과가 없습니다." : o.emptyText)));
        if (!message) attachMore();
      } else {
        var count = filtered.length;
        if (o.pagination === "infinite") count = Math.max(1, Number(o.batchSize) || 30);
        else if (Number(o.limit) > 0) count = Number(o.limit);
        append(count);
      }
      if (resetScroll) grid.scrollTop = 0;
    }

    var unsubscribe = subscribe(syncSize);

    var api = {
      el: root,
      grid: grid,
      setItems: function (next) {
        generation++;
        fetching = false;
        remoteDone = false;
        items = Array.isArray(next) ? next.slice() : [];
        message = "";
        render(true);
      },
      setMessage: function (text) {
        message = text || "";
        render(false);
      },
      update: function (next) {
        var changes = Object.assign({}, next || {});
        var nextItems = changes.items;
        delete changes.items;
        o = Object.assign({}, o, changes);
        root.className = "uk-mg" + (o.className ? " " + o.className : "");
        if ("type" in changes) type = changes.type;
        if ("view" in changes) view = changes.view === "list" ? "list" : "grid";
        if (!o.selection) selected.clear();
        if (Array.isArray(nextItems)) {
          generation++;
          fetching = false;
          remoteDone = false;
          items = nextItems.slice();
          message = "";
        }
        renderToolbar();
        syncSize();
        render(false);
      },
      getSelected: function () { return Array.from(selected.values()); },
      clearSelection: function () { selected.clear(); emitSelection(); },
      destroy: function () {
        if (destroyed) return;
        destroyed = true;
        generation++;
        if (observer) observer.disconnect();
        unsubscribe();
        if (toolbarSlider) toolbarSlider.destroy();
        items = [];
        filtered = [];
        selected.clear();
        root.remove();
        if (instances.get(container) === api) instances.delete(container);
      }
    };
    instances.set(container, api);
    renderToolbar();
    syncSize();
    render(false);
    return api;
  }

  kit.createMediaGrid = createMediaGrid;
  kit.createMediaGridSizeSlider = createSizeSlider;
  kit.setMediaGridSizeStore = setStore;
  kit.refreshMediaGridSize = notifySize;
  kit.setMediaGridUser = function (user) {
    if (typeof store.setUser === "function") store.setUser(user);
  };
  document.dispatchEvent(new Event("uk-media-grid-ready"));
})(window);
