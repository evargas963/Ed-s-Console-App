"""The Confluence matrix of one expiry: each strike's readings, its pressure and the heat scales.

Every reading is its producer's, already computed for that expiry: the exposure book
(calc.math_exposure_core), the charm map (calc.math_levels), each side's volatility as Schwab
sent it (side_volatility), the expiry's gamma profile (calc.math_levels.compute_gamma_profile),
the prior day's book of the same expiry and the look-back's readings (calc.option_window). This
module reads them per strike, once, and computes only the pressure near the price
(docs/derived_register.md "Pressure near the price").
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import TypedDict

from calc.liquidity_value_engine import NOT_OPENED
from calc.math_exposure_core import (
    Bucket,
    bucket_metric,
    put_call_volume_ratio,
    strike_oi_legs,
    strike_total_oi,
    strike_total_volume,
    strike_volume_legs,
    total_gex_dollars_at_strike,
)
from calc.math_levels import CharmBucket
from calc.terrain_read import (
    REGIME_NEGATIVE_GAMMA,
    REGIME_POSITIVE_GAMMA,
    REGIME_TEXT,
    REGIME_UNAVAILABLE,
)
from numeric_contract import (
    compact_text,
    count_text,
    dollars_text,
    fixed_text,
    iv_text,
    percent_text,
    price_text,
    share_text,
    signed_count_text,
    signed_text,
    strike_text,
)
from option_contract import OptionContract

#: the one assumption every gamma reading rests on, said once beside it
ASSUMPTION = "the convention: dealers long calls, short puts"
#: the one assumption the hedging flow rests on, said once beside it: each trade's side is read,
#: and the dealers are on the other side of it (docs/SOURCES.md garleanu-pedersen-poteshman-2009)
FLOW_ASSUMPTION = "the convention: the dealers take the other side of each trade"


@dataclass(frozen=True)
class StrikeReadings:
    """One strike's readings of one expiry, each as its producer computed it; None: not known.

    The open interest and volume with their (call, put) legs; the change in open interest since
    the prior day's capture (`oi_new`: the prior day listed no contract at this strike;
    `oi_change_why`: why the change is not known, None when it is or the strike is new); the
    expiry's gamma profile at this strike's price (`gamma_here`); the regular session's touches
    and holds at the strike so far (calc.liquidity_value_engine.visits; None before it has
    begun, with why, `visits_why`); its readings over the look-back window (`look`). Its
    volatility: each side's as Schwab sent it (`iv_legs`, side_volatility), and the
    out-of-the-money side's level and look-back change (`iv`, `iv_change`, out_of_the_money).
    Its gamma exposure two ways: calls less puts on the convention (`net_gex`), and the calls'
    size plus the puts' (`total_gex`, calc.math_exposure_core.total_gex_dollars_at_strike), which
    rests on no convention.
    """

    net_gex: float | None
    total_gex: float | None
    oi: float | None
    oi_legs: tuple[float, float] | None
    oi_change: float | None
    oi_change_legs: tuple[float, float] | None
    oi_new: bool
    oi_change_why: str | None
    dex: float | None
    charm: float | None
    vanna: float | None
    iv_legs: tuple[float | None, ...]
    iv: float | None
    iv_change: float | None
    strike_volume: float | None
    volume_legs: tuple[float, float] | None
    vol_oi: float | None
    pc_vol: float | None
    gamma_here: float | None
    touches: int | None
    holds: int | None
    visits_why: str | None
    look: StrikeLookBack

    @property
    def look_volume(self) -> float | None:
        """Contracts traded at the strike in the look-back, calls and puts."""
        return _sum(self.look.look_volume_legs)

    @property
    def bought_sold(self) -> float | None:
        """Contracts bought less sold at the strike in the look-back (est.)."""
        b, s = self.look.bought, self.look.sold
        return None if b is None or s is None else b - s

    @property
    def bought_sold_est(self) -> float | None:
        """Bought less sold with the unknown contracts' estimated side added (est.)."""
        measured, b, s = self.bought_sold, self.look.est_bought, self.look.est_sold
        return None if measured is None or b is None or s is None else measured + b - s


@dataclass(frozen=True)
class StrikeLookBack:
    """One strike's readings over the look-back window (calc.option_window.strike_look_back).

    `look_volume_legs`: contracts traded in the window, (calls, puts); `iv_change_legs`: each
    side's Schwab volatility now less at the window's start, in vol points, (call, put), a side
    None when not known; `bought`, `sold`, `unknown`:
    contracts, calls and puts together; `flow`: the hedging flow in dollars, with `unpriced`, the
    contracts whose flow is not known; `premium_legs`: the premium traded in the window, in
    dollars, (calls, puts), est. (each rise in a contract's volume priced at its last trade:
    decision T3). Each None when not known. `lowered`: the contracts by which Schwab lowered a
    TOTAL_VOLUME at the strike within the window, 0 with none; above 0, the volume, the sides,
    the flow and the premium are not known (which trades were taken back is not); None when the
    strike was not held.
    """

    look_volume_legs: tuple[float, float] | None
    iv_change_legs: tuple[float | None, ...]
    bought: float | None
    sold: float | None
    unknown: float | None
    flow: float | None
    unpriced: float | None
    premium_legs: tuple[float, float] | None
    lowered: float | None
    #: of `unknown`, the contracts est. bought and est. sold (calc.option_window._estimated)
    est_bought: float | None = None
    est_sold: float | None = None


#: a strike whose contracts the stream did not hold over the whole window: nothing known
NOT_HELD = StrikeLookBack(None, (None, None), None, None, None, None, None, None, None)


def _sum(legs: tuple[float, float] | None) -> float | None:
    return None if legs is None else legs[0] + legs[1]


def _oi_change(
    legs: tuple[float, float] | None, prior: Bucket | None
) -> tuple[float, float] | None:
    """Return today's (call, put) open interest less the prior day's at one strike.

    None when either day's open interest there is not known (a count not reported), or the prior
    day holds no contract at the strike (`prior` None).
    """
    before = None if prior is None else strike_oi_legs(prior)
    if legs is None or before is None:
        return None
    return legs[0] - before[0], legs[1] - before[1]


def _oi_change_why(
    legs: tuple[float, float] | None, prior: Bucket | None, prior_held: bool
) -> str | None:
    """Return why a strike's change in open interest is not known; None when it is, or is new.

    No prior day held; else today's open interest not known at the strike; else the prior
    day's not known there. A strike the prior day listed no contract at is new (`oi_new`).
    """
    if not prior_held:
        return OI_CHANGE_REASON
    if prior is None:
        return None
    if legs is None:
        return OI_TODAY_MISSING
    return None if strike_oi_legs(prior) is not None else OI_PRIOR_MISSING


