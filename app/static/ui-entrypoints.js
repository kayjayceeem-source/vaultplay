/* v1.6.3 — Stable data-testid for UI entry points created by JavaScript.
 *
 * Static buttons get data-testid in index.html. Buttons, role=button and menu items
 * created later by scripts are stamped here with a deterministic id derived from
 * their own id, action attribute, aria-label, title or text. The button coverage
 * test (tests/test_v163_button_coverage.py) uses these ids to prove every entry
 * point was clicked at least once.
 */
(function () {
  "use strict";

  var SELECTOR = 'button, summary, [role="button"], [role="menuitem"], [role="tab"], [role="menuitemcheckbox"], [role="menuitemradio"]';
  var ACTION_ATTRS = ["data-action", "data-act", "data-view", "data-tool", "data-cmd", "data-tab"];

  function slug(text) {
    return String(text || "").replace(/[^a-zA-Z0-9가-힣]+/g, "-").replace(/^-+|-+$/g, "").toLowerCase().slice(0, 40);
  }

  function baseName(el) {
    if (el.id) return "dyn-" + slug(el.id);
    for (var i = 0; i < ACTION_ATTRS.length; i++) {
      var v = el.getAttribute(ACTION_ATTRS[i]);
      if (v && slug(v)) return "dyn-" + slug(v);
    }
    var label = el.getAttribute("aria-label") || el.getAttribute("title") || el.textContent || "";
    var s = slug(label);
    if (s) return "dyn-" + s;
    var cls = (el.className && typeof el.className === "string") ? el.className.split(/\s+/)[0] : "";
    return "dyn-" + (slug(cls) || "unnamed");
  }

  function stamp(el) {
    if (!el || el.nodeType !== 1 || el.hasAttribute("data-testid")) return;
    if (!el.matches(SELECTOR)) return;
    el.setAttribute("data-testid", baseName(el));
  }

  function stampTree(root) {
    if (!root || root.nodeType !== 1) return;
    stamp(root);
    var list = root.querySelectorAll(SELECTOR);
    for (var i = 0; i < list.length; i++) stamp(list[i]);
  }

  function start() {
    stampTree(document.documentElement);
    var observer = new MutationObserver(function (records) {
      for (var i = 0; i < records.length; i++) {
        var added = records[i].addedNodes;
        for (var j = 0; j < added.length; j++) stampTree(added[j]);
      }
    });
    observer.observe(document.documentElement, { childList: true, subtree: true });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }

  window.VP_UI_ENTRYPOINTS = { selector: SELECTOR, stampTree: stampTree };
})();
