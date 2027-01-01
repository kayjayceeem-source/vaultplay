/* Apply persisted Light/Dark mode and LF color accent before first paint (CSP-safe external script). */
(function () {
  try {
    var root = document.documentElement;
    var mode = localStorage.getItem("vp_theme");
    if (mode !== "light" && mode !== "dark") {
      mode = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }
    root.setAttribute("data-theme", mode);
    var accent = localStorage.getItem("vp_accent") || "blue";
    var valid = ["blue", "teal", "green", "lime", "yellow", "orange", "pink", "magenta", "purple", "black"];
    if (valid.indexOf(accent) === -1) accent = "blue";
    root.setAttribute("data-accent", accent);
    if (localStorage.getItem("vp_sidebar_collapsed") === "1") {
      root.classList.add("sidebar-collapsed-init");
    }
  } catch (_e) {}
})();

/* Browsers download and parse media-specific stylesheets even when they do not match.
   Fetch mobile CSS only on phones or when a desktop window becomes phone-sized. */
(function () {
  if (!window.matchMedia || !document.head) return;
  var media = window.matchMedia("(max-width: 768px)");
  var script = document.currentScript;
  var query = "";
  if (script && script.src) {
    var q = script.src.indexOf("?");
    if (q >= 0) query = script.src.slice(q);
  }
  var loaded = false;

  function insert() {
    if (loaded) return;
    loaded = true;
    var link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = "/static/mobile.css" + query;
    link.media = "(max-width: 768px)";
    var base = document.head.querySelector('link[href*="/static/styles.css"]');
    // Keep the original cascade: after styles.css, before lazily loaded Studio CSS.
    if (base) base.insertAdjacentElement("afterend", link);
    else document.head.appendChild(link);
    if (media.removeEventListener) media.removeEventListener("change", onChange);
    else if (media.removeListener) media.removeListener(onChange);
  }

  function load() {
    if (loaded) return;
    if (document.head.querySelector('link[href*="/static/styles.css"]')) {
      insert();
      return;
    }
    var observer = new MutationObserver(function () {
      if (document.head.querySelector('link[href*="/static/styles.css"]')) {
        observer.disconnect();
        insert();
      }
    });
    observer.observe(document.head, { childList: true });
  }

  function onChange(e) {
    if (e.matches) load();
  }

  if (media.matches) {
    load();
  } else if (media.addEventListener) {
    media.addEventListener("change", onChange);
  } else if (media.addListener) {
    media.addListener(onChange);
  }
})();
