"""FIND-GAMMA-FLIP-METHOD-V1 — canonical gamma profile (hypothetical-spot recompute).

Proven 2026-07-19 on a real SPY reference chain that the cumulative-sum method does NOT
reproduce the published profile (corr 0.086, never crosses zero, 2.19e9 divergence).
Only recomputing every contract's gamma at each candidate price reproduces the published
flip. These tests run on a REAL captured Schwab chain, never a hand-built one.
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest

import time_et
from calc.math_exposure_core import GAMMA_BLOCK_ELEMENTS, bsm_gamma_sums, d1_vt, norm_pdf
from calc.math_levels import (
    _gamma_profile_totals,
    compute_gamma_profile,
    compute_gamma_support_levels,
    contract_inputs,
    gamma_at_price,
    gamma_flip_from_profile,
)
from calc.terrain_engine import compute_terrain
from option_contract import OptionContract, read_chain
from tests.real_chains import CRWD, SPY_0DTE, gamma_flip_worked_out, spy_0dte_book

#: a REAL same-day-expiry SPY chain the capture daemon captured 2026-10-07 12:32 ET, valued at its
#: own capture time (a live 0DTE, ~3.7 h to SPY's 16:15 option close)
_REAL_CHAIN = Path(__file__).parent / "fixtures" / "real_spy_0dte_chain_2026_10_07.json"
NOW = SPY_0DTE.now


def _profile(contracts: list[OptionContract], spot: float) -> list[tuple[float, float]]:
    """Return SPY's gamma profile as compute_terrain builds it: rows priced to its option close."""
    product = time_et.option_close_product("SPY")
    priced, _unpriced = contract_inputs(
        contracts, NOW, sessions=time_et.sessions(), product=product
    )
    return compute_gamma_profile(priced, spot)


def _gamma_at(prof: list[tuple[float, float]], price: float) -> float:
    """Return the profile's net GEX at `price`, one inside its strikes."""
    gamma = gamma_at_price(prof, price)
    assert gamma is not None, price
    return gamma


def _strike(c: OptionContract) -> float:
    """Return the contract's strike, as Schwab sent it: every captured contract has one."""
    assert c.strikePrice is not None, c.symbol
    return c.strikePrice


def _one(symbol: str) -> list[tuple[float, float]]:
    """One contract of the real chain alone, its curve at 241 prices within 15% of the price.

    Wide enough that the same-day contract's gamma is exactly 0.0 at both ends.
    """
    chain, spot = spy_0dte_book()
    priced, _unpriced = contract_inputs(
        [c for c in chain if c.symbol == symbol],
        NOW,
        sessions=time_et.sessions(),
        product=time_et.option_close_product("SPY"),
    )
    grid = [spot * (0.85 + 0.30 * i / 240) for i in range(241)]
    return list(zip(grid, _gamma_profile_totals(priced, grid), strict=True))


def _crossings(prof: list[tuple[float, float]], sign: int) -> list[tuple[float, float]]:
    """Return the neighbouring prices between which the profile goes from `sign` to its opposite."""
    return [(p0, p1) for (p0, v0), (p1, v1) in zip(prof, prof[1:]) if v0 * sign > 0 > v1 * sign]


def _spy_priced():
    """Return the real same-day SPY chain's priced rows, valued at its capture time."""
    chain, _spot = spy_0dte_book()
    priced, _unpriced = contract_inputs(
        chain, NOW, sessions=time_et.sessions(), product=time_et.option_close_product("SPY")
    )
    return priced


def _tsla_chain() -> dict:
    """Return Schwab's whole TSLA chain of 2026-10-07 as captured, with its spot and time."""
    name = "real_tsla_complete_chain_2026_10_07.json"
    return json.loads((_REAL_CHAIN.parent / name).read_text(encoding="utf-8"))


def _tsla_priced():
    """Return that TSLA chain's priced rows, valued at its capture time."""
    data = _tsla_chain()
    at = datetime.fromtimestamp(data["ts_utc"], time_et.ET)
    product = time_et.option_close_product("TSLA")
    priced, _unpriced = contract_inputs(
        read_chain(data["chain"]), at, sessions=time_et.sessions(), product=product
    )
    return priced


