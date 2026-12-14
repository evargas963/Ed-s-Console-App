/*
 * Confluence Matrix. The page draws the `confluence` panel on its socket and computes nothing.
 * The panel sent again (the chain or the levels changed) redraws the table at the page's one
 * expiry choice (the shared expiry dropdown; none chosen: the program reads the front one).
 *
 * Real data: the confluence body as the real code served it on MRVL's full chain captured
 * 2026-10-07 10:31:20 ET (tests/fixtures/real_mrvl_confluence_payloads_2026_10_07.json).
 */
const { test, expect } = require("./fixtures/test");
const { mockPriceSocket, priceRow } = require("./fixtures/price_socket");
const { holdClock } = require("./fixtures/settled");
const { decimals, dash } = require("./fixtures/numbers");
const FX = require("../fixtures/real_mrvl_confluence_payloads_2026_10_07.json");
const SPY_PANELS = require("./fixtures/panels_spy_two_day.json");
const CLOSED = require("./fixtures/panels_spy_closed_market.json");

// MRVL's first two expiries, Schwab's expirationDate as sent (the fixture's by_expiry keys)
const FRONT = "2026-10-09T20:00:00.000+00:00";
const NEXT = "2026-10-16T20:00:00.000+00:00";
// the columns in the order decision 62 reads them, the pressure near the price first (decision 66)
// the obligations design the operator approved (messages 172 to 180): what it takes to get
// through each price first, then what must trade there, by the close and if volatility moves
const HEADS = [
  "Hold score",
  "Dollars",
  "Read",
  "Strike",
  "Δ pts",
  "σ",
  "Key levels here",
  "Dealers must",
  "Traded here",
  "Amplifier",
  "Delta decay",
  "Settling expiry",
  "Per −1 IV point",
  "Bought−sold",
  "Flow",
  "Pace",
  "Visits",
  "Option book",
  "Net GEX",
  "OI",
  "ΔOI 1d",
  "DEX",
  "IV",
  "Volume",
  "Vol/OI",
  "P/C vol",
];
// the score the operator agreed leads the first view (message 282): the probability of touch, its
// edge over the plain odds, and the odds of a hold once touched; past it (Wider) the context
// columns are drawn in its place, as a window without the page's narrow font holds no more
// the first view is the page he agreed (message 282, the picture
// matrix_scoring_graphic_2026_12_12.png): the strike, its score, why, and its key levels
const FIRST_HEADS = [
  "Strike",
  "Δ pts",
  "Probability of touch",
  "Edge",
  "Hold if touched",
  "Read",
  "To get through",
  "Dealers must",
  "Amplifier",
  "Bought − sold",
  "Key levels",
  "Grade",
];
const FIRST_GROUPS = [
  "",
  "The score: ahead, to the close",
  "Why: the strike's feedback",
  "Why: dealer position",
  "Context and grade",
];
const GROUPS = [
  "To get through this price",
  "Price and levels",
  "Must trade if the price gets here (est.)",
  "Must trade by the close · all open expiries (est.)",
  "If volatility moves",
  "Flow now",
  "Resting",
  "Context, no obligation attached",
];

function served(expiry) {
  return FX.by_expiry[expiry] || FX.by_expiry[FRONT];
}

// the matrix with every column: the context group is drawn past the first scope (Wider), which
// `scope` picks; "auto" is the page's own first view, without it (operator, messages 216, 222)
async function openMatrix(page, scope = "wider") {
  await page.addInitScript((picked) => {
    localStorage.setItem("ed_ticker", "MRVL");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "confluence");
    localStorage.setItem("ed_scope", picked);
  }, scope);
  await page.goto("/");
}

// a strike's two counts (calls, puts) as the selected strike's bar says them: thousands grouped
const countsSaid = (legs) => legs.map((n) => n.toLocaleString("en-US")).join(" / ");

// a strike row's cell of one column, by its head
const cellOf = (page, i, head) =>
  page.locator('#cmRows tr[data-i="' + i + '"] td').nth(HEADS.indexOf(head));

test("the groups and columns read left to right by importance, the hold first", async ({
  page,
}) => {
  await mockPriceSocket(page, [], undefined, { confluence: served(FRONT) });
  await openMatrix(page);
  await expect(page.locator("#cmFrame thead tr").first().locator("th")).toHaveText(GROUPS);
  const heads = page.locator("#cmFrame thead tr").nth(1).locator("th");
  await expect(heads).toHaveCount(HEADS.length);
  for (let k = 0; k < HEADS.length; k++) {
    await expect(heads.nth(k)).toContainText(HEADS[k]);
  }
  // each column has its own width, and what a cell says stays inside it: a key-level tag never
  // lies over the next column
  await expect(page.locator("#cmFrame colgroup col")).toHaveCount(HEADS.length);
  const spills = await page
    .locator("#cmRows td")
    .evaluateAll((cells) =>
      cells
        .filter((td) =>
          [...td.children].some(
            (c) => c.getBoundingClientRect().right > td.getBoundingClientRect().right + 0.5,
          ),
        )
        .map((td) => td.textContent),
    );
  expect(spills).toEqual([]);
});

