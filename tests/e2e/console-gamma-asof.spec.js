// @ts-check
/**
 * #4 PER-PANEL SOURCE / AS-OF / FRESHNESS - each Gamma panel discloses ITS OWN canonical source and
 * as-of, formatted from server-owned fields. There is NO single global "LIVE": the terrain-derived
 * panels (GEX-by-strike) show the terrain generation's age, while Strike Detail shows the vendor
 * chain scope and the chart shows the price-bars clock AND the GEX levels clock as two separate
 * badges. Stale server state -> stale badge styling. Offline.
 */
const path = require("path");
const { test, expect } = require("./fixtures/test");
const { routeWatchlist } = require("./fixtures/watchlist");
const { mockPriceSocket, chainAt, priceRow } = require("./fixtures/price_socket");
const { holdClock } = require("./fixtures/settled");

// the heatmap, the levels and the strikes panel as the server sends them on CRWD's real chain
// (held to the server by tests/test_vanna_charm_by_strike_v1.py): LIVE, with the chain's own
// time and age
const REAL = require("./fixtures/vanna_charm_panels_crwd.json");
const SURFACE = REAL.surface,
  TERRAIN = REAL.terrain,
  STRIKES = REAL.strikes;
const BARS = {
  ticker: "SPY",
  bars: [99.6, 99.9, 100.1, 100.0].map(function (c, i) {
    return {
      t: 1757000000 + i * 60,
      OPEN_PRICE: c - 0.1,
      HIGH_PRICE: c + 0.2,
      LOW_PRICE: c - 0.2,
      CLOSE_PRICE: c,
      VOLUME: 1000 + i,
    };
  }),
  // push.bars' newest minute, labelled by time_et.ct_label
  last_bar: { bar_start: 1757000180, bar_start_text: "Thu 09/04 10:36 AM CT" },
};
const CONTRACTS = [
  {
    GAMMA: 0.021,
    DELTA: 0.52,
    GAMMA_text: "0.021",
    DELTA_text: "0.52",
  },
  {
    GAMMA: 0.019,
    DELTA: -0.48,
    GAMMA_text: "0.019",
    DELTA_text: "-0.48",
  },
];
const CHAIN = {
  ticker: "SPY",
  expirationDate: "2026-09-11T20:00:00.000+00:00", // in the form Schwab sends one
  expirationDate_text: "09/11/2026", // time_et.expiration_text of it
  available: true,
  chain_scope: { kind: "complete_single_expiry", kind_text: "complete (ALL)" }, // push.chain.SCOPE_TEXT
  // push.chain's ladder: the strike's call and put rows, no surface value (net_gex unknown)
  ladder: [{ strikePrice: 100, call: CONTRACTS[0], put: CONTRACTS[1], net_gex: null }],
};
function routes(over = {}) {
  return async (page) => {
    await routeWatchlist(page, ["SPY"]);
    return mockPriceSocket(page, [], undefined, {
      bars: BARS,
      terrain: TERRAIN,
      strikes: over.strikes || STRIKES,
      surface: over.surface || SURFACE,
      chain: chainAt(over.chain || CHAIN),
    });
  };
}

