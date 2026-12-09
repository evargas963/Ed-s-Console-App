// @ts-check
/**
 * Options Time & Sales (operator field-inventory audit, 2026-09-13) — the embedded #ofBody
 * widget on the Gamma pane, rebuilt to the operator's own required schema: Time | Symbol |
 * Expiry | Type | Strike | Bid x Size | Ask x Size | Trade | Size | Premium | Volume | OI |
 * IV | Delta | provenance. Sourced from the `tape` panel on the page's socket (native LEVELONE_OPTIONS trade
 * prints, each with its contract's terms and open interest from the chain record — see
 * server.tape and app.options.order_flow.history.tape_row). No
 * buy/sell aggressor side is ever fabricated; `landed` states only the mechanical
 * fact of where a print landed relative to that same tick's own bid/ask.
 */
const { test, expect } = require("./fixtures/test");
const { pushExpiries } = require("./fixtures/expiries");
const { routeWatchlist } = require("./fixtures/watchlist");
// the strikes panel as the server sends it on CRWD's real chain (held to the server by
// tests/test_vanna_charm_by_strike_v1.py)
const REAL = require("./fixtures/vanna_charm_panels_crwd.json");

// (and the levels and the heatmap of the same chain)
const TERRAIN = REAL.terrain,
  SURFACE = REAL.surface;
const BARS = { ticker: "SPY", bars: [] };

const TAPE_ROW = {
  // TRADE_TIME_MILLIS_text: history.tape_row's time_et.ct_clock of TRADE_TIME_MILLIS
  TRADE_TIME_MILLIS: 1789166557500,
  TRADE_TIME_MILLIS_text: "17:42:37.500 CT",
  key: "SPY   260918C00600000",
  // Schwab's expirationDate as sent, in the form of the captured SPY chain
  // (tests/fixtures/real_spy_option_contract_type_2026_10_23.json)
  expirationDate: "2026-09-18T20:00:00.000+00:00",
  expirationDate_text: "09/18/2026", // history.tape_row's time_et.expiration_text of it
  putCall: "CALL",
  strikePrice: 600,
  BID_PRICE: 1.17,
  BID_SIZE: 187,
  ASK_PRICE: 1.19,
  ASK_SIZE: 180,
  LAST_PRICE: 1.18,
  LAST_SIZE: 1,
  premium: 118.0,
  TOTAL_VOLUME: 70984,
  openInterest: 901,
  VOLATILITY: 7.16,
  DELTA: 0.357,
  // as history.tape_row serves them (numeric_contract.dollars_text, count_text, strike_text,
  // price_text, fixed_text)
  premium_text: "$118",
  TOTAL_VOLUME_text: "70,984",
  VOLATILITY_text: "7.16",
  BID_SIZE_text: "187",
  ASK_SIZE_text: "180",
  LAST_SIZE_text: "1",
  openInterest_text: "901",
  strikePrice_text: "600",
  BID_PRICE_text: "1.17",
  ASK_PRICE_text: "1.19",
  LAST_PRICE_text: "1.18",
  DELTA_text: "0.357",
  // where it landed, and that place in the "vs Market" column's words (history.LANDED_TEXT)
  landed: "inside_spread",
  landed_text: "inside",
};

async function intercept(page, tapeBody) {
  await routeWatchlist(page, ["SPY"]);
  await pushExpiries(page, [TAPE_ROW.expirationDate], undefined, {
    tape: tapeBody,
    bars: BARS,
    terrain: TERRAIN,
    surface: SURFACE,
    chain: {
      ticker: "SPY",
      expirationDate: null,
      ladder: [],
      available: false,
      chain_scope: {
        kind: "unavailable",
        reason: "no listed expiry for this ticker",
        kind_text: "unavailable", // push.chain.SCOPE_TEXT
      },
    },
    strikes: REAL.strikes,
  });
}

