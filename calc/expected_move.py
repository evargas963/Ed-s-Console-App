"""The expected move: the at-the-money straddle's close, around the prior day's close.

The options market's price of the move to the next expiry is its at-the-money straddle: the call
and the put at the strike nearest the price, added (docs/SOURCES.md apexvol-expected-move: the
straddle is "the market's own number", about 0.8 of the one-standard-deviation move, the
expected range the matrix reads). Each input is Schwab's as sent: the prior day's close (PDC,
calc.liquidity_value_engine.get_previous_day_levels) and the CLOSE_PRICE Schwab's stream pushes
for the call and the put (LEVELONE_OPTIONS, read once by stream_spine.read_streamed; rule 3: a
pushed field is never asked again), of the expiry that settles first on or after the session the
prior close is prior to. So the move and its two levels hold for the whole day.

Schwab moves an option's close to the day's close the next morning, not at the close (recorded
on the stream and on /chains: SPY 2026-12-15 697 and QQQ 632 call and put, Monday 12/14's close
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
class Straddle:
    """The at-the-money call and put of the expiry settling next, as the chain lists them.

    `symbol`: the call's and the put's, in that order; `strike_width`: the distance from
    `strikePrice` to the nearest other listed strike.
    """

    expirationDate: str
    strikePrice: float
    symbol: tuple[str, str]
    strike_width: float

    @property
    def said(self) -> str:
        """Return the straddle in the screen's words: its expiry and strike."""
        return f"the {expiration_text(self.expirationDate)} {strike_text(self.strikePrice)}"


@dataclass(frozen=True)
class ExpectedMove:
    """The expected move of one expiry, at its at-the-money strike, and its two levels.

    `CLOSE_PRICE`: the CLOSE_PRICE Schwab's stream sent of the straddle's call and put, in that
    order; `expected_move`: their sum, the straddle's close; `expected_move_low` and
    `expected_move_high`: the prior close minus and plus it.
    """

    expirationDate: str
    strikePrice: float
    CLOSE_PRICE: tuple[float, float]
    expected_move: float
    expected_move_low: float
    expected_move_high: float

    @property
    def said(self) -> str:
        """Return the move as the screen says it: its size, expiry and straddle."""
        call, put = self.CLOSE_PRICE
        return (
            f"± {price_text(self.expected_move)}: the {expiration_text(self.expirationDate)} "
            f"{strike_text(self.strikePrice)} straddle's close ({price_text(call)} call "
            f"+ {price_text(put)} put)"
        )


#: why there is no expected move, each in the screen's words
NO_EXPIRY = "no expiry settling on or after this session is in the chain"
NO_STRADDLE = "the {expiry} expiry lists no call and put at one strike and another strike beside it"
NO_CLOSE = "Schwab's stream has sent no close of {straddle} {side}"


def _sides(contracts: Sequence[OptionContract]) -> dict[float, tuple[str, str]]:
    """Return each strike's (call symbol, put symbol) where both are listed; standard ones only."""
    calls: dict[float, str] = {}
    puts: dict[float, str] = {}
    for c in contracts:
        if c.strikePrice is None or c.symbol is None or c.nonStandard is not False:
            continue
        if c.putCall == "CALL":
            calls[c.strikePrice] = c.symbol
        elif c.putCall == "PUT":
            puts[c.strikePrice] = c.symbol
    return {k: (calls[k], puts[k]) for k in calls.keys() & puts.keys()}


def straddle(
    by_expiry: Mapping[str | None, Sequence[OptionContract]], prior_close: float, session: date
) -> Straddle | str:
    """Return the at-the-money straddle for `session` around `prior_close`; or why there is none.

    `by_expiry`: the chain's contracts as Schwab sent them, by expirationDate; `session`: the ET
    day `prior_close` is the prior close of. The strike nearest the prior close; of two as near,
    the lower.
    """
    expiry = min(
        (e for e in by_expiry if e is not None and expiration_day(e) >= session),
        key=expiration_day,
        default=None,
    )
    if expiry is None:
        return NO_EXPIRY
    sides = _sides(by_expiry[expiry])
    if len(sides) < 2:
        return NO_STRADDLE.format(expiry=expiration_text(expiry))
    strike = min(sides, key=lambda k: (abs(k - prior_close), k))
    width = min(abs(k - strike) for k in sides if k != strike)
    return Straddle(expiry, strike, sides[strike], width)


def expected_move(
    at: Straddle, call_close: float | None, put_close: float | None, prior_close: float
) -> ExpectedMove | str:
    """Return the expected move of straddle `at` around `prior_close`; or why there is none.

    `call_close`, `put_close`: the CLOSE_PRICE Schwab's stream sent of its call and put; None
    when it has sent none, or none that is a number.
    """
    if call_close is None or put_close is None:
        side = (
            "call and put"
            if call_close is None and put_close is None
            else ("call" if call_close is None else "put")
        )
        return NO_CLOSE.format(straddle=at.said, side=side)
    parity = at.strikePrice + call_close - put_close
    if abs(parity - prior_close) > at.strike_width / 2:
        return (
            f"Schwab's closes of {at.said} call and put are not of the session "
            f"{price_text(prior_close)} closed: put-call parity places their close at "
            f"{price_text(parity)}, more than half a strike width from it"
        )
    move = call_close + put_close
    return ExpectedMove(
        expirationDate=at.expirationDate,
        strikePrice=at.strikePrice,
        CLOSE_PRICE=(call_close, put_close),
        expected_move=move,
        expected_move_low=prior_close - move,
        expected_move_high=prior_close + move,
    )
