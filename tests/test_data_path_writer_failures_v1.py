"""docs/DATA_FLOW.md §2 D4: the one writer records every message Schwab sends.

A message the writer cannot store is kept as sent, a database that refuses writes holds the
writer instead of ending it, and the writer's state reaches the heartbeat the console and the
browser read.

Real data: captured LEVELONE_OPTIONS quotes
(tests/fixtures/real_options_stream_history_samples.json) and a captured TSLA LEVELONE_EQUITIES item
(tests/fixtures/real_equity_book.json, "quote") through the daemon's own handler
(connection._publisher) and bus; the captured SPY 2026-11-20 chain and quotes
(tests/fixtures/real_spy_2026_11_20_chain_and_quotes.json) through the real ChainSweep.
STAND-INS: the local host for Schwab's (tests/schwab_rest_standin.py), serving a chain envelope
rebuilt from the captured contracts. Each induced failure is named in its test.
"""

from __future__ import annotations

import asyncio
import errno
import io
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import tracemalloc
import weakref
from collections.abc import Buffer
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import live_market_plane as lmp
import server
import stream_spine
import time_et
from app.market_data.schwab.streaming import capture
from app.market_data.schwab.streaming.live_ui import LiveUiServer
from app.market_data.schwab.streaming.program_lock import (
    StopRequest,
    acquire_owner_lock,
    ask_to_stop,
    release_owner_lock,
)
from calc.liquidity_value_engine import posted_snapshot
from feed import connection
from feed.chain_sweep import ChainSweep
from json_blob_codec import decode_json_blob
from option_contract import read_chain
from stream_spine import (
    LOG,
    READ_INDEXES,
    SCHEMA_CHANGES,
    CaptureWriter,
    HealthRegistry,
    MessageBus,
    SchemaNewerError,
    SpillStatus,
    WriterStatus,
    _schema_brought_current,
    refuses_every_write,
    verbatim_msg,
    writer_connection,
)
from tests.feed_live_helper import forget_bars, mark_feed_down, run_to_its_stop
from tests.liquidity_friday import FRIDAY, friday_bars
from tests.schwab_rest_standin import LocalSchwab
from tests.shared_helpers import until
from tests.test_data_path_rules_v1 import _CONTRACT, _EVENTS, _frame
from tests.test_posted_price_levels_v1 import TK as POSTED_TK
from tests.test_posted_price_levels_v1 import _build, _one_more_bar

_IN_WINDOW = 1790885705.0  # 2026-10-01 16:15:05 ET, after SPY's option close: its close capture
_TSLA = json.loads(
    (Path(__file__).parent / "fixtures" / "real_equity_book.json").read_text(encoding="utf-8")
)["quote"]


def test_a_refusal_is_read_from_the_engines_code_and_an_error_without_one_is_a_refusal(tmp_path):
    """INDUCED CONDITIONS: SQLite full, a statement it rejects, and an error with no engine code.

    SQLite is full by its page limit on the test's own connection; the error with no engine code
    is one Python's sqlite3 raises. Full refuses every write; a rejected statement is that row's
    own; an error with no code is read as a refusal, never an AttributeError that would end the
    writer.
    """
    with closing(sqlite3.connect(tmp_path / "t.db")) as conn:
        conn.execute("CREATE TABLE t (x)")
        conn.execute("PRAGMA max_page_count = 2")
        with pytest.raises(sqlite3.OperationalError) as full:
            for _ in range(10):
                conn.execute("INSERT INTO t VALUES (zeroblob(4000))")
        with pytest.raises(sqlite3.OperationalError) as rejected:
            conn.execute("SELECT nothing FROM nowhere")
    assert full.value.sqlite_errorcode == sqlite3.SQLITE_FULL
    assert refuses_every_write(full.value) is True
    assert refuses_every_write(rejected.value) is False
    assert refuses_every_write(sqlite3.OperationalError("no engine code")) is True


def _failures(db) -> list:
    """Return the kept failures, (topic, message as stored, error).

    None where no table keeps them.
    """
    with closing(sqlite3.connect(db)) as conn, conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='stream_write_failures'"
        ).fetchone():
            return []
        return conn.execute(
            "SELECT refused_topic, refused_message, write_error FROM stream_write_failures"
        ).fetchall()


def _count(db, table: str) -> int:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _beat(daemon: capture.Daemon) -> lmp.Beat:
    """Return the heartbeat as the browser's price socket sends it and as the console records it.

    The socket sends live_ui's feed beat; the console records it in
    live_market_plane.daemon_status; the console's record is cleared after.
    """
    beat = LiveUiServer(
        daemon.status, panels=server.PAGE_PANELS, on_select=server.ticker_selected
    ).beat()
    try:
        recorded = lmp.daemon_status(time_et.now())
        assert recorded is not None and recorded["writer"] == beat["writer"]
    finally:
        mark_feed_down()
    return beat


def _writer(status: lmp.DaemonStatus) -> WriterStatus:
    """Return the writer's state the daemon's status carries: the daemon runs a writer."""
    writer = status.get("writer")
    assert writer is not None
    return writer


def _spill(status: WriterStatus) -> SpillStatus:
    """Return the spill file a writer's status names: the writer is spilling to disk."""
    spill = status["spill"]
    assert spill is not None, status
    return spill


def _publish_options(bus, health, events) -> None:
    for e in events:  # each received at its recorded time
        h = connection._publisher("LEVELONE_OPTIONS", bus, health)
        h(
            _frame("LEVELONE_OPTIONS", [e["content"]], e["content"]["QUOTE_TIME_MILLIS"]),
            e["ts_recv"],
        )


def _writable(db: Path) -> None:
    """Make the database file `db` and the WAL files beside it take writes again."""
    for path in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")):
        if path.exists():
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


def test_a_writer_whose_thread_is_not_running_records_on_connections_it_closes(tmp_path):
    """A writer whose thread is not running records on connections it closes.

    A writer whose thread is not running (not started) records a message itself (_write_alone) and
    keeps a failure itself (keep_failure), each on a connection of its own that it closes: no
    connection is left for the collector, which Python 3.13 reports ("unclosed database"). The
    writer runs in a Python of its own, so no other code's connection can be counted. Real
    data: the captured TSLA LEVELONE_EQUITIES item.
    """
    db = tmp_path / "stream_capture.db"
    code = (
        "import gc, json, sys\n"
        "from pathlib import Path\n"
        "from stream_spine import CaptureWriter, verbatim_msg\n"
        "native = json.loads(Path(sys.argv[2]).read_text(encoding='utf-8'))['quote']['content']\n"
        "writer = CaptureWriter(sys.argv[1])\n"
        "writer._write_alone(('quote.TSLA', "
        "verbatim_msg(key='TSLA', src='schwab_stream', ts_recv=1.0, content=native)))\n"
        "writer.keep_failure('chain.TSLA', {'native': native}, OSError('disk full'), 2.0)\n"
        "gc.collect()\n"
    )
    fixture = Path(__file__).parent / "fixtures" / "real_equity_book.json"
    done = subprocess.run(
        [sys.executable, "-W", "always::ResourceWarning", "-c", code, str(db), str(fixture)],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    conn = sqlite3.connect(db)
    try:
        counts = [
            conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("stream_quotes_raw", "stream_write_failures")
        ]
    finally:
        conn.close()
    assert counts == [1, 1], counts
    assert "unclosed database" not in done.stderr, done.stderr


def test_a_message_the_writer_cannot_store_is_kept_as_sent_and_its_error_reaches_the_heartbeat(
    tmp_path,
):
    """INDUCED CONDITION: one captured option quote published with no key.

    So the NOT NULL key column refuses its row.
    """
    db = tmp_path / "stream_capture.db"
    bad: dict[str, Any] = {
        **verbatim_msg(
            key=_CONTRACT,
            content=_EVENTS[0]["content"],
            src="schwab_stream",
            ts_recv=_EVENTS[0]["ts_recv"],
            timestamp=_EVENTS[0]["content"].get("QUOTE_TIME_MILLIS"),
        ),
        "key": None,
    }

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        writer = daemon.writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)
        bus.publish(f"optquote.{_CONTRACT}", bad)
        await until(  # every message taken: the rows and the refused one
            lambda: writer.status()["rows_written"] >= len(_EVENTS) and writer.status()["failures"],
            10,
            state=writer.status,
        )
        beat = _beat(daemon)
        stop.set()
        await task
        return beat

    beat = asyncio.run(go())

    assert _count(db, "stream_options_quotes_raw") == len(_EVENTS), (
        "a refused row cost the good rows"
    )
    ((topic, kept, error),) = _failures(db)
    assert topic == f"optquote.{_CONTRACT}" and json.loads(kept) == bad
    assert error.startswith("IntegrityError: NOT NULL constraint failed")
    writer = _writer(beat)
    assert (writer["state"], writer["failures"], writer["rows_written"]) == (
        "recording",
        1,
        len(_EVENTS),
    )
    assert writer["last_failure"] == f"optquote.{_CONTRACT}: {error}"
    failed_ct = writer["last_failure_ct"]
    assert writer["line"].startswith("RECORDING · ") and failed_ct is not None
    assert failed_ct.endswith(" CT")
    assert f"last {writer['last_failure_ct']}: {writer['last_failure']}" in writer["line"]
    assert writer["cls"] == "neg"


def test_one_value_the_database_cannot_hold_is_kept_and_the_writer_goes_on(tmp_path):
    """INDUCED CONDITION: the captured TSLA quote's frame timestamp set to 2**64.

    That is more than SQLite's 64-bit INTEGER holds (OverflowError while binding `timestamp`).
    Schwab's item itself is stored as its JSON text, whatever a number in it holds. The captured
    quote after it is stored.
    """
    db = tmp_path / "stream_capture.db"
    big = dict(_TSLA["content"])

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        h = connection._publisher("LEVELONE_EQUITIES", bus, health)
        h({"content": [big], "timestamp": 2**64}, _TSLA["ts_recv"])
        await until(lambda: writer.status()["failures"] >= 1)  # kept as sent
        h({"content": [_TSLA["content"]], "timestamp": 2}, _TSLA["ts_recv"])
        await until(lambda: writer.status()["rows_written"] >= 1)  # and the writer goes on
        stop.set()
        await task

    asyncio.run(go())

    assert _count(db, "stream_quotes_raw") == 1, "the writer stopped after one oversized value"
    ((topic, kept, error),) = _failures(db)
    assert topic == "quote.TSLA" and json.loads(kept)["content"] == big
    assert error.startswith("OverflowError")


