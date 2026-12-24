"""Chartable key-level engine.

Walls, pins, inflections, support/resistance derived from options exposure structure.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Literal, NamedTuple, TypedDict

import numpy as np

from calc.math_exposure_core import (
    Bucket,
    bs_charm_array,
    bsm_gamma_delta,
    bsm_gamma_sums,
    bucket_metric,
    expiry_years,
    key_level_strikes_with_oi,
    schwab_iv_to_sigma,
    schwab_percent,
    strike_of_largest,
    strike_oi_legs,
)
from numeric_contract import count_text
from option_contract import OptionContract
from time_et import Session

#: one contract's gamma-profile row (profile_row): strike, open interest, multiplier, years
#: to expiry, sigma, side sign, rate, dividend yield
type ProfileRow = tuple[float, float, float, float, float, int, float, float]


class CharmBucket(TypedDict):
    """One strike's charm exposure, delta-shares per day: each side's and the net, +call/-put.

    Each the sum over its contracts that can be priced; None when none with open interest can be
    and one cannot, or when every contract at the strike has settled (compute_charm_by_strike).
    The contracts with time left its sums leave out: `left_out_count`, with open interest above 0
    that cannot be priced from what Schwab sent, holding `left_out_oi` open interest, and
    `not_known`, whose open interest Schwab did not send.
    """

    call_charm: float | None
    put_charm: float | None
    net_charm: float | None
    left_out_count: int
    left_out_oi: float
    not_known: int


#: a side of a strike's charm
type CharmSide = Literal["call_charm", "put_charm"]

# ── Gamma Exposure Profile — net GEX recomputed at hypothetical spot ──
# Every contract's gamma is recomputed at each candidate price; a cumulative sum does NOT
# reproduce the profile (against a real SPY reference chain: corr 0.086, never crosses zero);
# recomputing reproduces the published flip (SPY 745.61, SKHY 124.44).


def compute_charm_by_strike(
    contracts: list[OptionContract],
    spot: float,
    *,
    now: datetime,
    sessions: Mapping[str, Session],
    t_years: float | None = None,
    product: str = "EQO",
) -> dict[float, CharmBucket]:
    """Per-strike CHARM exposure, in delta-shares per day.

    Each contract's time to expiry is expiry_years' at `now` on Schwab's /markets answers
    (`sessions`), unless the caller prices every contract at one horizon (`t_years`).

    Charm exposure is standard institutional practice (SpotGamma, Unusual Whales and
    VannaCharm all publish charm-by-strike alongside GEX), and charm pressure is the
    mechanism attributed to the end-of-day pin: dealers bleeding delta into the close.

    Convention matches net GEX exactly (+call / -put), so a positive net value means the
    dealer book gains delta as time passes, which the dealer hedges by SELLING the underlying
    (a negative net value: losing delta, hedged by buying).

    Units: charm/year * OI * multiplier / 365 -> delta-shares per day.

    Each side is the sum over its contracts that can be priced (AGENTS.md rule 5: every contract
    used), as a leg's gamma is in compute_exposures_by_strike: one that cannot adds nothing, and
    the side is None only when none of its contracts with open interest can be priced and one
    cannot; the net is None only when that holds for both sides together. A contract with open
    interest 0 adds nothing, so a strike whose contracts all have none is 0. A settled one has no
    charm left: a strike whose every contract has settled is kept, None.
    """
    return charm_map(
        charm_terms(contracts, spot, now=now, sessions=sessions, t_years=t_years, product=product)
    )


class CharmTerm(NamedTuple):
    """One contract's charm (charm_terms): its strike, its side, and its exposure.

    `has_time_left`: it is not settled; `charm_exposure`: delta-shares per day, NaN when it
    cannot be priced, None when it adds nothing (open interest 0, or no time left);
    `openInterest`: as Schwab sent it (None: not sent).
    """

    strikePrice: float
    is_call: bool
    has_time_left: bool
    charm_exposure: float | None
    openInterest: float | None


def charm_terms(
    contracts: list[OptionContract],
    spot: float,
    *,
    now: datetime,
    sessions: Mapping[str, Session],
    t_years: float | None = None,
    product: str = "EQO",
) -> list[CharmTerm | None]:
    """Return each contract's charm term, every contract priced once; None: no strike or side.

    charm/year x open interest x multiplier / 365 (compute_charm_by_strike), in the order of
    `contracts`, so any group of them is a charm_map of their terms.
    """
    tte = expiry_years(now, product, sessions)
    terms: list[CharmTerm | None] = []
    priced: list[tuple[int, CharmTerm]] = []  # the terms to price, with their places
    inputs: list[tuple[float, ...]] = []  # their pricing inputs (NaN: it cannot be priced)
    for c in contracts:
        if c.strikePrice is None or c.putCall is None:
            terms.append(None)
            continue
        years = t_years if t_years is not None else tte(c.expirationDate, c.settlementType)
        term = CharmTerm(c.strikePrice, c.putCall == "CALL", years != 0, None, c.openInterest)
        terms.append(term)
        row = None if years == 0 else profile_row(c, years)  # settled: no time left, no charm
        if row is None or row == ZERO_OPEN_INTEREST:  # no contract open: it adds nothing
            continue
        priced.append((len(terms) - 1, term))
        inputs.append(row[1:] if isinstance(row, tuple) else (np.nan,) * 7)
    if inputs:
        oi, mult, years, sigma, sign, rate, dividend = np.array(inputs, float).T
        strike = np.array([term.strikePrice for _i, term in priced], float)
        charm = bs_charm_array(float(spot), strike, years, sigma, sign, rate, dividend)
        exposure = charm * oi * mult / 365.0
        for (i, term), x in zip(priced, exposure.tolist(), strict=True):
            terms[i] = term._replace(charm_exposure=x)
    return terms


def charm_map(terms: Iterable[CharmTerm | None]) -> dict[float, CharmBucket]:
    """Return each strike's charm bucket from its contracts' terms (charm_terms), in their order.

    Every strike of a term kept; each side the sum of its priced terms, as
    compute_charm_by_strike says, with the terms it cannot price counted (CharmBucket).
    """
    out: dict[float, CharmBucket] = {}
    live: set[float] = set()  # the strikes holding a contract with time left
    slot: list[tuple[float, bool, float]] = []  # each term that adds: strike, side, exposure
    for t in terms:
        if t is None:
            continue
        b = out.setdefault(
            t.strikePrice,
            {
                "call_charm": None,
                "put_charm": None,
                "net_charm": None,
                "left_out_count": 0,
                "left_out_oi": 0.0,
                "not_known": 0,
            },
        )
        if t.has_time_left:
            live.add(t.strikePrice)
        if t.charm_exposure is not None:
            slot.append((t.strikePrice, t.is_call, t.charm_exposure))
        if t.charm_exposure is not None and math.isnan(t.charm_exposure):
            if t.openInterest is None:
                b["not_known"] += 1
            else:
                b["left_out_count"] += 1
                b["left_out_oi"] += t.openInterest
    at = {k: i for i, k in enumerate(out)}
    sides = 2 * len(at)
    where = np.array([2 * at[k] + (not call) for k, call, _x in slot], np.int64)
    exposure = np.array([x for _k, _call, x in slot], float)
    known = ~np.isnan(exposure)
    # bincount adds each side's exposures one at a time, in the chain's order (over no exposure it
    # gives integers, so as float)
    added = np.bincount(where[known], weights=exposure[known], minlength=sides)
    sums = added.astype(float).tolist()
    priced = np.bincount(where[known], minlength=sides).tolist()
    unpriced = np.bincount(where[~known], minlength=sides).tolist()
    for i, (k, b) in enumerate(out.items()):
        c, p = 2 * i, 2 * i + 1
        if k in live:
            b["call_charm"] = _priced_sum(sums[c], priced[c], unpriced[c])
            b["put_charm"] = _priced_sum(sums[p], priced[p], unpriced[p])
            b["net_charm"] = _priced_sum(
                sums[c] - sums[p], priced[c] + priced[p], unpriced[c] + unpriced[p]
            )
    return out


def _priced_sum(total: float, priced: int, unpriced: int) -> float | None:
    """Return a sum over the contracts that could be priced: None when none was and one was not."""
    return None if priced == 0 and unpriced > 0 else total


def pick_charm_wall_strikes(
    charm_by_strike: dict[float, CharmBucket],
) -> tuple[float | None, float | None]:
    """(call_charm_wall, put_charm_wall) — strikes of maximum call-side and put-side charm exposure.

    These are the strikes whose delta decay exerts the most mechanical
    pressure into the close.
    """

    def wall(side: CharmSide) -> float | None:
        strike, _charm = strike_of_largest(
            charm_by_strike, lambda b: None if (v := b[side]) is None else abs(v)
        )
        return strike

    return wall("call_charm"), wall("put_charm")


#: why a contract is not priced: the keys of contract_inputs' unpriced counts
ZERO_OPEN_INTEREST = "zero_open_interest"
SETTLED = "settled"
NO_OPEN_INTEREST = "no_open_interest"
INVALID = "invalid"
NO_VOLATILITY = "no_volatility"
NO_EXPIRY = "no_expiry"
NO_RATE = "no_rate"
#: each reason a contract is not priced, as the screen says it after its count (unpriced_note)
UNPRICED_WORDS = {
    SETTLED: "settled",
    NO_OPEN_INTEREST: "with open interest not known",
    INVALID: "with no strike, multiplier or side",
    NO_VOLATILITY: "with no volatility",
    NO_EXPIRY: "with no time to expiry",
    NO_RATE: "with no interest rate or dividend yield",
}


def unpriced_note(unpriced: Mapping[str, int]) -> str | None:
    """Return the sentence saying which contracts a gamma curve left out; None when none.

    `unpriced`: the contracts it could not price, counted by reason (contract_inputs,
    repriced_to_close). Nothing left out disappears silently (AGENTS.md rule 7).
    """
    if not unpriced:
        return None
    reasons = ", ".join(
        f"{count_text(n)} {UNPRICED_WORDS[why]}" for why, n in sorted(unpriced.items())
    )
    total = count_text(sum(unpriced.values()))
    return f"The gamma curve leaves out {total} contracts it cannot price: {reasons}."


def _counted(rows: Iterable[ProfileRow | str]) -> tuple[list[ProfileRow], dict[str, int]]:
    """Return (priced, unpriced): the rows priced, and the others counted by reason.

    A contract with open interest 0 adds nothing to a curve and is not counted.
    """
    priced: list[ProfileRow]
    unpriced: dict[str, int]
    priced, unpriced = [], {}
    for row in rows:
        if isinstance(row, tuple):
            priced.append(row)
        elif row != ZERO_OPEN_INTEREST:
            unpriced[row] = unpriced.get(row, 0) + 1
    return priced, unpriced


def contract_inputs(
    contracts: list[OptionContract],
    now: datetime,
    *,
    sessions: Mapping[str, Session],
    product: str = "EQO",
) -> tuple[list[ProfileRow], dict[str, int]]:
    """(priced, unpriced): the gamma profile's inputs for every contract with open interest.

    Each priced row is the contract's profile_row. They are parsed once for the gamma profile
    (compute_terrain); `unpriced` counts the contracts with open interest the profile could not
    price, by reason.
    """
    tte = expiry_years(now, product, sessions)
    return _counted(profile_row(c, tte(c.expirationDate, c.settlementType)) for c in contracts)


def profile_row(
    c: OptionContract, t_years: float | None, held: float | None = None
) -> ProfileRow | str:
    """One contract's gamma-profile row, or the reason it cannot be priced.

    `held`: the contracts it is priced for in place of its open interest
    (calc.dealer_position); None, its open interest. The row is _contract_inputs' (strike, oi,
    mult, t_years, sigma, sign) and then the contract's rate and dividend yield as decimals:
    Schwab's /chains `interestRate` (OptionChain, docs/schwab/schwab_market_data_api_spec.pdf
    p. 27) and `dividendYield`, percents as sent. A contract sent without either is not priced
    (NO_RATE).
    """
    row = _contract_inputs(c, t_years, c.openInterest if held is None else held)
    rate, dividend = c.interestRate, c.dividendYield
    if isinstance(row, tuple) and rate is not None and dividend is not None:
        return (*row, schwab_percent(rate), schwab_percent(dividend))
    return row if isinstance(row, str) else NO_RATE


def repriced_to_close(
    contracts: list[OptionContract], spot: float, t_close: float
) -> tuple[list[OptionContract], list[ProfileRow], dict[str, int]]:
    """(contracts, priced, unpriced): each contract as if it expired `t_close` years from now.

    Its gamma and delta are the Black-Scholes-Merton ones at that horizon (bsm_gamma_delta, on
    Schwab's volatility, rate and dividend yield as sent), from the row the gamma profile prices
    it by (`priced` and `unpriced`, as contract_inputs'). A contract with no row has neither: not
    known, never Schwab's Greek at its own expiry.
    """
    rows = [profile_row(c, t_close) for c in contracts]
    greeks = (
        bsm_gamma_delta(spot, r[0], *r[3:]) if isinstance(r, tuple) else (None, None) for r in rows
    )
    return (
        [replace(c, GAMMA=g, DELTA=d) for c, (g, d) in zip(contracts, greeks, strict=True)],
        *_counted(rows),
    )


def _contract_inputs(
    c: OptionContract, t_years: float | None, oi: float | None
) -> tuple[float, float, float, float, float, int] | str:
    """(strike, oi, mult, t_years, sigma, sign), or the reason it cannot be priced.

    `oi`: the contracts it is priced for, its open interest or what profile_row was given.
    `t_years` is the contract's INTRADAY time-to-expiry, as its caller took it once
    (calc.math_exposure_core.expiry_years, time_et.time_to_expiry_years) or the horizon it prices at
    (repriced_to_close); None: not known, so the contract is not priced (NO_EXPIRY).
    """
    strike, mult = c.strikePrice, c.multiplier
    if oi == 0:
        return ZERO_OPEN_INTEREST
    if t_years == 0:
        return SETTLED
    if oi is None:
        return NO_OPEN_INTEREST
    if strike is None or strike <= 0 or mult is None or c.putCall is None:
        return INVALID
    sigma = schwab_iv_to_sigma(c.VOLATILITY)
    if sigma is None or sigma <= 0:
        return NO_VOLATILITY
    if t_years is None:
        return NO_EXPIRY
    return strike, oi, mult, t_years, sigma, (1 if c.putCall == "CALL" else -1)


#: the equal steps the curve is computed at between two candidate prices where it changes sign
FLIP_CUTS = 32


def compute_gamma_profile(
    parsed: list[ProfileRow], spot: float | None
) -> list[tuple[float, float]]:
    """Net GEX (per 1% move, dollars) at each candidate price.

    `parsed`: the contracts' priced rows (contract_inputs', or repriced_to_close's). One
    convention for every instrument: +call / -put. The candidate prices are Schwab's own: every
    strike that holds one of those contracts, and the price itself, so the curve reaches as far
    as the chain does. Between two of them where the curve changes sign it is computed again at
    FLIP_CUTS equal steps, twice, so a crossing is placed to a thousandth of the gap between
    two strikes and not read off a straight line across it. Returns [(price, total_gex)]
    ascending. The zero crossing of this curve is the gamma flip.
    """
    if not parsed or spot is None or spot <= 0:
        return []
    grid = sorted({row[0] for row in parsed} | {float(spot)})
    curve = dict(zip(grid, _gamma_profile_totals(parsed, grid), strict=True))
    for _ in range(2):
        prices = sorted(curve)
        inner = [
            p0 + (p1 - p0) * i / FLIP_CUTS
            for p0, p1 in itertools.pairwise(prices)
            if curve[p0] * curve[p1] < 0
            for i in range(1, FLIP_CUTS)
        ]
        curve.update(zip(inner, _gamma_profile_totals(parsed, inner), strict=True))
    return sorted(curve.items())


def expiry_gamma(
    contracts: list[OptionContract],
    now: datetime,
    *,
    sessions: Mapping[str, Session],
    product: str,
    moved: Sequence[ProfileRow] = (),
) -> tuple[dict[float, float], dict[str, int]]:
    """Return one expiry's net gamma if the price were at each of its listed strikes at `now`.

    Its contracts priced as the gamma profile prices them (contract_inputs), with the rows the
    day's trades add to its open interest (`moved`, calc.dealer_position.moved_rows), summed at
    every strike the expiry lists (gamma_at_strikes): the confluence matrix's gamma reading of
    the expiry it shows, at the levels snapshot's valuation instant. Empty with no priced
    contract. With the contracts it could not price, counted by reason.
    """
    parsed, unpriced = contract_inputs(contracts, now, sessions=sessions, product=product)
    return gamma_at_strikes(
        [*parsed, *moved], (c.strikePrice for c in contracts if c.strikePrice is not None)
    ), unpriced


def gamma_at_strikes(parsed: list[ProfileRow], strikes: Iterable[float]) -> dict[float, float]:
    """Net GEX (per 1% move, dollars) of `parsed`'s contracts if the price were at each strike.

    The gamma profile's own sums (_gamma_profile_totals) at the `strikes` listed, a strike
    whose own contracts hold no open interest included: the curve of compute_gamma_profile at
    those prices, without the crossing's refinement. A model (Schwab sends gamma at its own
    price only), one convention: +call / -put. Empty with no priced contract.
    """
    if not parsed:
        return {}
    grid = sorted({float(s) for s in strikes})
    return dict(zip(grid, _gamma_profile_totals(parsed, grid), strict=True))


def _gamma_profile_totals(parsed: list[ProfileRow], grid: list[float]) -> list[float]:
    """Sum over contracts of side_sign * gamma(s) * oi * mult * s^2 * 0.01, per s in grid.

    gamma is the Black-Scholes-Merton gamma with each contract's rate r and dividend yield q as
    Schwab sent them (Hull, Options, Futures and Other Derivatives, ch. 19):
    e^(-qT) * phi(d1) / (s * sigma * sqrt(T)), d1 = (ln(s/K) + (r - q + sigma^2/2) T) /
    (sigma sqrt(T)), summed by bsm_gamma_sums. Every input is a
    positive, finite number (_contract_inputs: a strike above 0, a volatility above 0, a time
    left above 0; a price above 0), so every gamma is a number.
    """
    arr = np.asarray(parsed, dtype=float)
    strike, oi, mult, t_years, sigma, side, rate, dividend = (arr[:, i] for i in range(8))
    weight = side * oi * mult * np.exp(-dividend * t_years)
    sums = bsm_gamma_sums(
        np.asarray(grid, dtype=float), strike, t_years, sigma, rate - dividend, weight
    )
    return [total * s * s * 0.01 for total, s in zip(sums, grid, strict=True)]


def gamma_flip_from_profile(profile: list[tuple[float, float]], spot: float) -> float | None:
    """Interpolated price where net GEX changes SIGN — in either direction.

    Both directions are boundaries; the direction only changes what lies on each side,
    which the caller derives from gamma_at_price at spot.

    When several crossings exist, the one NEAREST SPOT is returned:
    regime is the sign AT spot, so the closest sign change is the boundary that governs
    the move the operator is actually trading.
    """
    crossings: list[float] = []
    for i in range(1, len(profile)):
        (p0, v0), (p1, v1) = profile[i - 1], profile[i]
        if v1 == v0:
            continue
        # v0 == 0 is itself the boundary. The v1==0 side is handled below:
        # v0<0<=v1 / v0>0>=v1 interpolate to p1 when the segment ENDS at zero.
        if v0 == 0:
            crossings.append(p0)
        elif (v0 < 0 <= v1) or (v0 > 0 >= v1):
            crossings.append(_lerp(0.0, v0, v1, p0, p1))
    if not crossings:
        return None
    return min(crossings, key=lambda c: abs(c - spot))


#: Gamma Support Floor / Gamma Resistance Ceiling — construction constants, both ours: Barbon &
#: Buraschi's "Gamma Fragility" (2020) defines no such level or threshold.
#: phi: the support-decay fraction: the level where the dealer stabilization cushion N(s) has
#: decayed to phi of its at-spot value. 0.5 = "half-support".
GSF_PHI = 0.5
#: eps guard: below this fraction of the profile's max |N|, the at-spot cushion is too small
#: for a ratio to mean anything — the regime is effectively at/below zero support and the
#: honest output is no price, not a fabricated one.
GSF_EPS_FRAC = 0.005


def _lerp(x: float, x0: float, x1: float, y0: float, y1: float) -> float:
    """Return y at `x` on the segment (x0, y0)-(x1, y1); y0 on a segment with no width.

    THE one linear interpolation of the profile. Read both ways: the value at a price, and the
    price at a value (the flip, the support and resistance crossings).
    """
    if x1 == x0:
        return y0
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


class GammaSupport(TypedDict):
    """The gamma support floor and resistance ceiling, None when not found."""

    gsf: float | None
    grc: float | None


def compute_gamma_support_levels(
    profile: list[tuple[float, float]],
    spot: float | None,
    *,
    phi: float = GSF_PHI,
    eps_frac: float = GSF_EPS_FRAC,
) -> GammaSupport:
    """Gamma Support Floor (GSF) + Gamma Resistance Ceiling (GRC) — ONE producer.

    On the repriced net-GEX profile N(s) (`compute_gamma_profile`; the SAME materialized
    profile the flip/regime use):

      GSF = the HIGHEST s < spot where N(s) <= phi * N(spot)
      GRC = the LOWEST s > spot where N(s) <= phi * N(spot)

    Both are measured geometry of the modelled profile (dealers taken as long calls, short
    puts); that price holds at them is not tested. When N(spot) <= eps (no cushion at the price),
    or the profile is empty or unusable, both levels are None.
    """
    if not profile or spot is None or spot <= 0:
        return {"gsf": None, "grc": None}
    n_spot = gamma_at_price(profile, float(spot))
    max_abs = max(abs(v) for _, v in profile)
    eps = eps_frac * max_abs if max_abs > 0 else 0.0
    if n_spot is None or n_spot <= eps:
        return {"gsf": None, "grc": None}
    target = phi * n_spot

    gsf: float | None = None
    grc: float | None = None
    # walk DOWN from spot: the FIRST crossing below spot is the highest such s
    below = [(p, v) for p, v in profile if p < spot]
    prev_p, prev_v = float(spot), float(n_spot)
    for p, v in reversed(below):
        if v <= target < prev_v:
            gsf = _lerp(target, v, prev_v, p, prev_p)  # the price where N(s) crosses target
            break
        prev_p, prev_v = p, v
    # walk UP from spot: the FIRST crossing above spot is the lowest such s
    above = [(p, v) for p, v in profile if p > spot]
    prev_p, prev_v = float(spot), float(n_spot)
    for p, v in above:
        if v <= target < prev_v:
            grc = _lerp(target, prev_v, v, prev_p, p)
            break
        prev_p, prev_v = p, v
    return {"gsf": gsf, "grc": grc}


def gamma_at_price(profile: list[tuple[float, float]], price: float | None) -> float | None:
    """Net GEX at `price`, linearly interpolated from the profile.

    None outside the profile (below its lowest price or above its highest): the curve is not
    computed there, so the value is not known.

    The flip is where this value crosses zero, and a chain need not contain such a crossing; the
    regime is not read here but from Schwab's gamma at the price (math_exposure_core.book_net_gex),
    so the two can differ in sign (a model at each price against the gamma Schwab sent at its
    own). GSF and GRC read it (compute_gamma_support_levels). Its sign assumes dealers long
    calls and short puts; who holds which side is not in Schwab's data
    (https://spotgamma.com/what-is-gex-gamma-exposure/). Hedgers long gamma sell rises and buy
    falls, short gamma the opposite: Ni, Pearson and Poteshman, Journal of Financial Economics,
    doi:10.1016/j.jfineco.2004.08.005, where expiration-date clustering turns on NET positioning.
    """
    if not profile or price is None:
        return None
    pts = sorted(profile)
    # a profile of one price is the segment from it to itself
    for (x0, y0), (x1, y1) in zip(pts, pts[1:] or pts, strict=False):
        if x0 <= price <= x1:
            return _lerp(price, x0, x1, y0, y1)
    return None


# ── Max Pain — OI-weighted expiry settlement magnet ────────────────────────────


def compute_max_pain(exposures_by_strike: dict[float, Bucket]) -> float | None:
    """Classic max pain: settlement strike that minimizes total ITM option holder payout.

    For each candidate settlement S on the actual strike grid:
      pain += max(0, S-K)*call_oi(K)*mult + max(0, K-S)*put_oi(K)*mult
    Uses bucket sums call_oi_mult / put_oi_mult (= Σ OI×multiplier per strike).
    """
    if not exposures_by_strike:
        return None
    strikes = key_level_strikes_with_oi(exposures_by_strike)
    if len(strikes) < 2:
        return None
    # Pain over the WHOLE grid or not at all: a strike whose OI is unknown, or whose
    # positive OI carries no contract multiplier, returns None rather than a max pain
    # computed over part of the open interest.
    weights: dict[float, tuple[float, float]] = {}
    for k, b in exposures_by_strike.items():
        legs = strike_oi_legs(b)
        if legs is None:
            return None
        call_oi, put_oi = legs
        call_w = 0.0 if call_oi <= 0 else bucket_metric(b, "call_oi_mult")
        put_w = 0.0 if put_oi <= 0 else bucket_metric(b, "put_oi_mult")
        if call_w is None or put_w is None:
            return None
        weights[float(k)] = (call_w, put_w)

    def _pain_at(settlement: float) -> float:
        pain = 0.0
        for k in strikes:
            call_w, put_w = weights[float(k)]
            if call_w > 0 and settlement > k:
                pain += (settlement - k) * call_w
            if put_w > 0 and settlement < k:
                pain += (k - settlement) * put_w
        return pain

    return min(strikes, key=_pain_at)  # of equal pains, the lowest strike
