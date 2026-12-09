/* Ed Console — Options/Gamma heatmap view. PRESENTATION ONLY.
   Shows the page's socket's `surface` panel in the window it asks (scope, the columns it fits,
   the selected expiry, a pan) and draws exactly the cells the program sends: the server picks the
   strikes and expiries (push.surface._surface_view), counts the cells streaming, names the contracts to
   stream, marks the spot row and the front column, and sends each
   measure's colour scale. This module positions cells, formats each value, maps sign to colour and
   shade to the served scale. */
(function () {
  "use strict";

  // ---- theme colour: sign -> green/red, shade -> the shell's one strength rule against the
  // served scale (EdDraw.heatFill) ----
  function _rgb(c) {
    return "rgb(" + c[0] + "," + c[1] + "," + c[2] + ")";
  }
  function cellStyle(n, maxAbs, colors) {
    if (n === null || n === undefined || isNaN(n))
      return { bg: "transparent", fg: "var(--ed-ink-3)", empty: true };
    var v = Number(n);
    if (v === 0) return { bg: _rgb(colors.zero), fg: "var(--ed-ink-3)", empty: false };
    var mixed = window.EdDraw.heatFill(v, maxAbs, colors); // the served scale is at least every |value| drawn
    if (mixed == null) return { bg: "transparent", fg: "var(--ed-ink-3)", empty: false };
    return { bg: _rgb(mixed), fg: window.EdDraw.heatInk(mixed), empty: false };
  }
  // the selected measure's value per column: GEX/DEX a value, OI/volume the server's total
  function _measureRow(row, measure) {
    if (measure === "oi" || measure === "strike_volume") {
      return row[measure].map(function (cp) {
        return cp ? cp.total : null;
      });
    }
    return row[measure];
  }

  // the words for each column's streaming state, served in the page (meta ed-stream-words,
  // server.STREAM_WORDS' column words); a cell's are in its served title
  var WORDS = JSON.parse(
    document.querySelector('meta[name="ed-stream-words"]').getAttribute("content"),
  );
  var _pan = window.EdShell.newPan();
  var _panTicker = null;
  var _lastSurface = null,
    _lastRevision = null;

  function paintChip(cov) {
    // the header's coverage chip: the served words
    var el = document.getElementById("heatScope");
    if (!el) return;
    el.textContent = cov ? cov.label : "";
    el.title = cov ? cov.tooltip : "";
    el.className = "sub cov" + (cov ? " cov-" + cov.state : "");
  }
  function buildBanner(surface) {
    if (surface.available !== false) {
      // a surface is shown: its levels' served word (CLOSE, STALE, NOT LIVE) and the chain's time
      // as every as-of mark says them (levels_state_text), then the age; nothing while it is LIVE
      if (surface.levels_state === "LIVE") return "";
      return (
        '<div class="heat-banner ' +
        (surface.levels_state === "STALE" ? "stale" : "") +
        '" title="' +
        escapeHtml(surface.levels_stale_reason || surface.levels_state) +
        '"><span class="hb-main">' +
        escapeHtml(surface.levels_state_text) +
        window.EdShell.ageHtml(surface.levels_age_text) +
        '</span><span class="hb-more" aria-label="details">details</span></div>'
      );
    }
    // no surface: the served banner, why on hover; its tone from the served flags (warming: its
    // chain is coming; requested: a page asked)
    return (
      '<div class="heat-banner ' +
      (surface.warming || surface.requested ? "warming" : "") +
      '" title="' +
      escapeHtml(surface.reason) +
      '"><span class="hb-main">' +
      escapeHtml(surface.banner_said) +
      '</span><span class="hb-more" aria-label="details">details</span></div>'
    );
  }
  function applyStatus(host, surface) {
    // refresh status WITHOUT rebuilding the table
    Array.prototype.slice.call(host.querySelectorAll(".heat-banner")).forEach(function (n) {
      n.remove();
    });
    var b = buildBanner(surface);
    if (b) host.insertAdjacentHTML("afterbegin", b);
    var wrap = host.querySelector(".heat-wrap");
    if (wrap) wrap.classList.toggle("recede", surface.levels_state !== "LIVE");
    paintChip(surface.view.coverage);
  }

  // ---- render the window the server sent (no math on its values) ----
  function renderSurface(host, surface) {
    if (surface.failed != null || surface.available === false) {
      // not produced, or not held: why
      _lastSurface = null;
      _lastRevision = null;
      paintChip(null);
      if (surface.failed != null) {
        window.EdShell.placeholder(host, surface.failed);
        return;
      }
      host.innerHTML =
        buildBanner(surface) +
        '<div class="placeholder"><div class="big">' +
        escapeHtml(surface.none_said) +
        '</div><div class="sm">' +
        escapeHtml(surface.reason) +
        "</div></div>";
      return;
    }
    var view = surface.view;
    window.EdShell.panServed(_pan, view.centre);
    if (surface.missing_said != null) {
      // the selected expiry is not in this surface: nothing is drawn
      _lastSurface = surface;
      _lastRevision = null;
      paintChip(null);
      host.innerHTML =
        '<div class="placeholder"><div class="big">' +
        escapeHtml(surface.missing_said) +
        '</div><div class="sm">' +
        escapeHtml(window.EdShell.pageWords.missing_expiry_hint) +
        "</div></div>";
      return;
    }
    var measure = window.EdShell.getMeasure();
    _lastSurface = surface;
    // the table is rebuilt only for a new publication or a new window, else its status refreshes
    var rev = [
      surface.ticker,
      surface.surface_seq,
      view.scope,
      view.centre,
      measure,
      surface.expirations
        .map(function (e) {
          return e.expirationDate;
        })
        .join(","),
    ].join("|");
    if (rev === _lastRevision && host.querySelector(".heat")) {
      applyStatus(host, surface);
      applyStrikeHighlight(host);
      return;
    }
    _lastRevision = rev;
    // a pan is never silent: the strikes stop following the price until a double-click
    var note =
      (_pan.centre != null && view.centre_text != null
        ? '<div class="heat-pan">' +
          // the served centre strike panned to, in the page's served words for a pan
          escapeHtml(window.EdShell.say("panned_to", { strike: view.centre_text })) +
          "</div>"
        : "") +
      (view.note ? '<div class="heat-pan">' + escapeHtml(view.note) + "</div>" : "") + // why not around the price
      // served: the contracts the surface leaves out, no expiry, GEX or DEX unpriced (null: none)
      (surface.left_out_said != null
        ? '<div class="heat-pan">' + escapeHtml(surface.left_out_said) + "</div>"
        : "");
    host.innerHTML =
      buildBanner(surface) +
      note +
      '<div class="heat-host"><div class="heat-main"><div class="heat-wrap' +
      (surface.levels_state !== "LIVE" ? " recede" : "") +
      '">' +
      surfaceTable(surface, measure) +
      "</div></div>" +
      measureLegend(measure) +
      "</div>";

    var srow = host.querySelector(".spotrow");
    if (srow && srow.scrollIntoView) srow.scrollIntoView({ block: "center" });
    host.querySelectorAll(".hcell").forEach(function (c) {
      c.addEventListener("click", function () {
        // the shared selection: every panel follows this strike
        window.EdShell.setStrike(
          Number(c.getAttribute("data-strike")),
          c.getAttribute("data-expiry"),
        );
      });
    });
    var firstRow = host.querySelector("tbody tr");
    var rowPx =
      firstRow && firstRow.getBoundingClientRect ? firstRow.getBoundingClientRect().height : 0;
    window.EdShell.wireStrikeAxis(
      host.querySelectorAll(".hstrike, .hcorner"),
      host.querySelector(".heat-wrap"),
      _pan,
      rowPx,
      load,
    );
    startSelection(surface);
    applyStrikeHighlight(host);
    paintChip(view.coverage);
  }
  // the heatmap's table: a column per served expiry, a row per served strike (highest at the top),
  // each cell the measure's served text on its shade
  function surfaceTable(surface, measure) {
    var exps = surface.expirations,
      cells = surface.cells; // always served (push.surface._surface_view)
    var maxAbs = surface.view.max_abs[measure],
      heat = window.EdShell.heatColors();
    var tbl = '<table class="heat"><thead><tr><th class="hcorner">Strike</th>';
    exps.forEach(function (e, j) {
      // served: an expired column's words, else its streaming state's (the served words cover
      // every state)
      var title =
        e.expired_said != null ? e.expired_said : WORDS[surface.stream_by_expiry[e.expirationDate]];
      tbl +=
        '<th class="hexp' +
        (e.front ? " col-front" : "") +
        (e.expired ? " expired" : "") +
        '" data-col="' +
        j +
        '" title="' +
        escapeHtml(title) +
        '"><span class="d">' +
        escapeHtml(orDash(e.expirationDate_text)) + // served: the expiry as the column labels it
        '</span><span class="dte">' +
        escapeHtml(orDash(e.daysToExpiration_text)) + // served: EXPIRED, or Schwab's day count
        "</span></th>";
    });
    tbl += "</tr></thead><tbody>";
    cells
      .slice()
      .reverse()
      .forEach(function (row) {
        // highest strike at the top
        var mrow = _measureRow(row, measure);
        tbl +=
          "<tr" +
          (row.at_spot ? ' class="spotrow"' : "") +
          '><th class="hstrike' +
          (row.at_spot ? " spot" : "") +
          '">' +
          escapeHtml(orDash(row.strikePrice_text)) + // served
          "</th>";
        exps.forEach(function (e, j) {
          var v = mrow[j],
            st = cellStyle(v, maxAbs, heat);
          var cellState = row.stream[j],
            liveState = cellState ? cellState.state : null;
          var stateTitle = cellState && cellState.tooltip;
          tbl +=
            '<td class="hcell' +
            (e.front ? " col-front" : "") +
            (e.expired ? " expired" : "") +
            (liveState ? " state-" + liveState : "") +
            '" style="background:' +
            st.bg +
            ";color:" +
            st.fg +
            '" ' +
            (liveState ? 'data-cell-state="' + liveState + '" ' : "") +
            (stateTitle ? 'title="' + escapeHtml(stateTitle) + '" ' : "") +
            'data-strike="' +
            row.strikePrice +
            '" data-expiry="' +
            escapeHtml(e.expirationDate) +
            '" data-gex="' +
            (v == null ? "" : v) +
            '">' +
            (st.empty
              ? '<span class="absent">-</span>'
              : escapeHtml(orDash(row.text[measure][j]))) + // served text
            "</td>";
        });
        tbl += "</tr>";
      });
    tbl += "</tbody></table>";
    return tbl;
  }
  // the colour scale's two ends, by the measure shown
  var MEASURE_LEGEND = {
    gex: ["High<br>Call<br>GEX", "High<br>Put<br>GEX"],
    dex: ["High<br>Call<br>DEX", "High<br>Put<br>DEX"],
    oi: ["High<br>Open<br>Interest", "Low<br>Open<br>Interest"],
    strike_volume: ["High<br>Volume", "Low<br>Volume"],
  };
  function measureLegend(measure) {
    var legendPair = MEASURE_LEGEND[measure] || MEASURE_LEGEND.gex;
    var unsignedCls = measure === "oi" || measure === "strike_volume" ? " unsigned" : "";
    return (
      '<div class="heat-vlegend' +
      unsignedCls +
      '"><span class="bar"></span>' +
      '<span class="caps"><span class="t">' +
      legendPair[0] +
      '</span><span class="m">0</span>' +
      '<span class="b">' +
      legendPair[1] +
      "</span></span></div>"
    );
  }
  // the shared selection starts on the spot strike and the front expiry (never over a choice made)
  function startSelection(surface) {
    var spotRow = surface.cells.filter(function (c) {
      return c.at_spot;
    })[0];
    var front = surface.expirations.filter(function (e) {
      return e.front;
    })[0];
    if (window.EdShell.getState().selStrike == null && spotRow) {
      window.EdShell.setStrike(
        spotRow.strikePrice,
        window.EdShell.getExpiry() || (front ? front.expirationDate : null),
      );
    }
  }

  function applyStrikeHighlight(host) {
    host = host || document.getElementById("heatBody");
    if (!host) return;
    var sel = window.EdShell.getState().selStrike;
    host.querySelectorAll(".hcell.sel-strike").forEach(function (n) {
      n.classList.remove("sel-strike");
    });
    if (sel == null) return;
    host.querySelectorAll('.hcell[data-strike="' + sel + '"]').forEach(function (n) {
      n.classList.add("sel-strike");
    });
  }

  // how many expiry columns fit the panel at a legible width (a measurement of the page, sent with
  // the read; the server picks which columns)
  var MIN_COL_PX = 84,
    MAX_AUTO_COLS = 11,
    MIN_AUTO_COLS = 3;
  function autoColCount(host) {
    if (!host || !host.clientWidth) return MAX_AUTO_COLS; // not laid out yet
    var avail = host.clientWidth - 70 /* strike column */ - 64; /* magnitude legend */
    return window.EdDraw.fitCount(avail, MIN_COL_PX, MIN_AUTO_COLS, MAX_AUTO_COLS);
  }
  var escapeHtml = window.EdShell.esc,
    orDash = window.EdShell.orDash;

  // gamma, dex and oi are the same heatmap pane under three subview ids
  function _isGammaFamilySubview(sv) {
    return sv === "gamma" || sv === "dex" || sv === "oi";
  }
  function heatOn() {
    var s = window.EdShell.getState();
    return s.workspace === "options" && _isGammaFamilySubview(s.subview) && s.view === "heatmap";
  }
  // The heatmap is the `surface` panel (push.surface.gamma_surface) the program sends on the page's
  // socket while the heatmap is on, in the window it asks (the scope, its pan, the columns it
  // fits, the selected expiry or null for all), at once and each time the levels change. Nothing
  // received yet for the ticker on screen is '-'.
  function load() {
    var host = document.getElementById("heatBody");
    if (!host) return;
    var nextTicker = window.EdShell.getState().ticker; // the shell's: '' while none is chosen
    if (_panTicker !== nextTicker) {
      // a new ticker, in any view: the last one's grid leaves at once
      _pan.centre = null;
      _pan.shift = 0;
      _panTicker = nextTicker;
      _lastSurface = null;
      _lastRevision = null;
      paintChip(null);
      window.EdShell.placeholder(host, "-");
    }
    if (!heatOn()) {
      window.EdShell.showPanel("surface", null);
      return;
    }
    var params = window.EdShell.windowAtExpiry(_pan); // expiry null, none selected: every column
    params.cols = autoColCount(host);
    window.EdShell.showPanel("surface", params);
  }
  document.addEventListener("ed:panel", function (e) {
    var host = document.getElementById("heatBody");
    if (e.detail.type !== "surface" || !host || !heatOn()) return;
    try {
      renderSurface(host, e.detail);
    } catch (err) {
      // said, then reported
      window.EdShell.placeholder(host, window.EdShell.say("not_drawn", { what: "the surface" }));
      throw err;
    }
  });
  function rerender() {
    // a presentation change on the window on screen: no read needed
    var h = document.getElementById("heatBody");
    if (!h) return;
    _lastRevision = null;
    if (_lastSurface) renderSurface(h, _lastSurface);
  }

  document.addEventListener("ed:ticker", load);
  document.addEventListener("ed:view", load);
  document.addEventListener("ed:strike", function () {
    applyStrikeHighlight();
  });
  document.addEventListener("ed:theme", rerender);
  document.addEventListener("ed:measure", rerender);
  document.addEventListener("ed:expiry", load); // a new window: the server picks it
  document.addEventListener("ed:scope", load);
  document.addEventListener("ed:resize", load); // the columns it fits change with the width
})();
