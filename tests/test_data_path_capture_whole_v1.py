"""Schwab's chain -> the stored capture -> the console.

A capture is found whole or not at all, and it is stored before the console hears of its chain,
by the Recorder, the database's one writer (CaptureWriter.store_capture): while the database
refuses writes it is held and written once it takes them, the chain meanwhile going to the
console as no capture, and again as the capture once the Recorder commits it
(ChainSweep.publish_held); a dead writer writes none, and one lost or not recorded is refused,
never left held. MRVL's real chain, every expiry.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import stat
import sys
import threading
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import NoReturn

import pytest

import calibration.complete_chain_capture as cch
import server
from app.market_data.schwab.streaming import capture
from app.options.order_flow import streaming as ofs
from db import last_capture_per_day
from feed import chain_sweep as cs
from option_contract import flatten_chain_contracts
from state import capture_store
from stream_spine import (
    CAPTURE_HELD,
    CAPTURE_REFUSED,
    CAPTURE_STORED,
    LOG,
    CaptureWriter,
    HealthRegistry,
    MessageBus,
    StoredFirst,
    refuses_every_write,
    store_capture_message,
    verbatim_msg,
    writer_connection,
)
from tests.feed_live_helper import run_to_its_stop
from tests.shared_helpers import until
from tests.test_data_path_writer_failures_v1 import _TSLA, _count, _Defect, _failures
from time_et import ET, ct_label

#: after MRVL's option close (16:00 ET): the day's close capture
_BEGUN = datetime(2026, 9, 30, 16, 1, 57, tzinfo=ET).timestamp()
#: MRVL's option close that day, the window the capture is of
_CLOSE = datetime(2026, 9, 30, 16, 0, tzinfo=ET).timestamp()
#: INDUCED: the sweep's wait for a capture's commit, short, so a test holds the database's write
#: lock past it at once (production's is chain_sweep.CAPTURE_WAIT_SEC)
_WAIT = 0.5
_MRVL = flatten_chain_contracts(
    json.loads(
        (
            Path(__file__).resolve().parent
            / "fixtures"
            / "real_mrvl_full_chain_vs_strike_window.json"
        ).read_text(encoding="utf-8")
    )["full"]
)


def _chain(started: float = _BEGUN) -> cs._Chain:
    """Inside a capture window, each contract with the sweep's mark that no quote came back."""
    by_expiry: dict[str, list[dict]] = {}
    for ct in _MRVL:
        by_expiry.setdefault(ct["expirationDate"][:10], []).append({**ct, "greeksTime": None})
    assert len(by_expiry) > 1
    return cs._Chain("MRVL", started, dict.fromkeys(by_expiry), contracts_by_expiry=by_expiry)


def _sweep(tmp_path, publish, writer: CaptureWriter) -> cs.ChainSweep:
    """Return the daemon's sweep of MRVL after its close, on `writer`, the daemon's one database."""
    sqlite3.connect(tmp_path / "ed_console.db").close()  # the daemon's database exists
    return cs.ChainSweep(
        tmp_path / "ed_console.db",
        ["MRVL"],
        publish,
        clock=lambda: _BEGUN,
        failures=writer,
        streamed=lambda _symbol: None,
        capture_wait_sec=_WAIT,
    )


def _no_sign_in() -> NoReturn:
    raise ConnectionError("this test holds no Schwab sign-in: the sweep asks Schwab for nothing")


def _one_pass(sweep: cs.ChainSweep) -> None:
    """Run one pass of the sweep's loop (work), on this thread.

    The pass holds no Schwab sign-in (waits), so it asks Schwab for nothing; it takes the
    Recorder's answers for the held captures first (publish_held).
    """
    stop = threading.Event()

    def client() -> NoReturn:
        stop.set()  # the loop ends after this pass
        _no_sign_in()

    sweep.work(client, stop)


