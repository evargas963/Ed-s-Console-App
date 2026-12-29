/*
 * Trade Desk / Matrix Report Card: the page draws the `report_card` panel as the program serves
 * it and computes nothing (operator, messages 282 and 307).
 *
 * The cards are the panel's own (fixtures/report_card_spy_2026_12_11.json, held to the producer
 * by tests/test_matrix_report_v1.py): that session of SPY with no call recorded (none), read at
 * 13:15 ET (so_far) and marked after the close (after_close); and, INDUCED, that marked day held
 * as twenty full days and a partial one (record_of_twenty), as no such record is captured yet;
 * and, INDUCED, that session's calls with a direction at 15 minutes said, graded by SPY's own
 * trades of the day (direction), as no call with one is captured yet; and, INDUCED, that
 * session marked, then Schwab's closing price of it sent the next morning (settled), as no
 * such morning is in the capture.
 */
const { test, expect } = require("./fixtures/test");
const { mockPriceSocket } = require("./fixtures/price_socket");
const { dash } = require("./fixtures/numbers");
const CARDS = require("./fixtures/report_card_spy_2026_12_11.json");

// the page on SPY's report card, the socket sending the card `shown.card` names at each send
async function openCard(page, shown) {
  const errs = [];
  page.on("pageerror", (e) => errs.push(e.message));
  const sock = await mockPriceSocket(page, [], undefined, {
    report_card: (key) => (key === "SPY" ? CARDS[shown.card] : undefined),
  });
  await page.addInitScript(() => {
    localStorage.setItem("ed_ticker", "SPY");
    localStorage.setItem("ed_ws", "trade-desk");
    localStorage.setItem("ed_sub", "report-card");
  });
  await page.goto("/");
  return { sock, errs };
}
// a served tone is a class of its own; one not served (null) adds none
const classes = (tone) =>
  tone === null ? /^(?!.*\b(pos|neg|warn)\b)/ : new RegExp(`\\b${tone}\\b`);
// the words of one line as drawn: each served one, a space between; one not served is not drawn
const words = (...served) => served.filter((word) => word !== null).join(" ");

