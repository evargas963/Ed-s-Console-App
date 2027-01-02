# The operator's decisions

Dated decisions of his that AGENTS.md does not state, and those it states as a rule, one each.

- 2026-10-02: An except that logs the error and carries on is not a patch (`check_end_to_end`).
- 2026-11-03: One running total passes `check_end_to_end`; 2026-11-05: so does the port setting.
- 2026-11-04: Tests read Schwab's captured answers themselves, independent of the code they check.
- 2026-11-08: A docstring is written only where it does work; ruff's `D1` is not counted.
- 2026-11-11: A literal that invents nothing (a word, '', an empty container) is not a fallback.
- 2026-11-19: Markdown's line length is Prettier's layout; markdownlint judges none.
- 2026-11-25: A test shows a send by its cause, never a stopwatch; 11-29: it prefers a public path.
- 2026-11-28: The agent's own branch whose pull request merged is deleted with no yes, once proved.
- 2026-11-24: A state is one served word on every screen (the Desk's strip, the Liquidity card).
- 2026-11-24: A sentence whose fact is not known is left out, never shown with "-" inside it.
- 2026-11-24: After a 5xx, wait 1 s doubled to 30 s, jittered; a good answer or the stop ends it.
- 2026-12-23: The same wait after a request that gets no answer (no network, no connection).
- 2026-11-25: The page holds no words of its own (its connection's words: `server.PAGE_WORDS`).
- 2026-11-25: Tests no Schwab value reaches are marked `no_schwab_value` and listed by name.
- 2026-11-27: Delete only what nothing reads and is kept elsewhere; never Schwab's data, his work.
- 2026-11-28: Chains are live: `/chains` each rotation in the options session, once after the close.
- 2026-11-28: No request held to Schwab's guidance; each limit is measured from its answers.
- 2026-11-28: Size, complexity and argument counts never gate; no working code reshaped to meet one.
- 2026-11-29: No field voids another (a bid beside quote time 0, a Greek beside volatility -999).
- 2026-11-29: A function over complexity 10 is judged, its verdict in `tools/census/decisions.json`.
- 2026-11-29: No person's review; the `review` job (`.github/workflows/review.yml`) reads every one.
- 2026-11-29: The production `.venv` holds only the pins; research packages live in their own venv.
- 2026-12-02: Every order book is kept whole, all day ("yes to the order book", message 515).
- 2026-12-02: A start reads its own look-back checkpoint and nothing else ("yes", message 521).
- 2026-12-02: Old look-back checkpoints go with the daily keep ("then yes", message 542).
- 2026-12-08, message 70: "we don't worry about the market times we do all work at any time of the
  day until this project is done." It replaces 2026-12-01's decision 1 (message 506, no restart in
  market hours): a merge deploys when it lands, with a notice and a clean stop, and no guard or hook
  reads the market's hours.
- 2026-12-01, message 506: "yes upgrade ... we always upgrade to the extent to what best serves the
  repo ... if there is no measurable improvement then we don't upgrade but we do when there is an
  improvement." A package moves when a measured improvement (a fix, speed, security) is shown,
  pinned with hashes, the pull request naming it; it replaces 2026-11-19's "authlib, httpx and
  schwab-py move only together".
- 2026-12-02: Our heartbeat never cuts Schwab's connection; a silent one ends by DEAD_SEC (message
  516).