def _tsla() -> tuple[list[tuple[float, float]], float]:
    """Schwab's whole TSLA chain of 2026-10-07 as its profile, with the spot it came with."""
    spot = float(_tsla_chain()["spot"])
    return compute_gamma_profile(_tsla_priced(), spot), spot


def test_profile_on_real_chain_is_finite_and_spans_spot() -> None:
    """The candidate prices are Schwab's: every strike holding a priced contract, and the price."""
    chain, spot = spy_0dte_book()
    prof = _profile(chain, spot)
    priced = _spy_priced()
    prices = [p for p, _ in prof]
    assert prices == sorted(prices) and {row[0] for row in priced} <= set(prices)
    assert all(math.isfinite(v) for _, v in prof)
    assert prices[0] < spot < prices[-1]
    assert spot in prices, "the curve is computed at the price itself, not read between strikes"


@pytest.mark.parametrize(
    "priced_rows", [_spy_priced, _tsla_priced], ids=["SPY, the same day", "TSLA, every expiry"]
)
def test_a_contracts_gamma_in_the_block_sums_is_the_one_formulas_to_the_last_bit(
    priced_rows,
) -> None:
    """The sums evaluate gamma over blocks of prices in place; each value is the one formula's.

    Each priced contract of a real chain alone, at every strike of that chain: what the sums give
    is norm_pdf(d1) / (S * vt), d1 and vt from d1_vt, numpy's functions in both.
    """
    rows = np.asarray(priced_rows(), dtype=float)
    prices = np.unique(rows[:, 0])
    alone = np.ones(1)
    above_zero = 0
    for row in rows:
        strike, t_years, sigma, rate, dividend = (row[i : i + 1] for i in (0, 3, 4, 6, 7))
        carry = rate - dividend
        d1, vt = d1_vt(prices, strike, t_years, sigma, carry, log=np.log, sqrt=np.sqrt)
        want = (norm_pdf(d1, exp=np.exp) / (prices * vt)).tolist()
        assert bsm_gamma_sums(prices, strike, t_years, sigma, carry, alone) == want, row
        above_zero += sum(g > 0 for g in want)
    assert above_zero > len(rows), "the chain's gammas are numbers above 0, not all 0"


