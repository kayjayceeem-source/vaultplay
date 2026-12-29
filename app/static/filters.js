/* VaultPlay v0.2.4 Scrollable Multi-Toggle Filter Dropdown (OR within group, AND across groups). */
(function () {
  "use strict";

  var GROUPS = [
    {
      key: "kinds",
      label: "종류",
      multi: true,
      options: [
        { id: "video", label: "영상" },
        { id: "photo", label: "사진" },
        { id: "audio", label: "음악" },
      ],
    },
    {
      key: "orientations",
      label: "방향",
      multi: true,
      options: [
        { id: "vertical", label: "세로" },
        { id: "horizontal", label: "가로" },
        { id: "square", label: "정사각" },
      ],
    },
    {
      key: "qualities",
      label: "화질 · 길이",
      multi: true,
      options: [
        { id: "4k", label: "4K" },
        { id: "1080p", label: "1080p+" },
        { id: "short", label: "짧은 영상 (≤ 1분)" },
        { id: "long", label: "긴 영상 (≥ 3분)" },
      ],
    },
    {
      key: "states",
      label: "상태",
      multi: true,
      options: [
        { id: "favorite", label: "즐겨찾기" },
        { id: "edited", label: "편집본" },
        { id: "uncollected", label: "컬렉션 미분류" },
      ],
    },
    {
      key: "sort",
      label: "정렬",
      multi: false,
      options: [
        { id: "newest", label: "최신순" },
        { id: "oldest", label: "오래된순" },
        { id: "size", label: "큰 파일순" },
        { id: "size_asc", label: "작은 파일순" },
        { id: "duration", label: "긴 영상순" },
        { id: "duration_asc", label: "짧은 영상순" },
        { id: "title", label: "제목순" },
      ],
    },
  ];

  function emptyState() {
    return {
      kinds: [],
      orientations: [],
      qualities: [],
      states: [],
      sort: "newest",
      date_from: "",
      date_to: "",
      min_duration: "",
      max_duration: "",
      min_size_mb: "",
      max_size_mb: "",
      camera: "",
      collection_id: "",
      tag: "",
    };
  }

  function cloneState(s) {
    s = s || {};
    return {
      kinds: (s.kinds || []).slice(),
      orientations: (s.orientations || []).slice(),
      qualities: (s.qualities || []).slice(),
      states: (s.states || []).slice(),
      sort: s.sort || "newest",
      date_from: s.date_from || "",
      date_to: s.date_to || "",
      min_duration: s.min_duration || "",
      max_duration: s.max_duration || "",
      min_size_mb: s.min_size_mb || "",
      max_size_mb: s.max_size_mb || "",
      camera: s.camera || "",
      collection_id: s.collection_id || "",
      tag: s.tag || "",
    };
  }

  function countActive(s) {
    s = s || {};
    var n = (s.kinds ? s.kinds.length : 0)
      + (s.orientations ? s.orientations.length : 0)
      + (s.qualities ? s.qualities.length : 0)
      + (s.states ? s.states.length : 0);
    if (s.sort && s.sort !== "newest") n += 1;
    if (s.date_from || s.date_to) n += 1;
    if (s.min_duration || s.max_duration) n += 1;
    if (s.min_size_mb || s.max_size_mb) n += 1;
    if (s.camera) n += 1;
    if (s.collection_id) n += 1;
    if (s.tag) n += 1;
    return n;
  }

  function createFilterDropdown(opts) {
    opts = opts || {};
    var triggerBtn = document.getElementById("filterDropdownBtn");
    var badgeEl = document.getElementById("filterBadge");
    var popoverEl = document.getElementById("filterPopover");
    var bodyEl = document.getElementById("filterPopoverBody");
    var resetBtn = document.getElementById("filterResetBtn");
    var applyBtn = document.getElementById("filterApplyBtn");
    if (applyBtn) applyBtn.hidden = true;
    if (triggerBtn) triggerBtn.setAttribute("data-testid", "filter-trigger");
    if (resetBtn) resetBtn.setAttribute("data-testid", "filter-reset");
    var chipsHost = document.getElementById("activeFilterChips");
    if (!chipsHost && triggerBtn && triggerBtn.parentNode) {
      chipsHost = document.createElement("div");
      chipsHost.id = "activeFilterChips";
      chipsHost.className = "active-filter-chips";
      chipsHost.setAttribute("data-testid", "filter-chips");
      triggerBtn.parentNode.insertBefore(chipsHost, triggerBtn.nextSibling);
    }
    var instantTimer = 0;
    function commitInstant(delayMs) {
      clearTimeout(instantTimer);
      var run = function () {
        // F071: do not send impossible date range
        if (draft.date_from && draft.date_to && draft.date_from > draft.date_to) {
          renderBody();
          return;
        }
        applied = cloneState(draft);
        syncTriggerBadge();
        renderActiveChips();
        if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
      };
      if (delayMs && delayMs > 0) instantTimer = setTimeout(run, delayMs);
      else run();
    }
    function renderActiveChips() {
      if (!chipsHost) return;
      chipsHost.textContent = "";
      var chips = [];
      GROUPS.forEach(function (grp) {
        if (grp.multi) {
          (applied[grp.key] || []).forEach(function (val) {
            var opt = grp.options.find(function (o) { return o.id === val; });
            chips.push({
              label: (opt ? opt.label : val),
              remove: function () {
                applied[grp.key] = applied[grp.key].filter(function (x) { return x !== val; });
                draft = cloneState(applied);
                syncTriggerBadge(); renderActiveChips(); if (isOpen) renderBody();
                if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
              }
            });
          });
        } else if (applied.sort && applied.sort !== "newest") {
          var sOpt = grp.options.find(function (o) { return o.id === applied.sort; });
          chips.push({
            label: "정렬: " + (sOpt ? sOpt.label : applied.sort),
            remove: function () {
              applied.sort = "newest"; draft.sort = "newest";
              syncTriggerBadge(); renderActiveChips(); if (isOpen) renderBody();
              if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
            }
          });
        }
      });
      if (applied.date_from || applied.date_to) {
        chips.push({
          label: "날짜: " + (applied.date_from || "~") + " ~ " + (applied.date_to || "~"),
          remove: function () {
            applied.date_from = ""; applied.date_to = ""; draft.date_from = ""; draft.date_to = "";
            syncTriggerBadge(); renderActiveChips(); if (isOpen) renderBody();
            if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
          }
        });
      }
      if (applied.camera) {
        chips.push({
          label: "카메라: " + applied.camera,
          remove: function () {
            applied.camera = ""; draft.camera = "";
            syncTriggerBadge(); renderActiveChips(); if (isOpen) renderBody();
            if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
          }
        });
      }
      if (applied.tag) {
        chips.push({
          label: "#" + applied.tag,
          remove: function () {
            applied.tag = ""; draft.tag = "";
            syncTriggerBadge(); renderActiveChips(); if (isOpen) renderBody();
            if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
          }
        });
      }
      if (applied.min_size_mb) {
        chips.push({
          label: "용량 ≥" + applied.min_size_mb + "MB",
          remove: function () {
            applied.min_size_mb = ""; draft.min_size_mb = "";
            syncTriggerBadge(); renderActiveChips(); if (isOpen) renderBody();
            if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
          }
        });
      }
      chips.forEach(function (ch) {
        var el = document.createElement("span");
        el.className = "active-filter-chip";
        el.setAttribute("data-testid", "filter-chip");
        var txt = document.createElement("span");
        txt.textContent = ch.label;
        var x = document.createElement("button");
        x.type = "button";
        x.className = "active-filter-chip-x";
        x.setAttribute("data-testid", "filter-chip-remove");
        x.setAttribute("aria-label", ch.label + " 필터 해제");
        x.textContent = "×";
        x.addEventListener("click", function (ev) { ev.stopPropagation(); ch.remove(); });
        el.appendChild(txt);
        el.appendChild(x);
        chipsHost.appendChild(el);
      });
    }

    var applied = emptyState();
    var draft = emptyState();
    var isOpen = false;

    function syncTriggerBadge() {
      var n = countActive(applied);
      if (triggerBtn) triggerBtn.classList.toggle("active", n > 0 || isOpen);
      if (badgeEl) {
        badgeEl.textContent = n > 0 ? String(n) : "";
        badgeEl.hidden = n === 0;
      }
    }

    function renderBody() {
      if (!bodyEl) return;
      bodyEl.textContent = "";
      GROUPS.forEach(function (grp) {
        var sec = document.createElement("div");
        sec.className = "flt-group";

        var title = document.createElement("div");
        title.className = "flt-group-label";
        title.textContent = grp.label;
        sec.appendChild(title);

        var row = document.createElement("div");
        row.className = "flt-options";

        grp.options.forEach(function (opt) {
          var btn = document.createElement("button");
          btn.type = "button";
          btn.className = "flt-pill";
          btn.setAttribute("data-flt-group", grp.key);
          btn.setAttribute("data-flt-val", opt.id);
          btn.setAttribute("data-testid", "filter-pill-" + grp.key + "-" + opt.id);
          btn.textContent = opt.label;
          var active = grp.multi
            ? draft[grp.key].indexOf(opt.id) !== -1
            : draft.sort === opt.id;
          btn.classList.toggle("active", active);
          btn.setAttribute("aria-pressed", active ? "true" : "false");

          btn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            if (grp.multi) {
              var arr = draft[grp.key];
              var idx = arr.indexOf(opt.id);
              if (idx >= 0) arr.splice(idx, 1);
              else arr.push(opt.id);
            } else {
              draft.sort = opt.id;
            }
            renderBody();
            commitInstant(0);
          });
          row.appendChild(btn);
        });

        sec.appendChild(row);
        bodyEl.appendChild(sec);
      });

      // v1.3.0 M2A: Advanced Search Filters (date range, camera, collection, tag, duration/size)
      var advSec = document.createElement("div");
      advSec.className = "flt-group flt-adv-group";
      var advTitle = document.createElement("div");
      advTitle.className = "flt-group-label";
      advTitle.textContent = "날짜 · 카메라 · 세부 조건";
      advSec.appendChild(advTitle);

      var dateRow = document.createElement("div");
      dateRow.className = "flt-range-row";
      var dfIn = document.createElement("input");
      dfIn.type = "date";
      dfIn.className = "flt-input";
      dfIn.id = "fltDateFrom";
      dfIn.setAttribute("aria-label", "시작 날짜");
      dfIn.value = draft.date_from || "";
      dfIn.addEventListener("change", function () { draft.date_from = dfIn.value; commitInstant(0); });
      var dash = document.createElement("span");
      dash.className = "flt-range-sep";
      dash.textContent = "~";
      var dtIn = document.createElement("input");
      dtIn.type = "date";
      dtIn.className = "flt-input";
      dtIn.id = "fltDateTo";
      dtIn.setAttribute("aria-label", "종료 날짜");
      dtIn.value = draft.date_to || "";
      dtIn.addEventListener("change", function () { draft.date_to = dtIn.value; commitInstant(0); });
      dateRow.appendChild(dfIn);
      dateRow.appendChild(dash);
      dateRow.appendChild(dtIn);
      advSec.appendChild(dateRow);

      var metaRow = document.createElement("div");
      metaRow.className = "flt-range-row";
      var camSel = document.createElement("select");
      camSel.className = "flt-input";
      camSel.id = "fltCameraSelect";
      camSel.setAttribute("aria-label", "카메라 필터");
      var camDef = document.createElement("option");
      camDef.value = "";
      camDef.textContent = "모든 카메라";
      camSel.appendChild(camDef);
      var cams = (typeof opts.getCameras === "function" ? opts.getCameras() : []) || [];
      cams.forEach(function (c) {
        var o = document.createElement("option");
        o.value = c;
        o.textContent = c;
        if (draft.camera === c) o.selected = true;
        camSel.appendChild(o);
      });
      if (draft.camera && cams.indexOf(draft.camera) === -1) {
        var extraCam = document.createElement("option");
        extraCam.value = draft.camera;
        extraCam.textContent = draft.camera;
        extraCam.selected = true;
        camSel.appendChild(extraCam);
      }
      camSel.addEventListener("change", function () { draft.camera = camSel.value; });
      metaRow.appendChild(camSel);

      var colSel = document.createElement("select");
      colSel.className = "flt-input";
      colSel.id = "fltCollectionSelect";
      colSel.setAttribute("aria-label", "컬렉션 필터");
      var colDef = document.createElement("option");
      colDef.value = "";
      colDef.textContent = "모든 컬렉션";
      colSel.appendChild(colDef);
      var cols = (typeof opts.getCollections === "function" ? opts.getCollections() : []) || [];
      cols.forEach(function (col) {
        var o = document.createElement("option");
        o.value = col.id;
        o.textContent = col.name || "";
        if (draft.collection_id === col.id) o.selected = true;
        colSel.appendChild(o);
      });
      colSel.addEventListener("change", function () { draft.collection_id = colSel.value; });
      metaRow.appendChild(colSel);
      advSec.appendChild(metaRow);

      var tagRow = document.createElement("div");
      tagRow.className = "flt-range-row";
      var tagIn = document.createElement("input");
      tagIn.type = "text";
      tagIn.className = "flt-input";
      tagIn.id = "fltTagInput";
      tagIn.placeholder = "태그 (예: travel)";
      tagIn.maxLength = 40;
      tagIn.value = draft.tag || "";
      tagIn.addEventListener("input", function () { draft.tag = tagIn.value.trim(); });
      var minSizeIn = document.createElement("input");
      minSizeIn.type = "number";
      minSizeIn.min = "0";
      minSizeIn.step = "1";
      minSizeIn.className = "flt-input";
      minSizeIn.id = "fltMinSizeMb";
      minSizeIn.placeholder = "최소 용량(MB)";
      minSizeIn.value = draft.min_size_mb || "";
      minSizeIn.addEventListener("input", function () { draft.min_size_mb = minSizeIn.value; commitInstant(250); });
      tagRow.appendChild(tagIn);
      tagRow.appendChild(minSizeIn);
      advSec.appendChild(tagRow);

      if (draft.date_from && draft.date_to && draft.date_from > draft.date_to) {
        var dw = document.createElement("div");
        dw.className = "flt-date-warn";
        dw.setAttribute("data-testid", "filter-date-warn");
        dw.textContent = "시작 날짜가 종료 날짜보다 늦습니다";
        advSec.appendChild(dw);
      }
      bodyEl.appendChild(advSec);
    }

    function positionPopover() {
      if (!popoverEl || !triggerBtn) return;
      if (window.VP_UI && window.VP_UI.positionPopover) {
        window.VP_UI.positionPopover(popoverEl, triggerBtn.getBoundingClientRect(), { width: 380, maxHeight: 540 });
      }
    }

    function open() {
      if (!popoverEl) return;
      draft = cloneState(applied);
      isOpen = true;
      renderBody();
      popoverEl.hidden = false;
      positionPopover();
      syncTriggerBadge();
    }

    function close() {
      if (!popoverEl || !isOpen) return;
      isOpen = false;
      popoverEl.hidden = true;
      syncTriggerBadge();
    }

    function applyDraft() {
      applied = cloneState(draft);
      close();
      if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
    }

    function resetAll(notify) {
      applied = emptyState();
      draft = emptyState();
      renderBody();
      syncTriggerBadge();
      renderActiveChips();
      if (notify !== false) {
        close();
        if (typeof opts.onApply === "function") opts.onApply(cloneState(applied));
      }
    }

    if (triggerBtn) {
      triggerBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (isOpen) close();
        else open();
      });
    }
    if (applyBtn) {
      applyBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        applyDraft();
      });
    }
    if (resetBtn) {
      resetBtn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        resetAll(true);
      });
    }
    if (window.VP_UI && window.VP_UI.bindDismissable) {
      window.VP_UI.bindDismissable(popoverEl, triggerBtn, function () { return isOpen; }, close);
    }
    window.addEventListener("resize", function () {
      if (isOpen) positionPopover();
    });

    syncTriggerBadge();

    return {
      open: open,
      close: close,
      reset: resetAll,
      getState: function () { return cloneState(applied); },
      setSort: function (sortVal) {
        applied.sort = sortVal || "newest";
        draft.sort = applied.sort;
        syncTriggerBadge();
        if (isOpen) renderBody();
      },
      setState: function (nextState) {
        applied = cloneState(nextState || emptyState());
        draft = cloneState(applied);
        syncTriggerBadge();
        renderActiveChips();
        if (isOpen) renderBody();
      },
      getActiveCount: function () { return countActive(applied); },
    };
  }

  window.VP_FILTERS = {
    create: createFilterDropdown,
    countActive: countActive,
    emptyState: emptyState,
  };
})();
