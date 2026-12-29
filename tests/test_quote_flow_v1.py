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
import json
import logging
import math
from collections import defaultdict
from datetime import datetime

import pytest

from app.market_data.schwab.streaming import capture
from app.options.order_flow import state as live
from app.options.order_flow.state import OrderFlowState
from calc.quote_flow import (
    EVEN,
    NO_CONTINUATION,
    NO_INTERVALS,
    NO_PRICE,
    NO_QUOTES,
    NO_REFILL,
    NO_USUAL_MOVE,
    NO_WINDOW,
    PRIOR_NOISE_PAIRS,
    PRIOR_STANDS,
    PRIOR_VARIANCE,
    FlowInterval,
    QuoteStep,
    Refill,
    flow_push,
    flow_trust_words,
    from_middle,
    imbalance_now,
    interval_with,
    mid_move,
    pressure_said,
    quote_flow,
    quote_step,
    refill_now,
    refill_said,
    response_note,
    usual_move,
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


def refill_by_hand(messages: list[dict], at_ms: float, received: float) -> list[float]:
    """Return [ask removed, ask added, bid removed, bid added] over the minute before `at_ms`.

    By hand, from the messages received by `received`: the best quote held is each field's
    newest, and each message that carries a field of it is read against the quote held
    before. A side at the same price: a fall in its size is removed, a rise added. An ask
    that rose, or a bid that fell: the old size is removed whole. An ask that fell, or a
    bid that rose: the new size is added whole (the paper's section 2.1).
    """
    held: dict[str, float] = {}
    sums = [0.0, 0.0, 0.0, 0.0]
    for m in messages:
        content = m["content"]
        if m["ts_recv"] > received:
            break
        if not any(f in content for f in QUOTE_FIELDS):
            continue
        before = dict(held)
        held.update({f: content[f] for f in (*SIDES, "QUOTE_TIME_MILLIS") if f in content})
        timed = held.get("QUOTE_TIME_MILLIS")
        if not all(f in before for f in SIDES) or timed is None:
            continue
        if not at_ms - 60_000.0 < timed <= at_ms:
            continue
        for side, first, gave_way in (("ASK", 0, 1.0), ("BID", 2, -1.0)):
            price, size = held[f"{side}_PRICE"], held[f"{side}_SIZE"]
            was_price, was_size = before[f"{side}_PRICE"], before[f"{side}_SIZE"]
            if price == was_price:
                sums[first] += max(was_size - size, 0.0)
                sums[first + 1] += max(size - was_size, 0.0)
            elif (price - was_price) * gave_way > 0:
                sums[first] += was_size
            else:
                sums[first + 1] += size
    return sums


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
    rose = quote_step(was, _top(10.01, 400, 10.02, 700))
    assert rose == QuoteStep(1000, 400.0, 0.0, 200.0, 0.0, 10.015)
    assert rose is not None and rose.quote_imbalance == 200.0
    # the bid falls: the old size is taken whole (-300); the ask falls: its new size (-200)
    fell = quote_step(was, _top(9.99, 900, 10.01, 200))
    assert fell == QuoteStep(1000, 0.0, 300.0, 200.0, 0.0, 10.0)
    assert fell is not None and fell.quote_imbalance == -500.0
    # both prices hold: the bid's change in size (+50) less the ask's (-100)
    held = quote_step(was, _top(10.00, 350, 10.02, 400))
    assert held == QuoteStep(1000, 50.0, 0.0, 0.0, 100.0, 10.01)
    assert held is not None and held.quote_imbalance == 150.0
    # the ask rises: the old ask's size was taken (+500); the bid holds: no change
    lifted = quote_step(was, _top(10.00, 300, 10.03, 800))
    assert lifted == QuoteStep(1000, 0.0, 0.0, 0.0, 500.0, 10.015)
    assert lifted is not None and lifted.quote_imbalance == 500.0


def _step(ms: float, net: float, mid: float) -> QuoteStep:
    """INDUCED: a step of `net` shares at the bid alone: buying added there, selling removed."""
    return QuoteStep(ms, max(net, 0.0), max(-net, 0.0), 0.0, 0.0, mid)


def test_a_minutes_refill_is_what_was_added_over_what_was_removed_each_side():
    """Each side's refill is its shares added over its shares removed, by hand; none is None."""
    # by hand, the paper's parts of four steps Schwab timed inside the minute (INDUCED
    # sizes): the ask lost 500 then 300 and gained 600: 600 / 800 = 75% refilled; the bid
    # lost nothing and gained 50
    steps = [
        QuoteStep(1_000.0, 0.0, 0.0, 0.0, 500.0, 10.015),
        QuoteStep(2_000.0, 50.0, 0.0, 0.0, 300.0, 10.015),
        QuoteStep(3_000.0, 0.0, 0.0, 600.0, 0.0, 10.015),
        # timed after the instant: never read
        QuoteStep(70_000.0, 0.0, 900.0, 0.0, 0.0, 10.0),
    ]
    got = refill_now(steps, 60_000.0)
    assert got == Refill(800.0, 600.0, 0.75, 0.0, 50.0, None)
    assert refill_said(got) == (
        "Best ask, shares: 800 removed, 600 added (75% refilled). Best bid: none removed, "
        "50 added. Removed is traded or cancelled, last minute (est.)."
    )
    # a minute later the last step alone is in the window: the bid lost 900 and got none back
    later = refill_now(steps, 125_000.0)
    assert later == Refill(0.0, 0.0, None, 900.0, 0.0, 0.0)
    assert refill_said(later).startswith("Best ask, shares: none removed, 0 added. Best bid: 900")
    # no quote change in the minute: not known, said so, never a zero
    assert refill_now(steps, 300_000.0) is None
    assert refill_said(None) == NO_REFILL
    # the captured SPY quotes of 2026-12-11, the minute to 14:00:00 ET, worked out by hand
    # (refill_by_hand): each side's shares, and with them the imbalance's own net
    recent, _minutes = _replayed().quote_steps("SPY")
    spy = refill_now(recent, NOW_MS)
    sizes = imbalance_now(recent, NOW_MS)
    assert spy is not None and sizes is not None
    ask_removed, ask_added, bid_removed, bid_added = refill_by_hand(MESSAGES, NOW_MS, math.inf)
    assert min(ask_removed, ask_added, bid_removed, bid_added) > 0
    assert spy == Refill(
        ask_removed,
        ask_added,
        ask_added / ask_removed,
        bid_removed,
        bid_added,
        bid_added / bid_removed,
    )
    assert bid_added - bid_removed - ask_added + ask_removed == sizes[0]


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
    assert [(s.QUOTE_TIME_MILLIS, s.quote_imbalance, s.mid) for s in recent] == kept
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


def _kept_at(db, kept_at: float) -> None:
    """Record in `db` the stocks' records a program whole to `kept_at` keeps with a checkpoint.

    INDUCED: the program took the day's messages received to `kept_at` and its checkpoint of
    then changed no option contract's record; the row is written as the Recorder writes it.
    """
    whole = OrderFlowState()
    whole.hold()
    bus = MessageBus()
    for m in (m for m in MESSAGES if m["ts_recv"] <= kept_at):
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        whole.take_recorded_quote(record)
    assert whole.stocks_kept() is None, "none kept while the start's own versions are held"
    whole.take_held("LEVELONE_EQUITIES", restored=True)
    whole.read_changes_due()  # each change handed to the Recorder
    stocks = whole.stocks_kept()
    assert stocks is not None and json.loads(stocks)["cut"] == max(
        m["ts_recv"] for m in MESSAGES if m["ts_recv"] <= kept_at
    )
    # a writer whose thread is not running writes it here, committed (CaptureWriter._take)
    CaptureWriter(db, batch_rows=1, batch_sec=0.01).checkpoint(
        {
            "cut_ts": kept_at,
            "cut_et_date": "2026-12-11",
            "previous_cut_ts": None,
            "look_back_changes": {"symbols": [], "days": [], "totals": 12, "values": ""},
            "look_back_seeds": {},
            "look_back_stocks": stocks,
        }
    )


def _restarted(
    db, restored: bool, kept_at: float | None = None
) -> tuple[list[dict], tuple[list, list]]:
    """Run the program to STOP, recording, then start it again on `db`; return its quote steps.

    INDUCED: at the new connection Schwab's whole record of SPY (a subscription's first message),
    stamped after every field it held. The new program's own messages come while the record is
    replayed (capture.replay_quotes), wait (state.OrderFlowState.hold), and are taken after it
    (take_held, `restored` or not). Returns the new connection's messages, and the steps.
    """
    old = _recorded(db, [m for m in MESSAGES if m["ts_recv"] < STOP])
    if kept_at is not None:
        _kept_at(db, kept_at)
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


def test_a_start_begins_from_the_stocks_records_kept_and_replays_the_quotes_since(tmp_path, caplog):
    """A restart halfway, the stocks' records kept a minute before the stop.

    The start begins from them and replays only the quotes received since: its quote steps
    and its whole record of the stock (READs, trades, the versions) are those of the start
    that replays the day from its midnight.
    """
    kept_at = STOP - 60.0
    since = sum(kept_at < m["ts_recv"] < STOP for m in MESSAGES)
    assert 0 < since < sum(m["ts_recv"] <= kept_at for m in MESSAGES)
    with caplog.at_level(logging.INFO, logger=capture.log.name):
        _new, from_kept = _restarted(tmp_path / "kept.db", restored=True, kept_at=kept_at)
    assert f"quote steps: {since} of the day's stock quotes replayed" in caplog.text
    _new, from_midnight = _restarted(tmp_path / "ed.db", restored=True)
    assert from_kept == from_midnight


def test_the_stocks_records_kept_are_whole_as_the_program_that_never_stopped():
    """What a start begins from, then takes, is every value of the program that never stopped.

    The quote steps, each level's READ and its changes, the day's trades and the versions
    taken (OrderFlowState.stocks_kept), restored halfway (restore_stocks) and the rest of
    the capture taken after, against the capture taken whole.
    """
    halfway = STOP
    states = [OrderFlowState(), OrderFlowState()]
    buses = [MessageBus(), MessageBus()]
    for state in states:
        state.hold()
        state.take_held("LEVELONE_EQUITIES", restored=True)
    never, begun = states
    for m in MESSAGES:
        if m["ts_recv"] >= halfway and begun.stocks_kept() is None:
            never.read_changes_due()
            kept = never.stocks_kept()
            assert kept is not None
            _cut, records = begun.restore_stocks(kept)
            for topic, version in records:
                buses[1].current[held_key("LEVELONE_EQUITIES", version["key"])] = (topic, version)
        for state, bus in zip(states, buses, strict=True):
            if state is never or m["ts_recv"] >= halfway:
                record = on_the_bus(
                    bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"]
                )
                apply_record(state, "LEVELONE_EQUITIES", record)
    for state in states:
        state.read_changes_due()
    kept_now = [state.stocks_kept() for state in states]
    assert kept_now[0] is not None and kept_now[1] is not None
    whole, restored = json.loads(kept_now[0]), json.loads(kept_now[1])
    assert whole == restored
    _topic, _seed, top, flow, reads, trades = whole["stocks"]["SPY"]
    assert top and len(flow[2]) >= 20 and reads[1] and len(trades[1]) > 100


def test_a_program_whose_stocks_replay_failed_keeps_none_of_their_records():
    """INDUCED: the restore failed. A part of a day is never kept as the day."""
    state = OrderFlowState()
    state.hold()
    state.take_held("LEVELONE_EQUITIES", restored=False)
    bus = MessageBus()
    for m in MESSAGES:
        record = on_the_bus(bus, "LEVELONE_EQUITIES", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(state, "LEVELONE_EQUITIES", record)
    state.read_changes_due()
    assert state.quote_steps("SPY")[1] and state.stocks_kept() is None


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
    recent = [_step(i.flow_interval * 10_000.0 + 1.0, i.net, i.last_mid) for i in intervals]
    got = quote_flow(recent, intervals, 10.0, now_ms)
    assert got["price_response"] == pytest.approx(1.0, rel=1e-9)


def test_an_interval_begins_at_the_mid_the_one_before_ended_at():
    # by hand: interval 12 holds two steps; 13's first begins where 12 ended
    first = interval_with(None, _step(120_000, 100.0, 10.0))
    assert first == FlowInterval(12, 100.0, 10.0, 10.0)
    second = interval_with(first, _step(125_000, -40.0, 10.02))
    assert second == FlowInterval(12, 60.0, 10.0, 10.02)
    third = interval_with(second, _step(130_000, 25.0, 10.05))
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
    steps = [_step(60_500, 100.0, 10.0), _step(61_000, -100.0, 10.01)]
    even = quote_flow(steps, [], 10.0, 62_000.0)
    assert (even["quote_flow"], even["quote_flow_text"]) == (0.0, "$0 even")
    assert (even["price_response"], even["price_response_reason"]) == (None, EVEN)
    one = [_step(60_500, 100.0, 10.0)]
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


def _two_intervals(scale: float = 1.0) -> tuple[list[QuoteStep], list[FlowInterval]]:
    """INDUCED: 100 shares of net buying in one 10 seconds, then 1, each a cent a 100."""
    intervals = [
        FlowInterval(0, 100.0 * scale, 10.0, 10.01),
        FlowInterval(1, 1.0 * scale, 10.01, 10.0101),
    ]
    recent = [_step(5_000.0, 100.0 * scale, 10.01), _step(15_000.0, 1.0 * scale, 10.0101)]
    return recent, intervals


def _chain(nets: list[float], scale: float = 1.0) -> tuple[list[QuoteStep], list[FlowInterval]]:
    """INDUCED: one 10 seconds of net flow after another, each moving the mid a cent a 100."""
    recent, intervals, mid = [], [], 10.0
    for i, net in enumerate(nets):
        after = mid + 0.0001 * net
        intervals.append(FlowInterval(i, net * scale, mid, after))
        recent.append(_step(i * 10_000.0 + 5_000.0, net * scale, after))
        mid = after
    return recent, intervals


#: INDUCED: buying that fades, six 10 seconds in a row (five pairs), read at 00:01:00
FADING = [100.0, 60.0, 40.0, 22.0, 14.0, 8.0]
FADING_AT = 60_000.0


def _by_hand(nets: list[float]) -> tuple[float, float]:
    """Return (the share the next 10 seconds repeats, what its line leaves unexplained).

    By hand: the least-squares line through zero of each net on the one before, and its
    squared residuals over the earlier nets' sum of squares.
    """
    pairs = list(zip(nets, nets[1:], strict=False))
    squares = sum(a * a for a, _ in pairs)
    share = sum(a * b for a, b in pairs) / squares
    return share, sum((b - share * a) ** 2 for a, b in pairs) / squares


def _trusted(unexplained: float, pairs: int) -> tuple[float, float]:
    """Return (the gain, the error the measure is trusted by), by hand.

    The measure's variance: the prior on what a line leaves unexplained (all of the flow,
    with the weight of 180 pairs) pooled with today's residuals, as a Student's t of 180 +
    pairs - 1 degrees: (180 / pairs + unexplained) / (180 + pairs - 3). The gain: the
    prior's variance, 1 / 2,340, over it plus the measure's.
    """
    variance = (PRIOR_NOISE_PAIRS / pairs + unexplained) / (PRIOR_NOISE_PAIRS + pairs - 3.0)
    return PRIOR_VARIANCE / (PRIOR_VARIANCE + variance), math.sqrt(variance)


def test_buying_that_collapses_is_not_said_to_repeat_and_one_pair_barely_moves_the_prior():
    """By hand (the audit's case): 100 shares then 1, one pair of 10 seconds, at 00:00:20.

    The share repeated is the amount, 1 x 100 / 100^2 = 0.01, never 1 for two intervals of
    one sign. One pair leaves nothing unexplained and is trusted no more for it: its
    variance is (180 / 1 + 0) / 178, so it weighs 1 / 2,367 against the prior and the push
    is made with 0.01 / 2,367 of the flow repeating. The response: (0.01 x 100 + 0.0001 x
    1) / (100^2 + 1^2) = 0.0001 dollars a share. The flow now: 101 shares in the minute,
    101 / 6 an interval. Over 90 intervals the repeats sum to u (1 - u^90) / (1 - u).
    """
    recent, intervals = _two_intervals()
    got = flow_push(recent, intervals, 20_000.0, 900.0)
    assert got["flow_persistence"] == pytest.approx(0.01, rel=1e-12)
    assert (got["flow_persistence_pairs"], got["flow_persistence_error"]) == (1, None)
    gain = (1.0 / 2340.0) / (1.0 / 2340.0 + 180.0 / 178.0)
    assert gain == pytest.approx(1.0 / 2367.3, rel=1e-4)
    assert got["flow_persistence_gain"] == pytest.approx(gain, rel=1e-12)
    assert got["flow_persistence_trusted_error"] == pytest.approx(math.sqrt(180.0 / 178.0))
    u = 0.01 * gain
    assert got["flow_persistence_updated"] == pytest.approx(u, rel=1e-12)
    want = 0.0001 * (101.0 / 6.0) * u * (1.0 - u**90) / (1.0 - u)
    assert got["flow_push"] == pytest.approx(want, rel=1e-9)
    assert want < 1e-8
    assert got["flow_push_text"] == "+0.0¢"
    assert got["flow_push_reason"] is None
    assert got["flow_push_said"] == (
        "est.: 0.0% of the flow now is expected to repeat each 10 seconds (measured "
        "1.0% ±100.6 over 1 pair today, trusted 0.0% on that error against a prior of none), "
        "which adds +0.0¢"
    )
    said = got["flow_push_said"]
    assert said is not None
    assert said.startswith("est.: 0.0% of the flow now")


def test_how_far_the_order_flow_is_trusted_is_said_or_why_the_forecast_is_without_it():
    """By hand: no quote change is held, so no push; then the audit's one pair of 10 seconds.

    With no push the words say the order flow is not in the forecast, and why. With one,
    the gain today's measure has against the prior of none: 1 / 2,367 of it, 0.0%.
    """
    none = flow_push([], [], 20_000.0, 900.0)
    assert (none["flow_push"], none["flow_push_reason"]) == (None, NO_QUOTES)
    assert flow_trust_words(none) == f"order flow, not in this forecast: {NO_QUOTES}"
    recent, intervals = _two_intervals()
    assert flow_trust_words(flow_push(recent, intervals, 20_000.0, 900.0)) == (
        "order flow, today's measure of how much of a flow repeats trusted 0.0% against a "
        "prior of none"
    )


def _ahead(nets: list[float]) -> tuple[float, float]:
    """Return (the gain, the push in dollars a share over 15 minutes) of a chain of `nets`."""
    got = flow_push(*_chain(nets), len(nets) * 10_000.0, 900.0)
    push = got["flow_push"]
    assert push is not None
    return got["flow_persistence_gain"], push


def test_a_short_clean_run_keeps_its_uncertainty_about_the_flow_ahead():
    """The audit's three sequences (2026-12-27), INDUCED, and a burst that fades or reverses.

    Four or five 10 seconds of the same buying say it persisted for under a minute; they
    do not say it lasts the 90 intervals ahead. Weighed by the line's own error alone, five
    identical intervals were trusted whole (the flow projected over all 15 minutes, 90
    intervals' worth: 100 shares x 90 x a cent a 100 = 90 cents) where four were trusted
    not at all. With the prior on what a line leaves unexplained, each is trusted by hand
    as its pairs allow: 3 pairs 0.13%, 4 pairs 0.17%, and one more observation never moves
    the push by more than a hundredth of a cent. A clean run earns its weight by lasting:
    90 pairs of it are trusted 5.4%, 400 pairs 35%.
    """
    four, five, near = [100.0] * 4, [100.0] * 5, [100.0, 100.0, 100.0, 100.0, 101.0]
    for nets in (four, five, near):
        share, unexplained = _by_hand(nets)
        gain, push = _ahead(nets)
        assert gain == pytest.approx(_trusted(unexplained, len(nets) - 1)[0], rel=1e-12)
        assert gain < 0.002
        # a cent a 100 shares, 100 shares an interval: under 0.002 of an interval's worth
        assert 0.0 < push < 0.01 * 0.002
    assert _ahead(four)[0] == pytest.approx(0.00128, abs=5e-6)
    assert _ahead(five)[0] == pytest.approx(0.00172, abs=5e-6)
    assert abs(_ahead(five)[1] - _ahead(four)[1]) < 0.0001
    assert abs(_ahead(near)[1] - _ahead(five)[1]) < 0.0001
    # the burst fades, or reverses: the next observations take the push down, never up.
    # It stays above 0 while the last minute's net flow is still buying; the READ shows
    # the selling at once, the push follows as the minute's flow turns
    faded = [*five, 40.0, 10.0, 0.0, 0.0]
    turned = [*five, -80.0, -90.0]
    assert 0.0 < _ahead(faded)[1] < _ahead(five)[1]
    assert 0.0 < _ahead(turned)[1] < _ahead(five)[1]
    assert _ahead([*turned, -90.0, -90.0, -90.0, -90.0])[1] < 0.0
    # and a clean run earns its weight by lasting
    assert _ahead([100.0] * 91)[0] == pytest.approx(_trusted(0.0, 90)[0], rel=1e-12)
    assert _ahead([100.0] * 91)[0] == pytest.approx(0.054, abs=5e-4)
    assert _ahead([100.0] * 401)[0] == pytest.approx(0.354, abs=5e-4)


def test_the_measure_is_trusted_by_its_own_error_never_by_its_count_alone():
    """By hand: the gain is the prior's variance over the prior's plus the measure's.

    The prior's variance is 1 / 2,340; the measure's is _trusted's. INDUCED. Size held,
    quality changed: 400 pairs of buying that repeats exactly, against 400 pairs that
    swing between 100 and 20 shares: the same count, and the noisier is trusted under
    half as far. Over five pairs the same holds in its order and barely in its size: so
    few residuals say little against the prior. Quality held, size changed: every net ten
    times larger measures the same share, the same error and the same gain.
    """
    clean = flow_push(*_chain(FADING), FADING_AT, 900.0)
    noisy_nets = [100.0, 90.0, 40.0, 2.0, 14.0, 8.0]
    noisy = flow_push(*_chain(noisy_nets), FADING_AT, 900.0)
    for got, nets in ((clean, FADING), (noisy, noisy_nets)):
        share, unexplained = _by_hand(nets)
        gain, error = _trusted(unexplained, 5)
        assert got["flow_persistence_pairs"] == 5
        assert got["flow_persistence"] == pytest.approx(share, rel=1e-12)
        assert got["flow_persistence_error"] == pytest.approx(
            math.sqrt(unexplained / 4.0), rel=1e-12
        )
        assert got["flow_persistence_trusted_error"] == pytest.approx(error, rel=1e-12)
        assert got["flow_persistence_gain"] == pytest.approx(gain, rel=1e-12)
        assert got["flow_persistence_updated"] == pytest.approx(gain * share, rel=1e-12)
    rough, smooth = noisy["flow_persistence_error"], clean["flow_persistence_error"]
    assert rough is not None and smooth is not None and rough > 5.0 * smooth
    assert noisy["flow_persistence_gain"] < clean["flow_persistence_gain"]
    steady = [100.0] * 401
    swings = [100.0, 20.0] * 200 + [100.0]
    assert _ahead(swings)[0] == pytest.approx(_trusted(_by_hand(swings)[1], 400)[0], rel=1e-12)
    assert _ahead(swings)[0] < _ahead(steady)[0] / 2.0
    larger = flow_push(*_chain([10.0 * net for net in FADING]), FADING_AT, 900.0)
    assert larger["flow_persistence_gain"] == pytest.approx(
        clean["flow_persistence_gain"], rel=1e-9
    )
    assert larger["flow_persistence"] == pytest.approx(clean["flow_persistence"], rel=1e-12)
    said = clean["flow_push_said"]
    assert said is not None
    share, unexplained = _by_hand(FADING)
    gain, error = _trusted(unexplained, 5)
    assert (
        f"(measured {100.0 * share:.1f}% ±{100.0 * error:.1f} over 5 pairs today, trusted "
        f"{100.0 * gain:.1f}% on that error against a prior of none)"
    ) in said


def test_the_unit_of_schwabs_sizes_cancels_out_of_the_push():
    recent, intervals = _two_intervals()
    lots, lot_intervals = _two_intervals(scale=0.01)
    in_shares = flow_push(recent, intervals, 20_000.0, 900.0)
    in_lots = flow_push(lots, lot_intervals, 20_000.0, 900.0)
    assert in_lots["flow_push"] == pytest.approx(in_shares["flow_push"], rel=1e-12)
    # and of a push that is made: five pairs of buying that fades, in shares and in lots
    made = flow_push(*_chain(FADING), FADING_AT, 900.0)
    made_lots = flow_push(*_chain(FADING, scale=0.01), FADING_AT, 900.0)
    assert made["flow_push"] is not None and made["flow_push"] > 0.0
    assert made_lots["flow_push"] == pytest.approx(made["flow_push"], rel=1e-9)
    assert in_lots["flow_persistence"] == pytest.approx(in_shares["flow_persistence"], rel=1e-12)


def test_the_last_part_of_an_interval_counts_for_its_part():
    """By hand: with u of the flow repeating, 2 intervals hold u + u^2 and 2.5 half of u^3 more."""
    recent, intervals = _chain(FADING)
    whole = flow_push(recent, intervals, FADING_AT, 20.0)
    part = flow_push(recent, intervals, FADING_AT, 25.0)
    u = whole["flow_persistence_updated"]
    assert 0.0 < u < 1.0
    assert whole["flow_push"] is not None
    assert part["flow_push"] is not None
    assert part["flow_push"] / whole["flow_push"] == pytest.approx(
        (u + u**2 + 0.5 * u**3) / (u + u**2), rel=1e-12
    )
    # 4.5 seconds to the close: under one interval, 0.45 of the first repeat
    last = flow_push(recent, intervals, FADING_AT, 4.5)
    assert last["flow_push"] is not None
    assert last["flow_push"] / whole["flow_push"] == pytest.approx(0.45 * u / (u + u**2), rel=1e-12)


def test_a_push_of_zero_is_calculated_and_one_not_available_says_why():
    recent, intervals = _two_intervals()
    # INDUCED: buying then selling, each half the one before over five pairs: the share
    # repeated is under 0, as far as five pairs are trusted, so none is: 0, calculated
    none = flow_push(*_chain([64.0, -32.0, 16.0, -8.0, 4.0, -2.0]), FADING_AT, 900.0)
    assert none["flow_persistence"] == pytest.approx(-0.5, rel=1e-12)
    assert none["flow_persistence_updated"] == pytest.approx(-0.5 * _trusted(0.0, 5)[0], rel=1e-12)
    assert (none["flow_push"], none["flow_push_said"]) == (0.0, NO_CONTINUATION)
    assert none["flow_push_reason"] is None
    # one whole interval: no pair yet, the prior stands: 0, and said so
    first = flow_push(recent[:1], intervals[:1], 10_000.0, 900.0)
    assert (first["flow_persistence"], first["flow_persistence_pairs"]) == (None, 0)
    assert (first["flow_persistence_gain"], first["flow_push"]) == (0.0, 0.0)
    assert first["flow_push_said"] == PRIOR_STANDS
    # not available, each with why: never a 0
    for asked, why in (
        ((recent, intervals, 20_000.0, None), NO_WINDOW),
        (([], intervals, 20_000.0, 900.0), NO_QUOTES),
        ((recent[:1], intervals[:1], 5_000.0, 900.0), NO_INTERVALS),
    ):
        got = flow_push(*asked)
        assert (got["flow_push"], got["flow_push_text"], got["flow_push_said"]) == (None,) * 3
        assert got["flow_push_reason"] == why


def test_the_push_reads_nothing_at_or_after_its_instant():
    recent, intervals = _two_intervals()
    ahead = [*intervals, FlowInterval(2, 1e6, 10.0101, 99.0), FlowInterval(3, -1e6, 99.0, 1.0)]
    assert flow_push(recent, ahead, 20_000.0, 900.0) == flow_push(
        recent, intervals, 20_000.0, 900.0
    )


def test_the_pressure_now_is_said_as_observed_never_as_a_refilled_offer():
    recent, _ = _two_intervals()
    assert mid_move(recent, 20_000.0) == pytest.approx(0.0001, abs=1e-12)
    # no step inside the minute (the audit's case: only a quote older than the whole
    # window): no quote change was seen, so neither flat nor a move is said; nor with none held
    assert mid_move(recent, 200_000.0) is None
    assert mid_move([], 20_000.0) is None
    # a step Schwab timed after the instant is never read (the audit's second case): at
    # 00:00:10 only the first step is known, and one price is no change: neither flat nor a
    # move is said until there are two to compare (the audit, 2026-12-27)
    assert mid_move(recent, 10_000.0) is None
    # two inside the minute and none before it: the first inside is the one compared with
    assert mid_move(recent, 20_000.0) == pytest.approx(recent[1].mid - recent[0].mid, abs=1e-12)
    # the middle standing as the minute began is the one before it: 10.00 at -00:01:10, then
    # 10.02 inside, is up 2 cents; a quote that changed size inside it and not price is flat
    stood = [_step(-70_000.0, 5.0, 10.0), _step(5_000.0, 5.0, 10.02)]
    assert mid_move(stood, 20_000.0) == pytest.approx(0.02, abs=1e-12)
    same = [_step(-70_000.0, 5.0, 10.0), _step(5_000.0, 5.0, 10.0)]
    assert mid_move(same, 20_000.0) == 0.0
    assert pressure_said(4_850_000.0, 0.0) == "buyers lifting the ask; price flat"
    assert pressure_said(4_850_000.0, 0.24) == (
        "buyers lifting the ask; price up 24.0¢ in the last minute"
    )
    assert (
        pressure_said(-1.0, -0.05) == "sellers hitting the bid; price down 5.0¢ in the last minute"
    )
    assert pressure_said(0.0, None) == "trades even; price change unknown"
    assert pressure_said(None, 0.0) == "trade side not known; price flat"


def test_the_usual_move_is_todays_response_times_the_last_minutes_net():
    """What today's response gives the last minute's flow, by hand from the paper's steps.

    The line through zero over today's whole intervals before this one (_line_through_zero)
    times the net imbalance of the minute before now: dollars a share, with the flow's sign.
    Not known with no quote step in the minute, or with no interval yet today.
    """
    recent, intervals = _replayed().quote_steps("SPY")
    paper = _by_the_paper()
    net = sum(s[1] for s in paper if NOW_MS - 60_000.0 < s[0] <= NOW_MS)
    usual = _line_through_zero(paper, 0, int(NOW_MS // 10_000))
    assert net != 0 and usual > 0
    assert usual_move(recent, intervals, NOW_MS) == pytest.approx(usual * net, rel=1e-12)
    assert usual_move([], intervals, NOW_MS) is None
    assert usual_move(recent, [], NOW_MS) is None
