/* KeepPlay v1.3.0 M2B — People View, Person Timeline, Anchored Actions Popover & Search Bar People Chips.
 * Security (해커-도로 P1): ALL person names, counts, and titles rendered strictly via textContent (ZERO innerHTML).
 */
(function () {
  "use strict";

  // v1.6.4 inline "이름 추가": type a name under an unnamed face and press Enter.
  // Shared by the viewer face chips and the People cards.
  function buildInlineNameField(opts) {
    var wrap = document.createElement("div");
    wrap.className = "kp-inline-name";
    var input = document.createElement("input");
    input.type = "text";
    input.className = "uk-input kp-inline-name-input";
    input.placeholder = "이름 추가";
    input.setAttribute("aria-label", opts.initialName ? "이름 수정" : "이름 추가");
    input.setAttribute("data-testid", opts.testId || "inline-name-input");
    input.autocomplete = "off";
    input.maxLength = 120;
    if (opts.initialName) {
      input.value = opts.initialName;
      input.title = "이름을 수정하고 Enter를 누르세요. 비우고 Enter를 누르면 이름이 지워집니다.";
      input.dataset.personId = opts.personId || "";
    }
    ["click", "pointerdown", "mousedown", "dblclick"].forEach(function (type) {
      wrap.addEventListener(type, function (ev) { ev.stopPropagation(); });
    });

    function submit(name) {
      if (input.disabled) return;
      input.disabled = true;
      if (clearBtn) clearBtn.disabled = true;
      Promise.resolve(opts.onSubmit(name)).then(function () {
        input.disabled = false;
        if (clearBtn) clearBtn.disabled = false;
        if (!opts.initialName) input.value = "";
      }, function () {
        input.disabled = false;
        if (clearBtn) clearBtn.disabled = false;
        input.focus();
      });
    }

    input.addEventListener("keydown", function (ev) {
      ev.stopPropagation();
      if (ev.key === "Escape") {
        input.value = opts.initialName || "";
        input.blur();
        return;
      }
      if (ev.key !== "Enter" || ev.isComposing) return;
      ev.preventDefault();
      var name = input.value.trim();
      if (opts.initialName && name === opts.initialName) {
        input.blur();
        return;
      }
      if (!name && !opts.initialName) return;
      submit(name);
    });
    wrap.appendChild(input);

    // Clearing a saved name is one click, separate from naming an unnamed face.
    var clearBtn = null;
    if (opts.initialName) {
      clearBtn = document.createElement("button");
      clearBtn.type = "button";
      clearBtn.className = "uk-btn uk-btn-ghost uk-btn-xs kp-inline-name-clear";
      clearBtn.textContent = "×";
      clearBtn.title = "이름 지우기";
      clearBtn.setAttribute("aria-label", opts.initialName + " 이름 지우기");
      clearBtn.setAttribute("data-testid", "people-inline-name-clear");
      clearBtn.dataset.personId = opts.personId || "";
      clearBtn.addEventListener("click", function () { submit(""); });
      wrap.appendChild(clearBtn);
    }
    return wrap;
  }

  function createPeopleController(opts) {
    var api = window.VP_API;
    var ui = window.VP_UI;
    var toast = opts.toast || function () {};
    var onOpenMedia = opts.onOpenMedia || function () {};
    var onSearchFilterChange = opts.onSearchFilterChange || function () {};

    var rootEl = document.getElementById("peopleView");
    var listWrap = document.getElementById("peopleListWrap");
    var detailWrap = document.getElementById("personDetailWrap");
    var mergeBanner = document.getElementById("peopleMergeBanner");
    var namedGrid = document.getElementById("peopleNamedGrid");
    var unnamedSection = document.getElementById("peopleUnnamedSection");
    var unnamedGrid = document.getElementById("peopleUnnamedGrid");
    var emptyState = document.getElementById("peopleEmptyState");
    var hiddenToggleBtn = document.getElementById("peopleHiddenToggleBtn");
    var scanBtn = document.getElementById("peopleScanBtn");
    var resetBtn = document.getElementById("peopleResetBtn");

    var detailBackBtn = document.getElementById("personDetailBackBtn");
    var detailAvatar = document.getElementById("personDetailAvatar");
    var detailNameEl = document.getElementById("personDetailName");
    var detailMetaEl = document.getElementById("personDetailMeta");
    var detailActionsBtn = document.getElementById("personDetailActionsBtn");
    var detailGrid = document.getElementById("personDetailGrid");

    var searchInput = document.getElementById("searchInput");
    var searchPillsEl = document.getElementById("searchPersonPills");
    var searchPopEl = document.getElementById("searchPeoplePopover");

    var state = {
      includeHidden: false,
      named: [],
      unnamed: [],
      topPeople: [],
      mergeSuggestions: [],
      hiddenCount: 0,
      activePersonId: null,
      activePersonData: null,
      selectedSearchPeople: [], // [{id, name, thumbnail_url}]
      dismissedSuggestions: new Set(),
      compareOpen: false,
      searchPopOpen: false,
      actionPopEl: null,
      actionPopDetach: null,
    };

    function allPeople() {
      return state.named.concat(state.unnamed);
    }

    function createAvatarImg(url, altText, cls) {
      var img = document.createElement("img");
      img.className = cls || "kp-person-avatar-img";
      img.alt = altText || "";
      img.loading = "lazy";
      img.decoding = "async";
      img.width = 116;
      img.height = 116;
      img.src = url;
      return img;
    }

    function closeActionPopover() {
      if (state.actionPopDetach) {
        state.actionPopDetach();
        state.actionPopDetach = null;
      }
      if (state.actionPopEl && state.actionPopEl.parentNode) {
        state.actionPopEl.parentNode.removeChild(state.actionPopEl);
      }
      state.actionPopEl = null;
    }

    function suggestionKey(s) {
      return s.target_id + ":" + s.source_id;
    }

    function personLabel(name) {
      return name || "이름 없는 인물";
    }

    function mergeSuggestion(s, done) {
      var targetName = personLabel(s.target_name);
      var sourceName = personLabel(s.source_name);
      window.UIKit.confirmDialog({
        title: "인물 병합",
        message: "'" + sourceName + "' 인물을 '" + targetName + "' 인물로 합칠까요? 합친 뒤에는 되돌리기 어렵습니다.",
        confirmLabel: "병합",
        danger: true,
        onConfirm: function () {
          api.mergePeople(s.target_id, [s.source_id]).then(function () {
            toast("인물을 하나로 병합했습니다.", false);
            if (done) done(true);
            refresh();
          }).catch(function (err) {
            toast((err && err.message) || "병합 실패", true);
            if (done) done(false);
          });
        },
        onCancel: function () {
          if (done) done(false);
        },
      });
    }

    function dismissSuggestion(s) {
      state.dismissedSuggestions.add(suggestionKey(s));
      renderMergeBanner();
    }

    function makeFaceButton(personId, name, cls, onOpen) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "kp-merge-face-btn";
      btn.setAttribute("aria-label", personLabel(name) + " 크게 비교하기");
      btn.appendChild(createAvatarImg(window.VP_API.fallbackThumbUrl("people", personId), personLabel(name), cls));
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        onOpen();
      });
      return btn;
    }

    function renderMergeBanner() {
      if (!mergeBanner) return;
      mergeBanner.textContent = "";
      var visible = state.mergeSuggestions.filter(function (s) {
        return !state.dismissedSuggestions.has(suggestionKey(s));
      });
      if (!visible.length) {
        mergeBanner.hidden = true;
        return;
      }
      mergeBanner.hidden = false;
      var s = visible[0];
      var card = document.createElement("div");
      card.className = "kp-merge-banner-card";
      card.setAttribute("role", "button");
      card.setAttribute("tabindex", "0");
      card.setAttribute("aria-label", "같은 사람인가요? 나란히 크게 비교하기");
      card.addEventListener("click", function () { openCompareDialog(s); });
      card.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          openCompareDialog(s);
        }
      });

      var avatars = document.createElement("div");
      avatars.className = "kp-merge-avatars";
      avatars.appendChild(makeFaceButton(s.target_id, s.target_name, "kp-merge-avatar", function () { openCompareDialog(s); }));
      avatars.appendChild(makeFaceButton(s.source_id, s.source_name, "kp-merge-avatar", function () { openCompareDialog(s); }));
      card.appendChild(avatars);

      var textWrap = document.createElement("div");
      textWrap.className = "kp-merge-text";
      var title = document.createElement("strong");
      title.textContent = "같은 사람인가요?";
      var sub = document.createElement("span");
      sub.textContent = personLabel(s.target_name) + " (" + s.target_count + "장) · " + personLabel(s.source_name) + " (" + s.source_count + "장) — 유사도 " + Math.round((s.similarity || 0) * 100) + "%";
      var hint = document.createElement("span");
      hint.className = "kp-merge-hint";
      hint.textContent = "눌러서 사진·영상까지 나란히 비교";
      textWrap.appendChild(title);
      textWrap.appendChild(sub);
      textWrap.appendChild(hint);
      card.appendChild(textWrap);

      var actions = document.createElement("div");
      actions.className = "kp-merge-actions";
      var compareBtn = document.createElement("button");
      compareBtn.type = "button";
      compareBtn.className = "uk-btn uk-btn-secondary uk-btn-sm";
      compareBtn.textContent = "비교하기";
      compareBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        openCompareDialog(s);
      });
      var mergeBtn = document.createElement("button");
      mergeBtn.type = "button";
      mergeBtn.className = "uk-btn uk-btn-primary uk-btn-sm";
      mergeBtn.textContent = "병합";
      mergeBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        mergeBtn.disabled = true;
        mergeSuggestion(s, function (ok) { if (!ok) mergeBtn.disabled = false; });
      });
      var dismissBtn = document.createElement("button");
      dismissBtn.type = "button";
      dismissBtn.className = "uk-btn uk-btn-ghost uk-btn-sm";
      dismissBtn.textContent = "건너뛰기";
      dismissBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        dismissSuggestion(s);
      });
      actions.appendChild(compareBtn);
      actions.appendChild(mergeBtn);
      actions.appendChild(dismissBtn);
      card.appendChild(actions);
      mergeBanner.appendChild(card);
    }

    // ===== v1.5.0: side-by-side "같은 사람인가요?" comparison (Floating Glass dialog) =====
    // The observer watches #modalLayer[hidden] so outside-click / Esc closes clean up too.
    var compareObserver = null;
    var compareParts = [];
    var detailMedia = null;

    function destroyCompareParts() {
      compareParts.forEach(function (part) { part.destroy(); });
      compareParts = [];
    }

    function disconnectCompareObserver() {
      if (compareObserver) {
        compareObserver.disconnect();
        compareObserver = null;
      }
    }

    function closeCompareDialog() {
      // Disconnect first: the observer callback checks compareOpen, so clearing it first would skip cleanup.
      disconnectCompareObserver();
      if (!state.compareOpen) return;
      state.compareOpen = false;
      destroyCompareParts();
      var layer = document.getElementById("modalLayer");
      var cardEl = document.getElementById("modalCard");
      if (cardEl) {
        cardEl.classList.remove("kp-compare-dialog");
        cardEl.textContent = "";
      }
      if (layer) {
        layer.hidden = true;
        layer.classList.remove("anchored");
      }
    }

    function formatMediaDate(item) {
      var raw = item.taken_at || item.ingested_at;
      if (!raw) return "";
      var d = new Date(raw);
      if (isNaN(d.getTime())) return String(raw).slice(0, 10);
      return d.getFullYear() + "." + String(d.getMonth() + 1).padStart(2, "0") + "." + String(d.getDate()).padStart(2, "0");
    }

    function buildCompareSide(personId, fallbackName, fallbackCount) {
      var side = document.createElement("section");
      side.className = "kp-compare-side";

      var portrait = createAvatarImg(window.VP_API.fallbackThumbUrl("people", personId), personLabel(fallbackName), "kp-compare-portrait");
      side.appendChild(portrait);

      var nameEl = document.createElement("div");
      nameEl.className = "kp-compare-name";
      nameEl.textContent = personLabel(fallbackName);
      side.appendChild(nameEl);

      var countEl = document.createElement("div");
      countEl.className = "kp-compare-count";
      countEl.textContent = (fallbackCount || 0) + "장";
      side.appendChild(countEl);

      var media = window.UIKit.createMediaGrid(side, {
        loading: "사진·영상 불러오는 중…",
        className: "kp-compare-grid-host",
        gridClass: "kp-compare-media-grid",
        cardClass: "kp-compare-media",
        search: false,
        sizeSlider: false, // One shared slider in the dialog header controls both sides.
        pagination: "fixed",
        limit: 12,
        rowHeight: 164,
        scroll: true,
        metadata: function (item) {
          var bits = [];
          var date = formatMediaDate(item);
          if (date) bits.push(date);
          if (item.width && item.height) bits.push(item.width + "×" + item.height);
          return bits.join(" · ");
        },
        onOpen: function (item) {
          closeCompareDialog();
          onOpenMedia(item);
        }
      });
      compareParts.push(media);

      api.getPersonDetail(personId).then(function (data) {
        if (!state.compareOpen || !side.isConnected) return;
        var p = (data && data.person) || {};
        if (p.name) nameEl.textContent = p.name;
        var items = (data && data.items) || [];
        var total = (data && data.total) || items.length;
        var photos = 0;
        var videos = 0;
        items.forEach(function (it) {
          if (String(it.mime_type || "").indexOf("video/") === 0) videos += 1;
          else photos += 1;
        });
        countEl.textContent = "사진·영상 " + total + "개" + (items.length ? " (사진 " + photos + " · 영상 " + videos + (total > items.length ? ", 최근 " + items.length + "개 표시" : "") + ")" : "");
        media.setItems(items);
      }).catch(function () {
        if (!state.compareOpen || !side.isConnected) return;
        media.setMessage("사진·영상을 불러오지 못했습니다.");
      });
      return side;
    }

    function openCompareDialog(s) {
      var layer = document.getElementById("modalLayer");
      var cardEl = document.getElementById("modalCard");
      if (!layer || !cardEl) return;
      closeActionPopover();
      destroyCompareParts();
      layer.classList.remove("anchored");
      cardEl.textContent = "";
      cardEl.classList.add("kp-compare-dialog");
      state.compareOpen = true;

      var head = document.createElement("div");
      head.className = "kp-compare-head";
      var h = document.createElement("h2");
      h.className = "uk-popover-title modal-title";
      h.textContent = "같은 사람인가요?";
      var sim = document.createElement("span");
      sim.className = "kp-compare-sim";
      sim.textContent = "유사도 " + Math.round((s.similarity || 0) * 100) + "%";
      head.appendChild(h);
      var headTools = document.createElement("div");
      headTools.className = "kp-compare-head-tools";
      var sizeSlider = window.UIKit.createMediaGridSizeSlider("people-compare-size");
      headTools.appendChild(sizeSlider);
      headTools.appendChild(sim);
      head.appendChild(headTools);
      compareParts.push(sizeSlider);
      cardEl.appendChild(head);

      var cols = document.createElement("div");
      cols.className = "kp-compare-cols";
      cols.appendChild(buildCompareSide(s.target_id, s.target_name, s.target_count));
      var vs = document.createElement("div");
      vs.className = "kp-compare-vs";
      vs.textContent = "vs";
      cols.appendChild(vs);
      cols.appendChild(buildCompareSide(s.source_id, s.source_name, s.source_count));
      cardEl.appendChild(cols);

      var actions = document.createElement("div");
      actions.className = "uk-popover-actions modal-actions kp-compare-actions";
      var diffBtn = document.createElement("button");
      diffBtn.type = "button";
      diffBtn.className = "uk-btn uk-btn-ghost";
      diffBtn.textContent = "다른 사람";
      diffBtn.addEventListener("click", function () {
        closeCompareDialog();
        dismissSuggestion(s);
      });
      var sameBtn = document.createElement("button");
      sameBtn.type = "button";
      sameBtn.className = "uk-btn uk-btn-primary";
      sameBtn.textContent = "같은 사람 (병합)";
      sameBtn.addEventListener("click", function () {
        sameBtn.disabled = true;
        diffBtn.disabled = true;
        mergeSuggestion(s, function (ok) {
          if (ok) closeCompareDialog();
          else {
            sameBtn.disabled = false;
            diffBtn.disabled = false;
          }
        });
      });
      actions.appendChild(diffBtn);
      actions.appendChild(sameBtn);
      cardEl.appendChild(actions);

      layer.hidden = false;
      // Outside click / Esc are handled by the shared modal layer; drop our class afterwards.
      disconnectCompareObserver();
      compareObserver = new MutationObserver(function () {
        if (layer.hidden && state.compareOpen) {
          state.compareOpen = false;
          cardEl.classList.remove("kp-compare-dialog");
          destroyCompareParts();
          disconnectCompareObserver();
        }
      });
      compareObserver.observe(layer, { attributes: true, attributeFilter: ["hidden"] });
      sameBtn.focus();
    }

    function buildPersonCard(p) {
      var card = document.createElement("button");
      card.type = "button";
      card.className = "kp-person-card" + (p.is_hidden ? " is-hidden" : "");
      card.setAttribute("data-person-id", p.id);

      var ring = document.createElement("div");
      ring.className = "kp-person-avatar-ring";
      ring.appendChild(createAvatarImg(p.thumbnail_url, p.name || "이름 없는 인물", "kp-person-avatar-img"));
      card.appendChild(ring);

      var nameEl = document.createElement("div");
      nameEl.className = "kp-person-name";
      nameEl.textContent = p.name ? p.name : "이름 추가";
      if (!p.name) nameEl.classList.add("is-unnamed");
      card.appendChild(nameEl);

      var metaEl = document.createElement("div");
      metaEl.className = "kp-person-count";
      metaEl.textContent = (p.media_count || 0) + "개" + (p.is_hidden ? " · 숨김" : "");
      card.appendChild(metaEl);

      card.addEventListener("click", function () {
        openPerson(p.id);
      });
      // v1.6.4: edit the name directly under the face, for both unnamed and named people.
      card.addEventListener("contextmenu", function (ev) {
        // F108: right-click opens the same person management menu.
        if (!p.name) return;
        ev.preventDefault();
        openPersonActionsPopover(card, { person: p });  // F108: menu reads personData.person
      });
      var cell = document.createElement("div");
      cell.className = "kp-person-cell";
      card.setAttribute("aria-label", p.name ? p.name + " 사진 보기" : "이름 없는 인물 사진 보기");
      nameEl.hidden = true;
      cell.appendChild(card);
      cell.appendChild(buildInlineNameField({
        testId: p.name ? "people-inline-rename" : "people-inline-name",
        initialName: p.name || "",
        personId: p.id,
        onSubmit: function (nm) {
          var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
          return api.patchPerson(p.id, { name: nm }).then(function (res) {
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
            if (!nm) {
              var previousName = p.name;
              if (previousName && window.UIKit && typeof window.UIKit.showUndoToast === "function") {
                window.UIKit.showUndoToast({
                  message: "이름을 지웠어요.",
                  undoLabel: "실행 취소",
                  durationMs: 5000,
                  onUndo: function () {
                    if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
                    api.patchPerson(p.id, { name: previousName }).then(function () {
                      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
                      refreshTopPeople();
                      return refresh();
                    }).catch(function (err) {
                      toast((err && err.message) || "이름을 복원하지 못했어요.", true);
                    });
                  }
                });
              } else {
                toast("이름을 지웠어요.", false);
              }
            } else {
              toast("'" + nm + "'(으)로 이름을 저장했어요.", false);
            }
            if (res && res.same_name_match) {
              toast("같은 이름(" + res.same_name_match.name + ") 인물이 있습니다. 병합 메뉴에서 합칠 수 있습니다.", false);
            }
            refreshTopPeople();
            return refresh();
          }).catch(function (err) {
            if (!window.VP_API.getSessionGen || window.VP_API.getSessionGen() === gen) {
              toast((err && err.message) || "이름 저장 실패", true);
            }
            throw err;
          });
        },
      }));
      return cell;
    }

    // F110: person detail follows the shared sort control.
    function sortPersonItems(items) {
      var sel = document.getElementById("sortSelect");
      var sort = sel ? sel.value : "newest";
      var arr = items.slice();
      function ts(m) { return String(m.taken_at || m.ingested_at || m.created_at || ""); }
      if (sort === "oldest") arr.sort(function (a, b) { return ts(a).localeCompare(ts(b)); });
      else if (sort === "title") arr.sort(function (a, b) { return String(a.title || "").localeCompare(String(b.title || "")); });
      else if (sort === "duration") arr.sort(function (a, b) { return (Number(b.duration_sec) || 0) - (Number(a.duration_sec) || 0); });
      else if (sort === "duration_asc") arr.sort(function (a, b) { return (Number(a.duration_sec) || 0) - (Number(b.duration_sec) || 0); });
      else if (sort === "size") arr.sort(function (a, b) { return (Number(b.plain_size) || 0) - (Number(a.plain_size) || 0); });
      else if (sort === "size_asc") arr.sort(function (a, b) { return (Number(a.plain_size) || 0) - (Number(b.plain_size) || 0); });
      else arr.sort(function (a, b) { return ts(b).localeCompare(ts(a)); });
      return arr;
    }


    // v1.7.2: render only the people near the viewport. Spacers above and below
    // keep the scroll height and card positions the same as rendering everyone.
    var PEOPLE_OVERSCAN_ROWS = 3;
    var PEOPLE_MIN_CARDS = 60;
    var peopleWindows = new Map(); // grid -> { list, start, end, cols, rowH, raf }

    function gridColumns(grid) {
      var tpl = window.getComputedStyle(grid).gridTemplateColumns || "";
      var n = tpl.split(" ").filter(function (x) { return x && x !== "none"; }).length;
      return Math.max(1, n);
    }

    function makeSpacer(grid, height) {
      var sp = document.createElement("div");
      sp.className = "kp-people-spacer";
      sp.setAttribute("aria-hidden", "true");
      var cols = gridColumns(grid);
      sp.style.cssText = "grid-column: 1 / -1; height: " + Math.max(0, height) + "px; pointer-events: none;";
      void cols;
      return sp;
    }

    function renderWindow(grid, force) {
      var w = peopleWindows.get(grid);
      if (!w) return;
      var list = w.list;
      var cols = gridColumns(grid);
      var gap = parseFloat(window.getComputedStyle(grid).rowGap) || 0;
      var rect = grid.getBoundingClientRect();
      var vh = window.innerHeight || 800;
      var rowH = w.rowH || 0;
      var rows = Math.ceil(list.length / cols);
      var start = 0;
      var end = list.length;
      if (rowH > 0) {
        var firstRow = Math.floor((-rect.top) / (rowH + gap)) - PEOPLE_OVERSCAN_ROWS;
        var lastRow = Math.ceil((vh - rect.top) / (rowH + gap)) + PEOPLE_OVERSCAN_ROWS;
        start = Math.max(0, Math.min(rows, firstRow)) * cols;
        end = Math.min(list.length, Math.max(0, lastRow) * cols);
        if (end <= start) end = Math.min(list.length, start + cols);
      } else {
        end = Math.min(list.length, cols * 8);
      }
      // Keep at least PEOPLE_MIN_CARDS in the DOM so the window never looks sparse.
      if (end - start < PEOPLE_MIN_CARDS) {
        end = Math.min(list.length, start + PEOPLE_MIN_CARDS);
        if (end - start < PEOPLE_MIN_CARDS) start = Math.max(0, end - PEOPLE_MIN_CARDS);
      }
      if (!force && w.start === start && w.end === end && w.cols === cols && grid.childNodes.length) return;
      var frag = document.createDocumentFragment();
      if (start > 0 && rowH > 0) {
        var aboveRows = start / cols;
        frag.appendChild(makeSpacer(grid, aboveRows * rowH + (aboveRows - 1) * gap));
      }
      for (var i = start; i < end; i++) frag.appendChild(buildPersonCard(list[i]));
      if (end < list.length && rowH > 0) {
        var belowRows = Math.ceil((list.length - end) / cols);
        frag.appendChild(makeSpacer(grid, belowRows * rowH + (belowRows - 1) * gap));
      }
      grid.textContent = "";
      grid.appendChild(frag);
      if (!w.rowH) {
        var card = grid.querySelector(".kp-person-card");
        if (card) {
          w.rowH = card.getBoundingClientRect().height;
          w.start = -1;
          renderWindow(grid, true);
          return;
        }
      }
      w.start = start;
      w.end = end;
      w.cols = cols;
    }

    function scheduleWindow(grid) {
      var w = peopleWindows.get(grid);
      if (!w || w.raf) return;
      w.raf = window.requestAnimationFrame(function () {
        w.raf = 0;
        renderWindow(grid, false);
      });
    }

    function windowedGrid(grid, list) {
      var prev = peopleWindows.get(grid);
      peopleWindows.set(grid, { list: list, start: -1, end: -1, cols: 0, rowH: prev ? prev.rowH : 0, raf: 0 });
      grid.textContent = "";
      renderWindow(grid, true);
    }

    window.addEventListener("scroll", function () {
      peopleWindows.forEach(function (_w, grid) { if (grid.isConnected && grid.offsetParent !== null) scheduleWindow(grid); });
    }, { passive: true });
    window.addEventListener("resize", function () {
      peopleWindows.forEach(function (w, grid) { w.rowH = 0; if (grid.isConnected) renderWindow(grid, true); });
    });

    function renderPeopleList() {
      if (listWrap) listWrap.hidden = Boolean(state.activePersonId);
      if (detailWrap) detailWrap.hidden = !state.activePersonId;
      if (state.activePersonId) return;

      renderMergeBanner();

      if (hiddenToggleBtn) {
        hiddenToggleBtn.textContent = state.includeHidden
          ? "숨긴 인물 감추기"
          : ("숨긴 인물 보기" + (state.hiddenCount ? " (" + state.hiddenCount + ")" : ""));
        hiddenToggleBtn.classList.toggle("active", state.includeHidden);
      }

      if (namedGrid) {
        namedGrid.textContent = "";
        // F092: on the People view the search box filters the people list by name.
        var peopleQuery = "";
        var peopleViewEl = document.getElementById("peopleView");
        if (searchInput && peopleViewEl && !peopleViewEl.hidden) {
          peopleQuery = String(searchInput.value || "").trim().toLowerCase();
        }
        var namedShown = state.named.filter(function (p) {
          return !(peopleQuery && String(p.name || "").toLowerCase().indexOf(peopleQuery) < 0);
        });
        windowedGrid(namedGrid, namedShown);
      }

      if (unnamedSection && unnamedGrid) {
        unnamedGrid.textContent = "";
        if (state.unnamed.length) {
          unnamedSection.hidden = false;
          var sum = unnamedSection.querySelector("summary");
          if (sum) sum.textContent = "이름 미지정 인물 (" + state.unnamed.length + ")";
          windowedGrid(unnamedGrid, state.unnamed);
        } else {
          unnamedSection.hidden = true;
        }
      }

      if (emptyState) {
        emptyState.hidden = (state.named.length + state.unnamed.length) > 0;
        // F112: when every person is hidden, say so instead of "no people yet".
        var emptyTitle = emptyState.querySelector(".empty-title");
        if (emptyTitle) {
          emptyTitle.textContent = (!state.includeHidden && state.hiddenCount > 0)
            ? "모든 인물이 숨겨져 있습니다 · '숨긴 인물 보기'를 눌러 확인하세요"
            : "아직 인식된 인물이 없습니다";
        }
      }
    }

    function openPersonActionsPopover(anchorEl, personData) {
      closeActionPopover();
      var p = personData.person;
      var pop = document.createElement("div");
      pop.className = "kp-popover kp-person-actions-popover";
      pop.setAttribute("role", "dialog");
      pop.setAttribute("aria-label", "인물 관리");

      // 1. Rename row
      var renameLbl = document.createElement("div");
      renameLbl.className = "kp-pop-section-label";
      renameLbl.textContent = "이름 지정";
      pop.appendChild(renameLbl);

      var renameRow = document.createElement("div");
      renameRow.className = "kp-pop-input-row";
      var nameInp = document.createElement("input");
      nameInp.type = "text";
      nameInp.className = "kp-input kp-input-sm";
      nameInp.placeholder = "이름 입력...";
      nameInp.value = p.name || "";
      nameInp.maxLength = 120;
      var saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "uk-btn uk-btn-primary uk-btn-sm";
      saveBtn.textContent = "저장";
      function doSaveName() {
        saveBtn.disabled = true;
        api.patchPerson(p.id, { name: nameInp.value.trim() }).then(function (res) {
          toast("이름을 저장했습니다.", false);
          closeActionPopover();
          refreshTopPeople(); // F093: quick person filter shows the new name
          renderPeopleList();
          if (res && res.same_name_match) {
            toast("같은 이름(" + res.same_name_match.name + ") 인물이 있습니다. 병합 메뉴에서 합칠 수 있습니다.", false);
          }
          openPerson(p.id);
        }).catch(function (err) {
          toast((err && err.message) || "이름 저장 실패", true);
          saveBtn.disabled = false;
        });
      }
      saveBtn.addEventListener("click", doSaveName);
      nameInp.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter") { ev.preventDefault(); doSaveName(); }
      });
      renameRow.appendChild(nameInp);
      renameRow.appendChild(saveBtn);
      pop.appendChild(renameRow);

      // 2. Cover face picker (compact strip)
      if (personData.faces && personData.faces.length > 1) {
        var coverLbl = document.createElement("div");
        coverLbl.className = "kp-pop-section-label";
        coverLbl.textContent = "대표 얼굴 지정";
        pop.appendChild(coverLbl);
        var strip = document.createElement("div");
        strip.className = "kp-pop-face-strip";
        personData.faces.slice(0, 8).forEach(function (f) {
          var fb = document.createElement("button");
          fb.type = "button";
          fb.className = "kp-pop-face-btn" + (p.cover_face_id === f.id ? " active" : "");
          fb.appendChild(createAvatarImg(f.thumbnail_url, "대표 얼굴", "kp-pop-face-img"));
          fb.addEventListener("click", function () {
            api.patchPerson(p.id, { cover_face_id: f.id }).then(function () {
              toast("대표 얼굴을 변경했습니다.", false);
              closeActionPopover();
              openPerson(p.id);
            }).catch(function (err) { toast((err && err.message) || "변경 실패", true); });
          });
          strip.appendChild(fb);
        });
        pop.appendChild(strip);
      }

      // 3. Merge with another person
      var others = allPeople().filter(function (o) { return o.id !== p.id; });
      if (others.length) {
        var mergeLbl = document.createElement("div");
        mergeLbl.className = "kp-pop-section-label";
        mergeLbl.textContent = "다른 인물과 병합";
        pop.appendChild(mergeLbl);
        var mList = document.createElement("div");
        mList.className = "kp-pop-merge-list";
        others.slice(0, 6).forEach(function (o) {
          var ob = document.createElement("button");
          ob.type = "button";
          ob.className = "kp-pop-list-item";
          ob.appendChild(createAvatarImg(o.thumbnail_url, o.name || "인물", "kp-pop-mini-avatar"));
          var lbl = document.createElement("span");
          lbl.textContent = (o.name || "이름 없음") + " (" + (o.media_count || 0) + "개)";
          ob.appendChild(lbl);
          ob.addEventListener("click", function () {
            closeActionPopover();
            window.UIKit.confirmDialog({
              title: "인물 병합",
              message: "'" + (o.name || "이름 없음") + "' 인물을 '" + (p.name || "이름 없음") + "' 인물로 합칠까요?",
              confirmLabel: "병합",
              danger: true,
              onConfirm: function () {
                api.mergePeople(p.id, [o.id]).then(function () {
                  toast("인물을 병합했습니다.", false);
                  openPerson(p.id);
                  refreshTopPeople();
                }).catch(function (err) { toast((err && err.message) || "병합 실패", true); });
              },
            });
          });
          mList.appendChild(ob);
        });
        pop.appendChild(mList);
      }

      // 4. Hide / Unhide toggle
      var sep = document.createElement("div");
      sep.className = "kp-pop-sep";
      pop.appendChild(sep);

      var hideBtn = document.createElement("button");
      hideBtn.type = "button";
      hideBtn.className = "kp-pop-list-item";
      hideBtn.textContent = p.is_hidden ? "인물 숨김 해제" : "이 인물 숨기기";
      hideBtn.addEventListener("click", function () {
        api.patchPerson(p.id, { is_hidden: !p.is_hidden }).then(function () {
          toast(p.is_hidden ? "인물 숨김을 해제했습니다." : "인물을 숨겼습니다.", false);
          closeActionPopover();
          state.activePersonId = null;
          refresh();
        }).catch(function (err) { toast((err && err.message) || "변경 실패", true); });
      });
      pop.appendChild(hideBtn);

      document.body.appendChild(pop);
      state.actionPopEl = pop;
      if (ui && ui.anchorFloating) {
        ui.anchorFloating(pop, anchorEl, { placement: "bottom", align: "end", gap: 8 });
      }
      if (ui && ui.bindDismissable) {
        state.actionPopDetach = ui.bindDismissable(pop, function () { return anchorEl; }, function () { return Boolean(state.actionPopEl); }, closeActionPopover);
      }
      setTimeout(function () { nameInp.focus(); }, 20);
    }

    function renderPersonDetail(data) {
      state.activePersonData = data;
      if (listWrap) listWrap.hidden = true;
      if (detailWrap) detailWrap.hidden = false;
      var p = data.person;
      if (detailAvatar) {
        detailAvatar.src = p.thumbnail_url + (p.thumbnail_url.indexOf("?") === -1 ? "?" : "&") + "t=" + Date.now();
        detailAvatar.alt = p.name || "인물";
      }
      if (detailNameEl) detailNameEl.textContent = p.name || "이름 없는 인물";
      if (detailMetaEl) detailMetaEl.textContent = (data.total || 0) + "개 미디어";

      if (detailGrid) {
        if (detailMedia) detailMedia.destroy();
        detailGrid.textContent = "";
        detailMedia = window.UIKit.createMediaGrid(detailGrid, {
          items: sortPersonItems(data.items || []),
          sizeSlider: true,
          title: "overlay",
          rowHeight: 190,
          cardTestId: "person-media-card",
          onOpen: function (item) {
            onOpenMedia(item, data.items || []);
          }
        });
      }
    }

    function openPerson(personId, opts) {
      if (!(opts && opts.fromPop) && window.UIKit && window.UIKit.nav) {
        window.UIKit.nav.pushState("person:" + personId);
      }
      state.activePersonId = personId;
      closeActionPopover();
      return api.getPersonDetail(personId).then(function (data) {
        renderPersonDetail(data);
      }).catch(function (err) {
        toast((err && err.message) || "인물 정보를 불러오지 못했습니다.", true);
        state.activePersonId = null;
        renderPeopleList();
      });
    }

    function refresh() {
      return api.listPeople({ include_hidden: state.includeHidden }).then(function (data) {
        state.named = (data && data.named) || [];
        state.unnamed = (data && data.unnamed) || [];
        state.topPeople = (data && data.top_people) || [];
        state.hiddenCount = (data && data.hidden_count) || 0;
        state.mergeSuggestions = (data && data.merge_suggestions) || [];
        if (!state.activePersonId) renderPeopleList();
        renderSearchPopover();
      }).catch(function (err) {
        toast((err && err.message) || "인물 목록을 불러오지 못했습니다.", true);
      });
    }

    if (window.VP_EVENTS) {
      window.VP_EVENTS.subscribe(function (ev) {
        if (ev.type !== "people_changed") return;
        var id = String(ev.entity_id);
        var previous = (state.named || []).concat(state.unnamed || []).find(function (p) {
          return String(p.id) === id;
        });
        state.named = (state.named || []).filter(function (p) { return String(p.id) !== id; });
        state.unnamed = (state.unnamed || []).filter(function (p) { return String(p.id) !== id; });
        state.topPeople = (state.topPeople || []).filter(function (p) { return String(p.id) !== id; });
        var p = ev.person;
        if (previous && previous.is_hidden && !state.includeHidden) {
          state.hiddenCount = Math.max(0, (state.hiddenCount || 0) - 1);
        }
        if (p && p.media_count > 0) {
          if (p.is_hidden && !state.includeHidden) {
            state.hiddenCount = (state.hiddenCount || 0) + 1;
          } else {
            (p.name ? state.named : state.unnamed).unshift(p);
          }
          if (!p.is_hidden) state.topPeople.unshift(p);
        }
        document.querySelectorAll("#peopleNamedGrid .kp-person-cell, #peopleUnnamedGrid .kp-person-cell").forEach(function (cell) {
          var card = cell.querySelector("[data-person-id]");
          if (!card || card.getAttribute("data-person-id") !== id) return;
          var visible = p && p.media_count > 0 && (!p.is_hidden || state.includeHidden);
          var target = p && p.name ? namedGrid : unnamedGrid;
          if (!visible || cell.parentNode !== target) {
            cell.remove();
          } else if (cell.contains(document.activeElement)) {
            // Preserve an inline edit that the user is typing.
            var count = cell.querySelector(".kp-person-count");
            if (count) count.textContent = (p.media_count || 0) + "개" + (p.is_hidden ? " · 숨김" : "");
          } else {
            cell.parentNode.replaceChild(buildPersonCard(p), cell);
          }
        });
        if (!state.activePersonId && p && p.media_count > 0 && (!p.is_hidden || state.includeHidden)) {
          var grid = p.name ? namedGrid : unnamedGrid;
          var exists = grid && Array.prototype.some.call(grid.querySelectorAll("[data-person-id]"), function (card) {
            return card.getAttribute("data-person-id") === id;
          });
          if (grid && !exists) grid.insertBefore(buildPersonCard(p), grid.firstChild);
          if (!p.name && unnamedSection) unnamedSection.hidden = false;
        }
        if (emptyState && !state.activePersonId) {
          emptyState.hidden = (state.named.length + state.unnamed.length) > 0;
        }
      });
      window.VP_EVENTS.onConnection(function (connected, reset) {
        var view = document.getElementById("peopleView");
        if (reset && view && !view.hidden) refresh();
      });
    }

    function refreshTopPeople() {
      return api.listPeople({ include_hidden: false }).then(function (data) {
        state.topPeople = (data && data.top_people) || [];
        state.named = (data && data.named) || [];
        state.unnamed = (data && data.unnamed) || [];
        renderSearchPopover();
      }).catch(function () {});
    }

    // --- Search Bar 1-Click People Chips Popover ---
    function isSelectedInSearch(personId) {
      return state.selectedSearchPeople.some(function (p) { return p.id === personId; });
    }

    function toggleSearchPerson(p) {
      var idx = state.selectedSearchPeople.findIndex(function (x) { return x.id === p.id; });
      if (idx >= 0) {
        state.selectedSearchPeople.splice(idx, 1);
      } else {
        state.selectedSearchPeople.push({ id: p.id, name: p.name || "이름 없음", thumbnail_url: p.thumbnail_url });
      }
      renderSearchPills();
      renderSearchPopover();
      onSearchFilterChange(getSelectedPersonIds());
    }

    function getSelectedPersonIds() {
      return state.selectedSearchPeople.map(function (p) { return p.id; });
    }

    function clearSelectedSearchPeople() {
      if (!state.selectedSearchPeople.length) return;
      state.selectedSearchPeople = [];
      renderSearchPills();
      renderSearchPopover();
    }

    function renderSearchPills() {
      if (!searchPillsEl) return;
      searchPillsEl.textContent = "";
      if (!state.selectedSearchPeople.length) {
        searchPillsEl.hidden = true;
        return;
      }
      searchPillsEl.hidden = false;
      state.selectedSearchPeople.forEach(function (p) {
        var pill = document.createElement("span");
        pill.className = "kp-search-person-pill";
        pill.appendChild(createAvatarImg(p.thumbnail_url, p.name, "kp-search-pill-avatar"));
        var nm = document.createElement("span");
        nm.textContent = p.name;
        pill.appendChild(nm);
        var xBtn = document.createElement("button");
        xBtn.type = "button";
        xBtn.className = "kp-search-pill-x";
        xBtn.setAttribute("aria-label", "인물 필터 해제");
        xBtn.textContent = "×";
        xBtn.addEventListener("click", function () {
          toggleSearchPerson(p);
        });
        pill.appendChild(xBtn);
        searchPillsEl.appendChild(pill);
      });
    }

    function renderSearchPopover() {
      if (!searchPopEl) return;
      searchPopEl.textContent = "";
      if (!state.topPeople.length) {
        var empty = document.createElement("div");
        empty.className = "kp-search-pop-empty";
        empty.textContent = "인식된 인물이 없습니다 · 제목·글자(OCR)로 검색할 수 있습니다.";
        searchPopEl.appendChild(empty);
        return;
      }
      var head = document.createElement("div");
      head.className = "kp-search-pop-head";
      head.textContent = "인물로 바로 필터 (복수 선택 가능)";
      searchPopEl.appendChild(head);

      var strip = document.createElement("div");
      strip.className = "kp-search-people-chips";
      state.topPeople.forEach(function (p) {
        var chip = document.createElement("button");
        chip.type = "button";
        chip.className = "kp-search-person-chip" + (isSelectedInSearch(p.id) ? " active" : "");
        chip.setAttribute("data-person-id", p.id);
        chip.appendChild(createAvatarImg(p.thumbnail_url, p.name || "인물", "kp-search-chip-avatar"));
        var lbl = document.createElement("span");
        lbl.className = "kp-search-chip-name";
        lbl.textContent = p.name || "이름 없음";
        chip.appendChild(lbl);
        chip.addEventListener("mousedown", function (ev) { ev.preventDefault(); });
        chip.addEventListener("click", function () {
          toggleSearchPerson(p);
        });
        strip.appendChild(chip);
      });
      searchPopEl.appendChild(strip);
    }

    function openSearchPopover() {
      if (!searchPopEl || !searchInput) return;
      state.searchPopOpen = true;
      searchPopEl.hidden = false;
      if (!state.topPeople.length) {
        refreshTopPeople();
      } else {
        renderSearchPopover();
      }
      if (ui && ui.anchorFloating) {
        ui.anchorFloating(searchPopEl, searchInput.parentElement || searchInput, { placement: "bottom", align: "start", gap: 6 });
      }
    }

    // F091: ArrowUp/ArrowDown move through the person suggestions; Enter picks one.
    var suggestIndex = -1;
    function suggestionChips() {
      if (!searchPopEl || searchPopEl.hidden) return [];
      return Array.prototype.slice.call(searchPopEl.querySelectorAll(".kp-search-person-chip"));
    }
    function moveSuggestion(delta) {
      var chips = suggestionChips();
      if (!chips.length) return false;
      suggestIndex = (suggestIndex + delta + chips.length) % chips.length;
      chips.forEach(function (c, i) {
        c.classList.toggle("kb-active", i === suggestIndex);
        c.setAttribute("aria-selected", i === suggestIndex ? "true" : "false");
      });
      chips[suggestIndex].scrollIntoView({ block: "nearest" });
      return true;
    }
    function chooseSuggestion() {
      var chips = suggestionChips();
      if (suggestIndex < 0 || suggestIndex >= chips.length) return false;
      chips[suggestIndex].click();
      suggestIndex = -1;
      return true;
    }
    if (searchInput) {
      searchInput.addEventListener("keydown", function (ev) {
        if (ev.key === "ArrowDown" && moveSuggestion(1)) ev.preventDefault();
        else if (ev.key === "ArrowUp" && moveSuggestion(-1)) ev.preventDefault();
        else if (ev.key === "Enter" && chooseSuggestion()) ev.preventDefault();
      });
    }

    function closeSearchPopover() {
      if (!searchPopEl) return;
      state.searchPopOpen = false;
      searchPopEl.hidden = true;
    }

    // Bind DOM events
    if (hiddenToggleBtn) {
      hiddenToggleBtn.addEventListener("click", function () {
        state.includeHidden = !state.includeHidden;
        refresh();
      });
    }
    if (scanBtn) {
      scanBtn.addEventListener("click", function () {
        scanBtn.disabled = true;
        api.scanMissingAi().then(function (res) {
          var engineMsgs = (res && res.engine_messages) || [];
          if (engineMsgs.length) toast(engineMsgs.join(" · "), true);
          else toast("스캔 완료 (얼굴 " + (res.faces_detected || 0) + "개 · OCR " + (res.ocr_processed || 0) + "건)", false);
          refresh();
        }).catch(function (err) {
          toast((err && err.message) || "스캔 실패", true);
        }).finally(function () {
          scanBtn.disabled = false;
        });
      });
    }
    if (resetBtn) {
      resetBtn.addEventListener("click", function () {
        var doReset = function () {
          resetBtn.disabled = true;
          api.resetAiFaces().then(function (res) {
            toast("내 계정의 인물 데이터를 초기화하고 재스캔을 시작했습니다 (" + (res.reset_media || 0) + "개 항목)", false);
            state.activePersonId = null;
            refresh();
          }).catch(function (err) {
            toast((err && err.message) || "인물 초기화 실패", true);
          }).finally(function () {
            resetBtn.disabled = false;
          });
        };
        window.UIKit.confirmDialog({
          title: "인물 데이터 초기화 후 재스캔",
          message: "현재 로그인한 내 계정의 기존 인물 라벨·얼굴 그룹·얼굴 크롭만 모두 삭제하고, 새 기준으로 처음부터 자동 재스캔합니다. 다른 계정의 인물 데이터는 건드리지 않습니다.",
          confirmLabel: "초기화 후 재스캔",
          danger: true,
          onConfirm: doReset,
        });
      });
    }
    if (detailBackBtn) {
      detailBackBtn.addEventListener("click", function () {
        closeActionPopover();
        state.activePersonId = null;
        refresh();
      });
    }
    if (detailActionsBtn) {
      detailActionsBtn.addEventListener("click", function () {
        if (!state.activePersonData) return;
        if (state.actionPopEl) {
          closeActionPopover();
        } else {
          openPersonActionsPopover(detailActionsBtn, state.activePersonData);
        }
      });
    }
    if (searchInput && searchPopEl) {
      searchInput.addEventListener("focus", function () {
        openSearchPopover();
      });
      if (ui && ui.bindDismissable) {
        ui.bindDismissable(
          searchPopEl,
          function () { return searchInput.parentElement || searchInput; },
          function () { return state.searchPopOpen; },
          closeSearchPopover
        );
      }
    }

    function isDetailOpen() {
      return Boolean(state.activePersonId && detailWrap && !detailWrap.hidden);
    }

    function closeDetail() {
      if (detailMedia) { detailMedia.destroy(); detailMedia = null; }
      state.activePersonId = null;
      state.activePersonData = null;
      if (detailWrap) detailWrap.hidden = true;
      if (listWrap) listWrap.hidden = false;
      renderPeopleList();
    }

    return {
      refresh: refresh,
      refreshTopPeople: refreshTopPeople,
      openPerson: openPerson,
      isDetailOpen: isDetailOpen,
      closeDetail: closeDetail,
      getSelectedPersonIds: getSelectedPersonIds,
      refreshList: renderPeopleList,
      rerenderDetail: function () {
        if (state.activePersonData) renderPersonDetail(state.activePersonData);
      },
      clearSelectedSearchPeople: clearSelectedSearchPeople,
      closePopovers: function () {
        closeActionPopover();
        closeSearchPopover();
        closeCompareDialog();
      },
      clearSession: function () {
        closeActionPopover();
        closeSearchPopover();
        closeCompareDialog();
        if (detailMedia) { detailMedia.destroy(); detailMedia = null; }
        state.named = [];
        state.unnamed = [];
        state.topPeople = [];
        state.activePersonId = null;
        state.selectedSearchPeople = [];
        renderSearchPills();
      },
    };
  }

  window.VP_PEOPLE = { createPeopleController: createPeopleController };
})();