test("a cell shades by its value against its column peak, in the theme heat colours", async ({
  page,
}) => {
  // the straight proportion: the theme's zero toward its negative colour by |value| / peak,
  // worked out here from the served numbers and the page's own colour tokens
  const body = served(FRONT);
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  const i = body.rows.findIndex((r, n) => n > 0 && r.net_gex != null && r.net_gex < 0);
  expect(i).toBeGreaterThan(0);
  const v = body.rows[i].net_gex,
    peak = body.peaks.net_gex;
  const cell = cellOf(page, i, "Net GEX");
  await expect(cell).toHaveText(body.rows[i].net_gex_text);
  const [zero, neg, bg] = await cell.evaluate((el) => {
    const cs = getComputedStyle(document.documentElement);
    return [
      cs.getPropertyValue("--ed-heat-zero"),
      cs.getPropertyValue("--ed-heat-neg"),
      getComputedStyle(el).backgroundColor,
    ];
  });
  const rgb = (h) => {
    const n = parseInt(h.trim().slice(1), 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  };
  const t = Math.abs(v) / peak,
    a = rgb(zero),
    b = rgb(neg);
  expect(t).toBeGreaterThan(0);
  expect(t).toBeLessThan(1);
  expect(bg).toBe("rgb(" + a.map((x, k) => Math.round(x + (b[k] - x) * t)).join(", ") + ")");
});

// INDUCED: MRVL's capture holds no 1-minute bars, so its rows' obligations are served "-" with
// why; one row is given the cells the program serves for a strike it can price
// (calc.obligations.obligation_cells; its numbers are proven on Schwab's SPY bars in
// tests/test_matrix_obligations_v1.py), until a capture with bars replaces it
const HELD = {
  hold_score: 80,
  hold_score_text: "80",
  hold_score_reason: null,
  hold_score_hover:
    "$500.00M carries the price through here · $100.00M must trade toward it by the close, " +
    "20% of that · est., in dollars of stock, no weights",
  to_get_through: 400e6,
  to_get_through_text: "$400.00M",
  to_get_through_reason: null,
  hold_read: 1,
  hold_read_text: "Stalls",
  dealer_hedge: -200e6,
  dealer_hedge_text: "Sell $200.00M",
  dealer_hedge_reason: null,
  traded_per_move: 200e6,
  traded_per_move_text: "$200.00M",
  traded_per_move_reason: null,
  amplifier: 0.5,
  amplifier_text: "×0.5",
  decay_to_close: 50e6,
  decay_to_close_text: "Buy $50.00M",
  decay_to_close_reason: null,
};
const PEAKS = { dealer_hedge: 400e6, traded_per_move: 200e6, decay_to_close: 200e6 };

test("a hold score says the served score and shades in the size colour against 100", async ({
  page,
}) => {
  const front = served(FRONT);
  const i = 2;
  const body = {
    ...front,
    peaks: { ...front.peaks, ...PEAKS },
    rows: front.rows.map((r, n) => (n === i ? { ...r, ...HELD } : r)),
  };
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  const cell = cellOf(page, i, "Hold score");
  await expect(cell).toHaveText("80");
  await expect(cell).toHaveAttribute("title", HELD.hold_score_hover);
  await expect(cellOf(page, i, "Dollars")).toHaveText("$400.00M");
  await expect(cellOf(page, i, "Read")).toHaveText("Stalls");
  await expect(cellOf(page, i, "Amplifier")).toHaveText("×0.5");
  // a bar's length is its served number against its column's served peak: what must be sold
  // grows left of the middle, bought right of it, a size from the left
  const width = (head, part) =>
    cellOf(page, i, head)
      .locator(part)
      .evaluate((el) => el.getBoundingClientRect().width / el.parentElement.clientWidth);
  await expect(cellOf(page, i, "Dealers must")).toHaveText("Sell $200.00M");
  expect(await width("Dealers must", ".cm-half.neg i")).toBeCloseTo(0.5, 1);
  await expect(cellOf(page, i, "Dealers must").locator(".cm-half.pos i")).toHaveCount(0);
  await expect(cellOf(page, i, "Traded here")).toHaveText("$200.00M");
  expect(await width("Traded here", ".cm-inbar.size i")).toBeCloseTo(1, 1);
  await expect(cellOf(page, i, "Delta decay")).toHaveText("Buy $50.00M");
  expect(await width("Delta decay", ".cm-half.pos i")).toBeCloseTo(0.25, 1);
  // a size has one colour: the theme's zero toward its size hue by the score over 100, worked
  // out here from the served number and the page's own colour tokens; never green or red
  expect(body.peaks.hold_score).toBe(100);
  const [zero, size, bg] = await cell.evaluate((el) => {
    const cs = getComputedStyle(document.documentElement);
    return [
      cs.getPropertyValue("--ed-heat-zero"),
      cs.getPropertyValue("--ed-heat-size"),
      getComputedStyle(el).backgroundColor,
    ];
  });
  const rgb = (h) => {
    const n = parseInt(h.trim().slice(1), 16);
    return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
  };
  const t = HELD.hold_score / 100,
    a = rgb(zero),
    b = rgb(size);
  expect(bg).toBe("rgb(" + a.map((x, k) => Math.round(x + (b[k] - x) * t)).join(", ") + ")");
  // a value not known says why on hover, never a number: this capture holds no bars
  const blank = 0;
  expect(front.rows[blank].to_get_through_text).toBeNull();
  // its hold score is in dollars (operator, messages 220, 222): with the dollars to get through
  // not known it is not known either, and says why
  expect(front.rows[blank].hold_score_text).toBeNull();
  expect(front.rows[blank].hold_score_reason).toBeTruthy();
  await expect(cellOf(page, blank, "Hold score")).toHaveText("-");
  await expect(cellOf(page, blank, "Hold score")).toHaveAttribute(
    "title",
    front.rows[blank].hold_score_reason,
  );
  for (const [head, reason] of [
    ["Dollars", "to_get_through_reason"],
    ["Read", "to_get_through_reason"],
    ["Traded here", "traded_per_move_reason"],
    ["Settling expiry", "expiry_unwind_reason"],
  ]) {
    expect(front.rows[blank][reason]).toBeTruthy();
    await expect(cellOf(page, blank, head)).toHaveText("-");
    await expect(cellOf(page, blank, head)).toHaveAttribute("title", front.rows[blank][reason]);
  }
  // the strike's head has no unit
  const heads = page.locator("#cmFrame thead tr").nth(1).locator("th");
  await expect(heads.nth(3).locator("small")).toHaveCount(0);
  // the one line above the rows is drawn only when the program serves one
  expect(body.pressure_summary).toBeNull();
  await expect(page.locator("#cmPressure")).toHaveCount(0);
  await mockPriceSocket(page, [], undefined, {
    confluence: { ...body, pressure_summary: "Highest pressure above the price 80.00." },
  });
  await openMatrix(page);
  await expect(page.locator("#cmPressure")).toHaveText("Highest pressure above the price 80.00.");
});

// INDUCED: MRVL's capture holds no live price, so its rows' scores are served "-" with why; one
// row is given the cells the program serves for a strike it can score
// (calc.obligations.touch_scores; its numbers are proven by hand in
// tests/test_matrix_obligations_v1.py), until a capture with a live price replaces it
const SCORED = {
  touch_close: 64.10350275359018,
  touch_close_text: "64",
  touch_near: 16.609435376260144,
  touch_near_text: "17",
  touch_reason: null,
  touch_baseline: 56.826146431530475,
  touch_baseline_text: "57",
  touch_edge: 7.277356322059703,
  touch_edge_text: "+7",
  touch_edge_marked: true,
  hold_if_touched: 50.65782547502422,
  hold_if_touched_text: "51",
  hold_if_touched_reason: null,
};

test("a strike's score draws its served odds: the bar, the plain odds' tick, the next 15 minutes", async ({
  page,
}) => {
  const front = served(FRONT);
  const i = 2;
  const body = { ...front, rows: front.rows.map((r, n) => (n === i ? { ...r, ...SCORED } : r)) };
  expect(body.peaks.touch_close).toBe(100);
  expect(body.peaks.hold_if_touched).toBe(100);
  await mockPriceSocket(page, [], undefined, { confluence: body });
  // the score leads the first view; Wider does not draw it
  await openMatrix(page, "auto");
  const cellOf = (page, n, head) =>
    page.locator('#cmRows tr[data-i="' + n + '"] td').nth(FIRST_HEADS.indexOf(head));
  const touch = cellOf(page, i, "Probability of touch");
  // the agreed page says each of the odds as a percent (message 282, the picture)
  await expect(touch).toHaveText("64%17%");
  // each mark's place is its served number over the served peak, 100: along its own track
  const share = (cell, part, side) =>
    cell.locator(part).evaluate((el, edge) => {
      const box = el.getBoundingClientRect(),
        track = el.ownerSVGElement.querySelector(".cms-track").getBoundingClientRect();
      const left = box.left + (edge === "middle" ? box.width / 2 : 0) - track.left;
      return ((edge === "width" ? box.width : left) / track.width) * 100;
    }, side);
  expect(await share(touch, ".cms-touch", "width")).toBeCloseTo(SCORED.touch_close, 0);
  expect(await share(touch, ".cms-near", "width")).toBeCloseTo(SCORED.touch_near, 0);
  expect(await share(touch, ".cms-base", "middle")).toBeCloseTo(SCORED.touch_baseline, 0);
  // an edge of 7 points or more is written bright, as the picture writes it
  await expect(cellOf(page, i, "Edge")).toHaveText("+7");
  await expect(cellOf(page, i, "Edge")).toHaveClass(/cms-strong/);
  const hold = cellOf(page, i, "Hold if touched");
  await expect(hold).toHaveText("51%");
  expect(await share(hold, ".cms-hold", "width")).toBeCloseTo(SCORED.hold_if_touched, 0);
  // a score not known says why on hover, never a number: this capture holds no live price
  const blank = 0;
  for (const [head, reason] of [
    ["Probability of touch", "touch_reason"],
    ["Edge", "touch_reason"],
    ["Hold if touched", "hold_if_touched_reason"],
  ]) {
    expect(front.rows[blank][reason]).toBeTruthy();
    await expect(cellOf(page, blank, head)).toHaveText("-");
    await expect(cellOf(page, blank, head)).toHaveAttribute("title", front.rows[blank][reason]);
  }
  // past the first view the context is drawn in the score's place
  await openMatrix(page);
  await expect(page.locator("#cmFrame thead tr").nth(1).locator("th").first()).toContainText(
    HEADS[0],
  );
});

test("the strikes follow what must trade; the kind of move follows them (message 186)", async ({
  page,
}) => {
  await mockPriceSocket(page, [], undefined, { confluence: SPY_PANELS.confluence });
  await openMatrix(page);
  const top = (id) => page.locator(id).evaluate((el) => el.getBoundingClientRect().top);
  // Now and Ahead, to the close lead, the strikes under them (the picture the operator agreed,
  // message 282); then the road, the ledger line by line and the kind of move
  const tops = [
    await top("#cmAhead"),
    await top("#cmFrame"),
    await top("#cmRoad"),
    await top("#cmMust"),
    await top(".cm-headline"),
  ];
  expect(tops).toEqual([...tops].sort((a, b) => a - b));
  // every strike row is on a 1920 by 1080 screen, no scrolling: on the agreed page, the first
  // view (message 307); past it the context columns stand under the same Now and Ahead
  await page.setViewportSize({ width: 1920, height: 1080 });
  await page.evaluate(() => window.EdShell.setScope("auto"));
  await expect(page.locator("#cmFrame thead tr").nth(1).locator("th")).toHaveCount(
    FIRST_HEADS.length,
  );
  await expect(page.locator("#cmRows tr[data-i]").last()).toBeInViewport({ ratio: 1 });
});

test("the headline says what must trade by the close, and the band the book at the price", async ({
  page,
}) => {
  // SPY's matrix as the route served it on its two-day capture: every word and number served
  const body = SPY_PANELS.confluence;
  const owed = body.obligations;
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  expect(owed.by_close_text).toMatch(/^Must (buy|sell) \$/);
  await expect(page.locator("#cmMust .cm-net")).toContainText(owed.by_close_text);
  expect(owed.stalls_text).toBeNull();
  const tiles = page.locator("#cmMust .cm-tile b");
  await expect(tiles).toHaveText(
    // no strike of the capture reads Stalls: that tile is a dash
    [owed.pressure_score_text, "-", owed.runs_text],
  );
  // the score's bar: left of the middle to sell, right of it to buy, its length the score of 100
  const side = owed.pressure_score > 0 ? ".pos" : ".neg";
  const width = await page
    .locator("#cmMust .cm-tile .cm-half" + side + " i")
    .evaluate((el) => parseFloat(el.style.width));
  expect(width).toBeCloseTo(Math.abs(owed.pressure_score), 1);
  // the score's parts, each with its own score, under it; and the day's option flow, which this
  // capture holds no sided trade of: a dash that says why (operator, message 191)
  expect(owed.pressure_parts_text).toMatch(
    /^by the close [+-]\d+ · 1 of 2 parts known, equal weight$/,
  );
  await expect(page.locator("#cmPressureParts")).toHaveText(owed.pressure_parts_text);
  expect(owed.option_flow_text).toBeNull();
  await expect(page.locator("#cmOptionFlow")).toHaveText(
    "Option flow today: -" +
      (owed.option_flow_known_text ? " · " + owed.option_flow_known_text : ""),
  );
  await expect(page.locator("#cmOptionFlow")).toHaveAttribute("title", owed.option_flow_reason);
  const lines = page.locator("#cmMust .cm-line");
  await expect(lines).toHaveCount(owed.lines.length);
  for (const [k, line] of owed.lines.entries()) {
    await expect(lines.nth(k).locator("span").first()).toHaveText(line.owed_by);
    // a line not known is a dash
    await expect(lines.nth(k).locator("b")).toHaveText(line.owed === null ? "-" : line.owed_text);
    if (line.owed_reason) await expect(lines.nth(k)).toHaveAttribute("title", line.owed_reason);
  }
  // Schwab's fund answer is not in this capture: a dash that says why, never a number
  const funds = owed.lines.findIndex((l) => l.owed_by === "Leveraged funds, rebalancing (est.)");
  expect(owed.lines[funds].owed_text).toBeNull();
  await expect(lines.nth(funds).locator("b")).toHaveText("-");
  // the net against a normal close, in the program's words (message 187)
  expect(owed.by_close_share_text).toMatch(/^That is \d+% of what the last 30 minutes/);
  await expect(page.locator("#cmMust p").first()).toHaveText(owed.by_close_share_text);
  // the band at the price: the dollars resting on Schwab's NYSE and Nasdaq books of the capture,
  // with the book's time and age, in the program's words
  expect(owed.book_text).toMatch(
    /^\$[\d.]+[KMB] resting to buy · \$[\d.]+[KMB] resting to sell · /,
  );
  await expect(page.locator("#cmBook")).toHaveText("Price is here · " + owed.book_text);
  // MRVL's capture holds no stock book: the band says "-" and why
  const none = served(FRONT);
  expect(none.obligations.book_text).toBeNull();
  await mockPriceSocket(page, [], undefined, { confluence: none });
  await openMatrix(page);
  await expect(page.locator("#cmBook")).toHaveText("Price is here · -");
  await expect(page.locator("#cmBook")).toHaveAttribute("title", none.obligations.book_reason);
});

// AGENTS rule 5: the confluence panel as the real code serves it on SPY's 2026-10-22 close
// publication, its 16:39 print the last price and the daemon's connection ended, read at 18:00
// (tests/test_level_crosses_wire.py keeps this file equal to the program's answer); the price row
// of that print as the daemon serves it then: OFFLINE, its trade time and age
const STOPPED = require("../fixtures/real_spy_confluence_at_a_stopped_price_2026_10_22.json");
const STOPPED_ROW = priceRow("SPY", 773.1269, {
  feed_live: false,
  feed_label: "OFFLINE",
  outage: "Schwab's stock quotes feed down during After-Hours",
  TRADE_TIME_MILLIS_text: "Thu 10/22 03:39 PM CT",
  trade_age_text: "1h 21m",
});

// SPY's matrix at its stopped price: the price's line over the context columns and the SPOT card
// are drawn past the first view (Wider), which `scope` picks; "auto" is the agreed page, whose
// price is a row of its table (message 307)
async function openSpyMatrix(page, rows, scope = "wider") {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  const sock = await mockPriceSocket(page, rows, undefined, {
    confluence: (key) => (key === "SPY" ? STOPPED : undefined), // another ticker's is not sent
  });
  await page.addInitScript((picked) => {
    localStorage.setItem("ed_ticker", "SPY");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "confluence");
    localStorage.setItem("ed_scope", picked);
  }, scope);
  await page.goto("/");
  return { sock, errs };
}

