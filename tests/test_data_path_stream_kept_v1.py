"""stream_capture.db holds what the operator trades, for the newest five trading sessions.

See docs/DATA_FLOW.md §2 D4: the daemon's writer records an option quote or option book only for
a contract the daemon keeps (Daemon.saves: every contract of each watchlist ticker's soonest
expiration, and the Flow panel's contract), every equity message, and
once after each close of the last option market removes the rows received before the newest five
sessions began (keep_sessions, CaptureWriter.prune). The live stream and the levels are untouched.

Real data: the option chains the daemon captured 2026-10-07 (tests/real_chains.py), Schwab's
/markets answers held by tests/conftest.py, and the stream mix of 2026-10-05 (_MIX) for the keep's
place between live writes. STAND-INS, in the tests of the kept contracts and of the keep's bound
(no streamed message of the 2026-10-07 contracts is captured): the messages' contents (only their
topic, symbol and receipt time are what these prove) and the daemon's clock.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
import sys
import threading
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

import live_market_plane as lmp
from app.market_data.schwab.streaming import capture
from feed import connection
from feed.chain_sweep import chain_messages, price_history_message
from stream_spine import (
    ARCHIVE_ROWS,
    ARCHIVE_TAKE,
    ARCHIVED,
    LOG,
    PRUNE_ROWS,
    READ_INDEXES,
    WRITER_BLOCKED,
    WRITER_DEAD,
    WRITER_RECORDING,
    WRITER_STOPPED,
    CaptureWriter,
    HealthRegistry,
    MessageBus,
    WriterStatus,
    book_msg,
    unarchived,
    verbatim_msg,
)
from tests.feed_live_helper import run_to_its_stop
from tests.real_chains import MRVL, SPY_0DTE
from tests.schwab_rest_standin import SPY_QUOTES, chain_payload
from tests.shared_helpers import et_ts, until
from tests.test_futures_stream_v1 import BAR as FUTURES_BAR
from tests.test_futures_stream_v1 import FRAME_MS as FUTURES_FRAME_MS
from tests.test_futures_stream_v1 import QUOTE as FUTURES_QUOTE
from time_et import ET


def _rows(db, sql: str, *values: object) -> list:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(sql, values).fetchall()


def test_only_the_option_contracts_traded_are_recorded_and_every_equity_message(tmp_path):
    """Only the option contracts traded are recorded, and every equity message.

    SPY 2026-10-07 12:32 ET at 776.61, its same-day expiration listed: every contract of it,
    calls and puts. MRVL at 283.73, no same-day expiration: every contract of its nearest,
    2026-10-09. The contract selected on the Flow panel is recorded wherever it is. No other
    option quote or option book is recorded; both tickers' equity quotes are.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    bus = MessageBus()
    daemon = capture.Daemon(
        bus, HealthRegistry(), ["SPY", "MRVL"], clock=lambda: SPY_0DTE.now.timestamp()
    )
    daemon.writer = writer
    writer.saves = daemon.saves
    flow = next(c["symbol"] for c in MRVL.chain if c["expirationDate"].startswith("2026-11-20"))
    spy_kept = {c["symbol"] for c in SPY_0DTE.chain if c["expirationDate"].startswith("2026-10-07")}
    mrvl_kept = {c["symbol"] for c in MRVL.chain if c["expirationDate"].startswith("2026-10-09")}
    every = [c["symbol"] for c in SPY_0DTE.chain + MRVL.chain]
    near, far = (
        sorted(spy_kept)[0],
        next(s for s in every if s not in spy_kept | mrvl_kept | {flow}),
    )

    async def go():
        stop = asyncio.Event()
        tasks = [
            asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop)),
            asyncio.create_task(daemon.follow_market(stop)),
        ]
        await asyncio.sleep(0)
        for rc in (SPY_0DTE, MRVL):
            for topic, msg in chain_messages(
                rc.ticker, rc.chain, rc.now.timestamp(), rc.spot, rc.now.timestamp(), False
            ):
                bus.publish(topic, msg)
            bus.publish(
                f"quote.{rc.ticker}",
                verbatim_msg(
                    key=rc.ticker,
                    src="schwab_l1",
                    ts_recv=rc.now.timestamp(),
                    content={"key": rc.ticker, "LAST_PRICE": rc.spot},
                ),
            )
        await until(lambda: daemon.saved_options == frozenset(spy_kept | mrvl_kept))
        daemon.console_frame({"op": "flow_contract", "contract": flow})
        for sym in every:
            bus.publish(
                f"optquote.{sym}",
                verbatim_msg(
                    key=sym,
                    content={"key": sym, "MARK": 1.0},
                    src="schwab_options_l1",
                    ts_recv=daemon.clock(),
                ),
            )
        for sym in (near, far):
            bus.publish(
                f"book.{sym}",
                book_msg(
                    key=sym,
                    service="OPTIONS_BOOK",
                    content={"key": sym},
                    src="schwab_book",
                    ts_recv=daemon.clock(),
                ),
            )
        bus.publish(
            "quote.SPY",
            verbatim_msg(
                key="SPY",
                src="schwab_l1",
                ts_recv=daemon.clock(),
                content={"key": "SPY", "LAST_PRICE": 776.62},
            ),
        )
        await until(
            lambda: writer.status()["rows_written"] == len(spy_kept | mrvl_kept) + 1 + 1 + 3
        )
        stop.set()
        await asyncio.gather(*tasks)

    try:
        asyncio.run(go())
    finally:
        for tk in ("SPY", "MRVL"):  # the plane rows these prices wrote
            lmp._by_ticker.pop(tk, None)
    assert (len(spy_kept), len(mrvl_kept)) == (40, 162)  # every contract of the expiration
    options = {s for (s,) in _rows(db, "SELECT key FROM stream_options_quotes_raw")}
    assert options == spy_kept | mrvl_kept | {flow}, (
        "not exactly the kept contracts and the Flow panel's"
    )
    assert [s for (s,) in _rows(db, "SELECT key FROM stream_book_raw")] == [near]
    assert sorted(s for (s,) in _rows(db, "SELECT key FROM stream_quotes_raw")) == [
        "MRVL",
        "SPY",
        "SPY",
    ]


