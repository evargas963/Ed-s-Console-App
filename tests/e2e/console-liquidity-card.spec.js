/*
 * The Trade Desk's Liquidity card draws the served readout (the `book` panel's `readout`, sent on
 * the page's socket) for SPY's real 2026-11-02 books; it computes nothing. Any page error fails the test.
 * Its own spec file: Playwright runs spec files side by side and a file's tests in order.
 */
const { test, expect } = require("./fixtures/test");
const {
  READOUT_LIVE,
  READOUT_OFFLINE,
  READOUT_NO_BOOK,
  READOUT_AUCTION,
  READOUT_EVERY_LINE,
  LIVE_COMP,
  intercept,
  watchErrors,
  deskPanels,
} = require("./fixtures/trade_desk");
const MARKET = require("./fixtures/header_volatility.json");
const { holdClock } = require("./fixtures/settled");

test.describe("Desk: the Liquidity card draws the served order-imbalance readout", () => {
  // the desk opened with `body` as the book panel, the socket pushing `rows` when given; returns
  // the page's socket
  async function openDesk(page, body, keep, rows) {
    const sock = await intercept(page, rows);
    deskPanels().book = body;
    await page.addInitScript((k) => {
      localStorage.setItem("ed_ticker", "SPY");
      localStorage.setItem("ed_ws", "trade-desk");
      localStorage.setItem("ed_sub", "desk");
      localStorage.setItem("ed_book_venue", "NYSE_BOOK");
      if (!k) {
        localStorage.removeItem("ed.desk.liqvenue");
        localStorage.removeItem("ed.desk.liqview");
      }
    }, keep);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    return sock;
  }
  // every venue the page asked a book of, on any of its subscribes
  const bookVenues = (sock) =>
    sock.subscribes.flatMap((s) =>
      Object.keys(s.panels)
        .filter((n) => n.split(":")[0] === "book")
        .map((n) => s.panels[n].venue),
    );
  const card = (page) => page.locator("#tdmCardLiq");
  const left = (pct) => 50 + pct * 0.45 + "%";

  test("on the operator's 1920×950 window every card shows whole, the Desk does not scroll, and the sentence is high contrast", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await holdClock(page); // the push's silence comes only when the test moves the page's time
    await page.addInitScript(() => {
      window.__books = 0; // the books the page takes
      document.addEventListener("ed:panel", (e) => {
        if (e.detail.type === "book:deskmap") window.__books++;
      });
    });
    // the desk opened, its book taken, then the card's held second (holdLiq) run out
    const open = async (body, rows) => {
      await openDesk(page, body, false, rows);
      await expect.poll(() => page.evaluate(() => window.__books)).toBeGreaterThan(0);
      await page.clock.runFor(1000);
    };
    // the operator's window (Edge maximized on 1920×1080), then a smaller laptop window, where the Desk may scroll
    for (const [width, height] of [
      [1920, 950],
      [1366, 650],
    ]) {
      await page.setViewportSize({ width, height });
      for (const [body, rows] of [
        [READOUT_LIVE],
        [READOUT_AUCTION],
        [READOUT_OFFLINE],
        [READOUT_NO_BOOK],
        [READOUT_EVERY_LINE],
        // the everyday state: the market context's rows arriving (the daemon's rows for
        // Schwab's $VIX, $SPX and $NDX messages, fixtures/header_volatility.json), so the foot
        // strip's three indexes take a line of their own
        [READOUT_LIVE, MARKET.market_live],
        // the evening's: Schwab has marked the indexes Closed, and each stands marked with the
        // served word, its trade time and its age, on the strip and on the Volatility card
        [READOUT_LIVE, MARKET.market_closed],
      ]) {
        await open(body, rows);
        await expect(card(page).locator(".liq-body > *").first()).toBeVisible();
        // the served readout drawn, not the served "loading…" said before it arrives
        await expect(card(page).locator(".liq-body")).not.toContainText("loading…");
        if (rows)
          for (const row of rows)
            await expect(page.locator("#tdmIdx" + row.ticker.replace(/^\$/, ""))).toContainText(
              row.LAST_PRICE_text +
                row.REGULAR_MARKET_CHANGE_PERCENT_text +
                (row.feed_live ? "" : " · " + row.feed_label) +
                " · last trade " +
                row.TRADE_TIME_MILLIS_text +
                (row.feed_live ? "" : " · " + row.trade_age_text),
            );
        // the whole Desk at the operator's window is measured with his fonts: Bahnschrift, the
        // Desk's face, is Windows' own, and no other system draws it at its widths
        const cut = await page.evaluate(
          ([whole, floor]) => {
            const out = [];
            const root = document.getElementById("tdmRoot");
            if (whole && root.scrollHeight > root.clientHeight)
              out.push("the Desk scrolls: " + root.scrollHeight + " > " + root.clientHeight);
            // no part of the Desk is squeezed below its content: the map, the cards, the strip, the footer
            [...root.children, document.querySelector("#tdmRoot .tdm-map")].forEach((p) => {
              if (p.offsetHeight && p.scrollHeight > p.clientHeight + 1)
                out.push(
                  (p.id || p.className) +
                    " is squeezed: " +
                    p.scrollHeight +
                    " > " +
                    p.clientHeight,
                );
            });
            const map = document.querySelector("#tdmRoot .tdm-main");
            if (map && map.getBoundingClientRect().height < floor)
              out.push(
                "the market map is under " + floor + " px: " + map.getBoundingClientRect().height,
              );
            document.querySelectorAll("#tdmCards > .tdm-card").forEach((c) => {
              // the card hides what passes its edge (overflow: hidden)
              const box = c.getBoundingClientRect(),
                bottom = box.bottom + 0.5,
                right = box.right + 0.5;
              c.querySelectorAll("*").forEach((e) => {
                const r = e.getBoundingClientRect();
                if (!r.width || !r.height) return;
                if (r.bottom > bottom || r.right > right)
                  out.push(
                    c.id +
                      ": " +
                      e.tagName +
                      ' "' +
                      e.textContent.slice(0, 40) +
                      '" runs past the card by ' +
                      Math.round(Math.max(r.bottom - bottom, r.right - right)) +
                      "px",
                  );
                const s = getComputedStyle(e);
                if (
                  /hidden|clip/.test(s.overflowX + s.overflowY) &&
                  (e.scrollWidth > e.clientWidth + 1 || e.scrollHeight > e.clientHeight + 1)
                ) {
                  out.push(
                    c.id +
                      ": " +
                      e.tagName +
                      "." +
                      e.className +
                      ' "' +
                      e.textContent.slice(0, 40) +
                      '" is clipped',
                  );
                }
              });
            });
            return out;
          },
          // the map's floor: 356 px at the operator's window, under the two-row header; 380 at
          // the laptop window, which wraps the map's toolbar and legend
          [width === 1920 && process.platform === "win32", width === 1920 ? 356 : 380],
        );
        const state =
          width +
          "×" +
          height +
          (rows ? " with the market's rows " + rows[0].feed_label + " " : " ");
        expect(cut, state + JSON.stringify(cut)).toEqual([]);
      }
    }
    // the crossed and not-live pills, the auction line, the dedup note and the book's time, at once, show on it
    await page.setViewportSize({ width: 1920, height: 950 });
    await open(READOUT_EVERY_LINE);
    const all = READOUT_EVERY_LINE.readout,
      every = all.venues.COMPOSITE;
    for (const t of [
      "BOOK CROSSED",
      "BOOK " + every.feed_label,
      all.auction_text,
      every.dedup_partial_text,
      "Book " + every.BOOK_TIME_text,
    ]) {
      await expect(card(page).locator(".liq-body")).toContainText(t);
    }
    await open(READOUT_LIVE);
    await expect(card(page).locator(".liq-sent")).toHaveText(LIVE_COMP.views["5"].sentence); // the readout is drawn
    // found and read in one task of the page: a repaint replaces the card's body, and a node it
    // took out has no computed style
    const look = await page.evaluate(() => {
      const e = document.querySelector("#tdmCardLiq .liq-sent");
      const s = getComputedStyle(e),
        probe = document.createElement("i");
      probe.style.color = "var(--ed-ink)"; // the brightest ink the console has
      document.body.appendChild(probe);
      const ink = getComputedStyle(probe).color;
      probe.remove();
      return { color: s.color, weight: s.fontWeight, ink };
    });
    expect(look.color).toBe(look.ink);
    expect(look.weight).toBe("700");
    expect(errs).toEqual([]);
  });

  test("the default view is the composite, Top 5: every element in order, from the served values", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_LIVE);
    const w = LIVE_COMP.views["5"];
    await expect(card(page).locator('[data-liqvenue="COMPOSITE"]')).toHaveClass(/on/);
    await expect(card(page).locator('[data-liqview="5"]')).toHaveClass(/on/);
    // Top 1, Top 3 and Top 5, no other depth
    await expect(card(page).locator("[data-liqview]")).toHaveText(["Top 1", "Top 3", "Top 5"]);
    await expect(card(page).locator(".liq-depth")).toContainText(
      "price levels per side, not timeframes",
    );
    await expect(card(page).locator(".tdm-src")).toHaveText(
      "Schwab NYSE book + Nasdaq book · aggregate, newest quote of each exchange",
    );
    // the whole source line shows, wrapped, never cut off
    expect(
      await card(page)
        .locator(".tdm-src")
        .evaluate((el) => el.scrollWidth <= el.clientWidth),
    ).toBe(true);
    const text = await card(page).locator(".liq-body").innerText();
    const span = (k, side) => READOUT_LIVE.readout.venues[k].views["5"]["span_" + side + "_text"];
    const order = [
      "price levels per side, not timeframes",
      "ORDER BOOK IMBALANCE · TOP 5",
      w.side_word,
      w.pct_text,
      "Bids",
      w.bid_total_text,
      "Asks",
      w.ask_total_text,
      w.sentence,
      "Difference: " +
        w.difference_text +
        " shares · Total depth: " +
        w.total_depth_text +
        " shares",
      "VENUES",
      "TOP OF BOOK",
      LIVE_COMP.touch_pct_text,
      "IMBALANCE",
      w.held_sec_text,
      w.flips_2m + " flips in 2 min",
      "Green NYSE · Red Nasdaq · Gold Aggregate · White ring marks the selected venue",
      "Top-5 spans, bid / ask: NYSE " +
        span("NYSE_BOOK", "bid") +
        " / " +
        span("NYSE_BOOK", "ask") +
        " · Nasdaq " +
        span("NASDAQ_BOOK", "bid") +
        " / " +
        span("NASDAQ_BOOK", "ask"),
      "NYSE + Nasdaq only — not the whole market · Book " + LIVE_COMP.BOOK_TIME_text,
    ];
    let at = -1;
    for (const s of order) {
      const i = text.indexOf(s, at + 1);
      expect(i, s).toBeGreaterThan(at);
      at = i;
    }
    await expect(card(page).locator(".liq-live")).toHaveCount(0);
    // NYSE and Nasdaq both read NEUTRAL at this depth (their percents of opposite sign, inside
    // the 10% line): two neutral headlines do not disagree, so nothing is said
    expect(READOUT_LIVE.readout.disagree_said["5"]).toBeNull();
    await expect(card(page).locator(".liq-body")).not.toContainText("VENUES DISAGREE");
    // no predicted price move, no balance scale, no demo or not-live control, no weighting
    await expect(card(page)).not.toContainText(/ticks|price goes|weight/i);
    await expect(card(page).locator("button")).toHaveCount(7);
    expect(errs).toEqual([]);
  });

  test("a stored choice of the deleted weighted view opens on Top 5, card and agreement strip", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await page.addInitScript(() => localStorage.setItem("ed.desk.liqview", "weighted"));
    await openDesk(page, READOUT_LIVE, true);
    const v = LIVE_COMP.views["5"];
    await expect(card(page).locator('[data-liqview="5"]')).toHaveClass(/on/);
    await expect(card(page).locator(".liq-body")).toContainText("ORDER BOOK IMBALANCE · TOP 5");
    await expect(card(page).locator(".liq-pct")).toHaveText(v.pct_text);
    await expect(page.locator("#tdmAgree .tdm-ag").first()).toContainText(
      "LIQUIDITY" + v.side_word_text, // served: the tilt as running text says it
    );
    expect(errs).toEqual([]);
  });

  test("the venue dots and the touch marker sit at 50% + pct × 0.45, the selected venue ringed", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_LIVE);
    for (const [k, name] of [
      ["NYSE_BOOK", "NYSE"],
      ["NASDAQ_BOOK", "Nasdaq"],
      ["COMPOSITE", "Aggregate"],
    ]) {
      const dot = card(page).locator(".liq-dot." + k);
      const venue = READOUT_LIVE.readout.venues[k];
      await expect(dot).toHaveAttribute("style", "left:" + left(venue.views["5"].pct));
      // the dot's hover: the venue as the server names it, with its served percent
      expect(venue.name).toBe(name);
      await expect(dot).toHaveAttribute("title", name + " " + venue.views["5"].pct_text);
    }
    await expect(card(page).locator(".liq-dot.sel")).toHaveCount(1);
    await expect(card(page).locator(".liq-dot.COMPOSITE")).toHaveClass(/sel/);
    await expect(card(page).locator(".liq-gauge i")).toHaveAttribute(
      "style",
      "left:" + left(LIVE_COMP.touch_pct),
    );
    expect(errs).toEqual([]);
  });

  test("a venue dot's hover names the venue in the served words, whichever they are", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    // INDUCED: the live readout with NYSE_BOOK named in words the page has never held: the dot
    // draws the served name and picks none
    const renamed = JSON.parse(JSON.stringify(READOUT_LIVE));
    renamed.readout.venues.NYSE_BOOK.name = "a name only the server says";
    await openDesk(page, renamed);
    await expect(card(page).locator(".liq-dot.NYSE_BOOK")).toHaveAttribute(
      "title",
      "a name only the server says " + renamed.readout.venues.NYSE_BOOK.views["5"].pct_text,
    );
    expect(errs).toEqual([]);
  });

  test("a depth switch redraws headline, bars, sentence and dots from that depth; a venue switch from that venue", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_LIVE);
    await expect(card(page).locator('[data-liqview="3"]')).toBeVisible();
    await card(page).locator('[data-liqview="3"]').click();
    const v3 = LIVE_COMP.views["3"];
    await expect(card(page).locator(".liq-body")).toContainText("ORDER BOOK IMBALANCE · TOP 3");
    await expect(card(page).locator(".liq-pct")).toHaveText(v3.pct_text);
    await expect(card(page).locator(".liq-sent")).toHaveText(v3.sentence);
    await expect(card(page).locator(".liq-body")).toContainText(
      "Difference: " + v3.difference_text + " shares",
    );
    await expect(card(page).locator(".liq-dot.NASDAQ_BOOK")).toHaveAttribute(
      "style",
      "left:" + left(READOUT_LIVE.readout.venues.NASDAQ_BOOK.views["3"].pct),
    );
    await expect(card(page).locator(".liq-body")).toContainText(
      READOUT_LIVE.readout.disagree_said["3"] != null
        ? READOUT_LIVE.readout.disagree_said["3"]
        : "VENUES",
    );
    // the touch stays the venue's top 1 whatever the depth
    await expect(card(page).locator(".liq-gauge i")).toHaveAttribute(
      "style",
      "left:" + left(LIVE_COMP.touch_pct),
    );
    await card(page).locator('.bookvenue [data-venue="NYSE_BOOK"]').click();
    const n = READOUT_LIVE.readout.venues.NYSE_BOOK;
    await expect(card(page).locator(".tdm-src")).toHaveText("Schwab NYSE book · live book");
    await expect(card(page).locator(".liq-pct")).toHaveText(n.views["3"].pct_text);
    await expect(card(page).locator(".liq-dot.NYSE_BOOK")).toHaveClass(/sel/);
    await expect(card(page).locator(".liq-lbl b").first()).toHaveText(n.touch_pct_text);
    expect(errs).toEqual([]);
  });

  test("each depth's headline and the agreement strip take the served tilt's colour and arrow", async ({
    page,
  }) => {
    // the tilt's name as served (order_flow.TILT_WORDS): buy-heavy green and up, sell-heavy red
    // and down, neutral gold with no arrow
    const tone = { BID_HEAVY: "bid", BALANCED: "bal", OFFER_HEAVY: "ask" };
    const arrow = { BID_HEAVY: "up", BALANCED: "", OFFER_HEAVY: "dn" };
    // the tilt as running text says it, served beside the headline's word (side_word_text)
    const text = { BID_HEAVY: "buy-heavy", BALANCED: "neutral", OFFER_HEAVY: "sell-heavy" };
    const errs = watchErrors(page);
    await openDesk(page, READOUT_LIVE);
    const seen = new Set();
    for (const view of ["1", "3", "5"]) {
      await card(page)
        .locator('[data-liqview="' + view + '"]')
        .click();
      const v = LIVE_COMP.views[view];
      seen.add(v.tilt);
      await expect(card(page).locator(".liq-pct")).toHaveText(v.pct_text);
      await expect(card(page).locator(".liq-pct")).toHaveClass("liq-pct " + tone[v.tilt]);
      await expect(card(page).locator(".liq-word")).toHaveClass("liq-word " + tone[v.tilt]);
      const cell = page.locator("#tdmAgree .tdm-ag").first();
      expect(v.side_word_text).toBe(text[v.tilt]);
      await expect(cell).toHaveText("LIQUIDITY" + v.side_word_text);
      await expect(cell.locator("b")).toHaveClass(arrow[v.tilt]);
    }
    expect(seen.size, "the real books lean more than one way across the depths").toBeGreaterThan(1);
    expect(errs).toEqual([]);
  });

  test("the agreement strip draws the tilt in the served words: every tilt, and words only the server knows", async ({
    page,
  }) => {
    // INDUCED on SPY's real readout: the composite's Top 5 view staged with each tilt as the
    // program serves it (calc.order_flow.TILT_WORDS, tests/test_liquidity_readout_v1.py), then
    // with words no script could hold. The strip draws side_word_text as served and changes no case;
    // the card's headline draws side_word.
    const errs = watchErrors(page);
    for (const [tilt, word, words] of [
      ["BID_HEAVY", "BUY-HEAVY", "buy-heavy"],
      ["BALANCED", "NEUTRAL", "neutral"],
      ["OFFER_HEAVY", "SELL-HEAVY", "sell-heavy"],
      ["BID_HEAVY", "BUY-HEAVY", "Words ONLY the server knows"],
    ]) {
      const body = JSON.parse(JSON.stringify(READOUT_LIVE));
      Object.assign(body.readout.venues.COMPOSITE.views["5"], {
        tilt: tilt,
        side_word: word,
        side_word_text: words,
      });
      await openDesk(page, body);
      await card(page).locator('[data-liqview="5"]').click();
      await expect(card(page).locator(".liq-word")).toHaveText(word);
      await expect(page.locator("#tdmAgree .tdm-ag").first()).toHaveText("LIQUIDITY" + words);
    }
    // with no tilt the strip draws the book's state that is why, served as the card says it
    // (calc.order_flow.STATE_WORDS, the operator's decision of 2026-11-24): no word of its own.
    // A one-sided book, INDUCED on SPY's real readout with words no script could hold
    const one = JSON.parse(JSON.stringify(READOUT_LIVE));
    one.readout.venues.COMPOSITE.book_status = "one_sided";
    Object.assign(one.readout.venues.COMPOSITE.views["5"], {
      tilt: null,
      side_word: "A STATE ONLY THE SERVER KNOWS",
      side_word_text: "a state only the server knows",
    });
    await openDesk(page, one);
    await card(page).locator('[data-liqview="5"]').click();
    await expect(card(page).locator(".liq-word")).toHaveText("A STATE ONLY THE SERVER KNOWS");
    await expect(page.locator("#tdmAgree .tdm-ag").first()).toHaveText(
      "LIQUIDITYa state only the server knows",
    );
    // and no book: the producer's own words for it
    const none = READOUT_NO_BOOK.readout.venues.COMPOSITE.views["5"].side_word_text;
    expect(none).toBe("no book");
    await openDesk(page, READOUT_NO_BOOK);
    await expect(page.locator("#tdmAgree .tdm-ag").first()).toHaveText("LIQUIDITY" + none);
    expect(errs).toEqual([]);
  });

  test("the composite is one book panel of one venue: no second venue is asked", async ({
    page,
  }) => {
    const sock = await openDesk(page, READOUT_LIVE);
    await expect(card(page).locator(".liq-pct")).toHaveText(LIVE_COMP.views["5"].pct_text);
    // the composite is drawn; the desk's one book panel is asked once, of the one venue
    const last = sock.subscribes[sock.subscribes.length - 1];
    expect(Object.keys(last.panels).filter((n) => n === "book:deskmap").length).toBe(1);
    expect([...new Set(bookVenues(sock))]).toEqual(["NYSE_BOOK"]);
  });

  test("a book that stopped keeps its last numbers readable and marked stale, with its time, its age and not live on the source line", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_OFFLINE);
    const c = READOUT_OFFLINE.readout.venues.COMPOSITE;
    await expect(card(page).locator(".liq-body")).toHaveClass(/stale/);
    await expect(card(page).locator(".liq-body")).toContainText("BOOK OFFLINE");
    await expect(card(page).locator(".liq-body")).toContainText(
      "NYSE + Nasdaq only — not the whole market · Book " + c.BOOK_TIME_text,
    );
    await expect(card(page).locator(".tdm-src")).toHaveText(
      "Schwab NYSE book + Nasdaq book · aggregate, newest quote of each exchange · book " +
        c.BOOK_TIME_text +
        " · " +
        c.book_age_text +
        " old · not live",
    );
    await expect(card(page).locator(".liq-pct")).toHaveText(c.views["5"].pct_text);
    // the agreement strip keeps its last lean, marked with the book's served word, as the card is
    expect(c.live).toBe(false);
    const cell = page.locator("#tdmAgree .tdm-ag").first();
    await expect(cell).toHaveText("LIQUIDITY" + c.views["5"].side_word_text + " · " + c.feed_label);
    await expect(cell.locator("b")).toHaveClass(/stale/);
    expect(errs).toEqual([]);
  });

  test("no book: NO BOOK in plain words, no number, the cause on the source line", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    // no price row is sent: the push's silence comes only when the test moves the page's time, so
    // the BOOK pill is the book's own state, not the push's down (paintTrust); once the book is
    // taken the card's held second is run out (holdLiq), as the first test does
    await holdClock(page);
    await page.addInitScript(() => {
      window.__books = 0;
      document.addEventListener("ed:panel", (e) => {
        if (e.detail.type === "book:deskmap") window.__books++;
      });
    });
    await openDesk(page, READOUT_NO_BOOK);
    await expect.poll(() => page.evaluate(() => window.__books)).toBeGreaterThan(0);
    await page.clock.runFor(1000);
    await expect(card(page).locator(".liq-body")).toContainText("NO BOOK");
    await expect(card(page).locator(".liq-body")).toContainText(
      "No book for this symbol right now",
    );
    await expect(card(page).locator(".tdm-src")).toContainText("no book for this symbol right now");
    await expect(card(page).locator(".liq-body")).not.toContainText("%");
    // the title is the program's (push.book book_title): a stock's shares, its book held or not
    await expect(page.locator("#tdmLiqTitle")).toHaveText(READOUT_NO_BOOK.book_title);
    expect(READOUT_NO_BOOK.book_title).toBe("SPY shares");
    // the header's BOOK pill says the book's state in the program's word, and why on hover
    // (push.book state_word, no_book_text)
    expect(READOUT_NO_BOOK.state_word).toBe("NO BOOK");
    const pill = page.locator("#tdmTrust .tdm-pill", { hasText: "BOOK" });
    await expect(pill).toHaveText("BOOK " + READOUT_NO_BOOK.state_word);
    await expect(pill).toHaveAttribute("title", READOUT_NO_BOOK.no_book_text);
    expect(errs).toEqual([]);
  });

  test("a failed read says so on the source line, naming no book the server did not name", async ({
    page,
  }) => {
    await intercept(page);
    deskPanels().book = {
      failed: "the program could not produce this panel: OSError: book read failed",
    };
    await page.addInitScript(() => {
      localStorage.setItem("ed_ticker", "SPY");
      localStorage.setItem("ed_ws", "trade-desk");
      localStorage.setItem("ed_sub", "desk");
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect(card(page).locator(".liq-body")).toContainText("UNAVAILABLE");
    await expect(card(page).locator(".tdm-src")).toHaveText(
      "the program could not produce the book",
    );
  });

  test("inside the closing auction the number stands and the auction line is added", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_AUCTION);
    const c = READOUT_AUCTION.readout.venues.COMPOSITE;
    await expect(card(page).locator(".liq-body")).toContainText(
      READOUT_AUCTION.readout.auction_text,
    );
    await expect(card(page).locator(".liq-pct")).toHaveText(c.views["5"].pct_text);
    // the line sits after the sentence box, before the venues
    const text = await card(page).locator(".liq-body").innerText();
    expect(text.indexOf(READOUT_AUCTION.readout.auction_text)).toBeGreaterThan(
      text.indexOf(await card(page).locator(".liq-sent").innerText()),
    );
    expect(text.indexOf(READOUT_AUCTION.readout.auction_text)).toBeLessThan(text.indexOf("VENUES"));
    expect(errs).toEqual([]);
  });

  test("a crossed book flags it, keeps its number and totals, and withholds the sentence", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_AUCTION);
    const c = READOUT_AUCTION.readout.venues.COMPOSITE;
    expect(c.touch_state_text).toBe("BOOK CROSSED");
    await expect(card(page).locator(".liq-body")).toContainText("BOOK CROSSED");
    await expect(card(page).locator(".liq-pct")).toHaveText(c.views["5"].pct_text);
    await expect(card(page).locator(".liq-body")).toContainText(c.views["5"].ask_total_text);
    await expect(card(page).locator(".liq-sent")).toHaveText(
      "Book crossed — the best bid is above the best offer.",
    );
    expect(errs).toEqual([]);
  });

  test("the headline opens the detail panel with the served words; Close shuts it", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await openDesk(page, READOUT_LIVE);
    const d = READOUT_LIVE.readout.explanations;
    await expect(card(page).locator(".liq-detail")).toHaveCount(0);
    await expect(card(page).locator(".liq-hl")).toBeVisible();
    await card(page).locator(".liq-hl").click();
    const panel = card(page).locator(".liq-detail");
    expect(Object.keys(d).sort()).toEqual(["books", "construction", "spans", "tilt"]);
    for (const t of [d.tilt, d.construction, d.spans, d.books]) {
      await expect(panel).toContainText(t);
    }
    await panel.locator("[data-liqclose]").click();
    await expect(card(page).locator(".liq-detail")).toHaveCount(0);
    expect(errs).toEqual([]);
  });

  test("the card paints at most once a second, takes the book each time it is sent, and asks for it once", async ({
    page,
  }) => {
    const errs = watchErrors(page);
    await page.addInitScript(() => {
      window.__books = 0;
      document.addEventListener("ed:panel", (e) => {
        if (e.detail.type === "book:deskmap") window.__books++;
      });
    });
    await page.clock.install(); // the page's held second runs on the test's time
    const sock = await openDesk(page, READOUT_LIVE);
    await expect(card(page).locator(".liq-pct")).toHaveText(LIVE_COMP.views["5"].pct_text);
    // the page's time stops here; the load's held second ends, and nothing runs until it moves
    await page.clock.pauseAt((await page.evaluate(() => Date.now())) + 1200);
    const before = await page.evaluate(() => window.EdTradeDeskMap.state().liqPaints);
    const n0 = await page.evaluate(() => window.__books);
    for (let i = 0; i < 5; i++) sock.changed("book");
    // the five books have landed, all inside one second of page time
    await expect.poll(() => page.evaluate(() => window.__books)).toBe(n0 + 5);
    // five books inside a second: one paint now, at most one more when the second is up
    expect(await page.evaluate(() => window.EdTradeDeskMap.state().liqPaints)).toBeLessThanOrEqual(
      before + 1,
    );
    await page.clock.runFor(1000);
    expect(await page.evaluate(() => window.EdTradeDeskMap.state().liqPaints)).toBeLessThanOrEqual(
      before + 2,
    );
    const n1 = sock.subscribes.length;
    await page.clock.runFor(2500);
    expect(sock.subscribes.length).toBe(n1); // nothing sent, nothing asked again
    expect(await page.evaluate(() => window.__books)).toBe(n0 + 5);
    expect(errs).toEqual([]);
  });
});
