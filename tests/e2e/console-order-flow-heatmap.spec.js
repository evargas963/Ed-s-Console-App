/*
 * Order Flow heatmap draws the served book history and computes nothing (P1-3, PR C, 2026-09-27):
 * the default price window (display_lo/hi), each cell's dominant side and the colour scale's top
 * (max_size) are served; the page places each served cell at its own price and bucket. The payload
 * is the real producer's output over real TSLA book rows (tests/e2e/fixtures/book_heatmap_payload.json,
 * generated from tests/fixtures/real_tsla_book_rows.json). Any page error fails the test.
 */
const { test, expect } = require("./fixtures/test");
const path = require("path");
const { routeWatchlist } = require("./fixtures/watchlist");
const { mockPriceSocket } = require("./fixtures/price_socket");
const { holdClock } = require("./fixtures/settled");
const { decimals } = require("./fixtures/numbers");

const HEAT = require(path.join(__dirname, "fixtures", "book_heatmap_payload.json"));

test("the heatmap paints the served cells, and a click pins a readout, without a page error", async ({
  page,
}) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  page.on("console", (m) => {
    if (m.type() === "error" && !/WebSocket|EventSource|Failed to load resource/.test(m.text()))
      errs.push(m.text());
  });
  await routeWatchlist(page, ["TSLA"]);
  await mockPriceSocket(page, [], undefined, { book_heatmap: HEAT });
  // the payload is the producer's for NASDAQ_BOOK: the page shows the venue it asked, so it asks that one
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "order-flow");
    localStorage.setItem("ed_sub", "heatmap");
    localStorage.setItem("ed_book_venue", "NASDAQ_BOOK");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  // drawn on the one shared chart (ed-tv-chart.js), every served cell handed to it
  const plot = page.locator("#ofhBody .ofh-plot");
  await expect(plot.locator("canvas").first()).toBeVisible();
  // the caption as served, whole (history.book_heatmap_for_ticker window_said: the count, and
  // time_et.ct_label of each end)
  await expect(page.locator("#ofhBody .ofh-foot")).toHaveText(HEAT.window_said);
  expect(HEAT.window_said).toContain("Fri 09/25 06:55 PM CT – Fri 09/25 07:00 PM CT");
  await expect
    .poll(() => page.evaluate(() => window.EdBookHeatmap.state().heatCells))
    .toBe(HEAT.cells.length);
  // the time axis and the crosshair read each bucket's served labels; the page formats no time
  expect(await page.evaluate(() => window.EdBookHeatmap.state().firstTime)).toEqual({
    day: HEAT.bucket_ticks[0][2],
    crosshair: HEAT.bucket_ct[0],
  });
  expect(HEAT.bucket_ticks[0][2]).toBe("Sep 25");
  await expect
    .poll(() =>
      plot.evaluate((p) => {
        let green = 0,
          red = 0;
        p.querySelectorAll("canvas").forEach((c) => {
          const d = c.getContext("2d").getImageData(0, 0, c.width, c.height).data;
          for (let i = 0; i < d.length; i += 4) {
            if (d[i + 1] > 120 && d[i + 1] > d[i] + 40) green++;
            if (d[i] > 150 && d[i] > d[i + 1] + 60) red++;
          }
        });
        return green + red;
      }),
    )
    .toBeGreaterThan(0); // served cells drawn in their side's colour
  // a click pins the chart's readout (the TradingView standard every chart shares): price, bid, ask
  const box = await plot.boundingBox();
  await page.mouse.click(box.x + box.width * 0.5, box.y + box.height * 0.5);
  await expect(plot.locator(".tvc-pin")).toBeVisible();
  await expect(plot.locator(".tvc-pin")).toContainText("Bid size");
  // pinned on a served cell, the readout is that cell's: its bucket's served time
  // (history.book_heatmap_for_ticker's bucket_ct) and its served size. The cell is hit in pixels:
  // a book's levels sit a cent apart in a window dollars wide, each drawn at least a pixel tall
  const st = await page.evaluate(() => window.EdBookHeatmap.state());
  const t = Math.round((st.pinned.time - HEAT.since_ts) / HEAT.bucket_sec);
  const mid = (st.priceTop + st.priceBottom) / 2;
  const cell = HEAT.cells
    .filter(
      (c) =>
        c.bucket === t &&
        c.BIDS_TOTAL_VOLUME != null &&
        c.level_price < st.priceTop &&
        c.level_price > st.priceBottom,
    )
    .sort((a, b) => Math.abs(a.level_price - mid) - Math.abs(b.level_price - mid))[0];
  const h = await plot.locator(".tvc-plot").evaluate((p) => p.clientHeight);
  const y =
    ((st.priceTop - cell.level_price) / (st.priceTop - st.priceBottom)) * Math.max(1, h - 30);
  // two clicks at once at two spots, inside a double-click's time: each pins where it lands (the
  // chart library reports no click for the second; TradingView pins both)
  await page.mouse.click(box.x + box.width * 0.5, box.y + box.height * 0.5);
  await page.mouse.click(box.x + box.width * 0.5, box.y + y);
  await expect(plot.locator(".tvc-pin .tvc-pin-h span")).toHaveText(HEAT.bucket_ct[t]);
  await expect(plot.locator(".tvc-pin")).toContainText("Bid size" + cell.BIDS_TOTAL_VOLUME);
  // the cell's own price, served (the level its sizes rest at), never the click's place on the
  // scale, which can lie between two levels
  await expect(plot.locator(".tvc-pin")).toContainText(
    "Price" + cell.level_price_text + "Bid size",
  );
  // the cell readout's close button lets the pin go, as the bar readout's does
  await plot.locator(".tvc-pin .tvc-pin-x").click();
  await expect(plot.locator(".tvc-pin")).toBeHidden();
  expect((await page.evaluate(() => window.EdBookHeatmap.state())).pinned).toBeNull();
  expect(errs).toEqual([]);
});