def test_a_database_locked_by_another_connection_holds_the_writer_and_it_goes_on_after(tmp_path):
    """INDUCED CONDITION: another connection holds the write lock until the writer reads blocked.

    The stream database's lock is taken with BEGIN IMMEDIATE, for longer than the writer's lock
    wait (timeout_sec 0.2 s, an input). The writer reads blocked with SQLite's refusal, holds the
    captured quotes, and writes every one of them once the lock is released.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1)
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        daemon.writer = writer
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)
        await until(lambda: writer.status()["state"] == "blocked")
        during = _writer(_beat(daemon))
        holder.execute("COMMIT")
        await until(lambda: writer.status()["rows_written"] == len(_EVENTS))
        after = _writer(_beat(daemon))
        stop.set()
        await task
        return during, after

    try:
        during, after = asyncio.run(go())
    finally:
        holder.close()

    assert (
        during["state"] == "blocked" and during["error"] == "OperationalError: database is locked"
    )
    assert during["line"].startswith(f"BLOCKED · since {during['error_ct']}: OperationalError")
    assert (after["state"], after["error"], after["rows_written"]) == (
        "recording",
        None,
        len(_EVENTS),
    )
    assert _count(db, "stream_options_quotes_raw") == len(_EVENTS)


def test_a_database_read_only_at_the_writers_start_holds_every_message_until_it_takes_writes(
    tmp_path,
):
    """INDUCED CONDITION: the stream database file is read-only before the writer starts.

    It stands in for a disk that refuses writes, and is made writable again once the writer
    holds every captured quote published, with the WAL files SQLite created beside it meanwhile
    (SQLite gives them the database file's mode). Every one is held, all of them counted as
    waiting, and written once the files accept writes.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    os.chmod(db, stat.S_IREAD)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        daemon.writer = writer
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)
        await until(  # refused, and every message handed over to the writer and waiting
            lambda: (
                writer.status()["state"] == "blocked" and writer.status()["waiting"] == len(_EVENTS)
            )
        )
        during = _writer(daemon.status(time_et.now()))
        _writable(db)
        await until(lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS))
        after = _writer(daemon.status(time_et.now()))
        stop.set()
        await task
        return during, after

    try:
        during, after = asyncio.run(go())
    finally:
        _writable(db)

    assert _count(db, "stream_options_quotes_raw") == len(_EVENTS), "the writer never recovered"
    assert during["state"] == "blocked"
    error = during["error"]
    assert error is not None
    assert error.startswith("OperationalError: attempt to write a readonly database")
    assert during["waiting"] == during["held"] == len(_EVENTS) and during["queue_depth"] == 0
    assert during["held_bytes"] > 0 and during["spill"] is None
    assert (
        f"held in memory: {len(_EVENTS)} messages ({len(_EVENTS)} waiting for the database, "
        f"{during['held_bytes'] / 1e6:.1f} MB)"
    ) in during["line"]
    assert (after["state"], after["rows_written"], after["held"]) == ("recording", len(_EVENTS), 0)


def test_a_database_that_cannot_be_opened_holds_every_message_until_it_opens(tmp_path):
    """INDUCED CONDITION: the database's folder is moved away after the writer's start.

    It stands in for a disk the program cannot open: the writer's first round finds no file to
    open (SQLite's CANTOPEN), so no connection is opened at all. Every captured quote is held,
    and written once the folder is back.
    """
    disk = tmp_path / "disk"
    disk.mkdir()
    db = disk / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, retry_sec=0.05)
    away = disk.rename(tmp_path / "away")

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        daemon.writer = writer
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)
        await until(
            lambda: (
                writer.status()["state"] == "blocked" and writer.status()["waiting"] == len(_EVENTS)
            )
        )
        during = _writer(_beat(daemon))
        away.rename(disk)
        await until(lambda: writer.status()["rows_written"] == len(_EVENTS))
        after = _writer(_beat(daemon))
        stop.set()
        await task
        return during, after

    during, after = asyncio.run(go())

    assert during["error"] == "OperationalError: unable to open database file"
    assert during["waiting"] == during["held"] == len(_EVENTS)
    assert (after["state"], after["rows_written"], after["held"]) == ("recording", len(_EVENTS), 0)
    assert _count(db, "stream_options_quotes_raw") == len(_EVENTS)


class _Defect(dict):
    """STAND-IN for a defect in the writer.

    A message whose row builder raises an error no row can raise (RuntimeError), so the writer
    thread ends.
    """

    def __getitem__(self, key):
        if key == "content":
            raise RuntimeError("a defect in the writer")
        return dict.__getitem__(self, key)


def _tsla_quotes(bus, health, n: int) -> None:
    h = connection._publisher("LEVELONE_EQUITIES", bus, health)
    for i in range(n):
        h({"content": [dict(_TSLA["content"])], "timestamp": i}, _TSLA["ts_recv"])


def _defect() -> _Defect:
    return _Defect(
        verbatim_msg(
            key="TSLA", src="schwab_stream", ts_recv=_TSLA["ts_recv"], content=_TSLA["content"]
        )
    )


def test_a_stop_with_every_held_message_already_spilled_leaves_the_file_whole(tmp_path):
    """INDUCED: the stream database read-only, and the memory the writer holds in 1 byte.

    Each of 3 captured TSLA quotes the database refuses goes to a spill file at once, so at the
    stop, refused again, nothing waits in memory: the spill file is left on disk with all 3,
    listed for the next writer, and none is lost or uncounted.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.05, hold_cap_bytes=1)
    os.chmod(db, stat.S_IREAD)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _tsla_quotes(bus, health, 3)

        def spilled() -> bool:
            s = writer.status()
            return s["spill"] is not None and s["spill"]["messages"] == 3 and s["waiting"] == 0

        await until(spilled, state=writer.status)
        stop.set()
        await task
        return writer.status()

    try:
        after = asyncio.run(go())
    finally:
        _writable(db)
    (left,) = after["left_on_disk"]
    assert (left["messages"], after["spill"], after["waiting"]) == (3, None, 0)
    assert (after["lost"], after["unrecorded"], _count(db, "stream_quotes_raw")) == (0, 0, 0)


def test_a_writer_that_dies_in_a_retry_counts_each_held_message_not_recorded_once(tmp_path):
    """INDUCED CONDITIONS: the stream database is read-only before the writer starts.

    The writer holds 3 captured TSLA quotes and one _Defect message, then the database is made
    writable: the retry stores the 3 in its open batch and ends on the 4th. Each of the 4 is not
    recorded, counted once.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db)
    os.chmod(db, stat.S_IREAD)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _tsla_quotes(bus, health, 3)
        # refused: the 3 held, before the _Defect message comes (a round's rows are made before
        # its write, so in the first round it would end the writer before any refusal)
        await until(lambda: writer.status()["state"] == "blocked", state=writer.status)
        bus.publish("quote.TSLA", _defect())
        await until(lambda: writer.status()["held"] == 4, state=writer.status)  # the 4 held
        _writable(db)
        await until(lambda: writer.status()["state"] == "dead", state=writer.status)
        dead = writer.status()
        stop.set()
        await task
        return dead, writer.status()

    try:
        dead, after = asyncio.run(go())
    finally:
        _writable(db)

    assert dead["state"] == "dead" and dead["error"] == "RuntimeError: a defect in the writer"
    assert dead["unrecorded"] == 4 and dead["rows_written"] == 0
    assert (after["unrecorded"], after["held"]) == (4, 0)


def test_a_writer_that_dies_while_recording_counts_the_message_that_ended_it(tmp_path):
    """INDUCED CONDITION: 3 captured TSLA quotes in the open batch, then a _Defect message.

    No commit inside 60 s; after the _Defect message, 4 more queued; after the writer dies, 6
    more. Not recorded: 3 + 1 + 4, then 14.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1000, batch_sec=60.0)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        sub = bus.subscribe("", policy=LOG)
        task = asyncio.create_task(writer.run(sub, stop=stop))
        _tsla_quotes(bus, health, 3)
        bus.publish("quote.TSLA", _defect())
        _tsla_quotes(bus, health, 4)
        await until(lambda: writer.status()["state"] == "dead")
        dead = writer.status()
        _tsla_quotes(bus, health, 6)
        await until(sub.queue.empty)  # run() has handed the 6 over (each counted as it is)
        later = writer.status()
        stop.set()
        await task
        return dead, later, writer.status()

    dead, later, after = asyncio.run(go())

    assert dead["state"] == "dead" and dead["unrecorded"] == 8
    assert later["unrecorded"] == 14
    assert (after["unrecorded"], after["held"], _count(db, "stream_quotes_raw")) == (14, 0, 0)


def test_a_writer_that_dies_counts_what_still_waited_for_it_not_recorded(tmp_path):
    """INDUCED: a _Defect message, then 4 captured TSLA quotes, handed over before its thread runs.

    The writer takes one message a round (batch_rows=1): its first round ends the thread with the
    4 still waiting for it. Each of the 5 is counted not recorded, once, and none is written: no
    message is lost without a count (AGENTS.md rule 7).
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=60.0)
    quote = verbatim_msg(
        key="TSLA", src="schwab_stream", ts_recv=_TSLA["ts_recv"], content=_TSLA["content"]
    )
    writer._hand(("quote.TSLA", _defect()))
    for _ in range(4):
        writer._hand(("quote.TSLA", quote))
    run_to_its_stop(writer)
    dead = writer.status()
    assert (dead["state"], dead["error"]) == ("dead", "RuntimeError: a defect in the writer")
    assert (dead["unrecorded"], dead["rows_written"], dead["held"]) == (5, 0, 0)
    assert _count(db, "stream_quotes_raw") == 0


