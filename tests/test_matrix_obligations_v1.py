"""The Confluence matrix's obligations: what must trade at a strike if the price gets there.

Real data: Schwab's SPY 1-minute bars of 2026-09-24 to 10-06 (10,567,
tests/fixtures/real_pricehistory_spy_tsla_2026_10_07.json) with Schwab's /markets sessions
(tests/conftest.py), and SPY's same-day chain of 2026-10-07
(tests/fixtures/real_spy_0dte_chain_2026_10_07.json). Each expected value is worked out here
from the bars and the chain as Schwab sent them, by the definitions in calc/obligations.py's
docstrings: dollars traded per 0.1% the price moved while nearest a strike; the dealers' trade
for such a move from the expiry's gamma there; the hedge a same-day expiry still carries.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import subprocess
import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any

import numpy as np
import psutil
import pytest

from app.market_data.schwab.streaming.live_push import is_forwarded
from app.options.order_flow import state as ofls
from app.options.order_flow import streaming as ofs
from app.options.order_flow.state import funds_held
from calc import obligations
from calc.leveraged_funds import (
    COVERAGE_UNKNOWN,
    FUNDS,
    NO_CHANGE,
    NO_FUND_FOLLOWS,
    NOT_TRADED_TODAY,
    Fund,
    FundCheck,
    FundTrust,
    fund_check,
    fund_gain,
    fund_marks,
    fund_symbols,
    funds_not_sent,
    funds_trust_words,
    rebalance,
    trusted_trade,
)
from calc.leveraged_funds import SESSION_OVER as FUNDS_SESSION_OVER
from calc.math_exposure_core import bsm_gamma_delta
from calc.micro_structure import Candle
from calc.obligations import (
    ABSORB_SESSIONS,
    AMPLIFIER_AT_PRICE,
    AMPLIFIER_HERE,
    AMPLIFIER_UNKNOWN,
    AT_ITS_END,
    CARRY_UNKNOWN,
    DEALERS,
    DELTA_MISSING,
    DRIFT_UNKNOWN,
    EVEN_SAID,
    GAMMA_MISSING,
    IMPACT_CONSTANT,
    INTO_NOT_INDEX,
    LEAN_BALANCED,
    LEVERAGED_FUNDS,
    MOVE_PCT,
    NEAR_CLOSED,
    NO_BARS_TODAY,
    NO_CLOSE_AHEAD,
    NO_IMPLIED_MOVE,
    NO_MULTIPLIER,
    NO_PRICE,
    NO_SESSION_CLOCK,
    NO_SIDED_TRADE,
    NO_SMILE,
    NO_STRIKE_BESIDE,
    NO_TOUCH,
    NONE_SETTLES,
    NOT_TRADED,
    NOTHING_BY_CLOSE,
    ORDER_FLOW,
    REALIZED,
    RUNS_AWAY,
    SCHEDULE_TIMES,
    SMILE_ALONE,
    Absorption,
    ByTheClose,
    Horizon,
    Modelled,
    Moves,
    Read,
    VarianceClock,
    absorption,
    ahead,
    amplifier_reach,
    carry,
    closing_dollars,
    contract_unwind,
    days_to_close,
    delta_decay,
    drift_parts,
    drift_to_close,
    expiry_unwind,
    funds_ahead,
    funds_out,
    funds_still_due,
    hedging_offset,
    hold_scores,
    horizon,
    into_close,
    left_out_by_close,
    modelled,
    net_push,
    next_close,
    obligation_cells,
    path_marks,
    push_parts,
    read,
    realized_move,
    realized_volatility,
    session_bars,
    session_days,
    shares_due,
    side_text,
    squeeze,
    story,
    strike_read,
    strikes_out_said,
    summary,
    target,
    touch_scores,
    unwind_by_time,
    unwind_settling,
    unwind_share_by_time,
    usual_day_volume,
    usual_variance_shares,
    variance_clock,
)
from calc.option_window import OptionFlow
from calc.read_model import (
    EVEN_VARIANCE,
    NOTHING_TIMED,
    PAIRS,
    heat,
    paired_error,
    variance_trust,
)
from feed.chain_sweep import ChainSweep, funds_sent
from numeric_contract import dollars_text, signed_dollars_text, signed_text
from option_contract import OptionContract, read_chain
from push import confluence as push_confluence
from state import bar_store, futures_store
from stream_spine import CaptureWriter
from tests.feed_live_helper import daemon_bars, newest_bars, price_history
from tests.real_chains import SPY_0DTE, spy_0dte_book, strike_of
from tests.schwab_rest_standin import LocalSchwab
from tests.shared_helpers import fixture_json, until
from time_et import ET, et_date, sessions

FX = Path(__file__).resolve().parent / "fixtures"

#: 13:00 ET on Tuesday 2026-10-06, inside its regular session
NOON = datetime(2026, 10, 6, 13, 0, tzinfo=ET)


def test_the_next_close_is_read_from_schwabs_sessions_date_by_date():
    """Schwab's /markets answers captured 2026-10-07, as sent: each close is the session's own.

    A weekend, Thanksgiving's closed Thursday with Friday's 13:00 close, and the Christmas
    Friday are each passed by reading Schwab's answer for the date, never by a calendar of ours.
    INDUCED: Saturday's answer taken away; the walk stops there and names no close.
    """
    held = sessions()

    def at(*when: int) -> datetime:
        return datetime(*when, tzinfo=ET)

    assert next_close(held, NOON) == at(2026, 10, 6, 16, 0)
    # at the close itself the session has no time left: the next one's close
    assert next_close(held, at(2026, 10, 6, 16, 0)) == at(2026, 10, 7, 16, 0)
    friday = at(2026, 10, 9, 16, 15)
    assert next_close(held, friday) == at(2026, 10, 12, 16, 0)
    assert next_close(held, at(2026, 10, 11, 12, 0)) == at(2026, 10, 12, 16, 0)
    assert next_close(held, at(2026, 11, 25, 16, 15)) == at(2026, 11, 27, 13, 0)
    assert next_close(held, at(2026, 12, 24, 13, 15)) == at(2026, 12, 28, 16, 0)
    assert [held[day].regular_hours for day in ("2026-10-10", "2026-11-26", "2026-12-25")] == [
        (),
        (),
        (),
    ]
    cut = {day: s for day, s in held.items() if day != "2026-10-10"}
    assert next_close(cut, friday) is None
    assert next_close({}, NOON) is None
    # the leveraged funds' rule reads today's session alone: none once it has closed
    assert days_to_close(held, NOON) == pytest.approx(3.0 / 24.0, abs=1e-12)
    assert days_to_close(held, at(2026, 10, 6, 16, 0)) is None
    assert days_to_close(held, at(2026, 10, 10, 12, 0)) is None
    assert days_to_close({}, NOON) is None


def test_the_scores_run_from_now_in_a_session_and_from_the_levels_own_instant_outside_one():
    """Levels valued at Friday's option close stand over the weekend, and so does their horizon.

    Schwab's sessions as captured: from 2026-10-09 16:15 ET to Monday's 16:00 close is 2 days,
    23 hours and 45 minutes, read that evening, on Sunday or in Monday's pre-market alike, and
    no next 15 minutes are scored while the regular session is closed. Inside a session the
    clock is now, whenever the levels were valued. Levels valued before a close since passed
    (an equity option's last values, seconds before its stock's close) stand from that close.
    """
    held = sessions()
    valued = datetime(2026, 10, 9, 16, 15, tzinfo=ET)
    monday = datetime(2026, 10, 12, 16, 0, tzinfo=ET)
    days = (2 * 24 + 23 + 45 / 60) / 24
    evening = horizon(held, valued, valued + timedelta(minutes=5))
    assert evening.horizon_close == monday
    assert evening.horizon_days == pytest.approx(days, abs=1e-12)
    assert (evening.near_share, evening.near_reason) == (None, NEAR_CLOSED)
    for closed in (datetime(2026, 10, 11, 14, 10, tzinfo=ET), monday.replace(hour=9, minute=29)):
        assert horizon(held, valued, closed) == evening
    # valued 2 seconds before Friday's 16:00 close and read that evening or on Sunday: three
    # days from that close to Monday's, never the 2 seconds to a close that has passed
    friday_close = datetime(2026, 10, 9, 16, 0, tzinfo=ET)
    before = friday_close - timedelta(seconds=2)
    for closed in (friday_close, friday_close + timedelta(hours=2), monday.replace(hour=9)):
        assert horizon(held, before, closed) == Horizon(monday, 3.0, None, NEAR_CLOSED)
    # Monday's session open: the clock is now, the levels' instant no longer read
    opened = monday.replace(hour=9, minute=30)
    assert horizon(held, valued, opened) == horizon(held, opened, opened)
    assert horizon(held, valued, opened).horizon_days == 6.5 / 24.0
    # in a session: the day's own close from now, and the next 15 minutes a share of the time left
    live = horizon(held, NOON - timedelta(seconds=52), NOON)
    assert live.horizon_close == datetime(2026, 10, 6, 16, 0, tzinfo=ET)
    assert live.horizon_days == 0.125
    assert live.near_share == pytest.approx(15 / 180, abs=1e-15)
    assert live.near_reason is None
    assert live.near_seconds == 900.0
    # with exactly 15 minutes left the next 15 are all of what is left; with fewer the window
    # is the exact time left, so a call is made through the close (guidelines v1.1)
    last = datetime(2026, 10, 6, 15, 45, tzinfo=ET)
    assert horizon(held, last, last).near_share == pytest.approx(1.0, abs=1e-12)
    late = datetime(2026, 10, 6, 15, 50, tzinfo=ET)
    short = horizon(held, late, late)
    assert (short.near_share, short.near_reason) == (1.0, None)
    assert short.near_seconds == pytest.approx(600.0, abs=1e-6)
    final = datetime(2026, 10, 6, 15, 59, 55, 500000, tzinfo=ET)
    assert horizon(held, final, final).near_seconds == pytest.approx(4.5, abs=1e-6)
    assert short.horizon_days == pytest.approx(10 / 1440, abs=1e-12)
    # after the regular close the levels' own instant is read: the next session's close
    after = datetime(2026, 10, 6, 16, 5, tzinfo=ET)
    tomorrow = horizon(held, after, after)
    assert tomorrow.horizon_close == datetime(2026, 10, 7, 16, 0, tzinfo=ET)
    assert (tomorrow.horizon_days, tomorrow.near_share) == ((23 + 55 / 60) / 24, None)
    # INDUCED: no levels through the whole of Monday's session (the last are Friday's): read
    # that evening they stand from Monday's close, a day to Tuesday's
    assert horizon(held, valued, monday) == Horizon(
        monday + timedelta(days=1), 1.0, None, NEAR_CLOSED
    )
    # INDUCED: Saturday's answer taken away: no close is named
    cut = {day: s for day, s in held.items() if day != "2026-10-10"}
    assert horizon(cut, valued, valued) == Horizon(None, None, None, NEAR_CLOSED)
    assert horizon(cut, before, friday_close) == Horizon(None, None, None, NEAR_CLOSED)


def _sent() -> list[dict]:
    return sorted(price_history("SPY", "1m")["body"]["candles"], key=lambda c: c["datetime"])


def _candles() -> list[Candle]:
    """SPY's captured 1-minute bars as the bar store holds them, oldest first."""
    return [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for c in _sent()
    ]


def _regular(c: dict) -> bool:
    """Whether Schwab's bar began in a regular session Schwab's /markets lists, begun by NOON."""
    at = datetime.fromtimestamp(c["datetime"] / 1000, ET)
    day = sessions().get(et_date(at).isoformat())
    return (
        day is not None
        and et_date(at) <= et_date(NOON)
        and any(opened <= at < closed for opened, closed in day.regular_hours)
    )


def _by_noon(c: dict) -> bool:
    """Whether Schwab's regular-session bar (_regular) began before NOON."""
    return _regular(c) and c["datetime"] / 1000 < NOON.timestamp()


def test_the_bars_read_are_the_regular_sessions_begun_by_now():
    """Every regular-hours bar of the sessions held (five, under the twenty read), no other.

    None begun after now: the capture holds the rest of 2026-10-06, and a call made at NOON
    read none of it (the accepted guideline, version 1.1: only what was held when the call
    was made).
    """
    bars = session_bars(_candles(), sessions(), NOON)
    want = [c["datetime"] / 1000 for c in _sent() if _by_noon(c)]
    assert len(want) < len([c for c in _sent() if _regular(c)]), "the capture runs past NOON"
    assert [b.bar_start_ts for b in bars] == want
    days = {et_date(datetime.fromtimestamp(t, ET)).isoformat() for t in want}
    assert days == {"2026-09-30", "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06"}
    assert len(days) < ABSORB_SESSIONS


def test_the_usual_day_volume_is_the_mean_of_the_closed_sessions_captured_bars():
    """SPY's captured bars: the four sessions closed by NOON, today's own left out."""
    by_day: dict[str, float] = {}
    for c in _sent():
        day = et_date(datetime.fromtimestamp(c["datetime"] / 1000, ET)).isoformat()
        if _regular(c) and day != "2026-10-06" and c["volume"] is not None:
            by_day[day] = by_day.get(day, 0.0) + c["volume"]
    assert sorted(by_day) == ["2026-09-30", "2026-10-01", "2026-10-02", "2026-10-05"]
    got = usual_day_volume(_candles(), sessions(), NOON)
    assert got == pytest.approx(sum(by_day.values()) / 4, rel=1e-12)
    assert usual_day_volume([], sessions(), NOON) is None
    assert session_days(sessions(), NOON) == pytest.approx(6.5 / 24.0, abs=1e-12)
    assert session_days({}, NOON) is None


