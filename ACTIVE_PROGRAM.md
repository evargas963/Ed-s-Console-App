# ACTIVE_PROGRAM.md — the current work, in order

The one record of open work: what is in flight, next, queued, waiting on the operator's decision or
still being designed. Each item serves the goal in `AGENTS.md`: Schwab's data on screen, live, one
producer per value, every record kept. The design every item is built to is `docs/DATA_FLOW.md`;
where code lives is `docs/ARCHITECTURE.md`. An item leaves this file in the pull request that
finishes it (git keeps its history). An ID other files cite stays here while its work is open; an
item that absorbed another lists the old ID as "also".

Each item is one line: `- ID (STATE): what is left, and its next action.`

## In progress

- SIZE (IN PROGRESS): the repository cut to what serves the app, as we go (operator 2026-11-19:
  "this is a ridiculous number of lines"). Measured 2026-11-19: tests 46,676 lines in 249 files,
  program 19,725 (Python), page 14,414, check tools 7,077, test data 71 MB in 114 files. Tests
  first: mutation testing (`.github/workflows/mutation.yml`, mutmut, `calc/` first, then all the
  Python) and the per-test coverage CI records (`--cov-context=test`) show each test's worth; a test
  that catches no mistake another test misses and covers no line of its own is deleted, and a weak
  one is strengthened. Then each capture in `tests/fixtures/` kept only while a test reads it, and
  the check tools under STANDARD-CHECKS. `tools/check_locks.py` reports every part's size on every
  pull request.