def _recorded(bus, writer: CaptureWriter) -> None:
    """Rows on both sides of 2026-10-01 00:00 ET, as the daemon publishes them.

    And the console's look-back checkpoints, as its reader of the bus hands them to the Recorder
    (CaptureWriter.checkpoint).
    """
    for when in ("2026-09-30 15:00", "2026-10-01 09:31"):
        bus.publish(
            "quote.SPY",
            verbatim_msg(key="SPY", src="schwab_l1", ts_recv=et_ts(when), content={"key": "SPY"}),
        )
        bus.publish(
            "feedstatus.LEVELONE_EQUITIES",
            {
                "checked_ts": et_ts(when),
                "feed_service": "LEVELONE_EQUITIES",
                "schwab_socket_open": True,
                "symbols_held": 1,
            },
        )
        writer.checkpoint(
            {
                "cut_ts": et_ts(when),
                "cut_et_date": when[:10],
                "previous_cut_ts": None,
                "look_back_changes": {"symbols": [], "days": [], "totals": 12, "values": ""},
                "look_back_seeds": {},
                "look_back_stocks": None,
            }
        )
    for when in ("2026-09-30 15:00", "2026-10-07 15:00"):
        bus.publish(
            "optquote.SPY   261007C00777000",
            verbatim_msg(
                key="SPY   261007C00777000",
                content={"key": "SPY   261007C00777000"},
                src="schwab_options_l1",
                ts_recv=et_ts(when),
            ),
        )
    for when in ("2026-09-29 12:00", "2026-09-30 12:00"):  # both before; the newest stays
        bus.publish(
            *capture.watchlist_message(
                ["SPY"], outcome="added", ticker="SPY", request_id=when, handled_ts=et_ts(when)
            )
        )


def _kept_at(tmp_path, clock: str, wait: float) -> str:
    """Return a summary per table of the rows left after the daemon's keep runs at `clock` (ET).

    The keep runs for `wait` seconds or until the old rows are gone, and looks many times after
    the one close.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    bus = MessageBus()
    daemon = capture.Daemon(bus, HealthRegistry(), ["SPY"], clock=lambda: et_ts(clock))
    daemon.writer = writer

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        await asyncio.sleep(0)
        _recorded(bus, writer)
        await until(lambda: writer.status()["rows_written"] == 10)
        keep = asyncio.create_task(capture.keep_sessions(writer, daemon.clock, stop, 0.05))
        # the keep runs until its every part is done (removed and archived) or `wait` is out; a
        # keep that removes nothing runs out the wait, and the caller reads what is left
        deadline = asyncio.get_running_loop().time() + wait
        while asyncio.get_running_loop().time() < deadline and not (
            _rows(db, "SELECT COUNT(*) FROM stream_feed_status")[0][0] == 1
            and _rows(db, "SELECT COUNT(*) FROM lookback_checkpoints")[0][0] == 1
            and _rows(db, "SELECT COUNT(*) FROM stream_archive")[0][0] == 2
        ):
            await asyncio.sleep(0.02)
        stop.set()
        await asyncio.gather(task, keep)

    asyncio.run(go())
    counts = " ".join(
        f"{name}:{_rows(db, f'SELECT COUNT(*) FROM {table}')[0][0]}"
        for name, table in (
            ("quotes", "stream_quotes_raw"),
            ("options", "stream_options_quotes_raw"),
            ("feed", "stream_feed_status"),
            ("checkpoints", "lookback_checkpoints"),
            ("watchlist", "stream_watchlist"),
            ("archive", "stream_archive"),
        )
    )
    newest = datetime.fromtimestamp(
        _rows(db, "SELECT MAX(handled_ts) FROM stream_watchlist")[0][0], ET
    )
    return f"{counts} newest-watchlist:{newest:%m-%d %H:%M}"


def test_after_the_last_option_close_rows_before_the_newest_five_sessions_are_removed(tmp_path):
    """2026-10-07 17:00 ET, the last option market (IND) closed at 16:15.

    Schwab's /markets says the market was open 09-30, 10-01, 10-02, 10-05, 10-06 and 10-07, so the
    newest five sessions run from 2026-10-01 00:00 ET. Every row received before it is removed
    from the daemon's operational tables (feed status here) and the look-back's checkpoints
    (operator, message 542); Schwab's old quote and option quote move into the archive, one block
    each, compressed and whole (operator 2026-11-15: "yes stop the delete"; every book whole,
    docs/decisions.md); the watchlist stays whole.
    """
    assert (
        _kept_at(tmp_path, "2026-10-07 17:00", 30.0) == "quotes:1 options:1 feed:1 checkpoints:1 "
        "watchlist:2 archive:2 newest-watchlist:09-30 12:00"
    )


#: CT, as Schwab sent it (7,420 option quotes, 152 equity quotes, 12 books; read-only from
#: stream_capture.db, provenance in the file)
_MIX = json.loads(
    (Path(__file__).parent / "fixtures" / "real_stream_mix_2026_10_05_1400ct.json").read_text(
        encoding="utf-8"
    )
)
#: Schwab's /pricehistory answer for SPY's 1-minute candles, as sent (provenance in the file)
_SPY_HISTORY = json.loads(
    (Path(__file__).parent / "fixtures" / "real_pricehistory_spy_tsla_2026_10_07.json").read_text(
        encoding="utf-8"
    )
)["answers"][0]["body"]
_COPIES = 907  # of 442 price histories each: 400,894 rows, twenty-one parts of the keep
_FIVE_SESSIONS = "2026-10-01 00:00"  # the newest five sessions' start at 2026-10-07 17:00 ET


@pytest.fixture(scope="module")
def _old_file(tmp_path_factory) -> Path:
    """INDUCED CONDITIONS: the writer's own file, its tables indexed by receipt time.

    The file holds Schwab's price histories as the writer stores them (stream_pricehistory_raw, a
    table the keep trims): SPY's answer (_SPY_HISTORY) cut to one candle, for each of its first 442
    candles, one copy a minute for 907 minutes, each received a week before the mix (before the
    newest five sessions began).
    """
    db = tmp_path_factory.mktemp("old") / "stream_capture.db"
    writer = CaptureWriter(db)
    conn = sqlite3.connect(db)
    start = _MIX["messages"][0]["ts_recv"] - 7 * 86_400
    for copy in range(_COPIES):
        for candle in _SPY_HISTORY["candles"][:442]:
            answer = {**_SPY_HISTORY, "candles": [candle]}
            topic, msg = price_history_message("SPY", "1m", answer, start - 60.0 * copy)
            writer.insert(topic, msg, conn=conn)
    conn.commit()
    conn.close()
    return db


def _publish_mix(bus: MessageBus, services: set, limit: int | None = None) -> int:
    """Publish the mix's messages of `services` and return how many were published.

    Each is received at its recorded time. Each frame is decoded from its JSON through the
    daemon's handler for its service.
    """
    health = HealthRegistry()
    sent = [m for m in _MIX["messages"] if m["service"] in services][:limit]
    for m in sent:
        connection._publisher(m["service"], bus, health)(
            json.loads(json.dumps({"content": [m["content"]], "timestamp": m["timestamp"]})),
            m["ts_recv"],
        )
    return len(sent)


def _status_while_locked(db, writer: CaptureWriter, ready) -> tuple[WriterStatus, int]:
    """Hand `writer` the mix's equity quotes while another connection holds the write lock.

    Once `ready(subscription, sent)` holds, the writer's status is read and the lock let go, and
    every message is waited on until written. Return that status and how many were sent.
    """
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    sent = _publish_mix(bus, {"LEVELONE_EQUITIES"})

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=stop))
        await until(lambda: ready(sub, sent))
        during = writer.status()
        holder.execute("COMMIT")
        await until(lambda: writer.status()["rows_written"] == sent)
        stop.set()
        await task
        return during

    try:
        return asyncio.run(go()), sent
    finally:
        holder.close()


def test_the_keep_leaves_every_chain_rounds_answers_and_removes_the_price_history(tmp_path):
    """Schwab never sends a past chain round again, so the keep leaves its answers as stored.

    The operator, 2027-01-02: "we need to keep as much data as we can". SPY's /chains and /quotes
    answers and its /expirationchain answer, and its price history, each received before the newest
    five sessions: after the keep the three answers' rows are as they were and the price history
    is gone.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    at = {"ts_recv": et_ts("2026-09-28 13:00"), "status_code": 200}
    expiry = {"ticker": "SPY", "expiry": "2026-11-20"}
    listed = json.dumps({"expirationList": [{"expirationDate": "2026-11-20"}]})
    answers = (
        "SELECT * FROM rest_chains_raw",
        "SELECT * FROM rest_quotes_raw",
        "SELECT * FROM rest_expirations_raw",
    )
    with closing(sqlite3.connect(db)) as conn, conn:
        _old_price_history(writer, conn)
        for topic, answer in (
            ("chainanswer.SPY", {**expiry, "chains": json.dumps(chain_payload("SPY"))}),
            ("quotesanswer", {"quotes": json.dumps(SPY_QUOTES)}),
            ("expirationsanswer.SPY", {"ticker": "SPY", "expirationchain": listed}),
        ):
            writer.insert(topic, {"src": "schwab", **at, **answer}, conn=conn)
    before = [_rows(db, sql) for sql in answers]
    assert [len(rows) for rows in before] == [1, 1, 1]

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))
        writer.prune(et_ts(_FIVE_SESSIONS))
        await until(lambda: writer._keeping is None)
        stop.set()
        await task

    asyncio.run(go())
    assert _old_rows(db) == 0
    assert [_rows(db, sql) for sql in answers] == before