- 2026-12-05, message 593: "the change for that day ... reset to 0 every day, and then just like a
  bank would it would show the last balance until a new balance appears." Every screen's change is
  the price row's one REGULAR_MARKET_CHANGE_PERCENT, Schwab's own; NET_CHANGE_PERCENT is served
  beside it (the header's Net, the gap before the open), each under Schwab's name.
- 2026-12-05, message 600: "we measure on our own, and that is the measurements we go by ... always
  measure and then use the max measurement for what we do"; "irrespective of what schwab messages
  say we use ALWAYS full precision." What Schwab sends, accepts or limits is settled by our own
  measurement of its answers, and the largest measured is used: the most decimals, the most data,
  the newest time. Schwab's documents and emails say where to start measuring, never a limit or a
  reason against a measurement. Of two sources of one value, the one with more digits is used. A
  request rate or limit so measured is still his to set (AGENTS.md).
- 2026-12-05, message 606: "the 5 sessions are correct that is a consideration based on the ssd
  size." The daily keep (`capture.SESSIONS_KEPT`) holds five sessions because the disk cannot hold
  every day; Schwab never sends a past `/chains` or `/quotes` answer again. It is revisited once the
  record holds each value once and the dead files under `Trading` are gone. Revisited 2027-01-02,
  next entry.
- 2027-01-02, every chain round is kept: "yes, we need to keep as much data as we can". The daily
  keep no longer removes Schwab's `/chains`, `/quotes` and `/expirationchain` answers
  (`stream_spine.KEPT_BY_TIME`). Measured on `ed.db` for 2026-12-24, 12-28, 12-29 and 12-30:
  `/chains` 1.15 to 1.31 GB a day and `/quotes` 1.18 to 1.36 GB, as stored, compressed.
- 2026-12-07, message 28: "yes we take the most precise data from Schwab but then on the screen only
  two decimal points." Every value keeps each digit Schwab sent; only its text rounds, in
  `numeric_contract._rounded`, from the decimal digits sent, a half away from zero (0.595 shows
  0.60, 465.325 shows 465.33).
- 2026-12-08, message 83: "Yes, industry way." A time is served as Schwab's one number (milliseconds
  since the epoch, Schwab's market data document) and every served value becomes its screen text on
  the page, in one module (the browser's `Intl` in Central Time, two decimals, a number formatted
  from its shortest digits so 0.595 still shows 0.60), as trading screens do; the program serves
  values, not their text. Each value moves there in its own pull request, its served text and
  register row deleted.
- 2026-12-13, the matrix's estimate: "i agree, lets go with that. we can adjust as we go along." The
  side of option volume is measured first and estimated last: the last trade against the quote, then
  the quote's sizes taken, then the price-move estimate for what is left, the share measured beside
  it.
- 2026-12-13, the matrix's grade: "okay, agreed." A living grade over every session on record, no
  back-test: Proving from the first day, Working or Failing by the exact sign test at 5%, one-sided.
- 2026-12-13, the matrix with the market closed: "i just need the ui to be honest at all times." A
  cell that had a value shows its last value, marked not live with its time and age; "-" is only for
  a value never received. A strike shows as listed: whole with no decimals, its fraction when it has
  one.
- 2026-12-24, the matrix's readings: "these numbers and data need to be calculated in real time.
  there can be no delay. fix all readings." and "open interest is fine to use but we need the volume
  for OI, for options, etc." The dealers' position is the morning's open interest moved by each
  contract's trades of the day, the side Schwab does not show estimated and marked est., and the
  matrix is sent again with each price.
- 2026-12-24, the report card's alarm: "Change the alarm". A line of the tweak list asks for action
  only when its average over at least 20 full days is outside its zone by more than chance, never
  for days in a row outside it. A day with a call missing stays in the record, marked partial, and
  is left out of the averages.
- 2026-12-27, the matrix page: "do we have a lot of competing or duplicate data on the page?", "why
  can't you put that thin band below the matrix", and of the picture of the page with each fact
  once, "this is better but where is the entry and exit?" Each fact has one place on the page: the
  strike touched first in the Lines column and the band, "without funds" in the heading, the READ's
  minute once under its lines, where a move stalls or speeds up on the Gamma effect cell's hover,
  the legend opened from a chip. Under the table a band shows one strike, the one the model's call
  names or the one a row's click picks; entry and exit are that call said as a setup (the strike
  touched first, the strike that proves it wrong, the odds), an estimate, never an order.
- 2026-12-27, the estimated option side: of his list of what is still not built, "estimated option
  side in the READ", his order "you finish the build out of what is left"; and 2026-12-26, of the
  contracts no trade gives a side, "we do not throw anything away. we hypothesize." The READ says,
  beside each side's contracts bought, sold and of no side, what the volume steps estimate of those
  with no side, apart and marked est.; the leans count that estimate at the share of its size the
  mornings' checks give it, nothing until they have (since 2026-12-30 no morning moves it:
  `calc.dealer_position.SIDE_TRUST`).
- 2026-12-27, each family graded: his question, "how do we know what is important to us and what is
  not, and how we should judge tthe road, which is see as the fields/features", and his order "you
  finish the build out of what is left" (the queue shown to him: grades by family, and the family a
  strike's Touch cell is without). Each family of the model is graded forward by the same calls with
  it against without it (`calc.matrix_report.family_day`), the record on the report card; a strike's
  Touch cell names the leveraged funds, with why, while its run is without them.
- 2026-12-28, the official close: guidelines v1.1, "Compare the recorded start with the verified
  official closing value for that underlying and session. Include the closing-auction result when it
  sets the official close. While verification is pending, retain the call. If verification fails,
  mark the outcome undetermined."; of his list of what is still not built, "by-close direction
  grading, which needs a verified official close", his order "you finish the build out of what is
  left". A session's official close is Schwab's CLOSE_PRICE sent after that session closed, with no
  session between, when it equals the session's last regular trade (REGULAR_MARKET_LAST_PRICE) kept
  with the session's mark (`calc.matrix_report.verified_close`). Schwab's Streamer guide: field 12
  Close Price is the "Previous day's closing price", "Closing prices are updated from the DB at 3:30
  AM ET"; field 29 Regular Market Last Price, "Only records regular trade". Measured on the record:
  SPY 2026-12-23, last regular trade 734.44 timed 16:00:00.257 ET, CLOSE_PRICE 734.44 sent 03:29:02
  ET the next morning; SPY 2026-12-24, an early close, 740.23 timed 13:00:00.323 ET and 740.23 sent
  03:36:20 ET. A call to the close is right when the price closed on the side it said, and a close
  at the call's own price is a tie, counted and never scored, as at 15 minutes; a call not verified
  is pending, and undetermined 30 days after its session; the call as said is never changed. The
  report card's lines and their order follow: each by-close call's record over the marked sessions
  has a line of its own after the session's three.