- ONE-DB (IN PROGRESS): one database, `data/ed.db` (`db_authority.canonical_db_path`), every column
  tied to its writer, reader and Schwab field. Left: `stream_feed_status`'s `schwab_socket_open` and
  `schwab_last_frame_ts` (the same in every service's row of a round); the chain rows stored as
  plain text and the codec's plain-text branch. Schwab's `/expirationchain` answer, the one
  market-data answer that was not recorded, is since 2026-12-06 (`rest_expirations_raw`,
  `feed.chain_sweep.expirations_answer_message`). Measured 2026-12-06, the whole file, for one thing
  stored more than once: none among the stream's rows (1,232,116 of the newest read, no second
  copy), none between the archive and the live tables, none of a /quotes or /chains answer while the
  market is closed, and production's 20 tables and 101 columns were the code's. Stored more than
  once, each judged that day and kept as the record: Schwab's /chains answer, byte for byte in
  `rest_chains_raw.chains` and `complete_chain_captures.chains` (43 MB, the round's journal beside
  the capture kept for good; the five-session keep bounds it); /pricehistory's candles (9,241,103
  stored in nine series, 20,905 different, about 2.1 GB, bounded by the same keep: each answer
  replaces its series whole, `server._write_price_history`, so each is recorded whole); /markets
  (16,617 rows hold 164 different answers, 18.5 MB, read at a start in 0.18 s: a date is asked again
  each day because its session can change). The writer has never refused a row or spilled (0 rows in
  `stream_write_failures`, none in the kept logs), so its settings stand. The schema is changed by
  numbered changes the Recorder runs at a start (`stream_spine.SCHEMA_CHANGES`, the file's
  `user_version`); change 1 drops the two indexes in production's file that no code creates
  (`idx_complete_chain_captures_latest`, on the primary key's own columns, and `idx_snr_sym_ts`; 1.3
  MB). Next (operator 2026-12-06, "all field names throughout the repo including db, test, code,
  etc. etc. must all tie together"): one name per meaning in the database, as numbered changes,
  every reader in the same change. Every step that deletes data is planned to the operator and run
  by him.
- FIELD-DICT (IN PROGRESS): one data dictionary the whole repository ties to (operator 2026-12-06:
  "this is our chance for a complete canonical derived and schwab fields list. the entire repo need
  to tick and tie with these fields"; BCBS 239 Principle 2): every name stored, read or served is a
  field on `docs/schwab_fields.csv` or a value of `docs/derived_register.md`, with one producer.
  Measured 2026-12-06 (ed.db's Friday 12-04 and every price history and /markets row): 234 Schwab
  names stored, every one on the list; 148 of them named nowhere in the program (kept as the
  record). The database's 101 columns are each tied to what they hold, their source and their writer
  (`docs/stored_columns.csv`, held by `tests/test_stored_columns_v1.py`: a name alone ties nothing,
  each column names its exact Schwab field or its own maker). Done 2026-12-06 (messages 23, 24):
  every name of one meaning registered (`docs/derived_fields.csv`, 5 -> 493 rows); total_gamma_moves
  (schema change 2) and the five streamed tables with their bus messages (change 3: `key`,
  `content`, `timestamp`, Schwab's own) named end to end; named neither way, stored 104 -> 75,
  served 1,141 -> 463, records' fields in neither dictionary 1,005 -> 1,000
  (`tests/test_field_names_v1.py`, each count only falls); the tests and their captured fixtures
  carry the same names, each fixture proven unchanged but for the labels; the bus reads Schwab's
  time only off typed records (a stream item, a LEVELONE version), second readers 45 -> 41. Schwab's
  REST answers' tables and messages (change 4: each answer under its endpoint's name, `chains`,
  `quotes`, `expirationchain`, `pricehistory`, `market_hours`; its HTTP status `status_code`; the
  ticker, series and date asked `ticker`, `history_series`, `market_date`), each message a typed
  record: stored named neither way 75 -> 48, served 463 -> 459, records' fields 1,000 -> 990 (a
  field its table keeps as a listed column is held), second readers 41 -> 38. The stream's own
  records (change 5): the watchlist (`handled_ts`, `ticker`, `outcome`, `watchlist`, `status_code`,
  `quotes`, a typed record), Schwab's answers to subscriptions (`ts_recv`, `code`, `msg`; the
  answer's fields added to Schwab's field list from the streamer guide) and the feeds' status
  (`checked_ts`, `feed_service`, `schwab_socket_open`, `symbols_held`): stored named neither way 48
  -> 36, records' fields 990 -> 988. Left there: a subscription's `service` and `command` are read
  from our request, not Schwab's answer, until the one-reader judge tells Schwab's `command` from
  the hooks' `tool_input["command"]`. The Recorder's own tables (change 6): the archive
  (`archived_table`, `first_ts_recv`, `last_ts_recv`, `row_count`, `column_names`, `archive_block`),
  the refused writes (`refused_ts`, `refused_topic`, `refused_message`, `write_error`, the record
  `KeptFailure` under the same names), the posted levels' `posted_snapshot`, the look-back
  checkpoints (`cut_ts`, `cut_et_date`, `previous_cut_ts`, `look_back_changes`) and the spill
  write-back (`spill_file`; `written_back` counted once, by `CaptureWriter._write_back`): stored
  named neither way 36 -> 18, served 459 -> 458, records' fields 988 -> 981. The served names of
  several meanings (#1696, #1697 and the change after them): served named neither way, on the
  judge's count that reads a Schwab-only field against the register, 285 -> 25; then a heatmap
  cell's `strike_volume`, a story's `news_source`, the tape's quote in force (`bid_in_force` and its
  kin) and the coverage chip's `streamable` and `streaming`, 25 -> 17; the writer's `messages_held`,
  the heartbeat's `status_ts` and `held_symbols`, 17 -> 14. The records' half (2026-12-07,
  `docs/record_fields.csv`): a field a record takes from the record it is built on is one element,
  and the fields the program keeps in memory (the terrain snapshot, its walls, flip, max pain and
  read, the liquidity summary, a bus message's `src`, the Desk's `item_source`) are listed with
  their sources: records' fields in no dictionary 981 -> 611. The chain ladder's and heatmap's row
  flag is `at_spot`, leaving `spot` the price alone. Then the per-strike exposure book (its count
  `contract_count`), the published levels (their price once, in `priced_at`), the Schwab-named
  fields of the book and the prints, the token file's inspection (`usable_sign_in`) and a book's
  readout (`level_counts`): 611 -> 507. Then the liquidity and terrain records: each level's range
  under its level id (`orb_high`, `overnight_low`), the hold counts' and rates' own names, the ATR's
  and the pin's as served, and a sum's left-out contracts (`left_out_count`): 507 -> 403. Then the
  options book, a market date's /markets fields under Schwab's names (`date`, `isOpen`) and its
  windows under their own (`regular_hours`), the open-gap record's counts and Wilson interval, and a
  bar's change: 403 -> 354. Then the Recorder's own records (a subscription's `item_counter`, a
  written row's `table_name` and `bound_values`, the keep's `rows_removed`), the news story's
  `news_source`, the watchlist answer's `outcome`, the server-error waits and the database
  inventory: 354 -> 254. Then the bar message's copies of CHART_EQUITY's fields went (a bar is
  Schwab's item, read once under Schwab's names), and a bar held in memory took names of its own
  (`bar_start_ts`, `bar_open`, ...): 254 -> 229. Then a chain contract's fields took Schwab's names
  where one field of Schwab's is the source (`putCall`, `strikePrice`, `openInterest`, ...) and
  registered names where the value is the newest of the stream's, /quotes' and /chains'
  (`contract_bid`, `contract_gamma`, ...); the sweep stores the stream's quote under
  `streamed_quote`, and a chain stored before is read by the names it was written with: 229 -> 178.
  Then a print on the tape took the names of the stream fields it holds (`LAST_PRICE`, `BID_PRICE`,
  `TOTAL_VOLUME`, ...) and `ts_recv` for our receive time: 178 -> 163. Then the chain sweep's chain
  and its close capture, as swept, as the Recorder takes it and as stored, named their fields by
  what each holds (`chain_began_ts`, `chain_spot`, `contracts_by_expiry`, `capture_contracts`, ...)
  and an expiry's `underlyingPrice` by Schwab's: 163 -> 132. Then a stream request took Schwab's
  Streamer names (`service`, `command`, `keys`), a charm term the chain's (`strikePrice`,
  `openInterest`) and names of its own (`is_call`, `charm_exposure`), an asked expiry and the
  projected gamma surface theirs: 132 -> 107. Then the posted price levels as the Recorder keeps
  them took registered names, a level's price `session_level_price` and its profile's bar count
  `bars_read`, a snapshot kept before read by the names it was written with: 107 -> 83. Then a book
  message took Schwab's `BIDS` and `ASKS`, and the order flow's inputs, canonical book and readout
  card names of their own (`newest_book`, `tape_prints`, `valid_bid_levels`, `venues_disagree`): 83
  -> 69. Then a record built on a record was counted (the test had counted only a class built
  straight on TypedDict, NamedTuple or a dataclass, leaving 17 fields of six such records out), each
  of the 17 and the book's measure rows named, and an expiry's own per-strike rows took
  `strike_rows_by_expiry`: 69 -> 66. Then the Confluence matrix's records were named in the
  dictionary alone, no file of the matrix changed: a strike's readings by the names their producers'
  values carry (`oi`, `dex`, `net_gex`, `gamma_here`, ...) and names of their own (`oi_legs`,
  `pc_vol`, `visits_why`, `look`, ...), the look-back's, the Composite's (the column the pressure
  near the price has since replaced, matrix decision 66), a family's vote and a chart marker's: 66
  -> 27. Then the fields spelled as a Schwab field or held under a registered name of another
  meaning took names of one meaning, the matrix's files among them (AGENTS.md rule 21): that
  Composite's `gamma_here`, a strike's `strike_volume` and `look_volume_legs`, a contract's
  look-back `volume_ends`, `iv_ends` and `window_totals`, a marker's `key_level_price`, the levels'
  `computed_spot`, `exposure_books`, `sent_chain` and `contracts_by_symbol`; the level crosses'
  fields of ours were named and the stored half's placeholder sources replaced by their producers:
  27 -> 7, the database's columns named neither way 18 -> 7. Then the served names: a chain leg's
  `delta` and `gamma` (the newest Schwab timed of three sources) took the record's `contract_delta`
  and `contract_gamma`, and the matrix's (AGENTS.md rule 21) names of one meaning: a key level's
  `key_level_price`, a card's `value_text`, the headline's `composite_headline` (since
  `kind_of_move`) and `move_note`, a look-back choice's `choice_key`, the look-back's shaded
  `look_volume`: 13 -> 5. The levels ladder's rows (a session level, a carried level, a 0DTE level)
  took `key_level_price` and the cross queue's item the crossed level's `level_value`, read by the
  liquidity map and the trade desk: 5 -> 1. Then every expiry, served, asked and keyed, became
  Schwab's `expirationDate` as sent (an instant, "2026-11-20T21:00:00.000+00:00"), its text
  `expirationDate_text` the instant's ET day by `time_et.expiration_text`; our `expiry`, the instant
  cut to its first ten characters (its UTC day), went (operator, message 102); the stored columns
  keep the day the sweep asked for. Next: /api/health's `status`, the health-check format's own
  name, which the operator decides; and the 2 stored columns, after the operator's decisions:
  `level_crosses`' `ts_utc`, Schwab's trade time under a name of ours, and
  `complete_chain_captures.spot`, renamed in the table or kept. The crosses' `spot_at_cross` is
  Schwab's `LAST_PRICE` by its own name (operator, message 60; the Recorder's schema change 7).
  `zone_before`/ `zone_after` are retired (operator, message 58): the 14,312 crosses recorded with a
  zone, 2026-05-26 to 2026-09-25, keep it as history; so is `timeframe` (message 59), "1m" on the
  73,993 crosses recorded before and kept, though a cross is found at each streamed quote. A cross
  written since leaves the three empty, and the register names them retired. So is `ts_et` (messages
  62 to 64), the trade time again as Eastern text: the Recorder's schema change 8 drops its NOT
  NULL, every row kept, and a cross written since leaves it empty. Left: one name per meaning in the
  database, which that dictionary counts (names with several meanings: `ts`, `ts_utc`, `body`,
  `spot`); `stream_feed_status.schwab_last_frame_ts`, our clock under Schwab's name. The served half
  is `docs/served_fields.csv`: each of the 1,141 fields of the 115 typed records the program serves
  (read from the producers of `server.PAGE_PANELS`, the price row, the beat and the news line, all
  sent to the page, and from /api/health and /api/build, which the launcher, the command guards and
  a deploy read and no page script does), held both ways by `tests/test_served_fields_v1.py`.
  Traced: the price row, the news line, the status beat, the two HTTP answers, the Chain view's 99
  fields, the Book panel's 62, the Liquidity card's 54, the option tape's 32 and its panel's 7, a
  contract's flow block (23), Options Level II's 71, the book heatmap's 27, the levels panel's 89,
  the terrain panel's 160, the per-strike panels' 93, the gamma heatmap's 75, the liquidity panel's
  38, the Trade Desk queue's 35, the chart bars' 11, a contract's stream status (9), the
  Experimental tab's 33 and the Confluence matrix's 122 (all 1,141 fields: none reads `untraced`,
  and one served with no source fails; the row's 16 Schwab fields, the Chain view's thirty-one, the
  Book panel's eleven, the card's two book times, the tape's fifteen, Options Level II's five, the
  heatmap's five, the levels panel's prior-day high, low and close and its snapshot's time, the
  terrain's expiries and max pain's day count, every per-strike row's and matrix row's strike, the
  matrix's prior close, the gamma heatmap's strikes, columns and contracts, and a 1-minute chart
  bar's start, open, high, low, close and volume proven by value on captured data: the Chain view's
  twenty-two /chains contract fields, a leg's delta, gamma, IV, bid, ask and volume from each of
  Schwab's answers they come from (the stream, a /quotes answer, the chain), and the contract
  panel's mark and two clocks; a ticker's top of book, mark, two clocks and each book level's price
  and size; each value of the program's own tied to the function that makes it; a value that is one
  of several origins names each, joined by `|`). Left there: the socket's four frame envelopes and
  the answers to POST /api/watchlist and /api/flow-contract, which no typed record declares (rule
  12); a chart bar's sixteen keys, served as a map (`push.bars.ServedBar`: pycodestyle E741 refuses
  a field named `l`); 231 of the 633 field names declared in more than one record, each to be judged
  one meaning or several; `PriceRow.spot_source`, which no page script reads. Left besides: the
  three stored records of ours with no register row (`complete_chain_captures`,
  `posted_price_levels`, `total_gamma_moves`); the field list's two spellings of a stream field
  (`streaming.LevelOneEquity.X`, `streaming.content.*.X`); our names in Schwab's spelling
  (`greeksTime`, `PDC`, `TODAY_POC`); names read through a helper or a table of names (ENF-23).
  Names (operator 2026-12-06, message 23: "all field names throughout the repo including db, test,
  code, etc. etc. must all tie together"; message 24: the fields outside the database too): every
  stored, served and record field carries Schwab's own name for a Schwab value, or a name of
  `docs/derived_fields.csv` with its one source, so one name has one producer
  (`tests/test_field_names_v1.py`). Measured 2026-12-06: 104 of the 105 stored columns, all 1,141
  served fields and 1,005 fields of the product's typed records outside both dictionaries are named
  neither way; each count only falls, group by group: the database (as numbered schema changes,
  every reader in the same change), the served records with the page's reads, the program's own
  records. Each count driven to 0 becomes a failing `locks` check.
- CENSUS (IN PROGRESS; also LINTERS): `tools/census/census.py` (`.github/workflows/census.yml`)
  counts every issue in the repository, each above its row's design target: an item at the target a
  rule sets (the one clock in `time_et.py`, the Recorder's and the loader's sqlite3, the builder's
  audit) is reported with that rule (`tools/census/decisions.json`), so every issue left is work;
  each count is driven to 0, then becomes a failing `locks` check. Every language's standard checker
  (ESLint, Stylelint, html-validate, Prettier, markdownlint, taplo, yamllint, actionlint, Blinter,
  `json.tool`) runs over every tracked file; Markdown's layout is Prettier's alone. It counts the
  statements no test runs (coverage.py, from pytest.yml's run of the same commit) and bandit's
  security rules (ruff `S`); the lines and branches no test runs stay counted, as the tracker of
  what to test later, and a line is worked on only once it is shown to be a real issue, not for
  being untested (operator 2026-11-29); what only the working machine holds (its database, branches,
  stashes, worktrees and the files git does not hold) is counted there (`--machine`), and a clone
  reports it as not counted, never as 0 (operator 2026-11-27: the census reports every issue repo
  wide, every file and every language, the scope never narrowed). It also counts every dependency
  not pinned to one version or pinned nowhere (a library's own), each with a known vulnerability
  (pip-audit, npm audit), each key read in Schwab's spelling that the field list does not hold, and
  each kind of failure in the program's newest log, and, from the record of the newest regular
  session, each watchlist ticker's minutes with no quote received, Schwab's quote time to its
  receipt and the stream's longest silences (on the machine), and the lines of the page's scripts no
  browser test runs (V8 coverage, `tests/e2e/fixtures/test.js`). Left: a verdict on each function
  over complexity 10 (AGENTS.md, Fix what you find: 36 in JavaScript when first counted, 2026-11-29;
  none in Python); rows still to build: the page's lag behind the program (SPEED's numbers, each
  session), each streamed option contract's minutes with no record, and the contrast of text drawn
  on a canvas and of panels holding data (every page's empty state is held by
  `tests/e2e/console-contrast.spec.js`, AGENTS.md rule 4); the census's own npm checkers updated
  past their 11 known vulnerabilities; each finding fixed; each checker made a failing check at 0
  (ESLint, Stylelint, html-validate and Prettier are, in `locks`; markdownlint, taplo, yamllint,
  actionlint, Blinter and `json.tool` left); one shared git reader for the check tools (`_git` in
  `tools/check_end_to_end.py`, `tools/check_integrity.py`, `tools/check_one_reader.py`,
  `tools/hook_chain.py`). Untracked files nothing uses go to an archive beside the checkout; their
  deletion is the operator's.
- REVIEW (IN PROGRESS): the repo-wide review's findings, each checked against the code and the
  sources and fixed with a test that fails on the old code. Next: the support and resistance line,
  once a longer price history shows which levels hold, and the other screens that print key levels.
- OPEN-5MIN (IN PROGRESS): a sense of direction for the first five minutes of trading. The
  EXPERIMENTAL open-gap record is on the Desk (`open_gap.py`, `docs/derived_register.md`); on
  Schwab's 5-minute bars no input yet separates the opens from chance. Next: test the kept
  pre-market tape and books once about two months of opens are held; extend the record past Schwab's
  reach with the kept 1-minute bars. An auction-imbalance source (Nasdaq NOII, NYSE) is by
  subscription only and is the operator's call.
- STORE-ENOUGH (IN PROGRESS): keep enough to make informed decisions. The keep table is built in
  `stream_spine.py`. Every order book is kept whole, the whole day, archived gzip-compressed, which
  is lossless (`stream_spine.ARCHIVED`; the operator, docs/decisions.md, ending the 2026-11-15
  windows: a whole session's books are about 0.55 GB archived, measured 2026-12-01). Every chain
  round's answers are kept too (docs/decisions.md, 2027-01-02).

## Next

- STREAM-ONE (NEXT): what Schwab streams comes only from the stream (AGENTS.md rule 3). Left: a
  streamed contract's open interest, volume and quote fields, which `/chains` still sends, read from
  the stream alone (open interest stays the chain's, rule 3's exception). Until the stream sends a
  field, the chain's value of it stands, never replaced by none (operator, message 452;
  `calc.math_exposure_core.overlay_contract`, the chain sweep likewise).
- SPEED (NEXT; also LIVE-MEASURE): one regular session's numbers across the watchlist, from the
  daemon log and py-spy: the chain rotation time, the program's memory and CPU, the levels' age, and
  how far the push runs behind Schwab, a streamed contract's chain ladder cell among them (a median
  4.4 s behind on 2026-11-18, before #1194 showed each streamed value as it arrives). Then the $SPX
  levels computation. The requests a minute and every answer that is not 200 are the census's (M,
  each machine run's newest ended session).

## Queued

- REPRICE-ROWS (QUEUED): the once-a-second reprice (`server._publish_levels`, queued by
  `server._reprice_from_tick`, `server.REPRICE_EVERY_SEC`) publishes a whole new set of long-lived
  objects each time: about 36,000 for QQQ, 25,822 of them per-strike rows (`calc/terrain_engine.py`
  `StrikeValue`, `StrikeRow`), and its thread used 51 of 90 seconds of one core in the replay of
  2026-11-20 10:35 ET. It is what set off the full collections the session now runs without
  (`docs/DATA_FLOW.md` §3.1), and what held the lock when `/api/health` took over 1 s (1 of 60 live
  requests on 2026-11-18). Next: the confirming measurement on the live program at the next
  regular-hours open (the lock's holder by py-spy, each thread's CPU time read from outside, the
  day's `garbage collection after the close` line); then the reprice publishes only what changed, in
  records the collector does not track.
- HTTPX2 (QUEUED, schwab-py's part): Feed's REST session is on httpx2 (2026-12-06, the operator's
  yes); schwab-py 1.6.0 is still built on httpx, which its sign-in alone uses, and moves when a
  measured improvement is shown (docs/decisions.md 2026-12-01), the sign-in refresh tested before a
  deploy.
- STANDARD-CHECKS (QUEUED; also ENF-01, REPO-WIDE-SHAPES): each hand-built check goes once a
  standard tool refuses what it refuses: `tools/check_end_to_end.py` first, then
  `tools/check_integrity.py`, `tools/check_locks.py`, `tools/check_one_reader.py` and the command
  guards. Every old patch shape `check_end_to_end` counts is fixed at its source, 0 but the vendored
  chart's line (`python tools/check_end_to_end.py --base origin/main` prints them). It stays until a
  ruff or ESLint rule holds each shape it holds: no ruff rule holds Python's missing value replaced
  by a literal (`x or <literal>`, `.get(k, <literal>)`, a None-check ternary), and moving only its
  page shapes to ESLint would hold them twice. Left to the builder's audit meanwhile: a design-level
  patch, a clamp (`max(0, x)`), a bare `if x is None: return`. A test's
  `contextlib.suppress(psutil.NoSuchProcess)` while it stops processes that may have ended already
  is the form ruff's own SIM105 asks for, so that shape is settled by the standard tool when
  `check_end_to_end` goes, not rewritten. Ruff's flake8-async rules (`ASYNC`) are in force: no
  blocking call in an async function.
- NUMBERS (QUEUED; also ENF-22, DASH): code and tests to AGENTS.md rule 5: a value that stops stands
  marked not live with its time and age, everything computed from it marked too, OFFLINE in the
  header during an outage, no rounding or dropped contract in a calculation, each with a behavior
  test on captured data. Left from DASH: values still served with a reason instead of "-": levels
  with no price (`push.levels.NO_PRICE_LEVELS_REASON`), the outage words, and `calc.terrain_read`'s
  sentences for a missing input. Decided: the header is one, the same on every page, each value from
  its one producer, in two rows: the instrument and the system, then the market context's three
  indexes and the news line, which gives way to the alerts (`docs/DATA_FLOW.md` §6, decision 11,
  `tests/e2e/console-header.spec.js`).
- STAND-INS (QUEUED; also ENF-07): every test runs captured Schwab data through the real code. Left:
  each stand-in a test file names under STAND-INS replaced by a capture carrying its condition, at
  its own instant, fixed in `tests/fixtures/`; the induced conditions the operator allowed (a 0
  price, a -999 delta) replaced once Schwab sends one.
- ENF-23 (QUEUED; also ENF-02, ONE-02, ONE-21, ONE-25): one producer per value (rule 3), held by
  `tools/check_one_reader.py` in `locks`, every name on the field list judged. Left: each module
  `--list` names beside a field's one reader reads a key of the same name, our own record crossing a
  module as a mapping (rule 12) or another program's answer; reads through a helper or a table of
  names, page code, and the derived half (a served value `docs/derived_register.md` does not name).
  Known second producers, each deleted to one with a test: the strike at the price
  (`calc.terrain_engine.nearest_strike`, `calc.confluence_composite.under_strike`); the front
  expiry's five definitions (max pain, same-day levels, heatmap front, confluence default); equity
  prints kept again in the order-flow tape (`app/options/order_flow/state.py`); and the second
  computations the 2026-10-02 review listed, each re-checked against the code before it is fixed.
- SIMPLIFY (ACTIVE; also ENF-04, TEST-CLEANUP, TEST-REVIEW, P2-6, P2-7): every line earns its place,
  one pull request per slice, each run through /simplify. Left: history notes in `static/index.html`
  (a comment-only HTML change counts as a behavior change, so it needs the operator's approval of
  the diff or a browser test); test read-back connections never closed
  (`git grep -c "with sqlite3.connect(" -- tests/`); served fields no page reads; one computation
  where there are two (the expiry key, the tick-rule walk); the page's own sorting and selection;
  tests and check tools that guard nothing live, duplicate another or test a deleted path; each
  run's slowest tests read for length and purpose; what has no job cut from the large files
  (`server.py`, including the gamma surface's served record, `calc/liquidity_value_engine.py`,
  `app/options/order_flow/streaming.py`, `calc/order_flow.py`, `calc/math_exposure_core.py`,
  `ed-core.js`, `ed-gamma.js`), with no folder moves.
- LEG-TERMS (QUEUED): every served chain leg carries the terms Contract Specifications shows
  (`settlementType`, `multiplier`, `nonStandard`, `pennyPilot`, `exerciseType`, `expirationType`,
  `lastTradingDay`), and no page reads them there: that panel draws the row's `series`, which
  `push.chain._series` builds by reading them off the leg. Next: `_series` reads the contract's
  record and the leg drops them; `calc.terrain_engine.chain_ladder` hands on only the served rows,
  so the ladder then carries the records.
- ENF-13 (QUEUED; also GUARD-SHRINK): the command guards (`tools/operator_yes_guard.py`,
  `tools/operator_law_guard.py`, `tools/process_lock_guard.py`, `tools/shell_parse.py`) cut to the
  least code that keeps every verdict their tests check, the hand lexer in `tools/shell_parse.py`
  replaced where a standard parser reads the same (bashlex for bash, PowerShell's own
  `System.Management.Automation.Language.Parser`). This is the one list of their known open forms
  (no test, not refused):
  - `gh` run by another program: `Start-Process`, `winpty`, `xargs -a f gh`, a git alias, a program
    built by python or node, cmd's `start`, `[Diagnostics.Process]::Start`,
    `wmic process call create`, PowerShell splatting; an alias written into gh's `config.yml`;
    `curl` or python with a token.
  - Forms the reader does not see: `$r=& $gh ...` with no spaces, `$r += & $gh ...`,
    `[string]$r = & $gh ...`; python in a quoted combined `-I` option; a query held in a variable or
    read from a substitution; a command inside bash arithmetic, a PowerShell expandable here-string,
    `xargs ... sh -c` or `hatch run`; `bash -oe pipefail` reading a pipe; a bare command in a
    PowerShell `@{ }` table; a script file's contents; aliases and functions defined earlier; `*>`
    redirects.
  - The reset guard (`tools/operating_process_lock.py`): a git alias naming `stash`, `reset --hard`,
    `clean -f`, `checkout --` or `push --force`. The law guard: `icacls` on the `data` folder
    itself. A production kill written inside a double-quoted word, PowerShell's `$(( ))`, or `.Kill`
    spelled another way.
- ENF-14 (QUEUED): no source edit through a script. sed is refused; left: `perl -i`,
  `awk -i inplace`, python or node scripts that write files, PowerShell `Set-Content`/`Out-File`/
  `Add-Content`, `tee`, `ed`/`ex`/`vim` batch edits, `truncate`, `dd`, sed's own `w` command, and
  `git update-ref --stdin`. The standard tools' own safe fixes stay allowed.
- ENF-05 (QUEUED): every measurement and report covers every watchlist ticker; a check of the report
  scripts.
- ENF-06 (QUEUED): a browser test that every shown time is Central Time.
- ENF-08 (QUEUED): each value a change touches traced to its producer and lifecycle owner, and the
  test practices that name this row (`.claude/rules/tests.md`). `locks` requires the `## Group`,
  `## Bedrock`, `## Failure modes`, `## Proof` and `## Census before and after` sections. Left:
  `## Values touched` (trace each value, name its lifecycle owner) required when product files
  change.
- ENF-09 (QUEUED): no function below an entry point takes the time; a check for a chain through
  another root module and a global.
- ENF-10 (QUEUED): typed records across module boundaries (pyright strict already covers every
  product module, Feed through `typings/`): a check that a value crossing a boundary is a dataclass.
- ENF-12 (QUEUED): the practices no machine can see (claims cite output, proof reproducible, another
  agent's work read in full, deploy means restarted and checked, `&&` chains, every requirement
  naming its enforcement, a screen's state said in its producer's words and not the page's), each
  held by the builder's audit until a check exists.
- ENF-21 (QUEUED): a statement about what Schwab sends, accepts or limits cites `docs/schwab/` by
  section or Schwab's own reply; no machine check yet.
- LIVE-SESSION (QUEUED): checks only a live session can show, across the watchlist: the heatmap
  stays live; chains captured on schedule from Schwab's /markets windows; Schwab's zeros taken as
  sent; the price shows Schwab's last trade and its time in every session and stands marked not live
  when its feed stops, with OFFLINE in the header; each 1-minute bar equals Schwab's about 3 s after
  it closes; each book shown under its own venue; a viewed ticker's levels and heatmap repriced on
  every tick with no visible lag; the option rule's contracts held and updating; the heatmap chip's
  counts match its cells; every ticker's levels and Greeks against Schwab's own numbers (the
  watchlist's prices and changes matched Schwab's exactly on 2026-11-18, all 9).
- CARRIED-PRS (QUEUED): what the closed pull requests still wanted, each re-checked against main
  first: the status push on its own clock; the opening range from Schwab's open; settled contracts
  leave the book; a missing flip says what was searched; the charts name a gap after a drop; a chain
  valued at Schwab's `quoteTimeInLong` (operator call); the regime's reason and walls worded by
  their side of the price; one rule for whether options are open, from Schwab's windows, for every
  reader; a pre-market real chain's Greeks, volume and open interest; a half day's windows when
  Schwab sends one.
- TU-05 (QUEUED, after the rest): Options → Small Multiples and Key Levels: vanna and charm exposure
  in dollars per strike and expiry.
- TU-08 (QUEUED, after the rest): Key Levels: the regime's dead zone around the gamma flip.
- TU-11 (QUEUED, after the rest): Options → Small Multiples: skew and term fields. Its tab is off
  the screen until it is built (operator 2026-11-30: no tab for a feature not built, Portfolio
  excepted).
- TU-06 (QUEUED, after the rest; also TU-07, TU-09, TU-10, TU-12): call-put IV spread, ΔOI flow,
  GEX/ADV normalization, an external GEX benchmark, intraday DDOI; each meaning confirmed from its
  source before it is built. No implied one-day move or band of standard deviations is built: the
  operator removed them from everywhere.
- LIQ-CARD (QUEUED): the order-imbalance build: step 1, the Desk Liquidity card
  (`push.book.liquidity_readout`), is built. Next: step 2, Level II with its balance scale; step 3,
  the Heatmap with TradingView-style controls, each to the operator's spec. Separate items when
  asked: a daily accumulator, a per-stock depth measure.
- LP-01 (QUEUED): check that the raw liquidity levels show on the Trade Desk chart.
- ENFORCED-BY (QUEUED): the "Enforced by" audit's findings left (2026-11-30): a check AGENTS.md
  names that cannot fail when its rule breaks, or holds for part of it. Each is "verified" with
  where, or "reading, not verified" until it is; each is fixed or brought to the operator.
  - Rule 1, verified (`tools/check_end_to_end.py`, `_none_check`): `if not x: return 0` and a
    `max`/`min` clamp pass; reading, not verified: an except that logs, then returns a literal
    (`_reports`).
  - Rule 2, verified: its two tests import only `numeric_contract`, `option_contract` and
    `calc.math_exposure_core`; the equity reader, the book levels and the candles are untested.
  - Rule 3, verified (`tests/test_page_one_faucet_v1.py`,
    `test_every_panel_that_serves_a_price_serves_the_live_spot_and_no_other`): a fixed list of key
    names, so a panel serving the price as `"last"` passes; reading, not verified:
    `test_data_path_rest_one_connection` covers option /quotes alone.
  - Rule 4, verified: the inline script in the head of `static/index.html` is not linted; reading,
    not verified: arithmetic, `toFixed`, `toSorted(` and `reduceRight(` are open, served state words
    have no check, and the contrast spec reads axe's `violations` but not `incomplete`.
  - Rule 5, reading, not verified: nothing named checks every digit kept, each value's time, not
    live with its age, or "-" on screen.
  - Rule 6, verified (`tests/test_sql_plans_v1.py`, `_statements`): SQL built by an f-string, a `+`
    or `.format()` is skipped; reading, not verified: `db` is importable outside `calc` and the
    launcher, and whether a live screen reads `server.py`'s stored rows.
  - Rule 7, reading, not verified: the page's ticker first on REST is tested where the rule does not
    name (`tests/test_data_path_rules_v1.py`,
    `test_d5_after_the_close_the_ticker_a_page_shows_is_asked_first_and_only_once`).
  - Rule 8, reading, not verified: Central Time on the page is untested (ENF-06); typed hour
    arithmetic is not banned.
  - Rule 9, verified (`tests/test_chain_history_v1.py`,
    `test_a_stop_sends_no_quotes_request_more_and_the_answers_asked_for_are_taken`, its
    `sweep.publish = lambda`): a patch by assignment is not counted; reading, not verified:
    `census.yml` is not required and fails only on a tool's error.
  - Rule 10, verified (`locks.imports.toml`): `urllib3` and `httpcore` are in no contract; reading,
    not verified: raw `socket` and `ssl` are open.
  - Rule 11, verified (`tests/test_markets_sessions_v1.py`,
    `test_the_daemon_asks_each_date_once_and_records_every_answer_as_sent`, its
    `asyncio.get_running_loop().time()`): the event loop's clock is not banned; reading, not
    verified: the calculators' contract leaves out `stream_spine`, `app` and `db_authority`.
  - Rule 12, reading, not verified: pyright strict accepts tuples, `Any` and bare-string states
    (`app/market_data/schwab/streaming/capture.py`, `Daemon.console_frame`'s `req["op"]`).
  - Rule 13, verified: `pyproject.toml` selects neither `D` nor `N`, and
    `tests/test_served_numbers_v1.py`
    (`test_every_date_time_and_number_the_program_writes_is_written_by_its_one_formatter`) misses
    `format(v, ".2f")`, `"%.2f" % v` and `"{:,}".format(v)`.
  - Rule 14, reading, not verified: `review.yml` is not required.
  - Rule 15, reading, not verified: `check_integrity` misses a one-for-one weakening, an early
    `return`, and a deselect through `pyproject.toml`, `conftest.py` or a workflow.
  - Rule 16, reading, not verified: `curl` to GitHub's API with a token from `git credential fill`.
  - Rule 17, verified (`tests/test_source_register_v1.py`,
    `test_no_source_is_past_the_date_it_is_read_again_by`): compares to today's date, so a commit
    that passes now fails later; reading, not verified: a new made-up label passes.
  - Rule 18, reading, not verified: `S608` counts 16, so a value written into SQL passes beside one
    finding removed.
  - Rule 19, verified (`tests/test_stream_unreadable_frame_v1.py`,
    `test_a_dropped_connection_is_made_again_on_its_waits_and_streams_again`): only the first three
    waits are asserted, not 5, 10, 30 and 60 s, nor the 30 s cap after a 5xx.
  - Rule 21, reading, not verified: dropping a column, its HEADS entry and its fixture passes.
  - Quality 7 and the census's `--machine` rows, reading, not verified: the delay rows end at
    receipt, not the screen; no workflow passes `--machine`; a pin not installed is missed.
  - The guards, verified (`tools/operating_process_lock.py`, `_checkout_discards`;
    `tools/operator_law_guard.py`, `_SHELL_REMOVERS`): `git checkout HEAD <path>` without `--` and
    `robocopy data <dst> /MOV` pass, and `git reset --soft` and `--force-with-lease` pass by design
    against AGENTS.md's wording; reading, not verified: `git -c alias...` hides `--no-verify`,
    `git add ':(top)'` passes, nothing refuses `git branch -D` of an unmerged branch or removing a
    sibling worktree, and two single-file test runs in the background at once pass the session
    guard.

## Operator decides

- CEILINGS (OPERATOR): Schwab's ceilings, measured 2026-11-28 with the market closed (the program's
  own client, production's token), each one taken or not by his decision, as each changes what is
  asked or kept. `/chains`: Schwab's gateway answers up to Apigee's 10 MB (`apigee-502-toobigbody`):
  SPY's first 23 of 31 expiries in one request, $SPX's 14 of 52, AAPL's 23 of 23; the sweep asks one
  expiry a request, as Schwab support advised (`schwab-support-2026-10-06`, guidance, rule 3), so
  packing expiries to the measured size cuts `/chains` requests about tenfold (every 429 recorded
  was a `/chains` burst) and changes the record, one answer per span of expiries, not per expiry.
  The hold rates' 60 sessions (`calc.liquidity_value_engine.HOLD_WINDOW_SESSIONS`): a session is
  counted when its 1-minute bars and Schwab's hours for it are held; Schwab answers the bars back
  about 48 days (34 sessions) and /markets only 7 days back, and the record holds its hours for 19
  past open days (2026-11-02 to 11-27), so the screen counts 19 (live 2026-11-28, every watchlist
  ticker). Both are kept: the bars archived from 2026-11-09, the /markets answers never removed. A
  start reads the recorded bars (operator 2026-11-28: "build it"), so from about 2026-12-28, when
  Schwab's 48 days no longer reach 11-09, the count keeps growing a session a day, to 60 about early
  February.
- ONE-30 (OPERATOR): an option contract's own SECURITY_STATUS is not read; inside its option window
  a Halted contract reads LIVE (`live_market_plane.not_trading`). Re-subscription snapshots resend
  old statuses, so taking the field needs a rule for which message is current.
- TAPE-BACKLOG (OPERATOR): the push sends each symbol's newest state, so a live tape can skip a
  print between pushes (the database keeps every one). Keep it so, or deliver each print once.
- DESK-INDEX-LINE (OPERATOR): the Trade Desk's foot strip repeats the three indexes the header's
  second row now shows on every page (`static/js/ed-trade-desk-map.js` `paintIndexes`), each with
  its last trade's time, on a line of its own. Whether that line stays is his. With it, at the
  1920×950 window, the Readings row's track is 27 pixels under its 36-pixel panel, and with every
  line of the Liquidity card at once as well (INDUCED) the Desk needs 823 pixels of its 808 and
  scrolls 15, as it needed 847 of 832 before the header changed; without that line both fit.
- INDEX-CLOSED (OPERATOR): on 2026-11-20 Schwab sent `SECURITY_STATUS` Closed for $VIX at 16:00:03
  ET and 46 more last-price messages after it; the live rule (`live_market_plane.live_state`) reads
  NOT LIVE from that status, so the header's index cells say NOT LIVE while their numbers still
  move. What the rule reads for an index after the stock close is his.
- ONE-ASK (OPERATOR): what Schwab is still asked more than once for, beside a streamed contract's
  fields in `/chains` (STREAM-ONE). Each changes a request rate, a setting or what the program
  holds, so each is his. The counts are the daemon's log of 2026-11-20 (20.5 hours, 25 starts). A
  start asks again for what the run before it was answered the same ET date, because the sweep
  remembers what it asked in memory only (`feed/chain_sweep.py` `_markets_day`, `_expiries`,
  `_candled`): each market date's sessions, each ticker's expiration chain and its ten price-history
  series, about 3,100 requests (911 of the 949 `/markets`, 199 of the 207 `/expirationchain`, about
  2,000 `/pricehistory`). Measured on the start of 2026-11-21 17:06 CT (the market closed, nine
  tickers): $SPX's 52 expiry dates' sessions took 16 s before its chain was asked, the other eight
  tickers' price history 43 s, and the first rotation delivered 9 of 9 tickers in 129 s. The record
  holds the sessions and the price history (`stream_markets_raw`, `stream_pricehistory_raw`), not
  the expiration chains. Whether a start reads the day's answers from the record instead of asking
  again changes what Schwab is asked and how fresh a start's first values are. Since
  `tests/test_data_path_rules_v1.py`
  `test_d5_a_ticker_selected_while_the_price_history_is_asked_has_its_own_next` the ticker on a page
  no longer waits for the others' price history. The 5-, 15- and 30-minute price history is asked
  whole, ten days of bars, each time one bar completes (about 2,300 requests). `/quotes` is asked
  again with every chain for the symbols it named invalid (1,725 named in 48 answers). The request
  rate is his decision: raised until Schwab refuses a few requests, for every endpoint and every
  pushed service, never held below what Schwab takes. Measured with four requests at once: 243 to
  310 a minute in regular hours (2026-11-18 to 11-20), the four slots full 45% of the time before
  `ChainSweep.send_quotes` kept them full; Schwab support states 120 a minute for non-order
  endpoints (`schwab-support-2026-10-06`) and answered no `/quotes` request 429 at up to 515 in a
  minute (1,339,785 requests, 2026-10-10 to 11-22). Off hours (2026-11-28, the market closed, the
  program asking nothing, 368 live contracts a request, answers of 322 KB): four at once ran 644 a
  minute, every answer 200 and whole, median 0.34 s; at six at once Schwab answered 429 once 808 to
  822 requests had gone in the 60 s before (901 to 911 in a run whose contracts had expired, its
  answers about 100 bytes). Measured at the full four in the first regular session of live chains
  (2026-11-30, 08:30-09:14 CT): 223 requests a minute, four 429s, and the program's own limit
  reached first: Python's one lock held 88-96% of the time (py-spy `--gil`), the chain work 47-60%
  of it, the stream's reader starved: Schwab's connection ended 16 times that day on "keepalive ping
  timeout" (1 to 5 a day on 11-20, 11-24 and 11-25), and 84 pages were dropped for a beat unread (22
  to 57). Every drop fell while full browser suites ran on the same four cores (07:43 to 09:11),
  none after; one test process at a time in regular hours. `schwab_client.REQUESTS_AT_ONCE` dialed
  back to two (the operator's 2026-10-01 "we can dial back if we need to"); it goes up again once
  the chain work runs in its own process.
- AS-SENT (OPERATOR): what still stands between Schwab and the screen, each his to keep or delete:
  model gates on derived reads (GSF/GRC under `GSF_EPS_FRAC`; the 25Δ risk reversal's 0.10 delta
  tolerance; depth to 5 levels); a book side with no levels has no depth total.
- INTERPRET (NEXT; operator 2026-11-20): every reading of ours laid over Schwab's data, found and
  listed with what it adds over the field as sent: a buyer/seller label (Lee-Ready against the bid
  and ask, `calc/l1_trade_observation.py`), a sum or split of ours (Options Level II's lean, marked
  INTERPRET in `docs/derived_register.md`), a threshold, a rule that blanks or merges a value. Each
  one shown to be needed and sourced, or deleted; one Schwab sends only changed fields (Streamer
  API), so a field missing from a message is unchanged, its held value current. The option book's
  resting size (OPTIONS_BOOK, up to 100 contracts) is the confluence matrix revamp's input. Decided:
  the tape's buyer/seller signing (Lee-Ready) stays, marked estimated on screen ("Flow observations
  (estimated)", `tests/e2e/console-gamma-flow.spec.js`); a print is read against Schwab's bid and
  ask in force when it traded, never the quote that followed it
  (`calc.l1_trade_observation.quote_in_force`, `tests/test_quote_in_force_v1.py`); the page writes
  no reading of its own (a session volume of 0 is served with what it means,
  `push.strikes._shown_migration`); the Confluence matrix's readings say "untested" and carry no
  direction word (`tests/e2e/console-confluence.spec.js`): a reading of ours is called a direction
  only once recorded data supports it (operator 2026-11-21). The matrix revamp (decisions 61 to 64
  of the operator's matrix plan) is built as one change and deployed when ready (operator
  2026-11-23); what it leaves for later, each needing sessions of the record: each reading's running
  record session by session, pace's 20-session baseline, and the stock book and tape's vote. The
  matrix is protected (operator 2026-11-30): a change may improve it, never remove or weaken a
  column, a reading, its words or its record; a change to its files says so in its pull request and
  shows the matrix whole after (every column, in order: `tests/e2e/console-confluence.spec.js`).
- Review decisions (OPERATOR, from REVIEW): the zone-width cap
  (`calc.liquidity_models.PlaybookConfig.max_zone_width`); compileall at push;
  `tools/bootstrap_worktree_venv.py`; an estimate of who holds the contracts from where streamed
  option trades land against the bid and ask (tabled by him).

## Designing (nothing is built until the operator decides)

- RESEARCH (DESIGNING): quant formulas that decide stock, calls, puts or spreads, run on the stored
  chain history; where it lives is undecided.
- PLAN (DESIGNING): Trade Desk → Plan; its tab is off the screen until it is built.
- QUANT (DESIGNING): studies on the recorded data, after the census, each making a screen message
  rest on measured evidence: event studies at levels, look-forward returns by served value, implied
  against realized volatility, regime detection, order-flow decay, the same study over every ticker,
  and the data's own gaps. Each with a fixed design, walk-forward testing and a multiple-testing
  correction; a study that finds nothing changes or removes the message it tested.
- OI-STREAM (DESIGNING): the stream's OPEN_INTEREST misses some contracts' daily update; left: the
  other recorded days, why, and what a change in open interest says for trading.
- PORTFOLIO (DESIGNING): Portfolio / Risk, from Schwab's account API, fetched by Feed.
- VOL-GAMMA (DESIGNING): option volume in the gamma read (for example volume-weighted gamma for
  same-day expiries).
- DESK-GAPS (DESIGNING): Trade Desk elements with no canonical value yet, each keeping its place and
  saying why: high- and low-volume nodes; absorption, liquidity pull and replenishment (need
  per-trade prints the stream does not carry); R1/R2/S1/S2; severity. The cards' "Change (1h)" cell,
  which nothing filled, is removed (operator 2026-11-30). The tick-rule trade-side estimate
  (`calc/order_flow.py`, labelled PROXY in Options → Flow) is still to be deleted.
