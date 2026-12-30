/*
 * Confluence Matrix. The page draws the `confluence` panel on its socket and computes nothing.
 * The panel sent again (the chain or the levels changed) redraws the table at the page's one
 * expiry choice (the shared expiry dropdown; none chosen: the program reads the front one).
 *
 * Real data: the confluence body as the real code served it on MRVL's full chain captured
 * 2026-10-07 10:31:20 ET (tests/fixtures/real_mrvl_confluence_payloads_2026_10_07.json), and on
 * SPY's of 2026-11-12 (tests/e2e/fixtures/panels_spy_two_day.json).
 */
const { test, expect } = require("./fixtures/test");
const { mockPriceSocket, priceRow } = require("./fixtures/price_socket");
const { holdClock } = require("./fixtures/settled");
const { decimals, dash } = require("./fixtures/numbers");
const FX = require("../fixtures/real_mrvl_confluence_payloads_2026_10_07.json");
const SPY_PANELS = require("./fixtures/panels_spy_two_day.json");
const AMZN_PANELS = require("./fixtures/panels_amzn_two_day.json");
const CLOSED = require("./fixtures/panels_spy_closed_market.json");
const READS = require("./fixtures/level_reads_spy_2026_12_24.json");

// MRVL's first two expiries, Schwab's expirationDate as sent (the fixture's by_expiry keys)
const FRONT = "2026-10-09T20:00:00.000+00:00";
const NEXT = "2026-10-16T20:00:00.000+00:00";
// the matrix is the page he agreed (operator 2026-12-26, the picture
// matrix_redesign_mock_2026_12_24.html): a band of cards, then one heat table, a strike a row
const HEADS = [
  "",
  "Strike",
  "Δ pts",
  "Touchmarket",
  "Touchmodel",
  "Touch15 min",
  "Gammaeffect",
  "Net gammathis expiry",
  "Net gammaall expiries",
  "Due by close",
  "Hedged today",
  "Traded nowsize · age",
  "Quoted netputs",
  "Quoted netcalls",
  "Volumeputs",
  "Volumecalls",
  "OIputs",
  "OIcalls",
  "Vol ÷ OIputs",
  "Vol ÷ OIcalls",
  "Signed volputs",
  "Signed volcalls",
  "Implied volskew chg today",
  "Key levels",
  "Grade",
];
const GROUPS = ["Lines", "Strike", "Ahead", "Dealer hedging", "Now", "Today so far", "Record"];
const CARDS = [
  "cmDirection",
  "cmFlow",
  "cmRegime",
  "cmHedge",
  "cmMove",
  "cmRealized",
  "cmDepth",
  "cmSqueeze",
];
// where each card's reading comes from, as its tag says (docs/STYLE.md, Marks): measured from
// Schwab's values, derived from them by a stated formula, or our estimate (a model of ours
// stands between Schwab's values and the number)
const CARD_TAGS = ["EST.", "MEASURED", "EST.", "EST.", "DERIVED", "EST.", "MEASURED", "EST."];
const col = (name) => HEADS.indexOf(name);
const STRIKES = "#cmRows tr.cms-strike";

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
    const groups = page.locator("#cmFrame thead tr").first().locator("th");
    await expect(groups).toHaveCount(GROUPS.length);
    for (let k = 0; k < GROUPS.length; k++) await expect(groups.nth(k)).toContainText(GROUPS[k]);
    await expect(page.locator("#cmFrame thead tr").nth(1).locator("th")).toHaveText(HEADS);
    // with no expiry chosen the matrix reads one expiry, and the drop-down says so (operator
    // 2026-12-26): the program's word for it, never "All Expirations"
    await expect(page.locator("#expSel option").first()).toHaveText(
      await page.evaluate(() => window.EdShell.pageWords.default_expiry),
    );
    await expect(page.locator(STRIKES)).toHaveCount(served(FRONT).rows.length);
    await expect(page.locator("#cmBand .cms-card")).toHaveCount(CARDS.length);
  }
});

// the agreed page of SPY's served panel on one 1920 by 1080 screen; `quote`: the header's own
// price row, when the test sends one
async function openAgreedPage(page, quote, panels = SPY_PANELS) {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await page.setViewportSize({ width: 1920, height: 1080 });
  const sock = await mockPriceSocket(page, quote ? [quote] : [], undefined, {
    confluence: panels.confluence,
  });
  await page.addInitScript((ticker) => {
    localStorage.setItem("ed_ticker", ticker);
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "confluence");
  }, panels.confluence.ticker);
  await page.goto("/");
  await expect(page.locator("#cmFrame")).toBeVisible();
  return { sock, errs };
}

// the one heat rule (EdDraw.heatFill, docs/STYLE.md), written here from its definition: a value's
// size over its column's largest among the rows shown, the straight proportion; and the colour
// it draws, that far from the theme's zero colour toward the tone's
const strength = (value, peak) => Math.min(1, Math.abs(value) / peak);
const mixed = (value, peak, zero, tone) =>
  zero.map((z, i) => Math.round(z + (tone[i] - z) * strength(value, peak)));
// a drawn colour's [red, green, blue]
const rgb = (cell) =>
  cell.evaluate((el) => getComputedStyle(el).backgroundColor.match(/\d+/g).map(Number));