- 2026-12-30, the official close, corrected by the record: the rule of 2026-12-28 above checked
  Schwab's next-morning CLOSE_PRICE against the last regular trade held when the session was marked,
  two minutes after the bell, and that trade is not the session's final value. Measured on the
  record of 2026-12-28 and 2026-12-29: SPY 2026-12-28, REGULAR_MARKET_LAST_PRICE 738.64 timed
  16:00:00.494 ET, then 738.58 timed 16:10:00.000 ET (the closing print), CLOSE_PRICE 738.58
  received 03:29:01 ET the next morning;
  $SPX 2026-12-28, 7418.96 at the mark, CLOSE_PRICE 7418.97;
  $VIX, 15.45 at the mark of 2026-12-28
  with CLOSE_PRICE 15.43, and 15.51 at the mark of 2026-12-29 with CLOSE_PRICE 15.55. Four of the
  ten sessions marked on those two days could never be verified. Schwab's daily candle of each date
  (/pricehistory) closed at the CLOSE_PRICE sent after it: 738.58, 7418.97, 15.43, 15.55. So a
  session's official close is Schwab's CLOSE_PRICE sent after that session closed, with no session
  between, when it is the one close of the daily candles Schwab holds of the session's own date
  (`calc.matrix_report.verified_close`): guidelines v1.1, "Include the closing-auction result when
  it sets the official close." A mark keeps no last regular trade from here on. The three sessions
  of 2026-12-28 whose close no later mark kept (SPY, $SPX, $VIX) stay pending, then undetermined:
  the record is not rewritten.
- 2026-12-28, when the closing flows trade (model version 2026-12-28.1): guidelines v1.1, "Apply
  closing flows according to the estimated obligation still outstanding and its timing. Show when
  execution progress is unknown."; his order "you finish the build out of what is left" (the queue
  shown to him: the model gaps, the closing flows by their window first). In the model's run the
  leveraged funds' part of the drift is made in the session's last 30 minutes and moves no step
  before them (`calc.obligations.drift_parts`, `calc.read_model.simulate`); the dealers' hedging
  stays spread evenly over the time left. Every dollar that must trade moves the price at one rate,
  that of one order the size of all of it (docs/SOURCES.md zarinelli-2015 is fitted on single
  orders; the rule for two is ours), so with the two parts on one side the drift is what it was, the
  law of their net, and only its timing changes: AMZN's captured session keeps its push of +7.06
  cents and its 52.50% of up by the close, and its 15 minutes go from 50.48% to 50.45%. The page
  says when each part trades and that how much has already traded is not known. Named, not measured:
  the 30 minutes, the even rate of the hedging, and one rate for every dollar.
- 2026-12-30, the funds' trade still ahead (model version 2026-12-30.1): guidelines v1.1, "Apply
  closing flows according to the estimated obligation still outstanding and its timing." and "A move
  already reflected in spot cannot also enter as future drift." Found on the first session the
  report card graded to the close, 2026-12-29: QQQ's 15 calls of the last 15 minutes said down, 64%
  rising to 86%, and 1 was right, an error of 0.468 against 0.246 for the options' own odds of the
  same calls. The cause, on the record's call sheets: inside the session's last 30 minutes the model
  made the funds' whole trade again at every instant, in whatever time was left (57 seconds before
  the close a drift of $0.23 against a move left of $0.16). In the model the trade is made evenly
  over those 30 minutes, so inside them only the share of them still to run is still to make
  (`calc.obligations.funds_ahead`); the rest is made, stays in the order's size, which sets the rate
  (`calc.obligations.drift_parts`), and is in no drift still to come. The dollars the page says must
  trade by the close are not changed: they are the whole trade worked out from Schwab's fields, and
  how much has in fact traded is not known. Logic, no back-test: one session is no verdict on
  direction. Named, not measured: the even rate inside the 30 minutes.
