"""The pieces the capture daemon and its readers share.

They are the stream database path and schema, the message shapes, the in-process message bus,
feed health, and the database writer.

  - Every Schwab message is published once on the MessageBus and becomes its topic's current
    record (the newest by Schwab's time); the writer reads every message (LOG), the live readers
    each changed topic's current record and every message that is its own item (LATEST).
  - Every message goes to the one database (db_authority.canonical_db_path).
  - The writer runs on its own thread with its own SQLite connection, so a slow disk can
    never stall the Schwab socket.
  - A message the writer cannot store as a row is kept as sent, with its error, in
    stream_write_failures; while the database refuses writes the writer holds the messages, in
    memory up to a cap and then in spill files beside the database, and writes them back in
    order when it can, at its next start when it stopped first; its state (WriterStatus) rides
    the daemon's heartbeat.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
import logging
import os
import queue
import re
import sqlite3
import sys
import threading
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, TypedDict, TypeIs, cast, override

import time_et
from calc.l1_trade_observation import PRINT_FIELDS
from calc.liquidity_value_engine import PostedSnapshot
from calc.order_flow import Book, Exchanges, Json, Level
from calibration.complete_chain_capture import CAPTURE_BASIS, CaptureExpiry, CaptureMessage
from db_authority import resolve_stream_db_path
from instrument_identity import ticker_storage_key
from json_blob_codec import (
    decode_text_blob,
    encode_headed_blob,
    encode_json_blob,
    encode_text_blob,
)
from numeric_contract import count_text, fixed_text, schwab_count, schwab_number, schwab_time_ms
from option_contract import (
    GREEK_FIELDS,
    NO_GREEKS,
    NO_TOP,
    NOT_SENT,
    QUOTE_FIELDS,
    Streamed,
    StreamedTop,
    stamped,
    streamed_greeks,
    streamed_top,
)
from time_et import ct_label

if TYPE_CHECKING:
    from state.news_store import NewsHeadline

log = logging.getLogger(__name__)

#: A message as published on the bus (MessageBus.publish): one of the stream's shapes, one of
#: Schwab's REST answers (RestAnswer), or a plain dict (the chain sweep's chains, the watchlist,
#: the feed status).
type BusMessage = StreamItem | SubscriptionMessage | WatchlistMessage | RestAnswer | dict[str, Any]
#: one of Schwab's REST answers as the chain sweep publishes it, a row of its table
type RestAnswer = (
    PriceHistoryMessage
    | MarketsMessage
    | ChainAnswerMessage
    | ExpirationsAnswerMessage
    | QuotesAnswerMessage
)
#: What the writer holds: a bus message with its topic, or a message kept as sent with its error.
#: The writer reads a message and never writes into it.
type Item = tuple[str, Mapping[str, Any]] | KeptFailure
#: What became of a held message: its row, its kept failure, or nothing to write (insert).
type Outcome = RowWritten | KeptFailure | None


STREAM_SCHEMA_SQL = """
-- Each streamed item as Schwab sent it, under Schwab's own names: its `key` (the symbol), the
-- item itself as `content` (JSON) and the frame's `timestamp` (ms), with our receipt time.
CREATE TABLE IF NOT EXISTS stream_quotes_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    content TEXT,
    timestamp INTEGER
);
CREATE TABLE IF NOT EXISTS stream_book_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    service TEXT NOT NULL,
    content TEXT NOT NULL,
    timestamp INTEGER
);
CREATE TABLE IF NOT EXISTS stream_options_quotes_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    timestamp INTEGER
);
CREATE TABLE IF NOT EXISTS stream_bars_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    content TEXT,
    timestamp INTEGER
);
-- LEVELONE_FUTURES and CHART_FUTURES items, as the equity tables hold theirs.
CREATE TABLE IF NOT EXISTS stream_futures_quotes_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    content TEXT,
    timestamp INTEGER
);
CREATE TABLE IF NOT EXISTS stream_futures_bars_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    content TEXT,
    timestamp INTEGER
);
-- NEWS_HEADLINE items, verbatim (not in Schwab's Streamer API,
-- docs/schwab/schwab_streamer_api.pdf §1.1 "Services available"; answers code 0).
CREATE TABLE IF NOT EXISTS stream_news_raw (
    ts_recv REAL NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    timestamp INTEGER
);
-- Schwab's /pricehistory answers, verbatim: one row per series asked (PRICE_HISTORY), the whole
-- answer.
CREATE TABLE IF NOT EXISTS stream_pricehistory_raw (
    ts_recv REAL NOT NULL,
    ticker TEXT NOT NULL,
    history_series TEXT NOT NULL,
    pricehistory TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sphr_sym_ts
    ON stream_pricehistory_raw(ticker, history_series, ts_recv);
-- Schwab's /chains answers (one expiry each), /quotes answers and /expirationchain answers (one
-- ticker each), every one the chain sweep asked for, the body exactly as received,
-- gzip-compressed (json_blob_codec.encode_text_blob), with its HTTP status; kept five sessions
-- (KEPT_BY_TIME).
CREATE TABLE IF NOT EXISTS rest_chains_raw (
    ts_recv REAL NOT NULL,
    ticker TEXT NOT NULL,
    expiry TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    chains BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rcr_ts ON rest_chains_raw(ts_recv);
CREATE TABLE IF NOT EXISTS rest_quotes_raw (
    ts_recv REAL NOT NULL,
    status_code INTEGER NOT NULL,
    quotes BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rqr_ts ON rest_quotes_raw(ts_recv);
CREATE TABLE IF NOT EXISTS rest_expirations_raw (
    ts_recv REAL NOT NULL,
    ticker TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    expirationchain BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rer_ts ON rest_expirations_raw(ts_recv);
-- The rows of ARCHIVED tables received before the newest five sessions, moved here by the
-- nightly keep in blocks: their table, the first and last receipt time, how many, the column
-- names, and the rows (archive_block: a JSON list per row, gzip-compressed, lossless).
CREATE TABLE IF NOT EXISTS stream_archive (
    archived_table TEXT NOT NULL,
    first_ts_recv REAL NOT NULL,
    last_ts_recv REAL NOT NULL,
    row_count INTEGER NOT NULL,
    column_names TEXT NOT NULL,
    archive_block BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sa_source_ts ON stream_archive(archived_table, first_ts_recv);
-- Schwab's /markets answers, verbatim: one row per market date asked, its status and the whole
-- answer.
CREATE TABLE IF NOT EXISTS stream_markets_raw (
    ts_recv REAL NOT NULL,
    market_date TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    market_hours TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_smkr_date_ts ON stream_markets_raw(market_date, ts_recv);
-- The watchlist, the one list of tickers Schwab is asked for (written only by the daemon): one row
-- per add or removal the console asked for -- the whole list after it, what happened to the
-- ticker, and Schwab's /quotes answer to an add's check, as sent. The newest row is the list.
CREATE TABLE IF NOT EXISTS stream_watchlist (
    handled_ts REAL NOT NULL,
    ticker TEXT NOT NULL,
    outcome TEXT NOT NULL,
    watchlist TEXT NOT NULL,
    status_code INTEGER,
    quotes TEXT
);
-- Every subscribe/unsubscribe the daemon sent and Schwab's answer. With it, a gap in the
-- data tables can be told apart: "we were not subscribed" versus "subscribed, nothing
-- changed". The request's service and command; Schwab's answer's code (0 = accepted) and msg.
CREATE TABLE IF NOT EXISTS stream_subscriptions (
    ts_recv REAL NOT NULL,
    service TEXT NOT NULL,
    command TEXT NOT NULL,
    symbols_json TEXT NOT NULL,
    code INTEGER,
    msg TEXT
);
CREATE INDEX IF NOT EXISTS idx_ssub_ts ON stream_subscriptions(ts_recv);
CREATE TABLE IF NOT EXISTS stream_feed_status (
    checked_ts REAL NOT NULL,
    feed_service TEXT NOT NULL,
    schwab_socket_open INTEGER NOT NULL,
    schwab_last_frame_ts REAL,
    symbols_held INTEGER NOT NULL,
    last_data_ts REAL
);
CREATE INDEX IF NOT EXISTS idx_sfs_ts ON stream_feed_status(checked_ts);
-- Every message a write refused, kept as sent: when it failed, its topic (a bus topic,
-- chain_history.<TICKER> for a chain whose history write failed, keep.<table> or
-- stream_spill_progress for a statement of the writer's own), the message as JSON, and the
-- error (type and text). Nothing here is a correction; each row is what could not be stored.
CREATE TABLE IF NOT EXISTS stream_write_failures (
    refused_ts REAL NOT NULL,
    refused_topic TEXT NOT NULL,
    refused_message TEXT NOT NULL,
    write_error TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_swf_ts ON stream_write_failures(refused_ts);
-- Every level a price reached or passed, one row per cross, each price's crosses written together
-- (store_first: the console holds a cross only once it is here). zone_before and zone_after are
-- retired (operator, message 58): our zone labels, recorded 2026-05-26 to 2026-09-25 and kept as
-- history; a cross written since leaves them empty. So is timeframe (message 59): "1m" on every
-- cross recorded before, kept; a cross is found at each streamed quote, so one written since
-- leaves it empty. And ts_et (messages 62, 63): the trade time ts_utc holds, as Eastern Time text,
-- on every cross recorded before, kept; one written since leaves it empty.
CREATE TABLE IF NOT EXISTS level_crosses (
    cross_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker          TEXT    NOT NULL,
    ts_utc          REAL    NOT NULL,
    ts_et           TEXT,
    level_name      TEXT    NOT NULL,
    level_value     REAL    NOT NULL,
    direction       TEXT    NOT NULL,
    LAST_PRICE      REAL    NOT NULL,
    zone_before     TEXT,
    zone_after      TEXT,
    timeframe       TEXT
);
CREATE INDEX IF NOT EXISTS idx_cross_ticker_ts ON level_crosses(ticker, ts_utc);
-- Every move of Gamma Total (the largest total gamma strike) the console published, one row per
-- book moved: the whole book's ("Regular") and the same-day book's ("0DTE"), as
-- calc.terrain_engine.total_gamma_record found it (server._publish_levels), at the levels' time
-- (the newest time Schwab put on a value they hold), with Schwab's LAST_PRICE they were computed
-- at: the record of what the screen showed (operator, message 579). Kept whole, never pruned.
CREATE TABLE IF NOT EXISTS total_gamma_moves (
    levels_ts_utc                   REAL NOT NULL,
    ticker                          TEXT NOT NULL,
    book                            TEXT NOT NULL,
    absolute_gamma_strike_before    REAL NOT NULL,
    absolute_gamma_strike_after     REAL NOT NULL,
    LAST_PRICE                      REAL
);
-- Each ticker's price-level snapshot as its producer last posted it (server._publish_price_levels),
-- one row per ticker, replaced at each posting: the balance a start shows at once, until the first
-- build from the bars replaces it. It is the program's own, never Schwab's, whose records stay
-- append-only. `posted_snapshot` is calc.liquidity_value_engine.posted_snapshot's, gzip-compressed
-- JSON (json_blob_codec.encode_json_blob), and `session_date` its session; `posted_ts` the
-- producer's `now` for it (the bar writer's: when the batch that built it began).
CREATE TABLE IF NOT EXISTS posted_price_levels (
    ticker TEXT PRIMARY KEY,
    session_date TEXT NOT NULL,
    posted_ts REAL NOT NULL,
    posted_snapshot BLOB NOT NULL
);
-- The option contracts' look-back records (app.options.order_flow.state), checkpointed each
-- minute (OrderFlowState.checkpoint): `cut_ts` the cut (every LEVELONE_OPTIONS message received
-- before it was applied, none after; a start replays from it on), `cut_et_date` its ET date,
-- `previous_cut_ts` the cut of the checkpoint this one adds to (NULL: none, the day's first of its
-- run), `look_back_changes` each contract changed since, its minutes added and its newest values,
-- as the arrays' own bytes under a line of JSON that names the contracts
-- (look_back_changes_blob; a row written before 2026-12-29 holds JSON alone and is passed over),
-- `look_back_seeds` each one's record's fields the look-back reads (look_back_seed), compressed
-- JSON (json_blob_codec), and `look_back_stocks`, in one row every STOCKS_KEPT_SEC and NULL in
-- the others, each stock's quote steps, READs and trades of the day, whole
-- (OrderFlowState.stocks_kept), compressed JSON text. A start reads its day's back (AGENTS.md
-- rule 6's one live read): every row's changes, the seeds of only the contracts its replay
-- reads, from the row each last changed in, and the newest row's stocks. The program's own,
-- never Schwab's, whose records stay append-only. Kept five sessions by the daily keep
-- (KEPT_BY_TIME, by `cut_ts`; the operator's yes, message 542).
CREATE TABLE IF NOT EXISTS lookback_checkpoints (
    cut_ts REAL NOT NULL,
    cut_et_date TEXT NOT NULL,
    previous_cut_ts REAL,
    look_back_changes BLOB NOT NULL,
    look_back_seeds BLOB,
    look_back_stocks BLOB
);
CREATE INDEX IF NOT EXISTS idx_lbc_day ON lookback_checkpoints(cut_et_date, cut_ts);
CREATE INDEX IF NOT EXISTS idx_lbc_ts ON lookback_checkpoints(cut_ts);
-- Each call the Confluence matrix made in the regular session, written when it is made: one row
-- per forecast a page was sent (server._keep_published), and one per ticker a quarter hour that
-- holds none (server._keep_matrix_record): `call_ts` the instant, `call_et_date` its
-- ET date, `call_sheet` what the matrix said then (calc.matrix_report.CallSheet), compressed JSON
-- (json_blob_codec). The end-of-day report marks them against what the price did; it grades
-- forward only (operator, message 282). The program's own record of what the screen said, kept
-- whole, never pruned; a start reads its day's back, as it reads its bars. `matrix_answer`: the
-- answer the page was sent (push.confluence.MatrixAnswer), whole and as sent, compressed JSON:
-- every reading, driver and word the forecast was shown with, which `call_sheet` (the part the
-- report card marks, made from that answer, its `next_expiry` built by the record after it)
-- only selects from. NULL for a quarter hour's call, which no page was sent, and in a row
-- written before SCHEMA_CHANGES 10. Read by no live screen.
CREATE TABLE IF NOT EXISTS matrix_calls (
    call_ts REAL NOT NULL,
    call_et_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    call_sheet BLOB NOT NULL,
    matrix_answer BLOB
);
CREATE INDEX IF NOT EXISTS idx_mc_day ON matrix_calls(call_et_date, ticker, call_ts);
-- Each forecast a page was sent of an expiry it picked that is not the front one, one row
-- (CaptureWriter.store_matrix_view_call): the same record as a row of matrix_calls, its
-- `call_sheet` naming the expiry. Kept beside matrix_calls, which the report card reads, so a
-- session's scores are of one expiry. Kept whole, never pruned, read by no live screen.
CREATE TABLE IF NOT EXISTS matrix_view_calls (
    call_ts REAL NOT NULL,
    call_et_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    call_sheet BLOB NOT NULL,
    matrix_answer BLOB
);
CREATE INDEX IF NOT EXISTS idx_mvc_day ON matrix_view_calls(call_et_date, ticker, call_ts);
-- Each ticker's session of calls marked once it is over, one row (server._mark_matrix_day):
-- `day_mark` its scores against the plain odds, the tweak list's numbers and each strike's
-- errors (calc.matrix_report.DayMark), compressed JSON. The record the report and each row's
-- grade read; kept whole, never pruned; a start reads it back.
CREATE TABLE IF NOT EXISTS matrix_days (
    call_et_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    marked_ts REAL NOT NULL,
    day_mark BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_md_ticker ON matrix_days(ticker, call_et_date);
-- Each change of a price level's READ, one row (calc.level_read.ReadChange), written as the
-- console's intake finds it (CaptureWriter.level_read): what the matrix said of the level from
-- then on, by Schwab's time, with the price, the quote's middle, the tolerance and the order
-- flow that changed it, and the version of the rule that read it (`read_version`). A start's
-- replay of the day finds the day's changes again: each is one row, however often it is found
-- (the unique index). The program's own record of what the screen said, kept whole, never
-- pruned, read by no live screen.
CREATE TABLE IF NOT EXISTS level_read_changes (
    read_ts         REAL NOT NULL,
    ticker          TEXT NOT NULL,
    read_version    TEXT NOT NULL,
    read_level      REAL NOT NULL,
    read_state      TEXT NOT NULL,
    read_side       TEXT NOT NULL,
    read_opposed    INTEGER NOT NULL,
    read_trigger    TEXT NOT NULL,
    LAST_PRICE      REAL,
    read_mid        REAL,
    read_tolerance  REAL,
    read_quote_flow REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_lrc_change ON level_read_changes(
    ticker, read_ts, read_level, read_version, read_trigger, read_state
);
-- How far each spill file's write-back got, written in the same transaction as each part it
-- wrote: how many of its records are in the database.
CREATE TABLE IF NOT EXISTS stream_spill_progress (
    spill_file TEXT PRIMARY KEY,
    written_back INTEGER NOT NULL
);
-- The chain history (DATA_FLOW decisions 1 and 7): each capture the chain sweep takes, one row
-- per expiry, a time series (each capture time its own rows), never replaced (store_capture).
-- `spot` is the expiry's own underlyingPrice as Schwab sent it; `chain_spot` / `chain_spot_ts`
-- the chain's one spot (Schwab's LAST_PRICE when the chain was complete) and its trade time.
-- `chain_json` is the chain as the levels took it, compressed (json_blob_codec); `chains`
-- Schwab's /chains answer for the expiry, the body exactly as received, absent in captures
-- written before the column was added.
CREATE TABLE IF NOT EXISTS complete_chain_captures (
    ticker TEXT NOT NULL,
    expiry TEXT NOT NULL,
    ts_utc REAL NOT NULL,
    spot REAL,
    completeness_basis TEXT NOT NULL,
    chain_json TEXT NOT NULL,
    chain_spot REAL,
    chain_spot_ts REAL,
    chains BLOB,
    PRIMARY KEY (ticker, expiry, ts_utc)
);
"""
#: the tables STREAM_SCHEMA_SQL makes: a database that holds none of them is new to the Recorder
SCHEMA_TABLES = frozenset(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", STREAM_SCHEMA_SQL))

#: The index each statement the program runs reads through (tests/test_sql_plans_v1.py), built at
#: every start the database lacks it, before the writer writes (_prepared), so no database runs
#: without one. The stream's tables by receipt time, which grows at one end, so an insert writes
#: few index pages: what the keep moves or removes, the bars a start reads back, the census's
#: watchlist; Schwab's stated symbol limits by their code (capture.stored_limits); each ticker's
#: captures by time (db.last_capture_per_day).
READ_INDEXES = {
    "stream_quotes_raw": "CREATE INDEX idx_sqr_ts ON stream_quotes_raw(ts_recv)",
    "stream_book_raw": "CREATE INDEX idx_sbkr_ts ON stream_book_raw(ts_recv)",
    "stream_options_quotes_raw": "CREATE INDEX idx_soqr_ts ON stream_options_quotes_raw(ts_recv)",
    "stream_bars_raw": "CREATE INDEX idx_sbr_ts ON stream_bars_raw(ts_recv)",
    "stream_futures_quotes_raw": ("CREATE INDEX idx_sfqr_ts ON stream_futures_quotes_raw(ts_recv)"),
    "stream_futures_bars_raw": ("CREATE INDEX idx_sfbr_ts ON stream_futures_bars_raw(ts_recv)"),
    "stream_news_raw": "CREATE INDEX idx_snr_ts ON stream_news_raw(ts_recv)",
    "stream_pricehistory_raw": "CREATE INDEX idx_sphr_ts ON stream_pricehistory_raw(ts_recv)",
    "stream_watchlist": "CREATE INDEX idx_swl_ts ON stream_watchlist(handled_ts)",
    "stream_subscriptions": "CREATE INDEX idx_ssub_code_ts ON stream_subscriptions(code, ts_recv)",
    "complete_chain_captures": "CREATE INDEX idx_ccc_ticker_basis_ts "
    "ON complete_chain_captures(ticker, completeness_basis, ts_utc, expiry)",
}

#: The schema's changes since its first form, oldest first, each the statements of one change. A
#: database's `PRAGMA user_version` is how many of them it holds (docs/SOURCES.md
#: sqlite-user-version): a start runs each change it lacks, the change's statements and its number
#: in one transaction, so a start that ends inside a change leaves the database as it was before
#: that change (_schema_brought_current). Each change takes a database in the form the change
#: before it left, every table of it there, and runs before STREAM_SCHEMA_SQL, whose statements
#: then add only what the newest form has and the database lacks. A database made new is made in
#: the newest form (STREAM_SCHEMA_SQL) and holds every change. A change is added at the end and
#: never edited: its number is what each database remembers of it. The schema is changed nowhere
#: else.
#: 1: two indexes no statement of the program reads through, which earlier programs built
#:    (`idx_complete_chain_captures_latest` on the primary key's own columns, `idx_snr_sym_ts`).
#: 2: one name per meaning (tests/test_field_names_v1.py):
#:    total_gamma_moves' columns named as their producer names them, and Schwab's LAST_PRICE by its
#:    own name. A rename changes the column's name alone, never a row (docs/SOURCES.md
#:    sqlite-rename-column).
#: 3: the five streamed tables' columns under Schwab's own names, as the messages carry them: the
#:    item's `key`, the item as `content`, the frame's `timestamp`. An archive block
#:    keeps the names its columns had when it was made (its column_names); its rows are read
#:    by position (unarchived), which a rename keeps.
#: 4: Schwab's REST answers' tables, as their messages carry them: each answer under its
#:    endpoint's own name (`chains`, `quotes`, `expirationchain`, `pricehistory`, `market_hours`),
#:    the HTTP status as `status_code` (`status` is a field of Schwab's own), the watchlist ticker
#:    as `ticker`, and the date and series asked for as `market_date` and `history_series`.
#: 5: the stream's own records, as their messages carry them: the watchlist's (`handled_ts`,
#:    `ticker`, `outcome`, `watchlist`, `status_code`, Schwab's `/quotes` answer as `quotes`),
#:    Schwab's answers to subscriptions (`ts_recv`, Schwab's `msg`) and the feeds' status
#:    (`checked_ts`, `feed_service`, `schwab_socket_open`, `symbols_held`).
#: 6: the Recorder's own tables, each column named for what it holds, as its record carries it:
#:    the archive's (`archived_table`, `first_ts_recv`, `last_ts_recv`, `row_count`,
#:    `column_names`, `archive_block`), the refused writes' (`refused_ts`, `refused_topic`,
#:    `refused_message`, `write_error`), the posted levels' `posted_snapshot`, the look-back
#:    checkpoints' (`cut_ts`, `cut_et_date`, `previous_cut_ts`, `look_back_changes`) and the spill
#:    write-back's `spill_file`.
#: 7: a level cross's price, Schwab's LAST_PRICE, by its own name (operator, message 60).
#: 8: level_crosses' ts_et allowed empty, so a cross written since leaves it so (operator,
#:    messages 62 to 64): ALTER COLUMN ... DROP NOT NULL, SQLite 3.53.0 on (docs/SOURCES.md
#:    sqlite-alter-column), which changes the column's definition alone, never a row.
#: 9: the look-back checkpoints' seeds in a column of their own (`look_back_seeds`), so a start
#:    reads only the seeds its replay needs: ADD COLUMN changes no row (docs/SOURCES.md
#:    sqlite-add-column), and each row written before it reads NULL there.
#: 11: the stocks' state of the day in a column of the look-back checkpoints
#:    (`look_back_stocks`), so a start begins from the newest and replays the quotes since;
#:    each row written before it reads NULL there (docs/SOURCES.md sqlite-add-column).
SCHEMA_CHANGES: tuple[tuple[str, ...], ...] = (
    (
        "DROP INDEX IF EXISTS idx_complete_chain_captures_latest",
        "DROP INDEX IF EXISTS idx_snr_sym_ts",
    ),
    (
        "ALTER TABLE total_gamma_moves RENAME COLUMN ts TO levels_ts_utc",
        "ALTER TABLE total_gamma_moves RENAME COLUMN strike_before TO absolute_gamma_strike_before",
        "ALTER TABLE total_gamma_moves RENAME COLUMN strike_after TO absolute_gamma_strike_after",
        "ALTER TABLE total_gamma_moves RENAME COLUMN spot TO LAST_PRICE",
    ),
    (
        "ALTER TABLE stream_quotes_raw RENAME COLUMN symbol TO key",
        "ALTER TABLE stream_quotes_raw RENAME COLUMN native_json TO content",
        "ALTER TABLE stream_quotes_raw RENAME COLUMN schwab_ts TO timestamp",
        "ALTER TABLE stream_book_raw RENAME COLUMN symbol TO key",
        "ALTER TABLE stream_book_raw RENAME COLUMN native_json TO content",
        "ALTER TABLE stream_book_raw RENAME COLUMN schwab_ts TO timestamp",
        "ALTER TABLE stream_options_quotes_raw RENAME COLUMN symbol TO key",
        "ALTER TABLE stream_options_quotes_raw RENAME COLUMN native_json TO content",
        "ALTER TABLE stream_options_quotes_raw RENAME COLUMN schwab_ts TO timestamp",
        "ALTER TABLE stream_bars_raw RENAME COLUMN symbol TO key",
        "ALTER TABLE stream_bars_raw RENAME COLUMN native_json TO content",
        "ALTER TABLE stream_bars_raw RENAME COLUMN schwab_ts TO timestamp",
        "ALTER TABLE stream_news_raw RENAME COLUMN symbol TO key",
        "ALTER TABLE stream_news_raw RENAME COLUMN native_json TO content",
        "ALTER TABLE stream_news_raw RENAME COLUMN schwab_ts TO timestamp",
    ),
    (
        "ALTER TABLE rest_chains_raw RENAME COLUMN symbol TO ticker",
        "ALTER TABLE rest_chains_raw RENAME COLUMN status TO status_code",
        "ALTER TABLE rest_chains_raw RENAME COLUMN body TO chains",
        "ALTER TABLE rest_quotes_raw RENAME COLUMN status TO status_code",
        "ALTER TABLE rest_quotes_raw RENAME COLUMN body TO quotes",
        "ALTER TABLE rest_expirations_raw RENAME COLUMN symbol TO ticker",
        "ALTER TABLE rest_expirations_raw RENAME COLUMN status TO status_code",
        "ALTER TABLE rest_expirations_raw RENAME COLUMN body TO expirationchain",
        "ALTER TABLE stream_pricehistory_raw RENAME COLUMN symbol TO ticker",
        "ALTER TABLE stream_pricehistory_raw RENAME COLUMN series TO history_series",
        "ALTER TABLE stream_pricehistory_raw RENAME COLUMN native_json TO pricehistory",
        "ALTER TABLE stream_markets_raw RENAME COLUMN date TO market_date",
        "ALTER TABLE stream_markets_raw RENAME COLUMN status TO status_code",
        "ALTER TABLE stream_markets_raw RENAME COLUMN native_json TO market_hours",
        "ALTER TABLE complete_chain_captures RENAME COLUMN chains_answer TO chains",
    ),
    (
        "ALTER TABLE stream_watchlist RENAME COLUMN ts_recv TO handled_ts",
        "ALTER TABLE stream_watchlist RENAME COLUMN symbol TO ticker",
        "ALTER TABLE stream_watchlist RENAME COLUMN op TO outcome",
        "ALTER TABLE stream_watchlist RENAME COLUMN tickers_json TO watchlist",
        "ALTER TABLE stream_watchlist RENAME COLUMN status TO status_code",
        "ALTER TABLE stream_watchlist RENAME COLUMN native_json TO quotes",
        "ALTER TABLE stream_subscriptions RENAME COLUMN ts TO ts_recv",
        "ALTER TABLE stream_subscriptions RENAME COLUMN reason TO msg",
        "ALTER TABLE stream_feed_status RENAME COLUMN ts TO checked_ts",
        "ALTER TABLE stream_feed_status RENAME COLUMN service TO feed_service",
        "ALTER TABLE stream_feed_status RENAME COLUMN socket_open TO schwab_socket_open",
        "ALTER TABLE stream_feed_status RENAME COLUMN held TO symbols_held",
    ),
    (
        "ALTER TABLE stream_archive RENAME COLUMN source TO archived_table",
        "ALTER TABLE stream_archive RENAME COLUMN first_ts TO first_ts_recv",
        "ALTER TABLE stream_archive RENAME COLUMN last_ts TO last_ts_recv",
        "ALTER TABLE stream_archive RENAME COLUMN rows TO row_count",
        "ALTER TABLE stream_archive RENAME COLUMN columns TO column_names",
        "ALTER TABLE stream_archive RENAME COLUMN body TO archive_block",
        "ALTER TABLE stream_write_failures RENAME COLUMN ts TO refused_ts",
        "ALTER TABLE stream_write_failures RENAME COLUMN topic TO refused_topic",
        "ALTER TABLE stream_write_failures RENAME COLUMN msg_json TO refused_message",
        "ALTER TABLE stream_write_failures RENAME COLUMN error TO write_error",
        "ALTER TABLE posted_price_levels RENAME COLUMN body TO posted_snapshot",
        "ALTER TABLE lookback_checkpoints RENAME COLUMN ts TO cut_ts",
        "ALTER TABLE lookback_checkpoints RENAME COLUMN day TO cut_et_date",
        "ALTER TABLE lookback_checkpoints RENAME COLUMN prev_ts TO previous_cut_ts",
        "ALTER TABLE lookback_checkpoints RENAME COLUMN body TO look_back_changes",
        "ALTER TABLE stream_spill_progress RENAME COLUMN spill TO spill_file",
    ),
    ("ALTER TABLE level_crosses RENAME COLUMN spot_at_cross TO LAST_PRICE",),
    ("ALTER TABLE level_crosses ALTER COLUMN ts_et DROP NOT NULL",),
    ("ALTER TABLE lookback_checkpoints ADD COLUMN look_back_seeds BLOB",),
    (
        # a database made before either table has none to alter: each is made as it was first
        "CREATE TABLE IF NOT EXISTS matrix_calls (call_ts REAL NOT NULL, "
        "call_et_date TEXT NOT NULL, ticker TEXT NOT NULL, call_sheet BLOB NOT NULL)",
        "CREATE TABLE IF NOT EXISTS matrix_view_calls (call_ts REAL NOT NULL, "
        "call_et_date TEXT NOT NULL, ticker TEXT NOT NULL, call_sheet BLOB NOT NULL)",
        "ALTER TABLE matrix_calls ADD COLUMN matrix_answer BLOB",
        "ALTER TABLE matrix_view_calls ADD COLUMN matrix_answer BLOB",
    ),
    ("ALTER TABLE lookback_checkpoints ADD COLUMN look_back_stocks BLOB",),
)

WAL_SIZE_LIMIT_BYTES = 256 * 1024 * 1024


# ---------------------------------------------------------------------------- message shapes
# The one shape per topic; the daemon builds through these and the writer reads them.


#: Every Schwab message carries, under Schwab's own names, the frame's `timestamp` (ms) that
#: delivered it, the item's `key` (its symbol) and the item itself as `content`, as the Recorder's
#: columns hold them. Which value is current is decided by `timestamp` (docs/DATA_FLOW.md §2 D1).


class VerbatimMessage(TypedDict):
    """quote.*, optquote.*, bar1m.*, futquote.*, futbar1m.*: one LEVELONE or CHART item."""

    ts_recv: float
    timestamp: int | None
    key: str
    content: dict[str, Any]
    src: str


class BookMessage(VerbatimMessage):
    """book.* (NYSE_BOOK / NASDAQ_BOOK / OPTIONS_BOOK) as book_msg builds it, with its service."""

    service: str


class NewsMessage(VerbatimMessage):
    """news.* (NEWS_HEADLINE): Schwab's item and Feed's read of its fields (`headline`).

    Feed builds it (feed.connection.bus_message, its fields read by feed.connection.news_headline);
    the header's news line takes `headline`.
    """

    headline: NewsHeadline


class SubscriptionMessage(TypedDict):
    """sub.* as subscription_msg builds it: one request the daemon sent and Schwab's answer."""

    ts_recv: float
    service: str
    command: str
    keys: list[str]
    code: int | None
    msg: str


class WatchlistMessage(TypedDict):
    """watchlist as capture.watchlist_message builds it: the list after one add or removal."""

    src: str
    handled_ts: float
    watchlist: list[str]
    outcome: str
    ticker: str
    request_id: Any
    status_code: int | None
    quotes: Any  # Schwab's /quotes answer to an add's check, as sent; or why none was made
    text: str


#: an item of Schwab's stream as Feed builds it (feed.connection.bus_message): each carries the
#: `timestamp` of the frame that delivered it, by which the bus orders it (MessageBus._newest)
type StreamItem = VerbatimMessage | BookMessage | NewsMessage


def topic_key(topic: str) -> str:
    """Return the item's key a stream topic names: `optquote.<key>` (Feed publishes it so)."""
    return topic.partition(".")[2]


def book_msg(
    *,
    key: str,
    service: str,
    content: dict[str, Any],
    src: str,
    ts_recv: float,
    timestamp: int | None = None,
) -> BookMessage:
    """book.* (NYSE_BOOK / NASDAQ_BOOK / OPTIONS_BOOK), Schwab's item verbatim, and its service."""
    return {
        **verbatim_msg(key=key, content=content, src=src, ts_recv=ts_recv, timestamp=timestamp),
        "service": service,
    }


def verbatim_msg(
    *,
    key: str,
    content: dict[str, Any],
    src: str,
    ts_recv: float,
    timestamp: int | None = None,
) -> VerbatimMessage:
    """quote.*, optquote.*, bar1m.* and news.*, Schwab's item as sent.

    The services: LEVELONE_EQUITIES, LEVELONE_OPTIONS, CHART_EQUITY and NEWS_HEADLINE. Every field
    Schwab sent in the item, each read once, where it is read (for a quote,
    live_market_plane.record_from_level_one_equity; for a bar, chart_fields). A news message
    carries one thing more: Feed's read of the item's fields, `headline`
    (feed.connection.news_headline), which the header's news line takes.
    """
    return {
        "ts_recv": ts_recv,
        "timestamp": timestamp,
        "key": key,
        "content": content,
        "src": src,
    }


class BarFields(TypedDict):
    """One CHART_EQUITY item's bar fields as Schwab sent them, by Schwab's names."""

    CHART_TIME_MILLIS: Any
    OPEN_PRICE: Any
    HIGH_PRICE: Any
    LOW_PRICE: Any
    CLOSE_PRICE: Any
    VOLUME: Any


def chart_fields(item: dict[str, Any]) -> BarFields:
    """Return one CHART_EQUITY item's bar fields as sent, by Schwab's names.

    The one reader of them, by the names schwab-py gives them, for the bar writer
    (server._write_streamed_bar): the stream's item as it arrives and as the Recorder kept it.
    """
    return BarFields(
        CHART_TIME_MILLIS=item.get("CHART_TIME_MILLIS"),
        OPEN_PRICE=item.get("OPEN_PRICE"),
        HIGH_PRICE=item.get("HIGH_PRICE"),
        LOW_PRICE=item.get("LOW_PRICE"),
        CLOSE_PRICE=item.get("CLOSE_PRICE"),
        VOLUME=item.get("VOLUME"),
    )


def unarchived(blocks: Iterable[bytes]) -> list[tuple[Any, ...]]:
    """Return the rows of archive blocks `blocks`, in order, as their columns held them."""
    return [
        tuple(json.loads(line)) for block in blocks for line in decode_text_blob(block).split("\n")
    ]


def subscription_msg(
    *,
    service: str,
    command: str,
    keys: list[str],
    code: int | None,
    msg: str,
    ts_recv: float,
) -> SubscriptionMessage:
    """sub.* -- one request the daemon sent (`service`, `command`, `keys`) and Schwab's answer.

    `code` and `msg` are the answer's own fields as Schwab sent them (`response[].content.code`,
    `.content.msg`), read at `ts_recv`.
    """
    return {
        "ts_recv": ts_recv,
        "service": service,
        "command": command,
        "keys": list(keys),
        "code": code,
        "msg": msg,
    }


# ---------------------------------------------------------------------------- the bus

#: How a reader takes the bus. LOG: every message, in order -- the database writer, the record of
#: everything Schwab sent (docs/DATA_FLOW.md §2 D4). LATEST, every live reader: for each topic
#: with versions (VERSIONED) that changed since its last read, that topic's current record -- a
#: newer value replaces an older one at once and nothing old waits -- and every message that is
#: its own item, once, in the order published: a message of a topic without versions, and a
#: LEVELONE message that brings a field of the last trade (a trade, MessageBus.publish). What a
#: reader holds is bounded by the number of topics and the items it has not yet taken, never by
#: how fast Schwab sends a value (D3).
LOG, LATEST = "log", "latest"
#: the topics whose messages are versions of one thing, by their kind: a symbol's quote or book, a
#: ticker's chain, a series' candles, a date's sessions. A message of any other topic is its own
#: item -- a /quotes answer for its own contracts, one minute's bar, a news story, the answer to
#: one watchlist request, a raw answer or a status for the record -- and replaces nothing a reader
#: has not yet taken
VERSIONED = frozenset({"quote", "optquote", "futquote", "book", "chain", "pricehistory", "markets"})
#: the end of a LOG reader's messages, put in its queue once the stop is set (_end_at): no topic
LOG_END: tuple[str, Any] = ("", None)
#: the topics whose messages carry only the fields that changed (Schwab's LEVELONE services):
#: their current record merges Schwab's item, `content`, field by field
FIELD_DELTA = frozenset({"quote", "optquote", "futquote"})
#: what a message makes of its topic's current record (MessageBus._newest, _chain): nothing new
#: (it is older, or every field it carries is); a newer version; or a newer version of a LEVELONE
#: record that took a field of the last trade (calc.l1_trade_observation.PRINT_FIELDS), which is
#: also the trade's own item for each LATEST reader
KEPT, NEWER, TRADE = "kept", "newer", "trade"
#: what the stream holds of a symbol it has sent nothing of
NOT_STREAMED = Streamed(NO_TOP, NO_GREEKS)


def read_streamed(content: dict[str, Any], stamps: dict[str, tuple[Any, Any]]) -> Streamed:
    """Read a LEVELONE record's fields (`content`, each stamped as `stamps` holds it).

    Its top of book (option_contract.streamed_top), and its Greeks, volatility, volume and the
    stock's price it carries (option_contract.streamed_greeks), each under Schwab's name at
    Schwab's time of the message that brought it (a message carries only the fields that
    changed); a Greek Schwab sends as -999 is no value. TOTAL_VOLUME is read here, its one
    reader, which reads a book level's too: a count as sent (a reported 0 is 0, AGENTS.md rule
    2), one that is not a count not held. CLOSE_PRICE is read here too, its one reader, which
    reads a 1-minute bar's (chart_fields): a contract's or a stock's prior close as sent, one
    that is not a number held as none at its time. Read once per version of the record, on its
    first read (streamed_record).
    """
    count = schwab_count(content.get("TOTAL_VOLUME"))
    volume = NOT_SENT if count is None else stamped(count, stamps["TOTAL_VOLUME"])
    sent = content.get("CLOSE_PRICE")
    close = NOT_SENT if sent is None else stamped(schwab_number(sent), stamps["CLOSE_PRICE"])
    return Streamed(streamed_top(content), streamed_greeks(content, stamps, volume, close))


def streamed_record(record: LevelOneRecord | None) -> Streamed:
    """Return what the stream holds of a LEVELONE record on the bus, (topic, record).

    Its fields read on the first read of this version of the record (read_streamed) and held in
    it as `streamed`; NOT_STREAMED when the bus holds no record. A version is never changed: a
    message makes a new record (MessageBus._merge), so a read on any thread reads one version
    whole, and two first reads at once read the same fields and hold equal values.
    """
    if record is None:
        return NOT_STREAMED
    _, rec = record
    held: Streamed | None = rec["streamed"]
    if held is None:
        held = read_streamed(rec["content"], rec["field_ts"])
        rec["streamed"] = held
    return held


def brought(
    version: Mapping[str, Any], before: Mapping[str, Any] | None, fields: Iterable[str]
) -> bool:
    """Tell whether a version of a LEVELONE record holds one of `fields` its reader has not taken.

    One the version `before` it (the one the reader took last) did not hold with the same stamp:
    a message merged into it brought the field, however many came after it (MessageBus._merge
    keeps each field's newest by Schwab's time). To a reader that took none (`before` None), every
    field it holds is new. Never by a receive time: a reader that fell behind takes one version
    for several messages, whose newest may bring none.
    """
    stamps: Mapping[str, Any] = version["field_ts"]
    if before is None:
        return any(f in stamps for f in fields)
    held: Mapping[str, Any] = before["field_ts"]
    return any(f in stamps and stamps[f] != held.get(f) for f in fields)


#: a LEVELONE_OPTIONS record's fields its contract's look-back reads (state.OrderFlowState
#: _take_record): its volume and the stock's price (read_streamed), its Greeks and volatility
#: (streamed_greeks), its quote (quotes_at_trade) and its last trade (PRINT_FIELDS)
LOOK_BACK_FIELDS = frozenset(
    (
        "TOTAL_VOLUME",
        "UNDERLYING_PRICE",
        *(g.upper() for g in GREEK_FIELDS),
        *QUOTE_FIELDS,
        *PRINT_FIELDS,
    )
)


class LookBackSeed(TypedDict):
    """A LEVELONE_OPTIONS record's version as its contract's look-back reads it (look_back_seed).

    `content` holds its LOOK_BACK_FIELDS, `field_ts` each one's stamp (Schwab's time, the receipt
    time; a list once read back from a checkpoint), `quote_before` the quote its newest replaced.
    """

    key: str
    src: str
    ts_recv: float
    timestamp: int | None
    content: dict[str, Any]
    field_ts: dict[str, Any]
    quote_before: dict[str, Any]


class LevelOneVersion(LookBackSeed):
    """A version of a LEVELONE record as the bus holds it (MessageBus._merge), or a seed begins it.

    `streamed` is its fields once read (streamed_record), `brought_trade` whether the message that
    made it took a field of the last trade. A seed's version (seeded) is unread and brought none.
    """

    streamed: Streamed | None
    brought_trade: bool


#: a LEVELONE record on the bus as a reader takes it: its topic and the version
type LevelOneRecord = tuple[str, LevelOneVersion]


def whole_seed(version: LevelOneVersion) -> LookBackSeed:
    """Return a LEVELONE record's version whole, as a start begins the record again (seeded).

    Every field it holds with its stamp, and its own key and times: a stock's quote steps and
    READs read its whole record (state.OrderFlowState.stocks_kept).
    """
    return {
        "key": version["key"],
        "src": version["src"],
        "ts_recv": version["ts_recv"],
        "timestamp": version["timestamp"],
        "content": version["content"],
        "field_ts": version["field_ts"],
        "quote_before": version["quote_before"],
    }


def look_back_seed(version: LevelOneVersion) -> LookBackSeed:
    """Return a LEVELONE_OPTIONS record's version as its contract's look-back reads it: its seed.

    Its LOOK_BACK_FIELDS it holds, each with its stamp, the quote its newest replaced, and its own
    key and times. A checkpoint keeps it (state.OrderFlowState.checkpoint), and a start's
    replay begins the record from it (seeded), so each message replayed merges into the record
    and is read as it was when it came live.
    """
    content, stamps = version["content"], version["field_ts"]
    held = [f for f in content if f in LOOK_BACK_FIELDS]
    return {
        **whole_seed(version),
        "content": {f: content[f] for f in held},
        "field_ts": {f: stamps[f] for f in held},
    }


def seeded(seed: LookBackSeed) -> LevelOneVersion:
    """Return the version of a LEVELONE_OPTIONS record a `seed` (look_back_seed) begins, unread."""
    return LevelOneVersion(**seed, streamed=None, brought_trade=False)


def quotes_at_trade(record: LevelOneRecord) -> tuple[StreamedTop, StreamedTop]:
    """Return the quotes a version of a LEVELONE record held when it came, read as its top is.

    `record` is the version a message that brought a trade made (MessageBus.publish: the trade's
    own item): its newest quote and the one that quote replaced (`quote_before`), each its quote
    fields (QUOTE_FIELDS) as they stood when the trade came, however many messages came after it.
    NO_TOP's values for a quote not yet sent. Read when a print is kept
    (state.OrderFlowState.push_level_one), not on every message.
    """
    _, rec = record
    held = rec["content"]
    return (
        streamed_top({q: held[q] for q in QUOTE_FIELDS if q in held}),
        streamed_top(rec["quote_before"]),
    )


def read_book(content_item: dict[str, Any], service: str) -> Book | None:
    """Read a Schwab book message; this is its one reader.

    None when it carries neither side (a side Schwab sent no levels for is empty).
    """
    if content_item.get("BIDS") is None and content_item.get("ASKS") is None:
        return None
    return Book(
        service,
        schwab_time_ms(content_item.get("BOOK_TIME")),
        tuple(_side_levels(content_item, "BIDS")),
        tuple(_side_levels(content_item, "ASKS")),
    )


def _side_levels(content_item: dict[str, Any], side: str) -> list[Level]:
    """Return one side of a Schwab book, "BIDS" or "ASKS".

    (price, TOTAL_VOLUME, the level's per-exchange sizes) for each level, as sent. A level
    without a number for both price and size is not a level.
    """
    price_key, size_key = (
        ("BID_PRICE", "BID_VOLUME") if side == "BIDS" else ("ASK_PRICE", "ASK_VOLUME")
    )
    raw: Json = content_item.get(side)
    if not raw:
        return []
    out: list[Level] = []
    for level in raw if isinstance(raw, list) else [raw]:
        for lv in level if isinstance(level, list) else [level]:
            if not isinstance(lv, dict):
                continue
            p = schwab_number(lv.get(price_key))
            v = schwab_count(lv.get("TOTAL_VOLUME"))
            if p is not None and v is not None:
                out.append((p, v, _exchange_sizes(lv.get(side), size_key)))
    return out


def _exchange_sizes(rows: Json, size_key: str) -> Exchanges | None:
    """Return a level's own rows, one per exchange or market maker, as sent.

    Each row is (EXCHANGE, BID_VOLUME or ASK_VOLUME, its quote time;
    docs/schwab/schwab_streamer_api.pdf §4 Book Market Makers: field 2, "Quote time in
    milliseconds", which schwab-py names SEQUENCE; None when not sent, or sent as 0, which is no
    time: schwab_time_ms). None when the level carries none, or a row lacks its code or size.
    """
    if not isinstance(rows, list) or not rows:
        return None
    out: list[tuple[str, float, float | None]] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        code, size = row.get("EXCHANGE"), schwab_count(row.get(size_key))
        if not isinstance(code, str) or not code or size is None:
            return None
        out.append((code, size, schwab_time_ms(row.get("SEQUENCE"))))
    return tuple(out)


def current_key(topic: str, msg: BusMessage | Mapping[str, Any]) -> str:
    """Return a topic's key in the current state, by its source and, for a book, its service.

    By its source (`src`: a message from elsewhere is never merged into Schwab's record) and,
    for a book, its service (NYSE_BOOK and NASDAQ_BOOK are two books of one symbol).
    """
    if topic.startswith("book."):
        return f"{topic}@{msg.get('service')}#{msg.get('src')}"
    return f"{topic}#{msg.get('src')}"


#: each Schwab service's bus topic kind and the source its messages carry
SERVICE_TOPIC = {
    "LEVELONE_EQUITIES": ("quote", "schwab_l1"),
    "CHART_EQUITY": ("bar1m", "schwab_chart"),
    "LEVELONE_OPTIONS": ("optquote", "schwab_options_l1"),
    "NEWS_HEADLINE": ("news", "schwab_news"),
    "NYSE_BOOK": ("book", "schwab_book"),
    "NASDAQ_BOOK": ("book", "schwab_book"),
    "OPTIONS_BOOK": ("book", "schwab_book"),
    "LEVELONE_FUTURES": ("futquote", "schwab_futures_l1"),
    "CHART_FUTURES": ("futbar1m", "schwab_futures_chart"),
}


def held_key(service: str, sym: str) -> str:
    """Return the current-record key of `sym` streamed on Schwab `service` (current_key)."""
    kind, src = SERVICE_TOPIC[service]
    return current_key(f"{kind}.{sym}", {"service": service, "src": src})


def _older(t: float | None, than: float | None) -> bool:
    """`t` is older than `than` by Schwab's time; a message without one cannot be compared."""
    return t is not None and than is not None and t < than


#: the sources of Schwab's stream items (SERVICE_TOPIC), each built by feed.connection.bus_message
STREAM_SOURCES = frozenset(src for _, src in SERVICE_TOPIC.values())


def _streamed(msg: BusMessage) -> TypeIs[StreamItem]:
    """Tell whether `msg` is an item of Schwab's stream (StreamItem), by its source."""
    return msg.get("src") in STREAM_SOURCES


def _came_before(msg: StreamItem, held: StreamItem | None) -> bool:
    """Tell whether `msg` is older by Schwab's time than the item of its key the bus holds."""
    return held is not None and _older(msg["timestamp"], held["timestamp"])


def _own(topic: str) -> bool:
    """Tell whether a topic's message is its own item, no version of the one before (VERSIONED)."""
    return topic.split(".", 1)[0] not in VERSIONED


@dataclass
class Subscription:
    """One reader of the bus: the topics it reads (`prefix`), how (`policy`), and what waits."""

    prefix: str
    policy: str
    current: dict[str, tuple[str, Any]]  # the bus's current state
    #: LOG: every message, then LOG_END at the stop (_end_at)
    queue: asyncio.Queue[tuple[str, Any]] = field(default_factory=asyncio.Queue[tuple[str, Any]])
    #: LATEST, in the order each came: a changed topic's key (its current record is read when it
    #: is taken, so a newer version replaces one that still waits), or a message that is its own
    #: item, under a key of its own (`items`), with the message (a trade's: the version of its
    #: record it made)
    changed: dict[str, tuple[str, Any] | None] = field(
        default_factory=dict[str, tuple[str, Any] | None]
    )
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    item_counter: itertools.count[int] = field(default_factory=itertools.count)

    def deliver(self, key: str, topic: str, msg: Any, own: bool) -> None:
        """Hand over a message: its topic's record at `key`, or `own`, the item itself.

        An item stands in for its topic's record waiting at `key`: a trade's item is that record's
        newest version (MessageBus.publish), so a reader takes each version in the order made and
        never one older than one it took.
        """
        if self.policy == LOG:
            self.queue.put_nowait((topic, msg))
            return
        if own:
            self.changed.pop(key, None)
            self.changed[f"#{next(self.item_counter)}"] = (topic, msg)
        else:
            self.changed[key] = None
        self.wake.set()

    def _take(self, key: str) -> tuple[str, Any]:
        """Take what waits at `key`: an item itself, or its topic's current record.

        A topic is marked changed only once the bus holds its record (MessageBus.publish writes
        it first), and the bus never lets one go.
        """
        item = self.changed.pop(key)
        return self.current[key] if item is None else item

    async def get(self) -> tuple[str, Any]:
        """Return the next message (LOG), or the next of what waits (LATEST).

        LATEST: a changed topic's (topic, current record), or an item's (topic, message). A
        chain's record is its parts, in order.
        """
        if self.policy == LOG:
            return await self.queue.get()
        while True:
            if self.changed:
                return self._take(next(iter(self.changed)))
            self.wake.clear()
            await self.wake.wait()

    def taken(self, most: int) -> list[tuple[str, Any]]:
        """Return up to `most` of what waits for a LATEST reader, now, in the order each came.

        A changed topic's current record, or an item's message.
        """
        keys = list(itertools.islice(self.changed, most))
        return [self._take(key) for key in keys]


async def _end_at(stop: asyncio.Event, sub: Subscription) -> None:
    """Put the end of a LOG reader's messages (LOG_END) into its queue once `stop` is set.

    It goes behind every message delivered before the stop, so the reader takes those first.
    """
    await stop.wait()
    sub.queue.put_nowait(LOG_END)


class MessageBus:
    """Every Schwab message is published once.

    It becomes its topic's current record -- the newest by Schwab's time (the frame's
    `timestamp`; a chain by its fetch time): a LEVELONE message merged field by field, its
    fields read on the first read of each version (streamed_record), a book, bar or news item whole,
    a chain whole once all its parts are in -- and each reader takes it by its policy (LOG or
    LATEST). A message that is its own item (a topic not VERSIONED) is also handed to each LATEST
    reader itself: the one after it never replaces it before it is taken, and a reader that
    subscribes later starts with the newest alone. So is a trade: a LEVELONE message that brings a
    field of the last trade (`brought_trade`) hands each LATEST reader the version of the record
    it made, so no trade is replaced by the next before a reader takes it; a reader that
    subscribes later starts with each record's newest trade and record. A LEVELONE record also
    keeps the quote its newest quote replaced (`quote_before`): Schwab sends a trade with the quote
    that followed it, so a trade is read against the quote in force when it was made
    (calc.l1_trade_observation.quote_in_force), of the quotes its own version holds
    (quotes_at_trade).
    """

    def __init__(self) -> None:
        """Start with no reader and no record."""
        self._subs: list[Subscription] = []
        #: key (current_key) -> (topic, record)
        # a topic's record (a dict); a chain's, its parts (a list)
        self.current: dict[str, tuple[str, Any]] = {}
        #: chain topic -> (fetch time, {part: message}, parts): the newest fetch, filling
        self._chains: dict[str, tuple[float, dict[int, Mapping[str, Any]], int]] = {}
        #: key (current_key) -> the version of a LEVELONE record that brought its last trade: the
        #: trade's item a reader that subscribes later starts with (subscribe)
        self._trades: dict[str, dict[str, Any]] = {}

    def subscribe(self, prefix: str, *, policy: str = LATEST) -> Subscription:
        """Subscribe a reader; a LATEST one starts with every current record under `prefix`.

        A LEVELONE record that a message bringing no trade made newer comes after its last trade's
        item: the newest trade is never lost behind a later quote.
        """
        sub = Subscription(prefix=prefix, policy=policy, current=self.current)
        if policy == LATEST:
            for key, (topic, record) in self.current.items():
                if not topic.startswith(prefix):
                    continue
                if key in self._trades and self._trades[key] is not record:
                    sub.deliver(key, topic, self._trades[key], True)
                sub.deliver(key, topic, record, _own(topic))
        self._subs.append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        """Stop delivering to `sub`, a subscription of this bus (each reader ends its own once)."""
        self._subs.remove(sub)

    def publish(self, topic: str, msg: BusMessage) -> None:
        """Take `msg` into its topic's current record and hand it to each reader by its policy."""
        key = current_key(topic, msg)
        chain = topic.startswith("chain.")
        made = self._chain(key, topic, msg) if chain else self._newest(key, topic, msg)
        # a message that is its own item reaches every live reader itself: the next one of its
        # topic is another answer, bar or story, never a newer version of this one. So does a
        # trade, as the version of its record it made: the next message of its symbol never
        # replaces it before a reader takes it
        item = msg if _own(topic) else self.current[key][1] if made == TRADE else None
        for sub in self._subs:
            if not topic.startswith(sub.prefix):
                continue
            # a chain's record is its own history (the chain sweep writes it), never the log's
            if sub.policy == LOG and not chain:
                sub.deliver(key, topic, msg, False)
            elif sub.policy == LATEST and (item is not None or made != KEPT):
                sub.deliver(key, topic, item, item is not None)

    def _newest(self, key: str, topic: str, msg: BusMessage) -> str:
        """Make `msg` part of its topic's current record where it is the newest by Schwab's time.

        Returns what it made of the record: KEPT, NEWER, or TRADE. A LEVELONE item's fields are
        merged into its record (_merge); another stream item replaces the one held unless it is
        older; any other message carries no time of Schwab's, so the one taken last is the newest.
        """
        held = self.current[key][1] if key in self.current else None
        if _streamed(msg) and topic.split(".", 1)[0] in FIELD_DELTA:
            return self._merge(key, topic, msg, held)
        if _streamed(msg) and _came_before(msg, held):
            return KEPT
        self.current[key] = (topic, msg)
        return NEWER

    def _merge(self, key: str, topic: str, msg: StreamItem, rec: LevelOneVersion | None) -> str:
        """Merge a LEVELONE item's fields into its record `rec`, each where it is the newest.

        By Schwab's time; returns KEPT (it brought no field newer than the record's), NEWER, or
        TRADE.
        """
        t, body = msg["timestamp"], msg["content"]
        stamp = (t, msg["ts_recv"])
        before: dict[str, Any] = {}
        # a message that brings a field of the last trade, among those it takes, is a trade: the
        # version it makes holds the trade with the quotes in force then (quotes_at_trade).
        # Whether it is a new trade or the held one restated is the tape's to read, by
        # calc.l1_trade_observation.is_adjacent_restatement
        if rec is None:  # every field it brings is taken
            merged, stamps, top = dict(body), dict.fromkeys(body, stamp), msg
            traded = not body.keys().isdisjoint(PRINT_FIELDS)
        else:
            merged, stamps = dict(rec["content"]), dict(rec["field_ts"])
            took = [f for f in body if f not in stamps or not _older(t, stamps[f][0])]
            if not took:
                return KEPT
            # the quote this message replaces, whole as the record held it: a message that changes
            # a quote field the record holds. One that brings no quote field, restates the quote
            # held, or only fills in a field never sent, leaves the one kept before
            before = rec["quote_before"]
            for f in QUOTE_FIELDS:
                if f in body and f in merged and body[f] != merged[f] and f in took:
                    before = {q: merged[q] for q in QUOTE_FIELDS if q in merged}
                    break
            for f in took:
                merged[f], stamps[f] = body[f], stamp
            top = rec if _older(t, rec["timestamp"]) else msg  # the record's own time
            traded = not PRINT_FIELDS.isdisjoint(took)
        # a new version of the record, whose fields are read on its first read (streamed_record)
        version: dict[str, Any] = {
            **top,
            "content": merged,
            "field_ts": stamps,
            "streamed": None,
            "quote_before": before,
            "brought_trade": traded,
        }
        self.current[key] = (topic, version)
        if not traded:
            return NEWER
        self._trades[key] = version
        return TRADE

    def _chain(self, key: str, topic: str, msg: Mapping[str, Any]) -> str:
        """Take a chain part (a failed fetch is its one part).

        The newest fetch of the ticker is kept; once all its parts are in it replaces the current
        chain whole (NEWER; else KEPT).
        """
        ts = msg["ts_recv"]
        held: tuple[float, dict[int, Mapping[str, Any]], int] | None
        held = self._chains.get(key)
        if held is not None and ts < held[0]:
            return KEPT  # an older fetch: never current
        if held is None or ts > held[0]:
            held = (ts, {}, msg["parts"])
            self._chains[key] = held
        held[1][msg["part"]] = msg
        if len(held[1]) < held[2]:
            return KEPT
        self.current[key] = (topic, [held[1][i] for i in sorted(held[1])])
        return NEWER


class ServiceAge(TypedDict):
    """How long before the report a Schwab service last carried data (HealthRegistry.report)."""

    age_sec: float


class HealthRegistry:
    """When each Schwab service last carried data: an observation, not a liveness verdict.

    Live is live_market_plane.feed_live_for -- Schwab sends only changes, so a quiet service on
    an open socket is live.
    """

    def __init__(self) -> None:
        """Start with no service heard from."""
        self._last: dict[str, float] = {}

    def beat(self, feed: str, ts: float) -> None:
        """Record that `feed` carried data at `ts`."""
        self._last[feed] = ts

    def last(self, feed: str) -> float | None:
        """When this feed last carried data (None: never, this connection)."""
        return self._last.get(feed)

    def report(self, now: float) -> dict[str, ServiceAge]:
        """Return how long before `now` each service last carried data."""
        return {f: {"age_sec": now - ts} for f, ts in self._last.items()}


# ---------------------------------------------------------------------------- the writer

#: the topic kind of a ticker's price levels as posted (PostedLevelsMessage), the console's own
#: (CaptureWriter.post), each replacing the ticker's row of posted_price_levels
POSTED_LEVELS = "postedlevels"


class PostedLevelsMessage(TypedDict):
    """A ticker's price levels as posted at `posted_ts`, its row of posted_price_levels.

    The snapshot as calc.liquidity_value_engine.posted_snapshot keeps it; its session is the
    row's session_date.
    """

    ticker: str
    posted_ts: float
    posted_snapshot: PostedSnapshot


#: the topic kind of the option contracts' look-back checkpoint (LookBackCheckpoint), the
#: console's own (CaptureWriter.checkpoint), one row of lookback_checkpoints each
LOOK_BACK = "lookback"


class LookBackCheckpoint(TypedDict):
    """The option contracts' look-back records at the cut `cut_ts`, a row of lookback_checkpoints.

    `look_back_changes`: each contract changed since the checkpoint cut at `previous_cut_ts`
    (None: none before it), as state.OrderFlowState.checkpoint writes it and restore reads it
    back; `look_back_seeds`: each of those contracts' seed (look_back_seed), read back only for a
    contract a start replays; `look_back_stocks`: each stock's quote steps, READs and trades
    of the day, whole, as JSON text (state.OrderFlowState.stocks_kept), every STOCKS_KEPT_SEC
    and None between; `cut_et_date`: the cut's ET date.
    """

    cut_ts: float
    cut_et_date: str
    previous_cut_ts: float | None
    look_back_changes: dict[str, Any]
    look_back_seeds: dict[str, LookBackSeed]
    look_back_stocks: str | None


#: the topic kinds of a call of the Confluence matrix (MatrixCallMessage) and of a session of them
#: marked (MatrixDayMessage), the console's own (CaptureWriter.store_matrix_call,
#: store_matrix_day), one row of matrix_calls or matrix_days each
MATRIX_CALL, MATRIX_DAY = "matrixcall", "matrixday"
#: the topic kind of a call of a picked expiry (store_matrix_view_call), a MatrixCallMessage
#: too, one row of matrix_view_calls
MATRIX_VIEW_CALL = "matrixviewcall"


class MatrixCallMessage(TypedDict):
    """What the matrix said of `ticker` at `call_ts`, a row of matrix_calls.

    `call_et_date`: the call's ET date; `call_sheet`: calc.matrix_report.CallSheet;
    `matrix_answer`: the answer a page was sent (push.confluence.MatrixAnswer), None when none was.
    """

    call_ts: float
    call_et_date: str
    ticker: str
    call_sheet: Mapping[str, Any]
    matrix_answer: Mapping[str, Any] | None


class MatrixDayMessage(TypedDict):
    """A ticker's session of calls, marked at `marked_ts`, a row of matrix_days.

    `day_mark`: calc.matrix_report.DayMark, its `call_et_date` the row's: the calls' ET date.
    """

    call_et_date: str
    ticker: str
    marked_ts: float
    day_mark: Mapping[str, Any]


def _matrix_call_row(m: MatrixCallMessage) -> tuple[float, str, str, bytes, bytes | None]:
    """Return a call of the matrix as its matrix_calls row."""
    answer = m["matrix_answer"]
    return (
        m["call_ts"],
        m["call_et_date"],
        m["ticker"],
        encode_json_blob(m["call_sheet"], default=None),
        None if answer is None else encode_json_blob(answer, default=None),
    )


def _matrix_day_row(m: MatrixDayMessage) -> tuple[str, str, float, bytes]:
    """Return a marked session as its matrix_days row."""
    return (
        m["call_et_date"],
        m["ticker"],
        m["marked_ts"],
        encode_json_blob(m["day_mark"], default=None),
    )


#: the topic kind of a move of Gamma Total (TotalGammaMoveMessage), the console's own
#: (CaptureWriter.total_gamma), one row of total_gamma_moves each
TOTAL_GAMMA = "totalgamma"


class TotalGammaMoveMessage(TypedDict):
    """One book's move of Gamma Total at the levels' time, a row of total_gamma_moves.

    Each field is named as calc.terrain_engine.TotalGammaChange and TotalGammaMove name it (`book`:
    "Regular" or "0DTE"); `LAST_PRICE` is Schwab's, the price the levels were computed at (None:
    not known; server._priced_at).
    """

    levels_ts_utc: float
    ticker: str
    book: str
    absolute_gamma_strike_before: float
    absolute_gamma_strike_after: float
    LAST_PRICE: float | None


def _total_gamma_row(
    m: TotalGammaMoveMessage,
) -> tuple[float, str, str, float, float, float | None]:
    """Return one book's move as its total_gamma_moves row, each field under its column's name."""
    return (
        m["levels_ts_utc"],
        m["ticker"],
        m["book"],
        m["absolute_gamma_strike_before"],
        m["absolute_gamma_strike_after"],
        m["LAST_PRICE"],
    )


#: the topic kind of a change of a price level's READ (LevelReadChangeMessage), the console's
#: own (CaptureWriter.level_read), one row of level_read_changes each
READ_CHANGE = "levelread"


class LevelReadChangeMessage(TypedDict):
    """One change of the READ of `ticker`'s price level, a row of level_read_changes.

    `read_version`: calc.level_read.READ_VERSION when it was read; every other field is named
    as calc.level_read.ReadChange names it, `LAST_PRICE` Schwab's.
    """

    ticker: str
    read_version: str
    read_ts: float
    read_level: float
    read_state: str
    read_side: str
    read_opposed: bool
    read_trigger: str
    LAST_PRICE: float | None
    read_mid: float | None
    read_tolerance: float | None
    read_quote_flow: float | None


def _read_change_row(
    m: LevelReadChangeMessage,
) -> tuple[
    float,
    str,
    str,
    float,
    str,
    str,
    bool,
    str,
    float | None,
    float | None,
    float | None,
    float | None,
]:
    """Return one change of a READ as its level_read_changes row, each field under its name."""
    return (
        m["read_ts"],
        m["ticker"],
        m["read_version"],
        m["read_level"],
        m["read_state"],
        m["read_side"],
        m["read_opposed"],
        m["read_trigger"],
        m["LAST_PRICE"],
        m["read_mid"],
        m["read_tolerance"],
        m["read_quote_flow"],
    )


class PriceHistory(TypedDict):
    """A ticker's /pricehistory answer for one series, as the bar writer takes it.

    `pricehistory` is Schwab's whole answer as sent (its candles and every other field),
    `history_series` the series asked (feed.chain_sweep.PRICE_HISTORY).
    """

    ticker: str
    history_series: str
    pricehistory: dict[str, Any]


class PriceHistoryMessage(PriceHistory):
    """A price history as its bus message (feed.chain_sweep.price_history_message).

    A row of stream_pricehistory_raw: its source beside it, and when its answer was read.
    """

    src: str
    ts_recv: float


class MarketsMessage(TypedDict):
    """Schwab's /markets answer for a date as its bus message (feed.chain_sweep.markets_message).

    A row of stream_markets_raw: `market_hours` the answer as sent, `status_code` its HTTP status.
    """

    src: str
    market_date: str
    ts_recv: float
    status_code: int
    market_hours: dict[str, Any]


class ChainAnswerMessage(TypedDict):
    """One expiry's /chains answer as its bus message (feed.chain_sweep.chain_answer_message).

    A row of rest_chains_raw: `chains` the answer's body exactly as received, `status_code` its
    HTTP status.
    """

    src: str
    ticker: str
    expiry: str
    ts_recv: float
    status_code: int
    chains: str


class ExpirationsAnswerMessage(TypedDict):
    """One /expirationchain answer as its bus message (chain_sweep.expirations_answer_message).

    A row of rest_expirations_raw: `expirationchain` the body exactly as received.
    """

    src: str
    ticker: str
    ts_recv: float
    status_code: int
    expirationchain: str


class QuotesAnswerMessage(TypedDict):
    """One /quotes answer as its bus message (feed.chain_sweep.quotes_answer_message).

    A row of rest_quotes_raw: `quotes` the body exactly as received.
    """

    src: str
    ts_recv: float
    status_code: int
    quotes: str


def _price_history_row(m: PriceHistoryMessage) -> tuple[float, str, str, str]:
    """Return one price history as its stream_pricehistory_raw row, the answer as sent."""
    return (m["ts_recv"], m["ticker"], m["history_series"], json.dumps(m["pricehistory"]))


def _markets_row(m: MarketsMessage) -> tuple[float, str, int, str]:
    """Return one /markets answer as its stream_markets_raw row, the answer as sent."""
    return (m["ts_recv"], m["market_date"], m["status_code"], json.dumps(m["market_hours"]))


def _chain_answer_row(m: ChainAnswerMessage) -> tuple[float, str, str, int, bytes]:
    """Return one /chains answer as its rest_chains_raw row, the body compressed losslessly."""
    return (m["ts_recv"], m["ticker"], m["expiry"], m["status_code"], encode_text_blob(m["chains"]))


def _expirations_answer_row(m: ExpirationsAnswerMessage) -> tuple[float, str, int, bytes]:
    """Return one /expirationchain answer as its rest_expirations_raw row, compressed losslessly."""
    return (m["ts_recv"], m["ticker"], m["status_code"], encode_text_blob(m["expirationchain"]))


def _quotes_answer_row(m: QuotesAnswerMessage) -> tuple[float, int, bytes]:
    """Return one /quotes answer as its rest_quotes_raw row, the body compressed losslessly."""
    return (m["ts_recv"], m["status_code"], encode_text_blob(m["quotes"]))


def _item_row(m: VerbatimMessage) -> tuple[float, str, str, int | None]:
    """Return one streamed item as its row (ts_recv, key, content, timestamp), Schwab's names."""
    return (m["ts_recv"], m["key"], json.dumps(m["content"]), m["timestamp"])


def _book_row(m: BookMessage) -> tuple[float, str, str, str, int | None]:
    """Return one book as its stream_book_raw row, its service beside Schwab's item."""
    return (m["ts_recv"], m["key"], m["service"], json.dumps(m["content"]), m["timestamp"])


def _subscription_row(m: SubscriptionMessage) -> tuple[float, str, str, str, int | None, str]:
    """Return one answer of Schwab's to a request as its stream_subscriptions row."""
    return (
        m["ts_recv"],
        m["service"],
        m["command"],
        json.dumps(m["keys"]),
        m["code"],
        m["msg"],
    )


def _watchlist_row(m: WatchlistMessage) -> tuple[float, str, str, str, int | None, str]:
    """Return the watchlist after one add or removal as its stream_watchlist row."""
    return (
        m["handled_ts"],
        m["ticker"],
        m["outcome"],
        json.dumps(m["watchlist"]),
        m["status_code"],
        json.dumps(m["quotes"]),
    )


def _posted_levels_row(m: PostedLevelsMessage) -> tuple[str, str, float, bytes]:
    """Return a ticker's price levels as posted as its posted_price_levels row."""
    return (
        m["ticker"],
        m["posted_snapshot"]["session_date"],
        m["posted_ts"],
        encode_json_blob(m["posted_snapshot"], default=None),
    )


def look_back_changes_blob(changes: dict[str, Any]) -> bytes:
    """Return a checkpoint's changes as stored: its `values` as their bytes under the rest.

    The message carries the arrays' bytes as base64 text, so it is held, spilled and kept
    as any message is (_spill_record); stored, they are the bytes themselves, which a start
    reads in bulk (state.OrderFlowState.restore).
    """
    head = {k: v for k, v in changes.items() if k != "values"}
    return encode_headed_blob(head, base64.b64decode(changes["values"]))


def _look_back_row(
    m: LookBackCheckpoint,
) -> tuple[float, str, float | None, bytes, bytes, bytes | None]:
    """Return a look-back checkpoint as its lookback_checkpoints row."""
    stocks = m["look_back_stocks"]
    return (
        m["cut_ts"],
        m["cut_et_date"],
        m["previous_cut_ts"],
        look_back_changes_blob(m["look_back_changes"]),
        encode_json_blob(m["look_back_seeds"], default=None),
        None if stocks is None else encode_text_blob(stocks),
    )


#: each kind's insert and the row it binds, built from the message. The builder is handed every
#: message of its kind as it came, one without the shape its table needs included: what it raises
#: then is the message's own failure (ROW_FAILURES), so its parameter is not a dict by type.
_INSERTS: dict[str, tuple[str, Callable[[Any], tuple[Any, ...]]]] = {
    "feedstatus": (
        "INSERT INTO stream_feed_status(checked_ts,feed_service,schwab_socket_open,"
        "schwab_last_frame_ts,symbols_held,last_data_ts) VALUES(?,?,?,?,?,?)",
        lambda m: (
            m["checked_ts"],
            m["feed_service"],
            int(m["schwab_socket_open"]),
            m.get("schwab_last_frame_ts"),
            m["symbols_held"],
            m.get("last_data_ts"),
        ),
    ),
    "quote": (
        "INSERT INTO stream_quotes_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
        _item_row,
    ),
    "book": (
        "INSERT INTO stream_book_raw(ts_recv,key,service,content,timestamp) VALUES(?,?,?,?,?)",
        _book_row,
    ),
    "optquote": (
        "INSERT INTO stream_options_quotes_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
        _item_row,
    ),
    "bar1m": (
        "INSERT INTO stream_bars_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
        _item_row,
    ),
    "news": (
        "INSERT INTO stream_news_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
        _item_row,
    ),
    "futquote": (
        "INSERT INTO stream_futures_quotes_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
        _item_row,
    ),
    "futbar1m": (
        "INSERT INTO stream_futures_bars_raw(ts_recv,key,content,timestamp) VALUES(?,?,?,?)",
        _item_row,
    ),
    "pricehistory": (
        "INSERT INTO stream_pricehistory_raw(ts_recv,ticker,history_series,pricehistory) "
        "VALUES(?,?,?,?)",
        _price_history_row,
    ),
    "chainanswer": (
        "INSERT INTO rest_chains_raw(ts_recv,ticker,expiry,status_code,chains) VALUES(?,?,?,?,?)",
        _chain_answer_row,
    ),
    "quotesanswer": (
        "INSERT INTO rest_quotes_raw(ts_recv,status_code,quotes) VALUES(?,?,?)",
        _quotes_answer_row,
    ),
    "expirationsanswer": (
        "INSERT INTO rest_expirations_raw(ts_recv,ticker,status_code,expirationchain) "
        "VALUES(?,?,?,?)",
        _expirations_answer_row,
    ),
    "markets": (
        "INSERT INTO stream_markets_raw(ts_recv,market_date,status_code,market_hours) "
        "VALUES(?,?,?,?)",
        _markets_row,
    ),
    "watchlist": (
        "INSERT INTO stream_watchlist(handled_ts,ticker,outcome,watchlist,status_code,quotes) "
        "VALUES(?,?,?,?,?,?)",
        _watchlist_row,
    ),
    "sub": (
        "INSERT INTO stream_subscriptions(ts_recv,service,command,symbols_json,code,msg) "
        "VALUES(?,?,?,?,?,?)",
        _subscription_row,
    ),
    # the ticker's one row, replaced (CaptureWriter.post): a statement's later row for a ticker
    # replaces its earlier one, so the newest posted stands
    POSTED_LEVELS: (
        "INSERT OR REPLACE INTO posted_price_levels(ticker,session_date,posted_ts,"
        "posted_snapshot) VALUES(?,?,?,?)",
        _posted_levels_row,
    ),
    # one row a checkpoint, whole or not written (CaptureWriter.checkpoint)
    LOOK_BACK: (
        "INSERT INTO lookback_checkpoints(cut_ts,cut_et_date,previous_cut_ts,look_back_changes,"
        "look_back_seeds,look_back_stocks) VALUES(?,?,?,?,?,?)",
        _look_back_row,
    ),
    # one row a book's move (CaptureWriter.total_gamma)
    TOTAL_GAMMA: (
        "INSERT INTO total_gamma_moves(levels_ts_utc,ticker,book,absolute_gamma_strike_before,"
        "absolute_gamma_strike_after,LAST_PRICE) VALUES(?,?,?,?,?,?)",
        _total_gamma_row,
    ),
    # one row a change of a READ (CaptureWriter.level_read); one found again, by a start's
    # replay of the day, is the row it already is
    READ_CHANGE: (
        "INSERT OR IGNORE INTO level_read_changes(read_ts,ticker,read_version,read_level,"
        "read_state,read_side,read_opposed,read_trigger,LAST_PRICE,read_mid,read_tolerance,"
        "read_quote_flow) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        _read_change_row,
    ),
    # one row a call (CaptureWriter.store_matrix_call), one a marked session
    MATRIX_CALL: (
        "INSERT INTO matrix_calls(call_ts,call_et_date,ticker,call_sheet,matrix_answer) "
        "VALUES(?,?,?,?,?)",
        _matrix_call_row,
    ),
    MATRIX_VIEW_CALL: (
        "INSERT INTO matrix_view_calls(call_ts,call_et_date,ticker,call_sheet,matrix_answer) "
        "VALUES(?,?,?,?,?)",
        _matrix_call_row,
    ),
    MATRIX_DAY: (
        "INSERT INTO matrix_days(call_et_date,ticker,marked_ts,day_mark) VALUES(?,?,?,?)",
        _matrix_day_row,
    ),
}


#: a chain capture's topic kind and its table: the sweep's capture of a capture window, one row
#: per expiry (store_capture)
CAPTURE, CAPTURE_TABLE = "capture", "complete_chain_captures"
#: what became of a capture handed to the writer (store_capture): committed with at least one
#: row; refused (kept as sent in stream_write_failures, nothing to store, lost, or not recorded:
#: the writer dead or stopped); held, not committed in the wait (the database refuses writes) and
#: written once it takes them
CAPTURE_STORED, CAPTURE_REFUSED, CAPTURE_HELD = "stored", "refused", "held"


@dataclass(frozen=True, eq=False)
class StoredFirst:
    """A message of a kind stored first (a capture, a price's crosses), handed to the writer.

    The writer's thread tells it once the batch that holds it is committed (CaptureWriter
    _committed), or once it never will be: lost (_spill) or not recorded (_unrecorded), a dead
    writer at once; any thread reads it (`outcome`), so one its wait did not see committed is
    told all the same, and one that is not held is never left held.
    """

    done_event: threading.Event = field(default_factory=threading.Event)
    #: what became of it once committed: its row record, its kept failure, or None (one item)
    outcome_held: list[Outcome] = field(default_factory=list[Outcome])

    def told(self, out: Outcome) -> None:
        """Set what became of it (the writer, holding its lock)."""
        self.outcome_held.append(out)
        self.done_event.set()

    def outcome(self, wait_sec: float = 0.0) -> str:
        """Return CAPTURE_STORED or CAPTURE_REFUSED once committed; CAPTURE_HELD until then.

        It waits up to `wait_sec` for the commit. Stored: at least one of its rows written;
        refused: none (kept as sent in stream_write_failures, nothing to store, or lost or not
        recorded, counted so); held: the writer holds it, in memory or a spill file, and writes
        it once the database takes writes.
        """
        if not self.done_event.wait(wait_sec):
            return CAPTURE_HELD
        out = self.outcome_held[0]
        stored = isinstance(out, RowWritten) and bool(out.bound_values[2])
        return CAPTURE_STORED if stored else CAPTURE_REFUSED


#: one expiry's row of a capture (persist_complete_chain_capture)
CAPTURE_INSERT_SQL = (
    "INSERT INTO complete_chain_captures "
    "(ticker, expiry, ts_utc, spot, completeness_basis, chain_json, chain_spot, "
    "chain_spot_ts, chains) VALUES (?,?,?,?,?,?,?,?,?)"
)


def persist_complete_chain_capture(
    conn: sqlite3.Connection,
    *,
    ticker: str,
    expiry: str,
    contracts: list[dict[str, Any]],
    spot: float | None,
    completeness_basis: str,
    ts_utc: float,
    chain_spot: float | None = None,
    chain_spot_ts: float | None = None,
    chains: str | None = None,
) -> bool:
    """Append one single-expiry capture; whether its row was written.

    `spot` is that expiry's underlyingPrice as Schwab sent it; `chain_spot` / `chain_spot_ts`
    the chain's one spot and its trade time (None when the daemon held no price);
    `completeness_basis` the capture's basis, CAPTURE_BASIS from the program. A time series
    (PRIMARY KEY includes ts_utc): each capture time is its own set of rows, one per expiry. A
    stored capture is never replaced: a second write of the same (ticker, expiry, ts_utc) raises
    sqlite3.IntegrityError and the stored row stands. `conn` is the Recorder's connection, whose
    open transaction the row joins (store_capture_message). An expiry with no contracts is no
    row.
    """
    if not contracts:
        return False
    conn.execute(
        CAPTURE_INSERT_SQL,
        (
            ticker_storage_key(ticker),
            expiry.strip()[:10],
            float(ts_utc),
            spot,
            str(completeness_basis),
            encode_json_blob([dict(c) for c in contracts], default=str),
            chain_spot,
            chain_spot_ts,
            None if chains is None else encode_text_blob(chains),
        ),
    )
    return True


def _all_or_none[T](conn: sqlite3.Connection, savepoint: str, write: Callable[[], T]) -> T:
    """Run `write`'s statements in `savepoint` of `conn`'s transaction: all of them or none.

    What `write` returns. An error undoes its statements and is raised as SQLite raised it. On
    some errors (a full disk, an I/O error, an interrupt, no memory) SQLite may end the whole
    transaction itself (docs/SOURCES.md sqlite-transaction-errors; Connection.in_transaction is
    its sqlite3_get_autocommit): no savepoint is left to undo, and undoing one would raise "no
    such savepoint" in place of SQLite's error.
    """
    conn.execute(f"SAVEPOINT {savepoint}")
    try:
        out = write()
    except BaseException:
        if conn.in_transaction:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
        raise
    conn.execute(f"RELEASE {savepoint}")
    return out


def store_capture_message(conn: sqlite3.Connection, msg: CaptureMessage) -> int:
    """Write a capture message (capture_message) in `conn`'s transaction: one row per expiry.

    How many rows were written; an expiry with no contracts is not a row. Every row is written
    or none: a row the database refuses rolls back the capture's rows and raises (_all_or_none).
    """
    expiries: list[CaptureExpiry] = msg["capture_expiries"]
    return _all_or_none(
        conn,
        "capture",
        lambda: sum(
            persist_complete_chain_capture(
                conn,
                ticker=msg["ticker"],
                expiry=e["expiry"],
                contracts=e["expiry_contracts"],
                spot=e["underlyingPrice"],
                completeness_basis=CAPTURE_BASIS,
                ts_utc=msg["ts_utc"],
                chain_spot=msg["chain_spot"],
                chain_spot_ts=msg["chain_spot_ts"],
                chains=e["chains"],
            )
            for e in expiries
        ),
    )


def _capture_written(conn: sqlite3.Connection, msg: Any) -> RowWritten:
    """Write a capture message's rows; its row record: (ticker, capture time, rows written)."""
    return RowWritten(
        CAPTURE_TABLE, (msg["ticker"], msg["ts_utc"], store_capture_message(conn, msg))
    )


#: a price's level crosses and their table: one row per cross (store_crosses)
CROSS, CROSS_TABLE = "cross", "level_crosses"
#: a cross's columns, in its row's order; its cross_id is the database's
CROSS_COLUMNS = (
    "ticker",
    "ts_utc",
    "level_name",
    "level_value",
    "direction",
    "LAST_PRICE",
)
_CROSS_INSERT = (
    f"INSERT INTO {CROSS_TABLE}({','.join(CROSS_COLUMNS)}) "
    f"VALUES({','.join('?' for _ in CROSS_COLUMNS)}) RETURNING cross_id"
)


def _crosses_written(conn: sqlite3.Connection, msg: Any) -> RowWritten:
    """Write a price's crosses (`crosses`, each a row of CROSS_COLUMNS) in `conn`'s transaction.

    Every row is written or none: a row the database refuses rolls back the price's rows and
    raises (_all_or_none). Its row record: (ticker, time, each row's cross_id).
    """
    ids = _all_or_none(
        conn,
        "crosses",
        lambda: tuple(
            conn.execute(_CROSS_INSERT, [c[k] for k in CROSS_COLUMNS]).fetchone()[0]
            for c in msg["crosses"]
        ),
    )
    return RowWritten(CROSS_TABLE, (msg["ticker"], msg["ts_utc"], ids))


def cross_ids(stored: StoredFirst) -> tuple[int, ...]:
    """Return each row's cross_id of a price's crosses the writer stored (_crosses_written).

    () until it is told, or when refused (StoredFirst.outcome).
    """
    out = stored.outcome_held[0] if stored.outcome() == CAPTURE_STORED else None
    return out.bound_values[2] if isinstance(out, RowWritten) else ()


#: the kinds stored first, each message written as its several rows, all or none (_stored_first)
_STORED_FIRST = {CAPTURE: _capture_written, CROSS: _crosses_written}
#: every kind whose sender is told at its commit (_stored_first), with the field of its message
#: that tells one of a ticker's from the next: those above, and the matrix's call and marked
#: session, one row each (its RowWritten's third value, the ticker or the mark's time, is never
#: empty: StoredFirst.outcome reads it stored)
_STORED_AT = {
    CAPTURE: "ts_utc",
    CROSS: "ts_utc",
    MATRIX_CALL: "call_ts",
    MATRIX_VIEW_CALL: "call_ts",
    MATRIX_DAY: "marked_ts",
}


def kept_as_sent(stored: StoredFirst) -> bool:
    """Return whether a message stored first was refused as a row and kept as sent.

    Its row is in stream_write_failures, whole: recorded, though not in its table. False
    until it is told, when stored, and when lost or not recorded.
    """
    return bool(stored.outcome_held) and isinstance(stored.outcome_held[0], KeptFailure)


#: Topics stored as Schwab's item verbatim (VerbatimMessage, BookMessage): a message without that
#: item is not a row.
_VERBATIM = {"quote", "book", "optquote", "news", "futquote"}


#: what one message's row can raise while it is built and written: the row refused by the
#: database (a constraint, a value it cannot bind or store) or a message without the shape its
#: table needs. Each belongs to that message alone: it is kept as sent and the writer goes on.
ROW_FAILURES = (
    sqlite3.IntegrityError,
    sqlite3.DataError,
    sqlite3.InterfaceError,
    sqlite3.ProgrammingError,
    sqlite3.NotSupportedError,
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
    OverflowError,
)
#: an error from the database while writing (opening, a row, a commit); a row's error is the
#: database refusing every write when its SQLite code is one of REFUSAL_CODES, else that row's own
DATABASE_REFUSALS = (sqlite3.DatabaseError,)
#: SQLite's primary result codes for a database that takes no write now: SQLITE_PERM, BUSY,
#: LOCKED, NOMEM, READONLY, IOERR, CORRUPT, FULL, CANTOPEN, PROTOCOL, NOTADB
#: (https://www.sqlite.org/rescode.html). The writer holds the messages and tries again.
REFUSAL_CODES = frozenset({3, 5, 6, 7, 8, 10, 11, 13, 14, 15, 26})


def refuses_every_write(error: sqlite3.DatabaseError) -> bool:
    """Tell whether `error` is the database refusing every write, not one row's (REFUSAL_CODES).

    An error Python's sqlite3 raises itself carries no code attribute: no row of its own.
    """
    return not hasattr(error, "sqlite_errorcode") or error.sqlite_errorcode & 0xFF in REFUSAL_CODES


def _its_own(error: Exception) -> bool:
    """Whether `error`, from one row or statement, is that one's alone (else every write's)."""
    return isinstance(error, ROW_FAILURES) or (
        isinstance(error, sqlite3.DatabaseError) and not refuses_every_write(error)
    )


#: the writer's states, on the heartbeat
WRITER_NOT_STARTED, WRITER_RECORDING, WRITER_BLOCKED, WRITER_DEAD, WRITER_STOPPED = (
    "not_started",
    "recording",
    "blocked",
    "dead",
    "stopped",
)
_STATE_WORD = {
    WRITER_NOT_STARTED: "NOT STARTED",
    WRITER_RECORDING: "RECORDING",
    WRITER_BLOCKED: "BLOCKED",
    WRITER_DEAD: "DEAD",
    WRITER_STOPPED: "STOPPED",
}
#: each table's name and columns, from its insert (INSERT INTO, or INSERT OR REPLACE INTO)
_TABLES = {
    kind: (name, tuple(c.strip() for c in columns.split(",")))
    for kind, (sql, _row) in _INSERTS.items()
    for name, _, columns in [sql.partition(" INTO ")[2].partition(")")[0].partition("(")]
}
#: what the writer holds in memory while the database refuses writes, before newer messages go to
#: a spill file (the operator's setting: about 2 GB of memory), each held message counted once at
#: its memory size (_held_size)
HOLD_CAP_BYTES = 2 * 1024**3
#: spill records written back in one transaction
SPILL_CHUNK = 5000
#: the tables the daily keep (CaptureWriter.prune) removes old rows from, each by its receipt time,
#: because the disk cannot hold every day (docs/decisions.md, message 606): price history, every
#: chain round's answers, the daemon's own operational record, and the look-back's checkpoints.
#: Schwab's quotes, books, option quotes, bars, news, market hours and the watchlist are kept (the
#: keep table in ACTIVE_PROGRAM.md STORE-ENOUGH)
KEPT_BY_TIME = (
    ("stream_pricehistory_raw", "ts_recv"),
    ("rest_chains_raw", "ts_recv"),
    ("rest_quotes_raw", "ts_recv"),
    ("rest_expirations_raw", "ts_recv"),
    ("stream_subscriptions", "ts_recv"),
    ("stream_feed_status", "checked_ts"),
    ("stream_write_failures", "refused_ts"),
    ("lookback_checkpoints", "cut_ts"),
)
#: rows removed in one transaction, so a live write never waits behind a long delete
PRUNE_ROWS = 20000
#: the keep's removal of each KEPT_BY_TIME table's next part: rows received before its time, read
#: through the table's receipt-time index (READ_INDEXES)
KEEP_DELETE = {
    table: f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {column} < ? "
    "LIMIT ?)"
    for table, column in KEPT_BY_TIME
}
#: the tables whose rows received before the newest five sessions move into stream_archive, every
#: row whole: the order books of the whole day too (the operator's setting, docs/decisions.md;
#: ACTIVE_PROGRAM.md STORE-ENOUGH)
ARCHIVED = (
    "stream_quotes_raw",
    "stream_options_quotes_raw",
    "stream_bars_raw",
    "stream_news_raw",
    "stream_book_raw",
    "stream_futures_quotes_raw",
    "stream_futures_bars_raw",
)
#: rows taken into one archive block, in one transaction (a book block is about 13 MB before
#: compression, a fraction of a second's work between rounds of live writes)
ARCHIVE_ROWS = 5000
#: the next rows the keep moves from each ARCHIVED table: those received before its time, oldest
#: first, every column (the block keeps the row whole, with the columns' names), read through the
#: table's receipt-time index (READ_INDEXES), so a part reads only the rows it takes, never
#: the whole table; and the removal of each row taken, by its rowid
ARCHIVE_TAKE = {
    table: f"SELECT rowid, * FROM {table} WHERE ts_recv < ? ORDER BY ts_recv, rowid LIMIT ?"
    for table in ARCHIVED
}
ARCHIVE_DELETE = {table: f"DELETE FROM {table} WHERE rowid = ?" for table in ARCHIVED}


def archive_block(rows: list[tuple[Any, ...]]) -> bytes:
    """Rows as one archive block: a JSON list per row, one per line, gzip-compressed (lossless)."""
    return encode_text_blob("\n".join(json.dumps(list(r)) for r in rows))


def _every_message(_topic: str, _msg: Any) -> bool:
    """Save every message: the writer's rule when no one has set one (CaptureWriter.saves)."""
    return True


@dataclass(frozen=True)
class RowWritten:
    """A message's row written to its table, with the values bound."""

    table_name: str
    bound_values: tuple[Any, ...]


@dataclass(frozen=True)
class KeptFailure:
    """A message kept as sent in stream_write_failures, its row's values under its columns' names.

    Its topic, the message, the error (type and text) and when the write failed.
    """

    refused_topic: str
    refused_message: Any
    write_error: str
    refused_ts: float


class SpillStatus(TypedDict):
    """A spill file as the heartbeat carries it (_Spill.status).

    Its path, its name (the record line's, read from the parsed path, so no beat parses the path
    again), bytes, messages and how many are written back.
    """

    path: str
    spill_file: str
    bytes: int
    messages: int
    written_back: int


class _WriterCounts(TypedDict):
    """The writer's state and counts, counted at commit, from which its Record is made.

    `failures`: messages kept in stream_write_failures; `messages_held`: messages in memory not
    yet in the database (queued, taken in the round being written, in the open batch or waiting);
    `waiting`: those the writer took from the queue to write again while the database refuses
    writes (each try takes every queued one; those arriving during the pause between tries stay
    queued until the next), `held_bytes` the memory they take, each counted once when held
    (_held_size; the cap's measure); `spill`: the spill file being written back (its path,
    bytes, messages and how many are written back), None when there is none;
    `spills_after`: the spill files after it, in order, the last taking new messages;
    `left_on_disk`: spill files a stop or the writer's death left for the next writer,
    with how many records are written back; `lost`: messages neither the
    database nor the spill file took, received from `lost_first_ts` to `lost_last_ts`;
    `unrecorded`: messages a dead writer could not write; `error`: the database's refusal
    (blocked) or what ended the thread (dead), from `error_ct`.
    """

    state: str
    rows_written: int
    failures: int
    last_failure: str | None
    last_failure_ct: str | None
    queue_depth: int
    waiting: int
    messages_held: int
    held_bytes: int
    spill: SpillStatus | None
    spills_after: list[SpillStatus]
    left_on_disk: list[SpillStatus]
    lost: int
    lost_first_ts: float | None
    lost_last_ts: float | None
    unrecorded: int
    error: str | None
    error_ct: str | None


class WriterStatus(_WriterCounts):
    """The writer as the heartbeat carries it (CaptureWriter.status): its counts and its Record.

    `word`, `line` and `cls`: the header's Record, as the page prints it: its cell's one word,
    the whole line (the cell's title, and the header's alert while the class is "neg") and its
    class.
    """

    word: str
    line: str
    cls: str


def _record_line(s: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return the header's Record for a writer status: its word, the line, and its class.

    The line begins with the word. The class is "neg" for anything but recording with nothing
    kept, spilled, lost or left.
    """
    spill = s["spill"]
    if spill is None:
        word = _STATE_WORD[s["state"]]
    elif s["state"] == WRITER_BLOCKED:
        word = "BLOCKED, SPILLING TO DISK"
    else:
        word = "WRITING BACK THE SPILL"
    parts = [word]
    if s["error"] is not None:
        parts.append(
            f"{'since' if s['state'] == WRITER_BLOCKED else 'at'} {s['error_ct']}: {s['error']}"
        )
    parts += [f"{s['rows_written']} rows", f"{s['failures']} failed, kept as sent"]
    if s["last_failure"] is not None:
        parts.append(f"last {s['last_failure_ct']}: {s['last_failure']}")
    parts.append(
        f"held in memory: {s['messages_held']} messages ({s['waiting']} waiting for the database, "
        f"{fixed_text(s['held_bytes'] / 1e6, 1)} MB)"
    )
    if spill is not None:
        parts += [
            f"spilled to disk: {f['messages']} messages, {count_text(f['bytes'])} bytes in "
            f"{f['spill_file']}, {f['written_back']} written back"
            for f in [spill, *s["spills_after"]]
        ]
    parts += [
        f"left on disk: {k['spill_file']} ({k['messages']} messages, "
        f"{count_text(k['bytes'])} bytes, {k['written_back']} written back)"
        for k in s["left_on_disk"]
    ]
    if s["lost"]:
        lost = f"LOST {s['lost']} messages"
        if s["lost_first_ts"] is not None:  # the window of those whose receipt time is known
            lost += f", received {ct_label(s['lost_first_ts'])} to {ct_label(s['lost_last_ts'])}"
        parts.append(lost)
    parts.append(f"{s['unrecorded']} not recorded")
    ok = (
        s["state"] == WRITER_RECORDING
        and s["failures"] == 0
        and s["unrecorded"] == 0
        and spill is None
        and not s["left_on_disk"]
        and s["lost"] == 0
    )
    return word, " · ".join(parts), "" if ok else "neg"


def _object_bytes(obj: object, seen: set[int]) -> int:
    """Memory of `obj` and everything it holds that is its own.

    Each object once (`seen`), not None, True, False, CPython's cached small ints and
    one-character strings.
    """
    stack, total = [obj], 0
    while stack:
        o = stack.pop()
        if o is None or o is True or o is False or id(o) in seen:
            continue
        if (type(o) is int and -5 <= o <= 256) or (type(o) is str and len(o) <= 1):
            continue
        seen.add(id(o))
        total += sys.getsizeof(o)
        if type(o) is dict:
            held = cast(dict[object, object], o)
            stack.extend(held.keys())
            stack.extend(held.values())
        elif type(o) is list or type(o) is tuple:
            stack.extend(cast(list[object] | tuple[object, ...], o))
    return total


def _held_size(item: Item) -> int:
    """Return the memory a held message takes.

    The (topic, message) pair, its topic, the message dict and every value it carries (Schwab's
    item decoded from the wire, its fields). The message's keys and its `src` are the writer's
    code constants, shared by every message, and not counted. Measured against tracemalloc on
    production's stream mix decoded from JSON:
    tests/test_data_path_writer_failures_v1.py::
    test_the_hold_cap_holds_the_waiting_messages_memory_to_its_size.
    """
    seen: set[int] = set()
    if isinstance(item, KeptFailure):
        return sys.getsizeof(item) + sum(
            _object_bytes(v, seen)
            for v in (item.refused_topic, item.refused_message, item.write_error)
        )
    topic, msg = item
    total = sys.getsizeof(item) + _object_bytes(topic, seen) + sys.getsizeof(msg)
    for key, value in msg.items():
        if key != "src":
            total += _object_bytes(value, seen)
    return total


def _received(item: Item) -> float | None:
    """When the daemon received a message: its `ts_recv`, or a kept failure's time.

    None for a record of the program's own (a feed status, a watchlist change, posted levels, a
    checkpoint, a move of Gamma Total), which was made, not received.
    """
    if isinstance(item, KeptFailure):
        return item.refused_ts
    return item[1].get("ts_recv")


def _spill_record(item: Item) -> bytes:
    """Return a held message as one spill record's JSON.

    The bus item as it is held, [topic, message], the message as sent (a kept failure with its
    error and time, under its fields' names).
    """
    rec: object
    if isinstance(item, KeptFailure):
        rec = {
            "kept": {
                "refused_topic": item.refused_topic,
                "refused_message": item.refused_message,
                "write_error": item.write_error,
                "refused_ts": item.refused_ts,
            }
        }
    else:
        rec = list(item)
    return json.dumps(rec, default=repr, separators=(",", ":")).encode("utf-8")


def _from_spill(raw: bytes) -> Item:
    rec = json.loads(raw)
    if isinstance(rec, list):  # a held message: the bus item, [topic, message]
        topic, message = cast("list[Any]", rec)
        return topic, message
    return KeptFailure(**rec["kept"])


def _spill_order(path: Path) -> tuple[int, ...]:
    """Return a spill file's place in arrival order, from its name (<stem>.<ms>.<n>.spill)."""
    return tuple(int(part) for part in path.name.split(".")[1:-1])


class _Spill:
    """One append-only spill file: each record a 4-byte big-endian length and the record's JSON.

    Appended in arrival order (_NewSpill); written back from the start, `read_at` advancing at
    each commit. One an earlier writer left (found) is read only.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.size = 0  # bytes of whole records written
        self.messages = 0
        self.read_at = 0  # bytes written back and committed
        self.written_back = 0
        self._in: IO[bytes] | None = None

    def read(self, n: int, now: float) -> list[tuple[Item, int]]:
        """Up to `n` records from `read_at`: (message, end offset) each, read at `now`.

        A record that does not decode (a damaged file) is its bytes as a KeptFailure with where
        and why, kept as sent in stream_write_failures; its length still places the next
        record. A length that runs past the file's whole records (a damaged length) places
        nothing: every byte from it to the end is one KeptFailure (_unframed).
        """
        if self._in is None:
            self._in = open(self.path, "rb")
        self._in.seek(self.read_at)
        out: list[tuple[Item, int]]
        out, at = [], self.read_at
        while len(out) < n and at < self.size:
            length = int.from_bytes(self._in.read(4), "big")
            if at + 4 + length > self.size:
                self._in.seek(at)
                out.append((self._unframed(at, self._in.read(self.size - at), now), self.size))
                break
            raw = self._in.read(length)
            try:
                item = _from_spill(raw)
            except (ValueError, KeyError, TypeError) as e:
                item = KeptFailure(
                    "spill",
                    raw.decode("latin-1"),
                    f"{self.path.name}: the record at byte {at} "
                    f"does not decode, kept as its bytes (latin-1): {type(e).__name__}: {e}",
                    now,
                )
            at += 4 + length
            out.append((item, at))
        return out

    def _unframed(self, at: int, raw: bytes, now: float) -> KeptFailure:
        """Bytes from `at` that make no whole record, as one KeptFailure.

        A damaged length, or a crash cut a record off: kept as sent, never cut away unrecorded.
        """
        return KeptFailure(
            "spill",
            raw.decode("latin-1"),
            f"{self.path.name}: the {len(raw)} bytes from byte "
            f"{at} make no whole record, kept as their bytes (latin-1)",
            now,
        )

    def committed(self, written_back: int, end: int) -> None:
        """Record that `written_back` of the file's records are in the database, as committed.

        The count its stream_spill_progress row holds (CaptureWriter._write_back); the next part
        starts at `end`.
        """
        self.written_back = written_back
        self.read_at = end

    @classmethod
    def found(cls, path: Path, written_back: int) -> _Spill:
        """Open a spill file an earlier writer left beside the database, to be written back.

        Written back from after the `written_back` records its stream_spill_progress row counts
        as committed (no row: none of it was; a count past its whole records: all of them).
        Bytes after its last whole record (a crash cut a record off, or a damaged length) are its
        last message, kept as sent when the write-back reaches them (read). It is read only:
        nothing is appended to it, so no new message lands behind bytes that frame nothing (new
        ones go to a new spill file).
        """
        spill = cls(path)
        disk, whole = path.stat().st_size, 0
        with open(path, "rb") as f:
            while whole + 4 <= disk:
                f.seek(whole)
                end = whole + 4 + int.from_bytes(f.read(4), "big")
                if end > disk:
                    break
                whole, spill.messages = end, spill.messages + 1
                if spill.messages <= written_back:
                    spill.read_at = end
        spill.messages += whole < disk
        spill.size, spill.written_back = disk, min(written_back, spill.messages)
        if spill.written_back == spill.messages:  # its cut bytes, if any, were kept too
            spill.read_at = disk
        return spill

    def status(self) -> SpillStatus:
        """Return the spill file as the heartbeat carries it, and as listed when left on disk."""
        return {
            "path": str(self.path),
            "spill_file": self.path.name,
            "bytes": self.size,
            "messages": self.messages,
            "written_back": self.written_back,
        }

    def close(self) -> None:
        if self._in is not None:
            self._in.close()


class _NewSpill(_Spill):
    """A spill file this writer created: new messages are appended to it, unbuffered."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.out = open(path, "xb", buffering=0)

    @classmethod
    def new(cls, db_path: Path, ms: int, n: int) -> _NewSpill:
        """Create a new spill file beside the database, <stem>.<ms>.<n>.spill.

        It is named for its place in arrival order: created, never opened over another file (a
        name taken moves it to the next millisecond). Raises the disk's refusal.
        """
        while True:
            try:
                return cls(db_path.with_name(f"{db_path.stem}.{ms}.{n}.spill"))
            except FileExistsError:
                ms += 1

    def append(self, record: bytes) -> None:
        """Append one record; the disk's refusal (OSError) is raised.

        A refused record is cut away first, and the file's position goes back to the end of its
        whole records (truncate leaves the position where the refused write stopped), so the file
        holds only whole records and the next lands right after them. The file is unbuffered, so a
        write may take part of the bytes; the rest is written next, as Python's buffered writer
        does, and a disk that takes no more raises.
        """
        data = len(record).to_bytes(4, "big") + record
        left = memoryview(data)
        try:
            while left:
                left = left[self.out.write(left) :]
        except OSError:
            self.out.seek(self.size)
            self.out.truncate()
            raise
        self.size += len(data)  # its message is counted by the writer (_spill)

    @override
    def close(self) -> None:
        self.out.close()
        super().close()


@dataclass
class _Keep:
    """The daily keep in progress (CaptureWriter.prune).

    Rows received before `keep_before` leave each table still in `tables_left`, a part at a time;
    `rows_removed` counts them per table.
    """

    keep_before: float
    tables_left: list[tuple[str, str]]
    rows_removed: Counter[str] = field(default_factory=Counter[str])


#: SQLite's actions that drop a schema object: a drop is the operator's alone, by hand
#: (docs/DATA_FLOW.md decision 6), so the writer's connections refuse each one
_DROPS = frozenset(
    {
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_INDEX,
        sqlite3.SQLITE_DROP_TEMP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_DROP_VTABLE,
    }
)


def _no_drop(action: int, *_: str | None) -> int:
    """Answer SQLite for each action a writer's statement takes: a drop is refused, all else not."""
    return sqlite3.SQLITE_DENY if action in _DROPS else sqlite3.SQLITE_OK


def writer_connection(path: Path, timeout_sec: float = 5.0) -> sqlite3.Connection:
    """Open the database at `path` for the writer, waiting up to `timeout_sec` for its lock.

    Every connection the writer writes on is opened here. Each commit is durable: synchronous
    FULL, which in WAL mode syncs the WAL at every commit, where NORMAL lets a committed
    transaction roll back after a power loss or a crash of the machine (docs/SOURCES.md
    sqlite-synchronous; the operator's decision). The WAL is cut back to WAL_SIZE_LIMIT_BYTES
    after each checkpoint, and SQLite refuses a drop (_no_drop, Connection.set_authorizer). The
    wait is sqlite3's own default unless given. Both pragmas are the connection's own, so a
    database that refuses writes is opened all the same; a file SQLite cannot read as a database
    raises its error here, with the connection closed.
    """
    conn = sqlite3.connect(str(path), timeout=timeout_sec)
    try:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(f"PRAGMA journal_size_limit={WAL_SIZE_LIMIT_BYTES}")
    except BaseException:
        conn.close()
        raise
    conn.set_authorizer(_no_drop)
    return conn


class SchemaNewerError(RuntimeError):
    """The database holds schema changes this program does not know: a newer program wrote it."""


def _schema_brought_current(
    conn: sqlite3.Connection, new: bool, changes: tuple[tuple[str, ...], ...] = SCHEMA_CHANGES
) -> list[int]:
    """Bring the schema of `conn`'s database to the newest of `changes`; return the numbers run.

    The database's `PRAGMA user_version` is how many changes it holds. A `new` database was made
    in the newest form and is marked as holding them all, none run. Any other runs each change it
    lacks, oldest first, each in its own transaction with its number: a change that fails, or a
    start that ends inside one, leaves the database as it was before that change, and the error
    is raised as SQLite raised it. The changes are the one place a drop is allowed
    (writer_connection's authorizer is lifted for them and set again). A database holding more
    changes than `changes` has was written by a newer program, whose names this one does not
    know: SchemaNewerError, nothing changed.
    """
    (held,) = conn.execute("PRAGMA user_version").fetchone()
    if held > len(changes):
        raise SchemaNewerError(
            f"the database holds schema change {held}; this program knows {len(changes)}"
        )
    if new:
        conn.execute(f"PRAGMA user_version = {len(changes)}")
        return []
    run: list[int] = []
    conn.set_authorizer(None)
    try:
        for number in range(held + 1, len(changes) + 1):
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in changes[number - 1]:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {number}")
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
            run.append(number)
    finally:
        conn.set_authorizer(_no_drop)
    return run


def _prepared(p: Path) -> list[_Spill]:
    """Prepare the database at `p` for the writer, and return the spill files found beside it.

    WAL, each schema change the database lacks (SCHEMA_CHANGES, named in the log as it is run; a
    database holding none of SCHEMA_TABLES is new and holds them all), the tables it lacks in
    their newest form (the chain history's captures among them), and every index the program's
    statements are planned on (READ_INDEXES) the database lacks, built before the writer writes:
    one a table made before lacks is logged with its statement as it is built and named once
    built (the two lines' times are how long it took); the writer's connection, opened next,
    brings SQLite's statistics up to date with them (CaptureWriter._write). Spill files an earlier
    writer left beside the database
    (named in the order they began) hold the oldest messages there are: the writer thread writes
    them back first, each from after its committed parts, and deletes one whose every record is
    committed (ended between its last part and its deletion) without writing it again; new
    messages go after the newest. They are returned oldest first. No message is written here: a
    database that refuses writes at the start never stops the daemon starting.
    """
    conn = writer_connection(p)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        tables = {
            name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        indexes = {
            name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        for number in _schema_brought_current(conn, new=not tables & SCHEMA_TABLES):
            log.info("stream writer: schema change %d run", number)
        conn.executescript(STREAM_SCHEMA_SQL)
        built: list[str] = []
        for table, index in READ_INDEXES.items():
            if index.split()[2] in indexes:
                continue
            if table in tables:  # its rows are indexed now: as long as the table is large
                log.warning(
                    "stream writer: %s lacks the index its reads are planned on; building it: %s",
                    table,
                    index,
                )
                built.append(index.split()[2])
            conn.execute(index)
        conn.commit()
        if built:
            log.info("stream writer: indexes built: %s", ", ".join(built))
        progress = dict(conn.execute("SELECT spill_file, written_back FROM stream_spill_progress"))
        return [
            _Spill.found(f, progress[f.name] if f.name in progress else 0)
            for f in sorted(p.parent.glob(f"{p.stem}.*.spill"), key=_spill_order)
        ]
    finally:
        conn.close()


class CaptureWriter:
    """Writes every bus message to the one database from its own thread, in batches.

    Each round writes up to `batch_rows` queued messages, and commits once the batch has
    `batch_rows` rows or `batch_sec` has passed. A message
    whose row is refused is kept as sent in stream_write_failures, in the same batch, and so is a
    statement of the writer's own (a keep part, a spill's progress row) that fails for its own
    reason. While the
    database refuses every write (DATABASE_REFUSALS, each wait `timeout_sec`), the open batch
    is rolled back and its messages, and every one after, are held in order and written again,
    on a new connection, every `retry_sec` plus up to `batch_sec` (state blocked, with the
    refusal; each try also waits up to `timeout_sec` on a locked database). Held messages stay
    in memory up to `hold_cap_bytes`; every newer one goes to a spill file beside the database,
    in order. When the database takes writes again, memory is written first, then the spill files,
    oldest first, then what arrived meanwhile (the newest spill takes it, behind the rest); each
    part of a spill is committed with how far its write-back got, and the file is deleted once all
    of it is in. Spill files found beside the database at start are written back first, each from
    after its committed parts. A message the spill file cannot take (a full disk) is lost:
    counted, with when it was received. Only an error outside these ends the thread (dead): what
    it held in memory and what reaches it after are counted unrecorded.
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        batch_rows: int = 500,
        batch_sec: float = 0.25,
        timeout_sec: float = 30.0,
        retry_sec: float = 1.0,
        hold_cap_bytes: int = HOLD_CAP_BYTES,
        clock: Callable[[], float] = time_et.now,
    ) -> None:
        """Prepare the database at `db_path` (the stream database if None) and the writer's state.

        Its thread starts with run.
        """
        p = resolve_stream_db_path(db_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = p
        self.batch_rows = int(batch_rows)
        self.batch_sec = float(batch_sec)
        self.timeout_sec = float(timeout_sec)
        self.retry_sec = float(retry_sec)
        self.hold_cap_bytes = int(hold_cap_bytes)
        #: the time of day a failure, a block and a spill file are stamped with (time_et.now)
        self.clock = clock
        self._lock = threading.Lock()
        self._q: queue.SimpleQueue[Item | None] = queue.SimpleQueue()  # None: the stop
        self._stop_asked = threading.Event()  # set with the stop: no wait to try again outlasts it
        self._batch: list[tuple[Item, Outcome]] = []  # (message, outcome) in the open transaction
        self._batch_spilled = False  # the open batch is spill records (they stay in the file)
        self._waiting: list[Item] = []  # messages held while the database refuses writes
        self._waiting_bytes = 0
        self.lost = 0
        self.lost_first_ts: float | None = None
        self.lost_last_ts: float | None = None
        self._round: list[Item] = []  # the messages the writer is writing now, in order
        self._stored = 0  # how many of them are in the open batch
        #: the messages _admit or the stop's spill has still to hold, in order: each leaves as it
        #: is held (in memory, on disk or lost), so one written to disk is freed then
        self._admitting: deque[Item] = deque()
        #: log line kind -> [minute last logged, count since]
        self._logged: dict[tuple[str, str], tuple[int, int]] = {}  # kind -> (minute, more since)
        self.state = WRITER_NOT_STARTED
        self.rows_written = 0
        self.failures = 0
        self.last_failure: str | None = None
        self.last_failure_ts: float | None = None
        self.unrecorded = 0
        #: (kind, ticker, ts_utc) -> told when that message's batch is committed, with its outcome
        #: (_stored_first: a capture or a price's crosses)
        self._waiters: dict[tuple[str, str, float], StoredFirst] = {}
        self.error: str | None = None
        self.error_ts: float | None = None
        self.left_on_disk: list[SpillStatus] = []
        #: which bus messages are recorded (topic, message) -> bool; the daemon sets its own
        #: (Daemon.saves: option quotes and option books of the contracts it keeps)
        self.saves: Callable[[str, Any], bool] = _every_message
        self._keeping: _Keep | None = None  # the daily keep in progress (prune)
        #: spill files, oldest first: the first is written back, new messages go to the last
        self._spills = _prepared(p)

    def insert(self, topic: str, msg: Mapping[str, Any], *, conn: sqlite3.Connection) -> Outcome:
        """One bus message -> one row, on `conn`; the caller commits.

        Its RowWritten, the KeptFailure when its row is refused, or None (a topic without a
        table, or nothing Schwab sent to keep). A DATABASE_REFUSALS error is raised.
        """
        kind = topic.split(".", 1)[0]
        spec = _INSERTS.get(kind)
        if spec is None and kind not in _STORED_FIRST:
            return None
        if kind in _VERBATIM and msg.get("content") is None:
            return None
        try:
            if spec is None:  # a capture or a price's crosses: its rows, all or none
                return _STORED_FIRST[kind](conn, msg)
            values = spec[1](msg)
            conn.execute(spec[0], values)
        except (*ROW_FAILURES, *DATABASE_REFUSALS) as e:
            if not _its_own(e):
                raise
            return self._kept_row(conn, topic, msg, e)
        return RowWritten(_TABLES[kind][0], values)

    def _kept_row(
        self, conn: sqlite3.Connection, topic: str, msg: Any, error: BaseException
    ) -> KeptFailure:
        reason = f"{type(error).__name__}: {error}"
        self._log_once_a_minute(
            ("row", reason),
            "stream writer: %s not stored as a row, kept as sent: %s",
            topic,
            reason,
        )
        return self._keep(conn, KeptFailure(topic, msg, reason, self.clock()))

    def _own_failure(
        self, conn: sqlite3.Connection, error: Exception, topic: str, msg: Mapping[str, Any]
    ) -> None:
        """Keep `msg`, a statement of the writer's own that failed for its own reason, as sent.

        Committed with what the open transaction holds and counted, so the writer goes on (a
        refusal of every write is the caller's to raise: the writer holds what it has and tries
        again).
        """
        kept = self._kept_row(conn, topic, msg, error)
        conn.commit()
        with self._lock:
            self._committed([(kept, kept)])

    def _log_once_a_minute(self, key: tuple[str, str], fmt: str, *args: object) -> None:
        """One log line per kind a minute, with how many came since the last line."""
        minute = int(self.clock() // 60)
        with self._lock:
            last, since = self._logged.get(key, (None, 0))
            if last == minute:
                self._logged[key] = (minute, since + 1)
                return
            self._logged[key] = (minute, 0)
        log.warning(fmt + " (%d more since the last line)", *args, since)

    def keep_failure(self, topic: str, msg: Any, error: BaseException, now: float) -> None:
        """Keep `msg`, which another thread could not store, as sent.

        Another thread: a chain whose history write failed (_take).
        """
        self._take(KeptFailure(topic, msg, f"{type(error).__name__}: {error}", now))

    def post(self, msg: PostedLevelsMessage) -> None:
        """Write a ticker's price levels as posted (POSTED_LEVELS), replacing its row.

        Another thread: the console's producer of them (server._publish_price_levels), which
        waits for no commit: the row is what the next start shows first, and that start's first
        build from the bars replaces it (_take).
        """
        self._take((f"{POSTED_LEVELS}.{msg['ticker']}", dict(msg)))

    def total_gamma(self, msg: TotalGammaMoveMessage) -> None:
        """Write one book's move of Gamma Total (TOTAL_GAMMA), one row.

        Another thread: the console's producer of the levels (server._publish_levels), which
        waits for no commit (_take).
        """
        self._take((f"{TOTAL_GAMMA}.{msg['ticker']}", dict(msg)))

    def level_read(self, msg: LevelReadChangeMessage) -> None:
        """Write one change of a price level's READ (READ_CHANGE), one row.

        Another thread: the console's reader of the bus (app.options.order_flow.streaming), which
        waits for no commit: the READ on the screen is the intake's own, and a change not
        written is found again by the next start's replay of the day (_take).
        """
        self._take((f"{READ_CHANGE}.{msg['ticker']}", dict(msg)))

    def store_matrix_call(self, msg: MatrixCallMessage) -> StoredFirst:
        """Write one call of the Confluence matrix, one row; told once it is committed.

        Another thread: the console's levels loop (server._keep_matrix_record), which holds
        the call for the report card only once it is stored (store first) and keeps one not
        answered stored until it is (server._committed).
        """
        return self._stored_first(MATRIX_CALL, dict(msg))

    def store_matrix_view_call(self, msg: MatrixCallMessage) -> StoredFirst:
        """Write one call of a picked expiry of the matrix, one row; told once committed.

        Another thread: the console's record of what a page was sent (server._keep_published),
        which keeps one not answered stored until it is (server._committed).
        """
        return self._stored_first(MATRIX_VIEW_CALL, dict(msg))

    def store_matrix_day(self, msg: MatrixDayMessage) -> StoredFirst:
        """Write one ticker's marked session, one row; told once it is committed.

        Another thread: the console's levels loop (server._mark_matrix_day), store first as
        a call is (store_matrix_call).
        """
        return self._stored_first(MATRIX_DAY, dict(msg))

    def checkpoint(self, msg: LookBackCheckpoint) -> None:
        """Write the option contracts' look-back checkpoint (LOOK_BACK), one row.

        From the console's reader of the bus (app.options.order_flow.streaming), which waits for
        no commit: a checkpoint not written is no part of the next start, which reads the one
        before it and replays the messages since (capture.restore_look_back).
        """
        self._take((f"{LOOK_BACK}.{msg['cut_et_date']}", dict(msg)))

    def _take(self, item: Item) -> None:
        """Take `item` from another thread, as the one writer.

        While the writer thread runs it takes it in turn; a writer whose thread is not running
        (not started, or stopped) writes it here, on a connection of its own; a dead one counts
        it unrecorded.
        """
        with self._lock:
            standalone = self.state in (WRITER_NOT_STARTED, WRITER_STOPPED)
            if self.state == WRITER_DEAD:
                self.unrecorded += 1
            elif not standalone:
                self._q.put(item)
        if standalone:
            self._write_alone(item)

    def _write_alone(self, item: Item) -> Outcome:
        """Write `item` on a connection of its own, committed: the writer's thread is not running.

        Returns its outcome (insert).
        """
        own = writer_connection(self.db_path, self.timeout_sec)
        try:
            with own:  # commits, or rolls back on an error
                out = self._store(own, item)
        finally:
            own.close()
        with self._lock:
            self._committed([(item, out)])
        return out

    def store_capture(self, msg: CaptureMessage) -> StoredFirst:
        """Write a chain capture (capture_message); its StoredFirst is told once it is committed.

        Another thread: the chain sweep, which waits on it before it tells the console of the
        chain (store first), and keeps one its wait did not see committed until it is told
        (chain_sweep.ChainSweep.publish_held). The writer holds its own copy of the message.
        """
        return self._stored_first(CAPTURE, dict(msg))

    def store_crosses(self, msg: dict[str, Any]) -> StoredFirst:
        """Write a price's level crosses; its StoredFirst is told once they are committed.

        `msg` is {"ticker", "ts_utc", "crosses": [a row of CROSS_COLUMNS, ...]}. Another thread:
        the console's pricing thread, which waits on it and holds the crosses only once they are
        stored (store first), each with its cross_id (cross_ids), and keeps those its wait did
        not see committed until it is told (server._hold_answered_crosses).
        """
        return self._stored_first(CROSS, msg)

    def _stored_first(self, kind: str, msg: dict[str, Any]) -> StoredFirst:
        """Write `msg`, a message of a kind stored first; its StoredFirst is told at its commit.

        A dead writer tells it at once, nothing written (counted unrecorded); a writer whose
        thread is not running writes it here, on a connection of its own.
        """
        item = (f"{kind}.{msg['ticker']}", msg)
        stored = StoredFirst()
        with self._lock:
            standalone = self.state in (WRITER_NOT_STARTED, WRITER_STOPPED)
            if self.state == WRITER_DEAD:
                self.unrecorded += 1
                stored.told(None)
                return stored
            self._waiters[(kind, msg["ticker"], msg[_STORED_AT[kind]])] = stored
            if not standalone:
                self._q.put(item)
        if standalone:
            self._write_alone(item)
        return stored

    def _keep(self, conn: sqlite3.Connection, kept: KeptFailure) -> KeptFailure:
        """One stream_write_failures row.

        The message as JSON (Python's repr when it is not JSON).
        """
        try:
            sent = json.dumps(kept.refused_message, default=repr)
        except (ValueError, TypeError, RecursionError) as e:
            log.warning(
                "stream writer: %s is not JSON (%s), kept as its repr", kept.refused_topic, e
            )
            sent = repr(kept.refused_message)
        conn.execute(
            "INSERT INTO stream_write_failures(refused_ts,refused_topic,refused_message,"
            "write_error) VALUES(?,?,?,?)",
            (kept.refused_ts, kept.refused_topic, sent, kept.write_error),
        )
        return kept

    def _committed(self, batch: list[tuple[Item, Outcome]]) -> None:
        """Count a batch that is in the database: its rows and kept failures; the writer records.

        The caller holds the lock, so a batch is counted written and stops being held at one time.
        """
        for item, out in batch:
            if isinstance(out, RowWritten):
                self.rows_written += 1
            elif isinstance(out, KeptFailure):
                self.failures += 1
                self.last_failure = f"{out.refused_topic}: {out.write_error}"
                self.last_failure_ts = out.refused_ts
            self._tell(item, out)
        if self.state == WRITER_BLOCKED:
            self.state, self.error, self.error_ts = WRITER_RECORDING, None, None

    def _unrecorded(self, items: list[Item]) -> None:
        """Count `items` not recorded: neither the database nor a spill file will hold them.

        The caller holds the lock.
        """
        self.unrecorded += len(items)
        for item in items:
            self._tell(item, None)

    def _tell(self, item: Item, out: Outcome) -> None:
        """Tell a message stored first (_stored_first) what became of it; the caller holds the lock.

        `out` is its row record or kept failure once committed, or None once it never will be
        (lost, or not recorded): its waiter reads it refused (StoredFirst.outcome).
        """
        if isinstance(item, tuple) and (kind := item[0].split(".", 1)[0]) in _STORED_AT:
            msg = item[1]
            waiter = self._waiters.pop((kind, msg["ticker"], msg[_STORED_AT[kind]]), None)
            if waiter is not None:
                waiter.told(out)

    def status(self) -> WriterStatus:
        """Return the writer's WriterStatus, as the heartbeat carries it."""
        with self._lock:
            s: _WriterCounts = {
                "state": self.state,
                "rows_written": self.rows_written,
                "failures": self.failures,
                "last_failure": self.last_failure,
                "last_failure_ct": (
                    ct_label(self.last_failure_ts) if self.last_failure_ts is not None else None
                ),
                "queue_depth": self._q.qsize(),
                "waiting": len(self._waiting),
                # the open batch and the round's messages not yet in it; a retry's are part of what
                # is waiting; those _admit has not yet held; spill records are on disk
                "messages_held": self._q.qsize()
                + max(
                    len(self._waiting),
                    (0 if self._batch_spilled else len(self._batch))
                    + len(self._round)
                    - self._stored,
                )
                + len(self._admitting),
                "held_bytes": self._waiting_bytes,
                "spill": self._spills[0].status() if self._spills else None,
                "spills_after": [s.status() for s in self._spills[1:]],
                "left_on_disk": [k.copy() for k in self.left_on_disk],
                "lost": self.lost,
                "lost_first_ts": self.lost_first_ts,
                "lost_last_ts": self.lost_last_ts,
                "unrecorded": self.unrecorded,
                "error": self.error,
                "error_ct": ct_label(self.error_ts) if self.error_ts is not None else None,
            }
        word, line, cls = _record_line(s)
        return WriterStatus(**s, word=word, line=line, cls=cls)

    async def run(self, sub: Subscription, *, stop: asyncio.Event) -> None:
        """Hand every bus message to the writer thread until `stop`.

        Each message is awaited as it comes, with no timer of its own; the stop goes into the
        same queue, behind every message delivered before it (LOG_END, _end_at), so everything
        delivered before the stop is written and committed before this returns. Once the thread
        is dead, each message is counted unrecorded instead of queued for a thread that will not
        take it.
        """
        thread = threading.Thread(
            target=self._thread, args=(self._q,), name="stream-capture-writer", daemon=True
        )
        with self._lock:
            self.state = WRITER_RECORDING
        thread.start()
        ending = asyncio.ensure_future(_end_at(stop, sub))
        try:
            while (item := await sub.get()) is not LOG_END:
                self._hand(item)
        finally:
            ending.cancel()
            with self._lock:  # a dead thread takes no stop message (the thread sets it)
                if cast(str, self.state) != WRITER_DEAD:
                    self._q.put(None)
                    self._stop_asked.set()
            await asyncio.to_thread(thread.join)

    def _hand(self, item: tuple[str, Any]) -> None:
        if not self.saves(*item):
            return
        with self._lock:
            if self.state == WRITER_DEAD:
                self.unrecorded += 1
                return
            self._q.put(item)

    def _thread(self, q: queue.SimpleQueue[Item | None]) -> None:
        """Run the writer until its stop, and until nothing is queued behind the stop.

        A message handed in while the writer stops (_take, _stored_first) is written as every
        message is: taken here before the thread ends (the queue is read empty and the writer
        set stopped under the lock those hand-ins queue under), or, once it has ended, on a
        connection of its own.
        """
        try:
            while True:
                self._write(q)
                with self._lock:
                    if q.empty():
                        self.state = WRITER_STOPPED
                        return
                    q.put(None)  # behind what was handed in after the stop
        except Exception as e:  # recorded as the writer's death, then raised
            log.exception("stream writer died")
            with self._lock:
                self.state, self.error, self.error_ts = (
                    WRITER_DEAD,
                    f"{type(e).__name__}: {e}",
                    self.clock(),
                )
                # not recorded: the open batch, the round's messages not yet in it (the one that
                # ended the thread first; a retry's round holds its batch and what was waiting),
                # those _admit had not yet held, and the queue. A spill file's messages are on
                # disk: the file stays, listed as left
                self._unrecorded(self._unwritten() + list(self._admitting) + self._drained(q))
                self._leave_spills()
                self._batch, self._waiting, self._round, self._stored = [], [], [], 0
                self._admitting = deque()
                self._batch_spilled = False
            raise

    def _unwritten(self) -> list[Item]:
        """Return the messages a refusal or the writer's death leaves unwritten, in order.

        The open batch's (none when it is spill records, which stay in their file), then the
        round's not yet in it.
        """
        batch = [] if self._batch_spilled else [item for item, _out in self._batch]
        return batch + self._round[self._stored :]

    @staticmethod
    def _drained(q: queue.SimpleQueue[Item | None]) -> list[Item]:
        """Empty the queue; the messages it held, in order."""
        items: list[Item] = []
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                return items
            if item is not None:
                items.append(item)

    def _store(self, conn: sqlite3.Connection, item: Item) -> Outcome:
        if isinstance(item, KeptFailure):
            return self._keep(conn, item)
        return self.insert(*item, conn=conn)

    def _take_round(
        self, q: queue.SimpleQueue[Item | None], stopping: bool, last_commit: float
    ) -> tuple[list[Item], bool]:
        """Take one round's messages from `q`, and whether the stop is taken.

        The first is waited for until the batch is due (a moment only while a spill file or a
        prune has work); then the messages already queued are taken, up to `batch_rows` and none
        after the stop: a round is one batch at most, so a writer that is behind commits as often
        as one that is not, and what it has not taken stays queued. While messages are held
        (the database refuses writes) every queued one is taken, to be held with them.
        """
        most = None if self._waiting or self._spills else self.batch_rows
        unread = (
            bool(self._spills) and self._spills[0].read_at < self._spills[0].size
        ) or self._keeping is not None
        timeout = 0.001 if unread else max(self.batch_sec - (time_et.elapsed() - last_commit), 0.01)
        incoming: list[Item] = []
        block = True  # the first is waited for; after it, only what is already queued
        while (block or not stopping) and (most is None or len(incoming) < most):
            try:
                item = q.get(block=block, timeout=timeout)
            except queue.Empty:
                if not block:
                    break
            else:
                stopping = stopping or item is None
                incoming += [item] if item else []
            block = False
        return incoming, stopping

    def _store_round(self, conn: sqlite3.Connection) -> None:
        """Store the round's messages into the open batch, counted stored together.

        A refusal on the way leaves none of them counted: the open transaction is rolled back
        and the whole round is held (_refused).
        """
        stored = self.stored_all(conn, self._round)
        with self._lock:
            self._batch += stored
            self._stored = len(self._round)

    def stored_all(
        self, conn: sqlite3.Connection, items: Sequence[Item]
    ) -> list[tuple[Item, Outcome]]:
        """Store `items`, each with its outcome; each table's rows in one INSERT of many rows.

        SQLite gives up Python's interpreter lock for each statement, and the writer then waits
        to take it back from the program's busy threads, up to the switch interval
        (sys.getswitchinterval, 5 ms) each time: one statement a table, not one a row. A table's
        rows keep their order. A capture, a kept failure and a message with no row are stored
        one by one (_store). All of it in the open batch's transaction, begun here when none is
        open: a savepoint (a capture's, a price's crosses') outside a transaction begins one and
        commits it at its RELEASE (https://sqlite.org/lang_savepoint.html), and Python opens one
        only before an INSERT, UPDATE, DELETE or REPLACE.
        """
        if not conn.in_transaction:
            conn.execute("BEGIN")
        out: list[tuple[Item, Outcome]] = []
        rows: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
        for item in items:
            if isinstance(item, tuple):
                kind, msg = item[0].split(".", 1)[0], item[1]
                if kind in _INSERTS and not (kind in _VERBATIM and msg.get("content") is None):
                    rows.setdefault(kind, []).append(item)
                    continue
            out.append((item, self._store(conn, item)))
        for kind, taken in rows.items():
            step = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) // len(_TABLES[kind][1])
            for i in range(0, len(taken), step):
                out += self._many(conn, kind, taken[i : i + step])
        return out

    def _many(
        self, conn: sqlite3.Connection, kind: str, items: list[tuple[str, Mapping[str, Any]]]
    ) -> list[tuple[Item, Outcome]]:
        """Write `kind`'s messages in one INSERT, each with its RowWritten.

        SQLite undoes a refused statement whole, so when one of them cannot be a row each is
        written by itself (insert), its own row or its own kept failure. A refusal of every
        write is raised, as insert raises it.
        """
        sql, row = _INSERTS[kind]
        head, _, one = sql.partition("VALUES")
        try:
            values = [row(msg) for _topic, msg in items]
            conn.execute(
                head + "VALUES" + ",".join([one] * len(values)), [v for r in values for v in r]
            )
        except (*ROW_FAILURES, *DATABASE_REFUSALS) as e:
            if not _its_own(e):
                raise
            return [(item, self.insert(*item, conn=conn)) for item in items]
        table = _TABLES[kind][0]
        return [(item, RowWritten(table, r)) for item, r in zip(items, values, strict=True)]

    def _write(self, q: queue.SimpleQueue[Item | None]) -> None:
        """Run the writer thread's loop.

        After a refusal the connection is closed and the next try opens a new one: a connection
        SQLite opened on a database that refused writes (a read-only file) keeps refusing after
        the database accepts them again. Each connection, long-lived, brings SQLite's statistics
        up to date as SQLite advises (PRAGMA optimize; docs/SOURCES.md sqlite-optimize): every
        table's as it opens, once its first batch is committed (the database has taken a write,
        so a database refusing writes is refused by its messages first, and the start never
        waits on it); then the tables it read, each time a keep ends (once a day) and in the
        stop's last round. Each runs where a write does, so the database refusing it is a refusal
        like any other: the connection closed, nothing held by it, the writer going on. A
        connection opened once the stop is asked is not long-lived: the loop run again for what
        was handed in behind the stop (_thread), or the try after a refusal then. It analyses
        no table as it opens (at production's stop of 2026-12-29 that analysis was 29 s of 33).
        """
        conn, analyzed = None, False
        try:
            last_commit, stopping = time_et.elapsed(), False
            while not (stopping and not self._waiting and not self._spills):
                incoming, stopping = self._take_round(q, stopping, last_commit)
                holding = bool(self._waiting) or bool(self._spills)
                with self._lock:
                    self._round, self._stored = self._waiting if holding else incoming, 0
                    if holding:  # the round's messages join the held ones, in order
                        self._admitting = deque(incoming)
                del incoming  # the round is held by _round, or by _admitting until each is held
                self._admit()
                refused = None
                try:
                    if conn is None:
                        conn = writer_connection(self.db_path, self.timeout_sec)
                        analyzed = self._stop_asked.is_set()
                    self._store_round(conn)
                    if self._batch and (
                        holding
                        or stopping
                        or len(self._batch) >= self.batch_rows
                        or time_et.elapsed() - last_commit >= self.batch_sec
                    ):
                        conn.commit()
                        last_commit = time_et.elapsed()
                        with self._lock:
                            self._committed(self._batch)
                            self._batch, self._waiting, self._waiting_bytes = [], [], 0
                        if not analyzed:  # no transaction open: the analysis commits as it runs
                            # every table looked at (0x10000), each ANALYZE under SQLite's own
                            # temporary limit (0x10, which 0x10002 leaves out)
                            conn.execute("PRAGMA optimize=0x10012")
                            analyzed = True
                    if self._spills and not self._waiting:
                        self._write_back(conn)
                    if (
                        (keep := self._keeping) is not None
                        and not stopping
                        and not self._spills
                        and not self._batch
                        and q.empty()
                    ):
                        # one part between rounds, none while messages wait or once the stop
                        # is taken
                        self._prune_part(conn, keep)
                    if stopping and not self._waiting and not self._spills:  # the last round
                        conn.execute("PRAGMA optimize")  # what it read, its statistics renewed
                        conn.commit()  # the close rolls back what is not committed
                except DATABASE_REFUSALS as e:
                    if conn is not None:
                        conn.close()  # its open transaction is rolled back
                    conn = None
                    refused = f"{type(e).__name__}: {e}"
                # held and waited out once the refusal is gone: its traceback holds the frames
                # of the try (stored_all's round, _many's rows) while it lives
                if refused is not None:
                    self._refused(refused, holding, stopping)
                with self._lock:  # a finished round's messages are not kept
                    self._round, self._stored = [], 0
        finally:
            if conn is not None:
                conn.close()

    def _refused(self, reason: str, holding: bool, stopping: bool) -> None:
        """Handle the database's refusal of a write, `reason` its type and text.

        The open batch is rolled back and what is unwritten (its messages and the ones not yet
        written, in order; spill records stay in their file) is written again after `retry_sec`.
        At the stop what is held is left on disk.
        """
        with self._lock:  # rolled back: none of the round is stored
            unwritten = self._unwritten()
            held = len(unwritten)
            self._batch, self._batch_spilled, self._stored = [], False, 0
            if self.state != WRITER_BLOCKED:
                self.error_ts = self.clock()
            self.state, self.error = WRITER_BLOCKED, reason
            if not holding:  # held now: in memory up to the cap, then spilled
                self._waiting, self._waiting_bytes = [], 0
                self._admitting = deque(unwritten)
            self._round = (
                self._waiting
            )  # the round is what memory holds (a commit may have emptied it)
        del unwritten  # each is held by _waiting, or by _admitting until it is held
        self._log_once_a_minute(
            ("refused", reason),
            "stream writer: the database refused a write, %d messages held: %s",
            held,
            reason,
        )
        self._admit()
        if stopping:
            self._leave_on_disk()
            return
        self._stop_asked.wait(self.retry_sec)  # the stop, taken from the queue next, ends it

    def _admit(self) -> None:
        """Hold the messages of _admitting, in order, each taken from it as it is held.

        While no spill file is open, in memory while the held bytes stay within the cap; then,
        and for every newer message, in the newest spill file. Those not yet held are counted
        held (status) and, if the writer dies, not recorded.
        """
        while self._admitting:
            size = 0 if self._spills else _held_size(self._admitting[0])
            if not self._spills and self._waiting_bytes + size <= self.hold_cap_bytes:
                with self._lock:
                    self._waiting.append(self._admitting.popleft())
                    self._waiting_bytes += size
                continue
            try:
                held: _NewSpill | OSError = self._tail()
            except OSError as e:
                held = e
            self._spill(held)

    def _tail(self) -> _NewSpill:
        """Return the spill file new messages go to.

        The newest, when this writer opened it; a new one, named for now and after the file
        memory goes to at a stop (_leave_on_disk), when there is none or the newest was found at
        start (read only). Raises the disk's refusal.
        """
        newest = self._spills[-1] if self._spills else None
        if isinstance(newest, _NewSpill):
            return newest
        spill = _NewSpill.new(self.db_path, int(self.clock() * 1000), 1)
        with self._lock:
            self._spills.append(spill)
        log.warning("stream writer: messages go to %s before the database", spill.path)
        return spill

    def _leave_spills(self) -> None:
        """Every spill file stays on disk, listed as left; the next writer writes it back.

        The caller holds the lock.
        """
        for spill in self._spills:
            spill.close()
            self.left_on_disk.append(spill.status())
        self._spills = []

    def _spill(self, held: _NewSpill | OSError) -> None:
        """Append the first message of _admitting (_admit's or the stop's spill) to `held`.

        It is counted in one locked section with its leaving _admitting: in `held`, or, refused
        by the disk (`held` is the refusal when no spill file could be opened), lost (neither
        the database nor a spill file holds it), with when it was received, a message stored
        first told so (_tell).
        """
        item = self._admitting[0]
        if isinstance(held, _NewSpill):
            try:
                held.append(_spill_record(item))
            except OSError as e:
                held = e
        refused = held if isinstance(held, OSError) else None
        ts = _received(item) if refused is not None else None
        with self._lock:
            self._admitting.popleft()
            if isinstance(held, _NewSpill):
                held.messages += 1
            else:
                self.lost += 1
                self._tell(item, None)
                if ts is not None:
                    self.lost_first_ts = (
                        ts if self.lost_first_ts is None else min(self.lost_first_ts, ts)
                    )
                    self.lost_last_ts = (
                        ts if self.lost_last_ts is None else max(self.lost_last_ts, ts)
                    )
        if refused is not None:
            self._log_once_a_minute(
                ("lost", type(refused).__name__),
                "stream writer: a message is lost: %s: %s",
                type(refused).__name__,
                refused,
            )

    def prune(self, before: float) -> None:
        """Remove every row received before `before` from the tables of KEPT_BY_TIME.

        It runs on the writer thread, one part of
        PRUNE_ROWS at a time between rounds of live writes (each round takes every message
        queued) while nothing is held on disk; a stop before it ends leaves the rest for the
        next one.
        """
        with self._lock:
            self._keeping = _Keep(before, [*KEPT_BY_TIME, *((t, "ts_recv") for t in ARCHIVED)])

    def _prune_part(self, conn: sqlite3.Connection, keep: _Keep) -> None:
        """Run the next part of `keep`, the keep in progress (prune), in one transaction.

        A keep asked again meanwhile starts over; this one's count stays its own. A part that
        fails for its own reason is undone and kept as sent, and the keep goes on to the next table.
        The keep's last part logs what it removed and renews the statistics of the tables it
        changed (PRAGMA optimize; docs/SOURCES.md sqlite-optimize).
        """
        table, column = keep.tables_left[0]
        try:
            if table in ARCHIVED:
                removed, part = (
                    self._archive_part(conn, table, column, keep.keep_before),
                    ARCHIVE_ROWS,
                )
            else:
                removed = conn.execute(KEEP_DELETE[table], (keep.keep_before, PRUNE_ROWS)).rowcount
                part = PRUNE_ROWS
        except (*ROW_FAILURES, *DATABASE_REFUSALS) as e:
            conn.rollback()
            if not _its_own(e):
                raise
            sent = {"table": table, "column": column, "before": keep.keep_before}
            self._own_failure(conn, e, f"keep.{table}", sent)
            removed, part = 0, 1  # fewer than a part: the table is done
        conn.commit()
        with self._lock:
            self._committed([])  # the database took the part: a writer it blocked records again
            keep.rows_removed[table] += removed
            if removed < part:
                keep.tables_left.pop(0)
            done = not keep.tables_left
            if done and self._keeping is keep:
                self._keeping = None
        if done:
            log.info(
                "stream writer: rows received before %s removed: %s",
                ct_label(keep.keep_before),
                ", ".join(f"{t} {n}" for t, n in keep.rows_removed.items()),
            )
            conn.execute("PRAGMA optimize")  # the tables it changed, their statistics renewed

    def _archive_part(
        self, conn: sqlite3.Connection, table: str, column: str, before: float
    ) -> int:
        """Move the next ARCHIVE_ROWS rows received before `before` into stream_archive.

        The rows taken become one block, each whole; every row taken leaves the table, in the
        caller's transaction. Returns how many were taken.
        """
        cur = conn.execute(ARCHIVE_TAKE[table], (before, ARCHIVE_ROWS))
        names = [d[0] for d in cur.description][1:]
        taken = cur.fetchall()
        at = names.index(column)
        kept = [r[1:] for r in taken]
        if kept:
            conn.execute(
                "INSERT INTO stream_archive(archived_table, first_ts_recv, last_ts_recv, "
                "row_count, column_names, archive_block) VALUES (?,?,?,?,?,?)",
                (
                    table,
                    min(r[at] for r in kept),
                    max(r[at] for r in kept),
                    len(kept),
                    json.dumps(names),
                    archive_block(kept),
                ),
            )
        conn.executemany(ARCHIVE_DELETE[table], [(r[0],) for r in taken])
        return len(taken)

    def _write_back(self, conn: sqlite3.Connection) -> None:
        """Write the next part of the oldest spill file into the database.

        In one transaction with how far its write-back got; once all of it is in, the file is
        done (_finish_spill).
        """
        spill = self._spills[0]
        records = spill.read(SPILL_CHUNK, self.clock())
        if records:
            self._batch_spilled = True
            self._batch += self.stored_all(conn, [item for item, _end in records])
            end = records[-1][1]
            written_back = spill.written_back + len(records)
            progress = {"spill_file": spill.path.name, "written_back": written_back}
            try:
                conn.execute(
                    "INSERT INTO stream_spill_progress(spill_file, written_back) VALUES(?,?) "
                    "ON CONFLICT(spill_file) DO UPDATE SET written_back=excluded.written_back",
                    tuple(progress.values()),
                )
            except (*ROW_FAILURES, *DATABASE_REFUSALS) as e:
                if not _its_own(e):
                    raise
                self._own_failure(conn, e, "stream_spill_progress", progress)
            conn.commit()
            with self._lock:
                self._committed(self._batch)
                self._batch, self._batch_spilled = [], False
                spill.committed(written_back, end)
        if spill.read_at == spill.size:
            with self._lock:
                self._spills.pop(0)
            self._finish_spill(spill, conn)

    def _finish_spill(self, spill: _Spill, conn: sqlite3.Connection) -> None:
        """Delete a spill whose every record is in the database, then its progress row.

        A file the disk will not delete (another process holds it open) keeps its row, which
        counts every record committed: the next writer's start deletes it without writing it
        again.
        """
        spill.close()
        try:
            os.remove(spill.path)
        except OSError:
            log.exception(
                "stream writer: %s written back (%d messages), not deleted, deleted at the next "
                "start",
                spill.path,
                spill.messages,
            )
            with self._lock:
                self.left_on_disk.append(spill.status())
            return
        try:
            conn.execute(
                "DELETE FROM stream_spill_progress WHERE spill_file = ?", (spill.path.name,)
            )
        except (*ROW_FAILURES, *DATABASE_REFUSALS) as e:
            if not _its_own(e):
                raise
            self._own_failure(conn, e, "stream_spill_progress", {"spill_file": spill.path.name})
        conn.commit()
        log.info(
            "stream writer: %s written back (%d messages); deleted", spill.path, spill.messages
        )

    def _leave_on_disk(self) -> None:
        """At a stop while the database refuses writes, leave what is held on disk.

        What is held in memory goes to a spill file named for when the block began (before the
        spill file's, _tail), and both stay, listed as left (here, or by the writer's death).
        Those not yet in it are counted as _admit's are (held; not recorded if the writer dies).
        """
        with self._lock:
            self._admitting, self._waiting, self._waiting_bytes = deque(self._waiting), [], 0
            self._round, self._stored = self._waiting, 0
        if self._admitting:
            began = self.error_ts if self.error_ts is not None else self.clock()
            try:
                held: _NewSpill | OSError = _NewSpill.new(self.db_path, int(began * 1000), 0)
            except OSError as e:
                held = e
            else:
                with self._lock:
                    self._spills.insert(0, held)
            while self._admitting:
                self._spill(held)
        with self._lock:
            self._leave_spills()