// where the price line sits, against the middles of the two rows whose strikes hold `price`,
// worked out here from the drawn rows and the served strikes
async function expectedTop(page, price) {
  const mids = await page.locator("#cmRows tr[data-i]").evaluateAll((trs) => {
    const top = document.getElementById("cmWrap").getBoundingClientRect().top;
    return trs.map((tr) => {
      const r = tr.getBoundingClientRect();
      return r.top - top + r.height / 2;
    });
  });
  const strikes = STOPPED.rows.map((r) => r.strikePrice);
  const k = strikes.findIndex(
    (s, i) => i + 1 < strikes.length && s >= price && price >= strikes[i + 1],
  );
  expect(k).toBeGreaterThanOrEqual(0);
  return mids[k] + ((strikes[k] - price) / (strikes[k] - strikes[k + 1])) * (mids[k + 1] - mids[k]);
}

test("a price that has stopped marks the spot not live with its time and age", async ({ page }) => {
  // the price is one line at its place between the two strikes, drawn from the header's own row
  // (one producer): its price, and while not live dashed, with the row's word, time and age
  await holdClock(page); // the push's silence comes only when the test moves the page's time
  const { errs } = await openSpyMatrix(page, [STOPPED_ROW]);
  const line = page.locator("#cmSpot");
  await expect(line).toBeVisible();
  await expect(page.locator("#hPx")).toHaveText("773.13");
  await expect(line.locator("span")).toHaveText("773.13");
  await expect(line.locator("span")).toHaveClass(/stale/);
  const said =
    "OFFLINE: Schwab's stock quotes feed down during After-Hours · last trade Thu 10/22 03:39 PM CT · 1h 21m";
  await expect(line.locator("span")).toHaveAttribute("title", said);
  expect(await line.evaluate((el) => getComputedStyle(el).borderTopStyle)).toBe("dashed");
  const top = await line.evaluate((el) => parseFloat(el.style.top));
  expect(Math.abs(top - (await expectedTop(page, 773.1269)))).toBeLessThan(0.5);
  // the SPOT card is the same row's: its price, and the row's words beneath
  const card = page.locator("#cmBody .stat").filter({ hasText: "SPOT" });
  await expect(card.locator("strong")).toHaveText("773.13");
  await expect(card.locator("small")).toHaveText(said);
  // no price of the panel's own anywhere: no row inserted among the strikes
  await expect(page.locator("#cmRows tr")).toHaveCount(STOPPED.rows.length);
  expect(errs).toEqual([]);
});

// the price row as live_price_rows serves it while Schwab has sent this ticker no trade since the
// program started (its sign-in refused): no price, no trade time, the feed's word and why
const UNSENT_ROW = {
  ticker: "SPY",
  LAST_PRICE: null,
  LAST_PRICE_text: null,
  spot_source: null,
  feed_live: false,
  feed_label: "OFFLINE",
  outage: "Schwab's stock quotes feed down during Closed",
  TRADE_TIME_MILLIS_text: null,
  trade_age_text: null,
  trade_said: "no trade sent",
};

test("a price never received says why once, and that no trade was sent", async ({ page }) => {
  const { errs } = await openSpyMatrix(page, [UNSENT_ROW]);
  const card = page.locator("#cmBody .stat").filter({ hasText: "SPOT" });
  await expect(card.locator("strong")).toHaveText("-");
  await expect(card.locator("small")).toHaveText(
    "OFFLINE: Schwab's stock quotes feed down during Closed · no trade sent",
  );
  expect(errs).toEqual([]);
});

