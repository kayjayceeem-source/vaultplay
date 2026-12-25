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