def readings(
    strike: float,
    bucket: Bucket,
    charm: CharmBucket | None,
    iv_legs: tuple[float | None, ...],
    spot: float,
    gamma_here: float | None,
    prior: Bucket | None,
    prior_held: bool,
    visit: tuple[int, int] | str | None,
    look: StrikeLookBack,
) -> StrikeReadings:
    """Return one strike's readings from its producers' values.

    Each leg's gamma is Schwab's as sent, whatever its sign (AGENTS rule 2). `prior` is the
    prior day's bucket of this strike (None: that day listed no contract here, or no prior day is
    held, `prior_held` False); `visit` its (touches, holds) today, or why there are none
    (calc.liquidity_value_engine.visits; None: the session not open); `look` its readings over
    the look-back (calc.option_window.strike_look_back).
    """
    counted = visit if isinstance(visit, tuple) else None
    oi_legs = strike_oi_legs(bucket)
    volume_legs = strike_volume_legs(bucket)
    oi, volume = strike_total_oi(bucket), strike_total_volume(bucket)
    vanna = bucket_metric(bucket, "net_vanna")
    change = _oi_change(oi_legs, prior)
    return StrikeReadings(
        net_gex=bucket_metric(bucket, "net_gex_1pct"),
        total_gex=total_gex_dollars_at_strike(bucket),
        oi=oi,
        oi_legs=oi_legs,
        oi_change=_sum(change),
        oi_change_legs=change,
        oi_new=prior_held and prior is None,
        oi_change_why=_oi_change_why(oi_legs, prior, prior_held),
        dex=bucket_metric(bucket, "net_dex_dollars"),
        charm=None if charm is None else charm["net_charm"],  # its producer's, as computed
        vanna=None if vanna is None else vanna * spot,
        iv_legs=iv_legs,
        iv=out_of_the_money(iv_legs, strike, spot),
        iv_change=out_of_the_money(look.iv_change_legs, strike, spot),
        strike_volume=volume,
        volume_legs=volume_legs,
        vol_oi=None if oi is None or oi == 0 or volume is None else volume / oi,
        pc_vol=put_call_volume_ratio([bucket]),
        gamma_here=gamma_here,
        touches=None if counted is None else counted[0],
        holds=None if counted is None else counted[1],
        visits_why=visit if isinstance(visit, str) else NOT_OPENED if visit is None else None,
        look=look,
    )


#: the sides of a strike, in the order every (call, put) pair of this module is
SIDES = ("CALL", "PUT")


def has_bid(contract: OptionContract) -> bool:
    """Whether Schwab's BID_PRICE of the contract is above 0: only then is its volatility read.

    A bid of 0 or not sent prices no volatility (Cboe's VIX rule, docs/SOURCES.md
    cboe-vix-methodology); the one test of it, for the level (side_volatility) and for the
    look-back's change (calc.option_window).
    """
    return contract.BID_PRICE is not None and contract.BID_PRICE > 0


def side_volatility(contracts: list[OptionContract]) -> dict[float, tuple[float | None, ...]]:
    """Return each strike's (call, put) volatility: Schwab's VOLATILITY of each side, as sent.

    A side reads "-" (None) when Schwab sent no volatility for it, when its BID_PRICE is 0 or not
    sent (a bid of 0 prices no volatility: Cboe's VIX rule, docs/SOURCES.md cboe-vix-methodology),
    or when two contracts of that side at the strike carry two volatilities (neither is the
    strike's). No blend of the two sides: each is shown as Schwab sent it.
    """
    grouped: dict[float, dict[str, set[float | None]]] = {}
    for c in contracts:
        if c.strikePrice is not None and c.putCall in SIDES:
            sides = grouped.setdefault(float(c.strikePrice), {side: set() for side in SIDES})
            sides[c.putCall].add(c.VOLATILITY if has_bid(c) else None)
    return {
        strike: tuple(next(iter(ivs)) if len(ivs) == 1 else None for ivs in sides.values())
        for strike, sides in grouped.items()
    }


def out_of_the_money(legs: tuple[float | None, ...], strike: float, spot: float) -> float | None:
    """Return the out-of-the-money side's value of a (call, put) pair at `strike`.

    Below the price the put's, above it the call's, at it the mean of both (Cboe's VIX method:
    out-of-the-money puts below the at-the-money strike, calls above, both averaged at it);
    None when that side is not known.
    """
    call, put = legs
    if strike < spot:
        return put
    if strike > spot:
        return call
    return None if call is None or put is None else (call + put) / 2


@dataclass(frozen=True)
class Pressure:
    """A strike's pressure among the strikes near the price (pressure; matrix decision 66).

    `standing_pressure`: the size already at the strike, 0 to 100; `active_pressure`: what is
    trading there in the look-back, 0 to 100; each None when none of its inputs is known there,
    with the names of the inputs it is the mean of (`standing_inputs`, `active_inputs`).
    `order_imbalance`: the look-back's contracts bought less sold over their sum, -1 to 1
    (est.); None when no trade with a known side is held. `ranked_among`: how many strikes the
    scores are ranked among.
    """

    standing_pressure: float | None
    standing_inputs: tuple[str, ...]
    active_pressure: float | None
    active_inputs: tuple[str, ...]
    order_imbalance: float | None
    ranked_among: int


def _oi(r: StrikeReadings) -> float | None:
    return r.oi


def _total_gex(r: StrikeReadings) -> float | None:
    return r.total_gex


def _look_volume(r: StrikeReadings) -> float | None:
    return r.look_volume


#: the standing score's inputs, each its name on screen and the size it ranks: what is already
#: at the strike (decision 66). The gamma's size is the calls' plus the puts' (total GEX), not
#: the size of calls less puts: the net cancels where both sides are large and rests on who is
#: assumed long, so it is no size. On SPY's same-day expiries, 22 sessions to 2026-12-09, the two
#: ranked a strike 30 points or more apart in 26,916 of 89,888 cells
#: (docs/matrix_inputs_study_2026_12_10.txt; operator, message 138)
STANDING_INPUTS: tuple[tuple[str, Callable[[StrikeReadings], float | None]], ...] = (
    ("open interest", _oi),
    ("total GEX", _total_gex),
)
#: the active score's input: what is trading at the strike in the look-back. The premium traded
#: is not one: on the same 22 sessions its rank followed the volume's (median rank correlation
#: 0.92, the same top strike in 6,747 of 8,229 minutes), so it counted one reading twice; it is
#: said beside the volume, in dollars. Nor is the look-back's volatility change: on SPY's
#: 2026-12-08 record its rank changed hands in 264 of 384 minutes, the volume's in 42
#: (Trading/matrix_full_audit_2026_12_09.md)
ACTIVE_INPUTS: tuple[tuple[str, Callable[[StrikeReadings], float | None]], ...] = (
    ("look-back volume", _look_volume),
)


def percentile_ranks(sizes: Mapping[float, float | None]) -> dict[float, float | None]:
    """Return each strike's size as its percentile rank among the known sizes, 0 to 100.

    The share of the other known sizes that are smaller, a tie counting half (the mid-rank), so
    the largest is 100 and the smallest 0 (rank standardisation, docs/SOURCES.md
    aqr-quality-minus-junk): one outsized strike moves no other strike's rank. A size of 0 ranks
    0, never a tie's share: nothing there is no pressure. None where the size is not known, and
    everywhere when fewer than two are (one size has no rank).
    """
    known = [v for v in sizes.values() if v is not None]
    if len(known) < 2:
        return dict.fromkeys(sizes)

    def rank(size: float) -> float:
        if size == 0:
            return 0.0
        below = sum(1 for v in known if v < size)
        same = sum(1 for v in known if v == size)
        return 100.0 * (below + (same - 1) / 2.0) / (len(known) - 1)

    return {strike: None if size is None else rank(size) for strike, size in sizes.items()}