test("a new price moves only its line; the rows hold, and a price past them hides it", async ({
  page,
}) => {
  const strikes = STOPPED.rows.map((r) => r.strikePrice);
  const { sock, errs } = await openSpyMatrix(page, [priceRow("SPY", 773.1269)]);
  const line = page.locator("#cmSpot");
  await expect(line).toBeVisible();
  await expect(line.locator("span")).not.toHaveClass(/stale/);
  // the page asks again with the centre the rows were served on, so the next answers hold them
  await expect
    .poll(() =>
      sock.subscribes.some(
        (s) =>
          s.panels && s.panels.confluence && s.panels.confluence.centre === STOPPED.view.centre,
      ),
    )
    .toBe(true);
  // mark one drawn row: a redraw would replace it
  await page.locator('#cmRows tr[data-i="0"]').evaluate((tr) => (tr.dataset.kept = "yes"));
  const moved = (strikes[1] + strikes[2]) / 2;
  sock.quotes([priceRow("SPY", moved)]);
  await expect(page.locator("#hPx")).toHaveText(decimals(moved, 2));
  await expect(line.locator("span")).toHaveText(decimals(moved, 2));
  await expect
    .poll(async () =>
      Math.abs(
        (await line.evaluate((el) => parseFloat(el.style.top))) - (await expectedTop(page, moved)),
      ),
    )
    .toBeLessThan(0.5);
  await expect(page.locator('#cmRows tr[data-i="0"]')).toHaveAttribute("data-kept", "yes");
  // a price above every row shown: no line drawn at a wrong place
  sock.quotes([priceRow("SPY", strikes[0] + 5)]);
  await expect(line).toBeHidden();
  expect(errs).toEqual([]);
});

test("on the agreed page the price is a dashed row among the strikes, with its tag and message", async ({
  page,
}) => {
  // message 307, the picture: the price is one thin dashed row of the table, between the two
  // strikes that hold it, the header's own price in its tag (one producer) and one line of
  // served words; while not live the tag says so with the row's word, time and age
  await holdClock(page);
  const strikes = STOPPED.rows.map((r) => r.strikePrice);
  const { sock, errs } = await openSpyMatrix(page, [STOPPED_ROW], "auto");
  const line = page.locator("#cmSpot");
  await expect(line).toBeVisible();
  const tag = line.locator(".cms-tag");
  await expect(tag).toHaveText("773.13");
  await expect(tag).toHaveClass(/stale/);
  await expect(tag).toHaveAttribute(
    "title",
    "OFFLINE: Schwab's stock quotes feed down during After-Hours · last trade Thu 10/22 03:39 PM CT · 1h 21m",
  );
  expect(
    await line.locator(".cms-pl").evaluate((el) => getComputedStyle(el, "::before").borderTopStyle),
  ).toBe("dashed");
  const owed = STOPPED.obligations;
  // the session is over, so no ruler is served: its place holds a dash and the served reason
  expect(STOPPED.ruler).toBeNull();
  const noRuler = page.locator("#cmRuler");
  await expect(noRuler).toHaveText("- " + owed.lean_reason);
  await expect(noRuler).toHaveAttribute("title", owed.lean_reason);
  await expect(noRuler.locator("svg")).toHaveCount(0);
  await expect(page.locator("#cmAhead .cms-facts")).toBeVisible();
  await expect(page.locator("#cmBook")).toHaveText(
    "Price is here, order flow imbalance " +
      dash(owed.quote_flow_text) +
      " in the last minute, net hedging flow to the close worth " +
      dash(owed.drift_dollars_text) +
      " est.",
  );
  // its place: under the last strike above the price, over the first strike under it
  const around = (price) => {
    const under = strikes.findIndex((s) => s < price);
    return [String(under - 1), String(under)];
  };
  const beside = () =>
    line.evaluate((tr) => [
      tr.previousElementSibling.getAttribute("data-i"),
      tr.nextElementSibling.getAttribute("data-i"),
    ]);
  expect(await beside()).toEqual(around(773.1269));
  // no strike's row is the price's: every strike is drawn, and the price's row is one more
  await expect(page.locator("#cmRows tr[data-i]")).toHaveCount(STOPPED.rows.length);
  await expect(page.locator("#cmRows tr")).toHaveCount(STOPPED.rows.length + 1);
  // a new price moves only that row: the strikes' rows hold, and a price past them hides it
  await page.locator('#cmRows tr[data-i="0"]').evaluate((tr) => (tr.dataset.kept = "yes"));
  const moved = (strikes[1] + strikes[2]) / 2;
  sock.quotes([priceRow("SPY", moved)]);
  await expect(tag).toHaveText(decimals(moved, 2));
  await expect(tag).not.toHaveClass(/stale/);
  await expect.poll(beside).toEqual(around(moved));
  await expect(page.locator('#cmRows tr[data-i="0"]')).toHaveAttribute("data-kept", "yes");
  sock.quotes([priceRow("SPY", strikes[0] + 5)]);
  await expect(line).toBeHidden();
  expect(errs).toEqual([]);
});

// The matrix's own state, no strike chosen, is said in the words served with the page
// (server.PAGE_WORDS choose_strike); a strike chosen, its heading is the row's served sentence
// (heading_said). INDUCED: the served list words the prompt otherwise, and the first panel holds
// no row, so none is chosen.
test("with no strike chosen the served prompt; once chosen, the row's served heading", async ({
  page,
}) => {
  await page.route(/\/$/, async (route) => {
    const served = await route.fetch();
    const html = (await served.text()).replace(
      /&quot;choose_strike&quot;: &quot;.*?&quot;/,
      "&quot;choose_strike&quot;: &quot;SERVED: choose a strike&quot;",
    );
    await route.fulfill({ response: served, body: html });
  });
  let rowsSent = false;
  const sock = await mockPriceSocket(page, [], undefined, {
    confluence: (key, params) =>
      rowsSent
        ? served(params.expirationDate)
        : Object.assign({}, served(params.expirationDate), { rows: [] }),
  });
  await openMatrix(page);
  await expect(page.locator("#cmDetail")).toContainText("SERVED: choose a strike");
  rowsSent = true;
  sock.changed("confluence");
  const rows = served(FRONT).rows;
  await expect(page.locator('#cmBody tbody tr[data-i="1"]')).toBeVisible();
  await page.locator('#cmBody tbody tr[data-i="1"]').click();
  await expect(page.locator("#cmDetail h2")).toHaveText(rows[1].heading_said);
});

