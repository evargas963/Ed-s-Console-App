// @ts-check
/**
 * Options/Gamma "Chart" subview (Price + GEX Profile / Bubbles). The strikes panel is a
 * genuine all-expiry aggregate -- no single mark has one real expiry to attribute, confirmed by
 * reading terrain_engine.py's per_strike_rows and compute_exposures_by_strike (they collapse
 * call+put across EVERY expiry sharing a strike; there is no principled way to pick "the" call
 * and put symbol for an aggregate row without first choosing one specific expiry, which the
 * aggregate deliberately does not track). But clicking a mark is still a deliberate strike
 * selection, and every OTHER view that calls EdShell.setStrike (heatmap: the column's real
 * expiry; Chain: the one displayed expiry) always supplies a real expiry so Strike Detail can
 * resolve one. Chart's click handler used to pass NO expiry at all, unconditionally clobbering
 * state.selExpiry to null (ed-core.js setStrike) even when the operator had a specific expiry
 * filter selected in the workspace -- silently discarding that context and sending Strike
 * Detail's chain panel to the server's own default-expiry resolution instead.
 *
 * Independent-review finding (2026-09-13), REPRODUCED. Fixed: the click now carries through
 * whatever workspace expiry filter (EdShell.getExpiry()) is currently set, matching the
 * established convention, while still passing null when the filter itself is null (Chart has no
 * per-mark expiry to invent in that case either).
 *
 * Every click is a real pointer `.click()` on the hit target ed-gamma-chart.js draws beside each
 * mark, and the CHAIN fixture carries native OSI-style symbols, so the whole path runs: Chart
 * click -> expiry carried through -> Strike Detail's chain panel -> that strike's call and put.
 */
const { test, expect } = require("./fixtures/test");
const { pushExpiries } = require("./fixtures/expiries");
const { routeWatchlist } = require("./fixtures/watchlist");

// the Gamma page's panels as the server serves them on AMZN's real chain of 2026-11-12 10:39 ET,
// 24 expiries (held to the server by tests/test_e2e_panels_two_day_v1.py): the profile, the flip
// and the walls, the 1-minute bars, and the chain of the front expiry and of the second
const REAL = require("./fixtures/panels_amzn_two_day.json");
const STRIKES = REAL.strikes,
  TERRAIN = REAL.terrain,
  BARS = REAL.bars["1"],
  CHAIN = REAL.chain,
  SECOND = REAL.chain_second_expiry;
const EXPIRIES = REAL.surface.expirations.map((e) => e.expirationDate);
const SPOT = STRIKES.today.find((r) => r.marks.some((m) => m.kind === "spot")).strikePrice; // 270
const K = 272.5; // the strike a test clicks: a profile row, its call and put in both chains
// the strike's call and put rows in a chain, as served
const atK = (chain) => chain.ladder.find((r) => r.strikePrice === K);

// the page's socket sends `terrain` (the flip and the walls), `strikes` (the profile) and `bars`
// as the panels' bodies, and each chain asked for the expiry asked (the front one when none);
// returns those `panels`, read at each send
async function intercept(page, terrain = TERRAIN, strikes = STRIKES) {
  const chainRequests = []; // the expiry Strike Detail's chain panel asks, each time it is sent
  const panels = {
    terrain: terrain,
    strikes: strikes,
    bars: BARS,
    chain: (key, params, name) => {
      if (name === "chain:detail") chainRequests.push(params.expirationDate);
      return params.expirationDate === SECOND.expirationDate ? SECOND : CHAIN;
    },
  };
  await routeWatchlist(page, ["SPY"]);
  await pushExpiries(page, EXPIRIES, undefined, panels);
  return { chainRequests, panels };
}

