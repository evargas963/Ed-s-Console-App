"""The READ at a price level: what a stock's trades and best quote have done there (est.).

Provisional, the first forward version (operator 2026-12-26): our own rule, no published one;
its two settings are frozen here and graded forward, never fitted. Schwab sends a stock's last
trade and best quote (LEVELONE_EQUITIES); it sends no reading of a level, so it is computed
here, once, as each message comes.

A trade is below, at or above the level: three states. The strict side is the last below or
above; a trade exactly at the level keeps it (below, at, below is a touch and a retreat; below,
at, above is a crossing). The tolerance T is the stock's own usual move then: the median
absolute change of its last price over the STEP_SEC steps of the USUAL_SEC before, never less
than its quoted spread. The middle of the best quote within T of the level is at it; more than
AWAY_TOLERANCES x T beyond it on the strict side is away.

The READ, the first that applies:
  1. held, or failed: since the last crossing the middle went away, came back to the level and
     went away again with no trade across it. Failed when that crossing undid one made inside
     CONTEST_SEC before it (the other side took the level and lost it); held otherwise.
     A candidate, never an entry: its trading value is not proven.
  2. contested: 2 or more crossings in the last CONTEST_SEC.
  3. not tested: on its strict side, none of the above yet.
A crossing ends 1. The order flow's sign alone changes nothing; pressure against the strict
side while the middle is back at the level is reported with a held or failed READ.

Graded forward (followed): after a held or failed READ, whether the stock's trades went on as
far again from the level as the quote's middle stood from it, or came back across the level
first. Equally far each way, so with nothing known each comes first half the time: a coin.

Pure: each function takes its inputs and the observation's time; none reads a clock.
"""

from __future__ import annotations

import math
import statistics
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import NamedTuple, TypedDict

from calc.quote_flow import NOW_WINDOW_SEC

#: the version of this rule and its settings: each change of a READ is recorded with the one
#: that made it, and a new one begins when the rule or a setting below changes. ".2": a
#: return is the middle within T of the level on either side (the first read any middle
#: at or past the level as back at it)
READ_VERSION = "2026-12-26.2"
#: the seconds two crossings fall within for a level to be contested, and a cross back to be
#: the undoing of the cross before it. Provisional: our starting choice, no source
CONTEST_SEC = 300.0
#: how many tolerances beyond a level the middle of the quote is away from it. Provisional:
#: our starting choice, no source
AWAY_TOLERANCES = 2.0
#: the seconds of one step of the last price the usual move is read over (calc.quote_flow's
#: own interval)
STEP_SEC = 10.0
#: the seconds of steps before now the usual move is the median of (calc.quote_flow's own
#: response window)
USUAL_SEC = 1800.0
#: the dollars between the levels a stock is read at: every strike Schwab lists is on it
#: (measured 2026-12-26: 2,594 recorded contracts of 7 underlyings, none off it)
LEVEL_GRID = 0.5

BELOW, AT, ABOVE = "below", "at", "above"
#: where the middle of the quote has been since the last crossing
UNTESTED, AWAY, RETURNED, HELD_AWAY = "untested", "away", "returned", "held"
#: the READ's states
NOT_TESTED, CONTESTED, HELD, FAILED = "not tested", "contested", "held", "failed"
#: what changed a READ
CROSSED = "crossed"
MOVED_AWAY = "moved away"
WINDOW_PASSED = "window passed"


class Seen(NamedTuple):
    """One message of a stock's LEVELONE record, as the READ takes it."""

    #: Schwab's time of it (seen_at), epoch seconds
    read_seen_ts: float
    #: Schwab's LAST_PRICE when the message brought a field of the last trade; else None
    LAST_PRICE: float | None
    #: the middle of the best bid and ask held; None with no whole quote
    read_mid: float | None
    #: T then (tolerance)
    read_tolerance: float
    #: the order flow imbalance of the last minute then, dollars a minute; None: no quote steps
    read_quote_flow: float | None


class LevelRead(NamedTuple):
    """One level's state: what its READ is made from, and the READ last said of it."""

    #: the last strict side traded, BELOW or ABOVE; None before a trade off the level
    read_strict: str | None
    #: the times of its crossings inside CONTEST_SEC of the newest, and always the last two
    read_crossed: tuple[float, ...]
    #: UNTESTED, AWAY, RETURNED or HELD_AWAY
    read_phase: str
    #: HELD or FAILED once formed since the last crossing; else None
    read_verdict: str | None
    #: whether the order flow pointed against the strict side on the return now under way
    read_opposed_now: bool
    #: the same when the verdict formed
    read_opposed: bool
    #: the READ last said (said_of): what a change is told against
    read_last_said: tuple[str, str | None, bool] | None


