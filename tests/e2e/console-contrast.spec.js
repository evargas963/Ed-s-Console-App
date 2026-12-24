/*
 * Every page's text is readable in both themes: WCAG 2.2's contrast minimum (1.4.3, level AA:
 * 4.5 to 1, 3 to 1 for large text), as axe-core's color-contrast rule measures it on each page the
 * shell lists (fixtures/pages.js). The operator's high-contrast order (no muted grays), held by the
 * standard tool. The page is opened with no program behind its socket, so each panel draws its
 * empty state.
 */
const { test, expect } = require("./fixtures/test");
const AxeBuilder = require("@axe-core/playwright").default;
const { eachPage } = require("./fixtures/pages");
const { intercept, openView, deskPanels, READOUT_OFFLINE } = require("./fixtures/trade_desk");
const { priceRow } = require("./fixtures/price_socket");

// axe's color-contrast on the page, one-character text judged too (axe leaves it unjudged by
// default: a stage's number, a level's mark)
const contrast = (page) =>
  new AxeBuilder({ page })
    .options({ checks: { "color-contrast": { options: { ignoreLength: true } } } })
    .withRules(["color-contrast"])
    .analyze();

for (const theme of ["dark", "light"]) {
  test(`every page's text meets WCAG 2.2 AA contrast in the ${theme} theme`, async ({ page }) => {
    await page.goto("/");
    await page.evaluate((t) => window.EdTheme.setPref(t), theme);
    const found = [];
    await eachPage(page, async ({ ws, sub, view }) => {
      const { violations } = await contrast(page);
      for (const n of violations.flatMap((v) => v.nodes)) {
        const where = [ws, sub, view].filter(Boolean).join("/");
        found.push(`${where}: ${n.target.join(" ")}: ${n.any.map((a) => a.message).join("; ")}`);
      }
    });
    expect(found).toEqual([]);
  });
}

// the same check on the pages holding the program's served data (fixtures/trade_desk.js: SPY's real
// panels), the states the empty pages never draw: a live word, a side's colour, a stage's digits,
// a price, a book and a matrix that stopped (each with what its data draws, waited for first)
const DATA_PAGES = [
  ["trade-desk", "desk", "", "#tdmCardLiq .liq-body.stale"],
  ["trade-desk", "right-now", "", "#tdBody .td-stage"],
  ["liquidity", "map", "", "#liqmBody .tvc-plot"],
  ["trade-desk", "confluence", "", "#cmSpot span.stale"],
  ["trade-desk", "report-card", "", "#rcTweaks .rc-chip.neg"],
];
// SPY's price as the program sends it after its feed stopped on 2026-10-22, at the matrix's price
// (console-confluence.spec.js)
const STOPPED_PRICE = priceRow("SPY", 773.1269, {
  feed_live: false,
  feed_label: "OFFLINE",
  outage: "Schwab's stock quotes feed down during After-Hours",
  TRADE_TIME_MILLIS_text: "Thu 10/22 03:39 PM CT",
  trade_age_text: "1h 21m",
});
for (const theme of ["dark", "light"]) {
  test(`the pages holding served data meet WCAG 2.2 AA contrast in the ${theme} theme`, async ({
    page,
  }) => {
    // tall enough that every row a page draws is on screen: axe judges no text scrolled out of view
    await page.setViewportSize({ width: 1920, height: 2400 });
    await intercept(page, [STOPPED_PRICE]);
    // a book that stopped and the matrix at a price that stopped: their not-live states drawn
    deskPanels().book = READOUT_OFFLINE;
    await page.addInitScript(
      (v) => localStorage.setItem("ed_book_venue", v),
      READOUT_OFFLINE.venue,
    );
    deskPanels().confluence = require("../fixtures/real_spy_confluence_at_a_stopped_price_2026_10_22.json");
    // the report card with a record: every tone of a score, a grade and a tweak line drawn
    deskPanels().report_card =
      require("./fixtures/report_card_spy_2026_12_11.json").record_of_twenty;
    await page.addInitScript((t) => localStorage.setItem("ed_theme", t), theme);
    const found = [];
    for (const [ws, sub, view, drawn] of DATA_PAGES) {
      await openView(page, ws, sub, view);
      await expect(page.locator(drawn).first()).toBeVisible();
      const { violations } = await contrast(page);
      for (const n of violations.flatMap((v) => v.nodes))
        found.push(
          `${ws}/${sub}: ${n.target.join(" ")}: ${n.any.map((a) => a.message).join("; ")}`,
        );
    }
    expect(found).toEqual([]);
  });
}
