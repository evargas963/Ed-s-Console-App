# Ed Console — Data Flow

The data and its producers: how each value travels from Schwab to the screen and into the record,
which code produces it, and the test that holds it. Where code lives is `docs/ARCHITECTURE.md`; the
rules for every change are `AGENTS.md`. Every requirement here names what enforces it: a test, or
"no machine check" and the `ACTIVE_PROGRAM.md` item that builds one.

## 1. The design

```text
[Schwab] ─ stream + REST ─► [ one program:  Feed ─► State ─► Calculators ─► State ─► Push ] ─ one WebSocket ─► [page]
                                                      │
                                                      └─► Recorder ─► [ed.db: history]
```

The five parts are `AGENTS.md` "The shape". The facts that hold for every value:

- One program, one port (§3.1): one process, and beside it the model's own and the levels' own,
  which only calculate (`push.confluence.CalcProcess`: `MODEL`, `server.LEVELS`). It holds the one
  Schwab streamer connection (Schwab allows one per user) and the one Schwab client
  (`capture.OneSchwabClient`), built once and kept for the program's life. Enforced by:
  `tests/test_schwab_client_import_boundary.py`.
- One owner of the Schwab token: the client's session (`schwab_client.OneRefreshSession`) refreshes
  it one request at a time and writes it under the token file's lock
  (`schwab_client.token_file_lock`). Once Schwab refuses a refresh, every request raises
  `SignInRefusedError` and nothing is sent; a new sign-in saved by `python reauth_schwab.py` is
  taken with no restart. The session holds `schwab_client.REQUESTS_AT_ONCE` connections
  (`schwab_client.CONNECTIONS`), kept open until Schwab or the network ends one. Enforced by:
  `tests/test_data_path_sign_in_v1.py`, `tests/test_data_path_rules_v1.py`
  (`test_twenty_requests_at_a_refresh_send_one_refresh_and_all_carry_the_new_token`,
  `test_the_daemon_builds_one_schwab_client_and_a_failed_refresh_never_rebuilds_it`).
- One producer per value. A Schwab field is read once, where it arrives; a derived value is computed
  once, by its producer in `docs/derived_register.md`.
- Data is pushed at every hop; nothing polls. The page gets every panel on its one socket, `/ws`,
  and draws it; no route serves it data. Enforced by: `tests/test_page_one_faucet_v1.py`
  (`test_the_page_reads_no_route_only_its_socket`).
- The databases are history. Nothing on screen waits on them or reads them (D6). At startup the
  program loads the newest stored values once, so a restart, a weekend or the close shows the last
  values with their time, marked not live (D5). Enforced by: `tests/test_one_levels_producer_v1.py`.
- Where each part runs is §4.

## 2. The data rules

The rules for the data itself, at every hop from Schwab to the screen.