def _until_counted(writer: CaptureWriter, counter: str) -> None:
    """Wait on this thread, up to 10 s, until the Recorder's `counter` has counted one message."""
    pause = threading.Event()
    for _ in range(200):
        if writer.status()[counter]:
            return
        pause.wait(0.05)
    raise AssertionError(f"the Recorder counted nothing as {counter} in 10 s")


def _hold_write_lock(db, most: float = 10.0) -> tuple[threading.Event, threading.Thread]:
    """INDUCED CONDITION: another connection takes the database's write lock and holds it.

    Until the event returned is set, as a backup or a second writer would, or `most` seconds have
    passed; with it, the thread holding it.
    """
    release, held = threading.Event(), threading.Event()

    def hold() -> None:
        other = sqlite3.connect(str(db))
        try:
            other.execute("BEGIN EXCLUSIVE")
            held.set()
            release.wait(most)
            other.commit()
        finally:
            other.close()

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert held.wait(10)
    return release, holder


def _stored(db) -> list:
    return [c for capture in last_capture_per_day(db, "MRVL", 1) for c in capture.capture_contracts]


def _refuse(db, expiry: str) -> None:
    """Induced test condition: a trigger refuses this expiry, as a locked or full database would."""
    CaptureWriter(db)  # the database as the Recorder makes it at its start
    refuse_rows(db, "complete_chain_captures", f"NEW.expiry = '{expiry}'")


