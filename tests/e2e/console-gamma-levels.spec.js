// @ts-check
/**
 * D — Options/Gamma "Levels" view. Serializes the canonical levels panel (per-level
 * price/family/evidence_tier/provenance/staleness + carried VWAP) verbatim; computes nothing.
 * Proves the table renders the contract, discloses VWAP/absent/degraded honestly, marks no
 * proximity, and a level click drives the shared strike selection; and that each home of the
 * view (Options · Gamma · Levels, Liquidity · Levels) shows what its rows are made of, as
 * served: the price-level snapshot's time and age, the gamma levels' verdict and the price's
 * not-live mark. Offline.
 */
const { test, expect } = require("./fixtures/test");
const { decimals } = require("./fixtures/numbers");
const { pushExpiries } = require("./fixtures/expiries");
const { priceRow } = require("./fixtures/price_socket");
const { routeWatchlist } = require("./fixtures/watchlist");
// the strikes panel as the server sends it on CRWD's real chain (held to the server by
// tests/test_vanna_charm_by_strike_v1.py)
const REAL = require("./fixtures/vanna_charm_panels_crwd.json");
// SPY's levels panel during its session, as the route served it, and (INDUCED) as it read ten
// minutes on with no chain, bar, trade or heartbeat since: the keys that read differently
// (`later`) laid over it (both held to the route by tests/test_e2e_panels_two_day_v1.py)
const SPY = require("./fixtures/panels_spy_two_day.json");
const SERVED = SPY.levels["1"];
const LATER = Object.assign({}, SERVED, SPY.later.levels);
// the view's two badges as the page draws them from a panel: the price-level snapshot's time and
// age, and the gamma levels' verdict (its state word, time and age)
function badges(d) {
  return [
    ["reference levels", d.snapshot_time_ct, d.snapshot_age_text].join(" · "),
    ["terrain", d.levels_state, d.levels_time_ct, d.levels_age_text].join(" · "),
  ];
}
// the view's two homes: where each is, and the host it draws in
const HOMES = [
  ["Options · Gamma · Levels", "options", "gamma", "#levelsBody"],
  ["Liquidity · Levels", "liquidity", "levels", "#lvlBody"],
];

// $SPX's levels panel after 2026-10-02's close, whose bars carry no volume: its absent and
// estimated families as the program serves them, each with the phrase the screen shows (held to
// the producer by tests/test_trade_desk_served_v1.py)
const SPX = require("./fixtures/levels_spx_no_volume.json");
// SPY's served rows the tests read: the prior day's high, the VWAP, and the same-day Gamma Call
// beside the whole book's (zero_dte, drawn first)
const PDH = SERVED.levels.find((r) => r.id === "PDH");
const VWAP = SERVED.levels.find((r) => r.id === "VWAP");
const CALL_WALL = SERVED.zero_dte.find((r) => r.id === "call_wall");

// the panels the page's socket sends this test (a test sets its own levels before the page
// opens), and the program's side of that socket
let panels, sock;
async function intercept(page) {
  await routeWatchlist(page, ["SPY"]);
  panels = {
    levels: SERVED,
    bars: { available: false },
    tape: REAL.tape,
    terrain: REAL.terrain,
    strikes: REAL.strikes,
    surface: REAL.surface,
  };
  sock = await pushExpiries(page, ["2026-09-11T20:00:00.000+00:00"], undefined, panels);
}

