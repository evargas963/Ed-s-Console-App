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

from datetime import datetime

import pytest

from calc.micro_structure import Candle
from calc.obligations import (
    ABSORB_SESSIONS,
    DELTA_MISSING,
    GAMMA_MISSING,
    LEVERAGED_FUNDS_MISSING,
    NOT_TODAY,
    NOT_TRADED,
    NOTHING_BY_CLOSE,
    SETTLES_TODAY,
    Absorption,
    ByTheClose,
    absorption,
    expiry_unwind,
    obligation_cells,
    session_bars,
    side_text,
    summary,
)
from numeric_contract import dollars_text
from tests.feed_live_helper import price_history
from tests.real_chains import SPY_0DTE, spy_0dte_book
from time_et import ET, et_date, sessions

#: 13:00 ET on Tuesday 2026-10-06, inside its regular session
NOON = datetime(2026, 10, 6, 13, 0, tzinfo=ET)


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


def test_the_bars_read_are_the_regular_sessions_begun_by_now():
    """Every regular-hours bar of the sessions held (five, under the twenty read), no other."""
    bars = session_bars(_candles(), sessions(), NOON)
    want = [c["datetime"] / 1000 for c in _sent() if _regular(c)]
    assert [b.bar_start_ts for b in bars] == want
    days = {et_date(datetime.fromtimestamp(t, ET)).isoformat() for t in want}
    assert days == {"2026-09-30", "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06"}
    assert len(days) < ABSORB_SESSIONS


def test_a_strikes_dollars_per_move_are_its_bars_dollars_over_their_ranges():
    """At each strike: the dollars of the bars that closed nearest it, per 0.1% they ranged."""
    sent = [c for c in _sent() if _regular(c) and c["volume"] is not None]
    last = sent[-1]["close"]
    strikes = [float(round(last) + i) for i in range(-5, 6)]
    got = absorption(session_bars(_candles(), sessions(), NOON), strikes)
    visited = 0
    for strike in strikes:
        # a close midway between two strikes is the lower one's; the lowest strike's reach is
        # half a strike below it, as above it
        mine = [
            c
            for c in sent
            if strike - 0.5 < c["close"] <= strike + 0.5
            or (strike == strikes[0] and c["close"] == strike - 0.5)
        ]
        dollars = sum(c["volume"] * c["close"] for c in mine)
        moves = sum((c["high"] - c["low"]) / c["close"] * 1000 for c in mine)
        if not mine:  # the price did not close near it in these sessions: not known
            assert got.per_move[strike] is None
            continue
        visited += 1
        assert got.per_move[strike] == pytest.approx(dollars / moves, rel=1e-12)
    assert visited >= 6
    moved = [c for c in sent if c["high"] > c["low"]]
    assert got.per_move_by_bar == sorted(got.per_move_by_bar)
    assert len(got.per_move_by_bar) == len(moved)
    assert sum(got.per_move_by_bar) == pytest.approx(
        sum(c["volume"] * c["close"] / ((c["high"] - c["low"]) / c["close"] * 1000) for c in moved)
    )


def test_a_strike_the_price_never_traded_at_has_no_dollars_and_says_why():
    """A strike far above every bar: not known, never 0 (a wrong number is worse than "-")."""
    high = max(c["high"] for c in _sent())
    far = [float(round(high) + 50), float(round(high) + 51)]
    got = absorption(session_bars(_candles(), sessions(), NOON), far)
    assert got.per_move == dict.fromkeys(far)
    cells = obligation_cells(far[0], high, (1e9, None, None), got, ByTheClose(0.1, None))
    assert cells["traded_per_move_text"] is None
    assert cells["traded_per_move_reason"] == NOT_TRADED
    assert cells["hold_score"] is None
    assert cells["hold_score_reason"] == NOT_TRADED
    assert cells["hold_read_text"] is None


#: the market trades $200M for a 0.1% move at 700; a tenth of the bars trade under $150M, half
#: under $250M, and so on
ABSORBED = Absorption({700.0: 200e6, 701.0: 200e6}, [50e6, 150e6, 250e6, 350e6, 450e6])


def test_positive_gamma_trades_against_a_move_and_the_strike_stalls():
    """$2B of gamma per 1% is $200M per 0.1%: as much as the market trades, the move halved."""
    above = obligation_cells(701.0, 700.4, (2e9, None, None), ABSORBED, ByTheClose(None, None))
    below = obligation_cells(700.0, 700.4, (2e9, None, None), ABSORBED, ByTheClose(None, None))
    assert above["dealer_hedge"] == -200e6
    assert above["dealer_hedge_text"] == "Sell $200.00M"
    assert below["dealer_hedge"] == 200e6
    assert below["dealer_hedge_text"] == "Buy $200.00M"
    assert above["to_get_through"] == 400e6
    assert above["amplifier"] == 0.5
    assert above["amplifier_text"] == "×0.5"
    assert above["hold_read_text"] == "Stalls"
    assert above["hold_score"] == 80.0  # four of the five bars traded under $400M per move
    assert above["hold_score_text"] == "80"


def test_negative_gamma_trades_with_a_move_and_the_strike_runs():
    """-$1B per 1% takes $100M off the $200M; at -$3B the dealers add more than the market takes."""
    some = obligation_cells(701.0, 700.4, (-1e9, None, None), ABSORBED, ByTheClose(None, None))
    assert some["dealer_hedge_text"] == "Buy $100.00M"
    assert some["to_get_through"] == 100e6
    assert some["amplifier"] == 2.0
    assert some["hold_read_text"] == "Runs"
    assert some["hold_score"] == 20.0
    more = obligation_cells(701.0, 700.4, (-3e9, None, None), ABSORBED, ByTheClose(None, None))
    assert more["to_get_through"] == 0.0
    assert more["amplifier"] is None
    assert more["amplifier_text"] is None
    assert more["hold_read_text"] == "Runs"
    assert more["hold_score"] == 0.0


