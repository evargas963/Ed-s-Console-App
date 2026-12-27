"""The READ lines of the Confluence matrix: what the stock has done at the strikes beside it.

One line for each strike the live price lies between, the nearer first: the READ now
(calc.level_read, from the live state's levels), where the price is against the strike, what
changed the READ and when, and what it said before. Words only: every state and number is
calc.level_read's; the page draws them and computes nothing.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Sequence
from typing import TypedDict

from app.options.order_flow.state import level_reads
from calc.level_read import (
    ABOVE,
    AWAY_TOLERANCES,
    CONTEST_SEC,
    CONTESTED,
    CROSSED,
    FAILED,
    HELD,
    MOVED_AWAY,
    NOT_TESTED,
    STEP_SEC,
    USUAL_SEC,
    LevelNow,
    ReadChange,
    on_grid,
    side_of,
)
from calc.quote_flow import flow_said
from numeric_contract import fixed_text, price_text, strike_text
from time_et import ct_time

#: a line's label: a held or failed READ is evidence to weigh, never an entry
CANDIDATE, WAIT = "candidate", "wait"
NO_READ = "no READ yet: no trade of this ticker has come today"
#: of a strike beside the price that is no price level a READ is kept at (calc.level_read.on_grid)
OFF_GRID = "no READ at {}: a READ is kept at each half dollar of price, and this strike is at none"
NO_PRICE = "no READ: no live price is held"
#: how many earlier READs a line keeps beside the one in force
PAST_KEPT = 3


class ReadPast(TypedDict):
    """A READ a line said before the one in force: its words and when it began."""

    read_said: str
    read_since_text: str


class ReadLine(TypedDict):
    """One strike's READ as the matrix says it."""

    read_level: float
    read_level_text: str
    #: CANDIDATE or WAIT, and whether it is CANDIDATE: the page marks one
    read_label: str
    read_candidate: bool
    #: the READ in words, what to act on first: "740 contested"
    read_said: str
    #: where the live price is against the strike: "price 739.62 is below 740"
    read_where_text: str
    #: the order flow of the last minute against the side the price is on, in words: "buying-
    #: side quote pressure (+$6.13M bought), but price has yet to reclaim the strike"; None
    #: with no order flow held. Shown, never a change of the READ
    read_pressure_text: str | None
    #: when the READ in force began ("since 11:24:35 CT"); None when it has stood since
    #: the day's first trade
    read_since_text: str | None
    #: what changed it, with the price and the order flow then; None with no change today
    read_trigger_text: str | None
    #: the READs before it, newest first, PAST_KEPT at most, and the same in one line of
    #: words ("earlier: 11:24:20 CT 740 regained; ..."); None with none
    read_past: list[ReadPast]
    read_past_text: str | None


class Reads(TypedDict):
    """The matrix's READ lines, or why there is none, and the rule in words."""

    level_reads: list[ReadLine]
    level_reads_reason: str | None
    level_reads_rule_text: str


def _said(state: str, side: str, opposed: bool, level: str) -> str:
    """Return a READ in words, leading with what the strike did."""
    above = side == ABOVE
    if state == CONTESTED:
        return f"{level} contested"
    if state == NOT_TESTED:
        return f"{side} {level}, not tested"
    if state == FAILED:
        pressed = f" ({'selling' if above else 'buying'} pressure on the retest)" if opposed else ""
        return (
            f"{level} regained; the push back below failed{pressed}"
            if above
            else f"{level} lost; recovery attempt failed{pressed}"
        )
    if opposed:
        return (
            f"selling pressure returned but {level} held"
            if above
            else f"buying pressure returned but {level} capped the price"
        )
    return f"{level} held on a retest" if above else f"{level} capped a retest"


def _change_said(change: ReadChange) -> str:
    """Return the READ a change began, in words."""
    return _said(
        change.read_state, change.read_side, change.read_opposed, strike_text(change.read_level)
    )


def _trigger(change: ReadChange) -> str:
    """Return what changed a READ: the price event, the price then, and the order flow then."""
    if change.read_trigger == CROSSED:
        what = f"crossed {change.read_side} at {price_text(change.LAST_PRICE)}"
    elif change.read_trigger == MOVED_AWAY and change.read_tolerance is not None:
        reach = price_text(AWAY_TOLERANCES * change.read_tolerance)
        what = (
            f"left the strike after a retest: the quote's middle {price_text(change.read_mid)}, "
            f"over {fixed_text(AWAY_TOLERANCES, 0)} × T ({reach}) from it"
        )
    else:
        what = f"{fixed_text(CONTEST_SEC / 60.0, 0)} minutes passed with fewer than 2 crossings"
    if change.read_quote_flow is None:
        return what
    return f"{what} · order flow {flow_said(change.read_quote_flow)} a minute"


