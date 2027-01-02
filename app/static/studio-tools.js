/* KeepPlay v1.9 Studio Tools — unified overlay menu & modular creative tools. */
(function () {
  "use strict";

  var menuItems = [];
  var cachedTypes = null;

  function registerMenuItem(item) {
    if (!item || !item.id) return;
    var idx = menuItems.findIndex(function (x) { return x.id === item.id; });
    if (idx >= 0) menuItems[idx] = item;
    else menuItems.push(item);
  }

  function fetchOverlayTypes() {
    if (cachedTypes) return Promise.resolve(cachedTypes);
    return fetch("/api/v1/studio/overlay-types", { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.json() : { items: [] }; })
      .then(function (d) {
        cachedTypes = (d && Array.isArray(d.items)) ? d.items : [];
        return cachedTypes;
      })
      .catch(function () { return []; });
  }

  function renderMenuSection(pop, ctx) {
    if (!menuItems.length) return;
    var wrap = document.createElement("div");
    wrap.className = "st-ov-menu-section";
    wrap.setAttribute("data-testid", "studio-overlay-menu-tools");

    var lbl = document.createElement("div");
    lbl.className = "st-pop-opt-lbl";
    lbl.style.marginTop = "8px";
    lbl.textContent = "고급 오버레이 · 도구";
    wrap.appendChild(lbl);

    var grid = document.createElement("div");
    grid.className = "st-ov-menu-grid";
    menuItems.forEach(function (it) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "st-pop-chip st-ov-menu-item" + (typeof it.isActive === "function" && it.isActive(ctx) ? " active" : "");
      btn.setAttribute("data-testid", it.testId || ("st-ov-menu-" + it.id));
      btn.textContent = it.label;
      if (it.title) btn.title = it.title;
      btn.addEventListener("click", function () {
        if (typeof it.onClick === "function") it.onClick(ctx, btn);
      });
      grid.appendChild(btn);
    });
    wrap.appendChild(grid);
    pop.appendChild(wrap);
  }


  /* Feature 2: Video Overlay + Chroma Key */
  function openVideoOverlayModal(ctx) {
    var clips = (ctx.project && ctx.project.clips) || [];
    var videoClips = clips.filter(function (c) { return c && c.media_id && !c.is_photo; });
    var existing = document.getElementById("stVideoOverlayModal");
    if (existing) existing.remove();

    var backdrop = document.createElement("div");
    backdrop.id = "stVideoOverlayModal";
    backdrop.className = "uk-modal-layer modal-layer";
    backdrop.setAttribute("data-testid", "st-video-overlay-modal");

    var card = document.createElement("div");
    card.className = "uk-popover-dialog modal-card st-tool-modal-card";
    card.style.maxWidth = "420px";
    card.style.width = "min(420px, 92vw)";

    var title = document.createElement("h3");
    title.className = "uk-popover-title modal-title";
    title.textContent = "비디오 오버레이 · 크로마키";
    card.appendChild(title);

    var selLbl = document.createElement("label");
    selLbl.className = "st-pop-opt-lbl";
    selLbl.textContent = "오버레이 비디오 선택";
    card.appendChild(selLbl);

    var sel = document.createElement("select");
    sel.className = "uk-input";
    sel.setAttribute("data-testid", "st-video-ov-select");
    sel.style.width = "100%";
    sel.style.margin = "4px 0 10px";
    videoClips.forEach(function (c, i) {
      var opt = document.createElement("option");
      opt.value = c.media_id;
      opt.textContent = (c.title || ("클립 " + (i + 1)));
      sel.appendChild(opt);
    });
    if (!videoClips.length) {
      var emptyOpt = document.createElement("option");
      emptyOpt.value = "";
      emptyOpt.textContent = "프로젝트에 비디오 클립을 먼저 추가하세요";
      sel.appendChild(emptyOpt);
    }
    card.appendChild(sel);

    var ckRow = document.createElement("label");
    ckRow.className = "st-pop-opt-row";
    ckRow.style.cursor = "pointer";
    var ckCb = document.createElement("input");
    ckCb.type = "checkbox";
    ckCb.checked = true;
    ckCb.setAttribute("data-testid", "st-chromakey-toggle");
    var ckText = document.createElement("span");
    ckText.textContent = "크로마키 배경 제거 켜기";
    ckRow.appendChild(ckText);
    ckRow.appendChild(ckCb);
    card.appendChild(ckRow);

    var colorRow = document.createElement("div");
    colorRow.className = "st-pop-opt-row";
    colorRow.style.marginTop = "8px";
    var colorLbl = document.createElement("span");
    colorLbl.textContent = "키 색상";
    var colorInp = document.createElement("input");
    colorInp.type = "color";
    colorInp.value = "#00ff00";
    colorInp.setAttribute("data-testid", "st-chromakey-color");
    colorRow.appendChild(colorLbl);
    colorRow.appendChild(colorInp);
    card.appendChild(colorRow);

    var simRow = document.createElement("div");
    simRow.className = "st-pop-opt-row";
    simRow.style.marginTop = "6px";
    var simLbl = document.createElement("span");
    simLbl.textContent = "유사도 (0.25)";
    var simInp = document.createElement("input");
    simInp.type = "range";
    simInp.min = "0.05";
    simInp.max = "0.80";
    simInp.step = "0.01";
    simInp.value = "0.25";
    simInp.setAttribute("data-testid", "st-chromakey-sim");
    simInp.addEventListener("input", function () { simLbl.textContent = "유사도 (" + Number(simInp.value).toFixed(2) + ")"; });
    simRow.appendChild(simLbl);
    simRow.appendChild(simInp);
    card.appendChild(simRow);

    var blendRow = document.createElement("div");
    blendRow.className = "st-pop-opt-row";
    blendRow.style.marginTop = "6px";
    var blendLbl = document.createElement("span");
    blendLbl.textContent = "경계 부드러움 (0.08)";
    var blendInp = document.createElement("input");
    blendInp.type = "range";
    blendInp.min = "0.00";
    blendInp.max = "0.50";
    blendInp.step = "0.01";
    blendInp.value = "0.08";
    blendInp.setAttribute("data-testid", "st-chromakey-blend");
    blendInp.addEventListener("input", function () { blendLbl.textContent = "경계 부드러움 (" + Number(blendInp.value).toFixed(2) + ")"; });
    blendRow.appendChild(blendLbl);
    blendRow.appendChild(blendInp);
    card.appendChild(blendRow);

    var actions = document.createElement("div");
    actions.className = "uk-popover-actions modal-actions";
    actions.style.marginTop = "12px";

    function closeModal() {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
    }
    function onKey(ev) { if (ev.key === "Escape") closeModal(); }
    document.addEventListener("keydown", onKey);
    backdrop.addEventListener("click", function (ev) { if (ev.target === backdrop) closeModal(); });

    var cancelB = document.createElement("button");
    cancelB.type = "button";
    cancelB.className = "uk-btn uk-btn-ghost";
    cancelB.textContent = "취소";
    cancelB.addEventListener("click", closeModal);

    var addB = document.createElement("button");
    addB.type = "button";
    addB.className = "uk-btn uk-btn-primary";
    addB.setAttribute("data-testid", "st-video-ov-confirm");
    addB.textContent = "오버레이 추가";
    addB.disabled = !videoClips.length;
    addB.addEventListener("click", function () {
      var mid = sel.value;
      if (!mid) return;
      ctx.pushUndo();
      var start = Math.max(0, Number(ctx.playhead) || 0);
      var total = typeof ctx.totalDuration === "function" ? ctx.totalDuration() : 5;
      var end = Math.min(Math.max(start + 3, 1), Math.max(total, start + 1));
      var uid = "ov_" + Date.now() + "_" + Math.floor(Math.random() * 1000);
      ctx.project.overlays = ctx.project.overlays || [];
      ctx.project.overlays.push({
        uid: uid,
        kind: "video",
        media_id: mid,
        title: (sel.options[sel.selectedIndex] && sel.options[sel.selectedIndex].textContent) || "비디오 오버레이",
        start_sec: Number(start.toFixed(2)),
        end_sec: Number(end.toFixed(2)),
        x: 0.72,
        y: 0.28,
        w: 0.32,
        h: 0.32,
        scale: 1.0,
        opacity: 1.0,
        z_index: ctx.project.overlays.length + 1,
        chroma_key: {
          enabled: !!ckCb.checked,
          color: colorInp.value || "#00ff00",
          similarity: Number(simInp.value) || 0.25,
          blend: Number(blendInp.value) || 0.08,
        },
      });
      ctx.setSelectedOverlayUid(uid);
      ctx.persistDraft();
      closeModal();
      ctx.render();
      ctx.toast("비디오 오버레이를 추가했습니다");
    });

    actions.appendChild(cancelB);
    actions.appendChild(addB);
    card.appendChild(actions);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
  }

  registerMenuItem({
    id: "video-chromakey",
    testId: "st-ov-menu-video",
    label: "+ 비디오 · 크로마키",
    title: "영상 위에 비디오 오버레이와 크로마키 배경 제거를 추가합니다",
    onClick: function (ctx) {
      ctx.closePopover();
      openVideoOverlayModal(ctx);
    },
  });


  /* Feature 3: Layouts (PiP & Split-Screen) */
  var LAYOUT_PRESETS = [
    { id: "pip_tr", label: "PiP 우상단", x: 0.78, y: 0.22, w: 0.34, h: 0.34 },
    { id: "pip_br", label: "PiP 우하단", x: 0.78, y: 0.78, w: 0.34, h: 0.34 },
    { id: "pip_tl", label: "PiP 좌상단", x: 0.22, y: 0.22, w: 0.34, h: 0.34 },
    { id: "pip_bl", label: "PiP 좌하단", x: 0.22, y: 0.78, w: 0.34, h: 0.34 },
    { id: "split_lr", label: "좌우 분할", x: 0.75, y: 0.50, w: 0.50, h: 1.00 },
    { id: "split_tb", label: "상하 분할", x: 0.50, y: 0.75, w: 1.00, h: 0.50 },
  ];

  function openLayoutModal(ctx) {
    var clips = (ctx.project && ctx.project.clips) || [];
    var mediaClips = clips.filter(function (c) { return c && c.media_id; });
    var existing = document.getElementById("stLayoutModal");
    if (existing) existing.remove();

    var backdrop = document.createElement("div");
    backdrop.id = "stLayoutModal";
    backdrop.className = "uk-modal-layer modal-layer";
    backdrop.setAttribute("data-testid", "st-layout-modal");

    var card = document.createElement("div");
    card.className = "uk-popover-dialog modal-card st-tool-modal-card";
    card.style.maxWidth = "420px";
    card.style.width = "min(420px, 92vw)";

    var title = document.createElement("h3");
    title.className = "uk-popover-title modal-title";
    title.textContent = "레이아웃 · PiP / 분할";
    card.appendChild(title);

    var selLbl = document.createElement("label");
    selLbl.className = "st-pop-opt-lbl";
    selLbl.textContent = "보조 클립 선택";
    card.appendChild(selLbl);

    var sel = document.createElement("select");
    sel.className = "uk-input";
    sel.setAttribute("data-testid", "st-layout-clip-select");
    sel.style.width = "100%";
    sel.style.margin = "4px 0 10px";
    mediaClips.forEach(function (c, i) {
      var opt = document.createElement("option");
      opt.value = c.media_id;
      opt.dataset.isPhoto = c.is_photo ? "1" : "0";
      opt.textContent = c.title || ("클립 " + (i + 1));
      sel.appendChild(opt);
    });
    if (mediaClips.length > 1) sel.selectedIndex = 1;
    card.appendChild(sel);

    var grid = document.createElement("div");
    grid.className = "st-ov-menu-grid";
    grid.setAttribute("data-testid", "st-layout-preset-grid");
    var chosen = LAYOUT_PRESETS[1];
    var presetBtns = [];
    LAYOUT_PRESETS.forEach(function (pr) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "st-pop-chip st-ov-menu-item" + (pr.id === chosen.id ? " active" : "");
      b.setAttribute("data-testid", "st-layout-" + pr.id);
      b.textContent = pr.label;
      b.addEventListener("click", function () {
        chosen = pr;
        presetBtns.forEach(function (x) { x.classList.toggle("active", x === b); });
      });
      presetBtns.push(b);
      grid.appendChild(b);
    });
    card.appendChild(grid);

    function closeModal() {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
    }
    function onKey(ev) { if (ev.key === "Escape") closeModal(); }
    document.addEventListener("keydown", onKey);
    backdrop.addEventListener("click", function (ev) { if (ev.target === backdrop) closeModal(); });

    var actions = document.createElement("div");
    actions.className = "uk-popover-actions modal-actions";
    actions.style.marginTop = "12px";

    var cancelB = document.createElement("button");
    cancelB.type = "button";
    cancelB.className = "uk-btn uk-btn-ghost";
    cancelB.textContent = "취소";
    cancelB.addEventListener("click", closeModal);

    var applyB = document.createElement("button");
    applyB.type = "button";
    applyB.className = "uk-btn uk-btn-primary";
    applyB.setAttribute("data-testid", "st-layout-apply");
    applyB.textContent = "레이아웃 적용";
    applyB.disabled = !mediaClips.length;
    applyB.addEventListener("click", function () {
      var opt = sel.options[sel.selectedIndex];
      if (!opt || !opt.value) return;
      ctx.pushUndo();
      var start = Math.max(0, Number(ctx.playhead) || 0);
      var total = typeof ctx.totalDuration === "function" ? ctx.totalDuration() : 5;
      var end = Math.max(start + 1, total);
      var uid = "ov_" + Date.now() + "_" + Math.floor(Math.random() * 1000);
      ctx.project.overlays = ctx.project.overlays || [];
      ctx.project.overlays.push({
        uid: uid,
        kind: opt.dataset.isPhoto === "1" ? "image" : "video",
        layout: chosen.id,
        media_id: opt.value,
        title: chosen.label + " · " + opt.textContent,
        start_sec: Number(start.toFixed(2)),
        end_sec: Number(end.toFixed(2)),
        x: chosen.x,
        y: chosen.y,
        w: chosen.w,
        h: chosen.h,
        scale: 1.0,
        opacity: 1.0,
        z_index: ctx.project.overlays.length + 1,
      });
      ctx.setSelectedOverlayUid(uid);
      ctx.persistDraft();
      closeModal();
      ctx.render();
      ctx.toast(chosen.label + " 레이아웃을 적용했습니다");
    });

    actions.appendChild(cancelB);
    actions.appendChild(applyB);
    card.appendChild(actions);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
  }

  registerMenuItem({
    id: "layout",
    testId: "st-ov-menu-layout",
    label: "⊞ 레이아웃 (PiP·분할)",
    title: "화면 속 화면(PiP)이나 좌우·상하 분할 레이아웃을 적용합니다",
    onClick: function (ctx) {
      ctx.closePopover();
      openLayoutModal(ctx);
    },
  });


  /* Feature 4: Pen Tool (Freehand Draw on Frame -> Encrypted Transparent PNG Overlay) */
  function openPenToolModal(ctx) {
    var existing = document.getElementById("stPenModal");
    if (existing) existing.remove();

    var backdrop = document.createElement("div");
    backdrop.id = "stPenModal";
    backdrop.className = "uk-modal-layer modal-layer";
    backdrop.setAttribute("data-testid", "st-pen-modal");

    var card = document.createElement("div");
    card.className = "uk-popover-dialog modal-card st-tool-modal-card";
    card.style.maxWidth = "640px";
    card.style.width = "min(640px, 94vw)";

    var title = document.createElement("h3");
    title.className = "uk-popover-title modal-title";
    title.textContent = "펜 그리기 · 프레임 위에 직접 그리기";
    card.appendChild(title);

    var bar = document.createElement("div");
    bar.className = "st-pop-presets";
    bar.style.margin = "8px 0";

    var colInp = document.createElement("input");
    colInp.type = "color";
    colInp.value = "#ff3b30";
    colInp.setAttribute("data-testid", "st-pen-color");
    colInp.title = "펜 색상";

    var sizeInp = document.createElement("input");
    sizeInp.type = "range";
    sizeInp.min = "2";
    sizeInp.max = "24";
    sizeInp.value = "6";
    sizeInp.setAttribute("data-testid", "st-pen-size");
    sizeInp.title = "펜 굵기";

    var sizeLbl = document.createElement("span");
    sizeLbl.className = "st-pop-opt-lbl";
    sizeLbl.textContent = "굵기 6px";
    sizeInp.addEventListener("input", function () { sizeLbl.textContent = "굵기 " + sizeInp.value + "px"; });

    var undoB = document.createElement("button");
    undoB.type = "button";
    undoB.className = "st-pop-chip";
    undoB.setAttribute("data-testid", "st-pen-undo");
    undoB.textContent = "되돌리기";

    var clearB = document.createElement("button");
    clearB.type = "button";
    clearB.className = "st-pop-chip";
    clearB.setAttribute("data-testid", "st-pen-clear");
    clearB.textContent = "모두 지우기";

    bar.appendChild(colInp);
    bar.appendChild(sizeLbl);
    bar.appendChild(sizeInp);
    bar.appendChild(undoB);
    bar.appendChild(clearB);
    card.appendChild(bar);

    var canvas = document.createElement("canvas");
    canvas.width = 640;
    canvas.height = 360;
    canvas.setAttribute("data-testid", "st-pen-canvas");
    canvas.style.width = "100%";
    canvas.style.aspectRatio = "16 / 9";
    canvas.style.background = "repeating-conic-gradient(#262a34 0% 25%, #1c1f27 0% 50%) 50% / 16px 16px";
    canvas.style.borderRadius = "10px";
    canvas.style.touchAction = "none";
    canvas.style.cursor = "crosshair";
    card.appendChild(canvas);

    var g = canvas.getContext("2d");
    var strokes = [];
    var currentStroke = null;
    var MAX_PEN_STROKES = 500;
    var MAX_PEN_POINTS = 2000;
    var penLimit = document.createElement("div");
    penLimit.setAttribute("role", "status");
    penLimit.setAttribute("data-testid", "st-pen-limit");
    penLimit.style.fontSize = "13px";
    penLimit.style.marginTop = "6px";
    card.appendChild(penLimit);

    function redraw() {
      g.clearRect(0, 0, canvas.width, canvas.height);
      strokes.forEach(function (st) {
        if (!st.pts.length) return;
        g.strokeStyle = st.color;
        g.lineWidth = st.size;
        g.lineCap = "round";
        g.lineJoin = "round";
        g.beginPath();
        g.moveTo(st.pts[0].x, st.pts[0].y);
        for (var i = 1; i < st.pts.length; i++) g.lineTo(st.pts[i].x, st.pts[i].y);
        if (st.pts.length === 1) g.lineTo(st.pts[0].x + 0.1, st.pts[0].y + 0.1);
        g.stroke();
      });
    }

    function ptFromEvent(ev) {
      var r = canvas.getBoundingClientRect();
      return {
        x: ((ev.clientX - r.left) / Math.max(1, r.width)) * canvas.width,
        y: ((ev.clientY - r.top) / Math.max(1, r.height)) * canvas.height,
      };
    }

    canvas.addEventListener("pointerdown", function (ev) {
      if (strokes.length >= MAX_PEN_STROKES) {
        currentStroke = null;
        penLimit.textContent = "선은 최대 500개까지 그릴 수 있습니다. 되돌리거나 모두 지운 뒤 다시 그려 주세요.";
        return;
      }
      penLimit.textContent = "";
      canvas.setPointerCapture(ev.pointerId);
      currentStroke = { color: colInp.value || "#ff3b30", size: Number(sizeInp.value) || 6, pts: [ptFromEvent(ev)] };
      strokes.push(currentStroke);
      redraw();
    });
    canvas.addEventListener("pointermove", function (ev) {
      if (!currentStroke) return;
      if (currentStroke.pts.length >= MAX_PEN_POINTS) {
        penLimit.textContent = "한 선이 너무 깁니다 (최대 2000개 점). 펜을 떼고 새 선으로 이어서 그려 주세요.";
        return;
      }
      currentStroke.pts.push(ptFromEvent(ev));
      redraw();
    });
    function endStroke() { currentStroke = null; }
    canvas.addEventListener("pointerup", endStroke);
    canvas.addEventListener("pointercancel", endStroke);

    undoB.addEventListener("click", function () {
      strokes.pop();
      currentStroke = null;
      penLimit.textContent = "";
      redraw();
    });
    clearB.addEventListener("click", function () {
      strokes = [];
      currentStroke = null;
      penLimit.textContent = "";
      redraw();
    });

    function closeModal() {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
    }
    function onKey(ev) { if (ev.key === "Escape") closeModal(); }
    document.addEventListener("keydown", onKey);
    backdrop.addEventListener("click", function (ev) { if (ev.target === backdrop) closeModal(); });

    var actions = document.createElement("div");
    actions.className = "uk-popover-actions modal-actions";
    actions.style.marginTop = "12px";

    var cancelB = document.createElement("button");
    cancelB.type = "button";
    cancelB.className = "uk-btn uk-btn-ghost";
    cancelB.textContent = "취소";
    cancelB.addEventListener("click", closeModal);

    var saveB = document.createElement("button");
    saveB.type = "button";
    saveB.className = "uk-btn uk-btn-primary";
    saveB.setAttribute("data-testid", "st-pen-save");
    saveB.textContent = "프레임에 적용";
    saveB.addEventListener("click", function () {
      if (!strokes.length) {
        ctx.toast("먼저 화면에 선을 그려 주세요", true);
        return;
      }
      saveB.disabled = true;
      canvas.toBlob(function (blob) {
        if (!blob) { saveB.disabled = false; return; }
        var file = new File([blob], "pen-drawing.png", { type: "image/png" });
        closeModal();
        if (typeof ctx.uploadPngOverlayFile === "function") {
          ctx.uploadPngOverlayFile(file);
        }
      }, "image/png");
    });

    actions.appendChild(cancelB);
    actions.appendChild(saveB);
    card.appendChild(actions);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
  }

  registerMenuItem({
    id: "pen-tool",
    testId: "st-ov-menu-pen",
    label: "✎ 펜 그리기",
    title: "프레임 위에 손글씨나 표시를 직접 그려 오버레이로 올립니다",
    onClick: function (ctx) {
      ctx.closePopover();
      openPenToolModal(ctx);
    },
  });


  /* Feature 5: Template Export & Import */
  function openTemplateModal(ctx) {
    var existing = document.getElementById("stTemplateModal");
    if (existing) existing.remove();

    var backdrop = document.createElement("div");
    backdrop.id = "stTemplateModal";
    backdrop.className = "uk-modal-layer modal-layer";
    backdrop.setAttribute("data-testid", "st-template-modal");

    var card = document.createElement("div");
    card.className = "uk-popover-dialog modal-card st-tool-modal-card";
    card.style.maxWidth = "420px";
    card.style.width = "min(420px, 92vw)";

    var title = document.createElement("h3");
    title.className = "uk-popover-title modal-title";
    title.textContent = "템플릿 내보내기 · 가져오기";
    card.appendChild(title);

    var desc = document.createElement("p");
    desc.className = "uk-popover-sub modal-sub";
    desc.textContent = "화면 비율, 전환, 텍스트·애니메이션 오버레이 구성을 JSON 파일로 저장하거나 불러옵니다. 개인 미디어 정보는 포함되지 않습니다.";
    card.appendChild(desc);

    var row = document.createElement("div");
    row.className = "st-ov-menu-grid";
    row.style.marginTop = "10px";

    var expB = document.createElement("button");
    expB.type = "button";
    expB.className = "uk-btn uk-btn-primary";
    expB.setAttribute("data-testid", "st-template-export-btn");
    expB.textContent = "JSON 내보내기";

    var impB = document.createElement("button");
    impB.type = "button";
    impB.className = "uk-btn";
    impB.setAttribute("data-testid", "st-template-import-btn");
    impB.textContent = "JSON 가져오기";

    var fileInp = document.createElement("input");
    fileInp.type = "file";
    fileInp.accept = "application/json,.json";
    fileInp.hidden = true;
    fileInp.setAttribute("data-testid", "st-template-file-input");

    function closeModal() {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
    }
    function onKey(ev) { if (ev.key === "Escape") closeModal(); }
    document.addEventListener("keydown", onKey);
    backdrop.addEventListener("click", function (ev) { if (ev.target === backdrop) closeModal(); });

    expB.addEventListener("click", function () {
      var firstClip = (ctx.project.clips && ctx.project.clips[0]) || {};
      var payload = {
        name: (ctx.project.title || "KeepPlay 템플릿"),
        // The editor state uses camelCase; templates use the render request's names.
        aspect_ratio: ctx.project.aspectRatio || ctx.project.aspect_ratio || "16:9",
        fill_mode: ctx.project.fillMode || ctx.project.fill_mode || "blur",
        default_transition: firstClip.transition || "cut",
        default_transition_duration: Number(firstClip.transition_duration || 0),
        overlays: ctx.project.overlays || [],
      };
      fetch("/api/v1/studio/templates/export", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": window.VP_API.getCsrfToken() },
        body: JSON.stringify(payload),
      })
        .then(function (r) { if (!r.ok) throw new Error("내보내기 실패"); return r.json(); })
        .then(function (tpl) {
          // Keep the downloaded file small enough for the same import limit.
          var text = JSON.stringify(tpl, null, 2);
          if (new Blob([text]).size > 64 * 1024) text = JSON.stringify(tpl);
          var blob = new Blob([text], { type: "application/json" });
          var a = document.createElement("a");
          a.href = URL.createObjectURL(blob);
          a.download = "keepplay-studio-template.json";
          a.click();
          setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
          closeModal();
          ctx.toast("템플릿을 내보냈습니다");
        })
        .catch(function (e) { ctx.toast((e && e.message) || "템플릿 내보내기 실패", true); });
    });

    impB.addEventListener("click", function () { fileInp.click(); });
    fileInp.addEventListener("change", function () {
      var f = fileInp.files && fileInp.files[0];
      fileInp.value = "";
      if (!f) return;
      if (f.size > 64 * 1024) {
        ctx.toast("템플릿 파일이 너무 큽니다. 64KB 이하의 JSON 파일을 선택해 주세요.", true);
        return;
      }
      f.text().then(function (txt) {
        return fetch("/api/v1/studio/templates/import", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": window.VP_API.getCsrfToken() },
          body: txt,
        });
      })
        .then(function (r) { if (!r.ok) throw new Error("올바르지 않은 템플릿 파일입니다"); return r.json(); })
        .then(function (tpl) {
          ctx.pushUndo();
          ctx.project.aspectRatio = tpl.aspect_ratio || ctx.project.aspectRatio;
          ctx.project.fillMode = tpl.fill_mode || ctx.project.fillMode;
          if (tpl.default_transition && Array.isArray(ctx.project.clips)) {
            ctx.project.clips.forEach(function (c) {
              c.transition = tpl.default_transition;
              c.transition_duration = tpl.default_transition === "cut" ? 0 : (tpl.default_transition_duration || 0.6);
            });
          }
          ctx.project.overlays = ctx.project.overlays || [];
          (tpl.overlays || []).forEach(function (ov, idx) {
            ctx.project.overlays.push(Object.assign({}, ov, {
              uid: "ov_tpl_" + Date.now() + "_" + idx,
            }));
          });
          ctx.persistDraft();
          closeModal();
          ctx.render();
          ctx.toast("템플릿을 적용했습니다 (" + (tpl.overlays || []).length + "개 오버레이)");
        })
        .catch(function (e) { ctx.toast((e && e.message) || "템플릿 가져오기 실패", true); });
    });

    row.appendChild(expB);
    row.appendChild(impB);
    card.appendChild(fileInp);
    card.appendChild(row);

    var actions = document.createElement("div");
    actions.className = "uk-popover-actions modal-actions";
    actions.style.marginTop = "12px";
    var closeB = document.createElement("button");
    closeB.type = "button";
    closeB.className = "uk-btn uk-btn-ghost";
    closeB.textContent = "닫기";
    closeB.addEventListener("click", closeModal);
    actions.appendChild(closeB);
    card.appendChild(actions);

    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
  }

  registerMenuItem({
    id: "template",
    testId: "st-ov-menu-template",
    label: "⤓ 템플릿",
    title: "현재 편집 구성을 JSON 템플릿으로 내보내거나 가져옵니다",
    onClick: function (ctx) {
      ctx.closePopover();
      openTemplateModal(ctx);
    },
  });


  /* Feature 6: Overlay Fades & Animations */
  var OVERLAY_ANIMS = [
    { id: "none", label: "없음" },
    { id: "fade", label: "페이드" },
    { id: "slide_up", label: "위로 슬라이드" },
    { id: "slide_down", label: "아래로 슬라이드" },
    { id: "slide_left", label: "왼쪽에서" },
    { id: "slide_right", label: "오른쪽에서" },
    { id: "pop", label: "팝" },
    { id: "zoom_in", label: "줌인" },
  ];

  function openOverlayAnimModal(ctx) {
    var ovs = (ctx.project && ctx.project.overlays) || [];
    var target = ovs.find(function (o) { return o && o.uid === ctx.selectedOverlayUid; }) || ovs[ovs.length - 1];
    if (!target) {
      ctx.toast("먼저 오버레이를 하나 추가해 주세요", true);
      return;
    }
    var existing = document.getElementById("stOverlayAnimModal");
    if (existing) existing.remove();

    var backdrop = document.createElement("div");
    backdrop.id = "stOverlayAnimModal";
    backdrop.className = "uk-modal-layer modal-layer";
    backdrop.setAttribute("data-testid", "st-overlay-anim-modal");

    var card = document.createElement("div");
    card.className = "uk-popover-dialog modal-card st-tool-modal-card";
    card.style.maxWidth = "420px";
    card.style.width = "min(420px, 92vw)";

    var title = document.createElement("h3");
    title.className = "uk-popover-title modal-title";
    title.textContent = "오버레이 페이드 · 애니메이션";
    card.appendChild(title);

    var grid = document.createElement("div");
    grid.className = "st-ov-menu-grid";
    grid.setAttribute("data-testid", "st-anim-preset-grid");
    var chosenAnim = target.animation || "none";
    var btns = [];
    OVERLAY_ANIMS.forEach(function (a) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "st-pop-chip st-ov-menu-item" + (a.id === chosenAnim ? " active" : "");
      b.setAttribute("data-testid", "st-anim-" + a.id);
      b.textContent = a.label;
      b.addEventListener("click", function () {
        chosenAnim = a.id;
        btns.forEach(function (x) { x.classList.toggle("active", x === b); });
      });
      btns.push(b);
      grid.appendChild(b);
    });
    card.appendChild(grid);

    var fiVal = Number(target.fade_in || 0);
    var fiRow = document.createElement("div");
    fiRow.className = "st-pop-opt-row";
    fiRow.style.marginTop = "10px";
    var fiLbl = document.createElement("span");
    fiLbl.textContent = "페이드 인 (" + fiVal.toFixed(2) + "초)";
    var fiInp = document.createElement("input");
    fiInp.type = "range";
    fiInp.min = "0";
    fiInp.max = "2";
    fiInp.step = "0.05";
    fiInp.value = String(fiVal);
    fiInp.setAttribute("data-testid", "st-anim-fade-in");
    fiInp.addEventListener("input", function () { fiLbl.textContent = "페이드 인 (" + Number(fiInp.value).toFixed(2) + "초)"; });
    fiRow.appendChild(fiLbl);
    fiRow.appendChild(fiInp);
    card.appendChild(fiRow);

    var foVal = Number(target.fade_out || 0);
    var foRow = document.createElement("div");
    foRow.className = "st-pop-opt-row";
    foRow.style.marginTop = "6px";
    var foLbl = document.createElement("span");
    foLbl.textContent = "페이드 아웃 (" + foVal.toFixed(2) + "초)";
    var foInp = document.createElement("input");
    foInp.type = "range";
    foInp.min = "0";
    foInp.max = "2";
    foInp.step = "0.05";
    foInp.value = String(foVal);
    foInp.setAttribute("data-testid", "st-anim-fade-out");
    foInp.addEventListener("input", function () { foLbl.textContent = "페이드 아웃 (" + Number(foInp.value).toFixed(2) + "초)"; });
    foRow.appendChild(foLbl);
    foRow.appendChild(foInp);
    card.appendChild(foRow);

    function closeModal() {
      document.removeEventListener("keydown", onKey);
      backdrop.remove();
    }
    function onKey(ev) { if (ev.key === "Escape") closeModal(); }
    document.addEventListener("keydown", onKey);
    backdrop.addEventListener("click", function (ev) { if (ev.target === backdrop) closeModal(); });

    var actions = document.createElement("div");
    actions.className = "uk-popover-actions modal-actions";
    actions.style.marginTop = "12px";

    var cancelB = document.createElement("button");
    cancelB.type = "button";
    cancelB.className = "uk-btn uk-btn-ghost";
    cancelB.textContent = "취소";
    cancelB.addEventListener("click", closeModal);

    var applyB = document.createElement("button");
    applyB.type = "button";
    applyB.className = "uk-btn uk-btn-primary";
    applyB.setAttribute("data-testid", "st-anim-apply");
    applyB.textContent = "적용";
    applyB.addEventListener("click", function () {
      ctx.pushUndo();
      target.animation = chosenAnim;
      target.fade_in = Number(Number(fiInp.value).toFixed(2));
      target.fade_out = Number(Number(foInp.value).toFixed(2));
      ctx.persistDraft();
      closeModal();
      ctx.render();
      ctx.toast("오버레이 애니메이션을 적용했습니다");
    });

    actions.appendChild(cancelB);
    actions.appendChild(applyB);
    card.appendChild(actions);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
  }

  registerMenuItem({
    id: "overlay-anim",
    testId: "st-ov-menu-anim",
    label: "✦ 페이드 · 애니메이션",
    title: "선택한 오버레이에 페이드 인/아웃과 슬라이드 애니메이션을 설정합니다",
    onClick: function (ctx) {
      ctx.closePopover();
      openOverlayAnimModal(ctx);
    },
  });

  window.VP_STUDIO_TOOLS = {
    registerMenuItem: registerMenuItem,
    getMenuItems: function () { return menuItems.slice(); },
    fetchOverlayTypes: fetchOverlayTypes,
    renderMenuSection: renderMenuSection,
  };
})();
