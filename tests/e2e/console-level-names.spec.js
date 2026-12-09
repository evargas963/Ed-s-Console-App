// @ts-check
/*
 * Every screen names an option level as the program serves it (AGENTS.md rule 17: the one list,
 * calc.terrain_engine.OPTION_LEVELS): the list is served with the page (meta ed-level-names) and
 * each screen draws a name from it by the level's key; a panel's own row draws the name served
 * in it. The panels are the server's own answers for SPY at 2026-11-12 10:30:41 ET
 * (tests/e2e/fixtures/trade_desk.js). INDUCED: the served list, and the levels panel's rows, name
 * each level otherwise, and every screen says what was served.
 */
const { test, expect } = require("./fixtures/test");
const {
  REAL,
  TERRAIN,
  intercept,
  openView,
  watchErrors,
  deskPanels,
  levelsAt,
} = require("./fixtures/trade_desk");

// a name as the induced answers serve it, told from any the page might type itself
const served = (name) => "Served " + name;

// The page as the console serves it, its list of level names renamed; returns the list as served
// before the rename, read when the page is fetched
async function renamedList(page) {
  const list = {};
  await page.route(/\/$/, async (route) => {
    const response = await route.fetch();
    const html = (await response.text()).replace(
      /(<meta name="ed-level-names" content=")([^"]*)(")/,
      (_whole, head, content, tail) => {
        const names = JSON.parse(content.replace(/&quot;/g, '"'));
        Object.keys(names).forEach((k) => {
          list[k] = names[k];
          names[k] = served(names[k]);
        });
        return head + JSON.stringify(names).replace(/"/g, "&quot;") + tail;
      },
    );
    await route.fulfill({ response, body: html });
  });
  return list;
}

test("the Key Levels card names each row by the served list", async ({ page }) => {
  const errs = watchErrors(page);
  const list = await renamedList(page);
  await intercept(page);
  await openView(page, "options", "gamma", "heatmap");
  const rows = page.locator("#klBody [data-level-name]");
  await expect(rows).toHaveCount(8);
  const keys = await rows.evaluateAll((els) => els.map((el) => el.dataset.levelName));
  for (const key of keys) {
    expect(Object.keys(list)).toContain(key);
    await expect(page.locator(`#klBody [data-level-name="${key}"]`)).toHaveText(served(list[key]));
  }
  expect(errs).toEqual([]);
});

test("the Gamma chart's flip and walls are drawn under their served names", async ({ page }) => {
  const errs = watchErrors(page);
  const list = await renamedList(page);
  await intercept(page);
  await openView(page, "options", "gamma", "chart");
  // the level lines the chart draws in its price range, each by its title
  const lines = () => page.evaluate(() => (window.EdGammaChart.state() || { levels: [] }).levels);
  await expect.poll(async () => (await lines()).length).toBeGreaterThan(0);
  const names = ["gamma_flip", "call_wall", "put_wall"].map((k) => list[k]);
  const drawn = (await lines()).filter((t) => names.some((name) => t.includes(name)));
  expect(drawn.length).toBeGreaterThan(0);
  expect(drawn.filter((t) => !names.some((name) => t === served(name)))).toEqual([]);
  expect(errs).toEqual([]);
});

test("the Desk's Options card and chart name each level as served", async ({ page }) => {
  const errs = watchErrors(page);
  const list = await renamedList(page);
  await intercept(page);
  // the levels panel's rows each carry their own served name (push.levels), renamed with the list
  deskPanels().levels = levelsAt((key, params) =>
    Object.assign({}, REAL.levels[params.tf], {
      levels: REAL.levels[params.tf].levels.map((r) =>
        r.family === "gamma" ? Object.assign({}, r, { short: served(r.short) }) : r,
      ),
    }),
  );
  await openView(page, "trade-desk", "desk");
  const card = (name) => page.locator("#tdmCardOpt .tdm-r", { hasText: name });
  await expect(card(served(list.call_wall))).toHaveText(
    served(list.call_wall) + " " + TERRAIN.call_wall_text,
  );
  await expect(card(served(list.put_wall))).toHaveText(
    served(list.put_wall) + " " + TERRAIN.put_wall_text,
  );
  await expect(card(served(list.gamma_flip))).toHaveText(
    served(list.gamma_flip) + " " + TERRAIN.gamma_flip_text,
  );
  // max pain's served name carries the day count of the one expiry it is on
  await expect(card(TERRAIN.max_pain_dte_text)).toHaveText(
    TERRAIN.max_pain_dte_text + " " + TERRAIN.max_pain_text,
  );
  await expect
    .poll(() => page.evaluate(() => window.EdTradeDeskMap.state().chart.levelsShown))
    .toBeGreaterThan(0);
  const titles = await page.evaluate(() => window.EdTradeDeskMap.state().chart.levels);
  const gamma = REAL.levels["5"].levels.filter((r) => r.family === "gamma").map((r) => r.short);
  const drawn = titles.filter((t) => gamma.some((name) => t.includes(name)));
  expect(drawn.length).toBeGreaterThan(0);
  expect(drawn.filter((t) => !t.startsWith("Served "))).toEqual([]);
  expect(errs).toEqual([]);
});

test("Right Now's Confirm stage names each level as served", async ({ page }) => {
  const errs = watchErrors(page);
  const list = await renamedList(page);
  await intercept(page);
  await openView(page, "trade-desk", "right-now");
  const confirm = page.locator("#tdBody .td-stage.td-accent-amber");
  for (const [key, text] of [
    ["call_wall", TERRAIN.call_wall_text],
    ["put_wall", TERRAIN.put_wall_text],
    ["gamma_flip", TERRAIN.gamma_flip_text],
  ])
    await expect(confirm).toContainText(served(list[key]) + text);
  await expect(confirm).toContainText(TERRAIN.max_pain_dte_text + TERRAIN.max_pain_text);
  expect(errs).toEqual([]);
});
