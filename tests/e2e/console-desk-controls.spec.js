/*
 * The Desk's own controls, on SPY's served panels (fixtures/trade_desk.js): the shared chart's
 * tools (ed-tv-chart.js toolbar: the horizontal and trend lines drawn by clicks and kept for the
 * ticker, undo and clear, the keyboard's shortcuts, the price scale's buttons, the latest-bar
 * button, the camera and full screen, candles or line, a pinned readout) and each card's drill
 * link. The chart draws what it is served; these are the viewer's own marks and moves. Any page
 * error fails the test.
 */
const { test, expect } = require("./fixtures/test");
const { intercept, deskPanels, openView, watchErrors } = require("./fixtures/trade_desk");

// the Desk chart's state as the chart reports it (EdTvChart state)
const chart = (page) => page.evaluate(() => window.EdTradeDeskMap.state().chart);
// a point of the plot by its share of the width and height, left of the price axis
async function at(page, fx, fy) {
  const box = await page.locator("#tdmChart").boundingBox();
  return [box.x + box.width * fx, box.y + box.height * fy];
}

test.describe("the chart's own tools", () => {
  test.beforeEach(async ({ page }) => {
    await intercept(page);
    await openView(page, "trade-desk", "desk");
    await expect
      .poll(() => page.evaluate(() => window.EdTradeDeskMap.state().bars))
      .toBeGreaterThan(0);
  });

  test("lines drawn by clicks are kept across a reload; undo takes the last back and clear takes them all", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    const state = async () => await chart(page);
    // the horizontal line: the tool, then one click; the tool goes back to the crosshair
    async function hline() {
      await page.locator('#tdmToolbar [data-tool="hline"]').click();
      await expect.poll(async () => (await state()).tool).toBe("hline");
      await page.mouse.click(...(await at(page, 0.4, 0.4)));
      await expect.poll(async () => (await state()).tool).toBe("cursor");
    }
    // the trend line: its tool from the keyboard, then its two ends
    async function trend() {
      await page.keyboard.press("Alt+t");
      await expect.poll(async () => (await state()).tool).toBe("trend");
      await page.mouse.click(...(await at(page, 0.3, 0.3)));
      await page.mouse.click(...(await at(page, 0.6, 0.6)));
      await expect.poll(async () => (await state()).tool).toBe("cursor");
    }
    async function reload() {
      await page.reload({ waitUntil: "domcontentloaded" });
      await expect
        .poll(() => page.evaluate(() => window.EdTradeDeskMap.state().bars))
        .toBeGreaterThan(0);
    }
    await hline();
    await trend();
    await expect.poll(async () => (await state()).drawings).toBe(2);
    // the viewer's lines are kept for the ticker: a reload draws both again
    await reload();
    await expect.poll(async () => (await state()).drawings).toBe(2);
    // undo takes the newest back: the toolbar's undo the trend line, Ctrl+Z the horizontal one
    await hline();
    await trend();
    await expect.poll(async () => (await state()).drawings).toBe(4);
    await page.locator('#tdmToolbar [data-act="undo"]').click();
    await expect.poll(async () => (await state()).drawings).toBe(3);
    await page.keyboard.press("Control+z");
    await expect.poll(async () => (await state()).drawings).toBe(2);
    // clear takes the rest, and a reload draws none
    await page.locator('#tdmToolbar [data-act="clear"]').click();
    await expect.poll(async () => (await state()).drawings).toBe(0);
    await reload();
    await expect.poll(async () => (await state()).drawings).toBe(0);
    expect(errs).toEqual([]);
  });

  test("a vertical drag ends auto-fit; A and L switch auto-fit and the log scale; Alt+R and reset put both back", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    const on = /(^|\s)on(\s|$)/;
    const auto = page.locator("#tdmChart .tvc-auto");
    const log = page.locator("#tdmChart .tvc-log");
    await expect(auto).toHaveClass(on);
    await expect(log).not.toHaveClass(on);
    // a drag up or down the plot moves the price, so auto-fit lets go
    const [x, y] = await at(page, 0.5, 0.4);
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, y + 60, { steps: 6 });
    await page.mouse.up();
    await expect(auto).not.toHaveClass(on);
    await auto.click();
    await expect(auto).toHaveClass(on);
    await log.click();
    await expect(log).toHaveClass(on);
    await log.click();
    await expect(log).not.toHaveClass(on);
    // Alt+R puts back auto-fit and the plain scale
    await log.click();
    await auto.click();
    await expect(log).toHaveClass(on);
    await expect(auto).not.toHaveClass(on);
    await page.keyboard.press("Alt+r");
    await expect(auto).toHaveClass(on);
    await expect(log).not.toHaveClass(on);
    // and so does the toolbar's reset
    await log.click();
    await expect(log).toHaveClass(on);
    await page.locator('#tdmToolbar [data-act="reset"]').click();
    await expect(log).not.toHaveClass(on);
    expect(errs).toEqual([]);
  });

  test("a drag into the past shows the latest-bar button, which scrolls back to the latest", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    const latest = page.locator("#tdmChart .tvc-latest");
    await expect(latest).toBeHidden();
    const [x0, y] = await at(page, 0.1, 0.5);
    const [x1] = await at(page, 0.9, 0.5);
    await page.mouse.move(x0, y);
    await page.mouse.down();
    await page.mouse.move(x1, y, { steps: 10 });
    await page.mouse.up();
    await expect(latest).toBeVisible();
    await latest.click();
    await expect(latest).toBeHidden();
    // the drag pinned nothing
    expect((await chart(page)).pinned).toBeFalsy();
    expect(errs).toEqual([]);
  });

  test("the camera saves the chart as a PNG named for its ticker and timeframe; full screen opens and closes", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    const tf = await page.locator("#tdmToolbar [data-tf].on").getAttribute("data-tf");
    const saved = page.waitForEvent("download");
    await page.locator('#tdmToolbar [data-act="shot"]').click();
    expect((await saved).suggestedFilename()).toBe(`SPY_${tf}m.png`);
    // full screen holds the whole Desk map, the toolbar inside it, so its button closes it again
    const full = page.locator('#tdmToolbar [data-act="full"]');
    const isFull = () => page.evaluate(() => document.fullscreenElement !== null);
    await full.click();
    await expect.poll(isFull).toBe(true);
    expect(await page.evaluate(() => document.fullscreenElement.id)).toBe("tdmMap");
    await full.click();
    await expect.poll(isFull).toBe(false);
    expect(errs).toEqual([]);
  });

  test("Alt+H takes the horizontal line and Escape puts the crosshair back", async ({ page }) => {
    const errs = watchErrors(page);
    await page.locator("#tdmChart").hover();
    await page.keyboard.press("Alt+h");
    await expect.poll(async () => (await chart(page)).tool).toBe("hline");
    await page.keyboard.press("Escape");
    await expect.poll(async () => (await chart(page)).tool).toBe("cursor");
    expect(errs).toEqual([]);
  });

  test("a click pins the readout and Escape lets it go; candles or line is the viewer's choice", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await page.mouse.click(...(await at(page, 0.5, 0.5)));
    await expect.poll(async () => (await chart(page)).pinned).toBeTruthy();
    await page.keyboard.press("Escape");
    await expect.poll(async () => (await chart(page)).pinned).toBeFalsy();
    // pinned again, its readout's close button lets it go too
    await page.mouse.click(...(await at(page, 0.5, 0.5)));
    const readout = page.locator("#tdmChart .tvc-pin");
    await expect(readout).toBeVisible();
    await readout.locator(".tvc-pin-x").click();
    await expect(readout).toBeHidden();
    expect((await chart(page)).pinned).toBeFalsy();
    // the line style: its button on, and the choice kept for the Desk chart; candles again
    const style = page.locator('#tdmToolbar [data-act="style"]');
    const on = /(^|\s)on(\s|$)/;
    const kept = () => page.evaluate(() => localStorage.getItem("ed.desk.style"));
    await expect(style).not.toHaveClass(on);
    await style.click();
    await expect(style).toHaveClass(on);
    expect(await kept()).toBe("line");
    await style.click();
    await expect(style).not.toHaveClass(on);
    expect(await kept()).toBe("candles");
    expect(errs).toEqual([]);
  });
});

