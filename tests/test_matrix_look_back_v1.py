"""Schwab's option stream -> the matrix's look-back, on SPY's recorded messages of 2026-11-23.

tests/fixtures/real_spy_option_stream_two_strikes_2026_11_23.json: every LEVELONE_OPTIONS item
the record kept of SPY's 0DTE calls and puts at 721 and 722, received 09:59:00-10:10:00 ET, put
on a bus as the daemon's stream handler does and applied as the console does. Each expected value
is worked out here from the raw items, outside the code: the values in force at the window's
start, and of each rise of TOTAL_VOLUME its last trade's own contracts read against the quote in
force.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from statistics import NormalDist

import pytest

import app.options.order_flow.state as live_state
from app.options.order_flow import history
from app.options.order_flow.live_payload import customer_flow
from app.options.order_flow.state import OrderFlowState
from calc.confluence_composite import (
    LOOK_REASON,
    NO_MULTIPLIER,
    NOT_HELD,
    SKEW_CHANGE_MISSING,
    MatrixRow,
    StrikeLookBack,
    at_price,
    build_matrix,
    near_price,
    order_imbalance,
    percentile_ranks,
    pressure,
    side_volatility,
    window_rows,
)
from calc.dealer_position import Valuation
from calc.l1_trade_observation import TradePrint, compute_cum_delta_proxy
from calc.math_exposure_core import compute_exposures_by_strike
from calc.option_window import (
    EST_BOUGHT,
    EST_SOLD,
    MOVES,
    MOVES_SQUARED,
    MOVES_SUM,
    TOTALS,
    StepQuotes,
    customer_net,
    customer_side,
    customer_unsigned,
    leg_totals,
    option_flow,
    step_totals,
    strike_look_back,
    tape_seen_share,
)
from numeric_contract import dollars_text
from option_contract import NO_GREEKS, Received, StreamedTop, read_chain
from push import confluence as push_confluence
from push import level_read
from push.level_read import beside
from state import level_store
from stream_spine import LATEST, MessageBus
from tests.feed_live_helper import (
    apply_record,
    levels_of,
    on_the_bus,
    publish_capture,
    replay_options,
)
from tests.real_chains import symbol_of
from tests.shared_helpers import expiration_of, fixture_json
from time_et import ET, et_date, sessions

FX = fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")
DAY = "2026-11-23"
#: the window starts at 10:04 ET; the record began 09:59, before it
START = int(datetime(2026, 11, 23, 10, 4, tzinfo=ET).timestamp() // 60)
QUOTE = ("BID_PRICE", "ASK_PRICE", "BID_SIZE", "ASK_SIZE", "QUOTE_TIME_MILLIS")
#: the running totals _worked_out works out from the raw items: the measured ones, which TOTALS
#: leads with; the estimate's follow them (docs/decisions.md: measure first, estimate last)
MEASURED = 7


def _replayed() -> OrderFlowState:
    """Return the state the fixture's items make, put on a bus and applied as in production."""
    return replay_options(FX["messages"])


def _number(v):
    return None if v is None or v == -999 else float(v)


def _worked_out(start_ts: float) -> dict:
    """Each contract over the window from `start_ts`, worked out from the raw items.

    The values in force at the start: the last each field was sent before it. Each rise of
    TOTAL_VOLUME received from the start on: its last trade (LAST_PRICE, TRADE_TIME_MILLIS as
    held then) against the newest of the quote held then and the one it replaced (a quote is
    replaced when a quote field already held changes value) that Schwab timed at or before the
    trade (same ET day), as the customer's side (docs/SOURCES.md grauer-2026): a trade at or
    inside that quote whose LAST_SIZE is its whole BID_SIZE bought, its whole ASK_SIZE sold
    (the sizes differing); else above their middle bought, below sold; on the middle bought
    when the ask's size is the larger, sold when the bid's; else unknown, for the contracts
    of that last trade alone (LAST_SIZE as held, at most the step), the step's others unknown;
    its flow per share the contract is on those sided contracts x DELTA x UNDERLYING_PRICE as
    held then.
    """
    held: dict[str, dict] = {}
    replaced: dict[str, dict] = {}
    at_start: dict[str, tuple] = {}
    sums: dict[str, list[float]] = {}
    for m in FX["messages"]:
        item, ts = m["content"], m["ts_recv"]
        sym = item["key"]
        was = held.setdefault(sym, {})
        s = sums.setdefault(sym, [0.0] * 7)  # the sum of no step is 0
        if ts >= start_ts and sym not in at_start:
            at_start[sym] = (_number(was.get("TOTAL_VOLUME")), _number(was.get("VOLATILITY")))
        before_volume = _number(was.get("TOTAL_VOLUME"))
        if any(f in item and f in was and item[f] != was[f] for f in QUOTE):
            replaced[sym] = {f: was[f] for f in QUOTE if f in was}
        was.update(item)
        quotes = [{f: was.get(f) for f in QUOTE}, *([replaced[sym]] if sym in replaced else [])]
        volume = _number(was.get("TOTAL_VOLUME"))
        if ts < start_ts or volume is None or before_volume is None or volume <= before_volume:
            continue
        step = volume - before_volume
        trade_ms = was.get("TRADE_TIME_MILLIS")
        bid = ask = bid_size = ask_size = None
        for q in quotes:
            t = q.get("QUOTE_TIME_MILLIS")
            # a quote of the trade's own ET day, made at or before the trade
            if (
                t is not None
                and trade_ms is not None
                and et_date(t / 1000) == et_date(trade_ms / 1000)
                and t <= trade_ms
            ):
                bid, ask = _number(q.get("BID_PRICE")), _number(q.get("ASK_PRICE"))
                bid_size, ask_size = _number(q.get("BID_SIZE")), _number(q.get("ASK_SIZE"))
                break
        price = _number(was.get("LAST_PRICE"))
        size = _number(was.get("LAST_SIZE"))
        side = None
        if price is not None and bid is not None and ask is not None:
            mid = (bid + ask) / 2
            # the ask's size less the bid's: None when one was not sent, 0 when they are equal
            deeper = None if bid_size is None or ask_size is None else ask_size - bid_size
            if deeper and bid <= price <= ask and size in (bid_size, ask_size):
                side = 1 if size == bid_size else -1
            elif price != mid:
                side = 1 if price > mid else -1
            elif deeper:
                side = 1 if deeper > 0 else -1
        delta, under = _number(was.get("DELTA")), _number(was.get("UNDERLYING_PRICE"))
        # the side is the last trade's own contracts alone (LAST_SIZE as held, at most the
        # step); the step's others are unknown (operator, message 204)
        seen = 0.0 if side is None or size is None or trade_ms is None else min(size, step)
        if side is not None:
            s[{1: 0, -1: 1}[side]] += seen
        s[2] += step - seen
        if side is None or seen == 0 or delta is None or under is None:
            s[4] += step
        else:
            s[3] += side * seen * delta * under
            s[4] += step - seen
        # the premium per share: the step at the last trade's price; a step with none apart
        if price is None:
            s[6] += step
        else:
            s[5] += step * price
    return {
        sym: {
            "start": at_start[sym],
            "now": (_number(v.get("TOTAL_VOLUME")), _number(v.get("VOLATILITY"))),
            "totals": tuple(sums[sym]),
        }
        for sym, v in held.items()
    }