def refuse_rows(db, table: str, when: str) -> None:
    """INDUCED CONDITION: a trigger refuses each new row of `table` that `when` is true of."""
    conn = sqlite3.connect(db)
    conn.execute(
        f"CREATE TRIGGER refuse BEFORE INSERT ON {table} "
        f"WHEN {when} BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    conn.commit()
    conn.close()


def test_a_capture_the_database_refuses_partway_is_kept_and_leaves_nothing_stored(tmp_path):
    """The expiries before the refused one are not left standing as the day's capture.

    And the chain still reaches the console, and the Recorder keeps the capture as sent.
    """
    db = tmp_path / "ed_console.db"
    published: list = []
    sweep = _sweep(tmp_path, lambda topic, _msg: published.append(topic), CaptureWriter(db))
    chain = _chain()
    _refuse(db, list(chain.contracts_by_expiry)[-1])
    sweep.deliver(chain)
    assert published
    assert last_capture_per_day(db, "MRVL", 1) == []
    with closing(sqlite3.connect(db)) as read, read:
        kept = read.execute(
            "SELECT refused_topic, refused_message FROM stream_write_failures"
        ).fetchall()
    assert [topic for topic, _msg in kept] == ["capture.MRVL"]
    assert json.loads(kept[0][1])["ts_utc"] == _BEGUN


def test_a_capture_sqlite_answers_full_is_refused_as_every_write_with_sqlites_own_error(tmp_path):
    """INDUCED CONDITION: SQLite full by its page limit on the Recorder's own connection.

    MRVL's capture is written in an open batch after the captured TSLA quote. SQLite answers a
    full database by rolling back the whole transaction when it must (sqlite.org
    lang_transaction, Response To Errors Within A Transaction), and it does here: the quote's row
    is gone with it. So the error that reaches the writer is SQLite's own, which refuses every
    write: the writer holds the batch and writes it again. Never "no such savepoint" from undoing
    the capture's part, an error the writer reads as the capture's own, keeping it as sent and
    counting the quote written.
    """
    db = tmp_path / "stream_capture.db"
    writer = CaptureWriter(db)
    quote = verbatim_msg(
        key="TSLA", src="schwab_stream", ts_recv=_TSLA["ts_recv"], content=_TSLA["content"]
    )
    with closing(writer_connection(db)) as conn:
        (pages,) = conn.execute("PRAGMA page_count").fetchone()
        conn.execute(f"PRAGMA max_page_count = {pages}")
        conn.execute("BEGIN")
        assert writer.insert("quote.TSLA", quote, conn=conn) is not None
        with pytest.raises(sqlite3.OperationalError) as full:
            store_capture_message(conn, _capture())
        assert conn.in_transaction is False  # SQLite rolled the batch back itself
        conn.execute("BEGIN")
        assert writer.insert("quote.TSLA", quote, conn=conn) is not None
        with pytest.raises(sqlite3.OperationalError) as through_the_writer:
            writer.insert("capture.MRVL", _capture(), conn=conn)
        assert conn.in_transaction is False
    for error in (full.value, through_the_writer.value):
        assert (error.sqlite_errorcode, refuses_every_write(error)) == (sqlite3.SQLITE_FULL, True)
    assert _count(db, "stream_quotes_raw") == 0
    assert _failures(db) == []


def test_the_console_hears_of_a_chain_after_its_capture_is_stored(tmp_path):
    """A read on the chain's arrival finds the capture it belongs to, whole.

    Committed in its wait, the chain is published once, as the capture: the sweep's next pass
    publishes nothing more, so the console keeps it once.
    """
    db = tmp_path / "ed_console.db"
    stored_at_each_message: list = []
    published: list = []

    def publish(topic, msg) -> None:
        stored_at_each_message.append(len(_stored(db)))
        published.append((topic, msg))

    sweep = _sweep(tmp_path, publish, CaptureWriter(db))
    chain = _chain()
    sweep.deliver(chain)
    assert set(stored_at_each_message) == {len(chain.contracts())}
    _one_pass(sweep)
    parts = [m for topic, m in published if topic == "chain.MRVL"]
    assert [(m["part"], m["capture"]) for m in parts] == [
        (i, True) for i in range(parts[0]["parts"])
    ], "every part once, as the capture"


def test_a_chain_in_a_window_whose_capture_is_stored_goes_to_the_console_as_no_capture(tmp_path):
    """The program restarted after the close, its window's capture stored before the restart.

    MRVL's chain asked again in that window is no capture: the capture stored is the one its
    window keeps, read from the database by the restarted program, and nothing is written again.
    """
    db = tmp_path / "ed_console.db"
    writer = CaptureWriter(db)
    _sweep(tmp_path, lambda _topic, _msg: None, writer).deliver(_chain())
    capture_store.clear()  # the restarted program holds no capture until it reads its database
    published: list = []
    again = _sweep(tmp_path, lambda topic, msg: published.append((topic, msg)), writer)
    again.deliver(_chain(_BEGUN + 60))
    assert {m["capture"] for topic, m in published if topic == "chain.MRVL"} == {False}
    assert {c.chain_began_ts for c in last_capture_per_day(db, "MRVL", 1)} == {_BEGUN}


def test_a_chain_whose_history_cannot_be_read_goes_to_the_console_and_the_failure_is_kept(
    tmp_path, caplog
):
    """INDUCED CONDITION: the day before's capture stored with its chain damaged, not JSON.

    The sweep reads the ticker's captures before it stores the window's (newest_ts), and that
    read fails: MRVL's chain still goes to the console, as no capture, and the chain the history
    did not take is logged and kept by the Recorder with its error, as sent.
    """
    db = tmp_path / "ed_console.db"
    CaptureWriter(db)  # the database as the Recorder makes it at its start
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO complete_chain_captures (ticker, expiry, ts_utc, completeness_basis, "
            "chain_json) VALUES ('MRVL', '2026-10-02', ?, ?, 'not json')",
            (_BEGUN - 86400, cch.CAPTURE_BASIS),
        )
    published: list = []
    sweep = _sweep(tmp_path, lambda topic, msg: published.append((topic, msg)), CaptureWriter(db))
    with caplog.at_level(logging.WARNING, logger="chain_history"):
        sweep.deliver(_chain())
    assert {m["capture"] for topic, m in published if topic == "chain.MRVL"} == {False}
    with closing(sqlite3.connect(db)) as read, read:
        (kept,) = read.execute(
            "SELECT refused_topic, refused_message, write_error FROM stream_write_failures"
        )
    assert (kept[0], json.loads(kept[1])["chain_began_ts"]) == ("chain_history.MRVL", _BEGUN)
    assert kept[2].startswith("JSONDecodeError")
    warned = [r.getMessage() for r in caplog.records]
    assert [m for m in warned if m.startswith("chain history")] == [
        "chain history for MRVL not written, kept as delivered: " + kept[2]
    ]


def _capture(started: float = _BEGUN) -> cch.CaptureMessage:
    """MRVL's chain as the sweep hands it to the Recorder: every expiry, at no spot."""
    return cch.capture_message(
        "MRVL",
        started,
        (None, None),
        [
            cch.CaptureExpiry(expiry=e, underlyingPrice=None, expiry_contracts=cts, chains=None)
            for e, cts in _chain().contracts_by_expiry.items()
        ],
    )


def _symbols(db) -> list[str]:
    return sorted(c.symbol for c in _stored(db))


async def _running[T](writer: CaptureWriter, body: Callable[[CaptureWriter], T]) -> T:
    """Run `body(writer)` on a thread of its own while the writer runs; stop it after."""
    stop = asyncio.Event()
    task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))
    await asyncio.sleep(0)  # the writer starts, as the daemon starts it before its sweep
    assert writer.status()["state"] == "recording"
    try:
        return await asyncio.to_thread(body, writer)
    finally:
        stop.set()
        await task


