/* KeepPlay v1.1.0 — Lazy-Loaded Editing Studio (Option A 2-Track Timeline + Inline Stage Waveform Editor) */
(function () {
  "use strict";

  var MAX_UNDO = 40;
  var SPEEDS = [0.5, 0.75, 1, 1.25, 1.5, 2];

  var containerEl = null;
  var hooks = null;
  var currentUserId = null;

  var project = defaultProject();
  var selected = { track: "video", uid: null }; // track: "video" | "audio"
  var playheadSec = 0;
  var isPlaying = false;
  var undoStack = [];
  var redoStack = [];
  var dragState = null;
  var saveTimer = null;
  var activePopover = null;
  var activeModal = null;
  var activeWaveSurfer = null;
  var stageMode = "video"; // "video" | "audio" — which editor the main Stage shows
  var ytState = { open: false, kind: "audio", url: "", busy: false, status: "", error: false };
  var keyHandlerBound = false;
  var activeProjectId = null; // server studio_projects.id this editor is auto-saving into
  var saveSeq = 0; // invalidates debounced saves scheduled before a project switch
  var projectsOpen = false;
  var pendingSnapshot = null; // export snapshot requested from the 작업 tab before mount

  function defaultProject() {
    return {
      title: "새 편집 프로젝트",
      aspectRatio: "16:9",
      fillMode: "blur",
      bgmDucking: false,
      originalVolume: 1.0,
      bgmVolume: 0.8,
      clips: [],
      audioClips: [],
    };
  }

  function cloneProject(p) {
    return JSON.parse(JSON.stringify(p));
  }

  function fmtTime(sec) {
    var s = Math.max(0, Number(sec) || 0);
    var m = Math.floor(s / 60);
    var r = Math.floor(s % 60);
    return m + ":" + (r < 10 ? "0" + r : String(r));
  }

  function fmtSec1(sec) {
    return (Math.max(0, Number(sec) || 0)).toFixed(1) + "초";
  }

  function normalizeCutRanges(c) {
    if (!c || c.is_photo || !Array.isArray(c.cut_ranges) || !c.cut_ranges.length) return [];
    var inS = Math.max(0, Number(c.in_sec) || 0);
    var outS = Math.max(inS + 0.1, Number(c.out_sec) || Number(c.duration_sec) || 1);
    var valid = [];
    for (var i = 0; i < c.cut_ranges.length; i++) {
      var r = c.cut_ranges[i];
      if (!r) continue;
      var s = Math.max(inS, Math.min(outS, Number(r.start)));
      var e = Math.max(inS, Math.min(outS, Number(r.end)));
      if (isFinite(s) && isFinite(e) && e - s >= 0.05) {
        valid.push({ start: Number(s.toFixed(3)), end: Number(e.toFixed(3)) });
      }
    }
    valid.sort(function (a, b) { return a.start - b.start || a.end - b.end; });
    var merged = [];
    for (var j = 0; j < valid.length; j++) {
      var cur = valid[j];
      if (merged.length && cur.start <= merged[merged.length - 1].end + 0.02) {
        merged[merged.length - 1].end = Math.max(merged[merged.length - 1].end, cur.end);
      } else {
        merged.push({ start: cur.start, end: cur.end });
      }
    }
    return merged;
  }

  function keptSegments(c) {
    if (!c || c.is_photo) return [];
    var inS = Math.max(0, Number(c.in_sec) || 0);
    var outS = Math.max(inS + 0.1, Number(c.out_sec) || Number(c.duration_sec) || 1);
    var cuts = normalizeCutRanges(c);
    if (!cuts.length) return [{ start: inS, end: outS }];
    var segs = [];
    var cursor = inS;
    for (var i = 0; i < cuts.length; i++) {
      if (cuts[i].start - cursor >= 0.02) {
        segs.push({ start: cursor, end: cuts[i].start });
      }
      cursor = Math.max(cursor, cuts[i].end);
    }
    if (outS - cursor >= 0.02) {
      segs.push({ start: cursor, end: outS });
    }
    return segs;
  }

  function cutTotalDuration(c) {
    var cuts = normalizeCutRanges(c);
    var sum = 0;
    for (var i = 0; i < cuts.length; i++) sum += (cuts[i].end - cuts[i].start);
    return sum;
  }

  function findCutAt(c, srcSec) {
    var cuts = normalizeCutRanges(c);
    for (var i = 0; i < cuts.length; i++) {
      if (srcSec >= cuts[i].start - 0.02 && srcSec < cuts[i].end - 0.01) {
        return cuts[i];
      }
    }
    return null;
  }

  function sourceToEffectiveTime(c, srcSec) {
    if (!c || c.is_photo) return 0;
    var segs = keptSegments(c);
    var speed = Math.max(0.5, Number(c.speed) || 1);
    var acc = 0;
    for (var i = 0; i < segs.length; i++) {
      if (srcSec <= segs[i].start) break;
      if (srcSec >= segs[i].end) {
        acc += (segs[i].end - segs[i].start);
      } else {
        acc += (srcSec - segs[i].start);
        break;
      }
    }
    return acc / speed;
  }

  function effectiveToSourceTime(c, effSec) {
    if (!c || c.is_photo) return 0;
    var segs = keptSegments(c);
    if (!segs.length) return Number(c.in_sec) || 0;
    var speed = Math.max(0.5, Number(c.speed) || 1);
    var rem = Math.max(0, effSec * speed);
    for (var i = 0; i < segs.length; i++) {
      var len = segs[i].end - segs[i].start;
      if (rem <= len || i === segs.length - 1) {
        return Math.min(segs[i].end, segs[i].start + rem);
      }
      rem -= len;
    }
    return segs[segs.length - 1].end;
  }

  function addMiddleCutRange(c, preferredSrcSec) {
    if (!c || c.is_photo) return false;
    var existing = normalizeCutRanges(c);
    if (existing.length >= 50) {
      toast("클립당 중간 잘라내기는 최대 50개까지 추가할 수 있습니다", true);
      return false;
    }
    var segs = keptSegments(c);
    if (!segs.length) {
      toast("더 이상 잘라낼 구간이 없습니다", true);
      return false;
    }
    // Prefer the kept segment containing the playhead if wide enough, else longest kept segment.
    var target = null;
    if (typeof preferredSrcSec === "number" && isFinite(preferredSrcSec)) {
      for (var i = 0; i < segs.length; i++) {
        if (preferredSrcSec >= segs[i].start && preferredSrcSec <= segs[i].end && (segs[i].end - segs[i].start) >= 0.4) {
          target = segs[i];
          break;
        }
      }
    }
    if (!target) {
      target = segs[0];
      for (var j = 1; j < segs.length; j++) {
        if ((segs[j].end - segs[j].start) > (target.end - target.start)) target = segs[j];
      }
    }
    var segLen = target.end - target.start;
    if (segLen < 0.35) {
      toast("남은 구간이 너무 짧아 중간을 잘라낼 수 없습니다", true);
      return false;
    }
    var cutLen = Math.max(0.2, Math.min(segLen * 0.36, segLen - 0.25));
    var center = (typeof preferredSrcSec === "number" && preferredSrcSec > target.start + 0.1 && preferredSrcSec < target.end - 0.1)
      ? preferredSrcSec
      : (target.start + segLen / 2);
    var s = Math.max(target.start + 0.1, center - cutLen / 2);
    var e = Math.min(target.end - 0.1, s + cutLen);
    if (e - s < 0.15) {
      s = target.start + segLen * 0.3;
      e = target.start + segLen * 0.7;
    }
    pushUndo();
    var next = existing.concat([{ start: Number(s.toFixed(2)), end: Number(e.toFixed(2)) }]);
    c.cut_ranges = next;
    c.cut_ranges = normalizeCutRanges(c);
    persistDraft();
    return true;
  }

  function clipDuration(c) {
    if (!c) return 0;
    if (c.is_photo) return Math.max(1, Math.min(30, Number(c.photo_duration) || 3));
    var segs = keptSegments(c);
    var raw = 0;
    for (var i = 0; i < segs.length; i++) raw += (segs[i].end - segs[i].start);
    raw = Math.max(0.05, raw);
    return raw / Math.max(0.5, Number(c.speed) || 1);
  }

  function audioClipDuration(a) {
    if (!a) return 0;
    return Math.max(0.1, (Number(a.out_sec) || Number(a.duration_sec) || 1) - (Number(a.in_sec) || 0));
  }

  function totalTimelineDuration() {
    var total = 0;
    for (var i = 0; i < project.clips.length; i++) {
      var d = clipDuration(project.clips[i]);
      total += d;
      if (i > 0) {
        var prev = project.clips[i - 1];
        if (prev.transition && prev.transition !== "cut") {
          var td = Math.min(Number(prev.transition_duration) || 0.6, clipDuration(prev) / 2, d / 2);
          total = Math.max(0.1, total - td);
        }
      }
    }
    return total;
  }

  function draftStorageKey() {
    return currentUserId !== null ? ("kp_studio_draft:" + String(currentUserId)) : null;
  }

  function normalizeProject(parsed) {
    var merged = Object.assign(defaultProject(), parsed || {});
    if (!Array.isArray(merged.clips)) merged.clips = [];
    if (!Array.isArray(merged.audioClips)) merged.audioClips = [];
    merged.clips.forEach(function (c) {
      if (c && !Array.isArray(c.cut_ranges)) c.cut_ranges = [];
    });
    delete merged._projectId;
    return merged;
  }

  function readLocalDraft() {
    var key = draftStorageKey();
    if (!key) return null;
    try {
      var raw = localStorage.getItem(key);
      if (!raw) return null;
      var parsed = JSON.parse(raw);
      return (parsed && typeof parsed === "object") ? parsed : null;
    } catch (_err) {
      return null;
    }
  }

  function loadDraftForUser() {
    var parsed = readLocalDraft();
    activeProjectId = (parsed && typeof parsed._projectId === "string") ? parsed._projectId : null;
    return parsed ? normalizeProject(parsed) : defaultProject();
  }

  function writeLocalDraft() {
    var key = draftStorageKey();
    if (!key) return;
    try {
      var stored = cloneProject(project);
      if (activeProjectId) stored._projectId = activeProjectId;
      localStorage.setItem(key, JSON.stringify(stored));
    } catch (_err) {}
  }

  function serverSave() {
    if (currentUserId === null || !window.VP_API.saveStudioDraft) return Promise.resolve(null);
    return window.VP_API.saveStudioDraft(cloneProject(project)).then(function (res) {
      if (res && res.project_id && res.project_id !== activeProjectId) {
        activeProjectId = res.project_id;
        writeLocalDraft();
      }
      return res;
    });
  }

  // Save the current project to the server right now (before switching projects).
  function flushActiveNow() {
    saveSeq += 1;
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    if (currentUserId === null) return Promise.resolve(null);
    writeLocalDraft();
    return serverSave();
  }

  // Replace the editor contents with another project's state.
  function adoptProject(state, projectId) {
    saveSeq += 1;
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    project = normalizeProject(state);
    activeProjectId = projectId || null;
    undoStack = [];
    redoStack = [];
    selected = { track: "video", uid: null };
    stageMode = "video";
    playheadSec = 0;
    isPlaying = false;
    projectsOpen = false;
    closePopover();
    writeLocalDraft();
    ensureValidSelection();
    if (hooks && typeof hooks.onBadgeChange === "function") {
      hooks.onBadgeChange(project.clips.length + project.audioClips.length);
    }
    render();
  }

  function sessionIsCurrent(gen, uid) {
    if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return false;
    return currentUserId !== null && currentUserId === uid;
  }

  function startNewProject() {
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    // Always persist the current project first so it stays listed in 최근 프로젝트.
    flushActiveNow().then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.createStudioProject();
    }).then(function (created) {
      if (!created || !sessionIsCurrent(gen, uid)) return;
      adoptProject(created.state, created.id);
      toast("새 편집을 시작했습니다 · 이전 편집은 '최근 프로젝트'에 보관되어 있습니다");
    }).catch(function (err) {
      if (!sessionIsCurrent(gen, uid)) return;
      toast((err && err.message) || "새 편집을 시작하지 못했습니다", true);
    });
  }

  function switchToProject(projectId) {
    if (projectId === activeProjectId) {
      projectsOpen = false;
      render();
      return;
    }
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    flushActiveNow().then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.openStudioProject(projectId);
    }).then(function (opened) {
      if (!opened || !sessionIsCurrent(gen, uid)) return;
      adoptProject(opened.state, opened.id);
      toast("이전 편집을 불러왔습니다");
    }).catch(function (err) {
      if (!sessionIsCurrent(gen, uid)) return;
      toast((err && err.message) || "프로젝트를 불러오지 못했습니다", true);
    });
  }

  function fmtProjectTime(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    if (d.toDateString() === new Date().toDateString()) return "오늘 " + hh + ":" + mm;
    return (d.getMonth() + 1) + "월 " + d.getDate() + "일 " + hh + ":" + mm;
  }

  function toggleProjectsPanel() {
    projectsOpen = !projectsOpen;
    render();
    if (!projectsOpen) return;
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    // Make sure the latest edits of the current project are reflected in the list.
    flushActiveNow().catch(function () {}).then(function () {
      return window.VP_API.listStudioProjects();
    }).then(function (data) {
      if (!sessionIsCurrent(gen, uid) || !projectsOpen || !containerEl) return;
      fillProjectsPanel((data && data.items) || []);
    }).catch(function () {
      if (!sessionIsCurrent(gen, uid)) return;
      fillProjectsPanel([]);
    });
  }

  function fillProjectsPanel(items) {
    var list = containerEl && containerEl.querySelector("#stProjectsList");
    if (!list) return;
    list.textContent = "";
    if (!items.length) {
      var empty = document.createElement("div");
      empty.className = "st-projects-empty";
      empty.textContent = "아직 저장된 편집이 없습니다";
      list.appendChild(empty);
      return;
    }
    items.forEach(function (it) {
      var row = document.createElement("button");
      row.type = "button";
      row.className = "st-project-row" + (it.is_active ? " active" : "");
      row.setAttribute("data-project-id", it.id);
      var name = document.createElement("span");
      name.className = "st-project-name";
      name.textContent = it.title || "새 편집 프로젝트";
      var meta = document.createElement("span");
      meta.className = "st-project-meta";
      meta.textContent = "클립 " + (it.clip_count || 0) + "개 · " + fmtProjectTime(it.updated_at) + (it.is_active ? " · 지금 편집 중" : "");
      row.appendChild(name);
      row.appendChild(meta);
      row.addEventListener("click", function () { switchToProject(it.id); });
      list.appendChild(row);
    });
  }

  // Open an export snapshot (from 작업 > 다시 편집) as a NEW project.
  // The previously active project is saved first and stays in 최근 프로젝트.
  function restoreJobSnapshot(snapshot, skippedCount) {
    if (!snapshot || typeof snapshot !== "object") return Promise.resolve(false);
    if (!containerEl || currentUserId === null) {
      pendingSnapshot = { snapshot: snapshot, skipped: skippedCount || 0 };
      return Promise.resolve(false);
    }
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    return flushActiveNow().catch(function () { return null; }).then(function () {
      if (!sessionIsCurrent(gen, uid)) return null;
      return window.VP_API.createStudioProjectFromState(normalizeProject(snapshot));
    }).then(function (created) {
      if (!created || !sessionIsCurrent(gen, uid)) return false;
      adoptProject(created.state, created.id);
      var skipped = Number(skippedCount) || 0;
      if (skipped > 0) {
        toast("내보내기 당시 편집을 불러왔습니다 · 삭제된 항목 " + skipped + "개는 건너뛰었습니다");
      } else {
        toast("내보내기 당시 편집을 새 프로젝트로 불러왔습니다 · 이전 편집은 '최근 프로젝트'에 보관되어 있습니다");
      }
      return true;
    }).catch(function (err) {
      if (sessionIsCurrent(gen, uid)) toast((err && err.message) || "편집을 불러오지 못했습니다", true);
      return false;
    });
  }

  function persistDraft() {
    writeLocalDraft();
    if (hooks && typeof hooks.onBadgeChange === "function") {
      hooks.onBadgeChange(project.clips.length + project.audioClips.length);
    }
    // Debounced server-side auto-save into the active project
    if (saveTimer) clearTimeout(saveTimer);
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var seq = ++saveSeq;
    saveTimer = setTimeout(function () {
      if (seq !== saveSeq) return;
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== gen) return;
      if (currentUserId === null || !window.VP_API.saveStudioDraft) return;
      serverSave().catch(function () {});
    }, 800);
  }

  function pushUndo() {
    undoStack.push(cloneProject(project));
    if (undoStack.length > MAX_UNDO) undoStack.shift();
    redoStack = [];
  }

  function doUndo() {
    if (!undoStack.length) return;
    redoStack.push(cloneProject(project));
    project = undoStack.pop();
    ensureValidSelection();
    persistDraft();
    render();
    toast("이전 상태로 되돌렸습니다");
  }

  function doRedo() {
    if (!redoStack.length) return;
    undoStack.push(cloneProject(project));
    project = redoStack.pop();
    ensureValidSelection();
    persistDraft();
    render();
    toast("다시 실행했습니다");
  }

  function toast(msg, isErr) {
    if (hooks && typeof hooks.onToast === "function") hooks.onToast(msg, !!isErr);
  }

  function ensureValidSelection() {
    if (selected.track === "video") {
      if (!project.clips.some(function (c) { return c.uid === selected.uid; })) {
        selected.uid = project.clips.length ? project.clips[0].uid : null;
      }
    } else if (selected.track === "audio") {
      if (!project.audioClips.some(function (a) { return a.uid === selected.uid; })) {
        if (project.audioClips.length) {
          selected.uid = project.audioClips[0].uid;
        } else {
          selected.track = "video";
          selected.uid = project.clips.length ? project.clips[0].uid : null;
        }
      }
    }
  }

  function getSelectedVideoClip() {
    if (selected.track !== "video" || !selected.uid) return null;
    return project.clips.find(function (c) { return c.uid === selected.uid; }) || null;
  }

  function getSelectedAudioClip() {
    if (selected.track !== "audio" || !selected.uid) return null;
    return project.audioClips.find(function (a) { return a.uid === selected.uid; }) || null;
  }

  function makeVideoClip(it) {
    var mime = String(it.mime_type || "");
    var isPhoto = mime.indexOf("image/") === 0 || it.media_kind === "image";
    var dur = isPhoto ? 3.0 : (Number(it.duration_sec) || 5.0);
    return {
      uid: "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
      media_id: it.id,
      title: it.title || (isPhoto ? "사진" : "영상"),
      is_photo: isPhoto,
      duration_sec: dur,
      in_sec: 0,
      out_sec: dur,
      cut_ranges: [],
      photo_duration: 3.0,
      gentle_zoom: false,
      speed: 1.0,
      volume: 1.0,
      muted: false,
      transition: "cut",
      transition_duration: 0.6,
      subtitle: { text: "", position: "bottom", size: "medium" },
      thumb_url: it.thumb_url || ("/api/media/" + encodeURIComponent(it.id) + "/thumb"),
      stream_url: it.stream_url || ("/api/media/" + encodeURIComponent(it.id) + "/stream"),
      width: it.width || 0,
      height: it.height || 0,
    };
  }

  function makeAudioClip(it, rangeOverride) {
    var dur = Number(it.duration_sec) || 10.0;
    var inS = rangeOverride && typeof rangeOverride.in_sec === "number" ? rangeOverride.in_sec : 0;
    var outS = rangeOverride && typeof rangeOverride.out_sec === "number" ? rangeOverride.out_sec : dur;
    var fadeOut = rangeOverride && typeof rangeOverride.fade_out === "number" ? rangeOverride.fade_out : 1.0;
    return {
      uid: "ac_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7),
      media_id: it.id,
      title: it.title || "오디오",
      duration_sec: dur,
      in_sec: Math.max(0, inS),
      out_sec: Math.max(inS + 0.2, Math.min(dur, outS)),
      volume: 0.8,
      muted: false,
      fade_in: 0,
      fade_out: fadeOut,
      transition: "cut",
      transition_duration: 1.0,
      stream_url: it.stream_url || ("/api/media/" + encodeURIComponent(it.id) + "/stream"),
    };
  }

  function appendItems(items) {
    var valid = (items || []).filter(function (it) { return it && it.id && !it.deleted_at; });
    if (!valid.length) return;
    pushUndo();
    var vAdded = 0;
    var aAdded = 0;
    valid.forEach(function (it) {
      var mime = String(it.mime_type || "");
      var isAudio = mime.indexOf("audio/") === 0 || it.media_kind === "audio";
      if (isAudio) {
        var ac = makeAudioClip(it);
        project.audioClips.push(ac);
        aAdded += 1;
        if (!selected.uid) { selected.track = "audio"; selected.uid = ac.uid; }
      } else {
        var vc = makeVideoClip(it);
        project.clips.push(vc);
        vAdded += 1;
        selected.track = "video";
        selected.uid = vc.uid;
      }
    });
    persistDraft();
    render();
    var parts = [];
    if (vAdded > 0) parts.push("영상·사진 " + vAdded + "개");
    if (aAdded > 0) parts.push("오디오 " + aAdded + "개");
    toast(parts.join(" · ") + "를 편집실에 추가했습니다");
  }

  function splitSelectedClip() {
    var c = getSelectedVideoClip();
    if (!c) return;
    var idx = project.clips.findIndex(function (x) { return x.uid === c.uid; });
    if (idx < 0) return;

    if (c.is_photo) {
      var half = Math.max(1.0, Number((clipDuration(c) / 2).toFixed(1)));
      if (half < 1.0) { toast("사진 길이가 너무 짧아 나눌 수 없습니다", true); return; }
      pushUndo();
      c.photo_duration = half;
      var copyP = cloneProject(c);
      copyP.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
      project.clips.splice(idx + 1, 0, copyP);
      selected.uid = copyP.uid;
      persistDraft();
      render();
      toast("사진 클립을 둘로 나누었습니다");
      return;
    }

    // Compute split point from current video preview time or midpoint
    var vidEl = containerEl ? containerEl.querySelector("#stPreviewVideo") : null;
    var splitSrc = (c.in_sec + c.out_sec) / 2;
    if (vidEl && vidEl.currentTime > c.in_sec + 0.25 && vidEl.currentTime < c.out_sec - 0.25) {
      splitSrc = vidEl.currentTime;
    }
    if (splitSrc - c.in_sec < 0.2 || c.out_sec - splitSrc < 0.2) {
      toast("클립이 너무 짧아 나눌 수 없습니다", true);
      return;
    }
    var splitPt = Number(splitSrc.toFixed(2));
    var origCuts = normalizeCutRanges(c);
    var leftCuts = [];
    var rightCuts = [];
    for (var ci = 0; ci < origCuts.length; ci++) {
      var cr = origCuts[ci];
      if (cr.end <= splitPt) {
        leftCuts.push({ start: cr.start, end: cr.end });
      } else if (cr.start >= splitPt) {
        rightCuts.push({ start: cr.start, end: cr.end });
      } else {
        if (splitPt - cr.start >= 0.05) leftCuts.push({ start: cr.start, end: splitPt });
        if (cr.end - splitPt >= 0.05) rightCuts.push({ start: splitPt, end: cr.end });
      }
    }
    var leftTest = Object.assign({}, c, { out_sec: splitPt, cut_ranges: leftCuts });
    var rightTest = Object.assign({}, c, { in_sec: splitPt, cut_ranges: rightCuts });
    if (!keptSegments(leftTest).length || !keptSegments(rightTest).length) {
      toast("잘라낸 구간 안에서는 나눌 수 없습니다. 남는 구간으로 이동해 주세요", true);
      return;
    }
    pushUndo();
    var right = cloneProject(c);
    right.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
    c.out_sec = splitPt;
    c.cut_ranges = leftCuts;
    c.transition = "cut";
    right.in_sec = splitPt;
    right.cut_ranges = rightCuts;
    project.clips.splice(idx + 1, 0, right);
    selected.uid = right.uid;
    persistDraft();
    render();
    toast("클립을 현재 위치에서 나누었습니다 (가운데 클립을 선택해 삭제할 수 있습니다)");
  }

  function duplicateSelectedClip() {
    if (selected.track === "video") {
      var idx = project.clips.findIndex(function (x) { return x.uid === selected.uid; });
      if (idx < 0) return;
      pushUndo();
      var dup = cloneProject(project.clips[idx]);
      dup.uid = "vc_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
      project.clips.splice(idx + 1, 0, dup);
      selected.uid = dup.uid;
    } else {
      var aidx = project.audioClips.findIndex(function (x) { return x.uid === selected.uid; });
      if (aidx < 0) return;
      pushUndo();
      var adup = cloneProject(project.audioClips[aidx]);
      adup.uid = "ac_" + Date.now() + "_" + Math.random().toString(36).slice(2, 7);
      project.audioClips.splice(aidx + 1, 0, adup);
      selected.uid = adup.uid;
    }
    persistDraft();
    render();
  }

  function deleteSelectedClip() {
    if (selected.track === "video") {
      var idx = project.clips.findIndex(function (x) { return x.uid === selected.uid; });
      if (idx < 0) return;
      pushUndo();
      project.clips.splice(idx, 1);
    } else {
      var aidx = project.audioClips.findIndex(function (x) { return x.uid === selected.uid; });
      if (aidx < 0) return;
      pushUndo();
      project.audioClips.splice(aidx, 1);
    }
    ensureValidSelection();
    persistDraft();
    render();
  }

  function moveClip(track, idx, delta) {
    var arr = track === "video" ? project.clips : project.audioClips;
    var next = idx + delta;
    if (next < 0 || next >= arr.length) return;
    pushUndo();
    var item = arr.splice(idx, 1)[0];
    arr.splice(next, 0, item);
    persistDraft();
    render();
  }

  function closePopover() {
    if (activePopover) {
      activePopover.remove();
      activePopover = null;
    }
  }

  function closeModal() {
    if (activeWaveSurfer) {
      try { activeWaveSurfer.destroy(); } catch (_err) {}
      activeWaveSurfer = null;
    }
    if (activeModal) {
      activeModal.remove();
      activeModal = null;
    }
  }

  function transLabel(t) {
    if (t === "crossfade") return "부드럽게";
    if (t === "fade_black" || t === "fade") return "페이드";
    return "바로 전환";
  }

  function openTransitionPopover(anchorEl, track, clipIdx) {
    closePopover();
    var arr = track === "video" ? project.clips : project.audioClips;
    var clip = arr[clipIdx];
    if (!clip) return;

    var pop = document.createElement("div");
    pop.className = "st-trans-popover";
    pop.setAttribute("role", "dialog");
    pop.setAttribute("aria-label", "전환 효과 선택");

    var opts = track === "video"
      ? [
          { id: "cut", title: "바로 전환", sub: "끊김 없이 바로 다음으로" },
          { id: "crossfade", title: "부드럽게 이어짐", sub: "0.6초 동안 겹쳐서 전환" },
          { id: "fade_black", title: "서서히 페이드", sub: "어두워졌다가 다시 나타남" },
        ]
      : [
          { id: "cut", title: "바로 전환", sub: "곧바로 다음 곡으로" },
          { id: "crossfade", title: "부드럽게 이어짐", sub: "1.5초 동안 겹쳐서" },
          { id: "fade", title: "서서히 페이드", sub: "작아졌다가 다시 커져요" },
        ];

    opts.forEach(function (opt) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "st-trans-opt" + ((clip.transition || "cut") === opt.id ? " active" : "");
      var st = document.createElement("strong");
      st.textContent = opt.title;
      var sp = document.createElement("span");
      sp.textContent = opt.sub;
      btn.appendChild(st);
      btn.appendChild(sp);
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        pushUndo();
        clip.transition = opt.id;
        clip.transition_duration = opt.id === "cut" ? 0 : (track === "audio" ? 1.5 : 0.6);
        closePopover();
        persistDraft();
        render();
      });
      pop.appendChild(btn);
    });

    document.body.appendChild(pop);
    var rect = anchorEl.getBoundingClientRect();
    var popRect = pop.getBoundingClientRect();
    var left = Math.max(12, Math.min(window.innerWidth - popRect.width - 12, rect.left + rect.width / 2 - popRect.width / 2));
    var top = Math.max(12, rect.top - popRect.height - 10);
    pop.style.left = left + "px";
    pop.style.top = top + "px";
    activePopover = pop;
  }

  // ===== Library / YouTube Picker (adding media only; trimming happens inline on the Stage) =====
  function openMediaPickerModal(opts) {
    closeModal();
    closePopover();
    var mode = (opts && opts.mode) || "audio"; // "audio" | "video"
    var initialTab = (opts && opts.tab) || "library"; // "library" | "youtube"

    var backdrop = document.createElement("div");
    backdrop.className = "st-modal-backdrop";
    backdrop.setAttribute("data-st-modal", "picker");
    backdrop.addEventListener("pointerdown", function (ev) {
      if (ev.target === backdrop) closeModal();
    });

    var card = document.createElement("div");
    card.className = "st-modal-card";
    card.setAttribute("role", "dialog");
    card.setAttribute("aria-label", mode === "audio" ? "오디오 추가" : "영상·사진 추가");

    var head = document.createElement("div");
    head.className = "st-modal-head";
    var h3 = document.createElement("h3");
    h3.textContent = mode === "audio" ? "오디오 추가" : "영상 · 사진 추가";
    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "st-pill-btn small icon-only";
    closeBtn.textContent = "✕";
    closeBtn.setAttribute("aria-label", "닫기");
    closeBtn.addEventListener("click", closeModal);
    head.appendChild(h3);
    head.appendChild(closeBtn);
    card.appendChild(head);

    var tabs = document.createElement("div");
    tabs.className = "st-modal-tabs";
    var tabLib = document.createElement("button");
    tabLib.type = "button";
    tabLib.className = "st-modal-tab" + (initialTab === "library" ? " active" : "");
    tabLib.textContent = "보관함에서 고르기";
    var tabYt = document.createElement("button");
    tabYt.type = "button";
    tabYt.className = "st-modal-tab" + (initialTab === "youtube" ? " active" : "");
    tabYt.textContent = "유튜브 링크 붙여넣기";
    tabs.appendChild(tabLib);
    tabs.appendChild(tabYt);
    card.appendChild(tabs);

    var body = document.createElement("div");
    body.style.display = "flex";
    body.style.flexDirection = "column";
    body.style.gap = "12px";
    card.appendChild(body);

    var activeTab = initialTab;

    // Audio picked here lands on the track right away and opens in the inline Stage editor.
    function addPickedItem(item) {
      closeModal();
      if (mode === "audio") {
        addAudioClipAndEdit(item);
      } else {
        appendItems([item]);
        showVideoStage();
      }
    }

    function renderTabBody() {
      body.textContent = "";
      if (activeTab === "youtube") {
        var row = document.createElement("div");
        row.className = "st-yt-row";
        var urlIn = document.createElement("input");
        urlIn.type = "url";
        urlIn.className = "st-text-input";
        urlIn.id = "stYoutubeUrlInput";
        urlIn.placeholder = "https://youtu.be/... 또는 https://www.youtube.com/watch?v=...";
        urlIn.style.flex = "1";

        var kindSel = mode === "video" ? "video" : "audio";
        var goBtn = document.createElement("button");
        goBtn.type = "button";
        goBtn.className = "st-pill-btn primary";
        goBtn.textContent = "가져오기";

        var statusEl = document.createElement("div");
        statusEl.hidden = true;

        goBtn.addEventListener("click", function () {
          var u = urlIn.value.trim();
          if (!u) return;
          var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
          goBtn.disabled = true;
          goBtn.textContent = "받는 중...";
          statusEl.hidden = false;
          statusEl.className = "st-yt-status";
          statusEl.textContent = "유튜브에서 안전하게 내려받아 보관함에 저장하는 중...";
          window.VP_API.importStudioYoutube(u, kindSel).then(function (res) {
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
            var item = res && res.item;
            if (!item) throw new Error("가져온 항목 정보가 없습니다.");
            if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
            addPickedItem(item);
          }).catch(function (err) {
            if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
            statusEl.className = "st-yt-status error";
            statusEl.textContent = (err && err.message) || "유튜브 가져오기에 실패했습니다.";
          }).finally(function () {
            goBtn.disabled = false;
            goBtn.textContent = "가져오기";
          });
        });

        row.appendChild(urlIn);
        row.appendChild(goBtn);
        body.appendChild(row);
        body.appendChild(statusEl);
      } else {
        var list = document.createElement("div");
        list.className = "st-lib-picker-list";
        list.textContent = "보관함을 불러오는 중...";
        body.appendChild(list);

        var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
        window.VP_API.listMedia({ limit: 80 }).then(function (data) {
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          var items = (data && data.items) || [];
          var filtered = items.filter(function (it) {
            if (it.deleted_at) return false;
            var m = String(it.mime_type || "");
            var isA = m.indexOf("audio/") === 0 || it.media_kind === "audio";
            return mode === "audio" ? isA : !isA;
          });
          list.textContent = "";
          if (!filtered.length) {
            var em = document.createElement("div");
            em.style.padding = "16px";
            em.style.textAlign = "center";
            em.style.color = "var(--fg-muted)";
            em.textContent = mode === "audio" ? "보관함에 오디오 파일이 없습니다. 유튜브 링크 탭에서 바로 가져올 수 있어요." : "보관함에 영상·사진이 없습니다.";
            list.appendChild(em);
            return;
          }
          filtered.forEach(function (it) {
            var r = document.createElement("div");
            r.className = "st-lib-row";
            var left = document.createElement("div");
            left.className = "st-lib-row-left";
            if (mode !== "audio" && it.thumb_url) {
              var im = document.createElement("img");
              im.className = "st-lib-row-thumb";
              im.src = it.thumb_url;
              im.alt = "";
              left.appendChild(im);
            }
            var ti = document.createElement("span");
            ti.className = "st-lib-row-title";
            ti.textContent = it.title || "미디어";
            left.appendChild(ti);

            var right = document.createElement("span");
            right.className = "st-insp-sub";
            right.textContent = it.duration_sec ? fmtTime(it.duration_sec) : "사진";
            r.appendChild(left);
            r.appendChild(right);
            r.addEventListener("click", function () { addPickedItem(it); });
            list.appendChild(r);
          });
        }).catch(function () {
          list.textContent = "보관함 목록을 불러오지 못했습니다.";
        });
      }
    }

    tabLib.addEventListener("click", function () {
      activeTab = "library";
      tabLib.classList.add("active");
      tabYt.classList.remove("active");
      renderTabBody();
    });
    tabYt.addEventListener("click", function () {
      activeTab = "youtube";
      tabYt.classList.add("active");
      tabLib.classList.remove("active");
      renderTabBody();
    });

    renderTabBody();

    var hint = document.createElement("div");
    hint.className = "st-modal-hint";
    hint.textContent = "바깥 어두운 곳을 누르면 닫혀요";

    backdrop.appendChild(card);
    backdrop.appendChild(hint);
    document.body.appendChild(backdrop);
    activeModal = backdrop;
  }

  // ===== Inline Stage modes: Video Preview <-> Audio Waveform Editor =====
  function destroyWaveSurfer() {
    if (activeWaveSurfer) {
      try { activeWaveSurfer.destroy(); } catch (_err) {}
      activeWaveSurfer = null;
    }
  }

  function showVideoStage() {
    stageMode = "video";
  }

  function showAudioStage(clip) {
    if (!clip) return;
    selected.track = "audio";
    selected.uid = clip.uid;
    stageMode = "audio";
    render();
  }

  function addAudioClipAndEdit(item) {
    if (!item || !item.id) return;
    pushUndo();
    var ac = makeAudioClip(item, { fade_out: 1.5 });
    project.audioClips.push(ac);
    persistDraft();
    toast("오디오를 배경음악 트랙에 넣었습니다 · 위 파형에서 구간을 바로 다듬을 수 있어요");
    showAudioStage(ac);
  }

  function fmtClock(sec) {
    var s = Math.max(0, Number(sec) || 0);
    var m = Math.floor(s / 60);
    var r = s - m * 60;
    var whole = Math.floor(r);
    var tenth = Math.floor((r - whole) * 10 + 1e-6);
    return m + ":" + (whole < 10 ? "0" : "") + whole + "." + tenth;
  }

  // Apple-style switch used instead of native checkboxes in the inline editor.
  function makeSwitch(label, on, onToggle, id) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "st-switch" + (on ? " on" : "");
    btn.id = id;
    btn.setAttribute("role", "switch");
    btn.setAttribute("aria-checked", on ? "true" : "false");
    var txt = document.createElement("span");
    txt.className = "st-switch-label";
    txt.textContent = label;
    var track = document.createElement("span");
    track.className = "st-switch-track";
    track.setAttribute("aria-hidden", "true");
    var knob = document.createElement("span");
    knob.className = "st-switch-knob";
    track.appendChild(knob);
    btn.appendChild(txt);
    btn.appendChild(track);
    btn.addEventListener("click", function () { onToggle(!on); });
    return btn;
  }

  // Regions live in WaveSurfer's open shadow root; style the grab handles directly.
  function styleRegionHandles(region) {
    var el = region && region.element;
    if (!el) return;
    el.style.borderRadius = "12px";
    el.style.borderTop = "2px solid color-mix(in srgb, var(--theme) 70%, white)";
    el.style.borderBottom = "2px solid color-mix(in srgb, var(--theme) 70%, white)";
    var handles = el.querySelectorAll('[part*="region-handle"]');
    handles.forEach(function (h) {
      var isLeft = String(h.getAttribute("part")).indexOf("left") !== -1;
      h.style.width = "16px";
      h.style.height = "56px";
      h.style.top = "50%";
      h.style.marginTop = "-28px";
      h.style.borderRadius = "999px";
      h.style.background = "var(--theme)";
      h.style.border = "2px solid #ffffff";
      h.style.borderLeft = "2px solid #ffffff";
      h.style.borderRight = "2px solid #ffffff";
      h.style.boxShadow = "0 2px 8px rgba(15, 23, 42, 0.28)";
      h.style.boxSizing = "border-box";
      h.style.left = isLeft ? "2px" : "";
      h.style.right = isLeft ? "" : "2px";
      h.style.backgroundImage = "linear-gradient(#ffffff, #ffffff)";
      h.style.backgroundSize = "2px 18px";
      h.style.backgroundRepeat = "no-repeat";
      h.style.backgroundPosition = "center";
      h.style.cursor = "ew-resize";
    });
  }

  // Refresh timeline tile + inspector readouts while dragging, without rebuilding the Stage.
  function syncAudioTrimReadouts(clip) {
    if (!containerEl || !clip) return;
    var tile = containerEl.querySelector('[data-audio-uid="' + clip.uid + '"] .st-clip-dur');
    if (tile) {
      tile.textContent = fmtTime(clip.in_sec) + "~" + fmtTime(clip.out_sec) + " (" + fmtSec1(audioClipDuration(clip)) + ")";
    }
    var insp = containerEl.querySelector("#stAudioTrimValue");
    if (insp) insp.textContent = fmtClock(clip.in_sec) + " ~ " + fmtClock(clip.out_sec);
  }

  function buildInlineAudioStage(mon, clip) {
    mon.classList.add("audio-mode");
    var panel = document.createElement("div");
    panel.className = "st-inline-wave";
    panel.id = "stInlineWaveEditor";
    panel.setAttribute("data-stage-mode", "audio");

    var head = document.createElement("div");
    head.className = "st-inline-wave-head";
    var meta = document.createElement("div");
    meta.className = "st-inline-wave-meta";
    var kicker = document.createElement("div");
    kicker.className = "st-inline-wave-kicker";
    kicker.textContent = "배경음악 파형 편집";
    var title = document.createElement("div");
    title.className = "st-inline-wave-title";
    title.id = "stInlineWaveTitle";
    title.textContent = clip.title || "오디오";
    var sub = document.createElement("div");
    sub.className = "st-inline-wave-sub";
    sub.textContent = "양쪽 손잡이를 끌면 아래 타임라인에 바로 반영돼요 · 전체 " + fmtTime(clip.duration_sec);
    meta.appendChild(kicker);
    meta.appendChild(title);
    meta.appendChild(sub);

    var seg = document.createElement("div");
    seg.className = "st-stage-seg";
    seg.setAttribute("role", "tablist");
    var vidTab = document.createElement("button");
    vidTab.type = "button";
    vidTab.className = "st-stage-seg-btn";
    vidTab.id = "stStageVideoTab";
    vidTab.textContent = "영상 미리보기";
    vidTab.addEventListener("click", function () {
      showVideoStage();
      render();
    });
    var audTab = document.createElement("button");
    audTab.type = "button";
    audTab.className = "st-stage-seg-btn active";
    audTab.id = "stStageAudioTab";
    audTab.textContent = "오디오 파형";
    seg.appendChild(vidTab);
    seg.appendChild(audTab);
    head.appendChild(meta);
    head.appendChild(seg);
    panel.appendChild(head);

    var waveShell = document.createElement("div");
    waveShell.className = "st-inline-wave-shell";
    var wbox = document.createElement("div");
    wbox.className = "st-inline-wave-box";
    wbox.id = "stWaveSurferContainer";
    waveShell.appendChild(wbox);

    var dimL = document.createElement("div");
    dimL.className = "st-wave-dim left";
    var dimR = document.createElement("div");
    dimR.className = "st-wave-dim right";
    waveShell.appendChild(dimL);
    waveShell.appendChild(dimR);

    var badgeStart = document.createElement("span");
    badgeStart.className = "st-wave-badge start";
    badgeStart.id = "stWaveBadgeStart";
    var badgeEnd = document.createElement("span");
    badgeEnd.className = "st-wave-badge end";
    badgeEnd.id = "stWaveBadgeEnd";
    waveShell.appendChild(badgeStart);
    waveShell.appendChild(badgeEnd);
    panel.appendChild(waveShell);

    var ctrls = document.createElement("div");
    ctrls.className = "st-inline-wave-controls";
    var playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "st-play-circle st-inline-play";
    playBtn.id = "stInlineWavePlay";
    playBtn.textContent = "▶";
    playBtn.setAttribute("aria-label", "선택한 구간만 듣기");

    var badges = document.createElement("div");
    badges.className = "st-wave-time-badges";
    function makeTimeBadge(label, id) {
      var b = document.createElement("span");
      b.className = "st-wave-time-badge";
      var l = document.createElement("span");
      l.className = "st-wave-time-badge-label";
      l.textContent = label;
      var v = document.createElement("span");
      v.className = "st-wave-time-badge-value";
      v.id = id;
      b.appendChild(l);
      b.appendChild(v);
      return b;
    }
    badges.appendChild(makeTimeBadge("시작", "stWaveStartVal"));
    badges.appendChild(makeTimeBadge("끝", "stWaveEndVal"));
    badges.appendChild(makeTimeBadge("길이", "stWaveDurVal"));

    var switches = document.createElement("div");
    switches.className = "st-inline-wave-switches";
    switches.appendChild(makeSwitch("시작 페이드", (clip.fade_in || 0) > 0, function (on) {
      pushUndo();
      clip.fade_in = on ? 1.5 : 0;
      persistDraft();
      render();
    }, "stWaveFadeInToggle"));
    switches.appendChild(makeSwitch("끝부분 부드럽게 페이드", (clip.fade_out || 0) > 0, function (on) {
      pushUndo();
      clip.fade_out = on ? 1.5 : 0;
      persistDraft();
      render();
    }, "stWaveFadeOutToggle"));

    ctrls.appendChild(playBtn);
    ctrls.appendChild(badges);
    ctrls.appendChild(switches);
    panel.appendChild(ctrls);
    mon.appendChild(panel);

    var totalDur = Math.max(0.2, Number(clip.duration_sec) || 1);
    var gestureUndoPushed = false;

    function paintTrim() {
      var start = Math.max(0, Number(clip.in_sec) || 0);
      var end = Math.max(start + 0.2, Number(clip.out_sec) || totalDur);
      var dur = Math.max(0.2, totalDur);
      var lp = Math.max(0, Math.min(100, (start / dur) * 100));
      var rp = Math.max(0, Math.min(100, (end / dur) * 100));
      dimL.style.width = lp + "%";
      dimR.style.width = Math.max(0, 100 - rp) + "%";
      badgeStart.textContent = fmtClock(start);
      badgeEnd.textContent = fmtClock(end);
      badgeStart.style.left = "calc(" + lp + "% + 22px)";
      badgeEnd.style.left = "calc(" + rp + "% - 22px)";
      var sv = panel.querySelector("#stWaveStartVal");
      var ev = panel.querySelector("#stWaveEndVal");
      var dv = panel.querySelector("#stWaveDurVal");
      if (sv) sv.textContent = fmtClock(start);
      if (ev) ev.textContent = fmtClock(end);
      if (dv) dv.textContent = fmtSec1(end - start);
      syncAudioTrimReadouts(clip);
    }
    paintTrim();

    if (!window.WaveSurfer) {
      sub.textContent = "파형을 불러오지 못했습니다. 오른쪽 설정에서 구간을 조절할 수 있어요.";
      return;
    }
    try {
      var regionsPlugin = window.WaveSurfer.Regions ? window.WaveSurfer.Regions.create() : null;
      var wsInst = window.WaveSurfer.create({
        container: wbox,
        waveColor: "#94a3b8",
        progressColor: "#3b82f6",
        cursorColor: "#2563eb",
        barWidth: 3,
        barGap: 2,
        barRadius: 3,
        height: 148,
        normalize: true,
        url: clip.stream_url || ("/api/media/" + encodeURIComponent(clip.media_id) + "/stream"),
        plugins: regionsPlugin ? [regionsPlugin] : [],
      });
      activeWaveSurfer = wsInst;
      var activeRegion = null;

      wsInst.on("ready", function (dur) {
        if (activeWaveSurfer !== wsInst) return;
        if (dur > 0) {
          totalDur = dur;
          if (!clip.duration_sec || Math.abs(clip.duration_sec - dur) > 0.5) clip.duration_sec = dur;
          if (clip.out_sec > dur) clip.out_sec = dur;
          if (clip.out_sec <= clip.in_sec) clip.out_sec = dur;
        }
        if (regionsPlugin) {
          activeRegion = regionsPlugin.addRegion({
            start: Math.max(0, clip.in_sec || 0),
            end: Math.max((clip.in_sec || 0) + 0.2, clip.out_sec || totalDur),
            color: "rgba(59, 130, 246, 0.16)",
            drag: true,
            resize: true,
            minLength: 0.2,
          });
          styleRegionHandles(activeRegion);
          regionsPlugin.on("region-updated", function (reg) {
            if (!gestureUndoPushed) {
              pushUndo();
              gestureUndoPushed = true;
            }
            var start = Math.max(0, reg.start);
            var end = Math.min(totalDur, Math.max(start + 0.2, reg.end));
            clip.in_sec = Number(start.toFixed(2));
            clip.out_sec = Number(end.toFixed(2));
            paintTrim();
          });
        }
        paintTrim();
      });
      wsInst.on("play", function () { playBtn.textContent = "❚❚"; });
      wsInst.on("pause", function () { playBtn.textContent = "▶"; });
      wsInst.on("timeupdate", function (t) {
        if (t >= (clip.out_sec || totalDur) && wsInst.isPlaying()) wsInst.pause();
      });
      playBtn.addEventListener("click", function () {
        if (wsInst.isPlaying()) {
          wsInst.pause();
        } else if (activeRegion && typeof activeRegion.play === "function") {
          activeRegion.play();
        } else {
          wsInst.setTime(clip.in_sec || 0);
          wsInst.play();
        }
      });
      // One undo step per drag gesture; save the draft when the gesture ends.
      // Listen on window: a handle drag can be released outside the waveform shell.
      var endGesture = function () {
        if (gestureUndoPushed) {
          gestureUndoPushed = false;
          persistDraft();
        }
      };
      window.addEventListener("pointerup", endGesture);
      wsInst.on("destroy", function () {
        endGesture();
        window.removeEventListener("pointerup", endGesture);
      });
    } catch (_err) {
      sub.textContent = "파형 미리보기를 준비하지 못했습니다. 오른쪽 설정에서 구간을 조절할 수 있어요.";
    }
  }

  function buildStageModeSwitch() {
    var seg = document.createElement("div");
    seg.className = "st-stage-seg on-video";
    var vidTab = document.createElement("button");
    vidTab.type = "button";
    vidTab.className = "st-stage-seg-btn active";
    vidTab.id = "stStageVideoTab";
    vidTab.textContent = "영상 미리보기";
    seg.appendChild(vidTab);
    var audTab = document.createElement("button");
    audTab.type = "button";
    audTab.className = "st-stage-seg-btn";
    audTab.id = "stStageAudioTab";
    audTab.textContent = "오디오 파형";
    audTab.addEventListener("click", function () {
      var target = getSelectedAudioClip() || project.audioClips[0] || null;
      if (target) showAudioStage(target);
    });
    seg.appendChild(audTab);
    return seg;
  }

  // ===== Inline collapsible YouTube import bar (inside the timeline card) =====
  function buildYoutubeInlineBar() {
    var bar = document.createElement("div");
    bar.className = "st-yt-inline";
    bar.id = "stYoutubeInlineBar";

    var kindSeg = document.createElement("div");
    kindSeg.className = "st-stage-seg";
    [["audio", "오디오"], ["video", "영상"]].forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "st-stage-seg-btn" + (ytState.kind === pair[0] ? " active" : "");
      b.setAttribute("data-yt-kind", pair[0]);
      b.textContent = pair[1];
      b.addEventListener("click", function () {
        ytState.kind = pair[0];
        render();
        focusYoutubeInput();
      });
      kindSeg.appendChild(b);
    });

    var urlIn = document.createElement("input");
    urlIn.type = "url";
    urlIn.className = "st-text-input st-yt-inline-input";
    urlIn.id = "stYoutubeInlineInput";
    urlIn.placeholder = "유튜브 링크 붙여넣기 (https://youtu.be/...)";
    urlIn.value = ytState.url;
    urlIn.setAttribute("aria-label", "유튜브 링크");
    urlIn.addEventListener("input", function () { ytState.url = urlIn.value; });
    urlIn.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        goBtn.click();
      }
      if (ev.key === "Escape") {
        ev.stopPropagation();
        ytState.open = false;
        render();
      }
    });

    var goBtn = document.createElement("button");
    goBtn.type = "button";
    goBtn.className = "st-pill-btn primary small";
    goBtn.id = "stYoutubeInlineGo";
    goBtn.textContent = ytState.busy ? "받는 중..." : "가져오기";
    goBtn.disabled = ytState.busy;
    goBtn.addEventListener("click", function () { importYoutubeInline(); });

    var closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "st-pill-btn small icon-only";
    closeBtn.setAttribute("aria-label", "유튜브 가져오기 닫기");
    closeBtn.textContent = "✕";
    closeBtn.addEventListener("click", function () {
      ytState.open = false;
      render();
    });

    bar.appendChild(kindSeg);
    bar.appendChild(urlIn);
    bar.appendChild(goBtn);
    bar.appendChild(closeBtn);

    if (ytState.status) {
      var st = document.createElement("div");
      st.className = "st-yt-status" + (ytState.error ? " error" : "");
      st.id = "stYoutubeInlineStatus";
      st.textContent = ytState.status;
      bar.appendChild(st);
    }
    return bar;
  }

  function focusYoutubeInput() {
    var el = containerEl && containerEl.querySelector("#stYoutubeInlineInput");
    if (el) el.focus();
  }

  function importYoutubeInline() {
    var url = String(ytState.url || "").trim();
    if (!url || ytState.busy) return;
    var kind = ytState.kind === "video" ? "video" : "audio";
    var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    ytState.busy = true;
    ytState.error = false;
    ytState.status = "유튜브에서 안전하게 내려받아 보관함에 저장하는 중...";
    render();
    window.VP_API.importStudioYoutube(url, kind).then(function (res) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      var item = res && res.item;
      if (!item) throw new Error("가져온 항목 정보가 없습니다.");
      if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
      ytState.busy = false;
      ytState.url = "";
      ytState.status = "";
      ytState.open = false;
      if (kind === "audio") {
        addAudioClipAndEdit(item);
      } else {
        appendItems([item]);
        showVideoStage();
        render();
      }
    }).catch(function (err) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      ytState.busy = false;
      ytState.error = true;
      ytState.status = (err && err.message) || "유튜브 가져오기에 실패했습니다.";
      render();
    });
  }

  // ===== Export Modal =====
  function startExport(mode) {
    if (!project.clips.length) {
      toast("영상이나 사진을 1개 이상 추가해 주세요", true);
      return;
    }
    closeModal();
    closePopover();

    var payload = {
      title: (project.title || "편집실 프로젝트").trim() || "편집실 프로젝트",
      clips: project.clips.map(function (c) {
        return {
          media_id: c.media_id,
          in_sec: c.is_photo ? 0 : Number((c.in_sec || 0).toFixed(3)),
          out_sec: c.is_photo ? null : Number((c.out_sec || c.duration_sec || 1).toFixed(3)),
          speed: Number((c.speed || 1).toFixed(2)),
          volume: Number((c.volume !== undefined ? c.volume : 1).toFixed(2)),
          muted: !!c.muted,
          photo_duration: Number((c.photo_duration || 3).toFixed(2)),
          gentle_zoom: !!c.gentle_zoom,
          transition: c.transition || "cut",
          transition_duration: Number((c.transition_duration || 0).toFixed(2)),
          subtitle: c.subtitle && c.subtitle.text && c.subtitle.text.trim()
            ? {
                text: c.subtitle.text.trim().slice(0, 120),
                position: c.subtitle.position || "bottom",
                size: c.subtitle.size || "medium",
              }
            : null,
          cut_ranges: c.is_photo ? [] : normalizeCutRanges(c).map(function (r) {
            return { start: Number(r.start.toFixed(3)), end: Number(r.end.toFixed(3)) };
          }),
        };
      }),
      audio_clips: project.audioClips.map(function (a) {
        return {
          media_id: a.media_id,
          in_sec: Number((a.in_sec || 0).toFixed(3)),
          out_sec: Number((a.out_sec || a.duration_sec || 1).toFixed(3)),
          volume: Number((a.volume !== undefined ? a.volume : 0.8).toFixed(2)),
          muted: !!a.muted,
          fade_in: Number((a.fade_in || 0).toFixed(2)),
          fade_out: Number((a.fade_out || 0).toFixed(2)),
          transition: a.transition || "cut",
          transition_duration: Number((a.transition_duration || 0).toFixed(2)),
        };
      }),
      aspect_ratio: project.aspectRatio || "16:9",
      fill_mode: project.fillMode || "blur",
      bgm_ducking: !!project.bgmDucking,
      original_volume: Number((project.originalVolume !== undefined ? project.originalVolume : 1).toFixed(2)),
      bgm_volume: Number((project.bgmVolume !== undefined ? project.bgmVolume : 0.8).toFixed(2)),
      quality: "standard",
      mode: mode === "download" ? "download" : (mode === "preview" ? "preview" : "save"),
      // Exact editor state at export time, kept with the job for 작업 > 다시 편집.
      project_snapshot: cloneProject(project),
    };
    delete payload.project_snapshot._projectId;

    var backdrop = document.createElement("div");
    backdrop.className = "st-modal-backdrop";
    backdrop.setAttribute("data-st-modal", "export");
    var card = document.createElement("div");
    card.className = "st-modal-card";
    card.style.maxWidth = "460px";

    var h3 = document.createElement("h3");
    h3.style.margin = "0";
    h3.textContent = mode === "download" ? "MP4 파일 내보내기" : (mode === "preview" ? "편집 완료 · 미리보기 만드는 중" : "보관함에 저장하는 중");
    var statusTxt = document.createElement("div");
    statusTxt.className = "st-insp-sub";
    statusTxt.textContent = "FFmpeg로 영상과 오디오를 합치는 중입니다...";

    var pbar = document.createElement("div");
    pbar.className = "st-progress-bar";
    var pfill = document.createElement("div");
    pfill.className = "st-progress-fill";
    pfill.style.width = "10%";
    pbar.appendChild(pfill);

    var footer = document.createElement("div");
    footer.className = "st-modal-footer";
    footer.style.justifyContent = "flex-end";

    card.appendChild(h3);
    card.appendChild(statusTxt);
    card.appendChild(pbar);
    card.appendChild(footer);
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);
    activeModal = backdrop;

    var startGen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var currentJobId = null;
    var cancelRequested = false;
    var finished = false;

    var cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.id = "stExportCancelBtn";
    cancelBtn.className = "st-pill-btn danger";
    cancelBtn.textContent = "취소";
    cancelBtn.addEventListener("click", function () {
      cancelRequested = true;
      cancelBtn.disabled = true;
      cancelBtn.textContent = "취소하는 중...";
      if (currentJobId) window.VP_API.cancelStudioJob(currentJobId).catch(function () {});
    });
    footer.appendChild(cancelBtn);

    function showCanceled() {
      finished = true;
      h3.textContent = "내보내기를 취소했습니다";
      statusTxt.textContent = "편집 내용은 그대로 남아 있습니다. 언제든 다시 편집 완료를 누를 수 있습니다.";
      footer.textContent = "";
      var cb = document.createElement("button");
      cb.type = "button";
      cb.className = "st-pill-btn";
      cb.textContent = "닫기";
      cb.addEventListener("click", closeModal);
      footer.appendChild(cb);
      backdrop.addEventListener("pointerdown", function (ev) { if (ev.target === backdrop) closeModal(); });
    }

    function finishError(msg) {
      h3.textContent = "내보내기 실패";
      statusTxt.textContent = msg || "영상 합치기에 실패했습니다.";
      pfill.style.background = "var(--danger)";
      var cb = document.createElement("button");
      cb.type = "button";
      cb.className = "st-pill-btn";
      cb.textContent = "닫기";
      cb.addEventListener("click", closeModal);
      footer.textContent = "";
      footer.appendChild(cb);
      backdrop.addEventListener("pointerdown", function (ev) { if (ev.target === backdrop) closeModal(); });
    }

    // Make sure the active project row exists and is current before linking the export to it.
    flushActiveNow().catch(function () { return null; }).then(function () {
    if (cancelRequested) { showCanceled(); return null; }
    return window.VP_API.startStudioRender(payload);
    }).then(function (job) {
      if (!job) return;
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      var jobId = job && job.job_id;
      if (!jobId) throw new Error("작업 ID를 받지 못했습니다.");
      currentJobId = jobId;
      if (cancelRequested) window.VP_API.cancelStudioJob(jobId).catch(function () {});

      function poll() {
        if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
        window.VP_API.getStudioJob(jobId).then(function (st) {
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          pfill.style.width = Math.max(10, Math.min(100, Number(st.progress) || 10)) + "%";
          if (st.status === "canceled") {
            showCanceled();
          } else if (st.status === "done" && mode === "preview") {
            finished = true;
            closeModal();
            if (hooks && typeof hooks.onPreviewReady === "function") {
              hooks.onPreviewReady({
                jobId: jobId,
                title: st.title || payload.title,
                previewUrl: st.preview_url || ("/api/v1/studio/jobs/" + encodeURIComponent(jobId) + "/preview"),
                meta: st.preview_meta || {},
              });
            }
          } else if (st.status === "done") {
            finished = true;
            h3.textContent = mode === "download" ? "내보내기 완료!" : "보관함에 저장되었습니다!";
            if (st.result_media) {
              statusTxt.textContent = st.result_media.title + " · " + fmtTime(st.result_media.duration_sec) + " · " + st.result_media.width + "×" + st.result_media.height;
              if (hooks && typeof hooks.onMediaCreated === "function") hooks.onMediaCreated();
            } else {
              statusTxt.textContent = "완성된 MP4 파일을 바로 내려받을 수 있습니다.";
            }
            footer.textContent = "";
            if (st.download_url) {
              var dl = document.createElement("a");
              dl.className = "st-pill-btn primary";
              dl.href = st.download_url;
              dl.setAttribute("download", "");
              dl.textContent = "MP4 다운로드";
              footer.appendChild(dl);
            } else if (hooks && typeof hooks.onOpenLibrary === "function") {
              var goLib = document.createElement("button");
              goLib.type = "button";
              goLib.className = "st-pill-btn primary";
              goLib.textContent = "보관함에서 보기";
              goLib.addEventListener("click", function () {
                closeModal();
                hooks.onOpenLibrary();
              });
              footer.appendChild(goLib);
            }
            var okBtn = document.createElement("button");
            okBtn.type = "button";
            okBtn.className = "st-pill-btn";
            okBtn.textContent = "계속 편집";
            okBtn.addEventListener("click", closeModal);
            footer.appendChild(okBtn);
            backdrop.addEventListener("pointerdown", function (ev) { if (ev.target === backdrop) closeModal(); });
          } else if (st.status === "failed") {
            finished = true;
            finishError(st.error);
          } else {
            setTimeout(poll, 450);
          }
        }).catch(function (err) {
          // Stale poll errors from a previous session must not toast after logout.
          if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
          finishError(err && err.message);
        });
      }
      setTimeout(poll, 350);
    }).catch(function (err) {
      if (window.VP_API.getSessionGen && window.VP_API.getSessionGen() !== startGen) return;
      finishError(err && err.message);
    });
  }

  // ===== Main Render =====
  function render() {
    if (!containerEl) return;
    ensureValidSelection();
    // The Stage is rebuilt below, so release the previous waveform instance first.
    destroyWaveSurfer();
    containerEl.textContent = "";

    var totalDur = totalTimelineDuration();
    var selV = getSelectedVideoClip();
    var selA = getSelectedAudioClip();

    // 1. Top Bar
    var topbar = document.createElement("div");
    topbar.className = "st-topbar";

    var tLeft = document.createElement("div");
    tLeft.className = "st-topbar-left";
    var titleIn = document.createElement("input");
    titleIn.type = "text";
    titleIn.className = "st-title-input";
    titleIn.value = project.title || "새 편집 프로젝트";
    titleIn.setAttribute("aria-label", "프로젝트 이름");
    titleIn.addEventListener("input", function () {
      project.title = titleIn.value;
      persistDraft();
    });
    var autoPill = document.createElement("span");
    autoPill.className = "st-autosave-pill";
    autoPill.textContent = "✓ 자동 저장됨";
    tLeft.appendChild(titleIn);
    tLeft.appendChild(autoPill);

    // Seamless projects: no manual save button; switch or start fresh with big plain buttons.
    var recentWrap = document.createElement("div");
    recentWrap.className = "st-projects-wrap";
    var recentBtn = document.createElement("button");
    recentBtn.type = "button";
    recentBtn.id = "stRecentProjectsBtn";
    recentBtn.className = "st-pill-btn st-big-pill" + (projectsOpen ? " active" : "");
    recentBtn.textContent = "최근 프로젝트";
    recentBtn.setAttribute("aria-haspopup", "true");
    recentBtn.setAttribute("aria-expanded", projectsOpen ? "true" : "false");
    recentBtn.addEventListener("click", function (ev) {
      ev.stopPropagation();
      toggleProjectsPanel();
    });
    recentWrap.appendChild(recentBtn);
    if (projectsOpen) {
      var panel = document.createElement("div");
      panel.className = "st-projects-panel";
      panel.id = "stProjectsPanel";
      panel.addEventListener("click", function (ev) { ev.stopPropagation(); });
      var panelHead = document.createElement("div");
      panelHead.className = "st-projects-head";
      panelHead.textContent = "최근 프로젝트 · 누르면 그 편집으로 돌아갑니다";
      panel.appendChild(panelHead);
      var list = document.createElement("div");
      list.className = "st-projects-list";
      list.id = "stProjectsList";
      var loading = document.createElement("div");
      loading.className = "st-projects-empty";
      loading.textContent = "불러오는 중...";
      list.appendChild(loading);
      panel.appendChild(list);
      recentWrap.appendChild(panel);
    }
    tLeft.appendChild(recentWrap);

    var newBtn = document.createElement("button");
    newBtn.type = "button";
    newBtn.id = "stNewProjectBtn";
    newBtn.className = "st-pill-btn st-big-pill";
    newBtn.textContent = "+ 새 편집";
    newBtn.title = "지금 편집은 자동 저장되어 '최근 프로젝트'에 남습니다";
    newBtn.addEventListener("click", startNewProject);
    tLeft.appendChild(newBtn);

    var tRight = document.createElement("div");
    tRight.className = "st-topbar-right";

    var undoBtn = document.createElement("button");
    undoBtn.type = "button";
    undoBtn.className = "st-pill-btn icon-only";
    undoBtn.id = "stUndoBtn";
    undoBtn.title = "되돌리기 (Ctrl+Z)";
    undoBtn.textContent = "↶";
    undoBtn.disabled = undoStack.length === 0;
    undoBtn.addEventListener("click", doUndo);

    var redoBtn = document.createElement("button");
    redoBtn.type = "button";
    redoBtn.className = "st-pill-btn icon-only";
    redoBtn.id = "stRedoBtn";
    redoBtn.title = "다시 실행 (Ctrl+Shift+Z)";
    redoBtn.textContent = "↷";
    redoBtn.disabled = redoStack.length === 0;
    redoBtn.addEventListener("click", doRedo);

    var dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.className = "st-pill-btn";
    dlBtn.id = "stExportDownloadBtn";
    dlBtn.textContent = "다운로드";
    dlBtn.disabled = project.clips.length === 0;
    dlBtn.addEventListener("click", function () { startExport("download"); });

    var saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.className = "st-pill-btn primary";
    saveBtn.id = "stExportSaveBtn";
    saveBtn.textContent = "편집 완료";
    saveBtn.title = "완성본을 미리 보고, 마음에 들면 보관함에 저장합니다";
    saveBtn.disabled = project.clips.length === 0;
    saveBtn.addEventListener("click", function () { startExport("preview"); });

    tRight.appendChild(undoBtn);
    tRight.appendChild(redoBtn);
    tRight.appendChild(dlBtn);
    tRight.appendChild(saveBtn);
    topbar.appendChild(tLeft);
    topbar.appendChild(tRight);
    containerEl.appendChild(topbar);

    // 2. Main Upper Grid: Preview Monitor + Inspector
    var grid = document.createElement("div");
    grid.className = "st-main-grid";

    // Preview Monitor
    var mon = document.createElement("div");
    mon.className = "st-monitor-card";
    var stage = document.createElement("div");
    stage.className = "st-stage-wrap";

    var activeVisual = selV || project.clips[0] || null;
    var blurBg = document.createElement("div");
    blurBg.className = "st-stage-blur-bg" + (project.fillMode === "blur" && activeVisual && activeVisual.thumb_url ? " visible" : "");
    if (activeVisual && activeVisual.thumb_url) {
      blurBg.style.backgroundImage = 'url("' + activeVisual.thumb_url + '")';
    }
    stage.appendChild(blurBg);

    var previewVid = null;
    if (activeVisual) {
      var badge = document.createElement("div");
      badge.className = "st-clip-badge";
      var idxNum = project.clips.indexOf(activeVisual) + 1;
      badge.textContent = "클립 " + idxNum + " · " + activeVisual.title;
      stage.appendChild(badge);

      var frame = document.createElement("div");
      frame.className = "st-stage-frame" + (project.aspectRatio === "9:16" ? " ratio-9-16" : "");

      if (activeVisual.is_photo) {
        var img = document.createElement("img");
        img.className = "st-preview-photo";
        img.src = activeVisual.stream_url || activeVisual.thumb_url;
        img.alt = activeVisual.title;
        frame.appendChild(img);
      } else {
        previewVid = document.createElement("video");
        previewVid.id = "stPreviewVideo";
        previewVid.className = "st-preview-video";
        previewVid.src = activeVisual.stream_url;
        previewVid.playsInline = true;
        previewVid.preload = "metadata";
        previewVid.muted = !!activeVisual.muted;
        previewVid.volume = Math.max(0, Math.min(1, Number(activeVisual.volume !== undefined ? activeVisual.volume : 1)));
        previewVid.playbackRate = Number(activeVisual.speed) || 1;
        previewVid.addEventListener("loadedmetadata", function () {
          if (activeVisual.in_sec > 0) previewVid.currentTime = activeVisual.in_sec;
        });
        frame.appendChild(previewVid);
      }

      // Live 1-line subtitle preview
      if (activeVisual.subtitle && activeVisual.subtitle.text && activeVisual.subtitle.text.trim()) {
        var subOv = document.createElement("div");
        subOv.className = "st-subtitle-preview pos-" + (activeVisual.subtitle.position || "bottom") + " sz-" + (activeVisual.subtitle.size || "medium");
        subOv.textContent = activeVisual.subtitle.text.trim();
        frame.appendChild(subOv);
      }
      stage.appendChild(frame);
    } else {
      var emp = document.createElement("div");
      emp.className = "st-stage-empty";
      var ep = document.createElement("p");
      ep.textContent = "보관함에서 영상이나 사진을 선택해 편집실에 추가해 보세요";
      var ebtn = document.createElement("button");
      ebtn.type = "button";
      ebtn.className = "st-pill-btn primary";
      ebtn.textContent = "+ 보관함에서 가져오기";
      ebtn.addEventListener("click", function () { openMediaPickerModal({ mode: "video", tab: "library" }); });
      emp.appendChild(ep);
      emp.appendChild(ebtn);
      stage.appendChild(emp);
    }
    var audioStageClip = stageMode === "audio" ? getSelectedAudioClip() : null;
    if (audioStageClip) {
      buildInlineAudioStage(mon, audioStageClip);
    } else {
      stageMode = "video";
      if (project.audioClips.length) stage.appendChild(buildStageModeSwitch());
      mon.appendChild(stage);
    }

    // Transport bar
    var trans = document.createElement("div");
    trans.className = "st-transport";
    var playBtn = document.createElement("button");
    playBtn.type = "button";
    playBtn.className = "st-play-circle";
    playBtn.textContent = "▶";
    playBtn.setAttribute("aria-label", "재생 또는 일시정지");

    var timeLbl = document.createElement("span");
    timeLbl.className = "st-time-label";
    timeLbl.textContent = fmtTime(playheadSec) + " / " + fmtTime(totalDur);

    // ONE unified playback/scrub/cut bar (no duplicate side trim bar!)
    var scrubWrap = document.createElement("div");
    scrubWrap.className = "st-unified-scrub";
    scrubWrap.id = "stUnifiedScrub";
    scrubWrap.title = "클릭하거나 드래그해 재생 위치를 이동하세요";

    var scrubFill = document.createElement("div");
    scrubFill.className = "st-unified-fill";
    scrubWrap.appendChild(scrubFill);

    var scrubNeedle = document.createElement("div");
    scrubNeedle.className = "st-unified-needle";
    scrubWrap.appendChild(scrubNeedle);

    var activeCuts = (activeVisual && !activeVisual.is_photo) ? normalizeCutRanges(activeVisual) : [];
    var activeIn = (activeVisual && !activeVisual.is_photo) ? (Number(activeVisual.in_sec) || 0) : 0;
    var activeOut = (activeVisual && !activeVisual.is_photo) ? (Number(activeVisual.out_sec) || Number(activeVisual.duration_sec) || 1) : 1;
    var activeSpan = Math.max(0.1, activeOut - activeIn);

    // Render any middle cut-out zones directly on this single unified playback bar
    if (activeVisual && !activeVisual.is_photo && activeCuts.length) {
      activeCuts.forEach(function (cr, ci) {
        var zone = document.createElement("div");
        zone.className = "st-cut-zone";
        zone.setAttribute("data-cut-idx", String(ci));
        var lPct = Math.max(0, Math.min(100, ((cr.start - activeIn) / activeSpan) * 100));
        var wPct = Math.max(1.2, Math.min(100 - lPct, ((cr.end - cr.start) / activeSpan) * 100));
        zone.style.left = lPct.toFixed(2) + "%";
        zone.style.width = wPct.toFixed(2) + "%";
        zone.title = "잘라냄: " + fmtTime(cr.start) + " ~ " + fmtTime(cr.end);
        ["left", "right"].forEach(function (side) {
          var h = document.createElement("span");
          h.className = "st-cut-handle " + side;
          h.setAttribute("data-cut-handle", side);
          h.addEventListener("pointerdown", function (ev) {
            ev.stopPropagation();
            ev.preventDefault();
            pushUndo();
            var rect = scrubWrap.getBoundingClientRect();
            var minGap = 0.1;
            var prevEnd = ci > 0 ? activeCuts[ci - 1].end + 0.05 : activeIn;
            var nextStart = ci < activeCuts.length - 1 ? activeCuts[ci + 1].start - 0.05 : activeOut;
            function onMove(mv) {
              var frac = Math.max(0, Math.min(1, (mv.clientX - rect.left) / Math.max(1, rect.width)));
              var sec = Number((activeIn + frac * activeSpan).toFixed(2));
              if (side === "left") cr.start = Math.max(prevEnd, Math.min(cr.end - minGap, sec));
              else cr.end = Math.min(nextStart, Math.max(cr.start + minGap, sec));
              zone.style.left = (((cr.start - activeIn) / activeSpan) * 100).toFixed(2) + "%";
              zone.style.width = Math.max(1.2, (((cr.end - cr.start) / activeSpan) * 100)).toFixed(2) + "%";
              activeVisual.cut_ranges = activeCuts.slice();
              if (previewVid) previewVid.currentTime = side === "left" ? cr.start : cr.end;
            }
            function onUp() {
              window.removeEventListener("pointermove", onMove);
              window.removeEventListener("pointerup", onUp);
              activeVisual.cut_ranges = normalizeCutRanges(activeVisual);
              persistDraft();
              render();
            }
            window.addEventListener("pointermove", onMove);
            window.addEventListener("pointerup", onUp);
          });
          zone.appendChild(h);
        });
        scrubWrap.appendChild(zone);
      });
    }

    function syncUnifiedBar(srcSec) {
      var frac = Math.max(0, Math.min(1, ((srcSec || activeIn) - activeIn) / activeSpan));
      scrubFill.style.width = (frac * 100).toFixed(2) + "%";
      scrubNeedle.style.left = (frac * 100).toFixed(2) + "%";
    }
    syncUnifiedBar(activeIn);

    function scrubToClientX(clientX) {
      if (!activeVisual || activeVisual.is_photo || !previewVid) return;
      var rect = scrubWrap.getBoundingClientRect();
      var frac = Math.max(0, Math.min(1, (clientX - rect.left) / Math.max(1, rect.width)));
      var srcSec = activeIn + frac * activeSpan;
      previewVid.currentTime = srcSec;
      playheadSec = sourceToEffectiveTime(activeVisual, srcSec);
      timeLbl.textContent = fmtTime(playheadSec) + " / " + fmtTime(totalDur);
      syncUnifiedBar(srcSec);
    }

    scrubWrap.addEventListener("pointerdown", function (ev) {
      if (ev.target && ev.target.classList && ev.target.classList.contains("st-cut-handle")) return;
      ev.preventDefault();
      scrubToClientX(ev.clientX);
      function onMove(mv) { scrubToClientX(mv.clientX); }
      function onUp() {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
      }
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });

    if (previewVid) {
      playBtn.addEventListener("click", function () {
        if (previewVid.paused) {
          var segs = keptSegments(activeVisual);
          var firstStart = segs.length ? segs[0].start : activeVisual.in_sec;
          var lastEnd = segs.length ? segs[segs.length - 1].end : activeVisual.out_sec;
          if (previewVid.currentTime < firstStart || previewVid.currentTime >= lastEnd - 0.03) {
            previewVid.currentTime = firstStart;
          } else {
            var cutNow = findCutAt(activeVisual, previewVid.currentTime);
            if (cutNow) previewVid.currentTime = Math.min(lastEnd, cutNow.end);
          }
          previewVid.play().catch(function () {});
        } else {
          previewVid.pause();
        }
      });
      previewVid.addEventListener("play", function () { isPlaying = true; playBtn.textContent = "❚❚"; });
      previewVid.addEventListener("pause", function () { isPlaying = false; playBtn.textContent = "▶"; });
      previewVid.addEventListener("timeupdate", function () {
        var segs = keptSegments(activeVisual);
        var lastEnd = segs.length ? segs[segs.length - 1].end : activeVisual.out_sec;
        if (!previewVid.paused) {
          var hitCut = findCutAt(activeVisual, previewVid.currentTime);
          if (hitCut) {
            if (hitCut.end >= lastEnd - 0.02) {
              previewVid.currentTime = lastEnd;
              previewVid.pause();
            } else {
              previewVid.currentTime = hitCut.end;
            }
          } else if (previewVid.currentTime >= lastEnd) {
            previewVid.pause();
          }
        }
        playheadSec = sourceToEffectiveTime(activeVisual, previewVid.currentTime);
        timeLbl.textContent = fmtTime(playheadSec) + " / " + fmtTime(totalDur);
        syncUnifiedBar(previewVid.currentTime);
      });
    }

    var splitQuick = document.createElement("button");
    splitQuick.type = "button";
    splitQuick.className = "st-transport-pill primary";
    splitQuick.id = "stTransportSplitBtn";
    splitQuick.textContent = "✂ 나누기 (X)";
    splitQuick.title = "현재 위치에서 나누기 (X) · Space 재생/일시정지 · ←/→ 이동 · Delete 삭제";
    splitQuick.disabled = !activeVisual;
    splitQuick.addEventListener("click", splitSelectedClip);

    var addCutQuick = document.createElement("button");
    addCutQuick.type = "button";
    addCutQuick.className = "st-transport-pill";
    addCutQuick.id = "stAddCutBtn";
    addCutQuick.textContent = "중간 빼기";
    addCutQuick.title = "현재 재생 위치 주변 중간 구간만 잘라내기 (앞·뒤 자동 연결)";
    addCutQuick.disabled = !activeVisual || activeVisual.is_photo;
    addCutQuick.addEventListener("click", function () {
      if (!activeVisual || activeVisual.is_photo) return;
      var pref = previewVid ? previewVid.currentTime : undefined;
      if (addMiddleCutRange(activeVisual, pref)) render();
    });

    var muteQuick = document.createElement("button");
    muteQuick.type = "button";
    muteQuick.className = "st-transport-pill" + (activeVisual && activeVisual.muted ? " active" : "");
    muteQuick.textContent = activeVisual && activeVisual.muted ? "소리 꺼짐" : "소리 켜짐";
    muteQuick.disabled = !activeVisual || activeVisual.is_photo;
    muteQuick.addEventListener("click", function () {
      if (!activeVisual) return;
      pushUndo();
      activeVisual.muted = !activeVisual.muted;
      persistDraft();
      render();
    });

    trans.appendChild(playBtn);
    trans.appendChild(timeLbl);
    trans.appendChild(scrubWrap);
    trans.appendChild(splitQuick);
    trans.appendChild(addCutQuick);
    trans.appendChild(muteQuick);
    if (!audioStageClip) {
      mon.appendChild(trans);
      if (activeVisual && !activeVisual.is_photo && activeCuts.length) {
        var cutStrip = document.createElement("div");
        cutStrip.className = "st-cut-strip";
        cutStrip.id = "stCutList";
        activeCuts.forEach(function (cr, ci) {
          var chip = document.createElement("span");
          chip.className = "st-cut-chip";
          var lbl = document.createElement("span");
          lbl.className = "st-cut-chip-lbl";
          lbl.textContent = "제외 " + (ci + 1) + " · " + fmtTime(cr.start) + "–" + fmtTime(cr.end) + " (-" + fmtSec1(cr.end - cr.start) + ")";
          var rmBtn = document.createElement("button");
          rmBtn.type = "button";
          rmBtn.className = "st-cut-chip-del";
          rmBtn.setAttribute("data-cut-del", String(ci));
          rmBtn.title = "이 잘라내기 구간 해제";
          rmBtn.setAttribute("aria-label", "잘라내기 해제");
          rmBtn.textContent = "×";
          rmBtn.addEventListener("click", function (ev) {
            ev.stopPropagation();
            pushUndo();
            activeVisual.cut_ranges = activeCuts.filter(function (_x, idx) { return idx !== ci; });
            persistDraft();
            render();
          });
          chip.appendChild(lbl);
          chip.appendChild(rmBtn);
          cutStrip.appendChild(chip);
        });
        mon.appendChild(cutStrip);
      }
    }
    grid.appendChild(mon);

    // 3. Right Inspector Panel
    var insp = document.createElement("aside");
    insp.className = "st-inspector";
    insp.setAttribute("aria-label", "선택한 클립 설정");

    if (selV) {
      var vIdx = project.clips.indexOf(selV);
      var iHead = document.createElement("div");
      iHead.className = "st-insp-head";
      var iMeta = document.createElement("div");
      iMeta.style.minWidth = "0";
      var iSub = document.createElement("div");
      iSub.className = "st-insp-sub";
      iSub.textContent = selV.is_photo ? "선택한 사진" : "선택한 영상";
      var iTitle = document.createElement("div");
      iTitle.className = "st-insp-title";
      iTitle.textContent = selV.title;
      iMeta.appendChild(iSub);
      iMeta.appendChild(iTitle);
      iHead.appendChild(iMeta);
      insp.appendChild(iHead);

      // Quick clip action pills: Split, Duplicate, Move L/R, Delete
      var actRow = document.createElement("div");
      actRow.className = "st-seg-pills";
      var splitBtn = document.createElement("button");
      splitBtn.type = "button";
      splitBtn.className = "st-pill-btn small soft";
      splitBtn.id = "stSplitBtn";
      splitBtn.textContent = "✂ 나누기 (S)";
      splitBtn.title = "현재 재생 위치에서 클립을 둘로 나눕니다 (단축키 S)";
      splitBtn.addEventListener("click", splitSelectedClip);

      var dupBtn = document.createElement("button");
      dupBtn.type = "button";
      dupBtn.className = "st-pill-btn small";
      dupBtn.textContent = "복제";
      dupBtn.addEventListener("click", duplicateSelectedClip);

      var mvL = document.createElement("button");
      mvL.type = "button";
      mvL.className = "st-pill-btn small";
      mvL.textContent = "←";
      mvL.title = "왼쪽으로 이동";
      mvL.disabled = vIdx <= 0;
      mvL.addEventListener("click", function () { moveClip("video", vIdx, -1); });

      var mvR = document.createElement("button");
      mvR.type = "button";
      mvR.className = "st-pill-btn small";
      mvR.textContent = "→";
      mvR.title = "오른쪽으로 이동";
      mvR.disabled = vIdx >= project.clips.length - 1;
      mvR.addEventListener("click", function () { moveClip("video", vIdx, 1); });

      var delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "st-pill-btn small danger";
      delBtn.textContent = "삭제";
      delBtn.addEventListener("click", deleteSelectedClip);

      actRow.appendChild(dupBtn);
      actRow.appendChild(mvL);
      actRow.appendChild(mvR);
      actRow.appendChild(delBtn);
      insp.appendChild(actRow);

      if (selV.is_photo) {
        // Item 2: Photo duration & gentle zoom
        var pSec = document.createElement("div");
        pSec.className = "st-insp-section";
        var pRow = document.createElement("div");
        pRow.className = "st-insp-row";
        var pLbl = document.createElement("span");
        pLbl.className = "st-insp-label";
        pLbl.textContent = "사진 표시 시간";
        var pVal = document.createElement("span");
        pVal.className = "st-insp-val";
        pVal.textContent = fmtSec1(selV.photo_duration || 3);
        pRow.appendChild(pLbl);
        pRow.appendChild(pVal);
        var pSl = document.createElement("input");
        pSl.type = "range";
        pSl.className = "st-slider";
        pSl.min = "1";
        pSl.max = "30";
        pSl.step = "0.5";
        pSl.value = String(selV.photo_duration || 3);
        pSl.addEventListener("input", function () {
          selV.photo_duration = Number(pSl.value);
          pVal.textContent = fmtSec1(selV.photo_duration);
        });
        pSl.addEventListener("change", function () { persistDraft(); render(); });

        var zRow = document.createElement("label");
        zRow.className = "st-toggle-row";
        var zTxt = document.createElement("span");
        zTxt.textContent = "부드러운 줌 효과";
        var zChk = document.createElement("input");
        zChk.type = "checkbox";
        zChk.checked = !!selV.gentle_zoom;
        zChk.addEventListener("change", function () {
          pushUndo();
          selV.gentle_zoom = zChk.checked;
          persistDraft();
        });
        zRow.appendChild(zTxt);
        zRow.appendChild(zChk);
        pSec.appendChild(pRow);
        pSec.appendChild(pSl);
        pSec.appendChild(zRow);
        insp.appendChild(pSec);
      } else {
        // Clean clip duration summary (playback, split, and cut-out live on the ONE unified bar under the preview)
        var tSec = document.createElement("div");
        tSec.className = "st-insp-section";
        var cuts = normalizeCutRanges(selV);
        var cutDurTotal = cutTotalDuration(selV);
        var effDur = clipDuration(selV);
        var tRow = document.createElement("div");
        tRow.className = "st-insp-row";
        var tLbl = document.createElement("span");
        tLbl.className = "st-insp-label";
        tLbl.textContent = "클립 구간";
        var tVal = document.createElement("span");
        tVal.className = "st-insp-val";
        tVal.id = "stEffectiveDurLabel";
        tVal.textContent = fmtSec1(effDur) + " (" + fmtTime(selV.in_sec) + " ~ " + fmtTime(selV.out_sec) + ")" + (cuts.length ? (" · -" + fmtSec1(cutDurTotal)) : "");
        tRow.appendChild(tLbl);
        tRow.appendChild(tVal);
        tSec.appendChild(tRow);
        insp.appendChild(tSec);

        // Speed pills
        var spSec = document.createElement("div");
        spSec.className = "st-insp-section";
        var spRow = document.createElement("div");
        spRow.className = "st-insp-row";
        var spLbl = document.createElement("span");
        spLbl.className = "st-insp-label";
        spLbl.textContent = "배속";
        var spVal = document.createElement("span");
        spVal.className = "st-insp-val";
        spVal.textContent = (selV.speed || 1) + "x";
        spRow.appendChild(spLbl);
        spRow.appendChild(spVal);
        var spPills = document.createElement("div");
        spPills.className = "st-seg-pills";
        SPEEDS.forEach(function (sp) {
          var b = document.createElement("button");
          b.type = "button";
          b.className = "st-seg-pill" + (Number(selV.speed || 1) === sp ? " active" : "");
          b.textContent = sp + "x";
          b.addEventListener("click", function () {
            pushUndo();
            selV.speed = sp;
            persistDraft();
            render();
          });
          spPills.appendChild(b);
        });
        spSec.appendChild(spRow);
        spSec.appendChild(spPills);
        insp.appendChild(spSec);

        // Clip volume
        var vSec = document.createElement("div");
        vSec.className = "st-insp-section";
        var vRow = document.createElement("div");
        vRow.className = "st-insp-row";
        var vLbl = document.createElement("span");
        vLbl.className = "st-insp-label";
        vLbl.textContent = "원본 소리";
        var vVal = document.createElement("span");
        vVal.className = "st-insp-val";
        vVal.textContent = selV.muted ? "음소거" : Math.round((selV.volume !== undefined ? selV.volume : 1) * 100) + "%";
        vRow.appendChild(vLbl);
        vRow.appendChild(vVal);
        var vSl = document.createElement("input");
        vSl.type = "range";
        vSl.className = "st-slider";
        vSl.min = "0";
        vSl.max = "200";
        vSl.value = String(Math.round((selV.volume !== undefined ? selV.volume : 1) * 100));
        vSl.addEventListener("input", function () {
          selV.volume = Number(vSl.value) / 100;
          selV.muted = selV.volume === 0;
          vVal.textContent = selV.muted ? "음소거" : Math.round(selV.volume * 100) + "%";
        });
        vSl.addEventListener("change", function () { persistDraft(); });
        vSec.appendChild(vRow);
        vSec.appendChild(vSl);
        insp.appendChild(vSec);
      }

      // Item 3: Simple 1-line Title / Subtitle overlay
      var subSec = document.createElement("div");
      subSec.className = "st-insp-section";
      var subLbl = document.createElement("span");
      subLbl.className = "st-insp-label";
      subLbl.textContent = "한 줄 자막 · 제목";
      if (!selV.subtitle) selV.subtitle = { text: "", position: "bottom", size: "medium" };
      var subIn = document.createElement("input");
      subIn.type = "text";
      subIn.className = "st-text-input";
      subIn.id = "stSubtitleInput";
      subIn.maxLength = 120;
      subIn.placeholder = "예: 2026년 가족 여행";
      subIn.value = selV.subtitle.text || "";
      subIn.addEventListener("input", function () {
        selV.subtitle.text = subIn.value;
        persistDraft();
        // Update live preview overlay without full re-render
        var ov = containerEl.querySelector(".st-subtitle-preview");
        var frameEl = containerEl.querySelector(".st-stage-frame");
        if (selV.subtitle.text.trim()) {
          if (!ov && frameEl) {
            ov = document.createElement("div");
            frameEl.appendChild(ov);
          }
          if (ov) {
            ov.className = "st-subtitle-preview pos-" + (selV.subtitle.position || "bottom") + " sz-" + (selV.subtitle.size || "medium");
            ov.textContent = selV.subtitle.text.trim();
          }
        } else if (ov) {
          ov.remove();
        }
      });

      var posPills = document.createElement("div");
      posPills.className = "st-seg-pills";
      [["top", "위"], ["center", "가운데"], ["bottom", "아래"]].forEach(function (pair) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "st-seg-pill" + ((selV.subtitle.position || "bottom") === pair[0] ? " active" : "");
        b.textContent = pair[1];
        b.addEventListener("click", function () {
          selV.subtitle.position = pair[0];
          persistDraft();
          render();
        });
        posPills.appendChild(b);
      });

      var szPills = document.createElement("div");
      szPills.className = "st-seg-pills";
      [["small", "작게"], ["medium", "보통"], ["large", "크게"]].forEach(function (pair) {
        var b = document.createElement("button");
        b.type = "button";
        b.className = "st-seg-pill" + ((selV.subtitle.size || "medium") === pair[0] ? " active" : "");
        b.textContent = pair[1];
        b.addEventListener("click", function () {
          selV.subtitle.size = pair[0];
          persistDraft();
          render();
        });
        szPills.appendChild(b);
      });

      subSec.appendChild(subLbl);
      subSec.appendChild(subIn);
      subSec.appendChild(posPills);
      subSec.appendChild(szPills);
      insp.appendChild(subSec);

    } else if (selA) {
      var aIdx = project.audioClips.indexOf(selA);
      var aHead = document.createElement("div");
      aHead.className = "st-insp-head";
      var aMeta = document.createElement("div");
      var aSub = document.createElement("div");
      aSub.className = "st-insp-sub";
      aSub.textContent = "선택한 배경음악";
      var aTitle = document.createElement("div");
      aTitle.className = "st-insp-title";
      aTitle.textContent = selA.title;
      aMeta.appendChild(aSub);
      aMeta.appendChild(aTitle);
      aHead.appendChild(aMeta);
      insp.appendChild(aHead);

      var aActs = document.createElement("div");
      aActs.className = "st-seg-pills";
      var waveBtn = document.createElement("button");
      waveBtn.type = "button";
      waveBtn.className = "st-pill-btn small soft";
      waveBtn.id = "stAudioWaveformBtn";
      waveBtn.textContent = "파형으로 자르기";
      waveBtn.addEventListener("click", function () {
        showAudioStage(selA);
      });
      var aDup = document.createElement("button");
      aDup.type = "button";
      aDup.className = "st-pill-btn small";
      aDup.textContent = "복제";
      aDup.addEventListener("click", duplicateSelectedClip);
      var aDel = document.createElement("button");
      aDel.type = "button";
      aDel.className = "st-pill-btn small danger";
      aDel.textContent = "삭제";
      aDel.addEventListener("click", deleteSelectedClip);
      aActs.appendChild(waveBtn);
      aActs.appendChild(aDup);
      aActs.appendChild(aDel);
      insp.appendChild(aActs);

      var aTrimSec = document.createElement("div");
      aTrimSec.className = "st-insp-section";
      var aTrimRow = document.createElement("div");
      aTrimRow.className = "st-insp-row";
      var aTrimLbl = document.createElement("span");
      aTrimLbl.className = "st-insp-label";
      aTrimLbl.textContent = "선택 구간";
      var aTrimVal = document.createElement("span");
      aTrimVal.className = "st-insp-val";
      aTrimVal.id = "stAudioTrimValue";
      aTrimVal.textContent = fmtClock(selA.in_sec) + " ~ " + fmtClock(selA.out_sec);
      aTrimRow.appendChild(aTrimLbl);
      aTrimRow.appendChild(aTrimVal);
      aTrimSec.appendChild(aTrimRow);
      insp.appendChild(aTrimSec);

      // Audio volume & fade in/out (Item 4)
      var avSec = document.createElement("div");
      avSec.className = "st-insp-section";
      var avRow = document.createElement("div");
      avRow.className = "st-insp-row";
      var avLbl = document.createElement("span");
      avLbl.className = "st-insp-label";
      avLbl.textContent = "배경음악 볼륨";
      var avVal = document.createElement("span");
      avVal.className = "st-insp-val";
      avVal.textContent = Math.round((selA.volume !== undefined ? selA.volume : 0.8) * 100) + "%";
      avRow.appendChild(avLbl);
      avRow.appendChild(avVal);
      var avSl = document.createElement("input");
      avSl.type = "range";
      avSl.className = "st-slider";
      avSl.min = "0";
      avSl.max = "200";
      avSl.value = String(Math.round((selA.volume !== undefined ? selA.volume : 0.8) * 100));
      avSl.addEventListener("input", function () {
        selA.volume = Number(avSl.value) / 100;
        avVal.textContent = Math.round(selA.volume * 100) + "%";
      });
      avSl.addEventListener("change", function () { persistDraft(); });

      var fiSwitch = makeSwitch("시작 부드럽게", (selA.fade_in || 0) > 0, function (on) {
        pushUndo();
        selA.fade_in = on ? 1.5 : 0;
        persistDraft();
        render();
      }, "stAudioFadeInToggle");
      fiSwitch.title = "페이드 인 1.5초";

      var foSwitch = makeSwitch("끝 부드럽게", (selA.fade_out || 0) > 0, function (on) {
        pushUndo();
        selA.fade_out = on ? 1.5 : 0;
        persistDraft();
        render();
      }, "stAudioFadeOutToggle");
      foSwitch.title = "페이드 아웃 1.5초";

      avSec.appendChild(avRow);
      avSec.appendChild(avSl);
      var fadeSwitches = document.createElement("div");
      fadeSwitches.className = "st-switch-row";
      fadeSwitches.appendChild(fiSwitch);
      fadeSwitches.appendChild(foSwitch);
      avSec.appendChild(fadeSwitches);
      insp.appendChild(avSec);
    }

    // Project-level settings (Items 4 & 5): Auto BGM Ducking + Aspect Ratio + Blur Fill
    var projSec = document.createElement("div");
    projSec.className = "st-insp-section";

    var duckSwitch = makeSwitch("배경음악 자동 낮춤", !!project.bgmDucking, function (on) {
      pushUndo();
      project.bgmDucking = on;
      persistDraft();
      render();
    }, "stBgmDuckingToggle");
    projSec.appendChild(duckSwitch);

    var arLbl = document.createElement("span");
    arLbl.className = "st-insp-label";
    arLbl.textContent = "화면 비율";
    var arPills = document.createElement("div");
    arPills.className = "st-seg-pills";
    [["16:9", "가로 16:9"], ["9:16", "세로 9:16"], ["auto", "원본 자동"]].forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "st-seg-pill" + ((project.aspectRatio || "16:9") === pair[0] ? " active" : "");
      b.textContent = pair[1];
      b.addEventListener("click", function () {
        pushUndo();
        project.aspectRatio = pair[0];
        persistDraft();
        render();
      });
      arPills.appendChild(b);
    });
    projSec.appendChild(arLbl);
    projSec.appendChild(arPills);

    var fmLbl = document.createElement("span");
    fmLbl.className = "st-insp-label";
    fmLbl.textContent = "세로·가로 섞임 여백";
    var fmPills = document.createElement("div");
    fmPills.className = "st-seg-pills";
    [["blur", "흐린 배경 채우기"], ["letterbox", "검은 여백"]].forEach(function (pair) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "st-seg-pill" + ((project.fillMode || "blur") === pair[0] ? " active" : "");
      b.textContent = pair[1];
      b.addEventListener("click", function () {
        pushUndo();
        project.fillMode = pair[0];
        persistDraft();
        render();
      });
      fmPills.appendChild(b);
    });
    projSec.appendChild(fmLbl);
    projSec.appendChild(fmPills);
    insp.appendChild(projSec);

    grid.appendChild(insp);
    containerEl.appendChild(grid);

    // 4. Lower 2-Track Timeline Card (Option A)
    var tl = document.createElement("section");
    tl.className = "st-timeline-card";
    tl.setAttribute("aria-label", "2트랙 타임라인");

    var tlHead = document.createElement("div");
    tlHead.className = "st-tl-head";
    var tlMeta = document.createElement("div");
    tlMeta.className = "st-tl-meta";
    var tlStrong = document.createElement("strong");
    tlStrong.textContent = "타임라인";
    var tlCounts = document.createElement("span");
    tlCounts.textContent = "영상·사진 " + project.clips.length + "개 · 배경음악 " + project.audioClips.length + "개 · 전체 " + fmtTime(totalDur);
    tlMeta.appendChild(tlStrong);
    tlMeta.appendChild(tlCounts);

    var tlActs = document.createElement("div");
    tlActs.className = "st-tl-actions";
    var addLibBtn = document.createElement("button");
    addLibBtn.type = "button";
    addLibBtn.className = "st-pill-btn small";
    addLibBtn.id = "stAddLibVideoBtn";
    addLibBtn.textContent = "+ 보관함에서 가져오기";
    addLibBtn.addEventListener("click", function () { openMediaPickerModal({ mode: "video", tab: "library" }); });

    var addYtBtn = document.createElement("button");
    addYtBtn.type = "button";
    addYtBtn.className = "st-pill-btn small soft" + (ytState.open ? " active" : "");
    addYtBtn.textContent = "+ 유튜브에서 오디오/영상 가져오기";
    addYtBtn.id = "stAddYoutubeBtn";
    addYtBtn.setAttribute("aria-expanded", ytState.open ? "true" : "false");
    addYtBtn.addEventListener("click", function () {
      ytState.open = !ytState.open;
      ytState.status = "";
      render();
      if (ytState.open) focusYoutubeInput();
    });

    tlActs.appendChild(addLibBtn);
    tlActs.appendChild(addYtBtn);
    tlHead.appendChild(tlMeta);
    tlHead.appendChild(tlActs);
    tl.appendChild(tlHead);
    if (ytState.open) tl.appendChild(buildYoutubeInlineBar());

    // Video Track
    var vTrackRow = document.createElement("div");
    vTrackRow.className = "st-track-row";
    var vLabel = document.createElement("div");
    vLabel.className = "st-track-label";
    vLabel.textContent = "🎬 영상";
    var vLane = document.createElement("div");
    vLane.className = "st-track-lane";
    vLane.id = "stVideoTrackLane";

    project.clips.forEach(function (c, i) {
      var tile = document.createElement("div");
      tile.className = "st-clip-tile" + (selected.track === "video" && selected.uid === c.uid ? " selected" : "");
      tile.draggable = true;
      tile.setAttribute("data-clip-uid", c.uid);

      if (c.thumb_url) {
        var th = document.createElement("img");
        th.className = "st-clip-thumb";
        th.src = c.thumb_url;
        th.alt = "";
        tile.appendChild(th);
      }
      var info = document.createElement("div");
      info.className = "st-clip-info";
      var nm = document.createElement("div");
      nm.className = "st-clip-name";
      nm.textContent = c.title;
      var dr = document.createElement("div");
      dr.className = "st-clip-dur";
      dr.textContent = fmtSec1(clipDuration(c));
      if (c.is_photo) {
        var ptag = document.createElement("span");
        ptag.className = "st-mini-tag";
        ptag.textContent = "사진";
        dr.appendChild(ptag);
      }
      if (c.subtitle && c.subtitle.text && c.subtitle.text.trim()) {
        var stag = document.createElement("span");
        stag.className = "st-mini-tag";
        stag.textContent = "자막";
        dr.appendChild(stag);
      }
      var cCuts = normalizeCutRanges(c);
      if (cCuts.length) {
        var cutTag = document.createElement("span");
        cutTag.className = "st-mini-tag cut";
        cutTag.textContent = "중간컷 " + cCuts.length;
        dr.appendChild(cutTag);
      }
      info.appendChild(nm);
      info.appendChild(dr);
      tile.appendChild(info);

      // Quiet hover-only circular delete affordance on each clip card
      var tileRm = document.createElement("button");
      tileRm.type = "button";
      tileRm.className = "st-clip-rm";
      tileRm.title = "클립 제거";
      tileRm.setAttribute("aria-label", "클립 제거");
      tileRm.textContent = "×";
      tileRm.addEventListener("click", function (ev) {
        ev.stopPropagation();
        pushUndo();
        project.clips.splice(i, 1);
        ensureValidSelection();
        persistDraft();
        render();
      });
      tile.appendChild(tileRm);

      tile.addEventListener("click", function () {
        selected.track = "video";
        selected.uid = c.uid;
        showVideoStage();
        render();
      });
      tile.addEventListener("dragstart", function () { dragState = { track: "video", idx: i }; });
      tile.addEventListener("dragover", function (ev) { ev.preventDefault(); });
      tile.addEventListener("drop", function (ev) {
        ev.preventDefault();
        if (!dragState || dragState.track !== "video" || dragState.idx === i) return;
        pushUndo();
        var moved = project.clips.splice(dragState.idx, 1)[0];
        project.clips.splice(i, 0, moved);
        dragState = null;
        persistDraft();
        render();
      });
      vLane.appendChild(tile);

      // Subtle transition connector between adjacent clips (quiet icon at rest; soft badge only when active)
      if (i < project.clips.length - 1) {
        var hasFx = !!(c.transition && c.transition !== "cut");
        var tp = document.createElement("button");
        tp.type = "button";
        tp.className = "st-trans-pill" + (hasFx ? " has-fx" : "");
        tp.setAttribute("data-trans-idx", String(i));
        if (hasFx) {
          var fxDur = Number(c.transition_duration || 0.6).toFixed(1) + "s";
          tp.textContent = (c.transition === "fade_black" ? "암전 " : "페이드 ") + fxDur;
          tp.title = "클립 전환 설정 변경";
        } else {
          tp.textContent = "+";
          tp.title = "클립 사이 전환(페이드) 추가";
          tp.setAttribute("aria-label", "클립 사이 전환 추가");
        }
        tp.addEventListener("click", function (ev) {
          ev.stopPropagation();
          openTransitionPopover(tp, "video", i);
        });
        vLane.appendChild(tp);
      }
    });

    var addClipBtn = document.createElement("button");
    addClipBtn.type = "button";
    addClipBtn.className = "st-add-dashed";
    addClipBtn.id = "stAddClipInlineBtn";
    addClipBtn.textContent = "+ 클립 추가";
    addClipBtn.addEventListener("click", function () { openMediaPickerModal({ mode: "video", tab: "library" }); });
    vLane.appendChild(addClipBtn);

    vTrackRow.appendChild(vLabel);
    vTrackRow.appendChild(vLane);
    tl.appendChild(vTrackRow);

    // Audio Track (BGM)
    var aTrackRow = document.createElement("div");
    aTrackRow.className = "st-track-row";
    var aLabel = document.createElement("div");
    aLabel.className = "st-track-label audio";
    aLabel.textContent = "🎵 배경음악";
    var aLane = document.createElement("div");
    aLane.className = "st-track-lane audio-lane";
    aLane.id = "stAudioTrackLane";

    project.audioClips.forEach(function (a, i) {
      var tile = document.createElement("div");
      tile.className = "st-clip-tile audio-tile" + (selected.track === "audio" && selected.uid === a.uid ? " selected" : "");
      tile.draggable = true;
      tile.setAttribute("data-audio-uid", a.uid);

      var info = document.createElement("div");
      info.className = "st-clip-info";
      var nm = document.createElement("div");
      nm.className = "st-clip-name";
      nm.textContent = "♫ " + a.title;
      var dr = document.createElement("div");
      dr.className = "st-clip-dur";
      dr.textContent = fmtTime(a.in_sec) + "~" + fmtTime(a.out_sec) + " (" + fmtSec1(audioClipDuration(a)) + ")";
      info.appendChild(nm);
      info.appendChild(dr);
      tile.appendChild(info);

      tile.addEventListener("click", function () {
        showAudioStage(a);
      });
      tile.addEventListener("dragstart", function () { dragState = { track: "audio", idx: i }; });
      tile.addEventListener("dragover", function (ev) { ev.preventDefault(); });
      tile.addEventListener("drop", function (ev) {
        ev.preventDefault();
        if (!dragState || dragState.track !== "audio" || dragState.idx === i) return;
        pushUndo();
        var moved = project.audioClips.splice(dragState.idx, 1)[0];
        project.audioClips.splice(i, 0, moved);
        dragState = null;
        persistDraft();
        render();
      });
      aLane.appendChild(tile);

      if (i < project.audioClips.length - 1) {
        var aHasFx = !!(a.transition && a.transition !== "cut");
        var atp = document.createElement("button");
        atp.type = "button";
        atp.className = "st-trans-pill" + (aHasFx ? " has-fx" : "");
        if (aHasFx) {
          atp.textContent = "페이드 " + Number(a.transition_duration || 1.0).toFixed(1) + "s";
          atp.title = "오디오 전환 설정 변경";
        } else {
          atp.textContent = "+";
          atp.title = "오디오 사이 전환 추가";
          atp.setAttribute("aria-label", "오디오 사이 전환 추가");
        }
        atp.addEventListener("click", function (ev) {
          ev.stopPropagation();
          openTransitionPopover(atp, "audio", i);
        });
        aLane.appendChild(atp);
      }
    });

    var addAudioBtn = document.createElement("button");
    addAudioBtn.type = "button";
    addAudioBtn.className = "st-add-dashed";
    addAudioBtn.id = "stAddAudioTrackBtn";
    addAudioBtn.textContent = "+ 오디오 추가";
    addAudioBtn.addEventListener("click", function () { openMediaPickerModal({ mode: "audio", tab: "library" }); });
    aLane.appendChild(addAudioBtn);

    aTrackRow.appendChild(aLabel);
    aTrackRow.appendChild(aLane);
    tl.appendChild(aTrackRow);

    containerEl.appendChild(tl);
  }

  function bindGlobalHandlers() {
    if (keyHandlerBound) return;
    keyHandlerBound = true;
    document.addEventListener("pointerdown", function (ev) {
      if (activePopover && !activePopover.contains(ev.target)) {
        closePopover();
      }
      // Clicking outside the 최근 프로젝트 panel closes it (no close button needed).
      if (projectsOpen && containerEl) {
        var wrap = containerEl.querySelector(".st-projects-wrap");
        if (!wrap || !wrap.contains(ev.target)) {
          projectsOpen = false;
          render();
        }
      }
    });
    document.addEventListener("keydown", function (ev) {
      if (!containerEl || containerEl.hidden) return;
      if (ev.key === "Escape") {
        closePopover();
        closeModal();
        if (projectsOpen) {
          projectsOpen = false;
          render();
        }
        return;
      }
      var tgt = ev.target;
      var tag = (tgt && tgt.tagName || "").toLowerCase();
      if (tag === "input" || tag === "textarea" || tag === "select" || (tgt && tgt.isContentEditable)) return;
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "z") {
        ev.preventDefault();
        if (ev.shiftKey) doRedo();
        else doUndo();
        return;
      }
      if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
      var keyLow = (ev.key || "").toLowerCase();
      if (ev.key === " " || ev.code === "Space") {
        var pv = containerEl.querySelector("#stPreviewVideo");
        if (pv) {
          ev.preventDefault();
          if (pv.paused) pv.play().catch(function () {});
          else pv.pause();
        }
        return;
      }
      if (keyLow === "x" || keyLow === "s") {
        ev.preventDefault();
        splitSelectedClip();
        return;
      }
      if (ev.key === "Delete" || ev.key === "Backspace") {
        if (getSelectedVideoClip() || getSelectedAudioClip()) {
          ev.preventDefault();
          deleteSelectedClip();
        }
        return;
      }
      if (ev.key === "ArrowLeft" || ev.key === "ArrowRight") {
        var pvSeek = containerEl.querySelector("#stPreviewVideo");
        var selClip = getSelectedVideoClip();
        if (pvSeek && selClip && !selClip.is_photo) {
          ev.preventDefault();
          var step = ev.shiftKey ? 5.0 : 1.0;
          var dir = ev.key === "ArrowRight" ? 1 : -1;
          var minT = Number(selClip.in_sec) || 0;
          var maxT = Number(selClip.out_sec) || Number(selClip.duration_sec) || pvSeek.duration || 0;
          pvSeek.currentTime = Math.max(minT, Math.min(maxT, (pvSeek.currentTime || minT) + dir * step));
        }
      }
    });
  }

  function mount(el, opts) {
    containerEl = el;
    hooks = opts || {};
    var nextUid = (opts && opts.user && opts.user.id !== undefined) ? opts.user.id : null;
    if (nextUid !== currentUserId) {
      currentUserId = nextUid;
      undoStack = [];
      redoStack = [];
      project = loadDraftForUser();
    } else {
      // Pick up any clips added from Library while Studio was mounted previously
      project = loadDraftForUser();
    }
    bindGlobalHandlers();
    ensureValidSelection();
    if (hooks.onBadgeChange) hooks.onBadgeChange(project.clips.length + project.audioClips.length);
    render();
    reconcileActiveProject();
    if (pendingSnapshot) {
      var pend = pendingSnapshot;
      pendingSnapshot = null;
      restoreJobSnapshot(pend.snapshot, pend.skipped);
    }
  }

  // The server decides which project is active. If this browser's cached copy belongs
  // to a different project (e.g. switched elsewhere), load the server's active project.
  function reconcileActiveProject() {
    if (currentUserId === null || !window.VP_API.getStudioDraft) return;
    var gen = window.VP_API.getSessionGen ? window.VP_API.getSessionGen() : 0;
    var uid = currentUserId;
    var seqAtStart = saveSeq;
    window.VP_API.getStudioDraft().then(function (res) {
      if (!sessionIsCurrent(gen, uid) || !res || !res.project_id) return;
      if (!activeProjectId) {
        activeProjectId = res.project_id;
        writeLocalDraft();
        return;
      }
      if (res.project_id === activeProjectId || seqAtStart !== saveSeq) return;
      adoptProject(res.draft || defaultProject(), res.project_id);
    }).catch(function () {});
  }

  function flushDraft() {
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    if (currentUserId === null) return null;
    return cloneProject(project);
  }

  function clearSession() {
    if (saveTimer) { clearTimeout(saveTimer); saveTimer = null; }
    closePopover();
    closeModal();
    currentUserId = null;
    project = defaultProject();
    stageMode = "video";
    activeProjectId = null;
    projectsOpen = false;
    pendingSnapshot = null;
    saveSeq += 1;
    ytState = { open: false, kind: "audio", url: "", busy: false, status: "", error: false };
    selected = { track: "video", uid: null };
    undoStack = [];
    redoStack = [];
    playheadSec = 0;
    isPlaying = false;
    if (containerEl) {
      containerEl.querySelectorAll("video, audio").forEach(function (m) {
        try { m.pause(); m.removeAttribute("src"); m.load(); } catch (_err) {}
      });
      containerEl.textContent = "";
    }
  }

  window.VP_STUDIO = {
    mount: mount,
    appendItems: appendItems,
    clearSession: clearSession,
    flushDraft: flushDraft,
    openAudioQuickView: function (tab) {
      if (tab === "youtube") {
        ytState.open = true;
        render();
        focusYoutubeInput();
        return;
      }
      openMediaPickerModal({ mode: "audio", tab: tab || "library" });
    },
    getProjectSnapshot: function () { return cloneProject(project); },
    getActiveProjectId: function () { return activeProjectId; },
    restoreJobSnapshot: restoreJobSnapshot,
  };
})();