def _old_rows(db) -> int:
    return _rows(
        db, "SELECT COUNT(*) FROM stream_pricehistory_raw WHERE ts_recv < ?", et_ts(_FIVE_SESSIONS)
    )[0][0]


def test_every_message_arriving_during_the_keep_is_written_while_old_rows_are_still_being_removed(
    _old_file, tmp_path
):
    """The old file, and the whole mix arriving while the keep runs.

    The old file is _old_file: 400,894 price histories before the newest five sessions, twenty-one
    parts of the keep. Every message is written while old rows remain (every message queued is
    written in each round between parts), and the keep then removes every old row and nothing
    else.
    """
    db = tmp_path / "stream_capture.db"
    shutil.copy(_old_file, db)
    # the program's own writer (capture.run): a round's messages commit together, as they do
    # live, never the mix's 7,584 one at a time, each waiting on the disk's sync
    writer = CaptureWriter(db)
    bus = MessageBus()

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        await asyncio.sleep(0)
        writer.prune(et_ts(_FIVE_SESSIONS))
        sent = _publish_mix(bus, {m["service"] for m in _MIX["messages"]})
        await until(lambda: writer.status()["rows_written"] >= sent)
        old_left = _old_rows(db)
        await until(lambda: _old_rows(db) == 0, 60)
        stop.set()
        await task
        return old_left

    old_left = asyncio.run(go())
    assert old_left > 0, (
        "the keep had finished before the messages that arrived during it were written"
    )
    assert {t: _rows(db, f"SELECT COUNT(*) FROM {t}")[0][0] for t in _MIX["counts"]} == _MIX[
        "counts"
    ]


def test_a_stop_asked_during_the_keep_writes_what_was_queued_and_removes_nothing_more(
    _old_file, tmp_path
):
    """A stop asked during the keep writes what was queued and removes nothing more.

    The keep has the old file's 400,894 price histories to remove (twenty-one parts) when the mix's
    first ten equity quotes and the stop are handed to the writer: it writes the ten and ends,
    having run at most the one part in progress when they arrived, none after it took the stop.
    The bound holds while run() hands the ten (microseconds) within one part's time (a
    PRUNE_ROWS-row delete).
    """
    db = tmp_path / "stream_capture.db"
    shutil.copy(_old_file, db)
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    old = _old_rows(db)
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    assert _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=10) == 10
    writer.prune(et_ts(_FIVE_SESSIONS))
    run_to_its_stop(writer, sub)  # the stop is asked as the ten are handed over
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw")[0][0] == 10
    assert _old_rows(db) >= old - PRUNE_ROWS