def test_a_capture_no_one_waits_on_is_stored_whole(tmp_path):
    """MRVL's capture handed to the writer with no waiter, as a spill file's at the next start.

    No waiter outlives a restart, so a capture written back from a spill has none: it is stored
    whole, every expiry, and there is no one to tell.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db)
    writer._hand(("capture.MRVL", _capture()))
    run_to_its_stop(writer)
    assert writer.status()["state"] == "stopped"
    assert _symbols(db) == sorted(c["symbol"] for c in _MRVL), "every expiry, committed together"


def test_the_running_writer_commits_a_capture_whole_before_it_answers(tmp_path):
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db)

    def store(w: CaptureWriter) -> tuple[str, list[str]]:
        outcome = w.store_capture(_capture()).outcome(10.0)
        return outcome, _symbols(db)  # read the moment it answers, as the console would

    outcome, stored = asyncio.run(_running(writer, store))
    assert outcome == CAPTURE_STORED
    assert stored == sorted(c["symbol"] for c in _MRVL), "every expiry, committed together"


def test_a_capture_is_stored_with_the_recorders_batch_and_never_before_it(tmp_path):
    """While the Recorder says the capture is held, the database holds none of it.

    INDUCED CONDITION: the writer's batch is 60 s (an input; production's is 0.25 s), so MRVL's
    capture, the batch's first write, waits in the open batch past the sweep's wait. Read from
    another connection then, the database holds none of its rows; the stop commits the batch,
    and the capture is stored once.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db, batch_sec=60.0)

    def store(w: CaptureWriter) -> tuple[StoredFirst, str, list[str]]:
        told = w.store_capture(_capture())
        return told, told.outcome(0.5), _symbols(db)

    told, outcome, during = asyncio.run(_running(writer, store))
    assert (outcome, during) == (CAPTURE_HELD, [])
    assert told.outcome() == CAPTURE_STORED
    assert _symbols(db) == sorted(c["symbol"] for c in _MRVL)
    assert writer.status()["rows_written"] == 1, "the capture, written once"