def test_a_small_positive_gamma_slows_and_a_missing_one_is_a_dash_with_why():
    slows = obligation_cells(701.0, 700.4, (5e8, None, None), ABSORBED, ByTheClose(None, None))
    assert slows["amplifier"] == 0.8
    assert slows["hold_read_text"] == "Slows"
    none = obligation_cells(701.0, 700.4, (None, None, None), ABSORBED, ByTheClose(None, None))
    assert none["dealer_hedge_text"] is None
    assert none["dealer_hedge_reason"] == GAMMA_MISSING
    assert none["hold_score_reason"] == GAMMA_MISSING
    assert none["traded_per_move_text"] == "$200.00M"


def test_the_delta_decay_to_the_close_is_the_charm_over_the_days_left_at_the_price():
    """1,000,000 delta-shares a day gained, a quarter day left, at 700: the dealers sell $175M."""
    cells = obligation_cells(701.0, 700.0, (None, 1e6, -4e6), ABSORBED, ByTheClose(0.25, None))
    assert cells["decay_to_close"] == -175e6
    assert cells["decay_to_close_text"] == "Sell $175.00M"
    assert cells["expiry_unwind_text"] is None
    assert cells["expiry_unwind_reason"] == NOT_TODAY
    assert cells["vanna_trade_text"] == "Sell $4.00M"


def test_a_same_day_expirys_unwind_is_each_contracts_delta_to_where_it_ends():
    """SPY's same-day chain, as Schwab sent each delta, open interest and multiplier."""
    contracts, spot = spy_0dte_book()
    got = expiry_unwind(contracts, spot)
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
    cells = obligation_cells(strike, spot, (None, 5.0, None), ABSORBED, ByTheClose(0.1, got))
    assert cells["expiry_unwind"] == got[strike]
    assert cells["expiry_unwind_text"] == side_text(got[strike])
    assert cells["decay_to_close_text"] is None
    assert cells["decay_to_close_reason"] == SETTLES_TODAY


def test_a_strike_with_a_delta_not_sent_has_no_unwind_and_says_why():
    """INDUCED: one contract's DELTA taken away (Schwab's -999 reads as not sent)."""
    contracts, spot = spy_0dte_book()
    strike = min(expiry_unwind(contracts, spot), key=lambda k: abs(k - spot))
    cut = [
        type(c)(**{**c.__dict__, "DELTA": None}) if c.strikePrice == strike else c
        for c in contracts
    ]
    got = expiry_unwind(cut, spot)
    assert got[strike] is None
    cells = obligation_cells(strike, spot, (None, None, None), ABSORBED, ByTheClose(0.1, got))
    assert cells["expiry_unwind_text"] is None
    assert cells["expiry_unwind_reason"] == DELTA_MISSING


def test_the_headline_is_every_strikes_trade_by_the_close_and_its_score():
    """SPY's same-day chain: the net is the sum of the strikes' unwinds, the score its share."""
    contracts, spot = spy_0dte_book()
    unwind = expiry_unwind(contracts, spot)
    cells = {
        k: obligation_cells(k, spot, (None, None, 1e6), ABSORBED, ByTheClose(0.1, unwind))
        for k in unwind
    }
    got = summary(cells, spot)
    due = [v for v in unwind.values() if v is not None]
    net, gross = sum(due), sum(abs(v) for v in due)
    assert got["by_close"] == pytest.approx(net)
    assert got["by_close_text"] == (
        f"Must {'buy' if net > 0 else 'sell'} {dollars_text(abs(net))} net by the close"
    )
    assert got["pressure_score"] == pytest.approx(100 * net / gross)
    assert abs(100 * net / gross) <= 100
    by_name = {line["owed_by"]: line for line in got["lines"]}
    assert by_name["Dealers, unwinding hedges on today's expiry"]["owed"] == pytest.approx(net)
    assert by_name["Net by the close"]["owed_text"] == side_text(net)
    # an expiry that settles today has no delta decay beside its unwind: a dash, with why
    decay = by_name["Dealers, as option deltas decay (charm)"]
    assert (decay["owed"], decay["owed_reason"]) == (None, SETTLES_TODAY)
    # no source of the leveraged funds' assets is chosen: a dash with why, never a number
    funds = by_name["Leveraged funds, rebalancing"]
    assert (funds["owed"], funds["owed_text"]) == (None, None)
    assert funds["owed_reason"] == LEVERAGED_FUNDS_MISSING
    assert by_name["If implied volatility falls 1 point (vanna)"]["owed"] == 1e6 * len(cells)
    assert got["ledger_peak"] == max(abs(net), 1e6 * len(cells))


def test_the_nearest_stall_and_run_are_read_from_each_side_of_the_price():
    """A stall above the price and a run below it, each named; a side with none is left out."""
    cells = {
        701.0: obligation_cells(701.0, 700.4, (2e9, None, None), ABSORBED, ByTheClose(None, None)),
        700.0: obligation_cells(700.0, 700.4, (-2e9, None, None), ABSORBED, ByTheClose(None, None)),
    }
    got = summary(cells, 700.4)
    assert (got["stalls_text"], got["runs_text"]) == ("above 701.00", "below 700.00")
    # nothing is owed by the close: no net, no score, each said as not known
    assert (got["by_close"], got["by_close_text"], got["pressure_score_text"]) == (None, None, None)
    assert got["by_close_reason"] == NOTHING_BY_CLOSE
    assert summary(cells, None)["stalls_text"] is None  # no live price: no side of it