def test_each_contract_over_the_window_is_schwabs_values_and_its_steps():
    """The record's look-back from 10:04 ET of each of the four contracts.

    Its volume and volatility at the start are the last Schwab sent before 10:04:00, its newest
    the last overall, and its bought, sold, unknown and flow the sum over its steps from 10:04
    on, each worked out from the raw items.
    """
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    expected = _worked_out(START * 60.0)
    assert sorted(looks) == sorted(FX["symbols"])
    traded = 0.0
    for sym, look in looks.items():
        want = expected[sym]
        assert look.volume_ends == want["start"][:1] + want["now"][:1], sym
        assert look.iv_ends == (want["start"][1], want["now"][1]), sym
        measured = look.window_totals[:MEASURED]
        assert measured == pytest.approx(want["totals"], rel=1e-12, abs=1e-9), sym
        # the estimate's side is of the unknown contracts alone, never more than they are
        est_bought, est_sold = look.window_totals[EST_BOUGHT], look.window_totals[EST_SOLD]
        assert est_bought >= 0 and est_sold >= 0, sym
        assert est_bought + est_sold <= want["totals"][2] + 1e-9, sym
        traded += want["now"][0] - want["start"][0]
    # a window with trades, read on both sides of the middle: not vacuous
    assert traded > 0
    assert sum(e["totals"][0] for e in expected.values()) > 0
    assert sum(e["totals"][1] for e in expected.values()) > 0
    # steps of several trades are in it: their other contracts have no side, and are counted
    sided = sum(e["totals"][0] + e["totals"][1] for e in expected.values())
    assert sum(e["totals"][2] for e in expected.values()) > 0 and sided < traded
    # and of those, the quote over their steps gives some a side, est.: not vacuous
    assert sum(look.window_totals[EST_BOUGHT] for look in looks.values()) > 0
    assert sum(look.window_totals[EST_SOLD] for look in looks.values()) > 0


def test_a_steps_unknown_contracts_are_sided_by_the_quote_then_by_the_price_move():
    """INDUCED: one step's quotes, as each case is one line of a contract's record.

    A step of 100 contracts whose last trade, 10 at 2.05, is above the middle of 1.90 x 2.00:
    10 bought, 90 unknown. Of the 90, the ask fell from 80 to 20 at its price and the bid from
    50 to 30: 60 taken at the ask, 20 at the bid, so 80 have a side in that proportion, 60
    bought and 20 sold. A quote whose prices moved shows no trade (operator 2026-12-13: the
    estimate leaned sold on every strike of a same-day expiry, whose prices fall all day).
    What is left is read by the price's move net of the stock's and of its own drift, against
    its usual size (bulk volume classification, docs/SOURCES.md easley-2012).
    """

    def top(bid: float, ask: float, bid_size: float | None, ask_size: float) -> StreamedTop:
        return StreamedTop(BID_PRICE=bid, ASK_PRICE=ask, BID_SIZE=bid_size, ASK_SIZE=ask_size)

    def step(quotes: StepQuotes | None) -> tuple[float, ...]:
        return step_totals(100.0, 2.05, 10.0, top(1.90, 2.00, None, 80.0), 0.5, 700.0, quotes)

    before = top(1.90, 2.00, 50.0, 80.0)
    got = step(StepQuotes(before, 700.0, top(1.90, 2.00, 30.0, 20.0), 0.0, 0.0, 0.0))
    assert got[:3] == (10.0, 0.0, 90.0)
    # no move before this one to read a move against: the 10 left stay unknown
    assert (got[EST_BOUGHT], got[EST_SOLD]) == (60.0, 20.0)
    # the middle did not move and the stock did not: a move of 0 joins the record
    assert (got[MOVES], got[MOVES_SUM], got[MOVES_SQUARED]) == (1.0, 0.0, 0.0)
    # a quote whose prices moved shows no trade at either: an option's quote follows its stock
    lifted = step(StepQuotes(before, 700.0, top(1.95, 2.05, 30.0, 20.0), 0.0, 0.0, 0.0))
    assert (lifted[EST_BOUGHT], lifted[EST_SOLD]) == (0.0, 0.0)
    # the 90 by the move: the middle up 0.06, the stock up 0.04 at a delta of 0.5, so 0.04 net;
    # its four moves before had a mean of 0.01 and a standard deviation of 0.03 (their sum 0.04,
    # their squares' 0.0040): one deviation above the mean, the normal curve's share below it
    # bought
    moved = step(StepQuotes(before, 699.96, top(1.96, 2.06, 50.0, 80.0), 4.0, 0.04, 0.0040))
    share = NormalDist().cdf(1.0)
    assert moved[EST_BOUGHT] == pytest.approx(90.0 * share, rel=1e-9)
    assert moved[EST_SOLD] == pytest.approx(90.0 * (1.0 - share), rel=1e-9)
    assert moved[MOVES_SUM] == pytest.approx(0.04, rel=1e-9)
    assert moved[MOVES_SQUARED] == pytest.approx(0.04**2, rel=1e-9)
    # a drift is no side: a move equal to the mean of the moves before splits the 90 evenly
    drift = step(StepQuotes(before, 700.0, top(1.91, 2.01, 50.0, 80.0), 4.0, 0.04, 0.0040))
    assert drift[EST_BOUGHT] == pytest.approx(45.0, rel=1e-9)
    # no trade before this one this day (no mark): no estimate, and nothing joins the record
    assert step(None)[EST_BOUGHT:] == (0.0, 0.0, 0.0, 0.0, 0.0)
    # a size not sent gives that side nothing; a stock price not sent, no move
    unsized = top(1.90, 2.00, None, 80.0)
    blind = step(StepQuotes(unsized, None, top(1.90, 2.00, 30.0, 20.0), 4.0, 0.04, 0.0040))
    assert blind[EST_BOUGHT:] == (60.0, 0.0, 0.0, 0.0, 0.0)


