/* Ed Console shell core — navigation, watchlist foundation, ticker store,
   header live-data, CT clock, AI drawer. NO trading semantics are computed here: this
   file holds the page's one socket to the program and draws what it pushes (ONE FAUCET).
   View-specific rendering (heatmap, levels, order flow) is wired in per-view modules. */
(function () {
  "use strict";

  // ---- shared ticker key ----
  var TICKER_KEY = "ed_ticker";
  var RAIL_KEY = "ed_rail_open";

  var app = document.getElementById("app");

  // ---- 3-tier navigation config (workspace -> subnav -> views).
  //      `state:'na'` marks a tab whose canonical capability is absent/partial.
  // A workspace with no view-tab family uses `Object.create(null)`, never a plain `[]` or
  // `{}`: with `views: []`, `cfg.views['map']` resolves to the INHERITED Array.prototype.map
  // function (truthy) instead of undefined, so renderViewbar's `views.forEach` throws before
  // showPane()/syncAttrs() run and the workspace never becomes visible. A null-prototype
  // object has no inherited properties to collide with, for any sub id
  // (map/filter/find/sort/... are all real Array.prototype methods). ----
  var NAV = {
    "trade-desk": {
      title: "TRADE DESK",
      subs: [
        { id: "desk", label: "Desk" },
        { id: "confluence", label: "Confluence Matrix" },
        { id: "right-now", label: "Right Now" },
        { id: "plan", label: "Plan" },
        { id: "experimental", label: "Experimental" },
        { id: "expression", label: "Expression", state: "na" },
      ],
      views: Object.create(null),
    },
    // Level II (the book panel) and Heatmap are wired; the rest stay `na`
    // (a labelled placeholder) until they have their own real wiring.
    "order-flow": {
      title: "ORDER FLOW",
      subs: [
        { id: "book", label: "Level II" },
        { id: "heatmap", label: "Heatmap" },
        { id: "overview", label: "Overview", state: "na" },
        { id: "tape", label: "Time & Sales", state: "na" },
        { id: "options-book", label: "Options Level II", state: "na" },
        { id: "history", label: "History", state: "na" },
      ],
      views: Object.create(null),
    },
    options: {
      title: "OPTIONS",
      subs: [
        { id: "gamma", label: "Gamma" },
        { id: "vanna", label: "Vanna" },
        { id: "charm", label: "Charm" },
        { id: "book", label: "Level II" },
        { id: "dex", label: "Delta Exposure" },
        { id: "oi", label: "Open Interest" },
        { id: "flow", label: "Flow" },
        { id: "chain", label: "Chain" },
        { id: "structures", label: "Specifications" },
      ],
      views: (function () {
        // dex/oi present the SAME strike x expiry grid + view family gamma does (heatmap/
        // chart/levels/small multiples), just a different `measure` (see MEASURE_BY_SUBVIEW) --
        // one shared view list, not three copies to keep in sync by hand.
        var gammaViews = [
          { id: "heatmap", label: "Heatmap" },
          { id: "chart", label: "Chart" },
          { id: "levels", label: "Levels" },
          { id: "multimap", label: "Small Multiples" },
          { id: "term", label: "Term Structure", state: "na" },
          { id: "analytics", label: "Analytics", state: "na" },
        ];
        return { gamma: gammaViews, dex: gammaViews, oi: gammaViews };
      })(),
    },
    // Zones and Levels are wired: Zones is a chart, not a table -- the liquidity panel's own
    // support and resistance zones on a price axis; Levels reuses
    // ed-gamma-levels.js's levels renderer verbatim. The rest stay `na` until they have
    // their own real wiring.
    liquidity: {
      title: "LIQUIDITY",
      subs: [
        { id: "map", label: "Zones" },
        { id: "levels", label: "Levels" },
        { id: "profile", label: "Profile", state: "na" },
        { id: "vwap", label: "VWAP / Value", state: "na" },
        { id: "session", label: "Session", state: "na" },
        { id: "history", label: "History", state: "na" },
      ],
      views: Object.create(null),
    },
    portfolio: {
      title: "PORTFOLIO / RISK",
      subs: [
        { id: "positions", label: "Positions", state: "na" },
        { id: "exposure", label: "Exposure", state: "na" },
        { id: "risk", label: "Risk", state: "na" },
        { id: "scenarios", label: "Scenarios", state: "na" },
      ],
      views: Object.create(null),
    },
    system: {
      title: "SYSTEM",
      subs: [
        { id: "data-health", label: "Data Health" },
        { id: "feeds", label: "Feeds" },
        { id: "provenance", label: "Provenance" },
        { id: "runtime", label: "Runtime" },
      ],
      views: Object.create(null),
    },
  };

  // a subview's view by its id, as NAV lists it (undefined: not one of its views); and its first
  // view, none ("") for a subview NAV lists no views for (every one but the gamma pane's three)
  function viewOf(ws, sub, id) {
    var views = NAV[ws].views[sub];
    return (
      views &&
      views.filter(function (v) {
        return v.id === id;
      })[0]
    );
  }
  function firstView(ws, sub) {
    var views = NAV[ws].views[sub];
    return views ? views[0].id : "";
  }
  function _ls(k, d) {
    var v = localStorage.getItem(k);
    return v == null || v === "" ? d : v;
  }
  function _lsSet(k, v) {
    localStorage.setItem(k, v);
  }
  // D: persist UI navigation state (client state, not market truth)
  // The strike-window scopes, served in the page (meta ed-scopes, from calc.terrain_engine.SCOPES):
  // [{key, label}], the first the default. The server picks each panel's strikes for the scope.
  var SCOPES = JSON.parse(document.querySelector('meta[name="ed-scopes"]').getAttribute("content"));
  // The words for the states only the page holds, its connection and the viewer's expiry choice,
  // served in the page (meta ed-page-words, server.PAGE_WORDS): every surface says them in this
  // one wording, and the page holds none.
  var PAGE_WORDS = JSON.parse(
    document.querySelector('meta[name="ed-page-words"]').getAttribute("content"),
  );
  // a page word in the page's markup is drawn from the served list by its key (data-page-word)
  document.querySelectorAll("[data-page-word]").forEach(function (el) {
    el.textContent = PAGE_WORDS[el.getAttribute("data-page-word")];
  });
  // Each option level's name by its key, served in the page (meta ed-level-names, the one list
  // calc.terrain_engine.OPTION_LEVELS, AGENTS.md rule 17): every screen names a level by it, and
  // a name in the page's markup is drawn from it by its key (data-level-name).
  var LEVEL_NAMES = JSON.parse(
    document.querySelector('meta[name="ed-level-names"]').getAttribute("content"),
  );
  document.querySelectorAll("[data-level-name]").forEach(function (el) {
    el.textContent = LEVEL_NAMES[el.getAttribute("data-level-name")];
  });
  // one served page word, its placeholders ("{ticker}") filled with `values`
  function say(key, values) {
    return PAGE_WORDS[key].replace(/\{(\w+)\}/g, function (_whole, name) {
      return values[name];
    });
  }
  var SCOPE_MODES = SCOPES.map(function (s) {
    return s.key;
  });
  function _lsScope() {
    var v = _ls("ed_scope", SCOPE_MODES[0]);
    return SCOPE_MODES.indexOf(v) !== -1 ? v : SCOPE_MODES[0];
  }
  // every asked-for symbol's served identity, {requested: {requested, key, display}} (ingestIdentity)
  var _served = {};
  var state = {
    ticker: _ls(TICKER_KEY, "").toUpperCase(),
    // the selected instrument's identity as the daemon's price socket serves it (ingestIdentity):
    // the key every price row and route uses ("$SPX") and its display name ("SPX"); null until served
    key: null,
    display: null,
    workspace: _ls("ed_ws", "options"),
    subview: _ls("ed_sub", "gamma"),
    view: _ls("ed_view", "heatmap"),
    scope: _lsScope(),
    // the one Schwab book every book panel shows; the two are never combined
    bookVenue: _ls("ed_book_venue", "NYSE_BOOK") === "NASDAQ_BOOK" ? "NASDAQ_BOOK" : "NYSE_BOOK",
    expiryFilter: null, // null = All Expirations; else a single 'YYYY-MM-DD' from the socket's `expiries`
    selStrike: null,
    selExpiry: null,
    // The Gamma heatmap grid, Strike Detail's native fields, and the strike x expiry
    // PROJECTION (server.py project_gamma_surface) carry dex/vanna/oi/volume per cell
    // alongside gex -- one canonical faucet, more measures the SAME grid can present, not a
    // second computation or a second UI. This is that ONE measure switch: 'gex' | 'dex' |
    // 'oi' | 'volume'. Vanna and charm are their own by-strike panels, at the expiry chosen.
    measure: "gex",
  };
  function normalizeState() {
    // restored state must be valid for the current NAV config
    if (!NAV[state.workspace]) state.workspace = "options";
    var subDefs = NAV[state.workspace].subs;
    var enabledIds = subDefs
      .filter(function (s) {
        return s.state !== "na";
      })
      .map(function (s) {
        return s.id;
      });
    // Membership alone isn't enough: a sub can be a real, listed id while `state:'na'` marks
    // it disabled -- localStorage['ed_sub'] persists across a NAV change, so a cached subview
    // that is `na` would otherwise restore onto a selected-but-disabled tab with no matching
    // .sub-pane and no fallback outside Options, rendering that workspace blank.
    if (enabledIds.indexOf(state.subview) === -1) state.subview = enabledIds[0] || subDefs[0].id;
    if (!viewOf(state.workspace, state.subview, state.view))
      state.view = firstView(state.workspace, state.subview);
    // A page reload restores `subview` from localStorage (ed_sub) but `measure` is not
    // persisted, so it would default to 'gex' (GEX dollars under an "Open Interest Heatmap"
    // title on the 'oi' tab). It is re-derived from the restored subview here, the same rule
    // setSubview's click path applies, so a reload and a click land on the same measure.
    if (MEASURE_BY_SUBVIEW[state.subview]) state.measure = MEASURE_BY_SUBVIEW[state.subview];
  }

  // ---- theme: SYSTEM / LIGHT / DARK — one token contract, two palettes (dark primary) ----
  // Theme resolution/first-paint/OS-change is owned by window.EdTheme (the pre-CSS bootstrap in
  // index.html). ed-core only CONSUMES it — delegates changes and reflects the control — so there
  // is one canonical resolution path shared by first paint and runtime.
  var THEME_ICON = { system: "◐", light: "☀", dark: "☾" };
  function reflectThemeIcon() {
    var t = window.EdTheme;
    var pref = t.getPref(),
      ic = document.getElementById("themeIcon"),
      btn = document.getElementById("themeBtn");
    if (ic) ic.textContent = THEME_ICON[pref];
    // the viewer's theme choice and the theme it resolves to, in the served words
    if (btn) btn.title = say("theme_title", { pref: pref, theme: t.resolve(pref) });
  }
  function applyTheme(pref) {
    window.EdTheme.setPref(pref);
  } // owner persists+applies+dispatches
  function cycleTheme() {
    var cur = window.EdTheme.getPref();
    applyTheme(cur === "system" ? "light" : cur === "light" ? "dark" : "system");
  }
  document.addEventListener("ed:theme", reflectThemeIcon); // the control follows the owner's changes

  // ================= navigation =================
  function renderSubnav() {
    var cfg = NAV[state.workspace];
    var sub = document.getElementById("subnav");
    // the one controls block (symbol, expiry, measure, scope) is kept, never rebuilt: back to the
    // view bar before the tabs are drawn again; renderViewbar places it
    var held = sub.querySelector(".ctrls");
    if (held) document.getElementById("viewbar").appendChild(held);
    var html = '<span class="wtitle">' + cfg.title + "</span>";
    cfg.subs.forEach(function (s) {
      var cls = "tab" + (s.state === "na" ? " na" : "") + (s.id === state.subview ? " on" : "");
      html += '<button class="' + cls + '" data-sub="' + s.id + '">' + s.label + "</button>";
    });
    sub.innerHTML = html;
    sub.querySelectorAll("button[data-sub]").forEach(function (b) {
      if (b.classList.contains("na")) return;
      b.addEventListener("click", function () {
        setSubview(b.getAttribute("data-sub"));
      });
    });
  }

  function renderViewbar() {
    var cfg = NAV[state.workspace];
    // Array.isArray, not a truthy/`||` check: `cfg.views` being a plain object or array (both
    // truthy, both able to resolve a lookup to something other than undefined -- see NAV's
    // comment) must never reach `.forEach` on anything but a real array.
    var v0 = cfg.views && cfg.views[state.subview];
    var views = Array.isArray(v0) ? v0 : [];
    var bar = document.getElementById("viewbar");
    var ctrls = bar.querySelector(".ctrls");
    // rebuild only the tab region, preserve the controls block
    var tabHtml = "";
    views.forEach(function (v) {
      var na = v.state === "na";
      tabHtml +=
        '<button class="vtab' +
        (v.id === state.view ? " on" : "") +
        (na ? " na" : "") +
        '" data-view="' +
        v.id +
        '"' +
        (na ? ' title="not yet implemented"' : "") +
        ">" +
        v.label +
        "</button>";
    });
    // clear existing tabs
    Array.prototype.slice.call(bar.querySelectorAll(".vtab")).forEach(function (n) {
      n.remove();
    });
    if (ctrls) ctrls.insertAdjacentHTML("beforebegin", tabHtml);
    else bar.insertAdjacentHTML("afterbegin", tabHtml);
    bar.querySelectorAll(".vtab").forEach(function (b) {
      if (b.classList.contains("na")) return; // unavailable shell tab — part of the IA, not clickable
      b.addEventListener("click", function () {
        setView(b.getAttribute("data-view"));
      });
    });
    // keep the control bar for every options subview (the ticker/expiry dropdowns drive Chain too),
    // even those with no view tabs; hide it only for workspaces that have neither views nor
    // controls. On the Trade Desk (its Right Now, Desk and Confluence follow the one expiry
    // choice) the same controls stand at the end of its subnav row, so the Desk keeps the window's
    // height below it. The measure belongs to the Options grid alone.
    var deskRow = state.workspace === "trade-desk";
    if (deskRow && ctrls) document.getElementById("subnav").appendChild(ctrls);
    bar.style.display = !deskRow && (views.length || state.workspace === "options") ? "" : "none";
    var measure = document.getElementById("measureSel");
    if (measure) measure.parentElement.style.display = state.workspace === "options" ? "" : "none";
  }

  function showPane() {
    document.querySelectorAll(".workspace").forEach(function (w) {
      w.classList.toggle("on", w.getAttribute("data-ws-pane") === state.workspace);
    });
  }
  // Subview panes (Gamma grid / Chain ladder / Flow, and Liquidity / Order Flow / Trade
  // Desk's own sub-panes) swap in the one workspace canvas; scoped to the CURRENT workspace's
  // own <section data-ws-pane="..."> so two different workspaces reusing the same sub id (e.g.
  // both Liquidity and Order Flow have a "history" sub) never resolve to the wrong pane. Within
  // Options specifically, a subview with no dedicated pane still falls back to the Gamma grid
  // so that workspace is never blank -- no other workspace has (or needs) that fallback.
  function showSubPane() {
    var wsSection = document.querySelector('.workspace[data-ws-pane="' + state.workspace + '"]');
    var panes = wsSection ? wsSection.querySelectorAll(".sub-pane") : [];
    if (!panes.length) return;
    var target = state.subview;
    var hasOwn = target && wsSection.querySelector('.sub-pane[data-sub-pane="' + target + '"]');
    panes.forEach(function (p) {
      var id = p.getAttribute("data-sub-pane");
      p.classList.toggle(
        "on",
        !!target && (id === target || (state.workspace === "options" && id === "gamma" && !hasOwn)),
      );
    });
    relabelExpiryDefault(); // the null-expiry label is subview-contextual (Chain = Default Expiry)
  }

  // Measure-adaptive panel title for the 'heatmap' view -- dex/oi (and gex itself) all share
  // this ONE grid (see state.measure's own comment), so its title must name whichever
  // measure is actually selected, not always say "Gamma Exposure Heatmap" while showing DEX.
  var MEASURE_TITLE = {
    gex: "Gamma Exposure Heatmap",
    dex: "Delta Exposure (DEX) Heatmap",
    oi: "Open Interest Heatmap",
    volume: "Volume Heatmap",
  };
  // the Chart view draws the selected measure's per-strike profile (ed-gamma-chart.js); volume has none
  var CHART_TITLE = {
    gex: "Price + GEX Profile",
    dex: "Price + DEX Profile",
    oi: "Price + Open Interest Profile",
    volume: "Price + GEX Profile",
  };
  function showMainView() {
    // dex/oi are the SAME gamma pane (see NAV/MEASURE_BY_SUBVIEW) under a different subview
    // id -- the view-switching/title logic below applies to all three, not gamma alone.
    if (
      !(
        state.workspace === "options" &&
        (state.subview === "gamma" || state.subview === "dex" || state.subview === "oi")
      )
    )
      return;
    ["heatmap", "chart", "levels", "multimap"].forEach(function (v) {
      var el = document.getElementById("view-" + v);
      if (el) el.classList.toggle("on", v === state.view);
    });
    var t = document.getElementById("mvTitle");
    if (t)
      t.textContent =
        state.view === "heatmap"
          ? MEASURE_TITLE[state.measure] || MEASURE_TITLE.gex
          : state.view === "chart"
            ? CHART_TITLE[state.measure] || CHART_TITLE.gex
            : viewOf(state.workspace, state.subview, state.view).label; // its NAV label
    var cm = document.getElementById("chartModes");
    if (cm) cm.hidden = state.view !== "chart";
    var sc = document.getElementById("heatScope");
    if (sc) sc.style.display = state.view === "heatmap" ? "" : "none";
  }
  // active-workspace children expanded under it in the rail (the reference Options tree). Reuses the
  // NAV subs; clicking a child sets the subview — same one nav state as the horizontal subnav.
  function renderRailChildren() {
    Array.prototype.slice.call(document.querySelectorAll(".rail-children")).forEach(function (n) {
      n.remove();
    });
    var active = document.querySelector('.navitem[data-ws="' + state.workspace + '"]');
    var cfg = NAV[state.workspace];
    if (!active || !cfg || !cfg.subs || !cfg.subs.length) return;
    var box = document.createElement("div");
    box.className = "rail-children";
    cfg.subs.forEach(function (s) {
      var na = s.state === "na";
      var el = document.createElement("a");
      el.className = "rail-child" + (s.id === state.subview ? " on" : "") + (na ? " na" : "");
      el.textContent = s.label;
      if (!na)
        el.addEventListener("click", function () {
          setSubview(s.id);
        });
      box.appendChild(el);
    });
    active.insertAdjacentElement("afterend", box);
  }

  // #8: maximize the Gamma main analytical panel (Heatmap/Chart). PRESENTATION ONLY — it toggles a
  // grid class that hides the Key Levels rail + bottom strip; the shared ticker / strike / expiry /
  // scope state is never touched, so Restore returns to the exact same context. Persisted + Esc.
  var MAX_KEY = "ed_gamma_max";
  function applyMaximize(on) {
    var grid = document.querySelector(".gamma-grid");
    if (!grid) return;
    grid.classList.toggle("maxed", !!on);
    var b = document.getElementById("maxBtn");
    if (b) {
      b.classList.toggle("on", !!on);
      b.title = on ? PAGE_WORDS.panel_restore : PAGE_WORDS.panel_maximize;
    }
    _lsSet(MAX_KEY, on ? "1" : "0");
  }
  function toggleMaximize() {
    var grid = document.querySelector(".gamma-grid");
    applyMaximize(!(grid && grid.classList.contains("maxed")));
  }

  function reflectScopeVisibility() {
    // The scope control shows on the gamma-family subviews (MEASURE_BY_SUBVIEW), whose panels the
    // server windows by it.
    var scp = document.getElementById("scopeCtl");
    if (!scp) return;
    scp.hidden = !(state.workspace === "options" && !!MEASURE_BY_SUBVIEW[state.subview]);
    if (!scp.hidden) reflectScope();
  }

  // Suppresses syncAttrs()'s ed:view dispatch during init()'s
  // own cold-boot pass -- see that dispatch's own comment for why.
  var _booting = true;

  function syncAttrs() {
    app.setAttribute("data-workspace", state.workspace);
    app.setAttribute("data-subview", state.subview);
    app.setAttribute("data-view", state.view);
    _lsSet("ed_ws", state.workspace);
    _lsSet("ed_sub", state.subview);
    _lsSet("ed_view", state.view);
    document.querySelectorAll(".navitem[data-ws]").forEach(function (n) {
      n.classList.toggle("active", n.getAttribute("data-ws") === state.workspace);
    });
    var aiWs = document.getElementById("aiCtxWs");
    if (aiWs)
      aiWs.textContent =
        NAV[state.workspace].title.replace(/\s*\/\s*/g, " / ") +
        (state.subview ? " · " + state.subview : "");
    showSubPane();
    showMainView();
    reflectScopeVisibility();
    renderRailChildren();
    // init() below calls syncAttrs() AND setTicker() during the SAME cold-boot pass, each
    // dispatching its own event (ed:view / ed:ticker) into every view module's listener (see
    // init()'s own comment). Every module treats ed:view and ed:ticker as equally sufficient
    // triggers for a full reload, so firing BOTH during boot -- when neither the view nor the
    // ticker has CHANGED from anything, there is no prior state yet -- would hydrate twice.
    // `_booting` suppresses this
    // dispatch only during that one initial pass; setTicker's OWN ed:ticker dispatch (below,
    // unconditional) is the single signal every module hydrates from at cold start, and
    // ed:view fires normally, exactly once per call, on every REAL subsequent view change.
    if (!_booting) emit("ed:view", Object.assign({}, state));
  }

  function setWorkspace(ws) {
    if (!NAV[ws]) return;
    state.workspace = ws;
    // First ENABLED sub, not just subs[0] -- every workspace today happens to list its real
    // tab first, but nothing enforced that; landing a workspace switch on a `state:'na'` tab
    // would hit the exact same "selected but disabled, no matching pane" gap normalizeState()
    // guards against on reload.
    var firstEnabled =
      NAV[ws].subs.filter(function (s) {
        return s.state !== "na";
      })[0] || NAV[ws].subs[0];
    state.subview = firstEnabled.id;
    state.view = firstView(ws, state.subview);
    renderSubnav();
    renderViewbar();
    showPane();
    syncAttrs();
  }
  // Which measure a given Options subview presents on the SAME strike x expiry grid the
  // Gamma tab already renders -- see `state.measure`'s own comment. A subview absent here
  // (chain/flow/structures/vanna/charm/book — vanna/charm are by-strike lists, not the grid) leaves
  // the measure untouched, so returning to Gamma after visiting Chain still shows whichever
  // measure was last selected there, exactly like `scope` already persists across subviews.
  var MEASURE_BY_SUBVIEW = { gamma: "gex", dex: "dex", oi: "oi" };
  function setSubview(sv) {
    state.subview = sv;
    state.view = firstView(state.workspace, sv);
    if (MEASURE_BY_SUBVIEW[sv]) setMeasure(MEASURE_BY_SUBVIEW[sv], /*fromSubview*/ true);
    renderSubnav();
    renderViewbar();
    syncAttrs();
  }
  function setView(v) {
    state.view = v;
    renderViewbar();
    syncAttrs();
  }

  // #dex/#oi: ONE canonical strike x expiry projection (server.py project_gamma_surface)
  // already carries dex/oi/volume alongside gex per cell -- this switches which of those
  // the SAME heatmap grid, Key Levels, and legend present, never a second surface or a
  // second computation. `fromSubview` suppresses the redundant nav re-render setSubview is
  // already about to do for a tab-driven switch; a direct #measureSel change (fromSubview
  // falsy) still needs its own reflect + redraw.
  function reflectMeasure() {
    var sel = document.getElementById("measureSel");
    if (sel && sel.value !== state.measure) sel.value = state.measure;
  }
  function setMeasure(m, fromSubview) {
    if (m === state.measure) {
      reflectMeasure();
      return;
    }
    state.measure = m;
    reflectMeasure();
    showMainView(); // the heatmap panel title names the measure (see MEASURE_TITLE)
    if (!fromSubview) {
      emit("ed:measure", { measure: m });
    }
  }

  // #3: presentation-scope — one control, one state, one event for every windowed Gamma panel.
  function reflectScope() {
    var ctl = document.getElementById("scopeCtl");
    if (ctl)
      ctl.querySelectorAll(".scbtn").forEach(function (b) {
        b.classList.toggle("on", b.getAttribute("data-scope") === state.scope);
      });
  }
  function setScope(mode) {
    if (SCOPE_MODES.indexOf(mode) === -1 || mode === state.scope) {
      reflectScope();
      return;
    }
    state.scope = mode;
    _lsSet("ed_scope", mode);
    reflectScope();
    emit("ed:scope", { scope: mode });
  }
  function reflectBookVenue() {
    document.querySelectorAll(".bookvenue .scbtn").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-venue") === state.bookVenue);
    });
  }
  function setBookVenue(v) {
    if (v === state.bookVenue) return;
    state.bookVenue = v;
    _lsSet("ed_book_venue", v);
    reflectBookVenue();
    emit("ed:book_venue", { venue: v });
  }
  // A panel's pan state: {centre, shift, served}. `served` is the centre of the window on screen
  // (the view the server sent); `centre`/`shift` are what the next read asks for (none: follow
  // the price).
  function newPan() {
    return { centre: null, shift: 0, served: null };
  }
  // The strike axis of a per-strike panel: dragging the strike labels pans (rows of movement
  // become `shift` from the centre the drag began on), a double-click follows the price again,
  // ctrl/cmd+wheel over `wheelEl` steps the scope (Auto -> Wider -> All). `reload` re-reads the
  // panel with the pan state as it now is.
  var _axisDrag = null;
  document.addEventListener("mousemove", function (e) {
    var d = _axisDrag;
    if (!d) return;
    var rows = window.EdDraw.rowsMoved(e.clientY - d.startY, d.rowPx);
    if (rows === d.pan.shift && d.pan.centre === d.base) return;
    d.pan.centre = d.base;
    d.pan.shift = rows;
    d.reload();
  });
  document.addEventListener("mouseup", function () {
    _axisDrag = null;
  });
  // A read's view arrived: its centre is the window on screen (the next drag starts from it). The
  // pan the operator asked for (`centre`, `shift`) is kept as asked, so a read still held behind a
  // drag asks for where the drag ended.
  function panServed(pan, centre) {
    pan.served = centre;
  }
  function wireStrikeAxis(axisEls, wheelEl, pan, rowPx, reload) {
    Array.prototype.forEach.call(axisEls, function (el) {
      el.style.cursor = "ns-resize";
      el.setAttribute("draggable", "false");
      el.addEventListener("dragstart", function (e) {
        e.preventDefault();
      });
      el.addEventListener("mousedown", function (e) {
        _axisDrag = { startY: e.clientY, rowPx: rowPx, pan: pan, base: pan.served, reload: reload };
        e.preventDefault();
        e.stopPropagation();
      });
      el.addEventListener("dblclick", function (e) {
        pan.centre = null;
        pan.shift = 0;
        reload();
        e.stopPropagation();
      });
    });
    if (wheelEl)
      wheelEl.addEventListener(
        "wheel",
        function (e) {
          if (!e.ctrlKey && !e.metaKey) return; // a plain wheel scrolls the panel
          e.preventDefault();
          var cur = SCOPE_MODES.indexOf(state.scope);
          if (cur === -1) cur = 0;
          var next = window.EdDraw.stepWithin(cur, e.deltaY > 0 ? 1 : -1, SCOPE_MODES.length);
          if (next !== cur) setScope(SCOPE_MODES[next]);
        },
        { passive: false },
      );
  }

  // the as-of badges print only served fields (asOfBadge): never a computed freshness, never one
  // global "LIVE"
  function _escBadge(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  // a panel's placeholder: one line of words, drawn as text
  function placeholder(host, words) {
    host.innerHTML = '<div class="placeholder"><div class="sm"></div></div>';
    host.querySelector(".sm").textContent = words;
  }
  // The toast: one short notice at the bottom left, with a chime. Its words are served; it fades
  // by its style (.ed-toast) and a newer one takes its place. A browser lets a page make sound
  // only after the operator has clicked or typed on it, so the audio opens at the first such
  // gesture; before it, the toast shows without the chime (the drawing module sounds it).
  var _audio = null;
  var _toasts = { shown: 0, chimed: 0, text: null };
  function openAudio() {
    if (!_audio && window.AudioContext) _audio = new window.AudioContext();
  }
  document.addEventListener("pointerdown", openAudio);
  document.addEventListener("keydown", openAudio);
  function chime() {
    if (!_audio || _audio.state !== "running") return false;
    window.EdDraw.chime(_audio);
    return true;
  }
  function toast(text) {
    var old = document.getElementById("edToast");
    if (old) old.remove();
    var el = document.createElement("div");
    el.id = "edToast";
    el.className = "ed-toast";
    el.setAttribute("role", "status");
    el.innerHTML =
      '<span class="ed-toast-t"></span><button type="button" class="ed-toast-x" aria-label="Close">×</button>';
    el.querySelector(".ed-toast-t").textContent = text;
    el.querySelector(".ed-toast-x").addEventListener("click", function () {
      el.remove();
    });
    document.body.appendChild(el);
    _toasts.shown++;
    if (chime()) _toasts.chimed++;
    _toasts.text = text;
  }
  // read-only view for tests (e2e) -- never a control surface
  window.EdToast = {
    state: function () {
      return Object.assign({}, _toasts);
    },
  };
  // each gamma regime's colour on Key Levels and its tone on the Desk map, by the regime as served;
  // its words are served with it (regime_text)
  var REGIMES = {
    POSITIVE_GAMMA: { c: "var(--ed-pos-ink)", tone: "up" },
    NEGATIVE_GAMMA: { c: "var(--ed-warn-ink)", tone: "dn" },
    UNAVAILABLE: { c: "var(--ed-ink-3)", tone: "" },
  };
  // the options lean's gauge (Options Level II's and the Desk card's, `compact`), its value and
  // zone and the three readings beneath it; every number and word served, the needle at the served
  // angle
  function optionLean(d, compact) {
    var x = d.lean,
      z = x.zone_index == null ? "" : " z" + x.zone_index;
    return (
      '<div class="olg' +
      (compact ? " compact" : "") +
      '"><svg class="olg-dial" viewBox="0 0 200 112" role="img" aria-label="Options lean ' +
      esc(orDash(x.value_text)) +
      '">' +
      window.EdDraw.gauge(x.needle_deg, d.zone_bounds_deg) +
      "</svg>" +
      '<div class="olg-ends"><span>' +
      esc(d.zones[0]) +
      "</span><span>" +
      esc(d.zones[d.zones.length - 1]) +
      "</span></div>" +
      '<div class="olg-read"><b class="olg-v' +
      z +
      '">' +
      esc(orDash(x.value_text)) +
      '</b><span class="olg-z' +
      z +
      '">' +
      esc(orDash(x.zone)) +
      "</span></div>" +
      '<div class="olg-parts"><span>Calls resting <b>' +
      esc(orDash(x.calls_text)) +
      "</b></span><span>Puts resting <b>" +
      esc(orDash(x.puts_text)) +
      "</b></span><span>Volume <b>" +
      esc(orDash(x.volume_text)) +
      "</b></span></div></div>"
    );
  }
  // the option contract the Chain selected (its click), cleared by a ticker or an expiry change:
  // the Chain marks it and the Flow view streams it, one state, the shell's
  var _contract = null;
  function setContract(symbol) {
    _contract = symbol;
    emit("ed:contract", { contract: symbol });
  }
  // A panel's as-of badge: its label, the served state word (o.state: LIVE, CLOSE, STALE, NOT LIVE,
  // the levels verdict), the served time and the served age text. The word's style follows the word.
  function asOfBadge(o) {
    var cls =
      "asof" +
      (o.state === "LIVE" ? " live" : o.state === "STALE" ? " stale" : o.state ? " ref" : "");
    var parts = [];
    if (o.label) parts.push(_escBadge(o.label));
    if (o.state) parts.push(_escBadge(o.state));
    if (o.when != null) parts.push(_escBadge(o.when));
    // the detailed reason is DISCLOSED in the tooltip — never as a paragraph inside an analytical panel
    var title = o.reason || o.title || o.label;
    return (
      '<span class="' +
      cls +
      '" title="' +
      _escBadge(title) +
      '">' +
      parts.join(" · ") +
      ageHtml(o.age) +
      "</span>"
    );
  }
  // a served age after its time, as every badge and line draws it; hidden while the push is down
  // (AGENTS.md rule 5: the last age served is not the age now; the stylesheet's `.push-down`)
  function ageHtml(age) {
    return age ? '<span class="asof-age"> · ' + _escBadge(age) + "</span>" : "";
  }
  // The levels verdict a panel is served with (levels_state, the levels' time and age, why on
  // hover; `title` when there is no why), as its badge under `label`; '' with no panel to read it
  // from. Every screen that draws the levels' values draws it.
  function verdictBadge(d, label, title) {
    if (!d) return "";
    return asOfBadge({
      label: label,
      state: d.levels_state,
      when: d.levels_time_ct,
      age: d.levels_age_text,
      reason: d.levels_stale_reason,
      title: title,
    });
  }
  // The price-level snapshot's time and age a panel is served with (snapshot_time_ct,
  // snapshot_age_text), as its badge under `label`; '' with no panel to read them from, or with
  // no snapshot published (no time served).
  function snapshotBadge(d, label) {
    if (!d || d.snapshot_time_ct == null) return "";
    return asOfBadge({ label: label, when: d.snapshot_time_ct, age: d.snapshot_age_text });
  }
  // Both marks of a panel that serves the session's reference levels beside the option levels (the
  // levels panel, the liquidity zones), as its badges: the snapshot's, then the verdict's.
  function levelsBadges(d) {
    return [snapshotBadge(d, "reference levels"), verdictBadge(d, "terrain")].join("");
  }
  // A chain answer's badge: its served scope, in the words served with it, and the levels verdict
  // served with it; '' after a failed read (null: no answer).
  function chainScopeBadge(d) {
    if (d === null) return "";
    var sc = d.scope;
    return verdictBadge(
      d,
      "vendor · " + sc.kind_text,
      "chain scope: " + sc.kind + (sc.reason ? " — " + sc.reason : ""),
    );
  }

  // ================= watchlist: the one list, kept by the capture daemon =================
  // The page holds the list as the program's socket last carried it: every beat's `feed` is the
  // daemon's status, its `watchlist` the list (null until the first beat carries one: unknown, not
  // empty). An add or a removal is the daemon's (POST / DELETE /api/watchlist): its answer says
  // what happened, and the change sends the pages their beat at once, so the beat is the list's
  // one source.
  var _wl = null,
    _wlShown = null;
  function loadWL() {
    return _wl ? _wl.slice() : [];
  }
  // the page's one request to the program besides its socket (an operator's command): its
  // answer's JSON; an answer that is not JSON (not the program's) fails with its HTTP status
  function request(url, opts) {
    return fetch(url, opts).then(function (r) {
      return r.json().catch(function () {
        throw new Error(say("http_status", { status: r.status }));
      });
    });
  }
  // the list a beat carries, drawn only when it is not the one already drawn
  function setWL(list) {
    var shown = JSON.stringify(list);
    if (shown === _wlShown) return;
    _wlShown = shown;
    _wl = list;
    renderWatchlist();
  }
  // one beat's status: a beat with none (the daemon's status failed) keeps the list drawn and says
  // so on the list's own state line, which stands until a beat carries a status again (the
  // message line is the answer to the operator's add or removal alone)
  function ingestWatchlist(feed) {
    document.getElementById("wlFeed").textContent = feed ? "" : PAGE_WORDS.daemon_silent;
    if (feed) setWL(feed.watchlist);
  }
  // the daemon's answer to an add or a removal: the served sentence of what happened (the list
  // comes in the beat the change sends at once)
  function wlAnswer(j) {
    wlNotify(j.text);
    return j.ok;
  }

  function renderWatchlist() {
    var list = loadWL();
    var host = document.getElementById("watchlist");
    var add = document.getElementById("wlAdd");
    host.querySelectorAll(".wl-row, .wl-empty").forEach(function (n) {
      n.remove();
    });
    if (!list.length) {
      var empty = document.createElement("div");
      empty.className = "wl-empty";
      empty.textContent = _wl ? PAGE_WORDS.watchlist_empty : "-";
      host.insertBefore(empty, add);
    }
    list.forEach(function (sym) {
      var row = document.createElement("div");
      row.className = "wl-row" + (sym === state.ticker ? " sel" : "");
      // Remove is a real <button> in normal flow (not display:none swapped by hover JS), so
      // Tab reaches it and Enter/Space activates it natively — CSS (:hover/:focus-within/
      // :focus) alone controls its visibility, no mouse required to discover or use it.
      row.innerHTML =
        '<span class="wl-sym s">' +
        (_served[sym] ? _served[sym].display : sym) +
        "</span>" +
        '<span class="wl-px" data-wlpx="' +
        sym +
        '">-</span>' +
        '<span class="wl-chg" data-wlchg="' +
        sym +
        '">-</span>' +
        '<button class="st-x" data-rm="' +
        sym +
        '" aria-label="Remove ' +
        sym +
        ' from watchlist">×</button>';
      row.addEventListener("click", function (e) {
        if (e.target.getAttribute("data-rm")) return;
        if (sym !== state.ticker) setTicker(sym); // the ticker shown, chosen again: nothing changes
      });
      host.insertBefore(row, add);
    });
    host.querySelectorAll("[data-rm]").forEach(function (b) {
      b.addEventListener("click", function (e) {
        e.stopPropagation();
        removeSymbol(b.getAttribute("data-rm"));
      });
    });
    buildSymList(); // the watchlist is only a SUGGESTION list for the instrument control
    // the open price socket is told the new set; nothing reconnects, nothing blanks
    subscribePrices();
  }
  // the result of the operator's last watchlist action (aria-live): it stands until the next
  // action says its own, never wiped by a clock (AGENTS.md rule 11: no timer decides what shows)
  function wlNotify(msg) {
    var el = document.getElementById("wlMsg");
    if (!el) return;
    el.textContent = msg;
  }
  // WATCHLIST = persistent symbols the operator chose to monitor. Adding is an explicit action
  // (the rail's "+ Add symbol"); analysing an instrument never adds it.
  function addSymbol(sym) {
    var raw = sym;
    sym = normSym(sym);
    if (!sym) {
      wlNotify(say("not_a_symbol", { typed: raw }));
      return;
    }
    wlNotify(say("checking", { ticker: sym }));
    request("/api/watchlist", {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ticker: sym }),
    })
      .then(function (j) {
        // the program's answer, in its words; on the list now (added, or already): selected
        wlAnswer(j);
        if (loadWL().indexOf(sym) !== -1 && sym !== state.ticker) setTicker(sym);
      })
      .catch(function (e) {
        wlNotify(say("not_added", { ticker: sym, why: e.message }));
      });
  }
  // ACTIVE INSTRUMENT = any supported Schwab symbol the operator wants to analyse now. The client
  // only normalises the FORM (upper-case, the vendor's symbol alphabet); whether the instrument is
  // real/supported is decided by the backend, which fails closed (state_error / no chain) — nothing
  // is fabricated for an unknown symbol, and no hard-coded allowlist exists here.
  function normSym(raw) {
    var s = raw.trim().toUpperCase();
    return /^[$^]?[A-Z0-9][A-Z0-9.\-/]{0,11}$/.test(s) ? s : null;
  }
  function removeSymbol(sym) {
    request("/api/watchlist/" + encodeURIComponent(sym), { method: "DELETE", cache: "no-store" })
      .then(wlAnswer)
      .catch(function (e) {
        wlNotify(say("not_removed", { ticker: sym, why: e.message }));
      });
  }

  // Every view event goes through emit(): with no ticker chosen, no panel is asked to load
  // (each would otherwise fetch for an empty symbol).
  function emit(name, detail) {
    if (!state.ticker) return;
    document.dispatchEvent(new CustomEvent(name, { detail: detail }));
  }
  function paintNoTicker() {
    var px = document.getElementById("hPx");
    if (px) px.textContent = PAGE_WORDS.choose_symbol;
    setFeed("stale", PAGE_WORDS.no_symbol, "-");
    paintIdentity("-");
  }

  // ================= ticker store (ONE selected-symbol state across every surface) =================
  // The instrument's name on every header: as typed until the daemon's price socket serves its
  // display name (ingestIdentity).
  // Every panel header ticker label shares .hticker, so a panel added later is never missed.
  function paintIdentity(name) {
    ["hSym", "aiCtxSym"].forEach(function (id) {
      var el = document.getElementById(id);
      if (el) el.textContent = name;
    });
    document.querySelectorAll(".hticker").forEach(function (el) {
      el.textContent = name;
    });
    document.querySelectorAll(".wl-row").forEach(function (r) {
      var s = r.querySelector(".wl-sym");
      r.classList.toggle("sel", !!s && (s.textContent === name || s.textContent === state.ticker));
    });
  }
  function setTicker(sym) {
    state.ticker = sym.toUpperCase();
    state.key = null;
    state.display = null;
    _lsSet(TICKER_KEY, state.ticker);
    paintIdentity(state.ticker);
    var si = document.getElementById("symInput");
    if (si) {
      si.value = state.ticker;
      buildSymList();
    } // the control reflects the ONE state
    state.selStrike = null;
    state.selExpiry = null; // a new ticker clears the shared selection
    // this ticker's list is not received yet (the socket sends it on the subscribe below): '-'
    paintExpiries({ expiries: null, labels: null, dte_text: null, reason: "-" });
    _quoteShown = false; // the last ticker's price is not this one's
    // WAITING until the row the subscribe below asks lands (the program answers every subscribe
    // with each symbol's row, live_ui), or OFFLINE while the push is down: the push's own state
    markHeaderPushDown();
    emit("ed:ticker", { ticker: state.ticker }); // each view names its panels for this ticker ...
    subscribePrices(); // ... then one subscribe asks for them and this ticker's row
  }

  // ---- instrument control: a typed symbol IS the control (institutional selector: type -> Enter ->
  //      the whole workspace changes context). The watchlist only feeds the suggestion list; it is
  //      never a membership test and never changes when an instrument is analysed. ----
  function buildSymList() {
    var dl = document.getElementById("symList");
    if (!dl) return;
    var list = loadWL().slice();
    if (list.indexOf(state.ticker) === -1) list.unshift(state.ticker);
    dl.innerHTML = list
      .map(function (s) {
        return '<option value="' + s + '"></option>';
      })
      .join("");
  }
  function commitSymInput(input) {
    var v = normSym(input.value);
    if (!v) {
      input.value = state.ticker;
      input.classList.add("invalid");
      setTimeout(function () {
        input.classList.remove("invalid");
      }, 900);
      return;
    }
    input.value = v;
    if (v !== state.ticker) setTicker(v); // analyse it; the watchlist is untouched
    input.blur();
  }

  // ---- expiry dropdown: the selected ticker's listed expiries as the program pushes them on the
  // page's socket (an `expiries` frame, server.expiries), at each subscribe and on each new chain;
  // each option's texts are served (MM/DD/YYYY and Schwab's daysToExpiration). An expiry belongs to
  // its ticker: while the ticker's list is unknown (`expiries` null: not received since a switch,
  // or no chain priced yet) none is in force, so no read carries another ticker's, and the
  // operator's pick waits for a known list, which keeps it while it lists it, else All ----
  var _expiryPick = null;
  function paintExpiries(d) {
    var exps = d.expiries,
      labels = d.labels,
      dteText = d.dte_text;
    if (exps === null) {
      if (state.expiryFilter !== null) _expiryPick = state.expiryFilter;
      state.expiryFilter = null;
      var ctx = document.getElementById("aiCtxExp");
      if (ctx) ctx.textContent = PAGE_WORDS.all_expiries_short;
    }
    var sel = document.getElementById("expSel");
    if (!sel) return;
    var opts = '<option value="">' + esc(PAGE_WORDS.all_expiries) + "</option>";
    // the date, then Schwab's days to expiration ('-' when Schwab sent none)
    if (exps !== null)
      exps.forEach(function (e) {
        opts +=
          '<option value="' +
          e +
          '">' +
          _escBadge(labels[e] + " · " + (dteText[e] !== null ? dteText[e] : "-")) +
          "</option>";
      });
    if (exps === null || !exps.length)
      opts += '<option value="" disabled>' + _escBadge(d.reason) + "</option>";
    sel.innerHTML = opts;
    if (exps !== null) {
      var pick = _expiryPick !== null ? _expiryPick : state.expiryFilter;
      _expiryPick = null;
      var keep = pick !== null && exps.indexOf(pick) !== -1;
      sel.value = keep ? pick : "";
      setExpiry(keep ? pick : "");
    }
    relabelExpiryDefault();
  }
  function setExpiry(v) {
    // v: an expiry, or '' -- the select's "All Expirations", no filter
    var nv = v === "" ? null : v;
    if (nv === state.expiryFilter) return;
    state.expiryFilter = nv;
    var sel = document.getElementById("expSel");
    if (sel) sel.value = v;
    var ctx = document.getElementById("aiCtxExp"); // the selected option's served label
    if (ctx)
      ctx.textContent =
        sel && nv && sel.selectedIndex >= 0
          ? sel.options[sel.selectedIndex].text
          : PAGE_WORDS.all_expiries_short;
    emit("ed:expiry", { expiry: nv });
  }
  // B: the chain panel is a COMPLETE SINGLE-EXPIRY surface, so the null option must NOT read
  // "All Expirations" while Chain is active — the server returns ONE (default) expiry. In every
  // other subview null legitimately means all expirations. One expiry authority; label only.
  function relabelExpiryDefault() {
    var sel = document.getElementById("expSel");
    if (!sel || !sel.options.length) return;
    var first = sel.options[0];
    if (first && first.value === "")
      first.textContent =
        state.workspace === "options" && state.subview === "chain"
          ? PAGE_WORDS.default_expiry
          : PAGE_WORDS.all_expiries;
  }

  // A: one selected strike shared across heatmap / profile / bubbles / GEX-by-strike / Strike Detail
  function setStrike(strike, expiry) {
    state.selStrike = strike == null || isNaN(strike) ? null : Number(strike);
    state.selExpiry = expiry;
    emit("ed:strike", { strike: state.selStrike, expiry: state.selExpiry });
  }

  // ================= header live data (the price row the socket pushes; degrades honestly) ========
  // The header's feed word and the selected price's trade time. `age`: the header's own cell,
  // under its Last trade label (the trade's time and age, or why there is none); `said`: the
  // same as the page's other surfaces say it ("last trade <CT> · <age>"; none: as the cell).
  function setFeed(cls, label, age, ageTitle, said) {
    var f = document.getElementById("hFeed"),
      a = document.getElementById("hAge");
    _feedCls = cls;
    if (f) f.textContent = label;
    paintFeedState();
    if (a && age != null) {
      a.textContent = age;
      a.title = ageTitle == null ? "" : ageTitle;
      a.className = cls ? "v stale" : "v";
    }
    if (said == null) said = age;
    var shown = said != null ? said : a ? a.textContent : "";
    var fresh = document.getElementById("aiCtxFresh");
    if (fresh) fresh.textContent = label + (shown && shown !== "-" ? " · " + shown : "");
    // every other surface of this price: not live, it says so with the reason, the trade time
    // and age
    _live.stale = !!cls;
    _live.words = priceWords(_live.stale, label, ageTitle, shown);
    paintLivePrice(document);
  }
  // a price's words as every surface says them: while it is not live, its word and why; then its
  // trade's time and age (`said`)
  function priceWords(stale, label, why, said) {
    return [stale ? label + (why != null ? ": " + why : "") : "", said].filter(Boolean).join(" · ");
  }
  // one element showing a price: its text, dimmed while it is not live, its title its words
  function paintPrice(el, text, stale, words) {
    el.textContent = text;
    el.style.color = stale ? "var(--ed-stale-ink)" : "";
    el.classList.toggle("stale", stale);
    el.title = words;
  }
  // The selected ticker's live price on every surface beyond the header's own cells, each drawn
  // from the header's one row (live_price_rows.price_row, the one producer), never a panel's copy:
  // an element drawn with data-live-price shows the price, dimmed while it is not live, its title
  // the feed's word, why, and the trade's time and age; one with data-live-price-when shows those
  // words; one with data-live-price-mark, beside a value computed from the price, shows them while
  // the price is not live and nothing while it is. Painted with the header (paintQuote, setFeed);
  // a page that draws one paints it at once (EdShell.paintLivePrice).
  var _live = { price: "-", stale: true, words: "" };
  function paintLivePrice(root) {
    root.querySelectorAll("[data-live-price]").forEach(function (el) {
      paintPrice(el, _live.price, _live.stale, _live.words);
    });
    root.querySelectorAll("[data-live-price-when]").forEach(function (el) {
      el.textContent = _live.words;
      el.classList.toggle("stale", _live.stale);
    });
    root.querySelectorAll("[data-live-price-mark]").forEach(function (el) {
      el.textContent = livePriceMark();
    });
  }
  // the mark beside a value computed from the live price, as text (for a chart's label, which
  // holds no element): the row's words while the price is not live, nothing while it is
  function livePriceMark() {
    return _live.stale && _live.words ? " · " + _live.words : "";
  }
  // the live price's verdict for a chart's price line, which holds no element: whether it is not
  // live, and its words as every other surface of the price says them
  function livePriceSaid() {
    return { stale: _live.stale, words: _live.words };
  }
  // ---- header quote + watchlist: PUSHED BY THE CAPTURE DAEMON over the page's socket (/ws on
  //      the program's own port, app/market_data/schwab/streaming/live_ui.py) -- the finished
  //      row (live_price_rows.price_row) the instant a Schwab message changes it, plus a feed
  //      verdict every second. It is the ONLY source of the header quote and the watchlist rows
  //      (no fallbacks): when it is not delivering, the header says so -- nothing polls a
  //      quote. ----
  function paintQuote(q) {
    var px = document.getElementById("hPx"),
      chg = document.getElementById("hChg"),
      ba = document.getElementById("hBidAsk");
    if (px) px.textContent = q.spot_disp == null ? "-" : q.spot_disp;
    _live.price = q.spot_disp == null ? "-" : q.spot_disp; // painted with the feed's words below
    if (ba) {
      ba.textContent = orDash(q.bidText) + " × " + orDash(q.askText); // served
      ba.title = q.quoteTime ? "quote " + q.quoteTime : "";
    }
    // Schwab's two change percents, each under its label (Reg, Ext): the regular session's and
    // the last price's (extended hours included), drawn as served (live_price_rows); absent
    // reads "-".
    [
      [document.getElementById("hChgReg"), q.chgPctRegular, q.chgPctRegularText],
      [chg, q.chgPct, q.chgPctText],
    ].forEach(function (c) {
      if (!c[0]) return;
      c[0].textContent = c[1] != null ? orDash(c[2]) : "-";
      c[0].className = "chg mono " + window.EdDraw.bySign(c[1], "pos", "neg", "");
    });
    setFeed(q.feedCls, q.feedLabel, q.ageLabel, q.ageTitle, q.said);
    // paintQuote owns the header display only; watchlist rows are written by setWlRow from
    // the same quote_tick event (one producer, two surfaces).
  }
  // A served row's trade time as the header's cells show it, "<CT>", with its served age while
  // the push delivers one (`aged`); no trade time sent: null.
  function tradeWhen(q, aged) {
    if (q.trade_time_ct == null) return null;
    return q.trade_time_ct + (aged && q.trade_age_text != null ? " · " + q.trade_age_text : "");
  }
  // Row 2's market context, on every page: one cell for each symbol the server names (the meta
  // ed-market-context, live_push.MARKET_CONTEXT), the volatility index's drawn first, each from
  // its price row as served (one producer, live_price_rows.price_row; the Desk draws the same
  // rows). Not live, the value stands dimmed with its trade time and age beside it, and why is
  // the cell's title. `down`: the page's words while the push is silent; they are the title
  // then, and the time has no age (the last age served is not the age now). No row served yet:
  // "-", as built. How a row reads is decided here once, its `mark`, and every other surface
  // of the row is told (ed:market_row; the Desk's index rows draw its word too).
  var _mk = {},
    _mkRows = {};
  function buildMarket() {
    var host = document.getElementById("hMarket");
    MARKET_CONTEXT.forEach(function (c) {
      var cell = document.createElement("span");
      cell.id = "hMk" + c.display;
      cell.className = c.volatility ? "hmk vol" : "hmk";
      cell.innerHTML =
        '<span class="k">' +
        esc(c.display) +
        '</span><span class="mp">-</span><span class="mc">-</span><span class="mt"></span>';
      host.appendChild(cell);
      _mk[c.key] = { cell: cell, base: cell.className };
    });
  }
  function paintMarket(q, down) {
    var m = _mk[q.ticker],
      parts = m.cell.children,
      live = down == null && q.feed_live,
      // a stopped row's mark: the served word (the page's own while the push is silent), why,
      // and the trade's time, with its served age while the push delivers one, as the cell shows
      // it (`when`) and as the other surfaces say it (`said`)
      mark = live
        ? null
        : {
            word: down != null ? PUSH_OFFLINE : q.feed_label,
            why: down != null ? down : q.outage != null ? q.outage : "",
            when: tradeWhen(q, down == null),
            said:
              q.trade_time_ct != null
                ? [q.trade_said, down == null ? q.trade_age_text : null].filter(Boolean).join(" · ")
                : null,
          };
    m.cell.className = mark ? m.base + " stale" : m.base;
    m.cell.title = mark ? mark.why : "";
    parts[1].textContent = orDash(q.spot_disp);
    parts[2].textContent = q.chg_pct != null ? orDash(q.chg_pct_text) : "-"; // not sent: "-"
    parts[2].className = "mc " + window.EdDraw.bySign(q.chg_pct, "pos", "neg", "");
    parts[3].textContent = mark && mark.when != null ? mark.when : "";
    window.dispatchEvent(new CustomEvent("ed:market_row", { detail: { row: q, mark: mark } }));
  }
  // What is wrong, for row 2's line and the feed word's colour: the program's own sentences from
  // its last beat, in order (Schwab's connection, the recorder, the sign-in), or the page's own
  // words while the push is silent and no row is on its way; then what the program left out
  // (`_leftOut`, the beat's), where its cell in row 1 has no room for the sentence. The words
  // while the push is silent, as served: the feed's word, and why.
  var PUSH_OFFLINE = PAGE_WORDS.offline,
    PUSH_DOWN = PAGE_WORDS.push_down;
  // a view's script that did not load (a refused connection): its view is missing until a reload,
  // and row 2's line says so (AGENTS.md Standard of care 7). Every view's script loads after this
  // one, so this listener hears each; this file and the drawing module it starts with
  // (ed-draw.js, loaded first) are the page itself: one of them not loading leaves no page to say it
  var _notLoaded = false;
  window.addEventListener(
    "error",
    function (e) {
      if (e.target && e.target.tagName === "SCRIPT") _notLoaded = true;
    },
    true,
  );
  var _beatAlerts = [],
    _beatFeedDown = false,
    _pushDown = false,
    _leftOut = null,
    _feedCls = "none";
  function alertsOf(feed) {
    var out = [];
    if (feed.schwab_down != null) out.push(["Feed", feed.schwab_down]);
    if (feed.writer && feed.writer.cls === "neg") out.push(["Record", feed.writer.line]);
    if (feed.sign_in && feed.sign_in.cls === "neg")
      out.push(["Schwab sign-in", feed.sign_in.line + " · " + feed.sign_in.why]);
    return out;
  }
  // the feed word's state as drawn: down (Schwab's connection, or the push's silence) before
  // the selected row's own
  function paintFeedState() {
    var f = document.getElementById("hFeed");
    var down = _pushDown || _beatFeedDown;
    if (f) f.className = "hword" + (down ? " neg" : _feedCls ? " " + _feedCls : "");
  }
  // Row 2's line: the alerts while there is one, each what it is about and its sentence; the
  // news otherwise, each story's served time, symbols, headline and source, with what the line
  // left out as its label's title; "-" while no story is held. A line longer than its room runs
  // (two copies, the second out of the accessibility tree) at the drawing module's speed; one
  // that fits stands. A news frame, or another set of alerts, draws it from its start; the same
  // alerts with newer words are written in place, so a line in motion keeps its place.
  // `_lineOf`: what the line drawn is of (the alerts' kinds, or the news frame; null: no news
  // yet, "-" as loaded; false: to be drawn again, the window resized).
  var _news = null,
    _lineOf = null;
  function paintLine() {
    var alerts = (_pushDown ? [["Feed", PUSH_DOWN]] : _beatAlerts).concat(
        _notLoaded ? [["Page", PAGE_WORDS.not_loaded]] : [],
      ),
      tape = document.getElementById("hTape"),
      label = document.getElementById("hLineLabel");
    // a served sentence is always readable: what was left out joins the alerts where its cell
    // has wrapped it out of sight
    if (_leftOut && window.EdDraw.wrappedAway(document.getElementById("hLeftOut")))
      alerts = alerts.concat([["Left out", _leftOut.line]]);
    var about = alerts.length
      ? alerts
          .map(function (a) {
            return a[0];
          })
          .join("|")
      : null;
    // what the line is of: the alerts' kinds, or the news frame
    var shows = about != null ? about : _news;
    if (shows === _lineOf) {
      // the same alerts with newer words: each copy of the line takes them, in the alerts' order
      if (about != null)
        tape.querySelectorAll(".htrack, .htrack > [aria-hidden]").forEach(function (copy) {
          copy.querySelectorAll(":scope > .hni > .h").forEach(function (el, i) {
            el.textContent = alerts[i][1];
          });
        });
      return;
    }
    _lineOf = shows;
    document.getElementById("hLine").className = about != null ? "hline alert" : "hline";
    label.textContent = about != null ? PAGE_WORDS.line_alert : PAGE_WORDS.line_news;
    label.title = about == null && _news ? _news.left_out : "";
    var items =
      about != null
        ? alerts.map(function (a) {
            return ["", a[0], a[1], ""];
          })
        : _news
          ? _news.items.map(function (n) {
              return [n.time_ct, n.symbols_text, n.headline, n.source];
            })
          : [];
    var html = items
      .map(function (it) {
        return (
          '<span class="hni">' +
          (it[0] ? '<span class="t">' + esc(it[0]) + "</span>" : "") +
          '<span class="g">' +
          esc(it[1]) +
          '</span><span class="h">' +
          esc(it[2]) +
          "</span>" +
          (it[3] ? '<span class="s">' + esc(it[3]) + "</span>" : "") +
          "</span>"
        );
      })
      .join("");
    tape.innerHTML = '<div class="htrack still">' + (html ? html : "-") + "</div>";
    var track = tape.firstChild,
      seconds = window.EdDraw.tapeSeconds(track.scrollWidth, tape.clientWidth);
    if (seconds == null) return;
    var again = document.createElement("span");
    again.setAttribute("aria-hidden", "true");
    again.style.display = "contents";
    again.innerHTML = html;
    track.appendChild(again);
    track.className = "htrack";
    track.style.animationDuration = seconds + "s";
  }
  // Watchlist quotes: setWlRow is the ONE writer for every wl-px/wl-chg cell, from the symbol's
  // price row `q`. A null field CLEARS to "-" rather than leaving the previous text: failure and
  // recovery must not leave a stale-but-current-looking number on screen. A row Schwab's feed has
  // stopped is drawn as every price is (paintPrice): dimmed, its title its word, why, its trade's
  // time and age.
  function setWlRow(sym, q) {
    var pe = document.querySelector('.wl-px[data-wlpx="' + sym + '"]');
    if (pe) {
      var said = [q.trade_said, q.trade_age_text].filter(Boolean).join(" · ");
      paintPrice(
        pe,
        orDash(q.spot_disp), // served: "740.65"; never received: "-"
        !q.feed_live,
        priceWords(!q.feed_live, q.feed_label, q.outage, said),
      );
    }
    var ce = document.querySelector('.wl-chg[data-wlchg="' + sym + '"]');
    if (ce) {
      if (q.chg_pct != null) {
        ce.textContent = orDash(q.chg_pct_text); // served: "+0.57%"
        ce.className = "wl-chg " + window.EdDraw.bySign(q.chg_pct, "pos", "neg", "");
      } else {
        ce.textContent = "-";
        ce.className = "wl-chg";
      }
    }
  }
  // A silent price push marks the list degraded (the header says why). The last prices stay, and
  // the message line stays the answer to the operator's own add or removal.
  function markWlDegraded() {
    var host = document.getElementById("watchlist");
    if (host) host.classList.add("wl-degraded");
  }
  function markWlHealthy() {
    var host = document.getElementById("watchlist");
    if (host) host.classList.remove("wl-degraded");
  }
  // ---- the price socket (daemon -> browser) ----
  var PRICE_SILENCE_MS = 3000; // the daemon beats every 1 s; 3 s of nothing = the push is down
  // the waits before each reconnect of the push, then the wait between every later one
  var PRICE_RETRY_MS = [250, 500, 1000],
    PRICE_RETRY_EVERY_MS = 2000;
  // the page reads no clock: its one timer is the push's silence watch (AGENTS.md rule 11). The
  // push is heard from each socket attempt and each frame of rows for PRICE_SILENCE_MS
  // (_priceFresh); it is silent once that passes with nothing newer, and at once when the socket
  // ends. Its time of day is the program's (feed.clock_ct).
  var _priceWs = null,
    _priceFresh = false,
    _priceSilence = null,
    _priceRetry = 0;
  var _quoteShown = false;
  // the shown price's served trade time, kept for a push outage, when no newer age is served and
  // the page computes none: as the header's cell shows it ("<CT>") and as the other surfaces say
  // it ("last trade <CT>")
  var _tradeCell = null,
    _tradeShown = null;
  // the program's own address, the one the page was loaded from
  function priceSocketUrl() {
    return (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws";
  }
  // The market context the server always streams, served in the page (meta ed-market-context,
  // from live_push.MARKET_CONTEXT): [{key, display, volatility}], the volatility index marked
  // (live_push.VOLATILITY_INDEX). The socket pushes only what a page subscribes to, so every
  // page asks for it: the header shows all of it on every page (row 2), and so does the Trade
  // Desk's Desk page (the Volatility card, the foot strip).
  var MARKET_CONTEXT = JSON.parse(
    document.querySelector('meta[name="ed-market-context"]').getAttribute("content"),
  );
  function priceSymbols() {
    var out = [];
    if (state.ticker) out.push(String(state.ticker).toUpperCase());
    MARKET_CONTEXT.forEach(function (c) {
      if (out.indexOf(c.key) === -1) out.push(c.key);
    });
    loadWL().forEach(function (s) {
      s = String(s).toUpperCase();
      if (out.indexOf(s) === -1) out.push(s);
    });
    return out;
  }
  function subscribePrices() {
    if (!_priceWs || _priceWs.readyState !== 1) return; // sent on open
    // the selected ticker and the panels the page shows: the program sends each at once, then on
    // each change
    _priceWs.send(
      JSON.stringify({
        op: "subscribe",
        symbols: priceSymbols(),
        ticker: state.ticker,
        panels: _panels,
      }),
    );
  }
  // ---- the selected ticker's panels on the page's socket: each view module names the panels it
  // shows, with their parameters (showPanel); the subscribe carries them, and the program sends
  // each at once and again on each change, drawn by its module (`ed:panel`) for this ticker only.
  // The expiry dropdown's list is always shown. ----
  var _panels = { expiries: {} },
    _panelsAsked = false;
  function showPanel(kind, params) {
    // params: an object, or null when the panel is not shown
    var was = JSON.stringify(_panels[kind] === undefined ? null : _panels[kind]);
    if (params === null) delete _panels[kind];
    else _panels[kind] = params;
    if (JSON.stringify(params) === was || _panelsAsked) return;
    _panelsAsked = true; // the modules' asks of one event go in one subscribe
    Promise.resolve().then(function () {
      _panelsAsked = false;
      subscribePrices();
    });
  }
  // The strikes a per-strike panel shows are the program's choice (calc.terrain_engine.strike_window):
  // every such panel asks with these -- the scope, and while the operator has panned, the centre
  // strike the drag began on and the rows it moved from there (none: follow the price).
  function windowParams(pan) {
    return {
      scope: state.scope,
      centre: pan && pan.centre != null ? pan.centre : null,
      shift: pan ? pan.shift | 0 : 0,
    };
  }
  // A panel of the levels' strikes (the heatmap, GEX by Strike, the Chart's profiles, the
  // migration, the Desk map) asks its window at the page's one expiry choice: the expiry picked,
  // or null for All Expirations.
  function windowAtExpiry(pan) {
    return Object.assign(windowParams(pan), { expiry: state.expiryFilter });
  }
  // The daemon's database writer, as each heartbeat carries it: its one word, its whole line
  // (the title; row 2's alert while its class is "neg") and its class are the daemon's
  // (stream_spine.WriterStatus word / line / cls). No writer status served: '-'.
  function paintRecord(w) {
    var el = document.getElementById("hRecord");
    if (!el) return;
    el.textContent = w ? w.word : "-";
    el.title = w ? w.line : "the capture daemon's database writer, from its heartbeat";
    el.className = w ? "hword " + w.cls : "hword none";
  }
  // The daemon's Schwab sign-in, as each heartbeat carries it: its one word, its full reason
  // (the title) and its class are the daemon's (capture.sign_in_line); its line is row 2's
  // alert while it is refused. None served: '-'.
  function paintSignIn(s) {
    var el = document.getElementById("hSignIn");
    if (!el) return;
    el.textContent = s ? s.word : "-";
    el.title = s ? s.why : "the daemon's Schwab sign-in, from its heartbeat";
    el.className = s ? "hword " + s.cls : "hword none";
  }
  // What the program left out since it started, as each heartbeat carries it: the line, its
  // reason and its class are the program's (live_ui.left_out_line). The title says both: a
  // window with no room for the line shows the cell's dot alone (index.html), and the line
  // joins row 2's alerts (paintLine). None served: nothing was left out, and the cell is not
  // shown.
  function paintLeftOut(s) {
    var el = document.getElementById("hLeftOut");
    if (!el) return;
    _leftOut = s ? s : null;
    document.getElementById("hLeftOutKv").hidden = !s;
    el.textContent = s ? s.line : "-";
    el.title = s ? s.line + " · " + s.why : "";
    el.className = s ? "hword " + s.cls : "hword neg";
  }
  // a panel frame: one for a ticker the page has left, of a panel it no longer shows, or of a
  // venue or an expiry it no longer asks, is not drawn
  function takePanel(msg) {
    if (msg.ticker !== state.key || !Object.prototype.hasOwnProperty.call(_panels, msg.type))
      return;
    var asked = _panels[msg.type];
    if (msg.venue != null && msg.venue !== asked.venue) return;
    if (asked.expiry != null && msg.expiry !== undefined && msg.expiry !== asked.expiry) return;
    // a panel the program could not produce carries why (`failed`): its module draws the words
    if (msg.type !== "expiries") emit("ed:panel", msg);
    else if (msg.failed != null)
      paintExpiries({ expiries: null, labels: null, dte_text: null, reason: msg.failed });
    else paintExpiries(msg);
  }
  function openPriceSocket() {
    var ws;
    try {
      ws = new WebSocket(priceSocketUrl());
    } catch {
      schedulePriceReconnect();
      return;
    }
    _priceWs = ws;
    // the program has PRICE_SILENCE_MS from this attempt to be heard; an outage stands (OFFLINE)
    // until rows come
    heard();
    ws.onopen = function () {
      _priceRetry = 0;
      subscribePrices();
    };
    // each frame by its type (live_ui): the subscribe's identities, the beat with its rows, the
    // price rows, else a panel
    ws.onmessage = function (ev) {
      var msg = JSON.parse(ev.data);
      if (msg.type === "symbols") ingestIdentity(msg.symbols);
      else if (msg.type === "feed") {
        takeBeat(msg);
        takeRows(msg.rows);
      } else if (msg.type === "quotes") takeRows(msg.rows);
      else takePanel(msg);
    };
    ws.onclose = function () {
      if (_priceWs !== ws) return;
      _priceWs = null;
      // the socket ended: the push is silent now
      clearTimeout(_priceSilence);
      _priceFresh = false;
      checkPriceSilence();
      paintSession(null, null, PAGE_WORDS.session_push_down);
      schedulePriceReconnect();
    };
    ws.onerror = function () {
      ws.close();
    };
  }
  // the beat (a `feed` frame): the program's record, sign-in, session, watchlist and clock, then
  // row 2's line
  function takeBeat(msg) {
    paintRecord(msg.feed && msg.feed.writer);
    paintSignIn(msg.feed && msg.feed.sign_in);
    paintLeftOut(msg.feed && msg.feed.left_out);
    if (msg.feed) paintSession(msg.feed.session, msg.feed.session_word, "");
    else paintSession(null, null, PAGE_WORDS.session_no_status);
    ingestWatchlist(msg.feed);
    if (msg.feed) tickClock(msg.feed);
    // row 2's line: the header's news as the beat carries it when it changed (push.news), on
    // every page, a ticker chosen or not; and what the beat says is wrong, which takes its place
    // and colours the feed word
    if (msg.news) _news = msg.news;
    _beatAlerts = msg.feed ? alertsOf(msg.feed) : [];
    _beatFeedDown = !!msg.feed && msg.feed.schwab_down != null;
    paintFeedState();
    paintLine();
  }
  // price rows (a `quotes` frame's, or the beat's own): the push is heard, and each row taken
  function takeRows(rows) {
    if (!Array.isArray(rows)) return;
    heard();
    if (_pushDown) {
      // the push is back: the page's own alert goes, and the beat's stand
      _pushDown = false;
      paintFeedState();
      paintLine();
    }
    rows.forEach(ingestPriceRow);
  }
  function schedulePriceReconnect() {
    // 0.25 s, 0.5 s, 1 s, then every 2 s: the daemon restarting is seen and recovered at once
    var ms =
      _priceRetry < PRICE_RETRY_MS.length ? PRICE_RETRY_MS[_priceRetry] : PRICE_RETRY_EVERY_MS;
    _priceRetry++;
    setTimeout(function () {
      if (!_priceWs) openPriceSocket();
    }, ms);
  }
  // What each symbol the page asked for is, as the daemon answers the subscribe: the key its rows
  // carry ("$SPX") and its display name ("SPX"). Rows are matched to what was asked by that key.
  function ingestIdentity(list) {
    list.forEach(function (s) {
      if (!s || !s.key) return;
      _served[s.requested] = s;
      if (s.requested === state.ticker && state.key !== s.key) {
        state.key = s.key;
        state.display = s.display;
        paintIdentity(s.display);
      }
    });
  }
  // ONE row in (the daemon's price_row), every surface painted from it. Every number and
  // verdict is the server's; the browser only picks the words.
  function ingestPriceRow(q) {
    if (!q || !q.ticker) return;
    if (_mk[q.ticker]) {
      _mkRows[q.ticker] = q;
      paintMarket(q, null);
    }
    if (q.ticker === state.key) {
      // painted NOW, not on requestAnimationFrame: the browser slows or pauses rAF for a
      // window it considers covered (measured: row in at 6 ms, rAF paint at 773 ms).
      // The daemon already conflates to the newest row per symbol, so there is no burst to
      // throttle -- a few text writes per second. The price is Schwab's last trade with Schwab's
      // trade time, or absent with the served outage reason; the feed state is stated beside it.
      _quoteShown = true;
      _priceDown = null; // the price's own row ends its push-down
      document.body.classList.remove("push-down");
      _tradeCell = tradeWhen(q, false);
      _tradeShown = _tradeCell != null ? q.trade_said : null;
      var trade = tradeWhen(q, true);
      paintQuote({
        spot_disp: q.spot_disp,
        bidText: q.bid_text,
        askText: q.ask_text,
        chgPct: q.chg_pct,
        chgPctRegular: q.chg_pct_regular,
        chgPctText: q.chg_pct_text,
        chgPctRegularText: q.chg_pct_regular_text,
        quoteTime: q.quote_time_ct,
        feedCls: q.feed_live ? "" : "stale",
        feedLabel: q.feed_label,
        ageLabel: trade || q.outage || q.trade_said,
        ageTitle: q.outage,
        said: [q.trade_said, q.trade_age_text].filter(Boolean).join(" · "),
      });
    }
    loadWL().forEach(function (wlSym) {
      if (!_served[wlSym] || _served[wlSym].key !== q.ticker) return;
      setWlRow(wlSym, q);
      markWlHealthy();
    });
    window.dispatchEvent(new CustomEvent("ed:quote_tick", { detail: q }));
  }
  // the push is heard (a socket attempt, a frame of rows): fresh for PRICE_SILENCE_MS, then
  // silent unless heard again
  function heard() {
    _priceFresh = true;
    clearTimeout(_priceSilence);
    _priceSilence = setTimeout(function () {
      _priceFresh = false;
      checkPriceSilence();
    }, PRICE_SILENCE_MS);
  }
  // the push silent: every price it carried is withdrawn, at the silence or the socket's end
  function checkPriceSilence() {
    if (_priceFresh) return;
    // on every page, a ticker chosen or not: the market context stands marked, and row 2's line
    // says the push is down
    Object.keys(_mkRows).forEach(function (key) {
      paintMarket(_mkRows[key], PUSH_DOWN);
    });
    paintRecord(null); // the last beat's word is not the state now
    paintSignIn(null);
    if (!_pushDown) {
      _pushDown = true;
      paintFeedState();
      paintLine();
    }
    if (!state.ticker) return;
    markHeaderPushDown();
    markWlDegraded();
  }

  // market session (regular, pre-market, post-market or closed, or Unknown while Schwab's /markets
  // answer for today is not held), sent with each beat of the socket: its code (`label`, one of
  // time_et's five, styled here) and its word, the program's (time_et.SESSION_WORDS); null while
  // the console's push is down or the beat carries no status
  function paintSession(label, word, why) {
    var el = document.getElementById("hSession");
    if (!el) return;
    var style = {
      RTH: "rth",
      "Pre-Market": "pre",
      "After-Hours": "ah",
      Closed: "closed",
      Unknown: "unknown",
    };
    el.textContent = label === null ? "-" : word;
    el.className = "sess " + (label === null ? "" : style[label]);
    el.title = why;
  }

  // The push is not delivering: the last quote stays and the chip says so. Nothing polls
  // for a replacement. The session label is not a live quote and keeps its own slow read.
  function markHeaderPushDown() {
    // the push down (its silence watch said so): OFFLINE; otherwise this ticker was just asked
    // for and its row is on its way: WAITING. A price already shown stays with its last trade
    // time and no age: the last served age is not the age now.
    var label = _pushDown ? PUSH_OFFLINE : PAGE_WORDS.waiting;
    var age = _pushDown ? PUSH_DOWN : PAGE_WORDS.no_push_yet;
    if (_quoteShown)
      setFeed("stale", label, _tradeCell != null ? _tradeCell : age, null, _tradeShown);
    else
      paintQuote({
        spot_disp: null,
        bidText: null,
        askText: null,
        chgPct: null,
        chgPctRegular: null,
        feedCls: "stale",
        feedLabel: label,
        ageLabel: age,
      });
    // every surface of this price says so, once the words above are its own
    _priceDown = _pushDown ? label : null;
    document.body.classList.toggle("push-down", _pushDown); // every served age hidden (ageHtml)
    emit("ed:price_push_down", { label: label });
  }
  // the header's word (OFFLINE) from the push's silence to the selected price's own next row:
  // meanwhile each value the push carried stands with its time and no age (AGENTS.md rule 5)
  var _priceDown = null;
  function priceDown() {
    return _priceDown;
  }

  // ================= CT clock: the program's, from its heartbeat; none until the first =========
  function tickClock(feed) {
    var c = document.getElementById("hClock"),
      cd = document.getElementById("hClockDate");
    if (c) c.textContent = orDash(feed.clock_ct);
    if (cd) cd.textContent = orDash(feed.day_ct);
  }

  // ================= wire up =================
  function init() {
    // rail collapse/expand (persisted)
    if (localStorage.getItem(RAIL_KEY) === "0") app.classList.remove("rail-open");
    document.getElementById("railToggle").addEventListener("click", function () {
      app.classList.toggle("rail-open");
      _lsSet(RAIL_KEY, app.classList.contains("rail-open") ? "1" : "0");
    });
    // theme control — window.EdTheme owns resolution/first-paint/OS changes; reflect + wire the cycle
    reflectThemeIcon();
    var themeBtn = document.getElementById("themeBtn");
    if (themeBtn) themeBtn.addEventListener("click", cycleTheme);
    // workspace nav
    document.querySelectorAll(".navitem[data-ws]").forEach(function (n) {
      n.addEventListener("click", function () {
        setWorkspace(n.getAttribute("data-ws"));
      });
    });
    // the scope control: one button per served scope (one control for every per-strike panel)
    var scopeCtl = document.getElementById("scopeCtl");
    if (scopeCtl)
      SCOPES.forEach(function (s) {
        var b = document.createElement("button");
        b.className = "scbtn";
        b.setAttribute("data-scope", s.key);
        b.textContent = s.label;
        b.addEventListener("click", function () {
          setScope(s.key);
        });
        scopeCtl.appendChild(b);
      });
    reflectScope();
    document.querySelectorAll(".bookvenue .scbtn").forEach(function (b) {
      b.addEventListener("click", function () {
        setBookVenue(b.getAttribute("data-venue"));
      });
    });
    reflectBookVenue();
    // ONE canonical strike x expiry projection presents gex/dex/oi/volume -- this control
    // switches which one, on the same grid (see state.measure's own comment).
    var measureSel = document.getElementById("measureSel");
    if (measureSel) {
      reflectMeasure();
      measureSel.addEventListener("change", function () {
        setMeasure(measureSel.value);
      });
    }
    // operator dropdowns: ticker (one symbol state) + expiry (the socket's `expiries`)
    buildSymList();
    var symInput = document.getElementById("symInput");
    if (symInput) {
      symInput.addEventListener("keydown", function (e) {
        if (e.key === "Enter") {
          e.preventDefault();
          commitSymInput(symInput);
        }
        if (e.key === "Escape") {
          symInput.value = state.ticker;
          symInput.blur();
        }
      });
      symInput.addEventListener("change", function () {
        commitSymInput(symInput);
      }); // datalist pick / focus-out with an edit
      symInput.addEventListener("focus", function () {
        symInput.select();
      });
      symInput.addEventListener("blur", function () {
        if (!symInput.value.trim()) symInput.value = state.ticker;
      });
    }
    var expSel = document.getElementById("expSel");
    if (expSel)
      expSel.addEventListener("change", function () {
        setExpiry(expSel.value);
      });
    var ctxExp = document.getElementById("aiCtxExp"); // no expiry chosen yet: all of them
    if (ctxExp) ctxExp.textContent = PAGE_WORDS.all_expiries_short;
    // #8: maximize / restore the Gamma main panel
    var maxBtn = document.getElementById("maxBtn");
    if (maxBtn) maxBtn.addEventListener("click", toggleMaximize);
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        var g = document.querySelector(".gamma-grid");
        if (g && g.classList.contains("maxed")) applyMaximize(false);
      }
    });
    // the viewer's last choice, and the button's title in the served words for it
    applyMaximize(localStorage.getItem(MAX_KEY) === "1");
    window.addEventListener("resize", function () {
      emit("ed:resize", {});
    }); // a view event too
    // subnav/viewbar initial — restore persisted workspace/subview/view (D), validated to NAV
    normalizeState();
    // Reflect AGAIN, now that normalizeState() may have just corrected state.measure to
    // match a persisted subview (e.g. a reload landing on Open Interest) -- the earlier
    // reflectMeasure() at bind time ran before normalizeState() and would otherwise leave
    // the dropdown showing "GEX" while the grid itself correctly renders OI.
    reflectMeasure();
    renderSubnav();
    renderViewbar();
    showPane();
    syncAttrs();
    // subnav/view tabs already in HTML are re-bound by renderSubnav/renderViewbar
    // watchlist
    renderWatchlist();
    document.getElementById("wlAdd").addEventListener("click", function () {
      // EXPLICIT watchlist add
      var s = window.prompt("Add symbol to watchlist", state.ticker);
      if (s) addSymbol(s);
    });
    // header search: analyse a symbol (active-instrument change only — never a watchlist mutation)
    var search = document.getElementById("symSearch");
    if (search)
      search.addEventListener("keydown", function (e) {
        if (e.key === "Enter" && search.value.trim()) {
          var v = normSym(search.value);
          if (v) {
            if (v !== state.ticker) setTicker(v);
            search.value = "";
          }
        }
      });
    // AI drawer
    document.getElementById("aiOpen").addEventListener("click", function () {
      var d = document.getElementById("aidrawer");
      d.classList.add("open");
      d.inert = false; // open: its buttons take focus
    });
    document.getElementById("aiClose").addEventListener("click", function () {
      var d = document.getElementById("aidrawer");
      d.classList.remove("open");
      d.inert = true; // closed: out of the tab order and the accessibility tree
    });
    // initial ticker + header
    buildMarket();
    // a line that stood may no longer fit, and one that ran may: it is drawn again
    window.addEventListener("resize", function () {
      _lineOf = false;
      paintLine();
    });
    if (state.ticker) setTicker(state.ticker);
    else paintNoTicker();
    _booting = false; // every REAL subsequent view/ticker change dispatches both events normally
    openPriceSocket(); // prices: daemon -> browser, one socket for the page
  }

  // Every view module (ed-gamma.js, ed-gamma-panels.js, etc.) loads with `defer`, and per the
  // HTML spec a deferred script executes AFTER parsing finishes, while `document.readyState`
  // is already 'interactive' -- running `init()` then would fire `ed:ticker`/`ed:view`
  // (setTicker/syncAttrs, below) before any LATER script tag had registered its listener.
  // `init()` therefore waits for `DOMContentLoaded`, which the HTML spec guarantees fires
  // strictly after every deferred script has executed -- making this dispatch the one
  // hydration trigger every module listens for, with no self-call of its own.
  // `readyState === 'complete'` is the one case where
  // DOMContentLoaded has already fired (a very late/dynamic script insertion) and must run
  // immediately instead of waiting for an event that will never come again.
  if (document.readyState === "complete") init();
  else document.addEventListener("DOMContentLoaded", init);

  // ---- the theme's colours of every heatmap (the intensity and the mix: EdDraw) ----
  function _hex(h) {
    // a token's '#rrggbb'
    var n = parseInt(String(h).trim().slice(1), 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  }
  // the theme's heat palette (--ed-heat-pos/neg/zero), read once per drawing
  function heatColors() {
    var cs = getComputedStyle(document.documentElement);
    return {
      pos: _hex(cs.getPropertyValue("--ed-heat-pos")),
      neg: _hex(cs.getPropertyValue("--ed-heat-neg")),
      zero: _hex(cs.getPropertyValue("--ed-heat-zero")),
    };
  }
  // the one HTML escape of every view module
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c];
    });
  }
  // the one way a value the console did not send is drawn: "-" (a 0 is a value and is drawn)
  function orDash(v) {
    return v == null || v === "" ? "-" : v;
  }
  // a panel as served: one not received yet, or one the program could not produce, is null
  function served(p) {
    return p && p.failed == null ? p : null;
  }
  // the served classification word for `key`, null when none was sent
  function classOf(map, key) {
    var v = map ? map[key] : null;
    return typeof v === "string" && v ? v : null;
  }
  // a served classification word as a badge (its first word is the CSS hook); none sent, nothing
  function classTag(c) {
    if (c == null) return "";
    var hook = (String(c)
      .toLowerCase()
      .match(/^[a-z0-9-]+/) || ["unknown"])[0];
    return '<span class="fl-tag ' + hook + '" data-cls="' + esc(c) + '">' + esc(c) + "</span>";
  }
  // a panel's rows, each [name, served text, served classification word or none]
  function rowsHtml(rows) {
    return rows
      .map(function (r) {
        return (
          '<div class="fl-row"><span class="k">' +
          esc(r[0]) +
          '</span><span class="v">' +
          esc(r[1]) +
          "</span>" +
          classTag(r[2]) +
          "</div>"
        );
      })
      .join("");
  }

  // expose for view modules + tests (no trading logic here)
  window.EdShell = {
    getState: function () {
      return Object.assign({}, state);
    },
    setTicker: setTicker,
    emit: emit,
    esc: esc,
    orDash: orDash,
    pageWords: PAGE_WORDS,
    levelNames: LEVEL_NAMES,
    say: say,
    request: request,
    classTag: classTag,
    rowsHtml: rowsHtml,
    classOf: classOf,
    served: served,
    paintLivePrice: paintLivePrice,
    livePriceMark: livePriceMark,
    livePriceSaid: livePriceSaid,
    priceDown: priceDown,
    ticker: function () {
      return state.ticker;
    },
    pref: _ls,
    setPref: _lsSet, // a viewer's own setting, kept in the browser
    addSymbol: addSymbol,
    setWorkspace: setWorkspace,
    setStrike: setStrike,
    setTheme: applyTheme,
    marketContext: function () {
      return MARKET_CONTEXT.slice();
    }, // served [{key, display, volatility}]
    setScope: setScope,
    getScope: function () {
      return state.scope;
    },
    windowParams: windowParams,
    windowAtExpiry: windowAtExpiry,
    showPanel: showPanel,
    newPan: newPan,
    panServed: panServed,
    wireStrikeAxis: wireStrikeAxis,
    asOfBadge: asOfBadge,
    ageHtml: ageHtml,
    regimes: REGIMES,
    optionLean: optionLean,
    contract: function () {
      return _contract;
    },
    setContract: setContract,
    toast: toast,
    verdictBadge: verdictBadge,
    snapshotBadge: snapshotBadge,
    levelsBadges: levelsBadges,
    chainScopeBadge: chainScopeBadge,
    placeholder: placeholder,
    setExpiry: setExpiry,
    getExpiry: function () {
      return state.expiryFilter;
    },
    getMeasure: function () {
      return state.measure;
    },
    setSubview: setSubview,
    heatColors: heatColors,
  };
})();
