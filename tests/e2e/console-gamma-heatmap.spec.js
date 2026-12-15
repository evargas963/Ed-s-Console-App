// @ts-check
/**
 * RC-UI-1 — browser DOM proof for the rebuilt Ed Console shell + Options/Gamma heatmap.
 *
 * Proves the FRONTEND presentation contract in a real browser: the heatmap renders the
 * canonical surface the program sends on the page's socket VERBATIM (cell text == formatted backend value,
 * invariant E), sign -> colour with no inversion (invariant D), spot row highlight, and the Key
 * Levels rail reflects the terrain panel on the page's socket. The endpoint==faucet equality (the projected payload equals
 * compute_exposures_by_strike) is proven separately in tests/test_gamma_surface_projection_v1.py.
 *
 * Independent-review finding (2026-09-13), REPRODUCED: this docstring previously claimed the two
 * suites "together cover end-to-end" -- overstated. Every /api/** call here is intercepted with a
 * synthetic payload (`intercept()` below), so no request in this file ever reaches the real
 * FastAPI route, and the projection test calls the projection function directly rather than
 * through a live HTTP round trip. Together they prove frontend-renders-what-the-contract-says
 * and backend-computes-what-the-contract-says, NOT that the real route/HTTP/fetch layer
 * connecting the two actually behaves that way end-to-end; that HTTP-through-render path is
 * covered per-feature elsewhere when it exists (e.g. the streamed-volume overlay in
 * tests/test_chain_api_v1.py, itself a direct-call proof of the route body rather than a
 * TestClient/HTTP round trip -- see that file's own header comment) rather than by this suite.
 *
 * Endpoints are intercepted with synthetic payloads so the proof is deterministic and offline —
 * it exercises the real shell HTML/JS, not stubbed rendering.
 */
const { test, expect } = require("./fixtures/test");
const { pushExpiries } = require("./fixtures/expiries");
const path = require("path");

// The served window (server.py _surface_view): the cells to draw, each with `spot` (the row at
// the price) and the `view` -- the centre, the coverage words and each measure's colour scale.
// The page draws these; it picks and counts nothing.
//
// The base panels are the server's own answers on AMZN's real chain of 2026-11-12 10:39 ET, 24
// expiries, levels LIVE, the prior day's close compared (held to the server by
// tests/test_e2e_panels_two_day_v1.py). A test's induced condition is that answer with the
// named part changed.
const REAL = require("./fixtures/panels_amzn_two_day.json");
const SURFACE = REAL.surface,
  TERRAIN = REAL.terrain,
  STRIKES = REAL.strikes,
  CHAIN = REAL.chain;
const K = SURFACE.cells.find((c) => c.at_spot).strikePrice; // 270, the strike at the price
const EXPIRIES = SURFACE.expirations.map((e) => e.expirationDate);
const E1 = EXPIRIES[0],
  E2 = EXPIRIES[1]; // 2026-11-13 (the front one), 2026-11-16
const MISSING = REAL.surface_missing_expiry.view.missing_expiry; // 2026-11-14: no AMZN expiry
// the terrain panel as the server answers the expiry asked: every expiry's with none, and for the
// chain's first two expiries the keys that read differently (their put/call ratios, terrain_expiry)
function terrainAt(key, params) {
  if (params.expirationDate === null) return TERRAIN;
  return Object.assign({}, TERRAIN, REAL.terrain_expiry[params.expirationDate]);
}
const CELL_K = SURFACE.cells.find((c) => c.strikePrice === K);
// a served cell cut to its first `n` columns
function cut(cell, n) {
  const first = (v) => (Array.isArray(v) ? v.slice(0, n) : v);
  return Object.fromEntries(
    Object.entries(cell).map(([k, v]) => [
      k,
      k === "text"
        ? Object.fromEntries(Object.entries(v).map(([m, t]) => [m, first(t)]))
        : first(v),
    ]),
  );
}
// a cell's GEX values and their served texts (push.surface.HEAT_TEXT: numeric_contract.dollars_text)
function withGex(cell, values, texts) {
  return Object.assign(cell, { gex: values, text: Object.assign({}, cell.text, { gex: texts }) });
}
function view(over = {}) {
  return Object.assign({}, SURFACE.view, over);
}
// the heatmap cell at the price in the front expiry (51,735,223.55), and the surface's most
// negative cell, 262.5 on 2026-11-20 (-3,907,027.65)
const CELL = '.hcell[data-strike="' + K + '"][data-expiry="' + E1 + '"]';
const CELL_NEG = '.hcell[data-strike="262.5"][data-expiry="' + EXPIRIES[3] + '"]';
// AMZN's real All window as the server sends it: every strike (88) by every expiry (24).
// Induced: its first expiry marked expired, as a prior session's column is, with the words the
// program serves for one (push.surface EXPIRED_SAID) worded otherwise, so the page is seen to say
// the served words, and its expiry's label (time_et.expiration_text) worded otherwise, so the page is
// seen to draw the served label, never one it cuts from the date
const EXPIRED_SAID = "SERVED: expired, a prior-session column";
const EXPIRY_TEXT = "SERVED: its expiry";
function allWindow() {
  const all = REAL.surface_all;
  return Object.assign({}, all, {
    expirations: all.expirations.map((e, i) =>
      i === 0
        ? Object.assign({}, e, {
            expired: true,
            front: false,
            daysToExpiration_text: "EXPIRED",
            expired_said: EXPIRED_SAID,
            expirationDate_text: EXPIRY_TEXT,
          })
        : e,
    ),
  });
}
// The real surface cut to its first `nExps` expiries and `nStrikes` strikes: each cell with
// Schwab's own contracts and its stream state, as the server sends them.
function surfaceWithContracts(nExps, nStrikes) {
  var cells = SURFACE.cells.slice(0, nStrikes).map(function (c) {
    return cut(c, nExps);
  });
  return Object.assign({}, SURFACE, {
    expirations: SURFACE.expirations.slice(0, nExps),
    strikes: cells.map(function (c) {
      return c.strikePrice;
    }),
    cells: cells,
    view: view({ centre: cells[0].strikePrice }),
  });
}
// Always-live heatmap mandate (2026-09-15). Induced: the real cell at the price, cut to one
// column per `perCol` entry, its value 12345 and its `stream` set as server.py's
// _stamp_gamma_surface_cell_stream_state stamps it: each `{call, put}` names that leg's state
// ('live'|'stale'|'unavailable', or omitted entirely for "no contract on this leg"); a leg Schwab
// streamed (live or stale) was last received at RECV; and the cell's title is the producer's
// (_stream_cell_title): none when live, else its state's word and its oldest receipt's time.
const RECV = 1763658000;
const RECV_CT = "Thu 11/20 11:00 AM CT"; // time_et.ct_label(RECV)
const CELL_WORDS = {
  partial: "one side of this cell is streaming",
  stale: "this cell has stopped streaming",
  unavailable: "not streaming",
};
function surfaceWithStreamState(perCol) {
  var strike = K;
  var expirations = perCol.map(function (_, i) {
    return SURFACE.expirations[i];
  });
  var contracts = perCol.map(function (legs, i) {
    return { call: legs.call ? "C" + i : null, put: legs.put ? "P" + i : null };
  });
  function leg(state, sym) {
    return { symbol: sym, state: state, ts_recv: state === "unavailable" ? null : RECV };
  }
  var stream = perCol.map(function (legs, i) {
    var states = [legs.call, legs.put].filter(Boolean);
    var cellState =
      states.length === 0
        ? "unavailable"
        : states.every(function (s) {
              return s === "live";
            })
          ? "live"
          : states.some(function (s) {
                return s === "live";
              })
            ? "partial"
            : states.some(function (s) {
                  return s === "stale";
                })
              ? "stale"
              : "unavailable";
    var received = states.some(function (s) {
      return s !== "unavailable";
    });
    var out = {
      state: cellState,
      tooltip:
        cellState === "live" ? null : CELL_WORDS[cellState] + (received ? " · " + RECV_CT : ""),
    };
    if (legs.call) out.call = leg(legs.call, "C" + i);
    if (legs.put) out.put = leg(legs.put, "P" + i);
    return out;
  });
  return Object.assign({}, SURFACE, {
    expirations: expirations,
    strikes: [strike],
    cells: [
      Object.assign(
        withGex(
          cut(CELL_K, perCol.length),
          perCol.map(function () {
            return 12345;
          }),
          perCol.map(function () {
            return "$12.35K";
          }),
        ),
        { contracts: contracts, stream: stream },
      ),
    ],
    view: view({ max_abs: { gex: 12345 } }),
  });
}
// price bars around the real price (the set holds no bars)
const BARS = {
  ticker: "AMZN",
  n: 8,
  bars: [-0.8, -0.5, -0.3, -0.6, -0.1, 0.1, -0.2, 0].map(function (d, i) {
    const c = REAL.price_row.LAST_PRICE + d;
    return {
      t: 1757000000 + i * 60,
      OPEN_PRICE: c - 0.1,
      HIGH_PRICE: c + 0.2,
      LOW_PRICE: c - 0.2,
      CLOSE_PRICE: c,
      VOLUME: 1000 + i,
    };
  }),
};
// the call at the price in the front expiry's chain, as Schwab sent it
const CALL_K = CHAIN.ladder.find((r) => r.strikePrice === K && r.call).call;

// The capture daemon's price socket, stood in for (tests/e2e/fixtures/price_socket.js).
const {
  mockPriceSocket,
  priceRow,
  served,
  panelFrame,
  chainAt,
  expiryLabel,
} = require("./fixtures/price_socket");
// The console's watchlist routes, stood in for (tests/e2e/fixtures/watchlist.js).
const { routeWatchlist } = require("./fixtures/watchlist");
// The page's requests, watched until its work runs out (tests/e2e/fixtures/settled.js).
const { watchRequests, holdClock } = require("./fixtures/settled");
const { decimals } = require("./fixtures/numbers");

// The panels the page's socket sends this test (a test sets its own before the page opens), and
// the program's side of that socket: `sock.changed(kind)` sends the kind's panels again, as the
// program does when they change; `sock.subscribes` is every subscribe the page sent.
let panels, sock;
// a price row the daemon serves once the feed is down (INDUCED), and the words the header's row
// puts beside every value computed from that price (one producer of the price's verdict)
const STOPPED_ROW = priceRow("SPY", 601.23, {
  feed_live: false,
  feed_label: "OFFLINE",
  outage: "Schwab's stock quotes feed down during RTH",
  TRADE_TIME_MILLIS_text: "14:00:01 CT",
  trade_age_text: "4s",
});
const STOPPED_MARK =
  " · OFFLINE: Schwab's stock quotes feed down during RTH · last trade 14:00:01 CT · 4s";
// the page's socket with these panels and the pushed price `rows`
async function socketWith(page, rows) {
  sock = await mockPriceSocket(page, rows, undefined, panels);
}
async function intercept(page) {
  // the console's answer to the contract the page names for the Flow panel
  await page.route("**/api/flow-contract", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ ok: true, contract: route.request().postDataJSON().contract }),
    }),
  );
  await routeWatchlist(page, ["SPY"]);
  panels = {
    terrain: terrainAt,
    strikes: STRIKES,
    surface: SURFACE,
    chain: chainAt(CHAIN),
    bars: BARS,
    tape: REAL.tape,
    levels: REAL.levels["1"],
  };
  sock = await pushExpiries(page, EXPIRIES, undefined, panels);
}