def _scores(
    readings: Mapping[float, StrikeReadings],
    inputs: tuple[tuple[str, Callable[[StrikeReadings], float | None]], ...],
) -> dict[float, tuple[float | None, tuple[str, ...]]]:
    """Return each strike's score, 0 to 100, and the names of the inputs it is the mean of.

    The mean of its inputs' ranks, one equal weight an input, no fitted weights (Dawes 1979); an
    input not known at a strike is left out of its mean and of its names, never counted as 0.
    None, with no names, where none is known.
    """
    ranked = [
        (name, percentile_ranks({s: size(r) for s, r in readings.items()})) for name, size in inputs
    ]
    scores: dict[float, tuple[float | None, tuple[str, ...]]] = {}
    for strike in readings:
        held = [(name, rank) for name, ranks in ranked if (rank := ranks[strike]) is not None]
        mean = sum(rank for _n, rank in held) / len(held) if held else None
        scores[strike] = (mean, tuple(n for n, _r in held))
    return scores


def order_imbalance(look: StrikeLookBack) -> float | None:
    """Return the look-back's order imbalance at a strike: bought less sold over their sum.

    -1 (every sided contract sold) to 1 (every one bought), est. (the side is read, not sent:
    calc.option_window); the contracts with no side are in neither. None when the sides are not
    held or no contract traded with one.
    """
    if look.bought is None or look.sold is None or look.bought + look.sold == 0:
        return None
    return (look.bought - look.sold) / (look.bought + look.sold)


def near_price(
    strikes: list[float], spot: float | None, sigma_root_t: float | None, shown: list[float]
) -> list[float]:
    """Return the strikes the pressure is ranked among: those near the price, ascending.

    The strikes within one implied move of the live price (|ln(K / S)| <= `sigma_root_t`), and
    the rows shown: with no price, no volatility or no time left, the rows shown alone.
    """
    within = (
        []
        if spot is None or not sigma_root_t
        else [k for k in strikes if abs(math.log(k / spot)) <= sigma_root_t]
    )
    return sorted({*within, *shown})


def pressure(matrix: Matrix, near: list[float]) -> dict[float, Pressure]:
    """Return the pressure at each of the strikes `near` the price, ranked among them."""
    readings = {s: matrix.readings[s] for s in near}
    standing, active = _scores(readings, STANDING_INPUTS), _scores(readings, ACTIVE_INPUTS)
    return {
        s: Pressure(*standing[s], *active[s], order_imbalance(r.look), len(near))
        for s, r in readings.items()
    }


def _known_scores(p: Pressure) -> list[float]:
    return [score for score in (p.standing_pressure, p.active_pressure) if score is not None]


def strongest(
    pressures: Mapping[float, Pressure], spot: float | None
) -> tuple[float | None, float | None]:
    """Return the strike of the highest pressure above the price, and at or below it.

    A strike's pressure here is the mean of its scores known; of two equal the nearer the price.
    None on a side with no scored strike, and on both with no price.
    """
    if spot is None:
        return None, None

    def best(side: list[float]) -> float | None:
        scored = [
            (sum(known) / len(known), -abs(s - spot), s)
            for s in side
            if (known := _known_scores(pressures[s]))
        ]
        return max(scored)[2] if scored else None

    return best([s for s in pressures if s > spot]), best([s for s in pressures if s <= spot])


def _side_said(where: str, strike: float | None, pressures: Mapping[float, Pressure]) -> str | None:
    """Return one side's highest-pressure strike in words, each score known; None with none."""
    if strike is None:
        return None
    p = pressures[strike]
    scores = [
        f"{name} {fixed_text(score, 0)}"
        for name, score in (("standing", p.standing_pressure), ("active", p.active_pressure))
        if score is not None
    ]
    return f"{where} {price_text(strike)} ({', '.join(scores)})"


class PressureRecord(TypedDict):
    """What the pressure columns' record says for a ticker: its word and its hover."""

    pressure_record: str
    pressure_record_hover: str


#: the tickers whose same-day expiries' pressure inputs have been measured, each with what was
#: found (operator, messages 133 to 135). SPY: the study of 2026-12-09 over the Recorder's 22
#: sessions of same-day expiries, 2026-11-09 to 2026-12-09 (docs/matrix_inputs_study_2026_12_09.txt:
#: 1,804 strike hits by the visits rule; a hit held when the close 15 minutes on was on the side
#: the price came from; no input's top fifth held more often than the rest, smallest p 0.074),
#: and the scores' inputs as they stand measured on the same sessions on 2026-12-10
#: (docs/matrix_inputs_study_2026_12_10.txt: the total GEX's and the standing score's top fifth
#: held no more often, p 0.485 and 0.225; where the Active score's top strike sits)
MEASURED_RECORDS: dict[str, PressureRecord] = {
    "SPY": {
        "pressure_record": "no edge",
        "pressure_record_hover": (
            "Record: measured on SPY same-day expiries, 22 sessions to 12/09/2026, 1,804 strike "
            "hits. Strikes held 51.7% of the time, arbitrary half-strikes 49.9%. A strike high "
            "on this column's inputs did not hold more often than one low on them. The Active "
            "score mostly says where the price is: its top strike was one of the two nearest "
            "the price in 6,939 of 8,352 minutes. A first read: 10 of the 22 sessions recorded "
            "40 to 70 contracts of the expiry."
        ),
    }
}
#: a ticker or an expiry whose inputs have not been measured
UNMEASURED_RECORD: PressureRecord = {
    "pressure_record": "untested",
    "pressure_record_hover": (
        "Record: not measured for this ticker and expiry. SPY's same-day expiries alone have "
        "been (22 sessions to 12/09/2026)."
    ),
}


def pressure_record(ticker: str, same_day: bool) -> PressureRecord:
    """Return what the record says of the pressure columns of `ticker`'s expiry shown.

    What was measured is a ticker's same-day expiries (`same_day`: the expiry shown expires on
    the session's day); any other expiry of it, and any other ticker, is untested.
    """
    return MEASURED_RECORDS.get(ticker, UNMEASURED_RECORD) if same_day else UNMEASURED_RECORD


def pressure_summary(pressures: Mapping[float, Pressure], spot: float | None) -> str | None:
    """Return the matrix's one line: the highest-pressure strike above the price and below it.

    None when no strike near the price is scored or the price is not known.
    """
    above, below = strongest(pressures, spot)
    said = [
        text
        for text in (
            _side_said("above the price", above, pressures),
            _side_said("at or below it", below, pressures),
        )
        if text is not None
    ]
    return f"Highest pressure {'; '.join(said)}. A size, not a direction." if said else None


@dataclass(frozen=True)
class PressureMark:
    """One side's highest-pressure strike as the price map draws it (pressure_marks).

    `strikePrice`: its strike; `score`: the mean of its scores known, 0 to 100; `side_said`: the
    side and its scores in the summary's words.
    """

    strikePrice: float
    score: float
    side_said: str


