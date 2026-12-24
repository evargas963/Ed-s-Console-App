"""The order flow imbalance at a stock's best bid and ask, and the price's response to it.

The matrix's Now panel (operator, messages 282 and 307). The imbalance is Cont, Kukanov and
Stoikov's (docs/SOURCES.md cont-kukanov-stoikov-2014, section 2.1): between two observations of
the best quote, the bid's size when its price did not fall, less the old bid's size when its
price did not rise, less the ask's size when its price did not rise, plus the old ask's size
when its price did not fall. The response is the move of the mid per share of net imbalance in
the last half hour (the paper's section 3.2, its half-hour subsamples), over the same over today,
each the line through zero of every 10 seconds' move on their net imbalance (its section 3.1).

Real data, each message as Schwab sent it: SPY's 226 LEVELONE_EQUITIES messages received from
2026-12-11 13:56:00 ET up to 14:00:00 ET
(tests/fixtures/real_spy_levelone_quotes_2026_12_11.json), put on a bus as the daemon puts them
and taken as the console takes them. Each expected value is worked out here from those messages
by the definition above, or by hand. A condition Schwab has not sent is INDUCED, and says so.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime

import pytest

from app.market_data.schwab.streaming import capture
from app.options.order_flow import state as live
from app.options.order_flow.state import OrderFlowState
from calc.quote_flow import (
    EVEN,
    NO_INTERVALS,
    NO_PRICE,
    NO_QUOTES,
    NO_USUAL_MOVE,
    FlowInterval,
    QuoteStep,
    from_middle,
    interval_with,
    quote_flow,
    quote_step,
    response_note,
)
from option_contract import QUOTE_FIELDS, StreamedTop, streamed_top
from stream_spine import LOG, CaptureWriter, MessageBus, held_key
from tests.feed_live_helper import apply_record, on_the_bus
from tests.shared_helpers import fixture_json, until
from time_et import ET

MESSAGES = fixture_json("real_spy_levelone_quotes_2026_12_11.json")["messages"]
#: 14:00:00 ET of the fixture's day, the instant it ends at, in Schwab's milliseconds
NOW_MS = datetime(2026, 12, 11, 14, 0, 0, tzinfo=ET).timestamp() * 1000.0
SIDES = ("BID_PRICE", "BID_SIZE", "ASK_PRICE", "ASK_SIZE")


def _replayed() -> OrderFlowState:
    """Return an order-flow state of the test's own after the recorded messages, in order."""
    bus = MessageBus()
    state = OrderFlowState()
    state.current = bus.current
    for m in MESSAGES:
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(state, "LEVELONE_EQUITIES", record)
    return state


def _by_the_paper() -> list[tuple[float, float, float]]:
    """Return each quote change of the messages as (Schwab's time, imbalance, mid), by the paper.

    The best quote held is each field's newest; a message that carries a field of the quote is
    one observation of it, and its imbalance is read against the quote held before it, once
    both are whole.
    """
    held: dict[str, float] = {}
    out: list[tuple[float, float, float]] = []
    for m in MESSAGES:
        content = m["content"]
        if not any(f in content for f in QUOTE_FIELDS):
            continue
        before = dict(held)
        held.update({f: content[f] for f in (*SIDES, "QUOTE_TIME_MILLIS") if f in content})
        if not all(f in before for f in SIDES) or "QUOTE_TIME_MILLIS" not in held:
            continue
        bid, ask, was_bid, was_ask = (
            held["BID_PRICE"],
            held["ASK_PRICE"],
            before["BID_PRICE"],
            before["ASK_PRICE"],
        )
        imbalance = 0.0
        if bid >= was_bid:
            imbalance += held["BID_SIZE"]
        if bid <= was_bid:
            imbalance -= before["BID_SIZE"]
        if ask <= was_ask:
            imbalance -= held["ASK_SIZE"]
        if ask >= was_ask:
            imbalance += before["ASK_SIZE"]
        out.append((held["QUOTE_TIME_MILLIS"], imbalance, (bid + ask) / 2.0))
    return out


