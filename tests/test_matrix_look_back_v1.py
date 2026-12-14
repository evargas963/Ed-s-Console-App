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
from app.options.order_flow.state import OrderFlowState
from calc.confluence_composite import (
    LOOK_REASON,
    NO_MULTIPLIER,
    NOT_HELD,
    NOT_RANKED,
    MatrixRow,
    Pressure,
    StrikeLookBack,
    at_price,
    atm_iv_change,
    build_matrix,
    expiry_flow,
    family_votes,
    near_price,
    order_imbalance,
    percentile_ranks,
    pressure,
    pressure_record,
    pressure_summary,
    side_volatility,
    strongest,
    window_rows,
)
from calc.math_exposure_core import compute_exposures_by_strike
from calc.option_window import (
    EST_BOUGHT,
    EST_SOLD,
    MOVES,
    MOVES_SQUARED,
    MOVES_SUM,
    TOTALS,
    StepQuotes,
    option_flow,
    step_totals,
    strike_look_back,
)
from calc.terrain_engine import compute_terrain
from calc.terrain_read import build_terrain_read
from numeric_contract import dollars_text
from option_contract import StreamedTop, read_chain
from push import confluence as push_confluence
from state import level_store
from stream_spine import LATEST, MessageBus
from tests.feed_live_helper import (
    apply_record,
    levels_of,
    on_the_bus,
    publish_capture,
    replay_options,
)
from tests.real_chains import quoted, strike_of, symbol_of
from tests.shared_helpers import expiration_of, fixture_json
from time_et import ET, et_date, sessions

