/* Ed Console — Liquidity / "Zones" subview. PRESENTATION ONLY, computes nothing.
   The zones the `liquidity` panel carries (support / resistance / value bands, each with its
   served label, side and count of levels) on the one TradingView-style chart every chart in the
   console uses (ed-tv-chart.js), over the price (the `bars` panel, completed Schwab bars, the toolbar's timeframe),
   with the levels the levels panel marks as reference lines (the prior day's and the extended hours')
   and the live price from the header's own price row (the one price producer). The zone list
   below the chart names each zone's source levels. */
(function () {
  "use strict";

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;
  var ticker = window.EdShell.ticker,
    served = window.EdShell.served;
  function isMap() {
    var s = window.EdShell.getState();
    return s.workspace === "liquidity" && s.subview === "map";
  }
  function host() {
    return document.getElementById("liqmBody");
  }

  var _chart = null;
  // the map's timeframe (the toolbar's), kept per viewer
  var _tf = window.EdShell.pref("ed.liqm.tf", "5");
  function ensureChart(h) {
    if (_chart && h.querySelector(".liqm-plot")) return _chart;
    if (!window.EdTvChart || !window.LightweightCharts) return null;
    h.innerHTML =
      '<div class="liqm-tb"></div><div class="liqm-plot"></div><div class="liqm-empty" hidden></div><div class="liqm-zones"></div>' +
      '<div class="fl-foot">Zones from the liquidity panel; prior-day and extended-hours levels from the levels panel; the bars from the bars panel; the price from the header\'s price row. The chart arranges them; it computes nothing.</div>';
    _chart = window.EdTvChart.create(h.querySelector(".liqm-plot"), { nearestN: 99 });
    window.EdTvChart.toolbar(h.querySelector(".liqm-tb"), _chart, {
      tf: _tf,
      styleKey: "ed.liqm.style",
      onTf: function (tf) {
        _tf = tf;
        window.EdShell.setPref("ed.liqm.tf", tf);
        load();
      },
    });
    return _chart;
  }

  function zoneRow(z) {
    var tags = z.source_levels
      .map(function (l) {
        return esc(l.label) + " " + l.source_price_text;
      })
      .join(" · ");
    return (
      '<div class="fl-row"><span class="k">' +
      esc(z.zone_label) +
      " " +
      z.zone_low_text +
      "–" +
      z.zone_high_text +
      "</span>" +
      '<span class="v">levels in zone ' +
      esc(z.confluence_score) +
      "</span></div>" +
      '<div class="sm liqm-tags">' +
      orDash(tags) +
      (z.interpretation_notes ? " — " + esc(z.interpretation_notes) : "") +
      "</div>"
    );
  }

  function render(h, tk) {
    var c = ensureChart(h);
    if (!c) return;
    var P = c.palette();
    var side = { support: P.up, resistance: P.down, value: P.ink3 };
    var snap = served(_panels.liquidity),
      levels = served(_panels.levels),
      barsD = served(_panels.bars);
    // the program's words for each panel it could not produce, never drawn as empty
    var words = [_panels.liquidity, _panels.bars, _panels.forming, _panels.levels]
      .filter(function (p) {
        return p && p.failed != null;
      })
      .map(function (p) {
        return p.failed;
      });
    var zones = snap ? snap.zones : [];
    // what the zones are made of, as served with them: the price-level snapshot's time and age
    // and the option levels' verdict (its state, time and age, why on hover); none with no zones
    // served (not sent yet, not produced, or no price levels published)
    var src = document.getElementById("liqmSrc"),
      marked = snap && snap.available !== false ? snap : null;
    if (src) src.innerHTML = window.EdShell.levelsBadges(marked);
    c.setBars(
      barsD ? barsD.bars : [],
      barsD ? barsD.tf : _tf,
      window.EdShell.getState().display || tk,
      barsD && barsD.last_bar && barsD.last_bar.bar_start_text,
      barsD && barsD.forming, // the bars forming at the same instant (push.bars.bars)
    );
    c.setZones(
      zones.map(function (z) {
        return {
          lo: z.zone_low,
          hi: z.zone_high,
          color: side[z.zone_side] || P.ink3,
          label: z.zone_label + " · levels " + z.confluence_score,
        };
      }),
    );
    // the levels the program marks as this map's reference lines (served: reference_line), nearest
    // the live price first (by_distance), as the chart keeps and pins them
    var byId = {};
    (levels ? levels.levels : []).forEach(function (l) {
      byId[l.id] = l;
    });
    c.setLevels(
      (levels ? levels.by_distance : [])
        .map(function (id) {
          return byId[id];
        })
        .filter(function (l) {
          return l && l.reference_line && l.key_level_price != null;
        })
        .map(function (l) {
          return {
            id: l.id,
            price: Number(l.key_level_price),
            price_text: l.price_text,
            label: l.short,
            color: P.stale,
            style: 2,
            width: 1,
          };
        }),
    );
    livePrice(c);
    var empty = h.querySelector(".liqm-empty");
    empty.hidden = !words.length;
    empty.textContent = words.join(" · ");
    // the list's words when it lists no zone, each served: why no levels are published (reason),
    // else that they make none (no_zones_text)
    var none = !snap ? "-" : orDash(esc(snap.reason || snap.no_zones_text));
    h.querySelector(".liqm-zones").innerHTML =
      '<div class="fl-sec"><div class="fl-sec-h">Zones</div>' +
      (zones.length ? zones.map(zoneRow).join("") : '<div class="sm">' + none + "</div>") +
      "</div>" +
      holdSection(snap);
  }

  // each level type's measured bounce frequency, as the server wrote it; what it is, on hover
  function holdSection(snap) {
    var rows = snap && snap.hold_rates ? snap.hold_rates : [];
    if (!rows.length) return "";
    return (
      '<div class="fl-sec liqm-hold" title="' +
      esc(snap.hold_note) +
      '"><div class="fl-sec-h">Bounce frequency of each level</div>' +
      rows
        .map(function (r) {
          return (
            '<div class="fl-row"><span class="k">' +
            esc(r.level) +
            '</span><span class="v">' +
            esc(r.text) +
            "</span></div>"
          );
        })
        .join("") +
      "</div>"
    );
  }

  // The zones, the levels and the bars at the toolbar's timeframe: the `liquidity:map`,
  // `levels:liquidity`, `bars:liq` and `forming:liq` panels (server.liquidity, server.levels,
  // push.bars) the
  // program sends on the page's socket while the map is on, at once and each time one changes;
  // each for the ticker on screen.
  var PANELS = {
    "liquidity:map": "liquidity",
    "levels:liquidity": "levels",
    "bars:liq": "bars",
    "forming:liq": "forming",
  };
  var _panels = {},
    _panelsTicker = null,
    _quote = null; // the selected ticker's price row, the header's own (one producer)
  // the chart's live price line: the price row's price, with the price's one verdict
  function livePrice(c) {
    c.setLivePrice(_quote ? _quote.LAST_PRICE : null, window.EdShell.livePriceSaid());
  }
  function load() {
    var on = isMap(),
      h = host();
    if (_panelsTicker !== ticker()) {
      _panelsTicker = ticker();
      _panels = {};
      _quote = null;
    }
    // the map as held for the ticker on screen: of a new ticker nothing yet, so nothing of the
    // last one's stays (its zones, lines, price and badges)
    if (on && h) render(h, ticker());
    window.EdShell.showPanel("liquidity:map", on ? {} : null);
    window.EdShell.showPanel("levels:liquidity", on ? { tf: "1" } : null);
    window.EdShell.showPanel(
      "bars:liq",
      on ? { tf: _tf, limit: window.EdTvChart.BARS_LIMIT[_tf] } : null,
    );
    window.EdShell.showPanel("forming:liq", on ? { tf: _tf } : null);
  }

  document.addEventListener("ed:view", load);
  document.addEventListener("ed:ticker", load);
  document.addEventListener("ed:panel", function (e) {
    var key = PANELS[e.detail.type],
      h = host();
    if (!key) return;
    _panels[key] = e.detail;
    if (!h || !isMap()) return;
    // the bars forming from the trades, drawn over the bars as they come (push.bars.forming)
    if (key === "forming" && _chart && e.detail.failed == null) _chart.forming(e.detail);
    else render(h, ticker());
  });
  // every streamed price row: the selected ticker's moves the chart's price line at once
  window.addEventListener("ed:quote_tick", function (e) {
    var q = e.detail;
    if (!q || q.ticker !== window.EdShell.getState().key) return;
    _quote = q;
    if (_chart && isMap()) livePrice(_chart);
  });
  // the push down (the shell's word): the line takes the price's verdict now
  document.addEventListener("ed:price_push_down", function () {
    if (_chart && isMap()) livePrice(_chart);
  });
  // read-only view for tests (e2e) -- never a control surface
  window.EdLiquidityMap = {
    state: function () {
      return _chart ? _chart.state() : null;
    },
  };
})();
