/* Ed Console — Options/Gamma supporting panels. PRESENTATION ONLY.
   Key Levels rail  <- the page's socket      (the `terrain:levels` panel, the published levels)
   GEX by Strike    <- the page's socket      (the `strikes:gbs` panel, per-strike net_gex_1pct$)
   Strike Detail    <- the page's socket      (the `chain:detail` panel, vendor per-contract OI/vol/greeks)
   Vanna / Charm    <- the page's socket      (the `vanna` / `charm` panels, per-strike net)
   Specifications   <- the page's socket      (the `chain:structures` panel, contract terms)
   Options Level II is ed-gamma-book.js's.
   No trading semantics are computed here. Bar scaling is visual normalisation over the
   already-computed displayed values; distances/positions are formatting only. */
(function () {
  "use strict";

  function txt(id, v) {
    var e = document.getElementById(id);
    if (e) e.textContent = v;
  }
  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;

  // Delta/DEX and Open Interest fall back to displaying the SAME gamma `.sub-pane` (they have
  // no dedicated pane of their own -- showSubPane()'s fallback rule), which is where Key
  // Levels/GEX-by-Strike/PCR/Options Time & Sales all physically live. A 'gamma'-only check
  // would freeze all four panels on Delta/DEX or OI (a ticker switch there would leave the
  // PREVIOUS ticker's spot/flip/wall values) -- every check in this file recognizes all
  // three, exactly like ed-gamma.js's _isGammaFamilySubview.
  function isGamma() {
    var s = window.EdShell.getState();
    return (
      s.workspace === "options" &&
      (s.subview === "gamma" || s.subview === "dex" || s.subview === "oi")
    );
  }
  var ticker = window.EdShell.ticker;

  // ---------- Key Levels rail: the `terrain:levels` panel (push.terrain), sent on the page's
  // socket while a Gamma tab is on, at once and each time the levels change ----------
  var _levels,
    _levelsTicker = null; // the panel as last sent for the ticker on screen
  var _price; // the `levels:kl` panel as last sent for the ticker on screen
  function loadLevels() {
    if (!isGamma()) {
      window.EdShell.showPanel("terrain:levels", null);
      window.EdShell.showPanel("levels:kl", null);
      return;
    }
    if (_levelsTicker !== ticker()) {
      _levelsTicker = ticker();
      _levels = undefined;
      _price = undefined;
    }
    renderLevels(_levels);
    renderPriceLevels(_price);
    // the put/call ratios of the expiry chosen (null: every expiry's), served for it
    window.EdShell.showPanel("terrain:levels", { expirationDate: window.EdShell.getExpiry() });
    window.EdShell.showPanel("levels:kl", { tf: "1" });
  }
  document.addEventListener("ed:panel", function (e) {
    if (e.detail.type === "levels:kl") {
      _price = e.detail;
      if (isGamma()) renderPriceLevels(_price);
    }
    if (e.detail.type !== "terrain:levels") return;
    _levels = e.detail;
    if (isGamma()) renderLevels(_levels);
  });
  // the card's price levels: each is the `levels` panel's own row of that id (push.levels.levels_payload),
  // its price as served, its served name on hover; a row not sent, or a panel not sent or failed,
  // reads '-'. Beside the section's title, the time and age of the snapshot they are read from, as
  // served with them
  var PRICE_LEVELS = {
    PDH: "klPdh",
    PDL: "klPdl",
    PDC: "klPdc",
    VWAP: "klVwap",
    EM_HIGH: "klEmHigh",
    EM_LOW: "klEmLow",
  };
  function renderPriceLevels(d) {
    // d: the panel as sent; undefined: none yet for this ticker
    var sent = {};
    if (d !== undefined && d.failed == null)
      d.levels.forEach(function (r) {
        sent[r.id] = r;
      });
    Object.keys(PRICE_LEVELS).forEach(function (id) {
      var r = sent[id];
      txt(PRICE_LEVELS[id], orDash(r && r.price_text));
      var el = document.getElementById(PRICE_LEVELS[id]);
      if (el) el.title = r ? r.label : "";
    });
    var src = document.getElementById("klPriceSrc");
    if (src) src.innerHTML = window.EdShell.snapshotBadge(window.EdShell.served(d));
  }
  function renderLevels(d) {
    // d: the panel as sent; undefined: none yet for this ticker
    var ids = [
      "klFlip",
      "klCall",
      "klPut",
      "klAbs",
      "klCallDelta",
      "klPutDelta",
      "klCallCharm",
      "klPutCharm",
      "klNet",
      "klRegime", // terrain's (Spot is the price row's)
      "kl0Flip",
      "kl0Call",
      "kl0Put",
      "kl0Abs",
      "kl0CallDelta",
      "kl0PutDelta",
      "kl0CallCharm",
      "kl0PutCharm",
    ];
    // nothing to draw: none sent yet ('-'), the program could not produce it, or no levels yet,
    // each in the program's own words (no levels yet: why, with the last chain error it knows)
    var why = d === undefined ? "-" : d.failed != null ? d.failed : d.error ? d.error : null;
    paintPcr(why == null ? d : null);
    if (why != null) {
      // nothing current: no tooltip or colour of the last answer stays
      ids.forEach(function (id) {
        txt(id, "-");
        var el = document.getElementById(id);
        if (el) el.style.color = "";
      });
      txt("klSrc", why);
      txt("klFlipNote", "");
      txt("klNetNote", "");
      var src0 = document.getElementById("klSrc");
      if (src0) {
        src0.title = "";
        src0.style.color = "";
      }
      var klb0 = document.getElementById("klBody");
      if (klb0) klb0.classList.add("recede");
      return;
    }
    txt("klFlip", orDash(d.gamma_flip_text));
    txt("klFlipNote", d.flip_note != null ? d.flip_note : ""); // served: the flip's note
    txt("klCall", orDash(d.call_wall_text));
    txt("klPut", orDash(d.put_wall_text));
    txt("klAbs", orDash(d.absolute_gamma_strike_text));
    txt("klCallDelta", orDash(d.call_delta_wall_text));
    txt("klPutDelta", orDash(d.put_delta_wall_text));
    txt("klCallCharm", orDash(d.call_charm_wall_text));
    txt("klPutCharm", orDash(d.put_charm_wall_text));
    var z = d.same_day_text; // served: each 0DTE level's text, none for a level not held
    txt("kl0Flip", orDash(z.gamma_flip));
    txt("kl0Call", orDash(z.call_wall));
    txt("kl0Put", orDash(z.put_wall));
    txt("kl0Abs", orDash(z.absolute_gamma_strike));
    txt("kl0CallDelta", orDash(z.call_delta_wall));
    txt("kl0PutDelta", orDash(z.put_delta_wall));
    txt("kl0CallCharm", orDash(z.call_charm_wall));
    txt("kl0PutCharm", orDash(z.put_charm_wall));
    // Net GEX / 1% move — signed $, coloured by sign (formatting only)
    var net = document.getElementById("klNet");
    if (net) {
      var v = d.net_gex_at_spot;
      net.textContent = orDash(d.net_gex_at_spot_text);
      net.style.color = window.EdDraw.bySign(v, "var(--ed-pos-ink)", "var(--ed-neg-ink)", "");
    }
    // served: which contracts net GEX at spot leaves out
    txt("klNetNote", d.net_gex_left_out != null ? d.net_gex_left_out : "");
    var reg = document.getElementById("klRegime");
    if (reg) {
      var rm = window.EdShell.regimes[d.regime];
      reg.textContent = orDash(d.regime_text); // served: the regime in words
      reg.style.color = rm ? rm.c : "var(--ed-ink-2)";
    }
    // the levels rail recedes while the served levels are STALE
    var klb = document.getElementById("klBody");
    if (klb) klb.classList.toggle("recede", d.levels_state === "STALE");
    // freshness / provenance line
    var src = document.getElementById("klSrc");
    if (src) {
      // the levels' own verdict, its state word and time as served (levels_state_text), with its age,
      // why on hover; then, as the walls' relations are from the live price, that price's mark:
      // the header's own row's, painted by the shell (one producer of the price's verdict). #5:
      // terrain levels are AGGREGATE across expiries; with one expiry chosen the line says they
      // are still of all of them, in the served words.
      src.textContent = d.levels_state_text;
      src.insertAdjacentHTML("beforeend", window.EdShell.ageHtml(d.levels_age_text));
      var mark = document.createElement("span");
      mark.setAttribute("data-live-price-mark", "");
      src.appendChild(mark);
      if (window.EdShell.getExpiry())
        src.appendChild(
          document.createTextNode(" · " + window.EdShell.pageWords.scope_all_expiries),
        );
      src.title = d.levels_stale_reason == null ? "" : d.levels_stale_reason;
      src.style.color = d.levels_state === "LIVE" ? "" : "var(--ed-stale-ink)";
      window.EdShell.paintLivePrice(src);
    }
    announceTotalGamma(d);
  }

  // Gamma Total's newest move (the largest total gamma strike), served with the levels
  // (total_gamma_change):
  // a toast and a chime for a move this page sees arrive. A ticker's first levels on this page
  // bring the move already standing, which is not new to the operator: it is kept, not announced.
  var _announced = {};
  function announceTotalGamma(d) {
    var move = d.total_gamma_change,
      id = move ? move.id : null,
      first = !(d.ticker in _announced),
      was = _announced[d.ticker];
    _announced[d.ticker] = id;
    if (first || id === null || id === was) return;
    window.EdShell.toast(move.said); // served whole: the ticker, the move and its time
  }

  // ---------- Put/Call OI and volume <- the terrain panel's ratio texts, served for the expiry
  // Key Levels asked (its expirationDate_text; null: the whole book) ----------
  function expiryFilter() {
    return window.EdShell.getExpiry();
  }
  function paintPcr(d) {
    // a failed read (no d) is missing: "-"
    var ex = d ? d.expirationDate_text : null;
    // which expiries the ratio is of, in the served words: the one it is of, or all of them
    var scope = ex
      ? window.EdShell.say("scope_expiry", { expiry: ex })
      : window.EdShell.pageWords.scope_all_expiries;
    txt("klPcr", orDash(d ? d.pcr_text : null));
    txt("klPcrScope", "OI · " + scope);
    txt("klPcrVol", orDash(d ? d.pcr_volume_text : null));
    txt("klPcrVolScope", "volume · " + scope);
  }

  // ---------- GEX by Strike: the `strikes:gbs` panel (server.strikes) the program sends on the
  // page's socket while a Gamma tab is on, in the window it asks (the scope and its pan), at once
  // and each time the levels change; nothing received yet for the ticker on screen is '-' ----------
  var _gbs; // the panel as last sent for the ticker on screen
  function loadGbs() {
    if (!isGamma()) {
      window.EdShell.showPanel("strikes:gbs", null);
      return;
    }
    if (_gbsPanTicker !== ticker()) {
      // a new ticker: its own window, and nothing of the last one's
      _gbsPan.centre = null;
      _gbsPan.shift = 0;
      _gbsPanTicker = ticker();
      _gbs = undefined;
      var host = document.getElementById("gbsBody");
      setGbsAsOf(null);
      if (host) window.EdShell.placeholder(host, "-");
    }
    window.EdShell.showPanel("strikes:gbs", window.EdShell.windowAtExpiry(_gbsPan));
  }
  function drawGbs() {
    var host = document.getElementById("gbsBody");
    if (host && isGamma() && _gbs !== undefined) renderGbs(host, _gbs);
  }
  document.addEventListener("ed:panel", function (e) {
    if (e.detail.type !== "strikes:gbs") return;
    _gbs = e.detail;
    drawGbs();
  });
  // the levels verdict the panel is served with, as its badge; none with no panel to read it from
  function setGbsAsOf(d) {
    var el = document.getElementById("gbsSrc");
    if (el) el.innerHTML = window.EdShell.verdictBadge(d, "terrain");
  }
  // A per-strike bar list (GEX, vanna, charm by strike): the window of `rows` the server sent
  // ({strike, value, text, ...}, ascending), drawn highest strike first, each bar's length its
  // |value| against the served scale (view.max_abs). The strike labels pan the window
  // (wireStrikeAxis -> `reload`); a pan is never silent. `opts`: `attrs(r)` and `cells(r)` a
  // row's extra attributes and cells, `expiry` the served expiry the
  // rows are (a click selects the strike in it; none: every expiry's). Each row carries its served
  // marks (the strike at the price, the walls), each drawn as its class. `opts.leftOut`: the served
  // sentence saying which contracts the sums leave out (push.strike_rows.left_out_said; null:
  // none, nothing said), drawn above the list.
  function drawStrikeBars(host, rows, view, pan, reload, opts) {
    window.EdShell.panServed(pan, view.centre);
    var maxAbs = view.max_abs; // at least |v| for every v drawn
    var note =
      (opts.leftOut != null ? '<div class="gbs-allexp">' + esc(opts.leftOut) + "</div>" : "") +
      (pan.centre != null && view.centre_text != null
        ? '<div class="gbs-allexp">' +
          // the served centre strike panned to, in the page's served words for a pan
          esc(window.EdShell.say("panned_to", { strike: view.centre_text })) +
          "</div>"
        : "") +
      (view.note ? '<div class="gbs-allexp">' + esc(view.note) + "</div>" : ""); // why not around the price
    var bars = "";
    rows
      .slice()
      .reverse()
      .forEach(function (r) {
        // a strike with no value is unknown: no bar, '-' (never a $0 bar)
        var k = r.strikePrice,
          v = r.value;
        var w = window.EdDraw.barWidth(v, maxAbs),
          tone = window.EdDraw.bySign(v, "pos", "neg", "");
        bars +=
          '<div class="gbs-row' +
          r.marks
            .map(function (mk) {
              return " mark-" + mk.kind;
            })
            .join("") +
          '" data-strike="' +
          k +
          '"' +
          (opts.attrs ? opts.attrs(r) : "") +
          ">" +
          '<span class="gbs-k">' +
          r.strikePrice_text +
          "</span>" +
          '<span class="gbs-track"><i class="gbs-bar ' +
          tone +
          '" style="width:' +
          window.EdDraw.pct(w) +
          '"></i></span>' +
          '<span class="gbs-v ' +
          tone +
          '">' +
          esc(orDash(r.text)) +
          "</span>" +
          (opts.cells ? opts.cells(r) : "") +
          "</div>";
      });
    // the bars scroll in their own area; the -/0/+ axis is pinned at the foot
    host.innerHTML =
      '<div class="gbs-top">' +
      note +
      "</div>" +
      '<div class="gbs-scroll"><div class="gbs">' +
      bars +
      "</div></div>" +
      '<div class="gbs-scale"><span class="neg">−</span><span>0</span><span class="pos">+</span></div>';
    host.querySelectorAll(".gbs-row").forEach(function (rr) {
      // click a strike: every panel follows it
      rr.addEventListener("click", function () {
        window.EdShell.setStrike(Number(rr.getAttribute("data-strike")), opts.expiry);
      }); // the rows' own expiry; every expiry's row: null, no expiry
    });
    var firstRow = host.querySelector(".gbs-row");
    window.EdShell.wireStrikeAxis(
      host.querySelectorAll(".gbs-k"),
      host.querySelector(".gbs-scroll"),
      pan,
      firstRow ? firstRow.getBoundingClientRect().height : 0,
      reload,
    );
    var sr = host.querySelector(".gbs-row.mark-spot");
    if (sr && sr.scrollIntoView) sr.scrollIntoView({ block: "center" });
  }

  // GEX by Strike shows the window the server sends (scope, and the operator's pan)
  var _gbsPan = window.EdShell.newPan(),
    _gbsPanTicker = null;

  function renderGbs(host, d) {
    if (d.failed != null || d.available === false) {
      // not produced, or a window it cannot draw: why
      setGbsAsOf(null);
      window.EdShell.placeholder(host, d.failed != null ? d.failed : d.reason);
      return;
    }
    setGbsAsOf(d);
    // the chosen expiry's rows (every expiry's with none chosen), as served
    var rows = d.today;
    if (!rows.length) {
      // served: why there is no row (push.strikes none_said), a whole sentence
      window.EdShell.placeholder(host, d.none_said);
      return;
    }
    // rows: each strike's net GEX $ (value), session volume and change since the prior session of
    // the same expiry, with their texts; the volume is a count, never coloured
    drawStrikeBars(host, rows, d.view, _gbsPan, loadGbs, {
      leftOut: d.left_out_said, // served: the contracts the GEX sums leave out (null: none)
      // a click selects the strike in the expiry these rows are (null: every expiry's)
      expiry: d.expirationDate,
      attrs: function (r) {
        return ' data-volume="' + (r.strike_volume == null ? "" : r.strike_volume) + '"';
      },
      cells: function (r) {
        return (
          '<span class="gbs-vol" title="session volume">' +
          esc(orDash(r.strike_volume_text)) +
          "</span>" +
          '<span class="gbs-chg" title="net GEX change vs the previous session">' +
          esc(orDash(r.net_gex_change_text)) +
          "</span>"
        );
      },
    });
    applyGbsHighlight(host);
  }
  function applyGbsHighlight(host) {
    host = host || document.getElementById("gbsBody");
    if (!host) return;
    var sel = window.EdShell.getState().selStrike;
    host.querySelectorAll(".gbs-row.gbs-sel").forEach(function (n) {
      n.classList.remove("gbs-sel");
    });
    if (sel == null) return;
    host.querySelectorAll('.gbs-row[data-strike="' + sel + '"]').forEach(function (n) {
      n.classList.add("gbs-sel");
    });
  }

  // ---------- Strike Detail ----------
  // the workspace expiry filter, else the selected strike's own expiry
  function strikeDetailExpiry() {
    var s = window.EdShell.getState();
    return expiryFilter() || s.selExpiry;
  }
  // The selected strike's contracts: the `chain:detail` panel (push.chain) the program sends on
  // the page's socket while a strike is selected, at its expiry (null: the chain's front one), at
  // once and each time a chain is priced. loadStrike() records the desired (strike, expiry); a
  // new strike at the same expiry is drawn from the chain already sent. A frame of an expiry no
  // longer desired (sent before the page asked another) is not drawn.
  var _sdDesired = { strike: null, expiry: null },
    _sd; // _sd: the panel as last sent
  function sdCurrent(d) {
    return !_sdDesired.expiry || d.failed != null || d.expirationDate === _sdDesired.expiry;
  }
  function drawStrike() {
    var host = document.getElementById("sdBody");
    if (!host || _sdDesired.strike == null || _sd === undefined || !sdCurrent(_sd)) return;
    if (_sd.failed != null) {
      setSdAsOf(null);
      window.EdShell.placeholder(host, _sd.failed);
      return;
    }
    renderStrike(host, _sd, _sdDesired.strike);
  }
  function loadStrike(strike, expiry) {
    var was = _sdDesired.expiry;
    _sdDesired = { strike: strike, expiry: expiry };
    if (strike == null) {
      window.EdShell.showPanel("chain:detail", null);
      return;
    }
    if (was === expiry) drawStrike(); // the chain at this expiry is on hand
    window.EdShell.showPanel("chain:detail", { expirationDate: expiry });
  }
  document.addEventListener("ed:panel", function (e) {
    if (e.detail.type !== "chain:detail") return;
    _sd = e.detail;
    drawStrike();
  });
  function setSdAsOf(d) {
    var el = document.getElementById("sdSrc");
    if (!el) return;
    el.innerHTML = window.EdShell.chainScopeBadge(d);
  }
  function renderStrike(host, d, strike) {
    setSdAsOf(d);
    if (d.none_said != null) {
      window.EdShell.placeholder(host, d.none_said); // served: no row to draw, and why
      return;
    }
    // the served ladder's rows at the selected strike (a strike Schwab sent, matched as sent): one
    // per listing, a second contract at the strike and side its own row (chain_ladder)
    var rows = d.ladder.filter(function (r) {
        return r.strikePrice === strike;
      }),
      sd = rows[0];
    // the strike and the expiry answered (with none chosen, the chain's front one), as served
    txt("sdCtx", (sd ? sd.strikePrice_text : "-") + " · " + orDash(d.expirationDate_text));
    // one contract's row: its served texts, "-" where none
    function side(name, cls, c) {
      function td(k) {
        var v = c ? c[k] : null;
        return "<td>" + (v == null ? "-" : esc(String(v))) + "</td>";
      }
      return (
        '<tr><td class="side ' +
        cls +
        '">' +
        name +
        "</td>" +
        td("openInterest_text") +
        td("TOTAL_VOLUME_text") +
        td("GAMMA_text") +
        '<td class="dim">-</td>' +
        td("DELTA_text") +
        td("VOLATILITY_text") +
        "</tr>"
      );
    }
    // GEX ($) column: per-side GEX$ is not served (computing it would be frontend math) -> "-"; the
    // NET row is this expiry's net GEX at this strike, served on the same chain panel --
    // the heatmap's own cell, not GEX-by-Strike's all-expiry total beside one expiry's contracts.
    var net = sd ? sd.net_gex : null; // served null: no surface value at this strike
    var netCls = window.EdDraw.bySign(net, "pos", "neg", "");
    host.innerHTML =
      '<table class="sd"><thead><tr><th>Type</th><th>OI</th><th>Vol</th><th>Gamma</th><th>GEX $</th><th>Delta</th><th>IV (%)</th></tr></thead><tbody>' +
      (rows.length
        ? rows
            .map(function (r) {
              return side("Call", "c", r.call) + side("Put", "p", r.put);
            })
            .join("")
        : side("Call", "c", null) + side("Put", "p", null)) +
      '<tr class="sd-net"><td class="side">Net</td><td>-</td><td>-</td><td>-</td><td class="' +
      netCls +
      '">' +
      esc(orDash(sd ? sd.net_gex_text : null)) +
      "</td><td>-</td><td>-</td></tr>" +
      '</tbody></table><div class="sd-src">vendor per-contract · net GEX$ this expiry · the chain' +
      (d.duplicates_said != null ? " · " + esc(d.duplicates_said) : "") +
      "</div>";
  }

  // A ticker switch drops Strike Detail's chain and its rendered content: ed-core.js's
  // setTicker() clears the SHARED selStrike (a fresh strike click is required before loadStrike
  // fires again), and the panel leaves the subscribe, so nothing of the old ticker is drawn
  // under the new one (AMD's values shown after a switch to NVDA); the Strike Detail
  // placeholder is cleared the instant the ticker changes.
  function resetStrikeDetailForTickerChange() {
    loadStrike(null, null);
    _sd = undefined;
    var host = document.getElementById("sdBody");
    if (host) window.EdShell.placeholder(host, window.EdShell.pageWords.choose_strike);
  }

  // ---------- Vanna / Charm by strike: the same bar list (drawStrikeBars), each its own pan ----------
  // The program sends the panel on the page's socket (server.strike_bars)
  // while its tab is on, for the window it asks (the scope and its pan, at the expiry chosen), at once and on each
  // change of the levels; nothing received yet for the ticker on screen is '-'.
  function _mkStrikeBar(kind, hostId, srcId) {
    function inSub() {
      var s = window.EdShell.getState();
      return s.workspace === "options" && s.subview === kind;
    }
    var pan = window.EdShell.newPan(),
      panTicker = null;
    function renderIt(host, d) {
      var src = document.getElementById(srcId),
        drawn = d.failed == null && d.available;
      // the rows are the published levels': their verdict, served with them, is the tab's badge
      if (src) src.innerHTML = window.EdShell.verdictBadge(drawn ? d : null, "terrain");
      if (!drawn) {
        // not produced, or nothing to draw: why
        window.EdShell.placeholder(host, d.failed != null ? d.failed : d.reason);
        return;
      }
      // vanna and charm are delta-shares (per vol point, per day), not dollars: no '$'
      // the rows of the expiry served (null: every expiry's), and the served sentence saying the
      // settled contracts the sums leave out
      drawStrikeBars(host, d.rows, d.view, pan, ask, {
        leftOut: d.left_out_said,
        expiry: d.expirationDate,
      });
    }
    function ask() {
      if (!inSub()) {
        window.EdShell.showPanel(kind, null);
        return;
      }
      if (panTicker !== ticker()) {
        // a new ticker: its own window, and nothing of the last one's, its badge included
        pan.centre = null;
        pan.shift = 0;
        panTicker = ticker();
        var host = document.getElementById(hostId),
          src = document.getElementById(srcId);
        if (host) window.EdShell.placeholder(host, "-");
        if (src) src.innerHTML = "";
      }
      window.EdShell.showPanel(kind, window.EdShell.windowAtExpiry(pan));
    }
    document.addEventListener("ed:panel", function (e) {
      var host = document.getElementById(hostId);
      if (e.detail.type === kind && host && inSub()) renderIt(host, e.detail);
    });
    return ask;
  }
  var loadVanna = _mkStrikeBar("vanna", "vnBody", "vnSrc");
  var loadCharm = _mkStrikeBar("charm", "chmBody", "chmSrc");

  // ---------- Structures — contract-safety metadata ------
  // the chain's fields (multiplier/nonStandard/deliverables/settlementType/
  // exerciseType/expirationType/lastTradingDay/pennyPilot) that the Chain ladder never
  // surfaces -- one ladder row per row, both sides, no new computation, no second shape
  // (the same chain panel Chain and Strike Detail are sent).
  function inStructures() {
    var s = window.EdShell.getState();
    return s.workspace === "options" && s.subview === "structures";
  }
  function _flag(label, on) {
    return '<span class="st-flag' + (on ? " on" : "") + '">' + esc(label) + "</span>";
  }
  // NON-STD: Schwab's nonStandard flag, as sent (a non-standard, adjusted deliverable)
  // the chain answer's scope and the levels verdict served with it, as the Chain tab shows them;
  // none after a failed read or for a ticker with no answer yet (null)
  function setStructuresSrc(d) {
    var src = document.getElementById("stSrc");
    if (src) src.innerHTML = window.EdShell.chainScopeBadge(d);
  }
  function renderStructures(host, d) {
    setStructuresSrc(d);
    // served: one row per strike, high to low; with none, what the chain screens say for it
    if (d.none_said != null) {
      window.EdShell.placeholder(host, d.none_said);
      return;
    }
    // every ladder row (a second listing at a strike has its own), its contract-level fields
    // served once on the row (push.chain._series)
    var rows = d.ladder
      .map(function (r) {
        var s = r.series;
        var flags = [
          _flag("NON-STD", s.nonStandard === true),
          _flag("PENNY", s.pennyPilot === true),
        ].join("");
        return (
          '<tr><td class="side">' +
          r.strikePrice_text +
          "</td>" +
          "<td>" +
          (s.multiplier == null ? "-" : s.multiplier) +
          "</td>" +
          "<td>" +
          esc(orDash(s.settlementType)) +
          "</td>" +
          "<td>" +
          esc(orDash(s.exerciseType)) +
          "</td>" +
          "<td>" +
          esc(orDash(s.expirationType)) +
          "</td>" +
          "<td>" +
          esc(orDash(s.last_trading_day_et)) +
          "</td>" +
          "<td>" +
          flags +
          "</td></tr>"
        );
      })
      .join("");
    host.innerHTML =
      '<div class="gbs-scroll"><table class="sd st-tbl">' +
      "<thead><tr><th>Strike</th><th>Multiplier</th><th>Settlement</th><th>Exercise</th><th>Exp. Type</th><th>Last Trading Day</th><th>Flags</th></tr></thead>" +
      "<tbody>" +
      rows +
      "</tbody></table></div>" +
      '<div class="sd-src">vendor per-contract · the chain — no field here is inferred or defaulted</div>';
  }
  // the `chain:structures` panel (push.chain) the program sends on the page's socket while the
  // Structures tab is on, at the selected expiry (null: the chain's front one); nothing received
  // yet for the ticker on screen is '-', and a frame of an expiry no longer selected is not drawn
  var _stTicker = null;
  document.addEventListener("ed:panel", function (e) {
    var d = e.detail,
      host = document.getElementById("stBody"),
      exp = window.EdShell.getExpiry();
    if (
      d.type !== "chain:structures" ||
      !host ||
      !inStructures() ||
      (exp && d.failed == null && d.expirationDate !== exp)
    )
      return;
    if (d.failed != null) {
      setStructuresSrc(null);
      window.EdShell.placeholder(host, d.failed);
      return;
    }
    renderStructures(host, d);
  });
  function loadStructures() {
    if (!inStructures()) {
      window.EdShell.showPanel("chain:structures", null);
      return;
    }
    if (_stTicker !== ticker()) {
      // a new ticker: nothing of the last one's, its badge included
      _stTicker = ticker();
      setStructuresSrc(null);
      var host = document.getElementById("stBody");
      if (host) window.EdShell.placeholder(host, "-");
    }
    window.EdShell.showPanel("chain:structures", { expirationDate: window.EdShell.getExpiry() });
  }

  // ---------- Options Time & Sales ------------
  // The embedded tape widget on the Gamma pane (#ofBody) -- real native trade prints for
  // every contract of the ticker the daemon streams (its option rule), never a fabricated
  // buy/sell side.
  function renderOf(host, d) {
    var src = document.getElementById("ofSrc");
    if (src) src.textContent = "";
    if (!d.available) {
      // served: available exactly when rows were found
      host.innerHTML =
        '<table class="of"><thead><tr><th>Time</th><th>Symbol</th><th>Exp</th><th>Type</th><th>Strike</th>' +
        "<th>Bid×Size</th><th>Ask×Size</th><th>Trade</th><th>Size</th><th>Premium</th>" +
        "<th>Vol</th><th>OI</th><th>IV (%)</th><th>Δ</th><th>vs Market</th></tr></thead>" +
        '<tbody><tr class="of-empty"><td colspan="15"><div class="oe-sub">' +
        esc(d.reason) +
        "</div></td></tr></tbody></table>"; // the server says why with every empty tape
      return;
    }
    var body = d.rows
      .map(function (r) {
        return (
          "<tr>" +
          "<td>" +
          esc(orDash(r.TRADE_TIME_MILLIS_text)) +
          "</td>" +
          '<td class="of-sym">' +
          esc(orDash(r.key)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.expirationDate_text)) + // served: the expiry as the tape labels it
          "</td>" +
          "<td>" +
          esc(orDash(r.putCall)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.strikePrice_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.BID_PRICE_text)) +
          "×" +
          esc(orDash(r.BID_SIZE_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.ASK_PRICE_text)) +
          "×" +
          esc(orDash(r.ASK_SIZE_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.LAST_PRICE_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.LAST_SIZE_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.premium_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.TOTAL_VOLUME_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.openInterest_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.VOLATILITY_text)) +
          "</td>" +
          "<td>" +
          esc(orDash(r.DELTA_text)) +
          "</td>" +
          '<td><span class="of-cls ' +
          esc(r.landed) + // always served: where it landed, NO_QUOTE when not known
          '">' +
          esc(orDash(r.landed_text)) + // served: where the print landed, in words
          "</span></td></tr>"
        );
      })
      .join("");
    host.innerHTML =
      '<table class="of"><thead><tr><th>Time</th><th>Symbol</th><th>Exp</th><th>Type</th><th>Strike</th>' +
      "<th>Bid×Size</th><th>Ask×Size</th><th>Trade</th><th>Size</th><th>Premium</th>" +
      "<th>Vol</th><th>OI</th><th>IV (%)</th><th>Δ</th><th>vs Market</th></tr></thead><tbody>" +
      body +
      "</tbody></table>";
  }
  // the `tape` panel (server.tape) on the page's socket, at once and with each streamed quote
  function loadOf() {
    window.EdShell.showPanel("tape", isGamma() ? {} : null);
  }
  document.addEventListener("ed:panel", function (e) {
    var d = e.detail,
      host = document.getElementById("ofBody");
    if (d.type !== "tape" || !host || !isGamma()) return;
    renderOf(host, d.failed != null ? { available: false, reason: d.failed } : d);
  });

  // ---------- events ----------
  function loadAll() {
    loadLevels();
    loadGbs();
    loadVanna();
    loadCharm();
    loadStructures();
    loadOf();
  }
  document.addEventListener("ed:ticker", function () {
    resetStrikeDetailForTickerChange();
    var of = document.getElementById("ofBody");
    if (of) window.EdShell.placeholder(of, "-"); // the last ticker's prints are not this one's
    loadAll();
  });
  document.addEventListener("ed:view", loadAll);
  // a new scope is a new window: every per-strike panel re-reads it from the server
  document.addEventListener("ed:scope", function () {
    loadGbs();
    loadVanna();
    loadCharm();
  });
  document.addEventListener("ed:strike", function (e) {
    var det = e.detail; // the shell's selection (setStrike)
    applyGbsHighlight(); // A: sync the GEX-by-strike highlight
    loadStrike(det.strike == null ? null : det.strike, det.strike == null ? null : det.expiry);
  });
  document.addEventListener("ed:expiry", function () {
    // the expiry choice: Strike Detail and GEX by Strike follow it, and Key Levels' ratio is the
    // selected expiry's
    loadLevels();
    loadGbs(); // a new expiry is a new answer: the server sends that expiry's rows
    loadVanna();
    loadCharm();
    loadStructures(); // Structures is expiry-scoped, same as Chain/Strike Detail
    var sel = window.EdShell.getState().selStrike;
    if (sel != null) loadStrike(sel, strikeDetailExpiry());
  });
  // Initial hydration comes SOLELY from ed-core.js's deferred ed:ticker/ed:view dispatch --
  // see that file's init() comment.
})();
