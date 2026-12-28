/* KeepPlay v1.3.0 M2B — People View, Person Timeline, Anchored Actions Popover & Search Bar People Chips.
 * Security (해커-도로 P1): ALL person names, counts, and titles rendered strictly via textContent (ZERO innerHTML).
 */
(function () {
  "use strict";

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

    function renderMergeBanner() {
      if (!mergeBanner) return;
      mergeBanner.textContent = "";
      var visible = state.mergeSuggestions.filter(function (s) {
        return !state.dismissedSuggestions.has(s.target_id + ":" + s.source_id);
      });
      if (!visible.length) {
        mergeBanner.hidden = true;
        return;
      }
      mergeBanner.hidden = false;
      var s = visible[0];
      var card = document.createElement("div");
      card.className = "kp-merge-banner-card";

      var avatars = document.createElement("div");
      avatars.className = "kp-merge-avatars";
      avatars.appendChild(createAvatarImg("/api/people/" + encodeURIComponent(s.target_id) + "/thumbnail", s.target_name || "인물", "kp-merge-avatar"));
      avatars.appendChild(createAvatarImg("/api/people/" + encodeURIComponent(s.source_id) + "/thumbnail", s.source_name || "인물", "kp-merge-avatar"));
      card.appendChild(avatars);

      var textWrap = document.createElement("div");
      textWrap.className = "kp-merge-text";
      var title = document.createElement("strong");
      title.textContent = "같은 사람인가요?";
      var sub = document.createElement("span");
      var leftName = s.target_name || "이름 없는 인물";
      var rightName = s.source_name || "이름 없는 인물";
      sub.textContent = leftName + " (" + s.target_count + "장) · " + rightName + " (" + s.source_count + "장) — 유사도 " + Math.round((s.similarity || 0) * 100) + "%";
      textWrap.appendChild(title);
      textWrap.appendChild(sub);
      card.appendChild(textWrap);

      var actions = document.createElement("div");
      actions.className = "kp-merge-actions";
      var mergeBtn = document.createElement("button");
      mergeBtn.type = "button";
      mergeBtn.className = "uk-btn uk-btn-primary uk-btn-sm";
      mergeBtn.textContent = "병합";
      mergeBtn.addEventListener("click", function () {
        mergeBtn.disabled = true;
        api.mergePeople(s.target_id, [s.source_id]).then(function () {
          toast("인물을 하나로 병합했습니다.", false);
          refresh();
        }).catch(function (err) {
          toast((err && err.message) || "병합 실패", true);
          mergeBtn.disabled = false;
        });
      });
      var dismissBtn = document.createElement("button");
      dismissBtn.type = "button";
      dismissBtn.className = "uk-btn uk-uk-btn uk-btn-ghost uk-btn-sm";
      dismissBtn.textContent = "건너뛰기";
      dismissBtn.addEventListener("click", function () {
        state.dismissedSuggestions.add(s.target_id + ":" + s.source_id);
        renderMergeBanner();
      });
      actions.appendChild(mergeBtn);
      actions.appendChild(dismissBtn);
      card.appendChild(actions);
      mergeBanner.appendChild(card);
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
      return card;
    }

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
        state.named.forEach(function (p) {
          namedGrid.appendChild(buildPersonCard(p));
        });
      }

      if (unnamedSection && unnamedGrid) {
        unnamedGrid.textContent = "";
        if (state.unnamed.length) {
          unnamedSection.hidden = false;
          var sum = unnamedSection.querySelector("summary");
          if (sum) sum.textContent = "이름 미지정 인물 (" + state.unnamed.length + ")";
          state.unnamed.forEach(function (p) {
            unnamedGrid.appendChild(buildPersonCard(p));
          });
        } else {
          unnamedSection.hidden = true;
        }
      }

      if (emptyState) {
        emptyState.hidden = (state.named.length + state.unnamed.length) > 0;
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
            api.mergePeople(p.id, [o.id]).then(function () {
              toast("인물을 병합했습니다.", false);
              closeActionPopover();
              openPerson(p.id);
              refreshTopPeople();
            }).catch(function (err) { toast((err && err.message) || "병합 실패", true); });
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
        detailAvatar.src = p.thumbnail_url + "?t=" + Date.now();
        detailAvatar.alt = p.name || "인물";
      }
      if (detailNameEl) detailNameEl.textContent = p.name || "이름 없는 인물";
      if (detailMetaEl) detailMetaEl.textContent = (data.total || 0) + "개 미디어";

      if (detailGrid) {
        detailGrid.textContent = "";
        (data.items || []).forEach(function (item) {
          var card = document.createElement("button");
          card.type = "button";
          card.className = "kp-person-media-card";
          var img = document.createElement("img");
          img.src = "/api/media/" + encodeURIComponent(item.id) + "/thumb";
          img.alt = item.title || "";
          img.loading = "lazy";
          card.appendChild(img);
          var cap = document.createElement("span");
          cap.className = "kp-person-media-title";
          cap.textContent = item.title || item.source_name || "";
          card.appendChild(cap);
          card.addEventListener("click", function () {
            onOpenMedia(item);
          });
          detailGrid.appendChild(card);
        });
      }
    }

    function openPerson(personId) {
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
        renderPeopleList();
        renderSearchPopover();
      }).catch(function (err) {
        toast((err && err.message) || "인물 목록을 불러오지 못했습니다.", true);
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

    return {
      refresh: refresh,
      refreshTopPeople: refreshTopPeople,
      openPerson: openPerson,
      getSelectedPersonIds: getSelectedPersonIds,
      clearSelectedSearchPeople: clearSelectedSearchPeople,
      closePopovers: function () {
        closeActionPopover();
        closeSearchPopover();
      },
      clearSession: function () {
        closeActionPopover();
        closeSearchPopover();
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