def test_a_failure_kept_while_the_writer_runs_is_written_in_turn_even_one_json_cannot_hold(
    tmp_path, caplog
):
    """The chain sweep keeps a chain whose history write failed while the writer runs.

    The one writer takes it in turn (keep_failure queues it) and writes it to
    stream_write_failures as JSON. INDUCED: a second kept message that holds itself, which JSON
    cannot hold: it is kept as Python's repr, with a log line, never lost. Real data: the
    captured TSLA LEVELONE_EQUITIES item.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    looped: dict = {"native": _TSLA["content"]}
    looped["self"] = looped

    async def go():
        bus, stop = MessageBus(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        await until(lambda: writer.status()["state"] == "recording", state=writer.status)
        writer.keep_failure("chain.TSLA", {"native": _TSLA["content"]}, OSError("disk full"), 2.0)
        writer.keep_failure("chain.TSLA", looped, OSError("disk full"), 3.0)
        await until(lambda: len(_failures(db)) == 2, state=writer.status)
        stop.set()
        await task

    asyncio.run(go())
    (sent, error), (held, _error) = [(m, e) for _t, m, e in _failures(db)]
    assert json.loads(sent) == {"native": _TSLA["content"]} and error == "OSError: disk full"
    assert held == repr(looped)
    assert "chain.TSLA is not JSON" in caplog.text


def test_a_chain_kept_after_the_writer_died_is_counted_not_recorded(tmp_path):
    """INDUCED CONDITION: a _Defect message ends the writer, then the chain sweep keeps a chain.

    A writer that died records nothing more: the kept chain is counted not recorded, as every
    message after its death is.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)

    async def go():
        bus, stop = MessageBus(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        bus.publish("quote.TSLA", _defect())
        await until(lambda: writer.status()["state"] == "dead", state=writer.status)
        dead = writer.status()["unrecorded"]
        writer.keep_failure("chain.TSLA", {"native": _TSLA["content"]}, OSError("disk full"), 2.0)
        after = writer.status()["unrecorded"]
        stop.set()
        await task
        return dead, after

    dead, after = asyncio.run(go())
    assert after == dead + 1 and _failures(db) == []


def test_a_row_only_the_database_refuses_is_kept_and_the_writer_is_not_blocked(tmp_path):
    """INDUCED CONDITION: a trigger on the quotes table raises SQLite's "integer overflow".

    It raises OperationalError, SQLITE_ERROR, for TSLA's rows only. That refusal is the row's,
    not the database's: the captured TSLA quote is kept as sent and the captured option quotes
    after it are stored; the writer is never blocked.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TRIGGER refuse_tsla BEFORE INSERT ON stream_quotes_raw "
            "WHEN NEW.key = 'TSLA' BEGIN SELECT abs(-9223372036854775808); END"
        )

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _tsla_quotes(bus, health, 1)
        _publish_options(bus, health, _EVENTS)
        await until(lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS), seconds=5.0)
        stop.set()
        await task

    asyncio.run(go())

    assert _count(db, "stream_options_quotes_raw") == len(_EVENTS), (
        "one refused row blocked the writer"
    )
    ((topic, kept, error),) = _failures(db)
    assert (topic, error) == ("quote.TSLA", "OperationalError: integer overflow")
    assert json.loads(kept)["content"] == _TSLA["content"]
    assert writer.status()["state"] == "stopped"


def test_a_chain_whose_history_write_fails_is_kept_as_sent_and_is_never_a_chain_failure(tmp_path):
    """INDUCED CONDITION: the chain history table carries an extra NOT NULL column.

    The writer does not fill it, so SQLite refuses each row with IntegrityError, standing in for
    the refusal of a repeated capture key. After the close, each ticker's chain is its close
    capture: the chain is delivered and never published as failed, the sweep goes on to the next
    ticker at once (no pause: TSLA's chain is delivered after SPY's), and the daemon's writer, the
    capture's one writer, keeps each capture as it was handed.
    """
    db = tmp_path / "ed_console.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "CREATE TABLE complete_chain_captures (ticker TEXT NOT NULL, expiry TEXT NOT NULL, "
            "ts_utc REAL NOT NULL, spot REAL, completeness_basis TEXT NOT NULL, "
            "chain_json TEXT NOT NULL, chain_spot REAL, chain_spot_ts REAL, chains BLOB, "
            "refused TEXT NOT NULL, PRIMARY KEY (ticker, expiry, ts_utc))"
        )
        conn.execute(f"PRAGMA user_version = {len(SCHEMA_CHANGES)}")  # its one table is current
    failures_db = db  # the daemon's one database
    published: list = []

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health, ["SPY", "TSLA"])
        writer = daemon.writer = CaptureWriter(failures_db, batch_rows=1, batch_sec=0.01)
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        sweep = ChainSweep(
            db,
            ["SPY", "TSLA"],
            lambda _topic, msg: published.append(msg),
            clock=lambda: _IN_WINDOW,
            failures=daemon.writer,
            streamed=daemon.option_record,
        )
        schwab = LocalSchwab()
        client = schwab.client(tmp_path)

        def chains() -> int:
            return sum(1 for m in list(published) if "contracts" in m and m["part"] == 0)

        halt = threading.Event()
        worker = threading.Thread(target=sweep.work, args=(lambda: client, halt), daemon=True)
        try:
            worker.start()
            await until(lambda: chains() >= 2 and writer.status()["failures"] >= 2, seconds=4.0)
        finally:
            halt.set()
            await asyncio.to_thread(worker.join, 10)
            schwab.close()
        stop.set()
        await task  # the writer has committed every failure queued to it
        return chains(), _writer(_beat(daemon))

    fetched, writer = asyncio.run(go())

    assert published and all("failed" not in m for m in published), "a delivered chain read failed"
    assert fetched >= 2, "the sweep paused after a history write failed"
    failures = _failures(failures_db)  # each ticker's close capture, refused and kept
    assert len(failures) == writer["failures"] >= 2
    assert {topic for topic, _k, _e in failures} == {"capture.SPY", "capture.TSLA"}
    (topic, kept, error) = failures[0]
    assert error.startswith(
        "IntegrityError: NOT NULL constraint failed: complete_chain_captures.refused"
    )
    kept = json.loads(kept)
    parts = [
        m for m in published if m["src"] == "schwab_chain"
    ]  # the chain's, not its price history
    received = [ct for msg in parts[: parts[0]["parts"]] for ct in msg["contracts"]]
    assert {e["expiry"]: e["spot"] for e in kept["expiries"]} == {"2026-11-20": 766.31}
    assert read_chain([c for e in kept["expiries"] for c in e["contracts"]]) == received, (
        "kept as Schwab sent what was delivered"
    )
    assert writer["last_failure"] == f"{failures[-1][0]}: {failures[-1][2]}"


#: STAND-IN for the production hold cap (about 2 GB of memory): 4,000 bytes, so the captured option
#: quotes (about 1.1 to 2.2 KB each in memory) fill memory with two or three of them and the rest
#: go to the spill file
_SMALL_CAP = 4000


async def _held_past_the_cap(writer, bus, health, daemon) -> WriterStatus:
    """Publish the captured option quotes while the database is locked.

    Returns the writer's status, as the heartbeat carries it, once every one is held in memory
    or in the spill file.
    """
    _publish_options(bus, health, _EVENTS)

    def all_held() -> bool:
        s = writer.status()
        return s["spill"] is not None and s["spill"]["messages"] + s["waiting"] == len(_EVENTS)

    await until(all_held)
    return _writer(_beat(daemon))


async def _spilled(writer: CaptureWriter, stop: asyncio.Event) -> tuple:
    """Run `writer` as the daemon's, until the captured option quotes are held past its cap.

    Return the bus, the health registry, the daemon, the writer's task and its status then.
    """
    bus, health = MessageBus(), HealthRegistry()
    daemon = capture.Daemon(bus, health)
    daemon.writer = writer
    task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
    during = await _held_past_the_cap(writer, bus, health, daemon)
    return bus, health, daemon, task, during


def _small_cap_writer(db: Path) -> CaptureWriter:
    """Return a writer on `db` whose hold cap is _SMALL_CAP and whose lock wait is 0.2 s."""
    return CaptureWriter(
        db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1, hold_cap_bytes=_SMALL_CAP
    )


def _locked(db: Path) -> sqlite3.Connection:
    """INDUCED CONDITION: another connection holding `db`'s write lock (BEGIN IMMEDIATE)."""
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def _last_record_start(path: Path, size: int) -> int:
    """Return the byte where the last record of the spill file `path`, `size` bytes, starts."""
    with open(path, "rb") as f:
        last, at = 0, 0
        while at < size:
            last = at
            f.seek(at)
            at += 4 + int.from_bytes(f.read(4), "big")
    return last


def _damage(path: Path, at: int, data: bytes) -> None:
    """INDUCED CONDITION: write `data` over the file `path` at byte `at`, as a failing disk can."""
    with open(path, "r+b") as f:
        f.seek(at)
        f.write(data)


def _spill_record(content: dict, ts_recv: float) -> bytes:
    """One captured option quote as a spill file holds it (DATA_FLOW §2 D4's format)."""
    return json.dumps(
        {
            "topic": f"optquote.{_CONTRACT}",
            "msg": verbatim_msg(
                key=_CONTRACT, content=content, src="schwab_stream", ts_recv=ts_recv
            ),
        }
    ).encode()


def _stored_quotes(db: Path) -> list:
    """Return the option quotes the database holds, as Schwab sent them, in the order written."""
    with closing(sqlite3.connect(db)) as conn, conn:
        return [
            json.loads(r[0])
            for r in conn.execute("SELECT content FROM stream_options_quotes_raw ORDER BY rowid")
        ]


def test_a_block_past_the_hold_cap_spills_to_disk_and_writes_back_in_arrival_order(tmp_path):
    """INDUCED CONDITION: another connection holds the write lock while the quotes arrive.

    It holds the stream database's write lock (BEGIN IMMEDIATE) while the captured option quotes
    arrive, against a writer whose hold cap is _SMALL_CAP (an input) and whose lock wait is 0.2
    s; then releases it. Past the cap the quotes
    go to a spill file beside the database, the Record says so with the file's size, and once the
    lock is released every quote is in the database exactly once, in arrival order, and the spill
    file is gone once its rows are committed.
    """
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        _bus, _health, daemon, task, during = await _spilled(writer, stop)
        on_disk = (await asyncio.to_thread(Path(during["spill"]["path"]).stat)).st_size
        holder.execute("COMMIT")
        await until(
            lambda: (
                writer.status()["spill"] is None
                and _count(db, "stream_options_quotes_raw") == len(_EVENTS)
            )
        )
        after = _writer(_beat(daemon))
        stop.set()
        await task
        return during, on_disk, after

    try:
        during, on_disk, after = asyncio.run(go())
    finally:
        holder.close()

    spill = during["spill"]
    path = Path(spill["path"])
    assert (
        during["state"] == "blocked"
        and during["held_bytes"] <= _SMALL_CAP
        and during["waiting"] >= 1
    )
    assert spill["messages"] >= 1 and spill["bytes"] == on_disk and path.parent == db.parent
    assert path.name.startswith("stream_capture.") and path.suffix == ".spill"
    assert during["line"].startswith("BLOCKED, SPILLING TO DISK · ")
    assert (
        f"spilled to disk: {spill['messages']} messages, {on_disk:,} bytes in {path.name}"
        in during["line"]
    )
    stored = _stored_quotes(db)
    assert stored == [e["content"] for e in _EVENTS], (
        "not every quote exactly once, in arrival order"
    )
    assert not path.exists(), "the spill file outlived its committed write-back"
    assert (after["state"], after["spill"], after["rows_written"]) == (
        "recording",
        None,
        len(_EVENTS),
    )


def test_a_failure_kept_while_the_writer_spills_is_spilled_and_written_back_as_kept(tmp_path):
    """INDUCED CONDITION: another connection holds the write lock past the hold cap.

    Meanwhile the chain sweep keeps a chain whose history write failed. The kept chain goes to
    the spill file behind the quotes held before it, and once the lock is released it is written
    back as kept, its error with it, as every quote is written back.
    """
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        _bus, _health, _daemon, task, during = await _spilled(writer, stop)
        spilled = _spill(during)["messages"]
        writer.keep_failure("chain.TSLA", {"native": _TSLA["content"]}, OSError("disk full"), 2.0)
        await until(lambda: _spill(writer.status())["messages"] == spilled + 1, state=writer.status)
        holder.execute("COMMIT")
        await until(
            lambda: writer.status()["spill"] is None and len(_failures(db)) == 1,
            state=writer.status,
        )
        stop.set()
        await task

    try:
        asyncio.run(go())
    finally:
        holder.close()
    ((topic, sent, error),) = _failures(db)
    assert (topic, json.loads(sent), error) == (
        "chain.TSLA",
        {"native": _TSLA["content"]},
        "OSError: disk full",
    )
    assert _stored_quotes(db) == [e["content"] for e in _EVENTS]


def test_price_levels_posted_while_the_writer_spills_come_back_as_the_tickers_newest_row(
    tmp_path,
):
    """INDUCED CONDITION: another connection holds the write lock past the hold cap.

    Meanwhile the console posts a ticker's price levels twice (CaptureWriter.post: Schwab's
    Friday SPY levels, then the next minute's, tests/test_posted_price_levels_v1.py). Both go to
    the spill file behind the quotes held before them, and once the lock is released the ticker's
    one row is the newer, as every quote is written back.
    """
    forget_bars(POSTED_TK)
    try:
        first = posted_snapshot(_build(friday_bars(), FRIDAY))
        later = FRIDAY + timedelta(minutes=1)
        newer = posted_snapshot(_build(_one_more_bar(), later))
    finally:
        forget_bars(POSTED_TK)
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        _bus, _health, _daemon, task, during = await _spilled(writer, stop)
        spilled = _spill(during)["messages"]
        for snap, at in ((first, FRIDAY), (newer, later)):
            writer.post({"ticker": POSTED_TK, "posted_ts": at.timestamp(), "posted_snapshot": snap})
        await until(lambda: _spill(writer.status())["messages"] == spilled + 2, state=writer.status)
        holder.execute("COMMIT")
        await until(lambda: writer.status()["spill"] is None, state=writer.status)
        stop.set()
        await task

    try:
        asyncio.run(go())
    finally:
        holder.close()
    with closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT ticker, posted_ts, posted_snapshot FROM posted_price_levels"
        ).fetchall()
    assert [(tk, ts) for tk, ts, _posted in rows] == [(POSTED_TK, later.timestamp())]
    assert decode_json_blob(rows[0][2]) == json.loads(json.dumps(newer))
    assert _stored_quotes(db) == [e["content"] for e in _EVENTS]


