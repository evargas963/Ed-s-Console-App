"""A restart loses nothing of the matrix's look-back, on SPY's recorded option stream of 2026-11-23.

tests/fixtures/real_spy_option_stream_two_strikes_2026_11_23.json: every LEVELONE_OPTIONS item the
record kept of SPY's 0DTE calls and puts at 721 and 722, received 09:59:00-10:10:00 ET. One program
takes them all. The program as capture.run runs it (its bus, the Recorder, the console's reader of
the bus bound with its restore and its checkpoints) takes them to 10:05:30 ET, checkpointing its
look-back records once a minute and recording every message, and stops there; it starts again,
restores its records from the newest checkpoint and the messages recorded since
(capture.restore_look_back), and takes the rest. INDUCED: the stop, and at the new connection
Schwab's whole record of each contract (a subscription's first message), which both take there.
Each contract's look-back over every window, and each strike's volume, volatility and flow (the
matrix's Volume, IV chg, Bought/Sold and Flow) and its pressure, are the never-restarted
program's to every digit.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from datetime import datetime
from itertools import groupby

from app.market_data.schwab.streaming import capture
from app.options.order_flow import state as live
from app.options.order_flow import streaming as ofs
from app.options.order_flow.state import OrderFlowState
from calc.confluence_composite import build_matrix, pressure, side_volatility
from calc.math_exposure_core import compute_exposures_by_strike
from calc.option_window import TOTALS, LookBack, strike_look_back
from db import each_stored_block, stored_rows
from json_blob_codec import decode_json_blob, encode_json_blob
from option_contract import read_chain
from stream_spine import (
    LATEST,
    LOG,
    CaptureWriter,
    HealthRegistry,
    LookBackCheckpoint,
    MessageBus,
    held_key,
)
from tests.feed_live_helper import apply_record, on_the_bus
from tests.shared_helpers import fixture_json, until
from time_et import ET, sessions

FX = fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")
DAY, SVC = "2026-11-23", "LEVELONE_OPTIONS"
#: the program's stop, and its next start, between two messages of 10:05
STOP = datetime(2026, 11, 23, 10, 5, 30, tzinfo=ET).timestamp()
BEFORE = [m for m in FX["messages"] if m["ts_recv"] < STOP]
AFTER = [m for m in FX["messages"] if m["ts_recv"] >= STOP]
#: a second stop, and start, between two messages of 10:07
STOP2 = datetime(2026, 11, 23, 10, 7, 30, tzinfo=ET).timestamp()
#: every window the matrix offers over the record: from each of its minutes, and after its last
WINDOWS = range(
    int(FX["messages"][0]["ts_recv"] // 60), int(FX["messages"][-1]["ts_recv"] // 60) + 2
)
CHAIN = read_chain(FX["chain_rows"])
STRIKES = (721.0, 722.0)
GAMMA = {721.0: -1.0, 722.0: -1.0}  # INDUCED as in test_matrix_look_back_v1: a gamma there
Looks = dict[int, dict[str, LookBack]]


def _frames(messages: list[dict]) -> list[list[dict]]:
    """Schwab's frames of `messages`: the items received together (one receive time), in order."""
    return [list(frame) for _received, frame in groupby(messages, key=lambda m: m["ts_recv"])]


def _take(bus: MessageBus, state: OrderFlowState, messages: list[dict]) -> None:
    """Put `messages` on `bus` as the stream does and apply each record as the console does.

    A frame at a time, each published in one call (feed.connection._publisher) and then taken by
    a LATEST reader of the bus (streaming._bus_loop's), every record.
    """
    reader = bus.subscribe("", policy=LATEST)
    for frame in _frames(messages):
        for m in frame:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        for record in reader.taken(len(reader.changed)):
            apply_record(state, SVC, record)
    bus.unsubscribe(reader)


