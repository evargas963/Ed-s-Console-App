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
        "What the dealers must trade by the next regular close as their options' deltas decay, the price standing still: the strike's net charm over the time left, on the convention.",
      text: "decay_to_close_text",
      value: "decay_to_close",
      peak: "decay_to_close",
      reason: "decay_to_close_reason",
      bar: "signed",
    },
    {
      head: "Settling expiry",
      unit: "hedge unwind · $",
      title:
        "For an expiry that settles at the next regular close: what the dealers must trade by its settlement as each contract's delta ends at 0 or 1, the price standing still, on the convention.",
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

  // each column's share of the table's width, one per column in its order: the approved
  // design's (the obligations mock-up, operator, messages 172 to 180). The stylesheet turns a
  // share into a width, so the columns drawn fit the screen's width (operator, message 150)
  var WIDTHS = [
    52, 64, 50, 56, 46, 50, 176, 92, 76, 62, 86, 86, 66, 84, 60, 58, 54, 90, 70, 62, 66, 68, 70, 72,
    44, 42,
  ];
  // the shares' sum
  var WIDTHS_SUM = 1802;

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
        ? {
            expirationDate: window.EdShell.getExpiry(),
            // the first view's Bought − sold is the dealers' position, built from the open
            // (the served choice "open"); past it (Wider) the look-back is the operator's pick
            lookback: window.EdShell.scopeWidened() ? lookback : "open",
            centre: centre,
          }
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
    if (!line) return;
    if (!wrap) {
      placeRow(line);
      return;
    }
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
  // the first view's price row, moved to its place among the strikes' rows (highest first):
  // above the first strike under the price, from the price row; hidden while the price lies
  // outside the rows shown or none has come
  function placeRow(line) {
    var drawn = line.parentNode.querySelectorAll("tr[data-i]");
    var under =
      quote && quote.LAST_PRICE != null
        ? window.EdDraw.rowUnder(
            quote.LAST_PRICE,
            lastRows.map(function (r) {
              return r.strikePrice;
            }),
          )
        : null;
    line.hidden = under == null;
    // NodeList.item is null past the last row: the price row then goes after them all
    if (under != null) line.parentNode.insertBefore(line, drawn.item(under));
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

  // a cell's words: served counts, known together, are turned into their text here, the one way
  // (EdFormat), and drawn side by side; every other text is served
  function words(col, row) {
    if (!col.counts) return said(row[col.text]);
    if (row[col.counts[0]] == null) return null;
    return said(
      col.counts.map(function (key) {
        return window.EdFormat.count(row[key]);
      }),
    );
  }

  // a known cell's shade, none where its column draws a bar or holds no value: a size has one
  // colour, the theme's size hue; green and red are for a signed value alone
  function painted(col, row, peak, heat) {
    if (!col.value || col.bar) return "";
    var colors = col.size ? { pos: heat.size, neg: heat.size, zero: heat.zero } : heat;
    return shade(row[col.value], peak, colors);
  }

  function cell(col, row, peaks, heat) {
    if (col.tags) return tagsCell(col, row);
    var shown = words(col, row);
    var missing = shown == null || shown === "";
    var cls = [col.cls, missing ? "missing" : null].filter(Boolean).join(" ");
    var title = missing ? row[col.reason] : col.hover ? row[col.hover] : null;
    var peak = col.peak ? peaks[col.peak] : null;
    return (
      '<td class="' +
      cls +
      '"' +
      (title ? ' title="' + esc(title) + '"' : "") +
      (missing ? "" : painted(col, row, peak, heat)) +
      ">" +
      (missing ? "-" : content(col, row, peak, shown)) +
      "</td>"
    );
  }

  // a known cell's content: its bar, when its column has one, and its words
  function content(col, row, peak, shown) {
    return (col.bar ? cellBar(col.bar, row[col.value], peak) : "") + esc(shown);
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

  // the selected strike's readings no bar draws: each its name, its served words, and what it
  // is, or why it is not known, on hover
  function facts(row) {
    return [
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
    var tags = (Array.isArray(row.tags) ? row.tags : []).map(function (t) {
      return "<li>" + esc(t.hover) + "</li>";
    });
    detail.innerHTML =
      '<div class="cm-pick"><div><div class="eyebrow">Selected strike</div><h2>' +
      esc(row.heading_said) +
      '</h2><dl class="cm-facts">' +
      facts(row)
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
      mapPlot(m) +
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
  // hover) and each side's highest-pressure strike, over the axis, with the live price's line
  function mapPlot(m) {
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

  // the level names of the ruler and of the map, each under its own mark, in the price order the
  // program serves: one that would run into a name before it drops to the next line down, and
  // its box grows by the lines used, so every name is read whole (EdDraw.stackNames)
  function placeLevels() {
    var ruler = document.getElementById("cmRuler"),
      map = document.getElementById("cmMapLevels");
    if (ruler) window.EdDraw.stackNames(ruler, ruler.querySelectorAll(".cms-level-name"));
    if (map) window.EdDraw.stackNames(map, map.children);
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

  // the readings the first view does not draw, whole past it (Wider), each one tile: the stock
  // traded at the book in the last minute, what rests on the option book at the strike nearest
  // the price, the selected strike, what must trade by the close in words and how far that
  // carries the price; under them which way each independent reading points; all served
  function more(rows, owed) {
    var here = null;
    rows.forEach(function (r) {
      if (r.spot_line) here = r;
    });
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
      '<section class="cm-more" id="cmMore" aria-label="More readings"><div class="cm-strip">' +
      stripTile(
        "cmStripHit",
        "Stock traded at the book, last minute",
        sided(owed.book_hit_dollars, owed.book_hit_text),
        owed.book_reason,
      ) +
      stripTile(
        "cmStripBook",
        "Option book at " + (here ? here.strikePrice_text : "-") + " · to buy / to sell",
        pairBar(here ? [here.option_book_bid, here.option_book_ask] : null, ["pos", "neg"]),
        here ? here.option_book_hover || here.option_book_reason : null,
      ) +
      stripTile("cmStripPick", "", "", null) +
      stripTile(
        "cmStripClose",
        "Net hedging flow to the close · est.",
        sided(owed.by_close, owed.by_close_text),
        owed.by_close_reason,
      ) +
      stripTile(
        "cmStripReach",
        "How far that carries the price",
        "<b>" + esc(orDash(owed.reach_text)) + "</b>",
        owed.reach_reason,
      ) +
      '</div><div class="cm-into" id="cmStripAgree"><small>Into the close · who agrees, green ' +
      "buy, red sell</small>" +
      agree +
      "</div></section>"
    );
  }

  // ---- The page the operator agreed (message 282), ported from its mock-up file
  // (matrix_scoring_graphic_2026_12_12.html): its markup, its sizes and its SVG shapes as drawn
  // there, each fed a served value. A place along a bar, a gauge or the ruler is a served
  // percent, written as the SVG's own percent: nothing is computed here.

  // a served tone as one more class; none for a tone not known
  function toned(tone) {
    return tone ? " " + esc(tone) : "";
  }
  // a hover: why a value is "-", or what it is; none with no words
  function hover(words) {
    return words ? ' title="' + esc(words) + '"' : "";
  }
  // a served percent as an SVG length
  function at(value) {
    return Number(value) + "%";
  }
  // a served amount's side as a class: green to buy or up, red to sell or down
  function side(value) {
    return window.EdDraw.bySign(value, "pos", "neg", "");
  }

  // the Now panel's first gauge: the order flow imbalance as a bar from the middle, toward the
  // buyers' end or the sellers', at its served place and width
  function flowGauge(o) {
    return (
      '<svg class="cms-svg" width="270" height="34" role="img" aria-label="Order flow ' +
      "imbalance: " +
      esc(orDash(o.quote_flow_text)) +
      '"><rect class="cms-track" x="0" y="8" width="270" height="10" rx="2"/>' +
      (o.quote_flow == null
        ? ""
        : '<rect class="cms-fill ' +
          side(o.quote_flow) +
          '" id="cmFlowBar" x="' +
          at(o.quote_flow_from_pct) +
          '" y="8" width="' +
          at(o.quote_flow_width_pct) +
          '" height="10" rx="2"/>') +
      '<line class="cms-mid" x1="135" y1="3" x2="135" y2="23"/>' +
      '<text x="0" y="33">sellers</text><text x="270" y="33" text-anchor="end">buyers</text></svg>'
    );
  }

  // the Now panel's second gauge: the dampened half and the amplified half, and a dot at the
  // served place of the amplifier at the strike nearest the price
  function regimeGauge(o) {
    return (
      '<svg class="cms-svg" width="270" height="34" role="img" aria-label="Gamma regime: ' +
      esc(orDash(o.gamma_regime_text)) +
      '"><rect class="cms-damp" x="0" y="8" width="135" height="10" rx="2"/>' +
      '<rect class="cms-amp" x="135" y="8" width="135" height="10" rx="2"/>' +
      '<line class="cms-mid" x1="135" y1="3" x2="135" y2="23"/>' +
      (o.gamma_regime_place == null
        ? ""
        : '<circle class="cms-dot' +
          toned(o.gamma_regime_dot_tone) +
          '" id="cmRegimeDot" cx="' +
          at(o.gamma_regime_place) +
          '" cy="13" r="7"/>') +
      '<text x="0" y="33">long: dampened</text>' +
      '<text x="270" y="33" text-anchor="end">short: amplified</text></svg>'
    );
  }

  // one label of the Now panel: its name, and under it what it is read over
  function lab(name, under) {
    return '<div class="cms-lab">' + name + "<small>" + under + "</small></div>";
  }

  // Now, what has just happened: the order flow imbalance, the gamma regime and the price's
  // response, each its served words; a value not known is "-", why on its hover
  function nowPanel(o) {
    return (
      '<div class="cms-panel" id="cmNow"><h2>Now <span class="cms-sub">what has just happened</span></h2>' +
      '<div class="cms-g">' +
      lab("Order flow imbalance", "last minute, already traded") +
      "<div" +
      hover(o.quote_flow_reason) +
      ">" +
      flowGauge(o) +
      '<div class="cms-val' +
      toned(side(o.quote_flow)) +
      '" id="cmFlow">' +
      esc(orDash(o.quote_flow_text)) +
      "</div></div>" +
      lab("Gamma regime", "how the dealers treat a move") +
      "<div" +
      hover(o.gamma_regime_reason) +
      ">" +
      regimeGauge(o) +
      '<div class="cms-val' +
      toned(o.gamma_regime_tone) +
      '" id="cmRegime">' +
      esc(orDash(o.gamma_regime_text)) +
      "</div></div>" +
      lab("Price response", "cents per $1 M of flow, today") +
      '<div class="cms-val" id="cmResponse"' +
      hover(o.price_response_hover || o.price_response_reason) +
      ">" +
      esc(orDash(o.price_response_text)) +
      (o.price_response_note
        ? ' <span class="cms-dim cms-note">' + esc(o.price_response_note) + "</span>"
        : "") +
      "</div></div></div>"
    );
  }

  // the lean's arrow at the price, as long as the picture draws it, pointing the served way: up
  // to the right in green, down to the left in red; its served words past its head
  function leanArrow(r, drift) {
    if (r.lean_text == null) return "";
    var arrow = window.EdDraw.bySign(
      drift,
      '<line x1="0" y1="63" x2="40" y2="63"/><path d="M40,56 l12,7 l-12,7 z"/>' +
        '<text x="58" y="67">',
      '<line x1="0" y1="63" x2="-40" y2="63"/><path d="M-40,56 l-12,7 l12,7 z"/>' +
        '<text x="-58" y="67" text-anchor="end">',
      '<text x="8" y="67">',
    );
    return (
      '<svg class="cms-lean' +
      toned(side(drift)) +
      '" id="cmLeanArrow" x="' +
      at(r.price_at_pct) +
      '" y="0" overflow="visible">' +
      arrow +
      esc(r.lean_text) +
      "</text></svg>"
    );
  }

  // the Ahead panel's one price ruler: the expected range to the close as a box with its words,
  // the axis and its served prices, each key level as a dashed mark with its name under the
  // axis, the live price's line with the header's own price, and the lean's arrow. With no live
  // price or no move left to the next close the program serves none: its place holds a dash and
  // `why`, the reason the close's lean has none either
  function ruler(r, drift, why) {
    if (!r)
      return (
        '<div class="cms-ruler cms-no-ruler" id="cmRuler"' +
        hover(why) +
        ">-" +
        (why ? ' <span class="cms-dim">' + esc(why) + "</span>" : "") +
        "</div>"
      );
    var range = r.expected_range;
    return (
      '<div class="cms-ruler"><svg class="cms-svg" id="cmRuler" width="100%" ' +
      'overflow="visible" role="img" aria-label="' +
      esc(range.span_said) +
      '"><rect class="cms-range" x="' +
      at(range.from_pct) +
      '" y="46" width="' +
      at(range.width_pct) +
      '" height="34" rx="4"/><text id="cmRange" x="' +
      at(r.price_at_pct) +
      '" dx="8" y="40">' +
      esc(range.span_said) +
      '</text><line class="cms-axis" x1="0" y1="96" x2="100%" y2="96"/>' +
      r.ticks
        .map(function (t) {
          return (
            '<line class="cms-tick" x1="' +
            at(t.at_pct) +
            '" y1="92" x2="' +
            at(t.at_pct) +
            '" y2="100"/><text x="' +
            at(t.at_pct) +
            '" y="114" text-anchor="middle">' +
            esc(t.mark_said) +
            "</text>"
          );
        })
        .join("") +
      '<g id="cmRulerLevels">' +
      r.ruler_levels
        .map(function (lv) {
          return (
            '<line class="cms-level" x1="' +
            at(lv.at_pct) +
            '" y1="46" x2="' +
            at(lv.at_pct) +
            '" y2="96"/><text class="cms-level-name" x="' +
            at(lv.at_pct) +
            '" y="132" text-anchor="middle">' +
            esc(lv.mark_said) +
            "<title>" +
            esc(lv.mark_hover) +
            "</title></text>"
          );
        })
        .join("") +
      '</g><line class="cms-last" x1="' +
      at(r.price_at_pct) +
      '" y1="14" x2="' +
      at(r.price_at_pct) +
      '" y2="96"/><text class="cms-last-said" x="' +
      at(r.price_at_pct) +
      '" dx="-6" y="16" text-anchor="end">Last <tspan data-live-price></tspan></text>' +
      leanArrow(r, drift) +
      "</svg></div>"
    );
  }

  // under the ruler: the odds of a close above the price and below it, the heavier side in its
  // colour; the net hedging flow in shares and what it is worth a share; the move left
  function aheadFacts(o) {
    var up = "up " + esc(orDash(o.lean_up_text)),
      down = "down " + esc(orDash(o.lean_down_text));
    return (
      '<div class="cms-facts"><div id="cmLean"' +
      hover(o.lean_reason) +
      '><span class="cms-dim">Lean at the close</span> <span class="cms-big">' +
      window.EdDraw.bySign(
        o.drift_dollars,
        '<b class="pos">' + up + "</b> / " + down,
        up + ' / <b class="neg">' + down + "</b>",
        up + " / " + down,
      ) +
      '</span></div><div id="cmHedge"' +
      hover(o.by_close_reason) +
      '><span class="cms-dim">Net hedging flow</span> <span class="cms-big' +
      toned(side(o.by_close_shares)) +
      '">' +
      esc(orDash(o.by_close_shares_text)) +
      '</span> <span class="cms-est">est.</span> <span class="cms-dim" id="cmDrift">worth ' +
      esc(orDash(o.drift_dollars_text)) +
      '</span></div><div id="cmMoveLeft"' +
      hover(o.lean_reason) +
      '><span class="cms-dim">Expected move left</span> <span class="cms-big">± ' +
      esc(orDash(o.move_left_text)) +
      "</span></div></div>"
    );
  }

  // the into-the-close line: the regime, the day's move, the leveraged funds' trade, and what
  // the three say together; every word and tone served
  function intoLine(body) {
    var o = body.obligations;
    return (
      '<div class="cms-line3" id="cmInto"><span class="cms-h">Into the close' +
      (body.into_from_text ? " (from " + esc(body.into_from_text) + ")" : "") +
      "</span>" +
      esc(orDash(o.into_regime_text)) +
      ', <span class="' +
      esc(o.into_day_tone) +
      '">' +
      esc(orDash(o.REGULAR_MARKET_CHANGE_PERCENT_text)) +
      "</span> on the day, <span" +
      hover(o.into_funds_reason) +
      ">leveraged funds " +
      esc(orDash(o.into_funds_said)) +
      (o.into_funds_text
        ? ' <span class="' + esc(o.into_funds_tone) + '">' + esc(o.into_funds_text) + "</span>"
        : "") +
      '</span> <span class="cms-est">est.</span> → ' +
      esc(o.into_verdict_text) +
      (o.into_verdict_way
        ? ' <b class="' + esc(o.into_verdict_tone) + '">' + esc(o.into_verdict_way) + "</b>"
        : "") +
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

  // the top of the page: its heading with the header's own price and what the matrix reads,
  // Now beside Ahead, to the close, and under them the into-the-close line
  function top(body) {
    var o = body.obligations;
    var meta = [
      body.available ? body.status_text : body.reason,
      body.expiry_said,
      body.to_close_text,
      body.last_values_text,
    ].filter(Boolean);
    return (
      '<div class="cms-head"><h1>' +
      esc(body.ticker) +
      ' Confluence</h1><span class="cms-px" data-live-price></span><span class="cms-meta" ' +
      'id="cmMeta">' +
      esc(meta.join(", ")) +
      '</span></div><div class="cms-top">' +
      nowPanel(o) +
      '<div class="cms-panel" id="cmAhead"><h2>Ahead, to the close ' +
      '<span class="cms-sub">where the price is likely to be, and which way it leans</span></h2>' +
      ruler(body.ruler, o.drift_dollars, o.lean_reason) +
      aheadFacts(o) +
      "</div></div>" +
      intoLine(body)
    );
  }

  // the first view's heads: the groups, then each column with what it is on hover
  var SCORE_HEAD =
    '<thead><tr><th colspan="2"></th>' +
    '<th class="cms-grp" colspan="4">The score: ahead, to the close</th>' +
    '<th class="cms-grp" colspan="3">Why: the strike\'s feedback</th>' +
    '<th class="cms-grp">Why: dealer position</th>' +
    '<th class="cms-grp" colspan="2">Context and grade</th></tr><tr>' +
    '<th class="cms-l" title="Listed strike.">Strike</th>' +
    '<th title="Strike minus the live price.">Δ pts</th>' +
    '<th class="cms-l cms-s" title="The probability of a touch: that the price trades at this strike before the next regular close (the blue bar and the first number) and within the next 15 minutes (the yellow bar and the second number; a dash while the regular session is closed). The white tick is the baseline, the plain odds: the move the options imply, with no dealers and no flow. The score stretches that move by the amplifier at the price and leans it by the net hedging flow to the close. est.">Probability of touch<small>by the close, then next 15 min</small></th>' +
    '<th title="The probability of touch less the baseline, in points: what the dealers and the flow add to or take from the odds the options alone imply.">Edge<small>over baseline</small></th>' +
    '<th class="cms-l" title="The odds that the price, once it trades at this strike, does not go on to the next strike out by the close: from this strike\'s own amplifier. est.">Hold if touched</th>' +
    '<th class="cms-l" title="Stalls: the dealers trade against a move here at least as much as the market itself absorbs. Slows: they trade against it, by less. Runs: they trade with it. est., on the convention: dealers long calls, short puts.">Read</th>' +
    '<th class="cms-l cms-s" title="The dollars it takes to move the price 0.1% through the strike: what the market traded for such a move here, plus what the dealers trade against it, less what they trade with it. est.">To get through<small>dollars of stock</small></th>' +
    '<th title="The dollars the dealers trade against a move of 0.1% through the strike: above 0 they trade against it, under 0 with it. The expiry\'s gamma if the price were here, on the convention: dealers long calls, short puts.">Dealers must<small>per 0.1%, est.</small></th>' +
    '<th class="cms-l" title="The market\'s own share of the dollars to get through: left of the middle (×1) the dealers\' hedging dampens a move here, right of it it adds to one. ×10+ : ten times or more, or no bound at all.">Amplifier</th>' +
    '<th class="cms-l cms-s" title="Contracts traded above the middle of the quote less below it, since the regular open: measured, the trades Schwab shows; est., the side of the volume it shows no trade for.">Bought − sold<small>measured / est.</small></th>' +
    '<th class="cms-l cms-s" title="The key levels nearest this strike, each at its own price.">Key levels</th>' +
    '<th class="cms-l" title="Proving, Working or Failing: how this row\'s calls have done against the baseline over the whole record of marked sessions.">Grade</th>' +
    "</tr></thead>";

  // a first-view cell whose value is not known: "-", why on its hover
  function none(cls, reason) {
    return '<td class="cms-missing' + toned(cls) + '"' + hover(reason) + ">-</td>";
  }

  // a strike's probability of touch as the picture draws it: the blue bar to the served odds by
  // the close with the white tick at the served baseline, the yellow bar under it to the
  // served odds within 15 minutes, and the two served numbers. Served no odds within 15 minutes
  // (the regular session is closed), their bar is left empty and their number is a dash, why
  // on its hover
  function touchCell(row) {
    if (row.touch_close == null) return none("cms-l cms-s", row.touch_reason);
    var soon = row.touch_near != null;
    return (
      '<td class="cms-l cms-s"><span class="cms-cell"><svg class="cms-svg" width="104" ' +
      'height="22"><rect class="cms-track" x="0" y="2" width="104" height="8" rx="2"/>' +
      '<rect class="cms-touch" x="0" y="2" width="' +
      at(row.touch_close) +
      '" height="8" rx="2"/><line class="cms-base" x1="' +
      at(row.touch_baseline) +
      '" y1="0" x2="' +
      at(row.touch_baseline) +
      '" y2="12"/><rect class="cms-track" x="0" y="15" width="104" height="5" rx="2"/>' +
      (soon
        ? '<rect class="cms-near" x="0" y="15" width="' +
          at(row.touch_near) +
          '" height="5" rx="2"/>'
        : "") +
      '</svg><span class="cms-num">' +
      esc(row.touch_close_text) +
      "%</span>" +
      (soon
        ? '<span class="cms-num cms-est"' +
          hover(row.touch_reason) +
          ">" +
          esc(row.touch_near_text) +
          "%</span>"
        : '<span class="cms-num cms-missing"' + hover(row.touch_reason) + ">-</span>") +
      "</span></td>"
    );
  }

  // the odds a touched strike holds, as a grey bar to its served percent, and the number
  function holdCell(row) {
    if (row.hold_if_touched == null) return none("cms-l", row.hold_if_touched_reason);
    return (
      '<td class="cms-l"><span class="cms-cell"><svg class="cms-svg" width="70" height="16">' +
      '<rect class="cms-track" x="0" y="4" width="70" height="8" rx="2"/>' +
      '<rect class="cms-hold" x="0" y="4" width="' +
      at(row.hold_if_touched) +
      '" height="8" rx="2"/></svg><span class="cms-num">' +
      esc(row.hold_if_touched_text) +
      "%</span></span></td>"
    );
  }

  // the dollars to get through a strike, as a bar against the largest shown, and the dollars
  function throughCell(row, peaks) {
    if (row.to_get_through == null) return none("cms-l cms-s", row.to_get_through_reason);
    return (
      '<td class="cms-l cms-s"><span class="cms-cell"><svg class="cms-svg" width="56" ' +
      'height="16"><rect class="cms-through" x="0" y="4" width="' +
      window.EdDraw.pct(window.EdDraw.barWidth(row.to_get_through, peaks.to_get_through)) +
      '" height="8" rx="2"/></svg>' +
      esc(row.to_get_through_text) +
      "</span></td>"
    );
  }

  // a strike's amplifier as a dot at its served place: left of the middle (×1) the dealers
  // dampen a move there, in green; right of it they add to one, in red
  function amplifierCell(row) {
    if (row.amplifier_text == null) return none("cms-l", row.amplifier_reason);
    return (
      '<td class="cms-l"' +
      hover(row.amplifier_reason) +
      '><span class="cms-cell"><svg class="cms-svg" width="70" height="16">' +
      '<line class="cms-axis" x1="0" y1="8" x2="70" y2="8"/>' +
      '<line class="cms-one" x1="35" y1="1" x2="35" y2="15"/><circle class="cms-amp-dot' +
      toned(row.amplifier_tone) +
      '" cx="' +
      at(row.amplifier_place) +
      '" cy="8" r="5.5"/></svg>' +
      esc(row.amplifier_text) +
      "</span></td>"
    );
  }

  // the contracts bought less sold as a bar from the cell's middle, the measured ones solid at
  // their served place and width inside the estimate's outline, and both numbers: measured,
  // then the estimate
  function positionCell(row) {
    return (
      '<td class="cms-l cms-s"><span class="cms-cell"><svg class="cms-svg" width="84" ' +
      'height="16"><line class="cms-one" x1="42" y1="0" x2="42" y2="16"/>' +
      (row.bought_sold_est_from_pct == null
        ? ""
        : '<rect class="cms-outline ' +
          side(row.bought_sold_est) +
          '" x="' +
          at(row.bought_sold_est_from_pct) +
          '" y="2.5" width="' +
          at(row.bought_sold_est_width_pct) +
          '" height="11"/>') +
      (row.bought_sold_from_pct == null
        ? ""
        : '<rect class="cms-fill ' +
          side(row.bought_sold) +
          '" x="' +
          at(row.bought_sold_from_pct) +
          '" y="3" width="' +
          at(row.bought_sold_width_pct) +
          '" height="10"/>') +
      "</svg><span><span" +
      hover(row.bought_sold_hover || row.bought_sold_reason) +
      ">" +
      esc(orDash(row.bought_sold_text)) +
      '</span> / <span class="cms-est"' +
      hover(row.bought_sold_hover || row.bought_sold_est_reason) +
      ">" +
      esc(orDash(row.bought_sold_est_text)) +
      "</span></span></span></td>"
    );
  }

  // a served word in its pill: the read's (Runs red, Stalls green, Slows yellow), or a grade's
  function chip(text, cls) {
    return '<span class="cms-chip' + toned(cls) + '">' + esc(text) + "</span>";
  }

  // one strike's row of the first view, every cell served
  function scoreRow(row, i, peaks) {
    return (
      '<tr data-i="' +
      i +
      '"><td class="cms-l">' +
      esc(row.strikePrice_text) +
      "</td><td>" +
      esc(orDash(row.distance_text)) +
      "</td>" +
      touchCell(row) +
      (row.touch_edge_text == null
        ? none("", row.touch_reason)
        : '<td class="' +
          (row.touch_edge_marked ? "cms-strong" : "cms-dim") +
          '">' +
          esc(row.touch_edge_text) +
          "</td>") +
      holdCell(row) +
      (row.hold_read_text == null
        ? none("cms-l", row.to_get_through_reason)
        : '<td class="cms-l">' +
          chip(row.hold_read_text, window.EdDraw.bySign(row.hold_read, "stalls", "runs", "slows")) +
          "</td>") +
      throughCell(row, peaks) +
      (row.dealer_against_text == null
        ? none("", row.dealer_hedge_reason)
        : "<td>" + esc(row.dealer_against_text) + "</td>") +
      amplifierCell(row) +
      positionCell(row) +
      '<td class="cms-l cms-s cms-levels"' +
      hover(row.tags_hover) +
      ">" +
      esc(row.tags_said) +
      "</td>" +
      '<td class="cms-l"' +
      hover(row.record_grade_reason) +
      ">" +
      chip(row.record_grade_text, row.record_grade_tone) +
      "</td></tr>"
    );
  }

  // the price's own row, a thin dashed line across the table: the header's own price in its
  // tag, and the one-line message, its two readings served
  function priceRow(o) {
    return (
      '<tr class="cms-last" id="cmSpot" hidden><td colspan="12"><div class="cms-pl">' +
      '<span class="cms-tag" data-live-price></span><span class="cms-msg" id="cmBook">' +
      "Price is here, order flow imbalance " +
      esc(orDash(o.quote_flow_text)) +
      " in the last minute, net hedging flow to the close worth " +
      esc(orDash(o.drift_dollars_text)) +
      ' <span class="cms-est">est.</span></span></div></td></tr>'
    );
  }

  // what each mark of the first view says, as the picture's legend
  var LEGEND =
    '<div class="cms-key"><span><i class="cms-k-touch"></i>probability of touch</span>' +
    '<span><i class="cms-k-near"></i>probability of touch, next 15 minutes</span>' +
    '<span><i class="cms-k-base"></i>baseline: the plain odds, no flow, no dealers</span>' +
    '<span><i class="cms-k-hold"></i>hold if touched</span>' +
    '<span><i class="cms-k-dot pos"></i>dealers dampen ' +
    '<i class="cms-k-dot neg"></i>dealers amplify</span>' +
    '<span class="cms-est">est. rests on an estimate</span></div>';

  // the first view's table: the strikes highest first with the price's row among them (placed
  // by placeLine), then the legend; with no row, why
  function scoreTable(body, rows) {
    if (!rows.length) return '<div class="cms-none">' + esc(orDash(body.reason)) + "</div>";
    return (
      '<table class="cms-table" id="cmFrame">' +
      SCORE_HEAD +
      '<tbody class="cms-rows" id="cmRows">' +
      rows
        .map(function (row, i) {
          return scoreRow(row, i, body.peaks);
        })
        .join("") +
      priceRow(body.obligations) +
      "</tbody></table>" +
      LEGEND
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

  // past the first view (Wider): every context column of the matrix, the selected strike, the
  // readings the first view does not draw, the road, what must trade line by line, and the
  // kind of move with its full price map; all as served
  function wider(body, rows) {
    // the expiry the program read, as served (the one chosen, else the front one still open)
    var pick = body.expirationDate_text
      ? '<span class="cm-exp">Expiry ' + esc(body.expirationDate_text) + "</span>"
      : "";
    var peaks = body.peaks,
      heat = window.EdShell.heatColors();
    var status = body.available ? orDash(body.status_text) : orDash(body.reason);
    var heads =
      "<tr>" +
      GROUPS.map(function (g) {
        return '<th class="' + g[2] + '" colspan="' + g[1] + '">' + esc(g[0]) + "</th>";
      }).join("") +
      "</tr><tr>" +
      COLS.map(function (col) {
        return (
          '<th tabindex="0"' +
          (col.title ? ' title="' + esc(col.title) + '"' : "") +
          (col.th ? ' class="' + col.th + '"' : "") +
          ">" +
          esc(col.head) +
          (col.unit ? "<small>" + esc(col.unit) + "</small>" : "") +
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
    // served with every matrix that has rows; an answer with none draws neither it nor the band
    var owed = body.obligations;
    var cols = WIDTHS.map(function (w) {
      return '<col style="width:calc(100% * ' + w + " / " + WIDTHS_SUM + ')">';
    }).join("");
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
    return (
      '<div class="cm-page">' +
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
      (body.kind_of_move
        ? more(rows, owed) + road(rows, owed, body.kind_of_move, map, peaks) + must(owed)
        : "") +
      headline(body.kind_of_move, map, body.pressure_summary, body.cards) +
      '<div class="summary">' +
      unlessMapped(map, cards(body.cards)) +
      "</div>" +
      (notes.length ? '<p class="foot">' + esc(notes.join(" ")) + "</p>" : "") +
      "</div>"
    );
  }

  // the matrix as served: the agreed page (its top and its table of strike, score, why, key
  // levels and grade) as the first view; past it (Wider) the same top over every context column
  // and the sections under them
  function draw(body) {
    var box = document.getElementById("cmBody");
    if (!box) return;
    bind();
    var rows = Array.isArray(body.rows) ? body.rows : [];
    lastRows = rows;
    lastPeaks = body.peaks;
    lastBody = body;
    var widened = window.EdShell.scopeWidened();
    var kept = widened ? keptRow(rows) : null;
    box.innerHTML =
      '<div class="cms">' +
      (body.obligations ? top(body) : "") +
      (widened ? "" : scoreTable(body, rows)) +
      "</div>" +
      (widened ? wider(body, rows) : "");
    if (widened) showDetail(kept);
    window.EdShell.paintLivePrice(box);
    placeLevels();
    placeLine();
    placeCar();
  }

  // a new scope chosen: the answer held drawn again in it at once, and asked again, since the
  // first view reads the day's option trades from the open and Wider the look-back picked
  document.addEventListener("ed:scope", function () {
    if (!isMatrix()) return;
    if (lastBody) draw(lastBody);
    load();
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