test("every heat cell is its served words, shaded by the one heat rule against its column's served largest value", async ({
  page,
}) => {
  const { errs } = await openAgreedPage(page);
  const body = SPY_PANELS.confluence,
    peaks = body.peaks;
  const count = (n) => n.toLocaleString("en-US");
  const heat = await page.evaluate(() => window.EdShell.heatColors());
  // each column: its words and the number it is shaded by, from the served row; whether the
  // shade is signed (green above 0, red under it) or a size (blue); whether it is an estimate
  const columns = [
    ["Touchmarket", (r) => [r.touch_baseline_text + "%", r.touch_baseline, peaks.touch_close]],
    ["Gammaeffect", (r) => [r.amplifier_text, r.amplifier_lean, peaks.amplifier_lean], "est", 1],
    ["Net gammathis expiry", (r) => [r.net_gex_text, r.net_gex, peaks.net_gex], "est", 1],
    [
      "Net gammaall expiries",
      (r) => [r.net_gex_all_text, r.net_gex_all, peaks.net_gex_all],
      "est",
      1,
    ],
    ["Due by close", (r) => [r.due_by_close_text, r.due_by_close, peaks.due_by_close], "est", 1],
    ["Volumeputs", (r) => [count(r.volume_legs[1]), r.volume_legs[1], peaks.volume_legs]],
    ["Volumecalls", (r) => [count(r.volume_legs[0]), r.volume_legs[0], peaks.volume_legs]],
    ["OIputs", (r) => [count(r.oi_legs[1]), r.oi_legs[1], peaks.oi_legs]],
    ["OIcalls", (r) => [count(r.oi_legs[0]), r.oi_legs[0], peaks.oi_legs]],
    ["Vol ÷ OIputs", (r) => [r.vol_oi_legs_text[1] + "×", r.vol_oi_legs[1], peaks.vol_oi_legs]],
    ["Vol ÷ OIcalls", (r) => [r.vol_oi_legs_text[0] + "×", r.vol_oi_legs[0], peaks.vol_oi_legs]],
  ];
  const strengths = [];
  for (const [k, row] of body.rows.entries()) {
    const cells = page.locator(STRIKES).nth(k).locator("td");
    await expect(cells).toHaveCount(HEADS.length);
    for (const [name, read, est, signed] of columns) {
      const [text, by, peak] = read(row);
      const cell = cells.nth(col(name));
      await expect(cell).toHaveText(text);
      const tone = !signed ? heat.size : by < 0 ? heat.neg : heat.pos;
      expect(await rgb(cell)).toEqual(mixed(by, peak, heat.zero, tone));
      await expect(cell).toHaveClass(est ? /cms-est/ : /^cms-heat$/);
      strengths.push(strength(by, peak));
      if (strength(by, peak) < 0.2) continue;
      const [red, green, blue] = await rgb(cell);
      if (!signed) expect(blue).toBeGreaterThan(Math.max(red, green));
      else if (by > 0) expect(green).toBeGreaterThan(Math.max(red, blue));
      else expect(red).toBeGreaterThan(Math.max(green, blue));
    }
  }
  // the capture holds the rule to a column's largest value; a value of exactly 0 is AMZN's
  // model odds (the test below)
  expect(Math.max(...strengths)).toBe(1);
  // the gamma effect's shade is its side: under ×1 the dealers dampen a move (green), over it
  // they add to one (red)
  expect(body.rows[0].amplifier).toBeLessThan(1);
  expect(body.rows.at(-1).amplifier).toBeGreaterThan(1);
  // SPY's capture holds no leveraged funds' trade (Schwab had not sent its funds): the model
  // keeps the odds the other families support, drawn at every strike beside the market's,
  // and the funds have no points in them, never 0.0 (operator 2026-12-27; a model's cell
  // with no value is a dash that says why, never shaded: the dash test below)
  for (const [k, served] of body.rows.entries()) {
    expect([served.touch_reason, served.touch_near_reason]).toEqual([null, null]);
    for (const [name, text] of [
      ["Touchmodel", served.touch_close_text],
      ["Touch15 min", served.touch_near_text],
    ]) {
      const cell = page.locator(STRIKES).nth(k).locator("td").nth(col(name));
      await expect(cell).toHaveText(text + "%");
      expect(served.touch_parts_said).not.toContain("leveraged funds");
      expect(await cell.getAttribute("style")).not.toBeNull();
      await expect(cell).toHaveClass(/cms-est/);
    }
  }
  // the readings the picture folds into a cell are on its hover, in the served words
  const row = body.rows.find((r) => r.strikePrice === 758),
    cells = page.locator(STRIKES + '[data-p="758"] td');
  await expect(cells.nth(col("Gammaeffect"))).toHaveAttribute(
    "title",
    row.path_said +
      ". " +
      row.path_hover +
      " Read: " +
      row.hold_read_text +
      ". To get through: " +
      row.to_get_through_text +
      " of stock. The dealers trade " +
      row.dealer_against_text +
      " against a move of 0.1%.",
  );
  // the expiry shown and every expiry, each its own column (operator 2026-12-26)
  await expect(cells.nth(col("Net gammathis expiry"))).toHaveText(row.net_gex_text);
  await expect(cells.nth(col("Due by close"))).toHaveAttribute("title", row.due_by_close_hover);
  expect(row.due_by_close_hover).toBe(
    "delta decay (charm) " + "-$574.22K" + " · expiry unwind " + "+$137.14M",
  );
  expect(errs).toEqual([]);
});

