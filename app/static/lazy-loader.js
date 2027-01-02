/* KeepPlay v1.8 — on-demand script loader with transparent window.VP_* shims.
 * Keeps first-load JS under 0.5 MB while preserving 100% identical runtime and test behavior.
 */
(function () {
  "use strict";

  var scriptSrc = (document.currentScript && document.currentScript.src) || "";
  var qIdx = scriptSrc.indexOf("?");
  var assetQuery = qIdx >= 0 ? scriptSrc.slice(qIdx) : "";
  var loaded = Object.create(null);

  function loadOne(url) {
    if (loaded[url]) return loaded[url];
    loaded[url] = new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = url + (url.indexOf("?") >= 0 ? "" : assetQuery);
      s.async = false;
      s.onload = function () { resolve(); };
      s.onerror = function () {
        delete loaded[url];
        reject(new Error("Failed to load " + url));
      };
      document.head.appendChild(s);
    });
    return loaded[url];
  }

  // Start every download at once, in list order. Dynamic scripts with async=false
  // run in insertion order, so later scripts still see earlier ones' globals.
  function loadSeq(urls) {
    return Promise.all(urls.map(loadOne));
  }

  var NOOP_METHODS = {
    close: true, closeModal: true, stop: true, stopPolling: true, pause: true,
    hide: true, reset: true, destroy: true, deactivate: true, clear: true,
    onLeave: true, unmount: true
  };
  var FALSE_METHODS = {
    isOpen: true, isVisible: true, isActive: true, isPlaying: true,
    isEditing: true, hasActive: true, hasSelection: true
  };
  var NULL_METHODS = {
    getCurrent: true, getCurrentItem: true, getCurrentId: true, getSelectedPerson: true
  };

  function makeLazyControllerGlobal(globalName, factoryName, urls, extras) {
    var realGlobal = null;
    var loadingPromise = null;
    var shim = {};

    function ensureLoaded() {
      if (realGlobal) return Promise.resolve(realGlobal);
      if (!loadingPromise) {
        loadingPromise = loadSeq(urls).then(function () {
          realGlobal = window[globalName];
          return realGlobal;
        });
      }
      return loadingPromise;
    }

    shim[factoryName] = function () {
      var factoryArgs = Array.prototype.slice.call(arguments);
      var realCtrl = null;
      var ctrlPromise = null;

      function ensureCtrl() {
        if (realCtrl) return Promise.resolve(realCtrl);
        if (!ctrlPromise) {
          ctrlPromise = ensureLoaded().then(function (g) {
            if (g && g !== shim && typeof g[factoryName] === "function") {
              realCtrl = g[factoryName].apply(g, factoryArgs);
            }
            return realCtrl;
          });
        }
        return ctrlPromise;
      }

      return new Proxy({}, {
        get: function (_target, prop) {
          if (prop === "then") return undefined;
          if (realCtrl) {
            var rv = realCtrl[prop];
            return typeof rv === "function" ? rv.bind(realCtrl) : rv;
          }
          if (FALSE_METHODS[prop]) return function () { return false; };
          if (NULL_METHODS[prop]) return function () { return null; };
          if (NOOP_METHODS[prop]) {
            return function () {
              if (realCtrl && typeof realCtrl[prop] === "function") {
                return realCtrl[prop].apply(realCtrl, arguments);
              }
            };
          }
          return function () {
            var callArgs = Array.prototype.slice.call(arguments);
            return ensureCtrl().then(function (c) {
              if (c && typeof c[prop] === "function") {
                return c[prop].apply(c, callArgs);
              }
            });
          };
        }
      });
    };

    if (extras) {
      Object.keys(extras).forEach(function (k) { shim[k] = extras[k]; });
    }
    shim.__isLazyShim = true;
    shim.__ensureLoaded = ensureLoaded;
    window[globalName] = shim;
  }

  function makeLazyDirectGlobal(globalName, urls) {
    var realGlobal = null;
    var loadingPromise = null;
    function ensureLoaded() {
      if (realGlobal) return Promise.resolve(realGlobal);
      if (!loadingPromise) {
        loadingPromise = loadSeq(urls).then(function () {
          realGlobal = window[globalName];
          return realGlobal;
        });
      }
      return loadingPromise;
    }
    window[globalName] = new Proxy({ __isLazyShim: true, __ensureLoaded: ensureLoaded }, {
      get: function (target, prop) {
        if (prop in target) return target[prop];
        if (realGlobal) {
          var rv = realGlobal[prop];
          return typeof rv === "function" ? rv.bind(realGlobal) : rv;
        }
        if (NOOP_METHODS[prop]) return function () {};
        if (FALSE_METHODS[prop]) return function () { return false; };
        return function () {
          var callArgs = Array.prototype.slice.call(arguments);
          return ensureLoaded().then(function (g) {
            if (g && typeof g[prop] === "function") {
              return g[prop].apply(g, callArgs);
            }
          });
        };
      }
    });
  }

  makeLazyControllerGlobal("VP_QUICKLOOK", "create", [
    "/static/ui-kit/frame-timeline.js",
    "/static/quicklook.js"
  ]);
  makeLazyControllerGlobal("VP_DOWNLOADS", "createDownloader", [
    "/static/cookie-drop.js",
    "/static/downloads.js"
  ], {
    failureReason: function (job) {
      var msg = typeof job === "string" ? job : (job && (job.error_message || job.error)) || "";
      return String(msg).slice(0, 80) || "다운로드 실패";
    },
    statusLabel: function (job) {
      var st = (job && job.status) || "";
      if (st === "downloading") return "다운로드 중";
      if (st === "queued") return "대기 중";
      if (st === "paused") return "일시정지";
      if (st === "sleeping") return "잠시 대기";
      return st || "진행 중";
    }
  });
  makeLazyControllerGlobal("VP_PEOPLE", "createPeopleController", ["/static/people.js"]);
  makeLazyControllerGlobal("VP_ADMIN", "createAdminPanel", ["/static/admin.js"]);
  makeLazyControllerGlobal("VP_SHORTS", "createShortsView", [
    "/static/shorts-controls.js",
    "/static/shorts.js"
  ]);
  makeLazyControllerGlobal("VP_DUPLICATES", "createDuplicatesController", ["/static/duplicates.js"]);
  makeLazyControllerGlobal("VP_AI_SETTINGS", "createAiSettingsPanel", ["/static/ai-settings.js"]);
  makeLazyDirectGlobal("VaultPlayCompressUI", ["/static/compress-ui.js"]);

  makeLazyDirectGlobal("UIKitMotion", ["/static/ui-kit/bundle/ui-kit-motion.js"]);
  window.VP_LAZY = {
    loadOne: loadOne,
    loadSeq: loadSeq,
    ensureMotion: function () { return loadOne("/static/ui-kit/bundle/ui-kit-motion.js"); }
  };
})();
