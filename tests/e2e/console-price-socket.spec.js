// @ts-check
// The price socket's frames are the daemon's JSON. A frame the page cannot parse is the daemon's
// defect; the page raises it as an error, never drops it in silence (AGENTS.md rule 1, no patches).
const { test, expect } = require("./fixtures/test");
const { mockPriceSocket } = require("./fixtures/price_socket");

test("a page left open across a deploy loads itself again when its socket comes back", async ({
  page,
}) => {
  const socket = await mockPriceSocket(page);
  // INDUCED: the commit of the program that serves the page, written where the console writes
  // its own (meta ed-running-commit)
  const program = { commit: "a".repeat(40) };
  await page.route("/", async (route) => {
    const response = await route.fetch();
    const served = (await response.text()).replace(
      /<meta name="ed-running-commit" content="[^"]*" \/>/,
      `<meta name="ed-running-commit" content="&quot;${program.commit}&quot;" />`,
    );
    await route.fulfill({ response, body: served });
  });
  const deploy = (commit) => {
    program.commit = commit;
    socket.deploy(commit);
  };
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });
  // the page names the commit it was served under from its first subscribe on
  await expect.poll(() => socket.subscribes.length).toBeGreaterThan(0);
  expect(socket.subscribes[0].running_commit).toBe("a".repeat(40));
  // a restart on the same commit: the page's socket ends and comes back, and the page stays
  await page.evaluate(() => {
    window.edNotReloaded = true;
  });
  const restarted = socket.subscribes.length;
  deploy("a".repeat(40));
  await expect.poll(() => socket.subscribes.length).toBeGreaterThan(restarted);
  expect(await page.evaluate(() => window.edNotReloaded)).toBe(true);
  // a deploy of another commit: the page loads again, once, and then names the new commit
  let loads = 0;
  page.on("framenavigated", (frame) => {
    if (frame === page.mainFrame()) loads += 1;
  });
  // the page is read only once its new document has loaded: one being replaced cannot be asked
  const loaded = page.waitForEvent("load");
  deploy("b".repeat(40));
  await loaded;
  expect(await page.evaluate(() => window.edNotReloaded)).toBeUndefined();
  await expect.poll(() => socket.subscribes.at(-1).running_commit).toBe("b".repeat(40));
  expect(loads).toBe(1);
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
