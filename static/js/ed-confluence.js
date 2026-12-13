/* Trade Desk / Confluence Matrix. Draws the `confluence` panel. Computes nothing: every number,
   word, colour tone and level placement is served; the live price is the header's own row (one
   producer), drawn as one line at its place between the strikes (the drawing module places it). */
(function () {
  "use strict";

  var selectedStrike = null;
  var lastRows = [];
  // the served peaks each column shades against, by name
  var lastPeaks = {};
  // the answer last drawn, drawn again when the scope changes
  var lastBody = null;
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
    ["Probability (est.)", 3, "group edge"],
    ["To get through this price", 3, "group edge"],
    ["Price and levels", 4, "group edge"],
    ["Must trade if the price gets here (est.)", 3, "group edge"],
    ["Must trade by the close · all open expiries (est.)", 2, "group edge"],
    ["If volatility moves", 1, "group edge"],
    ["Flow now", 4, "group edge"],
    ["Resting", 1, "group edge"],
    ["Context, no obligation attached", 8, "group"],
  ];
  var COLS = [
    {
      head: "Probability of touch",
      unit: "% by the close · next 15 min",
      title:
        "The probability of a touch: that the price trades at this strike before today's close (the bar and the first number) and within the next 15 minutes (the thin bar and the second number). The tick is the plain odds: the move the options imply, with no dealers and no flow. The score stretches that move by the amplifier at the price and leans it by what must trade by the close. est., not yet graded.",
      text: "touch_close_text",
      value: "touch_close",
      peak: "touch_close",
      reason: "touch_reason",
      bar: "odds",
    },
    {
      head: "Edge",
      unit: "points",
      title:
        "The probability of touch less the plain odds, in points: what the dealers and the flow add to or take from the odds the options alone imply.",
      text: "touch_edge_text",
      reason: "touch_reason",
    },
    {
      head: "Hold if touched",
      unit: "%",
      title:
        "The odds that the price, once it trades at this strike, does not go on to the next strike out by the close: from this strike's own amplifier. est., not yet graded.",
      text: "hold_if_touched_text",
      value: "hold_if_touched",
      peak: "hold_if_touched",
      reason: "hold_if_touched_reason",
      bar: "size",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Hold score",
      unit: "0-100 · in dollars",
      title:
        "The share of the dollars standing between the price and this strike that what must trade by the close does not cover: 100, nothing pushes at it; 0, the push covers it all, or the dealers themselves carry the price here. Every part is dollars of stock and none is given a weight; they are on the cell's hover, with the odds of the price touching the strike by the close. est.",
      text: "hold_score_text",
      value: "hold_score",
      peak: "hold_score",
      reason: "hold_score_reason",
      hover: "hold_score_hover",
      size: true,
    },
    {
      head: "Dollars",
      unit: "dealers + traded here",
      title:
        "The dollars it takes to move the price 0.1% through the strike: what the market traded for such a move here, plus what the dealers trade against it, less what they trade with it. Where the dealers trade with the move by more than the market traded, it says what they add. est.",
      text: "to_get_through_text",
      reason: "to_get_through_reason",
    },
    {
      head: "Read",
      unit: "",
      title:
        "Stalls: the dealers trade against a move here at least as much as the market itself absorbs. Slows: they trade against it, by less. Runs: they trade with it. est., on the convention: dealers long calls, short puts.",
      text: "hold_read_text",
      value: "hold_read",
      peak: "hold_read",
      reason: "to_get_through_reason",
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
      head: "Dealers must",
      unit: "$ per 0.1% move",
      title:
        "What the dealers must trade to stay hedged as the price moves 0.1% through this strike, away from the live price: the expiry's gamma if the price were here, on the convention: dealers long calls, short puts.",
      text: "dealer_hedge_text",
      value: "dealer_hedge",
      peak: "dealer_hedge",
      reason: "dealer_hedge_reason",
      hover: "gamma_here_hover",
      bar: "signed",
    },
    {
      head: "Traded here",
      unit: "$ per 0.1% move",
      title:
        "The dollars the market traded for each 0.1% the price moved while it was nearest this strike, over the regular-hours 1-minute bars of the last 20 sessions. est.",
      text: "traded_per_move_text",
      value: "traded_per_move",
      peak: "traded_per_move",
      reason: "traded_per_move_reason",
      bar: "size",
    },
    {
      head: "Amplifier",
      unit: "×1 = neutral",
      title:
        "The market's own share of the dollars to get through: under 1 the dealers' hedging dampens a move here, over 1 it adds to it. ×10+ : ten times or more, or no bound at all (the dealers add at least all the market absorbs).",
      text: "amplifier_text",
      value: "hold_read",
      peak: "hold_read",
      reason: "amplifier_reason",
      hover: "amplifier_reason",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Delta decay",
      unit: "charm · $ to the close",
      title:
        "What the dealers must trade by today's regular close as their options' deltas decay, the price standing still: the strike's net charm over the time left, on the convention.",
      text: "decay_to_close_text",
      value: "decay_to_close",
      peak: "decay_to_close",
      reason: "decay_to_close_reason",
      bar: "signed",
    },
    {
      head: "Today's expiry",
      unit: "hedge unwind · $",
      title:
        "For an expiry that settles today: what the dealers must trade by its settlement as each contract's delta ends at 0 or 1, the price standing still, on the convention.",
      text: "expiry_unwind_text",
      value: "expiry_unwind",
      peak: "expiry_unwind",
      reason: "expiry_unwind_reason",
      bar: "signed",
      cls: "edge",
      th: "edge",
    },
    {
      head: "Per −1 IV point",
      unit: "vanna · $",
      title:
        "What the dealers must trade if implied volatility falls one point: the strike's vanna, on the convention.",
      text: "vanna_trade_text",
      value: "vanna_trade",
      peak: "vanna",
      reason: "vanna_trade_reason",
      bar: "signed",
      cls: "edge",
      th: "edge",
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
    {
      head: "Pace",
      unit: "vs 20 sessions",
      title: "The strike's volume in the look-back against the same time of day over 20 sessions.",
      text: "pace_text",
      reason: "pace_reason",
      hover: "pace_hover",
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
      head: "Option book",
      unit: "to buy / to sell",
      title:
        "Contracts resting to buy and to sell on Schwab's option books at the strike, the call's and the put's together.",
      counts: ["option_book_bid", "option_book_ask"],
      reason: "option_book_reason",
      hover: "option_book_hover",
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
  ];

  // the columns of the first group, the score: drawn in the first view alone; a machine without
  // the page's narrow font has no room for them past it (measured: the 26 other columns fill a
  // 1920px window there)
  var SCORE_COLS = 3;
  // each column's share of the table's width past the first view (Wider), one per column after
  // the score in its order: the approved design's (the obligations mock-up, operator, messages
  // 172 to 180). The stylesheet turns a share into a width, so the columns drawn fit the
  // screen's width (operator, message 150)
  var WIDTHS = [
    52, 64, 50, 56, 46, 50, 176, 92, 76, 62, 86, 86, 66, 84, 60, 58, 54, 90, 70, 62, 66, 68, 70, 72,
    44, 42,
  ];
  // the shares' sums: Wider's, and the first view's
  var WIDTHS_WIDER = 1802,
    FIRST_SHARES = 1410;

  // the first view, the page the operator agreed (message 282): the strike, its score, why (the
  // strike's feedback, the dealers' position) and its key levels; every other column is past it
  // (Wider). Each column by its head: its share of the width, whether it ends its group, and
  // what it draws here beside its words (the dollars to get through as a bar)
  var FIRST_GROUPS = [
    ["Price", 2, "group edge"],
    ["The score: ahead, to the close (est.)", 4, "group edge"],
    ["Why: the strike's feedback (est.)", 3, "group edge"],
    ["Why: dealer position", 1, "group edge"],
    ["Context", 1, "group"],
  ];
  var FIRST = [
    ["Strike", 60, false],
    ["Δ pts", 60, true],
    ["Probability of touch", 190, false],
    ["Edge", 60, false],
    ["Hold if touched", 130, false],
    ["Read", 70, true],
    ["Dollars", 150, false, { value: "to_get_through", peak: "to_get_through", bar: "size" }],
    ["Dealers must", 150, false],
    ["Amplifier", 130, true, { value: "amplifier_place", bar: "gauge" }],
    ["Bought−sold", 150, true, { bar: "signed" }],
    ["Key levels here", 260, false],
  ];

  // a column as the first view draws it: itself, ending its group or not, with what it adds
  function firstCol(entry) {
    var col = COLS.filter(function (c) {
      return c.head === entry[0];
    })[0];
    var cls = [col.cls]
      .filter(Boolean)
      .join(" ")
      .split(" ")
      .filter(function (word) {
        return word && word !== "edge";
      })
      .concat(entry[2] ? ["edge"] : [])
      .join(" ");
    return Object.assign({}, col, entry[3], { cls: cls, th: entry[2] ? "edge" : "" });
  }

  // the columns a view draws, their groups and their shares of the width
  function viewOf(wide) {
    return wide
      ? {
          groups: GROUPS.slice(1),
          cols: COLS.slice(SCORE_COLS),
          widths: WIDTHS,
          shares: WIDTHS_WIDER,
        }
      : {
          shares: FIRST_SHARES,
          groups: FIRST_GROUPS,
          cols: FIRST.map(firstCol),
          widths: FIRST.map(function (entry) {
            return entry[1];
          }),
        };
  }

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
  // the live price on the road (the car): at its place between the middles of the two strikes'
  // cells that hold it, from the price row; none while it lies outside the road or none has come
  function placeCar() {
    var car = document.getElementById("cmCar"),
      plot = document.getElementById("cmRoadPlot");
    if (!car || !plot) return;
    var within = plot.getBoundingClientRect();
    var points = [];
    plot.querySelectorAll("[data-strike]").forEach(function (el) {
      // the cells run from the lowest strike; the place is read highest first
      points.unshift({
        price: Number(el.getAttribute("data-strike")),
        y: window.EdDraw.middleX(el.getBoundingClientRect(), within),
      });
    });
    var x =
      quote && quote.LAST_PRICE != null ? window.EdDraw.priceY(quote.LAST_PRICE, points) : null;
    car.hidden = x == null;
    if (x != null) car.style.left = x + "px";
  }
  // every streamed price row: the selected ticker's moves the line and the car at once
  window.addEventListener("ed:quote_tick", function (e) {
    var q = e.detail;
    if (!q || q.ticker !== state().key) return;
    quote = q;
    if (isMatrix()) {
      placeLine();
      placeCar();
    }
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
    // served counts, known together, are turned into their text here, the one way (EdFormat), and
    // drawn side by side; every other text is served
    var held = col.counts && row[col.counts[0]] != null;
    var shown = col.counts
      ? held
        ? said(
            col.counts.map(function (key) {
              return window.EdFormat.count(row[key]);
            }),
          )
        : null
      : said(row[col.text]);
    var missing = shown == null || shown === "";
    var cls = [col.cls, missing ? "missing" : null].filter(Boolean).join(" ");
    var title = missing ? row[col.reason] : col.hover ? row[col.hover] : null;
    var peak = col.peak ? peaks[col.peak] : null;
    // a size has one colour, the theme's size hue; green and red are for a signed value alone
    var colors = col.size ? { pos: heat.size, neg: heat.size, zero: heat.zero } : heat;
    var paint = missing || !col.value || col.bar ? "" : shade(row[col.value], peak, colors);
    return (
      '<td class="' +
      cls +
      '"' +
      (title ? ' title="' + esc(title) + '"' : "") +
      paint +
      ">" +
      (missing ? "-" : content(col, row, peak, shown)) +
      "</td>"
    );
  }

  // a known cell's content: its bar, when its column has one, and its words
  function content(col, row, peak, shown) {
    if (col.bar === "odds") return oddsBar(row, peak);
    if (col.bar === "gauge") return gauge(row) + esc(shown);
    return (col.bar ? cellBar(col.bar, row[col.value], peak) : "") + esc(shown);
  }

  // a strike's amplifier as a dot on its gauge, at its served place: left of the middle (×1) the
  // dealers dampen a move there, right of it they add to it; the dot's colour is the served read
  function gauge(row) {
    return (
      '<span class="cm-gauge"><i class="cm-gauge-dot ' +
      window.EdDraw.bySign(row.hold_read, "pos", "neg", "pos") +
      '" style="left:' +
      Number(row.amplifier_place) +
      '%"></i></span>'
    );
  }

  // the probability of touch as a bar: its length the served odds by the close against the
  // column's served peak, a tick at the served plain odds, the served odds within 15 minutes as a
  // thinner bar under it, and the two served numbers beside them
  function oddsBar(row, peak) {
    function at(key) {
      return window.EdDraw.pct(window.EdDraw.barWidth(row[key], peak));
    }
    return (
      '<span class="cm-odds"><i class="cm-odds-close" style="width:' +
      at("touch_close") +
      '"></i><i class="cm-odds-base" style="left:' +
      at("touch_baseline") +
      '"></i><i class="cm-odds-near" style="width:' +
      at("touch_near") +
      '"></i></span>' +
      esc(row.touch_close_text) +
      ' <span class="cm-near">' +
      esc(orDash(row.touch_near_text)) +
      "</span>"
    );
  }

  // a cell's bar beside its words: its length the served number against the column's served
  // peak. A signed one grows left of the middle to sell and right of it to buy; a size from
  // the left.
  function cellBar(kind, value, peak) {
    var bar =
      '<i class="cm-insize" style="width:' +
      window.EdDraw.pct(window.EdDraw.barWidth(value, peak)) +
      '"></i>';
    if (kind === "size") return '<span class="cm-inbar size">' + bar + "</span>";
    var side = window.EdDraw.bySign(value, "pos", "neg", "");
    return (
      '<span class="cm-inbar"><span class="cm-half neg">' +
      (side === "neg" ? bar : "") +
      '</span><span class="cm-half pos">' +
      (side === "pos" ? bar : "") +
      "</span></span>"
    );
  }

  // the selected strike as a picture: its readings, its place in the shown strikes' net gamma, and
  // its calls against its puts; every word and number served
  function showDetail(row) {
    var detail = document.getElementById("cmDetail");
    if (!detail) return;
    pickTile(row);
    if (!row) {
      detail.innerHTML =
        '<div class="eyebrow">Selected strike</div><p>' +
        esc(window.EdShell.pageWords.choose_strike) +
        "</p>";
      return;
    }
    // the readings no bar draws, each its served words, what it is on hover
    var facts = [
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
      ["Visits", row.visits_text, row.visits_hover || row.visits_reason],
      ["ΔOI 1d", row.oi_change_text, row.oi_change_hover || row.oi_change_reason],
      ["Gamma if here", row.gamma_here_text, row.gamma_here_hover || row.gamma_here_reason],
      ["Charm, shares a day", row.charm_text, row.charm_reason],
      ["Vanna, $ a vol point", row.vanna_text, row.vanna_reason],
      [
        "IV change, call / put",
        said(row.iv_change_legs_text),
        row.iv_change_hover || row.iv_change_reason,
      ],
    ];
    var tags = (Array.isArray(row.tags) ? row.tags : []).map(function (t) {
      return "<li>" + esc(t.hover) + "</li>";
    });
    detail.innerHTML =
      '<div class="cm-pick"><div><div class="eyebrow">Selected strike</div><h2>' +
      esc(row.heading_said) +
      '</h2><dl class="cm-facts">' +
      facts
        .map(function (f) {
          return (
            "<dt>" +
            esc(f[0]) +
            "</dt><dd" +
            (f[2] ? ' title="' + esc(f[2]) + '"' : "") +
            ">" +
            esc(orDash(f[1])) +
            "</dd>"
          );
        })
        .join("") +
      "</dl>" +
      (tags.length ? '<ul class="cm-taglist">' + tags.join("") + "</ul>" : "") +
      "</div>" +
      profile(row) +
      '<div class="cm-legs"><div class="eyebrow">Calls against puts at this strike</div>' +
      legsBar("Open interest", row.oi_legs, row.oi_hover || row.oi_reason) +
      legsBar("Options volume today", row.volume_legs, row.volume_hover) +
      '<p class="cm-key"><span><i class="calls"></i>Calls</span><span><i class="puts"></i>Puts' +
      "</span></p></div>" +
      KEY +
      "</div>";
  }

  // what the cells' colours say, in place of a paragraph under the table
  var KEY =
    '<div><div class="eyebrow">Colour key</div><ul class="cm-key">' +
    '<li><i class="size"></i>Size only: hold score, traded here, open interest, volume, Vol/OI, IV, Visits</li>' +
    '<li><i class="pos"></i>Must buy, Stalls, a positive value, or P/C call-heavy</li>' +
    '<li><i class="neg"></i>Must sell, Runs, a negative value, or P/C put-heavy</li>' +
    "<li>Each cell shades by its value against its column's largest on the expiry</li>" +
    "<li>est. and model rest on the convention: dealers long calls, short puts</li>" +
    "<li>Hover a head or a cell for what it is</li></ul></div>";

  // the shown strikes' net gamma, one bar a strike: its length the served number against the
  // column's served peak (the cell's own shade rule), left of the middle below zero and right of
  // it above; the selected strike marked, and the strike the price line sits at
  function profile(picked) {
    return (
      '<figure class="cm-profile"><figcaption class="eyebrow">Net gamma by strike · $ per 1% ' +
      "move</figcaption>" +
      lastRows
        .map(function (r) {
          var side = window.EdDraw.bySign(r.net_gex, "pos", "neg", "");
          var bar =
            '<i style="width:' +
            window.EdDraw.pct(window.EdDraw.barWidth(r.net_gex, lastPeaks.net_gex)) +
            '"></i>';
          return (
            '<div class="cm-bar' +
            (r === picked ? " on" : "") +
            (r.spot_line ? " at-price" : "") +
            '"><span>' +
            esc(r.strikePrice_text) +
            '</span><span class="cm-half neg">' +
            (side === "neg" ? bar : "") +
            '</span><span class="cm-half pos">' +
            (side === "pos" ? bar : "") +
            "</span><span" +
            (r.net_reason ? ' title="' + esc(r.net_reason) + '"' : "") +
            ">" +
            esc(orDash(r.net_gex_text)) +
            "</span></div>"
          );
        })
        .join("") +
      "</figure>"
    );
  }

  // a strike's calls against its puts as one split bar, each part as wide as its served count
  // (the browser shares the width by the two counts), the counts above it in the page's one
  // format; "-" when the parts are not known
  function legsBar(name, legs, hover) {
    var texts = Array.isArray(legs) ? legs.map(window.EdFormat.count) : null;
    return (
      '<div class="cm-leg"' +
      (hover ? ' title="' + esc(hover) + '"' : "") +
      "><span>" +
      esc(name) +
      "</span><b>" +
      esc(orDash(said(texts))) +
      "</b>" +
      (texts
        ? '<div class="cm-split"><i class="calls" style="flex-grow:' +
          Number(legs[0]) +
          '"></i><i class="puts" style="flex-grow:' +
          Number(legs[1]) +
          '"></i></div>'
        : "") +
      "</div>"
    );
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
  function priceMap(m, summary, facts) {
    if (!m) return summary ? '<div class="status" id="cmPressure">' + esc(summary) + "</div>" : "";
    var range = m.expected_range;
    return (
      '<figure class="cm-map">' +
      mapPlot(m, null) +
      '<div class="cm-map-levels" id="cmMapLevels">' +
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
      "</div><figcaption><span data-live-price-when></span><span>" +
      esc(range.span_said) +
      "</span>" +
      (summary ? '<span id="cmPressure">' + esc(summary) + "</span>" : "") +
      (Array.isArray(facts) ? facts : [])
        .map(function (c) {
          // a card the map does not draw (the program marks those it does), in one line
          if (c.on_price_map) return "";
          return (
            '<span class="cm-fact"' +
            (c.hover ? ' title="' + esc(c.hover) + '"' : "") +
            ">" +
            esc(c.label) +
            " <b>" +
            esc(orDash(c.value_text)) +
            "</b>" +
            (c.sub ? " " + esc(c.sub) : "") +
            "</span>"
          );
        })
        .join("") +
      "</figcaption></figure>"
    );
  }

  // the map's plot: the gamma zones, the expected range, each key level's tick (its name on
  // hover) and each side's highest-pressure strike, over the axis, with the live price's line;
  // `lean`: the served stretch the net hedging flow carries the price by the close, or none
  function mapPlot(m, lean) {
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
      (lean
        ? '<div class="cm-lean ' +
          esc(lean.span_tone) +
          '" style="left:' +
          Number(lean.from_pct) +
          "%;width:" +
          Number(lean.width_pct) +
          '%"><span class="cm-lean-said ' +
          esc(lean.span_tone) +
          '">' +
          esc(lean.span_said) +
          "</span></div>"
        : "") +
      m.map_levels
        .map(function (lv) {
          return '<i class="cm-level-tick" title="' + esc(lv.mark_said) + '"' + along(lv) + "></i>";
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
      '<div class="cm-map-plot"><div class="cm-map-band">' +
      band +
      "</div>" +
      m.ticks
        .map(function (t) {
          return '<span class="cm-axis"' + along(t) + ">" + esc(t.mark_said) + "</span>";
        })
        .join("") +
      '<div class="cm-map-price" style="left:' +
      Number(m.price_at_pct) +
      '%"><span data-live-price></span></div></div>'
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

  // one tile of the obligations' headline: its label, its served words, and why they are "-"
  function tile(label, text, extra) {
    return (
      '<div class="cm-tile"><small>' +
      esc(label) +
      "</small><b>" +
      esc(orDash(text)) +
      "</b>" +
      extra +
      "</div>"
    );
  }

  // what must trade by the close, over every strike of the expiry: the net in words, the
  // pressure score, the nearest stall and run, and each line of the ledger with its bar; every
  // word and number served (calc.obligations.summary)
  function must(o) {
    if (!o) return "";
    var lines = (Array.isArray(o.lines) ? o.lines : [])
      .map(function (l) {
        return (
          '<div class="cm-line"' +
          (l.owed_reason ? ' title="' + esc(l.owed_reason) + '"' : "") +
          "><span>" +
          esc(l.owed_by) +
          "</span>" +
          cellBar("signed", l.owed, o.ledger_peak) +
          "<b>" +
          esc(orDash(l.owed_text)) +
          "</b></div>"
        );
      })
      .join("");
    return (
      '<section class="cm-must" id="cmMust" aria-label="What must trade"><div><div class="cm-net ' +
      window.EdDraw.bySign(o.by_close, "pos", "neg", "") +
      '"' +
      (o.by_close_reason ? ' title="' + esc(o.by_close_reason) + '"' : "") +
      ">" +
      esc(orDash(o.by_close_text)) +
      " <small>est.</small></div>" +
      (o.by_close_share_text ? "<p>" + esc(o.by_close_share_text) + "</p>" : "") +
      '<p id="cmOptionFlow"' +
      (o.option_flow_reason ? ' title="' + esc(o.option_flow_reason) + '"' : "") +
      ">Option flow today: " +
      esc(orDash(o.option_flow_text)) +
      (o.option_flow_known_text ? " · " + esc(o.option_flow_known_text) : "") +
      "</p>" +
      '<div class="cm-tiles">' +
      tile(
        "Pressure score · −100 sell to +100 buy",
        o.pressure_score_text,
        cellBar("signed", o.pressure_score, 100) +
          '<small id="cmPressureParts">' +
          esc(o.pressure_parts_text) +
          "</small>",
      ) +
      tile("Nearest stall", o.stalls_text, "") +
      tile("Nearest run", o.runs_text, "") +
      '</div></div><div class="cm-ledger"><div class="eyebrow">Must trade by a time, even if the ' +
      "price stands still</div>" +
      lines +
      "</div></section>"
    );
  }

  function headline(h, m, summary, facts) {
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
      priceMap(m, summary, facts) +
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

  // a part the price map already draws: nothing while a map is served, itself with none
  function unlessMapped(map, html) {
    return map ? "" : html;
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

  // two served counts side by side with one bar split between them, each part as wide as its
  // count (the browser shares the width), in the page's one count format; "-" with none
  function pairBar(pair, classes) {
    if (!Array.isArray(pair) || pair[0] == null || pair[1] == null) return "<b>-</b>";
    return (
      "<b>" +
      esc(window.EdFormat.count(pair[0])) +
      '</b><span class="cm-split"><i class="' +
      classes[0] +
      '" style="flex-grow:' +
      Number(pair[0]) +
      '"></i><i class="' +
      classes[1] +
      '" style="flex-grow:' +
      Number(pair[1]) +
      '"></i></span><b>' +
      esc(window.EdFormat.count(pair[1])) +
      "</b>"
    );
  }

  // one tile of the strip under the road: its label, its drawn value, what it is on hover
  function stripTile(id, label, html, hover) {
    return (
      '<div class="cm-strip-tile" id="' +
      id +
      '"' +
      (hover ? ' title="' + esc(hover) + '"' : "") +
      "><small>" +
      esc(label) +
      "</small>" +
      html +
      "</div>"
    );
  }

  // the selected strike's tile: its option volume and its open interest, calls against puts
  function pickTile(row) {
    var tile = document.getElementById("cmStripPick");
    if (!tile) return;
    tile.innerHTML = row
      ? "<small>Strike " +
        esc(row.strikePrice_text) +
        " · options volume, calls / puts</small>" +
        pairBar(row.volume_legs, ["calls", "puts"]) +
        "<small>Open interest, calls / puts</small>" +
        pairBar(row.oi_legs, ["calls", "puts"])
      : "<small>Selected strike</small><b>-</b>";
  }

  // a served amount in the colour of its side: green to buy or up, red to sell or down
  function sided(value, text) {
    return (
      '<b class="' +
      window.EdDraw.bySign(value, "pos", "neg", "") +
      '">' +
      esc(orDash(text)) +
      "</b>"
    );
  }

  // Now, what has just happened, each tile one glance: the stock traded at the book in the last
  // minute, the gamma the price is in with the amplifier at the strike nearest it, what rests
  // on the option book there, and the selected strike; all served
  function nowPanel(rows, owed, kind) {
    var here = null;
    rows.forEach(function (r) {
      if (r.spot_line) here = r;
    });
    return (
      '<section class="cm-now" id="cmNow" aria-label="Now: what has just happened">' +
      '<p class="cm-story">Now <small>what has just happened</small></p><div class="cm-strip">' +
      stripTile(
        "cmStripHit",
        "Stock traded at the book, last minute",
        sided(owed.book_hit_dollars, owed.book_hit_text),
        owed.book_reason,
      ) +
      stripTile(
        "cmNowRegime",
        "Gamma regime · amplifier at " + (here ? here.strikePrice_text : "-"),
        '<b class="' +
          esc(kind.tone) +
          '">' +
          esc(orDash(kind.text)) +
          "</b>" +
          (here && here.amplifier_place != null ? gauge(here) : "") +
          '<span class="cm-tile-note" id="cmNowAmp">' +
          esc(here ? orDash(here.amplifier_text) : "-") +
          "</span>",
        here ? here.amplifier_reason : null,
      ) +
      stripTile(
        "cmStripBook",
        "Option book at " + (here ? here.strikePrice_text : "-") + " · to buy / to sell",
        pairBar(here ? [here.option_book_bid, here.option_book_ask] : null, ["pos", "neg"]),
        here ? here.option_book_hover || here.option_book_reason : null,
      ) +
      stripTile("cmStripPick", "", "", null) +
      "</div></section>"
    );
  }

  // the odds of a close above the price against below it, as one bar split between them, each
  // part as wide as its served odds (the browser shares the width); "-" with why when not known
  function lean(owed) {
    if (owed.lean_up == null) return "<b>-</b>";
    return (
      '<b class="pos">up ' +
      esc(owed.lean_up_text) +
      '</b><span class="cm-split"><i class="pos" style="flex-grow:' +
      Number(owed.lean_up) +
      '"></i><i class="neg" style="flex-grow:' +
      Number(owed.lean_down) +
      '"></i></span><b class="neg">down ' +
      esc(owed.lean_down_text) +
      "</b>"
    );
  }

  // under the road, where the price is likely to be at the close: its lean, the net hedging
  // flow and what that is worth a share, how far it carries the price, and the move left
  function aheadFacts(owed) {
    return (
      '<div class="cm-strip">' +
      stripTile("cmLean", "Lean at the close · est.", lean(owed), owed.lean_reason) +
      stripTile(
        "cmStripClose",
        "Net hedging flow to the close · est.",
        sided(owed.by_close, owed.by_close_text) +
          '<span class="cm-tile-note" id="cmDrift">worth ' +
          esc(orDash(owed.drift_dollars_text)) +
          " a share</span>",
        owed.by_close_reason,
      ) +
      stripTile(
        "cmStripReach",
        "How far that carries the price",
        "<b>" + esc(orDash(owed.reach_text)) + "</b>",
        owed.reach_reason,
      ) +
      stripTile(
        "cmMoveLeft",
        "Expected move left · one standard deviation",
        "<b>± " + esc(orDash(owed.move_left_text)) + "</b>",
        owed.lean_reason,
      ) +
      "</div>"
    );
  }

  // which way each independent reading points into the close, one line under the two panels
  function into(owed) {
    var agree = (Array.isArray(owed.agree) ? owed.agree : [])
      .map(function (a) {
        return (
          '<span class="cm-agree ' +
          esc(a.agree_tone) +
          '" title="' +
          esc(a.agree_hover) +
          '"><i class="cm-dot"></i>' +
          esc(a.agree_part) +
          "</span>"
        );
      })
      .join("");
    return (
      '<div class="cm-into" id="cmStripAgree"><small>Into the close · who agrees, green buy, ' +
      "red sell</small>" +
      agree +
      "</div>"
    );
  }

  // one strike's cell on the road: a strike the price runs through as an arrow pointing away
  // from the price, one that stands in its way as a wall as tall as its served dollars against
  // the column's served peak, with those dollars; "-" where its read is not known
  function roadCell(row, peaks) {
    var wall =
      "<b>" +
      esc(orDash(row.to_get_through_text)) +
      '</b><i class="cm-wall" style="height:' +
      window.EdDraw.pct(window.EdDraw.barWidth(row.to_get_through, peaks.to_get_through)) +
      '"></i>';
    var run =
      '<span class="cm-run">' + window.EdDraw.bySign(row.price_side, "»", "«", "") + "</span>";
    var tags = (Array.isArray(row.tags) ? row.tags : []).map(function (t) {
      return t.text;
    });
    return (
      '<div class="cm-road-cell" data-strike="' +
      Number(row.strikePrice) +
      '" title="' +
      esc(orDash(row.hold_score_hover || row.hold_score_reason)) +
      '">' +
      (row.hold_read == null
        ? '<span class="cm-road-none">-</span>'
        : window.EdDraw.bySign(row.hold_read, wall, run, wall)) +
      '<span class="cm-road-strike">' +
      esc(row.strikePrice_text) +
      "</span><small>" +
      esc(tags.join(", ")) +
      "</small></div>"
    );
  }

  // the top of the page, as the operator agreed it (message 282): Now beside Ahead, to the
  // close, and under them which way each reading points into the close
  function lead(body, rows, owed) {
    return (
      '<div class="cm-top">' +
      nowPanel(rows, owed, body.kind_of_move) +
      // Ahead, to the close: the price on its ruler with the expected range, the lean and each
      // key level's tick (the served price map's plot; the levels' names are on the map under
      // the strikes and in their rows), and under it what the close holds
      '<section class="cm-ahead" id="cmAhead" aria-label="Ahead, to the close">' +
      '<p class="cm-story">Ahead, to the close <small>where the price is likely to be, and ' +
      "which way it leans</small></p>" +
      (body.price_map
        ? '<div class="cm-ruler" id="cmRuler" title="' +
          esc(body.price_map.expected_range.span_said) +
          '">' +
          mapPlot(body.price_map, body.price_map.close_lean) +
          "</div>"
        : "") +
      aheadFacts(owed) +
      "</section></div>" +
      into(owed)
    );
  }

  // the road ahead of the price: the program's one-line story, the gamma the price is in, one
  // cell a shown strike from the lowest, the live price as the car among them, and the
  // expected range; every word, number and tone served
  function road(rows, owed, kind, map, peaks) {
    var cells = "";
    rows.forEach(function (row) {
      cells = roadCell(row, peaks) + cells;
    });
    return (
      '<section class="cm-road" id="cmRoad" aria-label="The road ahead of the price">' +
      '<p class="cm-story" id="cmStory">' +
      esc(orDash(owed.story_text)) +
      ' <small class="' +
      esc(kind.tone) +
      '">' +
      esc(orDash(kind.text)) +
      "</small>" +
      (map ? "<small>" + esc(map.expected_range.span_said) + "</small>" : "") +
      '</p><div class="cm-road-plot" id="cmRoadPlot">' +
      cells +
      '<div class="cm-car" id="cmCar" hidden><span class="cm-car-label" data-live-price></span></div></div>' +
      "</section>"
    );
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
    lastPeaks = peaks;
    var kept = keptRow(rows);
    var status = body.available ? orDash(body.status_text) : orDash(body.reason);
    // the first view is the agreed page's table: the strike, its score and why; past it (Wider)
    // every other column is drawn and the score is not: each view's columns have the screen's
    // width (operator, messages 216, 222, 282)
    lastBody = body;
    var view = viewOf(window.EdShell.scopeWidened());
    var groups = view.groups,
      shownCols = view.cols,
      widths = view.widths;
    var shares = view.shares;
    var heads =
      "<tr>" +
      groups
        .map(function (g) {
          return '<th class="' + g[2] + '" colspan="' + g[1] + '">' + esc(g[0]) + "</th>";
        })
        .join("") +
      "</tr><tr>" +
      shownCols
        .map(function (col) {
          return (
            '<th tabindex="0"' +
            (col.title ? ' title="' + esc(col.title) + '"' : "") +
            (col.th ? ' class="' + col.th + '"' : "") +
            ">" +
            esc(col.head) +
            (col.unit ? "<small>" + esc(col.unit) + "</small>" : "") +
            "</th>"
          );
        })
        .join("") +
      "</tr>";
    var bodyRows = "";
    rows.forEach(function (row, i) {
      bodyRows +=
        '<tr tabindex="0" class="data-row' +
        (row.strikePrice === selectedStrike ? " selected" : "") +
        '" data-i="' +
        i +
        '">' +
        shownCols
          .map(function (col) {
            return cell(col, row, peaks, heat);
          })
          .join("") +
        "</tr>";
    });
    var notes = Array.isArray(body.notes) ? body.notes : [];
    // served with every matrix that has rows; an answer with none draws neither it nor the band
    var owed = body.obligations;
    var cols = widths
      .map(function (w) {
        return '<col style="width:calc(100% * ' + w + " / " + shares + ')">';
      })
      .join("");
    var table = rows.length
      ? '<div class="frame" id="cmFrame"><div class="matrix-wrap" id="cmWrap"><table><colgroup>' +
        cols +
        "</colgroup><thead>" +
        heads +
        '</thead><tbody id="cmRows">' +
        bodyRows +
        '</tbody></table><div class="cm-spot" id="cmSpot" hidden><span data-live-price></span>' +
        // what rests on Schwab's stock books at the price, in the program's words; why when "-"
        '<em id="cmBook"' +
        (owed.book_reason ? ' title="' + esc(owed.book_reason) + '"' : "") +
        ">Price is here · " +
        esc(orDash(owed.book_text)) +
        "</em></div></div></div>"
      : '<div class="status">' + esc(orDash(body.reason)) + "</div>";
    // with the price map served, it draws the price, the regime, the flip and every key level
    // once: the cards of those and the strips of levels past the rows are then left out, and the
    // cards the map does not draw are said under it
    var map = body.price_map;
    box.innerHTML =
      // the road ahead of the price and its strip, then the strikes; what must trade by the
      // close line by line, the kind of move and its map follow them
      '<div class="cm-page">' +
      (body.kind_of_move ? lead(body, rows, owed) : "") +
      '<div class="status"><span>' +
      esc(status) +
      "</span>" +
      lookbackPicker(body.lookback) +
      pick +
      "</div>" +
      '<div class="offscreen" id="cmAbove">' +
      unlessMapped(map, pastLevels(body.levels_above, "↑")) +
      "</div>" +
      table +
      '<div class="offscreen" id="cmBelow">' +
      unlessMapped(map, pastLevels(body.levels_below, "↓")) +
      '</div><div class="detail" id="cmDetail"></div>' +
      (body.kind_of_move ? road(rows, owed, body.kind_of_move, map, peaks) + must(owed) : "") +
      headline(body.kind_of_move, map, body.pressure_summary, body.cards) +
      '<div class="summary">' +
      unlessMapped(map, cards(body.cards)) +
      "</div>" +
      (notes.length ? '<p class="foot">' + esc(notes.join(" ")) + "</p>" : "") +
      "</div>";
    showDetail(kept);
    window.EdShell.paintLivePrice(box);
    placeLevels();
    placeLine();
    placeCar();
  }

  // a new scope chosen: the same answer drawn again, with or without its context columns
  document.addEventListener("ed:scope", function () {
    if (isMatrix() && lastBody) draw(lastBody);
  });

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