// a real mouse click where the chart draws the strike's profile row, once the row has stopped
// moving: after the first draw the price axis widens to fit its labels, so a point read at once
// can sit on the axis by the time the click lands
async function clickStrike(page, strike) {
  let pt = null;
  await expect
    .poll(
      async () => {
        const prev = pt;
        pt = await page.evaluate((k) => window.EdGammaChart.profilePoint(k), strike);
        return !!(prev && pt && prev.x === pt.x && prev.y === pt.y);
      },
      { intervals: [150] },
    )
    .toBe(true);
  await page.mouse.click(pt.x, pt.y);
}

test.describe("Options/Gamma Chart subview", () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
    });
  });

  test("a real click on a Chart mark carries the workspace expiry through to Strike Detail's real native call/put identity (state-authority review)", async ({
    page,
  }) => {
    const { chainRequests } = await intercept(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await page.locator("#expSel").selectOption(SECOND.expirationDate);
    await expect
      .poll(() =>
        page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows),
      )
      .toBeGreaterThan(0);

    chainRequests.length = 0;
    // A genuine pointer click on strike K's profile row on the shared chart
    await clickStrike(page, K);

    // the page applies a click on its own schedule: wait for the selection, never read it at once
    await expect.poll(() => page.evaluate(() => window.EdShell.getState().selStrike)).toBe(K);
    const state = await page.evaluate(() => window.EdShell.getState());
    expect(state.selExpiry).toBe(SECOND.expirationDate); // NOT null -- the workspace filter, carried through
    await expect.poll(() => chainRequests.length).toBeGreaterThan(0);
    expect(chainRequests.every((e) => e === SECOND.expirationDate)).toBeTruthy();

    // Strike Detail shows strike K's call AND put at this expiry, each its own contract's open
    // interest as served -- the complete workflow, not just the numeric strike+expiry handoff.
    await expect(page.locator("#sdBody table.sd tbody tr").nth(0).locator("td").nth(1)).toHaveText(
      atK(SECOND).call.openInterest_text,
    );
    await expect(page.locator("#sdBody table.sd tbody tr").nth(1).locator("td").nth(1)).toHaveText(
      atK(SECOND).put.openInterest_text,
    );
  });

  test("with no expiry filter set, a Chart click leaves selExpiry null (no invented expiry)", async ({
    page,
  }) => {
    await intercept(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#expSel")).toHaveValue("");
    await expect
      .poll(() =>
        page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows),
      )
      .toBeGreaterThan(0);

    await clickStrike(page, K);
    await expect.poll(() => page.evaluate(() => window.EdShell.getState().selStrike)).toBe(K);
    expect(await page.evaluate(() => window.EdShell.getState().selExpiry)).toBeNull();
  });

  test("Strike Detail at All Expirations names the expiry answered and draws each listing at the strike", async ({
    page,
  }) => {
    const { panels } = await intercept(page);
    // INDUCED: a second contract listed at the strike and side, its own ladder row (chain_ladder)
    const row = atK(CHAIN);
    const second = Object.assign({}, row, {
      first: false,
      call: Object.assign({}, row.call, { openInterest_text: "7,777" }),
      put: Object.assign({}, row.put, { openInterest_text: "8,888" }),
    });
    panels.chain = Object.assign({}, CHAIN, {
      ladder: [row, second],
      duplicates_said: "duplicate contracts retained", // push.chain.DUPLICATES_SAID
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await clickStrike(page, K);
    await expect(page.locator("#sdCtx")).toHaveText(
      row.strikePrice_text + " · " + CHAIN.expirationDate_text,
    );
    await expect(page.locator("#sdBody td")).toContainText([
      row.call.openInterest_text,
      row.put.openInterest_text,
      "7,777",
      "8,888",
    ]);
    await expect(page.locator("#sdBody .sd-src")).toContainText("duplicate contracts retained");
  });

  test("the GEX profile leaves a strike of GEX not known undrawn, with no page error", async ({
    page,
  }) => {
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    // induced: the real rows with the GEX of the strike at the price not known
    const today = STRIKES.today.map((row) =>
      row.strikePrice === SPOT ? Object.assign({}, row, { value: null, text: null }) : row,
    );
    await intercept(page, TERRAIN, Object.assign({}, STRIKES, { today }));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect
      .poll(() =>
        page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows),
      )
      .toBe(STRIKES.today.length - 1);
    expect(errors).toEqual([]);
  });

  test("Bubbles draws the served profile as one dot per strike, and Profile as bars again, with no page error", async ({
    page,
  }) => {
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    await intercept(page);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    const profile = () =>
      page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile);
    await expect.poll(async () => (await profile()).rows).toBe(STRIKES.today.length);
    await expect.poll(async () => (await profile()).style).toBe("bars");
    // two frames drawn after each switch, so an error while drawing shows
    const drawn = () =>
      page.evaluate(
        () => new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r))),
      );
    await page.locator('#chartModes .cmode[data-cmode="bubbles"]').click();
    await expect.poll(async () => (await profile()).style).toBe("bubbles");
    expect((await profile()).rows).toBe(STRIKES.today.length);
    await drawn();
    await page.locator('#chartModes .cmode[data-cmode="profile"]').click();
    await expect.poll(async () => (await profile()).style).toBe("bars");
    await drawn();
    expect(errors).toEqual([]);
  });

  // AGENTS.md rule 4: with nothing to draw the chart says the program's sentences, the bars'
  // (push.bars none_said) and the per-strike rows' (push.strikes none_said). INDUCED: each panel
  // holding nothing, its sentence worded otherwise
  test("with no bar and no per-strike row the chart says the program's sentences", async ({
    page,
  }) => {
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    const { panels } = await intercept(
      page,
      TERRAIN,
      Object.assign({}, STRIKES, { today: [], none_said: "SERVED: no per-strike rows" }),
    );
    panels.bars = { bars: [], none_said: "SERVED: no bars" };
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#chartBody .gchart-empty")).toHaveText(
      "SERVED: no bars · SERVED: no per-strike rows",
    );
    expect(errors).toEqual([]);
  });

  test("a failed request is named on the chart, never drawn as an empty answer", async ({
    page,
  }) => {
    // the program unable to produce the terrain panel while the bars and the profile arrive: the
    // flip and the walls are not drawn and the chart says the program's words; then the bars
    // panel not produced either
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    const words = "the program could not produce this panel: RuntimeError: chain lock timed out";
    const barsWords = "the program could not produce this panel: OSError: bars read failed";
    const { panels } = await intercept(page, { failed: words });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#chartBody .gchart-empty")).toHaveText(words);
    await expect.poll(() => page.evaluate(() => window.EdGammaChart.state().levels.length)).toBe(0);
    panels.bars = { failed: barsWords };
    await page.reload({ waitUntil: "domcontentloaded" });
    await page.locator('.vtab[data-view="chart"]').click();
    await expect(page.locator("#chartBody .gchart-empty")).toHaveText(barsWords + " · " + words);
    expect(errors).toEqual([]);
  });

  test("a timeframe chosen on the chart is the one its bars are asked at, marked chosen and kept", async ({
    page,
  }) => {
    await routeWatchlist(page, ["SPY"]);
    const listed = ["2026-09-11T20:00:00.000+00:00", "2026-09-18T20:00:00.000+00:00"];
    const sock = await pushExpiries(page, listed, undefined, {
      terrain: TERRAIN,
      strikes: STRIKES,
      bars: BARS,
    });
    await page.addInitScript(() => {
      localStorage.setItem("ed_ws", "options");
      localStorage.setItem("ed_sub", "gamma");
      localStorage.setItem("ed_view", "chart");
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const asked = () => (sock.subscribes.at(-1) || { panels: {} }).panels["bars:chart"];
    await expect.poll(asked).toBeTruthy();
    const five = page.locator('.gchart-tb [data-tf="5"]');
    await five.click();
    // the bars at five minutes, as many as the chart holds of them (EdTvChart.BARS_LIMIT)
    await expect.poll(asked).toEqual({ tf: "5", limit: 3000 });
    await expect(five).toHaveClass(/\bon\b/);
    await expect(page.locator(".gchart-tb [data-tf].on")).toHaveCount(1);
    expect(await page.evaluate(() => localStorage.getItem("ed.gchart.tf"))).toBe("5");
  });

  test("the Delta Exposure and Open Interest Chart views draw the served profile of their measure", async ({
    page,
  }) => {
    // operator 2026-09-29: "dex has a chart, oi has a chart" -- both views were blank
    await intercept(page);
    for (const [sub, rows, title] of [
      ["dex", STRIKES.measures.dex.rows.length, "Price + DEX Profile"],
      ["oi", STRIKES.measures.oi.rows.length, "Price + Open Interest Profile"],
    ]) {
      await page.addInitScript((s) => {
        localStorage.setItem("ed_ws", "options");
        localStorage.setItem("ed_sub", s);
        localStorage.setItem("ed_view", "chart");
        localStorage.setItem("ed_scope", "all");
      }, sub);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect(page.locator("#mvTitle")).toHaveText(title);
      await expect
        .poll(() =>
          page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows),
        )
        .toBe(rows);
      await expect(page.locator("#chartBody .chart-legend")).toContainText(
        "largest |" +
          (sub === "oi" ? "OI" : "DEX") +
          "| " +
          STRIKES.measures[sub].max_abs_row.strikePrice,
      );
    }
  });

  test("each profile says the contracts its sums leave out, as served, and says nothing when none are", async ({
    page,
  }) => {
    // INDUCED: SPY's strikes panel with the sentences push.strike_rows.left_out_said serves when
    // contracts with open interest cannot be priced (every captured chain prices them all)
    const said = {
      gex: "Leaves out 1 contract with open interest whose GEX cannot be priced from what Schwab sent (open interest 1,234).",
      dex: "Leaves out 2 contracts with open interest whose DEX cannot be priced from what Schwab sent (open interest 56).",
    };
    const measures = Object.assign({}, STRIKES.measures, {
      dex: Object.assign({}, STRIKES.measures.dex, { left_out_said: said.dex }),
    });
    const strikes = Object.assign({}, STRIKES, { left_out_said: said.gex, measures });
    await intercept(page, TERRAIN, strikes);
    const note = page.locator("#chartBody .gchart-head .gbs-allexp");
    for (const [sub, expected] of [
      ["gamma", said.gex],
      ["dex", said.dex],
      ["oi", null], // served null: the open interest profile leaves nothing out
    ]) {
      await page.addInitScript((s) => {
        localStorage.setItem("ed_ws", "options");
        localStorage.setItem("ed_sub", s);
        localStorage.setItem("ed_view", "chart");
      }, sub);
      await page.goto("/", { waitUntil: "domcontentloaded" });
      await expect
        .poll(() =>
          page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows),
        )
        .toBeGreaterThan(0);
      if (expected === null) await expect(note).toHaveCount(0);
      else await expect(note).toHaveText(expected);
    }
  });

  test("a ticker switch leaves nothing of the last ticker's chart: bars, profile, walls", async ({
    page,
  }) => {
    const { panels } = await intercept(page);
    for (const k of ["terrain", "strikes", "bars"]) {
      const spy = panels[k];
      panels[k] = (key) => (key === "SPY" ? spy : undefined); // QQQ's are not sent
    }
    await routeWatchlist(page, ["SPY", "QQQ"]);
    await page.addInitScript(() => localStorage.setItem("ed_view", "chart"));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const drawn = () =>
      page.evaluate(() => {
        const s = window.EdGammaChart.state();
        return s && [s.bars > 0, s.profile.rows > 0, s.levels.length > 0];
      });
    await expect.poll(drawn).toEqual([true, true, true]);
    await page.evaluate(() => window.EdShell.setTicker("QQQ"));
    await expect.poll(drawn).toEqual([false, false, false]);
  });
});
