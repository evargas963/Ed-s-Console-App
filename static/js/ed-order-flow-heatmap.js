/* Ed Console — Order Flow / "Heatmap" subview. PRESENTATION ONLY.
   The book with a time dimension: the `book_heatmap` panel carries the time x price grid of
   the selected Schwab book's displayed size (NYSE_BOOK or NASDAQ_BOOK, never combined), and this
   view draws it on the one TradingView-style chart every chart in the console uses
   (ed-tv-chart.js): the served buckets are the time axis, each served cell is drawn at its own
   bucket and price -- green where the bid side is served dominant, red the ask, brightness its
   size against the served max_size. Nothing is summed, re-binned or interpolated. */
(function () {
  "use strict";

  function isHeatmap() {
    var s = window.EdShell.getState();
    return s.workspace === "order-flow" && s.subview === "heatmap";
  }

  var _minutes = 60,
    _chart = null;
  function host() {
    return document.getElementById("ofhBody");
  }
  function ensureChart(h) {
    if (_chart && h.querySelector(".ofh-plot")) return _chart;
    if (!window.EdTvChart || !window.LightweightCharts) return null;
    h.innerHTML =
      '<div class="ofh-plot"></div><div class="ofh-empty" hidden></div><div class="fl-foot ofh-foot"></div>';
    _chart = window.EdTvChart.create(h.querySelector(".ofh-plot"), { nearestN: 0 });
    return _chart;
  }

  function render(h, d) {
    var c = ensureChart(h);
    if (!c) return;
    // every book the program keeps holds a price level (RecentBooks.record), so an available grid
    // always has its price window
    var ok = d.available;
    c.setHeatmap(ok ? d : null);
    var empty = h.querySelector(".ofh-empty");
    empty.hidden = ok;
    empty.textContent = ok ? "" : d.reason;
    // served: the grid's caption, whole (push.book_heatmap window_said)
    h.querySelector(".ofh-foot").textContent = ok ? d.window_said : "";
  }

  // The grid is the `book_heatmap` panel (push.book_heatmap) on the page's socket while this view
  // is on, for the selected venue and window, at once and with each streamed quote or book.
  function load() {
    if (!isHeatmap()) {
      window.EdShell.showPanel("book_heatmap", null);
      return;
    }
    window.EdShell.showPanel("book_heatmap", {
      venue: window.EdShell.getState().bookVenue,
      minutes: _minutes,
    });
  }
  document.addEventListener("ed:panel", function (e) {
    var d = e.detail,
      h = host();
    if (d.type !== "book_heatmap" || !h || !isHeatmap()) return;
    render(h, d.failed != null ? { available: false, reason: d.failed } : d);
  });

  document.addEventListener("ed:view", load);
  document.addEventListener("ed:ticker", function () {
    var h = host();
    if (h && _chart) render(h, { available: false, reason: "-" }); // the last ticker's grid is not this one's
    load();
  });
  document.addEventListener("ed:book_venue", load);
  document.addEventListener("ed:book_window", load);
  document.addEventListener("click", function (e) {
    var btn = e.target.closest && e.target.closest("[data-ofh-minutes]");
    if (!btn) return;
    _minutes = Number(btn.getAttribute("data-ofh-minutes"));
    document.querySelectorAll("[data-ofh-minutes]").forEach(function (b) {
      b.classList.toggle("on", b === btn);
    });
    window.EdShell.emit("ed:book_window", { minutes: _minutes });
  });
  // read-only view for tests (e2e) -- never a control surface
  window.EdBookHeatmap = {
    state: function () {
      return _chart ? _chart.state() : null;
    },
  };
})();