test("the card after the close draws every served score, strike and line", async ({ page }) => {
  const card = CARDS.after_close;
  const { errs } = await openCard(page, { card: "after_close" });
  await expect(page.locator("#rcSession")).toHaveText(card.session_text);
  await expect(page.locator("#rcVerdict")).toHaveText(
    `${card.verdict_lead_text} ${card.verdict_rest_text}`,
  );
  await expect(page.locator("#rcVerdict b")).toHaveClass(classes(card.verdict_tone));
  // the four tiles, in the agreed order, each its served verdict
  const tiles = page.locator(".rc-tiles .rc-panel");
  await expect(tiles).toHaveCount(4);
  const served = [card.near_tile, card.close_tile, card.hold_tile, card.way_tile];
  for (const [i, tile] of served.entries()) {
    await expect(tiles.nth(i).locator("h2")).toHaveText(tile.tile_title);
    await expect(tiles.nth(i).locator(".rc-q")).toHaveText(tile.tile_calls_text);
    await expect(tiles.nth(i).locator(".rc-big")).toHaveText(dash(tile.tile_value_text));
    await expect(tiles.nth(i).locator(".rc-big")).toHaveClass(classes(tile.tile_tone));
  }
  // both errors of a touch score: the served number, the bar at the served width
  for (const [i, tile] of [card.near_tile, card.close_tile].entries()) {
    const pairs = tiles.nth(i).locator(".rc-pair");
    await expect(pairs.nth(0)).toHaveText(`matrix error${tile.brier_text}`);
    await expect(pairs.nth(1)).toHaveText(`plain odds${tile.brier_baseline_text}`);
    await expect(pairs.nth(0).locator("i")).toHaveAttribute(
      "style",
      `width:${tile.brier_width_pct}%`,
    );
  }
  // a square a touch, in the served order
  const squares = page.locator("#rcTouches i");
  await expect(squares).toHaveCount(card.hold_tile.touch_tones.length);
  for (const [i, tone] of card.hold_tile.touch_tones.entries())
    await expect(squares.nth(i)).toHaveClass(tone);
  // the calls of a direction: the lean as judged; the into-the-close line took no side that
  // day and says so, with no move and no verdict after it, as does the net by the close; then
  // the lean's record over the marked sessions, pending the official close
  const ways = tiles.nth(3).locator(".rc-ways .rc-sub");
  await expect(ways).toHaveCount(card.way_tile.way_lines.length);
  expect(card.way_tile.way_lines.length).toBe(4);
  expect(card.way_tile.way_lines[3].way_said_text).toBe(
    "Lean, this model's record (1 session): 1 call said · 1 pending the official close",
  );
  for (const [i, line] of card.way_tile.way_lines.entries())
    await expect(ways.nth(i)).toHaveText(
      words(line.way_said_text, line.way_move_text, line.way_right_text),
    );
  const [lean, into] = card.way_tile.way_lines;
  expect(lean.way_right_text).not.toBeNull();
  await expect(ways.nth(0).locator("span").last()).toHaveClass(classes(lean.way_right_tone));
  expect(into.way_said_text).toContain("took no side");
  expect([into.way_move_text, into.way_right_text]).toEqual([null, null]);
  await expect(ways.nth(1).locator("span")).toHaveCount(0);
  // the dealer position's morning check: no morning is checked in this record, so the share is
  // a dash and the line under it says why, as served
  expect(card.position_match_text).toBeNull();
  await expect(page.locator("#rcPosition")).toHaveText("-");
  await expect(page.locator("#rcPositionSaid")).toHaveText(card.position_match_said);
  // each family, graded forward: no call of this record holds a family's points, so the panel
  // has no line and says why, as served
  expect(card.family_lines).toEqual([]);
  await expect(page.locator("#rcFamiliesSaid")).toHaveText(card.family_rule_text);
  await expect(page.locator("#rcFamilies .rc-sub")).toHaveCount(0);
  // said against happened: a dot a served group, at its served place, and the legend's two
  const dots = page.locator("#rcChart svg circle.rc-dot");
  await expect(dots).toHaveCount(card.chart_dots.length);
  expect(card.chart_dots.length).toBeGreaterThan(0);
  for (const [i, dot] of card.chart_dots.entries()) {
    await expect(dots.nth(i)).toHaveAttribute("cx", `${dot.at_x_pct}%`);
    await expect(dots.nth(i)).toHaveAttribute("cy", `${dot.at_y_pct}%`);
    await expect(dots.nth(i)).toHaveClass(new RegExp(`\\b${dot.dot_kind}\\b`));
  }
  await expect(page.locator("#rcChart > circle.rc-dot")).toHaveCount(2);
  // strike by strike, highest first as served
  const rows = page.locator("#rcStrikes tr");
  await expect(rows).toHaveCount(card.strike_lines.length);
  expect(card.strike_lines.length).toBeGreaterThan(0);
  for (const [i, line] of card.strike_lines.entries()) {
    const cells = rows.nth(i).locator("td");
    await expect(cells.nth(0)).toHaveText(line.strikePrice_text);
    await expect(cells.nth(1)).toHaveText(dash(line.said_touch_text));
    await expect(cells.nth(2)).toHaveText(dash(line.touched_text));
    await expect(cells.nth(3)).toHaveText(dash(line.said_hold_text));
    await expect(cells.nth(4)).toHaveText(words(dash(line.did_text), line.did_right_text));
    await expect(cells.nth(5)).toHaveText(dash(line.hold_read_text));
    await expect(cells.nth(6)).toHaveText(dash(line.record_grade_text));
    await expect(cells.nth(6).locator(".rc-chip")).toHaveAttribute(
      "title",
      line.record_grade_reason,
    );
  }
  // the record: twenty squares, the first this day's
  const days = page.locator("#rcDays i");
  await expect(days).toHaveCount(20);
  await expect(days.nth(0)).toHaveAttribute("title", card.record_days[0].day_hover);
  await expect(days.nth(1)).toHaveAttribute("title", "not marked yet");
  // the tweak list: each line's numbers and what it asks for
  const lines = page.locator("#rcTweaks tr");
  await expect(lines).toHaveCount(card.tweak_lines.length);
  for (const [i, line] of card.tweak_lines.entries()) {
    const cells = lines.nth(i).locator("td");
    await expect(cells.nth(0)).toHaveText(line.tweak_part);
    await expect(cells.nth(1)).toHaveText(line.tweak_test);
    await expect(cells.nth(3)).toHaveText(dash(line.today_text));
    await expect(cells.nth(4)).toHaveText(dash(line.record_text));
    await expect(cells.nth(5)).toHaveText(dash(line.full_days_text));
    await expect(cells.nth(6)).toHaveText(dash(line.tweak_status));
    await expect(cells.nth(6).locator(".rc-chip")).toHaveClass(classes(line.tweak_tone));
    await expect(cells.nth(7)).toHaveText(line.todo_text);
    await expect(cells.nth(2).locator(".rc-today")).toHaveCount(line.today_at_pct === null ? 0 : 1);
    await expect(cells.nth(2).locator(".rc-record")).toHaveCount(
      line.record_at_pct === null ? 0 : 1,
    );
    await expect(cells.nth(2).locator(".rc-zone")).toHaveAttribute("x", `${line.zone_from_pct}%`);
  }
  expect(errs).toEqual([]);
});