test("the matrix redraws its served tags and readings as the chain updates, keeping the expiry", async ({
  page,
}) => {
  const errs = [];
  const expiries = [];
  page.on("pageerror", (e) => errs.push(e.message));
  page.on("console", (m) => {
    if (m.type() === "error" && !/WebSocket|EventSource|Failed to load resource/.test(m.text()))
      errs.push(m.text());
  });
  // the expiry each confluence panel sent was asked with (none: the program's front one)
  const sock = await mockPriceSocket(page, [], undefined, {
    confluence: (key, params) => {
      expiries.push(params.expirationDate);
      return served(params.expirationDate);
    },
  });
  const confluenceAsks = () => sock.subscribes.map((s) => JSON.stringify(s.panels.confluence));
  // the page's ask once its rows are served: again, with the centre they were served on
  const held = (expiry) =>
    JSON.stringify({ expirationDate: expiry, lookback: null, centre: served(expiry).view.centre });
  await openMatrix(page);
  const body = served(FRONT);
  const rows = body.rows;
  await expect
    .poll(() => confluenceAsks().at(-1))
    .toBe(JSON.stringify({ expirationDate: null, lookback: null, centre: body.view.centre }));
  await expect(page.locator("#cmBody")).toContainText(rows[0].strikePrice_text);
  await expect(page.locator("#cmBody td", { hasText: /^-$/ }).first()).toBeVisible();
  // the agreed page's one heading (message 307), and no other
  await expect(page.locator("#cmBody h1")).toHaveText(body.ticker + " Confluence");
  // served: the day of the expirationDate, as the program writes it
  await expect(page.locator("#cmBody .cm-exp")).toHaveText("Expiry " + body.expirationDate_text);
  expect(body.expirationDate_text).toBe("10/09/2026");
  await expect(page.locator("#cmBody select")).toHaveCount(0); // no dropdown of its own
  // each served tag on the row the program placed it, its served words on hover
  const tagged = rows.map((r, i) => [r, i]).filter(([r]) => r.tags.length);
  expect(tagged.length).toBeGreaterThan(0);
  for (const [r, i] of tagged) {
    const tags = cellOf(page, i, "Key levels here").locator(".cm-tag");
    await expect(tags).toHaveText(r.tags.map((t) => t.text));
    await expect(tags.first()).toHaveAttribute("title", r.tags[0].hover);
  }
  for (const lv of body.levels_above) {
    await expect(page.locator("#cmAbove")).toContainText(lv.text);
  }
  for (const lv of body.levels_below) {
    await expect(page.locator("#cmBelow")).toContainText(lv.text);
  }
  const font = await page.locator(".cm-page").evaluate((el) => getComputedStyle(el).fontSize);
  expect(font).toBe("13px");
  const opened = expiries.length;
  expect(opened).toBeGreaterThan(0);

  // a strike clicked: its served readings and their words
  const row = rows.find((r) => r.oi_hover && r.standing_pressure_hover);
  await page.locator('#cmBody tbody tr[data-i="' + rows.indexOf(row) + '"]').click();
  const standing = page.locator("#cmDetail .cm-facts dd").first();
  const openInterest = page.locator("#cmDetail .cm-leg").first();
  await expect(standing).toHaveText(row.standing_pressure_text);
  await expect(standing).toHaveAttribute("title", row.standing_pressure_hover);
  await expect(openInterest).toHaveAttribute("title", row.oi_hover);
  await expect(openInterest.locator("b")).toHaveText(countsSaid(row.oi_legs));

  // the panel sent again: the front expiry stays (the page asked All Expirations, null: the
  // program's front one), and so does the strike clicked
  sock.changed("confluence");
  await expect.poll(() => expiries.length).toBe(opened + 1);
  expect(expiries[expiries.length - 1]).toBeNull();
  await expect(page.locator("#cmBody .cm-exp")).toHaveText("Expiry " + body.expirationDate_text);
  await expect(openInterest).toHaveAttribute("title", row.oi_hover);

  // the one expiry dropdown's choice is the matrix's: asked around the price, then with the
  // centre its rows were served on
  await page.evaluate((e) => window.EdShell.setExpiry(e), NEXT);
  await expect.poll(() => expiries[expiries.length - 1]).toBe(NEXT);
  await expect.poll(() => confluenceAsks().at(-1)).toBe(held(NEXT));
  await expect.poll(() => expiries.filter((e) => e === NEXT).length).toBe(2);
  const picked = expiries.length;

  sock.changed("confluence");
  await expect.poll(() => expiries.length).toBe(picked + 1);
  expect(expiries[expiries.length - 1]).toBe(NEXT);
  const next = served(NEXT).expirationDate_text;
  await expect(page.locator("#cmBody .cm-exp")).toHaveText("Expiry " + next);

  // the view opened again asks for the same panel of the same expiry: nothing new is asked or sent
  const asks = confluenceAsks();
  expect(asks[asks.length - 1]).toBe(held(NEXT));
  await page.getByRole("button", { name: "Confluence Matrix" }).click();
  // then a marker the page sends on the same socket: a subscribe the click caused would arrive
  // before it (one socket keeps its messages' order), so the marker's is the first after the
  // click, by its cause and never a stopwatch (.claude/rules/tests.md)
  await page.evaluate(() => window.EdShell.showPanel("marker", {}));
  const marker = () => sock.subscribes.findIndex((s) => "marker" in s.panels);
  await expect.poll(marker).toBeGreaterThan(-1);
  expect(marker()).toBe(asks.length);
  expect(confluenceAsks().at(-1)).toBe(asks[asks.length - 1]);
  expect(expiries.length).toBe(picked + 1);
  await expect(page.locator("#cmBody .cm-exp")).toHaveText("Expiry " + next);
  expect(errs).toEqual([]);
});

test("a chosen expiry that has passed is said, never another expiry's matrix", async ({ page }) => {
  const asked = [];
  let afterItPassed = false;
  const sock = await mockPriceSocket(page, [], undefined, {
    confluence: (key, params) => {
      asked.push(params.expirationDate);
      return afterItPassed ? FX.front_passed : served(params.expirationDate);
    },
  });
  await openMatrix(page);
  await page.evaluate((e) => window.EdShell.setExpiry(e), FRONT);
  await expect.poll(() => asked[asked.length - 1]).toBe(FRONT);
  await expect(page.locator("#cmBody")).toContainText(served(FRONT).rows[0].strikePrice_text);
  afterItPassed = true;
  const before = asked.length;
  sock.changed("confluence");
  await expect.poll(() => asked.length).toBe(before + 1);
  expect(asked[asked.length - 1]).toBe(FRONT);
  // the program's answer on Sunday for Friday's expiry: why, and no rows of the next one
  expect(FX.front_passed.available).toBe(false);
  await expect(page.locator("#cmBody")).toContainText(FX.front_passed.reason);
  await expect(page.locator("#cmRows tr")).toHaveCount(0);
});

// the regime card's value, as drawn
const regimeCell = (page) =>
  page.locator("#cmBody .stat", { hasText: "GAMMA REGIME" }).locator("strong");

test("the regime card says MRVL's regime in the served words and tone", async ({ page }) => {
  // MRVL's real answer: net GEX at the price is positive
  const body = served(FRONT);
  const card = body.cards.find((c) => c.label === "GAMMA REGIME");
  expect([card.value_text, card.tone]).toEqual(["Positive gamma", "pos"]);
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  await expect(regimeCell(page)).toHaveText("Positive gamma");
  await expect(regimeCell(page)).toHaveClass(/pos/);
});

// INDUCED: MRVL's answer with each other word and tone the server serves on the card, then words
// the page has never held: the card draws the served words and picks none
for (const [words, tone] of [
  ["Negative gamma", "neg"],
  ["unavailable", null],
  ["as only the server says", null],
]) {
  test(`the regime card draws the served words ${words}`, async ({ page }) => {
    const body = served(FRONT);
    const cards = body.cards.map((c) =>
      c.label === "GAMMA REGIME" ? Object.assign({}, c, { value_text: words, tone: tone }) : c,
    );
    await mockPriceSocket(page, [], undefined, {
      confluence: Object.assign({}, body, { cards: cards }),
    });
    await openMatrix(page);
    await expect(regimeCell(page)).toHaveText(words);
  });
}

test("a look-back picked is asked for, and the served one is drawn on with its start", async ({
  page,
}) => {
  const asked = [];
  // the program's answer at each look-back asked: the served body, its choice marked on as the
  // program marks it (push.confluence._lookback), its start as served
  await mockPriceSocket(page, [], undefined, {
    confluence: (key, params) => {
      asked.push(params.lookback);
      const body = served(FRONT);
      const chosen = params.lookback || body.lookback.chosen;
      return Object.assign({}, body, {
        lookback: Object.assign({}, body.lookback, {
          chosen: chosen,
          choices: body.lookback.choices.map((c) =>
            Object.assign({}, c, { on: c.choice_key === chosen }),
          ),
        }),
      });
    },
  });
  await openMatrix(page);
  const picker = page.locator("#cmBody .cm-lookback");
  await expect(picker.locator("button.on")).toHaveText("5 min");
  await expect(picker.locator("small")).toHaveText(served(FRONT).lookback.start_text);
  await picker.getByRole("button", { name: "15 min" }).click();
  await expect.poll(() => asked[asked.length - 1]).toBe("15");
  await expect(picker.locator("button.on")).toHaveText("15 min");
});

test("the headline says the kind of move in the served words, untested", async ({ page }) => {
  const body = served(FRONT);
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  const headline = body.kind_of_move;
  await expect(page.locator("#cmBody .cm-kind")).toContainText(headline.text);
  await expect(page.locator("#cmBody .cm-kind")).toHaveClass(new RegExp(headline.tone));
  await expect(page.locator("#cmBody .cm-record")).toContainText("untested");
});

