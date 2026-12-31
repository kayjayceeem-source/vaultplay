(function () {
  "use strict";

  // Single per-user push channel. Pull requests for user-opened views stay in api.js.
  var source = null;
  var userId = null;
  var generation = 0;
  var cursor = null;
  var connected = false;
  var listeners = [];
  var latestStudioJobs = new Map();
  var connectionListeners = [];
  var reconnectTimer = 0;
  var fallbackTimer = 0;
  var watchdog = 0;
  var fallbackBusy = false;
  var reconnectDelay = 1000;
  var readyResolve = null;
  var readyPromise = Promise.resolve();

  function sameUser(data) {
    return data && userId !== null && (data.user_id === undefined || String(data.user_id) === userId);
  }

  function parse(ev) {
    try { return JSON.parse(ev.data); } catch (_e) { return null; }
  }

  function clearTimers() {
    clearTimeout(reconnectTimer);
    clearTimeout(fallbackTimer);
    clearTimeout(watchdog);
    reconnectTimer = 0;
    fallbackTimer = 0;
    watchdog = 0;
  }

  function closeSource() {
    if (source) {
      source.close();
      source = null;
    }
  }

  function publishConnection(isConnected, reset) {
    connected = isConnected;
    connectionListeners.slice().forEach(function (fn) {
      try { fn(isConnected, !!reset); } catch (e) { console.error(e); }
    });
  }

  function deliver(data) {
    if (!sameUser(data) || typeof data.id !== "number") return;
    if (cursor !== null && data.id <= cursor) return;
    cursor = data.id;
    if (data.kind === "studio" && data.job) {
      latestStudioJobs.set(String(data.entity_id), data.job);
      if (latestStudioJobs.size > 100) latestStudioJobs.delete(latestStudioJobs.keys().next().value);
    }
    listeners.slice().forEach(function (fn) {
      // One broken view must not prevent other views from receiving the delta.
      try { fn(data); } catch (e) { console.error(e); }
    });
  }

  function releaseReady() {
    if (readyResolve) {
      var resolve = readyResolve;
      readyResolve = null;
      resolve();
    }
  }

  function resetTo(next) {
    cursor = next;
    publishConnection(connected, true);
  }

  function armWatchdog(gen) {
    clearTimeout(watchdog);
    watchdog = setTimeout(function () {
      if (gen === generation && userId !== null) disconnected(gen);
    }, 65000);
  }

  function scheduleFallback(gen) {
    clearTimeout(fallbackTimer);
    fallbackTimer = 0;
    if (gen !== generation || userId === null || connected) return;
    fallbackTimer = setTimeout(function () {
      fallbackTimer = 0;
      pollFallback(gen);
    }, 5000);
  }

  async function pollFallback(gen) {
    if (gen !== generation || userId === null || connected) return;
    if (fallbackBusy) {
      scheduleFallback(gen);
      return;
    }
    fallbackBusy = true;
    try {
      if (cursor !== null) {
        var more = true;
        while (more && gen === generation && !connected) {
          var requested = cursor;
          var response = await fetch("/api/v1/events/since?since=" + encodeURIComponent(requested), {
            credentials: "same-origin",
            cache: "no-store",
          });
          if (gen !== generation) return;
          if (response.status === 401) {
            stop();
            return;
          }
          if (!response.ok) break;
          var data = await response.json();
          if (gen !== generation) return;
          if (data.reset) {
            resetTo(data.cursor);
          } else {
            (data.events || []).forEach(deliver);
          }
          // The stream may have reconnected while this request was pending.
          // Never move the cursor backwards.
          if (!connected || data.cursor > (cursor || 0)) {
            if (cursor === null || data.cursor >= cursor) cursor = data.cursor;
          }
          more = !!data.has_more;
        }
      }
    } catch (_e) {
      // The next fallback interval retries while disconnected.
    } finally {
      if (gen === generation) {
        fallbackBusy = false;
        if (!connected && userId !== null) scheduleFallback(gen);
      }
    }
  }

  function disconnected(gen) {
    if (gen !== generation || userId === null) return;
    closeSource();
    clearTimeout(watchdog);
    watchdog = 0;
    releaseReady();
    publishConnection(false, false);
    if (!fallbackTimer) scheduleFallback(gen);
    if (!reconnectTimer) {
      var delay = reconnectDelay;
      reconnectDelay = Math.min(10000, reconnectDelay * 2);
      reconnectTimer = setTimeout(function () {
        reconnectTimer = 0;
        connect(gen);
      }, delay);
    }
  }

  function connect(gen) {
    if (gen !== generation || userId === null) return;
    closeSource();
    var url = "/api/v1/events";
    if (cursor !== null) url += "?since=" + encodeURIComponent(cursor);
    var es;
    try {
      es = new EventSource(url);
    } catch (_e) {
      disconnected(gen);
      return;
    }
    source = es;

    function alive() {
      return gen === generation && source === es && userId !== null;
    }

    es.addEventListener("ready", function (ev) {
      if (!alive()) return;
      var data = parse(ev);
      if (!sameUser(data)) return;
      if (cursor === null) cursor = data.cursor;
      reconnectDelay = 1000;
      clearTimeout(fallbackTimer);
      fallbackTimer = 0;
      armWatchdog(gen);
      releaseReady();
      publishConnection(true, false);
    });
    es.addEventListener("delta", function (ev) {
      if (!alive()) return;
      armWatchdog(gen);
      deliver(parse(ev));
    });
    es.addEventListener("heartbeat", function () {
      if (alive()) armWatchdog(gen);
    });
    es.addEventListener("reset", function (ev) {
      if (!alive()) return;
      var data = parse(ev);
      if (sameUser(data)) resetTo(data.cursor);
    });
    es.addEventListener("connection_replaced", function () {
      if (!alive()) return;
      // Reconnecting immediately would replace another tab and start a loop.
      closeSource();
      clearTimers();
      releaseReady();
      publishConnection(false, false);

      function removeListeners() {
        document.removeEventListener("visibilitychange", onVisible);
        window.removeEventListener("focus", resume);
        window.removeEventListener("pointerdown", resume, true);
        window.removeEventListener("keydown", resume, true);
      }
      function active() {
        return gen === generation && userId !== null && source === null;
      }
      function resume() {
        removeListeners();
        if (active() && !document.hidden) connect(gen);
        else if (active()) addListeners();
      }
      function onVisible() {
        if (!document.hidden) resume();
      }
      function addListeners() {
        document.addEventListener("visibilitychange", onVisible);
        window.addEventListener("focus", resume);
        window.addEventListener("pointerdown", resume, true);
        window.addEventListener("keydown", resume, true);
      }
      addListeners();
    });
    es.addEventListener("session_expired", function () {
      if (!alive()) return;
      stop();
    });
    es.onerror = function () {
      if (alive()) disconnected(gen);
    };
  }

  function stop() {
    latestStudioJobs.clear();
    generation++;
    closeSource();
    clearTimers();
    releaseReady();
    userId = null;
    cursor = null;
    connected = false;
    fallbackBusy = false;
    reconnectDelay = 1000;
  }

  function start(uid, initialCursor) {
    stop();
    if (uid === null || uid === undefined) return Promise.resolve();
    userId = String(uid);
    if (typeof initialCursor === "number" && initialCursor >= 0) cursor = initialCursor;
    readyPromise = Promise.resolve();
    connect(generation);
    return readyPromise;
  }

  function add(list, fn) {
    list.push(fn);
    return function () {
      var i = list.indexOf(fn);
      if (i >= 0) list.splice(i, 1);
    };
  }

  // Wait for a specific background job. The promise resolves with a pushed job,
  // or with null when SSE is disconnected so the caller can use its fallback.
  function waitForJob(kind, id, fallbackMs) {
    return new Promise(function (resolve) {
      var done = false;
      var timer = 0;
      var off = function () {};
      var offConn = function () {};
      function finish(value) {
        if (done) return;
        done = true;
        clearTimeout(timer);
        off();
        offConn();
        resolve(value);
      }
      function armFallback() {
        if (timer || connected) return;
        timer = setTimeout(function () { finish(null); }, fallbackMs || 1000);
      }
      off = add(listeners, function (ev) {
        if (ev.kind === kind && String(ev.entity_id) === String(id)) {
          if (ev.job) finish(ev.job);
        }
      });
      offConn = add(connectionListeners, function (isConnected, reset) {
        if (reset) finish(null);
        else if (!isConnected) armFallback();
      });
      armFallback();
    });
  }

  var suspendedUser = null;
  window.addEventListener("pagehide", function () {
    if (userId !== null) {
      suspendedUser = userId;
      closeSource();
    }
  });
  window.addEventListener("pageshow", function (ev) {
    if (ev.persisted && suspendedUser !== null && userId === suspendedUser) {
      connect(generation);
    }
    suspendedUser = null;
  });

  window.VP_EVENTS = {
    start: start,
    stop: stop,
    subscribe: function (fn) { return add(listeners, fn); },
    onConnection: function (fn) { return add(connectionListeners, fn); },
    isConnected: function () { return connected; },
    isEnabled: function () { return userId !== null; },
    getCursor: function () { return cursor; },
    ready: function () { return readyPromise; },
    waitForJob: waitForJob,
    latestStudioJob: function (id) { return latestStudioJobs.get(String(id)) || null; },
  };
})();
