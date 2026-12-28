/* KeepPlay v1.5.1 — Duplicate File Detection & Cleanup Overlay (Quiet Glass 88vw x 86vh). */
(function () {
  "use strict";

  function fmtBytes(n) {
    var b = Number(n) || 0;
    if (b >= 1024 * 1024 * 1024) return (b / (1024 * 1024 * 1024)).toFixed(2) + " GB";
    if (b >= 1024 * 1024) return (b / (1024 * 1024)).toFixed(1) + " MB";
    if (b >= 1024) return (b / 1024).toFixed(1) + " KB";
    return b + " B";
  }

  function fmtDur(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    if (!s) return "";
    var m = Math.floor(s / 60);
    var r = s % 60;
    return m + ":" + (r < 10 ? "0" + r : String(r));
  }

  function createDuplicatesController(opts) {
    var api = window.VP_API;
    var toast = (opts && opts.toast) || function () {};
    var onChanged = (opts && opts.onChanged) || function () {};
    var overlayEl = null;
    var escHandler = null;
    var trashSelection = {};
    var lastData = null;
    var confirmEl = null;
    var ALL_TRASHED_WARNING = "이 그룹의 모든 항목이 휴지통으로 선택됨 — 최소 1개 보관 권장";

    function close() {
      if (escHandler) {
        document.removeEventListener("keydown", escHandler);
        escHandler = null;
      }
      if (overlayEl && overlayEl.parentNode) {
        overlayEl.parentNode.removeChild(overlayEl);
      }
      overlayEl = null;
      confirmEl = null;
      trashSelection = {};
    }

    // L4: groups where every item is currently marked for Trash.
    function groupsWithNothingKept() {
      if (!lastData || !Array.isArray(lastData.groups)) return [];
      return lastData.groups.filter(function (g) {
        var items = g.items || [];
        return items.length > 0 && items.every(function (it) { return !!trashSelection[it.id]; });
      });
    }

    function selectedTrashIds() {
      return Object.keys(trashSelection).filter(function (id) { return !!trashSelection[id]; });
    }

    function selectedReclaimBytes() {
      if (!lastData || !Array.isArray(lastData.groups)) return 0;
      var sum = 0;
      lastData.groups.forEach(function (g) {
        (g.items || []).forEach(function (it) {
          if (trashSelection[it.id]) sum += Number(it.file_size) || 0;
        });
      });
      return sum;
    }

    function open() {
      close();
      var root = document.body;
      var backdrop = document.createElement("div");
      backdrop.className = "kp-dup-backdrop";
      backdrop.setAttribute("role", "dialog");
      backdrop.setAttribute("aria-modal", "true");
      backdrop.setAttribute("aria-label", "중복 파일 체크 및 정리");

      var dialog = document.createElement("div");
      dialog.className = "kp-dup-dialog";
      backdrop.appendChild(dialog);

      var head = document.createElement("div");
      head.className = "kp-dup-head";
      var titleWrap = document.createElement("div");
      var h2 = document.createElement("h2");
      h2.className = "kp-dup-title";
      h2.textContent = "중복 파일 체크 및 정리";
      var sub = document.createElement("p");
      sub.className = "kp-dup-sub";
      sub.textContent = "보관함의 중복 항목을 분석하는 중...";
      titleWrap.appendChild(h2);
      titleWrap.appendChild(sub);

      var closeBtn = document.createElement("button");
      closeBtn.type = "button";
      closeBtn.className = "uk-btn uk-btn-ghost uk-btn-sm";
      closeBtn.textContent = "닫기";
      closeBtn.addEventListener("click", close);
      head.appendChild(titleWrap);
      head.appendChild(closeBtn);
      dialog.appendChild(head);

      var body = document.createElement("div");
      body.className = "kp-dup-body";
      dialog.appendChild(body);

      var foot = document.createElement("div");
      foot.className = "kp-dup-foot";
      var footSummary = document.createElement("span");
      footSummary.className = "kp-dup-foot-summary";
      footSummary.textContent = "";
      var trashBtn = document.createElement("button");
      trashBtn.type = "button";
      trashBtn.className = "uk-btn uk-btn-primary";
      trashBtn.textContent = "선택한 중복 휴지통으로 이동";
      trashBtn.disabled = true;
      foot.appendChild(footSummary);
      foot.appendChild(trashBtn);
      dialog.appendChild(foot);

      backdrop.addEventListener("click", function (ev) {
        if (ev.target === backdrop) close();
      });
      escHandler = function (ev) {
        if (ev.key === "Escape") {
          if (confirmEl) closeConfirm();
          else close();
        }
      };
      document.addEventListener("keydown", escHandler);

      root.appendChild(backdrop);
      overlayEl = backdrop;

      function syncFooter() {
        var ids = selectedTrashIds();
        var bytes = selectedReclaimBytes();
        trashBtn.disabled = ids.length === 0;
        footSummary.textContent = ids.length
          ? ("휴지통 이동 선택 " + ids.length + "개 · 약 " + fmtBytes(bytes) + " 절약 예정 (복원 가능)")
          : "휴지통으로 보낼 중복 항목을 선택해 주세요.";
      }

      function runTrash(ids) {
        trashBtn.disabled = true;
        var bytes = selectedReclaimBytes();
        var p = (typeof api.bulkTrash === "function")
          ? api.bulkTrash(ids)
          : Promise.all(ids.map(function (id) { return api.trashMedia(id); }));
        p.then(function () {
          toast("중복 " + ids.length + "개를 휴지통으로 이동했습니다 (약 " + fmtBytes(bytes) + " 절약).", false);
          onChanged();
          loadData();
        }).catch(function (err) {
          toast((err && err.message) || "휴지통 이동 실패", true);
          syncFooter();
        });
      }

      function closeConfirm() {
        if (confirmEl && confirmEl.parentNode) confirmEl.parentNode.removeChild(confirmEl);
        confirmEl = null;
      }

      // L4: Floating Glass confirm shown when at least one group would lose every copy.
      function showAllTrashedConfirm(ids, groupCount) {
        closeConfirm();
        var layer = document.createElement("div");
        layer.className = "kp-dup-confirm-layer";
        var card = document.createElement("div");
        card.className = "kp-dup-confirm uk-popover-dialog";
        card.setAttribute("role", "alertdialog");
        card.setAttribute("aria-modal", "true");
        card.setAttribute("aria-label", "모든 사본 휴지통 이동 확인");
        var h = document.createElement("h3");
        h.className = "kp-dup-confirm-title";
        h.textContent = "모든 사본을 휴지통으로 보낼까요?";
        var msg = document.createElement("p");
        msg.className = "kp-dup-confirm-msg";
        msg.textContent = groupCount + "개 그룹에서 보관되는 항목이 하나도 없습니다. 그래도 진행하면 해당 그룹의 모든 사본이 휴지통으로 이동합니다 (휴지통에서 복원 가능).";
        var actions = document.createElement("div");
        actions.className = "kp-dup-confirm-actions";
        var cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "uk-btn uk-btn-ghost";
        cancelBtn.textContent = "돌아가서 1개 보관";
        cancelBtn.addEventListener("click", closeConfirm);
        var okBtn = document.createElement("button");
        okBtn.type = "button";
        okBtn.className = "uk-btn uk-btn-danger";
        okBtn.textContent = "그래도 모두 휴지통으로";
        okBtn.addEventListener("click", function () {
          closeConfirm();
          runTrash(ids);
        });
        actions.appendChild(cancelBtn);
        actions.appendChild(okBtn);
        card.appendChild(h);
        card.appendChild(msg);
        card.appendChild(actions);
        layer.appendChild(card);
        dialog.appendChild(layer);
        confirmEl = layer;
        cancelBtn.focus();
      }

      trashBtn.addEventListener("click", function () {
        var ids = selectedTrashIds();
        if (!ids.length) return;
        var emptyGroups = groupsWithNothingKept();
        if (emptyGroups.length) {
          showAllTrashedConfirm(ids, emptyGroups.length);
          return;
        }
        runTrash(ids);
      });

      function renderGroups(data) {
        lastData = data;
        trashSelection = {};
        body.textContent = "";
        var groups = (data && Array.isArray(data.groups)) ? data.groups : [];
        if (!groups.length) {
          sub.textContent = "보관함에 중복 파일이 발견되지 않았습니다.";
          var empty = document.createElement("div");
          empty.className = "kp-dup-empty";
          empty.textContent = "중복 파일이 없습니다. 깔끔하게 정리된 상태예요!";
          body.appendChild(empty);
          syncFooter();
          return;
        }
        sub.textContent = "중복 그룹 " + groups.length + "개 · 정리 가능 " + (data.total_duplicate_items || 0) + "개 · 약 " + fmtBytes(data.total_reclaimable_bytes || 0) + " 절약 가능";

        groups.forEach(function (g, gIdx) {
          var card = document.createElement("div");
          card.className = "kp-dup-group";

          var gHead = document.createElement("div");
          gHead.className = "kp-dup-group-head";
          var gTitle = document.createElement("strong");
          gTitle.textContent = "그룹 #" + (gIdx + 1) + " · " + (g.match_reason || "중복");
          var gMeta = document.createElement("span");
          gMeta.className = "kp-dup-group-meta";
          gMeta.textContent = (g.items ? g.items.length : 0) + "개 항목 · 최대 " + fmtBytes(g.reclaimable_bytes || 0) + " 절약";
          gHead.appendChild(gTitle);
          gHead.appendChild(gMeta);
          card.appendChild(gHead);

          var row = document.createElement("div");
          row.className = "kp-dup-items-grid";
          (g.items || []).forEach(function (it) {
            var isKeep = it.id === g.recommended_keep_id;
            trashSelection[it.id] = !isKeep;

            var itemCard = document.createElement("div");
            itemCard.className = "kp-dup-item" + (isKeep ? " is-keep" : " is-trash");

            var thumb = document.createElement("img");
            thumb.className = "kp-dup-thumb";
            thumb.src = it.thumbnail_url || ("/api/media/" + encodeURIComponent(it.id) + "/thumb");
            thumb.alt = it.title || it.source_name || "";
            itemCard.appendChild(thumb);

            var info = document.createElement("div");
            info.className = "kp-dup-item-info";
            var itTitle = document.createElement("div");
            itTitle.className = "kp-dup-item-title";
            itTitle.textContent = it.title || it.source_name || it.id;
            itTitle.title = it.source_name || it.title || "";
            info.appendChild(itTitle);

            var metaLine = document.createElement("div");
            metaLine.className = "kp-dup-item-meta";
            var resTxt = (it.width && it.height) ? (it.width + "×" + it.height) : "";
            var durTxt = fmtDur(it.duration_sec);
            metaLine.textContent = [resTxt, durTxt, it.codec, fmtBytes(it.file_size)].filter(Boolean).join(" · ");
            info.appendChild(metaLine);

            var dateLine = document.createElement("div");
            dateLine.className = "kp-dup-item-date";
            dateLine.textContent = (it.created_at || "").slice(0, 10) + (isKeep ? " · 추천 보관" : "");
            info.appendChild(dateLine);

            var toggleBtn = document.createElement("button");
            toggleBtn.type = "button";
            toggleBtn.className = "uk-btn uk-btn-xs " + (isKeep ? "uk-btn-secondary" : "uk-btn-danger-ghost");
            toggleBtn.textContent = isKeep ? "보관" : "휴지통 이동";
            toggleBtn.addEventListener("click", function () {
              var nextTrash = !trashSelection[it.id];
              trashSelection[it.id] = nextTrash;
              itemCard.classList.toggle("is-trash", nextTrash);
              itemCard.classList.toggle("is-keep", !nextTrash);
              toggleBtn.className = "uk-btn uk-btn-xs " + (nextTrash ? "uk-btn-danger-ghost" : "uk-btn-secondary");
              toggleBtn.textContent = nextTrash ? "휴지통 이동" : "보관";
              refreshGroupWarnings();
              syncFooter();
            });
            info.appendChild(toggleBtn);
            itemCard.appendChild(info);
            row.appendChild(itemCard);
          });
          card.appendChild(row);
          var warn = document.createElement("div");
          warn.className = "kp-dup-group-warning";
          warn.setAttribute("role", "alert");
          warn.textContent = ALL_TRASHED_WARNING;
          warn.hidden = true;
          card.appendChild(warn);
          card._kpDupItems = g.items || [];
          card._kpDupWarn = warn;
          body.appendChild(card);
        });
        refreshGroupWarnings();
        syncFooter();
      }

      function refreshGroupWarnings() {
        body.querySelectorAll(".kp-dup-group").forEach(function (card) {
          var items = card._kpDupItems || [];
          var allTrashed = items.length > 0 && items.every(function (it) { return !!trashSelection[it.id]; });
          if (card._kpDupWarn) card._kpDupWarn.hidden = !allTrashed;
          card.classList.toggle("has-all-trashed", allTrashed);
        });
      }

      function loadData() {
        body.textContent = "";
        var loading = document.createElement("div");
        loading.className = "kp-dup-empty";
        loading.textContent = "중복 파일을 검사하는 중...";
        body.appendChild(loading);
        api.getMediaDuplicates().then(renderGroups).catch(function (err) {
          sub.textContent = "중복 검사 실패";
          body.textContent = "";
          var er = document.createElement("div");
          er.className = "kp-dup-empty";
          er.textContent = (err && err.message) || "중복 목록을 불러오지 못했습니다.";
          body.appendChild(er);
        });
      }

      loadData();
    }

    return { open: open, close: close };
  }

  window.VP_DUPLICATES = { createDuplicatesController: createDuplicatesController };
})();