- **D1. Newest by Schwab's time wins.** Which value is current is decided by Schwab's own timestamp
  on it (quote time, trade time, book time, bar time, the chain's fetch), never by arrival order.
  Enforced by: `tests/test_data_path_rules_v1.py`.
- **D2. Everything Schwab sends is kept.** Every field and timestamp of every message reaches the
  record as sent; the database keeps it as D4 says. The daemon asks every streaming service for
  every field number Schwab accepts (`feed.connection.HIGHEST_FIELD`, sent by
  `feed.connection.Connection.send_requests`), so an undocumented field is kept too.
  `docs/schwab_fields.csv` lists every field Schwab has sent
  (`python -m tools.schwab_field_inventory`). Enforced by: `tests/test_data_path_rules_v1.py`; the
  field request, `tests/test_data_path_one_watchlist_v1.py`.
- **D3. The live path holds only the newest.** The message bus (`stream_spine.MessageBus`) keeps one
  current record per topic: a quote merged field by field, a book, bar or chain replaced whole. A
  newer value replaces the older at once; nothing old waits in a queue. That is the rule of a topic
  whose messages are versions of one thing (`stream_spine.VERSIONED`: a symbol's quote or book, a
  ticker's chain, a series' candles, a date's sessions). A message that is its own item (a `/quotes`
  answer for its own contracts, one minute's bar, a news story, the answer to one watchlist request)
  is no newer value of the one before it: each live reader takes every one, once, in the order
  published, and none replaces another before it is taken. Every trade Schwab sends reaches the
  tape, so a trade is its own item too: a LEVELONE message that brings a field of the last trade
  (`calc.l1_trade_observation.PRINT_FIELDS`) hands each live reader the version of the quote's
  record it made (`brought_trade`), in its place among the record's versions, so no trade replaces
  another before a reader takes it; the rest of the record (its quote, Greeks and volume) is still
  the newest alone. A reader that subscribes later starts with each record's newest trade, then the
  record: the bus keeps that trade's version for it, one per symbol, until the next trade
  (`stream_spine.MessageBus._trades`). What a live reader holds stays bounded by the items it has
  not yet taken, about 1.8 KB each: in 2.7 seconds of Schwab's stream at 2026-10-05 14:00 CT
  (`tests/fixtures/real_stream_mix_2026_10_05_1400ct.json`), 112 of the 7,572 LEVELONE messages
  brought a trade, 42 a second and at most 32 in any 100 ms. A quote's record keeps one thing more,
  the quote its newest quote replaced (`quote_before`, whole as the record held it): Schwab sends a
  trade with the quote that followed it, so the tape reads a trade against the quote in force when
  it was made of the quotes its own version holds (`stream_spine.quotes_at_trade`, §3.4 Tape),
  however late a live reader takes it. Of a topic with versions only the Recorder takes every
  message, and while the database refuses writes it holds them (D4). Enforced by:
  `tests/test_data_path_rules_v1.py`; an item never replaced, `tests/test_stream_spine_v1.py`,
  `tests/test_rest_quotes_reach_the_levels_v1.py`, `tests/test_data_path_one_watchlist_v1.py` and
  `tests/test_data_path_header_news_v1.py`; every trade and its quotes,
  `tests/test_quote_in_force_v1.py`, `tests/test_stream_greeks_capture_v1.py` and
  `tests/test_live_push_channel_v1.py`.
- **D4. The stream's tables in `ed.db` are the record.** One writer, `stream_spine.CaptureWriter`,
  records every bus message but option quotes and option books, which it records for the kept
  contracts only (`capture.Daemon.saves`): every contract of each ticker's soonest expiration whose
  time to expiry has not run out (`capture.saved_window`), and the Flow panel's contract. Those come
  first in the option rule's order, so each ticker's front expiry is streamed in full before the
  rest (`capture.Daemon.pick_options`). Quotes, option quotes, bars, news and order books are kept
  whole. After five sessions (`capture.SESSIONS_KEPT`, `capture.keep_sessions`) those rows move into
  `stream_archive` as compressed blocks (`stream_spine.ARCHIVED`, a block read by
  `stream_spine.unarchived`); the tables of `stream_spine.KEPT_BY_TIME` (price history, operational
  tables) drop rows older than five sessions; every chain round's answers (`rest_chains_raw`,
  `rest_quotes_raw`, `rest_expirations_raw`) stay where they are, compressed. Every commit is
  durable: each connection the writer writes on is synchronous FULL (`stream_spine.writer_connection`,
  `docs/SOURCES.md` sqlite-synchronous; the operator's decision), so a committed batch outlasts a
  power loss or a crash of the machine. A row the database refuses, or a statement of the writer's
  own (a keep part, a spill's progress row) that fails for its own reason, is kept as sent with its
  error in `stream_write_failures` and the writer goes on: an error is every write's when its SQLite
  code is in `stream_spine.REFUSAL_CODES` (busy, locked, full, I/O, read-only and the like), else
  that row's or statement's alone (`stream_spine._its_own`). While the database refuses every write,
  the writer holds messages in memory up to `stream_spine.HOLD_CAP_BYTES`, then in spill files
  beside the database (`<stem>.<ms>.<n>.spill`), a message leaving memory as it is written there
  (`CaptureWriter._admit`), and writes them back in order, recording progress in
  `stream_spill_progress`; files a stop or crash left are written back at the next start. A message
  stored first (a close capture, a price's crosses) is committed with the batch that holds it, whose
  transaction begins before its first row (`CaptureWriter.stored_all`: a savepoint outside a
  transaction begins one and commits it at its RELEASE, `docs/SOURCES.md` sqlite-savepoint); an
  error on which SQLite ends that transaction itself (full, I/O, interrupt, no memory) reaches the
  writer as SQLite raised it, a refusal, never as an undo of a savepoint no longer there
  (`stream_spine._all_or_none`, `docs/SOURCES.md` sqlite-transaction-errors). Its waiter
  (`stream_spine.StoredFirst`) is told at that commit, or refused once it never will be: lost (the
  disk refuses its spill file) or not recorded (the writer dead); one left in a spill file stays
  held for the next start to write. A message handed in while the writer stops is written as every
  message is: the writer ends only once nothing is queued behind its stop, and once it has ended a
  message is written on a connection of its own (`CaptureWriter._thread`). The writer's state
  (`stream_spine.WriterStatus`) rides the daemon's heartbeat to the header's Record cell: its one
  word, with the whole line as the title and, while it is not recording, on the alert line (§6,
  decision 11). Enforced by: `tests/test_data_path_stream_kept_v1.py`,
  `tests/test_data_path_rules_v1.py`, `tests/test_data_path_writer_failures_v1.py`,
  `tests/test_data_path_capture_whole_v1.py`.
- **D5. The last value stands, marked** (`AGENTS.md` rule 5). A value is LIVE while its feed
  delivers it and its market trades (`live_market_plane.live_state`): the daemon's heartbeat in
  force at the time judged (the latest stamped at or before it, `live_market_plane.feed_now`;
  `docs/SOURCES.md` as-of-join) is no older than `live_market_plane.FEED_HEARTBEAT_MAX_AGE_SEC`, the
  Schwab socket is open, the symbol is held on its service, and its market is in a window of
  Schwab's /markets answer (stocks: `time_et.session_label`, with the pre-market starting at the
  day's first streamed trade, `time_et.record_trade`; an option: `time_et.options_open` of its own
  option market, its chain's ticker's, `live_market_plane.option_market`, and with no chain held
  that lists it, not known). Otherwise the last value stands with its Schwab time and age, marked
  OFFLINE (the feed down) or NOT LIVE, and every value computed from it is marked too. The levels
  carry their own verdict (§3.4 Levels). A value never received, or sent invalid, shows "-".
  Calculations keep every digit; rounding is on screen only. Enforced by:
  `tests/test_data_path_rules_v1.py`, `tests/test_markets_sessions_v1.py`,
  `tests/test_data_path_live_status_v1.py`, `tests/test_option_live_by_its_market_v1.py`,
  `tests/test_data_path_strike_counts_v1.py`, `tests/test_data_path_side_volume_v1.py`,
  `tests/test_data_path_book_size_v1.py`, `tests/test_data_path_tape_size_v1.py`,
  `tests/test_data_path_silent_subscription_v1.py`, `tests/test_data_path_quote_time_v1.py`,
  `tests/test_data_path_book_time_v1.py`, `tests/test_data_path_option_quote_time_v1.py`,
  `tests/test_data_path_level_spot_v1.py`, `tests/test_data_path_chain_spot_time_v1.py`,
  `tests/test_data_path_desk_spot_time_v1.py`, `tests/test_data_path_chain_time_v1.py`,
  `tests/test_data_path_strike_chain_time_v1.py`, `tests/test_data_path_snapshot_time_v1.py`,
  `tests/test_data_path_level_asof_time_v1.py`, `tests/test_data_path_served_verdicts_v1.py`; the
  rest — ENF-22.
- **D6. No live screen reads the database.** Every panel is served from memory; the database is read
  at startup, after the close and for research only. Enforced by:
  `tests/test_data_path_rules_v1.py`.

## 3. The program

### 3.1 Start, stop and the port

The program is `app/market_data/schwab/streaming/capture.py` (`capture`), with the console part in
`server.py` and `app/options/order_flow/`.

- Started by `launch.py` (`start_ed_console.cmd`), which brings the checkout to origin/main when the
  program is not running (`launch.bring_to_origin_main`), opens `start_capture_daemon.cmd` in its
  own window (`launch.daemon_window`), waits for `/api/health` and opens the browser.
- `start_capture_daemon.cmd` runs `launch.py window` (`launch.window`), which runs the program and
  runs it again 5 s after it ends on an error (`RESTART_WAIT_SEC`), never after a clean stop (exit
  5), another program holding the stream (exit 3), a refusal to run here (exit 2; `program_lock`'s
  EXIT\_ codes) or Ctrl+C in the window. The window holds the program's stop request, so a stop
  between two runs ends its wait.
- Stopped only by `python launch.py stop`, which sets the program's stop request
  (`program_lock.ask_to_stop`, a named event); the program's waiter (`capture.stop_on_request`)
  stops it, and its writer writes what it holds, with no wait to try a refused write again
  outlasting the stop (`CaptureWriter._stop_asked`); the levels loop ends in whatever wait it is,
  each start with a stop of its own (`server.start_terrain_loop`, `server.stop_terrain_loop`). Once
  every task has ended, the Recorder's thread is joined and the lock released (`capture.main`), the
  window prints every line still queued, the log is flushed and the process ends at once
  (`capture.end`, `os._exit`): the interpreter's own end would collect, then free object by object,
  everything the session held, with nothing left to write (`docs/SOURCES.md` python-os-exit,
  python-finalize). Enforced by: `tests/test_program_stop_v1.py`,
  `tests/test_data_path_startup_v1.py`, `tests/test_data_path_writer_failures_v1.py`,
  `tests/test_console_startup_waits_v1.py`.
- Its one socket (`capture.open_sockets`, port 8000 or `ED_CONSOLE_PORT`) serves the pages, the five
  `/api` routes and `/ws` (`capture.serve_console`, `server.app`); the port it holds is written to
  its lock (`program_lock.record_ports`).
- Its log is one file a day, `logs/stream_capture.<date>.log` (`capture.DailyLog`), the newest
  `capture.LOG_DAYS_KEPT` kept, and the same lines show in its window.
- Its memory is collected without a full collection during the session. A full collection stops
  every thread for as long as it takes to visit every long-lived object ("proportional to the total
  number of long-lived objects", `docs/SOURCES.md` cpython-gc-design), and the program replaces
  long-lived objects all session, which is what sets one off. Owner: the program's start
  (`capture.set_collector`, called by `capture.main` before anything large is held) sets Python's
  collector once, the oldest generation never reached (`capture.NO_FULL_COLLECTION`), the young and
  middle generations at Python's own thresholds, and its log line carries the thresholds read back;
  nothing changes them after. One full collection runs after each close of the last option market
  the program was running for (`capture.collect_after_close`, the task `collection`), and its log
  line says how long it took, how many objects it freed and how many it could not free. A close
  before the program's start, a day with no session and a stop have none: a new process holds
  nothing a session left, and a stopped one gives its memory back. When it fails: an unreachable
  reference cycle that reached the oldest generation holds its memory until that collection or the
  next start; the count in the log line is where it shows. Every Schwab REST answer is freed once
  read: httpx2 holds no answer in a cycle through its stream, as httpx did (`docs/SOURCES.md`
  httpx-bound-stream). Enforced by: `tests/test_full_collection_after_close_v1.py`; the answers,
  `tests/test_data_path_rest_one_connection_v1.py`.
- Its timed waits end when they are due. A thread that wants the interpreter waits Python's switch
  interval, 5 ms, before it asks the thread that holds it to let go, and Windows ends a timed wait
  on its timer's next tick, 15.6 ms for a process that asked for nothing finer (`docs/SOURCES.md`
  cpython-gil-timed-wait, windows-timer-resolution): each wait for the interpreter, at an array
  step, a hand-over between threads or an answer from a socket, took a tick. Owner: the program's
  start (`capture.set_timer`, called by `capture.main`) asks Windows for 1 ms ticks for this process
  (`capture.TIMER_MS`), and its log line says so; another system is asked nothing. Measured
  2026-12-29 on this computer, beside one busy thread and beside three: of 1 ms waits, 33 ended in
  half a second as a process starts and 328 to 339 once it asked; one array sum took 15.6 and 62.5
  ms (median) as started, 0.2 and 16.8 ms asked; a matrix frame of SPY's captured day 0.39 and 0.86
  s, then 0.33 and 0.51 s; and the stream's reader at twice the 2026-12-24 open's rate beside three
  pricing threads was 0.25 to 0.28 s behind either way. When it fails: Windows refuses the request
  and the log line says so, and waits end on the default tick. Not known: whether Windows 11 keeps
  the finer timer while the program's window is minimized (Microsoft: then it "does not guarantee a
  higher resolution" to a process that owns a window). Enforced by:
  `tests/test_full_collection_after_close_v1.py`.
- Two parts in one process: the daemon part (Schwab, the bus, the Recorder) and the console part
  (pricing and the page's panels), which reads the daemon's bus in memory
  (`order_flow.streaming._bus_loop`). A crash of either ends both, and the window restarts the
  program.

### 3.2 How they talk

- **Schwab → daemon, stream:** equity quotes, option quotes, both equity books, option books,
  1-minute bars, news (`feed.connection.Connection`, one request per change, each answer matched by
  its request id and recorded in `stream_subscriptions`), on Schwab's one connection a user may hold
  (a second login closes the first, code 12: "Each user may only have one connection open at a
  time"). A request goes in parts, each message as sent filled to Schwab's 65,535 bytes
  (`connection.MAX_REQUEST_BYTES`, `Connection.send_requests`: one byte more and Schwab closes the
  stream, 1009 "Text message too large"; both measured 2026-11-28). The handshake: TLS 1.3 to
  Schwab's own host (not Akamai's edge), then the WebSocket upgrade over HTTP/1.1, the one protocol
  that host offers (measured 2026-12-06); a keepalive ping every 20 s, the stream held dead after
  `connection.DEAD_SEC` with no frame, and a lost one sought again on
  `connection.RECONNECT_BACKOFF_SEC`'s growing waits (`docs/SOURCES.md` rfc-6455-reconnect).
- **Schwab → daemon, REST:** option chains, option quotes, price history and market hours, by the
  chain sweep (`feed/chain_sweep.py`); every request logged once (`schwab_client.log_request`). The
  client is httpx2 under authlib (httpx stays installed only as schwab-py's own, used by its
  sign-in), and it reads no proxy, certificate file or .netrc from this machine's environment
  (`trust_env` off, the operator's setting, 2026-12-06). The handshake: TLS 1.3 (1.2 the least the
  client takes), Schwab's certificate checked against Windows' own trust store (truststore) and its
  name checked (`docs/SOURCES.md` rfc-9325-tls, rfc-6750-bearer), then HTTP/1.1, gzip, on two
  connections kept open (rfc-9112-connections), as many as the requests in flight. HTTP/2 is not
  used: no standard asks a client for it (rfc-9113-http2), it reaches only Akamai's edge, which
  speaks to Schwab's servers without it (akamai-http2), its gain is many requests on one connection
  where two are in flight here, and httpx2 keeps it off as its less robust path (httpx-http2).
  Schwab's edge offers it (100 streams a connection, 32,768 bytes of headers, the same
  8,897-character URL taken). Measured 2026-12-06 from one thread, market closed, httpx2 2.18.0, the
  two in turn, 340 requests and none failed: one at a time, /quotes took 238 ms over HTTP/1.1 and
  257 ms over HTTP/2 (medians of 40 each) and /chains 1,058 ms and 1,111 ms; two /chains at once,
  1,314 ms on two HTTP/1.1 connections and 1,320 ms on one HTTP/2 connection (medians of 30 pairs).
  HTTP/2 is no faster here and does not fail. The 2026-11-28 comparison's resets (15 of 371 streams,
  RST_STREAM PROTOCOL_ERROR, four threads at once) did not come back from one thread, so they are
  laid to its probe: one HTTP/2 connection driven by several threads failed in httpcore itself, the
  library under httpx then (httpcore-shared-pool); a client that sends a reset stream again by
  itself, as Go's does, never shows one (go-http2-retry).
- **Daemon part → console part:** the bus in memory, a LATEST subscription
  (`order_flow.streaming._bus_loop`): each topic's current record as it changes, a chain in parts,
  and each message that is its own item, every trade among them (D3), each applied as taken. A
  record that fails to apply is counted (`apply_failures` on the daemon's status beat, beside
  `tick_failures`) and logged with its traceback, and the next is applied. Enforced by:
  `tests/test_live_push_channel_v1.py`.
- **Console part → daemon part:** a call (`capture.Daemon.console_frame`): the Flow panel's contract
  and each watchlist add or removal, answered by the daemon's `watchlist` record.
- **Program → page:** `/ws` (`live_ui.page_socket`, `live_ui.LiveUiServer`): each symbol's price row
  on every change, every panel the page shows of its ticker (`server.PAGE_PANELS`) at once and again
  when its producer marks it changed (`live_ui.changed`), and the daemon's status every second
  (`live_ui.HEARTBEAT_SEC`), which carries the header's news line (`push.news.news`) on a page's
  first beat and on the first beat after the line changed or the Central day turned
  (`LiveUiServer.mark_news`). A client that stops reading is dropped (`live_ui.PageSocket`); the
  page reconnects. A page another site serves is refused at the upgrade, HTTP 403 and logged: its
  Origin is not the console's own (`live_ui.page_socket`, RFC 6455 §10.2). A frame, symbol or panel
  a page sends that the server cannot take is logged and counted (`page_refused`), and the beat
  carries the socket's counts (`page_socket`). The header shows these with the records not applied
  and the reprices failed, while any is above 0 (`live_ui.left_out_line`, the beat's `left_out`).
  Enforced by: `tests/test_live_ui_daemon_to_browser_v1.py`,
  `tests/test_data_path_silent_price_v1.py`, `tests/e2e/console-sign-in.spec.js`. Each field of each
  typed record the page is sent is in the dictionary with what it holds and its source
  (`docs/served_fields.csv`; enforced by `tests/test_served_fields_v1.py`).
- **Page → program:** HTTP for the page itself, `/api/health`, `/api/build`, `/api/watchlist` (POST,
  DELETE) and `/api/flow-contract`.

### 3.3 Where data lives

- **Daemon memory:** the bus's current records and each ticker's newest whole chain; the watchlist
  (`capture.Daemon.watchlist`); the option rule's order and the Flow panel's contract; each
  service's symbol limit as Schwab last stated it (`feed.connection.Connection.limit`); the price
  rows (`live_market_plane`); the header's news line, the newest `news_store.STORIES_HELD` stories
  (`state/news_store.py`).
- **Console memory:** each symbol's newest book per service and its newest
  `order_flow.state.MAX_TAPE_PRINTS` trade prints (`order_flow.state.OrderFlowState`); the books of
  the last 240 minutes (`order_flow.history.BOOKS`) and the order-imbalance readout, one value a
  second for `calc.order_flow.OF_LEAN_KEPT_SEC` (`order_flow.history.LEAN`), the three dropped
  together at the console's stop (`order_flow.state.clear_all_live_state`); the published levels
  (`state/level_store.py`); the price-level snapshots (`state/price_level_store.py`); the 1-minute
  bars and other price-history series (`state/bar_store.py`); the two newest days' chain captures
  (`state/capture_store.py`); the level crosses (`state/cross_store.py`); each ticker's contracts
  that its chain screens' last build gave values newer than the levels' pricing, each overlaid again
  only when its streamed record or /quotes answer is new (`state/overlay_store.py`); each ticker's
  calls of the Confluence matrix for its newest session and its marked sessions
  (`state/matrix_record_store.py`).
- **`ed.db`** (`db_authority.canonical_db_path`): the stream's tables (D4), written by
  `stream_spine.CaptureWriter`; the chain captures (`complete_chain_captures`), written by the same
  writer (`CaptureWriter.store_capture`); the level crosses (`level_crosses`), written by the same
  writer (`CaptureWriter.store_crosses`); each ticker's price levels as last posted
  (`posted_price_levels`, one row per ticker, replaced at each posting: the program's own, never
  Schwab's), written by the same writer (`CaptureWriter.post`); each move of Gamma Total
  (`total_gamma_moves`, one row per book moved), written by the same writer
  (`CaptureWriter.total_gamma`); each change of a price level's READ (`level_read_changes`, one row
  per change), written by the same writer (`CaptureWriter.level_read`); each call of the Confluence
  matrix (`matrix_calls`, one row per forecast a page was sent of the front expiry, each number at
  full precision, and one per ticker a quarter hour of the regular session where no page was sent
  one; `matrix_view_calls`, one row per forecast a page was sent of an expiry it picked) and each
  session of them marked after its close (`matrix_days`, one row per ticker a session), written by
  the same writer (`CaptureWriter.store_matrix_call`, `store_matrix_view_call`, `store_matrix_day`),
  kept whole and read back at a start (`server._load_stored_matrix_record`) into
  `state/matrix_record_store.py`, which the report card and each row's grade read, never the
  database. Each column of every table is in the dictionary with what it holds, the Schwab field or
  other source of its value, and its writer (`docs/stored_columns.csv`; enforced by
  `tests/test_stored_columns_v1.py`). The console part reads it read-only (`db.EdDB`, SQLite's
  `mode=ro`). Every statement the program and its tools hold is planned by SQLite on the Recorder's
  schema: none sorts the Recorder's rows in a temporary B-tree, and each comparison with a bound
  value is a SEARCH of an index or the rowid (`tests/test_sql_plans_v1.py`, `docs/SOURCES.md`
  sqlite-eqp, sqlite-queryplanner). The schema is changed in one place:
  `stream_spine.SCHEMA_CHANGES` numbers each change since its first form, the database's
  `PRAGMA user_version` is how many it holds, and a start runs each one it lacks, the change and its
  number in one transaction, so a start that ends inside a change leaves the database as it was; a
  database a newer program wrote is refused (`_schema_brought_current`, `docs/SOURCES.md`
  sqlite-user-version). Every start builds each index those statements read through that the
  database lacks (`stream_spine.READ_INDEXES`, `_prepared`), before the Recorder writes, logging one
  an existing table lacked with its statement as it is built. The writer's connection brings
  SQLite's statistics up to date: every table's once its first batch is committed, then those of the
  tables it read when each keep ends and at its stop (`PRAGMA optimize`, `docs/SOURCES.md`
  sqlite-optimize). Its auto_vacuum stays NONE: the pages the keep frees go on a freelist that later
  inserts reuse (2026-12-02: 23.2 GB free of 167.3 GB), and a change of mode would need a VACUUM of
  the whole file with as much again free on disk (`docs/SOURCES.md` sqlite-auto-vacuum).
- **Spill files** (`ed.<ms>.<n>.spill`, beside `ed.db`): the writer's held messages while the
  database refuses writes (D4).

### 3.4 The journey of each kind of data

- **Equity quote.** LEVELONE_EQUITIES → the bus → (a) the Recorder, `stream_quotes_raw`; (b)
  `capture.Daemon._took_quote` → `live_market_plane.record_from_level_one_equity` → the price row
  (`live_price_rows.price_row`) → `/ws` → header, watchlist and every price the pages show (the one
  producer of the live price on screen: `EdShell.paintLivePrice`, the Confluence matrix's price line
  among them), and every panel's calculations from the live price (`push.spot.resolve_spot`); (c)
  the console's intake → the tape and the level-cross check. The last trade's price, size and time
  have one reader, `calc.l1_trade_observation.last_print`. Every page asks for the market context's
  rows with its own ticker's (`live_push.MARKET_CONTEXT`): the header's second row draws all three
  on every page, the volatility index (`live_push.VOLATILITY_INDEX`) first, and the Trade Desk's
  Desk page draws the same rows (§6, decision 11). Enforced by:
  `tests/test_last_print_one_reader_v1.py`, `tests/test_data_path_quote_time_v1.py`,
  `tests/e2e/console-header.spec.js`.
- **Order book.** NYSE_BOOK, NASDAQ_BOOK and OPTIONS_BOOK → the bus → the Recorder,
  `stream_book_raw` (D4) → the console (`order_flow.state.OrderFlowState`, one book per service,
  never combined) → the `book` and `book_heatmap` panels (`push.book.book`, `push/book_heatmap.py`),
  sent again on each book (`server.FLOW_PANELS`). The Liquidity card's order-imbalance readout of
  both books and their aggregate is computed once per book (`calc.order_flow.book_readout`) and kept
  a second at a time (`order_flow.history.LEAN`): (bid − ask) / (bid + ask) over the shares Schwab
  sent at the best 1, 3 and 5 levels, Top 5 the screen's default. A side Schwab sent with no levels
  is empty, never an older book's. Enforced by: `tests/test_data_path_book_time_v1.py`,
  `tests/test_data_path_book_size_v1.py`.
- **Option quote.** LEVELONE_OPTIONS → the bus → the Recorder for kept contracts (D4) → the console
  reads each contract's top of book, Greeks and volume from its bus record
  (`stream_spine.streamed_record`: read on the first read after a message changes the record and
  held in it, `stream_spine.read_streamed`), never a copy → the `contract` and `chain` panels
  (`server.OPTION_PANELS`) and the levels (a reprice, below). A contract's streamed Greeks are one
  set, taken only while all six arrived in this hold (`option_contract.streamed_greek_set`,
  `capture.Daemon.option_record`). Enforced by: `tests/test_data_path_option_quote_time_v1.py`,
  `tests/test_data_path_rest_one_connection_v1.py`.
- **Options Level II** (each contract's resting book and volume, their summary and the options
  lean). One expiry of the published chain with each contract's newest values
  (`push.chain.expiry_asked`, the chain screens' own), each contract's newest OPTIONS_BOOK
  (`order_flow.state.newest_book`) and the live price → the one producer, `calc.option_book` (a
  Calculator: each side's levels summed, the summary over the rows whose call and put both have a
  book, the lean; registered in `docs/derived_register.md`) → the `option_book` panel
  (`push.option_book.option_book`, every text formatted there), sent again on each quote or book of
  the ticker or its contracts (`server.FLOW_PANELS`, `server.OPTION_PANELS`) and each publication of
  its levels (`server.LEVELS_PANELS`). Its lifecycle owner is the order-flow state's books (State)
  and the levels producer's chain; when the OPTIONS_BOOK feed stops, the last books stand and the
  panel says NOT LIVE or OFFLINE with why and the oldest book's time; a contract with no book held
  is "-", never 0. The rows' volumes and their listing are the chain's, so the panel carries the
  levels' verdict and the subview shows it beside the books' own state: a chain no longer delivered
  stands, marked STALE with its time, its age and why. With no live price the window is the chain's
  middle strikes and the subview says so. Read by the Options Level II subview at the selected
  expiry and the Trade Desk's Options Positioning card (its gauge) at the front one. Enforced by:
  `tests/test_option_book_v1.py`, `tests/e2e/console-options-book.spec.js`.
- **The option contracts streamed (the option rule).** `capture.Daemon.pick_options` orders what is
  asked on LEVELONE_OPTIONS and OPTIONS_BOOK: the Flow panel's contract, then every contract of each
  expiry an open page picked (`live_ui.picked`, read by the one rule `strike_rows.expiry_chosen`; a
  new pick is a new selection, so the order moves at once), then every ticker's kept contracts, then
  every contract of the tickers a page shows, then every other ticker's; each ticker's chain in
  `capture.shown_first` order, dealt across tickers. No number of ours caps it: when Schwab refuses
  with its symbol limit (code 19), the order is cut at the limit it stated
  (`feed.connection.Connection.ask`). An expired contract is never streamed. A contract no longer
  held keeps its last quote, marked NOT STREAMED. Its lifecycle owner is the daemon's market
  follower (`capture.Daemon.follow_market`): each chain the sweep delivers is laid out and ordered
  as it arrives, or at its ticker's first price, on the ordering thread (§4), behind no pricing. At
  a start, each watchlist ticker's newest stored chain (`capture.Daemon.take_stored_chains`, read
  once through `server.stored_captures`, the read the console's stored levels share) is laid out the
  same way, so its contracts are asked for as its price arrives, never a chain rotation later (on
  2026-11-20, 3.5 to 8 minutes of no option stream after each start); a chain older than the one
  held changes nothing. While a chain waits its turn there, or its ticker has no price, the
  contracts held stand; a follower that ends ends the program with an error naming it
  (`capture.run`). Enforced by: `tests/test_option_contract_rule_v1.py`,
  `tests/test_capture_store_v1.py`, `tests/test_data_path_one_watchlist_v1.py`,
  `tests/test_data_path_released_contract_v1.py`.
- **Schwab's symbol limit on a service.** Schwab states it in the message of a refusal (code 19:
  "(LEVELONE_OPTIONS=3000, DISCARDED=1362)"; `docs/SOURCES.md`, `schwab-symbol-limit-recorded`),
  read once by `feed.connection.stated_limit` (a `SymbolLimit`, with when it was received). It is
  the service's, not the connection's, and it stands for a day (`LIMIT_STANDS_SEC`), so within the
  day a request past it is not sent again: the connection that hears it holds it
  (`Connection.limit`) and keeps it when it reconnects, and a start reads each service's newest
  statement, with its time, from the record of Schwab's answers (`capture.stored_limits`, from
  `stream_subscriptions`, once, before the connection is built). A day after it was stated, the
  service is asked past it once, the whole order (operator 2026-11-28: once a day, so a limit Schwab
  raises is found): Schwab's refusal states it again and the first that many are asked; taken whole,
  the old limit no longer holds and none is held. A service Schwab has stated no limit for, in the
  rows the record keeps (D4), is asked for the whole order once and Schwab states it; a refusal that
  states another number replaces the one held, and one that states none changes nothing. No number
  of ours is typed anywhere. Its lifecycle owner is the connection: a read of the record that fails
  ends the start with its error (`capture.run`). Enforced by:
  `tests/test_option_contract_rule_v1.py` (a new connection and a restart ask within it, and hold
  the same contracts as a start that knew none), `tests/test_stream_limit_remembered_v1.py`
  (Schwab's recorded answers, and the record's read).
- **Index futures.** LEVELONE_FUTURES and CHART_FUTURES, asked for `capture.INDEX_FUTURES` (/ES,
  /NQ, /RTY) whatever the watchlist holds → the bus → the Recorder (`stream_futures_quotes_raw`,
  `stream_futures_bars_raw`), each item as Schwab sent it (operator 2026-12-25: "Add the futures").
  Each future's `FUTURE_MULTIPLIER` is held as sent (`state/futures_store.py`), and its 1-minute
  /pricehistory candles, asked once per ET date (`ChainSweep.fetch_futures`), are kept with the bars
  (`state/bar_store.py`), no level built of them: the leveraged funds' trade is said against the
  future's normal close (`calc.obligations.funds_share`). A page shows a future typed into its
  symbol box (operator 2026-12-25: "yes i want to be able to pull them up in the app."): its record
  is the plane's row (`live_market_plane.record_from_level_one_future`), live by Schwab's own
  SECURITY_STATUS of it, since a future trades outside the stock market's hours (`not_trading`), and
  its streamed 1-minute bars join its candles (`futbar1m.<key>` → `server._bar_writer`). It has no
  chain here, so each option panel says so, and the watchlist does not take one
  (`capture.A_FUTURE`).
- **1-minute bars and price history.** CHART_EQUITY → the bus → the Recorder (`stream_bars_raw`) and
  the console's bar writer (`server._bar_writer`) → `state/bar_store.py`. A start first reads the
  bars the Recorder kept (`server._load_stored_bars`: the archive's within `STORED_BARS_SEC` of its
  newest, then the live table's) onto the bar writer's queue as the stream's items, each read by the
  stream's one reader (`stream_spine.chart_fields`), so the hold rates count sessions older than
  Schwab's 1-minute history, and then the newest `/pricehistory` answer of each ticker's series the
  Recorder kept (`server._load_stored_price_history`), so the daily candles the prior day's levels
  read are held from the start. The bar writer writes that read-back first and then says so
  (`server.SERVICES.read_back`), and the levels loop builds no price levels before it, as a bank
  recovers its books from its journal before it opens; the stored chains, whose levels read no bar,
  are priced at once. Measured at the 2026-11-29 16:58 start: the read-back written 28 s after it
  was queued, while the daemon's own first answers and the pages' sockets ran beside it (its own
  work alone, 8 s) (`tests/test_data_path_startup_v1.py`,
  `tests/test_data_path_stored_sessions_v1.py`). The chain sweep asks `/pricehistory` for the 10
  series of `chain_sweep.PRICE_HISTORY`, each when due (`ChainSweep.series_due`), before the chains,
  ticker by ticker, a ticker a page shows before each other one (`ChainSweep.candles`, which reads
  the pages' tickers before each ticker's history, so one selected while the round is asked has its
  own next) → the bus (`pricehistory.<ticker>.<series>`) → the Recorder (`stream_pricehistory_raw`)
  and the bar writer. Asked from a start date, Schwab answers 1-minute bars back about 48 days and
  the 5-, 10-, 15- and 30-minute bars back about 260 days, whatever start is asked (SPY, measured
  2026-11-28: from 10-12 and from 03-13). A bar is checked once (`server._schwab_bar`); no bar built
  from quotes enters the bar store. → the `bars`, `liquidity` and `desk` panels
  (`server.BARS_PANELS`): once everything that arrived together is written, each ticker's pages are
  told once (`server._write_streamed_bars`, one hand-off to the pages' loop per ticker, never one
  per bar: a start's read-back of about 100,000 bars, one hand-off each, wrote the loop's wake-up
  socket for every bar and was held 10 to 82 s). Enforced by: `tests/test_bars_from_stream_v1.py`,
  `tests/test_data_path_pricehistory_v1.py`,
  `tests/test_data_path_rules_v1.py::test_d5_a_start_asks_every_tickers_price_history_before_any_chain`,
  `tests/test_data_path_rules_v1.py::test_d5_a_ticker_selected_while_the_price_history_is_asked_has_its_own_next`.
- **The forming bar.** Each price row (the equity quote, above) → `calc.forming_bar.next_built`,
  called as the row is written (`live_market_plane.record_from_level_one_equity`), the plane holding
  each ticker's built minutes (`live_market_plane.built_minutes`, the newest `forming_bar.KEPT`) →
  the `forming` panel (`push.bars.forming`): each built minute Schwab has not sent its CHART_EQUITY
  bar for (a held minute as new or newer drops it), rolled up to the chart's timeframe with the
  minutes held in its bar (`push.bars.chart_bars`); the daily chart's is today's pushed candle. Its
  open, high, low and close move with each trade; its volume is not built ("-", no volume bar) until
  Schwab's CHART_EQUITY bar for the minute brings it (the operator's decision). Sent with each price
  row (`server.PRICED_PANELS`), for the ticker on screen only, and carried in each `bars` answer at
  the same instant (`push.bars.bars` `forming`), so a new bar never reaches a chart without the
  newest bar as it stands (two frames would let a paint fall between them, showing Schwab's partial
  bar); the chart draws the carried bars with the answer's bars in one call (`ed-tv-chart.js`
  `setBars`) and each later one over the newest (`forming`, Lightweight Charts `series.update`). Its
  lifecycle owner is the price row's writer: a feed that stops leaves the bar as it was, with its
  last trade's time; the program started within a minute builds none for it. Enforced by:
  `tests/test_forming_bar_v1.py`, `tests/e2e/console-forming-bar.spec.js`.
- **Reference levels** (prior day, extended hours, opening range, VWAP, value area). Producer
  `server._publish_price_levels`, from the bar store's bars once a ticker for each batch the bar
  writer takes (`server._write_streamed_bars`), for the market's session
  (`time_et.market_session_date`), reading every bar from the prior session's regular open as
  Schwab's /markets sent it (`calc.liquidity_value_engine.levels_start`; a prior session whose bars
  do not cover that window is disclosed as partial) → `state/price_level_store.py` → the `levels`
  panel (`push.levels.levels_payload`) and the liquidity zones
  (`push.liquidity.liquidity_snapshot`). The `levels` panel and the liquidity zones are sent again
  with each price row (`server.PRICED_PANELS`), since each level's distance and each zone's side are
  from the live price. What the Trade Desk chart draws from them is served whole: the prior
  session's value area band (`prior_value_area`), the VWAP's words (`vwap_text`) and the volume
  profile's POC label (`volume_profile.poc_text`). Both panels serve the snapshot's time and age
  with its levels, and the two as one phrase (`push.levels.snapshot_stamp`, `time_et.when_age`), and
  every screen that draws them shows both: the Levels view in its two homes, Key Levels' reference
  levels, the zones chart, Right Now's Frame and the Desk's LEVELS pill, which draws the phrase and
  is toned by the snapshot's served state (`snapshot_state`: whole, degraded, or none published).
  Each changed snapshot is posted to the Recorder, which replaces the ticker's row of
  `posted_price_levels` with it (`server._post_price_levels`, every slot as
  `calc.liquidity_value_engine.posted_snapshot` keeps it; the builds and their postings one at a
  time, so the row is the newest), as a bank keeps each account's posted balance beside its journal.
  A start holds each row before the bar writer starts, for its own session
  (`server._load_posted_price_levels`, `state.price_level_store.hold_posted`), so a page that
  connects shows the last posted levels at once, with their time and age, and only while that is the
  market's session: a Monday start never shows Friday's as Monday's. The bar writer's first build
  from the bars replaces it, the reconciliation; until then the hold rates, counted from bars that
  may be part of the record still read back, are "-" with why (`state.price_level_store.posted`,
  `push.liquidity.held_counts`). The levels loop counts them, once per input, on its own thread at a
  start and after each session's close (`server._count_holds`, `push.liquidity.count_holds`); each
  session is counted once and its counts kept, so a close counts that session alone
  (`state.price_level_store.materialize_hold_counts`); a page reads the counts held and never
  counts: a count takes seconds. The lifecycle owner is the producer: with no Recorder running a
  posting is logged, not made, and the next start shows the levels once built; a row of a shape this
  program does not read (posted by an earlier one) is logged and not held. Enforced by:
  `tests/test_posted_price_levels_v1.py`, `tests/test_e2e_panels_two_day_v1.py`,
  `tests/test_data_path_snapshot_time_v1.py`, `tests/e2e/console-gamma-levels.spec.js`,
  `tests/e2e/console-gamma-heatmap.spec.js`, `tests/e2e/console-trade-desk.spec.js`.