def _run_until_no_spill(writer: CaptureWriter) -> WriterStatus:
    """`writer` run until it holds no spill file, then stopped; its status."""

    async def go():
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))
        await until(lambda: writer.status()["spill"] is None)
        stop.set()
        await task

    asyncio.run(go())
    return writer.status()


def test_a_database_refusing_writes_at_start_never_stops_the_writer_starting(tmp_path):
    """INDUCED CONDITIONS: a fully written-back spill file left beside a read-only database.

    The spill file's progress row counts every record: a kill between its last part and its
    deletion. The writer starts; once the database takes writes it deletes the file and its row
    without writing it again. SQLite makes the -wal and -shm files a connection opens with the
    database file's mode, so the database takes writes again when all three are writable.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    record = _spill_record(_EVENTS[0]["content"], 1790863200.0)
    spill = db.with_name("stream_capture.1.spill")
    spill.write_bytes(len(record).to_bytes(4, "big") + record)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO stream_spill_progress(spill_file, written_back) VALUES(?, 1)",
            (spill.name,),
        )
    os.chmod(db, stat.S_IREAD)
    try:
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1)
    finally:
        for f in (db, db.with_name(f"{db.name}-wal"), db.with_name(f"{db.name}-shm")):
            if f.exists():
                os.chmod(f, stat.S_IREAD | stat.S_IWRITE)
    after = _run_until_no_spill(writer)
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM stream_spill_progress").fetchone()[0] == 0
    assert not spill.exists() and _count(db, "stream_options_quotes_raw") == 0
    assert after["state"] == "stopped"


def _undeletable(path: Path):
    """INDUCED CONDITION: the disk refuses to delete `path`.

    As Windows does while another handle holds the file open (a viewer, a virus scan);
    elsewhere its folder read-only. Returns the release.
    """
    if sys.platform == "win32":
        return open(path, "rb").close
    os.chmod(path.parent, stat.S_IREAD | stat.S_IEXEC)
    return lambda: os.chmod(path.parent, stat.S_IRWXU)


def _uncreatable(folder: Path):
    """INDUCED CONDITION: the disk refuses a new file in `folder`.

    On Windows its access list denies everyone adding a file (icacls), elsewhere it is made
    read-only; the files already in it are written as before. Returns the release.
    """
    if sys.platform == "win32":
        everyone = "*S-1-1-0"
        icacls = ["icacls", str(folder)]
        subprocess.run([*icacls, "/deny", f"{everyone}:(WD)"], check=True, capture_output=True)
        return lambda: subprocess.run(
            [*icacls, "/remove:d", everyone], check=True, capture_output=True
        )
    os.chmod(folder, stat.S_IREAD | stat.S_IEXEC)
    return lambda: os.chmod(folder, stat.S_IRWXU)


def test_messages_the_disk_will_not_spill_are_counted_lost_with_when_they_were_received(
    tmp_path,
):
    """INDUCED CONDITIONS: another connection holds the write lock while the quotes arrive.

    The writer's hold cap is _SMALL_CAP, and the database's folder refuses a new file
    (_uncreatable), so no spill file can be opened. The quotes past the cap are neither in the
    database nor on disk: each is counted lost once, and the Record says how many and the window
    they were received in. Released, the writer writes the ones it held and goes on.
    """
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)
    release = _uncreatable(tmp_path)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        daemon.writer = writer
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)

        def all_counted() -> bool:
            s = writer.status()
            return s["lost"] > 0 and s["lost"] + s["waiting"] == len(_EVENTS)

        await until(all_counted, state=writer.status)
        during = _writer(_beat(daemon))
        release()
        holder.execute("COMMIT")
        await until(
            lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS) - during["lost"],
            state=writer.status,
        )
        after = writer.status()
        stop.set()
        await task
        return during, after

    try:
        during, after = asyncio.run(go())
    finally:
        release()
        holder.close()
    lost = during["lost"]
    received = [e["ts_recv"] for e in _EVENTS[-lost:]]
    assert during["spill"] is None and after["lost"] == lost
    assert (
        f"LOST {lost} messages, received {time_et.ct_label(min(received))} to "
        f"{time_et.ct_label(max(received))}" in during["line"]
    )
    assert _stored_quotes(db) == [e["content"] for e in _EVENTS[:-lost]]


def test_a_stop_whose_spill_the_disk_refuses_counts_what_it_held_lost_with_when(tmp_path):
    """INDUCED CONDITIONS: another connection holds the write lock while the quotes arrive.

    The writer holds every captured option quote in memory, and a chain the sweep kept (its
    history write failed) beside them. Then the database's folder refuses a new file
    (_uncreatable) and the writer is stopped: the stop's spill file cannot be opened, so what it
    held is neither in the database nor on disk. Each is counted lost once, and the Record says
    how many and the window they were received in, the kept chain's failure time among them.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1)
    holder = _locked(db)
    release = None

    async def go():
        nonlocal release
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)
        await until(lambda: writer.status()["waiting"] == len(_EVENTS), state=writer.status)
        writer.keep_failure("chain.TSLA", {"native": _TSLA["content"]}, OSError("disk full"), 2.0)
        await until(lambda: writer.status()["waiting"] == len(_EVENTS) + 1, state=writer.status)
        release = _uncreatable(tmp_path)
        stop.set()
        await task
        return writer.status()

    try:
        after = asyncio.run(go())
    finally:
        if release is not None:
            release()
        holder.close()
    received = [e["ts_recv"] for e in _EVENTS] + [2.0]  # the kept chain's failure time
    assert (after["state"], after["lost"], after["left_on_disk"]) == (
        "stopped",
        len(_EVENTS) + 1,
        [],
    )
    assert (after["lost_first_ts"], after["lost_last_ts"]) == (min(received), max(received))


def test_a_written_back_spill_the_disk_will_not_delete_is_deleted_at_the_next_start(tmp_path):
    """INDUCED CONDITIONS: as in the spill test, with the spill file undeletable.

    Before the lock is released, the spill file is made undeletable (_undeletable). Every quote
    is written back once and the writer goes on recording what arrives after; the file stays
    with its progress row. Released, the next writer's start deletes it and its row without
    writing it again.
    """
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        bus, health, daemon, task, during = await _spilled(writer, stop)
        release = _undeletable(Path(during["spill"]["path"]))
        try:
            holder.execute("COMMIT")
            await until(lambda: writer.status()["spill"] is None)
            _publish_options(bus, health, _EVENTS[:1])  # arrives after the write-back
            await until(lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS) + 1)
            after = _writer(_beat(daemon))
            stop.set()
            await task
        finally:
            release()
        return during, after

    try:
        during, after = asyncio.run(go())
    finally:
        holder.close()

    path = Path(during["spill"]["path"])
    assert after["state"] == "recording", (
        "the writer did not go on after the disk refused the delete"
    )
    assert path.exists() and [Path(k["path"]) for k in after["left_on_disk"]] == [path]
    _run_until_no_spill(CaptureWriter(db, batch_rows=1, batch_sec=0.01))
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM stream_spill_progress").fetchone()[0] == 0
    assert not path.exists(), "the next start did not delete the written-back spill"
    assert _count(db, "stream_options_quotes_raw") == len(_EVENTS) + 1, (
        "the next start wrote it again"
    )


def test_a_spill_file_is_resumed_after_its_committed_part_and_a_crash_cut_record_is_kept(tmp_path):
    """INDUCED CONDITIONS: two spill files beside the database, as a kill leaves them.

    They hold the captured option quotes: the older's first 4 records committed (its progress
    row says 4) and half a record after its last whole one; the newer fully committed (killed
    between its last part and its deletion). A new writer writes the older's other records
    once, in order, deletes it, keeps the cut record's bytes as sent in stream_write_failures,
    and deletes the newer without writing it again; no progress row is left.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    records = [_spill_record(e["content"], 1790863200.0 + i) for i, e in enumerate(_EVENTS)]
    older, newer = db.with_name("stream_capture.1.spill"), db.with_name("stream_capture.2.spill")
    older.write_bytes(b"".join(len(r).to_bytes(4, "big") + r for r in records) + b"\x00\x00\x01")
    newer.write_bytes(b"".join(len(r).to_bytes(4, "big") + r for r in records[:2]))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO stream_spill_progress(spill_file, written_back) VALUES(?,?)",
            [(older.name, 4), (newer.name, 2)],
        )

    after = _run_until_no_spill(CaptureWriter(db, batch_rows=1, batch_sec=0.01))

    with closing(sqlite3.connect(db)) as conn, conn:
        stored = [
            ts
            for (ts,) in conn.execute(
                "SELECT ts_recv FROM stream_options_quotes_raw ORDER BY rowid"
            )
        ]
        progress = conn.execute("SELECT COUNT(*) FROM stream_spill_progress").fetchone()[0]
        kept = conn.execute(
            "SELECT refused_topic, refused_message, write_error FROM stream_write_failures"
        ).fetchall()
    assert stored == [1790863200.0 + i for i in range(4, len(_EVENTS))], (
        "not the uncommitted records once, in order"
    )
    assert not older.exists() and not newer.exists() and after["lost"] == 0
    assert [(t, json.loads(m).encode("latin-1")) for t, m, _e in kept] == [
        ("spill", b"\x00\x00\x01")
    ], "the cut record's bytes are not kept as sent"
    assert kept[0][2].startswith(f"{older.name}: the 3 bytes from byte ")
    assert (after["left_on_disk"], progress) == ([], 0)


@pytest.mark.parametrize(
    ("statement", "sent"),
    [
        ("INSERT", lambda name: {"spill_file": name, "written_back": len(_EVENTS)}),
        ("DELETE", lambda name: {"spill_file": name}),
    ],
)
def test_a_spill_progress_statement_that_fails_for_its_own_reason_is_kept_and_the_writer_goes_on(
    tmp_path, statement, sent
):
    """INDUCED CONDITIONS: a spill file left beside the database and a trigger SQLite runs.

    The file holds the captured option quotes; the trigger aborts every `statement` on
    stream_spill_progress (SQLITE_CONSTRAINT: the statement's own failure, not the database
    refusing writes): the write-back's progress row, or the row's deletion once the file is
    written back. The new writer keeps that statement as sent in stream_write_failures with its
    error, writes every found quote once, deletes the file, writes the quote that arrives after,
    and is never blocked.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    records = [_spill_record(e["content"], 1790863200.0 + i) for i, e in enumerate(_EVENTS)]
    spill = db.with_name("stream_capture.1.spill")
    spill.write_bytes(b"".join(len(r).to_bytes(4, "big") + r for r in records))
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            f"CREATE TRIGGER progress_rejected BEFORE {statement} ON stream_spill_progress "
            "BEGIN SELECT RAISE(ABORT, 'a statement SQLite rejects'); END"
        )
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1)
    states: list[str] = []

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))

        def written_back() -> bool:
            states.append(writer.status()["state"])
            return writer.status()["spill"] is None

        await until(written_back)
        _publish_options(bus, health, _EVENTS[:1])  # arrives after the write-back
        await until(lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS) + 1)
        stop.set()
        await task
        return writer.status()

    after = asyncio.run(go())

    assert _stored_quotes(db) == [e["content"] for e in _EVENTS] + [_EVENTS[0]["content"]], (
        "not every found quote once, in order, then the one that arrived"
    )
    ((topic, kept, error),) = _failures(db)
    assert (topic, json.loads(kept), error) == (
        "stream_spill_progress",
        sent(spill.name),
        "IntegrityError: a statement SQLite rejects",
    )
    assert not spill.exists(), "the written-back spill file was kept"
    assert (after["state"], after["failures"], after["spill"], after["lost"]) == (
        "stopped",
        1,
        None,
        0,
    )
    assert "blocked" not in states, "the writer was blocked by one statement's own failure"


