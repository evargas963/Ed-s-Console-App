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

from numeric_contract import count_noun_text, fixed_text, signed_dollars_text, signed_text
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


NO_WINDOW = "no time of a regular session is ahead for the flow to push the price over"
#: the prior's strength, in pairs of 10 seconds: a regular session's worth (390 minutes of
#: them), as the variance's own prior is a session's minutes (calc.read_model.PRIOR_MINUTES).
#: Provisional, ours, chosen before any data and fitted to none: a larger one moves the share
#: repeated toward today's measure more slowly, a smaller one faster
PRIOR_PAIRS = 2340.0
#: the prior's mean: of one 10 seconds' net flow, the share expected to repeat in the next
PRIOR_SHARE = 0.0
#: the prior's variance of that share (est., ours): what a share measured over PRIOR_PAIRS
#: pairs of a flow that does not repeat varies by, 1 / PRIOR_PAIRS, a standard deviation of
#: 0.021. Today's measure is weighed against it by its own measured error
PRIOR_VARIANCE = 1.0 / PRIOR_PAIRS
#: the gain with no measure today: the prior stands
PRIOR_GAIN = 0.0
#: the prior on what today's line leaves unexplained (est., ours), in pairs of 10 seconds:
#: before today's pairs say otherwise, all of a flow is taken as unexplained by the one
#: before it (a flow that does not repeat: the same prior as PRIOR_SHARE), held with the
#: weight of this many pairs, half an hour of them. A short run that fits its line exactly
#: therefore keeps nearly all of that uncertainty, and today's own residuals weigh half of
#: it only after this many pairs. A larger one trusts a clean run more slowly
PRIOR_NOISE_PAIRS = 180.0
#: a Student's t has a variance only above this many degrees of freedom (student-t-variance)
T_VARIANCE_ABOVE = 2.0
NO_CONTINUATION = (
    "pressure observed, no positive continuation: today one 10 seconds' net flow has not "
    "repeated in the next, so no push is applied"
)
PRIOR_STANDS = (
    "no two 10 seconds of flow in a row yet today: the prior stands (a flow is not expected "
    "to repeat), so no push is applied"
)


class _Persistence(TypedDict):
    """How much of a flow repeats, as measured today and after its Bayesian update."""

    #: of one 10 seconds' net flow, the share the next one repeats, as today's pairs
    #: measure it; None with no pair
    flow_persistence: float | None
    #: how many pairs of 10 seconds in a row that share is measured over
    flow_persistence_pairs: int
    #: that share's standard error; None with fewer than two pairs
    flow_persistence_error: float | None
    #: the standard error the measure is trusted by (_updated): today's residuals pooled
    #: with the prior on what a line leaves unexplained; None with no measure
    flow_persistence_trusted_error: float | None
    #: how far today's measure moves the estimate from its prior of 0, 0 to 1, by its own
    #: measured error (_updated),
    #: and the estimate after: the share the push is made with
    flow_persistence_gain: float
    flow_persistence_updated: float


class FlowPush(_Persistence):
    """What the order flow now moves the price over the window ahead (flow_push), est.

    Three states, never one for another: a push (`flow_push` not 0, `flow_push_said` its
    words); no push (`flow_push` 0, calculated, `flow_push_said` which: NO_CONTINUATION, no
    positive continuation; PRIOR_STANDS, no pair yet); not available (`flow_push` None,
    `flow_push_reason` why).
    """

    #: dollars a share over the window: positive up; 0 when today's flow does not repeat
    flow_push: float | None
    #: the same in cents, with its sign: "+3.2¢"
    flow_push_text: str | None
    flow_push_reason: str | None
    flow_push_said: str | None


def _persistence(
    intervals: Sequence[FlowInterval],
) -> tuple[float | None, int, float | None, float | None]:
    """Return (the share of a net flow the next 10 seconds repeats, pairs, error, unexplained).

    The least-squares line through zero of each interval's net on the one before, over the
    intervals that follow one another: the sum of their products over the sum of the
    earlier one's squares. It is the amount repeated, not the agreement of sign: 100 then 1
    is 0.01. Sizes are on both sides, so their unit cancels. The standard error is the
    line's own (the residuals' variance over the earlier nets' sum of squares), None with
    fewer than two pairs; the share None with no pair, or none with a net flow first.
    Unexplained: the line's squared residuals over the earlier nets' sum of squares, 0
    with one pair, None with no share.
    """
    pairs = [
        (a.net, b.net)
        for a, b in zip(intervals, intervals[1:], strict=False)
        if b.flow_interval == a.flow_interval + 1
    ]
    squares = sum(a * a for a, _ in pairs)
    if not squares:
        return None, len(pairs), None, None
    share = sum(a * b for a, b in pairs) / squares
    unexplained = sum((b - share * a) ** 2 for a, b in pairs) / squares
    if len(pairs) < 2:
        return share, len(pairs), None, unexplained
    return share, len(pairs), (unexplained / (len(pairs) - 1)) ** 0.5, unexplained