test("with no call recorded every score is a dash that says why", async ({ page }) => {
  const card = CARDS.none;
  const { errs } = await openCard(page, { card: "none" });
  await expect(page.locator("#rcSession")).toHaveText(card.session_text);
  const big = page.locator(".rc-tiles .rc-big");
  await expect(big).toHaveCount(4);
  for (const i of [0, 1, 2, 3]) {
    await expect(big.nth(i)).toHaveText("-");
    await expect(big.nth(i)).toHaveAttribute("title", card.near_tile.tile_reason);
  }
  await expect(page.locator(".rc-pair i")).toHaveCount(0); // no error bar of a score not judged
  await expect(page.locator("#rcChart svg circle.rc-dot")).toHaveCount(0);
  await expect(page.locator("#rcStrikes tr")).toHaveCount(0);
  await expect(page.locator("#rcDays i")).toHaveCount(20);
  await expect(page.locator("#rcTweaks .rc-today, #rcTweaks .rc-record")).toHaveCount(0);
  await expect(page.locator("#rcTweaks tr")).toHaveCount(card.tweak_lines.length);
  expect(errs).toEqual([]);
});

test("the card fills as the program marks the session, with no reload", async ({ page }) => {
  const shown = { card: "so_far" };
  const { sock, errs } = await openCard(page, shown);
  await expect(page.locator("#rcSession")).toHaveText(CARDS.so_far.session_text);
  // what needs the close is a dash that says so
  const close = page.locator(".rc-tiles .rc-panel").nth(1).locator(".rc-big");
  await expect(close).toHaveText("-");
  await expect(close).toHaveAttribute("title", CARDS.so_far.close_tile.tile_reason);
  // the call the By strike table shows is not made yet: its heading says so, with no line
  const said = page
    .locator("#rcStrikes")
    .locator("xpath=ancestor::div[1]")
    .locator(".rc-q")
    .first();
  await expect(said).toHaveText(CARDS.so_far.strikes_said_text);
  expect(CARDS.so_far.strikes_said_text).toContain("is not made yet");
  await expect(page.locator("#rcStrikes tr")).toHaveCount(0);
  shown.card = "after_close";
  sock.changed("report_card");
  await expect(page.locator("#rcSession")).toHaveText(CARDS.after_close.session_text);
  await expect(close).toHaveText(CARDS.after_close.close_tile.tile_value_text);
  await expect(said).toHaveText(CARDS.after_close.strikes_said_text);
  await expect(page.locator("#rcStrikes tr")).toHaveCount(CARDS.after_close.strike_lines.length);
  expect(errs).toEqual([]);
});