def _top(bid: float, bid_size: float, ask: float, ask_size: float) -> StreamedTop:
    """Return a best quote of the given sides, timed 1,000 ms."""
    return streamed_top(
        {
            "BID_PRICE": bid,
            "BID_SIZE": bid_size,
            "ASK_PRICE": ask,
            "ASK_SIZE": ask_size,
            "QUOTE_TIME_MILLIS": 1000,
        }
    )


def test_a_quote_change_is_the_papers_imbalance_by_hand():
    was = _top(10.00, 300, 10.02, 500)
    # the bid rises: its whole new size is added (+400); the ask holds its price: -700 + 500
    assert quote_step(was, _top(10.01, 400, 10.02, 700)) == QuoteStep(1000, 200.0, 10.015)
    # the bid falls: the old size is taken whole (-300); the ask falls: its new size (-200)
    assert quote_step(was, _top(9.99, 900, 10.01, 200)) == QuoteStep(1000, -500.0, 10.0)
    # both prices hold: the bid's change in size (+50) less the ask's (-100)
    assert quote_step(was, _top(10.00, 350, 10.02, 400)) == QuoteStep(1000, 150.0, 10.01)
    # the ask rises: the old ask's size was taken (+500); the bid holds: no change
    assert quote_step(was, _top(10.00, 300, 10.03, 800)) == QuoteStep(1000, 500.0, 10.015)


def test_a_quote_not_whole_makes_no_step():
    whole = _top(10.00, 300, 10.02, 500)
    no_size = streamed_top({"BID_PRICE": 10.0, "ASK_PRICE": 10.02, "QUOTE_TIME_MILLIS": 1000})
    assert quote_step(no_size, whole) is None
    assert quote_step(whole, no_size) is None


def test_an_index_has_no_order_flow():
    # INDUCED: a quote with no size on either side, as an index has no orders; never "$0 even"
    assert quote_step(_top(10.00, 0, 10.02, 0), _top(10.01, 0, 10.03, 0)) is None


