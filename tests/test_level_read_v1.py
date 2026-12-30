"""The READ at a price level: what a stock's trades and best quote have done at a strike.

Operator 2026-12-26: the matrix says, live, what happened at the strike beside the price: a
trade is below, at or above it, and a trade exactly at it keeps the side it came from; two or
more crossings in five minutes are a contest; a retest that leaves the strike again without a
trade across it is held, or failed when the crossing before it undid one made inside those five
minutes; a change of the order flow's sign alone changes nothing. The rule is provisional
(calc/level_read.py): its five minutes and its 2 x tolerance are starting settings, frozen for
this first version and graded forward.

Real data, each message as Schwab sent it: SPY's 4,362 LEVELONE_EQUITIES messages received
from 2026-12-24 11:29:00 ET up to 12:46:00 ET
(tests/fixtures/real_spy_levelone_quotes_2026_12_24.json), put on a bus as the daemon puts
them and taken as the console takes them. SPY traded on both sides of 740 from 12:02 to 12:31
that day. The crossings are counted here from the messages by the definition above; the one
held-or-failed READ of the stretch is worked out by hand. A condition Schwab has not sent is
INDUCED, and says so.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime
from itertools import groupby
from pathlib import Path
from typing import Any

import pytest

from app.market_data.schwab.streaming import capture
from app.options.order_flow import state as live
from app.options.order_flow import streaming as ofs
from app.options.order_flow.state import OrderFlowState
from calc.confluence_composite import SIDES
from calc.dealer_position import SideTrust, trusted_net
from calc.l1_trade_observation import KeptPrint, net_at_price
from calc.level_read import (
    ABOVE,
    AWAY,
    BELOW,
    CAME_BACK,
    CONTEST_SEC,
    CONTESTED,
    CROSSED,
    FAILED,
    HELD,
    MOVED_AWAY,
    NOT_TESTED,
    READ_VERSION,
    UNSEEN,
    WENT_ON,
    WINDOW_PASSED,
    LevelNow,
    LevelRead,
    Seen,
    followed,
    fresh,
    levels_within,
    reads_day,
    settled,
    step,
    tolerance,
    traded_through,
)
from calc.quote_flow import mid_move, quote_flow, refill_now, refill_said, usual_move
from db import stored_rows
from option_contract import read_chain
from push import report_card as push_report_card
from push.level_read import (
    NO_MORNINGS,
    NO_PRICE,
    NO_QUOTE,
    NO_READ,
    OFF_GRID,
    Beside,
    ReadLine,
    beside,
    read_lines,
)
from stream_spine import LATEST, CaptureWriter, HealthRegistry, MessageBus
from tests.feed_live_helper import apply_record, on_the_bus
from tests.shared_helpers import fixture_json, until
from tests.test_quote_flow_v1 import refill_by_hand
from time_et import ET

MESSAGES = fixture_json("real_spy_levelone_quotes_2026_12_24.json")["messages"]
_E2E = Path(__file__).parent / "e2e" / "fixtures" / "level_reads_spy_2026_12_24.json"
STRIKES = [738.0, 739.0, 740.0, 741.0]
LEVEL = 740.0


def _at(hour: int, minute: int, second: float = 0.0) -> float:
    """Return an ET clock time of 2026-12-24 as epoch seconds."""
    whole = int(second)
    micro = round((second - whole) * 1e6)
    return datetime(2026, 12, 24, hour, minute, whole, micro, tzinfo=ET).timestamp()


def _clock(ts: float) -> str:
    """Return `ts` as an ET clock time to the millisecond."""
    return datetime.fromtimestamp(ts, ET).strftime("%H:%M:%S.%f")[:-3]


SHOWN = _at(12, 0)
END = _at(12, 46)


def _replayed(recorded: bool = False) -> OrderFlowState:
    """Return an order-flow state of the test's own after the messages, in order.

    `recorded`: taken as a start's replay of the day takes them (take_recorded_quote), not as
    the live reader does.
    """
    bus = MessageBus()
    state = OrderFlowState()
    state.current = bus.current
    for m in MESSAGES:
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        if recorded:
            state.take_recorded_quote(record)
        else:
            apply_record(state, "LEVELONE_EQUITIES", record)
    return state


def _crossings() -> tuple[list[tuple[float, str, float]], int, dict[str, int]]:
    """Return SPY's crossings of 740 by the definition, straight from the messages.

    Each (Schwab's time, the side crossed to, the price), a touch and retreat counted apart,
    and the trades by state from 12:00 ET. The last price held is each message's newest; a
    message that carries the last price or a trade time is one observation of a trade, at the
    newer of the trade time and the quote time Schwab has sent by then (rule 8: a value's
    time is Schwab's, never when it reached us).
    """
    price = strict = last = None
    traded_ms = quoted_ms = 0
    crossed: list[tuple[float, str, float]] = []
    retreats = 0
    states = {BELOW: 0, "at": 0, ABOVE: 0}
    for m in MESSAGES:
        content = m["content"]
        price = content.get("LAST_PRICE", price)
        traded_ms = content.get("TRADE_TIME_MILLIS", traded_ms)
        quoted_ms = content.get("QUOTE_TIME_MILLIS", quoted_ms)
        if price is None or not ("LAST_PRICE" in content or "TRADE_TIME_MILLIS" in content):
            continue
        ts = max(traded_ms, quoted_ms) / 1000.0
        side = ABOVE if price > LEVEL else BELOW if price < LEVEL else "at"
        shown = ts >= SHOWN
        states[side] += shown
        if side != "at":
            if strict is not None and side != strict:
                crossed.append((ts, side, price))
            elif last == "at" and shown:
                retreats += 1
            strict = side
        last = side
    return crossed, retreats, states


def _by_the_definition(
    by_hand: tuple[float, str, str | None, str],
) -> list[tuple[str, str, str | None, str]]:
    """Return 740's READ changes from 12:00 ET, from the crossings and the one READ `by_hand`.

    At each crossing the READ is contested when it is the second or later inside CONTEST_SEC,
    else not tested on the side crossed to; a contest ends, with no message, CONTEST_SEC after
    its second-newest crossing when none came before then. A READ that repeats is no change.
    `by_hand`: the stretch's one held-or-failed READ, which no crossing makes, in its place.
    """
    crossed, _retreats, _states = _crossings()
    events: list[tuple[float, str, str | None, str]] = []
    for i, (ts, side, _price) in enumerate(crossed):
        inside = [c for c, _s, _p in crossed[: i + 1] if ts - c <= CONTEST_SEC]
        events.append(
            (ts, CONTESTED, None, CROSSED) if len(inside) >= 2 else (ts, NOT_TESTED, side, CROSSED)
        )
        after = crossed[i + 1][0] if i + 1 < len(crossed) else END
        ends = crossed[i - 1][0] + CONTEST_SEC if len(inside) >= 2 else None
        if ends is not None and ends < after:
            events.append((ends, NOT_TESTED, side, WINDOW_PASSED))
    out: list[tuple[str, str, str | None, str]] = []
    said = None
    for ts, read, side, why in sorted([*events, by_hand]):
        if (read, side) != said and ts >= SHOWN:
            out.append((_clock(ts), read, side, why))
        said = (read, side)
    return out


def test_spy_crossed_740_24_times_and_touched_it_14_more_three_states_kept_apart():
    """Counted from the messages: 1,221 trades below 740 from 12:00 ET, 30 at it, 1,035 above.

    A trade exactly at 740 keeps the side it came from: 24 crossings of the strict side (the
    first to above at 12:02:41.402 at 740.03, the last to below at 12:31:21.814), and 14 times
    the price touched 740 and went back the way it came, none of them a crossing.
    """
    crossed, retreats, states = _crossings()
    shown = [c for c in crossed if c[0] >= SHOWN]
    assert states == {BELOW: 1221, "at": 30, ABOVE: 1035}
    assert (len(shown), retreats) == (24, 14)
    assert (_clock(shown[0][0]), shown[0][1], shown[0][2]) == ("12:02:41.402", ABOVE, 740.03)
    assert (_clock(shown[-1][0]), shown[-1][1]) == ("12:31:21.814", BELOW)


def test_the_read_of_740_changes_when_the_price_does_what_the_rule_names_and_only_then():
    """The live intake's READ of 740 from 12:00 ET, each change with what made it.

    Its contested and not-tested changes are the definition's, from the crossings counted
    here (_by_the_definition): ten of them. The one other is by hand, and is put among them
    where it came. SPY crossed below at
    12:19:49.701 and back above at 12:19:56.009, inside five minutes: the cross back undid
    the one before it. Above 740 its quote's middle then went more than 2 x T (T $0.0292) from
    the strike, came back within T of it with no trade across, and at 12:24:19.665 was
    740.065, more than $0.0584 above again: the push back below failed, and order flow had been
    sold on the return. A candidate, never an entry: 15.6 s later a trade at 739.99 crossed
    below, and the READ was contested again. Both stay in the record. A change of the order
    flow's sign alone is no change here.
    """
    state = _replayed()
    (now,) = state.level_reads("SPY", [LEVEL], END)
    changes = [c for c in now.read_changes if c.read_ts >= SHOWN]
    got = [
        (
            _clock(c.read_ts),
            c.read_state,
            None if c.read_state == CONTESTED else c.read_side,
            c.read_trigger,
        )
        for c in changes
    ]
    candidate = ("12:24:19.665", FAILED, ABOVE, MOVED_AWAY)
    assert got == _by_the_definition((_at(12, 24, 19.665), FAILED, ABOVE, MOVED_AWAY))
    assert got == [
        ("12:02:41.402", NOT_TESTED, ABOVE, CROSSED),
        ("12:07:34.529", CONTESTED, None, CROSSED),
        ("12:16:43.209", NOT_TESTED, BELOW, WINDOW_PASSED),
        ("12:17:44.285", NOT_TESTED, ABOVE, CROSSED),
        ("12:17:52.474", CONTESTED, None, CROSSED),
        candidate,
        ("12:24:35.252", CONTESTED, None, CROSSED),
        ("12:29:35.252", NOT_TESTED, ABOVE, WINDOW_PASSED),
        ("12:31:16.566", NOT_TESTED, BELOW, CROSSED),
        ("12:31:19.747", CONTESTED, None, CROSSED),
        ("12:36:19.747", NOT_TESTED, BELOW, WINDOW_PASSED),
    ]
    failed = changes[5]
    # the message that made it brought a trade at 740.065 and a quote of 740.06 by 740.07
    assert (failed.read_opposed, failed.LAST_PRICE, failed.read_mid) == (True, 740.065, 740.065)
    # T then, by hand from the messages: the last price at each 10 s of the 30 minutes
    # before, by Schwab's times, has a median move of $0.0292
    assert failed.read_tolerance == pytest.approx(0.0292, abs=1e-9)
    assert 740.065 - LEVEL > 2 * 0.0292
    assert failed.read_quote_flow is not None and failed.read_quote_flow < 0
    # what each crossing was made at, and the order flow then; a change by time has neither
    assert [c.LAST_PRICE for c in changes if c.read_trigger == CROSSED] == [
        740.03,
        739.98,
        740.01,
        739.97,
        739.99,
        739.98,
        740.029,
    ]
    assert all(
        (c.LAST_PRICE, c.read_mid, c.read_tolerance, c.read_quote_flow) == (None, None, None, None)
        for c in changes
        if c.read_trigger == WINDOW_PASSED
    )
    # the READ now, 12:46 ET: below 740 and not tested since the contest's window passed
    assert (now.read_now.read_last_said, now.read_now.read_strict) == (
        (NOT_TESTED, BELOW, False),
        BELOW,
    )


def _followed_by_hand(state: OrderFlowState) -> list[tuple[str, float, str, str, float | None]]:
    """Return each held or failed READ of the day with what followed, by the definition.

    Read from the test's own state, trade by trade: (clock, level, state, what followed, the
    price that told it). Beyond: the quote's middle doubled less the level, the READ's side.
    """
    trades = state.day_trades("SPY", "2026-12-24")
    told = []
    for change in state._reads["SPY"].changes:
        if change.read_state not in (HELD, FAILED) or change.read_mid is None:
            continue
        up = change.read_side == ABOVE
        beyond = 2 * change.read_mid - change.read_level
        after = [
            price
            for at_ms, price in zip(trades.trade_times_ms, trades.trade_prices, strict=True)
            if at_ms > change.read_ts * 1000.0
        ]
        on = [
            n for n, price in enumerate(after) if (price - beyond if up else beyond - price) > 1e-9
        ]
        back = [
            n
            for n, price in enumerate(after)
            if (change.read_level - price if up else price - change.read_level) > 1e-9
        ]
        first = min(on[:1] + back[:1], default=None)
        what = None if first is None else WENT_ON if on[:1] == [first] else CAME_BACK
        told.append(
            (
                _clock(change.read_ts),
                change.read_level,
                change.read_state,
                str(what),
                None if first is None else after[first],
            )
        )
    return told


def test_each_held_or_failed_read_is_followed_by_the_trades_after_it():
    """SPY 2026-12-24, 11:29 to 12:46 ET: 11 held or failed READs; 6 went on, 5 came back.

    740 held at 11:35:46.695 with the price above and the middle at 740.06: 740.12 is as far
    again, and a trade over it (740.125) came before one under 740: went on. 739.5 failed at
    11:41:43.525, the price above and the middle at 739.565: 739.495 traded before anything
    over 739.63: came back. Each agrees with the definition read trade by trade; another
    day's are not held, and a change that is no held or failed READ is followed by nothing.
    """
    state = _replayed()
    reads = state.reads_followed("SPY", "2026-12-24")
    assert [
        (
            _clock(read["read_ts"]),
            read["read_level"],
            read["read_state"],
            str(read["read_followed"]),
            read["read_followed_price"],
        )
        for read in reads
    ] == _followed_by_hand(state)
    assert reads_day(reads) == {
        "read_version": READ_VERSION,
        "reads_said": 11,
        "reads_went_on": 6,
        "reads_came_back": 5,
    }
    first, fourth = reads[0], reads[3]
    assert (_clock(first["read_ts"]), first["read_level"], first["read_state"]) == (
        "11:35:46.695",
        740.0,
        HELD,
    )
    assert (first["read_mid"], first["read_beyond"]) == (740.06, pytest.approx(740.12))
    assert (first["read_followed"], first["read_followed_price"]) == (WENT_ON, 740.125)
    assert (_clock(fourth["read_ts"]), fourth["read_level"], fourth["read_state"]) == (
        "11:41:43.525",
        739.5,
        FAILED,
    )
    assert (fourth["read_followed"], fourth["read_followed_price"]) == (CAME_BACK, 739.495)
    assert fourth["read_followed_ms"] is not None
    assert _clock(fourth["read_followed_ms"] / 1000.0) == "11:42:00.941"
    assert state.reads_followed("SPY", "2026-12-23") == []
    changes = state._reads["SPY"].changes
    others = [c for c in changes if c.read_state not in (HELD, FAILED)]
    assert len(others) == len(changes) - 11
    assert [followed(c, (), ()) for c in others] == [None] * len(others)
    # with no trade after it a READ is still open, never told
    open_yet = followed(next(c for c in changes if c.read_state == HELD), (), ())
    assert open_yet is not None
    assert (open_yet["read_followed"], open_yet["read_followed_price"]) == (None, None)


@pytest.mark.usefixtures("feed")
def test_the_card_says_the_reads_session_and_record_and_each_read_on_its_hover():
    """The card's two READ lines, from the READs the program holds, then from the marks.

    6 or more of 11 by a fair coin: 1,024 of 2,048, 50%. The record is the sessions marked
    under the READ's version now with the one shown (INDUCED: the same READs held as
    2026-12-23's mark): 22 said. A mark of another version of the rule is never summed, and
    the session shown is read from its own mark once it has one.
    """
    _live_lines(END, STRIKES)
    name = "READ, held or failed at a level"
    rule = (
        "went on = a trade as far again beyond the quote's middle as the middle stood from "
        "the level, before any trade back across the level; equally far each way, so a coin "
        "gives half"
    )
    said = (
        "11 READs said · 6 went on · 5 came back across the level first · a coin gives 6 or "
        "more of 11 50% of the time"
    )
    session, record = push_report_card._read_lines("SPY", [], "2026-12-24")
    assert session["way_said_text"] == f"{name}, this session ({rule}): {said}"
    assert record["way_said_text"] == f"{name}, this rule's record (1 session): {said}"
    hover = str(session["way_hover"]).split("\n")
    assert len(hover) == 11 and record["way_hover"] is None
    assert hover[0] == (
        "10:35:46 CT: 740 held, price above, middle 740.06 → 740.13 traded 10:35:52 CT: went on"
    )
    assert hover[3] == (
        "10:41:43 CT: 739.5 failed, price above, middle 739.57 → 739.50 traded 10:42:00 CT: "
        "came back"
    )
    reads = live.reads_followed("SPY", "2026-12-24")
    # INDUCED: a mark's READ fields alone, the rest of a session's mark left out
    kept: Any = {"reads_day": reads_day(reads), "reads_followed": reads}
    earlier: Any = {**kept, "call_et_date": "2026-12-23"}
    today: Any = {**kept, "call_et_date": "2026-12-24"}
    other: Any = {
        **kept,
        "call_et_date": "2026-12-22",
        "reads_day": {**reads_day(reads), "read_version": "an earlier rule"},
    }
    lines = push_report_card._read_lines("SPY", [other, earlier], "2026-12-24")
    assert lines[1]["way_said_text"] == (
        f"{name}, this rule's record (2 sessions): 22 READs said · 12 went on · 10 came back "
        "across the level first · a coin gives 12 or more of 22 42% of the time"
    )
    live.clear_all_live_state()
    assert push_report_card._read_lines("SPY", [], "2026-12-24") == []
    marked = push_report_card._read_lines("SPY", [today], "2026-12-24")
    assert [line["way_said_text"] for line in marked] == [
        session["way_said_text"],
        record["way_said_text"],
    ]


def test_a_start_that_replays_the_days_messages_holds_the_same_reads():
    """A restart loses no READ: the day's recorded messages make each level's again, the same."""
    took, replayed = _replayed(), _replayed(recorded=True)
    levels = [739.0, 739.5, 740.0, 740.5]
    assert replayed.level_reads("SPY", levels, END) == took.level_reads("SPY", levels, END)
    assert len(took.level_reads("SPY", levels, END)) == 4


def _recorded(db: Path) -> list[tuple]:
    """Every row of level_read_changes at `db`, in the order written, read as the record is."""
    return stored_rows(
        db,
        "level_read_changes",
        "SELECT read_ts, ticker, read_version, read_level, read_state, read_side, read_opposed,"
        " read_trigger, LAST_PRICE, read_mid, read_tolerance, read_quote_flow"
        " FROM level_read_changes ORDER BY rowid",
    )


def _as_rows(state: OrderFlowState) -> list[tuple]:
    """Each change of SPY's READs `state` holds, in the order found, as its row would be."""
    return [
        (
            c.read_ts,
            "SPY",
            READ_VERSION,
            c.read_level,
            c.read_state,
            c.read_side,
            int(c.read_opposed),
            c.read_trigger,
            c.LAST_PRICE,
            c.read_mid,
            c.read_tolerance,
            c.read_quote_flow,
        )
        for c in state._reads["SPY"].changes
    ]


def test_each_change_of_a_read_is_one_row_of_the_record_and_a_replay_writes_none_twice(tmp_path):
    """What the screen said of each level is kept: every change a row, with the rule's version.

    The day's messages through the intake, each change handed to the Recorder as the reader
    hands it: the rows are the changes the intake holds, every digit, in order, 740's eleven
    since noon among them and the failed candidate of 12:24:19.665 with what made it. A
    start's replay of the day finds the same changes: each is the row it already is. INDUCED:
    the same change read by another version of the rule is its own row.
    """
    writer = CaptureWriter(tmp_path / "ed.db")
    took = _replayed()
    due = took.read_changes_due()
    for change in due:
        writer.level_read(change)
    rows = _recorded(writer.db_path)
    assert rows == _as_rows(took)
    assert len(rows) == len(due) > 11
    assert took.read_changes_due() == [], "a change is handed over once"
    # 740's since noon: the eleven the matrix said (the test of its changes above)
    at_740 = [row for row in rows if row[3] == LEVEL and row[0] >= SHOWN]
    assert len(at_740) == 11
    assert at_740[5] == (
        _at(12, 24, 19.665),
        "SPY",
        "2026-12-26.2",
        740.0,
        FAILED,
        ABOVE,
        1,
        MOVED_AWAY,
        740.065,
        740.065,
        pytest.approx(0.0292, abs=1e-9),
        pytest.approx(at_740[5][11]),
    )
    assert at_740[5][11] < 0
    again = _replayed(recorded=True).read_changes_due()
    assert again == due
    for change in again:
        writer.level_read(change)
    assert _recorded(writer.db_path) == rows
    writer.level_read({**due[0], "read_version": "another"})
    assert len(_recorded(writer.db_path)) == len(rows) + 1


def test_the_consoles_reader_hands_each_change_to_the_recorder_as_its_messages_make_it(tmp_path):
    """The live path whole: the bus, the console's reader, the intake, the Recorder's table.

    SPY's messages published a frame at a time, as the stream publishes them, to the reader
    the console runs (streaming._bus_loop), bound to the Recorder as the program binds it
    (capture: on_read_change=writer.level_read): once the reader has taken them all, the
    record holds the changes a state of the test's own makes of the same messages.
    """
    frames = [list(f) for _at_ts, f in groupby(MESSAGES, key=lambda m: m["ts_recv"])]

    async def run() -> list[tuple]:
        daemon = capture.Daemon(MessageBus(), HealthRegistry(), [])
        writer = CaptureWriter(tmp_path / "ed.db")
        ofs.bind_daemon(daemon, on_read_change=writer.level_read)
        assert ofs.start_order_flow_stream()
        try:
            waiting = await until(lambda: [s for s in daemon.bus._subs if s.policy == LATEST], 10)
            for frame in frames:
                for m in frame:
                    on_the_bus(
                        daemon.bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"]
                    )
                await asyncio.sleep(0)
                await until(lambda: not any(s.changed for s in waiting), 10)
            await until(lambda: not live.read_changes_due(), 10)
            return _recorded(writer.db_path)
        finally:
            ofs.stop_order_flow_stream()
            ofs.bind_daemon(None)

    assert asyncio.run(run()) == _as_rows(_replayed())


def test_a_read_is_of_todays_trades_and_of_a_level_on_the_grid():
    """No READ of an earlier day's trades, of a level off the half-dollar grid, or untraded."""
    state = _replayed()
    assert state.level_reads("SPY", [LEVEL], END + 86400.0) == []
    assert state.level_reads("SPY", [740.25], END) == []
    assert state.level_reads("QQQ", [LEVEL], END) == []
    # a level the price never came near is on its side of it, not tested, with no change
    (far,) = state.level_reads("SPY", [700.0], END)
    assert (far.read_now.read_last_said, far.read_now.read_strict, far.read_now.read_phase) == (
        (NOT_TESTED, ABOVE, False),
        ABOVE,
        AWAY,
    )
    assert far.read_changes == ()


def _seen(ts: float, traded: float | None, mid: float, flow: float | None = None) -> Seen:
    """Return an INDUCED message: a trade (or none), the quote's middle, T $0.03, the flow."""
    return Seen(ts, traded, mid, 0.03, flow)


def _run(state: LevelRead, messages: list[Seen]) -> tuple[LevelRead, list[tuple[str, str]]]:
    """Step 740 through `messages`; return its state and each change as (READ, trigger)."""
    said: list[tuple[str, str]] = []
    for seen in messages:
        state, changes = step(LEVEL, state, seen)
        said += [(c.read_state, c.read_trigger) for c in changes]
    return state, said


def test_a_trade_at_the_level_keeps_the_side_it_came_from():
    """INDUCED, by the rule: below, at, below is a touch and a retreat; below, at, above crosses."""
    began, _none = _run(UNSEEN, [_seen(0.0, 739.90, 739.90)])
    assert (began.read_strict, began.read_last_said) == (BELOW, (NOT_TESTED, BELOW, False))
    retreat, said = _run(began, [_seen(1.0, 740.00, 739.99), _seen(2.0, 739.95, 739.95)])
    assert (retreat.read_strict, retreat.read_crossed, said) == (BELOW, (), [])
    through, said = _run(began, [_seen(1.0, 740.00, 739.99), _seen(2.0, 740.05, 740.05)])
    assert (through.read_strict, through.read_crossed, said) == (
        ABOVE,
        (2.0,),
        [(NOT_TESTED, CROSSED)],
    )


def test_a_retest_that_leaves_again_is_held_and_one_after_a_cross_back_is_failed():
    """INDUCED, by the rule, T $0.03: away is over $0.06 beyond 740, at it within $0.03.

    Above 740: away (740.10), back at it (740.02) with no trade across, away again: held. Order
    flow sold while it was back is pressure against the side, said with the READ; a change of
    the flow's sign with the middle away changes nothing. The same after a cross below and
    back inside five minutes is failed: the push below was undone.
    """
    above, _none = _run(UNSEEN, [_seen(0.0, 740.10, 740.10)])
    retest = [_seen(10.0, None, 740.02, -1e6), _seen(20.0, None, 740.10, 1e6)]
    held, said = _run(above, retest)
    assert said == [(HELD, MOVED_AWAY)]
    assert (held.read_verdict, held.read_opposed, held.read_last_said) == (
        HELD,
        True,
        (HELD, ABOVE, True),
    )
    calm, said = _run(above, [_seen(10.0, None, 740.02, 1e6), _seen(20.0, None, 740.10, 1e6)])
    assert (said, calm.read_opposed) == ([(HELD, MOVED_AWAY)], False)
    # the flow's sign alone, at any distance: no change
    assert _run(held, [_seen(30.0, None, 740.10, -1e6), _seen(31.0, None, 740.10, 1e6)])[1] == []
    # the audit's case, T $0.02: the middle 740.10, 739.90, 740.10 with the last trade still
    # above 740. It jumped past the level and was never seen within $0.02 of it: no return,
    # no verdict, the READ still not tested; the mirror below 740 the same
    for traded, mids, side in (
        (740.10, (740.10, 739.90, 740.10), ABOVE),
        (739.90, (739.90, 740.10, 739.90), BELOW),
    ):
        began, _none = _run(UNSEEN, [Seen(0.0, traded, mids[0], 0.02, None)])
        jumped, said = _run(
            began, [Seen(10.0 * k, None, mid, 0.02, None) for k, mid in enumerate(mids[1:], 1)]
        )
        assert said == []
        assert (jumped.read_phase, jumped.read_verdict) == (AWAY, None)
        assert (jumped.read_last_said, jumped.read_strict) == ((NOT_TESTED, side, False), side)
        # seen inside the band on the way, on either side of the level, it is a return
        for inside in (740.01, 739.99):
            back, said = _run(
                began,
                [Seen(10.0, None, inside, 0.02, None), Seen(20.0, None, mids[0], 0.02, None)],
            )
            assert said == [(HELD, MOVED_AWAY)] and back.read_strict == side
    # not far enough to be away, or never back at the level: no verdict
    assert _run(above, [_seen(10.0, None, 740.02), _seen(20.0, None, 740.06)])[1] == []
    assert _run(above, [_seen(10.0, None, 740.04), _seen(20.0, None, 740.10)])[1] == []
    crossed = [_seen(30.0, 739.95, 739.95), _seen(40.0, 740.10, 740.10)]
    back, said = _run(above, crossed)
    assert said == [(NOT_TESTED, CROSSED), (CONTESTED, CROSSED)]
    failed, said = _run(back, retest)
    assert said == [(FAILED, MOVED_AWAY)] and failed.read_last_said == (FAILED, ABOVE, True)
    # a crossing ends it: contested again, the third crossing inside the five minutes
    assert _run(failed, [_seen(50.0, 739.95, 739.95)])[1] == [(CONTESTED, CROSSED)]


def test_a_contest_ends_by_the_clock_at_the_instant_its_window_passes():
    """INDUCED: crossings at 30 s and 40 s; the contest ends at 30 + 300 s, message or none."""
    above, _none = _run(UNSEEN, [_seen(0.0, 740.10, 740.10)])
    contested, _said = _run(above, [_seen(30.0, 739.95, 739.95), _seen(40.0, 740.10, 740.10)])
    assert settled(LEVEL, contested, 330.0) == (contested, ())
    for looked in (330.001, 5000.0):
        after, (change,) = settled(LEVEL, contested, looked)
        assert after.read_last_said == (NOT_TESTED, ABOVE, False)
        assert (change.read_ts, change.read_state, change.read_trigger) == (
            30.0 + CONTEST_SEC,
            NOT_TESTED,
            WINDOW_PASSED,
        )
        assert settled(LEVEL, after, looked + 1.0) == (after, ())
    # a message after it says the end first, at that instant, then its own change
    _state, said = _run(contested, [_seen(400.0, 739.95, 739.95)])
    assert said == [(NOT_TESTED, WINDOW_PASSED), (NOT_TESTED, CROSSED)]


def test_the_tolerance_is_the_usual_ten_second_move_never_under_the_spread():
    """By hand: moves of 0.02, 0.06 and 0.04 have a median of 0.04; a spread of 0.05 is wider."""
    prices = [100.00, 100.02, 100.08, 100.04]
    assert tolerance(prices, 0.01) == pytest.approx(0.04)
    assert tolerance(prices, 0.05) == 0.05
    assert tolerance(prices[:1], 0.01) == 0.01
    assert tolerance([], None) == 0.0
    assert tolerance(prices, None) == pytest.approx(0.04)
    # the levels within reach of a move from 739.80 to 740.10 with $0.06 either side
    assert [c * 0.5 for c in levels_within(739.80, 740.10, 0.06)] == [740.0]
    assert [c * 0.5 for c in levels_within(739.46, 739.56, 0.06)] == [739.5]
    assert list(levels_within(739.60, 739.80, 0.06)) == []
    assert fresh(741.0, 740.10, True)._replace(read_last_said=None) == UNSEEN._replace(
        read_strict=BELOW, read_phase=AWAY
    )
    assert fresh(741.0, None, True) == UNSEEN


def _live_lines(at: float, strikes: list[float]) -> dict:
    """Feed the live state the messages received up to `at`; return the READ lines then."""
    bus = MessageBus()
    price = None
    for m in MESSAGES:
        if m["ts_recv"] > at:
            break
        price = m["content"].get("LAST_PRICE", price)
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        live.push_level_one("LEVELONE_EQUITIES", record)
    steps = live.quote_steps("SPY")
    flow = quote_flow(*steps, price, at * 1000.0)["quote_flow"]
    seen = Beside(
        price,
        flow,
        mid_move(steps[0], at * 1000.0),
        usual_move(*steps, at * 1000.0),
    )
    return dict(read_lines("SPY", strikes, seen, at))


def drawn() -> dict:
    """Return the READ lines the browser test draws: SPY's at 12:34:00 and 12:24:30 ET."""
    live.clear_all_live_state()
    contested = _live_lines(_at(12, 34), STRIKES)
    live.clear_all_live_state()
    candidate = _live_lines(_at(12, 24, 30), STRIKES)
    live.clear_all_live_state()
    return {
        "source": "push.level_read.read_lines on SPY's level one stock messages of "
        "2026-12-24 (tests/fixtures/real_spy_levelone_quotes_2026_12_24.json) through the "
        "live intake, at 12:34:00 ET and at 12:24:30 ET; written by "
        "tests/test_level_read_v1.py write_read_e2e_fixture",
        "contested": contested,
        "candidate": candidate,
    }


def write_read_e2e_fixture() -> None:
    """Regeneration utility (never called by a test), then Prettier, which sets a JSON's layout.

    python -c "import tests.conftest, tests.test_level_read_v1 as t
    t.write_read_e2e_fixture()"
    """
    _E2E.write_text(json.dumps(drawn(), indent=1) + "\n", encoding="utf-8", newline="\n")


@pytest.mark.usefixtures("feed")
def test_the_read_lines_the_browser_draws_are_the_programs_own():
    """The browser test's READ lines are the program's own on the day's messages."""
    assert json.loads(_E2E.read_text(encoding="utf-8")) == drawn(), (
        "drifted from the program; regenerate with write_read_e2e_fixture()"
    )


@pytest.mark.usefixtures("feed")
def test_the_matrix_says_the_read_of_the_strikes_beside_the_price_in_words():
    """12:34:00 ET: SPY 739.93, below 740 and above 739; the nearer strike first.

    740 is contested since 12:31:19 ET (11:31:19 CT): the crossing above at 740.03 was the
    second inside five minutes. Order flow is bought, $6.13M a minute, yet the price is below
    740: pressure toward the strike that has not crossed it is said so, and is no change of
    the READ. Before it the line said, newest first, below and not tested (11:31:16 CT), above
    and not tested (11:29:35), contested (11:24:35): what the screen said then is kept.
    """
    said = _live_lines(_at(12, 34), STRIKES)
    assert said["level_reads_reason"] is None
    near, far = said["level_reads"]
    assert (near["read_level"], far["read_level"]) == (740.0, 739.0)
    assert near == {
        "read_level": 740.0,
        "read_level_text": "740",
        "read_label": "wait",
        "read_candidate": False,
        "read_said": "740 contested",
        "read_where_text": "price 739.93 is below 740",
        "read_pressure_text": "buying-side quote pressure (+$6.13M bought), but price has yet "
        "to reclaim the strike",
        # the minute's prints ran 739.79 to 739.935 (the capture's own): none at 740, none
        # within T (0.03) of it, and no trade across it since 12:31:21
        "read_response_text": "No observed trade at 740. Within 0.03: no observed trade.",
        # the quote's middle stood at 739.915 as the minute began and at 739.925 at its end
        # (the capture's own quotes): up 1.0¢, against the 16.1¢ today's response gives the
        # minute's net imbalance (tests/test_quote_flow_v1.py works that line out by hand)
        "read_mid_move": pytest.approx(0.01, abs=1e-9),
        "read_usual_move": pytest.approx(0.161, abs=5e-4),
        "read_answer_text": "Quote's middle up 1.0¢ over the last minute. Today's usual "
        "response to that minute's quote flow: up 16.1¢ (est.): the price made 6% of it.",
        # the capture is the stock's alone: no option contract is held
        "read_option_legs": [None, None],
        "read_option_legs_est": [None, None],
        "read_options_text": "Calls at 740: not held over the last 5 minutes. Puts at 740: "
        "not held over the last 5 minutes.",
        "read_leans_text": "Leans (est.), they agree. up: quote flow, price · not known: "
        "stock trades, calls, puts.",
        "read_since_text": "since 11:31:19 CT",
        "read_trigger_text": "crossed above at 740.03 · order flow +$4.03M bought a minute",
        "read_past": [
            {"read_said": "below 740, not tested", "read_since_text": "11:31:16 CT"},
            {"read_said": "above 740, not tested", "read_since_text": "11:29:35 CT"},
            {"read_said": "740 contested", "read_since_text": "11:24:35 CT"},
        ],
        "read_past_text": "earlier: 11:31:16 CT below 740, not tested · 11:29:35 CT above 740, "
        "not tested · 11:24:35 CT 740 contested",
    }
    assert "T is its usual 10-second move over the last 30 minutes" in said["level_reads_rule_text"]
    assert "(now 0.03)" in said["level_reads_rule_text"]
    assert said["level_reads_rule_text"].endswith("A candidate is evidence, never an entry.")


def _level_now(crossed: tuple[float, ...]) -> LevelNow:
    """Return 740's state for traded_through: its crossings, T of 0.03 and no quote held."""
    state = UNSEEN._replace(read_strict=ABOVE, read_crossed=crossed)
    return LevelNow(740.0, state, (), 0.03, None)


def test_a_trade_across_a_level_is_told_only_inside_the_last_minute():
    """INDUCED: 740 read at 1,000 s. A crossing 60 s before is told; one older is not.

    Nor is one Schwab timed after the instant, nor a level never crossed.
    """
    assert traded_through(_level_now((940.0,)), 1000.0)
    assert traded_through(_level_now((100.0, 999.9)), 1000.0)
    assert not traded_through(_level_now((939.9,)), 1000.0)
    assert not traded_through(_level_now((1000.5,)), 1000.0)
    assert not traded_through(_level_now(()), 1000.0)


def _kept(price: float, size: float, at_ms: int, bid: float, ask: float) -> KeptPrint:
    """Return a print as the tape keeps it: Schwab's trade and the quote in force then."""
    return KeptPrint(
        price, size, at_ms, at_ms / 1000.0, bid, 1.0, ask, 1.0, None, None, None, "", None
    )


def test_trades_are_signed_on_the_whole_tape_then_counted_at_the_price_and_near_it_apart():
    """INDUCED: five prints, the last minute read at 100 s; the level 740, the reach 0.03.

    A print before the minute sets the tick test of the first one inside it (a midpoint
    trade above the print before is a buy), so signing after cutting the tape to the minute
    would lose that side. 740.029 is near 740, never at it. A print with no quote and no
    price change before it has no side: seen, counted, summed by none.
    """
    tape = [
        _kept(739.99, 100.0, 30_000, 739.98, 740.0),  # before the minute: sets the tick
        _kept(740.0, 200.0, 50_000, 739.99, 740.01),  # at 740, at the midpoint, an uptick: bought
        _kept(740.0, 50.0, 60_000, 740.0, 740.02),  # at 740, under the midpoint: sold
        _kept(740.029, 300.0, 70_000, 740.02, 740.03),  # near 740, over the midpoint: bought
        _kept(740.5, 900.0, 80_000, 740.49, 740.5),  # farther than the reach: neither group
    ]
    assert net_at_price(tape, (60.0, 100_000.0), 740.0, 0.03) == ((2, 150.0), (1, 300.0))
    # cut to the minute first, the midpoint trade would have no tick to read and no side
    assert net_at_price(tape[1:], (60.0, 100_000.0), 740.0, 0.03) == ((2, -50.0), (1, 300.0))
    # no print at the level: none seen there; a print Schwab timed after the instant is not read
    assert net_at_price(tape, (60.0, 100_000.0), 741.0, 0.03) == ((0, None), (0, None))
    # read at 55 s the print at 30 s is inside the minute and near 740: at its own midpoint
    # with no price before it, so it is seen and has no side
    assert net_at_price(tape, (60.0, 55_000.0), 740.0, 0.03) == ((1, 200.0), (1, None))
    unsided = [
        KeptPrint(740.0, 10.0, 50_000, 50.0, None, None, None, None, None, None, None, "", None)
    ]
    assert net_at_price(unsided, (60.0, 100_000.0), 740.0, 0.03) == ((1, None), (0, None))


def _response_at(hour: int, minute: int, second: int) -> tuple[str, list[KeptPrint]]:
    """Return 740's response line at an ET instant of the capture, and the minute's prints."""
    live.clear_all_live_state()
    at = _at(hour, minute, second)
    said = _live_lines(at, STRIKES)
    line = next(line for line in said["level_reads"] if line["read_level"] == 740.0)
    minute_of = [
        p
        for p in live.prints("SPY")
        if p.TRADE_TIME_MILLIS is not None and at * 1000.0 - 60_000.0 <= p.TRADE_TIME_MILLIS
    ]
    return line["read_response_text"], minute_of


@pytest.mark.usefixtures("feed")
def test_with_every_print_above_the_strike_no_trade_at_it_is_said():
    """11:35:34 ET, the audit's case: every print of the minute before was above 740.

    Read from the capture's own prints: none at 740, so the line says no trade was observed
    there, whatever traded near it; it never says selling at 740.
    """
    said, minute_of = _response_at(11, 35, 34)
    assert minute_of
    assert all(p.LAST_PRICE > 740.0 for p in minute_of)
    assert said.startswith("No observed trade at 740. Within ")
    assert "Traded" not in said


@pytest.mark.usefixtures("feed")
def test_a_trade_across_the_strike_inside_the_minute_is_said_with_its_way():
    """SPY traded 740.029 at 12:31:19.746 ET, above 740, and 739.99 at 12:31:21.760, below.

    Read from the capture's own prints. At 12:31:21, with the first received and the second
    not yet, the line ends that the price traded up through 740; at 12:31:30, down through
    it: the newest trade across. What happened, never whether it stays there.
    """
    for second, way in ((21, "up"), (30, "down")):
        said, _minute = _response_at(12, 31, second)
        assert said.endswith(f" Traded {way} through 740.")


@pytest.mark.usefixtures("feed")
def test_a_held_level_is_the_reads_own_verdict_and_the_trades_line_says_only_the_trades():
    """12:24:30 ET, the capture's one candidate: 740 regained, the push back below failed.

    The verdict is the READ's own rule, on its own line. The trades line beneath it says the
    prints at 740 and near it and no more: no word of holding, and no trade across 740 in
    the last minute (the last was before 12:23:30).
    """
    said, minute_of = _response_at(12, 24, 30)
    assert sum(p.LAST_PRICE == 740.0 for p in minute_of) >= 3  # the capture: 3 prints at 740
    assert said.startswith("At 740: ")
    assert "holding" not in said.lower()
    assert "Traded" not in said


@pytest.mark.usefixtures("feed")
def test_a_candidate_is_labelled_one_and_what_made_it_is_said():
    """12:24:30 ET, ten seconds into the stretch's one candidate: SPY at 740.00, exactly.

    The READ leads with what the strike did: regained, the push back below failed, with the
    selling pressure seen on the retest. What made it: the quote's middle at 740.07 (740.065),
    over 2 x T ($0.06) from the strike, and the order flow then. The price is at the strike:
    one line, no second strike beside it.
    """
    said = _live_lines(_at(12, 24, 30), STRIKES)
    (line,) = said["level_reads"]
    assert (line["read_label"], line["read_candidate"]) == ("candidate", True)
    assert line["read_said"] == (
        "740 regained; the push back below failed (selling pressure on the retest)"
    )
    assert line["read_where_text"] == "price 740.00 is at 740"
    assert line["read_since_text"] == "since 11:24:19 CT"
    assert line["read_trigger_text"] == (
        "left the strike after a retest: the quote's middle 740.07, over 2 × T (0.06) from "
        "it · order flow -$2.75M sold a minute"
    )
    assert [p["read_said"] for p in line["read_past"]] == [
        "740 contested",
        "above 740, not tested",
        "below 740, not tested",
    ]


@pytest.mark.usefixtures("feed")
def test_a_ticker_with_no_best_quote_is_read_by_its_crossings_alone_and_says_so():
    """INDUCED: SPY's messages with the bid and ask taken out: a ticker Schwab quotes none of.

    With no quote there is no middle to be away from a level or back at it: no retest is
    judged, so no READ is held or failed. The crossings are the trades' own: every other
    change of 740 from 12:00 ET stands at its instant, and the rule says why with the lines.
    """
    bus = MessageBus()
    for m in MESSAGES:
        content = {k: v for k, v in m["content"].items() if k not in ("BID_PRICE", "ASK_PRICE")}
        record = on_the_bus(bus, "LEVELONE_EQUITIES", content, m["ts_recv"], m["timestamp"])
        live.push_level_one("LEVELONE_EQUITIES", record)
    (now,) = live.level_reads("SPY", [LEVEL], END)
    assert now.read_mid is None
    got = [
        (_clock(c.read_ts), c.read_state, c.read_trigger)
        for c in now.read_changes
        if c.read_ts >= SHOWN
    ]
    assert got == [
        ("12:02:41.402", NOT_TESTED, CROSSED),
        ("12:07:34.529", CONTESTED, CROSSED),
        ("12:16:43.209", NOT_TESTED, WINDOW_PASSED),
        ("12:17:44.285", NOT_TESTED, CROSSED),
        ("12:17:52.474", CONTESTED, CROSSED),
        ("12:29:35.252", NOT_TESTED, WINDOW_PASSED),
        ("12:31:16.566", NOT_TESTED, CROSSED),
        ("12:31:19.747", CONTESTED, CROSSED),
        ("12:36:19.747", NOT_TESTED, WINDOW_PASSED),
    ]
    # at the capture's end, 12:46 ET: 740's contest ended at 12:36:19; 739 was crossed at
    # 12:42:49.779 and 12:42:59.295, a contest until 12:47:49
    said = read_lines("SPY", STRIKES, Beside(739.93, None), END)
    assert said["level_reads_rule_text"].endswith(NO_QUOTE)
    assert [line["read_said"] for line in said["level_reads"]] == [
        "below 740, not tested",
        "739 contested",
    ]


@pytest.mark.usefixtures("feed")
def test_a_strike_at_no_half_dollar_of_price_has_no_read_and_the_matrix_says_so():
    """INDUCED: strikes of 739.75 and 740.25, which SPY does not list, at 12:34:00 ET.

    SPY is at 739.93 then, between them.

    A READ is kept at each half dollar of price. A strike at none has none, and the matrix
    says that of it, never that the ticker has not traded: beside the READ of the strike that
    has one, and alone when neither has.
    """
    said = _live_lines(_at(12, 34), [739.75, 740.0])
    assert [line["read_level"] for line in said["level_reads"]] == [740.0]
    assert said["level_reads_reason"] == OFF_GRID.format("739.75")
    said = read_lines("SPY", [739.75, 740.25], Beside(739.93, None), _at(12, 34))
    assert said["level_reads"] == []
    assert said["level_reads_reason"] == " · ".join(
        [OFF_GRID.format("739.75"), OFF_GRID.format("740.25")]
    )


@pytest.mark.usefixtures("feed")
def test_with_no_price_or_no_trade_today_the_matrix_says_why_there_is_no_read():
    """No live price, or no trade of the ticker today: no line, and the reason in words."""
    assert (
        read_lines("SPY", [739.0, 740.0], Beside(None, None), END)["level_reads_reason"] == NO_PRICE
    )
    none = read_lines("SPY", [739.0, 740.0], Beside(739.5, None), END)
    assert (none["level_reads"], none["level_reads_reason"]) == ([], NO_READ)
    # the strikes the price lies between, the nearer first; one when it is at a strike
    strikes = [738.0, 739.0, 740.0, 741.0]
    assert beside(strikes, 739.93) == [740.0, 739.0]
    assert beside(strikes, 739.2) == [739.0, 740.0]
    assert beside(strikes, 739.5) == [739.0, 740.0]
    assert beside(strikes, 740.0) == [740.0]
    assert beside(strikes, 737.0) == [738.0]
    assert beside(strikes, 742.0) == [741.0]


#: the fields of a quote a middle is worked out from by hand, and its time
QUOTED = ("BID_PRICE", "ASK_PRICE", "QUOTE_TIME_MILLIS")


def _mid_at(at_ms: float, received: float) -> float:
    """Return the middle of the last whole quote Schwab timed at or before `at_ms`, by hand.

    Of the messages received by `received` alone: one Schwab timed before it and sent after
    (12:31:21 ET has one, timed 277 ms before and received 156 ms after) is not known then.
    """
    held: dict[str, float] = {}
    mid = None
    for m in MESSAGES:
        item = m["content"]
        # a field Schwab does not send again stands: the quote and its time as held
        after = {**held, **{k: item[k] for k in QUOTED if k in item}}
        if m["ts_recv"] > received or (len(after) == len(QUOTED) and after[QUOTED[2]] > at_ms):
            break
        held = after
        if len(held) == len(QUOTED):
            mid = (held["BID_PRICE"] + held["ASK_PRICE"]) / 2.0
    assert mid is not None
    return mid


@pytest.mark.usefixtures("feed")
def test_three_moments_in_sequence_say_whether_the_price_answered_the_flow():
    """12:24:30, 12:31:21 and 12:34:00 ET at 740: the flow, the price's answer, the leans.

    The quote's middle over each minute is the capture's own, worked out here by hand
    (_mid_at). At 12:24:30 sellers pressed and the price fell 8.0¢, 88% of what today's
    response gives that flow: the price answered. At 12:31:21 the quote flow was bought and
    the price fell 15.5¢: it moved against the flow, and the readings disagree. At 12:34:00
    the flow was bought again and the price rose 1.0¢ of a usual 16.1¢: buying that the
    price has barely answered. No call or put is held (the capture is the stock's alone),
    and each line says so. Beside each answer the minute's refill of the best quote, its
    shares worked out here by hand from the capture's own quotes
    (tests.test_quote_flow_v1.refill_by_hand): at 12:34:00 the ask got back 83% of what
    was removed from it and the bid 168%: the buying was mostly absorbed.
    """
    refills = {
        (12, 24, 30): (
            [4_960.0, 7_800.0, 15_360.0, 13_880.0],
            (157, 90),
            "Best ask, shares: 4,960 removed, 7,800 added (157% refilled). "
            "Best bid: 15,360 removed, 13,880 added (90% refilled). "
            "Removed is traded or cancelled, last minute (est.).",
        ),
        (12, 31, 21): (
            [11_280.0, 11_920.0, 4_560.0, 8_840.0],
            (106, 194),
            "Best ask, shares: 11,280 removed, 11,920 added (106% refilled). "
            "Best bid: 4,560 removed, 8,840 added (194% refilled). "
            "Removed is traded or cancelled, last minute (est.).",
        ),
        (12, 34, 0): (
            [10_360.0, 8_560.0, 9_600.0, 16_080.0],
            (83, 168),
            "Best ask, shares: 10,360 removed, 8,560 added (83% refilled). "
            "Best bid: 9,600 removed, 16,080 added (168% refilled). "
            "Removed is traded or cancelled, last minute (est.).",
        ),
    }
    want = {
        (12, 24, 30): (
            -0.08,
            "Quote's middle down 8.0¢ over the last minute. Today's usual response to that "
            "minute's quote flow: down 9.1¢ (est.): the price made 88% of it.",
            "Leans (est.), they agree. down: stock trades, quote flow, price · not known: "
            "calls, puts.",
        ),
        (12, 31, 21): (
            -0.155,
            "Quote's middle down 15.5¢ over the last minute. Today's usual response to that "
            "minute's quote flow: up 6.9¢ (est.): the price moved against it.",
            "Leans (est.), they disagree. up: quote flow · down: stock trades, price · not "
            "known: calls, puts.",
        ),
        (12, 34, 0): (
            0.01,
            "Quote's middle up 1.0¢ over the last minute. Today's usual response to that "
            "minute's quote flow: up 16.1¢ (est.): the price made 6% of it.",
            "Leans (est.), they agree. up: quote flow, price · not known: stock trades, "
            "calls, puts.",
        ),
    }
    for clock, (moved, answer, leans) in want.items():
        live.clear_all_live_state()
        at = _at(*clock)
        line = next(
            line for line in _live_lines(at, STRIKES)["level_reads"] if line["read_level"] == 740.0
        )
        by_hand = _mid_at(at * 1000.0, at) - _mid_at(at * 1000.0 - 60_000.0, at)
        assert by_hand == pytest.approx(moved, abs=1e-9), clock
        assert line["read_mid_move"] == pytest.approx(by_hand, abs=1e-9), clock
        assert (line["read_answer_text"], line["read_leans_text"]) == (answer, leans), clock
        shares, (ask_pct, bid_pct), refilled = refills[clock]
        assert refill_said(refill_now(live.quote_steps("SPY")[0], at * 1000.0)) == refilled, clock
        if shares:
            assert refill_by_hand(MESSAGES, at * 1000.0, at) == shares, clock
            assert round(100 * shares[1] / shares[0]) == ask_pct, clock
            assert round(100 * shares[3] / shares[2]) == bid_pct, clock


def _option_item(symbol: str, at: float, volume: float, trade: tuple[float, float] | None) -> dict:
    """Return an INDUCED LEVELONE_OPTIONS message: a contract's volume, and its last trade."""
    quote = {"BID_PRICE": 1.0, "ASK_PRICE": 1.1, "BID_SIZE": 50, "ASK_SIZE": 60}
    content = {"key": symbol, "TOTAL_VOLUME": volume, "QUOTE_TIME_MILLIS": at * 1000.0, **quote}
    if trade is not None:
        price, size = trade
        content |= {"LAST_PRICE": price, "LAST_SIZE": size, "TRADE_TIME_MILLIS": at * 1000.0}
    return {"content": content, "ts_recv": at, "timestamp": int(at * 1000)}


@pytest.mark.usefixtures("feed")
def test_a_strikes_calls_and_puts_are_said_apart_and_lean_with_the_rest():
    """12:34:00 ET, with calls and puts over the last five minutes, through the live look-back.

    INDUCED: the capture holds no option message, so three contracts of SPY's recorded chain
    of 2026-11-23 are placed at 740 and 739 and sent option messages on the capture's day,
    each quoted 1.00 at 1.10 from 12:28:00 ET, before the window begins at 12:29. The 740
    call: 120 traded at the ask (bought), then 95 more with a last trade of 80 at the bid
    (80 sold, 15 of no side). The 740 put: 40 at the ask, 10 at the bid. The 739 call: no
    trade. 739 has no put. Each side is said apart with its unknown contracts, never summed;
    calls bought lean up and puts bought lean down, so with the quote flow and the price up
    the readings at 740 disagree, and the line says which. A side with no trade says so, and
    one not held says that, never a 0.
    """
    chain = read_chain(
        fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")["chain_rows"]
    )
    call, put = (next(c for c in chain if c.strikePrice == 721.0 and c.putCall == s) for s in SIDES)
    other = next(c for c in chain if c.strikePrice == 722.0 and c.putCall == "CALL")
    assert call.symbol and put.symbol and other.symbol
    listed = [replace(call, strikePrice=740.0), replace(put, strikePrice=740.0)]
    listed.append(replace(other, strikePrice=739.0))
    live.clear_all_live_state()
    at = _at(12, 34)
    _live_lines(at, STRIKES)
    bus = MessageBus()
    for symbol, clock, volume, trade in (
        (call.symbol, (12, 28), 1000.0, None),
        (put.symbol, (12, 28), 500.0, None),
        (other.symbol, (12, 28), 300.0, None),
        (call.symbol, (12, 30), 1120.0, (1.1, 120.0)),
        (put.symbol, (12, 30), 540.0, (1.1, 40.0)),
        (call.symbol, (12, 31), 1215.0, (1.0, 80.0)),
        (put.symbol, (12, 31), 550.0, (1.0, 10.0)),
    ):
        m = _option_item(symbol, _at(*clock), volume, trade)
        record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(live._LIVE_STATE, "LEVELONE_OPTIONS", record)
    steps = live.quote_steps("SPY")
    moved, usual = mid_move(steps[0], at * 1000.0), usual_move(*steps, at * 1000.0)
    near, far = read_lines("SPY", STRIKES, Beside(739.925, 1.0, moved, usual, listed), at)[
        "level_reads"
    ]
    assert (near["read_level"], far["read_level"]) == (740.0, 739.0)
    assert (near["read_option_legs"], near["read_options_text"], near["read_leans_text"]) == (
        [[120.0, 80.0, 15.0], [40.0, 10.0, 0.0]],
        "Calls at 740, last 5 minutes: 120 bought · 80 sold · 15 side unknown (est.), none of "
        "them given a side by the quote over their volume step. Puts at 740, last 5 minutes: 40 "
        "bought · 10 sold · 0 side unknown (est.).",
        "Leans (est.), they disagree. up: quote flow, price, calls · down: puts · not known: "
        "stock trades.",
    )
    assert (far["read_option_legs"], far["read_options_text"], far["read_leans_text"]) == (
        [[0.0, 0.0, 0.0], None],
        "Calls at 739: none traded in the last 5 minutes. Puts at 739: not held over the last "
        "5 minutes.",
        "Leans (est.), they agree. up: quote flow, price · even: calls · not known: stock "
        "trades, puts.",
    )


@pytest.mark.usefixtures("feed")
def test_contracts_of_no_side_are_said_as_estimated_and_lean_at_the_trust_they_are_given():
    """INDUCED option messages at 740: 10 calls sold by their trade, then a step of 60.

    12:30 ET: 10 calls trade at the bid of 1.00: sold. 12:31 ET: the volume rises 60 and the
    step's last trade is 5 at the ask of 1.10: bought; the other 55 have no side. Over that
    step the ask's size fell from 60 to 20 at an unchanged 1.10: 40 contracts taken at the
    ask are estimated bought, the other 15 stay unknown. The line says the estimate apart,
    with the share the leans count it at. With no morning told that share is 0 and the
    calls lean down, by 5 bought less 10 sold; at an INDUCED trust of 40% for a trade's own
    side and 50% for an estimated one, 0.4 x -5 + 0.5 x 40 = +18: up; with no trust in
    either part the calls' lean is not known, never even.
    """
    chain = read_chain(
        fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")["chain_rows"]
    )
    call = next(c for c in chain if c.strikePrice == 721.0 and c.putCall == "CALL")
    assert call.symbol
    listed = [replace(call, strikePrice=740.0)]
    live.clear_all_live_state()
    at = _at(12, 34)
    _live_lines(at, STRIKES)
    bus = MessageBus()
    opened = _option_item(call.symbol, _at(12, 28), 1000.0, None)
    sold = _option_item(call.symbol, _at(12, 30), 1010.0, (1.0, 10.0))
    taken = _option_item(call.symbol, _at(12, 31), 1070.0, (1.1, 5.0))
    taken["content"]["ASK_SIZE"] = 20
    for m in (opened, sold, taken):
        record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(live._LIVE_STATE, "LEVELONE_OPTIONS", record)
    steps = live.quote_steps("SPY")
    moved, usual = mid_move(steps[0], at * 1000.0), usual_move(*steps, at * 1000.0)

    def near(trust: SideTrust) -> ReadLine:
        seen = Beside(739.925, 1.0, moved, usual, listed, trust)
        return read_lines("SPY", STRIKES, seen, at)["level_reads"][0]

    unchecked = near(NO_MORNINGS)
    assert (NO_MORNINGS.estimated, NO_MORNINGS.measured > 0) == (0.0, True)
    assert unchecked["read_level"] == 740.0
    assert unchecked["read_option_legs"] == [[5.0, 10.0, 55.0], None]
    assert unchecked["read_option_legs_est"] == [[40.0, 0.0], None]
    assert unchecked["read_options_text"] == (
        "Calls at 740, last 5 minutes: 5 bought · 10 sold · 55 side unknown (est.), of them 40 "
        "bought · 0 sold by the quote over their volume step (est., counted at 0%). Puts at "
        "740: not held over the last 5 minutes."
    )
    assert "down: calls" in unchecked["read_leans_text"]
    checked = near(SideTrust(0.4, 0.5, 20, 20))
    assert "counted at 50%" in checked["read_options_text"]
    assert "calls" in checked["read_leans_text"].split("up: ")[1].split(" · ")[0]
    assert trusted_net((5.0, 10.0, 55.0), (40.0, 0.0), SideTrust(0.4, 0.5, 20, 20)) == 18.0
    untrusted = near(SideTrust(0.0, 0.0, 20, 20))
    assert "calls" in untrusted["read_leans_text"].split("not known: ")[1]
    assert trusted_net((5.0, 10.0, 55.0), (40.0, 0.0), SideTrust(0.0, 0.0, 20, 20)) is None


def test_an_index_quote_of_no_size_is_no_quote_and_steps_no_level_under_the_index():
    """Real data (tests/fixtures/real_day_change_2026_12_03_05.json): an index's quote has no size.

    Schwab sends each index a BID_SIZE and an ASK_SIZE of 0, $NDX and $VIX a bid and an ask of
    0 with them, $SPX prices (7,235.14 and 7,337.17 at its last message). The READ takes no
    middle and no spread of one. $NDX at 26,895.3871 and $VIX at 21.67, one message each, step
    no level; $SPX, last at 7,347.50 then at 7,297.07, holds the 101 levels a trade crossed or
    reached, 7,297.50 to 7,347.50, and no other. A middle of 0 held all 53,791 levels from 0 to
    26,895 after $NDX's one message, and $SPX's spread of 102.03 held 939.
    """
    indexes = sorted(
        (
            m
            for m in fixture_json("real_day_change_2026_12_03_05.json")["messages"]
            if m["content"]["key"].startswith("$")
        ),
        key=lambda m: m["ts_recv"],
    )
    newest: dict[str, dict[str, Any]] = {}
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    for m in indexes:
        newest.setdefault(m["content"]["key"], {}).update(m["content"])
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"])
        apply_record(state, "LEVELONE_EQUITIES", record)
    assert {k: (q["BID_SIZE"], q["ASK_SIZE"]) for k, q in newest.items()} == {
        "$NDX": (0, 0),
        "$SPX": (0, 0),
        "$VIX": (0, 0),
    }
    assert {k: (q["BID_PRICE"], q["ASK_PRICE"]) for k, q in newest.items()} == {
        "$NDX": (0, 0),
        "$SPX": (7235.14, 7337.17),
        "$VIX": (0, 0),
    }
    held = {sym: [c * 0.5 for c in sorted(reads.levels)] for sym, reads in state._reads.items()}
    assert held == {
        "$NDX": [],
        "$SPX": [7297.5 + 0.5 * i for i in range(101)],
        "$VIX": [],
    }
    assert {(reads.mid, reads.quoted) for reads in state._reads.values()} == {(None, False)}
