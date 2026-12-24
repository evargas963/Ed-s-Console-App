// The console's watchlist routes (server.py post_watchlist, delete_watchlist) and the beat that
// carries the list to the page, stood in for: the capture daemon keeps the one list, each add or
// removal is answered with its record ({ok, op, ticker, on_list, status, answer, text}: the sentence
// capture.WATCHLIST_TEXT makes of it), and the program's socket (/ws,
// live_ui.LiveUiServer.beat_loop) sends the daemon's status, its `ts` and `watchlist`, every
// second as a `feed` frame, and at once when an add or a removal changes the list
// (live_ui.watchlist_changed): the beat is the list's one source. STAND-INS: Schwab quotes every ticker added except
// one in `invalid`, which is answered as Schwab answered ZQZQZ on 2026-10-07
// (tests/fixtures/real_schwab_quotes_watchlist_check_2026_10_07.json: {"errors": {"invalidSymbols": [T]}});
// the beat carries the watchlist and no price row, and this socket answers no subscribe. A page
// whose socket is already stood in for (mockPriceSocket, which beats the same list) keeps that
// one; one registered after this one replaces it.
// Returns the list it keeps, so a test can read what the daemon holds or change it as the daemon
// would for another page.
const { held } = require("./settled");
const lists = new WeakMap();
const socketed = new WeakSet(); // the pages whose socket a stand-in already answers
const beats = new WeakMap(); // each page's beat, sent on demand by beatNow
// the program's beat to the page on `ws`: at once, then every second, the list kept for `page`
function beat(page, ws) {
  const send = () => {
    const list = lists.get(page);
    // (`market_session`, `market_session_text`: the daemon's code and word while Schwab's
    // /markets answer for today is not held). Every beat carries its `rows`, as the program's does
    // (live_ui.py, the beat's frame): the page hears the push by them, so a beat without them
    // reads as the push silent after PRICE_SILENCE_MS. The test's price rows are its own frames.
    if (list)
      ws.send(
        JSON.stringify({
          type: "feed",
          feed: {
            status_ts: Date.now() / 1000,
            watchlist: list.slice(),
            market_session: "Unknown",
            market_session_text: "UNKNOWN",
          },
          rows: [],
        }),
      );
  };
  beats.set(page, send);
  send();
  // a page whose clock the test holds has no second go by, so no beat of the timer: one landing
  // while the test moves the page's time past PRICE_SILENCE_MS would end the silence it tests
  const timer = setInterval(() => held.has(page) || send(), 1000);
  timer.unref();
  ws.onClose(() => clearInterval(timer));
}

// The program's next beat to `page`, sent now: a test that changes the daemon's list sends the
// beat that carries it, and does not wait on this runner's timer (late on a loaded machine)
function beatNow(page) {
  beats.get(page)();
}

async function routeWatchlist(page, tickers = [], invalid = []) {
  const list = tickers.slice();
  const bad = new Set(invalid);
  lists.set(page, list);
  if (!socketed.has(page)) {
    socketed.add(page);
    await page.routeWebSocket(/\/ws$/, (ws) => beat(page, ws));
  }
  await page.route("**/api/watchlist**", (route) => {
    const req = route.request();
    // the daemon's record, which names whether the ticker is on its list after the request
    const answer = (body) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    // a change of the list, and the beat it sends at once, as the program's. INDUCED: both reach
    // the page only once it has taken the answer (its sentence shown), the order nothing on the
    // wire rules out (no beat of the timer carries the new list first), so a page that waited on
    // the beat to act on the answer fails every time
    const changed = (body, change) =>
      answer(body).then(async () => {
        await page.locator("#wlMsg", { hasText: body.text }).waitFor();
        change();
        beatNow(page);
      });
    if (req.method() === "POST") {
      const t = String(req.postDataJSON().ticker).toUpperCase();
      if (bad.has(t)) {
        return answer({
          ok: false,
          op: "invalid",
          ticker: t,
          on_list: false,
          status: 200,
          answer: { errors: { invalidSymbols: [t] } },
          text:
            t +
            ' is not added: Schwab does not quote it ({"errors": {"invalidSymbols": ["' +
            t +
            '"]}})',
        });
      }
      if (list.indexOf(t) !== -1) {
        // the daemon's answer to a ticker already listed (capture.ON_LIST, WATCHLIST_TEXT)
        return answer({
          ok: false,
          op: "already on the list",
          ticker: t,
          on_list: true,
          status: null,
          answer: null,
          text: t + " is already on the watchlist",
        });
      }
      return changed(
        {
          ok: true,
          op: "added",
          ticker: t,
          on_list: true,
          status: 200,
          answer: {},
          text: t + " is added to the watchlist",
        },
        () => list.push(t),
      );
    }
    if (req.method() !== "DELETE") {
      // the program serves no GET of the list: 405, as FastAPI answers
      return route.fulfill({
        status: 405,
        contentType: "application/json",
        body: '{"detail":"Method Not Allowed"}',
      });
    }
    const t = decodeURIComponent(req.url().split("/api/watchlist/")[1]).toUpperCase();
    return changed(
      {
        ok: true,
        op: "removed",
        ticker: t,
        on_list: false,
        status: null,
        answer: null,
        text: t + " is removed from the watchlist",
      },
      () => list.splice(list.indexOf(t), 1),
    );
  });
  return list;
}
module.exports = { routeWatchlist, beat, beatNow, socketed };