test.describe("Ed Console shell + gamma heatmap", () => {
  test.beforeEach(async ({ page }) => {
    await intercept(page);
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
    });
  });

  test("shell structure: rail has all five workspaces + 3-tier nav", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".navitem[data-ws]")).toHaveCount(5);
    for (const ws of ["trade-desk", "order-flow", "options", "liquidity", "portfolio"]) {
      await expect(page.locator(`.navitem[data-ws="${ws}"]`)).toHaveCount(1);
    }
    await expect(page.locator("#subnav .wtitle")).toContainText("OPTIONS");
    await expect(page.locator(".vtab", { hasText: "Heatmap" })).toBeVisible();
    // #6: canonical market session shown in the header, distinct from feed liveness. The session
    // is Schwab's /markets answer, which only the daemon asks for: with no daemon here, the
    // console holds no answer and the header says so.
    await expect(page.locator("#hSession")).toHaveText("UNKNOWN");
    await expect(page.locator("#hSession")).toHaveClass(/unknown/);
  });

  // induced: the real surface cut to one cell, the strike at the price in the front expiry,
  // holding `value` and its served `text` (the program's surface of a ticker)
  function oneCell(value, text, seq, tk) {
    return Object.assign({}, SURFACE, tk ? { ticker: tk } : {}, {
      strikes: [K],
      expirations: SURFACE.expirations.slice(0, 1),
      cells: [withGex(cut(CELL_K, 1), [value], [text])],
      surface_seq: seq,
    });
  }

  test("new levels reach the heatmap on the page's socket, with no read and no event of the page", async ({
    page,
  }) => {
    // Delivery, not rendering: the program sends the surface again when the levels change
    // (server._levels_changed), and the page asks for nothing
    panels.surface = oneCell(1000, "$1.00K", 1);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$1.00K");
    const asked = sock.subscribes.length;
    panels.surface = oneCell(2000, "$2.00K", 2);
    sock.changed("surface");
    await expect(cell).toHaveText("$2.00K", { timeout: 3000 });
    expect(sock.subscribes.length).toBe(asked);
  });

  test("a burst of pushes faster than the round trip converges the display live, not only once the pushes stop (2026-09-13 controlled reproduction)", async ({
    page,
  }) => {
    // the program's surface sent six times back to back: each frame is drawn as it lands, and
    // the last one stands. The mid-burst read below is a single instantaneous DOM snapshot
    // (`textContent()`, no auto-retry) taken while frames are still arriving: it tells "frozen
    // through the whole burst" from "kept converging".
    panels.surface = oneCell(1000, "$1.00K", 1);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$1.00K"); // the initial render
    let call = 1;
    for (let i = 0; i < 6; i++) {
      call += 1;
      panels.surface = oneCell(call * 1000, "$" + call + ".00K", call);
      sock.changed("surface");
      if (i === 2) {
        await expect(cell).not.toHaveText("$1.00K");
        const midBurstText = await cell.textContent();
        expect(
          midBurstText,
          "display must already be tracking updates mid-burst, not frozen at its starting value",
        ).not.toBe("$1.00K");
      }
    }
    await expect(cell).toHaveText("$" + call + ".00K"); // the last frame's served text stands
    const finalText = await cell.textContent();
    expect(finalText).toBe("$" + call + ".00K");
  });

  test("a surface still on its way for an abandoned ticker does not block the newly selected one, and is never drawn under it", async ({
    page,
  }) => {
    // the program's side: SPY's surface not sent until the test says; AAPL's at once on its
    // subscribe. SPY's, sent after the switch, is a frame of a ticker the page has left.
    let sendSpy = null;
    let program = null;
    await page.routeWebSocket(/\/ws$/, (ws) => {
      program = ws;
      ws.onMessage((m) => {
        const req = JSON.parse(String(m));
        if (req.op !== "subscribe") return;
        ws.send(JSON.stringify({ type: "symbols", symbols: req.symbols.map(served) }));
        if (!req.panels || !req.panels.surface) return;
        if (req.ticker === "SPY")
          sendSpy = () => ws.send(panelFrame("surface", "SPY", oneCell(1000, "$1.00K", 1, "SPY")));
        else ws.send(panelFrame("surface", req.ticker, oneCell(9000, "$9.00K", 1, req.ticker)));
      });
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect.poll(() => sendSpy !== null).toBe(true); // SPY's surface is asked, not yet sent
    await page.locator("#symInput").fill("AAPL");
    await page.locator("#symInput").press("Enter");
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$9.00K", { timeout: 3000 });
    sendSpy(); // SPY's, late
    // then a row of AAPL's price, drawn after it: once the row is on screen, SPY's late frame
    // was read, and the cell still holds AAPL's
    program.send(JSON.stringify({ type: "quotes", rows: [priceRow("AAPL", 271.34)] }));
    await expect(page.locator("#hPx")).toContainText("271.34");
    await expect(cell).toHaveText("$9.00K");
  });

  test("Strike Detail keeps following the workspace expiry filter after a selection, never reverting on refresh (2026-09-13, independent-review finding)", async ({
    page,
  }) => {
    // select under Sept 18, filter to Sept 25, then a new chain: the panel asked 18 -> 25 -> 25.
    // (a selected expiry comes from the list the socket sends on each subscribe: the real one)
    const E3 = EXPIRIES[2]; // 2026-11-18
    const asked = () => sock.subscribes[sock.subscribes.length - 1].panels["chain:detail"];
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(([k, e]) => window.EdShell.setStrike(k, e), [K, E2]);
    await expect.poll(asked).toEqual({ expirationDate: E2 });
    await expect(page.locator("#sdCtx")).toContainText(expiryLabel(E2));
    await page.evaluate((e) => window.EdShell.setExpiry(e), E3);
    await expect.poll(asked).toEqual({ expirationDate: E3 });
    await expect(page.locator("#sdCtx")).toContainText(expiryLabel(E3));
    const subscribes = sock.subscribes.length;
    sock.changed("chain"); // the program's next chain
    await expect(page.locator("#sdCtx")).toContainText(expiryLabel(E3));
    expect(sock.subscribes.length).toBe(subscribes);
    expect(asked()).toEqual({ expirationDate: E3 });
  });

  test("an unavailable heatmap surface is not resurrected by a later theme/expiry/scope event (2026-09-13, independent-review finding)", async ({
    page,
  }) => {
    // Independent-review finding (2026-09-13), REPRODUCED: _lastSurface used to survive an
    // unavailable render untouched, so a LATER presentation-only event (ed:theme here; also
    // ed:expiry/ed:scope) reused it as if still current -- repainting the stale AVAILABLE data.
    const requests = watchRequests(page);
    panels.surface = oneCell(1000, "$1.00K", 1);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$1.00K");

    panels.surface = {
      available: false,
      reason: "not currently active for this symbol",
      banner_said: "no live surface for this symbol",
      none_said: "Gamma surface unavailable",
    };
    sock.changed("surface");
    await expect(page.locator("#heatBody .placeholder .big")).toHaveText(
      "Gamma surface unavailable",
    );

    // a theme toggle must not repaint the old cell: one non-retrying DOM snapshot
    await page.evaluate(() => window.EdShell.setTheme("dark"));
    await requests.settled(); // the theme change's work, and any read it made, has run
    const html = await page.locator("#heatBody").innerHTML();
    expect(html).not.toContain("$1.00K");
    expect(html).toContain("Gamma surface unavailable");
  });

  // A panel the program could not produce says the program's words (live_ui `failed`). Induced
  // condition: the panel's producer raises. (The order-flow book's is in
  // console-order-flow-heatmap.spec.js.)
  const PANELS = [
    { name: "the tape", host: "#ofBody", kind: "tape" },
    {
      name: "the flow panel",
      host: "#flowBody",
      kind: "contract",
      sub: "flow",
      contract: CALL_K.symbol,
      badge: "#flowBody .fl-badge", // FAILED, the served word every screen says for it
    },
  ];
  for (const p of PANELS) {
    test(`${p.name}: a panel the program could not produce says the program's words`, async ({
      page,
    }) => {
      const words = "the program could not produce this panel: OSError: " + p.kind + " read failed";
      panels[p.kind] = { failed: words };
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page.locator("#hPx")).not.toHaveText("CHOOSE A SYMBOL");
      if (p.sub) await page.evaluate((sub) => window.EdShell.setSubview(sub), p.sub);
      if (p.contract) await page.evaluate((c) => window.EdShell.setContract(c), p.contract);
      await expect(page.locator(p.host)).toContainText(words);
      if (p.badge)
        await expect(page.locator(p.badge)).toHaveText(
          await page.evaluate(() => window.EdShell.pageWords.failed),
        );
    });
  }

  // A chain panel the program could not produce after a good one says the program's words and
  // leaves no as-of badge from the last chain. Induced condition: the chain producer raises
  // (live_ui `failed`) after a chain marked complete was drawn.
  const CHAINED = [
    { name: "Strike Detail", host: "#sdBody", badge: "#sdSrc" },
    { name: "the chain", host: "#chainBody", badge: "#chSrc", sub: "chain" },
    { name: "Specifications", host: "#stBody", sub: "structures" },
  ];
  for (const p of CHAINED) {
    test(`${p.name}: a chain the program could not produce after a good one says why and leaves no badge`, async ({
      page,
    }) => {
      const words = "the program could not produce this panel: RuntimeError: chain lock timed out";
      await page.goto("/", { waitUntil: "domcontentloaded" });
      if (p.sub) await page.evaluate((sub) => window.EdShell.setSubview(sub), p.sub);
      else await page.evaluate(([k, e]) => window.EdShell.setStrike(k, e), [K, E1]);
      if (p.badge) await expect(page.locator(p.badge)).not.toBeEmpty();
      else await expect(page.locator(p.host)).not.toHaveText("-");
      panels.chain = { failed: words };
      sock.changed("chain");
      await expect(page.locator(p.host)).toContainText(words);
      if (p.badge) await expect(page.locator(p.badge)).toBeEmpty();
    });
  }

  test("GEX by strike: a panel the program could not produce after a good one says why and leaves no badge", async ({
    page,
  }) => {
    const words = "the program could not produce this panel: RuntimeError: chain lock timed out";
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#gbsSrc")).not.toBeEmpty();
    panels.strikes = { failed: words };
    sock.changed("strikes");
    await expect(page.locator("#gbsBody")).toContainText(words);
    await expect(page.locator("#gbsSrc")).toBeEmpty();
    await expect(page.locator("#klFlip")).toHaveText("243.91"); // the other panels keep theirs
  });

  test("GEX by strike after a ticker switch: \"-\" until the new ticker's rows, the new ticker's window", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(STRIKES.today.length);
    panels.strikes = (key) => (key === "QQQ" ? undefined : STRIKES); // QQQ's not sent yet
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    await expect(page.locator("#gbsBody")).toHaveText("-");
    await expect(page.locator("#gbsSrc")).toBeEmpty();
    const asked = sock.subscribes[sock.subscribes.length - 1];
    expect(asked.ticker).toBe("QQQ");
    expect(asked.panels["strikes:gbs"]).toEqual({
      scope: "auto",
      centre: null,
      shift: 0,
      expirationDate: null,
    });
  });

  test("GEX by strike and the Chart's profile follow the expiry chosen, and a click keeps it", async ({
    page,
  }) => {
    // the server's own answers on AMZN's chain: All Expirations, and its second expiry chosen
    const ONE = REAL.strikes_second_expiry;
    panels.strikes = (key, params) =>
      params.expirationDate === ONE.expirationDate ? ONE : STRIKES;
    const asked = (name) =>
      sock.subscribes
        .map((s) => s.panels && s.panels[name])
        .filter(Boolean)
        .pop();
    const drawn = (rows) =>
      rows
        .slice()
        .reverse()
        .map((r) => (r.text == null ? "-" : r.text));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const gbs = page.locator("#gbsBody");
    await expect(gbs.locator(".gbs-v")).toHaveText(drawn(STRIKES.today));
    await page.locator("#expSel").selectOption(ONE.expirationDate);
    await expect.poll(() => asked("strikes:gbs").expirationDate).toBe(ONE.expirationDate);
    // that expiry's own rows, each its served net GEX, highest strike first
    await expect(gbs.locator(".gbs-v")).toHaveText(drawn(ONE.today));
    expect(drawn(ONE.today)).not.toEqual(drawn(STRIKES.today)); // one expiry is not every one
    await gbs.locator(".gbs-row").first().click();
    expect(await page.evaluate(() => window.EdShell.getState().selExpiry)).toBe(ONE.expirationDate);
    // the Chart's profile asks the same expiry and draws its rows
    await page.locator('.vtab[data-view="chart"]').click();
    await expect.poll(() => asked("strikes:chart").expirationDate).toBe(ONE.expirationDate);
    await expect
      .poll(() =>
        page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows),
      )
      .toBe(ONE.today.filter((r) => r.value != null).length);
    // All Expirations again: every expiry's rows
    await page.locator("#expSel").selectOption("");
    await expect.poll(() => asked("strikes:chart").expirationDate).toBeNull();
  });

  test("Key Levels: a panel the program could not produce after a stale one keeps none of its tooltip or colour", async ({
    page,
  }) => {
    // Induced condition: the first panel is marked stale with a reason (served status labels);
    // then the program's producer raises, and the socket sends its words (live_ui `failed`).
    const words = "the program could not produce this panel: RuntimeError: chain lock timed out";
    panels.terrain = Object.assign({}, TERRAIN, {
      levels_state: "STALE",
      levels_state_text: "STALE · " + TERRAIN.levels_time_ct,
      levels_stale_reason: "chain 12m old",
    });
    await socketWith(page, [priceRow("SPY", 601.23)]); // the pushed price
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klSrc")).toHaveAttribute("title", "chain 12m old");
    await expect(page.locator("#klSpot")).toHaveText("601.23");
    panels.terrain = { failed: words };
    sock.changed("terrain");
    await expect(page.locator("#klSrc")).toHaveText(words);
    await expect(page.locator("#klSrc")).toHaveAttribute("title", "");
    for (const id of ["#klSrc", "#klNet", "#klRegime"]) {
      expect(await page.locator(id).evaluate((el) => el.style.color), id).toBe("");
    }
    await expect(page.locator("#klBody")).toHaveClass(/recede/);
    await expect(page.locator("#klSpot")).toHaveText("601.23"); // the price row's, not terrain's
  });

  test("Key Levels: with no levels yet the rail says the program's own reason, its last chain error with it", async ({
    page,
  }) => {
    // INDUCED: the terrain panel before a chain has arrived, as push.terrain serves it: its
    // `error` names why, with the last chain error the program knows (here a made-up one)
    const notReady =
      "terrain_not_ready: no chain from the daemon yet for this ticker (last chain error: HTTP 502)";
    panels.terrain = Object.assign({}, TERRAIN, { error: notReady });
    await socketWith(page, [priceRow("SPY", 601.23)]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klSrc")).toHaveText(notReady);
    await expect(page.locator("#klCall")).toHaveText("-");
    await expect(page.locator("#klBody")).toHaveClass(/recede/);
  });

  test('Right Now says when the page cannot draw its answers, never "no console serving"', async ({
    page,
  }) => {
    // Induced condition: the per-strike answer (this file's STRIKES) without its `view`, so
    // drawing the migration section raises a TypeError after every endpoint has answered.
    panels.strikes = Object.assign({}, STRIKES, { view: undefined });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hPx")).not.toHaveText("CHOOSE A SYMBOL");
    const reported = page.waitForEvent("pageerror", (e) => /TypeError/.test(String(e)));
    await page.evaluate(() => {
      window.EdShell.setWorkspace("trade-desk");
      window.EdShell.setSubview("right-now");
    });
    await expect(page.locator("#tdBody")).toContainText(
      "the page could not draw the answer of Right Now",
    );
    await reported;
  });

  test("a surface the program could not produce says the program's words; the other panels keep theirs", async ({
    page,
  }) => {
    // Induced condition: the program's surface producer raised (live_ui `failed`), after a
    // surface it could produce was drawn.
    const words = "the program could not produce this panel: RuntimeError: chain lock timed out";
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    panels.surface = { failed: words };
    sock.changed("surface");
    await expect(page.locator("#heatBody")).toContainText(words);
    await expect(page.locator("#heatBody .hcell")).toHaveCount(0);
    await expect(page.locator("#klFlip")).toHaveText("243.91");
  });

  test("a surface the page fails to draw says so, and the error is reported", async ({ page }) => {
    // Induced condition: the program sends a surface that has no `view`, so drawing it raises a
    // TypeError after it arrived.
    panels.surface = { available: true, ticker: "SPY" };
    const reported = page.waitForEvent("pageerror", (e) => /TypeError/.test(String(e)));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody")).toContainText(
      "the page could not draw the answer of the surface",
    );
    await reported; // and the error itself is reported
    await expect(page.locator("#heatBody .hcell")).toHaveCount(0);
  });

  test("a ticker switched on another view leaves no old surface for a theme change to redraw", async ({
    page,
  }) => {
    // SPY's captured surface is drawn; AAPL's is never sent.
    panels.surface = (key) => (key === "SPY" ? allWindow() : undefined);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    await page.locator('#viewbar .vtab[data-view="chart"]').click();
    await page.evaluate(() => window.EdShell.setTicker("AAPL"));
    await page.evaluate(() => window.EdShell.setTheme("dark"));
    expect(await page.evaluate(() => window.EdShell.getState().selStrike)).toBeNull(); // no SPY strike chosen for AAPL
    await expect(page.locator("#heatBody .hcell")).toHaveCount(0);
  });

  test("a theme change while a new ticker's surface is on its way never redraws the old ticker's grid", async ({
    page,
  }) => {
    // SPY's captured surface is drawn; AAPL's is never sent.
    panels.surface = (key) => (key === "SPY" ? allWindow() : undefined);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    await page.locator("#symInput").fill("AAPL");
    await page.locator("#symInput").press("Enter");
    await page.evaluate(() => window.EdShell.setTheme("dark"));
    await expect(page.locator("#heatBody")).toHaveText("-");
    await expect(page.locator(".hcell")).toHaveCount(0); // none of SPY's cells under AAPL
  });

  test("each column streaming status is the served stream_by_expiry, never a page-side verdict", async ({
    page,
  }) => {
    // The server serves each column's state from its cells' stream states (server.py
    // _stream_state_of); the tooltip only picks the words.
    const surf = surfaceWithContracts(3, 3);
    const e = surf.expirations.map((x) => x.expirationDate);
    surf.front_expiry = e[0];
    surf.stream_by_expiry = { [e[0]]: "partial", [e[1]]: "pending", [e[2]]: "stale" };
    panels.surface = surf;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const col = page.locator(".heat thead th.hexp");
    await expect(col).toHaveCount(3);
    await expect(col.nth(0)).toHaveAttribute("title", "partly streaming");
    await expect(col.nth(1)).toHaveAttribute("title", "streaming requested");
    await expect(col.nth(2)).toHaveAttribute("title", "stopped streaming");
  });

  test("each scope reads its window from the server and draws the columns it serves", async ({
    page,
  }) => {
    // The server picks the window for the scope (server.py _surface_view;
    // tests/test_heatmap_window_v1.py); the page asks with the scope and draws what is served.
    const byScope = {
      auto: surfaceWithContracts(1, 3),
      wider: surfaceWithContracts(2, 3),
      all: surfaceWithContracts(16, 3),
    };
    const asked = [];
    panels.surface = (key, params) => {
      asked.push(params.scope);
      return byScope[params.scope];
    };
    await page.goto("/", { waitUntil: "domcontentloaded" });
    for (const scope of ["auto", "wider", "all"]) {
      await page.evaluate((s) => window.EdShell.setScope(s), scope);
      await expect.poll(() => asked[asked.length - 1]).toBe(scope);
      await expect(page.locator("#heatBody .heat thead .hexp")).toHaveCount(
        byScope[scope].expirations.length,
      );
    }
  });

  test("a levels push re-reads the scope on screen, never Auto", async ({ page }) => {
    // the program sends the surface again for the window the page last asked
    const asked = [];
    let value = 1000;
    panels.surface = (key, params) => {
      asked.push(params.scope);
      return Object.assign(oneCell(value, "$" + value / 1000 + ".00K", asked.length), {
        view: view({ scope: params.scope }),
      });
    };
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect.poll(() => asked[0]).toBe("auto");
    await page.locator("#scopeCtl .scbtn", { hasText: "Wider" }).click();
    await expect.poll(() => asked[asked.length - 1]).toBe("wider");
    const fromPush = asked.length;
    value = 2000; // the push's publication has a new value
    sock.changed("surface"); // after the scope switch
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$2.00K", { timeout: 5000 }); // the push's surface landed
    expect(asked.slice(fromPush)).toEqual(asked.slice(fromPush).map(() => "wider"));
    expect(asked.length).toBeGreaterThan(fromPush);
    expect(await page.evaluate(() => window.EdShell.getScope())).toBe("wider");
  });

  test("GEX-by-strike displays each row's own session volume, not just signed GEX$ (RC-UI-2 finding #5a)", async ({
    page,
  }) => {
    // each row's served volume (terrain_engine.StrikeRow's strike_volume and its text) reaches the DOM
    await page.goto("/", { waitUntil: "domcontentloaded" });
    // AMZN's real rows: 32,975 contracts traded at 270, 2,260 at 257.5
    const rowK = page.locator('.gbs-row[data-strike="' + K + '"]');
    await expect(rowK.locator(".gbs-vol")).toHaveText("32,975"); // served, every contract
    await expect(rowK).toHaveAttribute("data-volume", "32975");
    const rowLow = page.locator('.gbs-row[data-strike="257.5"]');
    await expect(rowLow.locator(".gbs-vol")).toHaveText("2,260");
  });

  test("Strike Detail redraws on the program's next chain, not just on a new strike selection", async ({
    page,
  }) => {
    // induced: the real chain with the volume of the call at the price changed, in its ladder row
    // (push.chain serves each contract once, there)
    // the server serves the volume as its text (numeric_contract.count_text)
    const withVol = (c, vol) =>
      c && c.symbol === CALL_K.symbol
        ? Object.assign({}, c, { TOTAL_VOLUME_text: vol.toLocaleString("en-US") })
        : c;
    const withCallVolume = (vol) =>
      Object.assign({}, CHAIN, {
        ladder: CHAIN.ladder.map((r) => Object.assign({}, r, { call: withVol(r.call, vol) })),
      });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator(CELL).click();
    await expect(page.locator("#sdCtx")).toContainText("270");
    const callVolCell = page.locator(".sd tbody tr").first().locator("td").nth(2); // Type, OI, Vol
    await expect(callVolCell).toHaveText("13,152"); // Schwab's totalVolume of that call
    const subscribes = sock.subscribes.length;
    panels.chain = chainAt(withCallVolume(999999));
    sock.changed("chain"); // the program prices the next chain
    await expect(callVolCell).toHaveText("999,999");
    expect(sock.subscribes.length).toBe(subscribes); // the page asked for nothing
  });

  // Structures draws each ladder row's contract fields as served on the row (push.chain._series),
  // a strike's second listing on its own row. INDUCED: AMZN lists one contract per strike and
  // side, so a second listing at the price's strike is added, with a settlement its call and put
  // differ on (served null) and its own last trading day.
  test("Specifications draws every ladder row with the contract fields served on it", async ({
    page,
  }) => {
    const i = CHAIN.ladder.findIndex((r) => r.strikePrice === K);
    const row = CHAIN.ladder[i];
    const second = Object.assign({}, row, {
      first: false,
      at_spot: false,
      series: Object.assign({}, row.series, {
        settlementType: null,
        last_trading_day_et: "2026-11-12",
      }),
    });
    const ladder = CHAIN.ladder.slice(0, i + 1).concat([second], CHAIN.ladder.slice(i + 1));
    panels.chain = chainAt(Object.assign({}, CHAIN, { ladder: ladder }));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => window.EdShell.setSubview("structures"));
    const rows = page.locator("#stBody tbody tr");
    await expect(rows).toHaveCount(ladder.length);
    // the chain's scope and the levels verdict served with it, as the Chain tab shows them
    await expect(page.locator("#stSrc .asof")).toHaveText(
      [
        "vendor · " + CHAIN.chain_scope.kind_text,
        CHAIN.levels_state,
        CHAIN.levels_time_ct,
        CHAIN.levels_age_text,
      ].join(" · "),
    );
    const s = row.series;
    const cells = [String(s.multiplier), s.settlementType, s.exerciseType, s.expirationType];
    await expect(rows.nth(i).locator("td")).toHaveText(
      [row.strikePrice_text].concat(cells, [s.last_trading_day_et, /PENNY/]),
    );
    await expect(rows.nth(i + 1).locator("td")).toHaveText([
      row.strikePrice_text,
      cells[0],
      "-",
      cells[2],
      cells[3],
      "2026-11-12",
      /PENNY/,
    ]);
    // the flags are the row's served nonStandard (false) and pennyPilot (true)
    expect([s.nonStandard, s.pennyPilot]).toEqual([false, true]);
    await expect(rows.nth(i).locator(".st-flag.on")).toHaveText(["PENNY"]);
    // one flag per Schwab field: nonStandard is NON-STD alone (operator 2026-11-20)
    await expect(rows.nth(i).locator(".st-flag")).toHaveText(["NON-STD", "PENNY"]);
  });

  test("Strike Detail's Net GEX$ is this expiry's value from the chain panel, never GEX-by-Strike's all-expiry total", async ({
    page,
  }) => {
    // One value, one producer (2026-09-27): the Net row sits beside ONE expiry's contracts, so it
    // shows that expiry's net GEX at the strike -- the heatmap's own cell, served in the same
    // chain panel. It used to read GEX-by-Strike's rows (every expiry summed).
    // AMZN's real answers: 270's net GEX in the front expiry is $51.74M (the chain panel's
    // net_gex_by_strike, the heatmap's own cell); every expiry summed it is $156.77M (the strikes
    // panel)
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator(CELL).click();
    await expect(page.locator("#sdCtx")).toContainText("270");
    await expect(page.locator("#sdBody .sd-net td").nth(4)).toHaveText("$51.74M"); // Net, OI, Vol, Gamma, GEX$
  });

  test("heatmap renders canonical cells verbatim (value == formatted payload; sign -> colour)", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cellPos = page.locator(CELL); // 270 in the front expiry: 51,735,223.55
    const cellNeg = page.locator(CELL_NEG); // 262.5 on 2026-11-20: -3,907,027.65
    // the served text, two decimals (operator 2026-11-16): 51,735,223.55 and -3,907,027.65
    await expect(cellPos).toHaveText("$51.74M");
    await expect(cellNeg).toHaveText("-$3.91M");
    // D: positive -> green-dominant fill, negative -> red-dominant fill (no inversion)
    const rgbOf = (s) => {
      const m = /rgb\((\d+),\s*(\d+),\s*(\d+)\)/.exec(s);
      return [+m[1], +m[2], +m[3]];
    };
    const bgPos = rgbOf(await cellPos.evaluate((el) => getComputedStyle(el).backgroundColor));
    const bgNeg = rgbOf(await cellNeg.evaluate((el) => getComputedStyle(el).backgroundColor));
    expect(bgPos[1]).toBeGreaterThan(bgPos[0]); // green channel dominant
    expect(bgNeg[0]).toBeGreaterThan(bgNeg[1]); // red channel dominant
    // the spot row is the 270 strike (nearest 269.425)
    await expect(page.locator("tr.spotrow .hstrike")).toHaveText("270");
    // The header never reads the word LIVE without per-cell confirmation: no contract of this
    // capture is streaming, and the server's coverage says so (0% STREAMING).
    await expect(page.locator(".heat-banner")).toHaveCount(0);
    await expect(page.locator("#heatScope")).toContainText(SURFACE.view.coverage.label);
    // #7: shade legend present — vertical magnitude legend at the heatmap's right edge
    await expect(page.locator(".heat-vlegend .bar")).toBeVisible();
    // C: nearest-expiry (front) column emphasised
    expect(await page.locator(".heat .hexp.col-front").count()).toBeGreaterThan(0);
    // A: clicking a heatmap cell syncs the selected strike across panels
    await page.locator(CELL).click();
    await expect(page.locator(".hcell.sel-strike")).toHaveCount(EXPIRIES.length); // every expiry's cell at 270
    await expect(page.locator('.gbs-row.gbs-sel[data-strike="' + K + '"]')).toHaveCount(1); // GEX-by-strike synced
    await expect(page.locator("#sdCtx")).toContainText("270"); // Strike Detail loaded
  });

  test("always-live heatmap mandate: a confirmed-live cell renders its numeric value with no snapshot flag", async ({
    page,
  }) => {
    panels.surface = surfaceWithStreamState([{ call: "live", put: "live" }]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$12.35K");
    await expect(cell).toHaveAttribute("data-cell-state", "live");
    await expect(cell).not.toHaveClass(/state-partial|state-stale|state-unavailable/);
  });

  test("always-live heatmap mandate: a stale cell (desired but not fresh) still shows its real value, honestly labelled as a snapshot -- never blanked", async ({
    page,
  }) => {
    // Operator directive (2026-09-15), FINAL: "Never blank valid data... keep the latest
    // valid timestamped GEX displayed when a contract is not actively updating."
    panels.surface = surfaceWithStreamState([{ call: "stale", put: "stale" }]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$12.35K");
    await expect(cell).toHaveAttribute("data-cell-state", "stale");
    await expect(cell).toHaveAttribute("data-gex", "12345");
    await expect(cell).toHaveClass(/state-stale/);
    await expect(cell).toHaveAttribute("title", "this cell has stopped streaming · " + RECV_CT);
    // never mislabelled as live
    const cls = await cell.getAttribute("class");
    expect(cls).not.toMatch(/state-live/);
  });

  test("always-live heatmap mandate: an unavailable/not-yet-confirmed cell still shows its real value, honestly labelled, never dashed", async ({
    page,
  }) => {
    panels.surface = surfaceWithStreamState([{ call: "unavailable", put: "unavailable" }]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$12.35K");
    await expect(cell).toHaveAttribute("data-cell-state", "unavailable");
    await expect(cell).toHaveAttribute("title", "not streaming");
  });

  test('a cell with no value draws "-", whatever its stream state', async ({ page }) => {
    const surf = surfaceWithStreamState([{ call: "live", put: "live" }]);
    surf.cells[0].gex = [null];
    panels.surface = surf;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("-");
    await expect(cell).toHaveAttribute("data-cell-state", "live"); // stream state is beside the value
  });

  test("always-live heatmap mandate: a partial cell (one leg live, one not) shows the same value as fully live, visibly flagged distinct from fully live", async ({
    page,
  }) => {
    panels.surface = surfaceWithStreamState([{ call: "live", put: "unavailable" }]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$12.35K"); // ONE FAUCET: the already-computed value is not re-derived
    await expect(cell).toHaveAttribute("data-cell-state", "partial");
    await expect(cell).toHaveClass(/state-partial/);
    await expect(cell).toHaveAttribute("title", "one side of this cell is streaming · " + RECV_CT);
  });

  test("always-live heatmap mandate NEGATIVE CONTROL: a live cell that goes stale on the next refresh keeps its value but is relabelled from live to snapshot -- never silently kept as live", async ({
    page,
  }) => {
    // Proves the label reacts to a real state TRANSITION (the stream being lost), not merely
    // to a hand-picked static fixture -- the operator's own required negative control ("never
    // mislabel snapshot data as live"), proven here at the frontend/render layer against a
    // controlled state transition. The live-vendor equivalent (a REAL Schwab stream actually
    // going quiet mid-session) is proven separately by the RTH live-vendor proof tooling,
    // which this test cannot reach.
    // surface_seq must advance between fetches (RC-UI-2 finding #1, this file's own earlier
    // test): renderSurface() skips its table rebuild when the revision key -- built from
    // REST-only fields PLUS surface_seq specifically so a stream-only change is still
    // detected -- is unchanged. Omitting it here would test the fast-path skip, not the gate.
    let live = true,
      seq = 1;
    panels.surface = () =>
      Object.assign(
        surfaceWithStreamState([{ call: live ? "live" : "stale", put: live ? "live" : "stale" }]),
        { surface_seq: seq },
      );
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText("$12.35K");
    await expect(cell).toHaveAttribute("data-cell-state", "live");

    live = false;
    seq = 2; // the stream goes quiet -- no reload, no navigation, just the next push
    sock.changed("surface");
    await expect(cell).toHaveAttribute("data-cell-state", "stale");
    await expect(cell).toHaveText("$12.35K"); // the same valid value -- never blanked
    await expect(cell).toHaveAttribute("title", "this cell has stopped streaming · " + RECV_CT); // relabelled, not kept as live
  });

  test("a surface that is not live is shown as absent -- never as a reference", async ({
    page,
  }) => {
    // Operator rule 2026-09-23 (no fallbacks): the server no longer serves a banked morning chain
    // in place of the live surface; the heatmap says it is unavailable and why.
    panels.surface = {
      ticker: "SPY",
      available: false,
      warming: false,
      requested: true,
      reason: "no live gamma surface for this ticker yet",
      banner_said: "LIVE SURFACE REQUESTED · no live surface for this symbol",
      none_said: "Gamma surface unavailable",
    };
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody .placeholder .big")).toContainText(
      "Gamma surface unavailable",
    );
    await expect(page.locator("#heatBody")).not.toContainText("REFERENCE");
    await expect(page.locator("#heatBody")).not.toContainText("banked");
  });

  test("persists workspace/view across reload (D: UI state, not market truth)", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.navitem[data-ws="portfolio"]').click();
    await expect(page.locator('[data-ws-pane="portfolio"]')).toBeVisible();
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator('[data-ws-pane="portfolio"]')).toBeVisible(); // restored from localStorage
    await expect(page.locator("#subnav .wtitle")).toContainText("PORTFOLIO / RISK");
  });

  test("Key Levels says the regime in the served words, each regime", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    // AMZN's real levels: net GEX at the price is positive
    await expect(page.locator("#klRegime")).toHaveText("Positive gamma");
    // INDUCED: those levels with each other regime the server serves and the words it serves
    // with it (calc.terrain_read.REGIME_TEXT), then a regime and words the page has never held:
    // Key Levels draws the served words and picks none
    for (const [regime, words] of [
      ["NEGATIVE_GAMMA", "Negative gamma"],
      ["UNAVAILABLE", "unavailable"],
      ["A_REGIME_ONLY_THE_SERVER_KNOWS", "as only the server says"],
    ]) {
      panels.terrain = Object.assign({}, TERRAIN, { regime: regime, regime_text: words });
      sock.changed("terrain");
      await expect(page.locator("#klRegime")).toHaveText(words);
    }
  });

  test("a move of the largest total gamma strike shows a toast at the bottom left, with a chime", async ({
    page,
  }) => {
    // AMZN's real levels, the program's first publication: no move is served with them
    expect(TERRAIN.total_gamma_change).toBeNull();
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klAbs")).toHaveText(TERRAIN.absolute_gamma_strike_text);
    await expect(page.locator("#edToast")).toHaveCount(0);
    // INDUCED: the move the program serves when AMZN's next day is published (the 0DTE column's
    // 265 → 270 between its 2026-11-11 and 2026-11-12 captures), as push.terrain words it
    const move = {
      id: "1794497958.2236 Gamma Total · 0DTE 265.00 → 270.00",
      said: "SPY · Gamma Total · 0DTE 265.00 → 270.00 · 09:39:18 CT",
    };
    panels.terrain = Object.assign({}, TERRAIN, { total_gamma_change: move });
    sock.changed("terrain");
    // the page's ticker is SPY, and the stand-in socket sends each panel as that ticker's
    const toast = page.locator("#edToast");
    await expect(toast).toHaveText("SPY · Gamma Total · 0DTE 265.00 → 270.00 · 09:39:18 CT×");
    await expect(toast).toHaveAttribute("role", "status");
    const box = await toast.boundingBox();
    const view = page.viewportSize();
    expect(box && view && [box.x, view.height - (box.y + box.height)]).toEqual([16, 16]);
    // no click or key yet: a browser lets a page make no sound before one, so no chime
    expect(await page.evaluate(() => window.EdToast.state())).toEqual({
      shown: 1,
      chimed: 0,
      text: move.said,
    });
    // the same move sent again with the levels repriced (INDUCED: the regime turned) is not
    // announced again; the regime drawn shows the frame was taken
    panels.terrain = Object.assign({}, TERRAIN, {
      total_gamma_change: move,
      regime: "NEGATIVE_GAMMA",
      regime_text: "Negative gamma",
    });
    sock.changed("terrain");
    await expect(page.locator("#klRegime")).toHaveText("Negative gamma");
    expect((await page.evaluate(() => window.EdToast.state())).shown).toBe(1);
    // the close button takes it away
    await toast.locator(".ed-toast-x").click();
    await expect(toast).toHaveCount(0);
    // after that click the page may sound: the next move shows and chimes (INDUCED: the regular
    // column one strike higher)
    const next = {
      id: "1794498000.5 Gamma Total · Regular 270.00 → 275.00",
      said: "SPY · Gamma Total · Regular 270.00 → 275.00 · 09:40:00 CT",
    };
    panels.terrain = Object.assign({}, TERRAIN, { total_gamma_change: next });
    sock.changed("terrain");
    await expect(toast).toContainText(next.said);
    await expect
      .poll(() => page.evaluate(() => window.EdToast.state()))
      .toEqual({
        shown: 2,
        chimed: 1,
        text: next.said,
      });
  });

  test("key levels rail reflects the terrain panel", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klFlip")).toHaveText("243.91");
    // AMZN's real levels: flip 243.9141, both walls at 270, net GEX at the price 937,341,251
    await expect(page.locator("#klCall")).toHaveText("270.00");
    await expect(page.locator("#klPut")).toHaveText("270.00");
    await expect(page.locator("#klNet")).toHaveText("$937.34M"); // served, two decimals
    await expect(page.locator("#klRegime")).toContainText("Positive gamma"); // net GEX at the price > 0
    // the price levels are the levels panel's own rows (AMZN's real set): the prior day's high,
    // low and close, and VWAP; no one-day move or its ±1σ band (operator 2026-11-20)
    await expect(page.locator(".kl-row", { hasText: "σ move" })).toHaveCount(0);
    await expect(page.locator("#klEmUp")).toHaveCount(0);
    await expect(page.locator("#klEmDn")).toHaveCount(0);
    await expect(page.locator("#klPdh")).toHaveText("274.87");
    await expect(page.locator("#klPdl")).toHaveText("265.62");
    await expect(page.locator("#klPdc")).toHaveText("266.17");
    await expect(page.locator("#klVwap")).toHaveText("271.02");
    // the expected move (operator 2026-12-15) reads the stream's closes of the straddle, and the
    // captured day holds no stream of options: the panel sends neither row, so both read '-'
    await expect(page.locator("#klEmHigh")).toHaveText("-");
    await expect(page.locator("#klEmLow")).toHaveText("-");
    // INDUCED (no captured day streams the straddle's closes yet): the two rows as the levels
    // panel serves them, each drawn at its served price with its served label on hover
    const em = (id, price, label) => ({
      ...REAL.levels["1"].levels[0],
      id,
      label,
      price_text: price,
    });
    const high = em("EM_HIGH", "272.14", "Expected move high, ± 5.97: the 11/13/2026 265 straddle");
    panels.levels = Object.assign({}, REAL.levels["1"], {
      levels: REAL.levels["1"].levels.concat([high, em("EM_LOW", "260.20", "Expected move low")]),
    });
    sock.changed("levels");
    await expect(page.locator("#klEmHigh")).toHaveText("272.14");
    await expect(page.locator("#klEmLow")).toHaveText("260.20");
    await expect(page.locator("#klEmHigh")).toHaveAttribute("title", high.label);
    // a level the panel does not send reads '-': induced, the same rows without VWAP
    panels.levels = Object.assign({}, REAL.levels["1"], {
      levels: REAL.levels["1"].levels.filter((r) => r.id !== "VWAP"),
    });
    sock.changed("levels");
    await expect(page.locator("#klVwap")).toHaveText("-");
    await expect(page.locator("#klPdh")).toHaveText("274.87");
    // a label with no served number is not on the rail
    await expect(page.locator("#klBody")).not.toContainText("NOT PROVEN");
    await expect(page.locator("#klAbs0")).toHaveCount(0);
    // PCR: with no expiry selected, the whole book's put/call OI ratio as served (pcr_all), its
    // scope disclosed -- the page no longer picks an expiry itself
    await expect(page.locator("#klPcr")).toHaveText("0.78"); // pcr_all 0.7843
    await expect(page.locator("#klPcrScope")).toContainText("OI");
    await expect(page.locator("#klPcrScope")).toContainText("all exp");
    // and the put/call VOLUME ratio (today's trading) on its own row, same scope
    await expect(page.locator("#klPcrVol")).toHaveText("0.30"); // pcr_volume_all 0.2952
    await expect(page.locator("#klPcrVolScope")).toContainText("volume");
  });

  test("Key Levels' reference levels stand with the time and age of the snapshot they are read from", async ({
    page,
  }) => {
    // AMZN's levels panel during its session, as the route served it: beside the section's
    // title, the price-level snapshot's time and age
    const snap = REAL.levels["1"];
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const asof = page.locator("#klPriceSrc .asof");
    await expect(page.locator("#klPdh")).toHaveText("274.87");
    await expect(asof).toHaveText(snap.snapshot_time_ct + " · " + snap.snapshot_age_text);
    // INDUCED: the same levels ten minutes on with no bar since (the keys that read differently,
    // held to the route by tests/test_e2e_panels_two_day_v1.py): the last values stand with the
    // snapshot's time, its age ten minutes more
    const later = Object.assign({}, snap, REAL.later.levels);
    expect(later.snapshot_age_text).not.toBe(snap.snapshot_age_text);
    panels.levels = later;
    sock.changed("levels");
    await expect(asof).toHaveText(later.snapshot_time_ct + " · " + later.snapshot_age_text);
    await expect(page.locator("#klPdh")).toHaveText("274.87");
    // a ticker switch leaves nothing of the last ticker: its prices and their time
    panels.levels = (key) => (key === "QQQ" ? undefined : snap); // QQQ's not sent yet
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    await expect(page.locator("#klPdh")).toHaveText("-");
    await expect(asof).toHaveCount(0);
  });

  test("a level built from a price that has stopped stays, and the rail says OFFLINE", async ({
    page,
  }) => {
    // the levels LIVE; the price they are from stopped: the price row's own verdict (one
    // producer) beside the levels' own
    await socketWith(page, [STOPPED_ROW]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klCall")).toHaveText("270.00");
    // every as-of mark's order (operator 2026-12-01): the state word, its time, its age
    await expect(page.locator("#klSrc")).toHaveText(
      "LIVE · " + TERRAIN.levels_time_ct + " · " + TERRAIN.levels_age_text + STOPPED_MARK,
    );
    await expect(page.locator("#klSrc")).toHaveAttribute("title", "");
    await expect(page.locator("#hFeed")).toHaveText("OFFLINE");
    await expect(page.locator("#klBody")).not.toHaveClass(/recede/);
  });

  test("key levels rail keeps the chain time when the price has stopped", async ({ page }) => {
    const CHAIN_TIME = "Fri 09/25 06:59 PM CT";
    panels.terrain = Object.assign({}, TERRAIN, {
      levels_age_text: "4s",
      levels_time_ct: CHAIN_TIME,
      levels_state_text: "LIVE · " + CHAIN_TIME,
    });
    await socketWith(page, [STOPPED_ROW]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klCall")).toHaveText("270.00");
    await expect(page.locator("#klSrc")).toHaveText(
      "LIVE · " + CHAIN_TIME + " · 4s" + STOPPED_MARK,
    );
    await expect(page.locator("#klSrc")).toHaveAttribute("title", "");
  });

  test("key levels rail after its own option close reads CLOSE with the close values' time and age (the route's own answer)", async ({
    page,
  }) => {
    // the terrain panel for SPY's 2026-10-22 close publication, read at 18:00 ET (tests/test_level_crosses_wire.py)
    const CLOSED = require(
      path.join(__dirname, "..", "fixtures", "real_spy_terrain_at_a_stopped_price_2026_10_22.json"),
    );
    panels.terrain = CLOSED;
    await socketWith(page, [priceRow("SPY", 773.13)]); // the price row live: no mark beside them
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klSrc")).toHaveText(
      "CLOSE · " + CLOSED.levels_time_ct + " · " + CLOSED.levels_age_text,
    );
    await expect(page.locator("#klSrc")).not.toContainText("live");
  });

  test("PCR: the selected expiry re-scopes the ratio; an expiry the chain has no ratio for shows none", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    // AMZN's real ratios: 0.7843 for every expiry, 0.4541 on 2026-11-16, 0.7317 on 2026-11-13
    await expect(page.locator("#klPcr")).toHaveText("0.78");
    await expect(page.locator("#klPcrScope")).toContainText("all exp");
    await page.locator("#expSel").selectOption(E2);
    await expect(page.locator("#klPcr")).toHaveText("0.45");
    await expect(page.locator("#klPcrScope")).toContainText(expiryLabel(E2));
    await page.locator("#expSel").selectOption(E1);
    await expect(page.locator("#klPcr")).toHaveText("0.73");
  });

  test("PCR: a ticker whose terrain carries no ratio paints none, never a number", async ({
    page,
  }) => {
    panels.terrain = Object.assign({}, TERRAIN, {
      pcr_by_expiry: {},
      pcr_all: null,
      pcr_text: null,
      pcr_volume_text: null,
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klFlip")).toHaveText("243.91");
    await expect(page.locator("#klPcr")).toHaveText("-");
  });

  // AMZN's real All window, 88 strikes x 24 expirations, as the server sends it (its first expiry
  // marked expired): every cell is drawn at a legible size, the grid scrolls rather than
  // shrinks, and the expired column is labelled.
  test("REAL-DATA: the 88x24 All window is drawn whole, legible, EXPIRED labelled; the page asks for the columns it fits", async ({
    page,
  }) => {
    const stamped = allWindow();
    expect(stamped.strikes.length).toBe(88);
    expect(stamped.expirations.length).toBe(24);
    const asked = [];
    panels.surface = (key, params) => {
      asked.push(params);
      return stamped;
    };
    await page.setViewportSize({ width: 1672, height: 941 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const rows = page.locator("#heatBody .heat tbody tr");
    const cols = page.locator("#heatBody .heat thead .hexp");
    await expect(rows).toHaveCount(88);
    const fits = asked[0].cols;
    expect(fits).toBeGreaterThanOrEqual(3);
    expect(fits).toBeLessThanOrEqual(11);
    // highest strike at the top, the price row marked
    await expect(rows.first().locator(".hstrike")).toHaveText(
      String(stamped.strikes[stamped.strikes.length - 1]),
    );
    await expect(page.locator("#heatBody tr.spotrow .hstrike")).toHaveText("270");
    const cellFont = await page
      .locator("#heatBody .hcell")
      .first()
      .evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
    expect(cellFont).toBeGreaterThanOrEqual(13);
    await expect(page.locator("#heatBody")).not.toContainText("REFERENCE"); // no reference surface exists
    await expect(cols).toHaveCount(24);
    await expect(page.locator("#heatBody .heat thead .hexp.expired")).toHaveCount(1);
    await expect(page.locator("#heatBody .heat thead .hexp.expired .dte")).toHaveText("EXPIRED");
    await expect(page.locator("#heatBody .heat thead .hexp.expired")).toHaveAttribute(
      "title",
      EXPIRED_SAID,
    );
    await expect(page.locator("#heatBody .heat thead .hexp.expired .d")).toHaveText(EXPIRY_TEXT);
    // every other head names its expiry with its year, as served: AMZN lists three Decembers
    // (2026, 2027, 2028), which month and day alone would not tell apart
    const heads = REAL.surface_all.expirations.slice(1);
    expect(heads.map((e) => e.expirationDate_text)).toEqual(
      heads.map((e) => expiryLabel(e.expirationDate)),
    );
    await expect(page.locator("#heatBody .heat thead .hexp:not(.expired) .d")).toHaveText(
      heads.map((e) => expiryLabel(e.expirationDate)),
    );
    expect(await page.locator("#heatBody .hcell").count()).toBe(88 * 24); // no data loss
    const allRowH = await rows.first().evaluate((el) => el.getBoundingClientRect().height);
    expect(allRowH).toBeGreaterThanOrEqual(30); // never shrunk to fit
    // columns are never crushed either: every expiration column keeps a legible width and the grid
    // scrolls horizontally past the panel instead of compressing (MEASURED live 216x34 overprinted)
    const colWidths = await cols.evaluateAll((els) =>
      els.map((el) => el.getBoundingClientRect().width),
    );
    expect(Math.min(...colWidths)).toBeGreaterThanOrEqual(80);
    const scrolls = await page
      .locator("#heatBody .heat-wrap")
      .evaluate((el) => el.scrollHeight > el.clientHeight + 40);
    expect(scrolls).toBe(true);
    const scrollsX = await page
      .locator("#heatBody .heat-wrap")
      .evaluate((el) => el.scrollWidth > el.clientWidth + 40);
    expect(scrollsX).toBe(true);
    await page.screenshot({ path: "test-results/gamma-real-88x24-all.png", fullPage: false });
  });

  // INDUCED: AMZN's All window with one column's day count unsent (Schwab's daysToExpiration
  // absent): each column shows the day count it is served, and the unsent one "-", never blank
  test("each column shows its served day count, and one Schwab did not send '-'", async ({
    page,
  }) => {
    const stamped = allWindow();
    const unsent = stamped.expirations.findIndex((e) => !e.expired);
    stamped.expirations[unsent] = Object.assign({}, stamped.expirations[unsent], {
      daysToExpiration: null,
      daysToExpiration_text: null,
    });
    panels.surface = () => stamped;
    await page.setViewportSize({ width: 1672, height: 941 });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const days = page.locator("#heatBody .heat thead .hexp .dte");
    await expect(days.first()).toBeVisible();
    const shown = await days.allTextContents();
    expect(shown).toEqual(
      stamped.expirations
        .slice(0, shown.length)
        .map((e) => (e.daysToExpiration_text === null ? "-" : e.daysToExpiration_text)),
    );
    expect(shown[unsent]).toBe("-");
  });

  test("workspace switching + editable watchlist foundation", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.navitem[data-ws="portfolio"]').click();
    await expect(page.locator('[data-ws-pane="portfolio"]')).toBeVisible();
    await expect(page.locator("#subnav .wtitle")).toContainText("PORTFOLIO / RISK");
    // add a symbol via the shell API (the console's watchlist route: the daemon keeps the list)
    await page.evaluate(() => window.EdShell.addSymbol("AMD"));
    await expect(page.locator(".wl-row .wl-sym", { hasText: "AMD" })).toHaveCount(1);
  });

  test("chart view: Price + GEX Profile and Bubbles render from canonical inputs", async ({
    page,
  }) => {
    // The chart's spot is the header's price row (audit of #280 removed the terrain's copy,
    // a second producer): the daemon's price socket delivers it.
    // induced: the real levels with the flip moved from 243.91 into the chart's price range (the
    // profile's strikes, 257.5 to 282.5; the chart draws only the levels inside it), far enough
    // from the walls at 270 that it keeps its own label
    panels.terrain = Object.assign({}, TERRAIN, { gamma_flip: 262.5, gamma_flip_text: "262.50" });
    await socketWith(page, [priceRow("SPY", 269.43, { TRADE_TIME_MILLIS_text: "14:00:01 CT" })]);
    await holdClock(page); // the page's timers run when the test moves its time
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#view-chart")).toHaveClass(/on/);
    await expect.poll(() => page.evaluate(() => window.EdShell.getState().key)).toBe("SPY");
    // the chart's frames drawn (its paints wait on the next animation frame); 1 s is under the
    // push's 3 s silence
    await page.clock.runFor(1000);
    // profile mode (default), on the shared chart: the bars, the signed profile, the flip level
    // line and the live price line
    const cs = async () =>
      (await page.evaluate(() => window.EdGammaChart.state())) || { profile: {}, levels: [] };
    await expect(page.locator("#chartBody .gchart-plot canvas").first()).toBeVisible();
    await expect.poll(async () => (await cs()).bars).toBeGreaterThan(0);
    await expect.poll(async () => (await cs()).profile.rows).toBeGreaterThan(0);
    await expect.poll(async () => (await cs()).profile.style).toBe("bars");
    await expect.poll(async () => (await cs()).livePrice).toBe(269.43);
    // the price, its time and age as every surface of it says them (EdShell.paintLivePrice)
    await expect(page.locator("#chartBody .gchart-head")).toContainText("spot 269.43");
    await expect(page.locator("#chartBody .gchart-head")).toContainText(
      "spot 269.43 · last trade 14:00:01 CT · 1s",
    );
    await expect
      .poll(async () => (await cs()).liveTitle)
      .toBe("LAST · last trade 14:00:01 CT · 1s");
    // the push stops: both say OFFLINE, the time with no age
    await page.clock.runFor(3500);
    await expect(page.locator("#hFeed")).toHaveText("OFFLINE");
    await expect(page.locator("#chartBody .gchart-head")).toContainText(
      "spot 269.43 · OFFLINE · last trade 14:00:01 CT",
    );
    await expect
      .poll(async () => (await cs()).liveTitle)
      .toBe("LAST · OFFLINE · last trade 14:00:01 CT");
    await expect.poll(async () => (await cs()).levels).toContain("Gamma Flip");
    await page.setViewportSize({ width: 2560, height: 1440 });
    await page.screenshot({
      path: require("path").join("test-results", "console-gamma-chart-2560x1440.png"),
    });
    // bubbles: one per strike
    await page.locator('.cmode[data-cmode="bubbles"]').click();
    await expect.poll(async () => (await cs()).profile.style).toBe("bubbles");
    await expect(page.locator('#chartModes .cmode[data-cmode="bubbles"]')).toHaveClass(/on/);
  });

  // a chart mode chosen before the bars' panel has arrived draws what is held and throws nothing:
  // a panel not sent yet draws nothing (ed-gamma-chart.js render)
  test("chart view: a mode chosen before the bars arrive throws nothing, and the mode is taken", async ({
    page,
  }) => {
    const errs = [];
    page.on("pageerror", (e) => errs.push(e.message));
    panels.bars = () => undefined; // INDUCED: the bars' panel not answered yet
    await socketWith(page, [priceRow("SPY", 269.43, { TRADE_TIME_MILLIS_text: "14:00:01 CT" })]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#view-chart")).toHaveClass(/on/);
    await page.locator('.cmode[data-cmode="bubbles"]').click();
    await expect(page.locator('#chartModes .cmode[data-cmode="bubbles"]')).toHaveClass(/on/);
    await page.locator('.cmode[data-cmode="profile"]').click();
    await expect(page.locator('#chartModes .cmode[data-cmode="profile"]')).toHaveClass(/on/);
    expect(errs).toEqual([]);
  });

  test("header never paints a quote from a poll: no push -> -, not a fallback", async ({
    page,
  }) => {
    // the price and the session label come only from the program's push
    await page.routeWebSocket(/\/ws$/, (ws) => ws.close()); // the daemon is down
    await holdClock(page); // the page's timers run when the test moves its time
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hPx")).toHaveText("-");
    await expect(page.locator("#hFeed")).toHaveText(/WAITING|OFFLINE/);
    await page.clock.runFor(3500); // past the 3 s silence limit and every reconnect due in it
    await expect(page.locator("#hPx")).toHaveText("-");
    // the push is down, so no session was received: "-", and why
    await expect(page.locator("#hSession")).toHaveText("-");
    await expect(page.locator("#hSession")).toHaveAttribute(
      "title",
      "session unknown: the console push is down",
    );
  });

  test("header paints the daemon price row the moment it arrives", async ({ page }) => {
    // Stage 1 of the live-UI architecture: the capture daemon pushes the finished row
    // (live_price_rows.price_row) straight to the page; the console is not in the path.
    await socketWith(page, [
      priceRow("SPY", 601.23, {
        BID_PRICE: 601.2,
        ASK_PRICE: 601.25,
        BID_PRICE_text: "601.20",
        ASK_PRICE_text: "601.25",
        REGULAR_MARKET_CHANGE_PERCENT: 0.4,
        NET_CHANGE_PERCENT: 0.5,
        REGULAR_MARKET_CHANGE_PERCENT_text: "+0.40%",
        NET_CHANGE_PERCENT_text: "+0.50%",
      }),
    ]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hPx")).toHaveText("601.23");
    await expect(page.locator("#hFeed")).toContainText("LIVE");
    await expect(page.locator("#hBidAsk")).toHaveText("601.20 × 601.25");
    // Schwab's two change percents, each beside its own label
    await expect(page.locator(".hpair.chgs .k")).toHaveText(["Reg", "Net"]);
    await expect(page.locator("#hChgReg")).toHaveText("+0.40%");
    await expect(page.locator("#hChg")).toHaveText("+0.50%");
  });

  test("a day's change Schwab has not sent reads absent, the extended one live", async ({
    page,
  }) => {
    await socketWith(page, [
      priceRow("SPY", 601.23, {
        REGULAR_MARKET_CHANGE_PERCENT: null,
        NET_CHANGE_PERCENT: -0.495313,
        REGULAR_MARKET_CHANGE_PERCENT_text: null,
        NET_CHANGE_PERCENT_text: "-0.50%",
      }),
    ]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hChg")).toHaveText("-0.50%");
    await expect(page.locator("#hChgReg")).toHaveText("-");
  });

  test("a price that stops arriving stays, and the chip says OFFLINE", async ({ page }) => {
    await socketWith(page, [
      priceRow("SPY", 601.23, {
        TRADE_TIME_MILLIS_text: "14:00:01 CT",
        trade_age_text: "4s",
        QUOTE_TIME_MILLIS_text: "14:00:02 CT",
      }),
    ]);
    await holdClock(page); // the silence watch fires only when the test moves the page's time
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hPx")).toHaveText("601.23");
    await expect(page.locator("#hAge")).toHaveText("14:00:01 CT · 4s"); // under its Last trade label
    await expect(page.locator("#hBidAsk")).toHaveAttribute("title", "quote 14:00:02 CT");
    await expect(page.locator("#klSpot")).toHaveText("601.23");
    await expect(page.locator("#klSpot")).toHaveAttribute("title", "last trade 14:00:01 CT · 4s");
    await page.clock.runFor(3500); // past the push's 3 s silence: the socket sends nothing more
    await expect(page.locator("#hFeed")).toHaveText("OFFLINE");
    await expect(page.locator("#hPx")).toHaveText("601.23");
    await expect(page.locator("#hAge")).toHaveText("14:00:01 CT"); // the 4s age is not the age now
    await expect(page.locator("#klSpot")).toHaveText("601.23");
    await expect(page.locator("#klSpot")).toHaveAttribute(
      "title",
      "OFFLINE · last trade 14:00:01 CT",
    );
    expect(await page.locator("#klSpot").evaluate((el) => el.style.color)).toBe(
      "var(--ed-stale-ink)",
    );
  });

  test("a price whose market is not trading reads NOT LIVE in the header and on Key Levels' Spot", async ({
    page,
  }) => {
    await socketWith(page, [
      priceRow("SPY", 601.23, {
        TRADE_TIME_MILLIS_text: "14:00:01 CT",
        trade_age_text: "4s",
        feed_live: false,
        feed_label: "NOT LIVE",
        outage: "outside Schwab's market hours",
      }),
    ]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hFeed")).toHaveText("NOT LIVE");
    await expect(page.locator("#klSpot")).toHaveText("601.23");
    await expect(page.locator("#klSpot")).toHaveAttribute(
      "title",
      "NOT LIVE: outside Schwab's market hours · last trade 14:00:01 CT · 4s",
    );
  });

  test("a ticker switch clears the last ticker's price from the header and Key Levels' Spot", async ({
    page,
  }) => {
    await socketWith(page, [priceRow("SPY", 601.23)]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klSpot")).toHaveText("601.23");
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    await expect(page.locator("#hPx")).toHaveText("-");
    await expect(page.locator("#klSpot")).toHaveText("-");
    await expect(page.locator("#hFeed")).toHaveText("WAITING");
  });

  test("a watchlist symbol paints from its own row on the same socket", async ({ page }) => {
    await socketWith(page, [
      priceRow("SPY", 601.23),
      priceRow("AMD", 150.5, {
        REGULAR_MARKET_CHANGE_PERCENT: -1.25,
        REGULAR_MARKET_CHANGE_PERCENT_text: "-1.25%",
        TRADE_TIME_MILLIS_text: "14:00:01 CT",
      }),
    ]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => window.EdShell.addSymbol("AMD"));
    await expect(page.locator('.wl-px[data-wlpx="AMD"]')).toHaveText("150.50");
    // the row's words as every surface of a price says them: its trade time and age
    await expect(page.locator('.wl-px[data-wlpx="AMD"]')).toHaveAttribute(
      "title",
      "last trade 14:00:01 CT · 1s",
    );
    await expect(page.locator('.wl-chg[data-wlchg="AMD"]')).toHaveText("-1.25%");
  });

  // AGENTS.md rule 5: a quote that stops stands, marked not live with its word, why, its time and
  // age, as every price is drawn (EdShell.paintLivePrice). The daemon's rows for Schwab's $SPX
  // messages of 2026-11-20, live and once Schwab marked it Closed (fixtures/header_volatility.json)
  test("a watchlist row whose quote has stopped is drawn not live, with its word, why, time and age", async ({
    page,
  }) => {
    const MARKET = require("./fixtures/header_volatility.json");
    const [live, closed] = [MARKET.market_live, MARKET.market_closed].map((rows) =>
      rows.find((r) => r.ticker === "$SPX"),
    );
    await socketWith(page, [priceRow("SPY", 601.23), live]);
    await holdClock(page); // the page's timers run when the test moves its time
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => window.EdShell.addSymbol("SPX"));
    const cell = page.locator('.wl-px[data-wlpx="SPX"]');
    await expect(cell).toHaveText(live.LAST_PRICE_text);
    await expect(cell).toHaveAttribute("title", live.trade_said + " · " + live.trade_age_text);
    await expect(cell).not.toHaveClass(/stale/);
    sock.quotes([closed]);
    await expect(cell).toHaveText(closed.LAST_PRICE_text);
    await expect(cell).toHaveClass(/stale/);
    await expect(cell).toHaveAttribute(
      "title",
      closed.feed_label +
        ": " +
        closed.outage +
        " · " +
        closed.trade_said +
        " · " +
        closed.trade_age_text,
    );
    expect(await cell.evaluate((el) => el.style.color)).toBe("var(--ed-stale-ink)");
  });

  // AGENTS.md rule 5: a price never received reads "-", never a word of the page's own; its
  // title is the producer's phrase for the trade's state (rule 4)
  test("a watchlist symbol with no price sent reads - with the served trade state", async ({
    page,
  }) => {
    await socketWith(page, [
      priceRow("SPY", 601.23),
      // no trade sent: no time and no age (live_price_rows.price_row)
      priceRow("AMD", 0, { LAST_PRICE: null, LAST_PRICE_text: null, trade_age_text: null }),
    ]);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => window.EdShell.addSymbol("AMD"));
    await expect(page.locator('.wl-px[data-wlpx="AMD"]')).toHaveText("-");
    await expect(page.locator('.wl-px[data-wlpx="AMD"]')).toHaveAttribute("title", "no trade sent");
  });

  test("theme A/B: explicit dark and light selections persist across reload", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => window.EdShell.setTheme("dark"));
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark"); // first-paint guard
    await page.evaluate(() => window.EdShell.setTheme("light"));
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  });

  test("theme C: SYSTEM resolves to a concrete data-theme (follows the OS at load)", async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme: "light" });
    await page.addInitScript(() => {
      localStorage.setItem("ed_theme", "system");
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light"); // SYSTEM + OS light -> light
  });

  test("theme SYSTEM follows LIVE OS changes; explicit ignores them (A-F)", async ({ page }) => {
    await page.emulateMedia({ colorScheme: "dark" });
    await page.addInitScript(() => {
      localStorage.setItem("ed_theme", "system");
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark"); // A: SYSTEM + OS dark -> dark
    const cell = page.locator(CELL);
    await cell.click();
    const val = (await cell.textContent()).trim();
    const darkBg = await cell.evaluate((el) => getComputedStyle(el).backgroundColor);
    // B: OS dark->light while OPEN -> shell AND the JS-computed heatmap update
    await page.emulateMedia({ colorScheme: "light" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await expect
      .poll(() => cell.evaluate((el) => getComputedStyle(el).backgroundColor))
      .not.toBe(darkBg);
    // C: OS light->dark -> both update back
    await page.emulateMedia({ colorScheme: "dark" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    // F: value + selection unchanged through the transitions
    await expect(cell).toHaveText(val);
    await expect(page.locator(".hcell.sel-strike")).toHaveCount(EXPIRIES.length);
    await expect(page.locator("#hSym")).toHaveText("SPY");
    // D: explicit LIGHT ignores a later OS dark change
    await page.evaluate(() => window.EdShell.setTheme("light"));
    await page.emulateMedia({ colorScheme: "dark" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    // E: explicit DARK ignores a later OS light change
    await page.evaluate(() => window.EdShell.setTheme("dark"));
    await page.emulateMedia({ colorScheme: "light" });
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  });

  test("theme D/E/F: switch preserves values, sign mapping, and selection", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(() => window.EdShell.setTheme("dark"));
    const cell = page.locator(CELL);
    const darkVal = (await cell.textContent()).trim();
    await cell.click(); // select the strike at the price
    await page.evaluate(() => window.EdShell.setTheme("light"));
    // D: the displayed dollar value is unchanged by theme
    await expect(cell).toHaveText(darkVal);
    // E: positive cell green-dominant, negative cell red-dominant in LIGHT (no inversion)
    const rgbOf = (s) => {
      const m = /rgb\((\d+),\s*(\d+),\s*(\d+)\)/.exec(s);
      return [+m[1], +m[2], +m[3]];
    };
    const posBg = rgbOf(await cell.evaluate((el) => getComputedStyle(el).backgroundColor));
    const negBg = rgbOf(
      await page.locator(CELL_NEG).evaluate((el) => getComputedStyle(el).backgroundColor),
    );
    expect(posBg[1]).toBeGreaterThan(posBg[0]); // green channel dominant
    expect(negBg[0]).toBeGreaterThan(negBg[1]); // red channel dominant
    // F: the selected strike + ticker survive the theme switch
    await expect(page.locator(".hcell.sel-strike")).toHaveCount(EXPIRIES.length);
    await expect(page.locator("#hSym")).toHaveText("SPY");
  });

  test("theme: ONE canonical owner (window.EdTheme) drives first-paint AND runtime resolution", async ({
    page,
  }) => {
    await page.emulateMedia({ colorScheme: "dark" });
    await page.addInitScript(() => {
      localStorage.setItem("ed_theme", "system");
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    // the owner exists and exposes the resolution API
    expect(
      await page.evaluate(
        () =>
          !!(
            window.EdTheme &&
            window.EdTheme.resolve &&
            window.EdTheme.setPref &&
            window.EdTheme.getPref
          ),
      ),
    ).toBe(true);
    // FIRST PAINT used the owner: data-theme === EdTheme.resolve(EdTheme.getPref())
    expect(
      await page.evaluate(
        () =>
          document.documentElement.getAttribute("data-theme") ===
          window.EdTheme.resolve(window.EdTheme.getPref()),
      ),
    ).toBe(true);
    // RUNTIME goes through the SAME owner (EdShell delegates to EdTheme.setPref)
    await page.evaluate(() => window.EdShell.setTheme("light"));
    const rt = await page.evaluate(() => ({
      dt: document.documentElement.getAttribute("data-theme"),
      pref: window.EdTheme.getPref(),
      resolved: window.EdTheme.resolve("light"),
    }));
    expect(rt.pref).toBe("light");
    expect(rt.dt).toBe(rt.resolved); // resolved via the one owner -> 'light'
  });

  test("theme screenshots: dark and light at 2560x1440 and 1920x1080, no h-overflow", async ({
    page,
  }) => {
    const path = require("path");
    await page.goto("/", { waitUntil: "domcontentloaded" });
    for (const theme of ["dark", "light"]) {
      await page.evaluate((t) => window.EdShell.setTheme(t), theme);
      for (const wh of [
        [2560, 1440],
        [1920, 1080],
      ]) {
        await page.setViewportSize({ width: wh[0], height: wh[1] });
        await expect(page.locator(".hcell").first()).toBeVisible();
        const ok = await page.evaluate(() => document.body.scrollWidth <= window.innerWidth + 2);
        expect(ok).toBe(true);
        await page.screenshot({
          path: path.join("test-results", "console-" + theme + "-" + wh[0] + "x" + wh[1] + ".png"),
        });
      }
    }
  });

  test("#1 perf: a large heatmap surface renders without pathological jank", async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem("ed_scope", "all");
    }); // every strike on screen
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody .hcell").first()).toBeVisible();
    // AMZN's real All window, 88 strikes x 24 expiries (2,112 cells), as a frame for the ticker on screen
    const big = Object.assign({}, REAL.surface_all, {
      type: "surface",
      ticker: "SPY",
      surface_seq: REAL.surface_all.surface_seq + 1,
    });
    // the page's own drawing of the frame as the socket delivers it: from the frame to the drawn table
    const before = await page.locator("#heatBody .hcell").count();
    const r = await page.evaluate(
      ([n0, frame]) =>
        new Promise((resolve) => {
          const t0 = performance.now();
          window.EdShell.emit("ed:panel", frame);
          (function wait() {
            const n = document.querySelectorAll("#heatBody .hcell").length;
            if (n > n0) resolve({ ms: performance.now() - t0, cells: n });
            else requestAnimationFrame(wait);
          })();
        }),
      [before, big],
    );
    const ms = r.ms;
    console.log("[#1 perf] heatmap load + render:", Math.round(ms), "ms,", r.cells, "cells");
    // no arbitrary tight SLA — a generous ceiling that only fails on pathological render behaviour
    expect(ms).toBeLessThan(1500);
  });

  test("#1 revision: DATA change rebuilds; STATUS change updates without rebuild (A-D)", async ({
    page,
  }) => {
    // induced: the real surface cut to one cell, with the named status and coverage
    const live = (age, stale) =>
      Object.assign(oneCell(958600, "$958.60K", 1), {
        levels_state: stale ? "STALE" : "LIVE",
        levels_state_text: (stale ? "STALE" : "LIVE") + " · " + SURFACE.levels_time_ct,
        levels_age_text: age + "s",
        levels_stale_reason: stale ? "chain overdue" : "",
        view: view({ coverage: served.cov }),
      });
    const served = {
      cov: {
        state: "partial",
        label: "50% STREAMING",
        tooltip: "1 of 2 cells streaming · 1 stale",
      },
    };
    served.s = live(3);
    panels.surface = () => served.s;
    const reload = async () => sock.changed("surface");
    const mark = () =>
      page.evaluate(() =>
        document.querySelector("#heatBody .hcell").setAttribute("data-marker", "1"),
      );
    const marked = () => page.locator('#heatBody .hcell[data-marker="1"]');
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody .hcell").first()).toBeVisible();
    await expect(page.locator("#heatScope")).toHaveText("50% STREAMING");
    // A: same live DATA revision, coverage changes -> table preserved, the chip updates
    await mark();
    served.cov = { state: "live", label: "ALL STREAMING", tooltip: "all 2 cells streaming" };
    served.s = live(3);
    await reload();
    await expect(page.locator("#heatScope")).toHaveText("ALL STREAMING");
    await expect(page.locator("#heatScope")).toHaveClass(/cov-live/);
    await expect(marked()).toHaveCount(1);
    // D: stale flips with no cell change -> no rebuild, but the STALE banner appears (not frozen)
    await mark();
    served.s = live(3, true);
    await reload();
    await expect(page.locator("#heatBody .heat-banner")).toContainText("STALE");
    await expect(marked()).toHaveCount(1);
    // E: live again with no cell change -> no rebuild, and the STALE banner leaves
    served.s = live(4);
    await reload();
    await expect(page.locator("#heatBody .heat-banner")).toHaveCount(0);
    await expect(marked()).toHaveCount(1);
  });

  test("after its own option close the heatmap banner reads CLOSE with the close values' time and age (the route's own answer)", async ({
    page,
  }) => {
    // the surface for SPY's 2026-10-22 close publication, read at 18:00 ET
    // (tests/test_level_crosses_wire.py)
    const CLOSED = require(
      path.join(
        __dirname,
        "..",
        "fixtures",
        "real_spy_gamma_surface_at_a_stopped_price_2026_10_22.json",
      ),
    );
    panels.surface = CLOSED;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody .hcell").first()).toBeVisible();
    await expect(page.locator("#heatBody .heat-banner")).toContainText(
      "CLOSE · " + CLOSED.levels_time_ct + " · " + CLOSED.levels_age_text,
    );
    await expect(page.locator("#heatBody .heat-wrap")).toHaveClass(/recede/);
  });

  test("the next day after its close the heatmap banner reads STALE with the served reason (the route's own answer)", async ({
    page,
  }) => {
    // the surface for SPY's 2026-10-22 close publication after the next day's close,
    // 2026-10-23 16:30 ET, no chain fetched since (tests/test_level_crosses_wire.py)
    const STALE = require(
      path.join(
        __dirname,
        "..",
        "fixtures",
        "real_spy_gamma_surface_after_the_next_close_2026_10_23.json",
      ),
    );
    panels.surface = STALE;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody .hcell").first()).toBeVisible();
    const banner = page.locator("#heatBody .heat-banner");
    await expect(banner).toContainText(
      "STALE · " + STALE.levels_time_ct + " · " + STALE.levels_age_text,
    );
    await expect(banner).toHaveAttribute("title", STALE.levels_stale_reason);
  });

  test("#1.3 a warming (not yet live) surface shows LIVE SURFACE WARMING (never a final state)", async ({
    page,
  }) => {
    // the producer's answer (push.surface._no_surface; tests/test_gamma_surface_freshness_v1.py)
    const warming = {
      available: false,
      warming: true,
      requested: true,
      reason: "no live gamma surface for this ticker yet",
      banner_said: "LIVE SURFACE WARMING · no live surface for this symbol",
      none_said: "Gamma surface unavailable",
    };
    panels.surface = Object.assign({}, SURFACE, warming);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".heat-banner.warming")).toHaveText(
      "LIVE SURFACE WARMING · no live surface for this symboldetails",
    );
    await expect(page.locator(".heat-banner.warming")).toHaveAttribute("title", warming.reason);
    // AGENTS.md rule 4: the banner and the heading are the program's words. INDUCED: worded
    // otherwise
    panels.surface = Object.assign({}, SURFACE, warming, {
      banner_said: "SERVED: the banner",
      none_said: "SERVED: the heading",
    });
    sock.changed("surface");
    await expect(page.locator(".heat-banner .hb-main")).toHaveText("SERVED: the banner");
    await expect(page.locator("#heatBody .placeholder .big")).toHaveText("SERVED: the heading");
  });

  test("switching ticker leaves a late chain frame of the old ticker undrawn", async ({ page }) => {
    // SPY's chain, sent before the program read the page's switch to QQQ, arrives after it
    // (QQQ's surface is never sent, so no new strike is selected): Strike Detail stays reset.
    panels.surface = (key) => (key === "SPY" ? SURFACE : undefined);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator(CELL).click();
    await expect(page.locator("#sdCtx")).toContainText("270");
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    // no strike chosen, in the served words (server.PAGE_WORDS choose_strike)
    const choose = await page.evaluate(() => window.EdShell.pageWords.choose_strike);
    await expect(page.locator("#sdBody")).toHaveText(choose);

    sock.frame("chain:detail", "SPY", CHAIN); // SPY's, late ...
    sock.frame(
      "terrain:levels",
      "QQQ",
      Object.assign(
        {},
        TERRAIN, // ... and QQQ's behind it
        { gamma_flip: 123.45, gamma_flip_text: "123.45" },
      ),
    );
    await expect(page.locator("#klFlip")).toHaveText("123.45");
    await expect(page.locator("#sdBody")).toHaveText(choose);
    await expect(page.locator(".sd")).toHaveCount(0);
  });

  // Independent-review finding (2026-09-13), REPRODUCED, then a FOURTH review overturned the
  // first fix's own test: falling back to every column when the selected expiry is missing
  // avoided a blank grid, but silently SUBSTITUTED other expiries' data -- the operator's own
  // requirement is that this state reads UNAVAILABLE for the requested expiry, never a silent
  // substitution.
  // the server's own answer for a selected expiry the chain does not list (2026-11-14): no
  // columns, and the expiry named (server.py _surface_view `missing_expiry`)
  const MISSING_SURFACE = REAL.surface_missing_expiry;
  test("a selected expiry absent from the surface reads unavailable (no substitute expiries)", async ({
    page,
  }) => {
    panels.surface = (key, params) =>
      params.expirationDate === MISSING ? MISSING_SURFACE : SURFACE;
    sock = await pushExpiries(page, EXPIRIES.concat(MISSING), undefined, panels);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#view-heatmap .hcell").first()).toBeVisible();

    // induced: the date is listed in the socket's expiries, and the surface does not have it
    await page.locator("#expSel").selectOption(MISSING);
    await expect(page.locator("#heatBody")).toContainText(MISSING_SURFACE.missing_said);
    await expect(page.locator("#heatBody .hexp")).toHaveCount(0); // NOT a silent substitute grid
  });

  // The hint under a missing expiry and the note of a pan of the strikes are the page's states,
  // said in the words served with it (server.PAGE_WORDS missing_expiry_hint, panned_to). INDUCED:
  // the served list words them otherwise.
  test("a pan of the strikes and a missing expiry's hint are said in the words served with the page", async ({
    page,
  }) => {
    await page.route(/\/$/, async (route) => {
      const served = await route.fetch();
      const html = (await served.text())
        .replace(
          /&quot;missing_expiry_hint&quot;: &quot;.*?&quot;/,
          "&quot;missing_expiry_hint&quot;: &quot;SERVED HINT&quot;",
        )
        .replace(
          /&quot;panned_to&quot;: &quot;.*?&quot;/,
          "&quot;panned_to&quot;: &quot;SERVED PAN {strike}&quot;",
        );
      await route.fulfill({ response: served, body: html });
    });
    // a pan is answered as the server answers it: the window around the strike panned to
    const to = SURFACE.cells[SURFACE.cells.findIndex((c) => c.at_spot) + 3];
    const panned = Object.assign({}, SURFACE, {
      view: Object.assign({}, SURFACE.view, {
        centre: to.strikePrice,
        centre_text: to.strikePrice_text,
      }),
    });
    panels.surface = (key, params) =>
      params.expirationDate === MISSING
        ? MISSING_SURFACE
        : params.centre != null
          ? panned
          : SURFACE;
    sock = await pushExpiries(page, EXPIRIES.concat(MISSING), undefined, panels);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const label = page.locator("#heatBody .hstrike").nth(3);
    await expect(label).toBeVisible();
    // the strike labels dragged three rows: the strikes panned from the served centre
    const box = await label.boundingBox();
    const rowH = await page
      .locator("#heatBody tbody tr")
      .first()
      .evaluate((el) => el.getBoundingClientRect().height);
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    for (let i = 1; i <= 3; i++)
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2 + i * rowH);
    await page.mouse.up();
    await expect(page.locator("#heatBody .heat-pan").first()).toHaveText(
      "SERVED PAN " + to.strikePrice_text,
    );
    await page.locator("#expSel").selectOption(MISSING);
    await expect(page.locator("#heatBody")).toContainText(MISSING_SURFACE.missing_said);
    await expect(page.locator("#heatBody .sm")).toHaveText("SERVED HINT");
  });

  test("the surface says the contracts it leaves out, in the served sentence, after its other notes", async ({
    page,
  }) => {
    // every captured chain's surface leaves nothing out: no sentence served, none drawn
    expect(SURFACE.left_out_said).toBeNull();
    // INDUCED: the sentences push.surface serves when a contract came with no expiry and one
    // with open interest cannot be priced (its no-expiry sentence, then the GEX one)
    const said =
      "Leaves out 3 contracts Schwab sent with no expiry date: no column holds them." +
      " Leaves out 1 contract with open interest whose GEX cannot be priced from what Schwab" +
      " sent (open interest 1,234).";
    panels.surface = Object.assign({}, SURFACE, { left_out_said: said });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#heatBody .heat")).toBeVisible();
    await expect(page.locator("#heatBody .heat-pan").last()).toHaveText(said);
  });

  test("recovers automatically once the requested expiry appears in a later surface poll", async ({
    page,
  }) => {
    let missing = MISSING_SURFACE; // the chain lists no such expiry at first
    panels.surface = (key, params) => (params.expirationDate === MISSING ? missing : SURFACE);
    sock = await pushExpiries(page, EXPIRIES.concat(MISSING), undefined, panels);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#view-heatmap .hcell").first()).toBeVisible();

    await page.locator("#expSel").selectOption(MISSING);
    await expect(page.locator("#heatBody")).toContainText(MISSING_SURFACE.missing_said);

    // induced: the surface now includes the requested expiry: its one column, each real cell cut
    // to one column
    missing = Object.assign({}, SURFACE, {
      // its label as the program serves it (time_et.expiration_text)
      expirations: [
        {
          expirationDate: MISSING,
          daysToExpiration: 2,
          expired: false,
          front: false,
          expirationDate_text: expiryLabel(MISSING),
        },
      ],
      cells: SURFACE.cells.map((c) => withGex(cut(c, 1), [777000], ["$777.00K"])),
      surface_seq: 2,
    });
    sock.changed("surface");
    await expect(page.locator("#heatBody .hexp")).toHaveCount(1);
    await expect(page.locator("#heatBody")).not.toContainText("unavailable");
    await expect(page.locator("#heatBody .hexp .d")).toHaveText(expiryLabel(MISSING));
  });

  // ---------------------------------------------------------------------------
  // 2026-09-16 audit findings #3/#4/#5/#6 — bounded/consolidated live-UI architecture
  // ---------------------------------------------------------------------------

  test("audit #4: cold start hydrates every endpoint exactly once, never twice", async ({
    page,
  }) => {
    // The former design had TWO independent initial-hydration mechanisms (ed-core.js's own
    // ed:ticker/ed:view dispatch, and each view module's own bottom-of-file self-call) that
    // only avoided colliding because of a script-load-order coincidence. Now there is exactly
    // one (ed-core.js's dispatch, deferred to DOMContentLoaded) -- proven here by the asks for
    // panels owned by DIFFERENT modules across the initial render.
    const requests = watchRequests(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    await expect(page.locator("#sdCtx")).toContainText("270");
    // Any accidental second trigger (a stray immediate self-call racing the deferred
    // dispatch) has made its ask by the time the page's work has all landed.
    await requests.settled();
    // each panel is asked for once: each subscribe that names it, names it alike
    const asksFor = (name) =>
      sock.subscribes.map((s) => JSON.stringify(s.panels[name])).filter((a) => a !== undefined);
    expect(new Set(asksFor("tape")).size, "tape must be asked for exactly once on cold start").toBe(
      1,
    );
    expect(
      new Set(asksFor("chain:detail")).size,
      "chain must be asked for exactly once on cold start",
    ).toBe(1);
  });

  // the program's levels sent again (server._levels_changed): the terrain, strikes and surface panels
  const levelsPush = () => {
    for (const kind of ["terrain", "strikes", "surface"]) sock.changed(kind);
  };
  // the panels the page receives from here on, by name
  const watchPanels = (page) =>
    page.evaluate(() => {
      window.__panels = [];
      document.addEventListener("ed:panel", (e) => window.__panels.push(e.detail.type));
    });
  const levelsLanded = (page) =>
    page.evaluate(() => window.__panels.filter((t) => /^(terrain|strikes|surface)/.test(t)).length);

  test("one levels push sends only the levels' panels again, not unrelated ones, and asks for nothing", async ({
    page,
  }) => {
    const requests = watchRequests(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    // clear the auto-selected strike and let the selection's own work finish
    await page.evaluate(() => window.EdShell.setStrike(null));
    await requests.settled();
    await watchPanels(page);
    const subscribesBefore = sock.subscribes.length;
    levelsPush(); // lands after the baseline
    await expect.poll(() => levelsLanded(page)).toBeGreaterThan(0);
    await requests.settled(); // every request the push made has gone out
    expect(await page.evaluate(() => window.__panels.filter((t) => t === "tape"))).toEqual([]);
    // the levels (Key Levels), the strikes (GEX by strike) and the surface (the heatmap) are the
    // program's to send on the socket: the push asks for nothing
    expect(sock.subscribes.length).toBe(subscribesBefore);
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(STRIKES.today.length);
  });

  test("one levels push with a strike selected asks for nothing", async ({ page }) => {
    const requests = watchRequests(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    await expect(page.locator("#sdCtx")).toContainText("270"); // the auto-selected strike
    await requests.settled(); // cold-start hydration (including auto-select) has landed
    await watchPanels(page);
    const before = { subscribes: sock.subscribes.length };
    levelsPush();
    await expect.poll(() => levelsLanded(page)).toBeGreaterThan(0);
    await requests.settled(); // every request the push made has gone out and landed
    // the levels, the strikes, the surface and the chain are the program's to send on the
    // socket: the push asks for nothing there
    expect(sock.subscribes.length - before.subscribes).toBe(0);
    await expect(page.locator(".hcell").first()).toBeVisible();
    await expect(page.locator("#klFlip")).toHaveText("243.91");
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(STRIKES.today.length);
  });

  test("the Gamma Chart spot line moves with each price row (the header's price), not a terrain refetch", async ({
    page,
  }) => {
    // Was (2026-09-17): the chart's spot came from the terrain route and moved only when a gamma
    // push refetched it. Audit of #280: that was a second producer that could show a different
    // price than the header. Required now: the chart's spot line/label IS the header's price
    // row and follows every tick; the terrain panel carries flip/walls only.
    const rows = [priceRow("SPY", 583.41)];
    for (let i = 0; i < 20; i++) rows.push(priceRow("SPY", 601.23)); // the next ticks
    await socketWith(page, rows);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#chartBody .gchart-head")).toContainText(/spot (583\.41|601\.23)/);
    // the next tick moves the chart's live price line, and the chart and header show the same number
    await expect(page.locator("#chartBody .gchart-head")).toContainText("spot 601.23", {
      timeout: 8000,
    });
    await expect
      .poll(() => page.evaluate(() => window.EdGammaChart.state().livePrice))
      .toBe(601.23);
    await expect(page.locator("#hPx")).toHaveText("601.23");
  });

  test("the Key Levels rail shows regular and 0DTE in the same row", async ({ page }) => {
    // induced: a 0DTE basis, each level with its text as the server serves it (two decimals)
    const sameDay = {
      gamma_flip: 571.25,
      call_wall: 575,
      put_wall: 570,
      absolute_gamma_strike: 572.5,
      call_charm_wall: 572.5,
      put_charm_wall: 567.5,
      call_delta_wall: 577.5,
      put_delta_wall: 562.5,
    };
    const sameDayText = {};
    for (const [k, v] of Object.entries(sameDay)) sameDayText[k] = decimals(v, 2);
    panels.terrain = Object.assign({}, TERRAIN, { same_day: sameDay, same_day_text: sameDayText });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klBody .kl-pairs .h").nth(0)).toHaveText("Regular");
    await expect(page.locator("#klBody .kl-pairs .h").nth(1)).toHaveText("0DTE");
    await expect(page.locator("#klAbs0")).toHaveCount(0);
    await expect(page.locator("#klBody")).not.toContainText("0DTE γ pin");
    await expect(page.locator("#klFlip + #kl0Flip")).toHaveCount(1);
    await expect(page.locator("#kl0Flip")).toHaveText("571.25");
    await expect(page.locator("#kl0Call")).toHaveText("575.00");
    await expect(page.locator("#kl0Put")).toHaveText("570.00");
    await expect(page.locator("#kl0Abs")).toHaveText("572.50");
    await expect(page.locator("#kl0CallCharm")).toHaveText("572.50");
    await expect(page.locator("#kl0PutCharm")).toHaveText("567.50");
    await expect(page.locator("#klCallCharm")).toHaveText("275.00"); // the whole book's charm strikes (AMZN's)
    await expect(page.locator("#klPutCharm")).toHaveText("260.00");
    await expect(page.locator("#klCallDelta")).toHaveText("250.00"); // and its delta strikes
    await expect(page.locator("#klPutDelta")).toHaveText("270.00");
    await expect(page.locator("#kl0CallDelta")).toHaveText("577.50"); // and the same-day delta strikes
    await expect(page.locator("#kl0PutDelta")).toHaveText("562.50");
    // the two net GEX strikes are off the card
    await expect(page.locator("#klBody")).not.toContainText("negative net GEX");
    await expect(page.locator("#klBody")).not.toContainText("positive net GEX");
    await expect(page.locator("#klBody")).not.toContainText("Γ peak");
    await expect(page.locator("#klBody")).not.toContainText("Net GEX peak");
    await expect(page.locator("#klNet")).toBeVisible();
  });

  test('Key Levels after a ticker switch: "-" until the new ticker\'s levels; a late frame of the old one is never drawn', async ({
    page,
  }) => {
    // the program's side: SPY's levels on SPY's subscribe; on QQQ's, a frame of SPY's that was
    // already on its way, and QQQ's own only when the test sends it
    let sendQqq = null;
    await page.routeWebSocket(/\/ws$/, (ws) => {
      ws.onMessage((m) => {
        const req = JSON.parse(String(m));
        if (req.op !== "subscribe") return;
        ws.send(JSON.stringify({ type: "symbols", symbols: req.symbols.map(served) }));
        if (!req.panels || !req.panels["terrain:levels"]) return;
        if (req.ticker === "SPY") {
          ws.send(panelFrame("terrain:levels", "SPY", TERRAIN));
          return;
        }
        ws.send(
          panelFrame(
            "terrain:levels",
            "SPY",
            Object.assign({}, TERRAIN, { gamma_flip: 111, gamma_flip_text: "111.00" }),
          ),
        );
        sendQqq = () =>
          ws.send(
            panelFrame(
              "terrain:levels",
              req.ticker,
              Object.assign({}, TERRAIN, { gamma_flip: 480.5, gamma_flip_text: "480.50" }),
            ),
          );
      });
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klFlip")).toHaveText("243.91");
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    await expect(page.locator("#klFlip")).toHaveText("-");
    await expect(page.locator("#klSrc")).toHaveText("-");
    await expect.poll(() => sendQqq !== null).toBe(true);
    await expect(page.locator("#klFlip")).toHaveText("-"); // SPY's late frame not drawn
    sendQqq();
    await expect(page.locator("#klFlip")).toHaveText("480.50");
  });

  test("the Key Levels rail updates on a levels push", async ({ page }) => {
    // the program sends the terrain panel again when the levels change (_levels_changed)
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#klFlip")).toHaveText("243.91");
    panels.terrain = Object.assign({}, TERRAIN, { gamma_flip: 590.0, gamma_flip_text: "590.00" });
    sock.changed("terrain");
    await expect(page.locator("#klFlip")).toHaveText("590.00");
  });

  test("Key Levels Spot is the header price, not the levels fetch", async ({ page }) => {
    panels.terrain = Object.assign({}, TERRAIN, { spot: 583.41 }); // the panel's copy
    await socketWith(page, [priceRow("SPY", 601.23)]); // the pushed price
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#hPx")).toHaveText("601.23");
    await expect(page.locator("#klSpot")).toHaveText("601.23");
  });

  test("the Chain view is not asked for while inactive, and is asked for once on entry", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible(); // lands on Gamma, not Chain
    await page.evaluate(() => window.EdShell.setStrike(null));
    const ladder = () => sock.subscribes.filter((s) => "chain:ladder" in s.panels).length;
    expect(ladder()).toBe(0); // never asked while Chain was never viewed
    // Entering the Chain view asks for its ladder once.
    await page.locator("#subnav .tab", { hasText: "Chain" }).click();
    await expect(page.locator("#chainBody table.chn-bodytbl")).toBeVisible();
    expect(ladder()).toBe(1);
  });

  test("the header chip shows the served coverage of the window; the page counts nothing", async ({
    page,
  }) => {
    // the server counts the cells of the window it serves
    // (server.py _stream_coverage); the page draws its words
    const surf = surfaceWithStreamState([{ call: "live" }, { call: "stale" }]);
    surf.view = view({
      max_abs: { gex: 12345 },
      coverage: {
        state: "partial",
        label: "50% STREAMING",
        tooltip: "1 of 2 cells streaming · 1 stale",
      },
    });
    panels.surface = surf;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    await expect(page.locator("#heatScope")).toHaveText("50% STREAMING");
    await expect(page.locator("#heatScope")).toHaveAttribute(
      "title",
      "1 of 2 cells streaming · 1 stale",
    );
    await expect(page.locator("#heatScope")).toHaveClass(/cov-partial/);
  });

  test("no page timer reads /api: a minute with no push makes no request", async ({ page }) => {
    const requests = watchRequests(page);
    await holdClock(page);
    const reads = [];
    page.on("request", (r) => {
      const u = new URL(r.url());
      if (r.method() === "GET" && u.pathname.startsWith("/api/")) reads.push(u.pathname);
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator(".hcell").first()).toBeVisible();
    await requests.settled(); // hydration has landed
    const settled = reads.length;
    await page.clock.fastForward(60000);
    await requests.settled(); // and every read a timer would have made
    expect(reads.slice(settled)).toEqual([]);
  });

  test("the measure the select names is the one every cell draws: open interest and volume as their served totals and texts", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page.locator(CELL);
    await expect(cell).toHaveText(CELL_K.text.gex[0]); // E1, the front expiry, is column 0
    for (const m of ["oi", "strike_volume"]) {
      await page.locator("#measureSel").selectOption(m);
      await expect(cell).toHaveText(CELL_K.text[m][0]);
      await expect(cell).toHaveAttribute("data-gex", String(CELL_K[m][0].total));
    }
    await page.locator("#measureSel").selectOption("gex");
    await expect(cell).toHaveText(CELL_K.text.gex[0]);
  });

  test("Ctrl and the wheel over the heatmap step the scope, a plain wheel leaves it, and an axis label never drags", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const wrap = page.locator("#heatBody .heat-wrap");
    await expect(wrap).toBeVisible();
    // the scopes in their served order (meta ed-scopes, calc.terrain_engine.SCOPES)
    const order = await page.evaluate(() =>
      JSON.parse(document.querySelector('meta[name="ed-scopes"]').content).map((s) => s.key),
    );
    const scope = () => page.evaluate(() => window.EdShell.getState().scope);
    expect(await scope()).toBe(order[0]);
    await wrap.hover();
    await page.mouse.wheel(0, 100);
    expect(await scope()).toBe(order[0]);
    await page.keyboard.down("Control");
    await page.mouse.wheel(0, 100);
    await expect.poll(scope).toBe(order[1]);
    await page.mouse.wheel(0, -100);
    await expect.poll(scope).toBe(order[0]);
    await page.keyboard.up("Control");
    // a strike label is dragged by the page's own pan, never by the browser's drag
    const label = page.locator("#heatBody .hstrike").first();
    await expect(label).toHaveAttribute("draggable", "false");
    const prevented = await label.evaluate((el) => {
      const e = new Event("dragstart", { bubbles: true, cancelable: true });
      el.dispatchEvent(e);
      return e.defaultPrevented;
    });
    expect(prevented).toBe(true);
  });

  test("Strike Detail and Specifications say the chain's own words for an expiry it does not list", async ({
    page,
  }) => {
    // the program's chain panel for 2026-11-14, an expiry AMZN does not list
    const none = REAL.chain_missing_expiry;
    panels.chain = none;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.evaluate(([k, e]) => window.EdShell.setStrike(k, e), [K, MISSING]);
    await expect(page.locator("#sdBody")).toContainText(none.none_said);
    await expect(page.locator("#sdBody tr")).toHaveCount(0);
    await page.evaluate(() => window.EdShell.setSubview("structures"));
    await expect(page.locator("#stBody")).toContainText(none.none_said);
    await expect(page.locator("#stBody tbody tr")).toHaveCount(0);
  });
});