def test_a_time_of_days_usual_variance_is_the_closed_sessions_mean_share():
    """SPY's captured bars: what each quarter hour made of its session's variance, four sessions.

    docs/SOURCES.md zhang-intraday-realized-volatility, equation 10 (the average of the same
    time of day over the last sessions), by hand: each closed session's squared one-minute log
    returns summed by quarter hour over the session's sum, the mean of the four, a quarter
    hour's share spread evenly over its 15 minutes. Today's own session is left out.
    """
    by_day: dict[str, list[dict]] = {}
    for c in _sent():
        day = et_date(datetime.fromtimestamp(c["datetime"] / 1000, ET)).isoformat()
        if _regular(c) and day != "2026-10-06":
            by_day.setdefault(day, []).append(c)
    assert sorted(by_day) == ["2026-09-30", "2026-10-01", "2026-10-02", "2026-10-05"]
    want = [0.0] * 26
    for day, bars in by_day.items():
        opened = sessions()[day].regular_hours[0][0].timestamp()
        prices = [bars[0]["open"]] + [c["close"] for c in bars]
        made = [0.0] * 26
        for c, a, b in zip(bars, prices[:-1], prices[1:], strict=True):
            made[int((c["datetime"] / 1000 - opened) // 900)] += math.log(b / a) ** 2
        want = [w + m / sum(made) / 4 for w, m in zip(want, made, strict=True)]
    held = usual_variance_shares(_candles(), sessions(), NOON)
    assert held is not None
    shares, read_from = held
    assert read_from == 4
    assert shares == pytest.approx([want[m // 15] / 15 for m in range(390)], rel=1e-12)
    assert sum(shares) == pytest.approx(1.0, abs=1e-12)
    # the open's quarter hour makes more of a session than a quarter hour of its middle
    assert shares[0] > 2.0 * shares[195]
    assert usual_variance_shares([], sessions(), NOON) is None
    assert usual_variance_shares(_candles(), {}, NOON) is None


def test_the_variance_clock_gives_each_minute_its_usual_share_of_what_is_left():
    """INDUCED: a session of 4 minutes that usually make 40, 30, 20 and 10% of its variance.

    With 2.5 minutes to the close the Horizon begins 1.5 minutes in: what is left usually
    makes half of the second minute, 0.15, and 0.2 and 0.1, 0.45 in all. The minute already
    traded stands at its own 0.4 over that; the Horizon's variance is made 0.15 / 0.45 by the
    end of its first half minute (a fifth of its time), 0.35 / 0.45 by three fifths, all by
    the close.
    """
    usual = ([0.4, 0.3, 0.2, 0.1], 20)
    clock = variance_clock(usual, 2.5, 2)
    assert clock.minute_shares == pytest.approx([0.4 / 0.45], rel=1e-12)
    times, made = clock.variance_by_time
    assert times == pytest.approx([0.0, 0.2, 0.6, 1.0], rel=1e-12)
    assert made == pytest.approx([0.0, 0.15 / 0.45, 0.35 / 0.45, 1.0], rel=1e-12)
    assert "the newest 20 sessions of today's length" in clock.usual_said
    # no usual session read, or a Horizon that begins before the session opens: every minute
    # of the Horizon the same, and said so
    assert variance_clock(None, 2.5, 3) == VarianceClock([0.4, 0.4], EVEN_VARIANCE, EVEN_SAID)
    assert variance_clock(usual, 5.0, 1) == VarianceClock([], EVEN_VARIANCE, EVEN_SAID)
    # minutes left that usually make nothing
    assert variance_clock(([1.0, 0.0], 3), 1.0, 2).variance_by_time == EVEN_VARIANCE
    assert variance_clock(usual, None, 3) == NO_SESSION_CLOCK


def test_the_realized_volatility_is_the_root_of_todays_squared_minute_returns():
    """SPY's captured bars: the regular minutes of NOON's day begun before NOON, no other.

    docs/SOURCES.md zhang-intraday-realized-volatility, equations 3 and 4: the sum of the
    squared one-minute log returns; the first is from the session's first open.
    """
    today = [
        c
        for c in _sent()
        if _regular(c)
        and NOON.replace(hour=0) <= datetime.fromtimestamp(c["datetime"] / 1000, ET) < NOON
    ]
    assert len(today) == 210  # 09:30 ET to NOON, 13:00 ET
    prices = [today[0]["open"]] + [c["close"] for c in today]
    want = math.sqrt(sum(math.log(b / a) ** 2 for a, b in zip(prices, prices[1:], strict=False)))
    held = realized_volatility(_candles(), sessions(), NOON)
    assert held is not None
    got, shut = held
    assert got == pytest.approx(want, rel=1e-12)
    assert shut == datetime(2026, 10, 6, 16, 0, tzinfo=ET)
    assert 0.0005 < want < 0.02
    spot = today[-1]["close"]
    assert realized_move(spot, got) == {
        "realized_move": spot * want,
        "realized_move_text": f"{spot * want:.2f}",
        "realized_reason": None,
    }
    # before the day's first minute, and on a day Schwab's /markets has not answered: none
    opened = sessions()[NOON.date().isoformat()].regular_hours[0][0]
    assert realized_volatility(_candles(), sessions(), opened) is None
    assert realized_volatility(_candles(), {}, NOON) is None
    assert realized_move(spot, None)["realized_reason"] == NO_BARS_TODAY
    assert realized_move(None, got) == {
        "realized_move": None,
        "realized_move_text": None,
        "realized_reason": NO_PRICE,
    }
    # after the close the whole session's stands, and still does before the next one opens
    # (docs/shared-rules.md, Standard of care 5), marked with the words it is given
    whole = [c for c in _sent() if _regular(c) and c["datetime"] / 1000 >= opened.timestamp()]
    assert len(whole) == 390
    closes = [whole[0]["open"]] + [c["close"] for c in whole]
    day = math.sqrt(sum(math.log(b / a) ** 2 for a, b in zip(closes, closes[1:], strict=False)))
    for later in (datetime(2026, 10, 6, 20, 0, tzinfo=ET), datetime(2026, 10, 7, 8, 0, tzinfo=ET)):
        stood = realized_volatility(_candles(), sessions(), later)
        assert stood is not None and stood[1] == shut
        assert stood[0] == pytest.approx(day, rel=1e-12)
    # as the panel reads it: live in the session, marked with the close's time and age after
    assert push_confluence._realized(_candles(), NOON) == (pytest.approx(want, rel=1e-12), None)
    assert push_confluence._realized(_candles(), datetime(2026, 10, 6, 20, 0, tzinfo=ET)) == (
        pytest.approx(day, rel=1e-12),
        "last value, Tue 10/06 03:00 PM CT · 4h old: not live",
    )
    assert push_confluence._realized([], NOON) == (None, None)
    assert realized_move(spot, day, "last value: not live")["realized_reason"] == (
        "last value: not live"
    )


def test_the_markets_dollars_per_move_are_its_sessions_dollars_over_their_ranges():
    """SPY's captured bars: each regular session's dollars over the 0.1% moves of its own range.

    The same at every strike (Ed, 2026-12-14: the matrix's touch odds read "-" all morning while
    the minutes' ranges were the move). The minutes' ranges sum to several times the sessions':
    on them the market reads a fraction of what moves the price.
    """
    sent = [c for c in _sent() if _by_noon(c) and c["volume"] is not None]
    last = sent[-1]["close"]
    strikes = [float(round(last) + i) for i in range(-5, 6)] + [float(round(last) + 80)]
    got = absorption(session_bars(_candles(), sessions(), NOON), strikes)
    by_day: dict[str, list[dict]] = {}
    for c in sent:
        by_day.setdefault(
            et_date(datetime.fromtimestamp(c["datetime"] / 1000, ET)).isoformat(), []
        ).append(c)
    assert len(by_day) == 5
    dollars = sum(c["volume"] * c["close"] for c in sent)
    moves = sum(
        (max(c["high"] for c in day) - min(c["low"] for c in day)) / day[-1]["close"] * 1000
        for day in by_day.values()
    )
    minutes = sum((c["high"] - c["low"]) / c["close"] * 1000 for c in sent)
    assert minutes > 5 * moves
    # one value at every strike, one the price never closed near included
    assert got.per_move == dict.fromkeys(strikes, pytest.approx(dollars / moves, rel=1e-12))


def test_with_no_session_held_the_markets_dollars_are_not_known_and_say_why():
    """No bars held: not known at any strike, never 0 (a wrong number is worse than "-")."""
    high = max(c["high"] for c in _sent())
    far = [float(round(high) + 50), float(round(high) + 51)]
    got = absorption([], far)
    assert got.per_move == dict.fromkeys(far)
    cells = obligation_cells(far[0], high, (1e9, None), got, NOTHING)
    assert cells["traded_per_move_text"] is None
    assert cells["traded_per_move_reason"] == NOT_TRADED
    assert cells["to_get_through"] is None
    assert cells["to_get_through_reason"] == NOT_TRADED
    assert cells["hold_read_text"] is None


#: nothing to trade by the close: no close ahead is held and no expiry settles on its day
NOTHING = ByTheClose({}, NO_CLOSE_AHEAD, {}, NONE_SETTLES)


def test_a_strikes_read_is_the_numbers_its_cells_say():
    """What the headline, the story and the model read of a strike is what its cells hold.

    One producer (strike_read) for both: dampening, adding to a move, adding more than the
    market absorbs (no bound), a gamma not known, a strike the market did not trade at.
    """
    absorbed = Absorption({701.0: 200e6})
    for strike, gamma, vanna in (
        (701.0, 2e9, None),
        (701.0, -1e9, 3e6),
        (701.0, -3e9, -4e6),
        (701.0, None, 1e6),
        (702.0, 2e9, 5e5),
    ):
        cells = obligation_cells(strike, 700.4, (gamma, vanna), absorbed, NOTHING)
        read = strike_read((gamma, vanna), absorbed.per_move.get(strike))
        assert read == {
            "to_get_through": cells["to_get_through"],
            "hold_read": cells["hold_read"],
            "amplifier": cells["amplifier"],
            "vanna_trade": cells["vanna_trade"],
        }
        assert read["vanna_trade"] == vanna
    reads = [strike_read((gamma, None), 200e6)["hold_read"] for gamma in (2e9, -1e9, -3e9, None)]
    assert reads == [1, -1, -1, None]


def test_an_index_trades_nothing_so_what_it_absorbs_is_not_known():
    """$SPX's recorded bars carry VOLUME 0: a dash with why, never $0 and a false "Stalls"."""
    rows = newest_bars(daemon_bars("real_daemon_bars_spx_2026_10_01_02.json"), "$SPX")
    bars = [
        Candle(
            bar_start_ts=r["bar_start_ms"] / 1000.0,
            OPEN_PRICE=r["open"],
            HIGH_PRICE=r["high"],
            LOW_PRICE=r["low"],
            CLOSE_PRICE=r["close"],
            VOLUME=r["volume"],
        )
        for r in rows
    ]
    assert len(bars) > 300 and {b.VOLUME for b in bars} == {0}, "as Schwab sent them"
    absorbed = absorption(bars, [7660.0, 7665.0])
    assert absorbed == Absorption({7660.0: None, 7665.0: None})
    cells = obligation_cells(7665.0, 7664.0, (5e9, None), absorbed, NOTHING)
    assert (cells["hold_read_text"], cells["traded_per_move_reason"]) == (None, NOT_TRADED)
    assert cells["dealer_hedge_text"] is not None, "the dealers' part is known and stays"


def _recorded(tk: str) -> list[Candle]:
    """`tk`'s 1-minute bars of 2026-10-01 and 02 as the daemon recorded them, oldest first."""
    rows = newest_bars(daemon_bars("real_daemon_bars_spy_tsla_spx_2026_10_01_02.json"), tk)
    return [
        Candle(r["bar_start_ms"] / 1000.0, r["open"], r["high"], r["low"], r["close"], r["volume"])
        for r in rows
    ]


def test_an_indexs_traded_dollars_are_its_futures_and_a_stocks_are_its_own():
    """$SPX's volume is read from /ES's bars at Schwab's own multiplier, est.; SPY's from its own.

    Schwab's answers of 2026-12-25 (tests/fixtures/real_index_futures_closes_2026_12_25.json): the
    future's 1-minute candles of the last hour of seven sessions, and the multiplier its stream
    sent. A contract is `multiplier` dollars a point, so the market's dollars per move and the
    usual day's shares are the bars' own at that size, over the index's price.
    """
    sent = fixture_json("real_index_futures_closes_2026_12_25.json")
    es = [
        Candle(c["datetime"] / 1000, c["open"], c["high"], c["low"], c["close"], c["volume"])
        for a in sent["answers"]
        if a["symbol"] == "/ES"
        for c in a["body"]["candles"]
    ]
    (item,) = [i["content"] for i in sent["level_one_futures"] if i["key"] == "/ES"]
    now = datetime(2026, 12, 25, 12, 0, tzinfo=ET)
    spy = _recorded("SPY")
    try:
        bar_store.take_history("SPY", spy)
        bar_store.take_history("/ES", es)
        # no multiplier sent yet: the contracts' dollars are not known, so no bar is read
        assert push_confluence._traded_bars("$SPX") == ([], "/ES", 1.0)
        assert push_confluence._usual_volume(([], "/ES", 1.0), 7480.0, now) is None
        futures_store.take("/ES", item)
        traded = push_confluence._traded_bars("$SPX")
        assert traded == (es, "/ES", 50.0)
        assert push_confluence._traded_bars("SPY") == (spy, None, 1.0)
    finally:
        futures_store.forget()
        bar_store._bars.pop("SPY", None)
        bar_store._bars.pop("/ES", None)
    held = session_bars(es, sessions(), now)
    points, dollars = (absorption(held, [7480.0], s).per_move[7480.0] for s in (1.0, 50.0))
    assert points is not None and points > 0
    assert dollars == pytest.approx(50.0 * points)
    assert absorption(held, [7480.0]).per_move[7480.0] == points
    contracts = usual_day_volume(es, sessions(), now)
    assert contracts is not None
    in_index_shares = push_confluence._usual_volume(traded, 7480.0, now)
    assert in_index_shares == pytest.approx(contracts * 50.0 * es[-1].CLOSE_PRICE / 7480.0)
    after = datetime(2026, 10, 5, 13, 0, tzinfo=ET)
    shares = usual_day_volume(spy, sessions(), after)
    assert shares is not None
    assert push_confluence._usual_volume((spy, None, 1.0), 7480.0, after) == shares
    assert push_confluence._usual_volume(traded, None, now) is None


def test_the_funds_trade_said_is_what_is_still_to_make_of_it():
    """By hand: whole before the last 30 minutes, the share of them left inside them."""
    assert funds_still_due((1.2e9, None), 31.0) == (1.2e9, None)
    assert funds_still_due((1.2e9, None), 10.0) == (pytest.approx(0.4e9), None)
    assert funds_still_due((-1.2e9, None), 0.0) == (0.0, None)
    assert funds_still_due((1.2e9, None), None) == (1.2e9, None)  # no close ahead is held
    assert funds_still_due((None, FUNDS_NOT_SENT), 15.0) == (None, FUNDS_NOT_SENT)
    late = into_close(True, 0.52, (0.4e9, None), INDEXED, part_made=True)
    assert (late["into_funds_said"], late["into_funds_text"]) == (
        "must buy",
        "$400.00M still (est.: the trade taken as made evenly over the last 30 minutes)",
    )


#: the market trades $200M for a 0.1% move at 700 and at 701
ABSORBED = Absorption({700.0: 200e6, 701.0: 200e6})
#: no option trade of the day is held
NO_FLOW = OptionFlow(0.0, 0.0, 0.0, 0.0, 0.0)
#: the leveraged funds while Schwab has not sent them: no dollars, and why
FUNDS_NOT_SENT = funds_not_sent(["TQQQ"])
NOT_SENT = (None, FUNDS_NOT_SENT)


def test_positive_gamma_trades_against_a_move_and_the_strike_stalls():
    """$2B of gamma per 1% is $200M per 0.1%: as much as the market trades, the move halved."""
    above = obligation_cells(701.0, 700.4, (2e9, None), ABSORBED, NOTHING)
    below = obligation_cells(700.0, 700.4, (2e9, None), ABSORBED, NOTHING)
    assert above["dealer_hedge"] == -200e6
    assert above["dealer_hedge_text"] == "Sell $200.00M"
    assert below["dealer_hedge"] == 200e6
    assert below["dealer_hedge_text"] == "Buy $200.00M"
    assert above["to_get_through"] == 400e6
    assert above["amplifier"] == 0.5
    assert above["amplifier_text"] == "×0.50"
    # its shade: 1 less the amplifier, half of the dampening side
    assert above["amplifier_lean"] == 0.5
    assert above["hold_read_text"] == "Stalls"
    assert above["to_get_through_text"] == "$400.00M"
    assert above["to_get_through_reason"] is None
    # against the move on either side of the price: signed +, and the dot's tone dampens
    assert (above["dealer_against"], below["dealer_against"]) == (200e6, 200e6)
    assert (above["dealer_against_text"], above["amplifier_tone"]) == ("+$200.00M", "pos")


def test_negative_gamma_trades_with_a_move_and_the_strike_runs():
    """-$1B per 1% takes $100M off the $200M; at -$3B the dealers add more than the market takes."""
    some = obligation_cells(701.0, 700.4, (-1e9, None), ABSORBED, NOTHING)
    assert some["dealer_hedge_text"] == "Buy $100.00M"
    assert some["to_get_through"] == 100e6
    assert some["to_get_through_text"] == "$100.00M"
    assert some["amplifier"] == 2.0
    assert some["hold_read_text"] == "Runs"
    more = obligation_cells(701.0, 700.4, (-3e9, None), ABSORBED, NOTHING)
    # the number as it is, never floored at $0 (operator, message 191): what the dealers add
    assert more["to_get_through"] == -100e6
    assert more["to_get_through_text"] == "Dealers add $100.00M"
    assert more["amplifier"] is None
    # no bound: said as ten times or more, with why (operator, message 187: no blank cell)
    assert (more["amplifier_text"], more["amplifier_reason"]) == ("×10+", RUNS_AWAY)
    # ×2 and past it, or no bound, is the cell's strongest shade on the amplifying side
    assert (some["amplifier_lean"], more["amplifier_lean"]) == (-1.0, -1.0)
    # no bound is the strongest short gamma there is, never an amplifier not known: a move
    # speeds up at that strike, and the squeeze counts the dealers short there
    assert (amplifier_reach(some), amplifier_reach(more)) == (2.0, math.inf)
    assert amplifier_reach(obligation_cells(701.0, 700.4, (None, None), ABSORBED, NOTHING)) is None
    reach = {699.0: 1.1, 701.0: amplifier_reach(more), 702.0: 1.5}
    assert [m["path_said"] for m in path_marks(reach, 700.4).values()] == [
        None,
        "speeds up: short gamma",
        None,
    ]
    no_model = read({700.0: 1.0}, None, NO_MOVE)
    assert squeeze((reach, {}), 700.4, None, no_model.variance_levels)["squeeze_up"] == 1
    unknown = obligation_cells(701.0, 700.4, (None, None), ABSORBED, NOTHING)
    assert (unknown["amplifier"], unknown["amplifier_lean"]) == (None, None)
    assert more["hold_read_text"] == "Runs"
    # with the move: signed -, and the dot's tone amplifies, with a bound or with none
    assert (some["dealer_against"], some["dealer_against_text"]) == (-100e6, "-$100.00M")
    assert (some["amplifier_tone"], more["amplifier_tone"]) == ("neg", "neg")
    assert (more["dealer_against"], more["dealer_against_text"]) == (-300e6, "-$300.00M")
    assert (unknown["dealer_against"], unknown["dealer_against_text"]) == (None, None)
    assert unknown["amplifier_tone"] is None


def test_the_net_hedging_flow_in_shares_is_its_dollars_over_the_price():
    """The dollars due over the price, in shares, each value by hand."""
    # by hand: $1.9B at 702.40 a share is 2,705,011.39 shares; -$500M at 700.00 is -714,285.71
    buy = shares_due(1.9e9, 702.4)
    assert buy["by_close_shares"] == pytest.approx(1.9e9 / 702.4, abs=1e-6)
    assert buy["by_close_shares_text"] == "+2.71M shares to buy"
    sell = shares_due(-5e8, 700.0)
    assert sell["by_close_shares"] == pytest.approx(-714285.7142857143, abs=1e-6)
    assert sell["by_close_shares_text"] == "-714.29K shares to sell"
    # a net of 0 is 0 shares, said; not known is never a number
    assert shares_due(0.0, 700.0) == {
        "by_close_shares": 0.0,
        "by_close_shares_text": "0 shares even",
        "by_close_short_text": "0 sh · $0",
    }
    # the header's card says the shares and the dollars, short
    assert buy["by_close_short_text"] == "+2.71M sh · $1.90B"
    assert sell["by_close_short_text"] == "-714.29K sh · $500.00M"
    # a net that leaves a part out is said partial where it is read
    part = shares_due(1.9e9, 700.0, ", left out: the leveraged funds (not known)")
    assert part["by_close_short_text"] == "+2.71M sh · $1.90B · partial"
    unknown = {"by_close_shares": None, "by_close_shares_text": None, "by_close_short_text": None}
    assert shares_due(None, 700.0) == unknown
    assert shares_due(1e9, None) == unknown


def test_what_the_net_by_the_close_leaves_out_is_said_beside_it_never_read_as_zero():
    """INDUCED: a strike whose trade could not be priced, and funds Schwab has not sent.

    The net is the sum of the parts that are known; a part not known is counted and said after
    the shares (Standard of care 7: anything left out is counted and shown). Funds that owe
    nothing (none follows the ticker, no trade yet today, the session over) are $0, not left
    out; a ticker whose funds have not been checked is left out like any trade not known.
    """
    whole = ByTheClose({700.0: 1e6, 705.0: -2e6}, None, {700.0: 5e5}, None)
    holes = ByTheClose({700.0: 1e6, 705.0: None}, None, {700.0: None}, None)
    for owes_nothing in (NO_FUND_FOLLOWS["$VIX"], NOT_TRADED_TODAY, FUNDS_SESSION_OVER):
        assert left_out_by_close(whole, (None, owes_nothing)) == ""
    assert left_out_by_close(whole, (3e6, None)) == ""
    funds = ", left out: the leveraged funds (not known)"
    assert left_out_by_close(whole, (None, FUNDS_NOT_SENT)) == funds
    assert left_out_by_close(whole, (None, NO_CHANGE)) == funds
    assert left_out_by_close(whole, (None, COVERAGE_UNKNOWN)) == funds
    assert left_out_by_close(holes, (3e6, None)) == ", left out: 2 strike trades (not priced)"
    both = left_out_by_close(holes, (None, FUNDS_NOT_SENT))
    assert both == ", left out: 2 strike trades (not priced) and the leveraged funds (not known)"
    assert shares_due(1.9e9, 702.4, both)["by_close_shares_text"] == f"+2.71M shares to buy{both}"
    # the dollars headline says the same after its own words (summary)
    headline = summary(
        {}, 702.4, holes, 4e9, OptionFlow(None, 0.0, 0.0, 0.0, 0.0), (None, NO_CHANGE)
    )
    assert headline["by_close_text"] == f"Must buy $1.00M net by the close{both}"
    # the model, run on the priced strikes, is told how many of them all are out
    assert (strikes_out_said(whole), strikes_out_said(holes)) == (None, "2 of 3 strike trades")


#: a ticker that follows a stock index: its index future, the closing dollars not held
INDEXED = ("/ES", None)


def test_into_the_close_the_three_point_one_way_only_under_short_gamma():
    """Late-day continuation where the hedgers are short gamma (SOURCES.md baltussen-2021).

    Measured on stock index futures: a ticker that follows no index is given no call.
    """
    up = into_close(True, 0.52, (1.9e9, None), INDEXED)
    # the same three readings of a ticker that follows no index: each is said, no call made
    stock = into_close(True, 0.52, (1.9e9, None))
    assert (stock["into_verdict_text"], stock["into_verdict_way"]) == (INTO_NOT_INDEX, None)
    assert (stock["into_verdict_tone"], stock["into_funds_text"]) == ("", "$1.90B")
    assert stock["into_regime_text"] == up["into_regime_text"]
    assert (up["into_regime_text"], up["REGULAR_MARKET_CHANGE_PERCENT"]) == ("Short gamma", 0.52)
    assert (up["REGULAR_MARKET_CHANGE_PERCENT_text"], up["into_day_tone"]) == ("+0.52%", "pos")
    assert (up["into_funds_said"], up["into_funds_text"]) == ("must buy", "$1.90B")
    assert (up["into_funds_tone"], up["into_funds_reason"]) == ("pos", None)
    assert (up["into_verdict_text"], up["into_verdict_way"]) == (
        "all three point",
        "up into the close",
    )
    assert up["into_verdict_tone"] == "pos"
    down = into_close(True, -0.3, (-2e8, None), INDEXED)
    assert (down["into_funds_said"], down["into_funds_text"]) == ("must sell", "$200.00M")
    # a trade worked out to exactly $0 names no side, and a trade not known says nothing
    even = into_close(True, 0.0, (0.0, None), INDEXED)
    assert (even["into_funds_said"], even["into_funds_text"]) == ("must trade", "$0")
    assert into_close(True, 0.0, (None, COVERAGE_UNKNOWN))["into_funds_said"] is None
    assert (down["into_verdict_way"], down["into_verdict_tone"]) == ("down into the close", "neg")
    # dealers who dampen moves work against a day and funds that agree
    long_gamma = into_close(False, 0.52, (1.9e9, None), INDEXED)
    assert long_gamma["into_regime_text"] == "Long gamma"
    assert long_gamma["into_verdict_text"] == "long gamma works against the other two"
    assert (long_gamma["into_verdict_way"], long_gamma["into_verdict_tone"]) == (None, "")
    # the day down and the funds buying: no agreement, no way said
    split = into_close(True, -0.52, (1.9e9, None), INDEXED)
    assert (split["into_verdict_text"], split["into_verdict_way"]) == (
        "the three do not agree",
        None,
    )
    # a reading not known is a dash with why, and agrees with none
    unknown = into_close(None, None, (None, FUNDS_NOT_SENT), INDEXED)
    assert (unknown["into_regime_text"], unknown["REGULAR_MARKET_CHANGE_PERCENT_text"]) == (
        None,
        None,
    )
    assert (unknown["into_funds_text"], unknown["into_funds_reason"]) == (None, FUNDS_NOT_SENT)
    assert (unknown["into_verdict_text"], unknown["into_verdict_way"]) == (
        "one of the three is not known",
        None,
    )
    # a day unchanged, 0 as Schwab sent it, points no way: 0 is a value, and no agreement
    flat = into_close(True, 0.0, (1.9e9, None), INDEXED)
    assert (flat["REGULAR_MARKET_CHANGE_PERCENT_text"], flat["into_day_tone"]) == ("0.00%", "")
    assert flat["into_verdict_text"] == "the three do not agree"


#: the dollars to move the price 0.1% through each strike, the price at 700: 703 not known, and
#: at 699 the dealers add $50M more than the market absorbs
THROUGH = {699.0: -50e6, 701.0: 100e6, 702.0: 300e6, 703.0: None}
#: a strike is 1/700 of the price from the last: that many 0.1% moves
STRETCH = 1.0 / 700.0 * 1000.0


def test_the_dollars_to_carry_the_price_to_a_strike_are_each_strikes_on_the_way():
    """Hand numbers (INDUCED), by the definition (calc.obligations.carry)."""
    got = carry(THROUGH, 700.0)
    assert got[701.0] == pytest.approx(100e6 * STRETCH)
    assert got[702.0] == pytest.approx(400e6 * STRETCH)
    # past a strike whose dollars are not known, not known: never the sum of the rest
    assert got[703.0] is None
    # the number as it is where the dealers add: under zero
    assert got[699.0] == pytest.approx(-50e6 * STRETCH)
    assert carry(THROUGH, None) == dict.fromkeys(THROUGH)


def test_the_hold_score_is_the_share_of_the_standing_dollars_the_push_does_not_cover():
    """Hand numbers (INDUCED), by the definition (calc.obligations.hold_scores): no weights.

    $200M must be bought by the close. It covers all of the $142.86M to 701 (score 0) and 35%
    of the $571.43M to 702 (score 65); at 699 the dealers themselves carry the price (0). A
    sell pushes at nothing above the price (100). With no push known, or no dollars on the
    way, there is no score, and why.
    """
    priced = read({}, 700.0, _moves((698.0, 700.0, 702.0))).priced_paths
    assert priced is not None
    got = hold_scores(THROUGH, 700.0, (200e6, None), priced)
    assert got[701.0]["hold_score"] == 0.0
    assert got[702.0]["hold_score"] == pytest.approx(100.0 * (1.0 - 200.0 / (400.0 * STRETCH)))
    assert got[702.0]["hold_score_text"] == "65"
    hover = got[702.0]["hold_score_hover"]
    assert hover is not None
    assert hover.startswith(
        "$571.43M carries the price through here · $200.00M must trade toward it by the close, "
        "35% of that · odds of touching it by the close "
    )
    assert hover.endswith("% (implied volatility) · est., in dollars of stock, no weights")
    assert got[699.0]["hold_score"] == 0.0
    assert got[703.0] == {
        "hold_score": None,
        "hold_score_text": None,
        "hold_score_reason": CARRY_UNKNOWN,
        "hold_score_hover": None,
    }
    sold = hold_scores(THROUGH, 700.0, (-100e6, None), None)
    assert sold[702.0]["hold_score"] == 100.0
    assert sold[702.0]["hold_score_hover"] == (
        "$571.43M carries the price through here · nothing due by the close pushes toward it "
        "· est., in dollars of stock, no weights"
    )
    assert sold[699.0]["hold_score_hover"] == (
        "the dealers add $71.43M more than the market absorbs on the way · $100.00M must "
        "trade toward it by the close · est., in dollars of stock, no weights"
    )
    closed = hold_scores(THROUGH, 700.0, (None, NO_CLOSE_AHEAD), priced)
    assert closed[701.0]["hold_score"] is None
    assert closed[701.0]["hold_score_reason"] == NO_CLOSE_AHEAD
    assert hold_scores(THROUGH, None, (200e6, None), priced)[701.0]["hold_score_reason"] == NO_PRICE


def _closed_touch(strike: float, spot: float, sigma: float, drift: float) -> float:
    """Return the published odds, in percent, of a touch: the first passage with drift.

    A level a = |ln(strike / spot)| away, with m the drift toward it, is touched with odds
    Φ((m - a) / s) + e^(2ma / s²) Φ((-a - m) / s) (docs/SOURCES.md first-passage-with-drift);
    with no drift, twice the odds of ending beyond it (reflection-principle). Written here from
    the source, apart from the program: what the simulated paths are checked against.
    """
    away = abs(math.log(strike / spot))
    pushed = drift if strike >= spot else -drift
    cdf = NormalDist().cdf
    return 100.0 * (
        cdf((pushed - away) / sigma)
        + math.exp(2.0 * pushed * away / sigma**2) * cdf((-away - pushed) / sigma)
    )


def _moves(
    strikes: Iterable[float],
    drift: float | None = 0.0004,
    near_share: float | None = 0.125,
    drift_reason: str | None = None,
) -> Moves:
    """Return Moves of 0.5% to the close on a flat smile over `strikes` (INDUCED): no skew.

    With one volatility at every strike the local volatility is that volatility, so the paths
    of a flat smile are the Wiener process the published formulas are written for.
    """
    held = sorted(strikes)
    return Moves(
        sigma_to_close=0.005,
        drift=drift,
        drift_reason=drift_reason,
        near_share=near_share,
        sigma_reason=None,
        smile=(held, [0.005] * len(held)),
        smile_reason=None,
        session_prices=(),
        horizon_minutes=300.0,
        near_reason=None if near_share is not None else NEAR_CLOSED,
    )


#: the odds are counts over 4,000 paths (calc.read_model.PAIRS): their standard error is at
#: most 0.8 points, so a published value is met within 2
PATHS_WITHIN = 2.0
AMPLIFIERS = {697.0: 1.3, 698.0: 1.0, 700.0: 1.15, 702.0: 0.8, 703.0: 1.0, 704.0: None}
MOVES = _moves(AMPLIFIERS)
#: the same with SPY's amplifier at the price of its capture of 2026-11-12: no bound
WILD = {**AMPLIFIERS, 700.0: 46.693951500677834}
#: INDUCED: the session has time left and the expiry's at-the-money volatility is not known
NO_MOVE = Moves(
    None, None, NO_CLOSE_AHEAD, 0.125, NO_IMPLIED_MOVE, ([], []), NO_IMPLIED_MOVE, (), None, None
)
#: one amplifier at every strike: the move is the same everywhere, as the formulas assume
EVEN = dict.fromkeys((690.0, 695.0, 698.0, 700.0, 702.0, 704.0, 705.0, 710.0), 1.15)


def test_the_markets_odds_of_a_touch_are_twice_the_odds_of_ending_past_it():
    """The reflection principle, against the standard library's normal distribution.

    On a flat smile with no drift and no dealers (Read.priced_paths) the share of the paths that
    touch a strike is the published 2 x (1 - Φ(distance / move)), within the paths' error.
    """
    seen = read(EVEN, 700.0, _moves(EVEN))
    assert seen.priced_paths is not None and seen.priced_reason is None
    for strike in (695.0, 698.0, 702.0, 705.0, 710.0):
        want = _closed_touch(strike, 700.0, 0.005, 0.0)
        assert want == pytest.approx(
            200.0 * (1.0 - NormalDist().cdf(abs(math.log(strike / 700.0)) / 0.005)), abs=1e-9
        )
        assert seen.priced_paths.touch(math.log(strike / 700.0)) == pytest.approx(
            want, abs=PATHS_WITHIN
        )
    # the price's own level is touched by every path
    assert seen.priced_paths.touch(0.0) == 100.0
    assert read(EVEN, None, _moves(EVEN)) == Read(None, NO_PRICE, None, NO_PRICE)
    assert read(EVEN, 700.0, NO_MOVE) == Read(None, NO_IMPLIED_MOVE, None, NO_IMPLIED_MOVE)
    # one strike with a volatility is no smile
    one = Moves(0.005, 0.0004, None, 0.125, None, ([700.0], [0.005]), NO_SMILE, (), 300.0, None)
    assert read(EVEN, 700.0, one) == Read(None, NO_SMILE, None, NO_SMILE)


def test_a_drift_toward_a_strike_raises_its_odds_of_a_touch_and_lowers_the_far_side():
    """First passage with drift: the model's paths against the published formula.

    One amplifier (x1.15) at every strike stretches the move to 0.575% everywhere; with the
    drift 0.04% the formula's two terms give 64.10 at 702, 34.42 at 704 and 59.72 at 698
    (worked by hand from it, as before the paths), and the paths meet each within their error.
    """
    sigma, drift = 0.005 * 1.15, 0.0004
    assert _closed_touch(702.0, 700.0, sigma, drift) == pytest.approx(64.10350275359018, abs=1e-9)
    assert _closed_touch(704.0, 700.0, sigma, drift) == pytest.approx(34.422932348425114, abs=1e-9)
    assert _closed_touch(698.0, 700.0, sigma, drift) == pytest.approx(59.72478947350033, abs=1e-9)
    model = read(EVEN, 700.0, _moves(EVEN)).model_paths
    fell = read(EVEN, 700.0, _moves(EVEN, drift=-drift)).model_paths
    assert model is not None and fell is not None and model.near_steps is not None
    for strike in (698.0, 702.0, 704.0):
        level = math.log(strike / 700.0)
        assert model.touch(level) == pytest.approx(
            _closed_touch(strike, 700.0, sigma, drift), abs=PATHS_WITHIN
        )
        # within the next 15 minutes: the same over that share of the move and of the drift
        assert model.touch(level, model.near_steps) == pytest.approx(
            _closed_touch(strike, 700.0, sigma * math.sqrt(0.125), drift * 0.125),
            abs=PATHS_WITHIN,
        )
    # the same push down is the mirror: the strike below gains what the one above had
    assert fell.touch(math.log(698.0 / 700.0)) > model.touch(math.log(698.0 / 700.0))
    assert fell.touch(math.log(698.0 / 700.0)) == pytest.approx(
        model.touch(math.log(702.0 / 700.0)), abs=PATHS_WITHIN
    )


def test_the_dealers_gamma_on_the_way_shapes_the_odds_of_a_strike_past_it():
    """INDUCED: the same strikes, the strike between the price and 704 damping or amplifying.

    The model's paths step by each strike's own amplifier where they are (calc.read_model):
    where the dealers damp the move at 702 (x0.5) the price reaches 704 less often than over an
    even x1, and where they amplify it there (x2) more often; the strikes on the other side
    of the price, whose way is unchanged, keep their odds within the paths' error. Under the
    formula this replaced every strike read the one amplifier at the price.
    """
    strikes = (696.0, 698.0, 700.0, 702.0, 704.0, 706.0)
    even = dict.fromkeys(strikes, 1.0)
    moves = _moves(strikes, drift=0.0)
    odds = {}
    for name, at_702 in (("damps", 0.5), ("even", 1.0), ("amplifies", 2.0)):
        model = read({**even, 702.0: at_702}, 700.0, moves).model_paths
        assert model is not None
        odds[name] = {k: model.touch(math.log(k / 700.0)) for k in (696.0, 704.0)}
    assert odds["even"][704.0] == pytest.approx(
        _closed_touch(704.0, 700.0, 0.005, 0.0), abs=PATHS_WITHIN
    )
    assert odds["damps"][704.0] < odds["even"][704.0] - 5.0
    assert odds["amplifies"][704.0] > odds["even"][704.0] + 5.0
    # the paths that go down first meet the same move: the strike below moves far less
    for name in ("damps", "amplifies"):
        assert abs(odds[name][696.0] - odds["even"][696.0]) < abs(
            odds[name][704.0] - odds["even"][704.0]
        )


def test_the_sessions_own_minutes_move_the_models_odds_and_never_the_markets():
    """INDUCED: sixty minutes that each moved twice, or half, what the model has for a minute.

    The Bayes level (calc.read_model.heat, by hand in tests/test_read_model_v1.py): the model's
    move of 0.5% over 300 minutes is a minute's standard deviation of 0.005 / sqrt(300). Sixty
    minutes of twice that (four times the variance) put the level now at 1 + 3 x (1 - 0.97^60)
    = 3.52 and the day's at (390 + 240) / 450 = 1.40; sixty of half that, 0.37 and 0.90. So a
    strike is touched more often after the first and less after the second, by the close and
    more so within the next 15 minutes, where the level now is read; the published formula on
    the day's level gives the odds by the close of a strike beyond the near window's reach.
    The market's odds, the smile alone, do not move. With no minute the level is the prior, 1.
    """
    even = dict.fromkeys(EVEN, 1.0)
    quiet = _moves(even, drift=0.0)
    minute = 0.005 / math.sqrt(300.0)

    def after(step: float) -> Moves:
        prices = [700.0 * math.exp(step * (i % 2)) for i in range(61)]
        return replace(quiet, session_prices=prices)

    level = math.log(704.0 / 700.0)
    odds = {}
    for name, moves in (
        ("hot", after(2.0 * minute)),
        ("none", quiet),
        ("calm", after(0.5 * minute)),
    ):
        seen = read(even, 700.0, moves)
        assert (
            seen.model_paths is not None
            and seen.priced_paths is not None
            and seen.model_paths.near_steps is not None
        )
        odds[name] = (
            seen.model_paths.touch(level),
            seen.model_paths.touch(math.log(701.0 / 700.0), seen.model_paths.near_steps),
            seen.priced_paths.touch(level),
        )
    assert odds["hot"][0] > odds["none"][0] + 5.0 > odds["calm"][0] + 5.0
    assert odds["hot"][1] > odds["none"][1] + 10.0 > odds["calm"][1] + 10.0
    assert odds["hot"][2] == odds["none"][2] == odds["calm"][2]
    assert odds["none"][0] == pytest.approx(
        _closed_touch(704.0, 700.0, 0.005, 0.0), abs=PATHS_WITHIN
    )
    # by the close: the near window (an eighth of the time) at the level now, the rest at the
    # day's: the variance to the close is 0.005^2 x (0.125 x now + 0.875 x day)
    for name, now, day in (
        ("hot", 1.0 + 3.0 * (1.0 - 0.97**60), 630.0 / 450.0),
        ("calm", 0.25 + 0.75 * 0.97**60, 405.0 / 450.0),
    ):
        whole = 0.005 * math.sqrt(0.125 * now + 0.875 * day)
        assert odds[name][0] == pytest.approx(
            _closed_touch(704.0, 700.0, whole, 0.0), abs=2 * PATHS_WITHIN
        )


def test_the_odds_by_the_close_do_not_jump_as_the_close_enters_the_next_15_minutes():
    """INDUCED: sixty hot minutes, then one second more than, exactly, and less than 15 minutes.

    The steps of the next 15 minutes read the variance's level now (3.52 after sixty minutes
    of twice the model's move); with the close inside them every step is one of them. So the
    odds by the close of a strike half a move away are the published formula's at the level now
    on all three, within the paths' error of each other; read at the day's level (1.40) the
    last would fall by 13 points (76.1% to 63.0%).
    """
    even = dict.fromkeys(EVEN, 1.0)
    minute = 0.005 / math.sqrt(300.0)
    prices = [700.0 * math.exp(2.0 * minute * (i % 2)) for i in range(61)]
    whole = replace(_moves(even, drift=0.0, near_share=1.0), session_prices=prices)
    level = math.log(702.0 / 700.0)
    odds = []
    for moves in (
        replace(whole, near_share=900.0 / 901.0),
        whole,
        # inside the last 15 minutes the window is the time left: all of it too
        replace(whole, near_share=1.0, session_prices=list(prices)),
    ):
        paths = read(even, 700.0, moves).model_paths
        assert paths is not None
        odds.append(paths.touch(level))
    now = 1.0 + 3.0 * (1.0 - 0.97**60)
    said = _closed_touch(702.0, 700.0, 0.005 * math.sqrt(now), 0.0)
    at_the_days = _closed_touch(702.0, 700.0, 0.005 * math.sqrt(630.0 / 450.0), 0.0)
    assert said - at_the_days == pytest.approx(13.13, abs=0.01)
    for seen in odds:
        assert seen == pytest.approx(said, abs=PATHS_WITHIN)
    assert max(odds) - min(odds) < PATHS_WITHIN


def test_the_net_hedging_flow_moves_the_price_by_the_square_root_of_its_share_of_the_day():
    """The constant x the day's move x sqrt(shares / day's volume): $70M at $700 is 100,000 shares.

    The constant: the paper's 0.15 against a day's range, x sqrt(8 / pi), a range's mean size
    in standard deviations: 0.2394. sqrt(100,000 / 40,000,000) is 0.05.
    """
    assert pytest.approx(0.23936536824085963, abs=1e-15) == IMPACT_CONSTANT
    want = 0.23936536824085963 * 0.01 * 0.05
    assert drift_to_close(70e6, 700.0, 0.01, 40e6) == pytest.approx(want, abs=1e-15)
    assert drift_to_close(-70e6, 700.0, 0.01, 40e6) == pytest.approx(-want, abs=1e-15)
    assert drift_to_close(0.0, 700.0, 0.01, 40e6) == 0.0
    for missing in ((None, 700.0, 0.01, 40e6), (70e6, None, 0.01, 40e6), (70e6, 700.0, None, 40e6)):
        assert drift_to_close(*missing) is None
    assert drift_to_close(70e6, 700.0, 0.01, None) is None


def test_inside_the_sessions_last_minutes_only_the_funds_trade_still_to_make_is_drift_ahead():
    """INDUCED: the funds buying $1,000M beside a hedging of $3,000M, through the last 30 minutes.

    In the model the funds' trade is made evenly over the session's last 30 minutes
    (docs/decisions.md, 2026-12-28 and 2026-12-30), so 15 minutes before the close half of
    it is made and half still to come, 57 seconds before it 0.95 / 30, and all of it before
    those minutes (funds_ahead). What is made is in the price: it stays in the order's
    size, which sets the rate every dollar moves the price at, and is in no drift still to
    come (drift_parts). By hand at $700, a day's move of 1% and 40 million shares a day:
    the $4,000M that trade are 5,714,286 shares and move the price 0.2394 x 0.01 x
    sqrt(5,714,286 / 40,000,000) = 0.0904716%; with half the funds' trade to come the drift
    is 3,500 / 4,000 of it and the funds' part 500 / 4,000; with none, the hedging's 3,000
    / 4,000. The funds selling instead: 2,500 / 4,000, their part minus 500 / 4,000. On
    the record, QQQ's call of 2026-12-29 14:59:03 CT, 57 seconds before the close: the
    model made the funds' whole trade again in that time, a drift of $0.23 against the
    options' own move left of $0.16, and said down 86.5%; the close was down.
    """
    shares = [funds_ahead(minutes) for minutes in (390.0, 30.0, 15.0, 0.95, 0.0)]
    assert shares == pytest.approx([1.0, 1.0, 0.5, 0.95 / 30.0, 0.0], abs=1e-15)
    law = 0.23936536824085963 * 0.01 * math.sqrt(4.0e9 / 700.0 / 40e6)
    assert law == pytest.approx(0.000904716, abs=5e-10)
    order = ((3.0e9, 1.0e9), 700.0, 0.01, 40e6, 0.0)
    assert drift_parts(*order) == pytest.approx((law, law / 4.0), rel=1e-12)
    half = drift_parts(*order, funds_ahead(15.0))
    assert half == pytest.approx((law * 3.5 / 4.0, law * 0.5 / 4.0), rel=1e-12)
    assert drift_parts(*order, funds_ahead(0.0)) == pytest.approx((law * 3.0 / 4.0, 0.0), rel=1e-12)
    against = drift_parts((3.0e9, -1.0e9), 700.0, 0.01, 40e6, 0.0, funds_ahead(15.0))
    assert against == pytest.approx((law * 2.5 / 4.0, -law * 0.5 / 4.0), rel=1e-12)


def _scores(amplifiers: Mapping[float, float | None], spot: float | None, moves: Moves, *away):
    """Return touch_scores of `amplifiers` over `moves`, on their own Read."""
    return touch_scores(amplifiers, spot, moves, read(amplifiers, spot, moves), *away)


def test_a_strike_scores_its_odds_of_a_touch_against_the_plain_odds_and_its_odds_of_a_hold():
    """One amplifier at every strike (x1.15): each score against the published formula.

    The score is the model's paths' share, the baseline the market's (no drift, no dealers);
    the hold is 1 less the odds of going on a quarter of the move left past the strike over
    those of reaching it. By hand from the formula: 64.10 against 56.83 at 702, 16.61 within
    the next 15 minutes, and a hold of 1 - (the odds of 702.875) / (the odds of 702).
    """
    got = _scores(EVEN, 700.0, _moves(EVEN))
    row = got[702.0]
    sigma, drift = 0.005 * 1.15, 0.0004
    assert row["touch_close"] == pytest.approx(64.10350275359018, abs=PATHS_WITHIN)
    assert row["touch_baseline"] == pytest.approx(56.826146431530475, abs=PATHS_WITHIN)
    score, plain, edge = row["touch_close"], row["touch_baseline"], row["touch_edge"]
    assert score is not None and plain is not None and edge is not None
    assert edge == pytest.approx(score - plain, abs=1e-9)
    assert row["touch_near"] == pytest.approx(16.609435376260144, abs=PATHS_WITHIN)
    assert row["touch_near_baseline"] == pytest.approx(
        _closed_touch(702.0, 700.0, 0.005 * math.sqrt(0.125), 0.0), abs=PATHS_WITHIN
    )
    # holds: the price does not go on a quarter of the move left ($3.50 at 0.5%) past it, to
    # 702.875: 1 less the odds of 702.875 over those of 702
    assert row["hold_beyond"] == pytest.approx(702.0 + 0.25 * 700.0 * 0.005, abs=1e-12)
    want_hold = 100.0 * (
        1.0
        - _closed_touch(702.875, 700.0, sigma, drift) / _closed_touch(702.0, 700.0, sigma, drift)
    )
    assert row["hold_if_touched"] == pytest.approx(want_hold, abs=2 * PATHS_WITHIN)
    assert row["touch_close_text"] == f"{row['touch_close']:.0f}"
    assert row["touch_baseline_text"] == f"{row['touch_baseline']:.0f}"
    assert row["touch_edge_text"] == f"{row['touch_edge']:+.0f}"
    assert row["touch_near_text"] == f"{row['touch_near']:.0f}"
    assert (row["hold_if_touched_text"], row["touch_reason"]) == (
        f"{row['hold_if_touched']:.0f}",
        None,
    )
    # an edge of 7 points or more is marked for the page to write bright; a smaller one is not
    small = got[698.0]["touch_edge"]
    assert small is not None and edge >= 7.0 > small
    assert (row["touch_edge_marked"], got[698.0]["touch_edge_marked"]) == (True, False)
    assert got[698.0]["touch_edge"] == pytest.approx(3.009287610915436, abs=2 * PATHS_WITHIN)
    # below the price the distance is under the strike, and the outermost strike has one too:
    # no strike past it is needed
    assert got[698.0]["hold_if_touched"] is not None
    assert got[690.0]["hold_if_touched"] is not None
    assert got[704.0]["touch_close"] == pytest.approx(34.422932348425114, abs=PATHS_WITHIN)
    # a strike whose own amplifier is not known is touched over its neighbours' and has no hold
    part = _scores(AMPLIFIERS, 700.0, MOVES)[704.0]
    assert part["touch_close"] is not None and part["hold_if_touched"] is None
    assert part["hold_if_touched_reason"] == AMPLIFIER_HERE


def test_a_strikes_odds_of_a_hold_do_not_depend_on_the_strikes_listed_around_it():
    """INDUCED: 702 (x0.8) among strikes $1 apart, and among strikes $5 apart (Ed, 2026-12-14).

    A hold is said against one distance past the strike, a quarter of the move left, never the
    next listed strike: the same strike under the same dealers' gamma holds at the same odds
    however far apart the chain lists its strikes. The $1 chain's strikes between the $5
    chain's carry the amplifier on the line between their neighbours, so both chains say the
    same gamma at every price. On the next strike out it read 46.8 and 84.9.
    """
    five = {690.0: 1.0, 695.0: 1.0, 700.0: 1.0, 702.0: 0.8, 705.0: 1.0, 710.0: 1.0}
    knots = sorted(five)
    dollar = {
        float(k): float(np.interp(k, knots, [five[x] for x in knots])) for k in range(690, 711)
    }
    one = _scores(dollar, 700.0, _moves(dollar))[702.0]
    other = _scores(five, 700.0, _moves(five))[702.0]
    assert one["hold_if_touched"] is not None
    assert one["hold_if_touched"] == pytest.approx(other["hold_if_touched"], abs=1e-9)
    assert one["hold_beyond"] == other["hold_beyond"] == pytest.approx(702.875, abs=1e-12)


def test_a_strike_that_cannot_be_touched_has_no_hold_whatever_its_amplifier():
    """INDUCED: 2000 against a price of 700, its amplifier 0 (review of #1770).

    Its odds of a touch are 0: there is no touch for it to hold, so its hold is "-" with why,
    never the 100 an amplifier of 0 would say of a strike that can be touched.
    """
    far = {700.0: 1.0, 2000.0: 0.0}
    row = _scores(far, 700.0, _moves(far))[2000.0]
    assert row["touch_close"] == 0.0
    assert (row["hold_if_touched"], row["hold_if_touched_reason"]) == (None, NO_TOUCH)


def test_a_touch_score_with_an_unknown_input_is_a_dash_with_why_and_keeps_its_baseline():
    """Each input not known: no score, the reason its own, and the market's odds still stand.

    The dealers' part not known (the drift, or the amplifier at the price) withholds only
    what needs it (docs/decisions.md, 2026-12-29, model version 2026-12-29.4): the score is
    the run's without the dealers, here the market's own, and a hold has none, with why.
    """
    no_drift = _moves(AMPLIFIERS, drift=None, drift_reason=NO_CLOSE_AHEAD)
    row = _scores(AMPLIFIERS, 700.0, no_drift)[702.0]
    assert (row["touch_close"], row["touch_near"]) == (
        row["touch_baseline"],
        row["touch_near_baseline"],
    )
    assert row["touch_close"] == pytest.approx(56.826146431530475, abs=PATHS_WITHIN)
    assert (row["touch_reason"], row["touch_edge"]) == (None, 0.0)
    assert (row["hold_if_touched"], row["hold_if_touched_reason"]) == (None, NO_CLOSE_AHEAD)
    assert _scores(AMPLIFIERS, None, MOVES)[702.0]["touch_reason"] == NO_PRICE
    # no move to the close: no score and no baseline, and the reason is the move's own
    still = _scores(AMPLIFIERS, 700.0, NO_MOVE)[702.0]
    assert (still["touch_close"], still["touch_baseline"]) == (None, None)
    assert (still["touch_reason"], still["hold_if_touched_reason"]) == (NO_IMPLIED_MOVE,) * 2
    # the amplifier at the price is not known (the strike nearest 703.6 is 704): the run is
    # without the dealers, and the hold says why it has none
    blind = _scores(AMPLIFIERS, 703.6, MOVES)[702.0]
    assert (blind["touch_close"], blind["touch_reason"]) == (blind["touch_baseline"], None)
    assert (blind["hold_if_touched"], blind["hold_if_touched_reason"]) == (None, AMPLIFIER_UNKNOWN)
    # an amplifier of 10 or more at the price has no bound: SPY's capture of 2026-11-12 holds 46.7
    # at the price, which would read every strike as certain
    wild = _scores(WILD, 700.0, MOVES)[702.0]
    assert (wild["touch_close"], wild["touch_reason"]) == (None, AMPLIFIER_AT_PRICE)
    assert (wild["touch_near"], wild["hold_if_touched"], wild["touch_edge"]) == (None,) * 3
    # INDUCED: the dealers add at least all the market absorbs at the price (no amplifier,
    # the strike runs away): no model, never the run without the dealers
    away = read({**AMPLIFIERS, 700.0: None}, 700.0, MOVES, {700.0})
    assert (away.model_paths, away.model_reason) == (None, AMPLIFIER_AT_PRICE)
    assert away.priced_paths is not None and away.dealers_out_reason is None
    # the same strike with its amplifier not known alone: the run without the dealers
    unknown_here = read({**AMPLIFIERS, 700.0: None}, 700.0, MOVES)
    assert unknown_here.model_paths is not None
    assert unknown_here.dealers_out_reason == AMPLIFIER_UNKNOWN
    assert ahead(700.0, MOVES, unknown_here)["drift_when_said"] is None
    assert wild["touch_baseline"] == pytest.approx(56.826146431530475, abs=PATHS_WITHIN)
    # a strike whose own amplifier is not known has no odds of a hold, and says why
    unknown = _scores({**AMPLIFIERS, 702.0: None}, 700.0, MOVES)[702.0]
    assert (unknown["hold_if_touched"], unknown["hold_if_touched_reason"]) == (None, AMPLIFIER_HERE)
    # INDUCED: the dealers add at least all the market absorbs there (no bound on the amplifier):
    # a move through it meets nothing, so it holds at odds of 0
    runs = _scores({**AMPLIFIERS, 702.0: None}, 700.0, MOVES, {702.0})[702.0]
    assert (runs["hold_if_touched"], runs["hold_if_touched_reason"]) == (0.0, None)
    # INDUCED: an amplifier of 0, the dealers meeting the whole move: nothing goes past the strike
    met = _scores({**AMPLIFIERS, 702.0: 0.0}, 700.0, MOVES)[702.0]
    assert (met["hold_if_touched"], met["hold_if_touched_reason"]) == (100.0, None)
    # INDUCED: a strike 200 standard deviations off is touched with odds 0, so none of a hold
    wide = {700.0: 1.0, 1900.0: 1.0, 1901.0: 1.0}
    far = _scores(wide, 700.0, _moves(wide))[1900.0]
    assert (far["touch_close"], far["hold_if_touched"]) == (0.0, None)
    assert far["hold_if_touched_reason"] == NO_TOUCH


def _two_levels(up: float, down: float, sigma: float, drift: float) -> float:
    """Return the published odds, in percent, that a level `up` above is touched first.

    Before one `down` below: (1 - e^(kb)) / (e^(-ka) - e^(kb)), k = 2 x the drift over the
    variance, and b / (a + b) with no drift (docs/SOURCES.md two-level-first-touch), as the
    source writes it.
    """
    k = 2.0 * drift / sigma**2
    if not k:
        return 100.0 * down / (up + down)
    return 100.0 * (1.0 - math.exp(k * down)) / (math.exp(-k * up) - math.exp(k * down))


def test_the_level_touched_first_is_the_published_two_level_result():
    """Which of two levels the paths touch first, against the source's own words and numbers.

    docs/SOURCES.md two-level-first-touch: with no drift, b / (a + b) (its example: level 10
    before level -2 is 1/6; the picture's case, 758 before 756 from 757.075, 53.75%); with a
    drift the formula above. The paths run to the close, the formula for ever: levels the
    paths nearly always reach by the close (each well inside the move) are met within the
    paths' error, of the paths that touch either. A drift toward a level raises its odds, and
    levels no path reaches give no odds.
    """
    assert _two_levels(10.0, 2.0, 1.0, 0.0) == pytest.approx(100.0 / 6.0, rel=1e-12)
    assert _two_levels(0.925, 1.075, 4.24, 0.0) == pytest.approx(53.75, rel=1e-12)
    # the measurement of 2026-12-25 on 40,000 simulated paths: 0.6807 and 0.2762
    assert _two_levels(0.925, 1.075, 1.0, 0.3) == pytest.approx(68.07, abs=0.2)
    assert _two_levels(2.0, 1.0, 1.5, -0.2) == pytest.approx(27.62, abs=0.2)
    even = dict.fromkeys(EVEN, 1.0)
    for drift in (0.0, 0.001, -0.002):
        model = read(even, 700.0, _moves(even, drift=drift)).model_paths
        assert model is not None
        for up, down in ((0.001, 0.001), (0.0008, 0.0012), (0.0015, 0.0005)):
            assert model.first(up, down) == pytest.approx(
                _two_levels(up, down, 0.005, drift), abs=PATHS_WITHIN
            )
    still = read(even, 700.0, _moves(even, drift=0.0)).model_paths
    pushed = read(even, 700.0, _moves(even, drift=0.002)).model_paths
    assert still is not None and pushed is not None
    assert still.first(0.002, 0.002) == 50.0
    assert pushed.first(0.002, 0.002) == pytest.approx(
        _two_levels(0.002, 0.002, 0.005, 0.002), abs=PATHS_WITHIN
    )
    assert _two_levels(0.002, 0.002, 0.005, 0.002) > 55.0
    assert still.first(1.0, 1.0) is None


def test_the_target_is_the_neighbour_strike_touched_first_and_the_other_proves_it_wrong():
    """The target on EVEN's strikes at 700: its own strike's neighbours are 698 and 702.

    Equally far, so with no drift each comes first half the time and the call is the upper one
    at 50; the drift, up, leans it up, by the published two-level result on the move stretched
    by the amplifier (1.15) within the paths' error. A drift down turns the call to 698 with
    702 proving it wrong. With an input not known there is no call, and the reason is the
    Read's own; at the expiry's last strike there is no strike beside it.
    """
    up, down = math.log(702.0 / 700.0), math.log(700.0 / 698.0)
    want = _two_levels(up, down, 0.005 * 1.15, 0.0004)
    moves = _moves(EVEN)
    got = target(EVEN, 700.0, read(EVEN, 700.0, moves))
    assert want > 50.0, "the drift is up: not vacuous"
    assert (got["target_strike"], got["wrong_if_strike"]) == (702.0, 698.0)
    assert got["target_odds"] == pytest.approx(want, abs=PATHS_WITHIN)
    assert got["target_odds"] is not None and got["target_odds"] > 50.0
    assert (got["target_strike_text"], got["wrong_if_strike_text"]) == ("702", "698")
    assert got["target_odds_text"] == f"{got['target_odds']:.0f}" and got["target_reason"] is None
    said = got["target_said"]
    assert said is not None and f"touch 702 before 698, {got['target_odds']:.0f}%" in said
    assert "Wrong if 698 is touched first" in said
    # the options' own odds of the same strike first: the smile alone, no amplifier, no drift
    plain = _two_levels(up, down, 0.005, 0.0)
    assert got["target_priced_odds"] == pytest.approx(plain, abs=PATHS_WITHIN)
    assert got["target_priced_odds_text"] == f"{got['target_priced_odds']:.0f}"
    down_moves = _moves(EVEN, drift=-0.0004)
    fell = target(EVEN, 700.0, read(EVEN, 700.0, down_moves))
    assert (fell["target_strike"], fell["wrong_if_strike"]) == (698.0, 702.0)
    assert fell["target_priced_odds"] == pytest.approx(100.0 - plain, abs=PATHS_WITHIN)
    assert fell["target_odds"] == pytest.approx(
        100.0 - _two_levels(up, down, 0.005 * 1.15, -0.0004), abs=PATHS_WITHIN
    )
    still = target(EVEN, 700.0, read(EVEN, 700.0, _moves(EVEN, drift=0.0)))
    assert (still["target_strike"], still["target_odds"]) == (702.0, 50.0)
    pair = {699.0: 1.0, 700.0: 1.0}
    for unknown, why in (
        (target(AMPLIFIERS, None, read(AMPLIFIERS, None, MOVES)), NO_PRICE),
        (target(AMPLIFIERS, 700.0, read(AMPLIFIERS, 700.0, NO_MOVE)), NO_IMPLIED_MOVE),
        (target(WILD, 700.0, read(WILD, 700.0, MOVES)), AMPLIFIER_AT_PRICE),
        (target(pair, 700.0, read(pair, 700.0, _moves(pair))), NO_STRIKE_BESIDE),
    ):
        assert unknown["target_reason"] == why
        assert unknown["target_strike"] is None and unknown["target_said"] is None
        assert unknown["target_odds_text"] is None and unknown["wrong_if_strike_text"] is None
        assert unknown["target_priced_odds"] is None and unknown["target_priced_odds_text"] is None


def test_levels_that_stand_score_the_close_and_have_no_next_fifteen_minutes():
    """A closed market's levels: the odds by the close stand; there is no next 15 minutes."""
    row = _scores(EVEN, 700.0, _moves(EVEN, near_share=None))[702.0]
    live = _scores(EVEN, 700.0, _moves(EVEN))[702.0]
    assert row["touch_close"] == pytest.approx(64.10350275359018, abs=PATHS_WITHIN)
    assert (row["touch_close"], row["touch_baseline"]) == (
        live["touch_close"],
        live["touch_baseline"],
    )
    assert (row["touch_edge"], row["hold_if_touched"]) == (
        live["touch_edge"],
        live["hold_if_touched"],
    )
    assert (row["touch_near"], row["touch_near_text"], row["touch_near_baseline"]) == (None,) * 3
    # the 15-minute cell says why it has none; the by-close cells have a value and no reason
    assert (row["touch_near_reason"], row["touch_near_aged"]) == (NEAR_CLOSED, False)
    assert (row["touch_reason"], row["hold_if_touched_reason"]) == (None, None)


def _ahead(amplifiers: Mapping[float, float | None], spot: float | None, moves: Moves):
    """Return ahead of `spot` over `moves`, on their own Read."""
    return ahead(spot, moves, read(amplifiers, spot, moves))


def test_the_close_leans_with_the_drift_and_says_its_move_left_in_dollars():
    """The share of the model's paths that end above the price, against Φ(drift / move)."""
    # by hand: with the dealers neither damping nor amplifying (x1 at every strike) the drift
    # 0.0004 over the move left 0.005 is 0.08 standard deviations, and the standard normal is
    # under 0.08 with odds 0.5319, which the paths' share that end above the price meets within
    # their error; in dollars of a 700.00 price the drift is 0.28 and the move left 3.50
    even = dict.fromkeys(EVEN, 1.0)
    got = _ahead(even, 700.0, _moves(even))
    assert pytest.approx(53.188, abs=1e-3) == 100.0 * NormalDist().cdf(0.08)
    assert got["lean_up"] == pytest.approx(100.0 * NormalDist().cdf(0.08), abs=PATHS_WITHIN)
    assert got["lean_up"] is not None and got["lean_up"] > 50.0
    assert got["lean_down"] == pytest.approx(100.0 - got["lean_up"], abs=1e-9)
    assert (got["lean_up_text"], got["lean_down_text"], got["lean_reason"]) == (
        f"{got['lean_up']:.0f}",
        f"{got['lean_down']:.0f}",
        None,
    )
    assert got["drift_dollars"] == pytest.approx(0.28, abs=1e-12)
    # the drift is said in whole cents, as the agreed page says it (operator, message 282)
    assert (got["drift_dollars_text"], got["move_left_text"]) == ("+28¢", "3.50")
    assert got["move_left"] == pytest.approx(3.5, abs=1e-12)
    # no drift: the price leans neither way
    assert _ahead(even, 700.0, _moves(even, drift=0.0))["lean_up"] == 50.0
    # the drift not known is never a number: the lean is the run's without the dealers, here
    # the options' own, and says what it is without; the move left stands without the drift
    no_drift = _ahead(even, 700.0, _moves(even, drift=None, drift_reason=NO_CLOSE_AHEAD))
    assert (no_drift["lean_up"], no_drift["drift_dollars"]) == (no_drift["lean_priced_up"], None)
    assert (no_drift["lean_reason"], no_drift["move_left_text"]) == (None, "3.50")
    assert no_drift["lean_without_said"] == "without the dealers' positions"
    hover = no_drift["realized_ratio_hover"]
    assert hover is not None and f"({SMILE_ALONE}, " in hover
    said = no_drift["family_trust_said"]
    assert said is not None and f"dealer positions, not in this forecast: {NO_CLOSE_AHEAD}" in said
    assert _ahead(even, None, _moves(even))["lean_reason"] == NO_PRICE
    closed = Moves(
        None,
        None,
        NO_CLOSE_AHEAD,
        None,
        NO_CLOSE_AHEAD,
        ([], []),
        NO_CLOSE_AHEAD,
        (),
        None,
        NEAR_CLOSED,
    )
    shut = _ahead(even, 700.0, closed)
    assert (shut["lean_up"], shut["move_left"], shut["lean_reason"]) == (None, None, NO_CLOSE_AHEAD)
    # the session has time left and the volatility gives no move: the reason is the move's own
    still = _ahead(even, 700.0, NO_MOVE)
    assert (still["lean_up"], still["move_left"], still["lean_reason"]) == (
        None,
        None,
        NO_IMPLIED_MOVE,
    )


def test_a_small_positive_gamma_slows_and_a_missing_one_is_a_dash_with_why():
    """A gamma that damps a little reads Slows; one not known is "-" with why."""
    slows = obligation_cells(701.0, 700.4, (5e8, None), ABSORBED, NOTHING)
    assert slows["amplifier"] == 0.8
    assert slows["hold_read_text"] == "Slows"
    none = obligation_cells(701.0, 700.4, (None, None), ABSORBED, NOTHING)
    assert none["dealer_hedge_text"] is None
    assert none["dealer_hedge_reason"] == GAMMA_MISSING
    assert none["to_get_through_reason"] == GAMMA_MISSING
    assert none["traded_per_move_text"] == "$200.00M"


def test_the_delta_decay_to_the_close_is_the_charm_over_the_days_left_at_the_price():
    """1,000,000 delta-shares a day gained, a quarter day left, at 700: the dealers sell $175M."""
    # two later expiries at 701 add up; at 702 one of them is not priced: a dash, never a part
    # sum (a wrong number is worse than "-")
    charms = [{701.0: 6e5, 702.0: 1e6}, {701.0: 4e5, 702.0: None}]
    decay, why = delta_decay(charms, 700.0, 0.25)
    assert (decay, why) == ({701.0: -175e6, 702.0: None}, None)
    cells = obligation_cells(
        701.0, 700.0, (None, -4e6), ABSORBED, ByTheClose(decay, why, {}, NONE_SETTLES)
    )
    assert cells["decay_to_close"] == -175e6
    assert cells["decay_to_close_text"] == "Sell $175.00M"
    assert cells["expiry_unwind_text"] is None
    assert cells["expiry_unwind_reason"] == NONE_SETTLES
    assert cells["vanna_trade_text"] == "Sell $4.00M"


def test_a_same_day_expirys_unwind_is_each_contracts_delta_to_where_it_ends():
    """SPY's same-day chain, as Schwab sent each delta, open interest and multiplier."""
    contracts, spot = spy_0dte_book()
    got = expiry_unwind(contracts, spot, {})
    want: dict[float, float | None] = {float(c["strikePrice"]): 0.0 for c in SPY_0DTE.chain}
    for c in SPY_0DTE.chain:
        strike, call = float(c["strikePrice"]), c["putCall"] == "CALL"
        delta, oi, mult = c.get("delta"), c.get("openInterest"), c.get("multiplier")
        held = want[strike]
        if delta in (None, -999.0) or oi is None or mult is None or held is None:
            want[strike] = None
            continue
        ends = (1.0 if call else -1.0) if (spot > strike if call else spot < strike) else 0.0
        position = (1.0 if call else -1.0) * oi * mult
        want[strike] = held - position * (ends - delta) * spot
    assert got == pytest.approx(want)
    known = [v for v in got.values() if v is not None]
    assert len(known) == len(got) == 20  # every strike of the capture is priced
    strike = min(got, key=lambda k: abs(k - spot))
    # beside it, a later expiry's decay at the same strike: both are owed by the close
    # (operator, message 187: the approved design's two by-the-close columns are both filled)
    decay, why = delta_decay([{strike: 5.0}], spot, 0.1)
    close = ByTheClose(decay, why, *unwind_settling([contracts], spot, {}))
    cells = obligation_cells(strike, spot, (None, None), ABSORBED, close)
    assert cells["expiry_unwind"] == got[strike]
    assert cells["expiry_unwind_text"] == side_text(got[strike])
    assert cells["decay_to_close"] == pytest.approx(-5.0 * 0.1 * spot)
    assert cells["decay_to_close_reason"] is None
    # no decay and its reason, as with no close ahead held; two expiries settling add up
    twice = unwind_settling([contracts, contracts], spot, {})
    gone = ByTheClose({}, NO_CLOSE_AHEAD, *twice)
    late = obligation_cells(strike, spot, (None, None), ABSORBED, gone)
    assert (late["decay_to_close"], late["decay_to_close_reason"]) == (None, NO_CLOSE_AHEAD)
    assert delta_decay([{strike: 5.0}], None, 0.1) == ({}, NO_PRICE)
    assert [late["expiry_unwind"]] == pytest.approx([v + v for v in [got[strike]] if v is not None])
    # no expiry settles by the next close, or no live price: no strike, and the reason says which
    assert unwind_settling([], spot, {}) == ({}, NONE_SETTLES)
    assert unwind_settling([contracts], None, {}) == ({}, NO_PRICE)


#: SPY_0DTE's time left to its close, 12:32:07 to 16:00 ET, in calendar days
SPY_0DTE_DAYS = (3.0 * 3600.0 + 27.0 * 60.0 + 53.0) / 86_400.0


def test_a_same_day_expirys_unwind_trades_as_each_contracts_delta_runs_to_its_end():
    """SPY's same-day chain: when its unwind trades, the price standing still, by hand.

    By a time, a contract has traded its dollars (contract_unwind) times the share of its way
    its delta has run: the Black-Scholes-Merton delta (bsm_gamma_delta, on Schwab's
    volatility, interest rate and dividend yield as sent) with the time then left, less the
    one with the time left now, over the way from that one to where it ends. Nothing at the
    start, all of it at the close: the strikes' unwind summed. The call nearest the price
    trades late, less than half its dollars by half the time. INDUCED: a contract with no
    volatility trades evenly, and one with no delta adds nothing. With no price, no close
    ahead or nothing settling, nothing is traded.
    """
    contracts, spot = spy_0dte_book()
    times, traded = unwind_by_time([contracts], spot, {}, SPY_0DTE_DAYS)
    assert times == SCHEDULE_TIMES
    assert (times[0], times[-1], traded[0]) == (0.0, 1.0, 0.0)
    by_strike = expiry_unwind(contracts, spot, {})
    assert traded[-1] == pytest.approx(sum(v for v in by_strike.values() if v is not None))

    def ran(c: OptionContract, at: float) -> float:
        """Return the share of its way `c`'s delta has run by the time `at`."""
        one = contract_unwind(c, spot, {})
        assert one is not None and c.strikePrice is not None and c.VOLATILITY is not None
        assert c.interestRate is not None and c.dividendYield is not None
        sign = 1 if c.putCall == "CALL" else -1
        terms = (c.VOLATILITY / 100.0, sign, c.interestRate / 100.0, c.dividendYield / 100.0)
        left = (1.0 - at) * SPY_0DTE_DAYS / 365.0
        now = bsm_gamma_delta(spot, c.strikePrice, SPY_0DTE_DAYS / 365.0, *terms)[1]
        then = bsm_gamma_delta(spot, c.strikePrice, left, *terms)[1]
        return (then - now) / (one[1] - now)

    for i in (1, 6, 11):
        want = 0.0
        for c in contracts:
            one = contract_unwind(c, spot, {})
            assert one is not None
            want += one[0] * ran(c, times[i])
        assert traded[i] == pytest.approx(want, rel=1e-9)
    nearest = min(
        (c for c in contracts if c.putCall == "CALL"), key=lambda c: abs(strike_of(c) - spot)
    )
    alone = unwind_by_time([[nearest]], spot, {}, SPY_0DTE_DAYS)[1]
    assert float(np.interp(0.5, times, alone)) / alone[-1] < 0.5
    blind = unwind_by_time([[replace(nearest, VOLATILITY=None)]], spot, {}, SPY_0DTE_DAYS)[1]
    assert blind == pytest.approx([alone[-1] * at for at in times])
    less = [replace(nearest, DELTA=None), *(c for c in contracts if c is not nearest)]
    assert unwind_by_time([less], spot, {}, SPY_0DTE_DAYS)[1][-1] == pytest.approx(
        traded[-1] - alone[-1]
    )
    for nothing in (
        unwind_by_time([], spot, {}, SPY_0DTE_DAYS),
        unwind_by_time([contracts], None, {}, SPY_0DTE_DAYS),
        unwind_by_time([contracts], spot, {}, None),
    ):
        assert nothing == NOTHING_TIMED


def test_the_unwinds_share_of_the_hedging_is_its_dollars_over_all_the_hedgings():
    """SPY's same-day unwind beside a later expiry's decay (INDUCED: 5 delta-shares a day).

    By each time the unwind has traded its dollars over everything the dealers' hedging
    must trade by the close (push_parts), so at the close its share is 1 less the decay's.
    With nothing settling the unwind's share is 0 at every time, and a hedging that nets
    to nothing has no schedule.
    """
    contracts, spot = spy_0dte_book()
    strike = min(expiry_unwind(contracts, spot, {}), key=lambda k: abs(k - spot))
    decay, why = delta_decay([{strike: 5.0}], spot, 0.1)
    timed = unwind_by_time([contracts], spot, {}, SPY_0DTE_DAYS)
    close = ByTheClose(decay, why, *unwind_settling([contracts], spot, {}), timed)
    whole = push_parts(close, (None, None))[0]
    times, shares = unwind_share_by_time(close)
    assert times == timed[0]
    assert shares == pytest.approx([dollars / whole for dollars in timed[1]])
    assert shares[-1] == pytest.approx(1.0 - (-5.0 * 0.1 * spot) / whole)
    only_decay = ByTheClose(decay, why, {}, NONE_SETTLES)
    assert unwind_share_by_time(only_decay) == ((0.0, 1.0), [0.0, 0.0])
    against = ByTheClose({strike: -timed[1][-1]}, None, {strike: timed[1][-1]}, None, timed)
    assert unwind_share_by_time(against) == NOTHING_TIMED


def test_a_contract_within_rounding_of_its_end_trades_evenly():
    """INDUCED on SPY's same-day chain: a call whose formula delta is its end to the last digit.

    The 783 call at a volatility of 5% and no dividend, the price at 776.61: the
    Black-Scholes-Merton delta is 1.1e-16, a float's rounding from the 0 it ends at, while
    Schwab's DELTA (INDUCED: 0.97) leaves dollars to unwind. The share of a way that small
    is a ratio of two roundings and no measure, so the contract is at its end and trades
    evenly over the time, as one no delta prices does.
    """
    contracts, spot = spy_0dte_book()
    call = next(c for c in contracts if c.putCall == "CALL" and c.strikePrice == 783.0)
    near = replace(call, VOLATILITY=5.0, dividendYield=0.0, DELTA=0.97)
    one = contract_unwind(near, spot, {})
    assert one is not None and one[0] != 0 and near.interestRate is not None
    terms = (0.05, 1, near.interestRate / 100.0, 0.0)
    now = bsm_gamma_delta(spot, 783.0, SPY_0DTE_DAYS / 365.0, *terms)[1]
    assert 0.0 < abs(one[1] - now) < AT_ITS_END
    times, traded = unwind_by_time([[near]], spot, {}, SPY_0DTE_DAYS)
    assert traded == pytest.approx([one[0] * at for at in times])


def test_an_unwind_and_a_decay_that_nearly_cancel_move_the_price_at_the_rate_of_all_that_trades():
    """INDUCED: an unwind of +$1,209M against a decay of -$1,200M, a net of $9M by the close.

    The decay trades evenly and the unwind on its own times (a third by half the time, two
    thirds by nine tenths), so the two are not one order of their $9M: the $2,400M that trade
    against each other (hedging_offset) are in the order's size, and every dollar moves the
    price at the rate of the $2,409M that trade (drift_parts; docs/SOURCES.md zarinelli-2015).
    The price pushed by each time is that rate on the dollars traded by then, and never more
    than the law says of all of it. Priced at the rate of the net alone, the price pushed at
    nine tenths of the time was 30 times the drift by the close. On one side, or with nothing
    settling, nothing trades against anything.
    """
    unwind, decay = 1.209e9, -1.2e9
    spot, day_move, volume = 757.0, 0.0142, 60e6
    by = ((0.0, 0.5, 0.9, 1.0), (0.0, 0.33 * unwind, 0.67 * unwind, unwind))
    close = ByTheClose({700.0: decay}, None, {757.0: unwind}, None, by)
    assert hedging_offset(close) == pytest.approx(2.4e9)
    assert hedging_offset(ByTheClose({700.0: 8.0e8}, None, {757.0: unwind}, None, by)) == 0.0
    assert hedging_offset(ByTheClose({700.0: decay}, None, {}, NONE_SETTLES)) == 0.0
    whole = drift_parts((2.409e9, 0.0), spot, day_move, volume)
    parts = drift_parts((unwind + decay, 0.0), spot, day_move, volume, hedging_offset(close))
    assert whole is not None and parts is not None
    rate, drift = whole[0] / 2.409e9, parts[0]
    assert drift == pytest.approx(rate * 9.0e6, rel=1e-12)
    moves = replace(
        _moves(EVEN, drift=drift),
        drift_hedging=drift,
        drift_funds=0.0,
        drift_late=0.0,
        unwind_share_by_time=unwind_share_by_time(close),
    )
    even, (times, timed) = obligations._hedging(moves, drift)
    pushed = [even * at + made for at, made in zip(times, timed, strict=True)]
    traded = [decay * at + dollars for at, dollars in zip(*by, strict=True)]
    assert pushed == pytest.approx([rate * dollars for dollars in traded], rel=1e-9)
    assert max(abs(push) for push in pushed) < whole[0]
    assert pushed[-1] == pytest.approx(drift, rel=1e-9)


def test_the_dealers_unwind_moves_the_price_when_it_trades():
    """INDUCED: a hedging drift that is all a settling expiry's unwind, 300 minutes ahead.

    Traded in the last tenth of the time (nothing by 0.9 of it, all of it by the close), it
    moves no step before: at the near window's end, the first eighth, the model's paths are
    the paths of no drift, to the last digit, and at the close they end where the same drift
    spread evenly ends them. The run without the leveraged funds reads the same times. Half
    of the hedging an unwind that trades evenly is the even drift itself. The words beside
    the push name the unwind only while some of the hedging is timed by it.
    """
    drift = 0.0008
    even_moves = replace(
        _moves(EVEN, drift=drift), drift_hedging=drift, drift_funds=0.0, drift_late=0.0
    )
    last_tenth = ((0.0, 0.9, 1.0), (0.0, 0.0, 1.0))
    late = read(EVEN, 700.0, replace(even_moves, unwind_share_by_time=last_tenth))
    even = read(EVEN, 700.0, even_moves)
    still = read(EVEN, 700.0, _moves(EVEN, drift=0.0)).model_paths
    assert late.model_paths is not None and even.model_paths is not None and still is not None
    assert late.model_paths.path_ends == pytest.approx(even.model_paths.path_ends, abs=1e-12)
    assert late.model_paths.near_ends is not None and still.near_ends is not None
    assert np.array_equal(late.model_paths.near_ends, still.near_ends)
    no_funds = late.without_paths[LEVERAGED_FUNDS]
    assert no_funds.near_ends is not None
    assert np.array_equal(no_funds.near_ends, still.near_ends)
    half = replace(even_moves, unwind_share_by_time=((0.0, 1.0), (0.0, 0.5)))
    halved = read(EVEN, 700.0, half).model_paths
    assert halved is not None
    assert halved.path_highs == pytest.approx(even.model_paths.path_highs, abs=1e-12)
    timed = replace(even_moves, unwind_share_by_time=last_tenth)
    funds_said = (
        ", the leveraged funds' trade evenly over the session's last 30 minutes; how much "
        "has already traded is not known."
    )
    assert ahead(700.0, timed, late)["drift_when_said"] == (
        "When it trades in the model (est.): the dealers' unwind of the expiries that settle "
        "at the close as each contract's delta runs to its end, the rest of their hedging "
        f"evenly over the time left{funds_said}"
    )
    assert ahead(700.0, even_moves, even)["drift_when_said"] == (
        f"When it trades in the model (est.): the dealers' hedging evenly over the time left"
        f"{funds_said}"
    )


def test_a_strike_with_a_delta_not_sent_has_no_unwind_and_says_why():
    """INDUCED: one contract's DELTA taken away (Schwab's -999 reads as not sent)."""
    contracts, spot = spy_0dte_book()
    strike = min(expiry_unwind(contracts, spot, {}), key=lambda k: abs(k - spot))
    cut = [
        type(c)(**{**c.__dict__, "DELTA": None}) if c.strikePrice == strike else c
        for c in contracts
    ]
    got = expiry_unwind(cut, spot, {})
    assert got[strike] is None
    close = ByTheClose({}, NO_CLOSE_AHEAD, *unwind_settling([cut], spot, {}))
    cells = obligation_cells(strike, spot, (None, None), ABSORBED, close)
    assert cells["expiry_unwind_text"] is None
    assert cells["expiry_unwind_reason"] == DELTA_MISSING


def test_the_headline_is_every_strikes_trade_by_the_close_and_its_score():
    """SPY's same-day chain: the net is the sum of the strikes' unwinds, the score its share."""
    contracts, spot = spy_0dte_book()
    unwind = expiry_unwind(contracts, spot, {})
    # a later expiry decays at a strike today's expiry does not list: it is in the net too
    decay, why = delta_decay([{1.0: -2e6}], spot, 0.1)
    close = ByTheClose(decay, why, unwind, None)
    cells = {k: obligation_cells(k, spot, (None, 1e6), ABSORBED, close) for k in unwind}
    got = summary(cells, spot, close, 4e9, NO_FLOW, NOT_SENT)
    due = [v for v in (*unwind.values(), *decay.values()) if v is not None]
    net, gross = sum(due), sum(abs(v) for v in due)
    assert got["by_close_share"] == pytest.approx(100 * abs(net) / 4e9)
    assert f"That is {100 * abs(net) / 4e9:.0f}% of what" in str(got["by_close_share_text"])
    assert summary(cells, spot, close, None, NO_FLOW, NOT_SENT)["by_close_share_text"] is None
    # no option trade held with a side: the flow is a dash with why, and the score is the
    # by-the-close part alone, said
    assert (got["option_flow"], got["option_flow_text"]) == (None, None)
    assert got["option_flow_reason"] == NO_SIDED_TRADE
    assert got["pressure_parts_text"] == (
        f"by the close {100 * net / gross:+.0f} · 1 of 2 parts known, equal weight"
    )
    # the dealers sold $300M of stock against the day's option trades, of $400M each way: the
    # flow's part is -75, and the score the two parts' mean (operator, message 191)
    flow = OptionFlow(-300e6, 400e6, 2_000.0, 7_000.0, 10_000.0)
    both = summary(cells, spot, close, 4e9, flow, NOT_SENT)
    assert both["option_flow"] == -300e6
    assert both["option_flow_text"] == (
        "Dealers sold $300.00M of stock against the session's option trades (est.)"
    )
    # both shares are said: the side a trade showed, and the side estimated from the quote
    # (operator 2026-12-26)
    assert both["option_flow_known_text"] == (
        "side measured for 20%, estimated for 70% of the session's 10,000 contracts"
    )
    assert both["pressure_score"] == pytest.approx((100 * net / gross - 75.0) / 2)
    assert both["pressure_parts_text"] == (
        f"by the close {100 * net / gross:+.0f} · option flow this session -75 · "
        "2 of 2 parts known, equal weight"
    )
    # INDUCED: a contract that traded has no multiplier: the flow is not known, and says why
    blind = summary(
        cells, spot, close, 4e9, OptionFlow(None, 0.0, 9_000.0, 0.0, 10_000.0), NOT_SENT
    )
    assert (blind["option_flow"], blind["option_flow_reason"]) == (None, NO_MULTIPLIER)
    assert blind["pressure_score"] == got["pressure_score"]
    assert got["by_close"] == pytest.approx(net)
    # the funds are not sent here (NOT_SENT): the headline says the net leaves them out
    assert got["by_close_text"] == (
        f"Must {'buy' if net > 0 else 'sell'} {dollars_text(abs(net))} net by the close"
        ", left out: the leveraged funds (not known)"
    )
    assert got["pressure_score"] == pytest.approx(100 * net / gross)
    assert abs(100 * net / gross) <= 100
    by_name = {line["owed_by"]: line for line in got["lines"]}
    unwound = sum(v for v in unwind.values() if v is not None)
    assert by_name["Dealers, unwinding hedges on the settling expiry"]["owed"] == pytest.approx(
        unwound
    )
    assert by_name["Net by the close"]["owed_text"] == side_text(net)
    decayed = by_name["Dealers, as later expiries' deltas decay (charm)"]
    assert decayed["owed"] == pytest.approx(2e6 * 0.1 * spot)
    # Schwab has not sent the leveraged funds yet: a dash with why, never a number
    funds = by_name["Leveraged funds, rebalancing (est.)"]
    assert (funds["owed"], funds["owed_text"]) == (None, None)
    assert funds["owed_reason"] == FUNDS_NOT_SENT
    assert by_name["If implied volatility falls 1 point (vanna)"]["owed"] == 1e6 * len(cells)
    assert got["ledger_peak"] == max(abs(net), abs(unwound), 1e6 * len(cells))


def _funds_sent() -> dict[str, Any]:
    """Schwab's /quotes answers for the listed funds: 2026-12-11's, 12-25's and 12-27's added."""
    return (
        fixture_json("real_leveraged_fund_quotes_2026_12_11.json")
        | fixture_json("real_leveraged_fund_quotes_added_2026_12_25.json")
        | fixture_json("real_leveraged_fund_quotes_added_2026_12_27.json")
    )


def test_the_leveraged_funds_trade_by_the_close_is_schwabs_fields_at_the_days_change():
    """Schwab's /quotes answer for the funds, 2026-12-11: each fund's trade, summed, in the net.

    The six funds listed on 2026-12-25 are Schwab's answer of that day.
    """
    sent = _funds_sent()
    whole, lacking = funds_sent(sent)
    assert lacking == {}
    by_symbol = {f.symbol: f for f in whole}
    assert sorted(by_symbol) == fund_symbols()  # every listed fund, each with its three fields
    # the funds listed 2026-12-25, as Schwab sent them: the issuer's multiple in percent
    assert by_symbol["SPYU"] == Fund("SPYU", 400.0, 16_000_000, 26.18)
    assert by_symbol["URTY"] == Fund("URTY", 300.0, 4_150_000, 57.01)
    assert [by_symbol[s].fundLeverageFactor for s in ("SPUU", "SPDN", "SRTY", "RWM")] == [
        200.0,
        -100.0,
        -300.0,
        -100.0,
    ]
    assert set(FUNDS["IWM"]) >= {"URTY", "SRTY", "RWM"}
    assert FUNDS["SPY"] == FUNDS["$SPX"] and set(FUNDS["SPY"]) >= {"SPUU", "SPDN", "SPYU"}
    # AMZN's three, as Schwab sent them 2026-12-27
    assert by_symbol["AMZU"] == Fund("AMZU", 200.0, 7_625_001, 38.7)
    assert by_symbol["AMZD"] == Fund("AMZD", -100.0, 1_550_001, 7.8181)
    assert by_symbol["AMZZ"] == Fund("AMZZ", 200.0, 1_070_000, 36.7364)
    held = [by_symbol[s] for s in FUNDS["QQQ"]]
    # TQQQ as sent: 300 percent, 604,050,000 shares, closed 44.38
    tqqq = sent["TQQQ"]
    assert held[0] == Fund("TQQQ", 300.0, 604_050_000, 44.38)
    assert tqqq["fundamental"]["fundLeverageFactor"] == held[0].fundLeverageFactor
    # the morning check of TQQQ's trade on a day its index rose 1% (INDUCED mornings)
    marks = fund_marks([held[0]])
    assert marks == [
        {
            "symbol": "TQQQ",
            "fundLeverageFactor": 300.0,
            "sharesOutstanding": 604_050_000,
            "closePrice": 44.38,
        }
    ]
    began = 604_050_000 * 44.38
    # no money in or out: the same shares at a close 3% up, and the rule is borne out whole
    same = fund_check(marks, 1.0, [Fund("TQQQ", 300.0, 604_050_000, 44.38 * 1.03)])
    assert same is not None
    assert same["calculated_trade"] == pytest.approx(began * 6 * 0.01)
    assert same["actual_trade"] == pytest.approx(same["calculated_trade"])
    # 1% of its shares redeemed that day: three times that money less to buy
    out = fund_check(marks, 1.0, [Fund("TQQQ", 300.0, 604_050_000 * 0.99, 44.38 * 1.03)])
    assert out is not None
    assert out["actual_trade"] == pytest.approx(out["calculated_trade"] - 3 * 0.01 * began * 1.03)
    # a marked fund Schwab did not send the next morning: a part sum checks nothing
    assert fund_check(marks, 1.0, [by_symbol["SQQQ"]]) is None
    # the trust: whole with no morning; the mornings' slope beside the prior's twenty
    assert fund_gain([], 20) == FundTrust(1.0, 0)
    assert fund_gain([same], 20) == FundTrust(1.0, 1)
    half: FundCheck = {"calculated_trade": 100.0, "actual_trade": 50.0}
    halved = fund_gain([half] * 20, 20)
    assert (halved.gain, halved.mornings) == (pytest.approx(0.75), 20)
    # never past whole, never turned over; a morning the rule said $0 checks nothing
    over: FundCheck = {"calculated_trade": 100.0, "actual_trade": 300.0}
    against: FundCheck = {"calculated_trade": 100.0, "actual_trade": -300.0}
    none: FundCheck = {"calculated_trade": 0.0, "actual_trade": 40.0}
    assert fund_gain([over] * 20, 20).gain == 1.0
    assert fund_gain([against] * 20, 20).gain == pytest.approx(0.5)
    assert fund_gain([none], 20) == FundTrust(1.0, 0)
    # the trade counted at its trust; one not known stays not known, never a number
    assert trusted_trade((1_000.0, None), FundTrust(0.75, 20)) == (750.0, None)
    assert trusted_trade((None, COVERAGE_UNKNOWN), FundTrust(0.75, 20)) == (None, COVERAGE_UNKNOWN)
    assert funds_trust_words(FundTrust(0.75, 20), 20) == (
        "counted at 75% of the trade worked out from Schwab's fields as sent for the funds "
        "listed here (the published rule counted as 20 mornings, with 20 of our own mornings "
        "checked against the funds' shares and close the next morning; money moving in and "
        "out of the funds is published to cut the trade by up to 74% on large-move days), or "
        "$0 while they are at rest (no regular trade yet today, or the session over); a fund "
        "not in the list is not counted."
    )
    # an inverse fund buys on an up day too: -3 squared less -3 is 12
    sqqq = by_symbol["SQQQ"]
    assets = sqqq.sharesOutstanding * sqqq.closePrice
    assert rebalance(["SQQQ"], [sqqq], 1.0, True, 0.1) == (pytest.approx(assets * 12 * 0.01), None)
    # worked from Schwab's fields: shares x close x (leverage squared less leverage) x the move
    owed = sum(
        sent[s]["fundamental"]["sharesOutstanding"]
        * sent[s]["quote"]["closePrice"]
        * ((lev := sent[s]["fundamental"]["fundLeverageFactor"] / 100) ** 2 - lev)
        * -0.0125
        for s in FUNDS["QQQ"]
    )
    listed = FUNDS["QQQ"]
    got, why = rebalance(listed, held, -1.25, True, 0.1)
    assert (got, why) == (pytest.approx(owed), None)
    assert owed < 0  # a down day: every fund sells
    # each way there is none, said: none sent, one of them not sent (never a part sum), no
    # change sent, the session over
    assert rebalance(listed, [], -1.25, True, 0.1) == (None, funds_not_sent(listed))
    # the fund not sent is named, beside what the funds sent alone work out to: said,
    # counted nowhere (operator 2026-12-27: name what is missing and show the known subtotal)
    rest = sum(
        f.sharesOutstanding
        * f.closePrice
        * ((lev := f.fundLeverageFactor / 100) ** 2 - lev)
        * -0.0125
        for f in held[1:]
    )
    missing = (
        f"Schwab has not sent today the shares, leverage or close of {held[0].symbol} (the "
        f"funds it has sent, {', '.join(sorted(f.symbol for f in held[1:]))}, alone work out "
        f"to {signed_dollars_text(rest)}: not counted)"
    )
    assert rebalance(listed, held[1:], -1.25, True, 0.1) == (None, missing)
    # INDUCED: Schwab answered for a fund with no number for its shares: the field is named
    named = rebalance(listed, held[1:], None, True, 0.1, {held[0].symbol: ("sharesOutstanding",)})
    assert named == (None, f"Schwab has not sent today the sharesOutstanding of {held[0].symbol}")
    # a ticker whose funds have not been checked: not known, never $0, once the day has traded
    assert rebalance(None, [], -1.25, True, 0.1) == (None, COVERAGE_UNKNOWN)
    assert rebalance(None, [], -1.25, False, 0.1) == (None, NOT_TRADED_TODAY)
    assert rebalance(listed, held, None, True, 0.1) == (None, NO_CHANGE)
    # the change of a day the regular session has not traded yet is the last session's
    assert rebalance(listed, held, -1.25, False, 0.1) == (None, NOT_TRADED_TODAY)
    assert rebalance(listed, held, -1.25, True, None) == (None, FUNDS_SESSION_OVER)
    # a day not yet traded, or over, owes nothing whatever Schwab has sent of the funds: that
    # reason is the one said, never "not sent" (which would read as a trade not known)
    assert rebalance(listed, [], None, False, 0.1) == (None, NOT_TRADED_TODAY)
    assert rebalance(listed, [], None, True, None) == (None, FUNDS_SESSION_OVER)
    assert rebalance(listed, held, 0.0, True, 0.1) == (0.0, None)
    # INDUCED: a fund Schwab sent no shares for, and one it left out, are no fund
    cut = {**tqqq, "fundamental": {**tqqq["fundamental"], "sharesOutstanding": None}}
    less = {s: e for s, e in sent.items() if s != "SQQQ"}
    kept, lacks = funds_sent({**sent, "TQQQ": cut})
    assert "TQQQ" not in {f.symbol for f in kept}
    assert lacks == {"TQQQ": ("sharesOutstanding",)}  # the field Schwab sent no number for
    assert "SQQQ" not in {f.symbol for f in funds_sent(less)[0]}
    assert funds_sent(less) == ([f for f in whole if f.symbol != "SQQQ"], {})
    # in the headline: the funds' line, and the net over the dealers and the funds
    line = summary({}, 640.0, NOTHING, None, NO_FLOW, (got, why))
    by_name = {row["owed_by"]: row for row in line["lines"]}
    assert by_name["Leveraged funds, rebalancing (est.)"]["owed_text"] == side_text(owed)
    assert line["by_close"] == pytest.approx(owed)
    assert by_name["Net by the close"]["owed_text"] == side_text(owed)


def test_the_nearest_stall_and_run_are_read_from_each_side_of_the_price():
    """A stall above the price and a run below it, each named; a side with none is left out."""
    cells = {
        701.0: obligation_cells(701.0, 700.4, (2e9, None), ABSORBED, NOTHING),
        700.0: obligation_cells(700.0, 700.4, (-2e9, None), ABSORBED, NOTHING),
    }
    got = summary(cells, 700.4, NOTHING, None, NO_FLOW, NOT_SENT)
    assert (got["stalls_text"], got["runs_text"]) == ("above 701", "below 700")
    # nothing is owed by the close: no net, no score, each said as not known
    assert (got["by_close"], got["by_close_text"], got["pressure_score_text"]) == (None, None, None)
    assert got["by_close_reason"] == NOTHING_BY_CLOSE
    # no live price: no side
    assert summary(cells, None, NOTHING, None, NO_FLOW, NOT_SENT)["stalls_text"] is None


def test_the_road_says_how_far_the_price_runs_each_way_and_how_far_the_close_carries_it():
    """Hand numbers (INDUCED): the reads each way from the price, then the push by the close.

    The market trades $200M per 0.1% at every strike. With -$1B of gamma per 1% a strike takes
    $100M and reads Runs; with +$500M it takes $250M and Slows; with +$2B it Stalls. From 700.40
    the price runs up to 701 and down to 699. 701 is 0.6 away, 0.857 of a 0.1% move: $85.67M
    carries the price through it, so $30M due by the close does not and $100M does, but not
    through 702 ($442.63M).
    """
    strikes = [698.0, 699.0, 700.0, 701.0, 702.0, 703.0]
    gamma = dict(zip(strikes, (5e8, -1e9, -1e9, -1e9, 5e8, 2e9), strict=True))
    absorbed = Absorption(dict.fromkeys(strikes, 200e6))
    cells = {k: obligation_cells(k, 700.4, (gamma[k], None), absorbed, NOTHING) for k in strikes}
    assert story(cells, strikes, 700.4, 30e6) == (
        "Runs up to 701.00, walls from 702.00. Runs down to 699.00, walls from 698.00. "
        "Buying builds into the close."
    )
    assert story(cells, [699.0, 700.0, 701.0], 700.4, -1.0) == (
        "Runs all the way up. Runs all the way down. Selling builds into the close."
    )
    assert story(cells, [702.0, 703.0], 700.4, None) == "Walls from 702.00 up."
    assert story(cells, strikes, None, 30e6) is None
    short = summary(
        cells, 700.4, ByTheClose({701.0: 30e6}, None, {}, NONE_SETTLES), None, NO_FLOW, NOT_SENT
    )
    assert (short["reach_text"], short["reach_reason"]) == (
        "$30.00M due by the close does not carry the price to 701.00, which takes $85.67M (est.)",
        None,
    )
    far = summary(
        cells, 700.4, ByTheClose({701.0: 100e6}, None, {}, NONE_SETTLES), None, NO_FLOW, NOT_SENT
    )
    assert far["reach_text"] == "$100.00M due by the close carries the price through 701.00 (est.)"
    sold = summary(
        cells, 700.4, ByTheClose({701.0: -150e6}, None, {}, NONE_SETTLES), None, NO_FLOW, NOT_SENT
    )
    # down: 700 is 0.4 away ($57.11M), 699 another 1.0 ($142.78M more): through 700, not 699
    assert sold["reach_text"] == "$150.00M due by the close carries the price through 700.00 (est.)"
    none = summary(cells, 700.4, NOTHING, None, NO_FLOW, NOT_SENT)
    assert (none["reach_text"], none["reach_reason"]) == (None, NOTHING_BY_CLOSE)


def test_the_normal_closing_dollars_are_the_last_half_hour_of_each_closed_session():
    """Schwab's SPY bars: each closed session's last 30 regular minutes, their median."""
    got = closing_dollars(_candles(), sessions(), NOON)
    by_day: dict[str, float] = {}
    for c in _sent():
        at = datetime.fromtimestamp(c["datetime"] / 1000, ET)
        day = sessions().get(et_date(at).isoformat())
        if day is None or not day.regular_hours or day.regular_hours[-1][1] > NOON:
            continue
        left = (day.regular_hours[-1][1] - at).total_seconds()
        if 0 < left <= 30 * 60:
            by_day[et_date(at).isoformat()] = (
                by_day.get(et_date(at).isoformat(), 0.0) + c["volume"] * c["close"]
            )
    assert len(by_day) >= 2
    assert got == pytest.approx(statistics.median(by_day.values()))
    # on these sessions the mean is another number: the heavy closes pull it
    assert got != pytest.approx(sum(by_day.values()) / len(by_day))
    assert closing_dollars([], sessions(), NOON) is None


def test_the_funds_are_asked_once_a_day_recorded_as_sent_and_held_by_the_console(tmp_path):
    """The sweep's one /quotes request for the funds: recorded whole, each fund kept as sent."""
    body = json.dumps(_funds_sent()).encode()
    published: list[tuple[str, Any]] = []
    schwab = LocalSchwab()
    schwab.quotes_body = body
    sweep = ChainSweep(
        tmp_path / "ed_console.db",
        [],
        lambda topic, msg: published.append((topic, msg)),
        clock=lambda: datetime(2026, 12, 11, 10, 0, tzinfo=ET).timestamp(),
        failures=CaptureWriter(tmp_path / "ed_console.db"),
        streamed=lambda _symbol: None,
    )
    try:
        client = schwab.client(tmp_path, 100)
        sweep.fetch_funds(lambda: client, threading.Event())
        sweep.fetch_funds(lambda: client, threading.Event())  # the same ET date: not asked again
    finally:
        schwab.close()
    asked = schwab.asked("/marketdata/v1/quotes")
    assert [q["symbols"] for q in asked] == [",".join(fund_symbols())]
    assert asked[0]["fields"] == "quote,fundamental"
    assert [topic for topic, _msg in published] == ["quotesanswer", "fundquotes"]
    assert published[0][1]["quotes"].encode() == body  # the record: Schwab's answer as sent
    forwarded = [(topic, msg) for topic, msg in published if is_forwarded(topic, msg)]
    assert [topic for topic, _msg in forwarded] == ["fundquotes"]
    try:
        for topic, msg in forwarded:
            ofs._ingest_pushed(topic, msg)  # the bus message, as the console's _bus_loop hands it
        held = funds_held(FUNDS["SPY"], date(2026, 12, 11))
        # the next day they are yesterday's shares and close: none is held for it
        stale = funds_held(FUNDS["SPY"], date(2026, 12, 12))
    finally:
        ofls._FUNDS.clear()  # the funds this test held are not left for the next
        ofls._FUNDS_DAY.clear()
    assert stale == []
    sent = json.loads(body)
    assert [f.symbol for f in held] == list(FUNDS["SPY"])
    upro = sent["UPRO"]
    assert held[0] == Fund("UPRO", 300.0, 38_600_000, upro["quote"]["closePrice"])
    assert held[0].sharesOutstanding == upro["fundamental"]["sharesOutstanding"]


def test_a_session_is_the_bars_of_one_et_date_across_the_change_of_clocks():
    """INDUCED: two bars an hour, around the clock, from 2026-10-30 to 2026-11-03 ET.

    The clocks changed on 2026-11-01. What the market traded per move is each ET date's dollars
    over that date's own range: the same as reading every bar's date on its own (et_date), which
    the calculator reads once an hour of bars.
    """
    first = datetime(2026, 10, 30, tzinfo=ET).timestamp()
    bars = [
        Candle(first + 1800 * n, 600.0, 601.0 + n % 7, 599.0 - n % 5, 600.0 + n % 3, 1000.0 + n)
        for n in range(5 * 48 + 2)  # the day of 25 hours among them
    ]
    days: dict[date, list[Candle]] = {}
    for bar in bars:
        days.setdefault(et_date(bar.bar_start_ts), []).append(bar)
    assert len(days) == 5
    dollars = sum(b.VOLUME * b.CLOSE_PRICE for b in bars if b.VOLUME is not None)
    moves = sum(
        100.0
        * (max(b.HIGH_PRICE for b in held) - min(b.LOW_PRICE for b in held))
        / held[-1].CLOSE_PRICE
        / MOVE_PCT
        for held in days.values()
    )
    assert absorption(bars, [600.0]).per_move == {600.0: pytest.approx(dollars / moves, rel=1e-12)}


def test_the_expected_moves_bounds_its_next_15_minutes_and_the_leans_words():
    """The move left on each side of the price, and its share for the next 15 minutes."""
    # by hand: 0.5% of a 700.00 price is 3.50 a side: 696.50 and 703.50; the next 15 minutes
    # are an eighth of the time left, and a move grows with the root of time: 3.50 x √0.125 =
    # 1.2374
    even = dict.fromkeys(EVEN, 1.0)
    got = _ahead(even, 700.0, _moves(even))
    assert (got["move_low"], got["move_high"]) == pytest.approx((696.5, 703.5), abs=1e-9)
    assert (got["move_low_text"], got["move_high_text"]) == ("696.50", "703.50")
    assert got["move_near"] == pytest.approx(3.5 * math.sqrt(0.125), abs=1e-12)
    assert got["move_near_text"] == "1.24"
    # the lean's heavier side leads the header's card, with its odds, whole
    assert got["lean_up"] is not None and got["lean_up"] > 50.0
    assert (got["lean_way"], got["lean_said"]) == (1, f"▲ Up {got['lean_up']:.0f}%")
    down = _ahead(even, 700.0, _moves(even, drift=-0.0004))
    assert (down["lean_way"], down["lean_said"]) == (-1, f"▼ Down {down['lean_down']:.0f}%")
    flat = _ahead(even, 700.0, _moves(even, drift=0.0))
    assert (flat["lean_way"], flat["lean_said"]) == (0, LEAN_BALANCED)
    # under the model's odds the card says the options' own, the smile alone: no push moves
    # them, so with the push up they stay at the flat run's, said the same way as a lean
    priced = got["lean_priced_up"]
    assert priced == flat["lean_priced_up"] == pytest.approx(50.0, abs=1.0)
    assert priced is not None and priced < got["lean_up"]
    assert got["lean_priced_said"] == f"options' own odds {LEAN_BALANCED}"
    assert _ahead(even, None, _moves(even))["lean_priced_said"] is None
    # the side is of the percent as shown: odds that round to 50 name none, whichever side of
    # 50 they are (operator 2026-12-26: never "▲ Up 50%"), and the first that shows 51 does
    assert LEAN_BALANCED == "~50% · balanced"
    assert [obligations._lean_said(up) for up in (50.4, 49.6, 50.0)] == [(0, LEAN_BALANCED)] * 3
    assert obligations._lean_said(50.6) == (1, "▲ Up 51%")
    assert obligations._lean_said(49.4) == (-1, "▼ Down 51%")
    assert obligations._lean_said(None) == (None, None)
    # the odds as computed stay on the card's hover, to two decimals
    assert obligations._lean_finer((50.426, 49.974), (None, None)) == (
        "Odds of up, to two decimals: to close 50.43% · 15 minutes 49.97%."
    )
    # the options' own odds of the same two beside them; with no model they are said alone
    assert obligations._lean_finer((50.426, None), (51.005, 50.2)) == (
        "Odds of up, to two decimals: to close 50.43%. "
        "The options' own odds of the same: to close 51.01% · 15 minutes 50.20%."
    )
    assert obligations._lean_finer((None, None), (51.005, None)) == (
        "The options' own odds of the same: to close 51.01%."
    )
    assert obligations._lean_finer((None, None), (None, None)) is None
    assert flat["lean_finer_said"] == (
        "Odds of up, to two decimals: to close 50.00% · 15 minutes 50.00%. "
        "The options' own odds of the same: to close 50.00% · 15 minutes 50.00%."
    )
    # outside a regular session there is no next 15 minutes; with no move, no bound: never 0
    shut = _ahead(even, 700.0, _moves(even, near_share=None))
    assert (shut["move_near"], shut["move_near_text"], shut["move_low_text"]) == (
        None,
        None,
        "696.50",
    )
    still = _ahead(even, 700.0, NO_MOVE)
    assert [still[k] for k in ("move_low", "move_high", "move_near", "lean_way", "lean_said")] == [
        None
    ] * 5


def test_the_realized_volatility_over_the_models_is_the_root_of_the_bayes_level_now():
    """A variance level of 1.44 now is a volatility 1.2 times the model's; none is not a number."""
    even = dict.fromkeys(EVEN, 1.0)
    moves = _moves(even)
    seen = read(even, 700.0, moves)
    # no minute of the session held: the Bayes level is its prior, 1, the model's own
    assert seen.variance_levels == (1.0, 1.0)
    prior = ahead(700.0, moves, seen)
    # the level is the prior alone: said so where the number is read, never as measured
    assert (prior["realized_ratio"], prior["realized_ratio_text"]) == (
        1.0,
        "prior · no minute yet",
    )
    assert prior["realized_ratio_place"] == 50.0
    # INDUCED: a session whose minutes moved more than the model had for them; by hand,
    # √1.44 = 1.2 now and √1.21 = 1.1 over the day; 1.2 of a gauge to 2 times is 60
    traded = replace(moves, session_prices=(700.0, 700.5))
    hot = ahead(700.0, traded, replace(seen, variance_levels=(1.44, 1.21)))
    assert hot["realized_ratio"] == pytest.approx(1.2, abs=1e-12)
    assert hot["realized_ratio_text"] == "1.2× priced"
    assert hot["realized_ratio_place"] == pytest.approx(60.0, abs=1e-9)
    assert hot["realized_ratio_hover"] is not None
    assert "now ×1.20" in hot["realized_ratio_hover"]
    assert "over the day so far ×1.10" in hot["realized_ratio_hover"]
    # past 2 times the gauge is full
    assert (
        ahead(700.0, moves, replace(seen, variance_levels=(9.0, 4.0)))["realized_ratio_place"]
        == 100.0
    )
    none = ahead(700.0, NO_MOVE, read(even, 700.0, NO_MOVE))
    assert [none[k] for k in ("realized_ratio", "realized_ratio_text", "realized_ratio_place")] == [
        None
    ] * 3
    assert none["realized_ratio_hover"] is None


def test_what_is_due_at_a_strike_by_the_close_is_its_known_parts_summed_one_unknown_said():
    """The delta decay and the expiry unwind of a strike, summed; never an unknown read as $0."""
    # by hand: the dealers sell $175M against the decay and buy $50M as the expiry settles:
    # $125M to sell
    both = obligation_cells(
        701.0, 700.4, (2e9, None), ABSORBED, ByTheClose({701.0: -175e6}, None, {701.0: 50e6}, None)
    )
    assert both["due_by_close"] == -125e6
    assert both["due_by_close_text"] == "-$125.00M"
    assert both["due_by_close_hover"] == ("delta decay (charm) -$175.00M · expiry unwind +$50.00M")
    # one part not known: the other stands alone, and the words say which is missing and why
    one = obligation_cells(
        701.0, 700.4, (2e9, None), ABSORBED, ByTheClose({701.0: -175e6}, None, {}, NONE_SETTLES)
    )
    assert (one["due_by_close"], one["due_by_close_text"]) == (-175e6, "-$175.00M")
    assert one["due_by_close_hover"] == (
        f"delta decay (charm) -$175.00M · expiry unwind not known: {NONE_SETTLES}"
    )
    # neither known: not a number
    none = obligation_cells(701.0, 700.4, (2e9, None), ABSORBED, NOTHING)
    assert (none["due_by_close"], none["due_by_close_text"]) == (None, None)
    assert none["due_by_close_hover"] == (
        f"delta decay (charm) not known: {NO_CLOSE_AHEAD} · expiry unwind not known: {NONE_SETTLES}"
    )
    # the gamma effect's shade is 1 less the amplifier: above 0 the dealers dampen (x0.5: 0.5)
    assert both["amplifier"] == 0.5
    assert both["amplifier_lean"] == 0.5
    assert obligation_cells(701.0, 700.4, (None, None), ABSORBED, NOTHING)["amplifier_lean"] is None


def test_a_move_stalls_at_the_first_long_gamma_strike_and_speeds_up_at_the_first_short_one():
    """Each side of the price: the first amplifier under 1, and the first at 1.2 or more."""
    amplifiers = {
        696.0: 1.4,
        697.0: 1.25,
        698.0: 1.19,
        699.0: None,
        701.0: 1.0,
        702.0: 0.9,
        703.0: 0.7,
        704.0: 1.2,
    }
    marks = path_marks(amplifiers, 700.0)
    said = {k: m["path_said"] for k, m in marks.items()}
    # up: 701 is exactly x1 (no mark), 702 the first under 1; 704 the first at 1.2. Down: 699
    # is not known and 698 is under 1.2, so 697 is the first that speeds a move up; none stalls
    assert said == {
        696.0: None,
        697.0: "speeds up: short gamma",
        698.0: None,
        699.0: None,
        701.0: None,
        702.0: "stalls: long gamma",
        703.0: None,
        704.0: "speeds up: short gamma",
    }
    up, down = marks[702.0]["path_hover"], marks[697.0]["path_hover"]
    assert up is not None and "from here up" in up
    assert down is not None and "from here down" in down
    assert marks[698.0]["path_hover"] is None
    # with no price no strike is on either side: no mark, every strike still answered
    assert path_marks(amplifiers, None) == {
        k: {"path_said": None, "path_hover": None} for k in amplifiers
    }


def test_the_squeeze_counts_the_conditions_in_place_on_each_side_and_never_one_not_known():
    """Four conditions a side; an unknown one is said not known and never counted."""
    even = dict.fromkeys(EVEN, 1.0)
    seen = read(even, 700.0, _moves(even))
    hot = replace(seen, variance_levels=(1.44, 1.21))
    amplifiers = {699.0: 1.3, 701.0: 0.8}
    richer = {699.0: 0.4, 701.0: -0.2}
    # selling presses the stock (an imbalance of -0.3) and the day is hot: below the price all
    # four are in place; above it only the day's volatility is
    got = squeeze((amplifiers, richer), 700.0, -0.3, hot.variance_levels)
    assert (got["squeeze_down"], got["squeeze_up"]) == (4, 1)
    assert got["squeeze_said"] == "down 4 of 4 known · up 1 of 4 known"
    assert got["squeeze_marked"] is True
    assert got["squeeze_hover"] == (
        "est. Four conditions a side, one from each source. "
        "Down: dealers short gamma there yes, the stock's order flow that way yes, "
        "options there richer today yes, realized volatility above priced yes. "
        "Up: dealers short gamma there no, the stock's order flow that way no, "
        "options there richer today no, realized volatility above priced yes. "
        "Conditions in place, not a certainty."
    )
    # the order flow and the skew not known, the day as the model had it: one in place below,
    # none above, nothing marked, each unknown said
    cool = squeeze((amplifiers, {699.0: None, 701.0: None}), 700.0, None, seen.variance_levels)
    assert (cool["squeeze_down"], cool["squeeze_up"], cool["squeeze_marked"]) == (1, 0, False)
    assert cool["squeeze_said"] == "down 1 of 2 known · up 0 of 2 known"
    assert "the stock's order flow that way not known" in cool["squeeze_hover"]
    assert "options there richer today not known" in cool["squeeze_hover"]
    # two of four is not marked; three is
    two = squeeze((amplifiers, {699.0: None, 701.0: None}), 700.0, -0.3, seen.variance_levels)
    assert (two["squeeze_down"], two["squeeze_marked"]) == (2, False)
    three = squeeze((amplifiers, {699.0: None, 701.0: None}), 700.0, -0.3, hot.variance_levels)
    assert (three["squeeze_down"], three["squeeze_marked"]) == (3, True)
    # no price: no strike is beside it, and no model: nothing is in place on either side
    blind = squeeze(
        (amplifiers, richer), None, None, read(even, None, _moves(even)).variance_levels
    )
    assert (blind["squeeze_down"], blind["squeeze_up"], blind["squeeze_marked"]) == (0, 0, False)


def test_the_lean_at_15_minutes_reads_the_paths_at_that_windows_end_with_its_own_reason():
    """The lean at 15 minutes is the model's paths counted at the near window's end.

    By hand on a flat smile (the formula tests/test_read_model_v1.py checks the paths by): a
    drift of 0.4% over the horizon and a move of 0.5%, the next 15 minutes an eighth of it:
    Φ(0.004 x √0.125 / 0.005) = 61.1% at 15 minutes, Φ(0.8) = 78.8% at the close. Two
    forecasts of one run, never one number said twice. Outside a regular session's whole 15
    minutes there is none and the reason is the near window's; with no model, the model's.
    """
    even = dict.fromkeys(EVEN, 1.0)
    got = _ahead(even, 700.0, _moves(even, drift=0.004))
    assert got["lean_near_up"] == pytest.approx(61.1, abs=PATHS_WITHIN)
    assert got["lean_up"] == pytest.approx(78.8, abs=PATHS_WITHIN)
    assert (got["lean_near_way"], got["lean_near_said"], got["lean_near_reason"]) == (
        1,
        f"▲ Up {got['lean_near_up']:.0f}%",
        None,
    )
    down = _ahead(even, 700.0, _moves(even, drift=-0.004))
    assert down["lean_near_up"] is not None
    assert (down["lean_near_way"], down["lean_near_said"]) == (
        -1,
        f"▼ Down {100.0 - down['lean_near_up']:.0f}%",
    )
    flat = _ahead(even, 700.0, _moves(even, drift=0.0))
    assert (flat["lean_near_up"], flat["lean_near_way"], flat["lean_near_said"]) == (
        50.0,
        0,
        LEAN_BALANCED,
    )
    shut = _ahead(even, 700.0, _moves(even, near_share=None))
    assert shut["lean_up"] is not None
    assert [shut[k] for k in ("lean_near_up", "lean_near_way", "lean_near_said")] == [None] * 3
    assert shut["lean_near_reason"] == NEAR_CLOSED
    none = _ahead(even, None, _moves(even))
    assert (none["lean_near_up"], none["lean_near_reason"]) == (None, none["lean_reason"])
    assert none["lean_reason"] == NO_PRICE


def test_the_order_flows_push_is_the_models_own_and_the_order_flow_a_family_of_its_run():
    """INDUCED: a flat smile, even amplifiers, no drift, a near window a tenth of the horizon.

    With no push known the model runs without one and the order flow is no family of the
    run: no points, never a 0.0. With one (0.1% of the price, up, over the near window) the
    run without the order flow is the model of no push to the last digit, and every path of
    the model ends that push higher. A push of 0 is calculated: the same paths, and the
    order flow a family of 0.0 points. Up, the push raises the odds of up at the window's
    end and of a touch of the strike above within it, and lowers the strike's below; the
    order flow's points are each difference, its error the paired draws' own.
    """
    plain = _moves(EVEN, drift=0.0, near_share=0.1)
    seen = read(EVEN, 700.0, plain)
    assert seen.model_paths is not None
    assert ORDER_FLOW not in seen.without_paths
    quiet = ahead(700.0, plain, seen)
    assert (quiet["lean_near_parts"]["flow_points"], quiet["lean_parts"]["flow_points"]) == (
        None,
        None,
    )
    assert quiet["lean_near_parts"]["flow_points_error"] is None
    pushed_moves = replace(plain, near_drift=0.001)
    pushed = read(EVEN, 700.0, pushed_moves)
    model = pushed.model_paths
    assert model is not None
    without = pushed.without_paths[ORDER_FLOW]
    assert np.array_equal(without.path_ends, seen.model_paths.path_ends)
    assert np.array_equal(without.path_highs, seen.model_paths.path_highs)
    still = replace(plain, near_drift=0.0)
    zero = read(EVEN, 700.0, still)
    assert zero.model_paths is not None
    assert np.array_equal(zero.model_paths.path_ends, seen.model_paths.path_ends)
    assert np.array_equal(zero.model_paths.path_lows, seen.model_paths.path_lows)
    at_rest = ahead(700.0, still, zero)["lean_near_parts"]
    assert (at_rest["flow_points"], at_rest["flow_points_error"]) == (0.0, 0.0)
    # the push is the whole difference: every path ends 0.1% of the price higher
    assert model.path_ends - without.path_ends == pytest.approx(0.001, abs=1e-12)
    leans = ahead(700.0, pushed_moves, pushed)
    near_up, less = model.above_near(), without.above_near()
    assert near_up is not None
    assert less is not None
    assert near_up > less
    assert less == quiet["lean_near_up"]
    assert leans["lean_near_up"] == near_up
    assert leans["lean_near_parts"]["flow_points"] == near_up - less
    assert leans["lean_parts"]["flow_points"] == model.above() - without.above()
    said = leans["lean_parts_said"]
    assert said is not None
    assert f"order flow {signed_text(model.above() - without.above(), 1)} ±" in said
    scores = touch_scores(dict.fromkeys(EVEN, 1.0), 700.0, pushed_moves, pushed)
    unpushed = touch_scores(dict.fromkeys(EVEN, 1.0), 700.0, plain, seen)
    above, below = scores[702.0], scores[698.0]
    was_above, was_below = unpushed[702.0]["touch_near"], unpushed[698.0]["touch_near"]
    assert above["touch_near"] is not None
    assert was_above is not None
    assert above["touch_near"] > was_above
    assert below["touch_near"] is not None
    assert was_below is not None
    assert below["touch_near"] < was_below
    points = above["touch_near_parts"]["flow_points"]
    assert points == above["touch_near"] - was_above
    error = above["touch_near_parts"]["flow_points_error"]
    steps, ends, less_ends = model.near_steps, model.near_ends, without.near_ends
    assert steps is not None
    assert ends is not None
    assert less_ends is not None
    at = math.log(702.0 / 700.0)
    assert error == paired_error(model.touched(at, steps), without.touched(at, steps))
    cell = above["touch_parts_said"]
    assert cell is not None
    assert error is not None
    assert f"order flow {signed_text(points, 1)} ±{error:.1f}" in cell
    assert leans["lean_parts"]["flow_points_error"] == paired_error(
        model.path_ends > 0, without.path_ends > 0
    )
    assert leans["lean_near_parts"]["flow_points_error"] == paired_error(ends > 0, less_ends > 0)
    assert unpushed[702.0]["touch_near_parts"]["flow_points"] is None
    cell_before = unpushed[702.0]["touch_parts_said"]
    assert cell_before is not None
    assert "order flow" not in cell_before
    # how far it was trusted is said with the other families' (Moves.flow_trust_said)
    trusted = replace(pushed_moves, flow_trust_said="order flow, trusted as INDUCED")
    trust = ahead(700.0, trusted, pushed)["family_trust_said"]
    assert trust is not None
    assert "; order flow, trusted as INDUCED; leveraged funds, " in trust


def test_each_family_is_the_model_less_the_same_draws_without_it():
    """INDUCED: a flat smile, the dealers stretching every move 1.15 times, a drift up.

    The model is run again without each family on the same draws (Read.without_paths), and a
    family's points on an odds are the model's less that run's. The drift here is the
    funds' whole (the dealers' hedging owes 0): without the funds every path ends lower by
    that drift exactly, so the odds of up fall, and the funds' points are positive. Without
    today's realized variance the paths are the model's own to the last digit, for no minute
    has traded and the level is the prior's: its points are 0, a measured 0. Without the
    dealers the move is the smile's, 1.15 times smaller: a strike two dollars away is
    touched less, so the dealers' points on its odds are positive, and they are the model's
    odds less the odds of the paths read with no amplifier, counted here apart.
    """
    drift = 0.0008
    moves = replace(_moves(EVEN, drift=drift), drift_hedging=0.0, drift_funds=drift)
    seen = read(EVEN, 700.0, moves)
    model = seen.model_paths
    assert model is not None and set(seen.without_paths) == {DEALERS, REALIZED, LEVERAGED_FUNDS}
    assert np.array_equal(seen.without_paths[REALIZED].path_ends, model.path_ends)
    assert model.path_ends - seen.without_paths[LEVERAGED_FUNDS].path_ends == pytest.approx(
        drift, abs=1e-12
    )
    plain = read(dict.fromkeys(EVEN, 1.0), 700.0, moves).model_paths
    assert plain is not None
    assert np.array_equal(seen.without_paths[DEALERS].path_ends, plain.path_ends)
    # a strike the dealers' gamma is not known at (INDUCED) is no knot of the model, and the
    # run without the dealers reads nothing of that: the same paths, the whole smile
    # (INDUCED smile: 702 priced apart from its neighbours, so a run that lost it would differ)
    strikes = sorted(EVEN)
    skewed = replace(moves, smile=(strikes, [0.008 if k == 702.0 else 0.005 for k in strikes]))
    whole = read(EVEN, 700.0, skewed)
    gap: dict[float, float | None] = {**EVEN, 702.0: None}
    holed = read(gap, 700.0, skewed)
    assert whole.model_paths is not None and holed.model_paths is not None
    assert not np.array_equal(holed.model_paths.path_ends, whole.model_paths.path_ends)
    assert np.array_equal(
        holed.without_paths[DEALERS].path_ends, whole.without_paths[DEALERS].path_ends
    )
    leans = ahead(700.0, moves, seen)
    assert leans["lean_parts"]["realized_points"] == 0.0
    assert (
        leans["lean_parts"]["funds_points"]
        == model.above() - seen.without_paths[LEVERAGED_FUNDS].above()
        > 0
    )
    # every family of this run has its points; the order flow, with no push known, is none
    assert [k for k, v in leans["lean_near_parts"].items() if v is None] == [
        "flow_points",
        "flow_points_error",
    ]
    scores = touch_scores(EVEN, 700.0, moves, seen)
    level = math.log(702.0 / 700.0)
    parts = scores[702.0]["touch_close_parts"]
    assert parts["dealer_points"] == model.touch(level) - plain.touch(level) > 0
    assert parts["realized_points"] == 0.0
    near = model.near_steps
    assert near is not None
    assert scores[702.0]["touch_near_parts"]["dealer_points"] == model.touch(
        level, near
    ) - plain.touch(level, near)
    said = scores[702.0]["touch_parts_said"]
    assert said is not None
    assert said.startswith("Points from each family, the model less the same draws without it")
    error = parts["dealer_points_error"]
    assert error is not None
    assert f"dealer positions {signed_text(parts['dealer_points'], 1)} ±{error:.1f}" in said
    # the error is the paired paths' own: each path's difference, a path and its mirror one draw
    moved = model.touched(level).astype(float) - plain.touched(level).astype(float)
    by_pair = 0.5 * (moved[:PAIRS] + moved[PAIRS:])
    assert error == pytest.approx(100.0 * by_pair.std(ddof=1) / math.sqrt(PAIRS), rel=1e-12)
    # far under the error of one odds counted alone (at most 0.8 points): the draws are shared
    assert 0.0 < error < 0.8
    assert parts["realized_points_error"] == 0.0
    assert "today's realized variance 0.0 ±0.0" in said
    assert said.endswith("within the near window.")
    # how far each was trusted: no minute has traded, so today weighs nothing of the level
    trust = leans["family_trust_said"]
    assert trust is not None
    assert "0 minutes of today weigh 0% of the level now and 0% of the day's" in trust
    assert "dealer positions, not measured" in trust and "leveraged funds, not measured" in trust
    # the same run with the funds no family of it (their coverage not checked): the model is
    # already the run without them, so they have no run, no points and no 0.0, and it is said
    apart = replace(moves, funds_out_reason=COVERAGE_UNKNOWN)
    alone = read(EVEN, 700.0, apart)
    assert set(alone.without_paths) == {DEALERS, REALIZED}
    without = ahead(700.0, apart, alone)
    assert without["lean_parts"]["funds_points"] is None
    assert without["lean_parts"]["funds_points_error"] is None
    assert without["lean_parts"]["dealer_points"] == leans["lean_parts"]["dealer_points"]
    told = without["lean_parts_said"]
    assert told is not None and "leveraged funds" not in told
    untrusted = without["family_trust_said"]
    assert untrusted is not None
    assert untrusted.endswith(f"leveraged funds, not in this forecast: {COVERAGE_UNKNOWN}.")
    # and the card says so beside the lean; a ticker no fund follows is missing nothing
    assert (leans["lean_without_said"], without["lean_without_said"]) == (None, "without funds")
    # strike trades by the close not priced are said the same way, alone and with the funds
    gapped, both = (
        replace(run, strikes_out_said="2 of 30 strike trades") for run in (moves, apart)
    )
    assert ahead(700.0, gapped, seen)["lean_without_said"] == "without 2 of 30 strike trades"
    assert ahead(700.0, both, alone)["lean_without_said"] == (
        "without funds and 2 of 30 strike trades"
    )
    # each strike's Touch cell names the family its points are without, with why; a run
    # that has the funds names none
    whole_cell = touch_scores(EVEN, 700.0, moves, seen)[702.0]["touch_parts_said"]
    cell = touch_scores(EVEN, 700.0, apart, alone)[702.0]["touch_parts_said"]
    assert whole_cell is not None and "not in this forecast" not in whole_cell
    assert cell is not None and "leveraged funds " not in cell
    assert cell.endswith(f" Leveraged funds, not in this forecast: {COVERAGE_UNKNOWN}.")
    vix = replace(moves, funds_out_reason=NO_FUND_FOLLOWS["$VIX"])
    quiet = ahead(700.0, vix, read(EVEN, 700.0, vix))
    assert quiet["lean_without_said"] is None and quiet["lean_parts"]["funds_points"] is None
    assert str(quiet["family_trust_said"]).endswith(
        f"leveraged funds, not in this forecast: {NO_FUND_FOLLOWS['$VIX']}."
    )
    assert "they need not add up" in said


#: no family has its points: there is no model, or no run without it
NO_POINTS = dict.fromkeys(
    (
        "dealer_points",
        "realized_points",
        "funds_points",
        "flow_points",
        "dealer_points_error",
        "realized_points_error",
        "funds_points_error",
        "flow_points_error",
    )
)


def test_a_family_whose_drift_is_not_known_has_no_points_and_no_model_has_none():
    """INDUCED: the parts of the drift not handed over; then no drift at all.

    With neither part's drift known the funds and the dealers have no run: they are in no
    points and in no words, never a 0; today's realized variance, which reads no drift, has
    its run. With the drift not known the run is without the dealers, and the dealers have
    no points of it. With no model (no price) there is no run and nothing is said.
    """
    moves = _moves(EVEN)
    seen = read(EVEN, 700.0, moves)
    assert set(seen.without_paths) == {REALIZED}
    leans = ahead(700.0, moves, seen)
    assert leans["lean_parts"] == {
        **NO_POINTS,
        "realized_points": 0.0,
        "realized_points_error": 0.0,
    }
    said = leans["lean_parts_said"]
    assert said is not None and "leveraged funds" not in said and "dealer" not in said
    unknown = _moves(EVEN, drift=None, drift_reason=DRIFT_UNKNOWN)
    out = read(EVEN, 700.0, unknown)
    assert out.model_paths is not None and set(out.without_paths) == {REALIZED}
    assert (out.model_reason, out.dealers_out_reason) == (None, DRIFT_UNKNOWN)
    assert ahead(700.0, unknown, out)["lean_parts"] == leans["lean_parts"]
    blind = read(EVEN, None, unknown)
    assert blind.model_paths is None and blind.without_paths == {}
    none = ahead(None, unknown, blind)
    assert (none["lean_parts"], none["lean_near_parts"]) == (NO_POINTS, NO_POINTS)
    assert (none["lean_parts_said"], none["family_trust_said"]) == (None, None)
    score = touch_scores(EVEN, None, unknown, blind)[702.0]
    assert (score["touch_close_parts"], score["touch_parts_said"]) == (NO_POINTS, None)


def test_the_funds_are_a_family_only_with_a_trade_worked_out():
    """Each way the funds' trade stands, and whether the model counts them a family (INDUCED).

    Dollars worked out, or the $0 of funds at rest (no regular trade yet today, the session
    over): a family, their points a difference that can be 0. No fund following the ticker,
    coverage not checked, a fund not sent, no change sent: no family, and why is the reason.
    """
    assert funds_out((3e6, None)) is None
    assert funds_out((0.0, None)) is None
    assert funds_out((None, NOT_TRADED_TODAY)) is None
    assert funds_out((None, FUNDS_SESSION_OVER)) is None
    assert funds_out((None, NO_FUND_FOLLOWS["$VIX"])) == NO_FUND_FOLLOWS["$VIX"]
    assert funds_out((None, COVERAGE_UNKNOWN)) == COVERAGE_UNKNOWN
    assert funds_out(NOT_SENT) == FUNDS_NOT_SENT
    assert funds_out((None, NO_CHANGE)) == NO_CHANGE
    # the lists: AMZN's three funds are counted; the VIX index is checked and has none
    assert FUNDS["AMZN"] == ("AMZU", "AMZZ", "AMZD")
    assert "$VIX" in NO_FUND_FOLLOWS and "$VIX" not in FUNDS
    assert {"AMZU", "AMZZ", "AMZD"} <= set(fund_symbols())


def test_the_net_by_the_close_is_its_two_parts():
    """The dealers' hedging and the funds' trade apart add up to the net (INDUCED amounts).

    The known amounts of each, as the net sums them (due_by_close); funds that owe nothing
    are a part of 0, and a strike not priced is in neither.
    """
    close = ByTheClose({700.0: 3.0e6, 702.0: None}, None, {700.0: -1.0e6}, None)
    assert push_parts(close, (2.0e6, None)) == (2.0e6, 2.0e6)
    assert sum(push_parts(close, (2.0e6, None))) == net_push(close, (2.0e6, None))[0]
    assert push_parts(close, (None, "no leveraged fund")) == (2.0e6, 0)


def test_todays_minutes_weigh_what_the_variances_update_gives_them():
    """By hand: the weight of today's minutes in the variance's level, now and over the day.

    Over the day n minutes weigh n / (390 + n): 195 minutes a third, 390 a half. Now, each
    minute older counting 0.97 as much, the prior is left 0.97^n: after 33 minutes today
    weighs 1 - 0.97^33 = 63.4%. With no minute both are 0. And the level heat returns is
    that weight on the minutes' own level and the rest on the prior's 1 (INDUCED: every
    minute's squared move four times the model's).
    """
    assert variance_trust(0) == (0.0, 0.0)
    assert variance_trust(195)[1] == pytest.approx(1.0 / 3.0, rel=1e-12)
    assert variance_trust(390)[1] == 0.5
    now, day = variance_trust(33)
    assert now == pytest.approx(1.0 - 0.97**33, rel=1e-12) and round(100.0 * now, 1) == 63.4
    level_now, level_day = heat([4.0] * 33)
    assert level_now == pytest.approx(now * 4.0 + (1.0 - now) * 1.0, rel=1e-12)
    assert level_day == pytest.approx(day * 4.0 + (1.0 - day) * 1.0, rel=1e-12)


def test_the_funds_trade_moves_the_price_in_the_sessions_last_minutes_alone():
    """INDUCED: a drift that is the leveraged funds' whole, 300 minutes before the close.

    A fund trades near the close to hold its multiple (docs/SOURCES.md cheng-madhavan-2009),
    so its drift is made in the session's last CLOSING_MINUTES, a tenth of these 300, and
    moves no step before them: at the near window's end, the first eighth, the model's paths
    are where the paths of no drift are, half of them above the price. At the close they
    end where the same drift spread evenly ends them, which is how the dealers' hedging is
    made (the same drift as the hedging's whole). The words beside the push say when each
    trades, the funds only while they are a family of the run, and that how much has
    already traded is not known; with no drift nothing is said.
    """
    drift = 0.0008
    base = _moves(EVEN, drift=drift)
    funds = replace(base, drift_hedging=0.0, drift_funds=drift, drift_late=drift)
    hedging = replace(base, drift_hedging=drift, drift_funds=0.0, drift_late=0.0)
    late, even = read(EVEN, 700.0, funds), read(EVEN, 700.0, hedging)
    still = read(EVEN, 700.0, _moves(EVEN, drift=0.0)).model_paths
    assert late.model_paths is not None and even.model_paths is not None and still is not None
    assert late.model_paths.path_ends == pytest.approx(even.model_paths.path_ends, abs=1e-12)
    assert late.model_paths.near_ends is not None and still.near_ends is not None
    assert np.array_equal(late.model_paths.near_ends, still.near_ends)
    assert ahead(700.0, funds, late)["lean_near_up"] == 50.0
    near_even = ahead(700.0, hedging, even)["lean_near_up"]
    # the even drift by the near window's end, by hand: Φ(0.0008 x √0.125 / 0.00575) = 52.0%
    assert near_even is not None and near_even > 50.0
    assert near_even == pytest.approx(52.0, abs=PATHS_WITHIN)
    both = (
        "When it trades in the model (est.): the dealers' hedging evenly over the time left, "
        "the leveraged funds' trade evenly over the session's last 30 minutes; how much has "
        "already traded is not known."
    )
    assert ahead(700.0, funds, late)["drift_when_said"] == both
    out = replace(funds, funds_out_reason=COVERAGE_UNKNOWN)
    assert ahead(700.0, out, read(EVEN, 700.0, out))["drift_when_said"] == (
        "When it trades in the model (est.): the dealers' hedging evenly over the time left; "
        "how much has already traded is not known."
    )
    unknown = _moves(EVEN, drift=None, drift_reason=DRIFT_UNKNOWN)
    assert ahead(700.0, unknown, read(EVEN, 700.0, unknown))["drift_when_said"] is None


def _model_processes() -> list[psutil.Process]:
    """Return this process's children that calculate for it (multiprocessing's spawn_main).

    Beside them Linux runs multiprocessing's resource tracker, another child.
    """
    return [c for c in psutil.Process().children() if "spawn_main" in " ".join(c.cmdline())]


def test_the_models_readings_are_one_job_and_the_same_run_in_its_own_process():
    """One job of the model's process returns every reading, the same as the run made here."""
    moves = _moves(EVEN)
    # dollars to get through each strike; 702 has no bound (0): it runs away
    through = dict.fromkeys(EVEN, 2.0e9) | {702.0: 0.0}
    cells = {k: (EVEN[k], through[k]) for k in EVEN}
    strikes, push = sorted(EVEN), (4.0e8, None)
    seen = read(EVEN, 700.0, moves)
    whole = modelled(cells, strikes, 700.0, moves, push)
    assert whole == Modelled(
        ahead(700.0, moves, seen),
        target(strikes, 700.0, seen),
        hold_scores(through, 700.0, push, seen.priced_paths),
        touch_scores(EVEN, 700.0, moves, seen, {702.0}),
        seen.variance_levels,
    )
    assert whole.touch_scores[702.0]["hold_if_touched"] == 0.0
    # in a process of its own (the program's path): the same draws, every reading the same
    before = {child.pid for child in _model_processes()}
    model = push_confluence.CalcProcess()
    try:
        assert model.run(modelled, cells, strikes, 700.0, moves, push) == whole
        # INDUCED: the process is killed. The job asked of it fails by name, the next has a
        # new process and the same readings
        (worker,) = [c for c in _model_processes() if c.pid not in before]
        worker.kill()
        with pytest.raises(push_confluence.CalcProcessEnded):
            model.run(modelled, cells, strikes, 700.0, moves, push)
        # the ended process was waited for: the system holds it no longer (on Linux, where a
        # child not waited for stays as a zombie, reading its command line then fails).
        # The system's list announces no event, and Windows lists an ended process's id a
        # moment longer (measured 2026-12-29 beside 8 busy processes: 35 of 150, up to 14 ms)
        asyncio.run(until(lambda: not psutil.pid_exists(worker.pid), 10.0, _model_processes))
        assert not psutil.pid_exists(worker.pid)
        assert model.run(modelled, cells, strikes, 700.0, moves, push) == whole
        # INDUCED: a job that raises. It is raised here as there, and the same process
        # answers the next job
        (worker,) = [c for c in _model_processes() if c.pid not in before]
        with pytest.raises(ZeroDivisionError):
            model.run(divmod, 1, 0)
        assert model.run(os.getpid) == worker.pid
    finally:
        model.stop()
    # stopped: its process ended and was waited for, and a job asked of it fails by name and
    # starts none
    asyncio.run(until(lambda: not psutil.pid_exists(worker.pid), 10.0, _model_processes))
    assert not psutil.pid_exists(worker.pid)
    assert not psutil.wait_procs([worker], 10)[1]
    with pytest.raises(push_confluence.CalcProcessEnded):
        model.run(os.getpid)
    assert {child.pid for child in _model_processes()} <= before


def _held_there(_ticker: str, contracts: list[OptionContract]) -> list[tuple[int, OptionContract]]:
    """Return each contract as the process holds it: which object there, and its values."""
    return [(id(c), c) for c in contracts]


def test_a_reprice_sends_its_process_the_contracts_changed_alone_and_prices_the_whole_chain():
    """The levels' process holds a ticker's chain: the contracts not changed are never sent again.

    SPY's captured chain (operator 2026-12-29, the lag): priced, then two contracts of it new, as
    a reprice lays a newer quote over them. The process has the whole chain as it stands, and
    every other contract in it is the very object it held (its id there). Another
    ticker's chain, a chain of another length and a new process each have theirs whole.
    """
    chain = read_chain(SPY_0DTE.chain)
    newer = {i: replace(chain[i], TOTAL_VOLUME=1.0) for i in (1, 3)}
    repriced = [newer.get(i, c) for i, c in enumerate(chain)]
    process = push_confluence.CalcProcess()
    try:
        first = process.run_on(_held_there, "SPY", chain)
        assert [c for _, c in first] == chain
        assert [c for _, c in process.run_on(_held_there, "QQQ", chain[:5])] == chain[:5]
        second = process.run_on(_held_there, "SPY", repriced)
        assert [c for _, c in second] == repriced
        same = [
            i for i, (was, now) in enumerate(zip(first, second, strict=True)) if was[0] == now[0]
        ]
        assert same == [i for i in range(len(chain)) if i not in newer]
        assert [c for _, c in process.run_on(_held_there, "SPY", repriced[1:])] == repriced[1:]
        # INDUCED: the process ends. The job asked of it fails by name; the next one's process
        # holds nothing, and has the chain whole
        with pytest.raises(push_confluence.CalcProcessEnded):
            process.run(os._exit, 1)
        assert [c for _, c in process.run_on(_held_there, "SPY", repriced[1:])] == repriced[1:]
    finally:
        process.stop()


@pytest.mark.alone
def test_a_job_is_handed_to_its_process_and_answered_promptly_beside_a_busy_thread():
    """A job that calculates nothing is answered within 100 ms beside a busy pure-Python thread.

    INDUCED: one thread that never waits, as the program's busy threads in a session (the
    stream's reader, the pricing, the Recorder). The thread that asks writes the job to the
    process's pipe and reads the answer itself, so it waits for the interpreter only on its own
    way back; handed on through a pool's two threads, each of those waited its turn too
    (measured 2026-12-29 on Windows, nine hand-overs each: 16 to 47 ms over the pipe, 186 to
    315 ms through ProcessPoolExecutor). Five hand-overs, each asked on a thread of its own and
    waited for 100 ms, three of them in time (measured so, 40 each: 40 over the pipe, 3 through
    the pool; at 60 ms, 40 and none).
    """
    model = push_confluence.CalcProcess()
    busy = threading.Event()

    def never_waits() -> None:
        x = 0
        while not busy.is_set():
            for i in range(1000):
                x += i * i

    def in_time() -> bool:
        answered = threading.Event()
        asking = threading.Thread(target=lambda: model.run(os.getpid) and answered.set())
        asking.start()
        try:
            return answered.wait(0.1)
        finally:
            asking.join()

    beside = threading.Thread(target=never_waits, daemon=True)
    try:
        assert model.run(os.getpid) != os.getpid()
        beside.start()
        answered = sum(in_time() for _ in range(5))
        assert answered >= 3, (
            f"{answered} of 5 jobs that calculate nothing answered in 100 ms beside a busy thread"
        )
    finally:
        busy.set()
        model.stop()


def test_the_model_process_ends_with_a_program_that_ends_at_once(tmp_path):
    """The model's process ends when its program ends at once, no stop asked of it."""
    # INDUCED: a program that runs one job, writes its model process's pid, and ends at once
    # (os._exit, as capture.end does): no stop is asked of the process
    code = (
        "import os, sys, psutil\n"
        "from calc.obligations import NO_CLOSE_AHEAD, NO_IMPLIED_MOVE, Moves, modelled\n"
        "from push.confluence import MODEL\n"
        "if __name__ == '__main__':\n"
        "    none = Moves(None, None, NO_CLOSE_AHEAD, 0.125, NO_IMPLIED_MOVE, ([], []),"
        " NO_IMPLIED_MOVE, (), None, None)\n"
        "    MODEL.run(modelled, {}, [], None, none, (None, None))\n"
        "    (worker,) = [c for c in psutil.Process().children()"
        " if 'spawn_main' in ' '.join(c.cmdline())]\n"
        "    open(sys.argv[1], 'w').write(str(worker.pid))\n"
        "    os._exit(0)\n"
    )
    said = tmp_path / "pid"
    root = Path(__file__).resolve().parent.parent
    subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, str(said)],
        cwd=root,
        check=True,
        timeout=120,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    worker = int(said.read_text())
    # its process, while it still runs, is waited for; one left running is ended here
    left = psutil.wait_procs([p for p in psutil.process_iter() if p.pid == worker], 10)[1]
    for process in left:
        process.kill()
    assert not left