#: a level before any trade off it
UNSEEN = LevelRead(None, (), UNTESTED, None, False, False, None)


def seen_at(trade_ms: float | None, quote_ms: float | None) -> float | None:
    """Return Schwab's time of a stock's record as a message left it, epoch seconds.

    The newer of the times Schwab gave its last trade (TRADE_TIME_MILLIS) and its best quote
    (QUOTE_TIME_MILLIS), as the record holds them: a READ's crossings, windows and changes are
    timed by Schwab, never by when the message reached us. None when Schwab timed neither.
    """
    times = [ms for ms in (trade_ms, quote_ms) if ms is not None]
    return max(times) / 1000.0 if times else None


def on_grid(level: float) -> bool:
    """Return whether `level` is a price level a READ is kept at: a whole count of LEVEL_GRID."""
    return round(level / LEVEL_GRID) * LEVEL_GRID == level


@dataclass(frozen=True)
class ReadChange:
    """A level's READ as it changed: the new READ, what changed it, and the stock then."""

    read_ts: float
    read_level: float
    #: NOT_TESTED, CONTESTED, HELD or FAILED
    read_state: str
    #: the strict side then, BELOW or ABOVE
    read_side: str
    #: of a held or failed READ: whether order flow pressed against the side on the return
    read_opposed: bool
    #: CROSSED, MOVED_AWAY or WINDOW_PASSED
    read_trigger: str
    #: Schwab's last price, the middle of its quote, T and the order flow then; each None when
    #: the change came with no message (WINDOW_PASSED: the clock alone)
    LAST_PRICE: float | None
    read_mid: float | None
    read_tolerance: float | None
    read_quote_flow: float | None


@dataclass(frozen=True)
class LevelNow:
    """A level's READ now: its state, each change of its READ today (oldest first), and T."""

    read_level: float
    read_now: LevelRead
    read_changes: tuple[ReadChange, ...]
    #: the stock's tolerance and the middle of its quote as its last message left them; no
    #: middle with no whole quote held: no retest can be judged
    read_tolerance: float
    read_mid: float | None


#: what followed a held or failed READ, by the stock's own trades (followed): the price went
#: on, as far again beyond the quote's middle as the middle stood from the level when the READ
#: formed, or a trade came back across the level first
WENT_ON, CAME_BACK = "went on", "came back"
#: a trade is beyond a price by more than this: a quote's middle is a half cent, and its
#: double less a level is not exact in binary
BEYOND = 1e-9


class ReadFollowed(TypedDict):
    """A held or failed READ with what the stock's trades did next (followed), est.

    `read_beyond`: the price as far again beyond `read_mid` as the middle stood from the
    level, on the READ's side. `read_followed`: WENT_ON when a trade beyond it came before
    one back across the level, CAME_BACK when the level was crossed first, None while
    neither has traded. `read_followed_ms`, `read_followed_price`: Schwab's time and price of
    that trade, None with none. Equally far each way from the middle: with nothing known of
    the next move each comes first half the time, which is what the READ is graded against.
    """

    read_ts: float
    read_level: float
    read_state: str
    read_side: str
    read_opposed: bool
    read_mid: float
    read_beyond: float
    read_followed: str | None
    read_followed_ms: float | None
    read_followed_price: float | None


def followed(
    change: ReadChange, trade_times_ms: Sequence[float], trade_prices: Sequence[float]
) -> ReadFollowed | None:
    """Return what the trades after a held or failed READ did; None for any other change.

    `trade_times_ms`, `trade_prices`: the stock's trades of the day as Schwab timed them,
    oldest first. Read from the first trade Schwab timed after the READ formed: the first
    that is beyond `read_beyond` (WENT_ON) or across the level (CAME_BACK) tells it. None too
    when the READ formed with no quote's middle: there is no distance to go on by.
    """
    mid = change.read_mid
    if change.read_state not in (HELD, FAILED) or mid is None:
        return None
    sign = 1.0 if change.read_side == ABOVE else -1.0
    beyond = 2.0 * mid - change.read_level
    said: ReadFollowed = {
        "read_ts": change.read_ts,
        "read_level": change.read_level,
        "read_state": change.read_state,
        "read_side": change.read_side,
        "read_opposed": change.read_opposed,
        "read_mid": mid,
        "read_beyond": beyond,
        "read_followed": None,
        "read_followed_ms": None,
        "read_followed_price": None,
    }
    first = bisect_right(trade_times_ms, change.read_ts * 1000.0)
    for at_ms, price in zip(trade_times_ms[first:], trade_prices[first:], strict=True):
        on, back = sign * (price - beyond) > BEYOND, sign * (change.read_level - price) > BEYOND
        if on or back:
            return {
                **said,
                "read_followed": WENT_ON if on else CAME_BACK,
                "read_followed_ms": at_ms,
                "read_followed_price": price,
            }
    return said


