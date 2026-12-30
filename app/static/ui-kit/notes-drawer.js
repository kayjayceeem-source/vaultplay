(function () {
  "use strict";

  var drawer = null;
  var backdrop = null;
  var home = null;
  var homeNext = null;
  var state = null;
  var notes = [];
  var seq = 0;

  function fmtSec(sec) {
    sec = Math.max(0, Number(sec) || 0);
    var m = Math.floor(sec / 60);
    var s = Math.floor(sec % 60);
    return m + ":" + (s < 10 ? "0" : "") + s;
  }

  function els() {
    drawer = document.getElementById("qlNotesDrawer");
    backdrop = document.getElementById("qlDrawerBackdrop");
    if (drawer && !home) {
      home = drawer.parentNode;
      homeNext = drawer.nextSibling;
    }
  }

  function render() {
    var list = document.getElementById("qlNotesList");
    var count = document.getElementById("qlNotesCount");
    count.textContent = notes.length ? notes.length + "개" : "";
    if (state && state.onCount) state.onCount(notes.length);
    list.textContent = "";
    if (!notes.length) {
      var empty = document.createElement("p");
      empty.className = "ql-info-muted";
      empty.textContent = "메모가 없습니다";
      list.appendChild(empty);
      return;
    }
    notes.forEach(function (n) {
      var card = document.createElement("div");
      card.className = "note-item";
      var top = document.createElement("div");
      top.className = "note-item-top";
      var jump = document.createElement("button");
      jump.type = "button";
      jump.className = "note-jump-btn";
      jump.textContent = "@ " + fmtSec(n.at_sec || 0);
      jump.addEventListener("click", function () {
        if (state && state.video) {
          try { state.video.currentTime = Number(n.at_sec || 0); } catch (_e) {}
        }
      });
      top.appendChild(jump);
      var del = document.createElement("button");
      del.type = "button";
      del.className = "uk-icon-btn uk-icon-btn-xs";
      del.title = "메모 삭제";
      del.setAttribute("aria-label", "메모 삭제");
      del.innerHTML = '<svg><use href="#i-x"/></svg>';
      del.addEventListener("click", function () {
        if (!state) return;
        var mediaId = state.mediaId;
        var prev = notes.slice();
        notes = notes.filter(function (x) { return x.id !== n.id; });
        render();
        window.VP_API.deleteComment(mediaId, n.id).catch(function () {
          if (!state || state.mediaId !== mediaId) return;
          notes = prev;
          render();
        });
      });
      top.appendChild(del);
      card.appendChild(top);
      var body = document.createElement("p");
      body.className = "note-body";
      body.textContent = n.body;
      card.appendChild(body);
      list.appendChild(card);
    });
  }

  function close() {
    if (!state) return;
    var prev = state;
    state = null;
    seq++;
    notes = [];
    drawer.hidden = true;
    backdrop.hidden = true;
    document.getElementById("qlNotesList").textContent = "";
    document.getElementById("qlNotesCount").textContent = "";
    document.getElementById("qlNoteInput").value = "";
    drawer.classList.remove("shorts-notes-drawer");
    if (home) {
      if (backdrop.parentNode !== home) home.insertBefore(backdrop, homeNext);
      if (drawer.parentNode !== home) home.insertBefore(drawer, homeNext);
    }
    if (prev.video && prev.wasPlaying) prev.video.play().catch(function () {});
    if (prev.onClose) prev.onClose();
  }

  function open(opts) {
    els();
    if (!drawer || !backdrop) return;
    if (state) close();
    var host = opts.host;
    host.appendChild(backdrop);
    host.appendChild(drawer);
    drawer.classList.add("shorts-notes-drawer");
    var video = opts.video;
    state = {
      mediaId: String(opts.mediaId),
      video: video,
      wasPlaying: !!video && !video.paused,
      onCount: opts.onCount,
      onClose: opts.onClose
    };
    if (video && !video.paused) video.pause();
    backdrop.hidden = false;
    drawer.hidden = false;
    document.getElementById("qlNoteAtBadge").textContent = "@ " + fmtSec(video ? video.currentTime : 0);
    document.getElementById("qlNoteInput").value = "";
    notes = [];
    render();
    var mySeq = ++seq;
    var mediaId = state.mediaId;
    window.VP_API.listComments(mediaId).then(function (res) {
      if (!state || mySeq !== seq || state.mediaId !== mediaId) return;
      notes = (res && res.items) || [];
      render();
    }).catch(function () {});
  }

  function isOpen() {
    return !!state;
  }

  function submit(ev) {
    if (!state) return;
    ev.preventDefault();
    ev.stopImmediatePropagation();
    var input = document.getElementById("qlNoteInput");
    var text = (input.value || "").trim();
    if (!text) return;
    var mediaId = state.mediaId;
    var atSec = Number(((state.video && state.video.currentTime) || 0).toFixed(2));
    var tempId = "opt-" + Date.now();
    var prev = notes.slice();
    notes.unshift({ id: tempId, body: text, at_sec: atSec });
    input.value = "";
    render();
    window.VP_API.createComment(mediaId, text, atSec).then(function (saved) {
      if (!state || state.mediaId !== mediaId) return;
      notes = notes.map(function (x) { return x.id === tempId ? saved : x; });
      render();
    }).catch(function () {
      if (!state || state.mediaId !== mediaId) return;
      notes = prev;
      input.value = text;
      render();
    });
  }

  function bind() {
    els();
    var form = document.getElementById("qlNoteForm");
    if (form) form.addEventListener("submit", submit, true);
    if (backdrop) {
      backdrop.addEventListener("click", function () {
        if (state) close();
      }, true);
    }
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && state) {
        ev.preventDefault();
        ev.stopPropagation();
        close();
      }
    }, true);
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bind);
  else bind();

  window.VP_NOTES = {
    open: open,
    close: close,
    isOpen: isOpen,
    count: function (mediaId, cb) {
      window.VP_API.listComments(mediaId).then(function (res) {
        cb(((res && res.items) || []).length);
      }).catch(function () {});
    }
  };
})();
