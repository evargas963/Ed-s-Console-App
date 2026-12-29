/* Ed Console — Trade Desk / "Desk" subview. PRESENTATION ONLY.

   One page for the SELECTED ticker, one global timeframe:
     PRICE CHART  <- the bars panel (completed Schwab bars at the timeframe), the levels panel
                     (value area, VWAP, prior day, opening range, extended hours, and the
                     terrain's levels carried beside them, each under its served name), the
                     terrain panel (the walls' leans from the live price)
     ALERTS       <- the desk panel (served, numbered; each marker is its alert, linked both
                     ways): level crosses judged by their minute's bar, the price through Gamma
                     Call or Gamma Put, stale levels
     CARDS        <- the book, terrain, bars and liquidity panels (value/VWAP relation) and the
                     price row (Schwab LEVELONE)
     DATA STATUS  <- the same panels' own state/age fields
   Every panel arrives on the page's one socket. The browser computes nothing: it picks which
   served values to show, as served, and places a served event on the bar that contains it.
   A value with no producer yet says so. */
(function () {
  "use strict";

  // the chart's timeframes and bars per timeframe (ed-tv-chart, every chart's)
  var TFS = window.EdTvChart.TFS,
    FULL_LIMIT = window.EdTvChart.BARS_LIMIT;
  // the Order Flow card's bars: the newest hour of 1-minute bars
  var FLOW_BARS = 60;
  // The ONE global timeframe also sets how far back the queue and the event markers reach.
  // the event window and its words are the server's (the desk panel's window_label), for this timeframe
  function windowLabel() {
    return S.events && S.events.tf === S.tf ? S.events.window_label : "-";
  }
  var FAMILIES = [
    { id: "volume_profile", lbl: "Volume profile (regular)" },
    { id: "value_area", lbl: "Value area" },
    { id: "vwap", lbl: "VWAP" },
    { id: "gamma", lbl: "Gamma" },
    { id: "prior_day", lbl: "Prior day" },
    { id: "opening_range", lbl: "Opening range" },
    { id: "extended_hours", lbl: "Extended hours" },
    { id: "expected_move", lbl: "Expected move" },
  ];
  var DRILL = {
    liquidity: ["order-flow", "heatmap"],
    flow: ["order-flow", "book"],
    options: ["options", "book"],
    vol: ["options", "chain"],
  };

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;
  // the gamma levels' mark as every as-of mark reads: their state word and time as served
  // (levels_state_text), then their age, which the stylesheet hides while the push is down
  function chainMark(t) {
    return esc(t.levels_state_text) + window.EdShell.ageHtml(t.levels_age_text);
  }
  function onDesk() {
    var s = window.EdShell.getState();
    return s.workspace === "trade-desk" && s.subview === "desk";
  }
  // the instrument's served display name (the daemon's answer, EdShell state.display); as typed
  // until it arrives
  function shown() {
    return window.EdShell.getState().display || S.ticker;
  }
  function $(id) {
    return document.getElementById(id);
  }
  var sget = window.EdShell.pref,
    sset = window.EdShell.setPref; // the viewer's own settings

  // the counts of key levels the chart may draw, nearest the price first (99: every one)
  var NEAREST = [3, 4, 6, 8, 12, 99];
  // a timeframe by its id, one of the chart's (undefined: none)
  function tfOf(id) {
    return TFS.filter(function (x) {
      return x.id === id;
    })[0];
  }
  var S = {
    tf: sget("ed.desk.tf", "5"),
    nearest: Number(sget("ed.desk.nearest", "6")),
    fam: JSON.parse(
      sget(
        "ed.desk.fam",
        '{"value_area":1,"vwap":1,"gamma":1,"prior_day":1,"opening_range":1,"extended_hours":1}',
      ),
    ),
    ticker: null,
    tb: null,
    chart: null,
    bars: [],
    barsSource: null, // where the bars shown come from, as served (push.bars source_said)
    quotes: {},
    // each market context row with the shell's mark of it (ed:market_row): {row, mark}
    market: {},
    queue: [],
    sel: null,
    // the Liquidity card's venue (COMPOSITE, or BOOK: the shell's book switch) and depth view
    liqVenue: sget("ed.desk.liqvenue", "COMPOSITE"),
    liqView:
      ["1", "3", "5"].indexOf(sget("ed.desk.liqview", "")) >= 0 ? sget("ed.desk.liqview", "") : "5",
    liqPaints: 0,
    liqHold: null,
    liqPending: false,
    liqDetail: false,
  };
  // a kept setting the chart does not offer is not taken, as liqView is not
  if (!tfOf(S.tf)) S.tf = "5";
  if (NEAREST.indexOf(S.nearest) < 0) S.nearest = 6;

  // ------------------------------------------------------------------ layout wiring
  function buildToolbar() {
    var fam = $("tdmFamilies");
    if (!fam || fam.getAttribute("data-built")) return;
    fam.setAttribute("data-built", "1");
    fam.innerHTML =
      FAMILIES.map(function (f) {
        return (
          '<button type="button" class="tdm-fam fam-' +
          f.id +
          '" data-fam="' +
          f.id +
          '"><i></i>' +
          f.lbl +
          '<b data-famv="' +
          f.id +
          '"></b></button>'
        );
      }).join("") + '<span class="tdm-fam-note" id="tdmProfNote"></span>';
    fam.addEventListener("click", function (e) {
      var b = e.target.closest("[data-fam]");
      if (!b) return;
      var id = b.getAttribute("data-fam");
      S.fam[id] = S.fam[id] === 0 ? 1 : 0; // a family not yet saved is on
      sset("ed.desk.fam", JSON.stringify(S.fam));
      paintChartLevels();
    });
    paintFamilies();
  }
  function paintFamilies() {
    document.querySelectorAll("#tdmFamilies [data-fam]").forEach(function (b) {
      b.classList.toggle("on", S.fam[b.getAttribute("data-fam")] !== 0);
    });
    // served: what each family holds, as its switch says it (push.levels families_said); a
    // family the panel holds none of, or a panel not received, is "-" (rule 5)
    var said = S.levels ? S.levels.families_said : {};
    document.querySelectorAll("#tdmFamilies [data-famv]").forEach(function (b) {
      b.textContent = orDash(said[b.getAttribute("data-famv")]);
    });
    // the profile's basis, or why there is none: the levels panel's sentence
    var pn = $("tdmProfNote");
    if (pn) pn.textContent = S.levels ? S.levels.profile_note : "";
  }
  function paintTfButtons() {
    if (S.tb) S.tb.setTf(S.tf);
    var lb = $("tdmLookback");
    if (lb) lb.textContent = windowLabel();
  }
  function ensureChart() {
    if (S.chart) return S.chart;
    if (!window.EdTvChart || !window.LightweightCharts) return null;
    S.chart = window.EdTvChart.create($("tdmChart"), {
      nearestN: S.nearest,
      fullscreenEl: $("tdmMap"),
    });
    S.tb = window.EdTvChart.toolbar($("tdmToolbar"), S.chart, {
      tf: S.tf,
      onTf: setTf,
      styleKey: "ed.desk.style",
    });
    S.tb.slot.innerHTML =
      '<span class="tvc-sep"></span>' +
      '<label class="tvc-nsel" title="How many key levels to draw (nearest to price, inside the visible range)">Levels ' +
      '<select id="tdmNearest">' +
      NEAREST.map(function (n) {
        return (
          '<option value="' +
          n +
          '"' +
          (n === S.nearest ? " selected" : "") +
          ">" +
          (n === 99 ? "All" : n) +
          "</option>"
        );
      }).join("") +
      "</select></label>";
    $("tdmNearest").addEventListener("change", function (e) {
      S.nearest = Number(e.target.value); // one of NEAREST, the select's own
      sset("ed.desk.nearest", String(S.nearest));
      S.chart.setNearestN(S.nearest);
    });
    paintTfButtons();
    document.querySelectorAll("[data-drill]").forEach(function (el) {
      el.addEventListener("click", function () {
        var d = DRILL[el.getAttribute("data-drill")];
        if (!d) return;
        window.EdShell.setWorkspace(d[0]);
        window.EdShell.setSubview(d[1]);
      });
    });
    return S.chart;
  }
  // A new timeframe asks only for what depends on it: its bars, its levels (VWAP per bar) and its
  // event window. Until they arrive the chart and queue say what is loading, never the old view.
  function setTf(tf) {
    if (tf === S.tf) return;
    S.tf = tf;
    sset("ed.desk.tf", tf);
    paintTfButtons();
    S.bars = [];
    S.barsSource = null;
    S.levels = S.events = undefined; // answers for another timeframe are dropped (tf check)
    clearChart();
    paintQueue();
    paintCards();
    askPanels();
  }
  function clearChart() {
    if (!S.chart) return;
    S.chart.setBars([], S.tf, shown(), null);
    S.chart.setLevels([]);
    S.chart.setMarkers([]);
    S.chart.setVolumeProfile([]);
    S.chart.setVwap([]);
    S.chart.setValueArea(null, null);
    $("tdmChartEmpty").hidden = false;
    $("tdmChartEmpty").textContent = window.EdShell.say("loading_chart", {
      name: shown(),
      tf: tfOf(S.tf).lbl,
    });
  }

  // ------------------------------------------------------------------ data
  // the chart's bars at its timeframe (the `bars:deskmap` panel), whole each time a bar completes;
  // the chart keeps the operator's zoom while the symbol and timeframe stand
  function takeBars(d) {
    var bars = d.failed == null ? d.bars : [];
    S.bars = bars;
    S.barsSource = d.failed == null ? d.source_said : null;
    // with the bars forming at the same instant, carried in the answer (push.bars.bars)
    S.chart.setBars(bars, S.tf, shown(), d.last_bar && d.last_bar.bar_start_text, d.forming);
    $("tdmChartEmpty").hidden = bars.length > 0;
    // with no bar to draw: the panel's words (it could not be produced) or its own sentence
    $("tdmChartEmpty").textContent = bars.length ? "" : d.failed != null ? d.failed : d.none_said;
    paintChartOverlays();
    paintQueue();
    openView();
    paintFooter();
  }
  // the timeframe's levels (VWAP per chart bar; the `levels:map` panel) or event window (the
  // `desk` panel), drawn as it arrives
  function takePerTf(key, d) {
    S[key] = d;
    paintTfButtons();
    paintChartOverlays();
    paintQueue();
    paintCards();
    paintTrust();
    paintAgreement();
    paintFooter();
    openView();
  }
  function paintAll() {
    paintChartOverlays();
    paintCards();
    paintTrust();
    paintAgreement();
    paintFooter();
  }
  // Everything the desk draws, the program sends on the page's socket while the desk is on, at
  // once and each time it changes. Per symbol: the option terrain (`terrain:map`), the Options
  // Book's lean at the expiry chosen (none chosen: the front one) in the Gamma scope's window
  // (`option_book:desk`), the zones (`liquidity:deskmap`), the book (`book:deskmap`) and the Order
  // Flow card's hour of bars (`bars:flow`). Per timeframe: the chart's bars (`bars:deskmap`) and
  // those forming (`forming:deskmap`), levels (`levels:map`) and event window (`desk`).
  var PANELS = { "terrain:map": "terrain" };
  // these are kept as null when the program could not produce them
  var OR_NULL = {
    "liquidity:deskmap": "liq",
    "option_book:desk": "optBook",
    "bars:flow": "flowBars",
  };
  var PER_TF = { "levels:map": "levels", desk: "events" };
  function askPanels() {
    var on = onDesk(),
      venue = window.EdShell.getState().bookVenue;
    window.EdShell.showPanel("levels:map", on ? { tf: S.tf } : null);
    window.EdShell.showPanel("terrain:map", on ? { expirationDate: null } : null);
    window.EdShell.showPanel("option_book:desk", on ? window.EdShell.windowAtExpiry(null) : null);
    window.EdShell.showPanel("bars:deskmap", on ? { tf: S.tf, limit: FULL_LIMIT[S.tf] } : null);
    window.EdShell.showPanel("forming:deskmap", on ? { tf: S.tf } : null);
    window.EdShell.showPanel("bars:flow", on ? { tf: "1", limit: FLOW_BARS } : null);
    window.EdShell.showPanel("desk", on ? { tf: S.tf, limit: FULL_LIMIT[S.tf] } : null);
    window.EdShell.showPanel("liquidity:deskmap", on ? {} : null);
    window.EdShell.showPanel("book:deskmap", on ? { venue: venue } : null);
  }
  function takePanel(d) {
    var ok = d.failed == null;
    // an answer for a timeframe no longer on the chart is not drawn; one not produced is none
    if (PER_TF[d.type] && (!ok || d.tf === S.tf)) takePerTf(PER_TF[d.type], ok ? d : null);
    if (d.type === "bars:deskmap" && S.chart && (!ok || d.tf === S.tf)) takeBars(d);
    // the bars forming from the trades, drawn over the bars as they come (push.bars.forming)
    if (d.type === "forming:deskmap" && S.chart && S.bars.length) {
      if (ok) S.chart.forming(d);
      else $("tdmChartEmpty").textContent = d.failed;
      $("tdmChartEmpty").hidden = ok;
    }
    if (d.type === "book:deskmap") {
      S.micro = ok ? d : null;
      paintCards();
      paintTrust();
      paintQueue();
      paintAgreement();
      paintFooter();
    }
    if (PANELS[d.type]) S[PANELS[d.type]] = d;
    if (d.type === "bars:flow") {
      S.flowBars = ok ? d.bars : null;
      S.flowNone = ok ? d.none_said : null; // served: what the card says with no bar
    } else if (OR_NULL[d.type]) S[OR_NULL[d.type]] = ok ? d : null;
    if (PANELS[d.type] || OR_NULL[d.type]) paintAll();
  }
  // what an answer says with nothing to draw: the program could not produce the panel (`failed`),
  // or the answer's own error
  function why(x) {
    return x.failed != null ? x.failed : x.error;
  }
  // the chart opens on the served event window (5m/30m: the session), once per symbol and timeframe
  function openView() {
    var vk = S.ticker + "|" + S.tf;
    if (S.chart && S.bars.length && S.events && S.events.tf === S.tf && S.viewKey !== vk) {
      S.viewKey = vk;
      S.chart.setViewFrom(S.events.window_start_ts_utc);
    }
  }

  // ------------------------------------------------------------------ chart overlays
  function levelList() {
    var P = S.chart.palette(),
      out = [];
    // the reference's key: value-area levels amber, every other key level orange dashed, and the
    // walls, the flip and max pain each in its own
    var style = {
      value_area: [P.warn, 2, 1],
      prior_day: [P.stale, 2, 1],
      opening_range: [P.stale, 2, 1],
      extended_hours: [P.stale, 2, 1],
      gamma: [P.stale, 2, 1],
      expected_move: [P.accent, 2, 2],
    };
    var gamma = {
      call_wall: [P.up, 0, 2],
      put_wall: [P.down, 0, 2],
      gamma_flip: [P.accent, 0, 2],
      max_pain: [P.ink3, 3, 1],
    };
    var byId = {};
    (S.levels ? S.levels.levels : []).forEach(function (l) {
      byId[l.id] = l;
    });
    // served order: nearest the live price first (by_distance); the chart keeps the first N on screen
    (S.levels ? S.levels.by_distance : []).forEach(function (id) {
      var l = byId[id];
      if (!l || l.key_level_price == null || S.fam[l.family] === 0) return;
      var s = l.family === "gamma" && gamma[l.id] ? gamma[l.id] : style[l.family];
      if (!s) return;
      var lean = S.terrain && S.terrain[l.id + "_lean"]; // served: call_wall_lean / put_wall_lean
      out.push({
        id: l.id,
        price: Number(l.key_level_price),
        price_text: l.price_text,
        // the level's served name; the lean is from the live price: its mark, the price row's
        // words (the shell's)
        label: l.short + (lean ? " · " + lean + window.EdShell.livePriceMark() : ""),
        color: s[0],
        style: s[1],
        width: s[2],
      });
    });
    return out;
  }
  // the lines' labels drawn again once the live price's mark has changed (it went not live, or
  // live again), so a lean from a stopped price says so
  function markLevels() {
    if (S.chart && S.levelsMark !== window.EdShell.livePriceMark()) paintChartLevels();
  }
  function paintChartLevels() {
    if (!S.chart) return;
    paintFamilies();
    S.levelsMark = window.EdShell.livePriceMark(); // the mark the lines' labels carry
    S.chart.setLevels(levelList());
    // the band is yesterday's value area as served, as the reference draws it; today's are lines
    var pd = S.fam.prior_day !== 0 && S.levels && S.levels.prior_value_area;
    S.chart.setValueArea(pd ? pd.pd_val : null, pd ? pd.pd_vah : null);
    // the session volume profile on the left edge: value-area bins brighter (the served flag), its
    // served POC marked across it
    var vp = S.fam.volume_profile !== 0 && S.levels && S.levels.volume_profile;
    var P = S.chart.palette(),
      alpha = window.EdTvChart.alpha;
    S.chart.setVolumeProfile(
      vp
        ? vp.bins.map(function (b) {
            return {
              price: b[0],
              value: b[1],
              color: b[2] ? alpha(P.accent, 0.38) : alpha(P.ink3, 0.2),
            };
          })
        : [],
      vp ? vp.max_volume : null,
      vp && vp.poc != null ? { price: vp.poc, label: vp.poc_text, color: P.warn } : null,
    );
    var vwap = S.fam.vwap && S.levels && S.levels.vwap_series;
    S.chart.setVwap(vwap ? vwap : []);
  }
  function paintChartOverlays() {
    if (!S.chart || !S.bars.length) return;
    paintChartLevels();
    var P = S.chart.palette();
    // the served few (marker flag): each at its level's price and its time, numbered, named by its
    // served direction; the queue lists every event, and a marker and its entry are one served item
    S.chart.setMarkers(
      queueItems()
        .filter(function (q) {
          return q.marker;
        })
        .map(function (q) {
          return {
            id: q.item_key,
            time: q.ts,
            price: q.level_value,
            num: q.badge, // served: the cross's number (push.desk)
            text: q.marker_said, // served: the marker's words (push.desk)
            color: q.dir === "up" ? P.up : P.down,
            meta: q.item_key,
          };
        }),
      function (key) {
        selectItem(key, false);
      },
    );
  }

  // ------------------------------------------------------------------ alerts
  function queueItems() {
    return S.events ? S.events.items : [];
  } // served, ordered, numbered
  function paintQueue() {
    var host = $("tdmQueue");
    if (!host) return;
    var items = queueItems();
    S.queue = items;
    // the served count (none is 0); not sent yet, "-"
    $("tdmQueueCount").textContent = S.events ? orDash(S.events.items_text) : "-";
    // the chart's markers with no bar to stand on, counted and worded by the desk panel
    $("tdmQueueOff").textContent = S.events ? S.events.markers_off_chart_text : "";
    if (S.events === undefined) {
      host.innerHTML =
        '<div class="tdm-empty">' +
        esc(window.EdShell.say("loading_events", { name: shown() })) +
        "</div>";
      return;
    }
    if (S.events === null) {
      // the program could not produce the queue: said in the served words, as each card says it
      host.innerHTML =
        '<div class="tdm-empty">' +
        esc(window.EdShell.say("not_produced", { what: "events" })) +
        "</div>";
      return;
    }
    if (!items.length) {
      host.innerHTML = '<div class="tdm-empty">' + esc(S.events.none_said) + "</div>";
      return;
    }
    host.innerHTML = items
      .map(function (q) {
        return (
          '<button type="button" class="tdm-q ' +
          (q.warn ? "warn" : q.dir === "up" ? "up" : q.dir === "down" ? "dn" : "") +
          (q.item_key === S.sel ? " sel" : "") +
          '" data-q="' +
          esc(q.item_key) +
          '">' +
          '<span class="tdm-q-n">' +
          esc(q.badge) +
          "</span>" +
          '<span class="tdm-q-b"><span class="tdm-dom">' +
          esc(q.dom) +
          '</span><span class="tdm-q-t">' +
          esc(q.title) +
          "</span>" +
          '<span class="tdm-q-d">' +
          esc(q.detail) +
          "</span>" +
          '<span class="tdm-q-m">' +
          esc(q.item_source) +
          " · " +
          esc(orDash(q.time_ct)) + // its time not known: "-" (AGENTS.md rule 5)
          "</span></span></button>"
        );
      })
      .join("");
  }
  function selectItem(key, scroll) {
    S.sel = key;
    paintQueue();
    var el = document.querySelector('#tdmQueue [data-q="' + key + '"]');
    if (el) el.scrollIntoView({ block: "nearest" });
    var q = S.queue.filter(function (x) {
      return x.item_key === key;
    })[0];
    if (S.chart) S.chart.selectMarker(key); // the entry's own marker, drawn larger
    if (scroll && q && q.marker && S.chart) S.chart.scrollToTime(q.ts);
  }

  // ------------------------------------------------------------------ cards
  // the options lean of Options Level II at the expiry chosen, else the front one (the
  // `option_book:desk` panel, its expiry served), its gauge drawn as the Level II view draws it
  // (EdShell.optionLean); with nothing to draw, why
  function paintLean(card) {
    var host = card.querySelector(".tdm-lean"),
      b = S.optBook;
    if (!b || b.available === false) {
      host.innerHTML =
        '<div class="tdm-plot-none">Options lean: ' +
        esc(b ? b.reason : noneText(b, "options level II", "")) +
        "</div>";
      return;
    }
    // the books' state badge as Options Level II draws it, the served word; on hover, why it is
    // not live, else the oldest book's time and age (the compact card has no room for them)
    host.innerHTML =
      '<div class="tdm-lean-h"><span>Options lean</span><span>' +
      esc(orDash(b.expirationDate_text)) +
      " " +
      window.EdShell.asOfBadge({
        label: "books",
        state: b.book_state,
        said: b.book_state, // the compact card's mark: the books' served word alone
        reason: b.book_outage,
        title: b.book_oldest_text,
      }) +
      "</span></div>" +
      window.EdShell.optionLean(b, true);
  }
  // a card's facts: one compact line of served values
  function row(k, v, cls) {
    return (
      '<span class="tdm-r">' +
      esc(k) +
      " <b" +
      (cls ? ' class="' + cls + '"' : "") +
      ">" +
      v +
      "</b></span>"
    );
  }
  function state(el, txt, cls) {
    var s = el.querySelector(".tdm-state");
    s.textContent = txt;
    s.className = "tdm-state " + cls; // every caller's own: a tone, or "" for none
  }
  function src(el, html) {
    el.querySelector(".tdm-src").innerHTML = html;
  }
  // Each card's chart of served series, drawn by the drawing module (EdDraw.sparkline); with no
  // point to draw, the card's reason.
  function spark(card, sets, caption, reason) {
    var box = card.querySelector(".tdm-chartbox");
    box.querySelector("figcaption").textContent = caption;
    var plot = box.querySelector(".tdm-plot");
    var W = 260,
      H = 64,
      svg = window.EdDraw.sparkline(sets, W, H);
    plot.innerHTML =
      svg == null
        ? '<div class="tdm-plot-none">' + esc(reason) + "</div>"
        : '<svg viewBox="0 0 ' + W + " " + H + '" preserveAspectRatio="none">' + svg + "</svg>";
  }
  function paintCards() {
    paintLiqSoon();
    paintFlowCard();
    paintOptionsCard();
    paintVolCard();
    paintCardCharts();
  }
  // ORDER FLOW — what Schwab reports of the trading: session volume, the last trade, the top of
  // book and the level crosses. Schwab sends no trade side, so none is claimed.
  function paintFlowCard() {
    var c = $("tdmCardFlow");
    if (c) {
      var m = S.micro,
        q = S.quotes[window.EdShell.getState().key],
        tob = m && m.top_of_book,
        down = window.EdShell.priceDown(); // the header's word while the price's push is down
      var cc = S.events ? S.events.cross_counts : null; // served for the window
      // Schwab's values with Schwab's trade time; the outage stays beside that time, and the feed state beside them
      state(
        c,
        down
          ? down
          : !q
            ? window.EdShell.pageWords.waiting
            : q.feed_live
              ? "SESSION VOLUME"
              : q.feed_label,
        q && q.feed_live && !down ? "" : "warn",
      );
      c.querySelector(".tdm-hero").innerHTML =
        q && q.TOTAL_VOLUME_text != null
          ? esc(q.TOTAL_VOLUME_text) +
            " <small>" +
            esc(q.TOTAL_VOLUME_unit) +
            ", Schwab TOTAL_VOLUME</small>"
          : "";
      // Schwab's trade time stands when the feed is down; OFFLINE is the card's state, and the
      // outage stays beside the time instead of replacing it.
      var tradeWhen = q && q.TRADE_TIME_MILLIS_text != null ? esc(q.trade_said) : null;
      var tradeWhy = !q
        ? window.EdShell.pageWords.no_row_yet
        : q.outage
          ? esc(q.outage)
          : tradeWhen
            ? null
            : esc(q.trade_said);
      src(
        c,
        "Schwab LEVELONE · " +
          (tradeWhen && tradeWhy ? tradeWhen + " · " + tradeWhy : tradeWhen || tradeWhy),
      );
      c.querySelector(".tdm-rows").innerHTML =
        row("Last trade size", orDash(q && q.LAST_SIZE_text)) +
        row(
          "Top of book",
          tob ? orDash(tob.BID_SIZE_text) + " × " + orDash(tob.ASK_SIZE_text) : "-",
        ) +
        row(
          "Crosses (" + esc(windowLabel()) + ")",
          cc ? cc.up + " up · " + cc.down + " down" : "-",
        );
    }
  }
  // OPTIONS POSITIONING — full-chain terrain
  function paintOptionsCard() {
    var c = $("tdmCardOpt"),
      t = S.terrain;
    if (c) {
      if (!t || why(t)) {
        var W = window.EdShell.pageWords;
        state(c, t === undefined ? W.loading : W.unavailable, t === undefined ? "" : "warn");
        c.querySelector(".tdm-hero").innerHTML = "";
        src(c, "Schwab option chain · " + (t === undefined ? W.loading_text : esc(why(t))));
        c.querySelector(".tdm-rows").innerHTML = "";
      } else {
        // the regime in words as served, and its tone from the one regime table (the shell's)
        var rm = t.regime ? window.EdShell.regimes[t.regime] : null;
        state(c, orDash(t.regime_text), t.levels_state !== "LIVE" ? "warn" : rm ? rm.tone : "");
        var ng = t.net_gex_at_spot; // absent is uncoloured, never read as 0
        c.querySelector(".tdm-hero").innerHTML =
          '<span class="' +
          window.EdDraw.bySign(ng, "up", "dn", "") +
          '">' +
          orDash(t.net_gex_at_spot_text) +
          "</span> <small>net GEX at spot, $ per 1% move</small>" +
          // served: which contracts net GEX at spot leaves out
          (t.net_gex_left_out != null ? " <small>" + esc(t.net_gex_left_out) + "</small>" : "");
        src(c, "Schwab option chain · " + chainMark(t));
        // each level by its name in the served list; max pain's served name carries the day
        // count of the one expiry it is on
        var names = window.EdShell.levelNames;
        c.querySelector(".tdm-rows").innerHTML =
          row(names.call_wall, orDash(t.call_wall_text), "up") +
          row(names.put_wall, orDash(t.put_wall_text), "dn") +
          row(names.gamma_flip, orDash(t.gamma_flip_text)) +
          (t.flip_note != null ? row(names.gamma_flip + " note", esc(t.flip_note)) : "") +
          row("Put/call OI", orDash(t.pcr_text)) + // every expiry's, as asked
          row(t.max_pain_dte_text, orDash(t.max_pain_text)) +
          row("Option series", orDash(t.contracts_used_text));
      }
      paintLean(c);
    }
  }
  // VOLATILITY
  function paintVolCard() {
    var c = $("tdmCardVol"),
      t = S.terrain;
    if (c) {
      state(
        c,
        t === undefined
          ? window.EdShell.pageWords.loading
          : !t || why(t)
            ? window.EdShell.pageWords.unavailable
            : "",
        t === undefined || (t && !why(t)) ? "" : "warn",
      );
      src(c, "Schwab option chain · " + (!t || why(t) ? "-" : chainMark(t)));
      c.querySelector(".tdm-rows").innerHTML =
        row("ATR(14) daily", orDash(t && t.atr_daily_text)) +
        row("ATR(14) weekly", orDash(t && t.atr_weekly_text)) +
        row("ATR(14) monthly", orDash(t && t.atr_monthly_text)) +
        '<span class="tdm-r" id="tdmVolIdx"></span>';
      paintVolIndex();
    }
  }
  // The Volatility card's last row: the market context's volatility index (served: which one),
  // as the shell marks it. Painted with the card, and when the index's own row arrives.
  function paintVolIndex() {
    var el = $("tdmVolIdx");
    if (!el) return;
    var vol = window.EdShell.marketContext().filter(function (ctx) {
      return ctx.volatility;
    })[0];
    var m = S.market[vol.key];
    el.title = idxTitle(m, vol.display);
    el.innerHTML =
      esc(vol.display) +
      ' <b class="' +
      (m && m.mark ? "tdm-stopped" : "") +
      '">' +
      vixText(m) +
      "</b>";
  }
  // ------------------------------------------------------------------ liquidity card
  // The served order-imbalance readout (the book panel's `readout`): every number,
  // word, sentence and flag is the server's; the card picks the venue and depth to show and places
  // the dots, bars and lines on its boxes.
  function liqKey() {
    return S.liqVenue === "COMPOSITE" ? "COMPOSITE" : window.EdShell.getState().bookVenue;
  }
  // a served tilt's colour on the card (bids green, offers red, balanced gold) and its arrow on
  // the agreement strip, by the tilt's name as served (order_flow.TILT_WORDS)
  var TILT_TONE = { BID_HEAVY: "bid", BALANCED: "bal", OFFER_HEAVY: "ask" };
  var TILT_ARROW = { BID_HEAVY: "up", BALANCED: "", OFFER_HEAVY: "dn" };
  function liqLeft(pct) {
    return window.EdDraw.centredLeft(pct) + "%";
  }
  function liqSpark(w) {
    var d = window.EdDraw.centredPath(w.values, w.step, w.seconds, 96, 14);
    // each served lean's colour, the theme's; null (no value known in the window) is the neutral one
    var col = {
      BID_HEAVY: "--ed-pos",
      OFFER_HEAVY: "--ed-neg",
      MIXED: "--ed-warn",
      null: "--ed-quiet",
    }[w.lean];
    return (
      '<svg viewBox="0 0 96 28" preserveAspectRatio="none"><line x1="0" y1="14" x2="96" y2="14"' +
      ' style="stroke:var(--ed-edge)"/>' +
      (d
        ? '<path d="' +
          d +
          '" fill="none" style="stroke:var(' +
          col +
          ')" stroke-width="1.5" vector-effect="non-scaling-stroke"/>'
        : "") +
      "</svg>"
    );
  }
  function liqBar(side, label, text, shares, total) {
    // shares not sent: no bar; a total of 0 shares: an empty track
    var fill =
      window.EdDraw.strength(shares, total) == null
        ? ""
        : '<i class="' +
          side +
          '" style="width:' +
          window.EdDraw.barWidth(shares, total) +
          '%"></i>';
    return (
      '<div class="liq-bar-h"><span>' +
      label +
      '</span><div class="liq-track">' +
      fill +
      "</div><b>" +
      esc(text == null ? "-" : text) +
      "</b></div>"
    );
  }
  function liqSpans(rd, view) {
    var s = function (k, side) {
      return esc(orDash(rd.venues[k].views[view]["span_" + side + "_text"]));
    };
    return (
      "Top-" +
      view +
      " spans, bid / ask: NYSE " +
      s("NYSE_BOOK", "bid") +
      " / " +
      s("NYSE_BOOK", "ask") +
      " · Nasdaq " +
      s("NASDAQ_BOOK", "bid") +
      " / " +
      s("NASDAQ_BOOK", "ask")
    );
  }
  // the detail panel over the card, opened from the headline
  function liqDetail(rd, key) {
    var d = rd.explanations,
      p = function (t) {
        return t == null ? "" : "<p>" + esc(t) + "</p>";
      };
    return (
      '<div class="liq-detail"><div class="liq-lbl"><span>DETAIL</span><button type="button" class="scbtn" data-liqclose>Close</button></div>' +
      p(d.tilt) +
      (key === "COMPOSITE" ? p(d.construction) : "") +
      p(d.spans) +
      p(liqSpans(rd, S.liqView)) +
      p(d.books) +
      "</div>"
    );
  }
  // the next second is held: a push in it paints when it ends (paintLiqSoon), no clock read
  function holdLiq() {
    clearTimeout(S.liqHold);
    S.liqHold = setTimeout(function () {
      S.liqHold = null;
      if (S.liqPending) {
        S.liqPending = false;
        paintLiq();
      }
    }, 1000);
  }
  function paintLiq() {
    var c = $("tdmCardLiq");
    if (!c) return;
    S.liqPaints++;
    holdLiq();
    var m = S.micro,
      rd = m && m.readout,
      key = liqKey(),
      view = S.liqView;
    c.classList.toggle("liq-composite", key === "COMPOSITE");
    // the stock's own book, never an option's: its ticker's shares (the exchange is the lit
    // venue button beside it); the title's place fits no more on the 1920×950 Desk. A symbol
    // with no book (a future, an index) has no shares to name: its ticker alone
    $("tdmLiqTitle").textContent =
      orDash(m && m.ticker) + (m && m.book_status === "no_book" ? "" : " shares");
    c.querySelector("[data-liqvenue]").classList.toggle("on", key === "COMPOSITE");
    var depth = liqDepth(view);
    var body = c.querySelector(".liq-body"),
      r = rd && rd.venues[key];
    body.classList.toggle("stale", !!(r && !r.live && r.book_status !== "no_book"));
    if (!r) {
      // nothing to draw: the panel not received yet, or the program could not produce it, each
      // in the served words, one phrasing wherever it is said
      var W = window.EdShell.pageWords,
        failed = window.EdShell.say("not_produced", { what: "book" });
      src(c, m === undefined ? W.loading_text : failed);
      body.innerHTML =
        depth +
        '<div class="liq-none">' +
        (m === undefined ? W.loading_text : W.unavailable + "<p>" + esc(failed) + "</p>") +
        "</div>";
      return;
    }
    src(c, esc(r.source_text));
    if (r.no_number_text) {
      body.innerHTML =
        depth +
        '<div class="liq-none">' +
        esc(r.no_number_head) +
        "<p>" +
        esc(r.no_number_text) +
        "</p></div>";
      return;
    }
    var v = r.views[view],
      one = r.book_status === "one_sided";
    // laid out as the other cards: the switch, the state and its number, the chart (the bars) and
    // its caption, the three gauges, then the facts
    body.innerHTML =
      depth +
      liqNow(r, v, view, one) +
      liqChart(r, v, one) +
      (rd.auction_text ? '<div class="liq-flag">' + esc(rd.auction_text) + "</div>" : "") +
      liqGauges(rd, r, v, view, key) +
      liqFacts(rd, r, view, one) +
      (S.liqDetail ? liqDetail(rd, key) : "");
  }
  // the depth switch, first on the card whatever it shows
  function liqDepth(view) {
    return (
      '<div class="liq-depth"><small>Depth: price levels per side, not timeframes</small><span>' +
      [
        ["1", "Top 1"],
        ["3", "Top 3"],
        ["5", "Top 5"],
      ]
        .map(function (d) {
          return (
            '<button type="button" class="scbtn' +
            (d[0] === view ? " on" : "") +
            '" data-liqview="' +
            d[0] +
            '">' +
            d[1] +
            "</button>"
          );
        })
        .join("") +
      "</span></div>"
    );
  }
  // the book's state and its number, opening the detail
  function liqNow(r, v, view, one) {
    var tone = one || !v.tilt ? "" : TILT_TONE[v.tilt];
    return (
      '<div class="liq-now"><div class="liq-lbl"><span>' +
      "ORDER BOOK IMBALANCE · TOP " +
      view +
      "</span>" +
      (r.touch_state_text ? '<span class="liq-pill">' + esc(r.touch_state_text) + "</span>" : "") +
      (r.live ? "" : '<span class="liq-pill">BOOK ' + esc(r.feed_label) + "</span>") +
      "</div>" +
      (one
        ? '<div class="liq-hl"><span class="liq-word">' +
          esc(v.side_word) + // served: the book's state, ONE-SIDED
          '</span><span class="liq-pct">-</span></div>'
        : '<div class="liq-hl" data-liqdetail title="Open the detail"><span class="liq-word ' +
          tone +
          '">' +
          esc(orDash(v.side_word)) +
          "</span>" +
          '<span class="liq-pct ' +
          tone +
          '">' +
          esc(orDash(v.pct_text)) +
          "</span></div>") +
      "</div>"
    );
  }
  // the chart: the bars and their caption
  function liqChart(r, v, one) {
    return (
      // the side Schwab sent levels for fills its track; a missing side draws no bar and "-"
      '<figure class="tdm-chartbox"><div class="liq-bars">' +
      liqBar("bid", "Bids", v.bid_total_text, v.bid_total, one ? v.bid_total : v.total_depth) +
      liqBar("ask", "Asks", v.ask_total_text, v.ask_total, one ? v.ask_total : v.total_depth) +
      "</div>" +
      '<figcaption><span class="liq-sent">' +
      esc(one ? r.one_sided_text : orDash(v.sentence)) +
      "</span>" +
      (one
        ? ""
        : ' <span class="liq-line">Difference: ' +
          esc(orDash(v.difference_text)) +
          " shares · Total depth: " +
          esc(orDash(v.total_depth_text)) +
          " shares</span>") +
      "</figcaption></figure>"
    );
  }
  // the three gauges: the venues' dots, the top of book, the imbalance's lean
  function liqGauges(rd, r, v, view, key) {
    return (
      '<div class="liq-gr"><div><div class="liq-lbl"><span>VENUES</span></div>' +
      '<div class="liq-strip">' +
      ["NYSE_BOOK", "NASDAQ_BOOK", "COMPOSITE"]
        .map(function (k) {
          var p = rd.venues[k].views[view].pct;
          return p == null
            ? ""
            : '<i class="liq-dot ' +
                k +
                (k === key ? " sel" : "") +
                '" style="left:' +
                liqLeft(p) +
                '" title="' +
                esc(rd.venues[k].name) + // served: the venue as the card names it
                " " +
                esc(rd.venues[k].views[view].pct_text) +
                '"></i>';
        })
        .join("") +
      "</div>" +
      // served: the books' disagreement at this depth, said; none said where they agree
      (rd.disagree_said[view] != null
        ? '<span class="liq-pill">' + esc(rd.disagree_said[view]) + "</span>"
        : "") +
      "</div>" +
      '<div><div class="liq-lbl"><span>TOP OF BOOK</span><b>' +
      esc(orDash(r.touch_pct_text)) +
      "</b></div>" +
      '<div class="liq-gauge">' +
      (r.touch_pct == null ? "" : '<i style="left:' + liqLeft(r.touch_pct) + '"></i>') +
      "</div></div>" +
      '<div><div class="liq-lbl"><span>IMBALANCE</span><span class="liq-pill plain">◷ ' +
      esc(orDash(v.held_sec_text)) + // served: how long the side has stood; none known, "-"
      "</span></div>" +
      (v.lean_series
        ? '<div class="liq-lean"><span>2m</span>' +
          liqSpark(v.lean_series["2m"]) +
          "<span>5m</span>" +
          liqSpark(v.lean_series["5m"]) +
          "</div>"
        : "") +
      (v.flips_2m != null
        ? '<span class="liq-pill">' + v.flips_2m + " flips in 2 min</span>"
        : "") +
      "</div></div>"
    );
  }
  // the facts under the gauges
  function liqFacts(rd, r, view, one) {
    return (
      '<div class="tdm-rows liq-facts">' +
      (r.levels_text ? '<span class="tdm-r">' + esc(r.levels_text) + "</span>" : "") +
      (r.dedup_partial_text && !one
        ? '<span class="tdm-r">' + esc(r.dedup_partial_text) + "</span>"
        : "") +
      '<span class="tdm-r">Green NYSE · Red Nasdaq · Gold Aggregate · White ring marks the selected venue</span>' +
      '<span class="tdm-r">' +
      liqSpans(rd, view) +
      "</span>" +
      '<span class="tdm-r">NYSE + Nasdaq only — not the whole market · Book ' +
      esc(orDash(r.BOOK_TIME_text)) +
      "</span></div>"
    );
  }
  // paints at most once a second; the reads stay on the pushes
  function paintLiqSoon() {
    if (S.liqHold) {
      S.liqPending = true;
      return;
    }
    paintLiq();
  }

  // what a card says with nothing to draw: not sent yet (undefined), not produced by the program
  // (null), the served error, or the served answer holding nothing
  function noneText(x, what, none) {
    if (x === undefined) return window.EdShell.pageWords.loading_text;
    if (x === null) return window.EdShell.say("not_produced", { what: what });
    return why(x) || none;
  }
  function paintCardCharts() {
    if (!S.chart) return;
    var P = S.chart.palette(),
      t = S.terrain,
      c;
    var fb = S.flowBars,
      served = t && !why(t); // a card draws only an answer
    if ((c = $("tdmCardFlow"))) {
      spark(
        c,
        fb
          ? [
              {
                ys: fb.map(function (b) {
                  return b.VOLUME;
                }),
                kind: "bars",
                color: P.ink3,
                colors: fb.map(function (b) {
                  return window.EdDraw.bySign(b.chg, P.up, P.down, P.ink3);
                }),
              },
            ]
          : [],
        "Volume per 1-minute bar, last hour · green up, red down",
        noneText(fb, "bars", S.flowNone),
      );
    }
    if ((c = $("tdmCardOpt"))) {
      spark(
        c,
        served
          ? [
              {
                ys: Object.keys(t.pcr_by_expiry).map(function (k) {
                  return t.pcr_by_expiry[k];
                }),
                color: P.research,
                kind: "line",
              },
            ]
          : [],
        "Put/call open interest by expiry, nearest first",
        noneText(t, "terrain", t && t.pcr_none_said),
      );
    }
    if ((c = $("tdmCardVol"))) {
      spark(
        c,
        served
          ? [
              {
                ys: Object.keys(t.atm_iv_pct_by_expiry).map(function (k) {
                  return t.atm_iv_pct_by_expiry[k];
                }),
                color: P.accent,
                kind: "line",
              },
            ]
          : [],
        "ATM implied vol by expiry, nearest first",
        noneText(t, "terrain", t && t.atm_iv_none_said),
      );
    }
  }

  // ------------------------------------------------------------------ agreement (server labels only)
  function paintAgreement() {
    var host = $("tdmAgree");
    if (!host) return;
    var m = S.micro,
      t = S.terrain,
      l = S.liq;
    // the Liquidity card's lean for its venue and depth, in the words served for running text
    // (side_word_text: its tilt, or the book's state that is why it has none, as the card says it):
    // the page changes no case and adds no word
    var lv = m && m.readout && m.readout.venues[liqKey()],
      lw = lv && lv.views[S.liqView],
      lt = lw && lw.tilt,
      // a book that stopped keeps its last lean, marked with its served word, as the card is
      lvStopped = lv && !lv.live && lv.book_status !== "no_book";
    var cells = [
      [
        "LIQUIDITY",
        orDash(lw && lw.side_word_text) + (lvStopped ? " · " + lv.feed_label : ""),
        (lt ? TILT_ARROW[lt] : "") + (lvStopped ? " stale" : ""),
      ],
      [
        "VALUE",
        l && l.summary ? orDash(l.summary.value_state_text) : "-", // served, in words
        "",
      ],
      [
        "VWAP",
        l && l.summary ? orDash(l.summary.vwap_relation_text) : "-", // served, in words
        "",
      ],
      ["OPTIONS", t && !why(t) && t.regime ? t.regime_text : "-", ""], // served: the regime in words
      [
        "GAMMA",
        // served: the price's side of the flip, in words, with the live price's mark
        t && t.flip_relation ? t.flip_relation_text : "-",
        t && t.flip_relation === "ABOVE" ? "up" : t && t.flip_relation === "BELOW" ? "dn" : "",
        t && t.flip_relation,
      ],
    ];
    host.innerHTML =
      cells
        .map(function (c) {
          return (
            '<div class="tdm-ag"><span>' +
            c[0] +
            '</span><b class="' +
            c[2] +
            '">' +
            esc(c[1]) +
            (c[3] ? "<span data-live-price-mark></span>" : "") +
            "</b></div>"
          );
        })
        .join("") +
      '<div class="tdm-ag tdm-ag-note">Each domain\'s own served label. No combined agreement score is produced yet.</div>';
    window.EdShell.paintLivePrice(host);
  }

  // ------------------------------------------------------------------ header trust + footer
  // the reference levels snapshot's served state (push.levels SNAPSHOT_*), as its pill is toned:
  // published whole, or not (an input degraded, or none published yet)
  var SNAPSHOT_TONE = { whole: "ok", degraded: "warn", none: "warn" };
  // a trust pill: its label, the served value or phrase, and its served age when it has one,
  // drawn as every as-of mark draws an age (EdShell.ageHtml)
  function pill(lbl, val, cls, title, age) {
    return (
      '<span class="tdm-pill ' +
      cls + // every caller's own: a tone, or "" for none
      '"' +
      (title ? ' title="' + esc(title) + '"' : "") +
      "><i></i>" +
      esc(lbl) +
      " <b>" +
      esc(val) +
      window.EdShell.ageHtml(age) +
      "</b></span>"
    );
  }
  function paintTrust() {
    var host = $("tdmTrust");
    if (!host) return;
    var q = S.quotes[window.EdShell.getState().key],
      t = S.terrain,
      m = S.micro,
      L = S.levels,
      down = window.EdShell.priceDown(); // the header's word while the price's push is down
    if (down) {
      // each value the push carried stands with its time and no age, not live (AGENTS.md rule 5)
      host.innerHTML =
        pill("PRICE", down, "bad", "daemon price socket") +
        pill("BOOK", orDash(m && m.BOOK_TIME_text), "bad") +
        pill("LEVELS", orDash(L && L.snapshot_time_ct), "bad", "reference levels snapshot time") +
        pill("GAMMA", orDash(t && t.levels_time_ct), "bad");
      return;
    }
    var h = "";
    h += q
      ? pill("PRICE", q.feed_label, q.feed_live ? "ok" : "bad", "daemon price socket")
      : pill(
          "PRICE",
          window.EdShell.pageWords.waiting,
          "warn",
          window.EdShell.pageWords.no_row_yet_symbol,
        );
    h +=
      m === undefined
        ? pill("BOOK", window.EdShell.pageWords.loading_text, "")
        : !m
          ? pill("BOOK", window.EdShell.pageWords.failed, "bad")
          : m.book_status === "no_book"
            ? pill("BOOK", m.state_word, "warn", m.no_book_text)
            : pill(
                "BOOK",
                m.book_said, // served: the venue's state word, then the book's time
                m.ages.book_stale === false ? "ok" : "bad",
                null,
                m.book_age_text,
              );
    // the reference levels snapshot's served words (its time and age) and its served state
    h +=
      L === undefined
        ? pill("LEVELS", window.EdShell.pageWords.loading_text, "")
        : !L
          ? pill("LEVELS", window.EdShell.pageWords.failed, "bad")
          : pill(
              "LEVELS",
              orDash(L.snapshot_said),
              SNAPSHOT_TONE[L.snapshot_state],
              "reference levels snapshot age",
            );
    var gammaWhy = t && t.levels_stale_reason ? t.levels_stale_reason : null;
    h +=
      t === undefined
        ? pill("GAMMA", window.EdShell.pageWords.loading_text, "")
        : why(t)
          ? pill("GAMMA", window.EdShell.pageWords.unavailable, "bad", why(t))
          : pill(
              "GAMMA",
              t.levels_state_text,
              t.levels_state === "LIVE" ? "ok" : "warn",
              gammaWhy,
              t.levels_age_text,
            );
    host.innerHTML = h;
  }
  function paintFooter() {
    var host = $("tdmFoot");
    if (!host) return;
    var t = S.terrain,
      m = S.micro,
      L = S.levels;
    host.innerHTML = [
      "Bars: <b>" + esc(orDash(S.barsSource)) + "</b>", // served: where the bars come from
      "Book: <b>" + esc(orDash(m && m.provenance && m.provenance.book_source)) + "</b>",
      "Levels: <b>" + esc(orDash(L && L.bar_source)) + "</b>",
      // served whole: the chain's basis in words, the strikes and contracts used
      "Options: <b>" + esc(orDash(t && !why(t) ? t.chain_said : null)) + "</b>",
      "Clock: <b>Central</b>",
    ]
      .map(function (x) {
        return "<span>" + x + "</span>";
      })
      .join("");
  }
  // The shell header already carries the symbol, price, change, the market context and the CT
  // clock, on every page; this page draws the market context too, from the same served rows
  // (its Volatility card, and this strip), with the data-trust row beside it. Each row comes
  // with the shell's mark of it (ed-core.js paintMarket, S.market): none while the row is live;
  // stopped, the served word (the shell's own while its push is silent), why, and the trade's
  // time with its served age (no age while the push is silent). `idxTail`: what follows an
  // index's value here, the mark's word and the trade's time. `idxTitle`: the row's title, that
  // its row is still waited for, why it is stopped, or its last trade's time. A value not
  // received reads "-".
  function idxTail(m) {
    var said = m.mark
      ? m.mark.said
      : m.row.TRADE_TIME_MILLIS_text != null
        ? m.row.trade_said
        : null;
    return (m.mark ? " · " + m.mark.word : "") + (said != null ? " · " + said : "");
  }
  function idxTitle(m, name) {
    if (!m) return window.EdShell.say("waiting_stream", { name: name });
    if (m.mark) return m.mark.why;
    return m.row.trade_said;
  }
  function vixText(m) {
    if (!m) return "-";
    return (
      esc(orDash(m.row.LAST_PRICE_text)) +
      " (" +
      esc(
        m.row.REGULAR_MARKET_CHANGE_PERCENT != null
          ? orDash(m.row.REGULAR_MARKET_CHANGE_PERCENT_text)
          : "-",
      ) + // served; not sent: "-"
      ")" +
      esc(idxTail(m))
    );
  }
  function paintIndexes() {
    window.EdShell.marketContext().forEach(function (c) {
      // the served context symbols
      var el = $("tdmIdx" + c.display);
      if (!el) return;
      var m = S.market[c.key],
        r = m && m.row,
        tail = m ? idxTail(m) : "";
      el.title = idxTitle(m, c.display);
      el.innerHTML =
        "<span>" +
        c.display +
        "</span><b>" +
        esc(orDash(r && r.LAST_PRICE_text)) + // served: "7425.50"
        "</b>" +
        // the change, served ("+0.57%"); a row without one: "-"
        (r
          ? '<em class="' +
            window.EdDraw.bySign(r.REGULAR_MARKET_CHANGE_PERCENT, "up", "dn", "") +
            '">' +
            esc(
              r.REGULAR_MARKET_CHANGE_PERCENT != null
                ? orDash(r.REGULAR_MARKET_CHANGE_PERCENT_text)
                : "-",
            ) +
            "</em>"
          : "") +
        (tail
          ? '<span class="' + (m.mark ? "tdm-stopped" : "") + '">' + esc(tail) + "</span>"
          : "");
    });
    paintVolIndex();
  }

  // ------------------------------------------------------------------ lifecycle
  function start() {
    askPanels();
    if (!onDesk()) return;
    buildToolbar();
    if (!ensureChart()) return;
    var tk = window.EdShell.getState().ticker;
    if (!tk) return;
    if (tk !== S.ticker) {
      S.ticker = tk;
      S.bars = []; // undefined = not sent YET (loading); null = not produced
      S.barsSource = null;
      S.levels = S.terrain = S.micro = S.events = S.liq = S.optBook = S.flowBars = undefined;
      S.sel = null;
      clearChart();
      paintIndexes();
      paintQueue();
      paintCards();
      paintTrust();
      paintAgreement();
      paintFooter();
    }
  }
  function init() {
    if (!$("tdmMap")) return;
    // the Order Flow, Options Positioning and Volatility cards' one body, after each header
    ["tdmCardFlow", "tdmCardOpt", "tdmCardVol"].forEach(function (id) {
      $(id).querySelector(".tdm-card-h").after($("tdmCardBody").content.cloneNode(true));
    });
    document.addEventListener("ed:view", start);
    document.addEventListener("ed:ticker", start);
    document.addEventListener("ed:book_venue", askPanels); // the book is the venue's
    document.addEventListener("ed:scope", askPanels); // Options Level II's window is the scope's
    document.addEventListener("ed:expiry", askPanels); // its expiry is the one chosen
    document.addEventListener("ed:panel", function (e) {
      if (onDesk()) takePanel(e.detail);
    });
    // the header's word while the daemon's push is down (WAITING, OFFLINE): the last row's
    // verdict is not the state now; the next row ends it
    document.addEventListener("ed:price_push_down", function () {
      if (onDesk()) {
        var q = S.quotes[window.EdShell.getState().key];
        if (S.chart && q) S.chart.setLivePrice(q.LAST_PRICE, window.EdShell.livePriceSaid());
        paintTrust();
        paintCards();
        markLevels();
      }
    });
    // a market context row as the shell marks it: when its row arrives, and while the push is
    // silent; the strip and the Volatility card's index row draw it at once
    window.addEventListener("ed:market_row", function (e) {
      S.market[e.detail.row.ticker] = e.detail;
      if (onDesk()) paintIndexes();
    });
    // every streamed price row: the selected ticker's is drawn. The chart moves only on a
    // completed bar.
    window.addEventListener("ed:quote_tick", function (e) {
      var q = e.detail;
      if (!q || !q.ticker) return;
      S.quotes[q.ticker] = q;
      if (!onDesk()) return;
      if (q.ticker === window.EdShell.getState().key) {
        paintTrust();
        if (S.chart) S.chart.setLivePrice(q.LAST_PRICE, window.EdShell.livePriceSaid());
        paintCards(); // the Order Flow card's Schwab fields, on every row
        markLevels();
      }
    });
    $("tdmQueue").addEventListener("click", function (e) {
      var b = e.target.closest("[data-q]");
      if (b) selectItem(b.getAttribute("data-q"), true);
    });
    // the Liquidity card's venue and depth: NYSE and NASDAQ are the shell's book switch (its
    // ed:book_venue reads the book again), COMPOSITE is this card's
    $("tdmCardLiq").addEventListener("click", function (e) {
      var b = e.target.closest(
        "[data-liqvenue], .bookvenue [data-venue], [data-liqview], [data-liqdetail], [data-liqclose]",
      );
      if (!b) return;
      if (b.hasAttribute("data-liqdetail") || b.hasAttribute("data-liqclose"))
        S.liqDetail = b.hasAttribute("data-liqdetail");
      else if (b.hasAttribute("data-liqview")) {
        S.liqView = b.getAttribute("data-liqview");
        sset("ed.desk.liqview", S.liqView);
      } else {
        S.liqVenue = b.hasAttribute("data-liqvenue") ? "COMPOSITE" : "BOOK";
        sset("ed.desk.liqvenue", S.liqVenue);
      }
      paintLiq();
      paintAgreement();
    });
    start();
  }
  // read-only view for tests (e2e) -- never a control surface
  window.EdTradeDeskMap = {
    state: function () {
      return {
        ticker: S.ticker,
        tf: S.tf,
        bars: S.bars.length,
        queue: S.queue.map(function (q) {
          return { item_key: q.item_key, badge: q.badge, marker: !!q.marker, ts: q.ts };
        }),
        sel: S.sel,
        chart: S.chart ? S.chart.state() : null,
        liqPaints: S.liqPaints,
      };
    },
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