def test_a_trade_is_read_as_the_customers_side():
    """INDUCED: one quote, 1.90 x 2.00 with 30 at the bid and 80 at the ask, and a trade against it.

    Each expectation is the rule's own definition (docs/SOURCES.md grauer-2026, sections 4.1,
    4.3 and 4.4): a trade the size of the whole bid is a customer's buy and of the whole ask a
    sell, when priced at or inside the quote and the two sizes differ; else above the middle
    bought, below it sold; on the middle, bought when the ask is the deeper side, sold when
    the bid is.
    """
    quote = StreamedTop(BID_PRICE=1.90, ASK_PRICE=2.00, BID_SIZE=30.0, ASK_SIZE=80.0)
    # the whole bid filled at the bid: the customer's resting buy, where the price alone says sold
    assert customer_side(1.90, 30.0, quote) == 1
    # the whole ask filled at the ask: the customer's resting sell; the price alone says bought
    assert customer_side(2.00, 80.0, quote) == -1
    # a size that is neither: the quote rule
    assert customer_side(2.00, 10.0, quote) == 1
    assert customer_side(1.90, 10.0, quote) == -1
    # outside the quote the trade size rule is not read: the quote rule
    assert customer_side(1.85, 30.0, quote) == -1
    # equal sizes name neither side's order: the quote rule
    assert customer_side(1.90, 30.0, replace(quote, ASK_SIZE=30.0)) == -1
    # on the middle: the deeper side waits, the customer is the other
    assert customer_side(1.95, 10.0, quote) == 1
    assert customer_side(1.95, 10.0, replace(quote, BID_SIZE=90.0)) == -1
    assert customer_side(1.95, 10.0, replace(quote, BID_SIZE=80.0)) is None
    # no size sent, no price or no quote: the price alone, or nothing
    assert customer_side(1.90, None, quote) == -1
    assert customer_side(None, 30.0, quote) is None
    assert customer_side(1.90, 30.0, StreamedTop()) is None
    # the step's sided contracts are the trade's own, on the customer's side
    assert step_totals(100.0, 1.90, 30.0, quote, 0.5, 700.0, None)[:3] == (30.0, 0.0, 70.0)


def test_a_tape_is_read_as_the_customers_side_and_says_how_much_it_saw():
    """INDUCED: a contract's tape read for the customer, beside its cumulative delta.

    Three prints against one quote (bid 1.90 x 30, ask 2.00 x 80), each kept as the live
    intake keeps it (history.quoted), volume 100, 150 and 160 when each came. The whole bid
    filled at the bid is a customer's buy of 30 (grauer-2026's trade size rule), where the
    side that crossed sold 30; 10 at the ask is bought on both readings; 5 on the middle of
    a quote with equal sizes has no side. From the first print to the last the volume rose
    60 and the two later prints are 15 of it: a quarter came as a trade of its own.
    """
    quote = StreamedTop(BID_PRICE=1.90, ASK_PRICE=2.00, BID_SIZE=30.0, ASK_SIZE=80.0)
    level = replace(quote, ASK_SIZE=30.0)

    def kept(price, size, ms, volume, top):
        sent = replace(NO_GREEKS, TOTAL_VOLUME=Received(volume, 0.0))
        return history.quoted(TradePrint(price, size, ms, None), 0.0, top, sent)

    tape = [
        kept(1.90, 30.0, 1000.0, 100.0, quote),
        kept(2.00, 10.0, 2000.0, 150.0, quote),
        kept(1.95, 5.0, 3000.0, 160.0, level),
    ]
    assert customer_net(tape) == 30.0 + 10.0
    # the side that crossed: 30 sold at the bid, 10 bought at the ask, and the print on the
    # middle by its downtick (the tick test), 5 sold
    assert compute_cum_delta_proxy(tape) == -30.0 + 10.0 - 5.0
    assert customer_unsigned(tape) == 5.0 / 45.0
    assert tape_seen_share(tape) == (10.0 + 5.0) / 60.0
    # no print, or none with a side, is no value; one print spans no volume
    assert customer_net([]) is None and customer_unsigned([]) is None
    assert customer_net(tape[2:]) is None and tape_seen_share(tape[:1]) is None
    assert customer_flow(tape) == {
        "customer_net": 40.0,
        "customer_unsigned": 5.0 / 45.0,
        "tape_seen_share": 0.25,
    }


def test_a_console_behind_reads_each_step_by_its_own_trade():
    """INDUCED: a console that takes the bus only after every 50 messages (stream_spine LATEST).

    The record it takes holds only the newest of a contract's messages, but each message that
    brought a trade is its own item (stream_spine.MessageBus), and each rise of TOTAL_VOLUME in
    these messages came with a trade: the console takes every step, read by its own trade
    against its own quotes, and its look-back from 10:04 is the one a console taking every
    version holds, though it took fewer records than the messages.
    """
    messages = FX["messages"]
    bus, late = MessageBus(), OrderFlowState()
    late.current = bus.current
    reader = bus.subscribe("", policy=LATEST)
    taken = 0
    for n, m in enumerate(messages, 1):
        on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
        if n % 50 == 0 or n == len(messages):
            for record in reader.taken(len(messages)):
                apply_record(late, "LEVELONE_OPTIONS", record)
                taken += 1
    assert taken < len(messages)
    every = _replayed().look_back(FX["symbols"], DAY, START)
    assert late.look_back(FX["symbols"], DAY, START) == every and len(every) == 4


