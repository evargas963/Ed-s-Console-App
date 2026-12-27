"""Order flow imbalance at a stock's best bid and ask, and the price's response to it.

The imbalance is Cont, Kukanov and Stoikov's (docs/SOURCES.md, cont-kukanov-stoikov-2014): between
two observations of the best quote, what was added to the bid and taken from the ask, less what was
taken from the bid and added to the ask, in shares. Schwab sends the best bid and ask with their
sizes (LEVELONE_EQUITIES); it sends no imbalance, so it is computed here, once.

Pure: each function takes its inputs and `now_ms`; none reads a clock.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from math import isfinite
from typing import NamedTuple, TypedDict

from numeric_contract import fixed_text, signed_dollars_text
from option_contract import StreamedTop

#: the seconds of quote steps the imbalance now is read over
NOW_WINDOW_SEC = 60.0
#: the seconds of intervals the response now is fitted over: the paper's own half hour (its
#: section 3.2, each half-hour subsample). Over a minute the line has 6 points: SPY's crossed
#: its usual 51 times an hour on 2026-12-24, 3 times over the half hour
RESPONSE_WINDOW_SEC = 1800.0
#: the seconds of one interval of net flow: the paper's own (docs/SOURCES.md
#: cont-kukanov-stoikov-2014), over which it fits a price's moves on their net flows
INTERVAL_SEC = 10.0
#: the dollars of net flow a response is said per
RESPONSE_PER_DOLLARS = 1_000_000.0

NO_QUOTES = "Schwab has sent no change of this ticker's best bid and ask in the last minute"
NO_PRICE = "no live price is held"
EVEN = "no 10 seconds of the last half hour had a net flow: none to respond to"
NO_INTERVALS = "no whole 10 seconds of quote changes with a net flow yet today"
NO_USUAL_MOVE = "the price has not moved with the flow over today's 10-second intervals"


class QuoteStep(NamedTuple):
    """One change of a stock's best quote: Schwab's time of it, its imbalance, the mid after it."""

    QUOTE_TIME_MILLIS: float
    #: shares: positive, the bid gained or the ask lost (buyers press)
    quote_imbalance: float
    mid: float


class FlowInterval(NamedTuple):
    """INTERVAL_SEC of a stock's quote steps: its net imbalance and the mid at its ends."""

    flow_interval: int
    net: float
    first_mid: float
    last_mid: float


def middle(bid: float, ask: float) -> float:
    """Return the middle of a best bid and ask: the one reading of it."""
    return (bid + ask) / 2.0


def quote_step(before: StreamedTop, top: StreamedTop) -> QuoteStep | None:
    """Return the step from the best quote `before` to `top`; None when either is not whole.

    A quote of no size on either side is no order to trade with: Schwab sends an index's so,
    and an index has no order flow, never an even one. A bid at a higher price adds its whole
    size, at a lower price takes the old size whole, at the same price adds the change in size;
    the ask mirrored (the paper's section 2.1).
    """
    bid, ask, bid_size, ask_size = top.BID_PRICE, top.ASK_PRICE, top.BID_SIZE, top.ASK_SIZE
    was_bid, was_ask = before.BID_PRICE, before.ASK_PRICE
    was_bid_size, was_ask_size = before.BID_SIZE, before.ASK_SIZE
    if (
        top.QUOTE_TIME_MILLIS is None
        or bid is None
        or ask is None
        or bid_size is None
        or ask_size is None
        or was_bid is None
        or was_ask is None
        or was_bid_size is None
        or was_ask_size is None
        or bid_size == ask_size == 0
    ):
        return None
    imbalance = (
        (bid >= was_bid) * bid_size
        - (bid <= was_bid) * was_bid_size
        - (ask <= was_ask) * ask_size
        + (ask >= was_ask) * was_ask_size
    )
    return QuoteStep(top.QUOTE_TIME_MILLIS, float(imbalance), middle(bid, ask))