test("a line outside its zone over twenty full days reads Act, in the served words", async ({
  page,
}) => {
  const card = CARDS.record_of_twenty;
  const { errs } = await openCard(page, { card: "record_of_twenty" });
  await expect(page.locator("#rcVerdict")).toContainText("Day 20 of the record");
  await expect(page.locator("#rcVerdict")).toContainText("Left out: 1 partial day.");
  const acting = card.tweak_lines
    .map((line, i) => [line, i])
    .filter(([line]) => line.tweak_status === "Act");
  expect(acting.length).toBeGreaterThan(0);
  for (const [line, i] of acting) {
    const cells = page.locator("#rcTweaks tr").nth(i).locator("td");
    await expect(cells.nth(6).locator(".rc-chip")).toHaveClass(/\bneg\b/);
    await expect(cells.nth(7)).toHaveText(line.todo_text);
  }
  // the dealer position's line reads the mornings' checks, and the box above it their sum
  const dealer = card.tweak_lines.findIndex((line) => line.tweak_part === "Dealer position");
  const checked = page.locator("#rcTweaks tr").nth(dealer).locator("td");
  expect(card.tweak_lines[dealer].record_text).toBe("65%");
  await expect(checked.nth(6)).toHaveText("OK");
  await expect(checked.nth(7)).toHaveText("Nothing.");
  await expect(page.locator("#rcPosition")).toHaveText("65% of strikes matched");
  // the newest twenty days drawn, the partial one outlined and saying why
  await expect(page.locator("#rcDays i.pos, #rcDays i.neg, #rcDays i.part")).toHaveCount(
    card.record_days.filter((day) => day.day_tone !== null).length,
  );
  const partial = page.locator("#rcDays i.part");
  await expect(partial).toHaveCount(1);
  await expect(partial).toHaveAttribute("title", /a partial day, 18 calls made/);
  expect(errs).toEqual([]);
});

test("the direction at 15 minutes is drawn as served, each call's trade on its hover", async ({
  page,
}) => {
  const { errs } = await openCard(page, { card: "direction" });
  const lines = CARDS.direction.way_tile.way_lines;
  const ways = page.locator(".rc-tiles .rc-panel").nth(3).locator(".rc-ways .rc-sub");
  await expect(ways).toHaveCount(5);
  expect(lines.length).toBe(5);
  // the session, then the record under the model's version: said, graded, right, the error
  // beside 50%'s on the same calls, and what was not read
  expect(lines[3].way_said_text).toBe(
    "Direction at 15 minutes, this session: 26 calls said · 25 graded (96% of them) · 11 right " +
      "· error 0.272 against 0.250 for 50% said of the same calls · 1 not scored (its 15 " +
      "minutes are not over, run past the close, or end at the close: pending the official " +
      "close, not verified)",
  );
  await expect(ways.nth(3)).toHaveText(lines[3].way_said_text);
  await expect(ways.nth(4)).toHaveText(lines[4].way_said_text);
  // each graded call with the trade that graded it, Schwab's time of it and its age
  expect(lines[3].way_hover.split("\n").length).toBe(25);
  expect(lines[3].way_hover.split("\n")[0]).toBe(
    "08:30:30 CT: said up 60.0% from 702.84 → 702.65 traded 08:45:29 CT, 0.3 s before the " +
      "end: down",
  );
  await expect(ways.nth(3)).toHaveAttribute("title", lines[3].way_hover);
  // a line with no hover served has none
  expect(lines[4].way_hover).toBeNull();
  await expect(ways.nth(4)).not.toHaveAttribute("title");
  // each family, graded forward (INDUCED: the dealers' points on each call's odds, +10): a
  // served line a family that has a graded call, its sessions on the hover, under how it is read
  const families = CARDS.direction.family_lines;
  expect(families.map((line) => line.way_said_text)).toEqual([
    "Dealer positions, direction at 15 minutes, this model's record (1 session): 25 graded " +
      "calls · error 0.272 with it, 0.250 without it · lower with it on 0 of 1 session (a " +
      "coin gives 0 or more 100% of the time)",
    "Today's realized variance, direction at 15 minutes, this model's record (1 session): " +
      "25 graded calls · error 0.272 with it, 0.272 without it · the same on 1",
  ]);
  const drawn = page.locator("#rcFamilies .rc-sub");
  await expect(drawn).toHaveCount(2);
  for (const [i, line] of families.entries()) {
    await expect(drawn.nth(i)).toHaveText(line.way_said_text);
    await expect(drawn.nth(i)).toHaveAttribute("title", line.way_hover);
  }
  await expect(page.locator("#rcFamiliesSaid")).toHaveText(CARDS.direction.family_rule_text);
  expect(CARDS.direction.family_rule_text).toContain("lower is better");
  expect(errs).toEqual([]);
});

