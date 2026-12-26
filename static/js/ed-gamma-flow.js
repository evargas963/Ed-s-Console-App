/* Ed Console — Options/Gamma "Flow" subview (D). PRESENTATION ONLY.
   Observes ONE explicitly-selected option contract's live microstructure: the `contract` panel
   on the page's socket. The selection is this tab's own (EdShell.contract, set by a Chain click);
   which contracts stream is the daemon's option rule, never the page's — this view never POSTs,
   never constructs a symbol, never recomputes book/flow semantics.
   ONE canonical payload contract (app/options/order_flow/live_payload.py over engine.py):
     d.top_of_book / d.MARK / d.microprice / d.spread_pts / d.depth / d.ages — book microstructure,
       classified by d.classification (engine keys, e.g. "top_of_book.BID_PRICE", "MARK",
       "depth.*.imbalance"); each Schwab field under Schwab's own name;
     d.tape_flow.{tape_pressure_30s,tape_pressure_2m,tape_pressure_5m,cum_delta_proxy,
       cum_delta_slope,top_book_pressure} — classified by d.tape_flow.classification;
       d.tape_flow.estimate_note, what the
       estimated flow is, on hover;
     d.streaming_plane — producer binding / feed health (no classification concept).
   Every NATIVE/DERIVED/PROXY tag is the backend's own string, verbatim; a served value the backend
   did not classify carries no tag. Nothing is classified, inferred, or defaulted here. */