- **Option chain.** The chain sweep (`chain_sweep.ChainSweep`, on its own thread) asks each
  watchlist ticker's expiration chain with every chain, then `/chains` per expiry (`range=ALL`;
  Schwab's gateway, Apigee, refuses an answer over about 10 MB with 502 "Body buffer overflow",
  SPY's first 23 expiries answered and 24 refused, $SPX's 14 and 15, measured 2026-11-28) with every
  chain while its options trade and once more after the ticker's option close
  (`ChainSweep.fetch_chain`): an exchange may list a series during the session (`docs/SOURCES.md`
  sec-34-60365, cboe-rules-4-5-4-7), so the contract list is as live as the rotation; the open
  interest in each answer is the prior trading day's. `schwab_client.REQUESTS_AT_ONCE` of its
  `/chains` and `/quotes` requests are with Schwab at a time, the next sent as an answer is taken
  (`ChainSweep.send_quotes`), and a request answered 429 is sent again at once, then after 1 and 2
  seconds (`chain_sweep.REFUSED_WAITS_SEC`), keeping its place meanwhile, so the rate falls to what
  Schwab takes (`chain_sweep.asked_again_if_refused`). A chain is asked while the option windows of
  Schwab's /markets answer are open (`ChainSweep.chain_due`), and once more after the close. The
  rotation is sorted, a ticker a page shows before each other one (`ChainSweep.rotation`). Greeks
  are never the chain's (Schwab rounds them): a streamed contract takes the stream's, every other
  one its `/quotes` answer, a GET of as many symbols a request as the measured URL holds
  (`schwab_client.quotes_batch`, `QUOTES_URL_MAX`; Schwab's POST /quotes, which its spec lists no
  operation for, answers at most 100) (`ChainSweep.send_quotes`), each answer to the console at once
  (`order_flow.state.push_rest_quotes`): every answer, since each carries its own contracts (D3),
  and a contract keeps the answer received last. Each contract is read once
  (`option_contract.read_chain`, in `chain_sweep.chain_messages`) → the bus in parts of
  `chain_sweep.CHAIN_PART_CONTRACTS` → the console (`order_flow.streaming.assemble_chain_part`; a
  chain missing a part is never priced) → `server._on_chain` → the pricing thread. At a start,
  before the first round, the sweep takes each ticker's newest whole fetch of the ET day from
  Schwab's answers as recorded (`ChainSweep.take_recorded`; `rest_expirations_raw`,
  `rest_chains_raw`, `rest_quotes_raw`), through the functions a live answer goes through, with the
  time of its own fetch: the last fetch in the record is left out, for the stop may have cut it, and
  a contract with no recorded quote takes the stream's Greeks or is asked for. The levels are judged
  by the record's own round until this run has timed one. Without it a ticker read CLOSE, on
  yesterday's open interest, until its turn (2.5 to 5.5 minutes after the start of 2026-12-30 11:11
  CT; all five read back in 13 s, alone). The first chain begun at or after a ticker's option close
  each day (`chain_sweep.capture_slot`) is the close capture: the Recorder commits it
  (`CaptureWriter.store_capture`) before the console hears of the chain, and it is never replaced.
  One the Recorder holds past `chain_sweep.CAPTURE_WAIT_SEC` goes to the console as no capture; the
  sweep keeps it (its owner: `ChainSweep.publish_held`, on each pass of its loop and before each
  ticker of a rotation), and once the Recorder commits it publishes the same chain again as the
  capture, which the console keeps (`server._on_chain`), or gives its window back to the window's
  next chain once the Recorder refuses it. A sweep that ends ends the daemon, and the next start
  reads the stored capture. A non-200 answer fails that ticker's chain with its reason and the next
  request goes at once, but to an endpoint Schwab answered with a server error (5xx), or that gave
  no answer: that one waits first, 1 s doubled for each in a row up to 30 s, with jitter, counted
  from the answer or from when the unanswered request left, until its first other answer (its owner:
  the one session, `schwab_client.OneRefreshSession._paced`, `_took` and `_failed`; the program's
  stop ends every wait, `capture.OneSchwabClient.end_waits`). Enforced by:
  `tests/test_chain_history_v1.py`, `tests/test_data_path_rest_one_connection_v1.py`,
  `tests/test_data_path_capture_whole_v1.py`, `tests/test_data_path_records_stand_v1.py`,
  `tests/test_canonical_gex_input_validity_v1.py`, `tests/test_capture_store_v1.py`,
  `tests/test_data_path_rules_v1.py`
  (`test_a_403_from_schwabs_edge_reaches_the_console_and_the_next_ticker_is_asked_at_once`).