// operator, message 148: the picture under the headline. SPY's matrix as the route served it on
// its two-day capture (fixtures/panels_spy_two_day.json): every place is the served percent.
test("the price map draws the served places and every key level's name whole", async ({ page }) => {
  const body = SPY_PANELS.confluence;
  const map = body.price_map;
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  const drawn = page.locator("#cmBody .cm-map");
  await expect(drawn).toHaveCount(1);
  // a drawn place is the served percent, to the four decimals the browser keeps of a style
  const placed = async (css, side, served) => {
    const drawnAt = await drawn
      .locator(css)
      .evaluateAll((els, s) => els.map((el) => parseFloat(el.style[s])), side);
    expect(drawnAt.length).toBe(served.length);
    for (const [k, at] of served.entries()) expect(drawnAt[k]).toBeCloseTo(at, 3);
  };
  await placed(".cm-map-price", "left", [map.price_at_pct]);
  // the gamma zones, in the served words and tones, and the expected range in its served words
  expect(map.gamma_zones.length).toBe(2);
  await placed(
    ".cm-zone",
    "left",
    map.gamma_zones.map((z) => z.from_pct),
  );
  await placed(
    ".cm-zone",
    "width",
    map.gamma_zones.map((z) => z.width_pct),
  );
  for (const [k, zone] of map.gamma_zones.entries()) {
    await expect(drawn.locator(".cm-zone").nth(k)).toHaveText(zone.span_said);
    await expect(drawn.locator(".cm-zone").nth(k)).toHaveClass(new RegExp(zone.span_tone));
  }
  await expect(drawn.locator(".cm-range")).toHaveAttribute("title", map.expected_range.span_said);
  await expect(drawn.locator("figcaption")).toContainText(map.expected_range.span_said);
  // each side's highest-pressure strike, as tall as its served score, and the summary's line
  await placed(
    ".cm-size",
    "height",
    map.sizes.map((s) => s.height_pct),
  );
  await expect(page.locator("#cmPressure")).toHaveText(body.pressure_summary);
  // every key level: on the map under its own tick, or named past the end it lies beyond
  expect(map.map_levels.length).toBeGreaterThan(5);
  const levelsAt = map.map_levels.map((lv) => lv.at_pct);
  await placed(".cm-level", "left", levelsAt);
  await placed(".cm-level-tick", "left", levelsAt);
  for (const [k, level] of map.map_levels.entries()) {
    await expect(drawn.locator(".cm-level").nth(k)).toHaveText(level.mark_said);
    await expect(drawn.locator(".cm-level").nth(k)).toHaveAttribute("title", level.mark_hover);
  }
  const past = [...map.levels_low, ...map.levels_high];
  expect(past.length).toBe(1);
  await expect(drawn.locator(".cm-past")).toHaveCount(past.length);
  await expect(drawn.locator(".cm-past").first()).toContainText(past[0].text);
  // no name runs into another: one that would is on the next line down
  const boxes = await drawn
    .locator(".cm-level")
    .evaluateAll((els) => els.map((el) => el.getBoundingClientRect().toJSON()));
  for (const [i, a] of boxes.entries()) {
    for (const b of boxes.slice(i + 1)) {
      const apart =
        a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
      expect(apart, JSON.stringify([a, b])).toBe(true);
    }
  }
  // with no map served (MRVL's capture: no implied move) none is drawn
  await mockPriceSocket(page, [], undefined, { confluence: served(FRONT) });
  await openMatrix(page);
  expect(served(FRONT).price_map).toBeNull();
  await expect(page.locator("#cmBody .cm-kind")).toBeVisible();
  await expect(page.locator("#cmBody .cm-map")).toHaveCount(0);
});

// operator, messages 153 and 156: with the price map served nothing it draws is drawn again (no
// card of the price, the regime or the flip, no strip of levels past the rows), and the selected
// strike is a picture. SPY's matrix as the route served it on its two-day capture.
test("with a map the repeats are gone and the selected strike is drawn as bars", async ({
  page,
}) => {
  const body = SPY_PANELS.confluence;
  await mockPriceSocket(page, [priceRow("SPY", 757.07)], undefined, { confluence: body });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "confluence");
    localStorage.setItem("ed_scope", "wider"); // the full price map is drawn past the first view
  });
  await page.goto("/");
  await expect(page.locator("#cmBody .cm-map")).toHaveCount(1);
  await expect(page.locator("#cmBody .stat")).toHaveCount(0);
  await expect(page.locator("#cmAbove .cm-past, #cmBelow .cm-past")).toHaveCount(0);
  await expect(page.locator("#cmBody .legend")).toHaveCount(0);
  // the cards the map does not draw are said under it, each its served words; the price's own
  // words (its trade time, or why it is not live) are there too
  const kept = body.cards.filter((c) => !c.on_price_map);
  expect(body.cards.filter((c) => c.on_price_map).map((c) => c.label)).toEqual([
    "SPOT",
    "GAMMA REGIME",
    "GAMMA FLIP",
  ]);
  expect(kept.length).toBe(2);
  const facts = page.locator("#cmBody .cm-map .cm-fact");
  await expect(facts).toHaveCount(kept.length);
  for (const [k, card] of kept.entries()) {
    await expect(facts.nth(k)).toContainText(card.label);
    await expect(facts.nth(k).locator("b")).toHaveText(card.value_text);
    await expect(facts.nth(k)).toContainText(card.sub);
    await expect(facts.nth(k)).toHaveAttribute("title", card.hover);
  }
  await expect(page.locator("#cmBody .cm-map [data-live-price]")).toHaveText("757.07");
  await expect(page.locator("#cmBody .cm-map [data-live-price-when]")).not.toHaveText("");
  // a strike clicked: one bar a shown strike, as long as its served net gamma against the
  // column's served peak, on the side of its sign, and the clicked one marked
  const pick = body.rows.findIndex((r) => r.oi_legs && r.volume_legs && r.net_gex > 0);
  expect(pick).toBeGreaterThan(-1);
  await page.locator('#cmRows tr[data-i="' + pick + '"]').click();
  const bars = page.locator("#cmDetail .cm-bar");
  await expect(bars).toHaveCount(body.rows.length);
  await expect(page.locator("#cmDetail .cm-bar.on")).toHaveCount(1);
  await expect(bars.nth(pick)).toHaveClass(/on/);
  for (const [k, r] of body.rows.entries()) {
    await expect(bars.nth(k).locator("span").first()).toHaveText(r.strikePrice_text);
    await expect(bars.nth(k).locator("span").last()).toHaveText(r.net_gex_text);
    const side = r.net_gex > 0 ? ".pos" : ".neg";
    const other = r.net_gex > 0 ? ".neg" : ".pos";
    const width = await bars
      .nth(k)
      .locator(".cm-half" + side + " i")
      .evaluate((el) => parseFloat(el.style.width));
    expect(width).toBeCloseTo((100 * Math.abs(r.net_gex)) / body.peaks.net_gex, 1);
    await expect(bars.nth(k).locator(".cm-half" + other + " i")).toHaveCount(0);
  }
  await expect(page.locator("#cmDetail .cm-bar.at-price")).toHaveCount(
    body.rows.filter((r) => r.spot_line).length,
  );
  // calls against puts: each part of the split bar grows by its served count, the words served
  const row = body.rows[pick];
  // the page's count text is the program's own on hover, digit for digit
  const [calls, puts] = countsSaid(row.oi_legs).split(" / ");
  expect(row.oi_hover).toBe("Open interest: calls " + calls + " · puts " + puts);
  for (const [k, legs] of [row.oi_legs, row.volume_legs].entries()) {
    const leg = page.locator("#cmDetail .cm-leg").nth(k);
    await expect(leg.locator("b")).toHaveText(countsSaid(legs));
    const grown = await leg
      .locator(".cm-split i")
      .evaluateAll((els) => els.map((el) => Number(el.style.flexGrow)));
    expect(grown).toEqual(legs);
    const wide = await leg
      .locator(".cm-split i")
      .evaluateAll((els) => els.map((el) => el.getBoundingClientRect().width));
    expect(wide[0] > wide[1]).toBe(legs[0] > legs[1]);
  }
});

// operator, message 150: "lets see if we can fit on one screen". SPY's matrix as the route served
// it on its two-day capture, in a window 1920 pixels wide: every column is on screen with no
// sideways scroll, and no head or cell is cut. In the page's first font (Arial Narrow) the same
// holds from 1600 pixels, measured by hand; a machine without that font draws a wider one, so
// the width asserted here is the one that holds in either.
for (const width of [1920]) {
  test(`every column fits a ${width}px window, none cut`, async ({ page }) => {
    await page.setViewportSize({ width: width, height: 900 });
    await mockPriceSocket(page, [], undefined, { confluence: SPY_PANELS.confluence });
    await openMatrix(page);
    await expect(page.locator("#cmFrame thead tr").nth(1).locator("th")).toHaveCount(HEADS.length);
    const fit = await page.locator("#cmFrame").evaluate((frame) => ({
      over: frame.scrollWidth - frame.clientWidth,
      cut: Array.from(frame.querySelectorAll("th, td"))
        .filter((c) => c.scrollWidth > c.clientWidth + 1)
        .map((c) => c.innerText),
    }));
    expect(fit.over).toBe(0);
    expect(fit.cut).toEqual([]);
  });
}

// the agreed page, the matrix's first view, of SPY's served panel on one 1920 by 1080 screen
async function openAgreedPage(page) {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await mockPriceSocket(page, [], undefined, { confluence: SPY_PANELS.confluence });
  await openMatrix(page, "auto");
}

// a mark's width, or the place of its middle, along the drawing it is in, in percent
const along = (mark, edge) =>
  mark.evaluate((el, side) => {
    const box = el.getBoundingClientRect(),
      track = el.ownerSVGElement.getBoundingClientRect();
    const middle = box.left + box.width / 2 - track.left;
    return ((side === "width" ? box.width : middle) / track.width) * 100;
  }, edge);

