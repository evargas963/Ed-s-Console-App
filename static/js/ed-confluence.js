/* Trade Desk / Confluence Matrix. Draws the `confluence` panel. Computes nothing: every number,
   word, tone and level placement is served; the live price is the header's own row (one
   producer), drawn as one line at its place between the strikes (the drawing module places it).
   The page is the picture the operator agreed (matrix_redesign_mock_2026_12_24.html, 2026-12-26):
   a band of cards, then one heat table, a strike a row. Every heat cell is shaded by the one heat
   rule (EdDraw.heatFill, docs/STYLE.md): against its column's served largest value. Each fact
   has one place (operator 2026-12-27): the ticker's numbers on the cards, the READ's minute once
   on its strip, and under the table one band for one strike: the strike the model's call names,
   or the one a click on a row picks. */
(function () {
  "use strict";

  // the selected ticker's price row, the header's own; null before its first
  var quote = null;
  // the strike the rows were last served centred on: asked with again, so the rows hold while the
  // price moves among them (the program centres them on the price once it leaves them)
  var centre = null;
  // the theme's heat colours, read once per drawing
  var heat = null;
  // the strike a click picked for the band under the table (null: the model's own call's), and
  // the matrix last drawn, drawn again when the pick changes
  var picked = null;
  var last = null;

  function state() {
    return window.EdShell.getState();
  }

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;

  function isMatrix() {
    var st = state();
    return st.workspace === "trade-desk" && st.subview === "confluence";
  }

  // The matrix is the `confluence` panel (server.confluence) on the page's socket while this view
  // is on, at the page's one expiry choice (null, All Expirations: the program reads the front
  // expiry still open), at once and each time the chain or the levels change. Its signed volume
  // is the dealers' position, built from the open (the served choice "open"), in every scope.
  function load() {
    window.EdShell.showPanel(
      "confluence",
      isMatrix()
        ? {
            expirationDate: window.EdShell.getExpiry(),
            lookback: "open",
            centre: centre,
          }
        : null,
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

  // a line of the ladder (the price, a bound of the expected move, the day's high or low) moved
  // to its place among the rows that carry a price, highest first: above the first one under
  // its own price; hidden while that price lies outside the rows shown or is not known. A line
  // placed carries its price too, so the next one finds its place against it
  function placeLine(line, price) {
    var body = line.parentNode;
    line.hidden = true;
    line.removeAttribute("data-p");
    if (price == null) return;
    var ladder = body.querySelectorAll("tr[data-p]:not([hidden])");
    var prices = [];
    ladder.forEach(function (tr) {
      prices.push(Number(tr.getAttribute("data-p")));
    });
    var under = window.EdDraw.rowUnder(price, prices);
    if (under == null) return;
    line.hidden = false;
    line.setAttribute("data-p", price);
    // NodeList.item is null past the last row: the line then goes after them all
    body.insertBefore(line, ladder.item(under));
  }

  // the header's own price row on the ladder: the price's line, and the day's high and low as
  // Schwab sends them (HIGH_PRICE, LOW_PRICE), each written by the page's one formatter
  function placeQuote() {
    if (!quote) return;
    var q = quote;
    [
      ["cmDayHigh", q.HIGH_PRICE],
      ["cmDayLow", q.LOW_PRICE],
      ["cmSpot", q.LAST_PRICE],
    ].forEach(function (line) {
      var tr = document.getElementById(line[0]);
      if (!tr) return;
      var said = tr.querySelector("[data-day]");
      if (said) said.textContent = orDash(window.EdFormat.price(line[1]));
      placeLine(tr, line[1]);
    });
  }
  // every streamed price row: the selected ticker's moves its lines at once
  window.addEventListener("ed:quote_tick", function (e) {
    var q = e.detail;
    if (!q || q.ticker !== state().key) return;
    quote = q;
    if (isMatrix()) placeQuote();
  });

  // a served tone as one more class; none for a tone not known
  function toned(tone) {
    return tone ? " " + esc(tone) : "";
  }
  // a hover: why a value is "-", or what it is; none with no words
  function hover(words) {
    return words ? ' title="' + esc(words) + '"' : "";
  }
  // a served percent as a CSS length
  function at(value) {
    return Number(value) + "%";
  }
  // a served amount's side as a class: green to buy or up, red to sell or down
  function side(value) {
    return window.EdDraw.bySign(value, "pos", "neg", "");
  }
  // the served words that are known, joined; none of them known: null
  function joined(words, by) {
    var known = words.filter(Boolean);
    return known.length ? known.join(by) : null;
  }

  // where a value comes from, as its tag: Schwab's own, measured from Schwab's, or our estimate
  var TAGS = {
    schwab: '<span class="cms-tag-s">SCHWAB</span>',
    measured: '<span class="cms-tag-m">MEASURED</span>',
    derived: '<span class="cms-tag-d">DERIVED</span>',
    est: '<span class="cms-tag-e">EST.</span>',
  };

  // one card of the band: its name and tag, its served value, a graphic, one small line; what it
  // is and the rest of its readings on its hover
  function card(id, name, tag, parts, words, cls) {
    return (
      '<div class="cms-card' +
      toned(cls) +
      '" id="' +
      id +
      '"' +
      hover(words) +
      '><div class="cms-k">' +
      name +
      " " +
      TAGS[tag] +
      "</div>" +
      parts.join("") +
      "</div>"
    );
  }
  function value(text, tone) {
    return '<div class="cms-v' + toned(tone) + '">' + esc(orDash(text)) + "</div>";
  }
  // a near cell's hover: why it is a dash or not live, else each family's points on its odds
  function nearWhy(row) {
    return row.touch_near_reason || row.touch_parts_said;
  }
  function small(text) {
    return '<div class="cms-n">' + esc(orDash(text)) + "</div>";
  }
  function ends(words) {
    return (
      '<div class="cms-ends">' +
      words
        .map(function (w) {
          return "<span>" + esc(orDash(w)) + "</span>";
        })
        .join("") +
      "</div>"
    );
  }
  // a mark where a served percent stands along a bar; not known is not drawn
  function markAt(value) {
    return value == null ? "" : '<i class="cms-mark" style="left:' + at(value) + '"></i>';
  }
  // a track with a served fill (where it starts and how wide, in percent) and a mark; either
  // not known is not drawn
  function track(fill, mark) {
    return (
      '<div class="cms-track">' +
      (fill && fill.width != null
        ? '<i class="cms-fill' +
          toned(fill.tone) +
          '" style="left:' +
          at(fill.from) +
          ";width:" +
          at(fill.width) +
          '"></i>'
        : "") +
      markAt(mark) +
      "</div>"
    );
  }

  // Direction: the lean at the close as its heavier side and both sides' odds, the options' own
  // odds of the same close as a mark on them and in words under them, and the lean at
  // the end of the next 15 minutes apart from it in the name's row; the strike the price is more
  // likely to touch first is the Lines column's and the band's; the push and the size on the hover
  function directionCard(o) {
    return card(
      "cmDirection",
      '<small class="cms-aside' +
        toned(side(o.lean_near_way)) +
        '" id="cmNearLean">' +
        esc(o.near_window_text) +
        " " +
        esc(orDash(o.lean_near_said)) +
        "</small>Direction",
      "est",
      [
        value(o.lean_said == null ? null : o.lean_said + " to close", side(o.lean_way)),
        o.lean_up == null
          ? track(null, o.lean_priced_up)
          : '<div class="cms-split"><i class="pos" style="width:' +
            at(o.lean_up) +
            '"></i><i class="neg" style="width:' +
            at(o.lean_down) +
            '"></i>' +
            markAt(o.lean_priced_up) +
            "</div>",
        small(o.lean_priced_said),
      ],
      joined(
        [
          o.lean_reason,
          o.lean_near_said == null ? o.lean_near_reason : null,
          o.lean_finer_said,
          o.lean_parts_said,
          o.family_trust_said,
          o.target_said || o.target_reason,
          o.drift_dollars_text && "Push: net hedging flow " + o.drift_dollars_text + " a share.",
          o.drift_when_said,
          o.story_text,
        ],
        " ",
      ),
    );
  }

  // who agrees: which way each independent reading points, a pill each with its served side
  // and dollars; what the reading is on its hover. After them the pressure on the stock now
  // and the order flow's push the forecast reads, each as served, the measure and
  // its assumption on the hover
  function agreement(parts, o) {
    return (
      '<div class="cms-agree" id="cmAgree"><span title="Which way each independent reading points, side by side: none is weighted or blended.">Agreement</span>' +
      parts
        .map(function (p) {
          return (
            '<span class="cms-pill' +
            toned(p.agree_tone) +
            '"' +
            hover(p.agree_hover) +
            ">" +
            esc(joined([p.agree_part, p.agree_said, p.agree_amount_text], " · ")) +
            "</span>"
          );
        })
        .join("") +
      '<span id="cmPressure"' +
      hover(joined([o.flow_push_said || o.flow_push_reason, o.flow_push_note], " ")) +
      ">" +
      esc("Pressure: " + joined([o.pressure_said, o.off_exchange_text, o.flow_push_line], " · ")) +
      "</span></div>"
    );
  }

  // the stock's order flow imbalance: its served words and its bar from the middle
  function flowCard(o) {
    return card(
      "cmFlow",
      "Order flow",
      "measured",
      [
        value(o.quote_flow_text, o.quote_flow_aged ? "cms-aged" : side(o.quote_flow)),
        track(
          { from: o.quote_flow_from_pct, width: o.quote_flow_width_pct, tone: side(o.quote_flow) },
          50,
        ),
        ends(["selling", "buying"]),
      ],
      joined(
        [
          o.quote_flow_reason,
          "The stock's order flow imbalance: buying less selling at its best bid and ask over the last minute, from Schwab's quote sizes. Right of the middle: buying.",
        ],
        " ",
      ),
    );
  }

  // the gamma regime: the dealers' side over every expiry, and the shown expiry's amplifier at
  // the price; the two can point apart, so the card says which expiries each is of
  function regimeCard(o) {
    return card(
      "cmRegime",
      "Gamma regime",
      "est",
      [
        value(o.gamma_regime_text, o.gamma_regime_tone),
        small("net gamma, all expiries · × this expiry"),
      ],
      joined(
        [
          o.gamma_regime_reason,
          "The word: the dealers' net gamma over every open expiry. Short gamma: their hedging adds to a move. Long gamma: it dampens one. The ×: the amplifier of the expiry shown alone, at the strike nearest the price, above ×1 where it adds to a move; so the two can differ.",
        ],
        " ",
      ),
    );
  }

  // the net hedging flow to the close: its shares and dollars, its size against a normal close,
  // and the into-the-close reading on the hover
  function hedgeCard(body) {
    var o = body.obligations;
    return card(
      "cmHedge",
      "Hedging flow",
      "est",
      [
        value(o.by_close_short_text, side(o.by_close_shares)),
        track({ from: 0, width: o.by_close_share, tone: side(o.by_close_shares) }, null),
        ends([o.by_close_share_short_text]),
      ],
      joined(
        [
          o.by_close_text || o.by_close_reason,
          o.by_close_share_text,
          "Into the close" +
            (body.into_from_text ? " (from " + body.into_from_text + ")" : "") +
            ":",
          o.into_regime_text,
          o.REGULAR_MARKET_CHANGE_PERCENT_text &&
            o.REGULAR_MARKET_CHANGE_PERCENT_text + " on the day,",
          "leveraged funds " + orDash(joined([o.into_funds_said, o.into_funds_text], " ")),
          o.into_funds_share_text && "(" + o.into_funds_share_text + ")",
          o.into_funds_reason && "(" + o.into_funds_reason + ")",
          "→ " + joined([o.into_verdict_text, o.into_verdict_way], " "),
        ],
        " ",
      ),
    );
  }

  // the expected move left and over the next 15 minutes, its bounds, and the price between them
  function moveCard(body) {
    var o = body.obligations;
    var r = body.ruler;
    return card(
      "cmMove",
      "Expected move",
      "derived",
      [
        '<div class="cms-v">± ' +
          esc(orDash(o.move_left_text)) +
          ' <span class="cms-dim">· ' +
          esc(o.near_window_text) +
          " ± " +
          esc(orDash(o.move_near_text)) +
          "</span></div>",
        track(
          r
            ? { from: r.expected_range.from_pct, width: r.expected_range.width_pct, tone: "size" }
            : null,
          r ? r.price_at_pct : null,
        ),
        ends([o.move_low_text, o.move_high_text]),
      ],
      joined(
        [
          "One standard deviation to the next regular close: the price × Schwab's at-the-money implied volatility × √(time left). The bar runs from the low bound to the high bound; the mark is the price.",
          body.to_close_text,
          o.lean_reason,
        ],
        " ",
      ),
    );
  }

  // today's realized volatility over what was priced, the Bayes level now
  function realizedCard(o) {
    return card(
      "cmRealized",
      "Realized vol",
      "est",
      [
        value(o.realized_ratio_text),
        track({ from: 0, width: o.realized_ratio_place, tone: "size" }, 50),
        ends(["0", "priced", "2×"]),
      ],
      o.realized_ratio_hover || o.lean_reason,
    );
  }

  // the market's depth: the price's response to the stock's order flow today
  function depthCard(o) {
    return card(
      "cmDepth",
      "Depth",
      "measured",
      [
        value(o.price_response_text, o.price_response_aged ? "cms-aged" : ""),
        small("price impact today"),
      ],
      joined([o.price_response_reason, o.price_response_hover, o.price_response_note], " "),
    );
  }

  // the gamma squeeze conditions in place below and above the price, a dot each
  function squeezeCard(o) {
    var dots = function (n, cls) {
      return [0, 1, 2, 3]
        .map(function (i) {
          return '<b class="' + (i < n ? cls : "") + '"></b>';
        })
        .join("");
    };
    return card(
      "cmSqueeze",
      "Squeeze",
      "est",
      [
        '<div class="cms-v cms-dots">▼ ' +
          dots(o.squeeze_down, "neg") +
          ' <span class="cms-dim">▲</span> ' +
          dots(o.squeeze_up, "pos") +
          "</div>",
        small(o.squeeze_said),
      ],
      o.squeeze_hover,
      o.squeeze_marked ? "cms-near" : "",
    );
  }

  // the band: one value a card, each with its graphic; every word and place served
  function band(body) {
    var o = body.obligations;
    return (
      '<div class="cms-band" id="cmBand">' +
      [
        directionCard(o),
        flowCard(o),
        regimeCard(o),
        hedgeCard(body),
        moveCard(body),
        realizedCard(o),
        depthCard(o),
        squeezeCard(o),
      ].join("") +
      "</div>" +
      agreement(o.agree, o)
    );
  }

  // how much of what the minute removed from a side of the best quote was added back: its
  // served share as a percent and as a bar whose mark is the whole (100%), full at twice it
  function refilled(name, share) {
    return (
      '<span class="cms-dim">' +
      name +
      '</span><span class="cms-refill"><i style="width:' +
      window.EdDraw.pct(window.EdDraw.barWidth(share, 2)) +
      '"></i></span><b>' +
      esc(orDash(window.EdFormat.percent(share))) +
      "</b>"
    );
  }

  // the READ's minute, once for the ticker: what the quote's middle did against today's usual
  // response to the minute's flow (the first line's served words: the same on every line), and
  // the refill of the best ask and bid; the refill's whole sentence on the hover
  function tape(body) {
    var o = body.obligations,
      first = body.level_reads[0];
    if (!first) return "";
    return (
      '<div class="cms-tape" id="cmTape"' +
      hover(joined([first.read_answer_text, o.refill_said], " ")) +
      '><span class="cms-tape-said">' +
      esc(first.read_answer_text) +
      "</span>" +
      refilled("best ask refilled", o.ask_refill) +
      refilled("best bid refilled", o.bid_refill) +
      '<span class="cms-dim">of the shares the minute removed, traded or cancelled (est.)</span></div>'
    );
  }

  // the READ: what the stock has done at the strikes beside its price, the nearer first, a
  // column each: its label, its words and since when; on one line which way each reading
  // leans and whether they agree, then the strike's calls and puts, who traded at the strike
  // over the last minute, where the price is and the quote pressure now; then what changed it
  // and what it said before. Under them, once, the minute's answer and refill (tape). Every
  // word is served, the rule on the strip's hover, and a line too long for its column whole
  // on its own hover
  function readStrip(body) {
    var lines = body.level_reads.map(function (r) {
      var now = joined([r.read_where_text, r.read_pressure_text], " · ");
      var rest = joined([r.read_options_text, r.read_response_text, now], " ");
      var before = joined([r.read_trigger_text, r.read_past_text], " · ");
      return (
        '<div class="cms-read-line"><div><span class="cms-pill' +
        toned(r.read_candidate ? "cms-near" : "") +
        '">' +
        esc(r.read_label) +
        "</span><b>" +
        esc(r.read_said) +
        '</b><span class="cms-dim">' +
        esc(orDash(r.read_since_text)) +
        "</span></div>" +
        "<div" +
        hover(joined([r.read_leans_text, rest], " ")) +
        ">" +
        esc(r.read_leans_text) +
        '<span class="cms-dim"> ' +
        esc(rest) +
        "</span></div>" +
        '<div class="cms-dim"' +
        hover(before) +
        ">" +
        esc(orDash(before)) +
        "</div></div>"
      );
    });
    return (
      '<div class="cms-read" id="cmRead"' +
      hover(body.level_reads_rule_text) +
      '><span class="cms-read-k">Read ' +
      TAGS.est +
      "</span>" +
      (body.level_reads_reason
        ? '<span class="cms-dim">' + esc(body.level_reads_reason) + "</span>"
        : "") +
      lines.join("") +
      tape(body) +
      "</div>"
    );
  }

  // the page's heading: the ticker with the header's own price, and what the matrix reads
  function head(body) {
    var o = body.obligations;
    var meta = [
      body.available ? body.status_text : body.reason,
      body.expiry_said,
      body.to_close_text,
      body.last_values_text,
      o && o.lean_without_said && "forecast " + o.lean_without_said,
    ]
      .concat(body.notes)
      .filter(Boolean);
    return (
      '<div class="cms-head"><h1>' +
      esc(body.ticker) +
      ' Confluence</h1><span class="cms-px" data-live-price></span><span class="cms-meta" ' +
      'id="cmMeta">' +
      esc(meta.join(" · ")) +
      '</span><span class="cms-key" id="cmKey" tabindex="0">colours and marks' +
      LEGEND +
      "</span></div>"
    );
  }

  // what the shades and the marks say: the one heat rule, as the picture's legend; opened from
  // its chip in the heading (hover or focus), so it takes no row of the page
  var LEGEND =
    '<div class="cms-legend" id="cmLegend"><span>Size, no direction: ' +
    '<i class="cms-sw size1"></i><i class="cms-sw size3"></i><i class="cms-sw size5"></i></span>' +
    '<span>Negative / sold: <i class="cms-sw neg5"></i><i class="cms-sw neg3"></i>' +
    '<i class="cms-sw neg1"></i> <i class="cms-sw pos1"></i><i class="cms-sw pos3"></i>' +
    '<i class="cms-sw pos5"></i> Positive / bought</span>' +
    "<span>Odds shaded on 0 to 100%, every other column against its own largest value among the strikes shown " +
    '· <span class="cms-est">dotted underline</span>: our estimate · "-": not known, ' +
    'never shaded · <span class="cms-aged">amber</span>: not live, a value of the last ' +
    "session or a newest trade older than 30 seconds, never shaded</span>" +
    "<span>Direction: the lean at the close, and apart from it (15 min) the lean at the end " +
    "of the next 15 minutes; each the share of the model's paths above the price then, not " +
    "a strike's odds of a touch</span></div>";

  // the table's heads: the groups with where their values come from, then each column with its
  // fields and formula on hover
  function tableHead(o, nearHead) {
    return (
      '<thead><tr class="cms-g">' +
      '<th class="cms-lane" title="The price, the expected move\'s bounds and the day\'s range, each a pill at its own height.">Lines</th>' +
      '<th colspan="2">Strike</th>' +
      '<th colspan="4" title="Forecasts: where the price may go. One model: the odds the options price at every strike, a Bayes level from the minutes traded today, simulated paths. Graded by the report card.">Ahead</th>' +
      '<th colspan="4"' +
      hover(o && o.option_flow_reason) +
      ">Dealer hedging " +
      TAGS.est +
      (o && o.option_flow_known_text
        ? "<small>" + esc(o.option_flow_known_text) + "</small>"
        : "") +
      "</th>" +
      '<th colspan="3">Now ' +
      TAGS.schwab +
      "</th>" +
      '<th colspan="9">Today so far ' +
      TAGS.schwab +
      " " +
      TAGS.measured +
      "</th>" +
      '<th colspan="2" title="Named levels at the strike and the report card\'s grade for it.">Record</th>' +
      '</tr><tr class="cms-c">' +
      '<th class="cms-lane"></th>' +
      '<th title="Schwab: the listed strike.">Strike</th>' +
      '<th title="The strike less the live price.">Δ pts</th>' +
      '<th title="The odds the market prices of a touch of this strike before the next regular close: the price simulated on the volatility the options price at every strike, with no dealers and no flow. No view of ours.">Touch<small>market</small></th>' +
      "<th title=\"The model's odds of a touch by the close, est.: the same simulation with the amplifier at each strike the price crosses, the size of the minutes traded today against what was priced, and the net hedging flow to the close. Its edge over the market, in points, is on each cell's hover.\">Touch<small>model</small></th>" +
      "<th title=\"The model's odds of a touch within the next 15 minutes, est.; inside the last 15 minutes of the session, within the exact time left to the close, named here; in amber while the session is closed: the last session's call, not live. Each cell's hover has each family's points on its odds, the order flow's push among them.\">" +
      (nearHead ? '<small class="cms-aged">' + esc(nearHead) + "</small>" : "") +
      "Touch<small>" +
      esc(o.near_window_text) +
      "</small></th>" +
      "<th title=\"The gamma effect at this strike, the amplifier, est.: the market's own share of the dollars it takes to move the price through the strike. Above ×1 the dealers' hedging adds to a move here (red); under ×1 it dampens one (green). The read, the dollars to get through and the dealers' trade are on each cell's hover.\">Gamma<small>effect</small></th>" +
      '<th title="Net gamma exposure at this strike in the expiry shown, est., in dollars per 1% move: (calls − puts) × GAMMA × 100 × price² × 1%, on the convention dealers long calls, short puts.">Net gamma<small>this expiry</small></th>' +
      '<th title="Net gamma exposure at this strike over every open expiry, est., in dollars per 1% move: the same sum over every expiry of the chain.">Net gamma<small>all expiries</small></th>' +
      '<th title="What the dealers must trade at this strike by the close, est., in dollars of stock: its delta decay (charm) and its expiry unwind. Plus: they buy.">Due by close</th>' +
      "<th title=\"The hedging flow of the session's option trades at this strike, est., in dollars of stock: each trade read as the customer's side (est.), × DELTA × the multiplier. Plus: the dealers bought stock.\">Hedged today</th>" +
      "<th title=\"Schwab's newest trade at this strike: LAST_SIZE, + a customer bought or − sold, by the trade's size and price against the quote in force (est.), with its age; amber and unshaded once older than 30 seconds.\">Traded now<small>size · age</small></th>" +
      "<th title=\"Quoted size, net, puts: the contracts quoted to buy less those quoted to sell at the best prices, every exchange's from Schwab's option book; each cell's hover says what it counts.\">Quoted net<small>puts</small></th>" +
      "<th title=\"Quoted size, net, calls: the contracts quoted to buy less those quoted to sell at the best prices, every exchange's from Schwab's option book; each cell's hover says what it counts.\">Quoted net<small>calls</small></th>" +
      '<th title="Schwab TOTAL_VOLUME, puts at the strike: the day\'s running total.">Volume<small>puts</small></th>' +
      '<th title="Schwab TOTAL_VOLUME, calls at the strike: the day\'s running total.">Volume<small>calls</small></th>' +
      '<th title="Schwab OPEN_INTEREST, puts at the strike: as of the prior clearing, fixed all session.">OI<small>puts</small></th>' +
      '<th title="Schwab OPEN_INTEREST, calls at the strike: as of the prior clearing, fixed all session.">OI<small>calls</small></th>' +
      '<th title="Volume today over open interest, puts.">Vol ÷ OI<small>puts</small></th>' +
      '<th title="Volume today over open interest, calls.">Vol ÷ OI<small>calls</small></th>' +
      '<th title="Signed volume today, puts: contracts the customers bought less those they sold (est.), the trades Schwab shows.">Signed vol<small>puts</small></th>' +
      '<th title="Signed volume today, calls: contracts the customers bought less those they sold (est.), the trades Schwab shows.">Signed vol<small>calls</small></th>' +
      '<th title="Schwab VOLATILITY at this strike, in percent. Second number and shade: the change since the open in its difference from the at-the-money strike, in vol points. Green: getting richer today. Red: getting cheaper.">Implied vol<small>skew chg today</small></th>' +
      '<th class="cms-l" title="The key levels nearest this strike, one pill each, each at its own price.">Key levels</th>' +
      "<th title=\"Proving, Working or Failing: how this row's calls have done against the market's odds over the whole record of marked sessions.\">Grade</th>" +
      "</tr></thead>"
    );
  }
  var COLS = 25,
    EDGE_COLS = 24;

  // a cell whose value is not known: "-", why on its hover, never shaded
  function none(reason, cls) {
    return '<td class="cms-missing' + toned(cls) + '"' + hover(reason) + ">-</td>";
  }

  // one heat cell: its served words, shaded by the one heat rule against its column's served
  // largest value (`cell.peak`): toward green or red by its sign when `cell.signed`, toward blue
  // for a size with no direction; "-" with why when the words are not known
  function shaded(text, cell) {
    if (text == null) return none(cell.why, cell.cls);
    var colors = cell.signed ? heat : { zero: heat.zero, pos: heat.size, neg: heat.size };
    var fill = cell.aged ? null : window.EdDraw.heatFill(cell.by, cell.peak, colors);
    return (
      '<td class="cms-heat' +
      toned(cell.cls) +
      '"' +
      (fill
        ? ' style="background:rgb(' +
          fill.join(",") +
          ");color:" +
          window.EdDraw.heatInk(fill) +
          '"'
        : "") +
      hover(cell.why) +
      ">" +
      esc(text) +
      "</td>"
    );
  }

  // a pair's side (0 the call's, 1 the put's) of a served pair and of its words; null when the
  // pair is not served
  function leg(pair, i) {
    return pair == null ? null : pair[i];
  }

  // one strike's ahead cells: the market's odds of a touch, the model's by the close and within
  // 15 minutes, and the gamma effect; the readings the picture folds in are on the hovers
  function aheadCells(row, peaks) {
    var pct = function (text) {
      return text == null ? null : text + "%";
    };
    return [
      shaded(pct(row.touch_baseline_text), {
        by: row.touch_baseline,
        peak: peaks.touch_close,
        why: row.touch_reason,
      }),
      shaded(pct(row.touch_close_text), {
        by: row.touch_close,
        peak: peaks.touch_close,
        cls: "cms-est",
        why:
          row.touch_reason ||
          joined(
            [
              row.touch_edge_text && "Edge over the market " + row.touch_edge_text + " points.",
              row.hold_if_touched_text && "Hold if touched " + row.hold_if_touched_text + "%.",
              row.touch_parts_said,
            ],
            " ",
          ),
      }),
      shaded(pct(row.touch_near_text), {
        by: row.touch_near,
        peak: peaks.touch_close,
        aged: row.touch_near_aged,
        cls: row.touch_near_aged ? "cms-est cms-aged" : "cms-est",
        why: nearWhy(row),
      }),
      shaded(row.amplifier_text, {
        by: row.amplifier_lean,
        peak: peaks.amplifier_lean,
        signed: true,
        cls: "cms-est",
        why:
          row.amplifier_reason ||
          joined(
            [
              row.path_said && row.path_said + ".",
              row.path_hover,
              row.hold_read_text && "Read: " + row.hold_read_text + ".",
              row.to_get_through_text &&
                "To get through: " + row.to_get_through_text + " of stock.",
              row.dealer_against_text &&
                "The dealers trade " + row.dealer_against_text + " against a move of 0.1%.",
            ],
            " ",
          ),
      }),
    ].join("");
  }

  // one strike's dealer-hedging and now cells
  function hedgingCells(row, peaks) {
    var trade =
      row.traded_now_text == null
        ? null
        : joined([row.traded_now_text, row.traded_now_age_text], " · ");
    return [
      shaded(row.net_gex_text, {
        by: row.net_gex,
        peak: peaks.net_gex,
        signed: true,
        cls: "cms-est",
        why: row.net_reason,
      }),
      shaded(row.net_gex_all_text, {
        by: row.net_gex_all,
        peak: peaks.net_gex_all,
        signed: true,
        cls: "cms-est",
        why: row.net_gex_all_reason,
      }),
      shaded(row.due_by_close_text, {
        by: row.due_by_close,
        peak: peaks.due_by_close,
        signed: true,
        cls: "cms-est",
        why: row.due_by_close_hover,
      }),
      shaded(row.flow_text, {
        by: row.flow,
        peak: peaks.flow,
        signed: true,
        cls: "cms-est",
        why: row.flow_hover || row.flow_reason,
      }),
      shaded(trade, {
        by: row.traded_now,
        peak: peaks.traded_now,
        signed: true,
        aged: row.traded_now_aged,
        cls: row.traded_now_aged ? "cms-aged" : undefined,
        why: row.traded_now_hover || row.traded_now_reason,
      }),
      shaded(leg(row.quoted_net_legs_text, 1), {
        by: leg(row.quoted_net_legs, 1),
        peak: peaks.quoted_net_legs,
        signed: true,
        why: row.quoted_net_hover || row.quoted_net_reason,
      }),
      shaded(leg(row.quoted_net_legs_text, 0), {
        by: leg(row.quoted_net_legs, 0),
        peak: peaks.quoted_net_legs,
        signed: true,
        why: row.quoted_net_hover || row.quoted_net_reason,
      }),
    ].join("");
  }

  // one strike's today cells: each side's volume, open interest, their ratio and signed volume,
  // and the volatility with its skew change
  function todayCells(row, peaks) {
    var count = window.EdFormat.count;
    var ratio = function (i) {
      var text = leg(row.vol_oi_legs_text, i);
      return text == null ? null : text + "×";
    };
    var vol = window.EdFormat.price(row.iv);
    return [
      shaded(count(leg(row.volume_legs, 1)), {
        by: leg(row.volume_legs, 1),
        peak: peaks.volume_legs,
        why: row.volume_hover,
      }),
      shaded(count(leg(row.volume_legs, 0)), {
        by: leg(row.volume_legs, 0),
        peak: peaks.volume_legs,
        why: row.volume_hover,
      }),
      shaded(count(leg(row.oi_legs, 1)), {
        by: leg(row.oi_legs, 1),
        peak: peaks.oi_legs,
        why: row.oi_hover || row.oi_reason,
      }),
      shaded(count(leg(row.oi_legs, 0)), {
        by: leg(row.oi_legs, 0),
        peak: peaks.oi_legs,
        why: row.oi_hover || row.oi_reason,
      }),
      shaded(ratio(1), {
        by: leg(row.vol_oi_legs, 1),
        peak: peaks.vol_oi_legs,
        why: row.vol_oi_reason,
      }),
      shaded(ratio(0), {
        by: leg(row.vol_oi_legs, 0),
        peak: peaks.vol_oi_legs,
        why: row.vol_oi_reason,
      }),
      shaded(leg(row.bought_sold_legs_text, 1), {
        by: leg(row.bought_sold_legs, 1),
        peak: peaks.bought_sold_legs,
        signed: true,
        why: row.bought_sold_hover || row.bought_sold_reason,
      }),
      shaded(leg(row.bought_sold_legs_text, 0), {
        by: leg(row.bought_sold_legs, 0),
        peak: peaks.bought_sold_legs,
        signed: true,
        why: row.bought_sold_hover || row.bought_sold_reason,
      }),
      shaded(vol == null ? null : joined([vol + "%", row.skew_change_text], " "), {
        by: row.skew_change,
        peak: peaks.skew_change,
        signed: true,
        why: joined([row.iv_hover || row.iv_reason, row.skew_change_reason], " "),
      }),
    ].join("");
  }

  // a strike's lane: the call at the strike the price is more likely to touch first; every
  // word served
  function lane(row, o) {
    var first =
      o.target_strike != null && row.strikePrice === o.target_strike
        ? '<span class="cms-call ' +
          side(row.price_side) +
          '" id="cmCall"' +
          hover(o.target_said) +
          ">" +
          window.EdDraw.bySign(row.price_side, "▲", "▼", "") +
          " " +
          esc(o.target_strike_text) +
          " first · " +
          esc(o.target_odds_text) +
          "%</span>"
        : "";
    return '<td class="cms-lane cms-l">' + first + "</td>";
  }

  // one strike's row, every cell served
  function strikeRow(row, body) {
    var pills = row.tags
      .map(function (t) {
        return '<span class="cms-pill"' + hover(t.hover) + ">" + esc(t.text) + "</span>";
      })
      .join("");
    return (
      '<tr class="cms-strike' +
      toned(Number(row.strikePrice) === bandStrike(body) ? "cms-picked" : "") +
      '" tabindex="0" data-p="' +
      Number(row.strikePrice) +
      '">' +
      lane(row, body.obligations) +
      '<td class="cms-k-strike"><b>' +
      esc(row.strikePrice_text) +
      "</b></td><td>" +
      esc(orDash(row.distance_text)) +
      "</td>" +
      aheadCells(row, body.peaks) +
      hedgingCells(row, body.peaks) +
      todayCells(row, body.peaks) +
      '<td class="cms-l cms-levels">' +
      pills +
      '</td><td class="cms-dim"' +
      hover(row.record_grade_reason) +
      ">" +
      esc(orDash(row.record_grade_text)) +
      "</td></tr>"
    );
  }

  // a line of the ladder: a pill at its own height among the strikes (placeLine). The price's is
  // the header's own; a bound of the expected move carries its served price and words
  function lineRow(id, cls, pill, price) {
    return (
      '<tr class="cms-line' +
      toned(cls) +
      '" id="' +
      id +
      '"' +
      (price == null ? "" : ' data-at="' + Number(price) + '"') +
      ' hidden><td colspan="' +
      COLS +
      '"><div class="cms-pl">' +
      pill +
      "</div></td></tr>"
    );
  }
  function lines(o) {
    var bound = function (id, name, price, text) {
      return lineRow(
        id,
        "cms-bound",
        '<span class="cms-pill" title="One standard deviation to the next regular close: the price ± the price × Schwab\'s at-the-money implied volatility × √(time left).">Expected move ' +
          name +
          " " +
          esc(orDash(text)) +
          "</span>",
        price,
      );
    };
    var day = function (id, name) {
      return lineRow(
        id,
        "cms-bound",
        '<span class="cms-pill" title="Schwab\'s ' +
          name.toUpperCase() +
          "_PRICE of today: every strike between the day's high and low has been touched today.\">Day " +
          name +
          " <span data-day></span></span>",
        null,
      );
    };
    return [
      bound("cmMoveHigh", "high", o.move_high, o.move_high_text),
      bound("cmMoveLow", "low", o.move_low, o.move_low_text),
      day("cmDayHigh", "high"),
      day("cmDayLow", "low"),
      lineRow(
        "cmSpot",
        "cms-last",
        '<span class="cms-pill cms-price" title="Schwab\'s last price, live: the line sits at the price\'s own height between the strikes.">Price <span class="cms-tag" data-live-price></span></span>',
        null,
      ),
    ].join("");
  }

  // the key levels past the strikes shown, each side as one row of words
  function edge(levels, said) {
    if (!levels || !levels.length) return "";
    return (
      '<tr class="cms-edge"><td class="cms-lane"></td><td colspan="' +
      EDGE_COLS +
      '">' +
      said +
      " " +
      levels
        .map(function (lv) {
          return "<span" + hover(lv.hover) + ">" + esc(lv.text) + "</span>";
        })
        .join(" · ") +
      "</td></tr>"
    );
  }

  // the strike the band under the table is about: the one a click picked while it is among
  // the rows, else the one the model's call names; null with neither
  function bandStrike(body) {
    var o = body.obligations;
    var shown = body.rows.some(function (row) {
      return Number(row.strikePrice) === picked;
    });
    return shown ? picked : o && o.target_strike != null ? Number(o.target_strike) : null;
  }

  // one family's points on a strike's odds: left of the middle it took away, right it added,
  // a half full at POINTS_FULL; then the points and their standard error. Not known: "-"
  var POINTS_FULL = 20;
  function familyPoints(name, points, error) {
    var width = window.EdDraw.pct(window.EdDraw.barWidth(points, POINTS_FULL));
    return (
      '<div class="cms-fam"><span class="cms-dim">' +
      name +
      '</span><span class="cms-half neg"><i style="width:' +
      window.EdDraw.bySign(points, "0", width, "0") +
      '"></i></span><span class="cms-half pos"><i style="width:' +
      window.EdDraw.bySign(points, width, "0", "0") +
      '"></i></span><b class="' +
      side(points) +
      '">' +
      esc(orDash(window.EdFormat.points(points))) +
      '</b><span class="cms-dim">' +
      (error == null ? "" : "± " + esc(window.EdFormat.tenth(error))) +
      "</span></div>"
    );
  }
  function familyBox(name, parts) {
    return (
      '<div><div class="cms-dim">' +
      name +
      "</div>" +
      familyPoints("dealers", parts.dealer_points, parts.dealer_points_error) +
      familyPoints("realized vol", parts.realized_points, parts.realized_points_error) +
      familyPoints("funds", parts.funds_points, parts.funds_points_error) +
      familyPoints("order flow", parts.flow_points, parts.flow_points_error) +
      "</div>"
    );
  }
  // served odds, a number's text, with its percent sign; not known stays not known
  function odds(text) {
    return text == null ? null : text + "%";
  }
  function pair(name, text) {
    return (
      '<div class="cms-pair"><span class="cms-dim">' +
      name +
      "</span><b>" +
      esc(orDash(text)) +
      "</b></div>"
    );
  }

  // the setup, the model's own call said as one: the strike the price is more likely to touch
  // first, the strike that proves it wrong, the odds of that order, the odds it is touched in
  // the near window and by the close, and how often it then holds. At another strike: where
  // the call is. With no call: why. An estimate, graded by the report card; never an order
  function setupBox(row, o) {
    var here = o.target_strike != null && Number(o.target_strike) === Number(row.strikePrice);
    return (
      '<section id="cmSetup"' +
      hover(o.target_said || o.target_reason) +
      "><h4>Setup " +
      TAGS.est +
      "</h4>" +
      (here
        ? '<div class="cms-setup ' +
          side(row.price_side) +
          '">' +
          window.EdDraw.bySign(row.price_side, "▲", "▼", "") +
          " toward " +
          esc(o.target_strike_text) +
          '</div><div class="cms-pair"><span class="cms-dim">wrong at</span><b>' +
          esc(orDash(o.wrong_if_strike_text)) +
          "</b></div>" +
          pair(esc(o.target_strike_text) + " first", odds(o.target_odds_text)) +
          pair("options' own odds", odds(o.target_priced_odds_text)) +
          pair("touch in " + esc(o.near_window_text), odds(row.touch_near_text)) +
          pair("holds if touched", odds(row.hold_if_touched_text))
        : '<div class="cms-dim">' +
          esc(
            o.target_strike_text == null
              ? orDash(o.target_reason)
              : "the model's call is at " + o.target_strike_text + ", not here",
          ) +
          "</div>") +
      "</section>"
    );
  }

  // what a strike's row does not know, a chip each, its served reason on the hover
  var UNKNOWN = [
    ["touch by close", "touch_reason"],
    ["touch 15 min", "touch_near_reason"],
    ["gamma effect", "amplifier_reason"],
    ["hold score", "hold_score_reason"],
    ["volume", "volume_reason"],
    ["signed volume", "bought_sold_reason"],
    ["order imbalance", "order_imbalance_reason"],
    ["volatility change", "iv_change_reason"],
    ["skew change", "skew_change_reason"],
    ["volume pace", "pace_reason"],
  ];
  function unknownBox(row) {
    var chips = UNKNOWN.filter(function (u) {
      return row[u[1]];
    }).map(function (u) {
      return "<span" + hover(row[u[1]]) + ">" + u[0] + "</span>";
    });
    return (
      '<section id="cmUnknown"><h4>Not known here</h4><div class="cms-chips">' +
      (chips.length ? chips.join("") : '<span class="cms-dim">nothing</span>') +
      "</div></section>"
    );
  }

  // the band under the table, one strike's: its setup, what moved the model's odds off the
  // options' (each family's points, est.), the dealers' trades behind it, and what is not
  // known there. Only what the strike's row does not already show; every value served
  function strikeBand(body) {
    var o = body.obligations,
      at = o ? bandStrike(body) : null;
    var row = body.rows.filter(function (r) {
      return Number(r.strikePrice) === at;
    })[0];
    if (!row) return "";
    return (
      '<div class="cms-sb" id="cmStrike"><div class="cms-sb-id"><b>' +
      esc(row.strikePrice_text) +
      '</b><span class="cms-dim">' +
      esc(orDash(row.distance_text)) +
      " pts</span></div>" +
      setupBox(row, o) +
      '<section id="cmFamilies"' +
      hover(row.touch_parts_said) +
      "><h4>What moved the model's odds off the options' " +
      TAGS.est +
      '</h4><div class="cms-two">' +
      (row.touch_close_parts
        ? familyBox("touch by the close, points", row.touch_close_parts)
        : "") +
      (row.touch_near_parts
        ? familyBox("touch in " + esc(o.near_window_text) + ", points", row.touch_near_parts)
        : "") +
      "</div></section>" +
      '<section id="cmBehind"><h4>Dealers\' trades behind this strike ' +
      TAGS.est +
      '</h4><div class="cms-two"><div>' +
      pair("to push through", row.to_get_through_text) +
      pair("hedge per 0.1%", row.dealer_hedge_text) +
      pair("if volatility falls 1 pt", row.vanna_trade_text) +
      "</div><div>" +
      pair("delta decay by close", row.decay_to_close_text) +
      pair("expiry unwind", row.expiry_unwind_text) +
      "</div></div></section>" +
      unknownBox(row) +
      "</div>"
    );
  }

  // the table: the strikes highest first, the lines among them (placed by placeLine), the key
  // levels past them at its two ends; with no row, why
  function table(body, rows) {
    if (!rows.length) return '<div class="cms-none">' + esc(orDash(body.reason)) + "</div>";
    return (
      '<div class="cms-scroll"><table class="cms-table" id="cmFrame">' +
      tableHead(body.obligations, body.touch_near_head_text) +
      '<tbody class="cms-rows" id="cmRows">' +
      edge(body.levels_above, "▲ above the shown strikes:") +
      rows
        .map(function (row) {
          return strikeRow(row, body);
        })
        .join("") +
      edge(body.levels_below, "▼ below the shown strikes:") +
      (body.obligations ? lines(body.obligations) : "") +
      "</tbody></table></div>" +
      strikeBand(body)
    );
  }

  // the matrix as served: the agreed page, its band of cards and its heat table, in every scope
  function draw(body) {
    var box = document.getElementById("cmBody");
    if (!box) return;
    var rows = Array.isArray(body.rows) ? body.rows : [];
    last = body;
    heat = window.EdShell.heatColors();
    box.innerHTML =
      '<div class="cms">' +
      head(body) +
      (body.obligations ? readStrip(body) + band(body) : "") +
      table(body, rows) +
      "</div>";
    window.EdShell.paintLivePrice(box);
    box.querySelectorAll("tr[data-at]").forEach(function (tr) {
      placeLine(tr, Number(tr.getAttribute("data-at")));
    });
    placeQuote();
  }

  // a strike's row picked, by a click or by Enter on it: the band under the table is that
  // strike's; picked again, the band is the model's own call's again
  function pick(e) {
    var tr = e.target.closest ? e.target.closest("#cmRows tr.cms-strike") : null;
    if (!tr || !last || (e.type === "keydown" && e.key !== "Enter")) return;
    var strike = Number(tr.getAttribute("data-p"));
    picked = picked === strike ? null : strike;
    draw(last);
  }
  document.addEventListener("click", pick);
  document.addEventListener("keydown", pick);

  // the view opened again keeps its rows where they were (the program centres them on the price
  // once it has left them)
  document.addEventListener("ed:view", load);
  // a new expiry chosen is a new matrix: its own strikes, around the price
  document.addEventListener("ed:expiry", function () {
    centre = null;
    picked = null;
    load();
  });
  document.addEventListener("ed:ticker", function () {
    centre = null;
    picked = null;
    quote = null;
    var box = document.getElementById("cmBody");
    if (box) window.EdShell.placeholder(box, "-"); // the last ticker's matrix is not this one's
    load();
  });
})();