def pressure_marks(
    pressures: Mapping[float, Pressure], spot: float | None
) -> tuple[PressureMark, ...]:
    """Return the highest-pressure strike above the price and at or below it, each with its size.

    The strikes `pressure_summary` names (strongest), each with the score it was chosen by; none
    on a side with no scored strike, and none with no price.
    """
    sides = zip(
        ("above the price", "at or below the price"), strongest(pressures, spot), strict=True
    )
    marks: list[PressureMark] = []
    for where, strike in sides:
        said = _side_said(where, strike, pressures)
        if strike is not None and said is not None:
            known = _known_scores(pressures[strike])
            marks.append(PressureMark(strike, sum(known) / len(known), said))
    return tuple(marks)


@dataclass(frozen=True)
class FamilyVote:
    """One family's vote on the kind of move (family_votes).

    `vote`: +1 wider and continuing, -1 calmer and reverting, None not measured; `reading`: the
    number it votes on; `text`: what the family read, as its card says it: its reading and its
    vote, or why it cast none.
    """

    family: str
    vote: int | None
    reading: float | None
    text: str


#: a vote in words: +1 wider and continuing, -1 calmer and reverting
VOTE_WORDS = {1: "votes wider, continuing", -1: "votes calmer, reverting"}
#: what the stock's book and tape card says: the matrix reads neither
NOT_MEASURED = "not measured on the matrix yet"


def _vote_sign(x: float | None) -> int | None:
    """Return the sign a reading votes by: None when it is not known or 0, which cast no vote."""
    return None if x is None or x == 0 else _sign(x)


def _why_none(*readings: tuple[str, float | None]) -> str:
    """Why a family cast no vote: its first reading not known, else its first of 0.

    A reading of 0 is a value and is said as one, never as not known.
    """
    for name, x in readings:
        if x is None:
            return f"{name} is not known"
    return next(f"{name} is 0" for name, x in readings if x == 0)


#: the positioning family's vote by the regime (calc.terrain_read, the one sign of the whole
#: book's net gamma at the price): negative wider and continuing, positive calmer and reverting
_REGIME_VOTE = {REGIME_NEGATIVE_GAMMA: 1, REGIME_POSITIVE_GAMMA: -1, REGIME_UNAVAILABLE: None}
#: the regime of each positioning vote, whose words its card says (REGIME_TEXT)
_VOTE_REGIME = {1: REGIME_NEGATIVE_GAMMA, -1: REGIME_POSITIVE_GAMMA}


def _voted_text(family: str, vote: int, reading: float) -> str:
    """Return what a family that voted read, in words: its reading and its vote."""
    words = VOTE_WORDS[vote]
    if family == "positioning":
        return f"{REGIME_TEXT[_VOTE_REGIME[vote]]} at the price: {words}"
    if family == "option trades":
        side = "with" if vote == 1 else "against"
        return f"Hedging flow {dollars_text(reading)} {side} the look-back's move: {words}"
    return f"At-the-money IV {signed_text(reading, 2)} in the look-back: {words}"


def _family(
    family: str, vote: int | None, reading: float | None, *readings: tuple[str, float | None]
) -> FamilyVote:
    """One family's vote, with its card's words: voted (_voted_text), or why not (_why_none).

    A vote is cast only on a reading that is known (_vote_sign), so a family that voted has one.
    """
    text = (
        _voted_text(family, vote, reading)
        if vote is not None and reading is not None
        else _why_none(*readings)
    )
    return FamilyVote(family, vote, reading, text)


def family_votes(
    positioning: tuple[str, float | None],
    flow: float | None,
    prices: tuple[float | None, float | None],
    atm_iv_change: float | None,
) -> tuple[FamilyVote, ...]:
    """Return each family's vote on the kind of move, one equal vote each (decision 64, O-1).

    Positioning: the regime and the whole book's net gamma at the price it is the sign of
    (calc.terrain_read), negative wider and continuing (the research's read); the gamma says
    why no vote is cast when the regime is unavailable. Option trades: the expiry's hedging
    flow in the look-back with the
    look-back's price move (`prices`: at its start and now; continuing) or against it
    (reverting). Volatility: the expiry's at-the-money volatility rising (wider) or falling
    (calmer) in the look-back. The stock's book and tape are not measured on the matrix: no
    vote. A zero or unknown reading casts none, and its card says which.
    """
    start, now = prices
    move = None if start is None or now is None else now - start
    flow_sign, move_sign = _vote_sign(flow), _vote_sign(move)
    trades = None if flow_sign is None or move_sign is None else flow_sign * move_sign
    regime, gamma_at_price = positioning
    return (
        _family(
            "positioning",
            _REGIME_VOTE[regime],
            gamma_at_price,
            ("the gamma at the price", gamma_at_price),
        ),
        _family(
            "option trades",
            trades,
            flow,
            ("the look-back's hedging flow", flow),
            ("the look-back's price move", move),
        ),
        _family(
            "volatility",
            _vote_sign(atm_iv_change),
            atm_iv_change,
            ("the look-back's at-the-money volatility change", atm_iv_change),
        ),
        FamilyVote("stock book", None, None, NOT_MEASURED),
    )


def expiry_flow(matrix: Matrix) -> float | None:
    """Return the expiry's hedging flow over the look-back: every strike's; None when one is not."""
    flows = [r.look.flow for r in matrix.readings.values()]
    if not flows or any(f is None for f in flows):
        return None
    return sum(f for f in flows if f is not None)


def atm_iv_change(matrix: Matrix, atm: tuple[float, float] | None) -> float | None:
    """Return the expiry's at-the-money volatility change over the look-back.

    The mean of the call's and the put's change at each of the two strikes the levels read the
    expiry's at-the-money volatility at (`atm`, calc.terrain_engine.atm_by_expiry): Cboe's VIX
    method averages both sides at the money; None without that pair or with a change not known.
    """
    if atm is None:
        return None
    changes = [c for s in atm for c in matrix.readings[s].look.iv_change_legs]
    if any(c is None for c in changes):
        return None
    return sum(c for c in changes if c is not None) / len(changes)


@dataclass(frozen=True)
class Matrix:
    """The readings of one expiry's book (build_matrix).

    Every strike's readings, each shaded column's peak, and the listed strikes, ascending.
    """

    readings: dict[float, StrikeReadings]
    peaks: dict[str, float | None]
    strikes: list[float]


def _peak(values: Iterable[object]) -> float | None:
    """Largest absolute value on this expiry: the column's scale."""
    peak = None
    for value in values:
        if not isinstance(value, (int, float)):
            continue
        size = abs(float(value))
        if peak is None or size > peak:
            peak = size
    return peak


class Shades(TypedDict):
    """The number each shaded column's cell is shaded by, against the column's peak."""

    gamma_here: float | None
    net_gex: float | None
    oi: float | None
    oi_change: float | None
    dex: float | None
    charm: float | None
    vanna: float | None
    iv: float | None
    look_volume: float | None
    vol_oi: float | None
    visits: float | None
    bought_sold: float | None
    bought_sold_est: float | None
    pc_vol_lean: float | None
    iv_change: float | None
    flow: float | None


