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
    return { kinds: [], orientations: [], qualities: [], states: [], sort: "newest" };
  }

  function cloneState(s) {
    return {
      kinds: (s.kinds || []).slice(),
      orientations: (s.orientations || []).slice(),
      qualities: (s.qualities || []).slice(),
      states: (s.states || []).slice(),
      sort: s.sort || "newest",
    };
  }

  function countActive(s) {
    var n = (s.kinds ? s.kinds.length : 0)
      + (s.orientations ? s.orientations.length : 0)
      + (s.qualities ? s.qualities.length : 0)
      + (s.states ? s.states.length : 0);
    if (s.sort && s.sort !== "newest") n += 1;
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
          });
          row.appendChild(btn);
        });

        sec.appendChild(row);
        bodyEl.appendChild(sec);
      });
    }

    function positionPopover() {
      if (!popoverEl || !triggerBtn) return;
      if (window.VP_UI && window.VP_UI.positionPopover) {
        window.VP_UI.positionPopover(popoverEl, triggerBtn.getBoundingClientRect(), { width: 340, maxHeight: 460 });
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