class ReadsDay(TypedDict):
    """A session's held and failed READs with what followed, summed (reads_day).

    `reads_said`: the READs that formed with a quote's middle; `reads_went_on`,
    `reads_came_back`: those told each way; the rest are still open. `read_version`: the
    rule's version that read them (READ_VERSION): sessions of another version are never
    summed with these.
    """

    read_version: str
    reads_said: int
    reads_went_on: int
    reads_came_back: int


def reads_day(reads: Sequence[ReadFollowed]) -> ReadsDay:
    """Return `reads` summed (ReadsDay), under the rule's version now."""
    return {
        "read_version": READ_VERSION,
        "reads_said": len(reads),
        "reads_went_on": sum(read["read_followed"] == WENT_ON for read in reads),
        "reads_came_back": sum(read["read_followed"] == CAME_BACK for read in reads),
    }


def traded_through(read: LevelNow, now: float) -> bool:
    """Return whether a trade crossed `read`'s level inside the NOW_WINDOW_SEC before `now`.

    Its newest crossing (a later execution on the other side of the level, timed by Schwab),
    to the strict side held now. What happened, never whether it lasts; whether a level held
    is the READ's own verdict (step), and nothing here says it.
    """
    crossed = read.read_now.read_crossed
    return bool(crossed) and 0.0 <= now - crossed[-1] <= NOW_WINDOW_SEC


def side_of(price: float, level: float) -> str:
    """Return where `price` is against `level`: BELOW, AT or ABOVE."""
    return ABOVE if price > level else BELOW if price < level else AT


def tolerance(prices: Sequence[float], spread: float | None) -> float:
    """Return T: the median absolute change between `prices`, never less than `spread`.

    `prices`: the last price at each STEP_SEC step of the USUAL_SEC before, oldest first. With
    fewer than two steps the usual move is none and T is the spread; with no spread (no whole
    quote) T is the usual move alone, and with neither, 0:
    nothing is at or away from a level yet.
    """
    moves = [abs(b - a) for a, b in pairwise(prices)]
    usual = statistics.median(moves) if moves else 0.0
    return usual if spread is None else max(usual, spread)


def levels_within(low: float, high: float, reach: float) -> range:
    """Return the grid levels from `low` less `reach` to `high` plus `reach`, as grid counts."""
    first = math.ceil((low - reach) / LEVEL_GRID - 1e-9)
    last = math.floor((high + reach) / LEVEL_GRID + 1e-9)
    return range(first, last + 1)


def _read(state: LevelRead, now: float) -> str:
    """Return the READ at `now` of a level that has a strict side."""
    if state.read_verdict is not None:
        return state.read_verdict
    recent = sum(1 for c in state.read_crossed if now - c <= CONTEST_SEC)
    return CONTESTED if recent >= 2 else NOT_TESTED


def _said(state: LevelRead, side: str, now: float) -> tuple[str, str | None, bool]:
    """Return what the READ says at `now` of a level on `side`: its state, and its parts.

    The side is no part of a contested READ and pressure on the return is part of a held or
    failed one alone, so neither alone is a change of the others.
    """
    read = _read(state, now)
    opposed = state.read_opposed and read in (HELD, FAILED)
    return (read, None if read == CONTESTED else side, opposed)


def read_of(state: LevelRead, now: float) -> str | None:
    """Return the level's READ at `now`; None before a trade off it."""
    return None if state.read_strict is None else _read(state, now)


def fresh(level: float, price: float | None, was_away: bool) -> LevelRead:
    """Return the state of a level no message has come near: on its side of `price`, not tested.

    `price`: the last trade before now, None with none. `was_away`: whether a message with a
    quote and a tolerance came while the level was out of reach: the middle was away from it.
    Its READ is said from the start, so coming into reach is no change of it.
    """
    if price is None:
        return UNSEEN
    side = side_of(price, level)
    phase = AWAY if was_away else UNTESTED
    return UNSEEN._replace(
        read_strict=side, read_phase=phase, read_last_said=(NOT_TESTED, side, False)
    )


