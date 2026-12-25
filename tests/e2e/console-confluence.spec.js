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
// the matrix is the page he agreed (message 282, the picture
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

function served(expiry) {
  return FX.by_expiry[expiry] || FX.by_expiry[FRONT];
}

// MRVL's matrix in the View `scope` picks (Auto, Wider or All available): each draws the agreed
// page
async function openMatrix(page, scope = "auto") {
  await page.addInitScript((picked) => {
    localStorage.setItem("ed_ticker", "MRVL");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "confluence");
    localStorage.setItem("ed_scope", picked);
  }, scope);
  await page.goto("/");
}

// operator, 2026-12-14: "the confluence matrix in any view auto wider all available should be the
// new matrix". Each View's scope, as the page serves its choices, draws the agreed page's groups
// and columns, and no other table
test("every View draws the agreed page: Auto, Wider and All available", async ({ page }) => {
  await mockPriceSocket(page, [], undefined, { confluence: served(FRONT) });
  await openMatrix(page);
  const scopes = await page.evaluate(() =>
    JSON.parse(document.querySelector('meta[name="ed-scopes"]').getAttribute("content")).map(
      (s) => s.key,
    ),
  );
  expect(scopes.length).toBe(3);
  for (const scope of scopes) {
    await page.evaluate((s) => window.EdShell.setScope(s), scope);
    await expect(page.locator("#cmBody table")).toHaveCount(1);
    await expect(page.locator("#cmFrame thead tr").first().locator("th")).toHaveText(FIRST_GROUPS);
    const heads = page.locator("#cmFrame thead tr").nth(1).locator("th");
    await expect(heads).toHaveCount(FIRST_HEADS.length);
    for (let k = 0; k < FIRST_HEADS.length; k++) {
      await expect(heads.nth(k)).toContainText(FIRST_HEADS[k]);
    }
    await expect(page.locator("#cmRows tr[data-i]")).toHaveCount(served(FRONT).rows.length);
  }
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
  hold_if_touched: 33.77973786763799,
  hold_if_touched_text: "34",
  hold_if_touched_reason: null,
  hold_beyond: 702.875,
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
  await openMatrix(page);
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
  await expect(hold).toHaveText("34%");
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
  // Wider draws the same score (operator, 2026-12-14: any view is the new matrix)
  await page.evaluate(() => window.EdShell.setScope("wider"));
  await expect(page.locator("#cmFrame thead tr").nth(1).locator("th").first()).toContainText(
    FIRST_HEADS[0],
  );
});

test("Now and Ahead, to the close lead, the strikes under them, all on one screen (message 307)", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await mockPriceSocket(page, [], undefined, { confluence: SPY_PANELS.confluence });
  await openMatrix(page);
  const top = (id) => page.locator(id).evaluate((el) => el.getBoundingClientRect().top);
  // the picture the operator agreed (message 282): the top first, the strikes under it
  expect(await top("#cmAhead")).toBeLessThan(await top("#cmFrame"));
  // every strike row is on a 1920 by 1080 screen, no scrolling
  await expect(page.locator("#cmFrame thead tr").nth(1).locator("th")).toHaveCount(
    FIRST_HEADS.length,
  );
  await expect(page.locator("#cmRows tr[data-i]").last()).toBeInViewport({ ratio: 1 });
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

// SPY's matrix at its stopped price: the agreed page, whose price is a row of its table
// (message 307)
async function openSpyMatrix(page, rows) {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  const sock = await mockPriceSocket(page, rows, undefined, {
    confluence: (key) => (key === "SPY" ? STOPPED : undefined), // another ticker's is not sent
  });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "confluence");
  });
  await page.goto("/");
  return { sock, errs };
}