def test_what_arrives_while_a_found_spill_waits_is_never_written_behind_its_cut_bytes(tmp_path):
    """INDUCED CONDITIONS: a spill file left beside the database, a quote and 3 cut-off bytes.

    It holds one captured option quote and 3 bytes a crash cut off after it; the database
    locked while the writer starts and the other captured quotes arrive. Released: the found
    quote is written, its cut bytes kept as one row, and every quote that arrived is written as
    its own row, in order (they went to a new spill file, not behind the cut bytes).
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    record = _spill_record(_EVENTS[0]["content"], 1790863200.0)
    db.with_name("stream_capture.1.1.spill").write_bytes(
        len(record).to_bytes(4, "big") + record + b"\x00\x00\x01"
    )
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1)
    holder = _locked(db)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS[1:])
        await until(
            lambda: (
                len(writer.status()["spills_after"]) == 1
                and writer.status()["spills_after"][0]["messages"] == len(_EVENTS) - 1
            )
        )
        holder.execute("COMMIT")
        await until(lambda: writer.status()["spill"] is None)
        stop.set()
        await task
        return writer.status()

    try:
        after = asyncio.run(go())
    finally:
        holder.close()
    stored = _stored_quotes(db)
    kept = _count(db, "stream_write_failures")
    assert stored == [e["content"] for e in _EVENTS], (
        "a quote that arrived was not written as its own row"
    )
    assert (kept, after["failures"], after["lost"]) == (1, 1, 0)


def test_a_found_spill_whose_cut_bytes_were_kept_is_deleted_without_keeping_them_again(tmp_path):
    """INDUCED CONDITION: a spill file left beside the database with one quote and 3 cut bytes.

    The cut bytes come after the quote, its progress row counting both (written back, the cut
    bytes kept, then the disk would not delete it, or a kill came between the commit and the
    delete). The next writer deletes it and its row, writing nothing again.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    record = _spill_record(_EVENTS[0]["content"], 1790863200.0)
    spill = db.with_name("stream_capture.1.1.spill")
    spill.write_bytes(len(record).to_bytes(4, "big") + record + b"\x00\x00\x01")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO stream_spill_progress(spill_file, written_back) VALUES(?, 2)",
            (spill.name,),
        )
    _run_until_no_spill(CaptureWriter(db, batch_rows=1, batch_sec=0.01))
    with closing(sqlite3.connect(db)) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM stream_spill_progress").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM stream_write_failures").fetchone()[0] == 0, (
            "the cut bytes were kept again"
        )
    assert not spill.exists() and _count(db, "stream_options_quotes_raw") == 0


def test_a_damaged_length_found_at_start_keeps_every_byte_after_it(tmp_path):
    """INDUCED CONDITION: a spill file left beside the database, a record's length damaged.

    The damaged length is the second record's, 0xFFFFFFFF (STAND-IN for a damaged disk), whole
    records after it. A new writer writes the first record; every byte from the damaged length
    to the end is kept as sent, exactly, in stream_write_failures (it places no record after
    it), never cut from the file unrecorded.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    records = [_spill_record(e["content"], 1790863200.0 + i) for i, e in enumerate(_EVENTS)]
    framed = [len(r).to_bytes(4, "big") + r for r in records]
    rest = b"\xff\xff\xff\xff" + framed[1][4:] + b"".join(framed[2:])
    spill = db.with_name("stream_capture.1.spill")
    spill.write_bytes(framed[0] + rest)

    after = _run_until_no_spill(CaptureWriter(db, batch_rows=1, batch_sec=0.01))

    with closing(sqlite3.connect(db)) as conn, conn:
        stored = [
            ts
            for (ts,) in conn.execute(
                "SELECT ts_recv FROM stream_options_quotes_raw ORDER BY rowid"
            )
        ]
        kept = [
            json.loads(m).encode("latin-1")
            for (m,) in conn.execute("SELECT refused_message FROM stream_write_failures")
        ]
    assert stored == [1790863200.0]
    assert kept == [rest], "the bytes after the damaged length are not all kept, exactly"
    assert not spill.exists() and (after["lost"], after["failures"]) == (0, 1)


def test_a_damaged_length_in_a_live_write_back_keeps_the_rest_and_the_spill_finishes(tmp_path):
    """INDUCED CONDITIONS: as in the spill tests, with the last record's length damaged.

    While the lock is held, the spill file's last record's length is damaged in place
    (0xFFFFFFFF). On release every record before it is written,
    the bytes from the damaged length on are kept as one row, the spill finishes, and what arrives
    after is written to the database.
    """
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        bus, health, daemon, task, during = await _spilled(writer, stop)
        path = Path(during["spill"]["path"])
        last = _last_record_start(path, during["spill"]["bytes"])
        await asyncio.to_thread(_damage, path, last, b"\xff\xff\xff\xff")  # the last one's length
        holder.execute("COMMIT")
        await until(lambda: writer.status()["spill"] is None)
        _publish_options(bus, health, _EVENTS[:1])
        await until(lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS))
        after = _writer(_beat(daemon))
        stop.set()
        await task
        return after

    try:
        after = asyncio.run(go())
    finally:
        holder.close()
    stored = _stored_quotes(db)
    kept = _count(db, "stream_write_failures")
    assert stored == [e["content"] for e in _EVENTS[:-1]] + [_EVENTS[0]["content"]]
    assert (kept, after["state"], after["spill"]) == (1, "recording", None)


def test_a_spill_file_is_never_opened_over_another_file(tmp_path):
    """INDUCED CONDITIONS: as in the hold-cap test, and a stop while the database is locked.

    The database is locked while the captured option quotes arrive, and a stop comes while it
    is still locked, so the writer opens the spill file and, at
    the stop, a file for what memory held; beforehand every name a spill file could take in the
    1.5 s from the writer's clock (a millisecond each, in every form) is already taken by a file of
    its own. The writer opens neither over any of them: each stays as it was, and the writer's two
    files hold every quote, memory's file named first. The writer's clock is an input, fixed at
    the capture's first quote time, so the names it would take are known.
    """
    db = tmp_path / "stream_capture.db"
    at = _EVENTS[0]["content"]["QUOTE_TIME_MILLIS"] / 1000
    writer = CaptureWriter(
        db,
        batch_rows=1,
        batch_sec=0.01,
        timeout_sec=0.2,
        retry_sec=0.1,
        hold_cap_bytes=_SMALL_CAP,
        clock=lambda: at,
    )
    begin = int(at * 1000)
    taken = [
        db.with_name(f"stream_capture.{ms}{n}.spill")
        for ms in range(begin, begin + 1500)
        for n in ("", ".0", ".1")
    ]
    for path in taken:
        path.write_bytes(b"taken")
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        *_held, task, _during = await _spilled(writer, stop)
        stop.set()
        await task

    try:
        asyncio.run(go())
    finally:
        holder.close()

    assert [p for p in taken if p.read_bytes() != b"taken"] == [], (
        "a spill file was opened over another file"
    )
    left = writer.status()["left_on_disk"]
    assert len({k["path"] for k in left}) == len(left) == 2 and not set(map(str, taken)) & {
        k["path"] for k in left
    }
    assert sum(k["messages"] for k in left) == len(_EVENTS)
    assert [k["path"] for k in left] == sorted(
        (k["path"] for k in left),
        key=lambda p: tuple(int(part) for part in Path(p).name.split(".")[1:-1]),
    ), "memory's file is not named before the spill's"
    assert [Path(k["path"]).name for k in left] == [
        f"stream_capture.{begin + 1500}.0.spill",
        f"stream_capture.{begin + 1500}.1.spill",
    ], "the writer's files are not at the first millisecond no name was taken in"


def test_a_database_lacking_an_index_its_reads_are_planned_on_gets_it_at_start(tmp_path, caplog):
    """A new database gets the receipt-time indexes on quotes, books and option quotes.

    INDUCED: a database made before them (its tables indexed by symbol, as production's were),
    and one with every index the program's statements read through taken out. Each start builds
    every such index its database lacks (READ_INDEXES), before the writer writes, and names each
    one an existing table lacked as it builds it, so no database runs without one (the
    operator's order, message 520); the indexes a table had stay.
    """
    new = tmp_path / "new" / "stream_capture.db"
    CaptureWriter(new)
    old = tmp_path / "old" / "stream_capture.db"
    old.parent.mkdir()
    with closing(sqlite3.connect(old)) as conn, conn:
        conn.executescript(
            "CREATE TABLE stream_quotes_raw (ts_recv REAL NOT NULL, symbol TEXT NOT NULL, "
            "bid REAL, ask REAL, "
            "last REAL, bid_size INTEGER, ask_size INTEGER, last_size INTEGER, "
            "total_volume INTEGER, "
            "quote_time_ms INTEGER, trade_time_ms INTEGER, src TEXT NOT NULL);"
            "CREATE INDEX idx_sqr_sym_ts ON stream_quotes_raw(symbol, ts_recv);"
            "CREATE TABLE stream_book_raw (ts_recv REAL NOT NULL, symbol TEXT NOT NULL, "
            "service TEXT NOT NULL, "
            "native_json TEXT NOT NULL, src TEXT NOT NULL);"
            "CREATE INDEX idx_sbkr_sym_ts ON stream_book_raw(symbol, ts_recv);"
            "CREATE TABLE stream_options_quotes_raw (ts_recv REAL NOT NULL, symbol TEXT NOT NULL, "
            "native_json TEXT NOT NULL, src TEXT NOT NULL);"
            "CREATE INDEX idx_soqr_sym_ts ON stream_options_quotes_raw(symbol, ts_recv);"
            f"PRAGMA user_version = {len(SCHEMA_CHANGES)};"  # it lacks indexes, not a change
        )
    with caplog.at_level(logging.INFO, logger="stream_spine"):
        CaptureWriter(old)
    said = [r.getMessage() for r in caplog.records]
    assert sorted(m for m in said if "lacks the index" in m) == [
        f"stream writer: {table} lacks the index its reads are planned on; building it: "
        f"{READ_INDEXES[table]}"
        for table in ("stream_book_raw", "stream_options_quotes_raw", "stream_quotes_raw")
    ]
    assert "stream writer: indexes built: idx_sqr_ts, idx_sbkr_ts, idx_soqr_ts" in said, said

    def indexes(db) -> dict:
        with closing(sqlite3.connect(db)) as conn, conn:
            return {
                t: sorted(
                    n
                    for (n,) in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?", (t,)
                    )
                )
                for t in ("stream_quotes_raw", "stream_book_raw", "stream_options_quotes_raw")
            }

    assert indexes(new) == {
        "stream_quotes_raw": ["idx_sqr_ts"],
        "stream_book_raw": ["idx_sbkr_ts"],
        "stream_options_quotes_raw": ["idx_soqr_ts"],
    }
    assert indexes(old) == {
        "stream_quotes_raw": ["idx_sqr_sym_ts", "idx_sqr_ts"],
        "stream_book_raw": ["idx_sbkr_sym_ts", "idx_sbkr_ts"],
        "stream_options_quotes_raw": ["idx_soqr_sym_ts", "idx_soqr_ts"],
    }, "a start keeps each index a table had and builds the one its reads are planned on"
    bare = tmp_path / "bare" / "stream_capture.db"
    CaptureWriter(bare)
    planned_on = sorted(index.split()[2] for index in READ_INDEXES.values())
    with closing(sqlite3.connect(bare)) as conn, conn:
        for name in planned_on:
            conn.execute("DROP INDEX " + name)

    def held(db) -> list[str]:
        with closing(sqlite3.connect(db)) as conn:
            return sorted(n for (n,) in conn.execute("SELECT name FROM sqlite_master"))

    assert not set(planned_on) & set(held(bare)), "INDUCED: every one taken out"
    CaptureWriter(bare)
    assert set(planned_on) <= set(held(bare)), "each built again at the start"


#: production's schema before the changes were numbered: each table and index statement it held
_BEFORE_THE_CHANGES = json.loads(
    (
        Path(__file__).parent / "fixtures" / "real_ed_db_schema_before_the_changes_2026_12_06.json"
    ).read_text(encoding="utf-8")
)


def _as_before_the_changes(db: Path) -> None:
    """Make `db` in production's form before SCHEMA_CHANGES (no change held), and a news row."""
    db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db)) as conn, conn:
        for statement in _BEFORE_THE_CHANGES["statements"]:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO stream_news_raw(ts_recv, symbol, native_json, schwab_ts) "
            "VALUES (1.0, 'SPY', '{}', 1)"
        )