- **Levels** (walls, flip, GEX, vanna, charm, max pain). One producer, `server._publish_levels`,
  called only on the pricing thread (`server._price_chain`): for each delivered chain, for a reprice
  at most once a second (`server.REPRICE_EVERY_SEC`) while a page shows the ticker and its quotes or
  contracts tick, and at startup from the newest stored captures (`state.capture_store`) →
  `state/level_store.py` → the panels of `server.LEVELS_PANELS`, marked changed by
  `server._levels_changed`. The prior day's levels are its stored close capture's, computed once: a
  delivered chain never waits for the stored captures to be read, which is done in a process of its
  own beside the pricing (`server.stored_captures`), and the prior day is added to the published
  levels then (`server._read_captures`). Streamed values are laid over the chain
  (`calc.math_exposure_core.overlay_contract`), each contract from its streamed record or /quotes
  answer (`overlay_sources`); the levels keep what each was laid from
  (`PublishedLevels.overlaid_from`), so a reprice lays again only a contract whose record or answer
  is new since (`overlay_newest`). After the ticker's option close the chain is valued at that close
  (`time_et.valuation_instant`) and the close values stand until the next open. The verdict
  (`push.verdict.terrain_staleness`): LIVE, CLOSE, STALE past two of the sweep's rounds, or NOT
  LIVE, with the levels' time and age. Each panel that serves the levels' values serves that verdict
  with them and its screen shows it as its badge: Key Levels, the heatmap, GEX by strike, Vanna and
  Charm by strike, the Chain, Strike Detail, Contract Specifications, Options Level II, the Levels
  view in its two homes, the zones chart (its zones hold the option levels) and Right Now's Frame,
  Confirm and migration (`tests/test_vanna_charm_by_strike_v1.py`, `tests/test_option_book_v1.py`,
  `tests/test_e2e_panels_two_day_v1.py`, `tests/e2e/console-options-vanna-charm.spec.js`,
  `tests/e2e/console-options-book.spec.js`, `tests/e2e/console-gamma-heatmap.spec.js`,
  `tests/e2e/console-gamma-levels.spec.js`, `tests/e2e/console-trade-desk.spec.js`). Enforced by:
  `tests/test_instant_ui_blockers_a_v1.py`, `tests/test_one_levels_producer_v1.py`,
  `tests/test_data_path_silent_price_v1.py`, `tests/test_data_path_startup_v1.py`,
  `tests/test_data_path_confluence_v1.py`, `tests/test_rest_quotes_reach_the_levels_v1.py`,
  `tests/test_data_path_chain_spot_v1.py`, `tests/test_data_path_charm_side_unknown_v1.py`.
- **Served words.** A state the program serves is served with the words the screen shows for it,
  from one table where the frame is built: the regime (`regime_text`:
  `calc.terrain_read.REGIME_TEXT`), the price's side of the flip (`flip_relation_text`), a level
  move's level and where the busiest strikes sit against the walls (`level_text`,
  `busiest_vs_walls_text`: `push.strikes`), where a tape print landed (`landed_text`:
  `history.LANDED_TEXT`), a chain answer's scope (`chain_scope.kind_text`: `push.chain.SCOPE_TEXT`),
  a venue of the Liquidity card (`name`: `push.book.VENUE_NAMES`), the value area's and the VWAP's
  relations (`value_state_text`, `vwap_relation_text`: `push.liquidity`), a contract's side
  (`putCall_text`: `push.contract.SIDE_TEXT`), the option stream's badge for a contract
  (`subscription_text`, with `subscription_active` for its tone:
  `app.options.order_flow.streaming`), a tilt as running text says it (`side_word_text`, beside the
  headline's `side_word`: `calc.order_flow.TILT_WORDS`; with no tilt, the book's state that is why,
  ONE-SIDED, NO BOOK or NO LEVELS: `calc.order_flow.STATE_WORDS`, so the Desk's strip says what the
  Liquidity card says), and a zone list that lists none (`no_zones_text`:
  `push.liquidity.NO_ZONES_TEXT`). A choice of what a screen draws is served the same way: each
  level says whether the zones chart draws it as a reference line (`reference_line`:
  `push.levels.REFERENCE_LINE_FAMILIES`). The page draws them and holds no table from a served state
  to words; a table from a state to a colour, a tone or an arrow is drawing and stays on the page.
  Enforced by: `tests/test_positioning_migration_v1.py`, `tests/test_options_flow_tape_v1.py`,
  `tests/test_chain_api_v1.py`, `tests/test_liquidity_readout_v1.py`,
  `tests/test_one_levels_producer_v1.py`, `tests/test_trade_desk_served_v1.py`,
  `tests/test_data_path_liquidity_zero_v1.py`, `tests/test_options_order_flow_api_v1.py`,
  `tests/test_options_order_flow_production_v1.py`,
  `tests/test_data_path_silent_subscription_v1.py`,
  `tests/test_liquidity_snapshot_spot_identity_v1.py`, `tests/test_e2e_panels_two_day_v1.py`,
  `tests/e2e/console-trade-desk.spec.js`, `tests/e2e/console-options-flow-tape.spec.js`,
  `tests/e2e/console-gamma-asof.spec.js`, `tests/e2e/console-liquidity-card.spec.js`,
  `tests/e2e/console-gamma-heatmap.spec.js`, `tests/e2e/console-confluence.spec.js`,
  `tests/e2e/console-gamma-flow.spec.js`; that no page script holds such a table: no machine check,
  ENF-12.