test.describe("Options Time & Sales (Gamma pane, native trade prints)", () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
    });
  });

  test("an empty tape discloses the reason, never a fabricated row", async ({ page }) => {
    await intercept(page, {
      ticker: "SPY",
      available: false,
      rows: [],
      reason: "no active/additional option contract selected for this ticker",
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const of = page.locator("#ofBody");
    await expect(of).toContainText("no active/additional option contract selected");
    await expect(of.locator("tbody tr:not(.of-empty)")).toHaveCount(0);
    // its words span the whole table, every column the head names
    const columns = await of.locator("thead th").count();
    await expect(of.locator("tr.of-empty td")).toHaveAttribute("colspan", String(columns));
  });

  test("a real trade print renders every required schema column with native values, never fabricated buy/sell", async ({
    page,
  }) => {
    await intercept(page, {
      ticker: "SPY",
      available: true,
      symbols: [TAPE_ROW.key],
      rows: [TAPE_ROW],
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const of = page.locator("#ofBody");
    await expect(of.locator("thead th")).toHaveText([
      "Time",
      "Symbol",
      "Exp",
      "Type",
      "Strike",
      "Bid×Size",
      "Ask×Size",
      "Trade",
      "Size",
      "Premium",
      "Vol",
      "OI",
      "IV (%)",
      "Δ",
      "vs Market",
    ]);
    const row = of.locator("tbody tr").first();
    // Schwab's trade time (1789166557500 ms = 2026-09-11 17:42:37 Central), not a receive time
    await expect(row.locator("td").nth(0)).toHaveText("17:42:37.500 CT");
    await expect(row.locator("td").nth(1)).toHaveText(TAPE_ROW.key); // exact vendor symbol, verbatim
    await expect(row.locator("td").nth(2)).toHaveText(TAPE_ROW.expirationDate_text); // served, with its year
    await expect(row.locator("td").nth(3)).toHaveText("CALL");
    await expect(row.locator("td").nth(4)).toHaveText("600");
    await expect(row.locator("td").nth(5)).toHaveText("1.17×187");
    await expect(row.locator("td").nth(6)).toHaveText("1.19×180");
    await expect(row.locator("td").nth(7)).toHaveText("1.18");
    await expect(row.locator("td").nth(8)).toHaveText("1");
    await expect(row.locator("td").nth(9)).toHaveText("$118");
    await expect(row.locator("td").nth(10)).toHaveText("70,984");
    await expect(row.locator("td").nth(11)).toHaveText("901");
    await expect(row.locator("td").nth(12)).toHaveText("7.16");
    await expect(row.locator("td").nth(13)).toHaveText("0.357");
    // where it landed is a mechanical bid/ask fact, never a buy/sell verdict
    await expect(row.locator(".of-cls")).toHaveText("inside");
    const bodyText = await of.innerText();
    expect(bodyText.toLowerCase()).not.toMatch(/\bbuy\b|\bsell\b|\bbought\b|\bsold\b/);
  });

  test("at-bid and at-ask prints are labelled by mechanical comparison, not aggressor inference", async ({
    page,
  }) => {
    const atBid = {
      ...TAPE_ROW,
      TRADE_TIME_MILLIS: TAPE_ROW.TRADE_TIME_MILLIS + 1000,
      TRADE_TIME_MILLIS_text: "17:42:38.500 CT",
      LAST_PRICE: 1.17,
      LAST_PRICE_text: "1.17",
      landed: "at_bid",
      landed_text: "at bid",
    };
    const atAsk = {
      ...TAPE_ROW,
      TRADE_TIME_MILLIS: TAPE_ROW.TRADE_TIME_MILLIS + 2000,
      TRADE_TIME_MILLIS_text: "17:42:39.500 CT",
      LAST_PRICE: 1.19,
      LAST_PRICE_text: "1.19",
      landed: "at_ask",
      landed_text: "at ask",
    };
    await intercept(page, {
      ticker: "SPY",
      available: true,
      symbols: [TAPE_ROW.key],
      rows: [atAsk, atBid],
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const rows = page.locator("#ofBody tbody tr");
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0).locator(".of-cls")).toHaveText("at ask"); // newest-first
    await expect(rows.nth(1).locator(".of-cls")).toHaveText("at bid");
  });

  test("where a print landed is said in the served words: below the bid, above the ask, not known", async ({
    page,
  }) => {
    // INDUCED from the row above: each other place history.quoted names with the words
    // history.LANDED_TEXT serves for it (none where no quote in force is known: the dash), then
    // a place and words the page has never held: the page draws the served words and picks none
    const landed = [
      ["outside_spread_low", "below bid", "below bid"],
      ["outside_spread_high", "above ask", "above ask"],
      ["unknown", null, "-"],
      ["a_place_only_the_server_knows", "where only the server says", "where only the server says"],
    ];
    const rows = landed.map(([where, words], i) => ({
      ...TAPE_ROW,
      TRADE_TIME_MILLIS: TAPE_ROW.TRADE_TIME_MILLIS - 1000 * i,
      landed: where,
      landed_text: words,
    }));
    await intercept(page, { ticker: "SPY", available: true, symbols: [TAPE_ROW.key], rows });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#ofBody tbody tr .of-cls")).toHaveText(landed.map((l) => l[2]));
  });
});