test("a streamed book keeps the operator's zoom on the heatmap", async ({ page }) => {
  let heat = HEAT;
  await routeWatchlist(page, ["TSLA"]);
  const sock = await mockPriceSocket(page, [], undefined, { book_heatmap: () => heat });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "order-flow");
    localStorage.setItem("ed_sub", "heatmap");
    localStorage.setItem("ed_book_venue", "NASDAQ_BOOK");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  const state = () => page.evaluate(() => window.EdBookHeatmap.state());
  // the chart is made with the first grid the socket brings: none before it (expect.poll does not
  // poll again past a read that throws)
  await expect.poll(state).not.toBeNull();
  await expect.poll(async () => (await state()).heatCells).toBe(HEAT.cells.length);
  const span = (s) => s.to - s.from;
  const fitted = span(await state());
  const box = await page.locator("#ofhBody .ofh-plot .tvc-plot").boundingBox();
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, -600); // the operator zooms in
  await expect.poll(async () => span(await state())).toBeLessThan(fitted);
  const zoomed = await state();
  heat = Object.assign({}, HEAT, { cells: HEAT.cells.slice(1) }); // the next streamed book
  sock.changed("book_heatmap");
  await expect.poll(async () => (await state()).heatCells).toBe(HEAT.cells.length - 1);
  const after = await state();
  expect([after.from, after.to]).toEqual([zoomed.from, zoomed.to]);
});

test("the Book panel names a failed read, never tells it as a book Schwab did not send", async ({
  page,
}) => {
  const words = "the program could not produce this panel: OSError: book read failed";
  await openBook(page, { failed: words });
  await expect(page.locator("#obBody")).toContainText(words);
  await expect(page.locator("#obBody")).not.toContainText("Schwab has sent no book");
});

// the program's own answers for SPY's real book and quotes at 22:00 ET, the daemon's connection up
// and ended (tests/test_order_flow_book_payload_v1.py)
const CLOSED_BOOK = require(
  path.join(__dirname, "fixtures", "order_flow_book_closed_payload.json"),
);
const OFFLINE_BOOK = require(
  path.join(__dirname, "fixtures", "order_flow_book_offline_payload.json"),
);