test.describe("D — Gamma Levels view", () => {
  test.beforeEach(async ({ page }) => {
    await intercept(page);
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
      localStorage.setItem("ed_view", "levels");
    });
  });

  test("the levels spot keeps its last trade time", async ({ page }) => {
    // the spot is the header's own row (one producer): its price, trade time and age
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const spot = page.locator("#levelsBody .lv-spot");
    await expect(spot).toContainText("spot -"); // drawn, before the price's first row
    sock.quotes([priceRow("SPY", 100, { TRADE_TIME_MILLIS_text: "Fri 10/02 10:00 AM CT" })]);
    await expect(spot).toHaveText("spot 100.00 · last trade Fri 10/02 10:00 AM CT · 1s");
    await expect(page.locator("#hPx")).toHaveText("100.00");
  });

  test("a level keeps its price with the time the server sent", async ({ page }) => {
    const LEVEL_TIME = "Fri 09/25 06:59 PM CT";
    // every level's time, in the whole list and in the rows served beside the 0DTE ones
    const levels = JSON.parse(JSON.stringify(SERVED));
    levels.levels.concat(levels.beside_zero_dte).forEach(function (r) {
      r.staleness.as_of_time_ct = LEVEL_TIME;
    });
    panels.levels = levels;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const cell = page
      .locator("#levelsBody .lv-row", { hasText: PDH.label })
      .locator(".lv-px")
      .nth(0);
    await expect(cell).toContainText(PDH.price_text);
    await expect(cell.locator(".lv-age")).toHaveText(LEVEL_TIME);
    await expect(cell).not.toContainText("12s");
    await expect(page.locator("#levelsBody th", { hasText: "As-of" })).toHaveCount(0);
  });

  test("renders the canonical levels contract as a table", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const lv = page.locator("#levelsBody");
    await expect(lv.locator("table.lv")).toBeVisible();
    // every same-day row first, then each served level not among them, in the served order
    const zd = new Set(SERVED.zero_dte.map((r) => r.id));
    await expect(lv.locator(".lv-row")).toHaveCount(
      SERVED.zero_dte.length + SERVED.levels.filter((r) => !zd.has(r.id)).length,
    );
    await expect(lv.locator("th").nth(0)).toHaveText("Level");
    await expect(lv.locator("th").nth(1)).toHaveText("Regular");
    await expect(lv.locator("th").nth(2)).toHaveText("0DTE");
    await expect(lv.locator("th", { hasText: "Family" })).toHaveCount(0);
    await expect(lv.locator("th", { hasText: "Evidence" })).toHaveCount(0);
    await expect(lv.locator("th", { hasText: "Source" })).toHaveCount(0);
    await expect(lv.locator(".lv-row").first()).toContainText(SERVED.zero_dte[0].label);
    await expect(lv.locator(".lv-row").first().locator(".lv-px").nth(0)).toContainText(
      SERVED.zero_dte[0].whole_book_price_text,
    );
    await expect(lv.locator(".lv-row", { hasText: "VWAP" }).locator(".lv-px").nth(0)).toContainText(
      VWAP.price_text,
    );
    await expect(lv.locator(".lv-row", { hasText: "VWAP" }).locator(".lv-px").nth(1)).toHaveText(
      "-",
    );
    // no proximity marking (operator 2026-09-29); the carried VWAP curve as served
    await expect(lv.locator(".lv-row.near-spot")).toHaveCount(0);
    await expect(lv.locator(".lv-foot")).toContainText("VWAP curve: " + SERVED.vwap_said);
    // the VWAP's standard deviation bands are removed (operator 2026-11-20): none is named
    await expect(lv).not.toContainText("σ");
    // SPY's session had every family but the expected move (operator 2026-12-15), which reads the
    // stream's closes of the straddle: the captured day holds no stream of options, so it alone
    // is said absent, as served
    expect(SERVED.families_absent.map((f) => f.family)).toEqual(["expected_move"]);
    await expect(lv.locator(".lv-foot .lv-absent")).toHaveText([SERVED.families_absent[0].said]);
    await page.setViewportSize({ width: 1672, height: 941 });
    await page.screenshot({ path: "test-results/gamma-levels-1672x941.png", fullPage: false });
  });

  test("each absent or estimated family is said as the program says it, whole", async ({
    page,
  }) => {
    // $SPX's bars carry no volume: no VWAP, no value area, and the session's estimate said
    expect(SPX.families_absent.length).toBeGreaterThan(0);
    expect(SPX.degraded.length).toBeGreaterThan(0);
    panels.levels = SPX;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const lv = page.locator("#levelsBody");
    await expect(lv.locator(".lv-foot")).toContainText("VWAP curve: " + SPX.vwap_said);
    // each family by its name and why, never by its id
    await expect(lv.locator(".lv-foot .lv-absent")).toHaveText([
      ...SPX.families_absent.map((f) => f.said),
      ...SPX.degraded,
    ]);
    await expect(lv.locator(".lv-row", { hasText: "VWAP" })).toHaveCount(0);
  });

  test("a level click highlights locally but NEVER writes selStrike (a level price is not a strike)", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const before = await page.evaluate(() => window.EdShell.getState().selStrike);
    await page.locator("#levelsBody .lv-row", { hasText: PDH.label }).click();
    await expect(page.locator("#levelsBody .lv-row.lv-sel")).toHaveCount(1); // local highlight only
    const after = await page.evaluate(() => window.EdShell.getState().selStrike);
    expect(after).toBe(before); // selStrike unchanged
    expect(after).not.toBe(PDH.key_level_price); // never the level price
    // another level's click moves the highlight to it: one row highlighted, the last clicked
    const maxPain = SERVED.levels.find((r) => r.id === "max_pain").label;
    await page.locator("#levelsBody .lv-row", { hasText: maxPain }).click();
    await expect(page.locator("#levelsBody .lv-row.lv-sel")).toHaveCount(1);
    await expect(page.locator("#levelsBody .lv-row.lv-sel")).toContainText(maxPain);
    expect(await page.evaluate(() => window.EdShell.getState().selStrike)).toBe(before);
  });

  test("the 0DTE table shows the served same-day price beside the level it reprices", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const row = page.locator("#levelsBody .zd-row", { hasText: CALL_WALL.label });
    await expect(row.locator(".lv-px").nth(0)).toContainText(CALL_WALL.whole_book_price_text);
    await expect(row.locator(".lv-px").nth(1)).toContainText(CALL_WALL.price_text);
    await expect(row.locator(".lv-px").nth(1).locator(".lv-age")).toHaveText(
      CALL_WALL.staleness.as_of_time_ct,
    );
  });

  test("the largest open interest strike's row shows the served note on hover", async ({
    page,
  }) => {
    // SPY's levels panel during its session: its expiry closes that day with time left, so it has
    // that strike (after the close it has no time left and no value)
    const pin = SERVED.levels.find((r) => r.id === "pin_candidate");
    expect(pin.pin_note).toContain("expected moves");
    panels.levels = SERVED;
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const row = page.locator("#levelsBody .lv-row", { hasText: "OI Pin" });
    await expect(row).toHaveAttribute("title", pin.pin_note);
    await expect(row.locator(".lv-px").nth(0)).toContainText(decimals(pin.key_level_price, 2));
  });

  test("the 0DTE table still shows when the canonical list is empty", async ({ page }) => {
    // INDUCED: SPY's served panel with its whole-book list empty, and so none beside the 0DTE rows
    panels.levels = Object.assign({}, SERVED, { levels: [], beside_zero_dte: [] });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#levelsBody .placeholder")).toHaveCount(0);
    await expect(page.locator("#levelsBody th", { hasText: "Regular" })).toBeVisible();
    const first = SERVED.zero_dte[0];
    await expect(page.locator("#levelsBody .zd-row .lv-px").nth(1)).toContainText(first.price_text);
    await expect(page.locator("#levelsBody .zd-row .lv-px").nth(1).locator(".lv-age")).toHaveText(
      first.staleness.as_of_time_ct,
    );
  });

  // AGENTS.md rule 5: with no levels published the panel still serves every same-day level, each
  // unknown (push.levels._same_day_rows), and every row stands with "-", never left out
  test("with no levels published every same-day level stands with '-'", async ({ page }) => {
    const errs = [];
    page.on("pageerror", (e) => errs.push(e.message));
    // INDUCED from SPY's served panel: nothing published, each same-day level as push.levels
    // serves it then
    expect(SERVED.zero_dte.length).toBeGreaterThan(0);
    const unknown = SERVED.zero_dte.map((r) =>
      Object.assign({}, r, {
        key_level_price: null,
        whole_book_price: null,
        price_text: null,
        whole_book_price_text: null,
        same_day_note: null,
        staleness: { as_of_time_ct: null },
      }),
    );
    panels.levels = Object.assign({}, SERVED, {
      levels: [],
      beside_zero_dte: [],
      zero_dte: unknown,
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const rows = page.locator("#levelsBody .zd-row");
    await expect(rows).toHaveCount(unknown.length);
    for (let i = 0; i < unknown.length; i++)
      await expect(rows.nth(i).locator(".lv-px")).toHaveText(["-", "-"]);
    expect(errs).toEqual([]);
  });

  test("new levels reach the view on the page's socket with no ask; levels not produced say why", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const pdh = page
      .locator("#levelsBody .lv-row", { hasText: PDH.label })
      .locator(".lv-px")
      .nth(0);
    await expect(pdh).toContainText(PDH.price_text);
    expect(sock.subscribes[sock.subscribes.length - 1].panels["levels:view"]).toEqual({ tf: "1" });
    const asked = sock.subscribes.length;
    // INDUCED: the prior day's high served again a quarter higher
    const moved = (rows) =>
      rows.map((r) =>
        r.id === "PDH"
          ? Object.assign({}, r, { key_level_price: 762.76, price_text: "762.76" })
          : r,
      );
    panels.levels = Object.assign({}, SERVED, {
      levels: moved(SERVED.levels),
      beside_zero_dte: moved(SERVED.beside_zero_dte),
    });
    sock.changed("levels");
    await expect(pdh).toContainText("762.76");
    const words =
      "the program could not produce this panel: ValueError: tf '2' is not one of 1, 3, 5, 15, 30, 60, D";
    panels.levels = { failed: words };
    sock.changed("levels");
    await expect(page.locator("#levelsBody")).toContainText(words);
    expect(sock.subscribes.length).toBe(asked);
  });

  for (const [home, ws, sub, host] of HOMES) {
    test(`${home}: the rows stand with their snapshot's time and age and the levels verdict, live and after they stopped arriving`, async ({
      page,
    }) => {
      panels.levels = SERVED;
      await page.addInitScript(
        ([w, s]) => {
          localStorage.setItem("ed_ws", w);
          localStorage.setItem("ed_sub", s);
        },
        [ws, sub],
      );
      await page.goto("/", { waitUntil: "domcontentloaded" });
      const asof = page.locator(host + " .chart-asof .asof");
      const spot = page.locator(host + " .lv-spot");
      const rows = page.locator(host + " .lv-row");
      // SPY's levels during its session: the snapshot's time and age, the verdict LIVE, and the
      // price, the header's own row (Schwab's last trade the panels were made with, 757.075),
      // with its last trade's time
      const TRADE = "Thu 11/12 09:30 AM CT";
      expect(SERVED.levels_state).toBe("LIVE");
      await expect(asof).toHaveText(badges(SERVED));
      await expect(asof.nth(1)).toHaveClass("asof live");
      sock.quotes([priceRow("SPY", 757.075, { TRADE_TIME_MILLIS_text: TRADE })]);
      await expect(spot).toHaveText(`spot 757.08 · last trade ${TRADE} · 1s`);
      const drawn = await rows.allTextContents();
      expect(drawn.length).toBeGreaterThan(SERVED.zero_dte.length);
      // INDUCED: the same levels ten minutes on with nothing renewed. The last values stand,
      // every row as it was; the verdict reads STALE with the chain's time, its age and why, the
      // snapshot is ten minutes older, and the price row (INDUCED: the feed down) marks the
      // price not live with its time and age
      panels.levels = LATER;
      sock.changed("levels");
      sock.quotes([
        priceRow("SPY", 757.075, {
          TRADE_TIME_MILLIS_text: TRADE,
          trade_age_text: "10m",
          feed_live: false,
          feed_label: "OFFLINE",
          outage: "Schwab's stock quotes feed down during RTH",
        }),
      ]);
      expect([LATER.levels_state, LATER.levels_age_text]).toEqual(["STALE", "10m"]);
      await expect(asof).toHaveText(badges(LATER));
      await expect(asof.nth(1)).toHaveClass("asof stale");
      await expect(asof.nth(1)).toHaveAttribute("title", LATER.levels_stale_reason);
      await expect(spot).toHaveText(
        `spot 757.08 · OFFLINE: Schwab's stock quotes feed down during RTH · last trade ${TRADE} · 10m`,
      );
      expect(await rows.allTextContents()).toEqual(drawn);
    });
  }

  test("a ticker switch leaves nothing of the last ticker: its rows and its badges", async ({
    page,
  }) => {
    await routeWatchlist(page, ["SPY", "QQQ"]);
    panels.levels = (key) => (key === "SPY" ? SERVED : undefined); // QQQ's panel is not sent
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#levelsBody .chart-asof .asof")).toHaveText(badges(SERVED));
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    await expect(page.locator("#levelsBody .placeholder")).toHaveText("-");
    await expect(page.locator("#levelsBody .lv-row")).toHaveCount(0);
    await expect(page.locator("#levelsBody .asof")).toHaveCount(0);
  });

  for (const sub of ["dex", "oi"])
    test(`${sub}: a ticker switch leaves nothing of the last ticker's levels or tape prints`, async ({
      page,
    }) => {
      await routeWatchlist(page, ["SPY", "QQQ"]);
      panels.levels = (key) => (key === "SPY" ? SERVED : undefined); // QQQ's are not sent
      panels.tape = (key) => (key === "SPY" ? REAL.tape : undefined);
      await page.addInitScript((s) => localStorage.setItem("ed_sub", s), sub);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page.locator("#levelsBody .lv-row").first()).toBeVisible();
      await expect(page.locator("#ofBody tbody tr").first()).toBeVisible();
      await page.evaluate(() => window.EdShell.setTicker("QQQ"));
      await expect(page.locator("#levelsBody .placeholder")).toHaveText("-");
      await expect(page.locator("#ofBody .placeholder")).toHaveText("-");
    });
});