- 2026-12-30, what is built goes to production and is audited there (operator, of the 1 ms Windows
  timer and of the stock tape's venue, both built and held for his yes since 2026-12-29: "yes, we
  need to merge everything you have. why did you wait for this, all tihs goes into production. i
  cannot babysit you. we put all in production then we audit to see if we were right or not"). The
  timer is asked of Windows at a start. The stock tape's venue: the "hitting the book" dollars, the
  trades reading of Agreement and the Pressure line count the trades made on the exchanges alone
  (Schwab's `LAST_MIC_ID`); the off-exchange trades at or through the quote are a line of their own
  beside them, marked "(est.)", with no vote in Agreement.
- 2026-12-30, a start inside the session shows today's chain, built under the order above and
  audited in production with the rest. Each ticker read CLOSE, priced on yesterday's open interest,
  until the sweep's first round reached it: 2.5 to 5.5 minutes after the 11:11 CT start. The sweep
  now takes each ticker's newest whole chain of the day from Schwab's answers as recorded, marked
  with the time it was fetched, then asks Schwab as before. This is one more read of the record by
  the live program at its start, beside the look-back's (AGENTS.md rule 6).
- 2026-12-30, three wordings of the screen, built under the order above and audited in production
  with the rest. (1) Levels that still stand on the last close's chain while the ticker's options
  trade (each morning's first round, and a start inside the session) say so beside their word
  (`push.verdict.ON_THE_LAST_CLOSE`), and the matrix's heading says "as of", no longer "chain as
  of", for the time beside it is the newest option value's and not the chain's: on 2026-12-29 at
  10:10 AM CT the heading read "CLOSE · chain as of 10:10 AM CT, 17s old" in the middle of the
  session. (2) The header's Net percent of a future is Schwab's FUTURE_CHANGE_PERCENT under its own
  name, read "-" before: Schwab sends a future no NET_CHANGE_PERCENT. (3) The report card, the
  option flow's words, how far the dealers' positions are trusted and the hedging column's hover say
  "this session" and "the session's" where they said "today", which was wrong from midnight until
  the next open. The table's headings "Today so far" and "Hedged today" are the picture's he agreed,
  and stand, as do the readings measured from the day's open ("richer today", "the minutes traded
  today").
- 2026-12-30, four changes of the forecast in one new model version (2026-12-30.2), built under his
  order of the day ("we put all in production then we audit to see if we were right or not") and
  audited there. (1) The puts open this morning within 1% of the price on the expiry that settles
  next are counted on no side (`calc.dealer_position.on_no_side`). The convention has the dealers
  short every put; of same-day S&P index options the published record (`docs/SOURCES.md` adams-2026)
  has customers short the ones near the price on average, so the market makers long, and long the
  ones far below it. One index on one exchange, so they are not turned over but counted at nothing,
  as a side right half the time is. Every other put, and every call, stays on the convention; the
  "Net gamma" columns are still the convention's own, as their headings say. (2) A morning's check
  of yesterday's option trades against the new open interest no longer moves how far a trade's side
  is trusted (`calc.dealer_position.SIDE_TRUST`): open interest does not say who bought, so the
  check tests the side and the convention together. The first morning's was 44%, under a coin, and
  lowered the trust in the measured sides without saying anything of them. The checks are still kept
  and shown on the report card as what they test, the measured and the estimated sides each alone.
  (3) The dollars the page says must trade by the close hold, inside the session's last 30 minutes,
  only what is still to make of the leveraged funds' trade (`calc.obligations.funds_still_due`), as
  the forecast has since 2026-12-30.1: this replaces that entry's last sentence on the page's
  dollars. (4) What the market trades for a move of $SPX is the future /ES's dollars, its contracts
  at Schwab's own multiplier, in place of SPY's (his decision of 2026-12-24): the index's dealers
  hedge in the future, which trades several times SPY's dollars (2026-12-28 and 12-29: $217B and
  $244B in the regular hours). With no multiplier held, not known. The gamma regime's card says
  which expiries its word and its × are of: the word every open expiry, the × the expiry shown, so
  the two can point apart. Logic, no back-test; graded forward as a version of its own.
- 2026-12-28, the order flow's push in the model (model version 2026-12-28.2): guidelines v1.1,
  "Bayes updates the live estimates of movement size and directional pressure. Monte Carlo projects
  paths through the time remaining, with price impact, gamma, and scheduled flows acting where and
  when they apply."; his order "you finish the build out of what is left". The stock's order flow's
  push over the near window (`calc.quote_flow.flow_push`: the flow still to come, never the move
  already in the price) is the model's own, made in the near window's steps
  (`calc.obligations.read`), and the order flow is a family of the run: its points are the model
  less the same draws without the push (`calc.obligations.family_points`), said on the hovers and
  the Pressure line, kept with each call and graded forward with it against without it, the
  direction to the close called inside the last 15 minutes too (`calc.matrix_report.family_days`).
  It takes the place of the run made beside the model, of that run's fields and of its report lines,
  which said the same difference from the other side; the calls recorded before keep theirs. While
  no push is known the model runs without one and the order flow is no family of the run, never a 0.
  The push's word on the screen is "est.", no longer "experimental". Named, not measured: the prior
  that a flow does not repeat (variance 1 / 2,340, 180 pairs), the response read at its measure, and
  the push spread evenly over the window.
- 2026-12-28, the order flow's words outside a regular session: read on the live page at 04:41 CT,
  before the open, the trust sentence said "order flow, not in this forecast: no time of a regular
  session is ahead for the flow to push the price over", with the session 3 hours 49 minutes ahead.
  The reason is the near window's: outside a regular session there is none. It now says "the regular
  session is closed, so there is no time of it for the flow to push the price over", as the near
  odds' own reason does.
- 2026-12-28, the hold counts are the levels loop's (measured on the live program, py-spy, 06:04
  CT): the first matrix frame of a ticker after a start took 13.8 s (QQQ; IWM 7.9 s, the SPX index
  8.5 s, the VIX index 6.4 s), and a second view 1.6 to 1.9 s. Of the 13.8 s, 9 s was the count of
  the ticker's level hold rates over every bar held, made inside the page's own request the first
  time any page asked (`state.price_level_store.materialize_hold_counts`); the frame's clock was set
  before the count, so its book read "-10s old". His words (2026-12-24): "these numbers and data
  need to be calculated in real time. there can be no delay." The count is now made by the levels
  loop on its own thread, at a start and after each session's close; a page reads the counts held
  and, until they are made, says they are not counted yet.
- 2026-12-28, the into-the-close line's limits (model version 2026-12-28.3): guidelines v1.1, "Limit
  short-gamma momentum to supported instruments and times", and his word of 2026-12-25 that the line
  is the call for the last half hour as the paper measured it. The paper (Baltussen and others 2021,
  read in full 2026-12-28) measured index futures, 17 of them stock indexes, and "focuses on
  indices" where others study single stocks; its net gamma exposure is of S&P 500 index options, and
  its table 7 (S&P 500 futures, 1996 to 2020) has the day's return to 30 minutes before the close
  predict the last 30 minutes on days of negative gamma (slope 6.63, t 4.78, R-squared 3.58%) and
  not on the others (0.82, t 1.03). So the line makes its call for a ticker that follows a stock
  index alone (SPY, $SPX, QQQ, IWM: `instrument_identity.INDEX_FUTURE_OF`); for any other it says
  its three readings and that no call is made. The stretch it is about, and the call the report card
  grades, is the session's last 30 minutes (02:30 PM CT on a full day), where it was the last hour:
  the graded call is the one said 30 minutes before the close, against the official close. The
  model's version changes with the call's rule, so no session's grade mixes the two.
- 2026-12-29, the finish checklist's rules are carried by the one hook and checked at four points of
  every change (the operator: "why can't you have one hook that says these are the rules i follow
  from the checklist?"; "and that you must check each and everyone before you code, after you code,
  after you merge and push and put into production?"). `tools/wiring_rules.py` puts them in front of
  the agent on every message, with the five rules: checked one by one before coding, after coding,
  after the push and the merge, and after the deploy, each check written in its checklist item with
  the evidence. A rule a machine can check is refused at the action: a test run while the program is
  starting (`tools/operator_law_guard.py`; the agent ran one beside the start of 2026-12-29 14:11
  CT).
- 2026-12-29, the report card's two lines that never filled (the operator: "they need to be built
  and wired. include anything that is built but not wired as well."). The tweak list's Dealer
  position line said its estimate was not built; it is, and each morning checks it against Schwab's
  next open interest, so the line reads that check, the share of strikes matched, in the zone agreed
  for it (60% and up). The Direction tile's count was always a dash; it now counts the calls by the
  close the verified official close has settled, right of settled, a pending call in no count, and
  how they stand stays on its hover.
- 2026-12-28, the Liquidity card's title is the program's (`push.book` `book_title`): AGENTS.md rule
  4, the page draws and computes nothing. Pull request 1867 had the page pick the title from the
  book's state, so a stock whose book had not yet arrived read "SPY" where it is "SPY shares" (found
  by the /simplify review the same night). The program says a stock's shares and a future's or an
  index's ticker alone, by the instrument (`instrument_identity.is_future`, `is_index`), whatever
  book is held.
- 2026-12-29, the page draws what the forecast already serves (the operator: "they need to be built
  and wired. include anything that is built but not wired as well."). Two values the program served
  and no page drew: the order flow's points, a fourth bar in the strike band's families beside the
  dealers', the realized volatility's and the funds'; and the options' own odds of the close, a mark
  on the Direction card's bar and the words under it (`lean_priced_said`), so the model's odds are
  read beside the baseline they are judged against (guidelines v1.1, premise 7: "the comparable
  options-implied baseline"). No odds change; the forecast's version stays.
- 2026-12-29, the lean's odds to the close are graded beside the options' own (the operator: "they
  need to be built and wired. include anything that is built but not wired as well"; guidelines
  v1.1, premise 8: "Compare model and baseline on identical eligible calls."). The options' own odds
  of the direction to the close were served and recorded with every call and read by no grade. A
  session's mark now keeps the lean with the odds it said and the options' own of the same call
  (`CloseWay.lean_up`, `lean_priced_up`), and the lean's record line of the report card says the
  squared error of each over the same calls once an official close is verified
  (`calc.matrix_report.lean_errors`); a mark made before this keeps no odds and grades none, and the
  line then says how many of its graded calls kept theirs. The Direction card's hover says the
  options' own odds at 15 minutes and at the close beside the model's (`lean_finer_said`). No odds
  change; the forecast's version stays. The four calculators nothing called are deleted
  (`calc.level_read.read_of`, `calc.matrix_report.lean_way`, `into_way`, `close_way`): their tests
  read the product's own path (`calc.matrix_report.marked`).
- 2026-12-29, an unknown dealers' part no longer withholds the model (model version 2026-12-29.4;
  the operator: "i think that the matrix is wildly off because you are not using all the field you
  have not figured out the proper weightinig system and i'm also thinking the same thing about the
  bayes and mc number as well", and guidelines v1.1, accepted by him 2026-12-26: "A missing
  component limits only the results that require it. Keep the known subtotal, the name of the
  missing component, the available baseline, and any conditional forecast with its assumptions
  visible."). This replaces the rule that withheld every model number while the drift of the
  dealers' hedging or the amplifier at the price was not known. Measured on the day's record
  (`matrix_calls`, read 2026-12-29 through 1:35 PM CT): $VIX had 35 recorded calls and the model was
  withheld in all 35, each with "lean_reason: the stock's usual day volume or its expected move for
  the day is not known", beside the options' own odds, so none of its calls could be graded; SPY had
  945 calls, QQQ 3,821, IWM 313 and $SPX 544, the model withheld in 0 of them. While the drift or
  the amplifier at the price is not known (no traded dollars, or the gamma there not priced) the
  model now runs without the dealers (`calc.obligations._dealers_out`): the smile's own knots with
  no amplifier, no hedging drift, the variance's Bayes level read against that smile, the order
  flow's push over the near window when one is known, and the leveraged funds' trade late when it is
  a part known. It says so: the heading reads "forecast without the dealers' positions", the trust
  words say the dealer positions are not in this forecast and why (`Read.dealers_out_reason`: the
  drift's own reason, or "the amplifier at the price is not known"), and the families it is run
  again without are today's realized variance and, with a push, the order flow alone. A strike's
  odds of a hold stay withheld on such a run, with that reason: a hold is the dealers' at the
  strike. An amplifier at the price of ×10 or more still withholds the model, and one with no bound
  (the dealers add at least all the market absorbs there) withholds it with the ×10 case ("the
  amplifier at the price is ×10 or more, or has no bound"): a run without the dealers would say the
  opposite of what is known of them. No price and no smile withhold it as before. Such a call is
  graded with every call and, apart, with the calls made with a part out.
- 2026-12-29, options priced on another price give no forecast of this one (model version
  2026-12-29.5; guidelines v1.1, accepted by the operator 2026-12-26, premise 7: "Show the best
  supported call, its input coverage, and the comparable options-implied baseline where defined.";
  CLAUDE.md: "a wrong number that looks right is worse than a '-'"). The builder's correction of its
  own change of the same day, not a new decision of the operator's: the entry above gave the VIX
  index a forecast, and its options are priced on its future, not on the index the matrix shows.
  Measured on the day's recorded /chains answers: put-call parity places the options' own price 0.37
  to 0.94 of their expected move above the index (three expiries), and 0.00 to 0.09 of it from the
  price for SPY, QQQ, IWM and the S&P 500 index while their options traded. Where it is more than
  0.25 (`calc.expected_move.ELSEWHERE_MOVES`, provisional) the model and the options' own odds are
  not run and say why, with both prices; the expected move, the levels and every reading that is not
  the model's stand. A forecast of an index from options on its future needs how the two move
  together, which is not built.
- 2026-12-29, a matrix said on a chain that is not live is no call (model version 2026-12-29.3; the
  operator: "this the heart of the matrix", and guidelines v1.1, accepted by him 2026-12-26:
  "Compare model and baseline on identical eligible calls."). The record graded forecasts the matrix
  made on the last close's chain; the page shows such a matrix as before, with the verdict in its
  heading, and the record no longer counts it a forecast (`push/report_card.py`). With it, a /chains
  answer Schwab itself marks delayed or cut short is refused, never priced as a live, whole chain
  (`feed/chain_sweep.py`). Eligibility changed, so the report card grades the version apart (pull
  request 1882).
- 2026-12-29, each minute carries its time of day's usual share of the variance (model version
  2026-12-29.2; the operator: "i think that the matrix is wildly off ... i'm also thinking the same
  thing about the bayes and mc number as well"). A past minute's squared return was judged against
  the Horizon's variance divided evenly by its minutes, and each step of a path carried an even
  share; a session does not trade so. Schwab's recorded 1-minute bars, 35 and 36 whole sessions
  (2026-11-04 to 12-28) each of SPY, QQQ, IWM and $SPX: the first 30 minutes make 21.5 to 24.0% of a
  session's variance (an even share is 7.7%). Seen on the live page, IWM, 09:46 CT: "REALIZED VOL
  1.6× priced" on an ordinary morning, the model's touch odds at 268 at 41% against the options' own
  25%. The model now reads each minute against its quarter hour's usual share over the newest 20
  closed sessions as long as today's (`calc.obligations.usual_variance_shares`, `variance_clock`),
  and each step of a path carries the share its time of day makes; the total variance to the close
  is unchanged. A control on sessions the measure never saw read a level of 1.00 to 1.10 where the
  even split read 1.51 to 1.80 (pull request 1879).
- 2026-12-29, a strike's trade that cannot be priced no longer withholds the model (model version
  2026-12-29.1; the operator: "they need to be built and wired", and guidelines v1.1, accepted by
  him 2026-12-26: "A missing component limits only the results that require it. Keep the known
  subtotal, the name of the missing component, the available baseline, and any conditional forecast
  with its assumptions visible."). This replaces the rule of 2026-12-26 that withheld every model
  number while one strike's trade by the close was not priced: on 2026-12-28 that left $SPX with no
  model forecast on all 26 of its calls, for 6 to 9 strike trades, beside a known subtotal (the
  day's record, `matrix_calls`). The model now runs on the priced strikes' hedging, as it already
  ran without the leveraged funds, and says what it is without ("without 7 of 250 strike trades");
  such a call is graded with every call and, apart, with the calls made with a part out. A strike's
  Hold score, a share of the whole push, stays withheld. How far the strikes out would move the odds
  is not known and not said. The group graded apart is stored as `part_out_near`; the 2026-12-28
  mark keeps its own under the name it was stored with, `no_funds_near`, unchanged in the record. No
  card line reads it: the report card grades only the marks of the current model version and counts
  that day among the days of an earlier version (`push/report_card.py` `report_card`), as after
  every change of version.
- 2026-12-28, the rate when the unwind and the decay trade against each other (model version
  2026-12-28.5): a fault of version 2026-12-28.4, found by the code review of the same night and in
  production from 9:24 PM CT, the market closed, until this version. The unwind is made on its own
  times and the later expiries' decay evenly, so the two against each other are not one order of
  their net, yet the rate was the square-root law of the net alone: an unwind of +$1,209M against a
  decay of -$1,200M (INDUCED) pushed the price -14.35 basis points at nine tenths of the time for a
  drift of +0.48 by the close. The order's size is now everything that trades, the dollars that
  trade against each other included (`calc.obligations.hedging_offset`, as `drift_parts` already
  took the dealers' against the funds'; docs/SOURCES.md zarinelli-2015): the same case pushes -0.88
  basis points. On one side nothing changes, to the digit: SPY's and AMZN's captured sessions are
  unchanged. And a contract whose formula delta is within a billionth of where it ends
  (`AT_ITS_END`) is at its end and trades evenly: the share of a way that small was a ratio of two
  roundings.
- 2026-12-28, when the dealers' unwind trades (model version 2026-12-28.4): guidelines v1.1, "Apply
  closing flows according to the estimated obligation still outstanding and its timing. Show when
  execution progress is unknown."; his order "you finish the build out of what is left" (the queue
  shown to him names the dealers' expiry unwind timed by each strike's delta convergence). In the
  model's run the unwind of the expiries that settle at the close is made as each contract's delta
  runs to where it ends, the price standing still (`calc.obligations.unwind_by_time`: the
  Black-Scholes-Merton delta on Schwab's volatility, rate and dividend yield as sent, at 13 times of
  the Horizon; docs/SOURCES.md golez-jackwerth-2012 for the rebalancing of the hedges' time decay);
  the later expiries' decay stays even and the funds' trade in the last 30 minutes. The dollars and
  the drift by the close are what they were; only when the unwind's part is made changes. Measured
  first, the most the timing can do: all the hedging made in the last 5% of the time moves SPY's
  touch odds by up to 2.1 points. Measured as built, on SPY's captured same-day session (2026-11-12,
  5 h 28 min left; the unwind 60% of the hedging's dollars, a third of it traded in the last tenth
  of the time): up by the close 61.45% to 61.53%, up in the next 15 minutes 52.00% to 51.90%, and of
  the strikes the page shows a touch's odds by at most 0.48 of a point; AMZN's session, with nothing
  settling, is unchanged to the digit, its words too: the words beside the push name the unwind only
  while one is timed. Named, not measured: the price standing still, the hedge kept at each instant,
  one rate for every dollar.
- 2026-12-28, the stock book of one venue (found on the live page and in the record). Schwab sends
  the Nasdaq-listed tickers the Nasdaq book and no NYSE book: over every stock book the record holds
  of the regular sessions of 2026-12-23 and 12-24, QQQ, NVDA, META and TSLA have `NASDAQ_BOOK`
  alone, SPY and IWM (NYSE Arca) both (`tests/fixtures/real_qqq_nasdaq_book_2026_12_24.json`). The
  matrix's book reading asked for both venues and so said "not known" for a Nasdaq-listed ticker all
  day, QQQ among them. It now reads the books held, as the Order Flow page's composite does
  (`calc.order_flow.book_readout`), and names one venue's alone beside its dollars ("Nasdaq book
  alone"). His words of 2026-12-26 stand: with no book or a side with no level the reading is not
  known, never even. Schwab's documents do not say which book a ticker gets: the rule is the
  record's.
- 2026-12-28, the matrix's frame is one pass (measured on the live program, py-spy with `--gil`,
  07:15 CT, four pages connected): Python's one interpreter lock was held 91% of the time, 29% of it
  by the matrix's build, 23% by the levels' reprice, 17% by the stream's intake and 14% by the chain
  sweep, and the matrix changed every 3.3 s at the median. His words (2026-12-24): "these numbers
  and data need to be calculated in real time. there can be no delay." A frame made the model's runs
  one after another (four to six) and read every strike's odds from each run's paths one strike at a
  time. The runs are now stepped together and every strike is read in one pass of the paths
  (`calc.read_model.simulate`, `calc.read_model.Paths.touched_each`; docs/SOURCES.md
  numpy-vectorization); every number is the same to the last digit, and the recorded fixtures are
  unchanged. Measured on SPY's two-day capture: one frame alone 0.32 s before and 0.25 s after,
  beside two busy threads 1.38 s and 0.70 s. Ruled out with numbers: that each small array step
  loses the lock (beside one busy thread the runs took 2.4 times their time alone, plain Python of
  the same length 3.4 times); handing a whole reprice to another process (8.0 MB out and 4.8 MB
  back: 0.32 s of the lock against 1.05 s saved). Left: the levels' reprice, 1.3 to 1.45 s for SPY
  against the 1 s it is asked at, is the larger share.

## Recommendations, his to decide

- 2026-12-28, quote quality in the smile (guidelines v1.1, "Quote quality limits precision."):
  measured, and no weight built. On the captured sessions the panel fixtures replay, half the
  out-of-the-money quote's spread is 0.4% of the volatility at the median and 1.0% at most over
  SPY's 15 strikes within 1% of the price (0.2% and 0.3% on its second expiry), and 1.5% to 1.6% on
  AMZN's 2; the slope rule dropped none of those strikes. That is under the simulation's own error
  on an odds (at most 0.8 points), so weighting strikes by their spread would move no odds shown.
  Recommended: leave it; a strike with no bid stays out as before (Cboe's rule).
- 2026-12-28, vanna and a change of implied volatility (guidelines v1.1, "A move already reflected
  in spot cannot also enter as future drift."): a change of implied volatility that has happened was
  hedged as it happened, so that trade is in the price; what is still to trade would need a forecast
  of the next change, which Schwab does not send and no source here gives. Recommended: no vanna
  term in the drift (the page keeps saying it is left out); whether the page should show the hedging
  the day's change already caused is his.
- 2026-12-28, stock book depth at each strike (the notes' "Later" list): measured, not built.
  Schwab's book holds no depth at a strike away from the price: SPY, 2026-12-24, 10:30 to 10:40 ET,
  572 books a venue: the NYSE book's dollars all rest within $0.50 of the best quote; of the Nasdaq
  book's, 14% to 17% rest within $1 and the rest are orders up to $40 away; QQQ's one book, 99%
  within $0.50. Leaving the far orders out changes the book reading's side on 2% of SPY's books, 1%
  of IWM's and 1% of QQQ's (within $1, three hours of 12-24), so the reading stands as it is. What
  rests at a strike is read when the price is there (the refill on every READ line). Recommended: no
  per-strike depth column.
- 2026-12-28, the near window's picker (the notes' "Later" list: a pill of 1, 3, 5, 15, 30, 60
  minutes or the day, setting the near odds' minutes; fixed at 15 since): not built. Each window is
  a forecast of its own, with its own record and grade (guidelines v1.1: a change to the forecast
  calculation starts a new forecast version). The 15-minute call has no graded session yet, and the
  calculators, the push and the report card read one window (`calc.obligations.NEAR_MINUTES`: 57
  uses, 35 of them the report card's). Recommended: keep 15 minutes until its record has been
  graded; a picker then, each window recorded and graded on its own.
- The GitHub sign-in's token scope: the narrowest that lets the agent push branches and open pull
  requests (his account setting).
