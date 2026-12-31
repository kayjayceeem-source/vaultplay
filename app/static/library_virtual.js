/* Immich-style windowed timeline: compute justified flex rows once per layout,
 * keep only rows near the viewport, and preserve space with two spacers. */
(function () {
  "use strict";

  var OVERSCAN = 650;
  var grids = new Map();
  var decorate = null;

  function spacer(name) {
    var el = document.createElement("div");
    el.className = name;
    el.setAttribute("aria-hidden", "true");
    return el;
  }

  function uploadsOf(grid) {
    var out = [];
    for (var n = grid.firstElementChild; n && n.classList.contains("kp-uploading-card"); n = n.nextElementSibling) {
      out.push(n);
    }
    return out;
  }

  function metrics(g) {
    var grid = g.grid;
    var cs = window.getComputedStyle(grid);
    var width = grid.getBoundingClientRect().width
      - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
    if (width <= 0 && g.metrics) return g.metrics;
    return {
      width: width > 0 ? width : Math.max(320, window.innerWidth || 1024),
      rowH: parseFloat(cs.getPropertyValue("--justified-row-h")) || 250,
      rowGap: parseFloat(cs.rowGap) || 0,
      colGap: parseFloat(cs.columnGap) || 0,
      compact: grid.classList.contains("compact-clean"),
    };
  }

  function sameMetrics(a, b) {
    return a && b && Math.abs(a.width - b.width) < 0.5 && a.rowH === b.rowH &&
      a.rowGap === b.rowGap && a.colGap === b.colGap && a.compact === b.compact;
  }

  function cardWidth(item, m) {
    var audio = item.media_kind === "audio" || String(item.mime_type || "").indexOf("audio/") === 0;
    var w = audio ? 16 : (Number(item.width) || 16);
    var h = audio ? 10 : (Number(item.height) || 9);
    var ar = w / Math.max(1, h);
    var portrait = !audio && h > w && w > 0;
    ar = Math.max(0.55, Math.min(2.2, Number.isFinite(ar) && ar > 0 ? ar : (portrait ? 0.62 : 1.6)));
    ar = Number(ar.toFixed(4));
    var size = Math.min(m.rowH * ar, m.width, m.rowH * ar * 1.42);
    return Math.max(portrait ? 160 : 130, size);
  }

  function fits(row, size, m) {
    return row.used + m.colGap + size <= m.width + 0.05;
  }

  function setHeights(g) {
    var y = 0;
    g.rows.forEach(function (r, i) {
      if (r.type === "cards") r.height = g.cardHeight;
      else if (r.type === "header") {
        r.height = i === 0 && !g.uploadCount ? g.firstHeaderHeight : g.headerHeight;
      } else r.height = 0;
      r.top = y;
      y += r.height + g.metrics.rowGap;
    });
    g.total = g.rows.length ? y - g.metrics.rowGap : 0;
  }

  function layout(g) {
    var m = g.metrics;
    var rows = [];
    var line = null;
    var lastDate = "";
    g.dates = new Map();

    g.list.forEach(function (item, i) {
      if (g.cfg.grouped) {
        var dk = g.cfg.dateKey(item);
        if (dk !== lastDate || i === 0) {
          if (line) {
            if (fits(line, 0, m)) line.trailing = true;
            else rows.push({ type: "gap" });
          }
          line = null;
          g.dates.set(dk, rows.length);
          rows.push({ type: "header", key: dk });
          lastDate = dk;
        }
      }
      var size = cardWidth(item, m);
      if (line && fits(line, size, m)) {
        line.indices.push(i);
        line.used += m.colGap + size;
      } else {
        line = { type: "cards", indices: [i], used: size, trailing: false, end: false };
        rows.push(line);
      }
    });

    // Match the original grid's ::after, which prevents the final row stretching.
    if (line) {
      if (fits(line, m.width * 0.2, m)) line.end = true;
      else rows.push({ type: "end" });
    }
    g.rows = rows;
    setHeights(g);
  }

  function firstRowEndingAfter(rows, y) {
    var lo = 0;
    var hi = rows.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (rows[mid].top + rows[mid].height < y) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  }

  function contentTop(g) {
    return g.grid.getBoundingClientRect().top + g.uploadHeight;
  }

  function range(g) {
    var rows = g.rows;
    var top = -contentTop(g);
    var vh = window.innerHeight || 800;
    var start = firstRowEndingAfter(rows, top - OVERSCAN);
    var end = firstRowEndingAfter(rows, top + vh + OVERSCAN);
    if (start >= rows.length) start = Math.max(0, rows.length - 1);
    end = Math.min(rows.length, Math.max(start + 1, end + 1));
    return [start, end];
  }

  function discard(node, g) {
    if (window.VP_THUMB_MEMORY && node.classList && node.classList.contains("media-card")) {
      window.VP_THUMB_MEMORY.releaseWithin(node);
    }
    if (g.cfg.release) g.cfg.release(node);
    node.remove();
  }

  function keyOfCard(item) {
    return "c:" + String(item.id);
  }

  function thumbOf(item) {
    return (item.thumb_url || "") + (item.thumb_rev ? "?v=" + encodeURIComponent(item.thumb_rev) : "");
  }

  function draw(g, force) {
    var grid = g.grid;
    if (!g.rows.length) return;
    var rr = range(g);
    var start = rr[0];
    var end = rr[1];
    if (!force && start === g.start && end === g.end) return;

    var uploads = uploadsOf(grid);
    var pool = new Map();
    Array.from(grid.children).forEach(function (n) {
      if (uploads.indexOf(n) >= 0) return;
      var key = n._kpVirtualKey;
      if (!key && n.hasAttribute("data-media-id")) key = "c:" + n.getAttribute("data-media-id");
      if (key && !pool.has(key)) pool.set(key, n);
      else discard(n, g);
    });

    var desired = [];
    var gap = g.metrics.rowGap;
    if (uploads.length && !g.cfg.grouped) desired.push(g.uploadBreak);

    if (start > 0) {
      g.before.style.height = Math.max(0, g.rows[start].top - gap) + "px";
      desired.push(g.before);
    }

    function take(key) {
      var n = pool.get(key);
      if (n) pool.delete(key);
      return n;
    }

    for (var r = start; r < end; r++) {
      var row = g.rows[r];
      var node;
      if (row.type === "header") {
        var hk = "h:" + r + ":" + row.key;
        node = take(hk);
        if (!node || force && g.refreshHeaders) {
          var fresh = g.cfg.header(row.key);
          fresh._kpVirtualKey = hk;
          if (node) node.remove();
          node = fresh;
        }
        desired.push(node);
      } else if (row.type === "cards") {
        row.indices.forEach(function (i) {
          var item = g.list[i];
          var key = keyOfCard(item);
          var card = take(key);
          if (card && g.cfg.partial && g.initialRender) {
            var changed = g.changed.has(String(item.id));
            var previousThumb = card._kpThumb;
            if (changed || (previousThumb !== undefined && previousThumb !== thumbOf(item))) {
              discard(card, g);
              card = null;
            }
          }
          if (!card) {
            card = g.cfg.card(item, i);
            card._kpThumb = thumbOf(item);
          }
          card._kpVirtualKey = key;
          card.setAttribute("data-index", String(i));
          card.classList.toggle("selected", g.cfg.selected.has(item.id));
          desired.push(card);
        });
        if (row.trailing) desired.push(g.cfg.dateSpacer());
        if (row.end) desired.push(spacer("kp-virtual-end"));
      } else if (row.type === "gap") {
        var gapEl = spacer("media-date-spacer");
        gapEl.style.flexBasis = "100%";
        desired.push(gapEl);
      } else if (row.type === "end") {
        desired.push(spacer("kp-virtual-end"));
      }
    }

    if (end < g.rows.length) {
      var last = g.rows[end - 1];
      g.after.style.height = Math.max(0, g.total - (last.top + last.height) - gap) + "px";
      desired.push(g.after);
    }

    // Remove obsolete cards before inserting the new window.
    pool.forEach(function (n) {
      if (n === g.before || n === g.after || n === g.uploadBreak) {
        if (desired.indexOf(n) < 0) n.remove();
      } else discard(n, g);
    });

    var cursor = uploads.length ? uploads[uploads.length - 1].nextSibling : grid.firstChild;
    desired.forEach(function (n) {
      if (n === cursor) cursor = cursor.nextSibling;
      else grid.insertBefore(n, cursor || null);
    });
    while (cursor) {
      var next = cursor.nextSibling;
      discard(cursor, g);
      cursor = next;
    }

    g.start = start;
    g.end = end;
    g.initialRender = false;
    if (decorate && document.body.classList.contains("studio-picker-active")) decorate();
  }

  // Read the rendered dimensions so font, density and upload changes stay accurate.
  function measure(g) {
    var grid = g.grid;
    var changed = false;
    var card = grid.querySelector(".media-card[data-media-id]");
    if (card) {
      var ch = card.getBoundingClientRect().height;
      if (ch > 0 && Math.abs(ch - g.cardHeight) > 0.5) {
        g.cardHeight = ch;
        changed = true;
      }
    }
    var headers = grid.querySelectorAll(":scope > .media-date-header");
    for (var i = 0; i < headers.length; i++) {
      var h = headers[i];
      var hs = window.getComputedStyle(h);
      var height = h.getBoundingClientRect().height + (parseFloat(hs.marginTop) || 0);
      if (!height) continue;
      var first = g.rows[0] && g.rows[0].type === "header" &&
        g.start === 0 && i === 0 && !g.uploadCount;
      var field = first ? "firstHeaderHeight" : "headerHeight";
      if (Math.abs(g[field] - height) > 0.5) {
        g[field] = height;
        changed = true;
      }
      if (headers.length > 2 && i >= 1) break;
    }
    var uploads = uploadsOf(grid);
    var uploadHeight = 0;
    if (uploads.length) {
      var next = uploads[uploads.length - 1].nextElementSibling;
      if (next) {
        uploadHeight = next.getBoundingClientRect().top - grid.getBoundingClientRect().top;
        if (!g.cfg.grouped && next === g.uploadBreak) {
          var following = next.nextElementSibling;
          if (following) uploadHeight = following.getBoundingClientRect().top - grid.getBoundingClientRect().top;
        } else {
          var ns = window.getComputedStyle(next);
          uploadHeight += parseFloat(ns.marginTop) || 0;
        }
      }
    }
    if (Math.abs(uploadHeight - g.uploadHeight) > 0.5) {
      g.uploadHeight = uploadHeight;
      changed = true;
    }
    if (changed) {
      setHeights(g);
      draw(g, true);
    }
  }

  function active(g) {
    return grids.get(g.grid) === g;
  }

  function update(g, force) {
    if (!active(g)) return;
    var grid = g.grid;
    if (!grid.isConnected) return;
    // The owner cleared the grid (for example, while opening another view).
    if (!grid.querySelector(".media-card[data-media-id]") && !grid.querySelector(".kp-virtual-spacer")) {
      detach(grid);
      return;
    }
    if (!grid.getClientRects().length) return;

    var m = metrics(g);
    var uploadCount = uploadsOf(grid).length;
    var relayout = force || !sameMetrics(m, g.metrics) || uploadCount !== g.uploadCount;
    var anchor = null;

    if (relayout && g.metrics && !sameMetrics(m, g.metrics)) {
      var relative = -contentTop(g);
      if (relative > 0) {
        var ai = Math.min(g.rows.length - 1, firstRowEndingAfter(g.rows, relative));
        var row = g.rows[ai];
        while (row && row.type !== "cards" && ai < g.rows.length - 1) row = g.rows[++ai];
        if (row && row.type === "cards") anchor = { index: row.indices[0], offset: relative - row.top };
      }
    }

    if (relayout) {
      var densityChanged = g.metrics && (m.rowH !== g.metrics.rowH || m.compact !== g.metrics.compact);
      g.metrics = m;
      g.uploadCount = uploadCount;
      if (densityChanged) g.cardHeight = estimateCard(m);
      layout(g);
    }
    if (anchor) {
      for (var i = 0; i < g.rows.length; i++) {
        var r = g.rows[i];
        if (r.type === "cards" && r.indices.indexOf(anchor.index) >= 0) {
          window.scrollTo(window.scrollX, window.scrollY + contentTop(g) + r.top + Math.min(anchor.offset, r.height));
          break;
        }
      }
    }
    var before = g.start + ":" + g.end;
    draw(g, relayout);
    if (relayout || before !== g.start + ":" + g.end) measure(g);
    requestMore(g);
  }

  function estimateCard(m) {
    return m.rowH + (m.compact ? 0 : 44.1);
  }

  function requestMore(g) {
    var o = g.cfg.opts;
    if (g.end >= g.rows.length && o.hasMoreRemote && typeof o.onNeedMore === "function" && !g.remoteRequested) {
      g.remoteRequested = true;
      o.onNeedMore();
    }
  }

  function schedule(g) {
    if (g.raf) return;
    g.raf = window.requestAnimationFrame(function () {
      g.raf = 0;
      update(g, false);
    });
  }

  function detach(grid) {
    var g = grids.get(grid);
    if (!g) return;
    grids.delete(grid);
    if (g.raf) window.cancelAnimationFrame(g.raf);
    if (g.observer) g.observer.disconnect();
    grid.classList.remove("kp-virtual");
    Array.from(grid.children).forEach(function (n) {
      if (n.classList.contains("kp-virtual-spacer") || n.classList.contains("kp-virtual-end")) n.remove();
    });
  }

  function render(grid, list, cfg) {
    var previous = grids.get(grid);
    var savedY = window.scrollY;
    var g = {
      grid: grid,
      list: list.slice(),
      cfg: cfg,
      rows: [],
      start: -1,
      end: -1,
      before: spacer("kp-virtual-spacer"),
      after: spacer("kp-virtual-spacer"),
      uploadBreak: spacer("kp-virtual-spacer"),
      firstHeaderHeight: previous ? previous.firstHeaderHeight : 28,
      headerHeight: previous ? previous.headerHeight : 42,
      uploadHeight: previous ? previous.uploadHeight : 0,
      uploadCount: uploadsOf(grid).length,
      initialRender: true,
      refreshHeaders: true,
      changed: new Set((cfg.opts.changedIds || []).map(String)),
      remoteRequested: false,
      raf: 0,
    };
    g.metrics = metrics(previous ? Object.assign(g, { metrics: previous.metrics }) : g);
    g.cardHeight = previous && previous.metrics &&
      previous.metrics.rowH === g.metrics.rowH && previous.metrics.compact === g.metrics.compact
      ? previous.cardHeight : estimateCard(g.metrics);

    if (previous) {
      if (previous.raf) window.cancelAnimationFrame(previous.raf);
      if (previous.observer) previous.observer.disconnect();
    }
    grids.set(grid, g);
    grid.classList.add("kp-virtual");
    layout(g);
    draw(g, true);
    measure(g);
    g.refreshHeaders = false;

    if (cfg.partial && Math.abs(window.scrollY - savedY) > 1) {
      window.scrollTo(window.scrollX, savedY);
      draw(g, true);
    }

    if (typeof ResizeObserver === "function") {
      g.observer = new ResizeObserver(function () { schedule(g); });
      g.observer.observe(grid);
    }
    cfg.sync();
    if (window.VP_GALLERY_ZOOM) {
      window.requestAnimationFrame(function () {
        if (active(g)) window.VP_GALLERY_ZOOM.layoutGrid(grid);
      });
    }
    requestMore(g);
  }

  function dates(grid) {
    var g = grids.get(grid);
    if (!g) return null;
    return Array.from(g.dates.keys()).map(function (key) {
      return {
        getAttribute: function (name) { return name === "data-date-key" ? key : null; },
        scrollIntoView: function (opts) {
          if (!active(g) || !g.dates.has(key)) return;
          var row = g.rows[g.dates.get(key)];
          var y = window.scrollY + contentTop(g) + row.top;
          window.scrollTo({ top: Math.max(0, y), behavior: opts && opts.behavior || "auto" });
        },
      };
    });
  }

  function changed(grid) {
    var g = grids.get(grid);
    if (g) update(g, true);
  }

  function remove(grid, ids) {
    var g = grids.get(grid);
    if (!g) return -1;
    var set = new Set(ids.map(String));
    var before = g.list.length;
    g.list = g.list.filter(function (it) { return !set.has(String(it.id)); });
    var n = before - g.list.length;
    if (!n) return 0;
    if (!g.list.length) {
      Array.from(grid.children).forEach(function (child) {
        if (!child.classList.contains("kp-uploading-card")) discard(child, g);
      });
      detach(grid);
      return n;
    }
    update(g, true);
    g.cfg.sync();
    return n;
  }

  function patch(grid, id, property, value) {
    var g = grids.get(grid);
    if (!g) return;
    g.list.forEach(function (item) {
      if (String(item.id) === String(id)) item[property] = value;
    });
  }

  function refresh(grid) {
    if (grids.has(grid)) schedule(grids.get(grid));
  }

  window.addEventListener("scroll", function () {
    grids.forEach(function (g) { schedule(g); });
  }, { passive: true, capture: true });
  window.addEventListener("resize", function () {
    grids.forEach(function (g) { schedule(g); });
  });

  window.VP_LIBRARY_VIRTUAL = {
    enabled: function (grid, list) {
      return !!grid && grid.id === "mediaGrid" && list.length > 60 &&
        typeof window.requestAnimationFrame === "function";
    },
    has: function (grid) { return grids.has(grid); },
    render: render,
    detach: detach,
    dates: dates,
    changed: changed,
    remove: remove,
    patch: patch,
    refresh: refresh,
    setDecorator: function (fn) { decorate = fn; },
    clear: function () {
      Array.from(grids.keys()).forEach(detach);
    },
  };
})();
