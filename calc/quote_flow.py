"""Order flow imbalance at a stock's best bid and ask, and the price's response to it.

The imbalance is Cont, Kukanov and Stoikov's (docs/SOURCES.md, cont-kukanov-stoikov-2014): between
two observations of the best quote, what was added to the bid and taken from the ask, less what was
taken from the bid and added to the ask, in shares. Schwab sends the best bid and ask with their
sizes (LEVELONE_EQUITIES); it sends no imbalance, so it is computed here, once.

Pure: each function takes its inputs and `now_ms`; none reads a clock.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import NamedTuple, TypedDict

from numeric_contract import fixed_text, signed_dollars_text
from option_contract import StreamedTop

#: the seconds of quote steps the imbalance now and the response now are read over
NOW_WINDOW_SEC = 60.0
#: the dollars of net flow a response is said per
RESPONSE_PER_DOLLARS = 1_000_000.0

NO_QUOTES = "Schwab has sent no change of this ticker's best bid and ask in the last minute"
NO_PRICE = "no live price is held"
EVEN = "the bid's and the ask's changes were even in the last minute: no net flow to respond to"
NO_MINUTES = "no whole minute of quote changes with a net flow yet today"
NO_USUAL_MOVE = "the price has not moved with the flow over today's whole minutes"


class QuoteStep(NamedTuple):
    """One change of a stock's best quote: Schwab's time of it, its imbalance, the mid after it."""

    QUOTE_TIME_MILLIS: float
    #: shares: positive, the bid gained or the ask lost (buyers press)
    quote_imbalance: float
    mid: float


class MinuteFlow(NamedTuple):
    """One minute of a stock's quote steps: its net imbalance and the mid at its ends."""

    minute: int
    net: float
    first_mid: float
    last_mid: float


def quote_step(before: StreamedTop, top: StreamedTop) -> QuoteStep | None:
    """Return the step from the best quote `before` to `top`; None when either is not whole.

    A bid at a higher price adds its whole size, at a lower price takes the old size whole, at
    the same price adds the change in size; the ask mirrored (the paper's section 2.1).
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
    ):
        return None
    imbalance = (
        (bid >= was_bid) * bid_size
        - (bid <= was_bid) * was_bid_size
        - (ask <= was_ask) * ask_size
        + (ask >= was_ask) * was_ask_size
    )
    return QuoteStep(top.QUOTE_TIME_MILLIS, float(imbalance), (bid + ask) / 2.0)


def minute_with(last: MinuteFlow | None, step: QuoteStep) -> MinuteFlow:
    """Return the minute `step` is in, by Schwab's time of it, with the step added.

    `last`: the newest minute held, or None. The step's own minute when it is `last`: its net
    with the step's, ending at the step's mid. A new minute otherwise: it begins at the mid the
    one before ended at, so a move between two minutes is in the later one.
    """
    minute = int(step.QUOTE_TIME_MILLIS // 60_000)
    if last is not None and last.minute == minute:
        return MinuteFlow(minute, last.net + step.quote_imbalance, last.first_mid, step.mid)
    first = step.mid if last is None else last.last_mid
    return MinuteFlow(minute, step.quote_imbalance, first, step.mid)


class QuoteFlow(TypedDict):
    """A stock's order flow imbalance now and the price's response to it (quote_flow)."""

    #: the dollars a minute of net imbalance at the best quotes: positive, buyers press
    quote_flow: float | None
    quote_flow_text: str | None
    #: its bar from the gauge's middle: where it starts and how wide it is, 0 to 100
    quote_flow_from_pct: float | None
    quote_flow_width_pct: float | None
    quote_flow_reason: str | None
    #: the price's move per dollar of that flow now, over the same over today's whole minutes
    price_response: float | None
    price_response_text: str | None
    #: both in cents per RESPONSE_PER_DOLLARS, in words
    price_response_hover: str | None
    price_response_reason: str | None


def _usual(minutes: Iterable[MinuteFlow], now_ms: float) -> float | None:
    """Return today's dollars of mid per share of imbalance, over its whole minutes; None: none.

    The least-squares line through zero of each whole minute's move of the mid on its net
    imbalance (the paper's section 3.1): the sum of move x imbalance over the sum of imbalance
    squared. The minute `now_ms` is in is not whole.
    """
    this_minute = int(now_ms // 60_000)
    whole = [m for m in minutes if m.minute < this_minute]
    squares = sum(m.net * m.net for m in whole)
    if squares <= 0:
        return None
    return sum((m.last_mid - m.first_mid) * m.net for m in whole) / squares


def _cents(dollars_per_share: float, spot: float) -> str:
    """Return a response in words: cents per RESPONSE_PER_DOLLARS of flow, one decimal."""
    cents = 100.0 * dollars_per_share * RESPONSE_PER_DOLLARS / spot
    return f"{fixed_text(cents, 1)}¢ per $1M"


def _flow_said(dollars: float) -> str:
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
    recent: Sequence[QuoteStep], minutes: Sequence[MinuteFlow], spot: float | None, now_ms: float
) -> QuoteFlow:
    """Return a stock's order flow imbalance now and the price's response (est.).

    `recent`: its quote steps of the last minute or so, oldest first; `minutes`: today's, each
    minute's net (minute_with). Now is the NOW_WINDOW_SEC before `now_ms`. The imbalance in
    dollars a minute is its net shares at the live price `spot`; its bar is the net's share of
    the steps' sizes, from the gauge's middle toward the buyers' end or the sellers'. The
    response is the move of the mid across those steps per share of their net, over today's
    (_usual): 1, the price answers the flow as it has all day. Each None with why.
    """
    start = now_ms - NOW_WINDOW_SEC * 1000.0
    steps = [s for s in recent if start < s.QUOTE_TIME_MILLIS <= now_ms]
    none: QuoteFlow = {
        "quote_flow": None,
        "quote_flow_text": None,
        "quote_flow_from_pct": None,
        "quote_flow_width_pct": None,
        "quote_flow_reason": None,
        "price_response": None,
        "price_response_text": None,
        "price_response_hover": None,
        "price_response_reason": None,
    }
    if spot is None or not steps:
        why = NO_PRICE if spot is None else NO_QUOTES
        return {**none, "quote_flow_reason": why, "price_response_reason": why}
    net = sum(s.quote_imbalance for s in steps)
    gross = sum(abs(s.quote_imbalance) for s in steps)
    dollars = net * spot * 60.0 / NOW_WINDOW_SEC
    start_pct, width_pct = from_middle(net, gross)
    flow: QuoteFlow = {
        **none,
        "quote_flow": dollars,
        "quote_flow_text": _flow_said(dollars),
        "quote_flow_from_pct": start_pct,
        "quote_flow_width_pct": width_pct,
    }
    usual = _usual(minutes, now_ms)
    if net == 0 or not usual:
        why = EVEN if net == 0 else NO_MINUTES if usual is None else NO_USUAL_MOVE
        return {**flow, "price_response_reason": why}
    now = (steps[-1].mid - steps[0].mid) / net
    return {
        **flow,
        "price_response": now / usual,
        "price_response_text": f"{fixed_text(now / usual, 1)}× its usual",
        "price_response_hover": f"{_cents(now, spot)} in the last minute · {_cents(usual, spot)} "
        "over today's whole minutes (est.)",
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
