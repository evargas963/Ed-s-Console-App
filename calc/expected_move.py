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

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import TypedDict

from numeric_contract import fixed_text, price_text, strike_text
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
        sides = (side for side, sent in (("call", call_close), ("put", put_close)) if sent is None)
        return NO_CLOSE.format(straddle=at.said, side=" and ".join(sides))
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


#: a straddle's price over the one-standard-deviation move it prices: a normal variable's mean
#: absolute deviation, sqrt(2 / pi), the "about 0.8" of docs/SOURCES.md apexvol-expected-move
#: (normal-mean-absolute-deviation; measured 0.81 to 0.85 on SPY 2026-12-21)
STRADDLE_OF_MOVE = math.sqrt(2.0 / math.pi)
SESSION_SHUT = "no regular session is open"
NO_REALIZED = "the newest regular session holds no minute traded"
NOT_OPENED = "Schwab has sent no opening price of {straddle} call and put yet today"
NOT_MARKED = "Schwab has sent no mark of {straddle} call and put"
#: options whose own price is further than this share of their expected move from a price are
#: priced on another one (est., ours, provisional). Measured on the recorded /chains answers
#: of 2026-12-29: SPY, QQQ, IWM and $SPX at most 0.09 while their options traded; $VIX 0.37 to
#: 0.94 (its options are priced on its future)
ELSEWHERE_MOVES = 0.25
PRICED_ELSEWHERE = (
    "{straddle} call and put are priced on {own}, not on {price}: put-call parity places "
    "their own price {moves} of their expected move from it, so their odds are not this "
    "price's"
)


def priced_elsewhere(
    marked: tuple[Straddle, tuple[float | None, float | None]] | str, price: float | None
) -> str | None:
    """Return why the options of `marked` are not priced on `price`; None when they are.

    `marked`: the straddle at the money at `price` and Schwab's MARK of its call and put, or
    why there is none. Their own price is put-call parity's K + C - P (docs/SOURCES.md
    put-call-parity), their expected move the straddle over STRADDLE_OF_MOVE. An index's
    options priced on its future are of the future: the smile they make says nothing of the
    index's odds. None too while the straddle, a mark or the price is not known: what is
    not known is not said to be elsewhere.
    """
    if isinstance(marked, str) or price is None:
        return None
    at, (call, put) = marked
    if call is None or put is None or call + put <= 0:
        return None
    own = at.strikePrice + call - put
    moves = abs(own - price) * STRADDLE_OF_MOVE / (call + put)
    if moves <= ELSEWHERE_MOVES:
        return None
    return PRICED_ELSEWHERE.format(
        straddle=at.said, own=price_text(own), price=price_text(price), moves=fixed_text(moves, 2)
    )


class DayMove(TypedDict):
    """The day's move as it looks now, over the move the options priced at the open (day_move)."""

    #: above 1 the day is running larger than the options priced at the open; below, smaller
    day_move_ratio: float | None
    day_move_ratio_text: str | None
    day_move_reason: str | None
    #: the at-the-money call's and put's opening prices, added; and which straddle, in words
    opening_straddle: float | None
    opening_straddle_text: str | None
    opening_straddle_said: str | None
    #: the at-the-money call's and put's marks now, added
    straddle_now: float | None
    straddle_now_text: str | None


def _added(pair: tuple[float | None, float | None]) -> float | None:
    """Return a call's and a put's prices added; None unless Schwab sent both above 0."""
    call, put = pair
    return call + put if call and put else None


def day_move(
    realized: float | None,
    opened: tuple[Straddle, tuple[float | None, float | None]] | str,
    marked: tuple[Straddle, tuple[float | None, float | None]] | str,
) -> DayMove:
    """Return the day's move as it looks now over the one the options priced at the open.

    `realized`: the stock's realized volatility of the session so far, in dollars a share
    (calc.obligations.realized_move); `opened`: the straddle at the money at the stock's open
    and the OPEN_PRICE Schwab's stream sent of its call and put; `marked`: the straddle at the
    money now and the MARK Schwab's stream sent of its call and put; either a reason when the
    chain gives no straddle. The move so far and the move the options still price are taken
    as uncorrelated, so their variances add (docs/SOURCES.md variance-of-a-sum):
    sqrt(realized^2 + (straddle now / STRADDLE_OF_MOVE)^2) over
    (opening straddle / STRADDLE_OF_MOVE). Schwab sends an OPEN_PRICE of 0 until a
    contract's first trade of the day (measured 2026-12-24, SPY): no opening price. None, with
    why, while any part is not known.
    """
    first = None if isinstance(opened, str) else _added(opened[1])
    now = None if isinstance(marked, str) else _added(marked[1])
    if isinstance(opened, str):
        why = opened
    elif first is None:
        why = NOT_OPENED.format(straddle=opened[0].said)
    elif isinstance(marked, str):
        why = marked
    elif now is None:
        why = NOT_MARKED.format(straddle=marked[0].said)
    else:
        why = NO_REALIZED if realized is None else None
    ratio = (
        None
        if first is None or now is None or realized is None
        else math.hypot(realized, now / STRADDLE_OF_MOVE) / (first / STRADDLE_OF_MOVE)
    )
    said = (
        None
        if first is None or isinstance(opened, str)
        else f"{opened[0].said} call {price_text(opened[1][0])} + put {price_text(opened[1][1])}"
    )
    return {
        "day_move_ratio": ratio,
        "day_move_ratio_text": fixed_text(ratio, 2),
        "day_move_reason": why,
        "opening_straddle": first,
        "opening_straddle_text": price_text(first),
        "opening_straddle_said": said,
        "straddle_now": now,
        "straddle_now_text": price_text(now),
    }