def _shades(r: StrikeReadings) -> Shades:
    """Return the numbers the page shades each column's cell by, against the column's peak.

    The put/call volume shades by 1 - put/call: positive call-heavy, negative put-heavy; the
    look-back's volatility change and hedging flow by their own signed numbers.
    """
    return {
        "gamma_here": r.gamma_here,
        "net_gex": r.net_gex,
        "oi": r.oi,
        "oi_change": r.oi_change,
        "dex": r.dex,
        "charm": r.charm,
        "vanna": r.vanna,
        "iv": r.iv,
        "look_volume": r.look_volume,
        "vol_oi": r.vol_oi,
        "visits": r.touches,
        "bought_sold": r.bought_sold,
        "bought_sold_est": r.bought_sold_est,
        "pc_vol_lean": None if r.pc_vol is None else 1 - r.pc_vol,
        "iv_change": r.iv_change,
        "flow": r.look.flow,
    }


def build_matrix(
    exposures: dict[float, Bucket],
    charm_by_strike: dict[float, CharmBucket],
    ivs: Mapping[float, tuple[float | None, ...]],
    spot: float,
    gamma_profile: Mapping[float, float],
    prior: dict[float, Bucket] | None,
    visits: Mapping[float, tuple[int, int]] | str,
    looks: Mapping[float, StrikeLookBack] | None,
) -> Matrix:
    """Build the readings of one expiry's book.

    `gamma_profile`: the expiry's gamma profile by price (its value at each listed strike);
    `prior`: the prior day's book of the same expiry (None: no prior day held); `visits`: each
    strike's (touches, holds) in today's regular session (empty before it opens); `looks`: each
    strike's readings over the look-back (a strike not in it, or no window: NOT_HELD). The rows
    the page shows are drawn from it (window_rows), and the pressure near the price ranked on it
    (pressure).
    """
    strikes = sorted(float(s) for s in exposures)
    by_strike = {
        s: readings(
            s,
            exposures[s],
            charm_by_strike.get(s),
            ivs.get(s, (None, None)),
            spot,
            gamma_profile.get(s),
            None if prior is None else prior.get(s),
            prior is not None,
            visits if isinstance(visits, str) else visits.get(s),
            NOT_HELD if looks is None else looks.get(s, NOT_HELD),
        )
        for s in strikes
    }
    shades: list[Mapping[str, object]] = [_shades(r) for r in by_strike.values()]
    peaks = {key: _peak(s[key] for s in shades) for key in shades[0]} if shades else {}
    peaks.update(SCORE_PEAKS)
    return Matrix(readings=by_strike, peaks=peaks, strikes=strikes)


def window_rows(matrix: Matrix, shown: list[float], at_the_money: float | None) -> list[MatrixRow]:
    """Return the rows of the strikes `shown`, highest strike first.

    Each cell shades against its whole expiry's peak (the matrix's `peaks`); each side's
    volatility is read against the expiry's at-the-money volatility (`at_the_money`, a percent:
    the levels' own, calc.terrain_engine.atm_by_expiry, the one the card shows).
    """
    return [
        _row(strike, matrix.readings[strike], at_the_money)
        for strike in sorted(shown, reverse=True)
    ]


def under_strike(price: float, strikes: list[float]) -> float | None:
    """Return the lowest listed strike at or above `price`, where a marker sits."""
    at_or_above = [s for s in strikes if s >= price]
    if not at_or_above:
        return None
    return min(at_or_above)


def implied_move(atm_iv_pct: float | None, years: float | None) -> float | None:
    """Return an expiry's one implied move as a share of the price: σ_ATM × √(time left).

    `atm_iv_pct` is the expiry's at-the-money volatility, a percent; `years` its time left. None
    when either is not known.
    """
    return None if atm_iv_pct is None or years is None else atm_iv_pct / 100.0 * math.sqrt(years)


class Distance(TypedDict):
    """A price's distance from the live price: in dollars, and in the expiry's implied moves."""

    distance_text: str | None
    sigma: float | None
    sigma_text: str | None


def distance(price: float, spot: float | None, sigma_root_t: float | None) -> Distance:
    """Return `price`'s distance from the live price `spot`, in dollars and in implied moves.

    In dollars: the price less `spot`, signed. In implied moves (σ): ln(price / spot) over the
    expiry's at-the-money volatility times the square root of its time left (`sigma_root_t`),
    the distance options desks quote because it compares across tickers and expiries (the
    normalised strike, z = ln(K / F) / (σ √T); `Trading/matrix_research_key_levels_2026_11_23.md`).
    It is measured from the live price, the base of the dollar distance beside it, not the
    forward: the two differ by the interest to the expiry, under 0.1 σ for SPY within two months.
    Unknown without a price, or with no volatility or no time left.
    """
    sigma = None if spot is None or not sigma_root_t else math.log(price / spot) / sigma_root_t
    return {
        "distance_text": None if spot is None else signed_text(price - spot, 2),
        "sigma": sigma,
        "sigma_text": None if sigma is None else f"{signed_text(sigma, 1)}σ",
    }


#: how far the price map reaches each side of the live price, in implied moves: the expected
#: range (one move) and room past it for the levels desks watch (operator, message 148)
MAP_REACH_MOVES = 2.5
#: the most prices the map's axis names
MAP_TICKS = 7
#: the steps a chart's axis counts in, times a power of ten (the 1-2-5 series)
_AXIS_STEPS = (1.0, 2.0, 5.0)


@dataclass(frozen=True)
class MapScale:
    """The price map's axis: its two ends, and the expected range drawn on it (map_scale).

    `map_low`, `map_high`: the prices at the map's ends, MAP_REACH_MOVES implied moves each side
    of the live price; `range_low`, `range_high`: one implied move each side of it, the expected
    range.
    """

    map_low: float
    map_high: float
    range_low: float
    range_high: float

    def at_pct(self, price: float) -> float | None:
        """Return where `price` lies along the axis, 0 (low) to 100 (high); None when off it."""
        if not self.map_low <= price <= self.map_high:
            return None
        return 100.0 * (price - self.map_low) / (self.map_high - self.map_low)

    def span_pct(self, low: float, high: float) -> tuple[float, float]:
        """Return where the stretch `low` to `high` starts along the axis and how wide it is.

        Both 0 to 100, the stretch cut at the axis's ends.
        """
        reach = self.map_high - self.map_low
        start = max(low, self.map_low)
        return 100.0 * (start - self.map_low) / reach, 100.0 * (
            min(high, self.map_high) - start
        ) / reach

    def ticks(self) -> list[float]:
        """Return the round prices the axis names: at most MAP_TICKS, in a 1-2-5 step."""
        span, power = (
            self.map_high - self.map_low,
            10.0 ** math.floor(math.log10(self.map_high - self.map_low)),
        )
        step = min(
            s * p
            for p in (power / 10.0, power, power * 10.0)
            for s in _AXIS_STEPS
            if span / (s * p) <= MAP_TICKS
        )
        first = math.ceil(self.map_low / step)
        return [n * step for n in range(first, math.floor(self.map_high / step) + 1)]


