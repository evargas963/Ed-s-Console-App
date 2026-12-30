"""How the day's option trades move the dealers' position from the morning's open interest.

Schwab's openInterest is the contracts open as of the last clearing: it does not move during the
day, while a same-day strike near the price trades many times its open interest (SPY, 2026-12-24
10:29 CT: 3,519,441 contracts within 0.5% of the price against 99,728 open). The dealers' position
now is that open interest on the convention (long calls, short puts) less what their customers
bought today, for the dealers take the other side of each trade (docs/SOURCES.md
garleanu-pedersen-poteshman-2009; operator, message 282). Every amount here is what the trades
add to the same amount of the open interest: a Greek's exposure is a sum over contracts held.

Pure: every function takes its inputs and `now` (AGENTS.md rule 11).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

import numpy as np
from numpy.typing import NDArray

from calc.confluence_composite import NO_SIDE_WITHIN_PCT
from calc.math_exposure_core import bs_charm_array, bs_vanna_array, expiry_years
from calc.math_levels import ProfileRow, profile_row
from calc.option_window import EST_BOUGHT, EST_SOLD, LookBack
from numeric_contract import fixed_text
from option_contract import OptionContract
from time_et import Session

#: the share of option trades whose customer side the rules of
#: calc.option_window.customer_side get right, in percent (docs/SOURCES.md grauer-2026): what
#: is believed of a side a trade's own price and size gave
MEASURED_RIGHT_PCT = 72.30
#: the same of a side estimated over a volume step (calc.option_window.step_totals): no
#: accuracy of it on options is published, so a coin
ESTIMATED_RIGHT_PCT = 50.0


@dataclass(frozen=True)
class SideTrust:
    """How far each part of the day's signed option volume moves the dealers' position (est.).

    `measured`: the contracts whose side a trade's own price and size gave against the quote
    in force; `estimated`: those whose side was estimated over their volume step. Each a gain
    of 0 to 1 (side_gain).
    """

    measured: float
    estimated: float


def side_gain(right_pct: float) -> float:
    """Return how far a side that is right `right_pct` of the time moves a position, 0 to 1.

    2p - 1, the expected true side given the side assigned: a side right half the time says
    nothing (0), one always right counts whole (1); the same shrinkage as prior variance over
    prior variance plus error variance, for a side of +1 or -1 misread 1 - p of the time
    (docs/SOURCES.md grammig-theissen-2003). One wrong more often than right moves nothing:
    its side is not turned over.
    """
    return max(0.0, 2.0 * right_pct / 100.0 - 1.0)


#: how far each part of the day's signed volume is counted: the published share right alone.
#: The mornings' checks (position_check) do not move it (operator's order of 2026-12-30,
#: docs/decisions.md): open interest does not say who bought, so a morning tests the side and
#: the convention together and cannot say which was wrong
SIDE_TRUST = SideTrust(side_gain(MEASURED_RIGHT_PCT), side_gain(ESTIMATED_RIGHT_PCT))


def part_changes(
    contracts: Iterable[OptionContract], held: Mapping[str, LookBack]
) -> tuple[dict[str, float], dict[str, float]]:
    """Return position_changes in its two parts: (the measured sides', the estimated sides').

    Each by contract, on the convention's own side, a contract whose part is even left out.
    """
    measured: dict[str, float] = {}
    estimated: dict[str, float] = {}
    for c in contracts:
        if c.symbol is None or c.symbol not in held or c.putCall is None:
            continue
        totals = held[c.symbol].window_totals
        way = -1.0 if c.putCall == "CALL" else 1.0
        for part, bought in (
            (measured, totals[0] - totals[1]),
            (estimated, totals[EST_BOUGHT] - totals[EST_SOLD]),
        ):
            if bought != 0:
                part[c.symbol] = way * bought
    return measured, estimated


def trusted_changes(
    measured: Mapping[str, float], estimated: Mapping[str, float], trust: SideTrust
) -> dict[str, float]:
    """Return, by contract, what the day's trades add to the dealers' side at their trust.

    Each part of part_changes at its gain (SideTrust), summed; a contract whose sum is 0 is
    not in the answer: its open interest stands.
    """
    out: dict[str, float] = {}
    for part, gain in ((measured, trust.measured), (estimated, trust.estimated)):
        for symbol, change in part.items():
            out[symbol] = out.get(symbol, 0.0) + gain * change
    return {symbol: change for symbol, change in out.items() if change != 0}


def on_no_side(
    changes: Mapping[str, float], settling: Iterable[OptionContract], spot: float
) -> dict[str, float]:
    """Return `changes` with the settling expiry's puts near the price taken off every side.

    `settling`: the contracts of the expiries that settle at the next close; `spot`: the
    price. The convention has the dealers short every put open this morning. Of same-day S&P
    index options the published record shows the reverse near the price: customers hold them
    short on average, so the market makers are long them, and it is far from the price that
    the customers are long (docs/SOURCES.md adams-2026). That is one index's average on one
    exchange, so these puts are not turned over but counted as a side right half the time is,
    at nothing (side_gain): the change that takes a put's open interest away. The day's trades
    in them still count, each at its trust. Est.; every other put stays on the convention.
    """
    taken_off = {
        c.symbol: -c.openInterest
        for c in settling
        if c.symbol is not None
        and c.putCall == "PUT"
        and c.openInterest
        and c.strikePrice is not None
        and 100.0 * abs(c.strikePrice / spot - 1.0) <= NO_SIDE_WITHIN_PCT
    }
    return trusted_changes(changes, taken_off, WHOLE)


def trusted_net(
    sided: tuple[float, float, float], estimated: tuple[float, float], trust: SideTrust
) -> float | None:
    """Return a strike side's contracts bought less sold, each part at its trust (est.).

    `sided`: the contracts bought, sold and of no side by a trade's own price; `estimated`:
    of those with no side, the contracts estimated bought and sold over their volume step
    (calc.option_window.leg_totals, leg_estimates). Each part at its gain, as
    trusted_changes counts the day's: a part of no trust adds nothing. None when neither part
    has any: the sides then say nothing, which is not a net of 0.
    """
    if trust.measured == 0 and trust.estimated == 0:
        return None
    bought, sold, _unknown = sided
    est_bought, est_sold = estimated
    return trust.measured * (bought - sold) + trust.estimated * (est_bought - est_sold)


#: both parts of the day's signed volume counted whole: the day's trades as estimated
WHOLE = SideTrust(1.0, 1.0)


def position_changes(
    contracts: Iterable[OptionContract], held: Mapping[str, LookBack]
) -> dict[str, float]:
    """Return, by contract, what the day's trades add to the dealers' side of it (est.).

    In contracts on the convention's own side, as openInterest counts them there: a call the
    customers bought takes from the calls the dealers are long, a put they bought adds to the
    puts the dealers are short. Bought less sold is the measured trades' and the estimated side
    of the rest (calc.option_window.TOTALS), the two parts of part_changes summed whole.
    `held`: each contract's record of the day; one with none, or whose bought and sold are
    even, is not in the answer: its open interest stands.
    """
    return trusted_changes(*part_changes(contracts, held), WHOLE)


#: how far the dealers' positions are trusted, in words (est.): SIDE_TRUST and on_no_side
TRUST_WORDS = (
    "dealer positions, the session's option trades move them at "
    f"{fixed_text(100.0 * SIDE_TRUST.measured, 0)}% of their size where the trade's own price "
    f"gave the side and {fixed_text(100.0 * SIDE_TRUST.estimated, 0)}% where the side was "
    "estimated over a volume step (2p - 1 at a share right p: "
    f"{fixed_text(MEASURED_RIGHT_PCT, 2)}% published and a coin); that dealers are long the "
    "calls and short the puts open this morning is an assumption taken whole, but for the puts "
    f"within {fixed_text(NO_SIDE_WITHIN_PCT, 0)}% of the price on the expiry that settles "
    "next, counted on no side: the published record of S&P index options has the dealers long "
    "those on average, not short"
)


class PositionMark(TypedDict):
    """One strike of an expiry at a session's close, kept for the next morning's check.

    What the day's trades were estimated to add to the dealers' side of it
    (`position_change`, contracts, est.), and the open interest of its contracts that
    morning (`strike_open_interest`: Schwab's openInterest summed), to be checked against
    the next morning's open interest (position_check).
    """

    expirationDate: str
    strikePrice: float
    position_change: float
    strike_open_interest: float


class PositionCheck(TypedDict):
    """A morning's check of the session before, by its strikes.

    Of its strikes whose estimated change and real change in open interest were both not 0
    (`strikes_checked`), those of one sign (`strikes_matched`).
    """

    strikes_checked: int
    strikes_matched: int


def _strike_open_interest(contracts: Iterable[OptionContract]) -> dict[tuple[str, float], float]:
    """Return each (expirationDate, strikePrice)'s open interest: its contracts' summed.

    A strike with a contract whose openInterest Schwab did not send is left out: not known.
    """
    held: dict[tuple[str, float], list[float | None]] = {}
    for c in contracts:
        if c.expirationDate is not None and c.strikePrice is not None:
            held.setdefault((c.expirationDate, c.strikePrice), []).append(c.openInterest)
    return {
        key: sum(sent)
        for key, each in held.items()
        if len(sent := [oi for oi in each if oi is not None]) == len(each)
    }


def position_marks(
    contracts: Iterable[OptionContract], changes: Mapping[str, float]
) -> list[PositionMark]:
    """Return each strike the day's trades moved, as kept for the next morning's check (est.).

    `changes`: position_changes of `contracts`. A strike's change is its contracts' summed; one
    whose changes sum to 0, or whose open interest is not known, is left out.
    """
    chain = list(contracts)
    moved: dict[tuple[str, float], float] = {}
    for c in chain:
        change = None if c.symbol is None else changes.get(c.symbol)
        if change is not None and c.expirationDate is not None and c.strikePrice is not None:
            key = (c.expirationDate, c.strikePrice)
            moved[key] = moved.get(key, 0.0) + change
    open_interest = _strike_open_interest(chain)
    return [
        {
            "expirationDate": key[0],
            "strikePrice": key[1],
            "position_change": change,
            "strike_open_interest": open_interest[key],
        }
        for key, change in sorted(moved.items())
        if change != 0 and key in open_interest
    ]


def position_check(
    marks: Iterable[PositionMark], contracts: Iterable[OptionContract]
) -> PositionCheck:
    """Return the morning's check of `marks` against the open interest `contracts` now carry.

    Schwab's openInterest moves once a day, to the last clearing's. A strike is checked when it
    is still listed with its open interest known, and both its estimated change and its real
    change (the open interest now less the mark's) are not 0; it matches when the two have one
    sign. A necessary check, not a proof: it cannot tell a trade that opened from one that closed.
    """
    now = _strike_open_interest(contracts)
    checked = matched = 0
    for mark in marks:
        key = (mark["expirationDate"], mark["strikePrice"])
        if key not in now:
            continue
        real = now[key] - mark["strike_open_interest"]
        if real == 0:
            continue
        checked += 1
        matched += (real > 0) == (mark["position_change"] > 0)
    return {"strikes_checked": checked, "strikes_matched": matched}


@dataclass(frozen=True)
class Valuation:
    """What a book is priced at: the price, the instant, Schwab's hours and the option product."""

    computed_spot: float
    valued_at: datetime
    sessions: Mapping[str, Session]
    option_product: str


def moved_rows(
    contracts: Iterable[OptionContract], changes: Mapping[str, float], at: Valuation
) -> list[ProfileRow]:
    """Return the priced row of each contract the day's trades moved, for the contracts moved.

    Each is calc.math_levels.profile_row for the change in place of the open interest, so the
    gamma profile sums it beside the open interest's rows (calc.math_levels.expiry_gamma). One it
    cannot price adds nothing, as in the open interest's own sum, whose note counts it.
    """
    years = expiry_years(at.valued_at, at.option_product, at.sessions)
    rows = (
        profile_row(c, years(c.expirationDate, c.settlementType), changes[c.symbol])
        for c in contracts
        if c.symbol is not None and c.symbol in changes
    )
    return [row for row in rows if isinstance(row, tuple)]


#: one value of each contract, in the rows' order
type Column = NDArray[np.float64]


def _by_strike(
    rows: list[ProfileRow],
    exposure: Callable[[Column, Column, Column, Column, Column, Column], Column],
) -> dict[float, float]:
    """Return the sum by strike of `exposure` over the rows' columns, calls plus, puts minus."""
    if not rows:
        return {}
    strike, held, mult, years, sigma, side, rate, dividend = np.array(rows, float).T
    each = side * held * mult * exposure(strike, years, sigma, side, rate, dividend)
    out: dict[float, float] = {}
    for k, v in zip(strike.tolist(), each.tolist(), strict=True):
        out[k] = out.get(k, 0.0) + v
    return out


def charm_change(
    contracts: Iterable[OptionContract], changes: Mapping[str, float], at: Valuation
) -> dict[float, float]:
    """Return what the trades add to each strike's net charm, delta-shares a day."""
    return _by_strike(
        moved_rows(contracts, changes, at),
        lambda k, years, sigma, side, r, q: (
            bs_charm_array(at.computed_spot, k, years, sigma, side, r, q) / 365.0
        ),
    )


def vanna_change(
    contracts: Iterable[OptionContract], changes: Mapping[str, float], at: Valuation
) -> dict[float, float]:
    """Return what the trades add to each strike's net vanna, dollars per vol point."""
    return _by_strike(
        moved_rows(contracts, changes, at),
        lambda k, years, sigma, _side, r, q: (
            bs_vanna_array(at.computed_spot, k, years, sigma, r, q) * 0.01 * at.computed_spot
        ),
    )


def gamma_at_spot_change(
    contracts: Iterable[OptionContract], changes: Mapping[str, float], spot: float
) -> float:
    """Return what the trades add to the net gamma at the price `spot`, dollars per 1% move.

    Schwab's GAMMA as sent, as the open interest's sum reads it
    (calc.math_exposure_core.book_net_gex); a contract with no GAMMA or multiplier adds nothing.
    """
    return sum(
        (1.0 if c.putCall == "CALL" else -1.0)
        * changes[c.symbol]
        * c.GAMMA
        * c.multiplier
        * spot
        * spot
        * 0.01
        for c in contracts
        if c.symbol is not None
        and c.symbol in changes
        and c.GAMMA is not None
        and c.multiplier is not None
    )