def test_a_keep_asked_again_while_one_runs_is_not_ended_by_the_older_one(tmp_path):
    """The keep is asked again (a second close) while an older one has parts left.

    The older one's parts finish on their own count; the newer one stays, every table still to
    go, with its own time.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db)
    writer.prune(1.0)
    older = writer._keeping
    assert older is not None
    every = list(older.tables_left)
    writer.prune(2.0)
    with closing(sqlite3.connect(db)) as conn, conn:
        while older.tables_left:
            writer._prune_part(conn, older)
    assert set(older.rows_removed) == {table for table, _column in every}
    assert writer._keeping is not None
    assert (writer._keeping.keep_before, writer._keeping.tables_left) == (2.0, every)


def test_each_part_of_the_keep_reads_the_large_tables_through_their_receipt_time_index(tmp_path):
    """Each part of the keep reads a large table through its receipt-time index, never the table.

    Production 2026-11-17: each keep after a start took 3.5 to 8 minutes with nothing to move
    (ed.db, 26 million option quotes and 17 million book rows), and a stop asked during one waited
    for its part (launch.py stop: 'still running' after 30 s). SQLite's plan of the take ordered by
    rowid was SCAN, every row of the table, on each of them; the bars' and the news' takes, with no
    index by receipt time, were a SCAN and a sort of the whole table at each part. Asked of SQLite
    on the schema the writer creates, the take of every table the keep moves is a SEARCH of its
    receipt-time index.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        plans = {
            table: [
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN " + ARCHIVE_TAKE[table], (0.0, ARCHIVE_ROWS)
                )
            ]
            for table in ARCHIVED
        }
    assert set(ARCHIVED) <= set(READ_INDEXES)
    assert plans == {
        table: [f"SEARCH {table} USING INDEX {READ_INDEXES[table].split()[2]} (ts_recv<?)"]
        for table in ARCHIVED
    }


def _stat(db) -> list[str]:
    """Return SQLite's statistics of the quotes table's receipt-time index (sqlite_stat1)."""
    with closing(sqlite3.connect(db)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchall():
            return []
        return [
            stat
            for (stat,) in conn.execute(
                "SELECT stat FROM sqlite_stat1 WHERE tbl='stream_quotes_raw' AND idx='idx_sqr_ts'"
            )
        ]


def test_the_sqlite_python_loads_is_the_one_the_set_up_pins():
    """The writer runs on production's SQLite, here as in CI, never a runner image's own.

    Ubuntu 24.04's 3.45.1 has no PRAGMA optimize 0x10000 (sqlite.org releaselog 3_46_0), so the
    writer's analysis at its open counted nothing there (#1619); the set-up action's step loads
    sqlite.org's 3.54.1, as production's Python does.
    """
    action = Path(__file__).resolve().parents[1] / ".github/actions/set-up-tools/action.yml"
    pinned = re.search(r'^\s+SQLITE: "([\d.]+)"$', action.read_text(encoding="utf-8"), re.M)
    assert pinned and sqlite3.sqlite_version == pinned.group(1), sqlite3.sqlite_version


def test_sqlites_statistics_are_brought_up_to_date_as_the_writer_opens_at_each_keep_and_its_stop(
    tmp_path,
):
    """SQLite's statistics, brought up to date as SQLite advises (docs/SOURCES.md sqlite-optimize).

    PRAGMA optimize as a long-lived connection opens and after an index is built, periodically,
    and before a connection closes. The mix's 152 equity quotes, written into a new database.
    INDUCED CONDITIONS: SQLite's statistics then deleted, as ed.db's were never gathered. The next
    writer takes the quotes again, and its connection counts all 304 rows as it opens, so it plans
    on what the table holds; its keep moves every row into the archive and renews the statistics
    as it ends, so none is left counting rows the table no longer holds; the quotes written once
    more are counted at its stop.
    """
    db = tmp_path / "stream_capture.db"

    async def write(keep_before: float | None) -> tuple[list[str], list[str]]:
        """Write the mix's equity quotes; with `keep_before`, keep from it on and write them again.

        Then stop. Return the statistics as the writer's connection opened and as the keep left
        them.
        """
        writer, bus, stop = CaptureWriter(db), MessageBus(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        sent = _publish_mix(bus, {"LEVELONE_EQUITIES"})
        await until(lambda: writer.status()["rows_written"] >= sent, state=writer.status)
        opened: list[str] = []
        kept: list[str] = []
        if keep_before is not None:
            await until(lambda: _stat(db) != [], state=writer.status)
            opened = _stat(db)
            writer.prune(keep_before)
            await until(lambda: _stat(db) != opened, state=writer.status)
            kept = _stat(db)
            sent += _publish_mix(bus, {"LEVELONE_EQUITIES"})
            await until(lambda: writer.status()["rows_written"] >= sent, state=writer.status)
        stop.set()
        await task
        return opened, kept

    asyncio.run(write(None))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM sqlite_stat1")
        conn.commit()
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw") == [(152,)] and _stat(db) == []
    opened, kept = asyncio.run(write(max(m["ts_recv"] for m in _MIX["messages"]) + 1.0))

    assert len(opened) == 1 and opened[0].split()[0] == "304", opened
    assert kept == [], "the statistics renewed: no count of rows the table no longer holds"
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw") == [(152,)], "written once more"
    stopped = _stat(db)
    assert len(stopped) == 1 and stopped[0].split()[0] == "152", stopped


def test_the_stops_statistics_refused_by_a_lock_held_elsewhere_lose_no_message(tmp_path, caplog):
    """INDUCED CONDITION: another connection holds the write lock as the writer stops.

    The mix's 152 equity quotes come first (the connection's first batch, then its analysis, which
    finds the books' table empty), then its 12 order books. With every message written, another
    connection takes the lock and the stop is asked: the stop's PRAGMA optimize, which would count
    the books, is refused. It is a refusal as any write's is, logged: the writer stops as asked,
    every message written, none unrecorded, and the books stay uncounted until a later start.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=0.2, retry_sec=0.1)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    books = {"NYSE_BOOK", "NASDAQ_BOOK", "OPTIONS_BOOK"}

    async def go() -> int:
        bus, stop = MessageBus(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        sent = _publish_mix(bus, {"LEVELONE_EQUITIES"})
        await until(lambda: _stat(db) != [], state=writer.status)
        sent += _publish_mix(bus, books)
        await until(lambda: writer.status()["rows_written"] >= sent, state=writer.status)
        holder.execute("BEGIN IMMEDIATE")
        stop.set()
        await task
        return sent

    try:
        sent = asyncio.run(go())
    finally:
        holder.close()  # its transaction rolled back
    status = writer.status()

    assert sent == 164 and status["rows_written"] == sent and status["unrecorded"] == 0, status
    assert status["state"] == WRITER_STOPPED, status
    assert _rows(db, "SELECT COUNT(*) FROM stream_book_raw") == [(12,)]
    refused = [r.getMessage() for r in caplog.records if "refused a write" in r.getMessage()]
    assert refused == [
        "stream writer: the database refused a write, 0 messages held: "
        "OperationalError: database is locked (0 more since the last line)"
    ], refused
    with closing(sqlite3.connect(db)) as conn:
        assert (
            conn.execute("SELECT stat FROM sqlite_stat1 WHERE tbl='stream_book_raw'").fetchall()
            == []
        )


def test_what_is_handed_in_behind_the_stop_is_written_with_no_analysis_of_every_table(tmp_path):
    """A connection opened for what came behind the stop is not long-lived: it analyses nothing.

    The mix's first 5 equity quotes are a new database's first batch, and the connection's
    analysis of every table counts them. Its 152 quotes follow, written and never read, so the
    count SQLite holds is stale: the stop's own statistics are of the tables a connection read,
    and leave it. INDUCED CONDITIONS: another connection holds the write lock while one more
    quote is handed over and the stop asked, and a failure to keep is handed in behind the stop,
    as the console's threads hand in what they made meanwhile. The lock let go, the loop writes
    the quote, takes the stop and ends, its connection closed; the failure is still queued, so
    the thread runs the loop again (CaptureWriter._thread), on a new connection, whose first
    commit was followed by the analysis of every table (at production's stop of 2026-12-29
    11:49 CT, 29 s of a 33 s stop): the count then read 158. Everything is written, and the
    count is still the 5: no table was analysed for the stop.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=30.0)

    async def go() -> int:
        bus, stop = MessageBus(), asyncio.Event()
        sub = bus.subscribe("", policy=LOG)
        task = asyncio.create_task(writer.run(sub, stop=stop))
        sent = _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=5)
        await until(lambda: _stat(db) == ["5 1"], state=writer.status)
        sent += _publish_mix(bus, {"LEVELONE_EQUITIES"})
        await until(lambda: writer.status()["rows_written"] >= sent, state=writer.status)
        holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        try:
            holder.execute("BEGIN IMMEDIATE")
            sent += _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=1)
            # the quote is in the writer's round, which waits on the lock
            await until(
                lambda: sub.queue.empty() and writer.status()["queue_depth"] == 0,
                state=writer.status,
            )
            stop.set()
            # the stop is queued, and the failure behind it
            await until(lambda: writer.status()["queue_depth"] == 1, state=writer.status)
            writer.keep_failure("induced", {"ticker": "SPY"}, ValueError("induced"), 0.0)
            holder.execute("COMMIT")
        finally:
            holder.close()
        await task
        return sent

    sent = asyncio.run(go())
    status = writer.status()

    assert status["state"] == WRITER_STOPPED and status["unrecorded"] == 0, status
    assert sent == 158 and _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw") == [(sent,)]
    assert _rows(db, "SELECT refused_topic FROM stream_write_failures") == [("induced",)]
    assert _stat(db) == ["5 1"], "every table was analysed again at the stop"


