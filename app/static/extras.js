/* VaultPlay player side drawer — encrypted comments (optimistic UI) & encrypted frames/contact sheet. */
(function () {
  "use strict";

  function fmtTime(sec) {
    return window.VP_PLAYER.formatTime(sec);
  }

  function createExtrasDrawer(hooks) {
    const toggleBtn = document.getElementById("playerExtrasBtn");
    const drawer = document.getElementById("extrasDrawer");
    const closeBtn = document.getElementById("extrasClose");
    const tabBtns = drawer.querySelectorAll("[data-extras-tab]");
    const commentsPane = document.getElementById("extrasCommentsPane");
    const framesPane = document.getElementById("extrasFramesPane");

    const commentsList = document.getElementById("commentsList");
    const commentsEmpty = document.getElementById("commentsEmpty");
    const commentForm = document.getElementById("commentForm");
    const commentInput = document.getElementById("commentInput");
    const commentAttachTime = document.getElementById("commentAttachTime");

    const extractFrameBtn = document.getElementById("extractFrameBtn");
    const contactSheetBtn = document.getElementById("contactSheetBtn");
    const framesList = document.getElementById("framesList");
    const framesEmpty = document.getElementById("framesEmpty");
    const videoEl = document.getElementById("videoEl");

    let activeTab = "comments";
    let currentMediaId = null;
    let comments = [];
    let frames = [];

    function switchTab(name) {
      activeTab = name === "frames" ? "frames" : "comments";
      tabBtns.forEach(function (b) {
        b.setAttribute("aria-pressed", b.dataset.extrasTab === activeTab ? "true" : "false");
      });
      commentsPane.hidden = activeTab !== "comments";
      framesPane.hidden = activeTab !== "frames";
    }

    function seekTo(sec) {
      if (Number.isFinite(sec) && sec >= 0) {
        videoEl.currentTime = sec;
      }
    }

    function renderComments() {
      commentsList.textContent = "";
      commentsEmpty.hidden = comments.length > 0;
      comments.forEach(function (c) {
        const li = document.createElement("li");
        li.className = "comment-item" + (c._pending ? " pending" : "");

        const head = document.createElement("div");
        head.className = "comment-head";

        if (c.at_sec !== null && c.at_sec !== undefined) {
          const tsBtn = document.createElement("button");
          tsBtn.type = "button";
          tsBtn.className = "ts-chip";
          tsBtn.textContent = fmtTime(c.at_sec);
          tsBtn.addEventListener("click", function () {
            seekTo(c.at_sec);
          });
          head.appendChild(tsBtn);
        } else {
          const tag = document.createElement("span");
          tag.className = "comment-date";
          tag.textContent = "메모";
          head.appendChild(tag);
        }

        const acts = document.createElement("div");
        acts.className = "comment-actions";

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "tray-action";
        editBtn.textContent = "수정";
        editBtn.addEventListener("click", function () {
          startInlineEdit(li, c);
        });
        acts.appendChild(editBtn);

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "tray-action";
        delBtn.textContent = "삭제";
        delBtn.addEventListener("click", function () {
          deleteCommentOptimistic(c);
        });
        acts.appendChild(delBtn);

        head.appendChild(acts);
        li.appendChild(head);

        const p = document.createElement("p");
        p.className = "comment-body";
        p.textContent = c.body;
        li.appendChild(p);

        commentsList.appendChild(li);
      });
    }

    function startInlineEdit(li, c) {
      const bodyEl = li.querySelector(".comment-body");
      if (!bodyEl) return;
      const form = document.createElement("form");
      form.className = "comment-edit-form";
      const ta = document.createElement("textarea");
      ta.rows = 2;
      ta.value = c.body;
      form.appendChild(ta);

      const btns = document.createElement("div");
      btns.className = "comment-edit-btns";
      const saveB = document.createElement("button");
      saveB.type = "submit";
      saveB.className = "pill-btn primary sm";
      saveB.textContent = "저장";
      const cancelB = document.createElement("button");
      cancelB.type = "button";
      cancelB.className = "pill-btn glass sm";
      cancelB.textContent = "취소";
      cancelB.addEventListener("click", renderComments);
      btns.appendChild(saveB);
      btns.appendChild(cancelB);
      form.appendChild(btns);

      form.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        const nextBody = ta.value.trim();
        if (!nextBody) return;
        const prevBody = c.body;
        c.body = nextBody;
        c._pending = true;
        renderComments();
        try {
          const updated = await window.VP_API.updateComment(currentMediaId, c.id, nextBody, c.at_sec);
          c.body = updated.body;
          c._pending = false;
          renderComments();
        } catch (err) {
          c.body = prevBody;
          c._pending = false;
          renderComments();
          if (typeof hooks.onToast === "function") hooks.onToast("댓글 수정 실패: " + err.message);
        }
      });

      bodyEl.replaceWith(form);
      ta.focus();
    }

    async function deleteCommentOptimistic(c) {
      const prev = comments.slice();
      comments = comments.filter(function (x) { return x.id !== c.id; });
      renderComments();
      try {
        await window.VP_API.deleteComment(currentMediaId, c.id);
      } catch (err) {
        comments = prev;
        renderComments();
        if (typeof hooks.onToast === "function") hooks.onToast("댓글 삭제 실패: " + err.message);
      }
    }

    function renderFrames() {
      framesList.textContent = "";
      framesEmpty.hidden = frames.length > 0;
      frames.forEach(function (f) {
        const card = document.createElement("div");
        card.className = "frame-card";

        const img = document.createElement("img");
        img.src = f.image_url;
        img.alt = f.kind === "contact_sheet" ? "컨택트 시트" : "추출 프레임";
        img.loading = "lazy";
        card.appendChild(img);

        const foot = document.createElement("div");
        foot.className = "frame-foot";
        const info = document.createElement("span");
        info.className = "frame-info";
        if (f.kind === "contact_sheet") {
          info.textContent = "컨택트 시트 (" + f.frame_count + "컷 · " + f.width + "×" + f.height + ")";
        } else {
          info.textContent = "프레임 " + fmtTime(f.at_sec || 0) + " · " + f.width + "×" + f.height;
        }
        foot.appendChild(info);

        const acts = document.createElement("div");
        acts.className = "frame-actions";
        const dl = document.createElement("a");
        dl.href = f.download_url;
        dl.className = "tray-action primary";
        dl.textContent = "다운로드";
        acts.appendChild(dl);

        const del = document.createElement("button");
        del.type = "button";
        del.className = "tray-action";
        del.textContent = "삭제";
        del.addEventListener("click", async function () {
          const prev = frames.slice();
          frames = frames.filter(function (x) { return x.id !== f.id; });
          renderFrames();
          try {
            await window.VP_API.deleteFrame(currentMediaId, f.id);
          } catch (err) {
            frames = prev;
            renderFrames();
            if (typeof hooks.onToast === "function") hooks.onToast("삭제 실패: " + err.message);
          }
        });
        acts.appendChild(del);
        foot.appendChild(acts);
        card.appendChild(foot);

        if (f.kind === "contact_sheet" && Array.isArray(f.timestamps) && f.timestamps.length > 0) {
          const tsRow = document.createElement("div");
          tsRow.className = "sheet-ts-row";
          f.timestamps.forEach(function (sec) {
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "ts-chip";
            btn.textContent = fmtTime(sec);
            btn.addEventListener("click", function () {
              seekTo(sec);
            });
            tsRow.appendChild(btn);
          });
          card.appendChild(tsRow);
        }
        framesList.appendChild(card);
      });
    }

    async function loadForMedia(mediaId) {
      currentMediaId = mediaId;
      comments = [];
      frames = [];
      renderComments();
      renderFrames();
      if (!mediaId || drawer.hidden) return;
      try {
        const [cRes, fRes] = await Promise.all([
          window.VP_API.listComments(mediaId),
          window.VP_API.listFrames(mediaId),
        ]);
        if (currentMediaId !== mediaId) return;
        comments = cRes.items || [];
        frames = fRes.items || [];
        renderComments();
        renderFrames();
      } catch (_err) {}
    }

    function close() {
      drawer.hidden = true;
      toggleBtn.setAttribute("aria-pressed", "false");
    }

    toggleBtn.addEventListener("click", function () {
      const opening = drawer.hidden;
      drawer.hidden = !opening;
      toggleBtn.setAttribute("aria-pressed", opening ? "true" : "false");
      if (opening && currentMediaId) {
        loadForMedia(currentMediaId);
      }
    });
    closeBtn.addEventListener("click", close);

    tabBtns.forEach(function (b) {
      b.addEventListener("click", function () {
        switchTab(b.dataset.extrasTab);
      });
    });

    commentForm.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      if (!currentMediaId) return;
      const body = commentInput.value.trim();
      if (!body) return;
      const atSec = commentAttachTime.checked ? Number((videoEl.currentTime || 0).toFixed(2)) : null;
      const tempId = "tmp_" + Date.now();
      const optimistic = { id: tempId, media_id: currentMediaId, body: body, at_sec: atSec, _pending: true };
      comments.push(optimistic);
      commentInput.value = "";
      renderComments();
      try {
        const created = await window.VP_API.createComment(currentMediaId, body, atSec);
        const idx = comments.findIndex(function (x) { return x.id === tempId; });
        if (idx >= 0) comments[idx] = created;
        renderComments();
      } catch (err) {
        comments = comments.filter(function (x) { return x.id !== tempId; });
        commentInput.value = body;
        renderComments();
        if (typeof hooks.onToast === "function") hooks.onToast("댓글 저장 실패: " + err.message);
      }
    });

    extractFrameBtn.addEventListener("click", async function () {
      if (!currentMediaId) return;
      extractFrameBtn.disabled = true;
      try {
        const created = await window.VP_API.extractFrame(currentMediaId, Number(videoEl.currentTime || 0));
        frames.unshift(created);
        renderFrames();
        if (typeof hooks.onToast === "function") hooks.onToast("암호화 프레임을 추출했어요.");
      } catch (err) {
        if (typeof hooks.onToast === "function") hooks.onToast("프레임 추출 실패: " + err.message);
      } finally {
        extractFrameBtn.disabled = false;
      }
    });

    contactSheetBtn.addEventListener("click", async function () {
      if (!currentMediaId) return;
      contactSheetBtn.disabled = true;
      try {
        const created = await window.VP_API.createContactSheet(currentMediaId, 12);
        frames.unshift(created);
        renderFrames();
        if (typeof hooks.onToast === "function") hooks.onToast("암호화 컨택트 시트(12컷)를 만들었어요.");
      } catch (err) {
        if (typeof hooks.onToast === "function") hooks.onToast("컨택트 시트 생성 실패: " + err.message);
      } finally {
        contactSheetBtn.disabled = false;
      }
    });

    return {
      setMedia: function (mediaId) {
        currentMediaId = mediaId;
        if (!drawer.hidden && mediaId) {
          loadForMedia(mediaId);
        }
      },
      close: close,
    };
  }

  window.VP_EXTRAS = { createExtrasDrawer: createExtrasDrawer };
})();