test("a pinned bar the next bars no longer hold lets its readout go, the legend back on the newest bar", async ({
  page,
}) => {
  const errs = watchErrors(page);
  const sock = await intercept(page);
  await openView(page, "trade-desk", "desk");
  await expect
    .poll(() => page.evaluate(() => window.EdTradeDeskMap.state().bars))
    .toBeGreaterThan(0);
  // the legend with nothing pinned: the newest bar's
  const legend = page.locator("#tdmChart .tvc-legend");
  const newest = await legend.textContent();
  // a bar left of the middle: the opening view leaves room after the newest bar, which can then
  // sit at the middle, and the volume profile takes the pane's left sixth
  await page.mouse.click(...(await at(page, 0.3, 0.5)));
  const readout = page.locator("#tdmChart .tvc-pin");
  await expect(readout).toBeVisible();
  const held = await chart(page);
  const pinned = held.pinned.time;
  expect(pinned).toBeLessThan(held.lastCandle.time); // an older bar than the newest
  await expect(legend).not.toHaveText(newest); // the pinned bar's
  // INDUCED: the program's next bars of the same ticker and timeframe begin after the pinned bar
  // (its window moved past it)
  const served = deskPanels().bars;
  deskPanels().bars = (key, params, name) => {
    const body = served(key, params, name);
    if (name === "bars:flow") return body;
    return Object.assign({}, body, { bars: body.bars.filter((b) => b.t > pinned) });
  };
  sock.changed("bars");
  await expect(readout).toBeHidden();
  expect((await chart(page)).pinned).toBeNull();
  // the legend reads the newest bar again, as with nothing pinned
  await expect(legend).toHaveText(newest);
  expect(errs).toEqual([]);
});