def test_every_message_a_round_has_taken_counts_as_held_until_it_is_written(tmp_path):
    """The mix's 152 equity quotes are queued while another connection holds the write lock.

    The lock is the database's. The writer takes what is queued into its round and waits up to
    timeout_sec on the round's first row. While it waits, the header's held count is every one of
    them, queued or taken, and once the lock is let go every one is written.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=5.0)

    def taking(sub, sent: int) -> bool:
        # every message handed over, a round taking them (it waits on the lock), and none of
        # them between the queue and the round
        return (
            sub.queue.empty()
            and writer.status()["queue_depth"] < sent
            and writer.status()["messages_held"] == sent
        )

    during, sent = _status_while_locked(db, writer, taking)
    assert (during["state"], during["rows_written"]) == (WRITER_RECORDING, 0), (
        "the round was not still waiting"
    )
    assert during["messages_held"] == sent == 152, (
        f"{during['messages_held']} of {sent} taken messages counted as held"
    )
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw")[0][0] == sent


def test_messages_spilled_when_the_database_refuses_a_round_are_not_counted_as_held(tmp_path):
    """The mix's 152 equity quotes are queued while another connection holds the write lock.

    The writer's memory cap is 1 byte (an input, STAND-IN for about 2 GB), so every held message
    goes to the spill file. Read during the pause after the first refusal: the held count is what
    memory holds (none) plus the queue, and every message is written once the lock is let go.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=1.0, hold_cap_bytes=1)

    def admitted(_sub, sent: int) -> bool:  # every message spilled or queued: _admit has finished
        s = writer.status()
        return (
            s["state"] == WRITER_BLOCKED
            and s["spill"] is not None
            and s["spill"]["messages"] + s["queue_depth"] == sent
        )

    during, sent = _status_while_locked(db, writer, admitted)
    assert during["state"] == WRITER_BLOCKED
    assert during["spill"] is not None and during["spill"]["messages"] > 0
    assert (
        during["messages_held"]
        == during["queue_depth"] + during["waiting"]
        == during["queue_depth"]
    ), (
        f"held {during['messages_held']}: {during['spill']['messages']} spilled, "
        f"{during['queue_depth']} queued"
    )
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw")[0][0] == sent


def _old_price_history(writer: CaptureWriter, conn: sqlite3.Connection) -> None:
    """Store Schwab's price history of SPY (_SPY_HISTORY) as received before the keep's time."""
    old = price_history_message("SPY", "1m", _SPY_HISTORY, et_ts("2026-09-28 13:00"))
    writer.insert(*old, conn=conn)


def _rollback_journal(db) -> None:
    """INDUCED CONDITION: the database in SQLite's rollback-journal mode (journal_mode=DELETE).

    There a reader's open transaction lets the writer write its rows but refuses its commit
    (SQLITE_BUSY, "database is locked") until the reader ends: a commit refused after the round
    is stored, as a WAL commit the disk refuses (SQLITE_FULL, SQLITE_IOERR) is.
    """
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)


def _reading(db) -> sqlite3.Connection:
    """Open a reader's transaction on `db` and return its connection (COMMIT ends it)."""
    reader = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM sqlite_master").fetchall()
    return reader