def map_scale(
    spot: float | None, sigma_root_t: float | None, reach_moves: float = MAP_REACH_MOVES
) -> MapScale | None:
    """Return the price map's axis around the live price `spot`; None when it has none.

    Each end (`reach_moves` implied moves out) and each edge of the expected range (one) is the
    price that many implied moves from `spot` (spot × e^(±n × `sigma_root_t`)), the measure
    `distance` reads back as nσ, so a level it says is +1.0σ lies on the range's edge. None
    without a price, or with no volatility or no time left.
    """
    if spot is None or not sigma_root_t:
        return None
    reach = reach_moves * sigma_root_t
    return MapScale(
        spot * math.exp(-reach),
        spot * math.exp(reach),
        spot * math.exp(-sigma_root_t),
        spot * math.exp(sigma_root_t),
    )


def at_price(
    rows: list[MatrixRow],
    strikes: list[float],
    spot: float | None,
    sigma_root_t: float | None,
    pressures: Mapping[float, Pressure],
) -> list[ShownRow]:
    """Return the shown rows, each with what is read at the live price.

    Its distance from the live price (`distance`'s, in dollars and in the expiry's implied moves,
    `sigma_root_t`), its pressure among the strikes near that price (`pressures`, pressure; a
    strike not ranked reads "-"), its spot line and its heading. The spot line marks the strike
    the price sits under (the strike the matrix selects first). The matrix is read at the book's
    price. The price itself is not served here: the page draws it from the price row (one
    producer). Pure: the rows given are not changed.
    """
    under = None if spot is None else under_strike(spot, strikes)
    shown: list[ShownRow] = []
    row: MatrixRow
    for row in rows:
        away = distance(row["strikePrice"], spot, sigma_root_t)
        shown.append(
            {
                **row,
                **away,
                **_pressure_cells(pressures.get(row["strikePrice"], NOT_RANKED)),
                "spot_line": row["strikePrice"] == under,
                # the selected strike's heading, whole (AGENTS.md rule 4): its distance only when
                # known, never a sentence with "-" in it (rule 5)
                "heading_said": row["strikePrice_text"]
                if away["distance_text"] is None
                else f"{row['strikePrice_text']} · {away['distance_text']} points from the price",
            }
        )
    return shown


def _absent(value: float | None, words: str) -> str | None:
    if isinstance(value, (int, float)):
        return None
    return words


#: why a side's volatility is "-", said in the cell's reason when both are and on hover when one is
IV_REASON = (
    'A side reads "-" when Schwab sent no volatility for it, when its bid is 0 or not sent (a bid '
    "of 0 prices no volatility), or when two contracts of that side at the strike carry two "
    "volatilities"
)


def _sides_text(
    legs: tuple[float | None, ...], text: Callable[[float | None], str | None]
) -> list[str | None] | None:
    """Return a (call, put) pair's texts, the call's then the put's; a side not known is None.

    The page draws them side by side and a None as "-". None when neither side is known: the
    cell is "-" with its reason.
    """
    if all(v is None for v in legs):
        return None
    return [text(v) for v in legs]


def _skew_text(legs: tuple[float | None, ...], at_the_money: float | None) -> str | None:
    """Return each side's volatility less the at-the-money volatility, in vol points, on hover.

    The industry's skew (docs/SOURCES.md xing-zhang-zhao-2010): None when the at-the-money
    volatility is not known; a side not known is said so, with why.
    """
    if at_the_money is None:
        return None
    call, put = (
        f"{name} not known"
        if v is None
        else f"{name} {iv_text(v)} ({signed_text(v - at_the_money, 2)})"
        for name, v in zip(("call", "put"), legs, strict=True)
    )
    why = f" {IV_REASON}." if None in legs else ""
    return (
        f"Schwab's volatility, and in brackets each less the at-the-money "
        f"{iv_text(at_the_money)}, in vol points: {call} · {put}.{why}"
    )


def _legs_text(legs: tuple[float, float] | None, read: str) -> str | None:
    """Return a sum's parts on hover: the calls' and the puts' count."""
    if legs is None:
        return None
    return f"{read}: calls {count_text(legs[0])} · puts {count_text(legs[1])}"


def _legs_drawn(legs: tuple[float, float] | None) -> list[float] | None:
    """Return a sum's parts as the page draws them side by side: (calls, puts), as Schwab sent.

    None when the parts are not known.
    """
    if legs is None:
        return None
    return list(legs)


#: the gamma profile's sign in the industry's words (decisions 29 and 53, AGENTS rule 17)
GAMMA_WORDS = {-1: "Negative gamma", 0: "Zero gamma", 1: "Positive gamma"}
#: what the hedging does to a move at that sign, on hover
GAMMA_EFFECT = {
    -1: "the hedging accelerates moves",
    0: "the hedging neither accelerates nor dampens moves",
    1: "the hedging dampens moves",
}
OI_CHANGE_REASON = "no prior day's chain is held"
#: why a strike's change in open interest is not known with the prior day held: today's count
#: at the strike not reported, or the prior day's
OI_TODAY_MISSING = "today's open interest is missing"
OI_PRIOR_MISSING = "the prior day's open interest is missing"
NEW_TEXT = "new"


def _sign(value: float) -> int:
    return (value > 0) - (value < 0)


GAMMA_REASON = "no priced contract gives the gamma at this price"
#: why a pressure cell is "-": none of the score's inputs is known at the strike, or the strike
#: has no other strike near the price to be ranked among
STANDING_REASON = "neither open interest nor total GEX is known at this strike to rank"
ACTIVE_REASON = "the look-back's volume is not known at this strike to rank"
IMBALANCE_REASON = "no trade with a known side is held at this strike over the look-back"
#: the scores' and the imbalance's scales, with the columns' peaks: a score is of 100, an
#: imbalance of 1
SCORE_PEAKS = {"standing_pressure": 100.0, "active_pressure": 100.0, "order_imbalance": 1.0}
#: the order imbalance's word by its sign, said before its percent
IMBALANCE_WORDS = {1: "Buying", 0: "Balanced", -1: "Selling"}


class PressureCells(TypedDict):
    """The pressure's three cells: each its number, its words, why it is "-", and its hover."""

    standing_pressure: float | None
    standing_pressure_text: str | None
    standing_pressure_reason: str | None
    standing_pressure_hover: str | None
    active_pressure: float | None
    active_pressure_text: str | None
    active_pressure_reason: str | None
    active_pressure_hover: str | None
    order_imbalance: float | None
    order_imbalance_text: str | None
    order_imbalance_reason: str | None
    order_imbalance_hover: str | None


def _score_hover(
    score: float | None, inputs: tuple[str, ...], among: int, what: str, of: int
) -> str | None:
    """Return a score's hover: what it ranks, among how many strikes, and on which inputs."""
    if score is None:
        return None
    ranked = (
        f"The rank of its one input: {inputs[0]}"
        if of == 1
        else f"The mean rank of {len(inputs)} of {of} inputs: {', '.join(inputs)}"
    )
    return (
        f"{fixed_text(score, 0)} of 100: {what}, ranked among the {among} strikes near the "
        f"price (within one implied move, and the rows shown). {ranked}. A size, not a direction."
    )