def _columns(db: Path) -> dict[str, list[str]]:
    """Return each table of `db` with its columns' names, in their order."""
    with closing(sqlite3.connect(db)) as conn:
        tables = [n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {
            t: [c[1] for c in conn.execute("SELECT * FROM pragma_table_info(?)", (t,))]
            for t in sorted(tables)
        }


def _schema(db: Path) -> tuple[int, set[str], int]:
    """Return the changes `db` holds, its indexes' names and its news rows."""
    with closing(sqlite3.connect(db)) as conn:
        (version,) = conn.execute("PRAGMA user_version").fetchone()
        names = {n for (n,) in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        (rows,) = conn.execute("SELECT COUNT(*) FROM stream_news_raw").fetchone()
    return version, names, rows


def test_a_start_runs_each_schema_change_the_database_lacks_once(tmp_path, caplog):
    """A database's user_version is the schema changes it holds; a start runs the rest, once.

    A new database is made in the newest form and holds every change, none run. A database in
    production's form before the changes (its schema as captured: no change held, the two unread
    indexes on its tables; a row in one of them) has its first start run each change: the two
    indexes dropped, the row kept, and every table's columns those of a new database, in their
    order. Its second start runs nothing.
    """
    newest = len(SCHEMA_CHANGES)
    unread = {"idx_complete_chain_captures_latest", "idx_snr_sym_ts"}
    new = tmp_path / "new" / "stream_capture.db"
    with caplog.at_level(logging.INFO, logger="stream_spine"):
        CaptureWriter(new)
    assert _schema(new)[0] == newest
    assert not [r for r in caplog.records if "schema change" in r.getMessage()]
    old = tmp_path / "old" / "stream_capture.db"
    _as_before_the_changes(old)
    assert _schema(old) == (0, _schema(old)[1], 1)
    assert unread <= _schema(old)[1], "INDUCED: both are there before the start"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="stream_spine"):
        CaptureWriter(old)
    version, names, rows = _schema(old)
    assert (version, rows) == (newest, 1)
    assert not unread & names, "change 1 drops both"
    assert _schema(new)[1] == names, "an old database ends with a new one's indexes"
    assert _columns(old) == _columns(new), "an old database ends with a new one's columns"
    assert [r.getMessage() for r in caplog.records if "schema change" in r.getMessage()] == [
        f"stream writer: schema change {n} run" for n in range(1, newest + 1)
    ]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="stream_spine"):
        CaptureWriter(old)
    assert not [r for r in caplog.records if "schema change" in r.getMessage()]
    assert _schema(old) == (newest, names, 1)


def test_a_schema_change_that_fails_leaves_the_database_as_it_was(tmp_path):
    """INDUCED: a change whose second statement SQLite refuses, after one that holds.

    The change before it stays, the failed one's first statement is undone with it, the version
    is the last change that held, SQLite's own error is raised, and the writer's connection
    refuses a drop again.
    """
    db = tmp_path / "stream_capture.db"
    _as_before_the_changes(db)
    before = _schema(db)
    changes = (
        ("CREATE INDEX idx_held ON stream_news_raw(schwab_ts)",),
        ("DROP INDEX idx_snr_sym_ts", "CREATE INDEX idx_held ON stream_news_raw(schwab_ts)"),
    )
    with closing(writer_connection(db)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="idx_held already exists"):
            _schema_brought_current(conn, new=False, changes=changes)
        assert not conn.in_transaction
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            conn.execute("DROP INDEX idx_held")
    assert _schema(db) == (1, before[1] | {"idx_held"}, 1)


def test_a_start_killed_inside_a_schema_change_leaves_it_to_the_next_start(tmp_path):
    """INDUCED: the process ends (os._exit) between a change's statement and its commit.

    A child runs the real change 1 with a statement added after its drops that ends the process,
    as a crash or a kill would. The database is as it was (no change held, both indexes, its
    row); the next start runs the change whole.
    """
    db = tmp_path / "stream_capture.db"
    _as_before_the_changes(db)
    before = _schema(db)
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "import stream_spine\n"
        "conn = stream_spine.writer_connection(Path(sys.argv[1]))\n"
        "conn.create_function('ended', 0, lambda: os._exit(3))\n"
        "changes = ((*stream_spine.SCHEMA_CHANGES[0], 'SELECT ended()'),)\n"
        "stream_spine._schema_brought_current(conn, new=False, changes=changes)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code, str(db)],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 3, done.stderr
    assert _schema(db) == before, "nothing of the change is in the database"
    CaptureWriter(db)
    version, names, rows = _schema(db)
    assert (version, rows) == (len(SCHEMA_CHANGES), 1)
    assert not {"idx_complete_chain_captures_latest", "idx_snr_sym_ts"} & names


def test_a_database_a_newer_program_wrote_is_refused_unchanged(tmp_path):
    """INDUCED: a database holding one schema change more than this program knows.

    Its columns may carry names this program does not write, so the start is refused with both
    numbers, and the database is as it was.
    """
    db = tmp_path / "stream_capture.db"
    CaptureWriter(db)
    newer = len(SCHEMA_CHANGES) + 1
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(f"PRAGMA user_version = {newer}")
    before = _schema(db)
    with pytest.raises(
        SchemaNewerError,
        match=f"holds schema change {newer}; this program knows {len(SCHEMA_CHANGES)}",
    ):
        CaptureWriter(db)
    assert _schema(db) == before


#: production's stream in its real proportions: every message received 2026-10-05 14:00:00-14:00:03
#: CT, as Schwab sent it (7,420 option quotes, 152 equity quotes, 12 books; read-only from
#: stream_capture.db, provenance in the file)
_MIX = json.loads(
    (Path(__file__).parent / "fixtures" / "real_stream_mix_2026_10_05_1400ct.json").read_text(
        encoding="utf-8"
    )
)
_MIX_TABLES = {
    "stream_options_quotes_raw": "LEVELONE_OPTIONS",
    "stream_quotes_raw": "LEVELONE_EQUITIES",
    "stream_book_raw": None,
}


def _mix_frames() -> list:
    """Return the mix as the wire carries it, one frame per message.

    Each is (service, the frame's JSON, its recorded receive time).
    """
    return [
        (
            m["service"],
            json.dumps({"content": [m["content"]], "timestamp": m["timestamp"]}),
            m["ts_recv"],
        )
        for m in _MIX["messages"]
    ]


def _mix_rows(db) -> int:
    return sum(_count(db, t) for t in _MIX_TABLES)


def _pages_for_the_mix(db, *, indexes: bool) -> int:
    """Count the database pages the writer writes for one copy of the mix (_MIX).

    Written through the daemon's handlers and bus, onto tables that already hold 8 copies of
    it: the WAL frames the burst adds, a reader holding its snapshot from before so no
    checkpoint resets the WAL. `indexes` False: the mix's tables without their indexes, the
    rows' own pages.
    """
    writer = CaptureWriter(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        for table in [] if indexes else _MIX_TABLES:
            for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=?", (table,)
            ):
                conn.execute(f"DROP INDEX {name}")
        for copy in range(8):  # each copy received earlier, in order
            for m in _MIX["messages"]:
                key = m["content"]["key"].upper()
                at = m["ts_recv"] - 3.0 * (8 - copy)
                kind, msg = connection.bus_message(
                    m["service"], key, m["content"], m["timestamp"], at
                )
                writer.insert(f"{kind}.{key}", msg, conn=conn)
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute(
            "PRAGMA user_version = 1"
        )  # one page in the WAL, which the reader's snapshot needs
    reader = sqlite3.connect(db, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT 1 FROM stream_options_quotes_raw LIMIT 1").fetchall()
    wal = db.with_name(db.name + "-wal")
    before = wal.stat().st_size if wal.exists() else 0

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        for service, frame, received in _mix_frames():
            connection._publisher(service, bus, health)(json.loads(frame), received)
        await until(
            lambda: _mix_rows(db) == 9 * sum(_MIX["counts"][t] for t in _MIX_TABLES), seconds=60.0
        )
        stop.set()
        await task

    asyncio.run(go())
    frames = (wal.stat().st_size - before) // (
        page + 24
    )  # each WAL frame: a 24-byte header and a page
    reader.close()
    return frames


def test_the_indexes_add_no_more_pages_than_the_rows_they_index(tmp_path):
    """The indexes of the mix's tables add no more pages than the rows they index.

    The pages the indexes add for one copy of production's mix are no more than the pages of
    the rows themselves (an index by symbol puts each of the mix's 3,000-odd
    option symbols on a page of its own, one written per row).
    """
    rows = _pages_for_the_mix(tmp_path / "rows" / "stream_capture.db", indexes=False)
    indexed = _pages_for_the_mix(tmp_path / "indexed" / "stream_capture.db", indexes=True)
    assert indexed - rows <= rows, (
        f"the indexes wrote {indexed - rows} pages for {rows} pages of rows"
    )