def _change(
    level: float,
    said: tuple[str, str | None, bool],
    side: str,
    ts: float,
    trigger: str,
    seen: Seen | None,
) -> ReadChange:
    """Return the READ `said` of a level on `side` as a change at `ts` by `trigger`.

    `seen`: the message that made it, None when time alone did.
    """
    return ReadChange(
        read_ts=ts,
        read_level=level,
        read_state=said[0],
        read_side=side,
        read_opposed=said[2],
        read_trigger=trigger,
        LAST_PRICE=None if seen is None else seen.LAST_PRICE,
        read_mid=None if seen is None else seen.read_mid,
        read_tolerance=None if seen is None else seen.read_tolerance,
        read_quote_flow=None if seen is None else seen.read_quote_flow,
    )


def settled(level: float, state: LevelRead, now: float) -> tuple[LevelRead, tuple[ReadChange, ...]]:
    """Return a contested level once its window has passed by `now`, with that one change.

    Time alone ends a contest: the change is at the instant the second-newest crossing became
    older than CONTEST_SEC, whenever it is looked at after it. Any other state is returned as
    it is, with no change.
    """
    side = state.read_strict
    if side is None or state.read_last_said is None or state.read_last_said[0] != CONTESTED:
        return state, ()
    if _read(state, now) == CONTESTED:
        return state, ()
    said = _said(state, side, now)
    ended = _change(level, said, side, state.read_crossed[-2] + CONTEST_SEC, WINDOW_PASSED, None)
    return state._replace(read_last_said=said), (ended,)


def _traded(level: float, state: LevelRead, seen: Seen) -> tuple[LevelRead, str | None]:
    """Return `state` after the message's trade, and CROSSED when it crossed the level.

    A level's first trade off it gives it its side and its READ, not tested: no change of one.
    """
    if seen.LAST_PRICE is None:
        return state, None
    now_side = side_of(seen.LAST_PRICE, level)
    if now_side in (AT, state.read_strict):
        return state, None
    if state.read_strict is None:
        return state._replace(
            read_strict=now_side, read_last_said=(NOT_TESTED, now_side, False)
        ), None
    inside = tuple(c for c in state.read_crossed if seen.read_seen_ts - c <= CONTEST_SEC)
    crossed = (*(inside or state.read_crossed[-1:]), seen.read_seen_ts)
    return LevelRead(now_side, crossed, UNTESTED, None, False, False, state.read_last_said), CROSSED


def _quoted(level: float, state: LevelRead, seen: Seen) -> tuple[LevelRead, str | None]:
    """Return `state` after the message's quote, and MOVED_AWAY when a verdict formed."""
    if state.read_strict is None or seen.read_mid is None or seen.read_tolerance <= 0:
        return state, None
    sign = 1.0 if state.read_strict == ABOVE else -1.0
    # away is on the strict side alone; back at the level is within T of it on either side:
    # a middle that jumps past the level, never seen within T of it, has not returned
    dist = sign * (seen.read_mid - level)
    far, near = dist > AWAY_TOLERANCES * seen.read_tolerance, abs(dist) <= seen.read_tolerance
    if state.read_phase == UNTESTED:
        return (state._replace(read_phase=AWAY) if far else state), None
    against = bool(seen.read_quote_flow and seen.read_quote_flow * sign < 0)
    if state.read_phase in (AWAY, HELD_AWAY):
        # the message that brings the middle back is the return's first: its flow counts
        return (
            state._replace(read_phase=RETURNED, read_opposed_now=against) if near else state
        ), None
    opposed = state.read_opposed_now or against
    if not far:
        return state._replace(read_opposed_now=opposed), None
    undone = (
        len(state.read_crossed) >= 2
        and state.read_crossed[-1] - state.read_crossed[-2] <= CONTEST_SEC
    )
    formed = state._replace(
        read_phase=HELD_AWAY,
        read_opposed_now=opposed,
        read_verdict=FAILED if undone else HELD,
        read_opposed=opposed,
    )
    return formed, MOVED_AWAY


def step(level: float, state: LevelRead, seen: Seen) -> tuple[LevelRead, list[ReadChange]]:
    """Return `level`'s state after the message `seen`, and each change of its READ, in order.

    A contest whose window passed before the message is ended first (settled); then the trade,
    then the quote. The READ after them is a change when a crossing or a verdict made it
    differ from the one last said.
    """
    state, ended = settled(level, state, seen.read_seen_ts)
    changes = list(ended)
    state, crossed = _traded(level, state, seen)
    state, formed = _quoted(level, state, seen)
    side, trigger = state.read_strict, formed or crossed
    if side is None or trigger is None:
        return state, changes
    said = _said(state, side, seen.read_seen_ts)
    if said != state.read_last_said:
        state = state._replace(read_last_said=said)
        changes.append(_change(level, said, side, seen.read_seen_ts, trigger, seen))
    return state, changes
