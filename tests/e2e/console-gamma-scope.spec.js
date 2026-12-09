// @ts-check
/**
 * The ONE presentation-scope control (Auto / Wider / All available) governs every Gamma panel: each
 * panel asks the server for its window with the scope and draws the rows it is sent. The server
 * picks the rows (terrain_engine.strike_window, proven in tests/test_heatmap_window_v1.py); here
 * the socket sends the server's own answer per scope on CRWD's real chain -- 11, 23 or all 122
 * strikes around 270 -- and the page is proved to ask with the scope, draw what it is sent and
 * keep the choice.
 */
const { test, expect } = require("./fixtures/test");
const { routeWatchlist } = require("./fixtures/watchlist");
const { mockPriceSocket, priceRow, strikeNotKnown } = require("./fixtures/price_socket");
const { watchRequests } = require("./fixtures/settled");

// the strikes panel per scope, the levels and the heatmap as the server sends them on CRWD's real
// chain (held to the server by tests/test_vanna_charm_by_strike_v1.py)
const REAL = require("./fixtures/vanna_charm_panels_crwd.json");
const BY_SCOPE = { auto: REAL.strikes, wider: REAL.strikes_wider, all: REAL.strikes_all };
const WINDOW = {
  auto: BY_SCOPE.auto.today,
  wider: BY_SCOPE.wider.today,
  all: BY_SCOPE.all.today,
};
function strikesFor(scope) {
  return BY_SCOPE[scope];
}
// the strike at the price: the row the server marks as the price's
const SPOT = REAL.strikes.today.find((r) => r.marks.some((m) => m.kind === "spot")).strikePrice;
const TERRAIN = REAL.terrain;
const BARS = {
  ticker: "SPY",
  bars: [-0.4, -0.1, 0.1, -0.2, 0.3, 0.5, 0.2, 0.0].map(function (d, i) {
    const c = SPOT + d;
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
const SURFACE = REAL.surface;

// the page's socket sends `panels` (a test may change one before the page opens); the strikes
// panel is the window per scope each reader asks, its scope noted in `asked`
async function intercept(page, asked, panels) {
  await routeWatchlist(page, ["SPY"]);
  panels.terrain = TERRAIN;
  panels.bars = BARS;
  panels.surface = SURFACE;
  panels.strikes = (key, params) => {
    asked.push(params.scope);
    return strikesFor(params.scope);
  };
  return mockPriceSocket(page, [], undefined, panels);
}

test.describe("the Gamma presentation scope", () => {
  let asked, panels, sock;
  test.beforeEach(async ({ page }) => {
    asked = [];
    panels = {};
    sock = await intercept(page, asked, panels);
    // each Playwright test gets a fresh context (localStorage already empty), so we only seed the
    // ticker — NOT localStorage.clear(), which would re-run on reload and wipe the persisted scope.
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
    });
  });

  test('one control governs the workspace, labelled "All available" not "Full"', async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const ctl = page.locator("#scopeCtl");
    await expect(ctl).toBeVisible(); // shown for the gamma subview
    await expect(ctl.locator(".scbtn")).toHaveCount(3);
    await expect(ctl.locator(".scbtn", { hasText: "Auto" })).toBeVisible();
    await expect(ctl.locator(".scbtn", { hasText: "Wider" })).toBeVisible();
    await expect(ctl.locator(".scbtn", { hasText: "All available" })).toBeVisible();
    await expect(ctl).not.toContainText("Full"); // never mislabel as a full book
    // hidden outside options/gamma
    await page.locator('.navitem[data-ws="portfolio"]').click();
    await expect(ctl).toBeHidden();
    await page.locator('.navitem[data-ws="options"]').click();
    await expect(ctl).toBeVisible();
  });

  test("a strike of GEX not known keeps its row: no bar, the dash, no page error", async ({
    page,
  }) => {
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));
    // induced: the real rows with the GEX and volume of the strike at the price not known
    const rows = WINDOW.auto.map((r) => (r.strikePrice === SPOT ? strikeNotKnown(r) : r));
    panels.strikes = Object.assign({}, strikesFor("auto"), { today: rows });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const row = page.locator('#gbsBody .gbs-row[data-strike="' + SPOT + '"]');
    await expect(row.locator(".gbs-v")).toHaveText("-");
    await expect(row.locator(".gbs-vol")).toHaveText("-");
    await expect(row.locator(".gbs-chg")).toHaveText("-");
    expect(await row.locator(".gbs-bar").evaluate((el) => el.style.width)).toBe("0%");
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(rows.length);
    expect(errors).toEqual([]);
  });

  test("the contracts the GEX sums leave out are said above the bars, in the served sentence", async ({
    page,
  }) => {
    // INDUCED: the sentence push.strike_rows.left_out_said serves when contracts with open
    // interest cannot be priced (every captured chain prices them all)
    const said =
      "Leaves out 1 contract with open interest whose GEX cannot be priced from what Schwab sent (open interest 1,234).";
    panels.strikes = Object.assign({}, strikesFor("auto"), { left_out_said: said });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#gbsBody .gbs-allexp")).toHaveText(said);
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(WINDOW.auto.length);
  });

  test("each bar is its value against the shown window's largest, with the served number", async ({
    page,
  }) => {
    // docs/DATA_FLOW.md decision 8: the bars fit what is visible. CRWD's chain holds a strike larger
    // than any in the window (max_abs_row, off screen); the window's own largest fills its row
    const served = strikesFor("auto");
    expect(Math.abs(served.max_abs_row.value)).toBeGreaterThan(served.view.max_abs);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(served.today.length);
    const widths = [];
    for (const r of served.today) {
      const row = page.locator('#gbsBody .gbs-row[data-strike="' + r.strikePrice + '"]');
      await expect(row.locator(".gbs-v")).toHaveText(r.text);
      const width = parseFloat(await row.locator(".gbs-bar").evaluate((el) => el.style.width));
      expect(width).toBeCloseTo((Math.abs(r.value) / served.view.max_abs) * 100, 1);
      widths.push(width);
    }
    expect(Math.max(...widths)).toBe(100);
  });

  test("GEX-by-strike asks with the scope and draws the served window, legible at every scope", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const gbs = page.locator("#gbsBody");
    for (const [label, scope] of [
      ["Auto", "auto"],
      ["All available", "all"],
      ["Wider", "wider"],
    ]) {
      await page.locator("#scopeCtl .scbtn", { hasText: label }).click();
      await expect.poll(() => asked[asked.length - 1]).toBe(scope);
      const rows = WINDOW[scope];
      await expect(gbs.locator(".gbs-row")).toHaveCount(rows.length);
      await expect(gbs.locator(".gbs-row").first().locator(".gbs-k")).toHaveText(
        rows[rows.length - 1].strikePrice_text,
      );
      await expect(gbs.locator(".gbs-row").last().locator(".gbs-k")).toHaveText(
        rows[0].strikePrice_text,
      );
      // rows keep a legible height at every count (never shrunk to fit)
      const rowH = await gbs
        .locator(".gbs-row")
        .first()
        .evaluate((el) => el.getBoundingClientRect().height);
      expect(rowH).toBeGreaterThanOrEqual(24);
      await expect(gbs.locator(".scope-note")).toHaveCount(0); // no structure notes
    }
  });

  test("the Chart view asks with the same control and draws the served window", async ({
    page,
  }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator(".vtab", { hasText: "Chart" }).click();
    const rows = () =>
      page.evaluate(() => (window.EdGammaChart.state() || { profile: {} }).profile.rows);
    await expect.poll(rows).toBe(WINDOW.auto.length);
    await page.locator("#scopeCtl .scbtn", { hasText: "All available" }).click();
    await expect.poll(rows).toBe(WINDOW.all.length);
  });

  test("a drag that ends while a read is in flight settles where the drag ended", async ({
    page,
  }) => {
    // a panel answered mid-drag must not reset the pan, or the window asked after it is the
    // earlier one and the drag snaps back
    const requests = watchRequests(page);
    // a slow answer: a panned window's panel is held, and sent when the test releases it, for the
    // window the page then shows (the test picks the moment, never a timer)
    let late = false;
    let held = 0; // slow answers asked and not yet sent
    panels.strikes = (key, params) => {
      if (params.centre == null || late) return strikesFor(params.scope);
      held += 1;
      return undefined;
    };
    const release = () => {
      late = true;
      sock.changed("strikes");
      late = false;
      held = 0;
    };
    // the window GEX by Strike asks on each subscribe
    const asks = () =>
      sock.subscribes
        .map((s) => s.panels["strikes:gbs"])
        .filter(Boolean)
        .map((w) => ({ centre: w.centre, shift: w.shift }));
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const atPrice = page.locator("#gbsBody .gbs-row.mark-spot .gbs-k"); // the row at the price, in view
    await expect(atPrice).toBeVisible();
    const box = await atPrice.boundingBox();
    const rowH = await page
      .locator("#gbsBody .gbs-row")
      .first()
      .evaluate((el) => el.getBoundingClientRect().height);
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    for (let i = 1; i <= 3; i++) {
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2 + i * rowH);
      if (i === 1) {
        // the first panned window's answer lands mid-drag, once the page has asked it
        await expect.poll(() => held).toBeGreaterThan(0);
        release();
      }
    }
    await page.mouse.up();
    const centre = REAL.strikes.view.centre;
    await expect.poll(() => asks().pop(), { timeout: 5000 }).toEqual({ centre: centre, shift: 3 });
    // the read in flight when the drag ended, answered after it
    await expect.poll(() => held).toBeGreaterThan(0);
    release();
    await requests.settled(); // every held read has run
    // then a price row, drawn after them: once it is on screen, the page has read them
    sock.frame("quotes", "SPY", { rows: [priceRow("SPY", 601.11)] });
    await expect(page.locator("#hPx")).toContainText("601.11");
    expect(asks().pop()).toEqual({ centre: centre, shift: 3 });
  });

  // A pan of the strikes is the page's own state, said in the words served with it
  // (server.PAGE_WORDS panned_to, "{strike}": the served centre strike); an answer whose centre is
  // not known leaves the sentence out, never says it with a dash (AGENTS.md rule 5). INDUCED: the
  // served list words the pan otherwise, and the later answer's centre is not known.
  test("a pan of GEX by Strike is said in the served words, and left out with no centre", async ({
    page,
  }) => {
    await page.route(/\/$/, async (route) => {
      const served = await route.fetch();
      const html = (await served.text()).replace(
        /&quot;panned_to&quot;: &quot;.*?&quot;/,
        "&quot;panned_to&quot;: &quot;SERVED PAN {strike}&quot;",
      );
      await route.fulfill({ response: served, body: html });
    });
    // a pan is answered as the server answers it: the window around the strike panned to
    const today = REAL.strikes.today;
    const to = today[today.findIndex((r) => r.strikePrice === SPOT) + 3];
    let centre = { centre: to.strikePrice, centre_text: to.strikePrice_text };
    panels.strikes = (key, params) => {
      const body = strikesFor(params.scope);
      if (params.centre == null) return body;
      return Object.assign({}, body, { view: Object.assign({}, body.view, centre) });
    };
    await page.goto("/", { waitUntil: "domcontentloaded" });
    const note = page.locator("#gbsBody .gbs-allexp");
    const atPrice = page.locator("#gbsBody .gbs-row.mark-spot .gbs-k");
    await expect(atPrice).toBeVisible();
    await expect(note).toHaveCount(0);
    const box = await atPrice.boundingBox();
    const rowH = await page
      .locator("#gbsBody .gbs-row")
      .first()
      .evaluate((el) => el.getBoundingClientRect().height);
    await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
    await page.mouse.down();
    for (let i = 1; i <= 3; i++)
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2 + i * rowH);
    await page.mouse.up();
    await expect(note).toHaveText("SERVED PAN " + to.strikePrice_text);
    centre = { centre: null, centre_text: null };
    sock.changed("strikes");
    await expect(note).toHaveCount(0);
  });

  test("the scope choice persists across reloads (ed_scope)", async ({ page }) => {
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.locator("#scopeCtl .scbtn", { hasText: "All available" }).click();
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(WINDOW.all.length);
    asked.length = 0;
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.locator("#scopeCtl .scbtn.on")).toHaveText("All available");
    await expect.poll(() => asked[0]).toBe("all");
    await expect(page.locator("#gbsBody .gbs-row")).toHaveCount(WINDOW.all.length);
  });
});