def test_the_record_says_the_megabytes_beside_the_messages_they_are_the_memory_of(tmp_path):
    """INDUCED: a writer behind, the captured quotes handed to it and none taken yet.

    Its thread is not started, so every quote is queued and none waits for the database. The
    held count is every message in memory; the megabytes are the memory of those waiting for the
    database (held_bytes), so they are said beside that count, never beside the held one: 0 MB
    for the queued quotes read "held in memory: N messages, 0.0 MB" before.
    """
    writer = CaptureWriter(tmp_path / "stream_capture.db", batch_rows=1, batch_sec=0.01)

    async def go():
        bus, health = MessageBus(), HealthRegistry()
        sub = bus.subscribe("", policy=LOG)
        _publish_options(bus, health, _EVENTS)
        while not sub.queue.empty():
            writer._hand(await sub.get())

    asyncio.run(go())
    s = writer.status()
    assert s["held"] == s["queue_depth"] > 0
    assert (s["waiting"], s["held_bytes"]) == (0, 0)
    assert f"held in memory: {s['held']} messages (0 waiting for the database, 0.0 MB)" in s["line"]


@pytest.mark.parametrize("rep", range(6))
def test_the_hold_cap_holds_the_waiting_messages_memory_to_its_size(tmp_path, rep):
    """The cap counts each held message's memory once, when it is held.

    INDUCED CONDITIONS: the
    production mix (_MIX) is published once and written; then another connection holds the
    write lock while the mix arrives three more times, each frame decoded from its JSON as the
    stream decodes it, through the daemon's handler for its service, against a writer whose cap
    is 4 MB of memory (an input, STAND-IN for about 2 GB). tracemalloc runs from before the first
    publish. The hold fills its cap to within 5%, the memory it takes by tracemalloc is within 5%
    of what the writer counted, the rest spills, and every message reaches the database once the
    lock is released.
    """
    memory = 4_000_000
    frames = _mix_frames()
    n = len(frames)
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.1, hold_cap_bytes=memory)
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        handlers = {s: connection._publisher(s, bus, health) for s in {s for s, _f, _t in frames}}

        async def publish() -> None:
            for i, (service, frame, at) in enumerate(frames):  # each at its recorded receive time
                handlers[service](json.loads(frame), at)
                if i % 500 == 0:
                    await asyncio.sleep(0)

        # each symbol's current record on the bus exists before the hold, traced, so the records
        # that replace it during the hold count only their difference
        tracemalloc.start(6)
        await publish()
        await until(lambda: _mix_rows(db) == n, seconds=30.0)
        # the writer's thread lets go of a round after its commit: the base is read once it has
        await until(lambda: writer.status()["rows_written"] == n and not writer._round, 30.0)
        holder.execute("BEGIN IMMEDIATE")
        base = tracemalloc.get_traced_memory()[0]
        for _ in range(3):
            await publish()

        def all_held() -> bool:
            s = writer.status()
            return (
                s["queue_depth"] == 0
                and s["spill"] is not None
                and s["spill"]["messages"] + s["waiting"] == 3 * n
            )

        await until(all_held, seconds=60.0)
        held_memory = tracemalloc.get_traced_memory()[0] - base
        snaps.append(tracemalloc.take_snapshot())
        tracemalloc.stop()
        during = writer.status()
        holder.execute("COMMIT")
        await until(
            lambda: writer.status()["spill"] is None and _mix_rows(db) == 4 * n, seconds=120.0
        )
        stop.set()
        await task
        return held_memory, during

    snaps: list[tracemalloc.Snapshot] = []
    try:
        held_memory, during = asyncio.run(go())
    finally:
        holder.close()
    grew = "\n".join(
        f"{s.size:,} B {s.count:,} blocks\n    " + "\n    ".join(s.traceback.format(limit=6))
        for s in snaps[0].statistics("traceback")[:14]
    )

    assert _spill(during)["messages"] > 0, "the cap never engaged"
    assert 0.95 * memory <= during["held_bytes"] <= memory, (
        "the hold stopped short of its cap, or passed it"
    )
    assert abs(held_memory - during["held_bytes"]) <= 0.05 * held_memory, (
        f"the hold took {held_memory:,} bytes; the writer counted {during['held_bytes']:,}\n{grew}"
    )
    assert (
        f"({during['waiting']} waiting for the database, {during['held_bytes'] / 1e6:.1f} MB)"
        in during["line"]
    )
    assert {t: _count(db, t) for t in _MIX_TABLES} == {
        t: 4 * c for t, c in _MIX["counts"].items() if t in _MIX_TABLES
    }
    pytest.fail(f"DIAG rep {rep}: held {held_memory:,} counted {during['held_bytes']:,}\n{grew}")


class _Held(dict):
    """A bus message the writer reads as the dict it is, which a test can hold weakly."""


def test_a_message_spilled_to_disk_leaves_memory_as_it_is_spilled(tmp_path):
    """A held message is in memory only while the writer holds it there, never after its spill.

    INDUCED CONDITIONS: the production mix (_MIX), each frame decoded as the stream decodes it
    and published on the bus, is queued for the writer before its thread starts, so its first
    round is the whole mix; another connection holds the write lock, and the writer waits 30 s
    (retry_sec, an input) before it tries again. Its cap (100 kB, an input) holds the first
    messages in memory and spills the rest. During that wait each spilled message is freed (a
    weak reference to it reads None) and each held in memory is alive; once the lock is
    released, every message reaches the database once.
    """
    frames = _mix_frames()
    n = len(frames)
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(
        db, batch_rows=n, timeout_sec=0.05, retry_sec=30.0, hold_cap_bytes=100_000
    )
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)

    async def go() -> tuple[list[bool], WriterStatus]:
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        published = bus.subscribe("", policy=LOG)
        handlers = {s: connection._publisher(s, bus, health) for s in {s for s, _f, _t in frames}}
        for service, frame, at in frames:
            handlers[service](json.loads(frame), at)

        def queued(topic: str, msg: dict[str, Any]) -> weakref.ref[_Held]:
            """Queue a copy of `msg` for the writer, whose queue holds its only reference."""
            held = _Held(msg)
            writer._q.put((topic, held))
            return weakref.ref(held)

        refs: list[weakref.ref[_Held]] = []
        for _ in range(n):
            topic, msg = await published.get()
            refs.append(queued(topic, msg))
        holder.execute("BEGIN IMMEDIATE")
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))

        def all_held() -> bool:
            s = writer.status()
            return (
                s["state"] == "blocked"
                and s["spill"] is not None
                and s["spill"]["messages"] + s["waiting"] == n
            )

        await until(all_held, seconds=30.0)
        during = writer.status()
        alive = [r() is not None for r in refs]
        holder.execute("COMMIT")
        stop.set()  # the stop ends the wait; what is held is written first
        await task
        return alive, during

    try:
        alive, during = asyncio.run(go())
    finally:
        holder.close()

    in_memory, spilled = during["waiting"], _spill(during)["messages"]
    assert in_memory > 0 and spilled > 0 and in_memory + spilled == n
    assert alive[:in_memory] == [True] * in_memory, "a message held in memory was lost"
    assert alive[in_memory:] == [False] * spilled, (
        f"{sum(alive[in_memory:])} of {spilled} messages on disk were still in memory"
    )
    assert _mix_rows(db) == n


class _Held(dict):
    """A bus message the writer reads as the dict it is, which a test can hold weakly."""


def test_a_message_spilled_to_disk_leaves_memory_as_it_is_spilled(tmp_path):
    """A held message is in memory only while the writer holds it there, never after its spill.

    INDUCED CONDITIONS: the production mix (_MIX), each frame decoded as the stream decodes it
    and published on the bus, is queued for the writer before its thread starts, so its first
    round is the whole mix; another connection holds the write lock, and the writer waits 30 s
    (retry_sec, an input) before it tries again. Its cap (100 kB, an input) holds the first
    messages in memory and spills the rest. During that wait each spilled message is freed (a
    weak reference to it reads None) and each held in memory is alive; once the lock is
    released, every message reaches the database once.
    """
    frames = _mix_frames()
    n = len(frames)
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(
        db, batch_rows=n, timeout_sec=0.05, retry_sec=30.0, hold_cap_bytes=100_000
    )
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)

    async def go() -> tuple[list[bool], WriterStatus]:
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        published = bus.subscribe("", policy=LOG)
        handlers = {s: connection._publisher(s, bus, health) for s in {s for s, _f, _t in frames}}
        for service, frame, at in frames:
            handlers[service](json.loads(frame), at)

        def queued(topic: str, msg: dict[str, Any]) -> weakref.ref[_Held]:
            """Queue a copy of `msg` for the writer, whose queue holds its only reference."""
            held = _Held(msg)
            writer._q.put((topic, held))
            return weakref.ref(held)

        refs: list[weakref.ref[_Held]] = []
        for _ in range(n):
            topic, msg = await published.get()
            refs.append(queued(topic, msg))
        holder.execute("BEGIN IMMEDIATE")
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))

        def all_held() -> bool:
            s = writer.status()
            return (
                s["state"] == "blocked"
                and s["spill"] is not None
                and s["spill"]["messages"] + s["waiting"] == n
            )

        await until(all_held, seconds=30.0)
        during = writer.status()
        alive = [r() is not None for r in refs]
        holder.execute("COMMIT")
        stop.set()  # the stop ends the wait; what is held is written first
        await task
        return alive, during

    try:
        alive, during = asyncio.run(go())
    finally:
        holder.close()

    in_memory, spilled = during["waiting"], _spill(during)["messages"]
    assert in_memory > 0 and spilled > 0 and in_memory + spilled == n
    assert alive[:in_memory] == [True] * in_memory, "a message held in memory was lost"
    assert alive[in_memory:] == [False] * spilled, (
        f"{sum(alive[in_memory:])} of {spilled} messages on disk were still in memory"
    )
    assert _mix_rows(db) == n


class _ArmedDefect(dict):
    """STAND-IN for a defect in the writer that shows only once armed.

    Before, its row builds as the captured TSLA quote's; after, its row builder raises
    RuntimeError.
    """

    def __init__(self, armed: threading.Event, *args):
        super().__init__(*args)
        self.armed = armed

    def __getitem__(self, key):
        if key == "content" and self.armed.is_set():
            raise RuntimeError("a defect in the writer")
        return dict.__getitem__(self, key)


