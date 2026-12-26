/* Trade Desk / Confluence Matrix. Draws the `confluence` panel. Computes nothing: every number,
   word, colour tone and level placement is served; the live price is the header's own row (one
   producer), drawn as one line at its place between the strikes (the drawing module places it). */
(function () {
  "use strict";

  var lastRows = [];
  // the selected ticker's price row, the header's own; null before its first
  var quote = null;
  // the strike the rows were last served centred on: asked with again, so the rows hold while the
  // price moves among them (the program centres them on the price once it leaves them)
  var centre = null;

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
  // expiry still open), at once and each time the chain or the levels change. Its Bought − sold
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

  // the price's row, moved to its place among the strikes' rows (highest first): above the first
  // strike under the price, from the price row; hidden while the price lies outside the rows
  // shown or none has come
  function placeLine() {
    var line = document.getElementById("cmSpot");
    if (!line) return;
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
  // every streamed price row: the selected ticker's moves the price's row at once
  window.addEventListener("ed:quote_tick", function (e) {
    var q = e.detail;
    if (!q || q.ticker !== state().key) return;
    quote = q;
    if (isMatrix()) placeLine();
  });

  // the level names of the ruler, each under its own mark, in the price order the program
  // serves: one that would run into a name before it drops to the next line down, and its box
  // grows by the lines used, so every name is read whole (EdDraw.stackNames)
  function placeLevels() {
    var ruler = document.getElementById("cmRuler");
    if (ruler) window.EdDraw.stackNames(ruler, ruler.querySelectorAll(".cms-level-name"));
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
      (o.into_funds_share_text
        ? ' <span class="cms-dim" id="cmFundsShare">(' + esc(o.into_funds_share_text) + ")</span>"
        : "") +
      '</span> <span class="cms-est">est.</span> → ' +
      esc(o.into_verdict_text) +
      (o.into_verdict_way
        ? ' <b class="' + esc(o.into_verdict_tone) + '">' + esc(o.into_verdict_way) + "</b>"
        : "") +
      "</div>"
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
    '<th class="cms-l cms-s" title="The probability of a touch: that the price trades at this strike before the next regular close (the blue bar and the first number) and within the next 15 minutes (the yellow bar and the second number; a dash while the regular session is closed). The white tick is the baseline, the odds the market prices: the price simulated on the volatility the options price at every strike, with no dealers and no flow. The score runs the same simulation with the amplifier at each strike the price crosses, the size of the minutes traded today against what was priced, and the net hedging flow to the close. est.">Probability of touch<small>by the close, then next 15 min</small></th>' +
    '<th title="The probability of touch less the baseline, in points: what the dealers and the flow add to or take from the odds the options alone imply.">Edge<small>over baseline</small></th>' +
    '<th class="cms-l" title="The odds that the price, once it trades at this strike, does not go on a quarter of the move left past it by the close: of the simulated prices that reach this strike, the share that do not go on. est.">Hold if touched</th>' +
    '<th class="cms-l" title="Stalls: the dealers trade against a move here at least as much as the market itself absorbs. Slows: they trade against it, by less. Runs: they trade with it. est., on the convention: dealers long calls, short puts.">Read</th>' +
    '<th class="cms-l cms-s" title="The dollars it takes to move the price 0.1% through the strike: what the market trades for such a move (the dollars of its sessions over their ranges), plus what the dealers trade against it, less what they trade with it. est.">To get through<small>dollars of stock</small></th>' +
    "<th title=\"The dollars the dealers trade against a move of 0.1% through the strike: above 0 they trade against it, under 0 with it. The expiry's gamma if the price were here, on the morning's open interest (dealers long calls, short puts) moved by today's option trades (dealers take the other side of each; the side of most is estimated).\">Dealers must<small>per 0.1%, est.</small></th>" +
    '<th class="cms-l" title="The market\'s own share of the dollars to get through, against this expiry\'s dealers alone (the gamma regime reads every open expiry): left of the middle (×1) the dealers\' hedging dampens a move here, right of it it adds to one. ×10+ : ten times or more, or no bound at all.">Amplifier</th>' +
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
      '<td class="cms-l cms-s"' +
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

  // the matrix as served: the agreed page, its top and its table of strike, score, why, key
  // levels and grade, in every scope: Auto, Wider and All available draw the one agreed page
  function draw(body) {
    var box = document.getElementById("cmBody");
    if (!box) return;
    var rows = Array.isArray(body.rows) ? body.rows : [];
    lastRows = rows;
    box.innerHTML =
      '<div class="cms">' + (body.obligations ? top(body) : "") + scoreTable(body, rows) + "</div>";
    window.EdShell.paintLivePrice(box);
    placeLevels();
    placeLine();
  }

  // the view opened again keeps its rows where they were (the program centres them on the price
  // once it has left them)
  document.addEventListener("ed:view", load);
  // a new expiry chosen is a new matrix: its own strikes, around the price
  document.addEventListener("ed:expiry", function () {
    centre = null;
    load();
  });
  document.addEventListener("ed:ticker", function () {
    centre = null;
    quote = null;
    var box = document.getElementById("cmBody");
    if (box) window.EdShell.placeholder(box, "-"); // the last ticker's matrix is not this one's
    load();
  });
})();