def interval_at(ms: float) -> int:
    """Return the interval `ms` is in: whole INTERVAL_SEC since the epoch."""
    return int(ms // (INTERVAL_SEC * 1000.0))


def interval_with(last: FlowInterval | None, step: QuoteStep) -> FlowInterval:
    """Return the interval `step` is in, by Schwab's time of it, with the step added.

    `last`: the newest interval held, or None. The step's own when it is `last`: its net with
    the step's, ending at the step's mid. A new one otherwise: it begins at the mid the one
    before ended at, so a move between two intervals is in the later one.
    """
    interval = interval_at(step.QUOTE_TIME_MILLIS)
    if last is not None and last.flow_interval == interval:
        return FlowInterval(interval, last.net + step.quote_imbalance, last.first_mid, step.mid)
    first = step.mid if last is None else last.last_mid
    return FlowInterval(interval, step.quote_imbalance, first, step.mid)


class QuoteFlow(TypedDict):
    """A stock's order flow imbalance now and the price's response to it (quote_flow)."""

    # Provisional extra move, in dollars per share, conditional on one more interval
    # of persistent quote pressure. The price already paid is excluded.
    pressure_move: float | None
    pressure_reason: str | None
    #: the dollars a minute of net imbalance at the best quotes: positive, buyers press
    quote_flow: float | None
    quote_flow_text: str | None
    #: its bar from the gauge's middle: where it starts and how wide it is, 0 to 100
    quote_flow_from_pct: float | None
    quote_flow_width_pct: float | None
    quote_flow_reason: str | None
    #: the price's move per share of that flow now, over the same over today's intervals
    price_response: float | None
    price_response_text: str | None
    #: both in cents per RESPONSE_PER_DOLLARS, in words
    price_response_hover: str | None
    price_response_reason: str | None
    #: whether the flow, and the response, shown is a call's made before now: not live
    quote_flow_aged: bool
    price_response_aged: bool


def _response(intervals: Iterable[FlowInterval]) -> float | None:
    """Return the dollars of mid per share of imbalance over `intervals`; None: no net flow.

    The least-squares line through zero of each interval's move of the mid on its net
    imbalance (the paper's section 3.1): the sum of move x imbalance over the sum of imbalance
    squared. Never the whole stretch's move over its net: buying and selling that cancel leave
    a net near 0, and a move over it is any number (SPY, 2026-12-24: -92 to +110 times its
    usual, against -0.7 to +4.1 by this line).
    """
    moves = squares = 0.0
    for i in intervals:
        moves += (i.last_mid - i.first_mid) * i.net
        squares += i.net * i.net
    return moves / squares if squares > 0 else None


def _cents(dollars_per_share: float, spot: float) -> str:
    """Return a response in words: cents per RESPONSE_PER_DOLLARS of flow, one decimal."""
    cents = 100.0 * dollars_per_share * RESPONSE_PER_DOLLARS / spot
    return f"{fixed_text(cents, 1)}¢ per $1M"


def imbalance_now(recent: Iterable[QuoteStep], now_ms: float) -> tuple[float, float] | None:
    """Return the (net, gross) imbalance of the NOW_WINDOW_SEC before `now_ms`, in shares.

    Of the quote steps Schwab timed in it; None with none.
    """
    start = now_ms - NOW_WINDOW_SEC * 1000.0
    sizes = [s.quote_imbalance for s in recent if start < s.QUOTE_TIME_MILLIS <= now_ms]
    return (sum(sizes), sum(abs(size) for size in sizes)) if sizes else None


def flow_dollars(net: float, spot: float) -> float:
    """Return a net imbalance of NOW_WINDOW_SEC, in shares, as dollars a minute at `spot`."""
    return net * spot * 60.0 / NOW_WINDOW_SEC


def flow_said(dollars: float) -> str:
    """Return an imbalance in words: its dollars a minute with their sign, and who pressed."""
    if dollars == 0:
        return f"{signed_dollars_text(dollars)} even"
    return f"{signed_dollars_text(dollars)} {'bought' if dollars > 0 else 'sold'}"


def from_middle(value: float, scale: float | None) -> tuple[float, float]:
    """Return a signed bar drawn from a gauge's middle: (where it starts, its width), 0 to 100.

    `value` against `scale`, the size that fills a half: above 0 the bar runs right of the
    middle (50), under 0 left of it, never past an end. No width with no scale.
    """
    width = min(50.0, 50.0 * abs(value) / scale) if scale else 0.0
    return (50.0 - width if value < 0 else 50.0), width


def quote_flow(
    recent: Sequence[QuoteStep],
    intervals: Sequence[FlowInterval],
    spot: float | None,
    now_ms: float,
) -> QuoteFlow:
    """Return a stock's order flow imbalance now and the price's response (est.).

    `recent`: its quote steps of the last minute or so, oldest first; `intervals`: today's, each
    one's net (interval_with). Now is the NOW_WINDOW_SEC before `now_ms`. The imbalance in
    dollars a minute is its net shares at the live price `spot`; its bar is the net's share of
    the steps' sizes, from the gauge's middle toward the buyers' end or the sellers'. The
    response is _response over the intervals of the RESPONSE_WINDOW_SEC before `now_ms`, the one
    `now_ms` is in among them as it stands, over the same over today's whole ones: 1, the price
    answers the flow as it has all day. Each None with why.
    """
    sizes = imbalance_now(recent, now_ms)
    none: QuoteFlow = {
        "pressure_move": None,
        "pressure_reason": NO_QUOTES,
        "quote_flow": None,
        "quote_flow_text": None,
        "quote_flow_from_pct": None,
        "quote_flow_width_pct": None,
        "quote_flow_reason": None,
        "price_response": None,
        "price_response_text": None,
        "price_response_hover": None,
        "price_response_reason": None,
        "quote_flow_aged": False,
        "price_response_aged": False,
    }
    if spot is None or sizes is None:
        why = NO_PRICE if spot is None else NO_QUOTES
        return {**none, "quote_flow_reason": why, "price_response_reason": why}
    net, gross = sizes
    dollars = flow_dollars(net, spot)
    start_pct, width_pct = from_middle(net, gross)
    flow: QuoteFlow = {
        **none,
        "quote_flow": dollars,
        "quote_flow_text": flow_said(dollars),
        "quote_flow_from_pct": start_pct,
        "quote_flow_width_pct": width_pct,
    }
    this = interval_at(now_ms)
    first = this - int(RESPONSE_WINDOW_SEC / INTERVAL_SEC)
    completed = [i for i in intervals if first < i.flow_interval < this]
    beta = _response(completed)
    # Estimate one additional interval at the rate common to the last two
    # completed intervals. Opposed flows have no common directional component.
    if len(completed) >= 2 and [i.flow_interval for i in completed[-2:]] == [this - 2, this - 1]:
        a, b = (i.net for i in completed[-2:])
        carry = min(a, b) if a > 0 and b > 0 else max(a, b) if a < 0 and b < 0 else 0.0
        if beta is not None and isfinite(beta) and isfinite(carry * beta):
            flow["pressure_move"] = carry * beta
            flow["pressure_reason"] = None
        else:
            flow["pressure_reason"] = "no measured price response to completed quote intervals"
    else:
        flow["pressure_reason"] = "the two preceding quote intervals are not both held"
    now = _response(i for i in intervals if first < i.flow_interval <= this)
    usual = _response(i for i in intervals if i.flow_interval < this)
    if now is None or not usual:
        why = EVEN if now is None else NO_INTERVALS if usual is None else NO_USUAL_MOVE
        return {**flow, "price_response_reason": why}
    return {
        **flow,
        "price_response": now / usual,
        "price_response_text": f"{fixed_text(now / usual, 1)}× its usual",
        "price_response_hover": f"{_cents(now, spot)} in the last half hour · "
        f"{_cents(usual, spot)} over today (est.)",
    }


def response_note(response: float | None, short_gamma: bool | None) -> str | None:
    """Return whether the price's response agrees with the gamma regime; None when not known.

    `short_gamma`: True where the dealers' hedging adds to a move (negative gamma), False where
    it dampens one, None while the regime is not known. A response over 1 is what short gamma
    makes, at or under 1 what long gamma makes.
    """
    if response is None or short_gamma is None:
        return None
    regime = "short gamma" if short_gamma else "long gamma"
    return f"{'agrees' if (response > 1) == short_gamma else 'disagrees'} with {regime}"