def test_a_keep_part_refused_after_a_commit_counts_none_of_the_committed_as_held(tmp_path):
    """A keep part refused after a commit counts none of the committed as held.

    INDUCED CONDITIONS: one price history received a week earlier (_old_price_history), the
    database in rollback-journal mode (_rollback_journal), a trigger that makes the keep's DELETE
    take about two seconds, the keep asked, and the mix's first ten equity quotes held in memory
    while another connection holds the write lock. Once the lock is let go the ten are committed;
    while the keep's part after them runs, a reader's transaction opens, so SQLite refuses the
    part's commit: in the pause that follows, held is the queue alone, nothing waits and nothing
    spills.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=1.0)
    with closing(sqlite3.connect(db)) as conn, conn:
        _old_price_history(writer, conn)
        conn.execute(
            "CREATE TRIGGER keep_slow BEFORE DELETE ON stream_pricehistory_raw BEGIN "
            "SELECT COUNT(*) FROM (WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n "
            "WHERE x < 10000000) SELECT x FROM n); END"
        )
    _rollback_journal(db)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    readers: list[sqlite3.Connection] = []
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    assert _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=10) == 10

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=stop))
        await until(lambda: writer.status()["waiting"] == 10)
        writer.prune(et_ts(_FIVE_SESSIONS))
        holder.execute("COMMIT")
        await until(lambda: writer.status()["rows_written"] == 10)
        readers.append(_reading(db))  # while the keep's part runs

        def keep_refused() -> bool:
            s = writer.status()
            return (
                s["state"] == WRITER_BLOCKED
                and s["rows_written"] == 10
                and s["error"] == "OperationalError: database is locked"
            )

        await until(keep_refused)
        during = writer.status()
        stop.set()
        await task
        return during

    try:
        during = asyncio.run(go())
    finally:
        holder.close()
        for reader in readers:
            reader.close()
    assert _rows(db, "SELECT COUNT(*) FROM stream_pricehistory_raw")[0][0] == 1, (
        "the refused part stayed"
    )
    assert (during["messages_held"], during["waiting"], during["spill"]) == (
        during["queue_depth"],
        0,
        None,
    ), f"held {during['messages_held']} after the ten were committed"


def test_a_keep_part_the_database_refuses_as_it_runs_waits_and_removes_its_rows_after(tmp_path):
    """INDUCED CONDITIONS: one price history received a week earlier (_old_price_history).

    The keep is asked while another connection holds the write lock, so its part's DELETE is
    refused as it runs (database is locked): the database's refusal, not the part's own. The
    writer waits as it does for any refused write and keeps nothing as a failure; once the lock
    is let go, the keep removes the old row.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.1)
    with closing(sqlite3.connect(db)) as conn, conn:
        _old_price_history(writer, conn)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=stop))
        await until(lambda: writer.status()["state"] == WRITER_RECORDING, state=writer.status)
        holder.execute("BEGIN IMMEDIATE")
        writer.prune(et_ts(_FIVE_SESSIONS))
        await until(lambda: writer.status()["state"] == WRITER_BLOCKED, state=writer.status)
        during = writer.status()
        holder.execute("COMMIT")
        await until(
            lambda: (
                _rows(db, "SELECT COUNT(*) FROM stream_pricehistory_raw")[0][0] == 0
                and writer.status()["state"] == WRITER_RECORDING
            ),
            state=writer.status,
        )
        after = writer.status()
        stop.set()
        await task
        return during, after

    try:
        during, after = asyncio.run(go())
    finally:
        holder.close()
    assert during["error"] == "OperationalError: database is locked"
    assert (after["state"], after["failures"]) == (WRITER_RECORDING, 0)


def test_a_keep_part_that_fails_for_its_own_reason_is_kept_as_sent_and_the_writer_goes_on(
    tmp_path,
):
    """INDUCED CONDITIONS: a keep part SQLite rejects, with old rows in two of the keep's tables.

    One price history and one feed status received a week before the keep's time; a trigger
    that aborts any DELETE from stream_pricehistory_raw (SQLITE_CONSTRAINT: the statement's own
    failure, not the database refusing writes). The keep asked, then the mix's first ten equity
    quotes: the part is kept as sent in stream_write_failures with its error, the keep goes on to
    the next table (the old feed status is removed), the ten are written and the writer is never
    blocked.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.05, retry_sec=1.0)
    before = et_ts(_FIVE_SESSIONS)
    with closing(sqlite3.connect(db)) as conn, conn:
        _old_price_history(writer, conn)
        writer.insert(
            "feedstatus.LEVELONE_EQUITIES",
            {
                "checked_ts": et_ts("2026-09-28 13:00"),
                "feed_service": "LEVELONE_EQUITIES",
                "schwab_socket_open": True,
                "symbols_held": 1,
            },
            conn=conn,
        )
        conn.execute(
            "CREATE TRIGGER keep_rejected BEFORE DELETE ON stream_pricehistory_raw "
            "BEGIN SELECT RAISE(ABORT, 'a keep part SQLite rejects'); END"
        )
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    states: list[str] = []

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=stop))
        writer.prune(before)
        await until(lambda: _rows(db, "SELECT COUNT(*) FROM stream_feed_status")[0][0] == 0)
        assert _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=10) == 10

        def written() -> bool:
            states.append(writer.status()["state"])
            return writer.status()["rows_written"] == 10

        await until(written)
        stop.set()
        await task

    asyncio.run(go())
    assert _rows(db, "SELECT COUNT(*) FROM stream_pricehistory_raw")[0][0] == 1
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw")[0][0] == 10
    ((topic, sent, error),) = _rows(
        db, "SELECT refused_topic, refused_message, write_error FROM stream_write_failures"
    )
    assert (topic, json.loads(sent), error) == (
        "keep.stream_pricehistory_raw",
        {"table": "stream_pricehistory_raw", "column": "ts_recv", "before": before},
        "IntegrityError: a keep part SQLite rejects",
    )
    after = writer.status()
    assert (after["failures"], after["last_failure"]) == (1, f"{topic}: {error}")
    assert WRITER_BLOCKED not in states, "the writer was blocked by one statement's own failure"


class _UnreadableQuote(dict):
    """STAND-IN for a defect: a captured equity quote whose fields cannot be read as items.

    So the writer can neither size it for memory nor write it to a spill record (RuntimeError).
    """

    def items(self):
        raise RuntimeError("a message the writer cannot read")


class _Unprintable:
    """STAND-IN for a defect: a value no spill record can write (its repr raises RuntimeError)."""

    def __repr__(self):
        raise RuntimeError("a value no spill record can write")


def _dies_holding(db, cap: int, eleventh: dict, *, stop: bool) -> WriterStatus:
    """Return the writer's status once it has died holding the mix's first ten equity quotes.

    It then holds the eleventh's message `eleventh`, the write lock held throughout; with `stop`,
    the stop is asked once all eleven are held in memory.
    """
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.1, hold_cap_bytes=cap)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    assert _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=10) == 10
    bus.publish(f"quote.{eleventh['key']}", eleventh)

    async def go():
        ended = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=ended))
        if stop:
            await until(lambda: writer.status()["waiting"] == 11)
            ended.set()
        await until(lambda: writer.status()["state"] == WRITER_DEAD)
        ended.set()
        await task

    try:
        asyncio.run(go())
    finally:
        holder.close()
    return writer.status()


def _eleventh():
    """Return the mix's eleventh equity quote as Feed makes it a bus message (bus_message)."""
    m = [m for m in _MIX["messages"] if m["service"] == "LEVELONE_EQUITIES"][10]
    key = m["content"]["key"]
    return connection.bus_message(m["service"], key, m["content"], m["timestamp"], m["ts_recv"])[1]


