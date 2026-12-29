// The page's price socket (/ws, app/market_data/schwab/streaming/live_ui.py), stood in for: the
// e2e console runs no daemon, so its own /ws refuses a page. Like the daemon, it answers a subscribe with what each asked-for
// symbol is ({type:'symbols'}: requested, key, display), then sends `rows` 300 ms apart
// ({type:'quotes'}). Stand-in for instrument_identity: an index root is keyed with '$'
// (tests/test_live_ui_identity_v1.py holds the daemon's real answer). Its beat carries the
// watchlist routeWatchlist keeps for the page (fixtures/watchlist.js), as the program's does.
const { decimals } = require("./numbers");
const { beat, socketed } = require("./watchlist");
const INDEX_ROOTS = new Set(["SPX", "NDX", "VIX", "DJI", "COMPX", "RUT"]);
function served(s) {
  const u = String(s).toUpperCase();
  const key = u.startsWith("$") || !INDEX_ROOTS.has(u) ? u : "$" + u;
  return { requested: s, key: key, display: key.replace(/^\$/, "") };
}
// STAND-IN for live_price_rows.price_row: its trade_said and trade_age_text as the producer makes
// them from the row's trade time, an age only beside a trade time (none when Schwab sent no trade
// time), and the unit its volume counts, a future's contracts and a stock's shares
// (tests/test_live_ui_daemon_to_browser_v1.py holds the producer's own)
function priceRow(ticker, spot, extra = {}) {
  const row = Object.assign(
    {
      ticker: ticker,
      LAST_PRICE: spot,
      LAST_PRICE_text: decimals(spot, 2),
      feed_live: true,
      feed_label: "LIVE",
      spot_source: "streaming_plane",
    },
    extra,
  );
  const traded = row.TRADE_TIME_MILLIS_text != null;
  if (!("trade_age_text" in row)) row.trade_age_text = traded ? "1s" : null;
  if (!("trade_said" in row))
    row.trade_said = traded ? "last trade " + row.TRADE_TIME_MILLIS_text : "no trade sent";
  if (!("TOTAL_VOLUME_unit" in row))
    row.TOTAL_VOLUME_unit = String(ticker).startsWith("/") ? "contracts" : "shares";
  return row;
}
// The selected ticker's expiry list as the program sends it after the subscribe's `symbols` frame
// ({type:'expiries', ticker: key, ...server.expiries' body}).
function expiriesFrame(ticker, body) {
  return JSON.stringify(Object.assign({ type: "expiries", ticker: served(ticker).key }, body));
}
// A panel as the program sends it ({type: the reader's panel name, ticker: key, ...its body}).
function panelFrame(name, ticker, body) {
  return JSON.stringify(Object.assign({}, body, { type: name, ticker: served(ticker).key }));
}
// `rows`: the price rows sent, in order, on each subscribe; `expiries`: the body sent for the
// selected ticker on each subscribe (none: no list is sent);
// `panels`: the program's panel producers, stood in for (server.PAGE_PANELS): {kind: a body, or
// (ticker key, the panel's parameters, its name) => a body (undefined: none sent)}, read at each
// send. Each panel a subscribe names ("<kind>" or "<kind>:<reader>") whose kind is here is sent
// for the selected ticker on the subscribe, as live_ui does. Returns `changed(kind)`: the
// program marking a kind changed, each page showing it sent its panels again; `subscribes`,
// every subscribe the page sent; `frame(name, ticker, body)`, one frame sent as it is; and
// `quotes(rows)`, price rows pushed now ({type:'quotes'}), when the test says.
async function mockPriceSocket(page, rows = [], expiries = undefined, panels = {}) {
  socketed.add(page);
  const open = new Set(); // [ws, its last subscribe]
  const subscribes = [];
  // `was`: the connection's subscribe before this one; a panel it asked the same way for the
  // same ticker is not sent again (live_ui._read)
  function sendPanels(ws, req, kind, was) {
    Object.keys(req.ticker && req.panels ? req.panels : {}).forEach((name) => {
      const k = name.split(":")[0];
      if (!(k in panels) || (kind && k !== kind)) return;
      if (
        was &&
        was.ticker === req.ticker &&
        was.panels &&
        JSON.stringify(was.panels[name]) === JSON.stringify(req.panels[name])
      )
        return;
      const p = panels[k];
      const body = typeof p === "function" ? p(served(req.ticker).key, req.panels[name], name) : p;
      if (body !== undefined) ws.send(panelFrame(name, req.ticker, body));
    });
  }
  // the commit the stand-in program runs: none known until a test's deploy names one
  const build = { running: null };
  await page.routeWebSocket(/\/ws$/, (ws) => {
    const conn = [ws, null];
    open.add(conn);
    ws.onClose(() => open.delete(conn));
    beat(page, ws);
    ws.onMessage((m) => {
      const req = JSON.parse(String(m));
      if (req.op !== "subscribe" || !Array.isArray(req.symbols)) return;
      const was = conn[1];
      conn[1] = req;
      subscribes.push(req);
      // STAND-IN for live_ui.of_another_build (tests/test_live_ui_beat_after_close_v1.py holds
      // the program's own)
      ws.send(
        JSON.stringify({
          type: "symbols",
          symbols: req.symbols.map(served),
          reload:
            typeof req.running_commit === "string" &&
            build.running !== null &&
            req.running_commit !== build.running,
        }),
      );
      // the expiry list, as every panel: not sent again for the same ticker (live_ui._read)
      if (expiries && req.ticker && !(was && was.ticker === req.ticker))
        ws.send(expiriesFrame(req.ticker, expiries));
      sendPanels(ws, req, undefined, was);
      rows.forEach((r) => ws.send(JSON.stringify({ type: "quotes", rows: [r] })));
    });
  });
  return {
    changed: (kind) =>
      open.forEach((c) => {
        if (c[1]) sendPanels(c[0], c[1], kind);
      }),
    subscribes,
    // a deploy: the program stops, and the one that answers the page's next socket runs `commit`
    deploy: (commit) => {
      build.running = commit;
      open.forEach((c) => c[0].close());
    },
    // one frame as the program sent it, whatever the page last asked (a frame already on its way)
    frame: (name, ticker, body) => open.forEach((c) => c[0].send(panelFrame(name, ticker, body))),
    quotes: (pushed) =>
      open.forEach((c) => c[0].send(JSON.stringify({ type: "quotes", rows: pushed }))),
  };
}
// Schwab's expirationDate as time_et.expiration_text writes it: its day in ET, MM/DD/YYYY
const ET_DAY = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/New_York",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});
function expiryLabel(expirationDate) {
  return ET_DAY.format(new Date(expirationDate));
}
// The chain panel's stand-in for `body`: the program answers each reader's expiry with that
// expiry's chain (push.chain), and the front one's (the body's own) when it asks none, with the
// expiry's label
function chainAt(body) {
  return (key, params) =>
    Object.assign(
      {},
      typeof body === "function" ? body(key, params) : body,
      params.expirationDate
        ? {
            expirationDate: params.expirationDate,
            expirationDate_text: expiryLabel(params.expirationDate),
          }
        : {},
    );
}
// INDUCED: a strikes panel's row (push.strikes) with its GEX, volume and change not known, each
// with no text, as the producer serves a value it does not have; its strike and marks as served
function strikeNotKnown(row) {
  return Object.assign({}, row, {
    value: null,
    text: null,
    strike_volume: null,
    strike_volume_text: null,
    net_gex_change: null,
    net_gex_change_text: null,
  });
}
module.exports = {
  mockPriceSocket,
  priceRow,
  served,
  expiriesFrame,
  panelFrame,
  chainAt,
  expiryLabel,
  strikeNotKnown,
};