def _updated(
    share: float | None, pairs: int, unexplained: float | None
) -> tuple[float, float, float | None]:
    """Return (the gain, the share repeated after Bayes, the error the measure is trusted by).

    Bayes on the share itself (guidelines v1.1; docs/SOURCES.md conjugate-normal-variance,
    section 2.3: the posterior mean is w x the measure + (1 - w) x the prior's, w the
    prior's variance over the prior's plus the measure's). The prior: 0, a flow is not
    expected to repeat, its variance PRIOR_VARIANCE. The measure's variance is not the
    line's own error squared: that error is itself measured, and four pairs that fit
    exactly would be trusted whole and their flow projected over the whole window. What
    the line leaves unexplained has its own prior (docs/SOURCES.md
    variance-conjugate-prior: a variance estimated from v observations is updated to
    one of v + n, the sums of squares added): all of the flow, with the weight of
    PRIOR_NOISE_PAIRS pairs, pooled with today's residuals; and the share is then a
    Student's t (student-t-variance) of the prior's pairs plus today's less 1
    degrees, the 1 the line's own slope, ours (est.). So the variance is
    (PRIOR_NOISE_PAIRS / pairs + unexplained) / (freedom - 2). A short clean run keeps
    nearly the uncertainty of a flow of white noise over as many pairs, 1 / pairs; over
    many pairs today's own residuals set it, and of two measures over the same pairs the
    noisier weighs less. The size of the share changes the estimate, never the gain. With
    no measure the prior stands (PRIOR_GAIN).
    """
    if share is None or unexplained is None:
        return PRIOR_GAIN, PRIOR_SHARE, None
    freedom = PRIOR_NOISE_PAIRS + pairs - 1
    variance = (PRIOR_NOISE_PAIRS / pairs + unexplained) / (freedom - T_VARIANCE_ABOVE)
    gain = PRIOR_VARIANCE / (PRIOR_VARIANCE + variance)
    return gain, PRIOR_SHARE + gain * (share - PRIOR_SHARE), variance**0.5


def _repeats(share: float, intervals_ahead: float) -> float:
    """Return how many intervals' worth of the flow now the window ahead is expected to hold.

    The next interval repeats `share` of it, the one after `share` of that, summed over the
    whole intervals ahead, and the last part of an interval counts for its part. A share
    under 0 is none repeated (0) and one over 1 is all of it (1): a flow is not said to grow.
    """
    kept = min(max(share, 0.0), 1.0)
    whole = int(intervals_ahead)
    part = (intervals_ahead - whole) * kept ** (whole + 1)
    if kept == 1.0:
        return intervals_ahead
    return kept * (1.0 - kept**whole) / (1.0 - kept) + part