def test_the_recorded_quotes_steps_are_the_papers_and_each_interval_is_their_net():
    recent, intervals = _replayed().quote_steps("SPY")
    paper = _by_the_paper()
    assert len(paper) > 100, "the capture holds quote changes"
    # the steps kept are those of the last two windows (120 s) before the newest
    newest = paper[-1][0]
    kept = [step for step in paper if step[0] >= newest - 120_000.0]
    assert [tuple(s) for s in recent] == kept
    # each 10 seconds: the net of its steps, from the mid the one before ended at to its last
    by_interval: dict[int, list[tuple[float, float, float]]] = {}
    for step in paper:
        by_interval.setdefault(int(step[0] // 10_000), []).append(step)
    assert [i.flow_interval for i in intervals] == sorted(by_interval)
    assert len(intervals) >= 20
    last_mid = paper[0][2]
    for interval in intervals:
        steps = by_interval[interval.flow_interval]
        assert interval.net == pytest.approx(sum(s[1] for s in steps), abs=1e-9)
        assert (interval.first_mid, interval.last_mid) == (last_mid, steps[-1][2])
        last_mid = steps[-1][2]


def _recorded(db, messages: list[dict]) -> MessageBus:
    """Record `messages` in `db` as the Recorder does, from the bus the stream puts them on."""
    bus = MessageBus()
    writer = CaptureWriter(db, batch_rows=1, batch_sec=0.01)

    async def go() -> None:
        stop = asyncio.Event()
        task = asyncio.create_task(writer.run(bus.subscribe("", policy=LOG), stop=stop))
        await asyncio.sleep(0)
        for m in messages:
            on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        await until(lambda: writer.status()["rows_written"] == len(messages))
        stop.set()
        await task

    asyncio.run(go())
    return bus


#: a stop, and the next start, halfway through the capture's 13:58
STOP = datetime(2026, 12, 11, 13, 58, 30, tzinfo=ET).timestamp()


def _taken(messages: list[dict]) -> OrderFlowState:
    """Return a state of the test's own, never stopped, after `messages` on one bus, in order."""
    bus = MessageBus()
    state = OrderFlowState()
    state.current = bus.current
    for m in messages:
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(state, "LEVELONE_EQUITIES", record)
    return state


def _restarted(db, restored: bool) -> tuple[list[dict], tuple[list, list]]:
    """Run the program to STOP, recording, then start it again on `db`; return its quote steps.

    INDUCED: at the new connection Schwab's whole record of SPY (a subscription's first message),
    stamped after every field it held. The new program's own messages come while the record is
    replayed (capture.replay_quotes), wait (state.OrderFlowState.hold), and are taken after it
    (take_held, `restored` or not). Returns the new connection's messages, and the steps.
    """
    old = _recorded(db, [m for m in MESSAGES if m["ts_recv"] < STOP])
    held = old.current[held_key("LEVELONE_EQUITIES", "SPY")][1]
    newest = max(stamp[0] for stamp in held["field_ts"].values())
    whole = {"content": dict(held["content"]), "ts_recv": STOP, "timestamp": newest + 1}
    new = [whole, *(m for m in MESSAGES if m["ts_recv"] >= STOP)]
    live.clear_all_live_state()
    try:
        live.hold_look_back()
        bus = MessageBus()
        for m in new:
            record = on_the_bus(
                bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"]
            )
            live.push_level_one("LEVELONE_EQUITIES", record)
        assert live.quote_steps("SPY") == ([], []), "the start's own quotes wait for the replay"
        capture.replay_quotes(db, STOP, lambda: STOP)
        live.take_held_look_back("LEVELONE_EQUITIES", restored=restored)
        return new, live.quote_steps("SPY")
    finally:
        live.clear_all_live_state()


def test_a_start_reads_the_days_minutes_as_the_program_that_never_stopped(tmp_path):
    """A restart halfway: the start replays the day's recorded quotes, then takes its own.

    Its minutes, and so its usual response, are those of the program that never stopped and
    took the new connection's whole record there too: from the capture's first minute, not the
    start's.
    """
    new, restarted = _restarted(tmp_path / "ed.db", restored=True)
    never = _taken([*(m for m in MESSAGES if m["ts_recv"] < STOP), *new])
    assert restarted == never.quote_steps("SPY")
    first = int(_by_the_paper()[0][0] // 10_000)
    assert restarted[1][0].flow_interval == first < int(STOP // 10) - 6, "the day's, not the run's"


def test_a_start_whose_restore_failed_reads_its_own_minutes_alone(tmp_path):
    """INDUCED: the restore failed. The minutes begin with the start's: none is part of a day."""
    new, restarted = _restarted(tmp_path / "ed.db", restored=False)
    assert restarted == _taken(new).quote_steps("SPY")
    assert int(STOP // 10) <= restarted[1][0].flow_interval < int(STOP // 10) + 6


def test_a_stocks_replay_that_ends_takes_its_quotes_while_the_options_still_wait():
    """A start holds each service's versions until its own replay ends, not until both end.

    SPY's messages and an option contract's (SPY's 0DTE 721 call of 2026-11-23, the record's)
    come while both are held. Once the stocks' replay ends, SPY's quote steps are taken, and the
    contract's version still waits for its own; it is taken once that ends.
    """
    option = next(
        m
        for m in fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")["messages"]
        if "TOTAL_VOLUME" in m["content"]
    )
    contract = option["content"]["key"]
    live.clear_all_live_state()
    try:
        live.hold_look_back()
        bus = MessageBus()
        for service, m in [("LEVELONE_OPTIONS", option)] + [
            ("LEVELONE_EQUITIES", m) for m in MESSAGES
        ]:
            record = on_the_bus(bus, service, m["content"], m["ts_recv"], m["timestamp"])
            live.push_level_one(service, record)
        assert live.quote_steps("SPY") == ([], []) and live.taken_version(contract) is None
        live.take_held_look_back("LEVELONE_EQUITIES", restored=True)
        assert live.quote_steps("SPY") == _replayed().quote_steps("SPY")
        assert live.taken_version(contract) is None, "the contract waits for its own replay"
        live.take_held_look_back("LEVELONE_OPTIONS", restored=True)
        assert live.taken_version(contract) is not None
    finally:
        live.clear_all_live_state()


def test_the_imbalance_now_is_the_last_minutes_net_in_dollars_and_its_bar_the_nets_share():
    state = _replayed()
    spot = 709.39  # Schwab's LAST_PRICE at the instant (the capture's newest)
    got = quote_flow(*state.quote_steps("SPY"), spot, NOW_MS)
    last_minute = [s for s in _by_the_paper() if NOW_MS - 60_000.0 < s[0] <= NOW_MS]
    net = sum(s[1] for s in last_minute)
    gross = sum(abs(s[1]) for s in last_minute)
    assert len(last_minute) > 20 and net != 0
    assert got["quote_flow"] == pytest.approx(net * spot, abs=1e-6)
    assert got["quote_flow_reason"] is None
    width = 50.0 * abs(net) / gross
    assert got["quote_flow_width_pct"] == pytest.approx(width, abs=1e-9)
    assert got["quote_flow_from_pct"] == pytest.approx(50.0 - width if net < 0 else 50.0, abs=1e-9)
    said = got["quote_flow_text"]
    assert said is not None
    assert said.endswith(" bought" if net > 0 else " sold") and said[0] == "+-"[net < 0]


def _line_through_zero(steps: list[tuple[float, float, float]], first: int, end: int) -> float:
    """Return the paper's fit over the 10-second intervals from `first` up to `end`, by hand."""
    nets: defaultdict[int, float] = defaultdict(float)
    lasts: dict[int, float] = {}
    for at, imbalance, mid in steps:
        interval = int(at // 10_000)
        nets[interval] += imbalance
        lasts[interval] = mid
    moves = squares = 0.0
    before = steps[0][2]
    for interval in sorted(nets):
        net, last = nets[interval], lasts[interval]
        if first <= interval < end:
            moves += (last - before) * net
            squares += net**2
        before = last
    return moves / squares


def test_the_response_is_the_last_half_hours_line_through_zero_over_todays():
    recent, intervals = _replayed().quote_steps("SPY")
    got = quote_flow(recent, intervals, 709.39, NOW_MS)
    this = int(NOW_MS // 10_000)
    paper = _by_the_paper()
    now = _line_through_zero(paper, this - 179, this + 1)
    usual = _line_through_zero(paper, 0, this)
    assert got["price_response"] == pytest.approx(now / usual, rel=1e-12)
    assert got["price_response_text"] == f"{now / usual:.1f}× its usual"
    assert got["price_response_reason"] is None
    hover = got["price_response_hover"]
    assert hover is not None and "¢ per $1M" in hover and "(est.)" in hover


def test_buying_and_selling_that_cancel_do_not_blow_the_response_up():
    """By hand: every 10 seconds moves 1 cent per 100 shares, today and in the last minute.

    The minute's flow nearly cancels (+100, -100, +100, -99): its whole move over its net of 1
    share is 1 cent a share, 100 times the usual; by the line through zero it is the usual.
    """
    nets = [100.0, -100.0] * 6 + [100.0, -100.0, 100.0, -99.0]
    intervals: list[FlowInterval] = []
    mid = 10.0
    for i, net in enumerate(nets):
        intervals.append(FlowInterval(i, net, mid, mid + net / 10_000.0))
        mid += net / 10_000.0
    now_ms = len(nets) * 10_000.0 - 1.0
    recent = [QuoteStep(i.flow_interval * 10_000.0 + 1.0, i.net, i.last_mid) for i in intervals]
    got = quote_flow(recent, intervals, 10.0, now_ms)
    assert got["price_response"] == pytest.approx(1.0, rel=1e-9)


def test_an_interval_begins_at_the_mid_the_one_before_ended_at():
    # by hand: interval 12 holds two steps; 13's first begins where 12 ended
    first = interval_with(None, QuoteStep(120_000, 100.0, 10.0))
    assert first == FlowInterval(12, 100.0, 10.0, 10.0)
    second = interval_with(first, QuoteStep(125_000, -40.0, 10.02))
    assert second == FlowInterval(12, 60.0, 10.0, 10.02)
    third = interval_with(second, QuoteStep(130_000, 25.0, 10.05))
    assert third == FlowInterval(13, 25.0, 10.02, 10.05)


def test_an_imbalance_not_known_is_a_dash_with_why():
    recent, minutes = _replayed().quote_steps("SPY")
    no_price = quote_flow(recent, minutes, None, NOW_MS)
    assert (no_price["quote_flow"], no_price["quote_flow_reason"]) == (None, NO_PRICE)
    assert (no_price["price_response"], no_price["price_response_reason"]) == (None, NO_PRICE)
    # two minutes on, no quote change is in the last minute
    quiet = quote_flow(recent, minutes, 709.39, NOW_MS + 120_000.0)
    assert (quiet["quote_flow"], quiet["quote_flow_reason"]) == (None, NO_QUOTES)
    assert (quiet["quote_flow_from_pct"], quiet["quote_flow_width_pct"]) == (None, None)
    assert (quiet["price_response"], quiet["price_response_reason"]) == (None, NO_QUOTES)


def test_a_response_not_known_says_which_input_is_missing():
    # INDUCED: steps and minutes written here, each condition one Schwab has not sent on capture
    steps = [QuoteStep(60_500, 100.0, 10.0), QuoteStep(61_000, -100.0, 10.01)]
    even = quote_flow(steps, [], 10.0, 62_000.0)
    assert (even["quote_flow"], even["quote_flow_text"]) == (0.0, "$0 even")
    assert (even["price_response"], even["price_response_reason"]) == (None, EVEN)
    one = [QuoteStep(60_500, 100.0, 10.0)]
    # the only interval held is the instant's own, not whole
    own = [FlowInterval(6, 100.0, 10.0, 10.0)]
    assert quote_flow(one, own, 10.0, 62_000.0)["price_response_reason"] == NO_INTERVALS
    flat = [FlowInterval(0, 50.0, 10.0, 10.0), *own]
    assert quote_flow(one, flat, 10.0, 62_000.0)["price_response_reason"] == NO_USUAL_MOVE


def test_a_bar_from_the_middle_runs_toward_its_sign_and_never_past_an_end():
    assert from_middle(25.0, 100.0) == (50.0, 12.5)
    assert from_middle(-25.0, 100.0) == (37.5, 12.5)
    assert from_middle(300.0, 100.0) == (50.0, 50.0)
    assert from_middle(-300.0, 100.0) == (0.0, 50.0)
    assert from_middle(5.0, None) == (50.0, 0.0)
    assert from_middle(5.0, 0.0) == (50.0, 0.0)


def test_the_response_agrees_with_the_regime_it_is_what_that_regime_makes():
    assert response_note(1.6, True) == "agrees with short gamma"
    assert response_note(0.7, True) == "disagrees with short gamma"
    assert response_note(0.7, False) == "agrees with long gamma"
    assert response_note(1.6, False) == "disagrees with long gamma"
    assert response_note(None, True) is None
    assert response_note(1.6, None) is None
