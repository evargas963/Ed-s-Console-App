/* Trade Desk / Confluence Matrix. Draws the `confluence` panel. Computes nothing: every number,
   word, colour tone and level placement is served; the live price is the header's own row (one
   producer), drawn as one line at its place between the strikes (the drawing module places it). */
(function () {
  "use strict";

  var selectedStrike = null;
  var lastRows = [];
  var bound = false;
  // the selected ticker's price row, the header's own; null before its first
  var quote = null;
  // the strike the rows were last served centred on: asked with again, so the rows hold while the
  // price moves among them (the program centres them on the price once it leaves them)
  var centre = null;
  // the look-back the operator picked (a served choice's key); null until one is picked: the
  // program's own (5 minutes). Kept in this browser only, a convenience, never a value.
  var lookback = window.EdShell.pref("ed_cm_lookback", null);

  // the groups, read left to right by importance (decision 62), each with its columns and class,
  // and each column: its head, unit, what it is (hover), the served row keys of its text, shading
  // number, reason and hover, the served peak it shades against (the panel's `peaks`, by name), and
  // its cell's and head's classes (a group's last column has the edge)
  var GROUPS = [
    ["Pressure near the price", 3, "group edge"],
    ["Price and levels", 4, "group edge"],
    ["Gamma profile and levels", 2, "group edge"],
    ["Positioning (open interest)", 4, "group edge"],
    ["Second-order Greeks (charm, vanna, IV)", 4, "group edge"],
    ["Volume and flow", 5, "group edge"],
    ["Hedging flow (est.)", 1, "group"],
  ];
  var COLS = [
    {
      head: "Standing",
      unit: "0-100",
      record: true,
      title:
        "Standing pressure: the size already at the strike (open interest, total GEX: the calls' gamma exposure plus the puts'), each ranked among the strikes near the price, 0 to 100, and averaged. A size, not a direction.",
      text: "standing_pressure_text",
      value: "standing_pressure",
      peak: "standing_pressure",
      reason: "standing_pressure_reason",
      hover: "standing_pressure_hover",
      size: true,
    },
    {
      head: "Active",
      unit: "0-100",
      record: true,
      title:
        "Active pressure: what is trading at the strike in the look-back, its volume ranked among the strikes near the price, 0 to 100. A size, not a direction.",
      text: "active_pressure_text",
      value: "active_pressure",
      peak: "active_pressure",
      reason: "active_pressure_reason",
      hover: "active_pressure_hover",
      size: true,
    },
    {
      head: "Buying / selling",
      unit: "est.",
      record: true,
      title:
        "Order imbalance in the look-back: contracts bought less sold, over their sum (est.: Schwab sends no trade side).",
      text: "order_imbalance_text",
      value: "order_imbalance",
      peak: "order_imbalance",
      reason: "order_imbalance_reason",
      hover: "order_imbalance_hover",
      cls: "comp edge",
      th: "edge",
    },
    {
      head: "Strike",
      unit: "",
      title: "Listed strike.",
      text: "strikePrice_text",
      cls: "plain strike",
    },
    {
      head: "Δ pts",
      unit: "points",
      title: "Strike minus the live price.",
      text: "distance_text",
      cls: "plain",
    },
    {
      head: "σ",
      unit: "implied moves",
      title:
        "The distance in the expiry's implied moves: ln(strike / price) over its at-the-money volatility times the square root of the time left.",
      text: "sigma_text",
      cls: "plain",
    },
    {
      head: "Key levels here",
      unit: "",
      title: "The key levels nearest this strike, each at its own price; its hold rate on hover.",
      tags: true,
      cls: "plain tags edge",
      th: "edge",
    },
    {
      head: "Gamma if here",
      unit: "model",
      title:
        "The expiry's net gamma if the price were at this strike, on the convention: dealers long calls, short puts.",
      text: "gamma_here_text",
      value: "gamma_here",
      peak: "gamma_here",
      reason: "gamma_here_reason",
      hover: "gamma_here_hover",
    },
    {
      head: "Visits",
      unit: "bounced of hits",
      title: "Today's hits at the strike, and how many bounced 15 minutes later.",
      text: "visits_text",
      value: "visits",
      peak: "visits",
      size: true,
      reason: "visits_reason",
      hover: "visits_hover",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Net GEX",
      unit: "$ / 1%",
      title: "Net gamma exposure in dollars per 1% move.",
      text: "net_gex_text",
      value: "net_gex",
      peak: "net_gex",
      reason: "net_reason",
    },
    {
      head: "OI",
      unit: "contracts",
      title: "Open interest, calls and puts, as Schwab sent it.",
      text: "oi_text",
      value: "oi",
      peak: "oi",
      size: true,
      reason: "oi_reason",
      hover: "oi_hover",
    },
    {
      head: "ΔOI 1d",
      unit: "contracts",
      title: "Open interest less the prior day's capture of this expiry.",
      text: "oi_change_text",
      value: "oi_change",
      peak: "oi_change",
      reason: "oi_change_reason",
      hover: "oi_change_hover",
    },
    {
      head: "DEX",
      unit: "$",
      title: "Delta exposure in dollars.",
      text: "dex_text",
      value: "dex",
      peak: "dex",
      reason: "dex_reason",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Charm",
      unit: "shares/day · model",
      title: "The open interest's delta drift per day, in shares.",
      text: "charm_text",
      value: "charm",
      peak: "charm",
      reason: "charm_reason",
    },
    {
      head: "Vanna",
      unit: "$ / vol pt",
      title: "Vanna in dollars per volatility point.",
      text: "vanna_text",
      value: "vanna",
      peak: "vanna",
      reason: "vanna_reason",
    },
    {
      head: "IV",
      unit: "% · call / put",
      title:
        "Schwab's implied volatility of the call and of the put at the strike; a side whose bid is 0 reads \"-\". Shaded by the out-of-the-money side's.",
      text: "iv_legs_text",
      value: "iv",
      peak: "iv",
      size: true,
      reason: "iv_reason",
      hover: "iv_hover",
    },
    {
      head: "IV chg",
      unit: "vol pts · call / put · look-back",
      title:
        "The call's and the put's implied volatility now less at the look-back's start; shaded by the out-of-the-money side's.",
      text: "iv_change_legs_text",
      value: "iv_change",
      peak: "iv_change",
      reason: "iv_change_reason",
      hover: "iv_change_hover",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Volume",
      unit: "contracts",
      title: "Contracts traded at the strike, calls and puts.",
      text: "volume_text",
      value: "look_volume",
      peak: "look_volume",
      size: true,
      reason: "volume_reason",
      hover: "volume_hover",
    },
    {
      head: "Vol/OI",
      unit: "ratio",
      title: "Volume divided by open interest.",
      text: "vol_oi_text",
      value: "vol_oi",
      peak: "vol_oi",
      size: true,
      reason: "vol_oi_reason",
    },
    {
      head: "P/C vol",
      unit: "ratio",
      title: "Put volume divided by call volume. Above 1 is put-heavy.",
      text: "pc_vol_text",
      value: "pc_vol_lean",
      peak: "pc_vol_lean",
      reason: "pc_vol_reason",
    },
    {
      head: "Pace",
      unit: "vs 20 sessions",
      title: "The strike's volume in the look-back against the same time of day over 20 sessions.",
      text: "pace_text",
      value: "pace",
      peak: "pace",
      reason: "pace_reason",
      hover: "pace_hover",
    },
    {
      head: "Bought−sold",
      unit: "contracts · est.",
      title: "Contracts traded above the middle of the quote less below it, in the look-back.",
      text: "bought_sold_text",
      value: "bought_sold",
      peak: "bought_sold",
      reason: "bought_sold_reason",
      hover: "bought_sold_hover",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Flow",
      unit: "$ of stock · est.",
      title:
        "The stock the look-back's option trades would have the hedgers trade, on the convention.",
      text: "flow_text",
      value: "flow",
      peak: "flow",
      reason: "flow_reason",
      hover: "flow_hover",
    },
  ];

  // each column's share of the table's width, in 1700ths, one per column of COLUMNS in its order:
  // the approved design's (mock-up version 4, decision 63), with the three pressure columns that
  // took the Composite's place (decision 66) and room for a call's and a put's value side by
  // side. The stylesheet turns a share into a width, so all the columns fit the screen's width
  // (operator, message 150)
  var WIDTHS = [
    64, 56, 86, 62, 54, 50, 190, 78, 54, 82, 62, 66, 82, 74, 70, 96, 88, 72, 54, 50, 54, 84, 72,
  ];

  function state() {
    return window.EdShell.getState();
  }

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;

  // A cell's served text: one text, or a call's and a put's drawn side by side, a side not
  // known as "-".
  function said(text) {
    return Array.isArray(text) ? text.map(orDash).join(" / ") : text;
  }

  function isMatrix() {
    var st = state();
    return st.workspace === "trade-desk" && st.subview === "confluence";
  }

  // The matrix is the `confluence` panel (server.confluence) on the page's socket while this view
  // is on, at the page's one expiry choice (null, All Expirations: the program reads the front
  // expiry still open), at once and each time the chain or the levels change.
  function load() {
    window.EdShell.showPanel(
      "confluence",
      isMatrix()
        ? { expirationDate: window.EdShell.getExpiry(), lookback: lookback, centre: centre }
        : null,
    );
  }

  // the served look-back choices, the one in use marked on, and the window's served start
  function lookbackPicker(lb) {
    if (!lb) return "";
    return (
      '<span class="cm-lookback"><span>Look-back</span>' +
      lb.choices
        .map(function (c) {
          return (
            '<button type="button" data-lookback="' +
            esc(c.choice_key) +
            '"' +
            (c.on ? ' class="on" aria-pressed="true"' : ' aria-pressed="false"') +
            ">" +
            esc(c.text) +
            "</button>"
          );
        })
        .join("") +
      "<small>" +
      esc(orDash(lb.start_text || lb.reason)) +
      "</small></span>"
    );
  }

  document.addEventListener("ed:panel", function (e) {
    var d = e.detail;
    var box = document.getElementById("cmBody");
    if (d.type !== "confluence" || !box || !isMatrix()) return;
    if (d.failed != null) {
      box.innerHTML = '<div class="placeholder"><div class="sm">' + esc(d.failed) + "</div></div>";
      return;
    }
    draw(d);
    // the rows as served: ask with their centre from now on, so the next answers hold them
    var served = d.view ? d.view.centre : null;
    if (served !== centre) {
      centre = served;
      load();
    }
  });

  // the live price's line, at its place among the drawn rows (between the middles of the two
  // strikes that hold it), from the price row; none while the price lies outside the rows shown
  // or none has come
  function placeLine() {
    var line = document.getElementById("cmSpot"),
      wrap = document.getElementById("cmWrap");
    if (!line || !wrap) return;
    var within = wrap.getBoundingClientRect();
    var points = [];
    wrap.querySelectorAll("tr[data-i]").forEach(function (tr) {
      var row = lastRows[Number(tr.getAttribute("data-i"))];
      points.push({
        price: row.strikePrice,
        y: window.EdDraw.middleY(tr.getBoundingClientRect(), within),
      });
    });
    var y =
      quote && quote.LAST_PRICE != null ? window.EdDraw.priceY(quote.LAST_PRICE, points) : null;
    line.hidden = y == null;
    if (y != null) line.style.top = y + "px";
  }
  // every streamed price row: the selected ticker's moves the line at once, nothing else
  window.addEventListener("ed:quote_tick", function (e) {
    var q = e.detail;
    if (!q || q.ticker !== state().key) return;
    quote = q;
    if (isMatrix()) placeLine();
  });

  // a cell's shade: its served number against its column's served peak, by the shell's one
  // strength rule in the theme's colours; a peak with no size shades as zero
  function shade(value, peak, heat) {
    if (value == null) return "";
    var t = window.EdDraw.strength(value, peak);
    var c = t == null ? heat.zero : window.EdDraw.heatFill(value, peak, heat);
    return (
      ' style="background:rgb(' +
      c.join(",") +
      ");color:" +
      window.EdDraw.heatInk(c) +
      ";font-weight:" +
      window.EdDraw.heatWeight(t) +
      '"'
    );
  }

  function tagsCell(col, row) {
    var tags = Array.isArray(row.tags) ? row.tags : [];
    return (
      '<td class="' +
      col.cls +
      '">' +
      tags
        .map(function (t) {
          return (
            '<span class="cm-tag ' +
            esc(t.lane) +
            '" title="' +
            esc(t.hover) +
            '">' +
            esc(t.text) +
            "</span>"
          );
        })
        .join("") +
      "</td>"
    );
  }

  function cell(col, row, peaks, heat) {
    if (col.tags) return tagsCell(col, row);
    var shown = said(row[col.text]);
    var missing = shown == null || shown === "";
    var cls = [col.cls, missing ? "missing" : null].filter(Boolean).join(" ");
    var title = missing ? row[col.reason] : col.hover ? row[col.hover] : null;
    var peak = col.peak ? peaks[col.peak] : null;
    // a size has one colour, the theme's size hue; green and red are for a signed value alone
    var colors = col.size ? { pos: heat.size, neg: heat.size, zero: heat.zero } : heat;
    var paint = missing || !col.value ? "" : shade(row[col.value], peak, colors);
    return (
      '<td class="' +
      cls +
      '"' +
      (title ? ' title="' + esc(title) + '"' : "") +
      paint +
      ">" +
      (missing ? "-" : esc(shown)) +
      "</td>"
    );
  }

  // the selected strike's served readings, each with its served hover words
  function showDetail(row) {
    var detail = document.getElementById("cmDetail");
    if (!detail) return;
    if (!row) {
      detail.innerHTML =
        '<div class="eyebrow">Selected strike</div><p>' +
        esc(window.EdShell.pageWords.choose_strike) +
        "</p>";
      return;
    }
    var lines = [
      [
        "Standing pressure",
        row.standing_pressure_text,
        row.standing_pressure_hover || row.standing_pressure_reason,
      ],
      [
        "Active pressure",
        row.active_pressure_text,
        row.active_pressure_hover || row.active_pressure_reason,
      ],
      [
        "Buying / selling",
        row.order_imbalance_text,
        row.order_imbalance_hover || row.order_imbalance_reason,
      ],
      ["Gamma if here", row.gamma_here_text, row.gamma_here_hover || row.gamma_here_reason],
      ["Visits", row.visits_text, row.visits_hover || row.visits_reason],
      ["Open interest", row.oi_text, row.oi_hover || row.oi_reason],
      ["ΔOI 1d", row.oi_change_text, row.oi_change_hover || row.oi_change_reason],
      ["Volume", row.volume_text, row.volume_hover || row.volume_reason],
      ["IV", said(row.iv_legs_text), row.iv_hover || row.iv_reason],
      ["IV chg", said(row.iv_change_legs_text), row.iv_change_hover || row.iv_change_reason],
      ["Bought−sold", row.bought_sold_text, row.bought_sold_hover || row.bought_sold_reason],
      ["Flow", row.flow_text, row.flow_hover || row.flow_reason],
    ];
    var tags = (Array.isArray(row.tags) ? row.tags : []).map(function (t) {
      return "<li>" + esc(t.hover) + "</li>";
    });
    detail.innerHTML =
      '<div class="eyebrow">Selected strike</div><h2>' +
      esc(row.heading_said) +
      '</h2><dl class="cm-lines">' +
      lines
        .map(function (l) {
          return (
            "<dt>" +
            esc(l[0]) +
            "</dt><dd><b>" +
            esc(orDash(l[1])) +
            "</b>" +
            (l[2] ? " <span>" + esc(l[2]) + "</span>" : "") +
            "</dd>"
          );
        })
        .join("") +
      "</dl>" +
      (tags.length ? '<ul class="cm-taglist">' + tags.join("") + "</ul>" : "");
  }

  function onClick(e) {
    var box = document.getElementById("cmBody");
    if (!box || !box.contains(e.target)) return;
    var row = e.target.closest("tr[data-i]");
    if (!row) return;
    var picked = lastRows[Number(row.getAttribute("data-i"))];
    if (!picked) return;
    selectedStrike = picked.strikePrice;
    box.querySelectorAll("tr[data-i]").forEach(function (other) {
      other.classList.toggle("selected", other === row);
    });
    showDetail(picked);
  }

  function bind() {
    if (bound) return;
    var box = document.getElementById("cmBody");
    if (!box) return;
    bound = true;
    box.addEventListener("click", function (e) {
      var pickLb = e.target.closest("[data-lookback]");
      if (pickLb && box.contains(pickLb)) {
        lookback = pickLb.getAttribute("data-lookback");
        window.EdShell.setPref("ed_cm_lookback", lookback);
        load();
        return;
      }
      onClick(e);
    });
    box.addEventListener("keydown", function (e) {
      if ((e.key === "Enter" || e.key === " ") && e.target.closest("tr[data-i]")) {
        e.preventDefault();
        onClick(e);
      }
    });
  }

  // the served levels past the shown strikes (levels_above / levels_below), each after `arrow`
  function pastLevels(list, arrow) {
    return list
      .map(function (lv) {
        var words = [arrow, lv.text, "·", orDash(lv.distance_text), "·", orDash(lv.sigma_text)];
        return (
          '<span class="cm-past" title="' + esc(lv.hover) + '">' + esc(words.join(" ")) + "</span>"
        );
      })
      .join("");
  }

  // a served place along the map's axis (a percent) as the style that puts a mark there
  function along(mark) {
    return ' style="left:' + Number(mark.at_pct) + '%"';
  }

  // the served price map: the live price's line among the gamma zones, the expected range, each
  // side's highest-pressure strike as tall as its served score, and every key level at its own
  // price, those past the map's ends named beside it; `summary` is the pressure's served line
  function priceMap(m, summary) {
    if (!m) return summary ? '<div class="status" id="cmPressure">' + esc(summary) + "</div>" : "";
    var range = m.expected_range;
    var band =
      m.gamma_zones
        .map(function (z) {
          return (
            '<div class="cm-zone ' +
            esc(z.span_tone) +
            '" style="left:' +
            Number(z.from_pct) +
            "%;width:" +
            Number(z.width_pct) +
            '%">' +
            esc(z.span_said) +
            "</div>"
          );
        })
        .join("") +
      '<div class="cm-range" title="' +
      esc(range.span_said) +
      '" style="left:' +
      Number(range.from_pct) +
      "%;width:" +
      Number(range.width_pct) +
      '%"></div>' +
      m.map_levels
        .map(function (lv) {
          return '<i class="cm-level-tick"' + along(lv) + "></i>";
        })
        .join("") +
      m.sizes
        .map(function (s) {
          return (
            '<i class="cm-size" title="' +
            esc(s.size_hover) +
            '" style="left:' +
            Number(s.at_pct) +
            "%;height:" +
            Number(s.height_pct) +
            '%"></i>'
          );
        })
        .join("");
    return (
      '<figure class="cm-map"><div class="cm-map-plot"><div class="cm-map-band">' +
      band +
      "</div>" +
      m.ticks
        .map(function (t) {
          return '<span class="cm-axis"' + along(t) + ">" + esc(t.mark_said) + "</span>";
        })
        .join("") +
      '<div class="cm-map-price" style="left:' +
      Number(m.price_at_pct) +
      '%"><span data-live-price></span></div></div><div class="cm-map-levels" id="cmMapLevels">' +
      m.map_levels
        .map(function (lv) {
          return (
            '<span class="cm-level" title="' +
            esc(lv.mark_hover) +
            '"' +
            along(lv) +
            ">" +
            esc(lv.mark_said) +
            "</span>"
          );
        })
        .join("") +
      '</div><div class="offscreen">' +
      pastLevels(m.levels_low, "←") +
      pastLevels(m.levels_high, "→") +
      "</div><figcaption><span>" +
      esc(range.span_said) +
      "</span>" +
      (summary ? '<span id="cmPressure">' + esc(summary) + "</span>" : "") +
      "</figcaption></figure>"
    );
  }

  // the map's level names, each under its own tick, in the price order the program serves: one
  // that would run into a name before it drops to the next line down, so every name is read whole
  function placeLevels() {
    var box = document.getElementById("cmMapLevels");
    if (!box) return;
    var ends = [];
    Array.prototype.forEach.call(box.children, function (name) {
      var rect = name.getBoundingClientRect();
      var line = 0;
      while (line < ends.length && rect.left < ends[line] + 8) line++;
      ends[line] = rect.right;
      name.style.top = line * 17 + "px";
    });
    box.style.height = ends.length * 17 + "px";
  }

  function headline(h, m, summary) {
    if (!h) return "";
    return (
      '<section class="cm-headline" aria-label="The kind of move"><div class="cm-read"><div>' +
      '<div class="cm-kind ' +
      esc(h.tone) +
      '">' +
      esc(orDash(h.text)) +
      (h.estimate_said ? " <small>" + esc(h.estimate_said) + "</small>" : "") +
      "</div><p>" +
      esc(orDash(h.move_note)) +
      "</p>" +
      (h.grade_text ? '<p class="cm-grade">' + esc(h.grade_text) + "</p>" : "") +
      "</div>" +
      (h.record ? '<p class="cm-record">Record: ' + esc(h.record) + "</p>" : "") +
      "</div>" +
      priceMap(m, summary) +
      '<div class="cm-families">' +
      (Array.isArray(h.families) ? h.families : [])
        .map(function (f) {
          return (
            '<div class="cm-family ' +
            esc(f.tone) +
            '"><div class="eyebrow">' +
            esc(f.title) +
            "</div><div>" +
            esc(f.text) +
            "</div></div>"
          );
        })
        .join("") +
      "</div></section>"
    );
  }

  function cards(list) {
    return (Array.isArray(list) ? list : [])
      .map(function (c) {
        // the live price's card: the header's own row, painted by the shell (its price, and its
        // trade time or why it is not live)
        if (c.live_price)
          return (
            '<div class="stat"><label>' +
            esc(c.label) +
            "</label><strong data-live-price></strong><small data-live-price-when></small></div>"
          );
        return (
          '<div class="stat"' +
          (c.hover ? ' title="' + esc(c.hover) + '"' : "") +
          "><label>" +
          esc(c.label) +
          '</label><strong class="' +
          esc(c.tone) +
          '">' +
          esc(orDash(c.value_text)) +
          "</strong>" +
          (c.sub ? "<small>" + esc(c.sub) + "</small>" : "") +
          "</div>"
        );
      })
      .join("");
  }

  // the row that stays selected across redraws: the one chosen while it is drawn, else the row at
  // the price, else the first; none with no row
  function keptRow(rows) {
    var kept = null;
    rows.forEach(function (r) {
      if (r.strikePrice === selectedStrike) kept = r;
    });
    if (kept == null) {
      rows.forEach(function (r) {
        if (r.spot_line && kept == null) kept = r;
      });
      if (kept == null && rows.length) kept = rows[0];
      selectedStrike = kept == null ? null : kept.strikePrice;
    }
    return kept;
  }

  function draw(body) {
    var box = document.getElementById("cmBody");
    if (!box) return;
    bind();
    // the expiry the program read, as served (the one chosen, else the front one still open)
    var pick = body.expirationDate_text
      ? '<span class="cm-exp">Expiry ' + esc(body.expirationDate_text) + "</span>"
      : "";
    var rows = Array.isArray(body.rows) ? body.rows : [];
    var peaks = body.peaks,
      heat = window.EdShell.heatColors();
    lastRows = rows;
    var kept = keptRow(rows);
    var status = body.available ? orDash(body.status_text) : orDash(body.reason);
    var heads =
      "<tr>" +
      GROUPS.map(function (g) {
        return '<th class="' + g[2] + '" colspan="' + g[1] + '">' + esc(g[0]) + "</th>";
      }).join("") +
      "</tr><tr>" +
      COLS.map(function (col) {
        // a pressure column's head says the record's served word for this ticker beside its
        // unit, and its hover the served record after what the column is
        var unit = col.record ? col.unit + " · " + orDash(body.pressure_record) : col.unit;
        var title = col.record ? col.title + " " + orDash(body.pressure_record_hover) : col.title;
        return (
          '<th tabindex="0"' +
          (title ? ' title="' + esc(title) + '"' : "") +
          (col.th ? ' class="' + col.th + '"' : "") +
          ">" +
          esc(col.head) +
          (unit ? "<small>" + esc(unit) + "</small>" : "") +
          "</th>"
        );
      }).join("") +
      "</tr>";
    var bodyRows = "";
    rows.forEach(function (row, i) {
      bodyRows +=
        '<tr tabindex="0" class="data-row' +
        (row.strikePrice === selectedStrike ? " selected" : "") +
        '" data-i="' +
        i +
        '">' +
        COLS.map(function (col) {
          return cell(col, row, peaks, heat);
        }).join("") +
        "</tr>";
    });
    var notes = Array.isArray(body.notes) ? body.notes : [];
    var cols = WIDTHS.map(function (w) {
      return '<col style="width:calc(100% * ' + w + ' / 1700)">';
    }).join("");
    var table = rows.length
      ? '<div class="frame" id="cmFrame"><div class="matrix-wrap" id="cmWrap"><table><colgroup>' +
        cols +
        "</colgroup><thead>" +
        heads +
        '</thead><tbody id="cmRows">' +
        bodyRows +
        '</tbody></table><div class="cm-spot" id="cmSpot" hidden><span data-live-price></span>' +
        "</div></div></div>"
      : '<div class="status">' + esc(orDash(body.reason)) + "</div>";
    box.innerHTML =
      '<div class="cm-page">' +
      headline(body.kind_of_move, body.price_map, body.pressure_summary) +
      '<div class="summary">' +
      cards(body.cards) +
      '</div><div class="status"><span>' +
      esc(status) +
      "</span>" +
      lookbackPicker(body.lookback) +
      pick +
      "</div>" +
      '<div class="offscreen" id="cmAbove">' +
      pastLevels(body.levels_above, "↑") +
      "</div>" +
      table +
      '<div class="offscreen" id="cmBelow">' +
      pastLevels(body.levels_below, "↓") +
      '</div><div class="legend"><span>Read first, left to right by importance: the pressure near the price, where the strike is, what the hedging does there, the positions behind it, how time and volatility move them, the trading, and last the hedging-flow estimate.</span><span>Heat: each cell from the zero colour toward green (+) or red (−) by its value against its column\'s largest on the expiry; the pressure scores, open interest, volume, Vol/OI, IV and Visits are size only (blue, a score against 100); P/C red put-heavy, green call-heavy. est. and model rest on the convention: dealers long calls, short puts.</span></div><div class="detail" id="cmDetail"></div>' +
      (notes.length ? '<p class="foot">' + esc(notes.join(" ")) + "</p>" : "") +
      "</div>";
    showDetail(kept);
    window.EdShell.paintLivePrice(box);
    placeLevels();
    placeLine();
  }

  // the view opened again keeps its rows where they were (the program centres them on the price
  // once it has left them)
  document.addEventListener("ed:view", function () {
    selectedStrike = null;
    load();
  });
  // a new expiry chosen is a new matrix: its own strikes, around the price
  document.addEventListener("ed:expiry", function () {
    selectedStrike = null;
    centre = null;
    load();
  });
  document.addEventListener("ed:ticker", function () {
    selectedStrike = null;
    centre = null;
    quote = null;
    var box = document.getElementById("cmBody");
    if (box) window.EdShell.placeholder(box, "-"); // the last ticker's matrix is not this one's
    load();
  });
})();