test("drawings kept in a form the chart cannot read are none, and the next line is drawn and kept", async ({
  page,
}) => {
  const errs = watchErrors(page);
  // INDUCED: the browser's kept drawings for SPY not in the chart's form (a hand edit, a cut write)
  await page.addInitScript(() => localStorage.setItem("ed.tvc.draw.SPY", "{not json"));
  await intercept(page);
  await openView(page, "trade-desk", "desk");
  await expect
    .poll(() => page.evaluate(() => window.EdTradeDeskMap.state().bars))
    .toBeGreaterThan(0);
  expect((await chart(page)).drawings).toBe(0);
  await page.locator('#tdmToolbar [data-tool="hline"]').click();
  await page.mouse.click(...(await at(page, 0.4, 0.4)));
  await expect.poll(async () => (await chart(page)).drawings).toBe(1);
  const kept = await page.evaluate(() => JSON.parse(localStorage.getItem("ed.tvc.draw.SPY")));
  expect(kept.hline.length).toBe(1);
  expect(errs).toEqual([]);
});

test("each Desk card's drill link opens the page it names", async ({ page }) => {
  const errs = watchErrors(page);
  // the card and the workspace and section it opens (ed-trade-desk-map.js DRILL)
  const drills = [
    ["liquidity", "order-flow", "heatmap"],
    ["flow", "order-flow", "book"],
    ["options", "options", "book"],
    ["vol", "options", "chain"],
  ];
  await intercept(page);
  for (const [card, ws, sub] of drills) {
    await openView(page, "trade-desk", "desk");
    await page.locator(`[data-drill="${card}"]`).click();
    await expect
      .poll(() => page.evaluate(() => window.EdShell.getState()))
      .toMatchObject({ workspace: ws, subview: sub });
  }
  expect(errs).toEqual([]);
});