test("where every input is held the model's odds draw: its shaded cells, the lean, the first touch and the lane's call (AMZN)", async ({
  page,
}) => {
  const { errs } = await openAgreedPage(page, undefined, AMZN_PANELS);
  const body = AMZN_PANELS.confluence,
    o = body.obligations,
    peaks = body.peaks;
  const heat = await page.evaluate(() => window.EdShell.heatColors());
  // AMZN's net by the close leaves nothing out: the model says its odds
  expect(o.by_close_shares_text).not.toContain("left out");
  // the capture holds both kinds of strike: one no path touches, and those with odds of holding
  expect(body.rows.map((row) => row.hold_if_touched_text).slice(0, 3)).toEqual([null, "0", "56"]);
  const strengths = [];
  for (const [k, row] of body.rows.entries()) {
    const cells = page.locator(STRIKES).nth(k).locator("td");
    for (const [name, text, by] of [
      ["Touchmodel", row.touch_close_text, row.touch_close],
      ["Touch15 min", row.touch_near_text, row.touch_near],
    ]) {
      const cell = cells.nth(col(name));
      await expect(cell).toHaveText(text + "%");
      expect(await rgb(cell)).toEqual(mixed(by, peaks.touch_close, heat.zero, heat.size));
      await expect(cell).toHaveClass(/cms-est/);
      strengths.push(strength(by, peaks.touch_close));
    }
    // the readings the picture folds into the model's cell are on its hover, in the served words
    // a strike no path touches (282.5 here) has no odds of holding: its hover says none
    await expect(cells.nth(col("Touchmodel"))).toHaveAttribute(
      "title",
      [
        "Edge over the market " + row.touch_edge_text + " points.",
        row.hold_if_touched_text && "Hold if touched " + row.hold_if_touched_text + "%.",
        row.touch_parts_said,
      ]
        .filter(Boolean)
        .join(" "),
    );
    // the 15 minutes' cell says the same families on its hover: the sentence holds both odds
    await expect(cells.nth(col("Touch15 min"))).toHaveAttribute("title", row.touch_parts_said);
    // each family's points on this strike's odds, the model less the same draws without it
    expect(row.touch_parts_said).toMatch(
      /^Points from each family, .*dealer positions [+-]?\d+\.\d ±\d+\.\d · today's realized variance /,
    );
  }
  // the capture holds the heat rule at a value of exactly 0: odds of 0 are unshaded
  expect(Math.min(...strengths)).toBe(0);
  // Direction: the lean's heavier side, both sides' odds as one bar, the strike touched first
  const direction = page.locator("#cmDirection");
  expect([o.lean_said, o.target_strike, o.target_odds_text]).toEqual(["▲ Up 53%", 267.5, "65"]);
  await expect(direction.locator(".cms-v")).toHaveText(o.lean_said + " to close");
  await expect(direction.locator(".cms-v")).toHaveClass(/pos/);
  expect(await along(direction.locator(".cms-split .pos"), "width")).toBeCloseTo(o.lean_up, 0);
  expect(await along(direction.locator(".cms-split .neg"), "width")).toBeCloseTo(o.lean_down, 0);
  // the options' own odds of the same close, the smile alone: a mark on the bar where they
  // stand and the words under it, the baseline the model's odds are read against
  expect(o.lean_priced_up).toBeCloseTo(50.6, 9);
  expect(o.lean_priced_said).toBe("options' own odds ▲ Up 51%");
  expect(await along(direction.locator(".cms-split .cms-mark"), "left")).toBeCloseTo(
    o.lean_priced_up,
    0,
  );
  // apart from it, in the name's row, the lean at the end of the next 15 minutes: the same
  // paths counted there, its own odds and never the close's (operator 2026-12-26)
  // its odds, 50.55, show as 51%: the side is named and coloured (odds that show as a whole
  // 50% name none: the next test); the odds as computed are on the card's hover, to two
  // decimals
  expect([o.lean_near_said, o.lean_near_way, o.lean_near_reason]).toEqual(["▲ Up 51%", 1, null]);
  expect(o.lean_near_up).toBeGreaterThan(50.5);
  expect(o.lean_near_up).toBeCloseTo(50.55, 9);
  expect(o.lean_near_up).toBeLessThan(o.lean_up);
  await expect(page.locator("#cmNearLean")).toHaveText("15 min " + o.lean_near_said);
  await expect(page.locator("#cmNearLean")).toHaveClass(/pos/);
  // 2,101 of 4,000 paths is 52.525: a half rounds away from zero (docs/STYLE.md), said 52.53
  expect([o.lean_up, o.lean_near_up, o.lean_priced_up]).toEqual([52.525, 50.55, 50.6]);
  expect(o.lean_near_priced_up).toBeCloseTo(50.225, 9);
  expect(o.lean_finer_said).toBe(
    "Odds of up, to two decimals: to close 52.53% · 15 minutes 50.55%. " +
      "The options' own odds of the same: to close 50.60% · 15 minutes 50.22%.",
  );
  // the strike touched first has one place, the Lines column and the band under the table
  // (operator 2026-12-27): the card says it no more, and the band's setup says it whole;
  // the card's one small line is the options' own odds
  await expect(direction.locator(".cms-n")).toHaveText([o.lean_priced_said]);
  const setup = page.locator("#cmSetup");
  await expect(setup.locator(".cms-setup")).toHaveText("▼ toward " + o.target_strike_text);
  await expect(setup.locator(".cms-pair").nth(0)).toHaveText("wrong at" + o.wrong_if_strike_text);
  await expect(setup.locator(".cms-pair").nth(1)).toHaveText(
    o.target_strike_text + " first" + o.target_odds_text + "%",
  );
  await expect(setup).toHaveAttribute("title", o.target_said);
  // after the Agreement pills, the pressure on the stock now and what the order flow's push
  // changes, as served: this capture holds no quote change in the minute, so the adjustment is
  // not available and says so, never a 0 (the three states: push/confluence.py _push_line)
  expect([o.flow_push, o.flow_push_line, o.flow_push_note]).toEqual([
    null,
    "adjustment unavailable",
    null,
  ]);
  await expect(page.locator("#cmPressure")).toHaveText(
    "Pressure: " +
      [o.pressure_said, o.off_exchange_text, o.flow_push_line].filter(Boolean).join(" · "),
  );
  await expect(page.locator("#cmAgree #cmPressure")).toHaveAttribute("title", o.flow_push_reason);
  const told = await direction.getAttribute("title");
  expect(told).toContain(o.lean_finer_said);
  // and each family's points on the odds of up, in the served words
  expect(o.lean_parts_said).toContain("dealer positions");
  expect(told).toContain(o.lean_parts_said);
  // and how far the model trusted each family, in the served words
  expect(o.family_trust_said).toMatch(/of today weigh \d+% of the level now and \d+% of the day's/);
  // the order flow is a family of the run only with a push: with none, the words say why
  expect(o.family_trust_said).toContain("order flow, not in this forecast: " + o.flow_push_reason);
  expect(o.lean_parts.flow_points).toBeNull();
  expect(told).toContain(o.family_trust_said);
  expect(told).toContain(o.target_said);
  expect(told).toContain("Push: net hedging flow " + o.drift_dollars_text + " a share.");
  // and when each part of it trades in the model, as served, after it
  expect(o.drift_when_said).toContain("how much has already traded is not known.");
  expect(told).toContain(" a share. " + o.drift_when_said);
  // the lane: the strike the price is more likely to touch first, in the served words
  const call = page.locator("#cmCall");
  await expect(call).toHaveText(
    "▼ " + o.target_strike_text + " first · " + o.target_odds_text + "%",
  );
  await expect(call).toHaveAttribute("title", o.target_said);
  expect(await call.evaluate((el) => el.closest("tr").getAttribute("data-p"))).toBe("267.5");
  // the book's age is said beside its reading; AMZN is Nasdaq-listed, so Schwab sends its
  // Nasdaq book alone: the reading is of that book and says so
  const book = o.agree[3];
  expect(o.book_alone_text).toBe("Nasdaq book alone");
  expect(o.book_vote_reason).toBeNull();
  expect([book.agree_said, book.agree_amount_text]).toEqual([
    "to buy",
    "$149.60K · Nasdaq book alone · " + o.book_age_text + " old",
  ]);
  await expect(page.locator("#cmAgree .cms-pill").nth(3)).toHaveText(
    "book · to buy · $149.60K · Nasdaq book alone · " + o.book_age_text + " old",
  );
  expect(book.agree_hover).toContain(
    "(Nasdaq book alone: Schwab has sent no other venue's book of this ticker",
  );
  expect(errs).toEqual([]);
});

test("a value not known is a dash that says why on hover, never shaded", async ({ page }) => {
  await openAgreedPage(page);
  // the capture replays with no signed trade and no quoted size: those columns are not known
  const row = SPY_PANELS.confluence.rows[0],
    cells = page.locator(STRIKES).first().locator("td");
  for (const [name, why] of [
    ["Hedged today", row.flow_reason],
    ["Traded nowsize · age", row.traded_now_reason],
    ["Quoted netputs", row.quoted_net_reason],
    ["Quoted netcalls", row.quoted_net_reason],
    ["Signed volputs", row.bought_sold_reason],
    ["Signed volcalls", row.bought_sold_reason],
  ]) {
    const cell = cells.nth(col(name));
    expect(why).toBeTruthy();
    await expect(cell).toHaveText("-");
    await expect(cell).toHaveClass(/cms-missing/);
    await expect(cell).toHaveAttribute("title", why);
    expect(await cell.getAttribute("style")).toBeNull();
    await expect(cell).not.toHaveClass(/cms-heat/);
  }
  // the volatility is Schwab's, written to the cent; its skew change is not known, said on hover
  const vol = cells.nth(col("Implied volskew chg today"));
  await expect(vol).toHaveText(decimals(row.iv, 2) + "%");
  expect(await vol.getAttribute("title")).toContain(row.skew_change_reason);
});

// a part's width, or where it starts, along its track, in percent
const along = (part, edge) =>
  part.evaluate((el, side) => {
    const box = el.getBoundingClientRect(),
      track = el.parentElement.getBoundingClientRect();
    return ((side === "width" ? box.width : box.left - track.left) / track.width) * 100;
  }, edge);

test("the band: eight cards of one short height over the strikes, on one screen, no line cut", async ({
  page,
}) => {
  const { errs } = await openAgreedPage(page);
  const body = SPY_PANELS.confluence;
  await expect(page.locator("#cmBody h1")).toHaveText(body.ticker + " Confluence");
  // the forecast's missing family is said here, once (operator 2026-12-27)
  await expect(page.locator("#cmMeta")).toHaveText(
    [
      body.status_text,
      body.expiry_said,
      body.to_close_text,
      "forecast " + body.obligations.lean_without_said,
      ...body.notes,
    ].join(" · "),
  );
  const cards = page.locator("#cmBand .cms-card");
  await expect(cards).toHaveCount(CARDS.length);
  const boxes = [];
  for (const [k, id] of CARDS.entries()) {
    await expect(cards.nth(k)).toHaveAttribute("id", id);
    await expect(cards.nth(k).locator(".cms-k span")).toHaveText(CARD_TAGS[k]);
    expect(await cards.nth(k).getAttribute("title")).toBeTruthy();
    boxes.push(await cards.nth(k).boundingBox());
    // no line of a card is cut: what does not fit a line is on its hover
    expect(
      await cards
        .nth(k)
        .evaluate((el) => [...el.children].every((c) => c.scrollWidth <= c.clientWidth)),
    ).toBe(true);
  }
  // one row of cards, one height, the short one he agreed (operator 2026-12-26)
  expect(new Set(boxes.map((b) => Math.round(b.y))).size).toBe(1);
  expect(new Set(boxes.map((b) => Math.round(b.height))).size).toBe(1);
  expect(boxes[0].height).toBeLessThanOrEqual(80);
  // the band leads, the strikes under it, the last strike on the screen
  const frame = await page.locator("#cmFrame").boundingBox();
  expect(boxes[0].y + boxes[0].height).toBeLessThanOrEqual(frame.y);
  const last = await page.locator(STRIKES).last().boundingBox();
  expect(last.y + last.height).toBeLessThanOrEqual(1080);
  // no column is cut: the table is as wide as its box, nothing scrolls sideways
  const scroll = await page
    .locator(".cms-scroll")
    .evaluate((el) => [el.scrollWidth, el.clientWidth]);
  expect(scroll[0]).toBeLessThanOrEqual(scroll[1]);
  expect(errs).toEqual([]);
});

test("a lean at 15 minutes whose odds show as a whole 50% names no side and takes no colour", async ({
  page,
}) => {
  // INDUCED on AMZN's answer: its lean at 15 minutes as the program serves one whose odds show
  // as 50% (calc.obligations.LEAN_BALANCED, tests/test_matrix_obligations_v1.py,
  // tests/test_data_path_confluence_v1.py); the capture's own is 50.55%, said "▲ Up 51%"
  // (operator 2026-12-26: never an arrow beside "50%")
  const body = AMZN_PANELS.confluence;
  const balanced = { lean_near_said: "~50% · balanced", lean_near_way: 0, lean_near_up: 50.3 };
  const { errs } = await openAgreedPage(page, undefined, {
    confluence: { ...body, obligations: { ...body.obligations, ...balanced } },
  });
  await expect(page.locator("#cmNearLean")).toHaveText("15 min ~50% · balanced");
  await expect(page.locator("#cmNearLean")).not.toHaveClass(/pos|neg/);
  expect(errs).toEqual([]);
});

test("the cards draw their served readings: direction, order flow, regime, hedging flow, expected move, realized volatility, depth, squeeze", async ({
  page,
}) => {
  await openAgreedPage(page);
  const body = SPY_PANELS.confluence,
    o = body.obligations,
    r = body.ruler;
  // Agreement, under the band: each independent reading's served side and dollars, a pill each
  // toned by its side, what it is on its hover (operator 2026-12-26)
  const pills = page.locator("#cmAgree .cms-pill");
  await expect(pills).toHaveText(
    o.agree.map((p) =>
      [p.agree_part, p.agree_said, p.agree_amount_text].filter(Boolean).join(" · "),
    ),
  );
  expect(o.agree.map((p) => p.agree_said)).toEqual(["to buy", "not known", "not known", "to sell"]);
  // the book's age is said beside its dollars (operator 2026-12-26)
  expect(o.agree[3].agree_amount_text).toBe("$72.65K · " + o.book_age_text + " old");
  expect(o.book_vote_reason).toBeNull();
  for (const [k, p] of o.agree.entries()) {
    await expect(pills.nth(k)).toHaveAttribute("title", p.agree_hover);
    await expect(pills.nth(k)).toHaveClass(p.agree_tone ? new RegExp(p.agree_tone) : /^cms-pill$/);
  }
  // Direction: the lean's heavier side, both sides' odds as one bar, the strike touched first
  // SPY's capture leaves the leveraged funds out of the net by the close: the model keeps
  // the lean, the first touch and the push the dealers' hedging alone supports, and the card
  // says beside the lean that it runs without the funds, with why on the hover (operator
  // 2026-12-27: the forecasts the remaining evidence supports are kept, a trade not known
  // is never a zero)
  const direction = page.locator("#cmDirection");
  expect([o.lean_said, o.target_strike_text, o.drift_dollars_text]).toEqual([
    "▲ Up 58%",
    "758",
    "+29¢",
  ]);
  expect(o.lean_without_said).toBe("without funds");
  // said once, in the page's heading, for the card and the Ahead columns alike (operator
  // 2026-12-27: each fact has one place)
  await expect(page.locator("#cmBody thead tr.cms-g th").nth(2)).toHaveText("Ahead");
  await expect(page.locator("#cmMeta")).toContainText(" · forecast without funds");
  await expect(direction.locator(".cms-v")).toHaveText("▲ Up 58% to close");
  await expect(direction.locator(".cms-split")).toHaveCount(1);
  // the card's one small line is the options' own odds, never "without funds" again
  await expect(direction.locator(".cms-n")).toHaveText(["options' own odds ▲ Up 54%"]);
  await expect(page.locator("#cmSetup .cms-setup")).toHaveText("▲ toward 758");
  await expect(page.locator("#cmSetup .cms-pair").nth(0)).toHaveText("wrong at756");
  await expect(page.locator("#cmSetup .cms-pair").nth(1)).toHaveText("758 first55%");
  await expect(page.locator("#cmNearLean")).toHaveText("15 min ▲ Up 52%");
  expect([o.lean_near_said, o.lean_near_up, o.lean_near_reason]).toEqual([
    "▲ Up 52%",
    51.575,
    null,
  ]);
  // the lean is of the close; the lean at the end of the next 15 minutes stands apart from
  // it, and the page says in words what each is (operator 2026-12-26)
  await expect(page.locator("#cmLegend")).toContainText(
    "Direction: the lean at the close, and apart from it (15 min) the lean at the end of the " +
      "next 15 minutes; each the share of the model's paths above the price then, not a " +
      "strike's odds of a touch",
  );
  const told = await direction.getAttribute("title");
  expect(o.family_trust_said).toContain(
    "leveraged funds, not in this forecast: " + o.into_funds_reason + ".",
  );
  expect(told).toContain(o.family_trust_said);
  expect(told).toContain("Push: net hedging flow +29¢ a share.");
  expect(told).toContain(o.story_text);
  // the funds Schwab has not sent are named, never "not every fund"
  expect(o.into_funds_reason).toBe(
    "Schwab has not sent today the shares, leverage or close of " +
      "SDS, SH, SPDN, SPUU, SPXL, SPXS, SPXU, SPYU, SSO, UPRO",
  );
  expect(o.lean_parts.funds_points).toBeNull();
  expect(o.lean_parts_said).not.toContain("leveraged funds");
  // Order flow: not known in this capture: a dash, why on the hover, no bar
  expect(o.quote_flow).toBeNull();
  await expect(page.locator("#cmFlow .cms-v")).toHaveText("-");
  expect(await page.locator("#cmFlow").getAttribute("title")).toContain(o.quote_flow_reason);
  await expect(page.locator("#cmFlow .cms-fill")).toHaveCount(0);
  // Gamma regime: its served words in their tone
  expect(o.gamma_regime_text).toBe("Short gamma ×0.88");
  // its word is over every expiry and its × of the expiry shown: here they point apart, and
  // the card says which expiries each is of
  await expect(page.locator("#cmRegime")).toContainText("all expiries · × this expiry");
  await expect(page.locator("#cmRegime .cms-v")).toHaveText(o.gamma_regime_text);
  await expect(page.locator("#cmRegime .cms-v")).toHaveClass(/neg/);
  // Hedging flow: shares and dollars, its size against a normal close as the bar, and the
  // into-the-close reading on the hover
  const hedge = page.locator("#cmHedge");
  // the capture holds no leveraged fund's answer: the net is the dealers' alone, and says
  // partial where it is read
  expect(o.by_close_short_text).toBe("+1.70M sh · $1.28B · partial");
  await expect(hedge.locator(".cms-v")).toHaveText(o.by_close_short_text);
  await expect(hedge.locator(".cms-v")).toHaveClass(/pos/);
  expect(await along(hedge.locator(".cms-fill"), "width")).toBeCloseTo(o.by_close_share, 0);
  expect(o.by_close_share_short_text).toBe("by close · 29% of last 30 min");
  await expect(hedge.locator(".cms-ends")).toHaveText(o.by_close_share_short_text);
  const owed = await hedge.getAttribute("title");
  expect(owed).toContain(o.by_close_text);
  expect(owed).toContain(o.by_close_share_text);
  expect(owed).toContain(
    "Into the close (from " +
      body.into_from_text +
      "): " +
      o.into_regime_text +
      " " +
      o.REGULAR_MARKET_CHANGE_PERCENT_text +
      " on the day, leveraged funds - (" +
      o.into_funds_reason +
      ") → " +
      o.into_verdict_text,
  );
  // Expected move: the move left and the next 15 minutes', the bounds, the price between them
  const move = page.locator("#cmMove");
  await expect(move.locator(".cms-v")).toHaveText(
    "± " + o.move_left_text + " · 15 min ± " + o.move_near_text,
  );
  expect([o.move_left_text, o.move_near_text]).toEqual(["4.24", "1.34"]);
  expect(await along(move.locator(".cms-fill"), "left")).toBeCloseTo(r.expected_range.from_pct, 0);
  expect(await along(move.locator(".cms-fill"), "width")).toBeCloseTo(
    r.expected_range.width_pct,
    0,
  );
  expect(await along(move.locator(".cms-mark"), "left")).toBeCloseTo(r.price_at_pct, 0);
  await expect(move.locator(".cms-ends span")).toHaveText([o.move_low_text, o.move_high_text]);
  expect([o.move_low_text, o.move_high_text]).toEqual(["752.84", "761.31"]);
  // Realized volatility over what was priced: the Bayes level now, its bar against 2 times
  const realized = page.locator("#cmRealized");
  await expect(realized.locator(".cms-v")).toHaveText(o.realized_ratio_text);
  expect(await along(realized.locator(".cms-fill"), "width")).toBeCloseTo(
    o.realized_ratio_place,
    0,
  );
  expect(await along(realized.locator(".cms-mark"), "left")).toBeCloseTo(50, 0);
  await expect(realized).toHaveAttribute("title", o.realized_ratio_hover);
  // Depth: the price's response, not known in this capture
  await expect(page.locator("#cmDepth .cms-v")).toHaveText(dash(o.price_response_text));
  await expect(page.locator("#cmDepth")).toHaveAttribute("title", o.price_response_reason);
  // Squeeze: a dot a condition in place, each side; marked at three or more
  const squeeze = page.locator("#cmSqueeze");
  await expect(squeeze.locator(".cms-dots b")).toHaveCount(8);
  await expect(squeeze.locator(".cms-dots b.neg")).toHaveCount(o.squeeze_down);
  await expect(squeeze.locator(".cms-dots b.pos")).toHaveCount(o.squeeze_up);
  await expect(squeeze.locator(".cms-n")).toHaveText(o.squeeze_said);
  await expect(squeeze).toHaveAttribute("title", o.squeeze_hover);
  expect(o.squeeze_marked).toBe(false);
  await expect(squeeze).not.toHaveClass(/cms-near/);
});

test("the lines of the ladder: the expected move's bounds, the day's high and low and the price, each at its own height; the lane's calls", async ({
  page,
}) => {
  // INDUCED: the capture's price row holds no day's high or low; one is given Schwab's fields
  // HIGH_PRICE and LOW_PRICE, until a capture with them replaces it
  const { sock, errs } = await openAgreedPage(page, priceRow("SPY", 757.075));
  const body = SPY_PANELS.confluence,
    o = body.obligations;
  // the strikes a line sits between: the one over it and the one under it
  const beside = (id) =>
    page
      .locator("#" + id)
      .evaluate((tr) =>
        [tr.previousElementSibling, tr.nextElementSibling].map((n) => n.getAttribute("data-p")),
      );
  await expect(page.locator("#cmMoveHigh")).toHaveText("Expected move high " + o.move_high_text);
  await expect(page.locator("#cmMoveLow")).toHaveText("Expected move low " + o.move_low_text);
  expect(await beside("cmMoveHigh")).toEqual(["762", "761"]);
  expect(await beside("cmMoveLow")).toEqual(["753", "752"]);
  await expect(page.locator("#cmSpot")).toBeVisible();
  await expect(page.locator("#cmSpot .cms-tag")).toHaveText("757.08");
  expect(await beside("cmSpot")).toEqual(["758", "757"]);
  // no day's high or low sent: their lines are not drawn
  await expect(page.locator("#cmDayHigh")).toBeHidden();
  await expect(page.locator("#cmDayLow")).toBeHidden();
  sock.quotes([priceRow("SPY", 757.075, { HIGH_PRICE: 758.4, LOW_PRICE: 755.6 })]);
  await expect(page.locator("#cmDayHigh")).toHaveText("Day high 758.40");
  await expect(page.locator("#cmDayLow")).toHaveText("Day low 755.60");
  expect(await beside("cmDayHigh")).toEqual(["759", "758"]);
  expect(await beside("cmDayLow")).toEqual(["756", "755"]);
  // a high under the price's own gap's strike sits with the price, in price order
  sock.quotes([priceRow("SPY", 757.075, { HIGH_PRICE: 757.5, LOW_PRICE: 755.6 })]);
  await expect(page.locator("#cmDayHigh")).toHaveText("Day high 757.50");
  expect(await beside("cmDayHigh")).toEqual(["758", "757.075"]);
  // the price's pill is over every other line's (operator 2026-12-30: "i should always be able
  // to the the price pill on the lines column"): with the day's high and low a cent either side
  // of the price, the price's pill is what shows from its left edge to its right
  sock.quotes([priceRow("SPY", 757.075, { HIGH_PRICE: 757.085, LOW_PRICE: 757.065 })]);
  await expect(page.locator("#cmDayLow")).toHaveText("Day low 757.07");
  expect(await beside("cmDayLow")).toEqual(["757.075", "757"]);
  expect(
    await page.locator("#cmSpot .cms-pill").evaluate((pill) => {
      pill.scrollIntoView({ block: "center" });
      const r = pill.getBoundingClientRect();
      return [r.left + 6, (r.left + r.right) / 2, r.right - 6].map((x) =>
        pill.contains(document.elementFromPoint(x, (r.top + r.bottom) / 2)),
      );
    }),
  ).toEqual([true, true, true]);
  // every strike's row holds: the lines are rows of their own
  await expect(page.locator(STRIKES)).toHaveCount(body.rows.length);
  // the lane: the strike the price is more likely to touch first, and where a move stalls or
  // speeds up, in the served words
  // the model runs without the leveraged funds, not known in this capture, and still calls
  // the strike touched first: the lane's call is drawn at it, in the served words
  expect([o.target_strike, o.target_odds_text]).toEqual([758, "55"]);
  expect([typeof o.target_said, o.target_reason]).toEqual(["string", null]);
  await expect(page.locator("#cmCall")).toHaveCount(1);
  await expect(page.locator("#cmRows .cms-call")).toHaveCount(1);
  await expect(page.locator("#cmCall")).toHaveAttribute("title", o.target_said);
  const marked = body.rows.filter((row) => row.path_said);
  expect(marked.map((row) => [row.strikePrice, row.path_said])).toEqual([
    [758, "stalls: long gamma"],
    [757, "stalls: long gamma"],
  ]);
  // where a move stalls or speeds up is the Gamma effect cell's own words, on its hover
  // (operator 2026-12-27: the column says it by number and colour; no second pill)
  for (const row of marked) {
    const cell = page.locator(STRIKES + '[data-p="' + row.strikePrice + '"] td').nth(6);
    await expect(cell).toHaveText(row.amplifier_text);
    const told = await cell.getAttribute("title");
    expect(told).toContain(row.path_said + ". " + row.path_hover);
  }
  await expect(page.locator(".cms-path")).toHaveCount(0);
  // the key levels past the strikes shown, in the program's words
  expect(body.levels_above.length).toBe(1);
  await expect(page.locator("#cmRows tr.cms-edge")).toHaveText(
    "▲ above the shown strikes: " + body.levels_above[0].text,
  );
  expect(errs).toEqual([]);
});

// INDUCED: MRVL's capture holds no live price, so its rows' scores are served "-" with why
const STOPPED = require("../fixtures/real_spy_confluence_at_a_stopped_price_2026_10_22.json");
const STOPPED_ROW = priceRow("SPY", 773.1269, {
  feed_live: false,
  feed_label: "OFFLINE",
  outage: "Schwab's stock quotes feed down during After-Hours",
  TRADE_TIME_MILLIS_text: "Thu 10/22 03:39 PM CT",
  trade_age_text: "1h 21m",
});

// SPY's matrix at its stopped price: the agreed page, whose price is a line of its table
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

test("the price is a line among the strikes, the header's own price in its pill; while not live it says so", async ({
  page,
}) => {
  // the price is one line of the table, between the two strikes that hold it, the header's own
  // price in its pill (one producer); while not live the pill says so with the row's word, time
  // and age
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
  expect(await line.locator("td").evaluate((el) => getComputedStyle(el).borderTopStyle)).toBe(
    "solid",
  );
  const owed = STOPPED.obligations;
  // the session is over, so no ruler and no move are served: the expected move's card holds
  // dashes, no bar, and the served reason; its lines are not drawn
  expect(STOPPED.ruler).toBeNull();
  const move = page.locator("#cmMove");
  await expect(move.locator(".cms-v")).toHaveText("± - · 15 min ± -");
  await expect(move.locator(".cms-fill")).toHaveCount(0);
  await expect(move.locator(".cms-mark")).toHaveCount(0);
  expect(await move.getAttribute("title")).toContain(owed.lean_reason);
  await expect(page.locator("#cmMoveHigh")).toBeHidden();
  await expect(page.locator("#cmMoveLow")).toBeHidden();
  await expect(page.locator("#cmDirection .cms-v")).toHaveText("-");
  expect(await page.locator("#cmDirection").getAttribute("title")).toContain(owed.lean_reason);
  // its place: under the last strike above the price, over the first strike under it
  const around = (price) => {
    const under = strikes.findIndex((s) => s < price);
    return [String(strikes[under - 1]), String(strikes[under])];
  };
  const beside = () =>
    line.evaluate((tr) => [
      tr.previousElementSibling.getAttribute("data-p"),
      tr.nextElementSibling.getAttribute("data-p"),
    ]);
  expect(await beside()).toEqual(around(773.1269));
  // no strike's row is the price's: every strike is drawn, and the price's line is one more
  await expect(page.locator(STRIKES)).toHaveCount(STOPPED.rows.length);
  await expect(page.locator("#cmRows tr:not([hidden])")).toHaveCount(
    STOPPED.rows.length +
      1 +
      (STOPPED.levels_above.length ? 1 : 0) +
      (STOPPED.levels_below.length ? 1 : 0),
  );
  // a new price moves only that line: the strikes' rows hold, and a price past them hides it
  await page
    .locator(STRIKES)
    .first()
    .evaluate((tr) => (tr.dataset.kept = "yes"));
  const moved = (strikes[1] + strikes[2]) / 2;
  sock.quotes([priceRow("SPY", moved)]);
  await expect(tag).toHaveText(decimals(moved, 2));
  await expect(tag).not.toHaveClass(/stale/);
  await expect.poll(beside).toEqual(around(moved));
  await expect(page.locator(STRIKES).first()).toHaveAttribute("data-kept", "yes");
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
  // the agreed page's one heading, and no other
  await expect(page.locator("#cmBody h1")).toHaveText(body.ticker + " Confluence");
  // served: the expiry the program read, in its words
  await expect(page.locator("#cmMeta")).toContainText(body.expiry_said);
  expect(body.expiry_said).toBe("expiry 10/09/2026");
  await expect(page.locator("#cmBody select")).toHaveCount(0); // no dropdown of its own
  // each row's key levels in the program's words, a pill a level, its served words on hover
  const tagged = rows.map((r, i) => [r, i]).filter(([r]) => r.tags.length);
  expect(tagged.length).toBeGreaterThan(0);
  for (const [r, i] of tagged) {
    const pills = page.locator(STRIKES).nth(i).locator("td").nth(col("Key levels")).locator("span");
    await expect(pills).toHaveText(r.tags.map((t) => t.text));
    for (const [k, t] of r.tags.entries())
      await expect(pills.nth(k)).toHaveAttribute("title", t.hover);
  }
  // each row's grade, its served words and why on hover
  const grade = page.locator(STRIKES).first().locator("td").nth(col("Grade"));
  await expect(grade).toHaveText(rows[0].record_grade_text);
  await expect(grade).toHaveAttribute("title", rows[0].record_grade_reason);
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

test("with the market closed the agreed page reads the next session: its close named, the move and the lean drawn, no next 15 minutes (operator 2026-12-13)", async ({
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
    [body.status_text, body.expiry_said, body.to_close_text, ...body.notes].join(" · "),
  );
  // the move left and its bounds are drawn, the lean too: none a dash; the next 15 minutes'
  // move is one, the regular session being closed
  expect(owed.move_near).toBeNull();
  await expect(page.locator("#cmMove .cms-v")).toHaveText(
    "± " + owed.move_left_text + " · 15 min ± -",
  );
  await expect(page.locator("#cmMove .cms-fill")).toHaveCount(1);
  await expect(page.locator("#cmMove .cms-ends span")).toHaveText([
    owed.move_low_text,
    owed.move_high_text,
  ]);
  await expect(page.locator("#cmDirection .cms-v")).toHaveText(owed.lean_said + " to close");
  // no next 15 minutes while the regular session is closed: a dash, and why on the hover
  await expect(page.locator("#cmNearLean")).toHaveText("15 min -");
  expect([owed.lean_near_said, owed.lean_near_reason]).toEqual([
    null,
    "the regular session is closed: there is no next 15 minutes",
  ]);
  expect(await page.locator("#cmDirection").getAttribute("title")).toContain(owed.lean_near_reason);
  expect(await page.locator("#cmHedge").getAttribute("title")).toContain(
    "Into the close (from " + body.into_from_text + ")",
  );
  // each strike's odds of a touch by that close, the market's and the model's; the next 15
  // minutes a dash that says why on hover, never shaded: the regular session is closed
  for (const [k, row] of body.rows.entries()) {
    const cells = page.locator(STRIKES).nth(k).locator("td");
    expect(row.touch_near).toBeNull();
    await expect(cells.nth(col("Touchmarket"))).toHaveText(row.touch_baseline_text + "%");
    await expect(cells.nth(col("Touchmodel"))).toHaveText(row.touch_close_text + "%");
    const near = cells.nth(col("Touch15 min"));
    await expect(near).toHaveText("-");
    await expect(near).toHaveClass(/cms-missing/);
    await expect(near).toHaveAttribute("title", row.touch_near_reason);
    // the odds by the close are computed now: live cells, no last-value words on them
    expect(row.touch_reason).toBeNull();
    await expect(cells.nth(col("Touchmodel"))).not.toHaveClass(/cms-aged/);
  }
});

test("a value of the last session is amber where it is read, never shaded as live (operator 2026-12-26)", async ({
  page,
}) => {
  // INDUCED on the closed market's answer: the last session's call standing in the 15-minute
  // cell, the order flow card and the depth card, as the program serves them after a close
  // (tests/test_matrix_closed_market_v1.py, tests/test_matrix_report_v1.py)
  const said = "last value, Fri 12/11 02:45 PM CT · 2d old: not live";
  const body = {
    ...CLOSED.confluence,
    last_values_text: said,
    touch_near_head_text: "Last session",
    rows: CLOSED.confluence.rows.map((row) => ({
      ...row,
      touch_near: 40,
      touch_near_text: "40",
      touch_near_reason: said,
      touch_near_aged: true,
    })),
    obligations: {
      ...CLOSED.confluence.obligations,
      quote_flow: 3220000,
      quote_flow_text: "+$3.22M bought",
      quote_flow_from_pct: 50,
      quote_flow_width_pct: 10,
      quote_flow_reason: said,
      quote_flow_aged: true,
      price_response: -0.1,
      price_response_text: "-0.1× its usual",
      price_response_reason: said,
      price_response_aged: true,
    },
  };
  await page.setViewportSize({ width: 1920, height: 1080 });
  await mockPriceSocket(page, [], undefined, { confluence: body });
  await openMatrix(page);
  // the heading says what stands, in words, with no hover
  await expect(page.locator("#cmMeta")).toContainText(said);
  // and the 15-minute column says whose odds it shows, over its name, in amber (operator
  // 2026-12-26); in a session it says nothing over it
  const nearHead = page.locator("#cmFrame thead tr").nth(1).locator("th").nth(col("Touch15 min"));
  await expect(nearHead).toHaveText("Last sessionTouch15 min");
  await expect(nearHead.locator("small.cms-aged")).toHaveText("Last session");
  const amber = await page
    .locator("#cmLegend .cms-aged")
    .evaluate((el) => getComputedStyle(el).color);
  for (const k of body.rows.keys()) {
    const cells = page.locator(STRIKES).nth(k).locator("td");
    const near = cells.nth(col("Touch15 min"));
    await expect(near).toHaveText("40%");
    await expect(near).toHaveClass(/cms-aged/);
    await expect(near).toHaveAttribute("title", said);
    expect(await near.evaluate((el) => getComputedStyle(el).color)).toBe(amber);
    expect(await near.getAttribute("style")).toBeNull();
  }
  for (const id of ["#cmFlow", "#cmDepth"]) {
    const value = page.locator(id + " .cms-v");
    await expect(value).toHaveClass(/cms-aged/);
    expect(await value.evaluate((el) => getComputedStyle(el).color)).toBe(amber);
    expect(await page.locator(id).getAttribute("title")).toContain(said);
  }
  // the legend says what amber is
  await expect(page.locator("#cmLegend")).toContainText("amber: not live");
});

test("a ticker switch leaves nothing of the last ticker's matrix", async ({ page }) => {
  await openSpyMatrix(page, []);
  await expect(page.locator(STRIKES).first()).toBeVisible();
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
  await expect(page.locator(STRIKES)).toHaveCount(served(FRONT).rows.length);
  failed = true;
  sock.changed("confluence");
  await expect(page.locator("#cmBody .placeholder")).toHaveText(words);
  await expect(page.locator(STRIKES)).toHaveCount(0);
  expect(errs).toEqual([]);
});

test("the READ leads the page: each strike beside the price, what it did, where the price is, what changed it and what it said before (operator 2026-12-26)", async ({
  page,
}) => {
  // SPY's panel of 2026-11-12 holds no stock message, so its READ is the reason alone
  const body = SPY_PANELS.confluence;
  let now = body;
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await page.setViewportSize({ width: 1920, height: 1080 });
  const sock = await mockPriceSocket(page, [], undefined, { confluence: () => now });
  await openMatrix(page);
  const strip = page.locator("#cmRead");
  await expect(strip).toHaveAttribute("title", body.level_reads_rule_text);
  await expect(strip.locator(".cms-read-k")).toHaveText("Read EST.");
  await expect(strip.locator(".cms-read-line")).toHaveCount(0);
  await expect(strip).toContainText(body.level_reads_reason);
  // the READ lines the real code served on SPY's messages of 2026-12-24 at 12:34:00 ET
  // (tests/e2e/fixtures/level_reads_spy_2026_12_24.json), drawn as sent: 740 contested first,
  // the nearer strike, then 739; each its label, its words and since when; then which way each
  // reading leans, the price's answer to the flow, its calls and puts, who traded at the
  // strike over the last minute, the price against the strike and the pressure now; then what changed it; then what it said before
  // INDUCED: the minute's refill beside them, the recorded minute's own shares worked out by
  // hand in tests/test_level_read_v1.py (ask 8,560 added of 10,360 removed, bid 16,080 of
  // 9,600): the panel's capture is another day's and holds no quote change
  const refill = { ask_refill: 8560 / 10360, bid_refill: 16080 / 9600 };
  now = { ...body, ...READS.contested, obligations: { ...body.obligations, ...refill } };
  sock.changed("confluence");
  const lines = strip.locator(".cms-read-line");
  await expect(lines).toHaveCount(2);
  // the minute's answer is the ticker's, the same on every line: said once, under the lines,
  // with each side's refill as its percent and its bar (the mark is the whole, 100%)
  const tape = page.locator("#cmTape");
  const answer = READS.contested.level_reads[0].read_answer_text;
  expect(READS.contested.level_reads.map((r) => r.read_answer_text)).toEqual([answer, answer]);
  await expect(tape.locator("> span").first()).toHaveText(answer);
  await expect(tape).toHaveAttribute("title", answer + " " + body.obligations.refill_said);
  await expect(tape.locator("b")).toHaveText(["83%", "168%"]);
  expect(await along(tape.locator(".cms-refill i").nth(0), "width")).toBeCloseTo(41.3, 0);
  expect(await along(tape.locator(".cms-refill i").nth(1), "width")).toBeCloseTo(83.8, 0);
  expect(await tape.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  for (const [k, r] of READS.contested.level_reads.entries()) {
    const rows = lines.nth(k).locator("> div");
    await expect(rows.nth(0).locator(".cms-pill")).toHaveText(r.read_label);
    await expect(rows.nth(0).locator("b")).toHaveText(r.read_said);
    await expect(rows.nth(0).locator(".cms-dim")).toHaveText(r.read_since_text);
    const now = [r.read_where_text, r.read_pressure_text].join(" · ");
    // which way each reading leans first, then the price's answer to the flow, the strike's
    // calls and puts, who traded at the strike over the last minute, and the price and
    // pressure now, each as served
    const rest = [r.read_options_text, r.read_response_text, now].join(" ");
    const road = [r.read_leans_text, rest].join(" ");
    await expect(rows.nth(1)).toHaveText(road);
    await expect(rows.nth(1)).toHaveAttribute("title", road);
    await expect(rows.nth(1).locator(".cms-dim")).toHaveText(rest);
    expect(r.read_leans_text).toMatch(/^Leans \(est\.\), /);
    expect(r.read_answer_text).toMatch(/^Quote's middle /);
    expect(r.read_options_text).toMatch(/^Calls at \d+.*\. Puts at \d+/);
    expect(r.read_response_text).toMatch(
      /^(At \d+: (net .+ \(est\.\)|side unknown)|No observed trade at \d+)\. Within \d+\.\d+: /,
    );
    await expect(rows.nth(2)).toHaveText(r.read_trigger_text + " · " + r.read_past_text);
    await expect(rows.nth(2)).toHaveAttribute(
      "title",
      r.read_trigger_text + " · " + r.read_past_text,
    );
    // the line he acts on is never cut: the label, the READ and since when
    expect(await rows.nth(0).evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  }
  await expect(lines.nth(0).locator("b")).toHaveText("740 contested");
  await expect(lines.nth(0).locator(".cms-pill")).toHaveText("wait");
  await expect(lines.nth(0).locator(".cms-pill")).not.toHaveClass(/cms-near/);
  // a candidate is marked one, never an entry; the price exactly at the strike is one line
  await expect(lines.nth(1).locator(".cms-pill")).toHaveClass(/cms-near/);
  // the strip is short and over the band; the last strike is still on the one screen
  const box = await strip.boundingBox();
  const band = await page.locator("#cmBand").boundingBox();
  expect(box.height).toBeLessThanOrEqual(80);
  expect(box.y + box.height).toBeLessThanOrEqual(band.y);
  const last = await page.locator(STRIKES).last().boundingBox();
  expect(last.y + last.height).toBeLessThanOrEqual(1080);
  // 12:24:30 ET, ten seconds into the candidate: the READ changed, and says so
  now = { ...body, ...READS.candidate };
  sock.changed("confluence");
  await expect(lines).toHaveCount(1);
  await expect(lines.nth(0).locator(".cms-pill")).toHaveText("candidate");
  await expect(lines.nth(0).locator("b")).toHaveText(
    "740 regained; the push back below failed (selling pressure on the retest)",
  );
  await expect(lines.nth(0).locator("> div").nth(1)).toContainText("price 740.00 is at 740");
  expect(errs).toEqual([]);
});

test("the funds' trade is said with its share of the index future's normal close when served", async ({
  page,
}) => {
  // the closed-market payload serves no funds' trade, so no share is said; INDUCED: the same
  // payload with a trade and its share served, in the words calc.obligations.funds_share writes
  const body = CLOSED.confluence,
    said =
      "11% of what /NQ normally trades in a session's last 30 minutes " +
      "($23.70B, the median of recent sessions)";
  expect(body.obligations.into_funds_share_text).toBeNull();
  let now = body;
  const sock = await mockPriceSocket(page, [], undefined, { confluence: () => now });
  await openMatrix(page);
  await expect(page.locator("#cmHedge")).toBeVisible();
  expect(await page.locator("#cmHedge").getAttribute("title")).not.toContain("/NQ");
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
  await expect
    .poll(() => page.locator("#cmHedge").getAttribute("title"))
    .toContain("leveraged funds must buy $2.59B (" + said + ")");
});

// operator 2026-12-27: "why can't you put that thin band below the matrix", and of the page
// with each fact once and the band under the table, "this is better"; entry and exit are the
// model's own call said as a setup. Real data: SPY's panel of 2026-11-12
test("under the table, one strike's band: the setup, each family's points, the dealers' trades, what is not known; a row's click picks its strike", async ({
  page,
}) => {
  const { errs } = await openAgreedPage(page);
  const body = SPY_PANELS.confluence,
    o = body.obligations;
  const at = (strike) => body.rows.find((row) => row.strikePrice === strike);
  const band = page.locator("#cmStrike");
  // with no row picked the band is the strike the model's call names, and its row is marked
  expect([o.target_strike, o.wrong_if_strike_text, o.target_odds_text]).toEqual([758, "756", "55"]);
  let row = at(758);
  await expect(band.locator(".cms-sb-id b")).toHaveText("758");
  await expect(band.locator(".cms-sb-id .cms-dim")).toHaveText(row.distance_text + " pts");
  await expect(page.locator("#cmRows tr.cms-picked")).toHaveAttribute("data-p", "758");
  // the setup: the model's call whole, each value served; an estimate, the call's own words on
  // the hover
  const setup = band.locator("#cmSetup");
  await expect(setup.locator("h4")).toHaveText("Setup EST.");
  await expect(setup.locator(".cms-setup")).toHaveClass(/pos/);
  await expect(setup.locator(".cms-pair")).toHaveText([
    "wrong at756",
    "758 first55%",
    // the baseline the report card grades the call against, beside it
    "options' own odds" + o.target_priced_odds_text + "%",
    "touch in " + o.near_window_text + row.touch_near_text + "%",
    "holds if touched" + row.hold_if_touched_text + "%",
  ]);
  expect([row.touch_near_text, row.hold_if_touched_text]).toEqual(["43", "24"]);
  // each family's points on the strike's odds, to a tenth, with its standard error; the
  // leveraged funds, not known in this capture, are "-", never 0
  const families = band.locator("#cmFamilies");
  await expect(families).toHaveAttribute("title", row.touch_parts_said);
  expect(row.touch_close_parts).toMatchObject({
    dealer_points: 0.15000000000000568,
    funds_points: null,
  });
  // the order flow's points too, a fourth family: "-" in this capture, which holds no push
  expect(row.touch_close_parts.flow_points).toBeNull();
  await expect(families.locator(".cms-fam b")).toHaveText([
    "+0.2",
    "-0.1",
    "-",
    "-",
    "-0.9",
    "-0.7",
    "-",
    "-",
  ]);
  await expect(families.locator(".cms-fam").nth(0)).toHaveText("dealers+0.2± 0.2");
  await expect(families.locator(".cms-fam").nth(2)).toHaveText("funds-");
  await expect(families.locator(".cms-fam").nth(3)).toHaveText("order flow-");
  // a bar from the middle: points added draw right of it and points taken left of it,
  // their size against 20 points
  expect(await along(families.locator(".cms-half.pos i").nth(0), "width")).toBeCloseTo(0.8, 0);
  expect(await along(families.locator(".cms-half.neg i").nth(0), "width")).toBeCloseTo(0, 0);
  expect(await along(families.locator(".cms-half.pos i").nth(5), "width")).toBeCloseTo(0, 0);
  // the left half's box holds the 1px middle line, which a bar's share of it leaves out
  const taken = await families
    .locator(".cms-half.neg i")
    .nth(5)
    .evaluate((el) => {
      const half = getComputedStyle(el.parentElement);
      const inside =
        el.parentElement.getBoundingClientRect().width -
        parseFloat(half.borderLeftWidth) -
        parseFloat(half.borderRightWidth);
      return (el.getBoundingClientRect().width / inside) * 100;
    });
  expect(taken).toBeCloseTo(3.6, 0);
  // the dealers' trades behind the strike, each as served
  await expect(band.locator("#cmBehind .cms-pair b")).toHaveText([
    row.to_get_through_text,
    row.dealer_hedge_text,
    row.vanna_trade_text,
    row.decay_to_close_text,
    row.expiry_unwind_text,
  ]);
  // what the row does not know, a chip each with its served reason
  const chips = band.locator("#cmUnknown .cms-chips span");
  await expect(chips).toHaveText([
    "hold score",
    "volume",
    "signed volume",
    "order imbalance",
    "volatility change",
    "skew change",
    "volume pace",
  ]);
  await expect(chips.nth(0)).toHaveAttribute("title", row.hold_score_reason);
  await expect(chips.nth(6)).toHaveAttribute("title", row.pace_reason);
  // a row's click picks its strike: the band is that strike's, the table does not move, and
  // the setup says where the call is
  const before = await page.locator(STRIKES + '[data-p="752"]').boundingBox();
  await page
    .locator(STRIKES + '[data-p="756"] td')
    .nth(2)
    .click();
  row = at(756);
  await expect(band.locator(".cms-sb-id b")).toHaveText("756");
  await expect(page.locator("#cmRows tr.cms-picked")).toHaveAttribute("data-p", "756");
  await expect(setup.locator(".cms-setup")).toHaveCount(0);
  await expect(setup).toContainText("the model's call is at 758, not here");
  await expect(band.locator("#cmBehind .cms-pair b").first()).toHaveText(row.to_get_through_text);
  expect(await page.locator(STRIKES + '[data-p="752"]').boundingBox()).toEqual(before);
  // picked again, the band is the model's own call's again; Enter on a row picks it too
  await page
    .locator(STRIKES + '[data-p="756"] td')
    .nth(2)
    .click();
  await expect(band.locator(".cms-sb-id b")).toHaveText("758");
  await page.locator(STRIKES + '[data-p="754"]').press("Enter");
  await expect(band.locator(".cms-sb-id b")).toHaveText("754");
  // the legend takes no row: it opens from its chip in the heading
  await expect(page.locator("#cmLegend")).toBeHidden();
  await page.locator("#cmKey").hover();
  await expect(page.locator("#cmLegend")).toBeVisible();
  // the whole page, the band too, is on the one screen
  const box = await band.boundingBox();
  expect(box.y + box.height).toBeLessThanOrEqual(1080);
  expect(errs).toEqual([]);
});