def test_a_capture_the_database_does_not_take_in_time_is_held_and_written_after(tmp_path):
    """INDUCED CONDITION: another connection holds the database's write lock.

    The sweep's wait ends with the capture held (the chain goes to the console as no capture);
    once the lock is released the writer writes it, whole, once.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.05)
    release, holder = _hold_write_lock(db)

    def store(w: CaptureWriter) -> str:
        outcome = w.store_capture(_capture()).outcome(0.5)
        release.set()
        return outcome

    outcome = asyncio.run(_running(writer, store))  # the stop writes what is held, then returns
    holder.join(10)
    assert outcome == CAPTURE_HELD
    assert _symbols(db) == sorted(c["symbol"] for c in _MRVL)
    assert writer.status()["rows_written"] == 1, "the capture, written once"


def test_a_close_capture_held_past_its_wait_reaches_the_console_once_the_recorder_commits_it(
    tmp_path, caplog
):
    """The day's close values reach the console's captures without a restart.

    INDUCED CONDITION: another connection holds the database's write lock past the sweep's wait.
    MRVL's chain after its close is held by the Recorder: it goes to the console as no capture.
    Once the lock is released the Recorder commits it, and the sweep's next pass publishes the
    same chain again as the day's capture, on the daemon's bus as the daemon wires the sweep
    (capture.run_chains: loop.call_soon_threadsafe), through the console's reader
    (order_flow.streaming, server.FEED_CALLBACKS) to server._on_chain, which keeps it
    (state.capture_store). After the close no later chain is asked (ChainSweep.chain_due), so
    without that pass the console's newest capture stayed the day before until a restart.
    """
    db = tmp_path / "ed_console.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.05)
    assert capture_store.captures(db, "MRVL") == [], "the console's captures, read at its start"
    bus = MessageBus()
    published: list = []

    async def go() -> list:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        record = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        ofs.bind_daemon(capture.Daemon(bus, HealthRegistry(), []))  # as capture.run binds it
        assert ofs.start_order_flow_stream(**server.FEED_CALLBACKS)

        def publish(topic, msg) -> None:
            published.append((topic, msg))
            loop.call_soon_threadsafe(bus.publish, topic, msg)

        def sweep_thread() -> None:
            sweep = _sweep(tmp_path, publish, writer)
            release, holder = _hold_write_lock(db)
            sweep.deliver(_chain())  # its capture held past the wait
            _one_pass(sweep)  # still held: published no more
            release.set()
            holder.join(10)
            _until_counted(writer, "rows_written")  # the Recorder commits it
            _one_pass(sweep)

        try:
            await asyncio.sleep(0)  # the writer and the console's reader start
            await asyncio.to_thread(sweep_thread)
            await until(lambda: capture_store.captures(db, "MRVL") != [])
            return capture_store.captures(db, "MRVL")
        finally:
            ofs.stop_order_flow_stream()
            ofs.bind_daemon(None)
            stop.set()
            await record

    try:
        kept = asyncio.run(go())
    finally:
        server.chain_pricing.submit(lambda: None).result(timeout=120)
        server.stop_terrain_loop()  # drops what waits; MRVL's levels are this test's
    assert [c.chain_began_ts for c in kept] == [_BEGUN], (
        "the day's close capture, kept by the console"
    )
    assert sorted(c.symbol for c in kept[0].capture_contracts) == sorted(c["symbol"] for c in _MRVL)
    chains = [m for topic, m in published if topic == "chain.MRVL"]
    first, again = chains[: len(chains) // 2], chains[len(chains) // 2 :]
    assert [m["capture"] for m in first] == [False] * first[0]["parts"], "held: no capture"
    assert again == [{**m, "capture": True} for m in first], "the same chain, once, as the capture"
    assert writer.status()["rows_written"] == 1, "the capture, written once"
    warned = [r.getMessage() for r in caplog.records if r.name == "chain_history"]
    assert [m for m in warned if "close capture of MRVL" in m] == [
        f"close capture of MRVL for the close at {ct_label(_CLOSE)} not committed by the "
        f"Recorder in {_WAIT:g} s: held until it is, its chain going to the console as no "
        "capture meanwhile",
        f"close capture of MRVL for the close at {ct_label(_CLOSE)} committed by the Recorder "
        "0 s after its chain began: published to the console as the day's capture",
    ]


def test_a_close_capture_refused_after_its_wait_gives_its_window_to_the_next_chain(tmp_path):
    """INDUCED CONDITIONS: the write lock held past the wait, and a trigger refusing one expiry.

    MRVL's close capture is held past its wait, then refused once the lock is released: none of
    its rows written, kept as sent. The sweep's next pass gives its window back, as a capture
    refused in its wait does, so the window's next chain is stored as the day's capture and
    reaches the console as one.
    """
    db = tmp_path / "ed_console.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.05)
    _refuse(db, list(_chain().contracts_by_expiry)[-1])
    published: list = []

    def sweep_thread(w: CaptureWriter) -> None:
        sweep = _sweep(tmp_path, lambda topic, msg: published.append((topic, msg)), w)
        release, holder = _hold_write_lock(db)
        sweep.deliver(_chain())  # its capture held past the wait
        release.set()
        holder.join(10)
        _until_counted(w, "failures")  # the Recorder refuses it, kept as sent
        _one_pass(sweep)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP TRIGGER refuse")  # the database takes the capture again
        sweep.deliver(_chain(_BEGUN + 60))  # the window's next chain
        _until_counted(w, "rows_written")
        _one_pass(sweep)  # committed in its wait or after: it reaches the console once

    asyncio.run(_running(writer, sweep_thread))
    began = [
        (m["ts_recv"], m["capture"]) for t, m in published if t == "chain.MRVL" and not m["part"]
    ]
    assert [capture for ts, capture in began if ts == _BEGUN] == [False], "refused: no capture"
    after = [capture for ts, capture in began if ts == _BEGUN + 60]
    assert after[-1] is True and after.count(True) == 1, "the next chain, once as the capture"
    assert {c.chain_began_ts for c in last_capture_per_day(db, "MRVL", 1)} == {_BEGUN + 60}
    with closing(sqlite3.connect(db)) as read, read:
        kept = read.execute(
            "SELECT refused_topic, refused_message FROM stream_write_failures"
        ).fetchall()
    assert [(topic, json.loads(msg)["ts_utc"]) for topic, msg in kept] == [("capture.MRVL", _BEGUN)]


def _locked_for_reading(db) -> sqlite3.Connection:
    """INDUCED CONDITION: another connection holds `db` locked, so a read waits on it.

    The database in rollback-journal mode, under that connection's exclusive lock: the read of a
    ticker's stored captures (whole chains, read and decoded) takes as long as the lock is held.
    """
    other = sqlite3.connect(db, isolation_level=None)
    other.execute("PRAGMA journal_mode=DELETE")
    other.execute("BEGIN EXCLUSIVE")
    return other


def test_a_capture_kept_while_captures_load_waits_on_nothing_and_is_held(tmp_path):
    """INDUCED: MRVL's stored capture loads from a database another connection holds locked.

    Meanwhile the event loop keeps a capture for another ticker and the next day's for MRVL
    (its stored one, dated a day on): neither waits on the load (state.capture_store). Once the
    load lands, MRVL holds the capture kept during it beside the one it read.
    """
    db = tmp_path / "ed.db"
    assert CaptureWriter(db).store_capture(_capture()).outcome() == CAPTURE_STORED
    [stored] = last_capture_per_day(db, "MRVL", capture_store.CAPTURE_DAYS)
    next_day = (date.fromisoformat(stored.et_date) + timedelta(days=1)).isoformat()
    kept = replace(stored, et_date=next_day, chain_began_ts=stored.chain_began_ts + 86400)
    holder = _locked_for_reading(db)
    loader = threading.Thread(target=capture_store.captures, args=(db, "MRVL"), daemon=True)

    def keep_both() -> None:
        capture_store.keep("ZZOTHER", stored)
        capture_store.keep("MRVL", kept)

    async def meanwhile() -> bool:
        loader.start()
        await until(lambda: "MRVL" in capture_store._kept_while_loading, 10)  # it reads now
        keeper = threading.Thread(target=keep_both, daemon=True)
        keeper.start()
        await asyncio.to_thread(keeper.join, 5)
        return keeper.is_alive()

    try:
        waited = asyncio.run(meanwhile())
    finally:
        holder.execute("ROLLBACK")
        holder.close()
        loader.join(30)
    assert not waited, "keep waited on another load's read of the database"
    assert capture_store.captures(db, "MRVL") == [kept, stored]


def test_a_dead_writer_refuses_the_capture_and_counts_it_not_recorded(tmp_path):
    """INDUCED CONDITION: a _Defect message ends the writer thread before the capture comes."""
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db)

    async def go() -> tuple[str, int]:
        bus, stop = MessageBus(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        bus.publish(
            "quote.TSLA",
            _Defect(verbatim_msg(key="TSLA", src="t", ts_recv=1.0, content={"key": "TSLA"})),
        )
        await until(lambda: writer.status()["state"] == "dead")
        before = writer.status()["unrecorded"]
        outcome = writer.store_capture(_capture()).outcome()  # told at once: nothing to wait for
        stop.set()
        await task
        return outcome, writer.status()["unrecorded"] - before

    outcome, unrecorded = asyncio.run(go())
    assert (outcome, unrecorded) == (CAPTURE_REFUSED, 1)
    assert _symbols(db) == []


def test_a_capture_held_when_the_writer_dies_is_refused_and_counted_not_recorded(tmp_path):
    """The sweep waiting on it hears it refused; it is never left held.

    INDUCED CONDITIONS: another connection holds the database's write lock, so the Recorder holds
    MRVL's capture and then a _Defect message; once the lock is released the writer writes the
    capture's rows and the _Defect ends its thread before the commit, so neither is recorded.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db, timeout_sec=0.05, retry_sec=0.05)
    release, holder = _hold_write_lock(db)

    async def go() -> tuple[str, int]:
        bus, stop = MessageBus(), asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        await until(lambda: writer.status()["state"] == "recording")
        stored = writer.store_capture(_capture())
        await until(lambda: writer.status()["waiting"] == 1)
        bus.publish(
            "quote.TSLA",
            _Defect(verbatim_msg(key="TSLA", src="t", ts_recv=1.0, content={"key": "TSLA"})),
        )
        await until(lambda: writer.status()["waiting"] == 2)
        release.set()
        await until(lambda: writer.status()["state"] == "dead")
        stop.set()
        await task
        return stored.outcome(), writer.status()["unrecorded"]

    try:
        outcome, unrecorded = asyncio.run(go())
    finally:
        release.set()
        holder.join(10)
    assert (outcome, unrecorded) == (CAPTURE_REFUSED, 2)
    assert _symbols(db) == []