def test_the_sums_of_a_chain_past_one_block_are_each_prices_own_to_the_last_bit() -> None:
    """A chain too large for one block is summed in several; each price's sum is its own.

    INDUCED: TSLA's whole chain 180 times over, 35,280 contracts at its 119 strikes, is past
    GAMMA_BLOCK_ELEMENTS, so the sums are made in two blocks. Each is the sum made for that
    price alone.
    """
    rows = np.tile(np.asarray(_tsla_priced(), dtype=float), (180, 1))
    prices = np.unique(rows[:, 0])
    assert len(prices) * len(rows) > GAMMA_BLOCK_ELEMENTS > len(rows)
    strike, oi, t_years, sigma, rate, dividend = (rows[:, i] for i in (0, 1, 3, 4, 6, 7))
    got = bsm_gamma_sums(prices, strike, t_years, sigma, rate - dividend, oi)
    for i in (0, len(prices) // 2, len(prices) - 1):
        alone = bsm_gamma_sums(prices[i : i + 1], strike, t_years, sigma, rate - dividend, oi)
        assert got[i : i + 1] == alone


def test_the_curve_reaches_as_far_as_the_chain_does() -> None:
    """A level more than 15% from the price is found (operator 2026-11-13: "search every strike").

    Failure this catches: the curve was computed only from 15% under the price to 15% over it,
    a range of the program's own, so a level beyond it read as none. CRWD's whole chain of
    2026-10-07 (tests/real_chains.py), price 269.04: the curve falls to half its value at the
    price at 337.68, 25.5% above it, and the flip stays where the old range also found it.
    """
    chain, held = read_chain(CRWD.chain), time_et.sessions()
    snap = compute_terrain(CRWD.ticker, chain, CRWD.spot, now=CRWD.now, sessions=held)
    priced, _unpriced = contract_inputs(
        chain, CRWD.now, sessions=held, product=time_et.option_close_product(CRWD.ticker)
    )
    curve = compute_gamma_profile(priced, CRWD.spot)  # the curve the levels are read from
    assert curve[0][0] == 45.0 and curve[-1][0] == 350.0  # the chain's strikes
    assert snap.grc is not None and snap.grc > CRWD.spot * 1.15
    assert round(snap.grc, 2) == 337.68
    assert snap.gamma_flip is not None and round(snap.gamma_flip, 1) == 238.1
    # the flip worked out from the raw chain outside the program (Black-Scholes-Merton gamma); the
    # program's curve is computed again between the two strikes it changes sign between, so its
    # crossing is the true one's (measured within 1e-10 of the price)
    assert snap.gamma_flip == pytest.approx(gamma_flip_worked_out(CRWD))


def test_profile_uses_dealer_sign_convention() -> None:
    """Calls add, puts subtract: an all-call book must be positive at every price."""
    chain, spot = spy_0dte_book()
    calls = [c for c in chain if c.putCall == "CALL"]
    assert calls, "fixture must contain calls"
    prof = _profile(calls, spot)
    assert prof and all(v >= 0 for _, v in prof)


def test_flip_is_interpolated_within_the_profile_span() -> None:
    """RC-467: the real chain MUST yield a flip.

    The old `if flip is not None` guard let a flip-always-None regression pass silently while
    asserting nothing. MEASURED on this
    fixture at its capture time: 1 sign crossing, flip = 779.02, inside
    the span. Existence is pinned; the exact value is not (it moves with vol/time inputs) -
    span containment is the invariant.
    """
    chain, spot = spy_0dte_book()
    prof = _profile(chain, spot)
    flip = gamma_flip_from_profile(prof, spot)
    assert flip is not None, (
        "the real fixture chain has a zero crossing (measured flip 779.02); a None flip "
        "here means the profile or crossing detection regressed"
    )
    assert prof[0][0] <= flip <= prof[-1][0]


def test_regime_is_defined_even_when_the_profile_never_crosses_zero() -> None:
    """RC-11: no zero-crossing means no FLIP LEVEL, never an unknown regime.

    A chain whose dealer gamma holds one sign at every price has an unambiguous regime --
    arguably more certain than one with a flip beside spot. Before this was corrected, 20
    of 51 live tickers reported UNAVAILABLE while their gamma was uniformly signed.
    """
    chain, spot = spy_0dte_book()
    prof = _profile(chain, spot)
    assert prof, "real chain must produce a profile"

    at_spot = gamma_at_price(prof, spot)
    assert at_spot is not None and math.isfinite(at_spot)

    # interpolation must sit inside the bracketing profile values
    pts = sorted(prof)
    below = [v for x, v in pts if x <= spot]
    above = [v for x, v in pts if x >= spot]
    if below and above:
        lo, hi = min(below[-1], above[0]), max(below[-1], above[0])
        assert lo - 1e-6 <= at_spot <= hi + 1e-6

    # a strictly one-signed profile (the chain's calls alone) yields no flip but still reports a
    # usable value, halfway between two of its points their mean
    calls = _profile([c for c in chain if c.putCall == "CALL"], spot)
    (p0, v0), (p1, v1) = calls[len(calls) // 2 : len(calls) // 2 + 2]
    assert gamma_flip_from_profile(calls, spot) is None
    assert math.isclose(_gamma_at(calls, (p0 + p1) / 2), (v0 + v1) / 2, rel_tol=1e-9)


def test_gamma_at_price_is_unknown_outside_the_profile() -> None:
    """Past the chain's last strike the curve is not computed: unknown, never its end value."""
    chain, spot = spy_0dte_book()
    prof = _profile(chain, spot)
    assert gamma_at_price(prof, prof[0][0] - 50.0) is None  # below the lowest strike
    assert gamma_at_price(prof, prof[-1][0] + 50.0) is None  # above the highest strike
    assert gamma_at_price(prof, prof[0][0]) == prof[0][1]  # the ends are the profile's own
    assert gamma_at_price(prof, prof[-1][0]) == prof[-1][1]
    assert gamma_at_price([], spot) is None
    # a profile of one price is known at that price alone, as its own value
    (only,) = prof[:1]
    assert gamma_at_price([only], only[0]) == only[1]
    assert gamma_at_price([only], only[0] + 1.0) is None
    assert gamma_at_price(prof, None) is None


def test_flip_detects_positive_to_negative_crossing():
    """Induced: the real chain's calls below 777 and puts above it, its in-the-money half.

    Every captured whole book crosses from negative to positive. This selection is long gamma
    below and short gamma above, a boundary the other way.
    """
    chain, spot = spy_0dte_book()
    half = [
        c for c in chain if (_strike(c) < 777) == (c.putCall == "CALL") and c.strikePrice != 777
    ]
    prof = _profile(half, spot)
    ((below, above),) = _crossings(prof, 1)
    flip = gamma_flip_from_profile(prof, spot)
    assert flip is not None, "the positive-to-negative crossing was missed"
    assert below < flip < above and not _crossings(prof, -1), flip


def test_flip_still_detects_negative_to_positive():
    """The whole real chain crosses once, upward, between its 779 and 780 strikes.

    The curve is computed again between those two strikes, so the two prices the crossing lies
    between are under a cent apart.
    """
    chain, spot = spy_0dte_book()
    prof = _profile(chain, spot)
    ((below, above),) = _crossings(prof, -1)
    flip = gamma_flip_from_profile(prof, spot)
    assert flip is not None and 779.0 <= below < flip < above <= 780.0, flip
    assert above - below < 0.01, (below, above)


def test_flip_picks_the_crossing_nearest_spot():
    """Multi-cross profile: the boundary that governs the trade is the one beside spot.

    Induced: the real chain's puts from 774 to 779 with its calls outside them, which crosses
    down below 774 and up again below 779.
    """
    chain, spot = spy_0dte_book()
    band = [c for c in chain if (774 <= _strike(c) <= 779) == (c.putCall == "PUT")]
    prof = _profile(band, spot)
    ((down_lo, down_hi),) = _crossings(prof, 1)
    ((up_lo, up_hi),) = _crossings(prof, -1)
    near_low = gamma_flip_from_profile(prof, spot=770.0)
    near_high = gamma_flip_from_profile(prof, spot=780.0)
    assert near_low is not None and down_lo < near_low < down_hi < 774, near_low
    assert near_high is not None and 774 < up_lo < near_high < up_hi, near_high
    assert near_low != near_high


def test_flip_none_when_one_signed():
    chain, spot = spy_0dte_book()
    puts = _profile([c for c in chain if c.putCall == "PUT"], spot)
    calls = _profile([c for c in chain if c.putCall == "CALL"], spot)
    assert all(v < 0 for _, v in puts) and gamma_flip_from_profile(puts, spot) is None
    assert all(v > 0 for _, v in calls) and gamma_flip_from_profile(calls, spot) is None
    assert gamma_flip_from_profile([], spot) is None


def test_flip_zero_touching_profile_start_is_the_boundary():
    """A profile that starts at exactly zero has its boundary at the last zero price.

    One same-day contract alone: its gamma is exactly 0.0 far from its strike, so the profile of
    the real 777 call starts and ends with a run of zeros, and the 777 put's the same, negative.
    """
    call, put = _one("SPY   261007C00777000"), _one("SPY   261007P00777000")
    live = [p for p, v in call if v != 0.0]
    last_zero_before = max(p for p, v in call if v == 0.0 and p < live[0])
    first_zero_after = min(p for p, v in call if v == 0.0 and p > live[-1])
    assert gamma_flip_from_profile(call, call[0][0]) == last_zero_before
    assert all(v <= 0 for _, v in put) and gamma_flip_from_profile(put, put[0][0]) == (
        last_zero_before
    )
    # flat zero segments are not crossings
    zeros = [(p, v) for p, v in call if p <= last_zero_before]
    assert len(zeros) > 1 and gamma_flip_from_profile(zeros, call[0][0]) is None
    # segment ENDING at zero still interpolates to the zero point
    ending = gamma_flip_from_profile(call, call[-1][0])
    assert ending is not None and math.isclose(ending, first_zero_after, rel_tol=1e-12)


def test_gsf_sits_between_flip_and_spot_and_grc_mirrors_above():
    """Schwab's whole TSLA book of 2026-10-07: positive at spot, its flip below.

    The floor is where the profile has fallen to half its value at spot, so the two profile
    points around it hold that half between them. Above spot the same holds for the ceiling.
    """
    prof, spot = _tsla()
    out = compute_gamma_support_levels(prof, spot)
    assert out["gsf"] is not None
    flip = gamma_flip_from_profile(prof, spot)
    assert flip is not None and out["gsf"] > flip  # above the flip
    assert flip < out["gsf"] < spot  # between flip and spot
    half = 0.5 * _gamma_at(prof, spot)
    under = max((p, v) for p, v in prof if p < out["gsf"])
    over = min((p, v) for p, v in prof if p > out["gsf"])
    assert under[1] <= half < over[1]
    assert out["grc"] is not None and out["grc"] > spot


def test_grc_found_when_cushion_decays_above_spot():
    """The real TSLA profile rises to a peak above spot, then decays.

    The ceiling lands on the decaying shoulder past the peak (resistance strengthens before it
    exhausts), where the profile has fallen to half its value at spot.
    """
    prof, spot = _tsla()
    out = compute_gamma_support_levels(prof, spot)
    peak = max(prof, key=lambda point: point[1])[0]
    assert out["grc"] is not None and out["grc"] > peak > spot  # beyond the peak/wall
    half = 0.5 * _gamma_at(prof, spot)
    under = max((p, v) for p, v in prof if p < out["grc"])
    over = min((p, v) for p, v in prof if p > out["grc"])
    assert over[1] <= half < under[1]


def test_below_support_state_never_fabricates_a_price():
    """The whole real SPY chain is negative at spot: both levels None."""
    chain, spot = spy_0dte_book()
    prof = _profile(chain, spot)
    assert _gamma_at(prof, spot) < 0
    out = compute_gamma_support_levels(prof, spot)
    assert out["gsf"] is None and out["grc"] is None


def test_unavailable_on_empty_or_bad_inputs():
    prof, spot = _tsla()
    none = {"gsf": None, "grc": None}
    assert compute_gamma_support_levels([], spot) == none
    assert compute_gamma_support_levels(prof, None) == none
    assert compute_gamma_support_levels(prof, -5) == none


def test_the_flip_counts_the_contracts_it_could_not_price():
    """M-10: the served flip counts the contracts it could not price, and says why.

    The profile cannot price a contract with open interest whose volatility Schwab sent as
    -999; one beyond a year runs to Schwab's own expirationDate. The served flip says how
    many were left out and why.
    Real captures of 2026-10-07: NFLX (10:32 ET; PM) -- on 2026-10-16, 100 contracts with open
    interest and a volatility; on 2027-12-17 and 2028-01-21, 585 with a volatility and 8 sent
    -999 -- and $SPX's AM-settled 2027-12-17 expiry (10:37 ET; 288 with open interest).
    """
    fx = Path(__file__).parent / "fixtures"
    nflx = json.loads(
        (fx / "real_nflx_chain_2026_10_07_three_expiries.json").read_text(encoding="utf-8")
    )
    spx = json.loads((fx / "real_spx_chain_2026_10_07_2027_12_17.json").read_text(encoding="utf-8"))
    now = datetime.fromtimestamp(nflx["ts_utc"], time_et.ET)
    nflx_chain = read_chain(nflx["chain"])
    nflx_close = time_et.option_close_product("NFLX")
    held = time_et.sessions()
    priced, unpriced = contract_inputs(nflx_chain, now, sessions=held, product=nflx_close)
    assert (len(priced), unpriced) == (685, {"no_volatility": 8})
    sent_none = [ct for ct in nflx["chain"] if ct["volatility"] == -999 and ct["openInterest"] > 0]
    snap = compute_terrain("NFLX", nflx_chain, nflx["spot"], now=now, sessions=held)
    assert snap.flip_note is not None and snap.flip_note.endswith(
        f"The gamma curve leaves out {len(sent_none)} contracts it cannot price: "
        f"{len(sent_none)} with no volatility."
    ), snap.flip_note
    far = next(ct for ct in nflx["chain"] if ct["expirationDate"].startswith("2028-01-21"))
    assert (
        time_et.time_to_expiry_years(
            far["expirationDate"], now, sessions=held, settlement_type=far["settlementType"]
        )
        == (datetime.fromisoformat(far["expirationDate"]).timestamp() - now.timestamp())
        / time_et.YEAR_SECONDS
    )
    at = datetime.fromtimestamp(spx["ts_utc"], time_et.ET)
    spx_close = time_et.option_close_product("$SPX")
    assert contract_inputs(read_chain(spx["chain"]), at, sessions=held, product=spx_close)[1] == {}
