// @ts-check
// The price socket's frames are the daemon's JSON. A frame the page cannot parse is the daemon's
// defect; the page raises it as an error, never drops it in silence (AGENTS.md rule 1, no patches).
const { test, expect } = require("./fixtures/test");
const { mockPriceSocket } = require("./fixtures/price_socket");

test("a page left open across a deploy loads itself again when its socket comes back", async ({
  page,
}) => {
  const socket = await mockPriceSocket(page);
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect.poll(() => socket.subscribes.length).toBeGreaterThan(0);
  // the program's commit is the page's own: its socket ends and comes back, and the page stays
  await page.evaluate(() => {
    window.edNotReloaded = true;
  });
  socket.deploy("a".repeat(40));
  await expect
    .poll(() => socket.subscribes.some((s) => s.running_commit === "a".repeat(40)))
    .toBe(true);
  expect(await page.evaluate(() => window.edNotReloaded)).toBe(true);
  // INDUCED: a deploy (the stand-in's program now runs another commit): the page loads again,
  // and its first subscribe after names no commit
  const before = socket.subscribes.length;
  socket.deploy("b".repeat(40));
  await expect.poll(() => page.evaluate(() => window.edNotReloaded)).toBeUndefined();
  await expect
    .poll(() => socket.subscribes.slice(before).some((s) => s.running_commit === null))
    .toBe(true);
});

test("a price-socket frame that is not JSON is an error on the page, never dropped in silence", async ({
  page,
}) => {
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.routeWebSocket(/\/ws$/, (ws) => {
    ws.onMessage(() => ws.send("not json"));
  });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect.poll(() => errors.length).toBeGreaterThan(0);
  expect(errors.join("\n")).toMatch(/JSON/);
});