test("a call to the close is drawn settled once the official close is served", async ({ page }) => {
  const { errs } = await openCard(page, { card: "settled" });
  const tile = CARDS.settled.way_tile;
  const drawn = page.locator(".rc-tiles .rc-panel").nth(3);
  // the tile counts the calls the official close settled, and its reason stays on the
  // count's hover: the calls to the close are settled, and by what
  await expect(drawn.locator(".rc-big")).toHaveText("0 of 1 right");
  await expect(drawn.locator(".rc-big")).toHaveClass(/\bneg\b/);
  await expect(drawn.locator(".rc-big")).toHaveAttribute("title", tile.tile_reason);
  expect(tile.tile_reason).toContain("settled by the session's official close");
  const ways = drawn.locator(".rc-ways .rc-sub");
  await expect(ways).toHaveCount(tile.way_lines.length);
  // the lean, said up: the move to the official close and its verdict, each in its served tone
  const [lean, , , record, session] = tile.way_lines;
  expect([lean.way_move_text, lean.way_right_text]).toEqual(["down 4.02", "wrong"]);
  await expect(ways.nth(0)).toHaveText(
    words(lean.way_said_text, lean.way_move_text, lean.way_right_text),
  );
  await expect(ways.nth(0).locator("span").last()).toHaveClass(classes(lean.way_right_tone));
  await expect(ways.nth(0)).toHaveAttribute("title", lean.way_hover);
  // its record over the marked sessions, each session with its official close on the hover
  expect(record.way_said_text).toBe(
    "Lean, this model's record (1 session): 1 call said · 1 graded · 0 right (a coin gives 0 " +
      "or more 100% of the time) · error 0.270 against 0.250 for 50% said of the same calls",
  );
  await expect(ways.nth(3)).toHaveText(record.way_said_text);
  expect(record.way_hover).toBe(
    "Fri Dec 11: said up from 709.39 (the lean 52% up) → official close 705.37: wrong",
  );
  await expect(ways.nth(3)).toHaveAttribute("title", record.way_hover);
  // the call of 15 minutes that ended at the close is graded by it: every call is graded
  expect(session.way_said_text).toContain("26 calls said · 26 graded (100% of them)");
  expect(session.way_hover.split("\n").at(-1)).toBe(
    "14:45:00 CT: said up 60.0% from 707.12 → official close 705.37: down",
  );
  await expect(ways.nth(4)).toHaveText(session.way_said_text);
  expect(errs).toEqual([]);
});

test("the card is asked for on its page only", async ({ page }) => {
  const { sock, errs } = await openCard(page, { card: "after_close" });
  await expect(page.locator("#rcVerdict")).toBeVisible();
  expect("report_card" in sock.subscribes.at(-1).panels).toBe(true);
  await page.locator('#subnav button[data-sub="confluence"]').click();
  await expect.poll(() => "report_card" in sock.subscribes.at(-1).panels).toBe(false);
  expect(errs).toEqual([]);
});