FX = fixture_json("real_spy_option_stream_two_strikes_2026_11_23.json")
DAY = "2026-11-23"
#: the window starts at 10:04 ET; the record began 09:59, before it
START = int(datetime(2026, 11, 23, 10, 4, tzinfo=ET).timestamp() // 60)
QUOTE = ("BID_PRICE", "ASK_PRICE", "BID_SIZE", "ASK_SIZE", "QUOTE_TIME_MILLIS")
#: the running totals _worked_out works out from the raw items: the measured ones, which TOTALS
#: leads with; the estimate's follow them (operator 2026-12-13: measure first, estimate last)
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
    trade (same ET day); above their middle bought, below sold, else unknown, for the contracts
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
        bid = ask = None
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
                break
        price = _number(was.get("LAST_PRICE"))
        side = None
        if price is not None and bid is not None and ask is not None:
            mid = (bid + ask) / 2
            side = 1 if price > mid else -1 if price < mid else None
        delta, under = _number(was.get("DELTA")), _number(was.get("UNDERLYING_PRICE"))
        # the side is the last trade's own contracts alone (LAST_SIZE as held, at most the
        # step); the step's others are unknown (operator, message 204)
        size = _number(was.get("LAST_SIZE"))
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
        return step_totals(100.0, 2.05, 10.0, 1.90, 2.00, 0.5, 700.0, quotes)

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


def test_the_one_line_names_the_highest_pressure_strike_above_the_price_and_below_it():
    """Hand numbers (INDUCED): four strikes round a price of 100.4, each with its two scores.

    A strike's pressure is the mean of its scores known: above the price 102 (mean 70) is over
    101 (60); at or below it 100 and 99 tie at 55, and the nearer the price, 100, is named. A
    side with no scored strike is left out; with none scored, or no price, there is no line.
    """
    scored = {
        99.0: Pressure(30.0, ("open interest",), 80.0, ("look-back volume",), None, 4),
        100.0: Pressure(55.0, ("open interest",), None, (), None, 4),
        101.0: Pressure(60.0, ("open interest",), None, (), None, 4),
        102.0: Pressure(90.0, ("open interest",), 50.0, ("look-back volume",), None, 4),
    }
    assert strongest(scored, 100.4) == (102.0, 100.0)
    assert pressure_summary(scored, 100.4) == (
        "Highest pressure above the price 102.00 (standing 90, active 50); "
        "at or below it 100.00 (standing 55). A size, not a direction."
    )
    assert pressure_summary(scored, 98.0) == (
        "Highest pressure above the price 102.00 (standing 90, active 50). A size, not a direction."
    )
    assert pressure_summary(scored, None) is None
    assert pressure_summary({99.0: NOT_RANKED}, 100.0) is None


def test_the_record_says_what_was_measured_for_a_ticker_and_untested_for_one_not_measured():
    """The pressure columns' record, by ticker (operator, messages 133 to 135).

    SPY's inputs were measured (docs/matrix_inputs_study_2026_12_09.txt: 22 sessions, 1,804
    strike hits, held 51.7% against 49.9% at half-strikes) and no edge was found; a ticker not
    measured says untested, and names the one that was. What was measured is the same-day expiry:
    a later expiry of SPY is untested too.
    """
    spy = pressure_record("SPY", same_day=True)
    assert spy["pressure_record"] == "no edge"
    for fact in ("SPY", "22 sessions to 12/09/2026", "1,804 strike hits", "51.7%", "49.9%"):
        assert fact in spy["pressure_record_hover"]
    for ticker, same_day in (("MRVL", True), ("$SPX", True), ("QQQ", False), ("SPY", False)):
        other = pressure_record(ticker, same_day)
        assert other["pressure_record"] == "untested"
        assert "not measured for this ticker and expiry" in other["pressure_record_hover"]
    study = Path(__file__).resolve().parents[1] / "docs" / "matrix_inputs_study_2026_12_09.txt"
    written = study.read_text("utf-8")
    assert "all strike hits          51.7% [49.4%,54.0%] n=1804" in written
    assert "half-strike hits" in written and "49.9%" in written
    # the hover's limit is the study's own session table: its fifth column, the contracts held
    sessions = [line.split() for line in written.splitlines() if line.startswith("2026-")]
    narrow = [int(s[4]) for s in sessions if int(s[4]) <= 70]
    assert (len(sessions), len(narrow), min(narrow), max(narrow)) == (22, 10, 40, 70)
    assert "10 of the 22 sessions recorded 40 to 70 contracts" in spy["pressure_record_hover"]
    # the scores' inputs as they stand, measured on the same sessions (operator, message 138)
    again = study.with_name("matrix_inputs_study_2026_12_10.txt").read_text("utf-8")
    assert "top active       strike is one of the 2 nearest the price: 6939/8352 = 83.1%" in again
    assert (
        "one of the two nearest the price in 6,939 of 8,352 minutes" in spy["pressure_record_hover"]
    )
    # neither the total GEX nor the standing score it feeds held more often at its top fifth
    assert "gross_rank        n=1782 cut 90 top 50.5% (n=553) rest 52.2% (n=1229)" in again
    assert "standing_new      n=1782 cut 90 top 49.0% (n=392) rest 52.4% (n=1390)" in again
    # what the inputs' comments say of the net against the total, and the premium against volume
    assert "differ by 30+ points: 26916/89888" in again
    assert "prem~vol                   median +0.92" in again
    assert "prem_top_is_vol_top                  6747/8229" in again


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


def test_the_expirys_flow_and_its_at_the_money_iv_change_at_the_levels_pair():
    """The headline's two readings of the expiry over the window from 10:04 ET.

    The expiry's hedging flow is its strikes' flows summed (each worked out from the raw items),
    known only while every strike's is; its at-the-money volatility change is the mean of the
    call's and the put's change at each of the two strikes the levels read the at-the-money
    volatility at (Cboe's VIX method averages both sides at the money), none without that pair.
    INDUCED: the pair, 721 and 722 (the chain as captured sent no volatility, so the levels read
    none), and a contract the chain sent no strike for, which no strike's volatility reads.
    """
    looks = _replayed().look_back(FX["symbols"], DAY, START)
    chain = read_chain(FX["chain_rows"])
    now = datetime(2026, 11, 23, 10, 10, tzinfo=ET)
    book, _diagnostics = compute_exposures_by_strike(chain, now=now, sessions=sessions())
    spot = _underlying(None)
    by_strike = {
        k: strike_look_back([c for c in chain if c.strikePrice == k], looks) for k in (721.0, 722.0)
    }
    matrix = build_matrix(book, {}, side_volatility(chain), spot, {}, None, {}, by_strike)
    expected = _worked_out(START * 60.0)
    flow = sum(c.multiplier * expected[c.symbol]["totals"][3] for c in chain)
    assert expiry_flow(matrix) == pytest.approx(flow, rel=1e-12, abs=1e-9)
    change = [expected[c.symbol]["now"][1] - expected[c.symbol]["start"][1] for c in chain]
    assert len(change) == 4, "a call and a put at each of the two strikes"
    pair = (721.0, 722.0)
    assert atm_iv_change(matrix, pair) == pytest.approx(sum(change) / 4, rel=1e-12)
    assert atm_iv_change(matrix, None) is None
    unsent = {**by_strike, 722.0: NOT_HELD}
    assert expiry_flow(build_matrix(book, {}, {}, spot, {}, None, {}, unsent)) is None
    no_strike = [replace(chain[0], strikePrice=None), *chain[1:]]
    assert set(side_volatility(no_strike)) == {721.0, 722.0}
    first = strike_of(chain[0])
    assert (
        side_volatility(no_strike)[first]
        == side_volatility([c for c in chain[1:] if c.strikePrice == first])[first]
    )


def test_the_at_the_money_iv_change_is_read_where_the_levels_read_the_at_the_money_iv():
    """SPY's chain of 2026-11-12, its 2028-12-15 expiry: the levels read its ATM IV at 820, 825.

    There the volatility steps at the forward, two pairs above the strikes around the price
    (calc.terrain_engine.atm_by_expiry). The matrix's at-the-money change is the mean of the
    changes at the levels' own pair, never at the strikes around the price, which the matrix
    once picked itself. INDUCED: no stream was recorded with that capture, so each strike's
    change over the look-back is set to its strike over 1,000.
    """
    real = quoted("spy")
    chain = read_chain(real.chain)
    snap = compute_terrain("SPY", chain, real.spot, now=real.now, sessions=sessions())
    expiry = expiration_of(chain, "2028-12-15")
    pair = snap.atm_strikes_by_expiry[expiry]
    assert pair == (820.0, 825.0) and real.spot < 820.0, (pair, real.spot)
    contracts = [c for c in chain if c.expirationDate == expiry]
    book, _diagnostics = compute_exposures_by_strike(contracts, now=real.now, sessions=sessions())
    looks = {s: replace(NOT_HELD, iv_change_legs=(s / 1000.0, s / 1000.0)) for s in book}
    matrix = build_matrix(book, {}, side_volatility(contracts), real.spot, {}, None, {}, looks)
    assert atm_iv_change(matrix, pair) == pytest.approx((0.820 + 0.825) / 2.0, rel=1e-12)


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
        matrix, _notes = push_confluence._matrix("SPY", published, (spot, now), expiry, now, START)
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


def test_each_family_votes_on_the_kind_of_move_by_its_definition():
    """The headline's votes over the window from 10:04 ET, from the record's own readings.

    Option trades: the two strikes' hedging flow (worked out from the raw items) with the
    stock's move over the window (the price the items carried at its start and at its end)
    votes continuing, against it reverting; volatility: rising wider, falling calmer;
    positioning: negative gamma wider. The stock's book casts no vote; a zero casts none, and
    its card says it is 0, apart from a reading not known. The gamma at the price and the
    volatility change are INDUCED, each sign in turn and 0 (their own producers are tested on
    captured chains), as are a zero flow and a window with no move; positioning votes by the
    regime its producer reads from that gamma (calc.terrain_read).
    """
    expected = _worked_out(START * 60.0)
    chain = read_chain(FX["chain_rows"])
    flow = sum(c.multiplier * expected[c.symbol]["totals"][3] for c in chain)
    start, end = _underlying(START * 60.0), _underlying(None)

    def at_price(gamma: float | None) -> tuple[str, float | None]:
        return build_terrain_read(spot=end, gamma_at_spot=gamma).regime, gamma

    votes = family_votes(at_price(-1.0e9), flow, (start, end), 0.5)
    move_sign = 1 if end > start else -1
    assert flow != 0 and end != start
    assert [v.vote for v in votes] == [1, (1 if flow > 0 else -1) * move_sign, 1, None]
    assert [v.family for v in votes] == ["positioning", "option trades", "volatility", "stock book"]
    side = "with" if votes[1].vote == 1 else "against"
    assert [v.text for v in votes][:3] == [
        "Negative gamma at the price: votes wider, continuing",
        f"Hedging flow {dollars_text(flow)} {side} the look-back's move: "
        + ("votes wider, continuing" if votes[1].vote == 1 else "votes calmer, reverting"),
        "At-the-money IV +0.50 in the look-back: votes wider, continuing",
    ]
    calm = family_votes(at_price(2.0e9), 0.0, (start, end), -0.5)
    assert [v.vote for v in calm] == [-1, None, -1, None]
    assert calm[0].text == "Positive gamma at the price: votes calmer, reverting"
    assert calm[1].text == "the look-back's hedging flow is 0"
    assert calm[2].text == "At-the-money IV -0.50 in the look-back: votes calmer, reverting"
    unknown = family_votes(at_price(None), flow, (None, end), None)
    assert [v.vote for v in unknown] == [None, None, None, None]
    assert [v.text for v in unknown] == [
        "the gamma at the price is not known",
        "the look-back's price move is not known",
        "the look-back's at-the-money volatility change is not known",
        "not measured on the matrix yet",
    ]
    still = family_votes(at_price(0.0), flow, (start, start), 0.0)
    assert [v.vote for v in still] == [None, None, None, None]
    assert [v.text for v in still][:3] == [
        "the gamma at the price is 0",
        "the look-back's price move is 0",
        "the look-back's at-the-money volatility change is 0",
    ]