def _whole_records(bus: MessageBus, at: float) -> list[dict]:
    """INDUCED: Schwab's whole record of each contract, the first message of a new subscription.

    Each field as the record held it at the stop, in one frame Schwab stamped after every one
    held, received at the start `at`, before any message after it.
    """
    out = []
    for sym in FX["symbols"]:
        rec = bus.current[held_key(SVC, sym)][1]
        newest = max(stamp[0] for stamp in rec["field_ts"].values())
        out.append({"content": dict(rec["content"]), "ts_recv": at, "timestamp": newest + 1})
    return out


def _never_stopped(*parts: list[dict]) -> Looks:
    """Return the look-back over every window of the program that never stopped.

    It takes each part of the messages in turn on one bus: every message, and the whole records
    where the other started.
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    for part in parts:
        _take(bus, state, part)
    return {start: state.look_back(FX["symbols"], DAY, start) for start in WINDOWS}


def _the_program(
    db,
    messages: list[dict],
    started: float | None = None,
    clock: Callable[[], float] | None = None,
    newest_written: bool = True,
    crashed_restoring: bool = False,
    next_start: float = STOP,
    refused: int | None = None,
) -> tuple[list, Looks]:
    """Run the program on `db` as capture.run runs it, taking `messages`, to its stop.

    Its bus (capture.Daemon's), the Recorder writing every message and each checkpoint handed to
    it (CaptureWriter.run, CaptureWriter.checkpoint), and the console's reader of the bus bound to
    both (streaming.bind_daemon, start_order_flow_stream); begun at `started`, with its restore of
    the look-back at that start (capture.restore_look_back, timed on `clock`, `started` still
    when none) as capture.serve_console binds it. INDUCED: the restore runs until every message
    has come, as a whole day's checkpoints take longer than a start's first frames; not
    `newest_written`, the stop comes before the Recorder commits the newest checkpoint, each
    handed to it only once the next is taken; `crashed_restoring`, the program crashes before its
    restore has run, so no checkpoint of its look-back reaches the record, though every message it
    took does; `refused`, the database refuses that checkpoint's row (counted from 0), kept as
    sent in stream_write_failures, and the writer goes on. Each frame is published as the stream
    publishes it, and the next comes once the reader has taken it. Returns Schwab's whole records
    at its next start, `next_start` (_whole_records), and its look-back over every window before
    its stop, which drops it (streaming.stop_order_flow_stream).
    """

    async def run() -> tuple[list, Looks]:
        daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        stop = asyncio.Event()
        writing = asyncio.create_task(writer.run(daemon.bus.subscribe("", policy=LOG), stop=stop))
        every_frame = threading.Event()
        restore: ofs.Restore | None = None
        if started is not None:
            at = started

            def restore_after_every_frame() -> None:
                every_frame.wait(30)
                if not crashed_restoring:
                    capture.restore_look_back(db, at, clock or (lambda: at))

            restore = ((SVC, restore_after_every_frame),)
        handed: list[LookBackCheckpoint] = []

        def on_checkpoint(checkpoint: LookBackCheckpoint) -> None:
            """Hand each checkpoint to the Recorder as the console does, but those INDUCED lost."""
            handed.append(checkpoint)
            if crashed_restoring or len(handed) - 1 == refused:
                return
            if newest_written:
                writer.checkpoint(checkpoint)
            elif len(handed) > 1:
                writer.checkpoint(handed[-2])

        def restored() -> bool:
            """Tell whether the restore's thread ended: it ends once it has taken its versions."""
            return not any(t.name == "look-back restore" for t in threading.enumerate())

        ofs.bind_daemon(daemon, restore=restore, on_checkpoint=on_checkpoint)
        assert ofs.start_order_flow_stream()
        try:
            # the console's reader, once its loop has subscribed (streaming._bus_loop)
            waiting = await until(lambda: [s for s in daemon.bus._subs if s.policy == LATEST], 10)
            for frame in _frames(messages):
                for m in frame:
                    on_the_bus(daemon.bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
                await asyncio.sleep(0)  # the reader's turn
                await until(lambda: not any(s.changed for s in waiting), 10)
            every_frame.set()
            await until(restored, 30)
            looks = {start: live.look_back(FX["symbols"], DAY, start) for start in WINDOWS}
            return _whole_records(daemon.bus, next_start), looks
        finally:
            # a restore still waiting runs now, and ends before the program stops: none outlives it
            every_frame.set()
            await until(restored, 30)
            ofs.stop_order_flow_stream()
            ofs.bind_daemon(None)
            stop.set()
            await writing

    return asyncio.run(run())


def _matrix(looks: dict[str, LookBack]) -> tuple:
    """Each strike's look-back (StrikeLookBack) and pressure, as the matrix builds them."""
    by_strike = {
        k: strike_look_back([c for c in CHAIN if c.strikePrice == k], looks) for k in STRIKES
    }
    book, _diagnostics = compute_exposures_by_strike(
        CHAIN, now=datetime(2026, 11, 23, 10, 12, tzinfo=ET), sessions=sessions()
    )
    underlying = next(
        m["content"]["UNDERLYING_PRICE"]
        for m in reversed(FX["messages"])
        if "UNDERLYING_PRICE" in m["content"]
    )
    matrix = build_matrix(book, {}, side_volatility(CHAIN), underlying, GAMMA, None, {}, by_strike)
    return by_strike, pressure(matrix, list(STRIKES))


def _same_as_never_stopped(restarted: Looks, *parts: list[dict]) -> None:
    """Every window: each contract's look-back and each strike's matrix row, digit for digit.

    Against the program that never stopped, taking `parts` in turn (_never_stopped).
    """
    never = _never_stopped(*parts)
    held = 0
    for start in WINDOWS:
        assert restarted[start] == never[start], start
        assert _matrix(restarted[start]) == _matrix(never[start]), start
        held += any(any(look.window_totals) for look in never[start].values())
    assert held > 5, "windows with trades read, so the two are compared on steps"


def test_a_restart_halfway_reads_every_window_as_the_program_that_never_stopped(tmp_path):
    """The start restores the newest checkpoint and replays the messages recorded since its cut.

    Seven checkpoints, one each minute the stopped program took messages in (09:59-10:05), each
    adding to the one before and each cut at a whole frame: the newest's cut is its first frame
    of 10:05, and the messages after it to the stop are replayed from the record, each read
    against its contract's record as it stood (the checkpoint's seed): of 2,500 messages only 176
    carry DELTA, so a record begun empty would read most steps with no Greek. The new
    connection's whole records come while the restore runs, and are taken after it.
    """
    db = tmp_path / "ed.db"
    whole, _looks = _the_program(db, BEFORE)
    rows = stored_rows(
        db, "lookback_checkpoints", "SELECT cut_ts, previous_cut_ts FROM lookback_checkpoints"
    )
    minutes = {int(m["ts_recv"] // 60) for m in BEFORE}
    assert len(rows) == len(minutes) == 7, "one checkpoint each minute the program took messages"
    assert [prev for _cut, prev in sorted(rows)][1:] == [cut for cut, _prev in sorted(rows)][:-1]
    _whole, restarted = _the_program(db, whole + AFTER, started=STOP)
    _same_as_never_stopped(restarted, BEFORE, whole + AFTER)


def test_the_replay_reads_the_record_a_block_a_step_and_every_row_as_recorded(tmp_path):
    """A start reads the messages back a block a step, each row as a row a step reads it.

    A row a step gave up Python's lock 152,255 times at the start of 2026-12-24 11:36 CT, and the
    running program's thread waited for it back each time: 414 s, against 6 s read alone. The
    blocks are SQLite's own JSON of the rows, which carries the receive time's every digit: the
    seven minutes the stopped program recorded are seven steps, and the same rows in order.
    """
    db = tmp_path / "ed.db"
    _the_program(db, BEFORE)
    rows = (
        "SELECT ts_recv, key, content, timestamp FROM stream_options_quotes_raw "
        "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv, rowid"
    )
    a_step = stored_rows(db, "stream_options_quotes_raw", rows, 0.0, STOP)
    blocks = list(
        each_stored_block(
            db,
            "stream_options_quotes_raw",
            "SELECT json_group_array(json_array(ts_recv, key, content, timestamp)) FROM ("
            "SELECT ts_recv, key, content, timestamp FROM stream_options_quotes_raw "
            "WHERE ts_recv >= ? AND ts_recv < ? ORDER BY ts_recv, rowid)",
            (a_step[0][0], STOP),
            capture.OPTION_BLOCK_SEC,
        )
    )
    assert len(a_step) == len(BEFORE) > 1000
    assert [tuple(row) for row in blocks] == a_step
    assert (a_step[-1][0] - a_step[0][0]) / capture.OPTION_BLOCK_SEC > 5, "several blocks"


def test_a_checkpoint_a_crash_cut_short_is_passed_over_for_the_one_before(tmp_path):
    """INDUCED: the crash came while the newest checkpoint was being written.

    SQLite commits it whole or not at all (docs/SOURCES.md sqlite-atomic-commit), so it is not in
    the record, and the one before it is the newest: its records, then every message recorded
    since its cut replayed, a minute more of them. The look-back is the never-stopped program's
    all the same.
    """
    db = tmp_path / "ed.db"
    whole, _looks = _the_program(db, BEFORE, newest_written=False)
    rows = stored_rows(db, "lookback_checkpoints", "SELECT cut_ts FROM lookback_checkpoints")
    assert len(rows) == 6, "the checkpoint of 10:05 was never written"
    _whole, restarted = _the_program(db, whole + AFTER, started=STOP)
    _same_as_never_stopped(restarted, BEFORE, whole + AFTER)


def test_a_checkpoint_the_database_refused_is_passed_over_with_those_after_it(tmp_path, caplog):
    """INDUCED: the database refused the third checkpoint's row (kept as sent, the writer going on).

    The four after it add to it, so they are passed over too, and the log says so: the start
    rebuilds the records to the second and replays every message since its cut, four minutes
    of them. The look-back is the never-stopped program's all the same, no minute missing.
    """
    db = tmp_path / "ed.db"
    whole, _looks = _the_program(db, BEFORE, refused=2)
    rows = stored_rows(db, "lookback_checkpoints", "SELECT cut_ts FROM lookback_checkpoints")
    assert len(rows) == 6, "the third checkpoint was never written"
    with caplog.at_level(logging.WARNING):
        _whole, restarted = _the_program(db, whole + AFTER, started=STOP)
    _same_as_never_stopped(restarted, BEFORE, whole + AFTER)
    assert "4 checkpoints of 2026-11-23 passed over" in caplog.text


def test_each_et_days_checkpoints_are_a_chain_of_their_own(caplog):
    """INDUCED: the stream received across midnight, every message 14 h 58 min later (23:57-00:03).

    The program checkpoints once a minute: the new day's first checkpoint adds to none, each
    later one to the one before, so a start that day restores the day's chain whole, to its
    newest, and passes over none.
    """
    shift = (
        datetime(2026, 11, 24, 0, 0, tzinfo=ET).timestamp()
        - datetime(2026, 11, 23, 10, 2, tzinfo=ET).timestamp()
    )
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    reader = bus.subscribe("", policy=LATEST)
    checkpoints: list[LookBackCheckpoint] = []
    for frame in _frames([{**m, "ts_recv": m["ts_recv"] + shift} for m in BEFORE]):
        for m in frame:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        for record in reader.taken(len(reader.changed)):
            apply_record(state, SVC, record)
        if (checkpoint := state.checkpoint()) is not None:
            checkpoints.append(checkpoint)
    assert [c["cut_et_date"] for c in checkpoints] == ["2026-11-23"] * 3 + ["2026-11-24"] * 4
    day = [c for c in checkpoints if c["cut_et_date"] == "2026-11-24"]
    assert [c["previous_cut_ts"] for c in day] == [None] + [c["cut_ts"] for c in day[:-1]]
    rows = [
        (c["cut_ts"], c["previous_cut_ts"], encode_json_blob(c["look_back_changes"], default=None))
        for c in day
    ]
    with caplog.at_level(logging.WARNING):
        restored = OrderFlowState().restore(rows, "2026-11-24")
    assert restored is not None and restored[0] == day[-1]["cut_ts"]
    assert "passed over" not in caplog.text


def test_a_checkpoint_written_in_another_form_is_passed_over(caplog):
    """INDUCED: the day's first checkpoints written by the program before this one.

    Its seeds named the item's key `symbol` and Schwab's time `schwab_ts` (main at 3e75a1638), so
    no record begins from them: a start passes them over and says so. The checkpoints the run after
    it wrote add to none of them (its start restored none), and the newest of those is restored.
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    reader = bus.subscribe("", policy=LATEST)
    checkpoints: list[LookBackCheckpoint] = []
    for frame in _frames(BEFORE):
        for m in frame:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        for record in reader.taken(len(reader.changed)):
            apply_record(state, SVC, record)
        if (checkpoint := state.checkpoint()) is not None:
            checkpoints.append(checkpoint)
    before = [
        {
            **c["look_back_changes"],
            "seeds": {
                sym: {
                    "symbol" if k == "key" else "schwab_ts" if k == "timestamp" else k: v
                    for k, v in seed.items()
                }
                for sym, seed in c["look_back_seeds"].items()
            },
        }
        for c in checkpoints[:4]
    ]
    rows = [
        (c["cut_ts"], c["previous_cut_ts"], encode_json_blob(changes, default=None))
        for c, changes in zip(checkpoints, before, strict=False)
    ]
    with caplog.at_level(logging.WARNING):
        assert OrderFlowState().restore(rows, DAY) is None
    assert "4 checkpoints of 2026-11-23 passed over" in caplog.text
    after = [
        (c["cut_ts"], c["previous_cut_ts"], encode_json_blob(c["look_back_changes"], default=None))
        for c in checkpoints
    ]
    after[4] = (after[4][0], None, after[4][2])  # its run's first: it restored none
    restored = OrderFlowState().restore(rows + after[4:], DAY)
    assert restored is not None and restored[0] == checkpoints[-1]["cut_ts"]


def test_a_checkpoints_seeds_are_kept_apart_and_a_start_reads_only_those_it_replays(tmp_path):
    """Each checkpoint's row holds its changes, and its seeds in a column of their own.

    A start reads every row's changes and the seeds of only the contracts its replay reaches
    (capture.restore_look_back): the program that restarts is the never-stopped program's all
    the same.
    """
    db = tmp_path / "ed.db"
    whole, _looks = _the_program(db, BEFORE)
    rows = stored_rows(
        db,
        "lookback_checkpoints",
        "SELECT look_back_changes, look_back_seeds FROM lookback_checkpoints",
    )
    assert len(rows) == 7
    for changes, seeds in rows:
        changes, seeds = decode_json_blob(changes), decode_json_blob(seeds)
        assert "seeds" not in changes and seeds.keys() == changes["records"].keys()
    _whole, restarted = _the_program(db, whole + AFTER, started=STOP)
    _same_as_never_stopped(restarted, BEFORE, whole + AFTER)


def test_a_day_of_checkpoints_of_both_forms_restores_each_contracts_newest_seed():
    """INDUCED: some of the day's checkpoints written before the seeds had a column of their own.

    Each of those holds its seeds in its changes; the others in their own column. Of the two, the
    restore keeps each contract's seed from the newest checkpoint it changed in: read there from
    one of the first form, or named by its cut for one of the second, whose column the start
    reads. The first four of the first form and the rest of the second (the day this program
    began), then the first four of the second and the rest of the first.
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    reader = bus.subscribe("", policy=LATEST)
    checkpoints: list[LookBackCheckpoint] = []
    for frame in _frames(BEFORE):
        for m in frame:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        for record in reader.taken(len(reader.changed)):
            apply_record(state, SVC, record)
        if (checkpoint := state.checkpoint()) is not None:
            checkpoints.append(checkpoint)

    def first_form(c: LookBackCheckpoint) -> tuple:
        changes = {**c["look_back_changes"], "seeds": c["look_back_seeds"]}
        return c["cut_ts"], c["previous_cut_ts"], encode_json_blob(changes, default=None)

    def second_form(c: LookBackCheckpoint) -> tuple:
        return (
            c["cut_ts"],
            c["previous_cut_ts"],
            encode_json_blob(c["look_back_changes"], default=None),
        )

    newest = {sym: c for c in checkpoints for sym in c["look_back_seeds"]}
    assert len(newest) == 4 and all(c is checkpoints[-1] for c in newest.values())
    for early, late, last_in_column in (
        (first_form, second_form, True),
        (second_form, first_form, False),
    ):
        rows = [early(c) for c in checkpoints[:4]] + [late(c) for c in checkpoints[4:]]
        restored = OrderFlowState().restore(rows, DAY)
        assert restored is not None
        cut, seeds, seeded_at = restored
        assert cut == checkpoints[-1]["cut_ts"]
        if last_in_column:
            assert seeds == {} and seeded_at == dict.fromkeys(newest, cut)
        else:
            # as read back: a stamp is a list once stored (stream_spine.LookBackSeed)
            stored = encode_json_blob(checkpoints[-1]["look_back_seeds"], default=None)
            assert seeded_at == {} and seeds == decode_json_blob(stored)


def test_a_checkpoint_with_another_count_of_running_totals_is_passed_over(caplog):
    """INDUCED: the day's checkpoints written by the program before the premium traded was kept.

    Its records held five running totals (main at 057ddac5e: bought, sold, unknown, flow,
    unpriced), none of the premium: a start passes each over and says so, and begins the records
    with its run, so no window reads a premium of $0 for trades it never priced.
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    reader = bus.subscribe("", policy=LATEST)
    checkpoints: list[LookBackCheckpoint] = []
    for frame in _frames(BEFORE):
        for m in frame:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
        for record in reader.taken(len(reader.changed)):
            apply_record(state, SVC, record)
        if (checkpoint := state.checkpoint()) is not None:
            checkpoints.append(checkpoint)
    assert checkpoints
    rows = []
    for c in checkpoints:
        records = c["look_back_changes"]["records"]
        assert all(
            len(kept[-1]) == len(TOTALS) and len(kept[4]) == len(TOTALS)
            for kept in records.values()
        )
        before = {
            **c["look_back_changes"],
            "records": {
                sym: [*kept[:4], kept[4][:5], *kept[5:8], kept[8][:5]]
                for sym, kept in records.items()
            },
        }
        rows.append((c["cut_ts"], c["previous_cut_ts"], encode_json_blob(before, default=None)))
    with caplog.at_level(logging.WARNING):
        assert OrderFlowState().restore(rows, DAY) is None
    assert f"{len(rows)} checkpoints of 2026-11-23 passed over" in caplog.text


def test_a_checkpoint_cut_among_the_messages_received_with_it_loses_none(tmp_path):
    """INDUCED: a checkpoint after every message, so a cut falls inside one of Schwab's frames.

    The console's reader takes a frame whole (streaming._bus_loop), so its cut holds all of it;
    here the newest cut holds part of one. The start replays from the cut on: the frame's
    messages the cut left out are taken, and those it holds restate their seed and add nothing.
    """
    db = tmp_path / "ed.db"
    whole: list[dict] = []

    async def run() -> None:
        bus, state = MessageBus(), OrderFlowState()
        state.current = bus.current
        writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)
        stop = asyncio.Event()
        writing = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        reader = bus.subscribe("", policy=LATEST)
        for m in BEFORE:
            on_the_bus(bus, SVC, m["content"], m["ts_recv"], m["timestamp"])
            for record in reader.taken(len(reader.changed)):
                apply_record(state, SVC, record)
            if (checkpoint := state.checkpoint()) is not None:
                writer.checkpoint(checkpoint)
        whole.extend(_whole_records(bus, STOP))
        stop.set()
        await writing

    asyncio.run(run())
    cuts = stored_rows(db, "lookback_checkpoints", "SELECT cut_ts FROM lookback_checkpoints")
    newest = max(cut for (cut,) in cuts)
    assert sum(m["ts_recv"] == newest for m in BEFORE) > 1, "the newest cut is inside a frame"
    _whole, restarted = _the_program(db, whole + AFTER, started=STOP)
    _same_as_never_stopped(restarted, BEFORE, whole + AFTER)


def test_a_crash_while_the_restore_runs_loses_nothing_at_the_next_start(tmp_path):
    """INDUCED: the program started at 10:05:30 crashes at 10:07:30, its restore not yet run.

    It wrote no checkpoint, but the Recorder kept every message it took. The next start restores
    the first run's checkpoints and replays the messages of both runs since their cut, so its
    look-back is the never-stopped program's all the same.
    """
    db = tmp_path / "ed.db"
    first = [m for m in AFTER if m["ts_recv"] < STOP2]
    second = [m for m in AFTER if m["ts_recv"] >= STOP2]
    whole, _looks = _the_program(db, BEFORE)
    again, _looks = _the_program(
        db, whole + first, started=STOP, crashed_restoring=True, next_start=STOP2
    )
    _whole, restarted = _the_program(db, again + second, started=STOP2)
    _same_as_never_stopped(restarted, BEFORE, whole + first, again + second)


def test_a_restore_that_fails_after_its_replay_begins_the_records_with_the_start(tmp_path, caplog):
    """INDUCED: the restore fails at its last step, every record rebuilt and replayed before it.

    Its clock fails when it is read the second time, to time the restore. What the restore
    rebuilt and replayed is not known to be whole, so none of it stands: the records begin with
    the start, as a program's that began there, every window reaching before it "-". The
    console's reader went on all the while, and the failure is logged with its traceback.
    """
    db = tmp_path / "ed.db"
    whole, _looks = _the_program(db, BEFORE)
    reads: list[float] = []

    def clock() -> float:
        if reads:
            raise OSError("INDUCED: the clock could not be read")
        reads.append(STOP)
        return STOP

    with caplog.at_level(logging.ERROR):
        _whole, restarted = _the_program(db, whole + AFTER, started=STOP, clock=clock)
    assert "the restore failed" in caplog.text and "INDUCED" in caplog.text
    bus, began = MessageBus(), OrderFlowState()
    began.current = bus.current
    _take(bus, began, whole + AFTER)
    assert restarted == {start: began.look_back(FX["symbols"], DAY, start) for start in WINDOWS}
    assert sum(bool(looks) for looks in restarted.values()) > 3, "windows after the start read"
    assert not any(restarted[start] for start in WINDOWS if start <= int(STOP // 60))


def test_a_start_with_no_checkpoint_of_its_day_restores_nothing(tmp_path, caplog):
    """INDUCED: the next ET day's start on the same record, whose checkpoints are a day old.

    None is loaded and nothing is replayed: the records begin with that start, and no window of
    either day reaches before it.
    """
    db = tmp_path / "ed.db"
    _the_program(db, BEFORE)
    live.clear_all_live_state()
    with caplog.at_level(logging.INFO, logger="capture"):
        capture.restore_look_back(db, STOP + 86_400, lambda: STOP + 86_400)
    assert "no checkpoint of 2026-11-24:" in caplog.text
    for day in (DAY, "2026-11-24"):
        assert all(live.look_back(FX["symbols"], day, start) == {} for start in WINDOWS)


def test_what_follows_the_replays_is_called_once_after_the_last_whole_or_failed(caplog):
    """INDUCED: two replays in turn, the second failing.

    The program's short thread switch is set by what follows them (capture.serve_console binds
    set_thread_switch), never beside them: with it the day's quote replay took 146.6 to 196.9 s
    and 23.0 and 45.2 s without (four and two starts, 2026-12-24).
    """
    order: list[str] = []

    def fails() -> None:
        order.append("options")
        msg = "INDUCED"
        raise RuntimeError(msg)

    live.clear_all_live_state()
    live.hold_look_back()
    replays = (("LEVELONE_EQUITIES", lambda: order.append("quotes")), ("LEVELONE_OPTIONS", fails))
    with caplog.at_level(logging.ERROR):
        ofs._restore(replays, lambda: order.append("followed"))
    assert order == ["quotes", "options", "followed"]
    assert "the restore failed (LEVELONE_OPTIONS)" in caplog.text