// the Book view opened with `book` as the book panel the page's socket sends, its time held once
const held = new WeakSet();
async function openBook(page, book) {
  if (!held.has(page)) {
    held.add(page);
    await holdClock(page);
  }
  await routeWatchlist(page, ["SPY"]);
  await mockPriceSocket(page, [], undefined, { book: book });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
    localStorage.setItem("ed_ws", "order-flow");
    localStorage.setItem("ed_sub", "book");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
}

// the program's answer for SPY in regular hours, its NYSE_BOOK held, no book sent
// (tests/test_order_flow_book_payload_v1.py)
const NO_BOOK = require(path.join(__dirname, "fixtures", "order_flow_book_none_payload.json"));

test("with no book held the panel says the program's served reason, not one of its own", async ({
  page,
}) => {
  await openBook(page, NO_BOOK);
  // the book's state in the program's word (push.book state_word), as every screen says it
  expect(NO_BOOK.state_word).toBe("NO BOOK");
  await expect(page.locator("#obBody .fl-badge")).toHaveText(NO_BOOK.state_word);
  await expect(page.locator("#obBody .placeholder")).toHaveText(NO_BOOK.no_book_text);
  await openBook(page, Object.assign({}, NO_BOOK, { no_book_text: OFFLINE_BOOK.top_outage }));
  await expect(page.locator("#obBody .placeholder")).toHaveText(OFFLINE_BOOK.top_outage);
});

// AGENTS.md rule 5: a book whose age is not known (Schwab sent no book time) has its state not
// known: "-", as Right Now and the Desk draw it, never a word of the page's own. INDUCED: the
// closed market's book with no age served
test("a book whose age is not known has its state drawn '-'", async ({ page }) => {
  await openBook(
    page,
    Object.assign({}, CLOSED_BOOK, {
      ages: Object.assign({}, CLOSED_BOOK.ages, { book_age_sec: null, book_stale: null }),
    }),
  );
  await expect(page.locator("#obBody .fl-badge")).toHaveText("-");
});

// the ladder draws each served level under Schwab's book names, asks above bids, the asks
// highest first and the bids best first: its price (ASK_PRICE, BID_PRICE) and size (TOTAL_VOLUME)
// as served, and a bar for each
test("the ladder draws each level's served price and size, asks above bids", async ({ page }) => {
  await openBook(page, CLOSED_BOOK);
  const asks = CLOSED_BOOK.depth_pressure.ask_levels;
  const bids = CLOSED_BOOK.depth_pressure.bid_levels;
  expect(asks.length).toBeGreaterThan(1);
  expect(bids.length).toBeGreaterThan(1);
  const want = asks
    .slice()
    .reverse()
    .map((l) => l.ASK_PRICE_text + l.TOTAL_VOLUME_text)
    .concat(bids.map((l) => l.BID_PRICE_text + l.TOTAL_VOLUME_text));
  await expect(page.locator("#obBody .dom-row")).toHaveText(want);
  await expect(page.locator("#obBody .dom-row.ask")).toHaveCount(asks.length);
  await expect(page.locator("#obBody .dom-row.bid")).toHaveCount(bids.length);
});

test("a feed down keeps the last bid and the panel says OFFLINE", async ({ page }) => {
  await openBook(page, OFFLINE_BOOK);
  await expect(page.locator("#obBody")).toContainText(
    decimals(OFFLINE_BOOK.top_of_book.BID_PRICE, 2),
  );
  await expect(page.locator("#obBody")).toContainText("Top of book · OFFLINE");
  await expect(page.locator("#obBody .fl-badge")).toHaveText("OFFLINE");
  await expect(page.locator("#obBody")).not.toContainText("feed down");
});