def flow_push(
    recent: Sequence[QuoteStep],
    intervals: Sequence[FlowInterval],
    now_ms: float,
    window_sec: float | None,
) -> FlowPush:
    """Return what the order flow now moves the price over the `window_sec` ahead (est.).

    Experimental, ours; shown beside the model, never in it. The flow now (imbalance_now, a
    NOW_WINDOW_SEC of it, as one interval's) is expected to repeat by the share today's
    pairs measure, after Bayes (_persistence, _updated), over the window's intervals
    (_repeats); that many shares move the price by today's own response to a share
    (_response over today's whole intervals). It is the flow still to come: the move the
    flow has made is in the price already and is none of it. Every input is of a time
    before `now_ms`. The unit of Schwab's sizes is in the flow and under the response, so
    it cancels: the push is dollars a share whatever that unit is. None, with why, while
    the flow now or today's response is not known, or no window is ahead. Provisional: the
    prior's variance (PRIOR_VARIANCE) and the prior on what a line leaves unexplained
    (PRIOR_NOISE_PAIRS); the share one interval repeats stands for every later
    one; the response is read at its measure, its own error not carried; and the model
    spreads the push evenly over the window.
    """
    sizes = imbalance_now(recent, now_ms)
    this = interval_at(now_ms)
    whole = [i for i in intervals if i.flow_interval < this]
    usual = _response(whole)
    share, pairs, error, unexplained = _persistence(whole)
    gain, updated, trusted = _updated(share, pairs, unexplained)
    measured: _Persistence = {
        "flow_persistence": share,
        "flow_persistence_pairs": pairs,
        "flow_persistence_error": error,
        "flow_persistence_trusted_error": trusted,
        "flow_persistence_gain": gain,
        "flow_persistence_updated": updated,
    }
    if window_sec is None or sizes is None or usual is None:
        why = NO_WINDOW if window_sec is None else NO_QUOTES if sizes is None else NO_INTERVALS
        return {
            "flow_push": None,
            "flow_push_text": None,
            "flow_push_reason": why,
            "flow_push_said": None,
            **measured,
        }
    ahead = _repeats(updated, window_sec / INTERVAL_SEC)
    push = usual * sizes[0] * INTERVAL_SEC / NOW_WINDOW_SEC * ahead
    text = f"{signed_text(100.0 * push, 1)}¢"
    said = (
        PRIOR_STANDS
        if share is None or trusted is None
        else NO_CONTINUATION
        if not ahead
        else (
            f"experimental: {fixed_text(100.0 * updated, 1)}% of the flow now is expected "
            f"to repeat each 10 seconds (measured {fixed_text(100.0 * share, 1)}% "
            f"±{fixed_text(100.0 * trusted, 1)} over "
            f"{count_noun_text(pairs, 'pair', 'pairs')} today, trusted "
            f"{fixed_text(100.0 * gain, 1)}% on that error against a prior "
            f"of none), which adds {text}"
        )
    )
    return {
        "flow_push": push,
        "flow_push_text": text,
        "flow_push_reason": None,
        "flow_push_said": said,
        **measured,
    }


def mid_move(recent: Sequence[QuoteStep], now_ms: float) -> float | None:
    """Return the change of the quote's middle over the last NOW_WINDOW_SEC, in dollars.

    Read from the steps Schwab timed at or before `now_ms` alone, never a later one. The
    newest middle inside the window less the middle standing as it began: the last step at
    or before its start, or with none held the first inside. None with no step inside the
    window (a quote that stood and a stream that sent nothing look the same here), and
    with one step inside it and none before: one price is no change, so neither a move nor
    a flat price is said until there are two to compare.
    """
    began = now_ms - NOW_WINDOW_SEC * 1000.0
    upto = [s for s in recent if now_ms >= s.QUOTE_TIME_MILLIS]
    inside = [s for s in upto if began < s.QUOTE_TIME_MILLIS]
    before = upto[: len(upto) - len(inside)]
    if not inside or not (before or inside[1:]):
        return None
    return inside[-1].mid - (before[-1] if before else inside[0]).mid


def usual_move(
    recent: Sequence[QuoteStep], intervals: Sequence[FlowInterval], now_ms: float
) -> float | None:
    """Return the move today's own response gives the quote flow of the last minute (est.).

    Dollars a share, signed: the net imbalance of the NOW_WINDOW_SEC before `now_ms`
    (imbalance_now) times the dollars of mid a share of imbalance has moved over today's
    whole intervals before the one `now_ms` is in (_response). What the price did beside
    it is mid_move: a move well under this one is a price that did not answer the flow.
    The response is a line through zero, so a minute's net is read on the same line as an
    interval's. None while no quote step is in the window, or today has no interval with a
    net flow yet.
    """
    sizes = imbalance_now(recent, now_ms)
    this = interval_at(now_ms)
    usual = _response(i for i in intervals if i.flow_interval < this)
    return None if sizes is None or usual is None else usual * sizes[0]


#: said of the last minute's trades when none of them has a side, and of its quote when
#: Schwab timed no two prices of it to compare over the minute (mid_move)
SIDE_UNKNOWN = "trade side not known"
PRICE_UNKNOWN = "price change unknown"


def pressure_said(hit_dollars: float | None, moved: float | None) -> str:
    """Return who is pressing now and whether the price is answering, in words.

    `hit_dollars`: the trades' signed dollars a minute (bought positive); `moved`: mid_move.
    What was traded and what the quote did, each as observed: a price that did not advance
    is said so, never why (a refilled offer is not seen without the book).
    """
    who = (
        SIDE_UNKNOWN
        if hit_dollars is None
        else "buyers lifting the ask"
        if hit_dollars > 0
        else "sellers hitting the bid"
        if hit_dollars < 0
        else "trades even"
    )
    if moved is None:
        return f"{who}; {PRICE_UNKNOWN}"
    if not moved:
        return f"{who}; price flat"
    way = "up" if moved > 0 else "down"
    return f"{who}; price {way} {fixed_text(100.0 * abs(moved), 1)}¢ in the last minute"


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
