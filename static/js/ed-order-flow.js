/* Ed Console — Order Flow / "Level II" subview. PRESENTATION ONLY.
   Real L2 book microstructure for the UNDERLYING ticker itself (NASDAQ_BOOK/NYSE_BOOK): the
   `book` panel on the page's socket, from the SAME calc.order_flow.
   compute_book_microstructure the contract's Flow tab reads. Reuses that view's .fl-* CSS grammar
   so a book reads the same whether it's an option contract's or the ticker's own.

   The console streams the books of the ticker a page has selected; a book not yet arrived reads
   "-". */
(function () {
  "use strict";

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;
  var ticker = window.EdShell.ticker,
    classOf = window.EdShell.classOf;
  function isBook() {
    var s = window.EdShell.getState();
    return s.workspace === "order-flow" && s.subview === "book";
  }
  function host() {
    return document.getElementById("obBody");
  }

  // The book is the `book:dom` panel (push.book) the program sends on the page's socket while
  // this view is on, for the selected venue, at once and with each streamed quote or book.
  // Nothing received yet for the ticker on screen is '-'.
  var _bookTicker = null,
    _shown = null, // the book drawn
    _drawnDown = null; // the push's word it was drawn with (EdShell.priceDown)
  function load() {
    var h = host();
    if (!isBook()) {
      window.EdShell.showPanel("book:dom", null);
      return;
    }
    if (_bookTicker !== ticker()) {
      _bookTicker = ticker();
      _shown = null;
      if (h) window.EdShell.placeholder(h, "-");
    }
    window.EdShell.showPanel("book:dom", { venue: window.EdShell.getState().bookVenue });
  }
  document.addEventListener("ed:panel", function (e) {
    var d = e.detail,
      h = host();
    if (d.type !== "book:dom" || !h || !isBook()) return;
    _shown = d.failed != null ? null : d;
    if (d.failed != null) window.EdShell.placeholder(h, d.failed);
    else render(h, ticker(), d);
  });
  // the push down, and the price's own row that ends it: the book drawn again in that state
  function redraw() {
    var h = host();
    if (_shown && h && isBook() && _drawnDown !== window.EdShell.priceDown())
      render(h, ticker(), _shown);
  }
  document.addEventListener("ed:price_push_down", redraw);
  window.addEventListener("ed:quote_tick", redraw);

  function section(title, rows) {
    return (
      '<div class="fl-sec"><div class="fl-sec-h">' +
      esc(title) +
      "</div>" +
      window.EdShell.rowsHtml(rows) +
      "</div>"
    );
  }

  // Per-level DOM ladder from d.depth_pressure.{bid_levels,ask_levels} -- Schwab's book names,
  // [{BID_PRICE,TOTAL_VOLUME,cum}] and [{ASK_PRICE,TOTAL_VOLUME,cum}], best-first, up to
  // OF_BOOK_DEPTH_DEEP (5) levels of the displayed book, as served, each bar against the
  // served largest size (depth_pressure.max_volume); a side with none says the served words.
  function noneHtml(said) {
    return said == null ? "" : '<div class="sm" style="padding:4px 8px;">' + esc(said) + "</div>";
  }
  function ladderHtml(d, bidLevels, askLevels, maxVol) {
    function row(l, side, priceText) {
      var w = window.EdDraw.barWidth(l.TOTAL_VOLUME, maxVol);
      return (
        '<div class="dom-row ' +
        side +
        '">' +
        '<div class="dom-bar-track"><i class="dom-bar" style="width:' +
        w +
        '%"></i></div>' +
        '<span class="dom-px">' +
        priceText +
        '</span><span class="dom-sz">' +
        esc(orDash(l.TOTAL_VOLUME_text)) +
        "</span></div>"
      );
    }
    var asksHtml = askLevels
      .slice()
      .reverse()
      .map(function (l) {
        return row(l, "ask", l.ASK_PRICE_text);
      })
      .join("");
    var bidsHtml = bidLevels
      .map(function (l) {
        return row(l, "bid", l.BID_PRICE_text);
      })
      .join("");
    return (
      '<div class="dom-side-label">Ask</div>' +
      asksHtml +
      noneHtml(d.asks_none_said) +
      bidsHtml +
      noneHtml(d.bids_none_said) +
      '<div class="dom-side-label">Bid</div>'
    );
  }

  function render(h, tk, d) {
    var down = window.EdShell.priceDown(); // the header's word while the price's push is down
    _drawnDown = down;
    if (d.book_status === "no_book") {
      h.innerHTML =
        '<div class="fl-head"><div class="fl-c"><span class="fl-lab">Ticker</span><span class="fl-sym">' +
        esc(tk) +
        "</span></div>" +
        '<div class="fl-sub"><span class="fl-lab">Book</span><span class="fl-badge warn">' +
        esc(d.state_word) + // served: the book's state (push.book), one phrasing everywhere
        "</span></div></div>" +
        '<div class="placeholder"><div class="sm">' +
        esc(d.no_book_text) + // served: why no book of this venue is held (push.book)
        "</div></div>";
      return;
    }
    // always served (engine.compute_book_microstructure)
    var tob = d.top_of_book,
      depth = d.depth,
      ages = d.ages,
      cls = d.classification;
    var bidLevels = d.depth_pressure.bid_levels,
      askLevels = d.depth_pressure.ask_levels;
    function bk(k) {
      return classOf(cls, k);
    }

    var midHtml =
      '<div class="dom-mid"><span>mark ' +
      orDash(d.MARK_text) +
      "</span><span>spread " +
      orDash(d.spread_pts_text) +
      "</span><span>weighted mid " +
      orDash(d.microprice_text) +
      "</span></div>";

    var rowsTob = [
      [
        "Bid × size",
        orDash(tob.BID_PRICE_text) + " × " + orDash(tob.BID_SIZE_text),
        bk("top_of_book.BID_PRICE"),
      ],
      [
        "Ask × size",
        orDash(tob.ASK_PRICE_text) + " × " + orDash(tob.ASK_SIZE_text),
        bk("top_of_book.ASK_PRICE"),
      ],
    ];
    var rowsImb = [
      ["Order book imbalance (top 1)", orDash(depth["1"].imbalance_text), bk("depth.*.imbalance")],
      ["Order book imbalance (top 3)", orDash(depth["3"].imbalance_text), bk("depth.*.imbalance")],
      ["Order book imbalance (top 5)", orDash(depth["5"].imbalance_text), bk("depth.*.imbalance")],
      ["Bid total (5)", orDash(depth["5"].bid_total_text), bk("depth.*.bid_total")],
      ["Ask total (5)", orDash(depth["5"].ask_total_text), bk("depth.*.ask_total")],
    ];
    // Schwab's book and quote times with their served ages, the times alone while the push is down
    var fresh = [
      ["Book age", orDash(down ? d.BOOK_TIME_text : d.book_when_age_text), bk("ages.book_age_sec")],
      [
        "Quote age",
        orDash(down ? d.QUOTE_TIME_MILLIS_text : d.quote_when_age_text),
        bk("ages.quote_age_sec"),
      ],
    ];
    var deferred = d.deferred.join(" · ");

    // the book's served word (book_feed_label: LIVE, OFFLINE, NOT LIVE); with no book, no age is
    // served and its state is not known: "-", as Right Now and the Desk draw it, never live
    var bs = ages.book_stale,
      badge = down || (bs == null ? "-" : d.book_feed_label);
    h.innerHTML =
      '<div class="fl-head"><div class="fl-c"><span class="fl-lab">Ticker</span><span class="fl-sym">' +
      esc(tk) +
      "</span></div>" +
      '<div class="fl-sub"><span class="fl-lab">Book</span><span class="fl-badge ' +
      (bs === false && !down ? "live" : "stale") +
      '">' +
      esc(badge) +
      "</span></div></div>" +
      '<div class="dom-wrap">' +
      '<div class="dom-ladder">' +
      ladderHtml(d, bidLevels, askLevels, d.depth_pressure.max_volume) +
      midHtml +
      "</div>" +
      '<div class="dom-stats">' +
      section("Top of book" + (d.top_outage ? " · " + d.top_feed_label : ""), rowsTob) +
      section("Imbalance", rowsImb) +
      section("Freshness", fresh) +
      "</div>" +
      "</div>" +
      '<div class="fl-foot">' +
      (deferred ? esc(deferred) + " — " : "") +
      "no signed buys/sells, CVD, or bull/bear verdict is canonical for the underlying; Schwab exposes no native aggressor field.</div>";
  }

  document.addEventListener("ed:view", load);
  document.addEventListener("ed:ticker", load);
  document.addEventListener("ed:book_venue", load);
  // initial hydration comes only from ed-core.js's deferred ed:ticker/ed:view dispatch
  // (that file's init() comment)
})();