def _spill_refused(db: Path, at: float):
    """INDUCED CONDITION: the disk refuses the spill file the writer opens at `at`, its clock.

    On Windows a folder holds that file's name (the disk answers PermissionError); elsewhere the
    database's folder is read-only. Returns the release.
    """
    if sys.platform == "win32":
        taken = db.with_name(f"{db.stem}.{int(at * 1000)}.1.spill")
        taken.mkdir()
        return taken.rmdir
    os.chmod(db.parent, stat.S_IREAD | stat.S_IEXEC)
    return lambda: os.chmod(db.parent, stat.S_IRWXU)


def test_a_capture_the_disk_refuses_to_hold_is_refused_and_counted_lost(tmp_path):
    """The sweep waiting on it hears it refused; it is never left held.

    INDUCED CONDITIONS: another connection holds the database's write lock and a 1-byte memory
    cap (an input, STAND-IN for about 2 GB), so the Recorder holds MRVL's capture in a spill
    file, which the disk refuses (_spill_refused): the capture is lost, neither the database nor
    a file holding it.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(
        db, timeout_sec=0.05, retry_sec=0.05, hold_cap_bytes=1, clock=lambda: _BEGUN
    )
    release, holder = _hold_write_lock(db)

    def store(w: CaptureWriter) -> str:
        allow = _spill_refused(db, _BEGUN)
        try:
            return w.store_capture(_capture()).outcome(10.0)
        finally:
            allow()

    try:
        outcome = asyncio.run(_running(writer, store))
    finally:
        release.set()
        holder.join(10)
    s = writer.status()
    assert (outcome, s["lost"], s["rows_written"]) == (CAPTURE_REFUSED, 1, 0)
    assert _symbols(db) == []


def test_a_capture_handed_to_the_writer_behind_its_stop_is_stored_before_it_ends(tmp_path):
    """INDUCED CONDITIONS: as below, the lock released once the next capture is queued.

    The stop is queued behind MRVL's capture, which waits up to 10 s on the lock (timeout_sec, an
    input), and the window's next capture behind the stop; then the lock is released. The writer
    stores the first, takes the stop, and stores the next before it ends: both stored, none
    counted not recorded, as a capture handed in once it has ended is stored on a connection of
    its own.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db, batch_rows=1, timeout_sec=10.0)
    release, holder = _hold_write_lock(db)

    async def go() -> tuple[str, str, str, int]:
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))
        await until(lambda: writer.status()["state"] == "recording")
        first = writer.store_capture(_capture())
        await until(lambda: writer.status()["queue_depth"] == 0)  # taken: its try waits on the lock
        stop.set()
        await until(writer._stop_asked.is_set)  # the stop, queued behind it
        behind = writer.store_capture(_capture(_BEGUN + 60))
        release.set()
        await task
        ended = writer.store_capture(_capture(_BEGUN + 120))
        return first.outcome(), behind.outcome(), ended.outcome(), writer.status()["unrecorded"]

    try:
        outcomes = asyncio.run(go())
    finally:
        release.set()
        holder.join(10)
    assert outcomes == (CAPTURE_STORED, CAPTURE_STORED, CAPTURE_STORED, 0)
    with closing(sqlite3.connect(db)) as read, read:
        times = read.execute("SELECT DISTINCT ts_utc FROM complete_chain_captures").fetchall()
    assert sorted(t for (t,) in times) == [_BEGUN, _BEGUN + 60, _BEGUN + 120]