- **Price relations.** Each level's distance and side from the live price, the walls' state and the
  side of the flip are computed when served, at the live price
  (`calc.terrain_engine.price_relations`, `calc.terrain_read.level_side`). The price itself, its
  trade time and whether it is live have one producer, the price row (`live_price_rows.price_row`):
  no panel serves a copy of them, and the page draws them, and the mark beside every value computed
  from the price, from that row alone (`EdShell.paintLivePrice`, `EdShell.livePriceMark`; a chart's
  price line, `EdShell.livePriceSaid`), its age counting with each beat; a watchlist row is drawn
  the same way from its own symbol's row. While the published levels are not live,
  `server.refresh_not_live_pages` tells their pages to read them again each minute so their age
  keeps counting. Enforced by: `tests/test_level_crosses_wire.py`,
  `tests/test_trade_desk_served_v1.py`, `tests/test_page_one_faucet_v1.py`,
  `tests/e2e/console-confluence.spec.js`, `tests/e2e/console-gamma-levels.spec.js`,
  `tests/e2e/console-trade-desk.spec.js` (the Desk's and the Zones map's price lines),
  `tests/e2e/console-gamma-heatmap.spec.js` (the gamma chart's head and line, a watchlist row).
- **Heatmap cells.** The `surface` panel (`push.surface.gamma_surface`): every listed strike a row,
  each cell the book's value for its strike and expiry; a cell with no value is None, drawn "-". Its
  streaming words come from `push.surface._stream_coverage`. The grid is built from the ticker's one
  pricing when a page first asks its heatmap or its chain, where the panel's frame is built
  (`server._published_surface`, `PublishedLevels.surface`), never as the levels are published: the
  matrix reads no grid. Enforced by: `tests/test_data_path_heatmap_absent_v1.py`,
  `tests/test_gamma_surface_freshness_v1.py`.
- **Strike windows.** Every per-strike panel shows the rows `calc.terrain_engine.strike_window`
  picks: Auto 11 strikes, Wider 23, All every one, centred on the strike nearest the live price or
  the strike the operator panned to; with neither, the middle of the chain, with the note
  `push.strike_rows.WINDOW_NO_PRICE`. The page sends the scope and pan and picks nothing: the scope,
  the centre (a strike, or null to follow the price) and the shift with every window
  (`EdShell.windowParams`). A request that names no centre is answered with why, never read as one
  that follows the price (`push.strike_rows.window_asked`). Enforced by:
  `tests/test_vanna_charm_by_strike_v1.py`, `tests/test_option_book_v1.py`.
- **One expiry choice.** The strike views follow the expiry the operator picks in the one expiry
  dropdown (the page's `expiryFilter` in `static/js/ed-core.js`, sent as `expiry` by
  `EdShell.windowAtExpiry`), shown on the Options and the Trade Desk bars: the heatmap, GEX by
  Strike, the Chart's GEX, DEX and OI profiles, Vanna and Charm by strike, Right Now's migration,
  and Options Level II and the Desk map's options lean (an expiry each, so none chosen is the front
  one, as on the chain screens: `push.chain.expiry_asked`), and the Confluence matrix (one expiry,
  so none chosen is the front one, `calc.terrain_engine.front_expiry`, as on the chain screens:
  `push.confluence.confluence_payload`). A listed expiry's rows are its contracts alone, by Schwab's
  expirationDate (`calc.terrain_engine.expiry_strike_rows`, from the one pricing of the whole book
  when a panel asks them, its charm the expiry's own charm map); All Expirations (null) is the whole
  book; an expiry the chain does not list is answered with why, never another expiry's rows
  (`push.strike_rows.rows_of`). One rule reads the expiry a request asks for, for every panel that
  takes one (`push.strike_rows.expiry_chosen`): a request that names no expiry is answered with why,
  never read as one whose expiry is null. The migration compares the same expiry on the prior day;
  where that day did not list it, no strike is compared and the migration says why. No fixed DTE
  bucket of ours stands in for the choice. The walls, the flip and their moves since the prior close
  stay the whole book's: they are defined over every contract, and Key Levels says so beside a
  chosen expiry in the served words (`server.PAGE_WORDS` `scope_all_expiries`). A frame produced for
  an expiry other than the one asked is not drawn (the page's panel gate, `static/js/ed-core.js`),
  and the ticker shown, chosen again, keeps the choice. Enforced by:
  `tests/test_strikes_follow_the_expiry_v1.py`, `tests/test_vanna_charm_by_strike_v1.py`,
  `tests/test_data_path_confluence_v1.py`, `tests/e2e/console-gamma-controls.spec.js`,
  `tests/e2e/console-gamma-heatmap.spec.js`, `tests/e2e/console-trade-desk.spec.js`,
  `tests/e2e/console-options-vanna-charm.spec.js`, `tests/e2e/console-confluence.spec.js`.
- **The Confluence matrix's levels and distances.** The matrix marks only the key levels
  (`push.confluence.KEY_OPTION_LEVELS`, `KEY_SAME_DAY_LEVELS`, `KEY_SESSION_LEVELS`, defined in
  `docs/derived_register.md` "Confluence key levels"): Gamma Flip, Gamma Call, Gamma Put, Gamma
  Total and OI Pin from the published levels, their same-day copies only when the chosen expiry
  settles that day, and VWAP and the prior close from the session's price levels; each inside the
  strikes shown a tag on the row of the strike nearest its price, its own price on it and its hold
  rate on hover, the rest listed above or below. Each strike and each level carries its distance
  from the live price in points and in the expiry's implied moves (σ), one producer
  (`calc.confluence_composite.distance`). Enforced by: `tests/test_matrix_key_levels_v1.py`,
  `tests/test_data_path_confluence_v1.py`, `tests/e2e/console-confluence.spec.js`.
- **The Confluence matrix's readings.** One expiry's strikes, read left to right by importance
  (matrix decisions 59 to 66): the pressure near the price (`calc.confluence_composite.pressure`: a
  standing and an active score, each the mean of its inputs' ranks among the strikes within one
  implied move of the live price and the rows shown, and the look-back's order imbalance); the price
  and levels; the gamma there (`calc.math_levels.expiry_gamma`, for the shown expiry alone at the
  levels' valuation instant) and today's hits (`calc.liquidity_value_engine.visits`); the positions
  (net GEX, open interest, its change since the prior day's capture, DEX); charm, vanna and
  volatility; and the look-back's volume, volatility change, bought less sold and hedging flow
  (`calc.option_window`). The table leads with what must trade (operator, messages 172 to 183;
  `calc.obligations`): the hold score (in dollars of stock, no weights:
  `calc.obligations.hold_scores`), each strike's touch score (the odds of a touch by the close and
  within 15 minutes against the plain odds, and of a hold once touched, est.:
  `calc.obligations.touch_scores`, every odds read from one run of the read's model,
  `calc.obligations.read`: the price simulated to the close on the expiry's smile, Schwab's
  volatility at every strike, `push.confluence._smile`, with the dealers' gamma at each strike a
  path crosses, the Bayes level of the session's own minutes, each minute and step at its time of
  day's usual share of the variance (`calc.obligations.variance_clock`), and the net hedging flow's
  drift (the dealers' unwind of the expiries that settle at the close made as each contract's delta
  runs to its end, `calc.obligations.unwind_by_time`, the rest of their part evenly over the time
  left, the leveraged funds' part evenly over the session's last 30 minutes, inside them only what
  is still to make of it, `calc.obligations.funds_ahead`: `calc.obligations.drift_parts`,
  `calc.obligations.drift_when_said`), `calc.read_model`; the first view's table is the strike, this
  score, why, and its key levels, every other column past it, operator, message 282), the dollars to
  get through each strike and its read, the dealers' trade there, what the market trades for a move,
  the amplifier, the delta decay to the close, the settling expiry's unwind and the vanna trade;
  over the headline, the net by the close, the pressure score and the ledger
  (`calc.obligations.summary`); the close is the next regular close (`calc.obligations.horizon`): in
  a regular session today's, from now; with the market closed the next session's, from the levels'
  own valuation, named in the heading, the 15-minute odds a dash (operator 2026-12-13); over the
  table, Now beside Ahead, to the close, with the close's lean and the move left
  (`calc.obligations.ahead`), the strike the price is more likely to touch first of the two beside
  its own, with its odds and the strike that proves it wrong (`calc.obligations.target`, est.), the
  expected range's place along its bar (`calc.confluence_composite.map_scale`,
  `push.confluence._ruler`), and each amplifier's shade (`calc.obligations.obligation_cells`); the
  page is the picture the operator agreed 2026-12-26: a band of eight short cards over one heat
  table, a strike a row, every cell shaded by one rule against its column's largest value among the
  strikes shown (the peaks served with the rows, `push.confluence._shown_peaks`; the shade drawn by
  `EdDraw.heatFill`), with where a move stalls or speeds up (`calc.obligations.path_marks`) and the
  gamma squeeze conditions in place on each side (`calc.obligations.squeeze`); under the band, which
  way each of four independent readings points with its dollars, none weighted
  (`push.confluence._agreement`: what must trade by the close, Schwab's stock trades of the last
  minute, the day's option flow, and the dollars resting to buy less to sell on Schwab's stock
  books, `calc.order_flow.resting_dollars`). Every View draws this one page (operator 2026-12-14).
  The dealers' gamma, vanna, decay, unwind and regime here are the morning's open interest moved by
  the day's option trades, est. (`calc.dealer_position`), so the regime can differ from the levels
  screens', which read the open interest alone; the whole matrix is sent again with each of the
  ticker's price rows (`server.PRICED_PANELS`; operator 2026-12-24) and with each quote, trade and
  book of its option contracts (`server.OPTION_PANELS`). Each strike also carries what the option
  stream last sent of its contracts: the quoted size, net (`calc.option_window.quoted_net`: every
  exchange's size at the best prices from the contract's option book in force, `book_in_force`, else
  the one quote's BID_SIZE less ASK_SIZE, the call's and the put's), and the trade Schwab timed
  newest (`calc.option_window.newest_trade`), read as the customer's side, est., and served aged
  once Schwab's time of it is more than 30 seconds old (`calc.obligations.TRADE_AGED_SEC`, the
  operator's limit, 2026-12-26: the page draws it amber and unshaded); its volume over open interest
  and its contracts bought less sold with the calls and the puts apart; the change in its skew over
  the look-back (`calc.confluence_composite.skew_change`); and its net gamma over every expiry, the
  levels' own per-strike number (`push.confluence._whole_book`). Enforced by:
  `tests/test_matrix_now_cells_v1.py`, `tests/test_data_path_confluence_v1.py`,
  `tests/test_dealer_position_v1.py`, `tests/test_matrix_look_back_v1.py`,
  `tests/test_matrix_obligations_v1.py`, `tests/test_matrix_closed_market_v1.py`,
  `tests/e2e/console-confluence.spec.js`.
- **The option look-back record.** LEVELONE_OPTIONS → the bus → the console's intake →
  `OrderFlowState._take_record`: for each contract, at the first message of each minute by Schwab's
  time (the minute Schwab sent it, never the one it reached us; operator, message 584), its volume,
  volatility and running totals of bought, sold, unknown and hedging flow in force before it (a
  value is taken when its stamp is new against the version taken before, `stream_spine.brought`,
  however many messages the reader merged; each rise of TOTAL_VOLUME one step, read by the trade its
  message brought, the trade's item (D3), against the quote in force then,
  `calc.option_window.step_totals`; a rise with no trade of its own is unknown). Its lifecycle owner
  is the order-flow state: a record begins at a contract's first message of the ET day, takes every
  message after it, and is begun again on the next day, so a window reaching before its first
  message is "-", never a part. A start restores it as it stood (AGENTS.md rule 6): once a minute,
  when the console's reader has taken every message published, the order-flow state hands the
  Recorder a checkpoint (`OrderFlowState.checkpoint`, written to `lookback_checkpoints`: each
  contract changed since the last one, its minutes added and its newest values in
  `look_back_changes`, as columns of numbers stored as their arrays' own bytes (`state._columns`,
  `stream_spine.look_back_changes_blob`), and the version of its record it last took, its seed, in
  `look_back_seeds`); a start reads the day's checkpoints an hour a step (`db.each_stored_block`,
  never a row a step, which gives up Python's lock at every row) and their changes in bulk
  (`capture.restore_look_back`, `state._restored`), first and alone, before the console's reader of
  the bus, the program's other services and the Schwab connection start (`capture.serve_console`,
  `streaming.restore_records`), and replays the option messages the Recorder kept from the newest's
  cut until the start through the one intake (`OrderFlowState.take_look_back`), each read against
  its contract's record as it stood, begun from its seed, read from the checkpoint the contract last
  changed in only once the replay reaches a message of it (`capture._seed`). A checkpoint written in
  another form (the program before 2026-12-29 kept each contract's own lists, as JSON) is passed
  over, and the log says so. No version of this run is taken until the replay has ended, so none is
  merged into a newer one behind the restore. It runs alone because each checkpoint it decodes gives
  up Python's lock, and the replay waits for it back behind every busy thread: measured 2026-12-30
  on that day's 302 checkpoints, read only, 0.7 s alone and 67 s beside two busy threads, and the
  start that ran it on a thread beside the stored chains, the bar writer and the main thread's own
  reads logged 19.4 s, holding the lock for 3.5% of the samples of its first 40 s. Measured on
  2026-12-01's first hour (2,104 contracts, 4.7 million messages): a checkpoint 0.27 MB stored, 65
  ms of the reader's time (at most 244 ms) a minute. After it, the same start brings back the
  stocks' quote steps, READs and trades of the day. Every `STOCKS_KEPT_SEC` (300 s) a checkpoint
  keeps them whole in `look_back_stocks` (`OrderFlowState.stocks_kept`), only from a program whose
  own start made them the day's, with no READ's change waiting for the Recorder; a start begins from
  the newest of its ET day (`OrderFlowState.restore_stocks`) and replays the LEVELONE_EQUITIES
  messages the Recorder kept after its cut through the one intake (`capture.replay_quotes`,
  `OrderFlowState.take_recorded_quote`), and with none kept the day's from its midnight in ET.
  Measured on 2026-12-29's record, read only (168,668 quotes): the records taken to a cut 5 minutes
  before a start were kept in 74 to 111 ms, 0.99 MB stored, and the start from them was whole in
  0.14 to 0.23 s (619 quotes replayed), every value of the six stocks the same as the program that
  took the whole day; the day's replay from midnight took 54 to 189 s in that day's five starts. So
  the price response the matrix's Now panel reads against the day's minutes (`calc.quote_flow`) is
  the day's, not the run's (operator 2026-12-14); the stocks' own versions are taken once that
  replay has ended. The options' restore runs first because it is the one read back in seconds
  (operator 2026-12-29: "the look back should be a few seconds"). Measured on 2026-12-29's record,
  read only, beside the live program (936 checkpoints, 121 MB stored, 11,002 contracts, 1.64 million
  kept minutes): kept as each contract's own lists in JSON and added one by one, the checkpoints
  took 81 to 91 s of the restore's own work, and that day's four starts logged 147 to 280 s for them
  beside the program's busy threads, after 124 to 189 s of the stock replay (126 to 151 thousand
  quotes, each taken through the READ's own steps); kept as columns and read in bulk, the same
  records, every value of all 11,002, are restored in 7.3 to 7.6 s, 3 s of it unpacking, in the same
  121 MB. SQLite commits each checkpoint whole or not at all, so one a crash cut short is not there:
  the one before it is read, and a minute more replayed (`docs/SOURCES.md` sqlite-atomic-commit);
  with no checkpoint of the day, or a restore that fails, the records begin with the start. Each ET
  day's checkpoints are a chain of their own, each adding to the one before; one that adds to a
  checkpoint not in the record (a row the database refused, kept in `stream_write_failures`) is
  passed over with each after it, and the log says so: the start replays every message since the
  last one in the chain, so no minute is missing. The checkpoints are kept five sessions, by the
  daily keep (`stream_spine.KEPT_BY_TIME`; the operator's yes, message 542). A reconnect of Schwab's
  stream keeps it: Schwab's counts run on, so the window's volume stays exact, and the gap's trades
  arrive as one rise of volume, of which the last trade's own contracts have a side and the others
  none, as in any rise Schwab merges (on SPY's same-day expiry of 2026-12-09, 89% of the volume came
  in rises larger than their last trade). When the stream stops, the newest values stand and the
  header says OFFLINE. Read by the matrix (`push.confluence._looks`) over the look-back the page
  picks. Enforced by: `tests/test_matrix_look_back_v1.py`, `tests/test_look_back_restart_v1.py`.
- **Tape.** Every trade Schwab sends on LEVELONE, equities and options, reaches the tape: each
  message that brings one is its own item to the console (D3), taken in order however late, and the
  tape's prints come from these items alone, never from a record a later message made. A print is
  such an item whose last trade (time, price, size) differs from the print kept before it (derived
  register, "A print on the tape"): a subscription's whole record restating the held trade is none.
  Each print is kept with the quote in force when it traded
  (`calc.l1_trade_observation.quote_in_force`, taken once, in
  `app.options.order_flow.state.OrderFlowState.push_level_one`): the newest bid and ask Schwab timed
  (QUOTE_TIME_MILLIS) at or before the trade (TRADE_TIME_MILLIS) and on its ET date. Schwab's update
  carries a trade with the quote that followed it ("quotes may be recorded ahead of trades that
  triggered them", Lee and Ready 1991), so that quote is the update's own only when Schwab timed it
  no later than the trade; otherwise it is the quote the update replaced. The trade's item holds
  both as they stood when it came (D3), so a print the console takes after later quotes is read
  against them. A quote of an earlier ET date is not in force: the market closed between them (no
  window Schwab's /markets sends crosses midnight ET). A print with no such quote has no bid and
  ask: where it landed is unknown and it is unsigned, never read against a later quote. Each print
  is signed by Lee and Ready against that bid and ask (`calc.l1_trade_observation.trade_sign`),
  marked estimated; an unsigned print is no value, with its share served beside each sum. The
  options tape (`push.tape.tape`) lists the newest trade first by Schwab's trade time, each with
  that bid and ask and where its price landed against them. Enforced by:
  `tests/test_tape_lee_ready_v1.py`, `tests/test_options_flow_tape_v1.py`,
  `tests/test_quote_in_force_v1.py`, `tests/test_l1_trade_observation_v1.py`.
- **Level crosses.** On each streamed equity quote (`server._on_stream_tick`) the four levels of
  `server.CROSS_LEVELS` (Gamma Flip, Gamma Call, Gamma Put and Gamma Total) are checked for a cross
  between the previous and the new price (`calc.terrain_read.crossed`). Each price's crosses are
  stored by the Recorder first (`server._log_level_crosses`, `CaptureWriter.store_crosses`,
  `level_crosses`); a cross the Recorder refused is logged and not held. One it holds past
  `server.CROSS_WAIT_SEC` is logged and kept (its owner: `server._hold_answered_crosses`, on the
  pricing thread at each of the daemon's beats), and once the Recorder answers it is held as one
  committed in its wait, or, refused, logged and not held; a Recorder that dies answers each one it
  had not committed refused (D4), but one it left in a spill file, which the next start writes and
  reads. Held in `state/cross_store.py`, each in its place by its time, and served by the `desk`
  panel (`push.desk.desk_events_payload`, window `push.desk.DESK_LOOKBACK`), which counts its items
  as the queue's heading says it (`items_text`, 0 for none) and counts and words the chart's markers
  before the first bar of the span its chart asks (`markers_off_chart`, the `bars` panel's
  `push.bars.chart_bars`). Enforced by: `tests/test_level_crosses_wire.py`,
  `tests/test_trade_desk_served_v1.py`.
- **Leveraged funds.** The chain sweep asks `GET /quotes` once each ET date for the listed leveraged
  and inverse funds, their quote and fundamental fields (`ChainSweep.fetch_funds`) → the bus: the
  answer as sent (`quotesanswer`) → the Recorder (`rest_quotes_raw`), and `fundquotes` → the
  console's store (`state.push_funds`) → `calc.leveraged_funds.rebalance` at the ticker's streamed
  change on the day → the matrix's line of what must trade by the close. A listed fund Schwab
  answered for with no number for a field is no fund, and its reason names the field by Schwab's
  name (feed.chain_sweep.funds_sent, state.funds_lacking); with any listed fund missing the trade is
  not known, and the reason says what the funds Schwab did send alone work out to, counted nowhere
  (calc.leveraged_funds.funds_not_sent).
- **Market session.** The chain sweep asks `GET /markets` for today, the 7 days before it, the 7
  after it (the next regular close is read date by date, never a date taken for closed) and each
  chain expiry date within a year (`ChainSweep.fetch_markets`) → the bus (`markets.<date>`) → the
  Recorder (`stream_markets_raw`) and `time_et.record_markets`. At startup each date's newest
  recorded answer is read (`server._load_stored_sessions`). The session label rides each beat
  (`capture.Daemon.status`). Every session window and each contract's time to expiry
  (`time_et.time_to_expiry_years`, to the second) come from these answers; no session table is typed
  by hand. Each option market's day is its regular and post-market windows, joined
  (`time_et.Session.options`): on a full day both end at 16:15 ET, the close Schwab's own Greeks run
  to, and there an expiring contract's time to expiry runs out (`time_et.settles_at`; Schwab's
  `expirationDate` says 16:00) and it stops being streamed and recorded (`capture.shown_first`,
  `capture.saved_window`). Enforced by: `tests/test_markets_sessions_v1.py`,
  `tests/test_data_path_stored_sessions_v1.py`, `tests/test_option_contract_rule_v1.py`.
- **News.** NEWS_HEADLINE, asked for every watchlist ticker and the market context's symbols
  (`capture.MARKET_CONTEXT_SERVICES`). Feed reads each item's numbered fields once, where it arrives
  (`feed.connection.news_headline`, their one reader: no Schwab document lists them,
  `docs/SOURCES.md`, `schwab-news-headline-recorded`), into a typed record
  (`state.news_store.NewsHeadline`: the story's time, the headline id, the status, the headline, the
  source and the language, each as sent, None where Schwab sent none) → the bus (`news.<symbol>`:
  Schwab's item verbatim, and that record beside it) → (a) the Recorder, `stream_news_raw`, every
  message as sent; (b) the daemon's follower (`capture.Daemon._took_news`), which the bus hands
  every message, once, in the order published (a story is its own item, D3) →
  `state.news_store.take`, which takes the record. A story is held once, by its headline id, with
  the wording of its newest message by Schwab's frame time (D1) and every symbol it was sent under;
  a message Schwab marks withdrawn (status D) removes its story; a message in another language than
  English, by Schwab's own language field, is counted and left out, and so is one with no headline,
  id or time; the newest `news_store.STORIES_HELD` by each story's own time are held →
  `push.news.news` (each story's time, symbols, headline and source as texts, and the count left
  out) → the beat (§3.2) → the header's second row on every page, a ticker chosen or not (§6,
  decision 11). Its lifecycle owner is the daemon's market follower
  (`capture.Daemon.follow_market`): a follower that ends ends the program with an error naming it
  (`capture.run`). The store is empty at each start and the line reads "-" until Schwab sends a
  headline; Schwab sends its recent stories again when the stream reconnects, and one already held
  changes nothing. When NEWS_HEADLINE stops, the stories held stand, each with its own time. Nothing
  reads the database. Registered in `docs/derived_register.md` "The header's news line". Enforced
  by: `tests/test_data_path_header_news_v1.py`, `tests/e2e/console-header.spec.js`.
- **Watchlist.** One list, the daemon's (`capture.Daemon.watchlist`), read at start from
  `stream_watchlist` (`capture.stored_watchlist`). An add or removal (`POST /api/watchlist`,
  `DELETE /api/watchlist/{ticker}`) goes to the daemon, which checks an added ticker with one
  `/quotes` request, sent again while Schwab refuses or fails it (`AGENTS.md` rule 3's waits; a
  check never answered is said with its status, `capture.NOT_ANSWERED`, never as a ticker Schwab
  does not quote), and answers each request with a `watchlist` record of its own (D3), stored by the
  Recorder. It takes effect at once on every stream service and REST request. The page draws the
  list each beat carries, its one source: a change sends the pages their beat at once
  (`live_ui.watchlist_changed`), and the answer to the request says what happened, with no list.
  Enforced by: `tests/test_data_path_one_watchlist_v1.py`,
  `tests/e2e/console-watchlist-socket.spec.js`.

Not yet one State: the console part keeps its own parsed books and tape
(`order_flow.state.OrderFlowState`) beside the bus's records; the work is `ACTIVE_PROGRAM.md`
ENF-23.

## 4. Where each part runs

- **Feed:** the event loop reads Schwab's stream; the chain sweep asks Schwab on its own thread and
  reads each delivered chain, whole, in the pricing thread's queue (`capture.read_in_turn`).
  Enforced by: `tests/test_data_path_chain_spot_v1.py`.
- **Calculators:** never the event loop, so the loop always reads Schwab's next frame. One pricing
  thread (`server.chain_pricing`): the levels, each price's level crosses, and at each of the
  daemon's beats the crosses the Recorder answered late and the heatmap's restamp
  (`server.restamp_off_the_loop`). The levels' own calculation (`compute_terrain`) is one job a time
  in a process of its own (`server.LEVELS`), which the pricing thread waits for, so it takes the
  interpreter from no thread of the program; it holds each ticker's priced chain, so a reprice sends
  it the contracts changed since the last pricing alone (`push.confluence.CalcProcess.run_on`). One
  ordering thread (`capture.chain_ordering`): a chain's layout and its order for the option rule
  (`capture.strike_ladders`, `capture.shown_first`), one chain at a time in the order asked, so
  Schwab is asked for a chain's contracts behind no pricing and a ticker's newest chain is ordered
  last. Enforced by: `tests/test_stream_reader_keeps_up_v1.py`,
  `tests/test_option_contract_rule_v1.py`.
- **State and Push:** the event loop. Each panel's frame is built on the panels' one thread
  (`server.panel_frames`; `live_ui.LiveUiServer._frame`, its `lane`), one build at a time, once for
  a change and sent to every page that shows the panel of that ticker with those parameters
  (`_built`); a symbol's price row is built once for a change and read by every page (`_row`).
  Enforced by: `tests/test_live_ui_beat_after_close_v1.py`. The matrix's model (the paths simulated,
  every odds read from them: `calc.obligations.modelled`) and a frame's array math (`expiry_gamma`,
  `unwind_by_time`) are each one job in a process of its own (`push.confluence.CalcProcess`,
  `MODEL`), so array math waits behind no thread of the program. The thread that asks writes the job
  to the process's pipe and reads the answer itself, so a hand-over waits for the interpreter once,
  not once for each thread of a pool (measured 2026-12-29 beside one busy thread and beside three: a
  job that calculates nothing 31 and 62 ms, 236 and 689 ms through a pool; a matrix frame of SPY's
  captured day 0.45 and 0.94 s, 0.89 and 2.80 s before; 0.20 s alone). Each such process starts with
  the program and ends with it. Enforced by: `tests/test_matrix_obligations_v1.py`,
  `tests/test_terrain_one_calculation_v1.py`.
- **Recorder:** its own thread (`stream_spine.CaptureWriter`), so a slow disk never stalls the
  stream.

## 5. Checks

The tools that enforce the rules are in `AGENTS.md` rules 1 and 13 and "Rules and what enforces
them".

## 6. Operator decisions (enforced)

- **1. The daemon fetches the option chain.** Schwab's stream has no chain service; the contract
  list and open interest come only from REST. The daemon is the only Schwab client. Enforced by:
  `tests/test_schwab_client_import_boundary.py`.
- **3. The browser is never pushed a whole chain.** The chain panel, the one panel that carries an
  expiry's contracts, sends the asked expiry's alone, and no route serves a chain. Enforced by:
  `tests/test_chain_api_v1.py` (`test_only_the_requested_expiry_is_served`,
  `test_the_panel_is_plain_json_as_the_socket_sends_it_and_no_route_serves_it`).
- **5. One database.** `ed.db` holds the stream's tables (D4), the chain history (decision 7) and
  the level crosses, with one writer, the Recorder. Enforced by: `tests/test_one_database_v1.py`;
  the console's read-only reads, `tests/test_level_crosses_wire.py`
  (`test_the_console_reads_the_crosses_and_a_write_through_it_fails`).
- **6. Before any table is dropped:** each table's size is measured read-only, dropping needs the
  operator's word, and VACUUM is an offline maintenance step. Enforced by:
  `tools/operator_law_guard.py` (`tests/test_protected_paths_v1.py`); starting `EdDB` drops nothing,
  and on the writer's connections (`stream_spine.writer_connection`) SQLite refuses every drop
  (`tests/test_data_path_tables_stand_v1.py`); every other connection is read-only.
- **7. Chain history is kept for research.** Schwab keeps no past chains. One close capture a day
  per ticker (`chain_sweep.capture_slot`), every expiry, compressed, with each expiry's underlying
  price as sent and the chain's spot. Levels are not stored; research runs the one levels producer
  over the stored chains. Enforced by: `tests/test_chain_history_v1.py`.
- **8. A panel scales its bars to what is visible.** Fitting bar lengths to the visible window is
  drawing: each bar is its value against the shown window's largest, served (`view.max_abs`), and
  the values drawn are the server's, unchanged. Enforced by: `tests/e2e/console-gamma-scope.spec.js`
  ("each bar is its value against the shown window's largest, with the served number").
- **9. The trade side is estimated, and says so.** Schwab sends no aggressor side, so each print is
  signed by Lee and Ready against the bid and ask in force when it traded, never a later quote, and
  marked estimated (§3.4 Tape). Enforced by: `tests/test_tape_lee_ready_v1.py`,
  `tests/test_quote_in_force_v1.py`.
- **10. Same-day levels, every ticker.** One producer, `calc.terrain_engine.same_day_levels`,
  defined in `docs/derived_register.md` "Same-day levels (0DTE)". Each level has one name, from
  `calc.terrain_engine.OPTION_LEVELS`, on every screen: the page is served the list with it (meta
  `ed-level-names`, `server._with_page_settings`) and draws each name from it by the level's key,
  and the program's sentences about a level say the list's name. The key levels rail draws Gamma
  Flip, Gamma Call, Gamma Put, Gamma Total, Delta Call, Delta Put, Charm Call and Charm Put, each
  regular and same-day, then the price levels of the `levels:kl` panel. Enforced by:
  `tests/test_data_path_same_day_levels_v1.py`, `tests/test_level_names_one_list_v1.py`,
  `tests/e2e/console-level-names.spec.js`, `tests/test_data_path_charm_side_unknown_v1.py`. A move
  of Gamma Total (the largest total gamma strike), in either column, is announced on the Gamma page:
  the producer compares each publication's two strikes with the last known
  (`calc.terrain_engine.total_gamma_record`, in `server._publish_levels`, the levels' one lifecycle
  owner), the newest move is held with the levels (`PublishedLevels.total_gamma`) and served on the
  terrain panel in words (`push.terrain.total_gamma_text`), and the page shows it as a toast with a
  chime (`static/js/ed-core.js` `toast`), once per move it sees arrive; a ticker's first levels on
  the page, and the first levels after a start, announce nothing. A column not known keeps the
  strike last known. If the producer stops, no move is served and none shown. Each move is also
  recorded, one row per book moved, at the levels' time with the price they were computed at
  (`server._record_total_gamma_move`, `total_gamma_moves`; operator, message 579): the record of
  what the screen showed. Enforced by: `tests/test_total_gamma_move_v1.py`,
  `tests/e2e/console-gamma-heatmap.spec.js`.
- **The matrix's report card** (operator, messages 281, 282, 307). The levels loop keeps the record,
  each minute, on its own thread and never the pricing thread, each ticker on its own
  (`server._keep_matrix_records`): a failure in it is logged and cannot reach a ticker's levels. At
  the loop's first status in each quarter hour of the regular session, what the Confluence matrix's
  first view says is recorded as said (`server._keep_matrix_record`, `push.report_card.call_sheet`,
  `matrix_calls`), timed by the clock read at that ticker's own turn, the instant its price is read:
  every ticker with levels the same, none while its price is not live (`streaming.price_state`) or
  its levels are not (`push.verdict.terrain_staleness`), and none in a quarter hour that already
  holds a call. A page that shows the matrix is the other maker of calls: each answer it is sent
  that issues another forecast than the last one sent of its view (`push.report_card.sent_matrix`,
  `issued`: the whole answer, every number at the precision it was computed, each driver, reading,
  level and word, less only the line that says the chain's age, so a change the page prints the same
  is still another forecast) is recorded by the record's own thread (`server._keep_published`),
  never a second run of it and never holding the page: the call the report card marks, and beside it
  the answer itself, whole (`matrix_answer`). None is dropped while the Recorder cannot take it, and
  a stop hands the Recorder each one not yet handed; the same answer sent to two pages, or sent
  again, writes nothing (guideline v1.1, operator 2026-12-26). The front expiry's is a row of
  `matrix_calls`, the report card's; a picked expiry's a row of `matrix_view_calls`, beside it; no
  forecast reads the look-back. Neither maker's answer is a call outside the regular session or
  while the price or the levels are not live (`push.report_card.call_session`, the one rule). The
  scores read the first call of each quarter hour (`calc.matrix_report.quarterly`), so a session
  counts the same whether a page showed the ticker or not; every other forecast recorded is kept and
  not scored yet, and the program holds each quarter hour's first call, each minute's first of the
  time left to the close and the newest alone (`state.matrix_record_store.add_call`; a start reads
  the same ones back). Each call read is judged only once its window has passed, against the
  ticker's 1-minute bars, forward only (`calc/matrix_report.py`): the odds of a touch against the
  plain odds by the Brier score (`docs/SOURCES.md` brier-1950), each touched strike's hold, and the
  three calls of a direction. Once a session is over it is marked once, by the same step
  (`server._mark_matrix_day`, `matrix_days`); never while its bars are not held. The page (Trade
  Desk, Matrix Report Card: `static/js/ed-report-card.js`) draws the `report_card` panel
  (`push/report_card.py`) and computes nothing; a score not judged yet is "-" with why. A strike's
  grade on the matrix is from the whole record. A day is full when each quarter hour of Schwab's
  regular session has its call (`push.report_card._full_days`, the quarter hours with a call counted
  in `matrix_calls`, `state.matrix_record_store.quarters_called`); a partial one stays in the
  record, marked, and is left out of the averages and of the days ahead and behind. The tweak list
  asks for action only when the mean of at least 20 full days is outside its zone by more than
  chance (the mean's 95% limits, `docs/SOURCES.md` nist-mean-confidence-limits); it proposes, and a
  constant changes only on the operator's yes. Its dealer-position line reads each morning's check
  of the session before against Schwab's next open interest, of the day's option trades whole and of
  the measured and the estimated sides alone (`calc.matrix_report.position_match`). Enforced by:
  `tests/test_matrix_report_v1.py`, `tests/test_position_check_v1.py`,
  `tests/e2e/console-report-card.spec.js`.
- **The matrix's record** (operator 2026-12-26). A call is recorded once, as issued: the price is
  read once (`push.spot.resolve_spot`) and the matrix said at that same read, kept with Schwab's
  time of that trade (`TRADE_TIME_MILLIS`), the instant of the call, the seconds to the session's
  close, the model's version (`calc.read_model.MODEL_VERSION`), the program's commit and each
  reading the matrix did not hold, in its own words (`push.report_card.call_sheet`). The odds of a
  touch within the near window run over the next 15 minutes while as many remain before the close,
  and inside the last 15 over the exact time left, named on the page ("To close, 4m 38s"; guidelines
  v1.1, operator 2026-12-26: `calc.obligations.horizon`, `near_seconds`), over a window of the model
  that lasts exactly that long (`calc.read_model.simulate`). A call is its instant and that window's
  end (`near_end_ts`): a later one is another call though its odds match. The calls of the time left
  are graded to the close itself, one a minute, as a group apart from the whole-window calls
  (`calc.matrix_report.closing_read`, `near_group`). The model's run reads the stock's order flow's
  push over the near window (`calc.quote_flow.flow_push`, `calc.obligations.read`, model version
  2026-12-28.2): the flow of the last minute, the share of it expected to repeat (today's measure
  after its Bayesian update from a prior of none) and today's price response; the order flow is a
  family of the run, its points on each odds the model less the same draws without the push,
  recorded with the call and graded forward with it against without it
  (`calc.matrix_report.family_days`). A call the model made with a part out (the dealers' positions,
  the leveraged funds' trade not known, or strike trades by the close not priced) keeps that with it
  (`CallSheet.lean_without_said`) and is graded with every call and, apart, with its own kind
  (`calc.matrix_report.part_out_calls`), so a record made with a part out is never read as the whole
  model's. Each direction call also keeps the options' own odds of the same direction, the same run
  on the smile alone (`Ahead.lean_priced_up`, `lean_near_priced_up`), and the report card says the
  model's error beside that baseline's over the same graded calls
  (`calc.matrix_report.priced_squared_errors`); a call kept before 2026-12-28 holds none, and a set
  with such a call is said beside a coin's 0.250 as before. The setup, which of the two strikes
  beside the price's own trades first (`calc.obligations.target`), is kept with each call beside the
  options' own odds of the same strike first (`Target.target_priced_odds`) and graded on the
  1-minute bars from the call to the close (`calc.matrix_report.first_calls`): the first bar that
  reached either strike tells it; the call's own minute, both strikes in one bar and a minute not
  held are not told, and neither by the close is counted, never scored. The card says the session
  and the record on two lines (`push.report_card._first_lines`). The model is also run again without
  one family at a time, on the same draws (`calc.obligations.read`, `Read.without_paths`): without
  today's realized variance (the prior's level), without the leveraged funds' trade (the dealers'
  drift alone), and without the dealers' positions (the smile alone, every strike of it whether or
  not the dealers' gamma is known there, the funds' drift alone, the variance's level read again
  against that smile, so the source and what follows from it go together; the parts of the net are
  `calc.obligations.push_parts`). A call reads only what was held when it was made: the market's
  dollars per move read no bar begun after the call's time (`calc.obligations.session_bars`), so a
  call worked out again from a fuller store is the same call. Each family's points on a strike's
  odds of a touch and on the odds of up are the model's less that run's, served by family and in
  words and kept with each answer a page is sent; each is removed alone, so they need not add up,
  and that is said with them. A strike's Touch cell names the family its run is without, with why
  (the leveraged funds while their trade is not known). The points are kept with each call
  (`CallSheet.lean_near_parts`, `StrikeCall.touch_near_parts`, `touch_close_parts`) and each family
  is graded forward on them (`calc.matrix_report.family_day`): over the graded calls that hold its
  points, the squared error of the odds said beside that of the odds without it (said less its
  points), in the direction at 15 minutes, a touch within 15 minutes and a touch by the close; the
  session's are kept with its mark (`DayMark.family_days`) and the card says the record, a line a
  family a score, each session on its hover (`push.report_card._family_lines`). Each family's points
  carry their standard error, the two runs' difference path by path on those draws
  (`calc.read_model.paired_error`), and beside them how far the model trusted each
  (`calc.obligations.trust_said`): what today's minutes weigh in the variance's level
  (`calc.read_model.variance_trust`), and the share of the funds' calculated trade counted
  (`calc.matrix_report.fund_trust`, `calc.leveraged_funds.trusted_trade`): the mornings' slope of
  what holding the multiple took, from the shares and close Schwab sends the next morning
  (`calc.leveraged_funds.fund_check`, kept by `server._fund_record`), on what the rule said, beside
  the prior that the published rule is right, counted as 20 mornings; whole until a morning has
  checked it, which is said. The day's option trades move the dealers' positions at the trust of how
  each got its side (`calc.dealer_position.SIDE_TRUST`, `calc.dealer_position.trusted_changes`): a
  side right a share p of the time counts at 2p - 1 of its size, the sides a trade's own price gave
  at the published 72.30% right and the sides estimated over a volume step at a coin (so at
  nothing). Each morning's check of a part against Schwab's next open interest is kept
  (`server._position_record`) and moves neither: open interest does not say who bought, so the check
  tests the side and the convention together. That dealers are long the calls and short the puts
  open in the morning stays an assumption taken whole, but for the puts within 1% of the price on
  the expiry that settles next, which count on no side (`calc.dealer_position.on_no_side`), and all
  of it is said. The order flow's share repeated is trusted by its own measured error
  (`calc.quote_flow.flow_push`): the gain is the prior's variance over that plus the measure's,
  today's residuals pooled with a prior that a flow is unexplained by the one before it (180 pairs'
  weight, provisional), so a short run that fits exactly keeps the uncertainty of its few pairs and
  the noisier of two long measures weighs less. A call is graded only on what happened inside its
  window (`calc.matrix_report.window_touch`): a touch is a 1-minute bar wholly inside it that traded
  at the strike; no touch is told only when every minute wholly inside has its bar and neither bar
  the window begins or ends inside traded there; anything else is undetermined, counted and never
  scored as a touch or a miss. The window by the close ends at Schwab's regular close: a bar that
  begins at or after it is never read. The report card says of each strike that same outcome
  (`calc.matrix_report.touched_at`): touched, not reached, or not known where the score counts the
  call undetermined; a touch is judged a hold only when every minute from it to the close has its
  bar. A call and a session's mark are stored first (`server._committed`): handed to the Recorder
  and held for the card only once it has committed them. With no Recorder to keep it none is made,
  and the next status makes it; one the database does not take yet is kept as issued and read again
  at each status, with no second call of its quarter hour; one the Recorder lost is handed again as
  issued; a row the database refused is recorded as sent (`stream_write_failures`), held, and said.
  A session's mark and a strike's grade carry the one version that made every call of the session
  (`calc.matrix_report.session_version`); a session not wholly of the formulas in force (earlier
  ones, or two versions in one day) stays in the record, marked, and is counted in no average or
  grade of the model in force. On the screen a value that is not live is amber where it is read
  (`docs/STYLE.md`): the last session's 15-minute odds, order flow and price response; the odds by
  the close, computed now, carry no last-value words. A stock book with no book held or a side with
  no level is not known, never even (`calc.order_flow.resting_dollars`); one venue's book alone is
  read and named, since Schwab sends a Nasdaq-listed ticker no NYSE book
  (`push.confluence._book_alone`); a net by the close that leaves a part out says "partial" beside
  its dollars (`calc.obligations.shares_due`); a realized volatility with no minute of the session
  yet says it is the prior; the squeeze counts the conditions in place of those known; the direction
  is the lean at the close. Enforced by: `tests/test_matrix_report_v1.py`,
  `tests/test_matrix_obligations_v1.py`, `tests/test_read_model_v1.py`,
  `tests/test_matrix_closed_market_v1.py`, `tests/test_liquidity_readout_v1.py`,
  `tests/e2e/console-confluence.spec.js`.
- **The direction at 15 minutes** (operator 2026-12-26). One forecast a ticker and instant, apart
  from each strike's odds of a touch and from the lean at the close: the share of the model's own
  paths that are above the price now at the end of the next 15 minutes
  (`calc.read_model.Paths.above_near`, `calc.obligations.ahead`), counted from the one price the
  model and the record both start at; none, with why, with no model or outside a regular session
  (inside its last 15 minutes: at the close). A lean whose percent, whole, is 50 names no side on
  the card ("~50% · balanced"); the odds as computed stay in the record and, to two decimals, on the
  card's hover (`calc.obligations._lean_said`). It is recorded with the call when issued
  (`lean_near_up`, `push.report_card.call_sheet`) and graded once its window has passed against
  where the price was at that instant (`calc.matrix_report.near_ways`): the latest trade Schwab
  timed at or before it, never a bar, which holds trades after it too. The intake keeps each stock's
  and index's trades of the ET day by Schwab's time of each
  (`app.options.order_flow.state.day_trades`), live and at a start's replay alike. That trade above
  the call's price is up, below it down, at it a tie; one more than 30 seconds old at the instant
  (`calc.obligations.TRADE_AGED_SEC`, the operator's limit for a trade read as now) is not the price
  then: stale, kept with its price, time and age; with none of the day held at or before the instant
  the outcome is missing: each counted on its own and never scored
  (`calc.matrix_report.near_way_day`). A call whose window ends at the session's close is pending
  (`calc.matrix_report.ENDED_PENDING`, operator 2026-12-27): its direction is the official close's
  to settle (guidelines v1.1), so the last trade is kept as a candidate and never scores it. The
  official close of a session is two values of Schwab's, reconciled (docs/decisions.md, 2026-12-30):
  the CLOSE_PRICE Schwab sends after that session closed, with no session between, is its official
  close only when it is the one close of the daily candles Schwab's /pricehistory holds of the
  session's own ET date (`calc.matrix_report.verified_close`, `push.report_card.official_close_now`;
  the last regular trade held just after the bell is not the session's final value). The next
  session's mark keeps it (`official_close`), since Schwab's field moves on. A verified close
  settles the call as its mark is read, the record unchanged (`calc.matrix_report.settled`,
  `settled_day`): above the call's price up, below it down, at it a tie, counted and never scored.
  One still not verified `calc.matrix_report.CLOSE_VERIFY_DAYS` days after its session is
  undetermined, with a trade held or none. The three calls by the close wait the same way (the lean,
  the into-the-close line and the net by the close: `calc.matrix_report.WAY_SIDES`): each issued one
  is kept with its session's mark as said (`calc.matrix_report.close_ways`) and shown with its move
  to the session's last bar as a candidate, right or wrong by nothing
  (`push.report_card._pending_line`), until the verified close gives its move and its verdict
  (`push.report_card._closed_line`), which the Direction tile then counts, right of settled
  (`push.report_card._way_tile`); its record over the marked sessions is a line of its own, with the
  chance a coin does as well (`push.report_card._close_way_lines`), the lean's with the squared
  error of the odds it said beside the options' own of the same calls
  (`calc.matrix_report.lean_errors`), and it is in none of the day's scores; one that took no side
  says so. A grade of a direction reads the issued calls, the session's clock and the trades, never
  a bar: it is made with the session's bars held or not (`calc.matrix_report.marked`), while the
  touches and the odds of a touch wait for bars held from the open. Each graded call is kept with
  the session's mark, with the trade's price, Schwab's time of it and its age at the instant; the
  report card says the session and the record under the model's version now: the calls said, those
  graded and their share, those right, and their Brier score beside the 0.250 that 50% said of the
  same calls scores (`push.report_card._near_way_lines`). A session marked on a later day than its
  own holds none of its trades: every call of it is missing, and says so. The model's assumptions
  are the starting estimate, graded forward, never fitted. Enforced by:
  `tests/test_read_model_v1.py`, `tests/test_matrix_obligations_v1.py`,
  `tests/test_matrix_report_v1.py`, `tests/e2e/console-confluence.spec.js`.
- **The READ at a strike** (operator 2026-12-26). What the stock's own trades and best quote have
  done at the strikes beside the price, live: every LEVELONE_EQUITIES message, as the intake takes
  it and before any page asks, steps the half-dollar levels within reach of the price
  (`app.options.order_flow.state._LevelReads`, `calc.level_read.step`). A trade is below, at or
  above a level, and one exactly at it keeps the side it came from. Two or more crossings in five
  minutes are a contest, which ends by the clock (`calc.level_read.settled`). T is the stock's
  median 10-second move over the last 30 minutes, never under its spread
  (`calc.level_read.tolerance`); the quote's middle is away beyond 2 x T on the price's side and
  back once seen within T of the strike on either side (one that jumps past it, never seen inside,
  has not returned); a retest that leaves again with no trade across is held, or failed when the
  crossing before it undid one made inside those five minutes: a candidate, never an entry. A change
  of the order flow's sign alone changes nothing; the flow is said beside the READ. The five minutes
  and the 2 x T are provisional starting settings, frozen for this first version and graded forward.
  The matrix says the READ of the strikes the price lies between, the nearer first, with where the
  price is, what changed it and what it said before (`push.level_read.read_lines`), and the stock's
  trades of the last minute at the strike's own price and, apart, within T of it, with a trade
  across it (`calc.l1_trade_observation.net_at_price`, `calc.level_read.traded_through`: observed,
  never why); beside them what the quote's middle did over that minute against the move today's own
  response gives the minute's quote flow (`calc.quote_flow.mid_move`, `usual_move`), said once for
  the ticker under the lines with how much of the shares that minute removed from the best ask and
  from the best bid, traded or cancelled, was added back (`calc.quote_flow.refill_now`, each quote
  change's four parts the paper's: `quote_step`; est., the ratio ours; a side refilled whole beside
  a price that did not answer is that pressure absorbed), the strike's calls and its puts over the
  last five whole minutes, the contracts bought, sold and of no side, each apart
  (`calc.option_window.leg_totals`, from the live look-back; a side not held over the window says
  so), and of those of no side the contracts their volume steps estimate bought and sold, said apart
  (`calc.option_window.leg_estimates`, est.; a side's lean counts each part at the trust of how it
  got its side, `calc.dealer_position.trusted_net`, `calc.dealer_position.SIDE_TRUST`), and which
  way each of these leans and whether they agree, listed and never summed (a call bought or a put
  sold up; est.), kept with each answer a page is sent (`matrix_calls.matrix_answer`); every change
  of the day is held and a start's replay of the day's recorded messages makes them again (rule 6).
  Each change is also a row of the record (`level_read_changes`, `CaptureWriter.level_read`), handed
  over by the console's reader as its messages make it, with the rule's version
  (`calc.level_read.READ_VERSION`): what the screen said of a level from then on, the failed
  candidate too. A change a replay finds again is the row it already is (a unique index and SQLite's
  `INSERT OR IGNORE`); no live screen reads the table. Every crossing, window and change is timed by
  Schwab, the newer of its trade time and quote time (`calc.level_read.seen_at`, rule 8). A ticker
  with no best quote is read by its crossings alone, and a strike at no half dollar of price has no
  READ; each says so. Each held or failed READ is graded forward by the stock's own trades after it
  (`calc.level_read.followed`): went on, a trade beyond the quote's middle by as much again as the
  middle stood from the level, or came back, a trade across the level first; equally far each way,
  so the count that went on is said beside a fair coin's chance of it (the sign test). The report
  card says the session and the record of the rule's version on two lines
  (`push.report_card._read_lines`), and the session's mark keeps each READ with what followed
  (`DayMark.reads_followed`). Enforced by: `tests/test_level_read_v1.py`,
  `tests/e2e/console-confluence.spec.js`.
- **The matrix's required inputs** (operator 2026-12-26, 2026-12-29). The plain odds read the
  options' smile alone and stand whenever it is known. The model's odds, its lean and its first
  touch are withheld, each a dash, only with no price, no smile, or an amplifier at the price of ×10
  or more or with no bound (the dealers add at least all the market absorbs), and the reason names
  it (`calc.obligations.read`). While the drift of the dealers' hedging or the amplifier at the
  price is not known the model runs without the dealers (operator 2026-12-29,
  `calc.obligations._dealers_out`): the smile's own knots, no hedging drift, the variance's level
  read against that smile, the order flow's push when one is known; the Direction card and the Ahead
  columns' head say "without the dealers' positions", the trust words say why
  (`Read.dealers_out_reason`), a strike's odds of a hold alone are withheld with that reason, and
  the call is graded with every call and, apart, with the calls made with a part out. A part that
  owes nothing is a known 0 and is in the sum. A strike's trade by the close that cannot be priced
  withholds only what needs the whole net (operator 2026-12-29; guidelines v1.1: "A missing
  component limits only the results that require it"): the model runs on the priced strikes'
  hedging, the Direction card and the Ahead columns' head say how many strike trades it is without
  (`calc.obligations.strikes_out_said`, `calc.obligations.without_said`), the net by the close says
  them left out beside its known subtotal (`calc.obligations.left_out_by_close`), and the call is
  graded with every call and, apart, with the calls made with a part out. A strike's Hold score, the
  share of its standing dollars the whole push does not cover, is withheld while any part of the net
  is left out, the leveraged funds' too, its reason naming the part
  (`push.confluence.HOLD_PARTIAL`); what reads no push stands.
- **The leveraged funds' coverage** (operator 2026-12-27). A ticker's funds are one of three things
  (`calc.leveraged_funds`): listed (`FUNDS`), checked and none (`NO_FUND_FOLLOWS`: the VIX index,
  whose funds follow VIX futures), or not checked (`COVERAGE_UNKNOWN`). Their trade is a number only
  when worked out: every listed fund sent today and the day's change sent, or the $0 of funds at
  rest (no regular trade yet today, the session over). Otherwise it is not known, never $0: the net
  by the close says the funds are left out beside it (`calc.obligations.left_out_by_close`), a fund
  Schwab has not sent is named (`calc.leveraged_funds.funds_not_sent`), and the model keeps the
  forecast the other families support: it runs on the dealers' hedging alone, the funds have no
  points (never 0.0), the Direction card and the Ahead columns' head say "without funds"
  (`calc.obligations.without_said`), and the Direction card's hover says they are not in the
  forecast and why; a trade worked out to exactly $0 names no side ("must trade"), and the trust
  words say the $0 of funds at rest is the rule's (`calc.obligations.funds_out`,
  `calc.obligations.trust_said`). The call's record keeps the reason among its inputs missing
  (`push.report_card.INPUT_REASONS`). The realized level reads no drift and stands. Among the
  Agreement readings the stock book's age is said beside it, and it points no way while it is not
  whole, Schwab sent it no time, a venue's book is not live by the one live rule
  (`live_market_plane.outage`: no age cutoff of ours), or a quote may be counted in both books
  (`push.confluence._book_vote`). With no regular session open the Touch 15 min column says "Last
  session" over its name (`push.confluence.LAST_SESSION`). Enforced by:
  `tests/test_data_path_confluence_v1.py`, `tests/test_liquidity_readout_v1.py`,
  `tests/test_matrix_report_v1.py`, `tests/e2e/console-confluence.spec.js`.
- **11. One header, the same on every page, in two rows.** The page has one header, drawn by the
  shell alone (`static/js/ed-core.js`); no style or script changes it by workspace or view, and each
  value in it is drawn from its one served producer. Row 1, the instrument and the system: the
  selected ticker's price row (`live_price_rows.price_row`), its last trade's time and age in the
  stale colour while the row is not live; then the program's beat (`capture.Daemon.status`, sent by
  `live_ui.LiveUiServer.beat`): the feed, the recorder and the Schwab sign-in, each a dot and the
  program's one word for it (the row's `feed_label`, `stream_spine.WriterStatus` `word`,
  `capture.sign_in_line` `word`) with its whole line as the title, the page never cutting a served
  sentence into a word; what the program left out, shown only while the beat serves it
  (`live_ui.left_out_line`); the session; and the clock to the second (`time_et.ct_time`;
  `time_et.ct_clock`, to the millisecond, is the logs'). Row 2, the market and the line: the market
  context's three price rows (`live_push.MARKET_CONTEXT`, the rows the Desk draws too), the
  volatility index first (`live_push.VOLATILITY_INDEX`), each its served display name, price and
  percent change, and, not live, its value dimmed with its trade time and age beside it and why as
  its title. How a row reads is decided once, in the shell (`static/js/ed-core.js` `paintMarket`),
  and the Desk's two drawings of the same rows, its Volatility card and its foot strip, are told
  (`ed:market_row`) and mark a stopped index the same way, with the served word (`feed_label`)
  before its trade time and age and why as the title. Then the news line (§3.4 News): each story's
  time, symbols, headline and source as served, newest first, the count left out its label's title.
  A line longer than its room runs at a constant speed the drawing module sets from its width
  (`static/js/ed-draw.js` `tapeSeconds`), rests under the pointer, stands still when the system asks
  for reduced motion and starts again from the newest when a story arrives; no timer of the page
  moves it. The alert line takes the news' place while something is wrong, each sentence the
  program's own, in this order: Schwab's connection (the beat's `schwab_down`), the recorder's whole
  line while its class is "neg", the sign-in's line and Schwab's reason while it is refused, and
  what was left out where its cell has no room for the sentence, which draws its dot alone there,
  never a part of a count. While the push itself is silent the page says so on that line in its own
  words, the feed word reads OFFLINE, every time stands with no age (D5) and the Desk's index rows
  are marked OFFLINE; the recorder and the sign-in read "-". A value not yet received reads "-". The
  header is 82 pixels high (`--ed-header-h`); nothing in it wraps or leaves it at the window widths
  the browser tests use, and a window under 1,500 pixels wide draws the search box as its icon,
  which opens while it holds the focus. Its layout is fitted to the console's own faces
  (`--ed-faces`); a machine with none of them draws the header in a wide system face scaled to their
  width (`static/index.html`, `Ed Header Fallback`), and the layout holds in both. Under it, at a
  1920×950 window, the Trade Desk's Desk page does not scroll, with every line of its Liquidity card
  drawn and with the market context's rows arriving, live or stopped: its price chart's floor is 356
  pixels, and 380 in a window 1,400 pixels wide or narrower, which wraps the chart's toolbar and
  legend (`static/css/ed-trade-desk.css` `.tdm`). Enforced by: `tests/e2e/console-header.spec.js`,
  `tests/e2e/console-sign-in.spec.js`, `tests/e2e/console-trade-desk.spec.js`,
  `tests/e2e/console-liquidity-card.spec.js`, `tests/e2e/console-order-flow-heatmap.spec.js`,
  `tests/test_data_path_header_volatility_v1.py`, `tests/test_data_path_header_news_v1.py`,
  `tests/test_data_path_sign_in_v1.py`, `tests/test_live_ui_daemon_to_browser_v1.py`.
