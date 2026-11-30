"""The spine's contracts.

The current record before delivery, LATEST readers, and the writer's refusal of the console's
database.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import db_authority
from stream_spine import (
    LATEST,
    LOG,
    CaptureWriter,
    MessageBus,
    bar_msg,
    book_msg,
    quote_msg,
    verbatim_msg,
)


def test_current_record_set_before_readers_and_a_late_reader_starts_with_it():
    async def go():
        bus = MessageBus()
        sub = bus.subscribe("quote.", policy=LOG)
        bus.publish(
            "quote.SPY",
            quote_msg(
                symbol="SPY",
                src="schwab_l1",
                ts_recv=1.0,
                native={"key": "SPY", "LAST_PRICE": 747.63},
                schwab_ts=1000,
            ),
        )
        # by the time the message is readable, it is the topic's current record
        topic, msg = await sub.get()
        assert topic == "quote.SPY" and msg["native"]["LAST_PRICE"] == 747.63
        assert bus.current["quote.SPY#schwab_l1"][1]["native"]["LAST_PRICE"] == 747.63
        # a reader that subscribes after starts with the current record, without any poll
        late = bus.subscribe("quote.", policy=LATEST)
        topic, record = await asyncio.wait_for(late.get(), timeout=1.0)
        assert topic == "quote.SPY" and record["native"]["LAST_PRICE"] == 747.63

    asyncio.run(go())


def test_latest_reader_gets_one_newest_record_per_topic():
    """Three bids of one symbol, none bringing a trade: a live reader takes the newest alone.

    A message that brings a trade is its own item (tests/test_quote_in_force_v1.py).
    """

    async def go():
        bus = MessageBus()
        sub = bus.subscribe("quote.", policy=LATEST)
        for n, px in enumerate((1.0, 2.0, 3.0)):
            bus.publish(
                "quote.SPY",
                quote_msg(
                    symbol="SPY",
                    src="schwab_l1",
                    ts_recv=1.0 + n,
                    native={"key": "SPY", "BID_PRICE": px},
                    schwab_ts=1000 + n,
                ),
            )
        topic, record = await sub.get()
        assert record["native"]["BID_PRICE"] == 3.0, "LATEST must deliver the NEWEST quote"
        assert not sub.changed, "one topic, one record -- not three"

    asyncio.run(go())


_FX = Path(__file__).resolve().parent / "fixtures"


def _own_items() -> list[tuple[str, dict]]:
    """Return Schwab's messages that are each their own item, as the daemon publishes them.

    In order: Schwab's two /quotes answers for SPY's 2026-11-20 contracts, 300 then the other 142
    (fixtures/real_spy_2026_11_20_chain_and_quotes.json), each contract's `quote` as sent
    (feed.chain_sweep.ChainSweep.take_quotes); the two NEWS_HEADLINE items Schwab sent for $SPX in
    one frame on 2026-11-20 (fixtures/real_schwab_news_one_frame_spx_2026_11_20.json); two
    consecutive 1-minute bars of SPY as the daemon recorded them
    (fixtures/real_daemon_bars_spy_tsla_2026_10_01_02.json). STAND-IN: each answer's receive time.
    """
    quotes = json.loads(
        (_FX / "real_spy_2026_11_20_chain_and_quotes.json").read_text(encoding="utf-8")
    )["quotes"]
    news = json.loads(
        (_FX / "real_schwab_news_one_frame_spx_2026_11_20.json").read_text(encoding="utf-8")
    )
    bars = [
        r
        for r in json.loads(
            (_FX / "real_daemon_bars_spy_tsla_2026_10_01_02.json").read_text(encoding="utf-8")
        )["rows"]
        if r["symbol"] == "SPY"
    ][:2]
    return [
        *(
            (
                "optquotes",
                {
                    "src": "schwab_quotes",
                    "ts_recv": 100.0 + n,
                    "answer": {s: e["quote"] for s, e in q["reply"].items()},
                },
            )
            for n, q in enumerate(quotes)
        ),
        *(
            (
                "news.$SPX",
                verbatim_msg(
                    symbol="$SPX",
                    content=m["content"],
                    src="schwab_news",
                    ts_recv=news["ts_recv"],
                    schwab_ts=m["schwab_ts"],
                ),
            )
            for m in news["messages"]
        ),
        *(("bar1m.SPY", r) for r in bars),
    ]


def test_a_latest_reader_takes_every_message_that_is_its_own_item_once_and_in_order():
    """A message that is no newer version of one thing replaces nothing on its way to a reader.

    A /quotes answer carries its own contracts, a news item its own story, a bar its own minute.
    Each one reaches a LATEST reader, once, in the order published (a topic that has versions
    still hands over its newest record alone: the test above); the record's reader (LOG) takes
    each as before. A reader that subscribes later starts with each topic's newest alone, as it
    did.

    INDUCED: the reader takes nothing while they are published. On 2026-11-20, 5,422 of Schwab's
    78,791 /quotes answers were received within 5 ms of the one before, and 441 of 1,824 news
    items in the same frame as the same symbol's item before.
    """
    items = _own_items()
    assert [t for t, _m in items] == ["optquotes"] * 2 + ["news.$SPX"] * 2 + ["bar1m.SPY"] * 2
    assert not set(items[0][1]["answer"]) & set(items[1][1]["answer"]), "different contracts"
    assert items[2][1]["content"]["2"] != items[3][1]["content"]["2"], "two stories"
    assert items[4][1]["bar_start_ms"] + 60000 == items[5][1]["bar_start_ms"], "two minutes"

    async def go():
        bus = MessageBus()
        latest, log = bus.subscribe("", policy=LATEST), bus.subscribe("", policy=LOG)
        for topic, msg in items:
            bus.publish(topic, msg)
        # as the console's reader takes them (order_flow.streaming._bus_loop): one, then the rest
        taken = [await latest.get(), *latest.taken(100)]
        logged = [log.queue.get_nowait() for _ in range(log.queue.qsize())]
        left = dict(latest.changed)
        late = bus.subscribe("", policy=LATEST)
        return taken, left, logged, [await late.get(), *late.taken(100)]

    taken, left, logged, late = asyncio.run(go())
    assert [t for t, _r in taken] == [t for t, _m in items]
    assert all(got is sent for (_t, got), (_topic, sent) in zip(taken, items, strict=True))
    assert not left, "each taken once"
    assert logged == items, "the record takes every message"
    assert late == [items[1], items[3], items[5]], "a later reader starts with the newest of each"


def test_writer_batches_into_stream_capture_db(tmp_path):
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=2, batch_sec=10.0)
    w._write_alone(
        (
            "quote.SPY",
            quote_msg(symbol="SPY", src="t", ts_recv=1.0, native={"key": "SPY", "LAST_PRICE": 1.5}),
        )
    )
    w._write_alone(
        (
            "bar1m.SPY",
            bar_msg(
                symbol="SPY",
                bar_start_ms=0,
                open=1,
                high=2,
                low=0.5,
                close=1.5,
                volume=999,
                src="t",
                ts_recv=2.0,
            ),
        )
    )
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT COUNT(*) FROM stream_quotes_raw").fetchone()[0] == 1
        assert con.execute("SELECT COUNT(*) FROM stream_bars_raw").fetchone()[0] == 1
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_quote_native_content_stored_with_field_fidelity(tmp_path):
    """Schwab's item is stored whole, every field it sent.

    BID_TIME_MILLIS and REGULAR_MARKET_CHANGE_PERCENT among them: `native` round-trips through
    native_json unchanged.
    """
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    native = {
        "key": "SPY",
        "BID_PRICE": 1.0,
        "BID_TIME_MILLIS": 123,
        "REGULAR_MARKET_CHANGE_PERCENT": 0.42,
    }
    w._write_alone(
        ("quote.SPY", quote_msg(symbol="SPY", src="schwab_l1", ts_recv=1.0, native=native))
    )
    with closing(sqlite3.connect(db)) as con:
        row = con.execute("SELECT native_json FROM stream_quotes_raw").fetchone()
    assert json.loads(row[0]) == native


def test_quote_without_native_stores_null_not_a_fabricated_value(tmp_path):
    """Quote producers that pass no native dict (tests) — must stay NULL.

    Never an empty-dict placeholder that would misrepresent 'no data' as 'measured empty'.
    """
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    w._write_alone(("quote.SPY", quote_msg(symbol="SPY", src="t", ts_recv=1.0)))
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT native_json FROM stream_quotes_raw").fetchone()[0] is None


def test_book_content_stored_verbatim_never_flattened(tmp_path):
    """Schwab's SPY NASDAQ_BOOK message as the capture daemon stored it.

    From tests/fixtures/real_spy_nyse_nasdaq_books.json.
    """
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    sent = json.loads(
        (Path(__file__).parent / "fixtures" / "real_spy_nyse_nasdaq_books.json").read_text(
            encoding="utf-8"
        )
    )["books"]["NASDAQ_BOOK"]
    content = sent["content"]
    w._write_alone(
        (
            "book.SPY",
            book_msg(
                symbol="SPY",
                service="NASDAQ_BOOK",
                content=content,
                src="schwab_book",
                ts_recv=sent["ts_recv"],
            ),
        )
    )
    with closing(sqlite3.connect(db)) as con:
        row = con.execute("SELECT symbol, service, native_json FROM stream_book_raw").fetchone()
        columns = {r[1] for r in con.execute("PRAGMA table_info(stream_book_raw)")}
    assert row[0] == "SPY" and row[1] == "NASDAQ_BOOK" and "src" not in columns
    assert json.loads(row[2]) == content


def test_book_msg_with_no_content_is_not_inserted(tmp_path):
    """A book message with no content writes no row.

    The order-flow state would then hold such a row as a valid empty book snapshot.
    """
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    w._write_alone(
        (
            "book.SPY",
            {
                "ts_recv": 1.0,
                "symbol": "SPY",
                "service": "NASDAQ_BOOK",
                "content": None,
                "src": "t",
            },
        )
    )
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT COUNT(*) FROM stream_book_raw").fetchone()[0] == 0


#: Schwab's LEVELONE_OPTIONS and OPTIONS_BOOK messages for one TSLA contract, as the capture daemon
#: stored them (tests/fixtures/real_options_stream_history_samples.json): the first of each
_CAPTURED = json.loads(
    (Path(__file__).parent / "fixtures" / "real_options_stream_history_samples.json").read_text(
        encoding="utf-8"
    )
)["contracts"][0]
_OPTION_QUOTE = next(e for e in _CAPTURED["events"] if e["kind"] == "l1")
_OPTION_BOOK = next(e for e in _CAPTURED["events"] if e["kind"] == "book")


def test_options_quote_content_stored_verbatim_never_flattened(tmp_path):
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    contract = _CAPTURED["symbol"]
    w._write_alone(
        (
            f"optquote.{contract}",
            verbatim_msg(
                symbol=contract,
                content=_OPTION_QUOTE["content"],
                src=_OPTION_QUOTE["source"],
                ts_recv=_OPTION_QUOTE["ts_recv"],
            ),
        )
    )
    with closing(sqlite3.connect(db)) as con:
        row = con.execute("SELECT symbol, native_json FROM stream_options_quotes_raw").fetchone()
        columns = {r[1] for r in con.execute("PRAGMA table_info(stream_options_quotes_raw)")}
    assert row[0] == contract and "src" not in columns
    assert json.loads(row[1]) == _OPTION_QUOTE["content"]


def test_options_quote_with_no_content_is_not_inserted(tmp_path):
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    w._write_alone(("optquote.SPY", {"ts_recv": 1.0, "symbol": "SPY", "content": None, "src": "t"}))
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT COUNT(*) FROM stream_options_quotes_raw").fetchone()[0] == 0


def test_options_book_reuses_the_generic_book_table_by_service(tmp_path):
    """OPTIONS_BOOK needs no new table — stream_book_raw is already service-discriminated.

    NASDAQ_BOOK/NYSE_BOOK/OPTIONS_BOOK all coexist by `service` value.
    """
    db = tmp_path / "stream_capture.db"
    w = CaptureWriter(db, batch_rows=1, batch_sec=10.0)
    contract = _CAPTURED["symbol"]
    w._write_alone(
        (
            f"book.{contract}",
            book_msg(
                symbol=contract,
                service="OPTIONS_BOOK",
                content=_OPTION_BOOK["content"],
                src=_OPTION_BOOK["source"],
                ts_recv=_OPTION_BOOK["ts_recv"],
            ),
        )
    )
    with closing(sqlite3.connect(db)) as con:
        row = con.execute("SELECT symbol, service, native_json FROM stream_book_raw").fetchone()
    assert (row[0], row[1]) == (contract, "OPTIONS_BOOK")
    assert json.loads(row[2]) == _OPTION_BOOK["content"]


def test_writer_drains_full_queue_on_stop(tmp_path):
    """A stop writes every row still buffered before the writer returns."""

    async def go():
        bus = MessageBus()
        sub = bus.subscribe("", policy=LOG)
        w = CaptureWriter(tmp_path / "s.db", batch_rows=10_000, batch_sec=60.0)
        for i in range(50):
            bus.publish("quote.SPY", quote_msg(symbol="SPY", src="t", ts_recv=1.0 + i))
        stop = asyncio.Event()
        stop.set()  # stop BEFORE the writer ever runs
        await w.run(sub, stop=stop)
        with closing(sqlite3.connect(tmp_path / "s.db")) as con:
            n = con.execute("SELECT COUNT(*) FROM stream_quotes_raw").fetchone()[0]
        assert n == 50, f"drain lost rows: {n}/50"
        assert w.status()["failures"] == 0

    asyncio.run(go())


def test_insert_failure_is_kept_as_sent_never_kills_writer(tmp_path):
    async def go():
        bus = MessageBus()
        sub = bus.subscribe("", policy=LOG)
        w = CaptureWriter(tmp_path / "s.db", batch_rows=10_000, batch_sec=60.0)
        # STAND-IN: a message the writer cannot store (a value JSON cannot write) -> insert raises
        bad = {"symbol": "SPY", "native": object()}
        bus.publish("quote.SPY", bad)
        bus.publish("quote.SPY", quote_msg(symbol="SPY", src="t", ts_recv=1.0))
        stop = asyncio.Event()
        stop.set()
        await w.run(sub, stop=stop)
        assert (w.status()["failures"], w.status()["state"]) == (1, "stopped")
        with closing(sqlite3.connect(tmp_path / "s.db")) as con:
            assert con.execute("SELECT COUNT(*) FROM stream_quotes_raw").fetchone()[0] == 1
            assert con.execute("SELECT topic, msg_json FROM stream_write_failures").fetchall() == [
                (
                    "quote.SPY",
                    json.dumps(bad, default=repr),
                )  # as sent: each value JSON can't, its repr
            ]

    asyncio.run(go())


def test_writer_init_closes_conn_if_schema_setup_fails(tmp_path):
    """A schema setup that fails after the connect closes the SQLite connection it opened.

    No connection is left for the collector, which Python 3.13 reports ("unclosed database"). The
    writer runs in a Python of its own, so no other code's connection can be counted. INDUCED
    CONDITION: the database file holds bytes that are not a database, so SQLite connects and the
    first statement fails.
    """
    db = tmp_path / "s.db"
    db.write_bytes(b"not a database, " * 64)
    code = (
        "import gc, sqlite3, sys\n"
        "from stream_spine import CaptureWriter\n"
        "try:\n    CaptureWriter(sys.argv[1])\n"
        "except sqlite3.DatabaseError as e:\n    print('refused:', e)\n"
        "gc.collect()\n"
    )
    done = subprocess.run(
        [sys.executable, "-W", "always::ResourceWarning", "-c", code, str(db)],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.stdout.strip() == "refused: file is not a database", (done.stdout, done.stderr)
    assert "unclosed database" not in done.stderr, done.stderr


# ─────────────────────────────────────────────────────────────────────────────
# One database path (db_authority.resolve_stream_db_path): the runtime root's data/ed.db.
# No setting but the runtime root (ED_RUNTIME_ROOT, runtime_layout) moves it, and
# STREAM_CAPTURE_DB_PATH does not; explicit paths exist only on direct test and recovery APIs.
# ─────────────────────────────────────────────────────────────────────────────


def test_db_path_a_resolves_the_canonical_default():
    assert db_authority.resolve_stream_db_path() == db_authority.canonical_db_path()


def _in_own_python(code: str, **env: str) -> subprocess.CompletedProcess:
    """`code` run in a Python of its own from the repository.

    With `env` added to this process's environment (the test runtime root tests/conftest.py sets
    included).
    """
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_db_path_b_ambient_override_cannot_move_production(tmp_path):
    """A process started with STREAM_CAPTURE_DB_PATH set still resolves the canonical path."""
    done = _in_own_python(
        "import db_authority as da\n"
        "print(da.resolve_stream_db_path() == da.canonical_db_path(),"
        " da.resolve_stream_db_path())\n",
        STREAM_CAPTURE_DB_PATH=str(tmp_path / "override.db"),
    )
    assert done.returncode == 0, done.stderr
    same, path = done.stdout.split(maxsplit=1)
    assert same == "True" and "override.db" not in path, done.stdout


def test_db_path_c_reader_test_default_is_explicit(tmp_path):
    target = tmp_path / "reader-test.db"
    assert db_authority.resolve_stream_db_path(target) == target.resolve()


def test_db_path_d_capture_writer_default_is_its_runtime_roots_stream_database(tmp_path):
    """A writer given no path writes the stream database of its process's runtime root.

    The runtime root its process was started with (ED_RUNTIME_ROOT, runtime_layout).
    """
    root = tmp_path / "runtime"
    done = _in_own_python(
        "from stream_spine import CaptureWriter\nprint(CaptureWriter().db_path)\n",
        ED_RUNTIME_ROOT=str(root),
    )
    assert done.returncode == 0, done.stderr
    assert Path(done.stdout.strip()) == (root / "data" / "ed.db").resolve(), done.stdout


def test_db_path_e_explicit_test_path_still_bypasses_the_resolver(tmp_path):
    explicit = tmp_path / "explicit.db"
    w = CaptureWriter(explicit)
    assert w.db_path == explicit.resolve()


def test_production_stream_daemon_exposes_no_database_path_switch(tmp_path):
    """The daemon started with a database path refuses it and exits 2 before it starts.

    No log, no owner lock, no connection.
    """
    done = _in_own_python(
        "import sys\n"
        "from app.market_data.schwab.streaming import capture\n"
        f"sys.argv = ['capture.py', '--db', {str(tmp_path / 'fork.db')!r}]\n"
        "sys.exit(capture.main())\n"
    )
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert "takes no arguments" in done.stderr, done.stderr
    assert not (tmp_path / "fork.db").exists()
