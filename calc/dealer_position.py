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

import numpy as np
from numpy.typing import NDArray

from calc.math_exposure_core import bs_charm_array, bs_vanna_array, expiry_years
from calc.math_levels import ProfileRow, profile_row
from calc.option_window import EST_BOUGHT, EST_SOLD, LookBack
from option_contract import OptionContract
from time_et import Session


def position_changes(
    contracts: Iterable[OptionContract], held: Mapping[str, LookBack]
) -> dict[str, float]:
    """Return, by contract, what the day's trades add to the dealers' side of it (est.).

    In contracts on the convention's own side, as openInterest counts them there: a call the
    customers bought takes from the calls the dealers are long, a put they bought adds to the
    puts the dealers are short. Bought less sold is the measured trades' and the estimated side
    of the rest (calc.option_window.TOTALS). `held`: each contract's record of the day; one with
    none, or whose bought and sold are even, is not in the answer: its open interest stands.
    """
    out: dict[str, float] = {}
    for c in contracts:
        if c.symbol is None or c.symbol not in held or c.putCall is None:
            continue
        totals = held[c.symbol].window_totals
        bought = totals[0] - totals[1] + totals[EST_BOUGHT] - totals[EST_SOLD]
        if bought != 0:
            out[c.symbol] = -bought if c.putCall == "CALL" else bought
    return out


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
