"""The open-gap record (EXPERIMENTAL, ACTIVE_PROGRAM.md OPEN-5MIN).

How the overnight gap's direction has matched the first five minutes' direction, for one ticker.

From two of Schwab's 5-minute /pricehistory answers, each candle read once as every series is
(server._schwab_bar): the regular session's bars alone (series 5m365r) and the bars with
extended hours (5m365). Schwab's regular bars mark each day's
session (AGENTS.md rule 8: no session time is typed): a day's first regular bar is its open, its
last the day's close, and the extended bars of that date before the open are its pre-market. For
each day with a prior regular session, a pre-market bar and an open bar that moved:
  gap         the pre-market's last close / the prior regular session's last close - 1
  first five  the open bar's close / its open - 1
The record: every such open, and how many of the up gaps and of the down gaps the first five
minutes followed, each with its 95% Wilson interval (one open per ticker per day).

Today's open, by the same definition, from Schwab's 5-minute bars of today (the console's `5m`
series) and today's and the prior session's regular windows as Schwab's /markets answered them.

Registered in docs/derived_register.md. A calculator: no clock, no database.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from calc.liquidity_value_engine import wilson_interval
from calc.micro_structure import Candle
from time_et import Session, et_date

#: the opens the track record shows, newest first
LAST_OPENS = 10


@dataclass(frozen=True)
class Open:
    """One open: its date, the overnight gap and the first five minutes, each a fraction."""

    open_date: date
    gap: float
    first_five: float

    @property
    def called(self) -> bool:
        """Whether the first five minutes went the way the gap pointed."""
        return (self.gap > 0) == (self.first_five > 0)


@dataclass(frozen=True)
class Followed:
    """How many opens of one gap direction the first five minutes followed."""

    opens_counted: int
    opens_followed: int
    wilson_low: float  # the 95% Wilson interval of opens_followed / opens_counted
    wilson_high: float


@dataclass(frozen=True)
class OpenGapRecord:
    """One ticker's opens, and how the up gaps and the down gaps were followed."""

    opens: tuple[Open, ...]  # oldest first
    up_gaps: Followed | None  # None: no up gap counted
    down_gaps: Followed | None


def _followed(opens: Sequence[Open]) -> Followed | None:
    if not opens:
        return None
    matched = sum(o.called for o in opens)
    low, high = wilson_interval(matched, len(opens))
    return Followed(len(opens), matched, low, high)


def _by_day(candles: Iterable[Candle]) -> dict[date, list[Candle]]:
    days: dict[date, list[Candle]] = defaultdict(list)
    for c in sorted(candles, key=lambda c: c.bar_start_ts):
        days[et_date(c.bar_start_ts)].append(c)
    return days


def open_gap_record(regular: Iterable[Candle], extended: Iterable[Candle]) -> OpenGapRecord | None:
    """Return the record over Schwab's regular-session and extended-hours 5-minute candles.

    Each candle as read (server._schwab_bar): its start in epoch seconds, its open and close as
    sent. None when no open counts. An open whose gap is 0 or whose first five minutes did not
    move has no direction and is not counted.
    """
    sessions = _by_day(regular)
    hours = _by_day(extended)
    prior: float | None = None
    opens: list[Open] = []
    for day in sorted(sessions):
        opening = sessions[day][0]
        pre = [c for c in hours[day] if c.bar_start_ts < opening.bar_start_ts]  # a day none: []
        if prior is not None and pre:
            counted = _open(day, prior, pre[-1].CLOSE_PRICE, opening)
            if isinstance(counted, Open):
                opens.append(counted)
        prior = sessions[day][-1].CLOSE_PRICE
    if not opens:
        return None
    return OpenGapRecord(
        tuple(opens),
        _followed([o for o in opens if o.gap > 0]),
        _followed([o for o in opens if o.gap < 0]),
    )


#: the length of one of Schwab's 5-minute bars, in seconds: an open bar is whole once it has passed
BAR_SECONDS = 300.0

#: why today has no open to count, as the card says it (today_open; with no prior session held
#: in Schwab's /markets answers, push.experimental)
NO_PRIOR_SESSION = "no prior session in Schwab's market hours"
OPEN_BAR_NOT_CLOSED = "waiting for Schwab's open bar to close"
NO_OPEN_BAR = "no open bar from Schwab"
NO_PRE_MARKET = "no pre-market bar from Schwab today"
NO_PRIOR_BAR = "no bar of the prior session from Schwab"
NO_GAP = "no gap: the pre-market's last close is the prior session's"
FLAT_OPEN = "the open bar closed where it opened: no direction"


def today_open(candles: Sequence[Candle], today: Session, prior: Session, now: float) -> Open | str:
    """Today's open from Schwab's 5-minute bars (`candles`, oldest first) once its bar is whole.

    `today` and `prior` are the day's and the prior session's regular windows as Schwab's /markets
    answered them; `now` the time it is read. As the record defines it: the pre-market is today's
    bars before the open. Else why there is none: the open bar not yet closed, no open bar, no
    pre-market bar or no bar of the prior session; or an open with no direction, no gap or an
    open bar that did not move.
    """
    opened_at = today.regular_hours[0][0]
    opened = opened_at.timestamp()
    windows = prior.regular_hours
    prior_start, prior_end = windows[0][0].timestamp(), windows[-1][1].timestamp()
    first = [c for c in candles if c.bar_start_ts == opened]
    pre = [
        c
        for c in candles
        if c.bar_start_ts < opened and et_date(c.bar_start_ts) == opened_at.date()
    ]
    before = [c for c in candles if prior_start <= c.bar_start_ts < prior_end]
    missing = [
        (now < opened + BAR_SECONDS, OPEN_BAR_NOT_CLOSED),
        (not first, NO_OPEN_BAR),
        (not pre, NO_PRE_MARKET),
        (not before, NO_PRIOR_BAR),
    ]
    why = next((why for lacks, why in missing if lacks), None)
    if why is not None:
        return why
    return _open(opened_at.date(), before[-1].CLOSE_PRICE, pre[-1].CLOSE_PRICE, first[0])


def _open(day: date, prior_close: float, pre_close: float, opening: Candle) -> Open | str:
    """Return a day's open: its gap and its first five minutes, the one definition of both.

    The gap: the pre-market's last close against the prior session's last close; the first five
    minutes: the open bar's close against its open. Why it has no direction when the gap is 0
    (NO_GAP) or the open bar did not move (FLAT_OPEN): such an open is not counted.
    """
    gap = pre_close / prior_close - 1
    move = opening.CLOSE_PRICE / opening.OPEN_PRICE - 1
    if gap == 0:
        return NO_GAP
    if move == 0:
        return FLAT_OPEN
    return Open(day, gap, move)