def test_a_capture_handed_to_the_writer_behind_its_stop_is_kept_as_the_one_before_it(
    tmp_path,
):
    """The writer does not end while anything is queued behind its stop.

    INDUCED CONDITIONS: another connection holds the database's write lock; the writer writes
    each message as it takes it and waits up to 5 s for the lock on each try (batch_rows 1,
    timeout_sec 5.0, inputs), so the stop, asked while the Recorder waits on the lock with MRVL's
    capture, is queued behind that try, and the window's next capture comes after it, inside the
    stop's own try. The lock is held until the writer has ended (three tries). Both are left on
    disk for the next start, each still held, and none is counted not recorded.
    """
    db = tmp_path / "ed.db"
    writer = CaptureWriter(db, batch_rows=1, timeout_sec=5.0)
    release, holder = _hold_write_lock(db, most=120.0)

    async def go() -> tuple[str, str, int]:
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(MessageBus().subscribe("", policy=LOG), stop=stop))
        await until(lambda: writer.status()["state"] == "recording")
        first = writer.store_capture(_capture())
        await until(lambda: writer.status()["queue_depth"] == 0)  # taken: its try waits on the lock
        stop.set()
        await until(writer._stop_asked.is_set)  # the stop, queued behind it
        after = writer.store_capture(_capture(_BEGUN + 60))
        await task
        return first.outcome(), after.outcome(), writer.status()["unrecorded"]

    try:
        held, after, unrecorded = asyncio.run(go())
    finally:
        release.set()
        holder.join(10)
    assert (held, after, unrecorded) == (CAPTURE_HELD, CAPTURE_HELD, 0)
    assert [k["messages"] for k in writer.status()["left_on_disk"]] == [1, 1]