test("on the agreed page the price is a dashed row among the strikes, with its tag and message", async ({
  page,
}) => {
  // message 307, the picture: the price is one thin dashed row of the table, between the two
  // strikes that hold it, the header's own price in its tag (one producer) and one line of
  // served words; while not live the tag says so with the row's word, time and age
  await holdClock(page);
  const strikes = STOPPED.rows.map((r) => r.strikePrice);
  const { sock, errs } = await openSpyMatrix(page, [STOPPED_ROW]);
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

test("the agreed page redraws its expiry and key levels as the chain updates, keeping the expiry", async ({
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
    JSON.stringify({
      expirationDate: expiry,
      lookback: "open",
      centre: served(expiry).view.centre,
    });
  await openMatrix(page);
  const body = served(FRONT);
  const rows = body.rows;
  await expect
    .poll(() => confluenceAsks().at(-1))
    .toBe(JSON.stringify({ expirationDate: null, lookback: "open", centre: body.view.centre }));
  await expect(page.locator("#cmBody")).toContainText(rows[0].strikePrice_text);
  await expect(page.locator("#cmBody td", { hasText: /^-$/ }).first()).toBeVisible();
  // the agreed page's one heading (message 307), and no other
  await expect(page.locator("#cmBody h1")).toHaveText(body.ticker + " Confluence");
  // served: the expiry the program read, in its words
  await expect(page.locator("#cmMeta")).toContainText(body.expiry_said);
  expect(body.expiry_said).toBe("expiry 10/09/2026");
  await expect(page.locator("#cmBody select")).toHaveCount(0); // no dropdown of its own
  // each row's key levels in the program's words, its served words on hover
  const tagged = rows.map((r, i) => [r, i]).filter(([r]) => r.tags_said);
  expect(tagged.length).toBeGreaterThan(0);
  const levelsOf = (i) =>
    page.locator('#cmRows tr[data-i="' + i + '"] td').nth(FIRST_HEADS.indexOf("Key levels"));
  for (const [r, i] of tagged) {
    await expect(levelsOf(i)).toHaveText(r.tags_said);
    await expect(levelsOf(i)).toHaveAttribute("title", r.tags_hover);
  }
  const opened = expiries.length;
  expect(opened).toBeGreaterThan(0);

  // the panel sent again: the front expiry stays (the page asked All Expirations, null: the
  // program's front one)
  sock.changed("confluence");
  await expect.poll(() => expiries.length).toBe(opened + 1);
  expect(expiries[expiries.length - 1]).toBeNull();
  await expect(page.locator("#cmMeta")).toContainText(body.expiry_said);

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
  const next = served(NEXT).expiry_said;
  await expect(page.locator("#cmMeta")).toContainText(next);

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
  await expect(page.locator("#cmMeta")).toContainText(next);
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

// the agreed page of SPY's served panel on one 1920 by 1080 screen
async function openAgreedPage(page) {
  await page.setViewportSize({ width: 1920, height: 1080 });
  await mockPriceSocket(page, [], undefined, { confluence: SPY_PANELS.confluence });
  await openMatrix(page);
}

// a mark's width, or the place of its middle, along the drawing it is in, in percent
const along = (mark, edge) =>
  mark.evaluate((el, side) => {
    const box = el.getBoundingClientRect(),
      track = el.ownerSVGElement.getBoundingClientRect();
    const middle = box.left + box.width / 2 - track.left;
    return ((side === "width" ? box.width : middle) / track.width) * 100;
  }, edge);

test("the agreed page: its table, its heading, its top over the strikes, no column cut (message 307)", async ({
  page,
}) => {
  const body = SPY_PANELS.confluence;
  await openAgreedPage(page);
  // the agreed page's table, each column whole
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
  await openMatrix(page);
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

test("a failed answer says the program's own words, and no row of the last answer stays", async ({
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
  await expect(page.locator("#cmRows tr[data-i]")).toHaveCount(served(FRONT).rows.length);
  failed = true;
  sock.changed("confluence");
  await expect(page.locator("#cmBody .placeholder")).toHaveText(words);
  await expect(page.locator("#cmRows tr[data-i]")).toHaveCount(0);
  expect(errs).toEqual([]);
});

test("the funds' trade is drawn with its share of the index future's normal close when served", async ({
  page,
}) => {
  // the closed-market payload serves no funds' trade, so no share is drawn; INDUCED: the same
  // payload with a trade and its share served, in the words calc.obligations.funds_share writes
  const body = CLOSED.confluence,
    said =
      "11% of what /NQ normally trades in a session's last 30 minutes " +
      "($23.70B, the median of recent sessions)";
  expect(body.obligations.into_funds_share_text).toBeNull();
  let now = body;
  const sock = await mockPriceSocket(page, [], undefined, { confluence: () => now });
  await openMatrix(page);
  await expect(page.locator("#cmFundsShare")).toHaveCount(0);
  now = {
    ...body,
    obligations: {
      ...body.obligations,
      into_funds_said: "must buy",
      into_funds_text: "$2.59B",
      into_funds_tone: "pos",
      into_funds_reason: null,
      into_funds_share: 10.9,
      into_funds_share_text: said,
    },
  };
  sock.changed("confluence");
  await expect(page.locator("#cmFundsShare")).toHaveText("(" + said + ")");
  await expect(page.locator("#cmInto")).toContainText("leveraged funds must buy $2.59B (" + said);
});