(function () {
  "use strict";

  var esc = window.EdShell.esc,
    orDash = window.EdShell.orDash;
  var classOf = window.EdShell.classOf;
  function isFlow() {
    var s = window.EdShell.getState();
    return s.workspace === "options" && s.subview === "flow";
  }

  function host() {
    return document.getElementById("flowBody");
  }

  // the selected contract is the shell's (EdShell.contract: a Chain click, cleared by a ticker or
  // an expiry change); the daemon streams it on both option services on top of its rule (POST
  // /api/flow-contract)
  var selected = window.EdShell.contract;
  function stream() {
    window.EdShell.request("/api/flow-contract", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ contract: selected() }),
    }).then(load, load);
    load();
  }

  // The selected contract's `contract` panel (server.contract) on the page's socket while Flow is
  // on screen, at once and with each streamed quote and each new levels. A frame of a contract
  // no longer selected (sent before the page asked another) is not drawn.
  function load() {
    var h = host();
    window.EdShell.showPanel("contract", isFlow() && selected() ? { contract: selected() } : null);
    // no contract chosen: the page's own state, in the served words (server.PAGE_WORDS)
    var W = window.EdShell.pageWords;
    if (h && isFlow() && !selected()) shell(h, null, W.no_contract, W.choose_contract, "warn");
  }
  document.addEventListener("ed:panel", function (e) {
    var d = e.detail,
      h = host();
    if (d.type !== "contract" || !h || !isFlow() || !selected()) return;
    // not produced: FAILED, as every screen says it, with the program's words
    if (d.failed != null) shell(h, selected(), window.EdShell.pageWords.failed, d.failed, "stale");
    else if (d.contract === selected()) render(h, selected(), (_shown = d));
  });
  // the panel drawn, and the push's word it was drawn with (EdShell.priceDown): the push down,
  // and the price's own row that ends it, draw it again in that state
  var _shown = null,
    _drawnDown = null;
  function redraw() {
    var h = host();
    if (_shown && h && isFlow() && _shown.contract === selected())
      if (_drawnDown !== window.EdShell.priceDown()) render(h, selected(), _shown);
  }
  document.addEventListener("ed:price_push_down", redraw);
  window.addEventListener("ed:quote_tick", redraw);

  function render(h, desired, d) {
    var down = (_drawnDown = window.EdShell.priceDown()); // the header's word while it is down
    // each always served: streaming_plane (push.contract.options_microstructure), the book
    // (engine.compute_book_microstructure) and the ONE flow block (live_payload.flow_block).
    // The queried contract's subscription is served as the badge says it
    // (streaming_plane.subscription_text) with whether it is active (subscription_active: the
    // daemon holds it and that feed is live); the page picks neither. The numbers stay.
    var plane = d.streaming_plane;
    var tob = d.top_of_book;
    var depth = d.depth;
    var flow = d.tape_flow; // the ONE flow block (never flattened)
    var customer = d.customer_flow; // the same tape read as the customer's side
    var bookCls = d.classification; // engine's book/microstructure classification
    var flowCls = flow.classification; // live_payload's flow classification
    function bk(k) {
      return classOf(bookCls, k);
    }
    function fk(k) {
      return classOf(flowCls, k);
    }
    // row = [label, displayed value, canonical key (data-k), backend classification | null]
    // The depth ladder is classified by the engine under its own wildcard keys ("depth.*.<leaf>").
    var rowsTob = [
      ["Bid", orDash(tob.BID_PRICE_text), "top_of_book.BID_PRICE", bk("top_of_book.BID_PRICE")],
      ["Ask", orDash(tob.ASK_PRICE_text), "top_of_book.ASK_PRICE", bk("top_of_book.ASK_PRICE")],
      ["Bid size", orDash(tob.BID_SIZE_text), "top_of_book.BID_SIZE", bk("top_of_book.BID_SIZE")],
      ["Ask size", orDash(tob.ASK_SIZE_text), "top_of_book.ASK_SIZE", bk("top_of_book.ASK_SIZE")],
    ];
    var rowsBook = [
      ["Mark", orDash(d.MARK_text), "MARK", bk("MARK")],
      ["Weighted mid", orDash(d.microprice_text), "microprice", bk("microprice")],
      ["Spread (pts)", orDash(d.spread_pts_text), "spread_pts", bk("spread_pts")],
      [
        "Order book imbalance (top 1)",
        orDash(depth["1"].imbalance_text),
        "depth.1.imbalance",
        bk("depth.*.imbalance"),
      ],
      [
        "Order book imbalance (top 3)",
        orDash(depth["3"].imbalance_text),
        "depth.3.imbalance",
        bk("depth.*.imbalance"),
      ],
      [
        "Order book imbalance (top 5)",
        orDash(depth["5"].imbalance_text),
        "depth.5.imbalance",
        bk("depth.*.imbalance"),
      ],
      [
        "Bid total (5)",
        orDash(depth["5"].bid_total_text),
        "depth.5.bid_total",
        bk("depth.*.bid_total"),
      ],
      [
        "Ask total (5)",
        orDash(depth["5"].ask_total_text),
        "depth.5.ask_total",
        bk("depth.*.ask_total"),
      ],
    ];
    var rowsFlow = [
      [
        "Queue imbalance",
        orDash(flow.top_book_pressure_text),
        "flow.top_book_pressure",
        fk("top_book_pressure"),
      ],
      [
        "Trade imbalance (est.) 30s",
        orDash(flow.tape_pressure_30s_text) + " · unsigned " + orDash(flow.tape_unsigned_30s_text),
        "flow.tape_pressure_30s",
        fk("tape_pressure_30s"),
      ],
      [
        "Trade imbalance (est.) 2m",
        orDash(flow.tape_pressure_2m_text) + " · unsigned " + orDash(flow.tape_unsigned_2m_text),
        "flow.tape_pressure_2m",
        fk("tape_pressure_2m"),
      ],
      [
        "Trade imbalance (est.) 5m",
        orDash(flow.tape_pressure_5m_text) + " · unsigned " + orDash(flow.tape_unsigned_5m_text),
        "flow.tape_pressure_5m",
        fk("tape_pressure_5m"),
      ],
      [
        "Cumulative volume delta (est.)",
        orDash(flow.cum_delta_proxy_text) +
          " · unsigned " +
          orDash(flow.cum_delta_unsigned_text) +
          (flow.cum_delta_window ? " · " + flow.cum_delta_window : ""),
        "flow.cum_delta_proxy",
        fk("cum_delta_proxy"),
      ],
      [
        "Customers bought less sold (est.)",
        orDash(window.EdFormat.flow(customer.customer_net)) +
          " · unsigned " +
          orDash(window.EdFormat.share(customer.customer_unsigned)),
        "customer.customer_net",
        undefined,
      ],
      [
        "Share of volume seen as trades",
        orDash(window.EdFormat.share(customer.tape_seen_share)),
        "customer.tape_seen_share",
        undefined,
      ],
      [
        "Cumulative volume delta slope (est.)",
        orDash(flow.cum_delta_slope_text),
        "flow.cum_delta_slope",
        fk("cum_delta_slope"),
      ],
    ];
    var fh = plane.feed_health; // served: the selected contract's three feeds
    var dim = plane.subscription_active ? "" : " fl-dim"; // not-active data recedes (never presented as live)
    // Book/quote ages are served as text from the engine's `ages` block (classified); feed health
    // is the streaming plane — a binding/health fact with no classification (key undefined = no tag).
    var fresh = [
      // Schwab's book and quote times with their served ages, the times alone while the push is down
      [
        "Book age",
        orDash(down ? d.BOOK_TIME_text : d.book_when_age_text),
        "ages.book_age_sec",
        bk("ages.book_age_sec"),
      ],
      [
        "Quote age",
        orDash(down ? d.QUOTE_TIME_MILLIS_text : d.quote_when_age_text),
        "ages.quote_age_sec",
        bk("ages.quote_age_sec"),
      ],
      ["Replay", fh.replay, "streaming_plane.feed_health.replay", undefined],
      ["L1 upstream", fh.l1.text, "streaming_plane.feed_health.l1", undefined],
      ["Book upstream", fh.book_feed.text, "streaming_plane.feed_health.book_feed", undefined],
    ];
    h.innerHTML =
      header(desired, plane, d) +
      '<div class="fl-grid">' +
      section("Top of book" + (d.top_outage ? " · " + d.top_feed_label : ""), rowsTob, "") +
      section("Book microstructure", rowsBook, dim) +
      // what the estimated flow is, the served note, on hover
      '<div class="fl-est"' +
      (flow.estimate_note ? ' title="' + esc(flow.estimate_note) + '"' : "") +
      ">" +
      section("Flow observations (estimated)", rowsFlow, dim) +
      "</div>" +
      section("Freshness / health", fresh, "") +
      "</div>";
  }

  function header(desired, plane, d) {
    // the chain record's side in words, strike and expiry, as the contract panel serves them
    var side = d && d.putCall_text,
      strike = d && d.strikePrice_text,
      expiry = d && d.expirationDate_text;
    return (
      '<div class="fl-head"><div class="fl-c"><span class="fl-lab">Selected contract</span>' +
      '<span class="fl-sym">' +
      esc(orDash(desired)) +
      "</span>" +
      '<span class="fl-meta">' +
      esc(orDash(side)) + // served: the side as the header says it
      (strike != null ? " · " + strike : "") +
      (expiry ? " · " + esc(expiry) : "") +
      "</span></div>" +
      '<div class="fl-sub"><span class="fl-lab">Subscription</span><span class="fl-badge ' +
      (plane.subscription_active ? "live" : "stale") +
      '">' +
      esc(plane.subscription_text) + // served: the badge's words
      "</span></div></div>"
    );
  }
  // the header with no contract panel to draw: the state's word in its tone, and why
  function shell(h, desired, badge, msg, cls) {
    h.innerHTML =
      '<div class="fl-head"><div class="fl-c"><span class="fl-lab">Selected contract</span>' +
      '<span class="fl-sym">' +
      esc(orDash(desired)) +
      "</span></div>" +
      '<div class="fl-sub"><span class="fl-lab">Subscription</span><span class="fl-badge ' +
      cls +
      '">' +
      esc(badge) +
      "</span></div></div>" +
      '<div class="placeholder"><div class="sm">' +
      esc(msg) +
      "</div></div>";
  }
  // Classification tag: text is the backend string verbatim; the CSS hook is its leading token
  // (NATIVE/DERIVED/PROXY styled; anything else renders neutral). null => the backend served
  // no classification for a classified metric: not known, "-" (AGENTS.md rule 5). undefined =>
  // not a classified metric.
  function tag(c) {
    if (c === undefined) return "";
    var text = orDash(c);
    var hook = (String(text)
      .toLowerCase()
      .match(/^[a-z0-9-]+/) || ["unknown"])[0];
    return (
      '<span class="fl-tag ' + hook + '" data-cls="' + esc(text) + '">' + esc(text) + "</span>"
    );
  }
  function section(title, rows, dim) {
    var h = '<div class="fl-sec' + dim + '"><div class="fl-sec-h">' + esc(title) + "</div>";
    rows.forEach(function (r) {
      h +=
        '<div class="fl-row" data-k="' +
        esc(r[2]) +
        '"><span class="k">' +
        esc(r[0]) +
        '</span><span class="v">' +
        esc(r[1]) +
        "</span>" +
        tag(r[3]) +
        "</div>";
    });
    return h + "</div>";
  }

  document.addEventListener("ed:view", load); // fires on subview change too
  document.addEventListener("ed:contract", stream); // an explicit Chain selection
  // a ticker or expiry change clears the selection; a fresh Chain click observes again
  // a page that selected nothing releases nothing (another tab's selection stands)
  function clearSelected() {
    if (selected()) window.EdShell.setContract(null);
    else load();
  }
  document.addEventListener("ed:ticker", clearSelected);
  document.addEventListener("ed:expiry", clearSelected);
  // initial hydration comes only from ed-core.js's deferred ed:ticker/ed:view dispatch
  // (that file's init() comment)
})();