test("the agreed page as the first view; the road and the strip behind Wider (messages 222, 307)", async ({
  page,
}) => {
  const body = SPY_PANELS.confluence,
    owed = body.obligations;
  await openAgreedPage(page);
  // the first view: the agreed page's table, each column whole; Wider draws every other column
  const heads = page.locator("#cmFrame thead tr").nth(1).locator("th");
  await expect(heads).toHaveCount(FIRST_HEADS.length);
  for (let k = 0; k < FIRST_HEADS.length; k++) {
    await expect(heads.nth(k)).toContainText(FIRST_HEADS[k]);
  }
  await expect(page.locator("#cmFrame thead tr").first().locator("th")).toHaveText(FIRST_GROUPS);
  // the dollars to get through a strike are a bar here, as long as they are of the served peak
  const through = body.rows.find((r) => r.to_get_through != null && r.to_get_through > 0);
  expect(
    await along(
      page
        .locator('#cmRows tr[data-i="' + body.rows.indexOf(through) + '"] td')
        .nth(FIRST_HEADS.indexOf("To get through"))
        .locator(".cms-through"),
      "width",
    ),
  ).toBeCloseTo((through.to_get_through / body.peaks.to_get_through) * 100, 0);
  // the heading: the ticker the answer is for (the socket serves it under the one asked, MRVL),
  // and what the matrix reads
  await expect(page.locator("#cmBody h1")).toHaveText("MRVL Confluence");
  await expect(page.locator("#cmMeta")).toHaveText(
    [body.status_text, body.expiry_said, body.to_close_text].join(", "),
  );
  // Now beside Ahead, the into-the-close line under both, the table under it; no column cut
  const boxes = await Promise.all(
    ["#cmNow", "#cmAhead", "#cmInto", "#cmFrame"].map((id) =>
      page.locator(id).evaluate((el) => el.getBoundingClientRect().toJSON()),
    ),
  );
  expect(boxes[0].right).toBeLessThanOrEqual(boxes[1].left);
  expect(boxes[2].top).toBeGreaterThanOrEqual(Math.max(boxes[0].bottom, boxes[1].bottom));
  expect(boxes[3].top).toBeGreaterThanOrEqual(boxes[2].bottom);
  const fit = await page.locator("#cmFrame").evaluate((frame) => ({
    over: frame.scrollWidth - frame.clientWidth,
    cut: Array.from(frame.querySelectorAll("th, td"))
      .filter((c) => c.scrollWidth > c.clientWidth + 1)
      .map((c) => c.innerText),
  }));
  expect(fit).toEqual({ over: 0, cut: [] });
  // the legend names each mark of the table
  await expect(page.locator("#cmBody .cms-key span").first()).toHaveText("probability of touch");
  // every strike row of the agreed page is on one 1920 by 1080 screen, no scrolling
  await expect(page.locator("#cmRows tr[data-i]").last()).toBeInViewport({ ratio: 1 });
  // Wider: the same answer drawn again with the context columns, and under them the road and
  // the strip
  await page.evaluate(() => window.EdShell.setScope("wider"));
  await expect(heads).toHaveCount(HEADS.length);
  // the road: the program's story, one cell a row from the lowest strike, a wall with its served
  // dollars where the read is not Runs, an arrow where it is
  expect(owed.story_text).toBeTruthy();
  await expect(page.locator("#cmStory")).toContainText(owed.story_text);
  const cells = page.locator("#cmRoadPlot .cm-road-cell");
  await expect(cells).toHaveCount(body.rows.length);
  const lowFirst = [...body.rows].reverse();
  for (let k = 0; k < lowFirst.length; k++) {
    const row = lowFirst[k];
    await expect(cells.nth(k).locator(".cm-road-strike")).toHaveText(row.strikePrice_text);
    if (row.hold_read == null) await expect(cells.nth(k).locator(".cm-road-none")).toHaveText("-");
    else if (row.hold_read < 0)
      await expect(cells.nth(k).locator(".cm-run")).toHaveText(row.price_side > 0 ? "»" : "«");
    else await expect(cells.nth(k).locator("b")).toHaveText(row.to_get_through_text);
  }
  expect(lowFirst.some((r) => r.hold_read === -1)).toBe(true);
  expect(lowFirst.some((r) => r.hold_read != null && r.hold_read >= 0)).toBe(true);
  // the strip: each tile the program's words, the selected strike's counts in the page's format
  await expect(page.locator("#cmStripClose b")).toHaveText(owed.by_close_text);
  expect(owed.reach_text).toBeTruthy();
  await expect(page.locator("#cmStripReach b")).toHaveText(owed.reach_text);
  await expect(page.locator("#cmStripAgree .cm-agree")).toHaveText(
    owed.agree.map((a) => a.agree_part),
  );
  const picked = body.rows.find((r) => r.spot_line);
  await expect(page.locator("#cmStripPick")).toContainText("Strike " + picked.strikePrice_text);
  await expect(page.locator("#cmStripPick b").first()).toHaveText(
    picked.volume_legs[0].toLocaleString("en-US"),
  );
});

test("Now on the agreed page: the gamma regime with the amplifier at the price, the order flow and the price response (message 307)", async ({
  page,
}) => {
  const body = SPY_PANELS.confluence,
    owed = body.obligations;
  await openAgreedPage(page);
  // Now beside Ahead, to the close, as the agreed picture draws them. Now: the gamma the price
  // is in with the amplifier at the price in one served line; the order flow imbalance and the
  // price response, which this capture holds no quote change for: "-", why on hover; every word
  // served. The amplifier at the price is the one of the strike nearest it: one of the two
  // rows the price line lies between
  const line = body.rows.findIndex((r) => r.spot_line);
  const here = body.rows.slice(line, line + 2).find((r) => r.amplifier === owed.amplifier);
  expect(here).toBeTruthy();
  expect(owed.gamma_regime_text).toBe("Short gamma, moves " + here.amplifier_text);
  await expect(page.locator("#cmRegime")).toHaveText(owed.gamma_regime_text);
  await expect(page.locator("#cmRegime")).toHaveClass(new RegExp(owed.gamma_regime_tone));
  expect(owed.quote_flow_text).toBeNull();
  await expect(page.locator("#cmFlow")).toHaveText("-");
  await expect(page.locator("#cmFlowBar")).toHaveCount(0);
  await expect(page.locator("#cmFlow").locator("xpath=..")).toHaveAttribute(
    "title",
    owed.quote_flow_reason,
  );
  await expect(page.locator("#cmResponse")).toHaveText("-");
  await expect(page.locator("#cmResponse")).toHaveAttribute("title", owed.price_response_reason);
  // the amplifier's dot stands at its served place along its gauge, in Now and in its row
  expect(owed.gamma_regime_place).toBe(here.amplifier_place);
  expect(await along(page.locator("#cmRegimeDot"), "middle")).toBeCloseTo(
    owed.gamma_regime_place,
    0,
  );
  const dot = page
    .locator('#cmRows tr[data-i="' + body.rows.indexOf(here) + '"] td')
    .nth(FIRST_HEADS.indexOf("Amplifier"))
    .locator(".cms-amp-dot");
  expect(await along(dot, "middle")).toBeCloseTo(here.amplifier_place, 0);
  await expect(dot).toHaveClass(new RegExp(here.amplifier_tone));
});