#: a strike the pressure is not ranked at: nothing known
NOT_RANKED = Pressure(None, (), None, (), None, 0)


def _pressure_cells(p: Pressure) -> PressureCells:
    """Return a strike's pressure cells; each "-" with why where it is not known."""
    standing, active, imbalance = p.standing_pressure, p.active_pressure, p.order_imbalance
    said, hover = _imbalance_said(imbalance)
    return {
        "standing_pressure": standing,
        "standing_pressure_text": fixed_text(standing, 0),
        "standing_pressure_reason": _absent(standing, STANDING_REASON),
        "standing_pressure_hover": _score_hover(
            standing,
            p.standing_inputs,
            p.ranked_among,
            "the size already at this strike",
            len(STANDING_INPUTS),
        ),
        "active_pressure": active,
        "active_pressure_text": fixed_text(active, 0),
        "active_pressure_reason": _absent(active, ACTIVE_REASON),
        "active_pressure_hover": _score_hover(
            active,
            p.active_inputs,
            p.ranked_among,
            "what is trading at this strike in the look-back",
            len(ACTIVE_INPUTS),
        ),
        "order_imbalance": imbalance,
        "order_imbalance_text": said,
        "order_imbalance_reason": _absent(imbalance, IMBALANCE_REASON),
        "order_imbalance_hover": hover,
    }


def _imbalance_said(imbalance: float | None) -> tuple[str | None, str | None]:
    """Return an order imbalance's cell text and its hover; (None, None) when it is not known."""
    if imbalance is None:
        return None, None
    share = percent_text(100.0 * imbalance)
    return (
        f"{IMBALANCE_WORDS[_sign(imbalance)]} {share}",
        f"Bought less sold is {share} of the contracts traded with a known side in the "
        "look-back. est.: Schwab shows the last trade of each rise in a contract's volume; that "
        "trade's own contracts are read against the middle of the quote in force, one on the "
        "middle is in neither, and the rise's other contracts have no side.",
    )


class GammaCells(TypedDict):
    """The gamma-if-here cell: the sign's words, why it is "-", and the model on hover."""

    gamma_here_text: str | None
    gamma_here_reason: str | None
    gamma_here_hover: str | None


def _gamma_cells(gamma: float | None) -> GammaCells:
    """Return the gamma-if-here cell: the sign's words, the model on hover; "-" with why without."""
    sign = None if gamma is None else _sign(gamma)
    return {
        "gamma_here_text": None if sign is None else GAMMA_WORDS[sign],
        "gamma_here_reason": _absent(gamma, GAMMA_REASON),
        "gamma_here_hover": None
        if sign is None
        else (
            f"Model: the expiry's net gamma if the price were at this strike, "
            f"{dollars_text(gamma)} per 1% move; {GAMMA_EFFECT[sign]} ({ASSUMPTION})."
        ),
    }


class LookCells(TypedDict):
    """The look-back's columns: volume, volatility change, bought less sold, flow and pace.

    Each its words, why it is "-", and its hover.
    """

    volume_text: str | None
    volume_reason: str | None
    volume_hover: str | None
    iv_change_legs: list[float | None]
    iv_change_legs_text: list[str | None] | None
    iv_change_reason: str | None
    iv_change_hover: str | None
    bought_sold_text: str | None
    bought_sold_reason: str | None
    bought_sold_hover: str | None
    flow_text: str | None
    flow_reason: str | None
    flow_hover: str | None
    pace_text: str | None
    pace_reason: str | None
    pace_hover: str | None


class VisitsCells(TypedDict):
    """Today's hits and bounces at the strike: its words, why it is "-", and its hover."""

    visits_text: str | None
    visits_reason: str | None
    visits_hover: str | None


class MatrixRow(Shades, GammaCells, LookCells, VisitsCells):
    """One strike's row of the matrix: each column's words, why it is "-", and its hover.

    `strikePrice` is Schwab's strike of the row's contracts, under its name.
    """

    strikePrice: float
    strikePrice_text: str
    net_gex_text: str | None
    net_reason: str | None
    oi_text: str | None
    oi_reason: str | None
    oi_hover: str | None
    oi_legs: list[float] | None
    volume_legs: list[float] | None
    oi_change_text: str | None
    oi_change_reason: str | None
    oi_change_hover: str | None
    dex_text: str | None
    dex_reason: str | None
    charm_text: str | None
    charm_reason: str | None
    vanna_text: str | None
    vanna_reason: str | None
    iv_legs: list[float | None]
    iv_legs_text: list[str | None] | None
    iv_reason: str | None
    iv_hover: str | None
    pc_vol_text: str | None
    pc_vol_reason: str | None
    vol_oi_text: str | None
    vol_oi_reason: str | None


class ShownRow(MatrixRow, Distance, PressureCells):
    """A shown row: with its distance from the live price, its pressure, spot line and heading."""

    spot_line: bool
    heading_said: str


def _row(strike: float, r: StrikeReadings, at_the_money: float | None) -> MatrixRow:
    """One strike's row of the matrix.

    Each column's text and the number its cell shades by (_shades), against the expiry's peaks;
    where a cell sums parts, its parts on hover. The volatility cells say the call's and the
    put's, as Schwab sent them, each against the at-the-money volatility on hover.
    """
    iv_said = _sides_text(r.iv_legs, iv_text)
    return {
        "strikePrice": strike,
        "strikePrice_text": strike_text(strike),
        **_shades(r),
        **_gamma_cells(r.gamma_here),
        "net_gex_text": dollars_text(r.net_gex),
        "net_reason": _absent(r.net_gex, "net gamma is missing"),
        "oi_text": count_text(r.oi),
        "oi_reason": _absent(r.oi, "open interest is missing"),
        "oi_hover": _legs_text(r.oi_legs, "Open interest"),
        "oi_legs": _legs_drawn(r.oi_legs),
        "volume_legs": _legs_drawn(r.volume_legs),
        "oi_change_text": NEW_TEXT if r.oi_new else signed_count_text(r.oi_change),
        "oi_change_reason": r.oi_change_why,
        "oi_change_hover": _legs_text(r.oi_change_legs, "Change since the prior day"),
        "dex_text": dollars_text(r.dex),
        "dex_reason": _absent(r.dex, "delta exposure is missing"),
        "charm_text": compact_text(r.charm),
        "charm_reason": _absent(r.charm, "charm is missing"),
        "vanna_text": dollars_text(r.vanna),
        "vanna_reason": _absent(r.vanna, "vanna is missing"),
        "iv_legs": list(r.iv_legs),
        "iv_legs_text": iv_said,
        "iv_reason": None if iv_said else IV_REASON,
        "iv_hover": _skew_text(r.iv_legs, at_the_money),
        **_look_cells(r),
        "pc_vol_text": fixed_text(r.pc_vol, 2),
        "pc_vol_reason": _absent(r.pc_vol, _no_ratio(r.volume_legs, NO_CALL_VOLUME, PC_MISSING)),
        "vol_oi_text": fixed_text(r.vol_oi, 2),
        "vol_oi_reason": _absent(r.vol_oi, _no_ratio((r.oi,), NO_OPEN_INTEREST, VOL_OI_MISSING)),
        **_visits_cells(r.touches, r.holds, r.visits_why),
    }