def test_a_writer_that_dies_while_spilling_counts_as_not_recorded_only_what_was_not_yet_held(
    tmp_path,
):
    """A writer that dies while spilling counts as not recorded only what was not yet held.

    INDUCED CONDITIONS: a 1-byte memory cap (an input, STAND-IN for about 2 GB), so the first ten
    go to the spill file, and the eleventh an _UnreadableQuote: the writer dies holding it. Not
    recorded is the eleventh alone; the ten are in the spill file, listed as left on disk; none is
    lost.
    """
    s = _dies_holding(tmp_path / "stream_capture.db", 1, _UnreadableQuote(_eleventh()), stop=False)
    assert s["error"] == "RuntimeError: a message the writer cannot read"
    assert (s["unrecorded"], s["lost"], [k["messages"] for k in s["left_on_disk"]]) == (1, 0, [10])


def test_a_writer_that_dies_while_holding_in_memory_counts_all_it_held_as_not_recorded(tmp_path):
    """A writer that dies while holding in memory counts all it held as not recorded.

    INDUCED CONDITIONS: a 10 MB memory cap, so the first ten are held in memory, and the eleventh
    an _UnreadableQuote: the writer dies holding it. Not recorded is all eleven; nothing is on
    disk or lost.
    """
    s = _dies_holding(
        tmp_path / "stream_capture.db", 10_000_000, _UnreadableQuote(_eleventh()), stop=False
    )
    assert s["error"] == "RuntimeError: a message the writer cannot read"
    assert (s["unrecorded"], s["lost"], s["left_on_disk"]) == (11, 0, [])


def test_a_writer_that_dies_holding_a_batch_whose_commit_was_refused_counts_all_of_it(tmp_path):
    """A writer that dies holding a batch whose commit was refused counts all of it.

    INDUCED CONDITIONS: the database in rollback-journal mode (_rollback_journal) with a reader's
    transaction open, a batch of eleven rows (an input), the mix's first ten equity quotes and an
    _UnreadableQuote eleventh, and a 10 MB memory cap. All eleven are written into the batch and
    its commit is refused; the rollback leaves none of them stored, and the writer dies holding
    the eleventh in memory. Not recorded is all eleven; nothing is on disk or lost.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(
        db,
        batch_rows=11,
        batch_sec=60.0,
        timeout_sec=0.05,
        retry_sec=0.1,
        hold_cap_bytes=10_000_000,
    )
    _rollback_journal(db)
    reader = _reading(db)
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    assert _publish_mix(bus, {"LEVELONE_EQUITIES"}, limit=10) == 10
    bus.publish(f"quote.{_eleventh()['key']}", _UnreadableQuote(_eleventh()))

    async def go():
        ended = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=ended))
        await until(lambda: writer.status()["state"] == WRITER_DEAD)
        ended.set()
        await task

    try:
        asyncio.run(go())
    finally:
        reader.close()
    s = writer.status()
    assert s["error"] == "RuntimeError: a message the writer cannot read"
    assert (s["unrecorded"], s["lost"], s["left_on_disk"]) == (11, 0, [])
    assert _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw")[0][0] == 0


def test_a_refused_commit_holds_every_message_counted_once_and_writes_each_once_after(tmp_path):
    """A refused commit holds every message, counted once, and writes each once after.

    INDUCED CONDITIONS: the database in rollback-journal mode (_rollback_journal) with a reader's
    transaction open, a batch of 152 rows (an input), the mix's 152 equity quotes, and a memory
    cap of 50 KB (an input, STAND-IN for about 2 GB), so some are held in memory and the rest
    spill. The batch is written and its commit refused. Read over and over from another thread
    while the writer holds them, with Python switching threads every microsecond, no message is
    ever counted both held and spilled; once all are held, held is what memory holds and memory
    and the spill file hold each one once. Once the reader ends, every quote is written once, in
    arrival order, and nothing is held.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(
        db, batch_rows=152, batch_sec=60.0, timeout_sec=0.05, retry_sec=0.1, hold_cap_bytes=50_000
    )
    _rollback_journal(db)
    reader = _reading(db)
    bus = MessageBus()
    sub = bus.subscribe("", policy=LOG)
    sent = _publish_mix(bus, {"LEVELONE_EQUITIES"})
    samples: list[WriterStatus] = []
    sampling = threading.Event()

    def sample() -> None:
        while not sampling.is_set():
            samples.append(writer.status())

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(sub, stop=stop))

        def all_held() -> bool:
            s = writer.status()
            return s["spill"] is not None and s["spill"]["messages"] + s["waiting"] == sent

        await until(all_held)
        sampling.set()
        during = writer.status()
        reader.execute("COMMIT")
        await until(
            lambda: writer.status()["rows_written"] == sent and writer.status()["spill"] is None
        )
        after = writer.status()
        stop.set()
        await task
        return during, after

    switch = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        during, after = asyncio.run(go())
    finally:
        sampling.set()
        sampler.join()
        sys.setswitchinterval(switch)
        reader.close()
    twice = [
        s
        for s in samples
        if s["spill"] is not None and s["messages_held"] + s["spill"]["messages"] + s["lost"] > sent
    ]
    assert not twice, f"{len(twice)} of {len(samples)} reads counted a message held and spilled"
    assert during["state"] == WRITER_BLOCKED
    assert during["error"] == "OperationalError: database is locked"
    assert (during["rows_written"], during["messages_held"], during["lost"]) == (
        0,
        during["waiting"],
        0,
    )
    assert during["waiting"] > 0
    assert during["spill"] is not None and during["spill"]["messages"] > 0
    assert (after["state"], after["messages_held"], after["failures"], after["lost"]) == (
        WRITER_RECORDING,
        0,
        0,
        0,
    )
    stored = [
        json.loads(content)
        for (content,) in _rows(db, "SELECT content FROM stream_quotes_raw ORDER BY rowid")
    ]
    assert stored == [
        m["content"] for m in _MIX["messages"] if m["service"] == "LEVELONE_EQUITIES"
    ], "not every quote once, in arrival order"