test("Ahead on the agreed page: the price ruler, the lean, the net hedging flow, the move left and the into-the-close line (message 307)", async ({
  page,
}) => {
  const body = SPY_PANELS.confluence,
    owed = body.obligations;
  await openAgreedPage(page);
  // Ahead's one price ruler: the price's line at its served place, the expected range at its
  // served place and width with its words, each strike named on the axis, each key level's
  // mark at its served place under its served name, and the lean's arrow from the price's line
  // on the side and in the words the program serves
  const ruler = body.ruler;
  const placed = (css, attr) =>
    page
      .locator("#cmRuler " + css)
      .evaluateAll((els, name) => els.map((el) => parseFloat(el.getAttribute(name))), attr);
  expect((await placed(".cms-last", "x1"))[0]).toBeCloseTo(ruler.price_at_pct, 3);
  expect((await placed(".cms-range", "x"))[0]).toBeCloseTo(ruler.expected_range.from_pct, 3);
  expect((await placed(".cms-range", "width"))[0]).toBeCloseTo(ruler.expected_range.width_pct, 3);
  await expect(page.locator("#cmRange")).toHaveText(ruler.expected_range.span_said);
  const ticks = await placed(".cms-tick", "x1");
  expect(ticks.length).toBe(ruler.ticks.length);
  for (const [k, tick] of ruler.ticks.entries()) expect(ticks[k]).toBeCloseTo(tick.at_pct, 3);
  const marks = await placed(".cms-level", "x1");
  expect(ruler.ruler_levels.length).toBeGreaterThan(5);
  expect(marks.length).toBe(ruler.ruler_levels.length);
  const names = page.locator("#cmRulerLevels .cms-level-name");
  for (const [k, level] of ruler.ruler_levels.entries()) {
    expect(marks[k]).toBeCloseTo(level.at_pct, 3);
    await expect(names.nth(k)).toHaveText(level.mark_said + level.mark_hover);
    await expect(names.nth(k).locator("title")).toHaveText(level.mark_hover);
  }
  // no name runs into another: one that would is on the next line down
  const named = await names.evaluateAll((els) =>
    els.map((el) => el.getBoundingClientRect().toJSON()),
  );
  for (const [i, a] of named.entries()) {
    for (const b of named.slice(i + 1)) {
      const apart =
        a.right <= b.left || b.right <= a.left || a.bottom <= b.top || b.bottom <= a.top;
      expect(apart, JSON.stringify([a, b])).toBe(true);
    }
  }
  expect(ruler.lean_text).toBe("lean " + owed.drift_dollars_text);
  await expect(page.locator("#cmLeanArrow text")).toHaveText(ruler.lean_text);
  expect((await placed(".cms-lean", "x"))[0]).toBeCloseTo(ruler.price_at_pct, 3);
  expect(owed.drift_dollars).toBeGreaterThan(0);
  await expect(page.locator("#cmLeanArrow")).toHaveClass(/pos/);
  // under it: the lean as the served odds with the heavier side marked, the net hedging flow
  // in shares and what it is worth a share, and the move left
  expect(owed.lean_up).not.toBeNull();
  await expect(page.locator("#cmLean .cms-big")).toHaveText(
    "up " + owed.lean_up_text + " / down " + owed.lean_down_text,
  );
  await expect(page.locator("#cmLean b")).toHaveText("up " + owed.lean_up_text);
  await expect(page.locator("#cmLean b")).toHaveClass(/pos/);
  await expect(page.locator("#cmHedge .cms-big")).toHaveText(owed.by_close_shares_text);
  await expect(page.locator("#cmDrift")).toHaveText("worth " + owed.drift_dollars_text);
  await expect(page.locator("#cmMoveLeft .cms-big")).toHaveText("± " + owed.move_left_text);
  // the into-the-close line: the regime, Schwab's change on the day, and the leveraged funds,
  // whose answer this capture does not hold: "-", why on hover, and the verdict says so
  expect(owed.into_funds_said).toBeNull();
  await expect(page.locator("#cmInto")).toHaveText(
    "Into the close (from " +
      body.into_from_text +
      ")" +
      owed.into_regime_text +
      ", " +
      owed.REGULAR_MARKET_CHANGE_PERCENT_text +
      " on the day, leveraged funds - est. → " +
      owed.into_verdict_text,
  );
  await expect(page.locator("#cmInto span[title]")).toHaveAttribute(
    "title",
    owed.into_funds_reason,
  );
});

test("each row of the agreed page draws its served cells: the read, the dealers' trade, the key levels and the grade (message 307)", async ({
  page,
}) => {
  const body = SPY_PANELS.confluence;
  await openAgreedPage(page);
  // each row's cells as served: the read's pill, what the dealers trade against a move, the
  // key levels on one line with each named on hover, and a dash with why where not known
  for (const [k, row] of body.rows.entries()) {
    const cells = page.locator('#cmRows tr[data-i="' + k + '"] td');
    const cellAt = (head) => cells.nth(FIRST_HEADS.indexOf(head));
    await expect(cellAt("Strike")).toHaveText(row.strikePrice_text);
    await expect(cellAt("Read")).toHaveText(dash(row.hold_read_text));
    await expect(cellAt("Dealers must")).toHaveText(dash(row.dealer_against_text));
    await expect(cellAt("Key levels")).toHaveText(row.tags_said);
    if (row.tags_hover) await expect(cellAt("Key levels")).toHaveAttribute("title", row.tags_hover);
    // no record of marked sessions yet: the grade is Proving from day one, and says what it
    // rests on (docs/decisions.md, the matrix's grade)
    expect(row.record_grade_text).toBe("Proving");
    await expect(cellAt("Grade")).toHaveText("Proving");
    await expect(cellAt("Grade")).toHaveAttribute("title", row.record_grade_reason);
  }
  expect(body.rows.filter((r) => r.tags.length > 1).length).toBeGreaterThan(0);
});

test("with the market closed the agreed page reads the next session: its close named, the ruler drawn, no next 15 minutes (operator 2026-12-13)", async ({
  page,
}) => {
  // SPY on a Sunday as the server answers it from Friday's close values
  // (tests/test_matrix_closed_market_v1.py): scored to Monday's close, the levels' time and age
  // in the heading
  const body = CLOSED.confluence,
    owed = body.obligations;
  await page.setViewportSize({ width: 1920, height: 1080 });
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page, "auto");
  expect(body.to_close_text).toBe("24 h 50 m to the close, Mon 12/14 03:00 PM CT");
  await expect(page.locator("#cmMeta")).toHaveText(
    [body.status_text, body.expiry_said, body.to_close_text].join(", "),
  );
  // the ruler is drawn, with its range, the lean and the move left: none a dash
  await expect(page.locator("#cmRuler svg")).toHaveCount(1);
  await expect(page.locator("#cmRange")).toHaveText(body.ruler.expected_range.span_said);
  await expect(page.locator("#cmLeanArrow text")).toHaveText(body.ruler.lean_text);
  await expect(page.locator("#cmLean .cms-big")).toHaveText(
    "up " + owed.lean_up_text + " / down " + owed.lean_down_text,
  );
  await expect(page.locator("#cmMoveLeft .cms-big")).toHaveText("± " + owed.move_left_text);
  await expect(page.locator("#cmInto")).toContainText(
    "Into the close (from " + body.into_from_text + ")",
  );
  // each strike's odds of a touch by that close as its bar and number; the next 15 minutes a
  // dash that says why on hover, with no bar: the regular session is closed
  for (const [k, row] of body.rows.entries()) {
    const touch = page
      .locator('#cmRows tr[data-i="' + k + '"] td')
      .nth(FIRST_HEADS.indexOf("Probability of touch"));
    expect(row.touch_near).toBeNull();
    await expect(touch).toHaveText(row.touch_close_text + "%-");
    await expect(touch.locator(".cms-touch")).toHaveCount(1);
    await expect(touch.locator(".cms-near")).toHaveCount(0);
    await expect(touch.locator(".cms-missing")).toHaveAttribute("title", row.touch_reason);
  }
});

test("a ticker switch leaves nothing of the last ticker's matrix", async ({ page }) => {
  await openSpyMatrix(page, []);
  await expect(page.locator("#cmRows tr[data-i]").first()).toBeVisible();
  await page.evaluate(() => window.EdShell.setTicker("QQQ"));
  await expect(page.locator("#cmBody .placeholder")).toHaveText("-");
});

test("a row is chosen by the keyboard as by a click, and a failed answer says the program's own words", async ({
  page,
}) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  // INDUCED: the program could not produce the panel, in live_ui's words for that
  const words = "the program could not produce this panel: RuntimeError: chain lock timed out";
  let failed = false;
  const sock = await mockPriceSocket(page, [], undefined, {
    confluence: (key, params) => (failed ? { failed: words } : served(params.expirationDate)),
  });
  await openMatrix(page);
  const rows = served(FRONT).rows;
  const second = page.locator('#cmBody tbody tr[data-i="2"]');
  const third = page.locator('#cmBody tbody tr[data-i="3"]');
  await expect(second).toBeVisible();
  await second.focus();
  await page.keyboard.press("Enter");
  await expect(second).toHaveClass(/\bselected\b/);
  await expect(page.locator("#cmDetail h2")).toHaveText(rows[2].heading_said);
  await third.focus();
  await page.keyboard.press(" ");
  await expect(third).toHaveClass(/\bselected\b/);
  await expect(second).not.toHaveClass(/\bselected\b/);
  await expect(page.locator("#cmDetail h2")).toHaveText(rows[3].heading_said);
  failed = true;
  sock.changed("confluence");
  await expect(page.locator("#cmBody .placeholder")).toHaveText(words);
  await expect(page.locator("#cmRows tr[data-i]")).toHaveCount(0);
  expect(errs).toEqual([]);
});
