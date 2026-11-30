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
const { intercept, openView } = require("./fixtures/trade_desk");

for (const theme of ["dark", "light"]) {
  test(`every page's text meets WCAG 2.2 AA contrast in the ${theme} theme`, async ({ page }) => {
    await page.goto("/");
    await page.evaluate((t) => window.EdTheme.setPref(t), theme);
    const found = [];
    await eachPage(page, async ({ ws, sub, view }) => {
      const { violations } = await new AxeBuilder({ page }).withRules(["color-contrast"]).analyze();
      for (const n of violations.flatMap((v) => v.nodes)) {
        const where = [ws, sub, view].filter(Boolean).join("/");
        found.push(`${where}: ${n.target.join(" ")}: ${n.any.map((a) => a.message).join("; ")}`);
      }
    });
    expect(found).toEqual([]);
  });
}

// the same check on the pages holding the program's served data (fixtures/trade_desk.js: SPY's real
// panels), the states the empty pages never draw: a live word, a side's colour, a stage's digits
// (each with what its data draws, waited for before the check)
const DATA_PAGES = [
  ["trade-desk", "desk", "", "#tdmCardLiq .liq-sent"],
  ["trade-desk", "right-now", "", "#tdBody .td-stage"],
  ["liquidity", "map", "", "#liqmBody .tvc-plot"],
];
for (const theme of ["dark", "light"]) {
  test(`the pages holding served data meet WCAG 2.2 AA contrast in the ${theme} theme`, async ({
    page,
  }) => {
    await intercept(page);
    await page.addInitScript((t) => localStorage.setItem("ed_theme", t), theme);
    const found = [];
    for (const [ws, sub, view, drawn] of DATA_PAGES) {
      await openView(page, ws, sub, view);
      await expect(page.locator(drawn).first()).toBeVisible();
      const { violations } = await new AxeBuilder({ page }).withRules(["color-contrast"]).analyze();
      for (const n of violations.flatMap((v) => v.nodes))
        found.push(
          `${ws}/${sub}: ${n.target.join(" ")}: ${n.any.map((a) => a.message).join("; ")}`,
        );
    }
    expect(found).toEqual([]);
  });
}
