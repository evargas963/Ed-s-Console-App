"""The expected move: the at-the-money straddle's close, around the prior day's close.

The options market's price of the move to the next expiry is its at-the-money straddle: the call
and the put at the strike nearest the price, added (docs/SOURCES.md apexvol-expected-move: the
straddle is "the market's own number", about 0.8 of the one-standard-deviation move, the
expected range the matrix reads). Each input is Schwab's as sent: the prior day's close (PDC,
calc.liquidity_value_engine.get_previous_day_levels) and each contract's `closePrice` on /chains,
of the expiry that settles first on or after the session the prior close is prior to. So the
move and its two levels hold for the whole day, and a restart reads the same.

Schwab moves an option's `closePrice` to the day's close the next morning, not at the close
(recorded: SPY 2026-12-16 700 call and put, Friday 12/11's close from Sat 04:07 CT, Monday's
from Tue 06:30 CT), and the prior close moves when the session does. A close of one day beside a
price of another is no expected move: the closes' own close, put-call parity's K + C - P
(docs/SOURCES.md put-call-parity), must be within half a strike width of the prior close, or
there is none, and why is said.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from numeric_contract import price_text, strike_text
from option_contract import OptionContract
from time_et import expiration_day, expiration_text


@dataclass(frozen=True)
class ExpectedMove:
    """The expected move of one expiry, at its at-the-money strike, and its two levels.

    `call_close`, `put_close`: Schwab's closePrice of the call and the put at `strikePrice`;
    `expected_move`: their sum, the straddle's close; `expected_move_low` and
    `expected_move_high`: the prior close minus and plus it.
    """

    expirationDate: str
    strikePrice: float
    call_close: float
    put_close: float
    expected_move: float
    expected_move_low: float
    expected_move_high: float

    @property
    def said(self) -> str:
        """Return the move as the screen says it: its size, expiry and straddle."""
        return (
            f"± {price_text(self.expected_move)}: the {expiration_text(self.expirationDate)} "
            f"{strike_text(self.strikePrice)} straddle's close ({price_text(self.call_close)} call "
            f"+ {price_text(self.put_close)} put)"
        )


#: why there is no expected move, each in the screen's words
NO_EXPIRY = "no expiry settling on or after this session is in the chain"
NO_STRADDLE = "Schwab sent no close for a call and a put at one strike of the {expiry} expiry"


def _closes(contracts: Sequence[OptionContract]) -> dict[float, tuple[float, float]]:
    """Return each strike's (call close, put close), where Schwab sent both; standard ones only."""
    calls: dict[float, float] = {}
    puts: dict[float, float] = {}
    for c in contracts:
        if c.strikePrice is None or c.closePrice is None or c.nonStandard is not False:
            continue
        if c.putCall == "CALL":
            calls[c.strikePrice] = c.closePrice
        elif c.putCall == "PUT":
            puts[c.strikePrice] = c.closePrice
    return {k: (calls[k], puts[k]) for k in calls.keys() & puts.keys()}


def _nearest(strikes: Sequence[float], price: float) -> float:
    """Return the strike nearest `price`; of two as near, the lower."""
    return min(strikes, key=lambda k: (abs(k - price), k))


def _width(strikes: Sequence[float], strike: float) -> float | None:
    """Return the distance from `strike` to the nearest other strike; None with no other."""
    return min((abs(k - strike) for k in strikes if k != strike), default=None)


def expected_move(
    by_expiry: Mapping[str | None, Sequence[OptionContract]], prior_close: float, session: date
) -> ExpectedMove | str:
    """Return the expected move around `prior_close` for `session`; or why there is none.

    `by_expiry`: the chain's contracts as Schwab sent them, by expirationDate; `session`: the ET
    day `prior_close` is the prior close of.
    """
    expiry = min(
        (e for e in by_expiry if e is not None and expiration_day(e) >= session),
        key=expiration_day,
        default=None,
    )
    if expiry is None:
        return NO_EXPIRY
    closes = _closes(by_expiry[expiry])
    if not closes:
        return NO_STRADDLE.format(expiry=expiration_text(expiry))
    strikes = sorted(closes)
    strike = _nearest(strikes, prior_close)
    call, put = closes[strike]
    parity = strike + call - put
    width = _width(strikes, strike)
    if width is None or abs(parity - prior_close) > width / 2:
        return (
            f"Schwab's closes of the {expiration_text(expiry)} expiry are not of the session "
            f"{price_text(prior_close)} closed: put-call parity places their close at "
            f"{price_text(parity)}, more than half a strike width from it"
        )
    move = call + put
    return ExpectedMove(
        expirationDate=expiry,
        strikePrice=strike,
        call_close=call,
        put_close=put,
        expected_move=move,
        expected_move_low=prior_close - move,
        expected_move_high=prior_close + move,
    )