test.describe("#4 per-panel source / as-of / freshness", () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
    });
  });

  test("GEX-by-strike discloses its terrain source + as-of (not a global LIVE)", async ({
    page,
  }) => {
    await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const badge = page.locator("#gbsSrc .asof");
    await expect(badge).toBeVisible();
    await expect(badge).toContainText("terrain · LIVE"); // the served levels_state
    await expect(badge).toContainText(STRIKES.levels_age_text); // the server's own age
  });

  test("while the push is down a badge's age is hidden and its time stands, until the price's row", async ({
    page,
  }) => {
    await holdClock(page);
    const sock = await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const age = page.locator("#gbsSrc .asof .asof-age");
    await expect(age).toBeVisible();
    await page.clock.runFor(3500); // past the push's 3 s silence
    await expect(age).toBeHidden();
    await expect(page.locator("#gbsSrc .asof")).toBeVisible(); // its word and time stand
    sock.quotes([priceRow("SPY", 100)]); // the price's own row ends it
    await expect(age).toBeVisible();
  });

  test("GEX-by-strike after its option close reads CLOSE with the close values' time and age (the route's own answer)", async ({
    page,
  }) => {
    // the strikes panel for SPY's 2026-10-22 close publication, read at 18:00 ET (tests/test_level_crosses_wire.py)
    const CLOSED = require(
      path.join(__dirname, "..", "fixtures", "real_spy_strikes_at_a_stopped_price_2026_10_22.json"),
    );
    await routes({ strikes: CLOSED })(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const badge = page.locator("#gbsSrc .asof");
    await expect(badge).toHaveText(
      "terrain · CLOSE · " + CLOSED.levels_time_ct + " · " + CLOSED.levels_age_text,
    );
    await expect(badge).not.toHaveClass(/ live/);
  });

  test("GEX-by-strike keeps the chain time beside its age", async ({ page }) => {
    await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const badge = page.locator("#gbsSrc .asof");
    await expect(badge).toContainText("terrain · LIVE");
    await expect(badge).toContainText(STRIKES.levels_time_ct);
    await expect(badge).toContainText(STRIKES.levels_age_text);
    // the row the server marks as the price's, drawn with its mark
    const atPrice = STRIKES.today.filter((r) => r.marks.some((m) => m.kind === "spot"));
    await expect(page.locator("#gbsBody .gbs-row.mark-spot .gbs-k")).toHaveText(
      atPrice.map((r) => r.strikePrice_text),
    );
  });

  test("Strike Detail discloses the vendor chain scope", async ({ page }) => {
    await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    // the spot strike is auto-selected on load -> Strike Detail loads the chain
    const badge = page.locator("#sdSrc .asof");
    await expect(badge).toContainText("vendor");
    await expect(badge).toContainText("complete (ALL)");
  });

  // INDUCED: the chain as push.chain answers it with no chain to answer from (its scope and the
  // words served with it), then a scope and words the page has never held: the badge draws the
  // served words and picks none
  for (const [kind, words] of [
    ["unavailable", "unavailable"],
    ["a_scope_only_the_server_knows", "as only the server says"],
  ]) {
    test(`Strike Detail's chain badge says the served words of the scope ${kind}`, async ({
      page,
    }) => {
      await routes({
        chain: {
          ticker: "SPY",
          expirationDate: null,
          ladder: [],
          available: false,
          chain_scope: { kind: kind, reason: "no listed expiry for this ticker", kind_text: words },
        },
      })(page);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page.locator("#sdSrc .asof")).toContainText("vendor · " + words);
    });
  }

  test("the two panels show DIFFERENT source truths, not one merged status", async ({ page }) => {
    await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#gbsSrc .asof")).toContainText("terrain · LIVE");
    await expect(page.locator("#sdSrc .asof")).toContainText("vendor");
    const gbs = await page.locator("#gbsSrc .asof").innerText();
    const sd = await page.locator("#sdSrc .asof").innerText();
    expect(gbs).not.toEqual(sd); // independent disclosures, never one global LIVE
  });

  test("the Chart shows the price-bars clock AND the GEX levels clock separately", async ({
    page,
  }) => {
    await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator(".vtab", { hasText: "Chart" }).click();
    const asof = page.locator("#chartBody .chart-asof");
    // bars clock: the served time of the newest minute
    await expect(asof).toContainText("price 1m · Thu 09/04 10:36 AM CT");
    await expect(asof).toContainText("GEX terrain · LIVE"); // levels clock (separate)
  });

  test("the Chart GEX badge keeps the chain time", async ({ page }) => {
    await routes()(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator(".vtab", { hasText: "Chart" }).click();
    const asof = page.locator("#chartBody .chart-asof");
    await expect(asof).toContainText("GEX terrain · LIVE");
    await expect(asof).toContainText(STRIKES.levels_time_ct);
    await expect(asof).toContainText(STRIKES.levels_age_text);
  });

  test("a stale terrain generation makes the GEX-by-strike badge read stale (the route's own answer)", async ({
    page,
  }) => {
    // the strikes panel for SPY's 2026-10-22 close publication after the next day's close,
    // 2026-10-23 16:30 ET, no chain fetched since (tests/test_level_crosses_wire.py)
    const STALE = require(
      path.join(
        __dirname,
        "..",
        "fixtures",
        "real_spy_strikes_after_the_next_close_2026_10_23.json",
      ),
    );
    await routes({ strikes: STALE })(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const badge = page.locator("#gbsSrc .asof");
    await expect(badge).toHaveClass(/stale/);
    await expect(badge).toHaveText(
      "terrain · STALE · " + STALE.levels_time_ct + " · " + STALE.levels_age_text,
    );
    await expect(badge).toHaveAttribute("title", STALE.levels_stale_reason);
  });
});