test("a closed market keeps the last bid and the panel says NOT LIVE, not OFFLINE", async ({
  page,
}) => {
  await openBook(page, CLOSED_BOOK);
  await expect(page.locator("#obBody")).toContainText(
    decimals(CLOSED_BOOK.top_of_book.BID_PRICE, 2),
  );
  await expect(page.locator("#obBody")).toContainText("Top of book · NOT LIVE");
  await expect(page.locator("#obBody .fl-badge")).toHaveText("NOT LIVE"); // the book's served word
  await expect(page.locator("#obBody")).not.toContainText("OFFLINE");
  await expect(page.locator("#obBody")).not.toContainText("STALE");
});

test("while the push is down the book keeps Schwab's times with no age and says the push's word", async ({
  page,
}) => {
  await openBook(page, CLOSED_BOOK);
  await expect(page.locator("#obBody")).toContainText(CLOSED_BOOK.book_when_age_text);
  await page.clock.runFor(3500); // past the push's 3 s silence
  await expect(page.locator("#obBody .fl-badge")).toHaveText("OFFLINE");
  await expect(page.locator("#obBody")).toContainText(CLOSED_BOOK.BOOK_TIME_text);
  await expect(page.locator("#obBody")).not.toContainText(CLOSED_BOOK.book_when_age_text);
  await expect(page.locator("#obBody")).not.toContainText(CLOSED_BOOK.quote_when_age_text);
});

test("an offline book keeps Schwab's quote time and book time", async ({ page }) => {
  await openBook(page, OFFLINE_BOOK);
  await expect(page.locator("#obBody")).toContainText(
    decimals(OFFLINE_BOOK.top_of_book.BID_PRICE, 2),
  );
  await expect(page.locator("#obBody")).toContainText("OFFLINE");
  // each time with its age, as served (push.book._when_age, the one age formatter)
  await expect(page.locator("#obBody")).toContainText(OFFLINE_BOOK.quote_when_age_text);
  await expect(page.locator("#obBody")).toContainText(OFFLINE_BOOK.book_when_age_text);
});

test("a ticker switch leaves nothing of the last ticker's book grid", async ({ page }) => {
  await routeWatchlist(page, ["TSLA", "QQQ"]);
  await mockPriceSocket(page, [], undefined, {
    book_heatmap: (key) => (key === "TSLA" ? HEAT : undefined), // QQQ's is not sent
  });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "order-flow");
    localStorage.setItem("ed_sub", "heatmap");
    localStorage.setItem("ed_book_venue", "NASDAQ_BOOK");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  // the chart is made by the first grid's own frame, which writes the caption: the probe below
  // reads a chart, so the caption is waited on first (window.EdBookHeatmap.state is null before)
  await expect(page.locator("#ofhBody .ofh-foot")).toHaveText(HEAT.window_said);
  const cells = () => page.evaluate(() => window.EdBookHeatmap.state().heatCells);
  await expect.poll(cells).toBe(HEAT.cells.length);
  await page.evaluate(() => window.EdShell.setTicker("QQQ"));
  await expect.poll(cells).toBe(0);
  await expect(page.locator("#ofhBody .ofh-foot")).toHaveText("");
});

test("a window button asks for the book of that many minutes and is the one marked chosen", async ({
  page,
}) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await routeWatchlist(page, ["TSLA"]);
  const sock = await mockPriceSocket(page, [], undefined, { book_heatmap: HEAT });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "order-flow");
    localStorage.setItem("ed_sub", "heatmap");
    localStorage.setItem("ed_book_venue", "NASDAQ_BOOK");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.locator("#ofhBody .ofh-foot")).toHaveText(HEAT.window_said);
  const asked = () => sock.subscribes[sock.subscribes.length - 1].panels.book_heatmap;
  expect(asked()).toEqual({ venue: "NASDAQ_BOOK", minutes: 60 });
  for (const m of [15, 240]) {
    await page.locator('[data-ofh-minutes="' + m + '"]').click();
    await expect.poll(asked).toEqual({ venue: "NASDAQ_BOOK", minutes: m });
    await expect(page.locator("[data-ofh-minutes].on")).toHaveCount(1);
    await expect(page.locator('[data-ofh-minutes="' + m + '"]')).toHaveClass(/\bon\b/);
  }
  expect(errs).toEqual([]);
});