def test_a_window_begun_before_the_record_is_not_held():
    """A window from 09:58 ET began before the record (09:59): no contract is read over it."""
    early = int(datetime(2026, 11, 23, 9, 58, tzinfo=ET).timestamp() // 60)
    assert _replayed().look_back(FX["symbols"], DAY, early) == {}


def test_a_window_begun_after_the_records_last_minute_reads_the_newest_values_and_no_steps():
    """A window from 10:11 ET, after the record's last message (10:10): no message came since.

    Each contract's values at the window's start are its newest (the last Schwab sent, worked out
    from the raw items), the same as now, and its steps over the window add nothing.
    """
    late = int(datetime(2026, 11, 23, 10, 11, tzinfo=ET).timestamp() // 60)
    looks = _replayed().look_back(FX["symbols"], DAY, late)
    newest = _worked_out(START * 60.0)
    assert set(looks) == set(FX["symbols"])
    for sym, look in looks.items():
        held = newest[sym]["now"]
        assert look.volume_ends == (held[0], held[0]) and look.iv_ends == (held[1], held[1])
        assert look.window_totals == (0.0,) * len(TOTALS)


def test_a_column_whose_every_value_is_zero_is_measured_at_zero():
    """The window from 10:11 ET, after the record's last message: no step at either strike.

    The look-back's volume and its volatility change are 0 at both strikes, values Schwab's
    numbers give, so each column's peak is 0. The look-back's volume is ranked there at 0,
    never left out as not measured (register audit, task 3 row 17): an active pressure of 0,
    never none. No contract traded, so the order imbalance has no trade to read: not known. The
    chain as captured sent no gamma, so total GEX is no input of the standing pressure there.
    """
    late = int(datetime(2026, 11, 23, 10, 11, tzinfo=ET).timestamp() // 60)
    looks = _replayed().look_back(FX["symbols"], DAY, late)
    chain = read_chain(FX["chain_rows"])
    now = datetime(2026, 11, 23, 10, 12, tzinfo=ET)
    book, _diagnostics = compute_exposures_by_strike(chain, now=now, sessions=sessions())
    by_strike = {
        k: strike_look_back([c for c in chain if c.strikePrice == k], looks) for k in (721.0, 722.0)
    }
    assert all(
        s.look_volume_legs == (0.0, 0.0) and s.iv_change_legs == (0.0, 0.0)
        for s in by_strike.values()
    )
    gamma = {721.0: -1.0, 722.0: -1.0}  # INDUCED: a gamma there
    matrix = build_matrix(
        book, {}, side_volatility(chain), _underlying(None), gamma, None, {}, by_strike
    )
    assert (matrix.peaks["look_volume"], matrix.peaks["iv_change"]) == (0.0, 0.0)
    assert all(matrix.readings[k].total_gex is None for k in (721.0, 722.0)), "as captured"
    ranked = pressure(matrix, [721.0, 722.0])
    for k in (721.0, 722.0):
        p = ranked[k]
        # no step in the window: its premium traded is $0, a value, and no input of the score
        assert by_strike[k].premium_legs == (0.0, 0.0)
        want = (0.0, ("look-back volume",))
        assert (p.active_pressure, p.active_inputs) == want, k
        assert p.order_imbalance is None and "total GEX" not in p.standing_inputs, k
        assert p.ranked_among == 2


def test_a_rank_is_the_share_of_the_other_strikes_below_it():
    """Hand numbers (INDUCED), by the definition (docs/derived_register.md, Pressure).

    Five sizes: the largest ranks 100, the smallest 0, a tie its mid-rank; one outsized strike
    moves no other strike's rank; a size of 0 ranks 0 whatever ties it; a size not known has no
    rank and is not counted; one size alone has no rank.
    """
    sizes = {1.0: 10.0, 2.0: 40.0, 3.0: 20.0, 4.0: 40.0, 5.0: 30.0}
    assert percentile_ranks(sizes) == {1.0: 0.0, 2.0: 87.5, 3.0: 25.0, 4.0: 87.5, 5.0: 50.0}
    outsized = percentile_ranks({**sizes, 5.0: 3.0e9})
    assert outsized == {1.0: 0.0, 2.0: 62.5, 3.0: 25.0, 4.0: 62.5, 5.0: 100.0}
    assert percentile_ranks({1.0: 0.0, 2.0: 0.0, 3.0: 7.0}) == {1.0: 0.0, 2.0: 0.0, 3.0: 100.0}
    assert percentile_ranks({1.0: None, 2.0: 5.0, 3.0: 9.0}) == {1.0: None, 2.0: 0.0, 3.0: 100.0}
    assert percentile_ranks({1.0: 5.0, 2.0: None}) == {1.0: None, 2.0: None}


def test_the_pressure_is_ranked_among_the_strikes_within_one_implied_move_and_those_shown():
    """Hand numbers (INDUCED): a price of 100 and an implied move of 2% (sigma root t 0.02).

    ln(98 / 100) = -0.0202 lies outside one move and ln(102 / 100) = 0.0198 inside it, so the
    strikes near the price are 99 to 102, and a row shown past them (105) is ranked with them.
    With no price, no volatility or no time left, the rows shown alone.
    """
    strikes = [float(k) for k in range(95, 106)]
    assert near_price(strikes, 100.0, 0.02, [100.0, 105.0]) == [99.0, 100.0, 101.0, 102.0, 105.0]
    assert near_price(strikes, None, 0.02, [100.0, 105.0]) == [100.0, 105.0]
    assert near_price(strikes, 100.0, None, [100.0]) == [100.0]
    assert near_price(strikes, 100.0, 0.0, [100.0]) == [100.0]


def _look(bought: float | None, sold: float | None) -> StrikeLookBack:
    return StrikeLookBack(None, (None, None), bought, sold, None, None, None, None, 0.0)


def test_the_order_imbalance_is_bought_less_sold_over_their_sum():
    """Hand numbers (INDUCED): 300 bought and 100 sold is +0.5; the reverse -0.5; even 0.

    No contract traded with a known side, or the sides not held: not known, never 0.
    """
    assert order_imbalance(_look(300.0, 100.0)) == 0.5
    assert order_imbalance(_look(100.0, 300.0)) == -0.5
    assert order_imbalance(_look(50.0, 50.0)) == 0.0
    assert order_imbalance(_look(0.0, 0.0)) is None
    assert order_imbalance(_look(None, None)) is None
    assert order_imbalance(NOT_HELD) is None


def test_the_recorded_windows_pressure_is_its_volumes_rank_and_its_sided_trades_imbalance():
    """The recorded window from START at strikes 721 and 722, through the matrix's own producers.

    The active pressure ranks the two strikes' look-back volumes, the larger 100 and the smaller
    0; the order imbalance is each strike's contracts bought less sold over their sum, worked out
    here from the strike's own look-back, and its cell says the side and that share.
    """
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    chain = read_chain(FX["chain_rows"])
    now = datetime(2026, 11, 23, 10, 12, tzinfo=ET)
    book, _diagnostics = compute_exposures_by_strike(chain, now=now, sessions=sessions())
    by_strike = {
        k: strike_look_back([c for c in chain if c.strikePrice == k], looks) for k in (721.0, 722.0)
    }
    matrix = build_matrix(
        book, {}, side_volatility(chain), _underlying(None), {}, None, {}, by_strike
    )
    ranked = pressure(matrix, [721.0, 722.0])
    traded = {
        k: volume for k in by_strike if (volume := matrix.readings[k].look_volume) is not None
    }
    assert len(traded) == 2 and traded[721.0] != traded[722.0], "not vacuous"
    busier = max(traded, key=traded.__getitem__)
    shown = at_price(window_rows(matrix, [721.0, 722.0], None), matrix.strikes, None, None, ranked)
    for row in shown:
        k = row["strikePrice"]
        look = by_strike[k]
        assert ranked[k].active_pressure == (100.0 if k == busier else 0.0)
        assert row["active_pressure_text"] == ("100" if k == busier else "0")
        # the volume is the score's one input: the premium traded ranks as the volume does
        # (docs/matrix_inputs_study_2026_12_10.txt), so it is no second input; the volume cell's
        # hover says it, each side's dollars and its average a contract (decision T3)
        paid, legs = look.premium_legs, look.look_volume_legs
        assert paid is not None and legs is not None
        assert ranked[k].active_inputs == ("look-back volume",)
        hover = row["active_pressure_hover"]
        assert hover is not None
        assert "The rank of its one input: look-back volume." in hover
        said = (
            f"Premium traded {dollars_text(paid[0] + paid[1])} est. (calls "
            f"{dollars_text(paid[0])} · puts {dollars_text(paid[1])})"
        )
        assert row["volume_hover"] is not None and said in row["volume_hover"]
        assert min(legs) > 0, "each side traded: not vacuous"
        average = (
            f"Average a contract: calls {dollars_text(paid[0] / legs[0])} · "
            f"puts {dollars_text(paid[1] / legs[1])}"
        )
        assert average in row["volume_hover"]
        assert look.bought is not None and look.sold is not None
        assert look.bought + look.sold > 0, "a sided trade is held: not vacuous"
        want = (look.bought - look.sold) / (look.bought + look.sold)
        assert row["order_imbalance"] == pytest.approx(want, rel=1e-12)
        said, hover = row["order_imbalance_text"], row["order_imbalance_hover"]
        assert said is not None and hover is not None and row["order_imbalance_reason"] is None
        word, share = said.split(" ")
        assert word == ("Buying" if want > 0 else "Selling" if want < 0 else "Balanced")
        assert round(abs(float(share.rstrip("%")))) == round(abs(100.0 * want))
        assert f"Bought less sold is {share} of the contracts traded with a known side" in hover


def test_each_side_is_read_apart_and_the_skew_change_is_against_the_strike_at_the_money():
    """The recorded window from START at strikes 721 and 722, the calls and the puts apart.

    Each side's contracts bought less sold are its own contract's, worked out here from the raw
    items; the two add up to the strike's. The skew change is the out-of-the-money side's
    volatility change (the call's: the price is under both strikes) less the same at the strike
    nearest the price, 721, where it is 0 by definition; with that strike's change not known
    (INDUCED) it is "-" and says why.
    """
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    expected = _worked_out(START * 60.0)
    chain = read_chain(FX["chain_rows"])
    now = datetime(2026, 11, 23, 10, 12, tzinfo=ET)
    spot = _underlying(None)
    assert spot < 721.0, "the call is each strike's out-of-the-money side"
    book, _diagnostics = compute_exposures_by_strike(chain, now=now, sessions=sessions())
    by_strike = {
        k: strike_look_back([c for c in chain if c.strikePrice == k], looks) for k in (721.0, 722.0)
    }
    matrix = build_matrix(book, {}, side_volatility(chain), spot, {}, None, {}, by_strike)
    sides = {
        k: [
            next(symbol_of(c) for c in chain if c.strikePrice == k and c.putCall == side)
            for side in ("CALL", "PUT")
        ]
        for k in by_strike
    }
    changed = {
        k: expected[call]["now"][1] - expected[call]["start"][1]
        for k, (call, _put) in sides.items()
    }
    assert matrix.at_the_money_change == pytest.approx(changed[721.0], rel=1e-12)
    rows = {r["strikePrice"]: r for r in window_rows(matrix, [721.0, 722.0], None)}
    for k, row in rows.items():
        want = [expected[s]["totals"][0] - expected[s]["totals"][1] for s in sides[k]]
        assert row["bought_sold_legs"] == pytest.approx(want, rel=1e-12, abs=1e-9)
        assert sum(want) == pytest.approx(matrix.readings[k].bought_sold, rel=1e-12, abs=1e-9)
        assert row["bought_sold_legs_text"] == [f"{v:+,.0f}" for v in want]
        assert min(abs(v) for v in want) > 0, "each side has a sided trade: not vacuous"
        skew = changed[k] - changed[721.0]
        assert row["skew_change"] == pytest.approx(skew, rel=1e-9, abs=1e-12)
        assert row["skew_change_text"] == ("0.00" if skew == 0 else f"{skew:+.2f}")
        assert row["skew_change_reason"] is None
    assert rows[722.0]["skew_change"] != 0, "the far strike moved against the money: not vacuous"
    for row in window_rows(replace(matrix, at_the_money_change=None), [721.0, 722.0], None):
        assert (row["skew_change"], row["skew_change_text"]) == (None, None)
        assert row["skew_change_reason"] == SKEW_CHANGE_MISSING
    for row in window_rows(
        replace(
            matrix, readings={k: replace(r, look=NOT_HELD) for k, r in matrix.readings.items()}
        ),
        [721.0],
        None,
    ):
        assert row["bought_sold_legs"] is None and row["bought_sold_legs_text"] is None


def test_the_days_option_flow_is_every_step_the_stream_held_of_each_contract():
    """The four contracts' whole record: the stock their trades' hedge is, and the share sided.

    Each contract's totals are its steps over every message of the record, worked out from the
    raw items; the flow is each one's per share times the chain's multiplier, summed; the
    contracts with a side are those read as bought or sold, of the chain's TOTAL_VOLUME. A
    contract with no record adds its volume and no side; one that traded with no multiplier
    leaves the flow not known (INDUCED).
    """
    state = _replayed()
    held = state.traded_today(FX["symbols"], DAY)
    expected = _worked_out(0.0)
    assert sorted(held) == sorted(FX["symbols"])
    assert state.traded_today(FX["symbols"], "2026-11-24") == {}
    for sym, look in held.items():
        assert look.volume_ends == (None, expected[sym]["now"][0]), sym
        measured = look.window_totals[:MEASURED]
        assert measured == pytest.approx(expected[sym]["totals"], abs=1e-9), sym
    chain = [c for c in read_chain(FX["chain_rows"]) if c.symbol in held]
    got = option_flow(chain, held)
    per_share = {c.symbol: expected[c.symbol]["totals"][3] for c in chain}
    assert got.hedge == pytest.approx(sum(c.multiplier * per_share[c.symbol] for c in chain))
    assert got.gross == pytest.approx(sum(abs(c.multiplier * per_share[c.symbol]) for c in chain))
    assert got.hedge is not None
    assert got.gross >= abs(got.hedge) > 0
    assert got.sided == sum(e["totals"][0] + e["totals"][1] for e in expected.values()) > 0
    # the contracts whose side is estimated from the quote over their step, apart from those a
    # trade showed: each held contract's own estimated totals (TOTALS 7 and 8), summed
    assert got.est_sided == sum(
        look.window_totals[7] + look.window_totals[8] for look in held.values()
    )
    # the stream's newest volume, past the chain's older one
    assert got.traded == sum(e["now"][0] for e in expected.values()) >= got.sided
    # one contract off the stream: the chain's volume counts in the day's, with no side
    first = chain[0].symbol
    less = option_flow(chain, {s: look for s, look in held.items() if s != first})
    assert less.traded == got.traded - expected[first]["now"][0] + chain[0].TOTAL_VOLUME
    assert less.sided == got.sided - sum(expected[first]["totals"][:2])
    # INDUCED: a contract that traded, sent with no multiplier: the flow is not known
    traded = next(c for c in chain if per_share[c.symbol] != 0)
    bare = [replace(c, multiplier=None) if c is traded else c for c in chain]
    assert option_flow(bare, held).hedge is None


def test_a_day_asked_between_messages_is_the_newest_each_time():
    """Asked after every message of the record, the day ends as one asked once does.

    What an earlier ask was given is kept only until the contract's next message.
    """
    bus, state = MessageBus(), OrderFlowState()
    state.current = bus.current
    for m in FX["messages"]:
        record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
        apply_record(state, "LEVELONE_OPTIONS", record)
        state.traded_today(FX["symbols"], DAY)
    assert state.traded_today(FX["symbols"], DAY) == _replayed().traded_today(FX["symbols"], DAY)


def test_a_record_of_another_day_is_not_read():
    """The record is of 2026-11-23: asked for another day's window, it reads nothing."""
    assert _replayed().look_back(FX["symbols"], "2026-11-24", START) == {}


def test_a_strike_is_its_calls_and_its_puts_or_nothing():
    """Each strike's readings are its call's and its put's look-backs, summed.

    The volume calls and puts apart; bought, sold and unknown summed; the flow each contract's per
    share times the chain's multiplier; the volatility change each side's own, its Schwab
    volatility now less at the window's start, the call's and the put's apart, never blended
    (operator, message 116). A strike with a contract not held over
    the window, its volume at the start included, is nothing; one whose multiplier Schwab did not
    send has no flow (INDUCED).
    """
    state = _replayed()
    looks = state.look_back(FX["symbols"], DAY, START)
    expected = _worked_out(START * 60.0)
    chain = read_chain(FX["chain_rows"])
    for strike in (721.0, 722.0):
        legs = [c for c in chain if c.strikePrice == strike]
        got = strike_look_back(legs, looks)
        call = next(symbol_of(c) for c in legs if c.putCall == "CALL")
        put = next(symbol_of(c) for c in legs if c.putCall == "PUT")
        assert got.look_volume_legs == (
            expected[call]["now"][0] - expected[call]["start"][0],
            expected[put]["now"][0] - expected[put]["start"][0],
        )
        for k, name in ((0, "bought"), (1, "sold"), (2, "unknown"), (4, "unpriced")):
            want = expected[call]["totals"][k] + expected[put]["totals"][k]
            assert getattr(got, name) == pytest.approx(want, rel=1e-12, abs=1e-9), name
        flow = sum(c.multiplier * expected[c.symbol]["totals"][3] for c in legs)
        assert got.flow == pytest.approx(flow, rel=1e-12, abs=1e-9)
        unsent = strike_look_back([replace(legs[0], multiplier=None), *legs[1:]], looks)
        assert unsent.flow is None and unsent.bought == got.bought
        # the premium traded: each side's steps at their trades' prices x the multiplier; not
        # known with a multiplier not sent, or (INDUCED) a step that came with no trade
        paid = tuple(
            sum(c.multiplier * expected[c.symbol]["totals"][5] for c in legs if c.putCall == side)
            for side in ("CALL", "PUT")
        )
        assert got.premium_legs == pytest.approx(paid, rel=1e-12, abs=1e-9)
        assert sum(paid) > 0 and unsent.premium_legs is None
        one = looks[call]
        bare = replace(
            one, window_totals=(*one.window_totals[:6], 1.0, *one.window_totals[MEASURED:])
        )
        assert strike_look_back(legs, {**looks, call: bare}).premium_legs is None

        sides = [expected[s]["now"][1] - expected[s]["start"][1] for s in (call, put)]
        assert got.iv_change_legs == pytest.approx(sides, rel=1e-12)
        missing = strike_look_back(legs, {call: looks[call]})
        assert (missing.look_volume_legs, missing.flow, missing.iv_change_legs) == (
            None,
            None,
            (None, None),
        )
        # INDUCED: the call's volume at the window's start not known: its steps before Schwab
        # first sent its volume were never read, so the strike is nothing, never a part: its
        # volume, volatility changes, sides and flow alike
        unstarted = {
            **looks,
            call: replace(looks[call], volume_ends=(None, looks[call].volume_ends[1])),
        }
        part = strike_look_back(legs, unstarted)
        assert (part.look_volume_legs, part.iv_change_legs) == (None, (None, None))
        assert part == NOT_HELD
        # INDUCED: the put sent with neither side: on neither leg, as the exposure book places
        # it, never counted a put (register audit, task 3 row 23)
        sideless = [replace(c, putCall=None) if c.putCall == "PUT" else c for c in legs]
        legs_traded = got.look_volume_legs
        assert legs_traded is not None and legs_traded[1] > 0, "the put traded: not vacuous"
        assert strike_look_back(sideless, looks).look_volume_legs == (legs_traded[0], 0.0)
        # INDUCED: the call's volatility at the window's start not known: the call's change is
        # "-", the put's stands on its own, and so do the volume and the steps
        unread = {**looks, call: replace(looks[call], iv_ends=(None, looks[call].iv_ends[1]))}
        blind = strike_look_back(legs, unread)
        assert (blind.look_volume_legs, blind.bought, blind.iv_change_legs) == (
            got.look_volume_legs,
            got.bought,
            (None, got.iv_change_legs[1]),
        )
        # INDUCED: the call's bid 0, then not sent: its volatility reads "-" (has_bid), so its
        # change does too, never a move beside a "-"; the put's stands
        for bid in (0.0, None):
            unbid = [replace(c, BID_PRICE=bid) if c.putCall == "CALL" else c for c in legs]
            assert strike_look_back(unbid, looks).iv_change_legs == (None, got.iv_change_legs[1])


def test_a_volume_schwab_lowered_in_the_window_leaves_the_strikes_trading_not_known():
    """A TOTAL_VOLUME Schwab lowers within the window: the strike's trading is "-", with why.

    Schwab lowered SPY's 12/07 725 put from 41,400 to 41,398 on 2026-12-07, the one fall in the
    7,205,854 volume messages of SPY's same-day expiries over 22 sessions
    (docs/matrix_inputs_study_2026_12_10.txt, THIRD PASS). INDUCED on the 721 strike's recorded
    window: the call's volume at the window's start 2 higher, as if Schwab took 2 contracts back
    within it. Its steps then add up to 2 more than its volume moved, and which trades were
    taken back is not known: the strike's volume, sides, flow and premium are not known, never
    a part or a negative count, the 2 are counted (`lowered`), and each cell says so. Its
    volatility change is each side's own and stands.
    """
    study = Path(__file__).parent.parent / "docs" / "matrix_inputs_study_2026_12_10.txt"
    assert "2026-12-07 SPY 261207P00725000 41400 -> 41398" in study.read_text("utf-8")
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    legs = [c for c in read_chain(FX["chain_rows"]) if c.strikePrice == 721.0]
    whole = strike_look_back(legs, looks)
    assert whole.lowered == 0.0 and whole.look_volume_legs is not None
    call = next(symbol_of(c) for c in legs if c.putCall == "CALL")
    start, newest = looks[call].volume_ends
    assert start is not None
    fell = {**looks, call: replace(looks[call], volume_ends=(start + 2.0, newest))}
    got = strike_look_back(legs, fell)
    assert got.lowered == 2.0
    assert (got.look_volume_legs, got.bought, got.sold, got.unknown) == (None, None, None, None)
    assert (got.flow, got.unpriced, got.premium_legs) == (None, None, None)
    assert got.iv_change_legs == whole.iv_change_legs
    now = datetime(2026, 11, 23, 10, 10, tzinfo=ET)
    book, _diagnostics = compute_exposures_by_strike(legs, now=now, sessions=sessions())
    matrix = build_matrix(
        book, {}, side_volatility(legs), _underlying(None), {}, None, {}, {721.0: got}
    )
    row = window_rows(matrix, [721.0], None)[0]
    why = (
        "Schwab lowered a contract's volume at this strike by 2 in the look-back: which trades "
        "it took back is not known"
    )
    for text, reason in (
        ("volume_text", "volume_reason"),
        ("bought_sold_text", "bought_sold_reason"),
        ("flow_text", "flow_reason"),
    ):
        assert (row[text], row[reason]) == (None, why), text
    # the fall is no step of the strike not held: that reason is the stream's, not this one
    assert (
        window_rows(
            build_matrix(
                book, {}, side_volatility(legs), _underlying(None), {}, None, {}, {721.0: NOT_HELD}
            ),
            [721.0],
            None,
        )[0]["volume_reason"]
        == LOOK_REASON
    )


def test_the_flow_cell_says_why_it_is_not_known():
    """The 721 strike's flow cell over the window from 10:04 ET: its value, or why it is "-".

    Held over the window: the strike's flow; a contract whose multiplier the chain did not send
    (INDUCED): that reason; a contract not held over the window: the look-back's. Its hover
    states the flow's own convention, the dealers on the other side of each trade (each trade's
    side is read), not the open interest's (dealers long calls, short puts).
    """
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    legs = [c for c in read_chain(FX["chain_rows"]) if c.strikePrice == 721.0]
    now = datetime(2026, 11, 23, 10, 10, tzinfo=ET)
    book, _diagnostics = compute_exposures_by_strike(legs, now=now, sessions=sessions())

    def row_of(look: StrikeLookBack) -> MatrixRow:
        matrix = build_matrix(
            book, {}, side_volatility(legs), _underlying(None), {}, None, {}, {721.0: look}
        )
        return window_rows(matrix, [721.0], None)[0]

    def flow_cell(look: StrikeLookBack) -> tuple[str | None, str | None]:
        row = row_of(look)
        return row["flow_text"], row["flow_reason"]

    held = strike_look_back(legs, looks)
    unsent = strike_look_back([replace(legs[0], multiplier=None), *legs[1:]], looks)
    assert held.flow is not None
    assert flow_cell(held) == (dollars_text(held.flow), None)
    assert flow_cell(unsent) == (dollars_text(None), NO_MULTIPLIER)
    assert flow_cell(NOT_HELD) == (dollars_text(None), LOOK_REASON)
    hover = row_of(held)["flow_hover"]
    assert hover is not None, "a known flow has its hover"
    assert "the dealers take the other side of each trade" in hover
    assert "dealers long calls" not in hover


def test_the_matrix_reads_one_bid_for_a_sides_volatility_and_its_change():
    """The request's matrix reads each side's bid once, on the chain as priced with what was pushed.

    INDUCED on the 721 and 722 strikes over the window from 10:04 ET: the chain as Schwab sent it
    with every bid 0, and as priced since with each contract's bid and the volatility the stream
    last sent. Each side's volatility shows, so its change shows: never a level beside a "-"
    change, which the chain as sent (bid 0) would give.
    """
    now = datetime(2026, 11, 23, 10, 10, tzinfo=ET)
    spot = _underlying(None)
    live_state.clear_all_live_state()
    bus = MessageBus()
    live_state.bind_bus(bus.current)
    try:
        for m in FX["messages"]:
            record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
            apply_record(live_state._LIVE_STATE, "LEVELONE_OPTIONS", record)
        looks = live_state.look_back(FX["symbols"], DAY, START)
        publish_capture("SPY", FX["chain_rows"], FX["chain_capture_ts_utc"], spot, DAY, now)
        held = levels_of("SPY")
        priced = [replace(c, VOLATILITY=looks[symbol_of(c)].iv_ends[1]) for c in held.priced_chain]
        assert all(c.BID_PRICE and c.VOLATILITY is not None for c in priced), "not vacuous"
        unbid = [replace(c, BID_PRICE=0.0) for c in held.sent_chain]
        published = replace(held, sent_chain=unbid, priced_chain=priced)
        expiry = expiration_of(FX["chain_rows"], DAY)
        at = Valuation(spot, now, sessions(), "EQO")
        matrix, _notes = push_confluence._matrix("SPY", published, ({}, at), expiry, now, START)
    finally:
        live_state.clear_all_live_state()
        with level_store._lock:
            level_store._levels.pop("SPY", None)
    for strike in (721.0, 722.0):
        r = matrix.readings[strike]
        assert None not in r.iv_legs, strike
        assert None not in r.look.iv_change_legs, strike


def _underlying(before_ts: float | None) -> float:
    """Return the stock price the last item received before `before_ts` (None: of all) carried."""
    held = [
        m["content"]["UNDERLYING_PRICE"]
        for m in FX["messages"]
        if "UNDERLYING_PRICE" in m["content"] and (before_ts is None or m["ts_recv"] < before_ts)
    ]
    return held[-1]


def test_a_strikes_calls_and_puts_over_the_window_are_each_its_own_steps():
    """Each side of a strike over the window: bought, sold and of no side, apart.

    The 721 and 722 strikes over the recorded window, against each contract's steps worked
    out from the raw items (_worked_out): the call's totals and the put's, never summed. A
    side whose contract is not held over the window is not known and the other stands; a
    side with no contract at the strike is not known; one whose volume Schwab lowered in the
    window (INDUCED as in the test above: the start 2 higher) is not known, never a part.
    """
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    expected = _worked_out(START * 60.0)
    chain = read_chain(FX["chain_rows"])
    traded = 0.0
    for strike in (721.0, 722.0):
        legs = [c for c in chain if c.strikePrice == strike]
        call = next(symbol_of(c) for c in legs if c.putCall == "CALL")
        put = next(symbol_of(c) for c in legs if c.putCall == "PUT")
        want = tuple(expected[symbol]["totals"][:3] for symbol in (call, put))
        assert leg_totals(legs, looks) == want, strike
        traded += sum(sum(leg) for leg in want)
        assert leg_totals(legs, {put: looks[put]}) == (None, want[1])
        assert leg_totals([c for c in legs if c.putCall == "PUT"], looks) == (None, want[1])
        start, newest = looks[call].volume_ends
        assert start is not None
        fell = {**looks, call: replace(looks[call], volume_ends=(start + 2.0, newest))}
        assert leg_totals(legs, fell) == (None, want[1])
    assert traded > 0, "not vacuous: contracts traded in the window"


def test_the_read_is_handed_the_calls_and_puts_of_the_strikes_beside_the_price():
    """10:10 ET through the live look-back: each strike beside the price, its last five minutes.

    The recorded option stream applied as in production, then the matrix's own reader
    (push.level_read._legs) at the stock price the stream last carried, 720.19: the
    strikes it lies between. 721 has its call's and its put's contracts bought, sold and of
    no side from 10:05 ET on, as worked out from the raw items (_worked_out), and beside
    each the estimate of those with no side; 720, whose contracts the capture does not hold,
    has neither side, never a 0.
    """
    now = datetime(2026, 11, 23, 10, 10, tzinfo=ET)
    spot = _underlying(None)
    assert 720.0 < spot < 721.0
    chain = read_chain(FX["chain_rows"])
    live_state.clear_all_live_state()
    bus = MessageBus()
    live_state.bind_bus(bus.current)
    try:
        for m in FX["messages"]:
            record = on_the_bus(bus, "LEVELONE_OPTIONS", m["content"], m["ts_recv"], m["timestamp"])
            apply_record(live_state._LIVE_STATE, "LEVELONE_OPTIONS", record)
        got = level_read._legs(chain, beside([720.0, 721.0, 722.0, 723.0], spot), now.timestamp())
        looks = live_state.look_back(FX["symbols"], DAY, int(now.timestamp() // 60) - 5)
    finally:
        live_state.clear_all_live_state()
    expected = _worked_out((now.timestamp() // 60 - 5) * 60.0)
    legs = [c for c in chain if c.strikePrice == 721.0]
    call = next(symbol_of(c) for c in legs if c.putCall == "CALL")
    put = next(symbol_of(c) for c in legs if c.putCall == "PUT")
    held = tuple(expected[symbol]["totals"][:3] for symbol in (call, put))
    sided = {k: tuple(None if leg is None else leg[0] for leg in legs) for k, legs in got.items()}
    assert sided == {720.0: (None, None), 721.0: held}
    assert sum(sum(leg) for leg in held) > 0, "not vacuous"
    # beside each side, its contracts of no side as their volume steps estimate them (est.):
    # the look-back's own EST_BOUGHT and EST_SOLD, never more than the side's unknown
    estimated = [None if leg is None else leg[1] for leg in got[721.0]]
    assert estimated == [
        (looks[s].window_totals[EST_BOUGHT], looks[s].window_totals[EST_SOLD]) for s in (call, put)
    ]
    assert all(sum(est) <= leg[2] + 1e-9 for est, leg in zip(estimated, held, strict=True) if est)
    assert sum(sum(est) for est in estimated if est) > 0, "not vacuous"
