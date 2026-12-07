/*
 * Trade Desk > Experimental draws the `experimental` panel as the server serves it and computes
 * nothing. The panel is the server's own answer for TSLA at 2026-10-07 09:40 ET, from Schwab's
 * real 5-minute bars and a year of opens (tests/e2e/fixtures/experimental_tsla.json, held to the
 * producer by tests/test_open_gap_v1.py). Any page error fails the test.
 */
const { test, expect } = require("./fixtures/test");
const { mockPriceSocket } = require("./fixtures/price_socket");
const { routeWatchlist } = require("./fixtures/watchlist");
const EXPERIMENTAL = require("./fixtures/experimental_tsla.json");

test("today's card, the record and the last 10 opens are drawn as served", async ({ page }) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await routeWatchlist(page, ["TSLA"]);
  await mockPriceSocket(page, [], undefined, { experimental: EXPERIMENTAL });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "experimental");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  const body = page.locator("#xpBody");
  await expect(body.locator(".xp-big").first()).toHaveText(EXPERIMENTAL.today_open.gap_text);
  const rec = EXPERIMENTAL.records[0];
  await expect(body).toContainText(rec.main.count_text);
  await expect(body).toContainText(EXPERIMENTAL.today_open.results[0].five_text);
  await expect(body).toContainText(rec.last_opens_title);
  expect(errs).toEqual([]);
});

// An index typed bare (SPX) is its panel's served key ($SPX); the shell passes the selected
// ticker's panels only, and the tab draws what it is passed. A switch leaves nothing of the last
// ticker's card: the served words for a panel on its way, as at start
test("an index typed bare draws its panel, and a ticker switch leaves nothing of the last card", async ({
  page,
}) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await routeWatchlist(page, ["TSLA", "SPX"]);
  let sendSpx = false; // SPX's panel is sent when the test says
  // INDUCED: TSLA's served answer stood in as SPX's (each frame carries the selected key)
  const panels = {
    experimental: (key) => (String(key).includes("SPX") && !sendSpx ? undefined : EXPERIMENTAL),
  };
  const sock = await mockPriceSocket(page, [], undefined, panels);
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "experimental");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  const body = page.locator("#xpBody");
  await expect(body.locator(".xp-big").first()).toHaveText(EXPERIMENTAL.today_open.gap_text);
  await page.evaluate(() => window.EdShell.setTicker("SPX"));
  const loading = await page.evaluate(() => window.EdShell.pageWords.loading_text);
  await expect(body).toHaveText(loading); // nothing of TSLA's card
  sendSpx = true;
  sock.changed("experimental");
  await expect(body.locator(".xp-big").first()).toHaveText(EXPERIMENTAL.today_open.gap_text);
  expect(errs).toEqual([]);
});

// AGENTS.md rule 4: each of the last opens' call is drawn with its served mark, and before the
// panel arrives the tab says so in the served words. INDUCED: the marks worded otherwise
test("the last opens' calls are drawn with their served marks", async ({ page }) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  await routeWatchlist(page, ["TSLA"]);
  const marked = (o) =>
    Object.assign({}, o, { called_mark: o.called ? "SERVED yes" : "SERVED no" });
  const panels = { experimental: undefined };
  const sock = await mockPriceSocket(page, [], undefined, panels);
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "experimental");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  const body = page.locator("#xpBody");
  const loading = await page.evaluate(() => window.EdShell.pageWords.loading_text);
  await expect(body).toHaveText(loading);
  const rec = EXPERIMENTAL.records[0];
  panels.experimental = Object.assign({}, EXPERIMENTAL, {
    records: [Object.assign({}, rec, { last_opens: rec.last_opens.map(marked) })].concat(
      EXPERIMENTAL.records.slice(1),
    ),
  });
  sock.changed("experimental");
  for (const o of rec.last_opens.map(marked))
    await expect(body.locator("tr", { hasText: o.day_text }).first()).toContainText(o.called_mark);
  expect(errs).toEqual([]);
});

test("an Experimental panel the program could not produce is said in the served words with why", async ({
  page,
}) => {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  // INDUCED: the program could not produce the panel, in live_ui's words for that
  const why = "the program could not produce this panel: OSError: bars read failed";
  await routeWatchlist(page, ["TSLA"]);
  await mockPriceSocket(page, [], undefined, { experimental: { failed: why } });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "TSLA");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "experimental");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  const said = await page.evaluate(
    (w) => window.EdShell.say("not_produced_why", { what: "Experimental panel", why: w }),
    why,
  );
  await expect(page.locator("#xpBody")).toHaveText(said);
  await expect(page.locator("#xpBody .xp-big")).toHaveCount(0);
  expect(errs).toEqual([]);
});
