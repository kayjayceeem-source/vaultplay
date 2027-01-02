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

  window.VP_STUDIO_TOOLS = {
    registerMenuItem: registerMenuItem,
    getMenuItems: function () { return menuItems.slice(); },
    fetchOverlayTypes: fetchOverlayTypes,
    renderMenuSection: renderMenuSection,
  };
})();