def _pressure(flow: float | None, side: str) -> str | None:
    """Return the order flow now in words, against the strict `side`; None with none held.

    Pressure toward the strike from the side the price is on has not moved it across: it is
    said so, and is no change of the READ.
    """
    if flow is None:
        return None
    if flow == 0:
        return f"quote pressure is even ({flow_said(flow)})"
    said = f"{'buying' if flow > 0 else 'selling'}-side quote pressure ({flow_said(flow)})"
    if (flow > 0) == (side == ABOVE):
        return said
    return f"{said}, but price has yet to {'lose' if side == ABOVE else 'reclaim'} the strike"


def _line(read: LevelNow, spot: float, flow: float | None) -> ReadLine | None:
    """Return one strike's READ line; None while its level has no side yet."""
    state, changes = read.read_now, read.read_changes
    if state.read_last_said is None or state.read_strict is None:
        return None
    level = strike_text(read.read_level)
    kind, _side, opposed = state.read_last_said
    where = side_of(spot, read.read_level)
    last = changes[-1] if changes else None
    past: list[ReadPast] = [
        {"read_said": _change_said(c), "read_since_text": ct_time(c.read_ts)}
        for c in changes[-1 - PAST_KEPT : -1][::-1]
    ]
    earlier = " · ".join(f"{p['read_since_text']} {p['read_said']}" for p in past)
    return {
        "read_level": read.read_level,
        "read_level_text": level,
        "read_label": CANDIDATE if kind in (HELD, FAILED) else WAIT,
        "read_candidate": kind in (HELD, FAILED),
        "read_said": _said(kind, state.read_strict, opposed, level),
        "read_where_text": f"price {price_text(spot)} is {where} {level}",
        "read_pressure_text": _pressure(flow, state.read_strict),
        "read_since_text": None if last is None else f"since {ct_time(last.read_ts)}",
        "read_trigger_text": None if last is None else _trigger(last),
        "read_past": past,
        "read_past_text": f"earlier: {earlier}" if past else None,
    }


#: said with the rule while the ticker's messages carry no whole quote
NO_QUOTE = (
    " No best bid and ask is held for this ticker: a retest cannot be judged, so the READ is"
    " of crossings alone."
)


def _rule(sized: Sequence[float], unquoted: bool) -> str:
    """Return the READ's rule in words, with the tolerance now when one is held.

    `sized`: the tolerance now, or nothing with no READ held. `unquoted`: lines are said and no
    whole quote is held: NO_QUOTE is said with the rule.
    """
    return "".join(
        [
            "READ, provisional and graded forward: read from the stock's own trades and best "
            f"quote. T is its usual {fixed_text(STEP_SEC, 0)}-second move over the last "
            f"{fixed_text(USUAL_SEC / 60.0, 0)} minutes, never under its spread",
            *(f" (now {price_text(tolerance)})" for tolerance in sized),
            f". Away: the quote's middle more than {fixed_text(AWAY_TOLERANCES, 0)} × T beyond "
            f"the strike. Contested: 2 or more crossings in {fixed_text(CONTEST_SEC / 60.0, 0)} "
            "minutes. A trade exactly at the strike keeps the side it came from. A candidate is "
            "evidence, never an entry.",
            *([NO_QUOTE] if unquoted else []),
        ]
    )


def beside(strikes: Sequence[float], spot: float) -> list[float]:
    """Return the listed strikes `spot` lies between, the nearer first; one when it is at one.

    `strikes`: ascending. The lower one first on a tie, as the row marked as the price is.
    """
    i = bisect_left(strikes, spot)
    at_one = i < len(strikes) and strikes[i] == spot
    around = list(strikes[i : i + 1] if at_one else strikes[max(i - 1, 0) : i + 1])
    return sorted(around, key=lambda k: (abs(k - spot), k))


def read_lines(
    tk: str, strikes: Sequence[float], priced: tuple[float | None, float | None], now: float
) -> Reads:
    """Return `tk`'s READ lines at `now`: the strikes beside the price, each as its line.

    `priced`: the live price and the order flow imbalance now, dollars a minute
    (calc.quote_flow.quote_flow), each None when not held.
    """
    spot, flow = priced
    around = [(price, k) for price in (spot,) if price is not None for k in beside(strikes, price)]
    kept = [k for _price, k in around if on_grid(k)]
    held = [(price, read) for price, _k in around[:1] for read in level_reads(tk, kept, now)]
    lines = [
        line for price, read in held for line in (_line(read, price, flow),) if line is not None
    ]
    unsaid = [
        *(OFF_GRID.format(strike_text(k)) for _price, k in around if not on_grid(k)),
        *([NO_PRICE] if spot is None else [NO_READ] if len(lines) < len(kept) else []),
    ]
    return {
        "level_reads": lines,
        "level_reads_reason": " · ".join(unsaid) if unsaid else None,
        "level_reads_rule_text": _rule(
            [read.read_tolerance for _price, read in held[:1]],
            any(read.read_mid is None for _price, read in held[:1]),
        ),
    }