def test_a_writer_that_dies_with_a_spill_file_lists_it_and_counts_its_messages(tmp_path):
    """INDUCED CONDITIONS: the write lock held while an _ArmedDefect message and 12 quotes arrive.

    The _ArmedDefect message comes first, held in memory, then the 12 captured option quotes,
    against a cap that holds it and a few
    quotes, so the rest spill; then the defect is armed and the writer ends on it at its next
    try. The Record reads DEAD; the spill file stays, listed as left on disk with its message
    count and size; not recorded counts only what memory held, not what is in the file.
    """
    db = tmp_path / "stream_capture.db"
    armed = threading.Event()
    defect = _ArmedDefect(
        armed,
        verbatim_msg(
            key="TSLA", src="schwab_stream", ts_recv=_TSLA["ts_recv"], content=_TSLA["content"]
        ),
    )
    writer = CaptureWriter(
        db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1, hold_cap_bytes=16_000
    )  # the TSLA quote (about 10 KB) and a few option quotes
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        bus.publish("quote.TSLA", defect)
        _publish_options(bus, health, _EVENTS)

        def all_held() -> bool:
            s = writer.status()
            return (
                s["spill"] is not None and s["spill"]["messages"] + s["waiting"] == len(_EVENTS) + 1
            )

        await until(all_held)
        held = writer.status()
        armed.set()
        await until(lambda: writer.status()["state"] == "dead")
        dead = writer.status()
        stop.set()
        await task
        return held, dead

    try:
        held, dead = asyncio.run(go())
    finally:
        holder.execute("COMMIT")
        holder.close()

    spilled = _spill(held)
    assert dead["state"] == "dead" and dead["error"] == "RuntimeError: a defect in the writer"
    assert dead["line"].startswith("DEAD · ")
    assert dead["left_on_disk"] == [
        {
            "path": spilled["path"],
            "messages": spilled["messages"],
            "bytes": spilled["bytes"],
            "written_back": 0,
        }
    ]
    assert Path(spilled["path"]).exists() and dead["spill"] is None
    assert dead["unrecorded"] == held["waiting"], (
        "messages still in the spill file counted not recorded"
    )
    assert (
        f"left on disk: {Path(spilled['path']).name} ({spilled['messages']} messages, "
        f"{spilled['bytes']:,} bytes, 0 written back)"
    ) in dead["line"]


class _CutShortDisk(io.FileIO):
    """STAND-IN for a disk that fills partway through a spill record, under the file's handle.

    It is the spill file's own descriptor, `real`'s, opened again: its next write takes `taken`
    bytes of what it is given, and every write after that is refused (ENOSPC); its seek and
    truncate are the file's.
    """

    def __init__(self, real: io.FileIO, taken: int) -> None:
        super().__init__(real.fileno(), "w", closefd=False)
        self.taken: int | None = taken

    def write(self, b: Buffer, /) -> int:
        if self.taken is None:
            raise OSError(errno.ENOSPC, "No space left on device")
        taken, self.taken = self.taken, None
        return super().write(bytes(memoryview(b)[:taken]))


def test_a_spill_record_the_disk_refuses_partway_leaves_no_gap_before_the_next(tmp_path):
    """INDUCED CONDITION: the disk takes 10 bytes of the second spill record, then refuses.

    The refused record is cut away (the writer counts it lost); when the disk takes writes again,
    the third record lands right after the first. Read back, the file holds the first and the
    third captured option quotes, whole and in order, and its length is the two records'.
    """
    items = []
    for e in _EVENTS[:3]:
        kind, msg = connection.bus_message(
            "LEVELONE_OPTIONS", _CONTRACT, e["content"], None, e["ts_recv"]
        )
        items.append((f"{kind}.{_CONTRACT}", msg))
    spill = stream_spine._NewSpill.new(tmp_path / "stream_capture.db", 1000, 1)
    spill.append(stream_spine._spill_record(items[0]))
    real = spill.out
    spill.out = _CutShortDisk(real, 10)
    with pytest.raises(OSError):
        spill.append(stream_spine._spill_record(items[1]))
    spill.out = real
    spill.append(stream_spine._spill_record(items[2]))
    spill.close()
    found = stream_spine._Spill.found(spill.path, 0)
    try:
        read = [item for item, _end in found.read(10, 0.0)]
    finally:
        found.close()
    assert read == [(t, json.loads(json.dumps(m))) for t, m in (items[0], items[2])]
    assert spill.path.stat().st_size == spill.size


def test_a_damaged_spill_record_is_kept_as_sent_and_every_record_after_it_is_written(tmp_path):
    """INDUCED CONDITIONS: as in the spill tests, with the last spill record damaged in place.

    While the lock is held, the spill file's last record is damaged in place (its last two JSON
    bytes overwritten with 0xFF; STAND-IN for a damaged disk), then one more quote received,
    which the same spill file takes after it. On release memory is written, then every spill
    record in order: the damaged one kept as sent in stream_write_failures with where and why,
    the quote after it written; the file is deleted and the writer goes on recording.
    """
    db = tmp_path / "stream_capture.db"
    writer = _small_cap_writer(db)
    holder = _locked(db)

    async def go():
        stop = asyncio.Event()
        bus, health, daemon, task, during = await _spilled(writer, stop)
        path = Path(during["spill"]["path"])
        await asyncio.to_thread(_damage, path, during["spill"]["bytes"] - 2, b"\xff\xff")
        last = _last_record_start(path, during["spill"]["bytes"])  # the lengths are not damaged
        _publish_options(bus, health, _EVENTS[:1])  # behind the damaged record
        await until(lambda: _spill(writer.status())["messages"] == _spill(during)["messages"] + 1)
        holder.execute("COMMIT")
        await until(
            lambda: (
                _count(db, "stream_options_quotes_raw") == len(_EVENTS)
                and writer.status()["spill"] is None
            )
        )
        after = _writer(_beat(daemon))
        stop.set()
        await task
        return during, after, last

    try:
        during, after, last = asyncio.run(go())
    finally:
        holder.close()

    path = Path(during["spill"]["path"])
    stored = _stored_quotes(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        kept = conn.execute(
            "SELECT refused_topic, write_error FROM stream_write_failures"
        ).fetchall()
    assert stored == [e["content"] for e in _EVENTS[:-1]] + [_EVENTS[0]["content"]], (
        "not every good record, in order, the one received after the damaged record included"
    )
    assert [t for t, _e in kept] == ["spill"]
    assert kept[0][1].startswith(
        f"{path.name}: the record at byte {last} does not decode, kept as its bytes"
    )
    assert not path.exists(), "the written-back spill file was kept"
    assert (after["state"], after["spill"], after["failures"]) == ("recording", None, 1)


def test_spill_files_left_beside_the_database_are_written_back_at_start(tmp_path):
    """INDUCED CONDITION: a writer stopped while the database was locked leaves spill files.

    Its held messages are in spill files (memory's file, named for when the block began, then
    the spill file). A new writer on the same database writes them back when it runs, oldest
    file first: every quote once, in arrival order, with the receipt time it was received at,
    then what arrives after; each file is deleted once its rows are committed.
    """
    db = tmp_path / "stream_capture.db"
    first = CaptureWriter(
        db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1, hold_cap_bytes=_SMALL_CAP
    )
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    received: list = []

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        daemon.writer = first
        sub = bus.subscribe("", policy=LOG)
        seen = bus.subscribe("optquote.", policy=LOG)  # the receipt times as published
        task = asyncio.create_task(first.run(sub, stop=stop))
        await _held_past_the_cap(first, bus, health, daemon)
        while not seen.queue.empty():
            received.append((await seen.get())[1]["ts_recv"])
        stop.set()
        await task

    try:
        asyncio.run(go())
    finally:
        holder.execute("COMMIT")
        holder.close()
    left = first.status()["left_on_disk"]
    assert sum(k["messages"] for k in left) == len(_EVENTS) and len(left) == 2
    assert _count(db, "stream_options_quotes_raw") == 0

    async def restart():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        second = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        task = asyncio.create_task(second.run(bus.subscribe("", policy=LOG), stop=stop))
        await until(lambda: second.status()["spill"] is None)
        _publish_options(bus, health, _EVENTS[:1])  # arrives after the restart
        await until(lambda: _count(db, "stream_options_quotes_raw") == len(_EVENTS) + 1)
        stop.set()
        await task
        return second.status()

    after = asyncio.run(restart())

    with closing(sqlite3.connect(db)) as conn, conn:
        stored = [
            (ts, json.loads(content))
            for ts, content in conn.execute(
                "SELECT ts_recv, content FROM stream_options_quotes_raw ORDER BY rowid"
            )
        ]
        assert conn.execute("SELECT COUNT(*) FROM stream_spill_progress").fetchone()[0] == 0
    assert [item for _ts, item in stored] == [e["content"] for e in _EVENTS] + [
        _EVENTS[0]["content"]
    ], "not every left quote once, in arrival order, before what arrived after the restart"
    assert [ts for ts, _item in stored[: len(_EVENTS)]] == received, (
        "a receipt time changed in the write-back"
    )
    assert not any(Path(k["path"]).exists() for k in left), (
        "a spill file outlived its committed write-back"
    )
    assert (after["spill"], after["left_on_disk"], after["lost"]) == (None, [], 0)


def test_a_stop_while_the_database_refuses_writes_ends_the_writer_without_waiting_to_retry(
    tmp_path,
):
    """INDUCED CONDITION: another connection holds the write lock through the stop.

    The writer tries a refused write again after retry_sec, here 60 s (an input). The stop, made
    while it reads blocked, ends it with no wait for that try: every captured quote is left on
    disk beside the database, for the next start.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=60.0)
    holder = _locked(db)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        _publish_options(bus, health, _EVENTS)
        await until(lambda: writer.status()["state"] == "blocked")
        stop.set()
        await asyncio.wait_for(task, timeout=10)

    try:
        asyncio.run(go())
    finally:
        holder.close()
    left = writer.status()["left_on_disk"]
    assert writer.status()["state"] == "stopped"
    assert sum(k["messages"] for k in left) == len(_EVENTS)
    assert all(Path(k["path"]).exists() and Path(k["path"]).parent == db.parent for k in left)


def test_the_clean_stop_writes_what_the_daemon_holds_to_spill_files_before_it_ends(tmp_path):
    """The daemon's clean stop (launch.py stop) writes what it holds to spill files.

    Its stop request is made as capture.main makes it (program_lock.StopRequest, beside the lock
    it takes), set by launch.py's own call (program_lock.ask_to_stop) and taken by the program's
    one waiter (capture.stop_on_request), INDUCED CONDITION: while another connection holds the
    stream database's write lock and the captured option quotes are held in memory and the spill
    file. The daemon's stop is set, the writer it ends returns, and every quote is on disk in
    spill files beside the database.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(
        db, batch_rows=1, batch_sec=0.01, timeout_sec=0.2, retry_sec=0.1, hold_cap_bytes=_SMALL_CAP
    )
    holder = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    request = StopRequest(db)
    fd, lock = acquire_owner_lock(db)

    async def go():
        bus, health, stop = MessageBus(), HealthRegistry(), asyncio.Event()
        daemon = capture.Daemon(bus, health)
        daemon.writer = writer
        tasks = [
            asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop)),
            asyncio.create_task(capture.stop_on_request(stop, request)),
        ]
        await _held_past_the_cap(writer, bus, health, daemon)
        await asyncio.to_thread(ask_to_stop, db)
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=30)
        return stop.is_set()

    try:
        stopped = asyncio.run(go())
    finally:
        release_owner_lock(fd, lock)
        request.close()
        holder.execute("COMMIT")
        holder.close()
    left = writer.status()["left_on_disk"]
    assert stopped and writer.status()["state"] == "stopped"
    assert sum(k["messages"] for k in left) == len(_EVENTS), (
        "a held quote is not on disk after the clean stop"
    )
    assert all(Path(k["path"]).exists() and Path(k["path"]).parent == db.parent for k in left)