def test_a_writer_that_dies_leaving_memory_on_disk_at_a_stop_counts_only_what_was_not_yet_written(
    tmp_path,
):
    """A writer that dies leaving memory on disk at a stop counts only what was not yet written.

    INDUCED CONDITIONS: a 10 MB memory cap, so all eleven are held in memory, the eleventh
    carrying an _Unprintable value; the stop is asked, and the writer dies writing the eleventh
    to the stop's file. Not recorded is the eleventh alone, none is lost, and the next writer
    writes the ten from that file into the database.
    """
    db = tmp_path / "stream_capture.db"
    s = _dies_holding(db, 10_000_000, {**_eleventh(), "unprintable": _Unprintable()}, stop=True)
    assert s["error"] == "RuntimeError: a value no spill record can write"
    assert (s["unrecorded"], s["lost"], [k["messages"] for k in s["left_on_disk"]]) == (1, 0, [10])
    writer = CaptureWriter(db)

    async def go():
        ended = asyncio.Event()
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=ended))
        await until(lambda: _rows(db, "SELECT COUNT(*) FROM stream_quotes_raw")[0][0] == 10)
        ended.set()
        await task

    asyncio.run(go())


def test_nothing_is_removed_while_the_options_trade_or_the_market_is_unknown(tmp_path):
    """No row is removed while the options trade or the market is unknown (never on a guess).

    2026-10-07 12:00 ET, the options open; and 2027-10-12, a date Schwab's held answers do not
    reach.
    """
    untouched = (
        "quotes:2 options:2 feed:2 checkpoints:2 watchlist:2 archive:0 newest-watchlist:09-30 12:00"
    )
    assert _kept_at(tmp_path / "open", "2026-10-07 12:00", 1.5) == untouched
    assert _kept_at(tmp_path / "unknown", "2027-10-12 17:00", 1.5) == untouched


def test_nothing_is_removed_with_fewer_sessions_held_than_the_keep_keeps_and_it_says_so(
    tmp_path, caplog
):
    """2026-10-02 after the last option close: Schwab's held answers begin 2026-09-30.

    Three sessions are held before it, fewer than the keep keeps, so no row is removed (never on
    a guess) and the daemon's log says why, once for that close.
    """
    untouched = (
        "quotes:2 options:2 feed:2 checkpoints:2 watchlist:2 archive:0 newest-watchlist:09-30 12:00"
    )
    assert _kept_at(tmp_path, "2026-10-02 17:00", 1.5) == untouched
    said = [r for r in caplog.records if "keep: fewer than" in r.getMessage()]
    assert len(said) == 1, said
    assert said[0].getMessage() == (
        f"keep: fewer than {capture.SESSIONS_KEPT} sessions held from Schwab's /markets; "
        "nothing removed"
    )


def test_rows_older_than_the_sessions_move_into_the_archive_exactly_every_book_whole(tmp_path):
    """The keep moves what Schwab cannot send again into stream_archive, row for row.

    The operator's setting (docs/decisions.md): every book of the day is kept, the 2026-11-15
    windows ended. The mix (every message as Schwab sent it, received 2026-10-05 15:00 ET),
    recorded three times: INDUCED CONDITIONS: on 2026-09-30 at its own time of day (15:00 ET,
    midday, which the windows dropped) and 40 minutes later (15:40 ET), and on 2026-09-29, whose
    session is not held (Schwab answered 400, more than 7 days back). After the keep, every quote,
    option quote, bar, news row and book is in the archive exactly as it was stored, the midday
    books too; none is left in its table.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    conn = sqlite3.connect(db)
    for shift in (-86_400.0, 0.0, 2400.0):
        for m in _MIX["messages"]:
            key = m["content"]["key"]
            at = m["ts_recv"] - 5 * 86_400 + shift
            kind, msg = connection.bus_message(m["service"], key, m["content"], m["timestamp"], at)
            writer.insert(f"{kind}.{key}", msg, conn=conn)
        # INDUCED: a futures quote and bar (tests/test_futures_stream_v1.py), which the mix of
        # 2026-10-05 has none of: the futures were first asked for on 2026-12-25
        at = _MIX["messages"][0]["ts_recv"] - 5 * 86_400 + shift
        for service, item in (("LEVELONE_FUTURES", FUTURES_QUOTE), ("CHART_FUTURES", FUTURES_BAR)):
            kind, msg = connection.bus_message(service, item["key"], item, FUTURES_FRAME_MS, at)
            writer.insert(f"{kind}.{item['key']}", msg, conn=conn)
    conn.commit()
    before = {t: conn.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in ARCHIVED}
    futures = ("stream_futures_quotes_raw", "stream_futures_bars_raw")
    assert all(len(before[t]) == 3 for t in futures), "each futures table holds rows to move"
    conn.close()

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))
        writer.prune(et_ts(_FIVE_SESSIONS))
        await until(
            lambda: all(_rows(db, f"SELECT COUNT(*) FROM {t}")[0][0] == 0 for t in ARCHIVED)
        )
        stop.set()
        await task

    asyncio.run(go())
    with closing(sqlite3.connect(db)) as read, read:
        blocks = (
            "SELECT archive_block FROM stream_archive WHERE archived_table = ? "
            "ORDER BY first_ts_recv, rowid"
        )
        archived = {
            t: unarchived(block for (block,) in read.execute(blocks, (t,))) for t in ARCHIVED
        }
    day, close_window = et_ts("2026-09-30 00:00"), et_ts("2026-09-30 15:30")
    assert archived["stream_book_raw"] == before["stream_book_raw"]
    midday = [r for r in archived["stream_book_raw"] if day <= r[0] < close_window]
    assert midday, "09-30's midday books, which the windows dropped, are kept"
    assert {t: archived[t] for t in ARCHIVED if t != "stream_book_raw"} == {
        t: before[t] for t in ARCHIVED if t != "stream_book_raw"
    }