#: why a ratio is "-" over a count of 0, which is a value and no missing count (the shared rules:
#: zero is a value, missing is unknown), and why when a count was not reported
NO_CALL_VOLUME = "no call has traded at this strike today: a ratio over 0 has no value"
NO_OPEN_INTEREST = "open interest is 0 at this strike: a ratio over 0 has no value"
PC_MISSING = "put/call volume is missing"
VOL_OI_MISSING = "volume/open interest is missing"


def _no_ratio(under: tuple[float | None, ...] | None, zero: str, missing: str) -> str:
    """Return why a ratio has no value: `zero` when the count it is over is 0, else `missing`.

    `under`: the counts as held, the one the ratio is over first; None when not reported.
    """
    return zero if under is not None and under[0] == 0 else missing


#: why a look-back reading is "-": a contract at the strike was not held over the whole window
LOOK_REASON = "the stream did not hold every contract at this strike over the whole look-back"
#: what the estimate of the unseen option volume's side rests on (calc.option_window._estimated)
SIDE_ESTIMATE = (
    "est.: the measured contracts, and for those Schwab showed no trade of, the contracts the "
    "quote lost at an unchanged price, at the ask bought and at the bid sold, then the "
    "contract's price move net of the stock's and of its own drift, against its usual size. A "
    "quoted size also falls when an order is cancelled."
)
#: why the flow alone is "-": the chain sent no multiplier (the shares a contract is on) for one
NO_MULTIPLIER = "Schwab's chain sent no multiplier for a contract at this strike"
#: why pace is "-": its baseline, the same time of day over 20 sessions (decision 63), is not held
PACE_REASON = "needs the same time of day over 20 sessions of the record; not held yet"


def _look_reason(look: StrikeLookBack) -> str:
    """Return why a strike's look-back trading is "-": Schwab lowered a volume, or not held."""
    if look.lowered:
        return (
            f"Schwab lowered a contract's volume at this strike by {count_text(look.lowered)} in "
            "the look-back: which trades it took back is not known"
        )
    return LOOK_REASON


def _average_paid(
    paid: tuple[float, float] | None, traded: tuple[float, float] | None
) -> str | None:
    """Return each side's average premium a contract in the look-back, in words (decision T3).

    A side's premium traded over its contracts traded, in dollars a contract; a side with no
    contract traded has no average and is left out. None when the premium is not known or
    neither side traded.
    """
    if paid is None or traded is None:
        return None
    sides = [
        f"{name} {dollars_text(dollars / contracts)}"
        for name, dollars, contracts in zip(("calls", "puts"), paid, traded, strict=True)
        if contracts > 0
    ]
    return f"Average a contract: {' · '.join(sides)}" if sides else None


def _estimate_words(look: StrikeLookBack) -> str:
    """Return what the estimate added to a strike's measured contracts, and the share measured.

    The warning light beside the estimate (operator 2026-12-13): how much of the strike's
    volume is measured, how much estimated and how much still unknown. Empty with no estimate.
    """
    counts = (look.bought, look.sold, look.unknown, look.est_bought, look.est_sold)
    if None in counts:
        return ""
    b, s, u, est_b, est_s = (v for v in counts if v is not None)
    whole = b + s + u
    return (
        f" Of the unknown, est. bought {count_text(est_b)} · est. sold {count_text(est_s)}: "
        f"{share_text((b + s) / whole)} of the contracts measured, "
        f"{share_text((est_b + est_s) / whole)} estimated, "
        f"{share_text((u - est_b - est_s) / whole)} still unknown. " + SIDE_ESTIMATE
    )


def _look_cells(r: StrikeReadings) -> LookCells:
    """Return the look-back's columns: volume, volatility change, bought less sold, flow, pace."""
    look = r.look
    day = _legs_text(r.volume_legs, "Today")
    traded = _legs_text(look.look_volume_legs, "In the look-back")
    unknown_share = None
    b, s, u = look.bought, look.sold, look.unknown
    if b is not None and s is not None and u is not None and b + s + u > 0:
        unknown_share = f"{fixed_text(100.0 * u / (b + s + u), 0)}%"
    changed = _sides_text(look.iv_change_legs, lambda v: signed_text(v, 2))
    paid = look.premium_legs
    premium = (
        None
        if paid is None
        else (
            f"Premium traded {dollars_text(paid[0] + paid[1])} est. (calls "
            f"{dollars_text(paid[0])} · puts {dollars_text(paid[1])}): each rise in a contract's "
            "volume priced at its last trade"
        )
    )
    average = _average_paid(paid, look.look_volume_legs)
    why = _look_reason(look)
    return {
        "volume_text": count_text(r.look_volume),
        "volume_reason": _absent(r.look_volume, why),
        "volume_hover": " · ".join(t for t in (traded, premium, average, day) if t) or None,
        "iv_change_legs": list(look.iv_change_legs),
        "iv_change_legs_text": changed,
        "iv_change_reason": None if changed else LOOK_REASON,
        "iv_change_hover": (
            "The call's and the put's volatility, Schwab's, now less at the look-back's start, in "
            "vol points; the cell shades by the out-of-the-money side's. It moves with the price "
            "too, not only with volatility."
        ),
        "bought_sold_text": signed_count_text(r.bought_sold),
        "bought_sold_reason": _absent(r.bought_sold, why),
        "bought_sold_hover": None
        if unknown_share is None
        else (
            f"Bought {count_text(b)} · sold {count_text(s)} · unknown {count_text(u)} "
            f"({unknown_share}). est.: Schwab shows the last trade of each rise in a contract's "
            "volume; that trade's own contracts are read against the middle of the quote in "
            "force, and one on the middle and the rise's other contracts are unknown."
            + _estimate_words(look)
        ),
        "flow_text": dollars_text(look.flow),
        "flow_reason": _absent(look.flow, why if look.bought is None else NO_MULTIPLIER),
        "flow_hover": None
        if look.flow is None
        else (
            "est.: the stock the look-back's option trades would have the dealers trade, bought "
            "less sold x Schwab's delta x the contract's multiplier x the stock's price "
            f"({FLOW_ASSUMPTION}); "
            f"{count_text(look.unpriced)} contracts with no side, delta or price left out."
        ),
        "pace_text": None,
        "pace_reason": PACE_REASON,
        "pace_hover": None,
    }


def _visits_cells(touches: int | None, holds: int | None, why: str | None) -> VisitsCells:
    """Today's hits and bounces at the strike: "b of h", "none yet" with no hit; else why none."""
    if touches is None or holds is None:
        return {"visits_text": None, "visits_reason": why, "visits_hover": None}
    return {
        "visits_text": "none yet" if touches == 0 else f"{holds} of {touches}",
        "visits_reason": None,
        "visits_hover": (
            f"Today: {touches} hits, {holds} bounced. A hit is a 1-minute bar reaching the "
            "strike from one side, once per approach; it bounced when the close 15 minutes "
            "later is still on that side, so a hit counts once its 15 minutes have passed. A "
            "count, not a forecast."
        ),
    }
